"""Where a day's open interest comes from: recorded chains first, then the broker's history."""

import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Self

import httpx
import numpy as np
from sqlalchemy import Engine

from trading.backtest.definition import Underlying
from trading.backtest.history import (
    DayPrices,
    History,
    HistoryError,
    Option,
    interest_symbol,
    midnight,
    to_minute,
)
from trading.backtest.rules import INDIA_EXPIRES
from trading.backtest.sources import DeltaSource
from trading.core.config import IST
from trading.instruments.models import Market
from trading.oi import flow as flows
from trading.oi.flow import Flow, Key
from trading.simulator.tape import FULL_DAY, Recordings, crypto_expiries

_ANY_TIME = 24 * 60
AROUND = 15  # strikes beyond those the price reached. A signal looks at no more.
_REMEMBER = 15.0  # seconds. India saves a new chain every three minutes.
_CONTRACTS_FOR = 1800.0
_AFTER_FAILING = 10.0
_SETTLES = timedelta(seconds=5)  # until Delta has the candle of the minute that just ended


class NotYet(Exception):
    """It is being read. Ask again in a moment."""


@dataclass(frozen=True, slots=True)
class InterestNeed:
    """One expiry on one day, to be downloaded."""

    underlying: Underlying
    day: date
    expiry: date | None  # None: the nearest

    def as_json(self) -> dict[str, Any]:
        return {
            "interest": True,
            "underlying": str(self.underlying),
            "day": self.day.isoformat(),
            "expiry": self.expiry.isoformat() if self.expiry else None,
        }

    @classmethod
    def from_json(cls, item: dict[str, Any]) -> Self:
        expiry = item["expiry"]
        return cls(
            Underlying(item["underlying"]),
            date.fromisoformat(item["day"]),
            date.fromisoformat(expiry) if expiry else None,
        )


class PastBook:
    """Days that are over."""

    def __init__(self, history: History, recordings: Recordings) -> None:
        self._history = history
        self._recordings = recordings

    def is_recorded(
        self, underlying: Underlying, day: date, expiry: date, *, partly: bool = False
    ) -> bool:
        times = self._recordings.expiries(underlying, day).get(expiry, 0)
        return times >= (1 if partly else FULL_DAY)

    def has_recording(self, underlying: Underlying, day: date) -> bool:
        return bool(self._recordings.expiries(underlying, day))

    def expiries(self, underlying: Underlying, day: date, *, partly: bool = False) -> list[date]:
        if underlying.market == Market.CRYPTO:
            return crypto_expiries(day)
        found = self._recordings.expiries(underlying, day)
        least = 1 if partly else FULL_DAY
        if recorded := sorted(expiry for expiry, times in found.items() if times >= least):
            return recorded
        years = [day.year] + ([day.year + 1] if day.month >= 11 else [])
        listed = [item for year in years for item in self._history.expiries(underlying, year)]
        return [item for item in listed if item >= day][:3]

    def flow(
        self,
        underlying: Underlying,
        day: date,
        expiry: date,
        spot: DayPrices | None = None,
        *,
        around: int = AROUND,
        partly: bool = False,
    ) -> Flow | None:
        """Raises HistoryError, or NotSaved. `partly` allows a day recorded only in part."""
        if self.is_recorded(underlying, day, expiry, partly=partly):
            seen = self._recordings.load(underlying, day, expiry)
            return flows.build(
                underlying, day, expiry, seen.spot, seen.options, seen.prices, seen.interest
            )
        history = self._history
        if spot is None:
            spot = history.underlying(underlying, day, day)[day]
        listed = [
            option
            for option in history.contracts(underlying, expiry)
            if option.listed_at is None or option.listed_at < midnight(day) + _ANY_TIME
        ]
        chosen = _reached(listed, spot, around, _ANY_TIME)
        history.preload(list(chosen.values()), day, day, interest=True)

        prices, interest = dict[Key, DayPrices](), dict[Key, DayPrices]()
        for key, option in chosen.items():
            prices[key] = history.option(option, day, day)[day]
            interest[key] = history.interest(option, day, day)[day]
        return flows.build(underlying, day, expiry, spot, chosen, prices, interest)

    def download(self, need: InterestNeed, progress: Callable[[float, str], None]) -> None:
        """Get what `flow` will ask for, with several calls at once."""
        history, day = self._history, need.day
        expiry = need.expiry
        if expiry is None:
            listed = self.expiries(need.underlying, day)
            if not listed:
                raise HistoryError(f"No option expiries are known after {day:%d %b %Y}")
            expiry = listed[0]
        if self.is_recorded(need.underlying, day, expiry):
            return
        spot = history.underlying(need.underlying, day, day)[day]
        if not len(spot):
            return
        chosen = _reached(history.contracts(need.underlying, expiry), spot, AROUND, _ANY_TIME)

        def fetch(option: Option) -> None:
            history.option(option, day, day)
            history.interest(option, day, day)

        with ThreadPoolExecutor(history.source.threads) as pool:
            for done, _ in enumerate(pool.map(fetch, chosen.values()), 1):
                doing = f"Reading open interest of {day:%d %b %Y}, {done} of {len(chosen)}"
                progress(done / len(chosen), doing)


