"""The past, as the simulator plays it back.

For Indian indices the collector records whole option chains every three minutes. Where a day
was recorded, that is used: it needs no login and no download, and it has open interest. Any
other day comes from the prices that backtests download once and then keep.
"""

import threading
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import numpy as np
from sqlalchemy import Double, Engine, cast, func, select
from sqlalchemy.orm import Session

from trading.backtest import rules
from trading.backtest.definition import Leg, Underlying
from trading.backtest.expiries import offered
from trading.backtest.history import (
    DayPrices,
    History,
    HistoryError,
    Option,
    each_day,
    from_minute,
    midnight,
    to_minute,
)
from trading.instruments.models import ContractSpec, Instrument, Kind, Market
from trading.market_data.models import OptionSnapshot

FULL_DAY = 110  # recorded chains. A whole day has about 125.
_KEPT = 12  # recorded days, at most a few MB each
_CLOSED_FOR = 10  # days. The exchange has never been closed for longer.


type Progress = Callable[[float, str], None]


def _nothing(_: float, __: str) -> None:
    pass


@dataclass(frozen=True, slots=True)
class Recorded:
    """One expiry on one day, as the collector saw it."""

    spot: DayPrices
    options: dict[tuple[float, str], Option]
    prices: dict[tuple[float, str], DayPrices]
    interest: dict[tuple[float, str], DayPrices]  # open interest, in units


