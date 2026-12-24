"""Live option prices for running strategies.

They are of the same kind as the backtest's past prices: Delta's mark price for crypto, and
the last traded price for India. Orders still fill at what buyers and sellers offer.
"""

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Protocol

import httpx
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from trading.backtest.definition import Underlying
from trading.backtest.sources import INDIA_INDEX_KEYS
from trading.core.config import IST
from trading.fyers import connection
from trading.fyers.rest import FyersError, FyersRest
from trading.instruments.models import Broker, BrokerSymbol, Instrument, Kind, LinkStatus, Market
from trading.market_data import live_quotes
from trading.orders.venues import DELTA_LIVE

_FYERS_BATCH = 50
_MOST_WATCHED = 50  # whoever asks for more at once is choosing an option, not watching one
_FYERS_REMEMBER = 3.0  # seconds
_FYERS_IN_USE = 10.0  # seconds. What was wanted this recently is asked for along with the rest.


class NoPrices(Exception):
    """Prices could not be had just now. Safe to show to the user."""


@dataclass(frozen=True, slots=True)
class LiveOption:
    symbol: str
    underlying: Underlying
    kind: str  # CE or PE
    strike: float
    expiry: date


@dataclass(frozen=True, slots=True)
class Chain:
    """The options of one expiry that can be traded now."""

    spot: float
    options: tuple[LiveOption, ...]


class LivePrices(Protocol):
    def expiries(self, underlying: Underlying, first: date) -> list[date]:
        """Listed expiries from a day on. Only asked for India."""

    def chain(self, underlying: Underlying, expiry: date) -> Chain: ...

    def prices(self, options: Sequence[LiveOption]) -> dict[str, float]:
        """Prices by symbol. Options without one are left out."""


class DeltaPrices:
    """Public data. One call returns every option of an expiry, so strategies share it."""

    def __init__(self, client: httpx.Client, remember: float = 1.0) -> None:
        self._client = client
        self._remember = remember
        self._saved: dict[tuple[Underlying, date], tuple[float, Chain, dict[str, float]]] = {}

    def expiries(self, underlying: Underlying, first: date) -> list[date]:
        raise NotImplementedError

    def chain(self, underlying: Underlying, expiry: date) -> Chain:
        return self._ask(underlying, expiry)[0]

    def prices(self, options: Sequence[LiveOption]) -> dict[str, float]:
        found: dict[str, float] = {}
        for underlying, expiry in {(option.underlying, option.expiry) for option in options}:
            found |= self._ask(underlying, expiry)[1]
        wanted = {option.symbol for option in options}
        return {symbol: price for symbol, price in found.items() if symbol in wanted}

    def _ask(self, underlying: Underlying, expiry: date) -> tuple[Chain, dict[str, float]]:
        now = time.monotonic()
        saved = self._saved.get((underlying, expiry))
        if saved is not None and now - saved[0] < self._remember:
            return saved[1], saved[2]
        query = {
            "contract_types": "call_options,put_options",
            "underlying_asset_symbols": str(underlying),
            "expiry_date": f"{expiry:%d-%m-%Y}",
        }
        try:
            response = self._client.get(f"{DELTA_LIVE}/v2/tickers", params=query, timeout=10)
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise NoPrices(f"Delta did not answer ({type(exc).__name__})") from exc
        if response.status_code != 200 or not isinstance(body, dict) or not body.get("success"):
            raise NoPrices(f"Delta answered with an error ({response.status_code})")
        rows = [
            row
            for row in body["result"]
            if row.get("product_trading_status") == "operational" and row.get("mark_price")
        ]
        if not rows:
            raise NoPrices(f"Delta lists no {underlying} options for {expiry:%d %b %Y}")
        options = tuple(_delta_option(row, underlying, expiry) for row in rows)
        marks = {str(row["symbol"]): float(row["mark_price"]) for row in rows}
        chain = Chain(float(rows[0]["spot_price"]), options)
        self._saved = {key: item for key, item in self._saved.items() if now - item[0] < 60}
        self._saved[underlying, expiry] = (time.monotonic(), chain, marks)
        return chain, marks


def _delta_option(row: dict[str, Any], underlying: Underlying, expiry: date) -> LiveOption:
    return LiveOption(
        symbol=str(row["symbol"]),
        underlying=underlying,
        kind="CE" if row["contract_type"] == "call_options" else "PE",
        strike=float(row["strike_price"]),
        expiry=expiry,
    )


