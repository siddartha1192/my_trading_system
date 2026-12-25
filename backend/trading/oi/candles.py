"""The price of the index itself, minute by minute, for the chart above the open interest.

The recorded option chains hold one price every three minutes. Candles drawn from those would
have invented highs and lows, so this reads the real minutes: for India from the live feed and
the broker's record, and for crypto from Delta.
"""

import contextlib
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy import Double, Engine, cast, select
from sqlalchemy.orm import Session

from trading.backtest.definition import INDIA_CLOSES, INDIA_OPENS, Underlying
from trading.backtest.history import DayPrices, HistoryError, from_minute, midnight, to_minute
from trading.backtest.sources import INDIA_INDEX_KEYS
from trading.core.config import IST
from trading.instruments.models import Broker, BrokerSymbol, Instrument, Market
from trading.market_data import live_quotes
from trading.market_data.calendar import is_open, last_trading_day
from trading.market_data.models import Candle

type Row = tuple[float, float, float, float]  # open, high, low, close
type Past = Callable[[Underlying, date], DayPrices]

OPENS = INDIA_OPENS.hour * 60 + INDIA_OPENS.minute
CLOSES = INDIA_CLOSES.hour * 60 + INDIA_CLOSES.minute
_ALL_DAY = 24 * 60
_LATE = 2  # minutes until the candle of a minute is surely saved
_KEPT = 4.0  # seconds. Several open pages then cost Delta one call.


@dataclass(frozen=True, slots=True)
class Minutes:
    """One day of real prices. Minutes count from midnight in India."""

    day: date
    opens: int
    closes: int
    rows: dict[int, Row]
    missing: int  # minutes that are over and have no price
    is_open: bool = False
    instrument_id: int | None = None  # with this, missing minutes can be downloaded
    before: tuple[date, float] | None = None  # the last price of the trading day before
    problem: str | None = None


@dataclass(slots=True)
class _Kept:
    lock: threading.Lock = field(default_factory=threading.Lock)
    at: float = float("-inf")
    day: date | None = None
    rows: dict[int, Row] = field(default_factory=dict)


class CandleBook:
    """Safe to use from several threads. `past` gives what is saved of a day that is over."""

    def __init__(self, engine: Engine, past: Past, today: Past) -> None:
        self._engine = engine
        self._past = past
        self._today = today  # asks Delta
        self._kept = {name: _Kept() for name in Underlying if name.market == Market.CRYPTO}

    def read(self, underlying: Underlying, day: date | None, now: datetime) -> Minutes:
        local = now.astimezone(IST)
        day = day or local.date()
        minute = to_minute(now) - midnight(day)
        if underlying.market == Market.CRYPTO:
            return self._crypto(underlying, day, minute)
        return self._india(underlying, day, minute, now)

    def _crypto(self, underlying: Underlying, day: date, minute: int) -> Minutes:
        live, problem = minute < _ALL_DAY, None
        rows: dict[int, Row] = {}
        try:
            rows = (
                self._from_delta(underlying, day)
                if live
                else _rows(self._past(underlying, day), 0, _ALL_DAY)
            )
        except HistoryError as exc:
            problem = str(exc)
        # Delta also answers for minutes that are still to come, with the price of now.
        rows = {when: row for when, row in rows.items() if when <= minute}
        return Minutes(
            day, 0, _ALL_DAY, rows, _missing(rows, 0, min(minute - _LATE, _ALL_DAY)),
            is_open=live, problem=problem,
        )  # fmt: skip

    def _from_delta(self, underlying: Underlying, day: date) -> dict[int, Row]:
        kept = self._kept[underlying]
        with kept.lock:
            if kept.day != day or time.monotonic() - kept.at > _KEPT:
                kept.rows = _rows(self._today(underlying, day), 0, _ALL_DAY)
                kept.day, kept.at = day, time.monotonic()
            return kept.rows

    def _india(self, underlying: Underlying, day: date, minute: int, now: datetime) -> Minutes:
        with Session(self._engine) as session:
            found = session.execute(
                select(Instrument.id, BrokerSymbol.symbol)
                .outerjoin(
                    BrokerSymbol,
                    (BrokerSymbol.instrument_id == Instrument.id)
                    & (BrokerSymbol.broker == Broker.FYERS),
                )
                .where(Instrument.key == INDIA_INDEX_KEYS[underlying])
            ).first()
            number, symbol = found if found else (None, None)
            rows = self._saved(session, underlying, number, day, minute)
            eve = last_trading_day(day)
            earlier = self._saved(session, underlying, number, eve, _ALL_DAY)
        trading = 0 <= minute < _ALL_DAY and is_open(now)
        if trading and symbol:
            _add_price(rows, minute, self._price(symbol, now))
        return Minutes(
            day,
            OPENS,
            CLOSES,
            rows,
            _missing(rows, OPENS, min(minute - _LATE, CLOSES)),
            is_open=trading,
            instrument_id=number if symbol else None,
            # A day that broke off early would give a wrong comparison.
            before=(eve, earlier[CLOSES - 1][3]) if CLOSES - 1 in earlier else None,
        )

    def _saved(
        self, session: Session, underlying: Underlying, number: int | None, day: date, minute: int
    ) -> dict[int, Row]:
        rows: dict[int, Row] = {}
        start = midnight(day)
        if number is not None:
            columns = (cast(item, Double) for item in (Candle.open, Candle.high, Candle.low))
            found = session.execute(
                select(Candle.ts, *columns, cast(Candle.close, Double)).where(
                    Candle.instrument_id == number,
                    Candle.ts >= from_minute(start + OPENS),
                    Candle.ts < from_minute(start + CLOSES),
                )
            ).all()
            rows = {to_minute(row[0]) - start: (row[1], row[2], row[3], row[4]) for row in found}
        if minute >= _ALL_DAY and len(rows) < CLOSES - OPENS:
            with contextlib.suppress(HistoryError):  # what a backtest has downloaded, if any
                rows = _rows(self._past(underlying, day), OPENS, CLOSES) | rows
        return dict(sorted(rows.items()))

    def _price(self, symbol: str, now: datetime) -> float | None:
        """From the live feed, which costs no calls. None unless it can be relied on."""
        quote = live_quotes.read(self._engine, [symbol], now).quotes.get(symbol)
        return float(quote["lp"]) if quote and quote.get("lp") else None


def _add_price(rows: dict[int, Row], minute: int, price: float | None) -> None:
    """The minute that is not over yet. All that is known of it is the price of now."""
    if price is not None and minute not in rows:
        rows[minute] = (price, price, price, price)


def _rows(prices: DayPrices, first: int, end: int) -> dict[int, Row]:
    return {minute: row for minute, row in prices.candles(0).items() if first <= minute < end}


def _missing(rows: dict[int, Row], first: int, end: int) -> int:
    return sum(minute not in rows for minute in range(first, end))