class Recordings:
    """Reads recorded days, and remembers the last few."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._lock = threading.Lock()
        self._days: OrderedDict[tuple[Underlying, date, date], Recorded] = OrderedDict()
        self._listed: dict[tuple[Underlying, date], dict[date, int]] = {}

    def expiries(self, underlying: Underlying, day: date) -> dict[date, int]:
        """The expiries recorded on a past day, with how many times each was."""
        if underlying.market != Market.INDIA:
            return {}
        key = (underlying, day)
        with self._lock:
            if key in self._listed:
                return self._listed[key]
        first, last = from_minute(midnight(day)), from_minute(midnight(day) + 1440)
        with Session(self._engine) as session:
            rows = session.execute(
                select(Instrument.expiry, func.count(func.distinct(OptionSnapshot.ts)))
                .join(OptionSnapshot, OptionSnapshot.instrument_id == Instrument.id)
                .where(
                    Instrument.underlying == underlying,
                    Instrument.kind == Kind.OPTION,
                    Instrument.expiry >= day,
                    OptionSnapshot.ts >= first,
                    OptionSnapshot.ts < last,
                )
                .group_by(Instrument.expiry)
            ).all()
        found = {expiry: count for expiry, count in rows if expiry is not None}
        with self._lock:
            self._listed[key] = found
        return found

    def load(self, underlying: Underlying, day: date, expiry: date) -> Recorded:
        key = (underlying, day, expiry)
        with self._lock:
            if key in self._days:
                self._days.move_to_end(key)
                return self._days[key]
        found = self.read(underlying, day, expiry)
        with self._lock:
            self._days[key] = found
            while len(self._days) > _KEPT:
                self._days.popitem(last=False)
        return found

    def read(self, underlying: Underlying, day: date, expiry: date) -> Recorded:
        """As it is saved at this moment. The present day still grows."""
        start = midnight(day)
        snapshot = OptionSnapshot
        with Session(self._engine) as session:
            listed = session.execute(
                select(Instrument, ContractSpec.lot_size)
                .join(ContractSpec, ContractSpec.instrument_id == Instrument.id)
                .where(
                    Instrument.underlying == underlying,
                    Instrument.kind == Kind.OPTION,
                    Instrument.expiry == expiry,
                    ContractSpec.valid_from <= day,
                    ContractSpec.valid_to.is_(None) | (ContractSpec.valid_to > day),
                )
            ).all()
            rows = session.execute(
                select(
                    snapshot.instrument_id,
                    snapshot.captured_at,
                    snapshot.volume,
                    snapshot.oi,
                    *(
                        cast(column, Double)
                        for column in (snapshot.ltp, snapshot.bid, snapshot.ask, snapshot.spot)
                    ),
                )
                .where(
                    snapshot.instrument_id.in_([item.id for item, _ in listed]),
                    snapshot.ts >= from_minute(start),
                    snapshot.ts < from_minute(start + 1440),
                )
                .order_by(snapshot.ts)
            ).all()
        spots: dict[int, float] = {}
        prices: dict[int, dict[int, float]] = defaultdict(dict)
        interest: dict[int, dict[int, float]] = defaultdict(dict)
        for instrument, captured_at, volume, oi, last, bid, ask, spot in rows:
            # A price counts from the end of the minute in which it was fetched.
            minute = to_minute(captured_at) - start
            if spot:
                spots[minute] = spot
            if volume == 0 and bid and ask:
                last = (bid + ask) / 2  # the last trade was on another day
            if last:
                prices[instrument][minute] = last
            if oi is not None:
                interest[instrument][minute] = oi
        options, by_price, by_interest = {}, {}, {}
        for item, lot in listed:
            if item.strike is None or item.expires_at is None or item.id not in prices:
                continue
            key = (float(item.strike), str(item.option_type))
            options[key] = Option(
                symbol=item.key,
                underlying=underlying,
                expiry=expiry,
                expires_at=to_minute(item.expires_at),
                strike=key[0],
                kind=key[1],
                size=float(lot),
            )
            by_price[key] = _points(prices[item.id])
            by_interest[key] = _points(interest[item.id])
        return Recorded(_points(spots), options, by_price, by_interest)


def _points(values: dict[int, float]) -> DayPrices:
    minutes, prices = list(values), list(values.values())
    return DayPrices(minutes, prices, prices, prices, prices)


@dataclass(frozen=True, slots=True)
class Contract:
    """How the dashboard names an option."""

    expiry: date
    strike: float
    kind: str  # CE or PE


@dataclass(frozen=True, slots=True)
class Held:
    """A contract whose price is needed on each day from the first to the last."""

    contract: Contract
    first: date
    last: date


@dataclass(frozen=True, slots=True)
class Need:
    """What one screen shows. The time of day is not part of it, so a new time needs nothing."""

    underlying: Underlying
    day: date
    step: int  # where to look for the next open day if this one was closed: 1 or -1
    expiry: date | None  # None: the nearest
    late: bool  # after the contracts of this day have expired
    around: int  # strikes on each side
    held: tuple[Held, ...] = ()

    def as_json(self) -> dict[str, Any]:
        return {
            "underlying": str(self.underlying),
            "day": self.day.isoformat(),
            "step": self.step,
            "expiry": self.expiry.isoformat() if self.expiry else None,
            "late": self.late,
            "around": self.around,
            "held": [
                [
                    item.contract.expiry.isoformat(),
                    item.contract.strike,
                    item.contract.kind,
                    item.first.isoformat(),
                    item.last.isoformat(),
                ]
                for item in self.held
            ],
        }

    @classmethod
    def from_json(cls, item: dict[str, Any]) -> "Need":
        on = date.fromisoformat
        return cls(
            underlying=Underlying(item["underlying"]),
            day=on(item["day"]),
            step=item["step"],
            expiry=on(item["expiry"]) if item["expiry"] else None,
            late=item["late"],
            around=item["around"],
            held=tuple(
                Held(Contract(on(expiry), strike, kind), on(first), on(last))
                for expiry, strike, kind, first, last in item["held"]
            ),
        )


@dataclass(frozen=True, slots=True)
class Chain:
    expiry: date
    options: dict[tuple[float, str], Option]  # those near the money
    prices: dict[tuple[float, str], DayPrices]
    interest: dict[tuple[float, str], DayPrices]
    more: bool  # are there strikes further away?
    listed: tuple[Option, ...] = ()  # all of them, however far from the money


@dataclass(frozen=True, slots=True)
class Scene:
    """Everything that one screen is made from."""

    day: date
    recorded: bool
    spots: dict[date, DayPrices]
    expiries: list[date]
    chain: Chain | None  # None: nothing was listed for this expiry
    held: dict[Contract, tuple[Option, dict[date, DayPrices]]]
    # The options near the money of each expiry that is held, to read its forward price and
    # volatility from. Without them, looking at another expiry would change the results.
    middles: dict[date, Chain]


class Tape:
    def __init__(self, history: History, recordings: Recordings) -> None:
        self._history = history
        self._recordings = recordings
        self._progress: Progress = _nothing

    def scene(self, need: Need, *, partly: bool = False, progress: Progress | None = None) -> Scene:
        """Collect it, or raise HistoryError. `partly` allows days recorded only in part."""
        self._progress = progress or _nothing
        self._progress(0, f"Reading {need.underlying} prices")
        day, spot = self._open_day(need, partly)
        first = min([day, *(item.first for item in need.held)])
        spots = {day: spot} | {
            each: self._spot(need.underlying, each, partly) for each in each_day(first, day)
        }
        expiries = self._expiries(need.underlying, day, partly)
        late = need.late and day == need.day
        wanted = need.expiry
        later = [item for item in expiries if item > day or not late]
        if wanted is None or wanted < day or (late and wanted == day):
            wanted = later[0] if later else None
        elif not self._is_listed(need.underlying, day, wanted, later, partly):
            # It was chosen on another day, or its contracts were moved to another one.
            chosen = wanted
            wanted = min(later, key=lambda item: abs(item - chosen))
        chain = self._chain(need.underlying, day, wanted, spot, need.around, partly)
        held = {
            item.contract: self._held(need.underlying, item, day, spots, partly)
            for item in need.held
        }
        recorded = wanted is not None and self._recorded(need.underlying, day, wanted, partly)
        middles: dict[date, Chain] = {}
        for expiry in sorted({item.contract.expiry for item in need.held}):
            if expiry >= day:
                few = self._chain(need.underlying, day, expiry, spot, 0, partly)
                middles |= {expiry: few} if few else {}
        return Scene(day, recorded, spots, expiries, chain, held, middles)

    def _is_listed(
        self, underlying: Underlying, day: date, expiry: date, expiries: list[date], partly: bool
    ) -> bool:
        if underlying.market == Market.CRYPTO or not expiries or expiry in expiries:
            return True
        # A recorded day shows what was recorded, which is not all that was listed.
        return bool(self._recorded_expiries(underlying, day, partly))

    def _recorded(self, underlying: Underlying, day: date, expiry: date, partly: bool) -> bool:
        times = self._recordings.expiries(underlying, day).get(expiry, 0)
        return times >= (1 if partly else FULL_DAY)

    def _recorded_expiries(self, underlying: Underlying, day: date, partly: bool) -> list[date]:
        return sorted(
            expiry
            for expiry in self._recordings.expiries(underlying, day)
            if self._recorded(underlying, day, expiry, partly)
        )

    def _open_day(self, need: Need, partly: bool) -> tuple[date, DayPrices]:
        day = need.day
        for _ in range(_CLOSED_FOR):
            if not self._history.source.first_day(need.underlying) <= day <= self._history.last_day:
                break
            spot = self._spot(need.underlying, day, partly)
            if len(spot):
                return day, spot
            day += timedelta(days=need.step)
        way = "after" if need.step > 0 else "before"
        raise HistoryError(f"There are no {need.underlying} prices {way} {need.day:%d %b %Y}")

    def _spot(self, underlying: Underlying, day: date, partly: bool) -> DayPrices:
        if recorded := self._recorded_expiries(underlying, day, partly):
            return self._recordings.load(underlying, day, recorded[0]).spot
        return self._history.underlying(underlying, day, day)[day]

    def _expiries(self, underlying: Underlying, day: date, partly: bool) -> list[date]:
        if underlying.market == Market.CRYPTO:
            return crypto_expiries(day)
        if recorded := self._recorded_expiries(underlying, day, partly):
            return recorded
        return offered(self._history.upcoming(underlying, day), day)

    def _chain(
        self,
        underlying: Underlying,
        day: date,
        expiry: date | None,
        spot: DayPrices,
        around: int,
        partly: bool,
    ) -> Chain | None:
        if expiry is None:
            return None
        interest: dict[tuple[float, str], DayPrices] = {}
        if self._recorded(underlying, day, expiry, partly):
            book = self._recordings.load(underlying, day, expiry)
            listed = list(book.options.values())
            chosen, more = near(listed, spot, around)
            prices = {key: book.prices[key] for key in chosen}
            interest = book.interest
        else:
            listed = [
                option
                for option in self._history.contracts(underlying, expiry)
                if option.listed_at is None or option.listed_at < midnight(day) + 1440
            ]
            chosen, more = near(listed, spot, around)
            prices = self._prices(chosen, day)
        if not chosen:
            return None
        return Chain(expiry, chosen, prices, interest, more, tuple(listed))

    def _prices(
        self, options: dict[tuple[float, str], Option], day: date
    ) -> dict[tuple[float, str], DayPrices]:
        history = self._history
        history.preload(options.values(), day, day)

        def read(option: Option) -> DayPrices:
            return history.option(option, day, day)[day]

        if history.offline:
            return {key: read(option) for key, option in options.items()}
        found = {}
        with ThreadPoolExecutor(history.source.threads) as pool:
            for key, prices in zip(options, pool.map(read, options.values()), strict=True):
                found[key] = prices
                doing = f"Reading option prices of {day:%d %b %Y}, {len(found)} of {len(options)}"
                self._progress(0.05 + 0.85 * len(found) / len(options), doing)
        return found

    def _held(
        self,
        underlying: Underlying,
        item: Held,
        today: date,
        spots: dict[date, DayPrices],
        partly: bool,
    ) -> tuple[Option, dict[date, DayPrices]]:
        contract, key = item.contract, (item.contract.strike, item.contract.kind)
        option: Option | None = None
        prices: dict[date, DayPrices] = {}
        missing = []
        for day in each_day(item.first, min(item.last, contract.expiry, today)):
            if not len(spots[day]):
                continue  # the exchange was closed
            if self._recorded(underlying, day, contract.expiry, partly):
                book = self._recordings.load(underlying, day, contract.expiry)
                if key in book.options:
                    option = option or book.options[key]
                    prices[day] = book.prices[key]
                    continue
            missing.append(day)
        if option is None or missing:
            listed = self._history.contracts(underlying, contract.expiry)
            found = next((each for each in listed if (each.strike, each.kind) == key), None)
            if found is None:
                raise HistoryError(
                    f"{underlying} {contract.strike:g} {contract.kind} {contract.expiry:%d %b %Y}"
                    " was not found"
                )
            option = option or found
            for day in missing:
                prices |= self._history.option(found, day, day)
        return option, prices


def near(
    options: Iterable[Option], spot: DayPrices, around: int
) -> tuple[dict[tuple[float, str], Option], bool]:
    """The strikes that matter on this day, and whether there are more.

    That is as far as the price moved from where it opened, the same way up and down, and so
    many strikes beyond. It must not depend on the time, or moving the clock would need other
    contracts. It is even on both sides so that it does not show which way the price will go.
    """
    known = {(option.strike, option.kind): option for option in options}
    strikes: Sequence[float] = sorted({strike for strike, _ in known})
    if not strikes:
        return {}, False
    opened = float(spot.open[0])
    reach = max(float(spot.high.max()) - opened, opened - float(spot.low.min()))
    levels = np.asarray(strikes)
    low, high = (int(np.abs(levels - level).argmin()) for level in (opened - reach, opened + reach))
    chosen = strikes[max(low - around, 0) : high + around + 1]
    return (
        {
            (strike, kind): known[strike, kind]
            for strike in chosen
            for kind in ("CE", "PE")
            if (strike, kind) in known
        },
        len(chosen) < len(strikes),
    )


def crypto_expiries(day: date) -> list[date]:
    """Delta lists the next days, the next Fridays and the last Fridays of the next months."""
    fridays = [
        rules.crypto_expiry(_LEGS["weekly"], day + timedelta(days=7 * n), 0) for n in range(3)
    ]
    months = [
        rules.crypto_expiry(_LEGS["monthly"], day + timedelta(days=30 * n), 0) for n in range(3)
    ]
    return sorted({*(day + timedelta(days=n) for n in range(3)), *fridays, *months})


_LEGS = {name: Leg(side="buy", option="CE", expiry=name) for name in ("weekly", "monthly")}