class FyersPrices:
    """Prices from the user's Fyers login."""

    def __init__(
        self,
        engine: Engine,
        client: httpx.Client,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self._rest = FyersRest(engine, client)
        self._clock = clock
        self._saved: dict[str, tuple[float, float | None]] = {}  # when it was asked, and price
        self._wanted: dict[str, float] = {}  # when each symbol was last needed

    def _quotes(self, symbols: Sequence[str]) -> dict[str, float]:
        """From the live feed if it has them, which costs no calls. Otherwise one call for
        everything that is being watched, however many strategies watch it.

        Fyers limits calls by the minute and by the day, and one can ask for 50 symbols. So
        answers are used for a while, and what other strategies need is asked for with them.
        """
        now = time.monotonic()
        self._saved = {
            name: item for name, item in self._saved.items() if now - item[0] < _FYERS_REMEMBER
        }
        self._wanted = {
            name: at for name, at in self._wanted.items() if now - at < _FYERS_IN_USE
        } | dict.fromkeys(symbols, now)
        streamed = live_quotes.read(
            self._engine, symbols, self._clock(), watch=len(symbols) <= _MOST_WATCHED
        ).quotes
        prices = {name: _fyers_price(quote) for name, quote in streamed.items()}
        left = set(symbols) - prices.keys()
        if missing := sorted(left - self._saved.keys()):
            spare = -len(missing) % _FYERS_BATCH  # places left in the last call
            others = sorted(self._wanted.keys() - set(missing))
            asked = missing + others[:spare]
            found, at = self._ask(asked), time.monotonic()
            self._saved |= {name: (at, found.get(name)) for name in asked}
        prices |= {name: self._saved[name][1] for name in left}
        return {name: price for name, price in prices.items() if price is not None}

    def _ask(self, symbols: Sequence[str]) -> dict[str, float]:
        with Session(self._engine) as session:
            login = connection.current_login(session, self._clock())
        if login is None:
            raise NoPrices("Connect Fyers on the Market data page")
        found: dict[str, float] = {}
        try:
            for start in range(0, len(symbols), _FYERS_BATCH):
                part = symbols[start : start + _FYERS_BATCH]
                quotes = self._rest.quotes(login, part)
                live_quotes.confirm(self._engine, quotes, self._clock())
                for symbol, quote in quotes.items():
                    if (price := _fyers_price(quote)) is not None:
                        found[symbol] = price
        except FyersError as exc:
            raise NoPrices(f"Fyers: {exc}") from exc
        return found

    def _listed(self, underlying: Underlying) -> list[tuple[Instrument, str]]:
        today = self._clock().astimezone(IST).date()
        with Session(self._engine) as session:
            return list(
                session.execute(
                    select(Instrument, BrokerSymbol.symbol)
                    .join(BrokerSymbol, BrokerSymbol.instrument_id == Instrument.id)
                    .where(
                        Instrument.underlying == underlying,
                        Instrument.kind == Kind.OPTION,
                        Instrument.expiry >= today,
                        Instrument.is_active,
                        BrokerSymbol.broker == Broker.FYERS,
                        BrokerSymbol.status == LinkStatus.OK,
                    )
                ).tuples()
            )

    def expiries(self, underlying: Underlying, first: date) -> list[date]:
        found = {instrument.expiry for instrument, _ in self._listed(underlying)}
        return sorted(day for day in found if day is not None and day >= first)

    def chain(self, underlying: Underlying, expiry: date) -> Chain:
        with Session(self._engine) as session:
            index = session.scalar(
                select(BrokerSymbol.symbol)
                .join(Instrument, Instrument.id == BrokerSymbol.instrument_id)
                .where(
                    BrokerSymbol.broker == Broker.FYERS,
                    Instrument.key == INDIA_INDEX_KEYS[underlying],
                )
            )
        if index is None:
            raise NoPrices(f"{underlying} is not in the contract list yet")
        if (spot := self._quotes([index]).get(index)) is None:
            raise NoPrices(f"No {underlying} price")
        return Chain(
            spot,
            tuple(
                LiveOption(
                    symbol,
                    underlying,
                    str(instrument.option_type),
                    float(instrument.strike),
                    expiry,
                )
                for instrument, symbol in self._listed(underlying)
                if instrument.expiry == expiry and instrument.strike is not None
            ),
        )

    def prices(self, options: Sequence[LiveOption]) -> dict[str, float]:
        return self._quotes([option.symbol for option in options])


def _fyers_price(quote: dict[str, Any]) -> float | None:
    """The last trade. Where there was none today, the middle of what is offered."""
    last, bid, ask = (float(quote.get(name) or 0) for name in ("lp", "bid", "ask"))
    if quote.get("volume") == 0 and bid > 0 and ask > 0:
        return (bid + ask) / 2
    return last if last > 0 else None


class Prices:
    """Picks the source for an underlying."""

    def __init__(self, engine: Engine, client: httpx.Client) -> None:
        self._delta = DeltaPrices(client)
        self._fyers = FyersPrices(engine, client)

    def __call__(self, underlying: Underlying) -> LivePrices:
        return self._delta if underlying.market == Market.CRYPTO else self._fyers
