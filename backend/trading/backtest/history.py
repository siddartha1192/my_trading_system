"""Past option prices, downloaded when a test first needs them and then kept."""

import threading
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol, Self

import numpy as np
from sqlalchemy import Engine, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from trading.backtest.definition import Underlying
from trading.backtest.expiries import without_replaced
from trading.backtest.models import PastList, PastPrices
from trading.core.config import IST

type Candle = tuple[float, float, float, float]  # open, high, low, close
_MAY_COME_LATE = timedelta(days=7)
# An answer that could still change is used for this long before asking again.
_ASK_AGAIN = timedelta(hours=6)
_KEPT_IN_MEMORY = 3000  # contract days, at most about 60 KB each


class HistoryError(Exception):
    """Prices could not be fetched. The message is shown to the user."""


class NotSaved(HistoryError):
    """It would have to be downloaded, which was not allowed."""


class Stopped(Exception):
    """The user cancelled the test."""


def to_minute(moment: datetime) -> int:
    """Minutes since 1970, which is how the engine counts time."""
    return int(moment.timestamp()) // 60


def from_minute(minute: int) -> datetime:
    return datetime.fromtimestamp(minute * 60, UTC)


# India is always 330 minutes ahead of UTC, so days can be worked out by arithmetic.
_INDIA_AHEAD = 330
_EPOCH = date(1970, 1, 1).toordinal()


def midnight(day: date) -> int:
    return (day.toordinal() - _EPOCH) * 1440 - _INDIA_AHEAD