def _reached(listed: list[Option], spot: DayPrices, around: int, until: int) -> dict[Key, Option]:
    """The strikes that the price came near before `until`, so that each moment has its own.

    Knowing them says where the price went, but a signal only looks at those around the price
    of its own moment, which are among them in any case.
    """
    seen = spot.minutes < until
    if not seen.any() or not listed:
        return {}
    strikes = np.asarray(sorted({option.strike for option in listed}))
    low = int(np.abs(strikes - spot.low[seen].min()).argmin())
    high = int(np.abs(strikes - spot.high[seen].max()).argmin())
    wanted = set(strikes[max(low - around, 0) : high + around + 1].tolist())
    return {
        (option.strike, option.kind): option
        for option in sorted(listed, key=lambda option: (option.strike, option.kind))
        if option.strike in wanted
    }


class TodayBook:
    """The present day, as far as it has come. Safe to use from several threads.

    India comes from the chains that `collector` saves, so it costs no calls. Crypto is asked
    from Delta, once for each row.
    """

    def __init__(self, engine: Engine, client: httpx.Client) -> None:
        self._engine = engine
        self._delta = DeltaSource(client, burst=200)
        self._lock = threading.Lock()
        self._saved: dict[tuple[Underlying, date], tuple[float, Flow | None]] = {}
        self._contracts: dict[tuple[Underlying, date], tuple[float, list[Option]]] = {}
        self._busy: dict[tuple[Underlying, date], tuple[float, Future[Flow | None]]] = {}
        self._pool = ThreadPoolExecutor(4, thread_name_prefix="oi")
        self._calls = ThreadPoolExecutor(12, thread_name_prefix="oi-delta")

    def expiries(self, underlying: Underlying, now: datetime) -> list[date]:
        local = now.astimezone(IST)
        minute = local.hour * 60 + local.minute
        if underlying.market == Market.CRYPTO:
            today = midnight(local.date())
            return [
                expiry
                for expiry in crypto_expiries(local.date())
                if midnight(expiry) + 17 * 60 + 30 > today + minute
            ]
        found = sorted(Recordings(self._engine).expiries(underlying, local.date()))
        return [day for day in found if day > local.date() or minute < INDIA_EXPIRES]

    def flow(self, underlying: Underlying, expiry: date, now: datetime) -> Flow | None:
        """Waits until it is read. None if nothing was recorded today."""
        return self._ask(underlying, expiry, now).result(timeout=60)

    def flow_soon(self, underlying: Underlying, expiry: date, now: datetime) -> Flow | None:
        """For callers that must not wait, because they also watch open trades."""
        asked = self._ask(underlying, expiry, now)
        if not asked.done():
            raise NotYet
        return asked.result()

    def _ask(self, underlying: Underlying, expiry: date, now: datetime) -> Future[Flow | None]:
        key = (underlying, expiry)
        with self._lock:
            saved = self._saved.get(key)
            if saved is not None and self._is_current(underlying, saved, now):
                ready: Future[Flow | None] = Future()
                ready.set_result(saved[1])
                return ready
            asked = self._busy.get(key)
            # One that is over is still here only if it failed. Then it may be tried again soon.
            if asked and asked[1].done() and time.monotonic() - asked[0] > _AFTER_FAILING:
                asked = None
            if asked is None:
                asked = (time.monotonic(), self._pool.submit(self._read, underlying, expiry, now))
                self._busy[key] = asked
            return asked[1]

    def _is_current(
        self, underlying: Underlying, saved: tuple[float, Flow | None], now: datetime
    ) -> bool:
        at, flow = saved
        if flow is not None and flow.day != now.astimezone(IST).date():
            return False
        if underlying.market == Market.CRYPTO and flow is not None:
            # Until the next row is due, a new answer would be the same.
            due = int(flow.minutes[-1]) + flows.STEP
            if due > flow.closes or to_minute(now - _SETTLES) - midnight(flow.day) < due:
                return True
        return time.monotonic() - at < _REMEMBER

    def _read(self, underlying: Underlying, expiry: date, now: datetime) -> Flow | None:
        day = now.astimezone(IST).date()
        until = to_minute(now) - midnight(day)
        if underlying.market == Market.CRYPTO:
            until = max(to_minute(now - _SETTLES) - midnight(day), 0)
            found = self._crypto(underlying, day, expiry, until)
        else:
            seen = Recordings(self._engine).read(underlying, day, expiry)
            found = flows.build(
                underlying, day, expiry, seen.spot, seen.options, seen.prices, seen.interest,
                until=until,
            )  # fmt: skip
        with self._lock:
            self._saved = {
                key: item for key, item in self._saved.items() if time.monotonic() - item[0] < 900
            }
            self._saved[underlying, expiry] = (time.monotonic(), found)
            self._busy.pop((underlying, expiry), None)
        return found

    def _crypto(self, underlying: Underlying, day: date, expiry: date, until: int) -> Flow | None:
        source = self._delta
        spot = self.index_prices(underlying, day)
        listed = [
            option
            for option in self._listed(underlying, expiry)
            if option.listed_at is None or option.listed_at < midnight(day) + until
        ]
        chosen = _reached(listed, spot, AROUND, until)
        names = [option.symbol for option in chosen.values()]
        names += [interest_symbol(option) for option in chosen.values()]
        answers = dict(
            zip(
                names,
                self._calls.map(lambda name: source.fetch(name, day, day, expiry)[day], names),
                strict=True,
            )
        )
        prices: Mapping[Key, DayPrices] = {
            key: answers[option.symbol] for key, option in chosen.items()
        }
        interest = {key: answers[interest_symbol(option)] for key, option in chosen.items()}
        return flows.build(underlying, day, expiry, spot, chosen, prices, interest, until=until)

    def index_prices(self, underlying: Underlying, day: date) -> DayPrices:
        """The minutes of a crypto index, asked from Delta. Raises HistoryError."""
        source = self._delta
        return source.fetch(source.underlying_symbol(underlying), day, day, None)[day]

    def _listed(self, underlying: Underlying, expiry: date) -> list[Option]:
        key = (underlying, expiry)
        with self._lock:
            saved = self._contracts.get(key)
        if saved is None or time.monotonic() - saved[0] > _CONTRACTS_FOR:
            saved = (time.monotonic(), self._delta.contracts(underlying, expiry, monthly=False))
            with self._lock:
                self._contracts[key] = saved
        return saved[1]


def why_missing(underlying: Underlying) -> str:
    if underlying.market == Market.CRYPTO:
        return "Delta has no open interest for this expiry yet"
    return "No option chain was recorded today. That needs a Fyers login before the market opens"