def day_of(minute: int) -> date:
    return date.fromordinal(_EPOCH + (minute + _INDIA_AHEAD) // 1440)


def clock(minute: int) -> str:
    left = (minute + _INDIA_AHEAD) % 1440
    return f"{left // 60:02}:{left % 60:02}"


def each_day(first: date, last: date) -> list[date]:
    return [first + timedelta(days=n) for n in range((last - first).days + 1)]


def _is_current(saved_at: datetime, final_from: date, now: datetime) -> bool:
    """Is a saved answer good enough, or could a newer one say more?

    Answers saved from `final_from` on no longer change. Others are asked for again after
    some hours and on a new day, but not on every test: each call counts against a daily
    limit, and the one for expired options can be as low as ten.
    """
    saved, now = saved_at.astimezone(IST), now.astimezone(IST)
    return saved.date() >= final_from or (saved.date() == now.date() and now - saved < _ASK_AGAIN)


@dataclass(frozen=True, slots=True)
class Option:
    symbol: str
    underlying: Underlying
    expiry: date
    expires_at: int  # minute
    strike: float
    kind: str  # CE or PE
    size: float  # units of the underlying in one lot
    listed_at: int | None = None  # minute. It cannot be chosen before this.
    settlement: float | None = None  # its final value, where the exchange publishes one
    fee_rate: float = 0
    fee_cap: float = 0

    @classmethod
    def from_json(cls, item: dict[str, Any]) -> Self:
        return cls(
            **{
                **item,
                "underlying": Underlying(item["underlying"]),
                "expiry": date.fromisoformat(item["expiry"]),
            }
        )

    def as_json(self) -> dict[str, Any]:
        return {**asdict(self), "expiry": self.expiry.isoformat()}


_INTEREST = "OI:"


def interest_symbol(option: Option) -> str:
    """The name under which a source gives a contract's open interest instead of its price."""
    return _INTEREST + option.symbol.removeprefix("MARK:")


def without_interest(symbol: str) -> tuple[str, bool]:
    """The contract itself, and whether its open interest was asked for."""
    return symbol.removeprefix(_INTEREST), symbol.startswith(_INTEREST)


class DayPrices:
    """One contract's minutes on one day."""

    __slots__ = ("close", "high", "low", "minutes", "open")

    def __init__(
        self,
        minutes: Sequence[int],
        open_: Sequence[float],
        high: Sequence[float],
        low: Sequence[float],
        close: Sequence[float],
    ) -> None:
        self.minutes = np.asarray(minutes, dtype=np.int64)  # since midnight
        self.open = np.asarray(open_, dtype=np.float64)
        self.high = np.asarray(high, dtype=np.float64)
        self.low = np.asarray(low, dtype=np.float64)
        self.close = np.asarray(close, dtype=np.float64)

    @classmethod
    def from_candles(cls, candles: Iterable[tuple[int, float, float, float, float]]) -> Self:
        """Build it from (minute of the day, open, high, low, close), in any order."""
        rows = sorted({row[0]: row for row in candles}.values())
        return cls(*zip(*rows, strict=True)) if rows else cls((), (), (), (), ())

    def __len__(self) -> int:
        return len(self.minutes)

    def last_close(self, minute: int, max_age: int) -> float | None:
        """The close of the latest minute up to this one, if it is recent enough."""
        index = int(np.searchsorted(self.minutes, minute, side="right")) - 1
        if index < 0 or minute - int(self.minutes[index]) > max_age:
            return None
        return float(self.close[index])

    def candles(self, midnight: int) -> dict[int, Candle]:
        return dict(
            zip(
                (self.minutes + midnight).tolist(),
                zip(
                    self.open.tolist(),
                    self.high.tolist(),
                    self.low.tolist(),
                    self.close.tolist(),
                    strict=True,
                ),
                strict=True,
            )
        )


class Source(Protocol):
    """Where past prices come from."""

    @property
    def name(self) -> str: ...

    @property
    def threads(self) -> int:
        """How many calls to make at the same time."""

    def first_day(self, underlying: Underlying) -> date: ...

    def underlying_symbol(self, underlying: Underlying) -> str: ...

    def expiries(self, underlying: Underlying, first: date, last: date) -> list[date]:
        """Every expiry between two days, in order."""

    def contracts(self, underlying: Underlying, expiry: date, *, monthly: bool) -> list[Option]:
        """Every option of one expiry. Empty if there was no such expiry."""

    def fetch(
        self, symbol: str, first: date, last: date, expiry: date | None
    ) -> dict[date, DayPrices]:
        """Minutes of a contract on at least these days, with every day it covers. A name from
        `interest_symbol` asks for its open interest in place of its price."""


class History:
    """Reads prices from memory, then from the database, then from the source.

    Safe to use from several threads. If two need the same thing, one waits for the other.
    With `offline`, nothing is downloaded, and NotSaved is raised where that would be needed.
    """

    def __init__(
        self,
        engine: Engine,
        source: Source,
        today: date,
        *,
        offline: bool = False,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self.source = source
        self._today = today  # not finished, so never used
        self.offline = offline
        self._clock = clock
        self._lock = threading.Lock()
        self._days: OrderedDict[tuple[str, date], DayPrices] = OrderedDict()
        self._lists: dict[str, list[Any]] = {}
        self._busy: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
        self.stopped = threading.Event()
        self.downloads = 0

    @property
    def engine(self) -> Engine:
        return self._engine

    @property
    def last_day(self) -> date:
        return self._today - timedelta(days=1)

    def underlying(self, underlying: Underlying, first: date, last: date) -> dict[date, DayPrices]:
        return self._prices(self.source.underlying_symbol(underlying), first, last, None)

    def option(self, option: Option, first: date, last: date) -> dict[date, DayPrices]:
        return self._prices(option.symbol, first, min(last, option.expiry), option.expiry)

    def interest(self, option: Option, first: date, last: date) -> dict[date, DayPrices]:
        """Open interest in units of the underlying, kept in the same way as prices."""
        symbol = interest_symbol(option)
        return self._prices(symbol, first, min(last, option.expiry), option.expiry)

    def expiries(self, underlying: Underlying, year: int) -> list[date]:
        name = f"{underlying} expiries {year}"
        first, last = date(year, 1, 1), date(year, 12, 31)
        if first < self.source.first_day(underlying):
            first = min(self.source.first_day(underlying), last)
        items = self._list(
            name,
            lambda: [day.isoformat() for day in self.source.expiries(underlying, first, last)],
            until=last,
        )
        # Cleaned here and not where it is saved, so that lists from before are cleaned as well.
        return without_replaced(underlying, (date.fromisoformat(item) for item in items))

    def upcoming(self, underlying: Underlying, day: date) -> list[date]:
        """The expiries of India from a day on, for the next months at least."""
        years = [day.year] + ([day.year + 1] if day.month >= 11 else [])
        found = [item for year in years for item in self.expiries(underlying, year)]
        # Once more, for a day at the end of a year whose replacement is in the next.
        return [item for item in without_replaced(underlying, found) if item >= day]

    def contracts(self, underlying: Underlying, expiry: date) -> list[Option]:
        def ask() -> list[Any]:
            # The lot size can differ for the last expiry of a month.
            monthly = not any(
                day > expiry and day.month == expiry.month
                for day in self.expiries(underlying, expiry.year)
            )
            options = self.source.contracts(underlying, expiry, monthly=monthly)
            return [option.as_json() for option in options]

        items = self._list(f"{underlying} {expiry}", ask, until=expiry)
        return [Option.from_json(item) for item in items]

    def _list(self, name: str, ask: Any, *, until: date) -> list[Any]:
        """`until` is the last day on which the list can change."""
        with self._only_one(name):
            return self._list_now(name, ask, until)

    def _list_now(self, name: str, ask: Any, until: date) -> list[Any]:
        with self._lock:
            if name in self._lists:
                return self._lists[name]
        with Session(self._engine) as session:
            row = session.get(PastList, (self.source.name, name))
            items: list[Any] | None = None
            if row is not None:
                # An empty list can also mean that it was not published yet.
                wait = timedelta(days=1) if row.items else _MAY_COME_LATE
                items = (
                    row.items if _is_current(row.saved_at, until + wait, self._clock()) else None
                )
        if items is None:
            self._count_download()
            items = ask()
            assert items is not None
            with Session(self._engine) as session:
                session.execute(
                    insert(PastList)
                    .values(source=self.source.name, name=name, items=items, saved_at=self._clock())
                    .on_conflict_do_update(
                        constraint="pk_past_lists", set_={"items": items, "saved_at": self._clock()}
                    )
                )
                session.commit()
        with self._lock:
            self._lists[name] = items
        return items

    def _only_one(self, name: str) -> threading.Lock:
        with self._lock:
            return self._busy[name]

    def _count_download(self) -> None:
        if self.stopped.is_set():
            raise Stopped
        if self.offline:
            raise NotSaved("These prices are not downloaded yet")
        with self._lock:
            self.downloads += 1

    def _prices(
        self, symbol: str, first: date, last: date, expiry: date | None
    ) -> dict[date, DayPrices]:
        with self._only_one(symbol):
            return self._prices_now(symbol, first, last, expiry)

    def _prices_now(
        self, symbol: str, first: date, last: date, expiry: date | None
    ) -> dict[date, DayPrices]:
        wanted = each_day(first, min(last, self.last_day))
        found: dict[date, DayPrices] = {}
        with self._lock:
            for day in wanted:
                if (saved := self._days.get((symbol, day))) is not None:
                    self._days.move_to_end((symbol, day))
                    found[day] = saved
        if len(found) < len(wanted):
            missing = [day for day in wanted if day not in found]
            found |= self._load([symbol], missing).get(symbol, {})
        while missing := [day for day in wanted if day not in found]:
            self._count_download()
            fetched = self.source.fetch(symbol, missing[0], missing[-1], expiry)
            fetched = {day: prices for day, prices in fetched.items() if day < self._today}
            if missing[0] not in fetched:
                raise HistoryError(f"{symbol}: {missing[0]} was not included in the answer")
            self._save(symbol, fetched)
            found |= fetched
            self._remember(symbol, fetched)
        return {day: found[day] for day in wanted}

    def preload(
        self, options: Collection[Option], first: date, last: date, *, interest: bool = False
    ) -> None:
        """Read what is saved of many contracts at once, which is much faster than singly."""
        days = each_day(first, min(last, self.last_day))
        names = [option.symbol for option in options]
        if interest:
            names += [interest_symbol(option) for option in options]
        with self._lock:
            symbols = {name for name in names if any((name, day) not in self._days for day in days)}
        if symbols:
            self._load(symbols, days)

    def _remember(self, symbol: str, days: dict[date, DayPrices]) -> None:
        with self._lock:
            for day, prices in days.items():
                self._days[(symbol, day)] = prices
            while len(self._days) > _KEPT_IN_MEMORY:
                self._days.popitem(last=False)

    def _load(self, symbols: Iterable[str], days: list[date]) -> dict[str, dict[date, DayPrices]]:
        loaded: dict[str, dict[date, DayPrices]] = defaultdict(dict)
        with Session(self._engine) as session:
            rows = session.execute(
                select(
                    PastPrices.symbol,
                    PastPrices.day,
                    PastPrices.saved_at,
                    PastPrices.minutes,
                    PastPrices.open,
                    PastPrices.high,
                    PastPrices.low,
                    PastPrices.close,
                ).where(
                    PastPrices.source == self.source.name,
                    PastPrices.symbol.in_(symbols),
                    PastPrices.day.in_(days),
                )
            )
            for row in rows:
                # A recent day without prices may only not be published yet.
                if row.minutes or _is_current(
                    row.saved_at, row.day + _MAY_COME_LATE, self._clock()
                ):
                    loaded[row.symbol][row.day] = DayPrices(
                        row.minutes, row.open, row.high, row.low, row.close
                    )
        for symbol, found in loaded.items():
            self._remember(symbol, found)
        return loaded

    def _save(self, symbol: str, days: dict[date, DayPrices]) -> None:
        if not days:
            return
        statement = insert(PastPrices)
        columns = ("minutes", "open", "high", "low", "close", "saved_at")
        with Session(self._engine) as session:
            session.execute(
                statement.on_conflict_do_update(
                    constraint="pk_past_prices",
                    set_={name: statement.excluded[name] for name in columns},
                    # Prices are never replaced, only a day that had none so far.
                    where=func.cardinality(PastPrices.minutes) == 0,
                ),
                [
                    {
                        "source": self.source.name,
                        "symbol": symbol,
                        "day": day,
                        "saved_at": self._clock(),
                        "minutes": prices.minutes.tolist(),
                        "open": prices.open.tolist(),
                        "high": prices.high.tolist(),
                        "low": prices.low.tolist(),
                        "close": prices.close.tolist(),
                    }
                    for day, prices in days.items()
                ],
            )
            session.commit()
