"""Live option chains for the strategy builder.

They are what the exchange shows at this moment, with what buyers and sellers offer. An answer
is shared by everyone who looks at the same expiry and is kept for a few seconds, so an open
page costs the same few calls however many legs it has.
"""

import logging
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import Any

import httpx
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from trading.autorun.prices import NoPrices
from trading.backtest.definition import Underlying
from trading.backtest.history import Option, to_minute
from trading.backtest.sources import INDIA_INDEX_KEYS
from trading.core.config import IST
from trading.fyers import connection
from trading.fyers.connection import PLANS, Login
from trading.fyers.rest import FyersError, FyersRest
from trading.instruments.models import (
    Broker,
    BrokerSymbol,
    ContractSpec,
    Instrument,
    Kind,
    LinkStatus,
    Market,
)
from trading.market_data.calendar import LAST_CLOSE, is_open
from trading.orders.venues import DELTA_LIVE

log = logging.getLogger(__name__)

_CONTRACTS_FOR = 60.0  # seconds. New strikes are added a few times a day.
_FEES_FOR = 6 * 3600.0
_DELTA_FOR = 1.5
# A page asks for one or two chains each time. The standard plan allows 4,500 calls a day, and
# prices for running strategies and the recorded chains need most of them.
_FYERS_FOR = {"standard": 10.0, "prime": 3.0}
_CLOSED_FOR = 60.0  # nothing changes while the exchange is closed
_FYERS_BATCH = 50
_USUAL_FEE, _USUAL_CAP = 0.0001, 0.035  # Delta's options on 23 December 2026

type Key = tuple[float, str]  # strike, and CE or PE


@dataclass(frozen=True, slots=True)
class Listed:
    """A contract that can be traded now."""

    id: int
    symbol: str
    option: Option


@dataclass(frozen=True, slots=True)
class Quote:
    price: float  # Delta's mark, or the last trade in India
    bid: float | None = None
    ask: float | None = None
    interest: float | None = None  # open interest in units of the underlying
    interest_change: float | None = None  # today

    def entry(self, bought: bool) -> float:
        """What an order would pay or get now. Without an offer, the price is the best guess."""
        return (self.ask if bought else self.bid) or self.price


@dataclass(frozen=True, slots=True)
class Board:
    """One expiry at this moment."""

    underlying: Underlying
    expiry: date
    spot: float
    change_pct: float | None  # since the last close, or in 24 hours for crypto
    listed: dict[Key, Listed]
    quotes: dict[Key, Quote]


class LiveMarket:
    """Safe to use from several threads. If two need the same chain, one waits for the other."""

    def __init__(
        self,
        engine: Engine,
        client: httpx.Client,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self._client = client
        self._rest = FyersRest(engine, client)
        self._clock = clock
        self._lock = threading.Lock()
        self._busy: defaultdict[Any, threading.Lock] = defaultdict(threading.Lock)
        self._saved: dict[Any, tuple[float, Any]] = {}  # until when, and what

    def _keep[T](self, key: Any, seconds: float, ask: Callable[[], T]) -> T:
        with self._lock:
            busy = self._busy[key]
        with busy:
            with self._lock:
                saved = self._saved.get(key)
            if saved is not None and time.monotonic() < saved[0]:
                found: T = saved[1]
                return found
            found = ask()
            with self._lock:
                now = time.monotonic()
                self._saved = {name: item for name, item in self._saved.items() if item[0] > now}
                self._saved[key] = (now + seconds, found)
            return found

    # Contracts

    def is_open(self, underlying: Underlying) -> bool:
        return underlying.market == Market.CRYPTO or is_open(self._clock(), LAST_CLOSE)

    def refresh_seconds(self, underlying: Underlying) -> float:
        """How soon there can be something new."""
        if underlying.market == Market.CRYPTO:
            return _DELTA_FOR
        if not self.is_open(underlying):
            return _CLOSED_FOR
        with Session(self._engine) as session:
            saved = connection.get(session)
        return _FYERS_FOR.get(saved.plan if saved else "standard", _FYERS_FOR["standard"])

    def expiries(self, underlying: Underlying) -> list[date]:
        return sorted(self._contracts(underlying))

    def _contracts(self, underlying: Underlying) -> dict[date, dict[Key, Listed]]:
        found = self._keep(
            ("contracts", underlying), _CONTRACTS_FOR, lambda: self._read_contracts(underlying)
        )
        now = to_minute(self._clock())
        return {
            expiry: listed
            for expiry, listed in found.items()
            if next(iter(listed.values())).option.expires_at > now
        }

    def _read_contracts(self, underlying: Underlying) -> dict[date, dict[Key, Listed]]:
        crypto = underlying.market == Market.CRYPTO
        with Session(self._engine) as session:
            rows = session.execute(
                select(Instrument, ContractSpec, BrokerSymbol.symbol)
                .join(ContractSpec, ContractSpec.instrument_id == Instrument.id)
                .join(BrokerSymbol, BrokerSymbol.instrument_id == Instrument.id)
                .where(
                    Instrument.market == underlying.market,
                    Instrument.underlying == underlying,
                    Instrument.kind == Kind.OPTION,
                    Instrument.is_active,
                    Instrument.expires_at > self._clock(),
                    ContractSpec.valid_to.is_(None),
                    BrokerSymbol.broker == (Broker.DELTA if crypto else Broker.FYERS),
                    BrokerSymbol.status == LinkStatus.OK,
                )
            ).tuples()
            found: dict[date, dict[Key, Listed]] = defaultdict(dict)
            for item, spec, symbol in rows:
                if item.expiry is None or item.strike is None or item.expires_at is None:
                    continue
                option = Option(
                    symbol=symbol,
                    underlying=underlying,
                    expiry=item.expiry,
                    expires_at=to_minute(item.expires_at),
                    strike=float(item.strike),
                    kind=str(item.option_type),
                    size=float(spec.lot_size * spec.contract_value),
                    fee_rate=_USUAL_FEE,
                    fee_cap=_USUAL_CAP,
                )
                found[item.expiry][option.strike, option.kind] = Listed(item.id, symbol, option)
        return dict(found)

    # Prices

    def board(self, underlying: Underlying, expiry: date, held: Iterable[Key] = ()) -> Board | None:
        """One expiry, or None if it is not listed. `held` are strikes that must have a price,
        however far they are from the money. Raises NoPrices."""
        listed = self._contracts(underlying).get(expiry)
        if listed is None:
            return None
        seconds = self.refresh_seconds(underlying)
        if underlying.market == Market.CRYPTO:
            board = self._keep(
                (underlying, expiry), seconds, lambda: self._delta(underlying, expiry, listed)
            )
            rate, cap = self._keep(
                ("fees", underlying), _FEES_FOR, lambda: self._delta_fees(listed)
            )
            charged = {
                key: replace(item, option=replace(item.option, fee_rate=rate, fee_cap=cap))
                for key, item in board.listed.items()
            }
            return replace(board, listed=charged)
        board = self._keep(
            (underlying, expiry), seconds, lambda: self._fyers(underlying, expiry, listed)
        )
        missing = sorted(key for key in held if key in listed and key not in board.quotes)
        if missing:
            more = self._keep(
                (underlying, expiry, tuple(missing)),
                seconds,
                lambda: self._fyers_quotes(listed, missing),
            )
            board = replace(board, quotes=board.quotes | more)
        return board

    def _ask_delta(self, path: str, query: dict[str, str] | None = None) -> Any:
        try:
            response = self._client.get(f"{DELTA_LIVE}{path}", params=query, timeout=10)
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise NoPrices(f"Delta did not answer ({type(exc).__name__}).") from exc
        if response.status_code != 200 or not isinstance(body, dict) or not body.get("success"):
            raise NoPrices(f"Delta answered with an error ({response.status_code}).")
        return body["result"]

    def _delta(self, underlying: Underlying, expiry: date, listed: dict[Key, Listed]) -> Board:
        rows = self._ask_delta(
            "/v2/tickers",
            {
                "contract_types": "call_options,put_options",
                "underlying_asset_symbols": str(underlying),
                "expiry_date": f"{expiry:%d-%m-%Y}",
            },
        )
        by_symbol = {item.symbol: key for key, item in listed.items()}
        quotes, spot = {}, None
        for row in rows:
            key = by_symbol.get(str(row.get("symbol")))
            price = _positive(row.get("mark_price"))
            if key is None or price is None or row.get("product_trading_status") != "operational":
                continue
            spot = spot or _positive(row.get("spot_price"))
            offers = row.get("quotes") or {}
            quotes[key] = Quote(
                price=price,
                bid=_positive(offers.get("best_bid")),
                ask=_positive(offers.get("best_ask")),
                interest=float(row.get("oi") or 0),
            )
        if spot is None:
            raise NoPrices(f"Delta has no {underlying} options for {expiry:%d %b %Y} just now.")
        change = self._keep(("change", underlying), 10, lambda: self._delta_change(underlying))
        return Board(underlying, expiry, spot, change, listed, quotes)

    def _delta_change(self, underlying: Underlying) -> float | None:
        try:
            return float(self._ask_delta(f"/v2/tickers/{underlying}USD")["mark_change_24h"])
        except (NoPrices, KeyError, TypeError, ValueError):
            return None  # only shown, so do without

    def _delta_fees(self, listed: dict[Key, Listed]) -> tuple[float, float]:
        symbol = next(iter(listed.values())).symbol
        try:
            row = self._ask_delta(f"/v2/products/{symbol}")
            cap = row["product_specs"]["premium_commission_rate"]
            return float(row["taker_commission_rate"]), float(cap)
        except (NoPrices, KeyError, TypeError, ValueError):
            log.warning("no fee for %s, so the usual one is used", symbol)
            return _USUAL_FEE, _USUAL_CAP

    def _login(self) -> Login:
        with Session(self._engine) as session:
            login = connection.current_login(session, self._clock())
        if login is None:
            raise NoPrices("Connect Fyers on the Market data page to see live prices.")
        return login

    def _index(self, underlying: Underlying) -> str:
        with Session(self._engine) as session:
            symbol = session.scalar(
                select(BrokerSymbol.symbol)
                .join(Instrument, Instrument.id == BrokerSymbol.instrument_id)
                .where(
                    BrokerSymbol.broker == Broker.FYERS,
                    Instrument.key == INDIA_INDEX_KEYS[underlying],
                )
            )
        if symbol is None:
            raise NoPrices(f"{underlying} is not in the contract list yet.")
        return symbol

    def _fyers(self, underlying: Underlying, expiry: date, listed: dict[Key, Listed]) -> Board:
        login, index = self._login(), self._index(underlying)
        try:
            # Fyers names an expiry by a number that only a chain tells.
            named = ("names", underlying, self._clock().astimezone(IST).date())
            names = self._keep(
                named, 3600, lambda: _expiry_names(self._rest.option_chain(login, index))
            )
            if expiry not in names:
                raise NoPrices(f"Fyers has no {underlying} options for {expiry:%d %b %Y}.")
            chain = self._rest.option_chain(login, index, names[expiry])
        except FyersError as exc:
            raise NoPrices(f"Fyers: {exc}.") from exc
        by_symbol = {item.symbol: key for key, item in listed.items()}
        quotes, spot, change = {}, None, None
        for row in chain["optionsChain"]:
            if not row.get("option_type"):
                spot, change = _positive(row.get("ltp")), row.get("ltpchp")
            elif (key := by_symbol.get(str(row.get("symbol")))) is not None:
                bid, ask = _positive(row.get("bid")), _positive(row.get("ask"))
                price = _positive(row.get("ltp"))
                if not row.get("volume") and bid and ask:
                    price = (bid + ask) / 2  # the last trade was on another day
                if price is not None:
                    interest, moved = row.get("oi"), row.get("oich")
                    quotes[key] = Quote(
                        price,
                        bid,
                        ask,
                        float(interest) if interest is not None else None,
                        float(moved) if moved is not None else None,
                    )
        if spot is None:
            raise NoPrices(f"Fyers has no {underlying} price just now.")
        moved_pct = float(change) if change is not None else None
        return Board(underlying, expiry, spot, moved_pct, listed, quotes)

    def _fyers_quotes(self, listed: dict[Key, Listed], keys: list[Key]) -> dict[Key, Quote]:
        """Those far from the money, which a chain leaves out."""
        login, found = self._login(), {}
        try:
            for start in range(0, len(keys), _FYERS_BATCH):
                part = {listed[key].symbol: key for key in keys[start : start + _FYERS_BATCH]}
                for symbol, row in self._rest.quotes(login, list(part)).items():
                    bid, ask = _positive(row.get("bid")), _positive(row.get("ask"))
                    price = _positive(row.get("lp"))
                    if not row.get("volume") and bid and ask:
                        price = (bid + ask) / 2
                    if price is not None and symbol in part:
                        found[part[symbol]] = Quote(price, bid, ask)
        except FyersError as exc:
            raise NoPrices(f"Fyers: {exc}.") from exc
        return found


def _positive(value: Any) -> float | None:
    number = float(value or 0)
    return number if number > 0 else None


def _expiry_names(chain: dict[str, Any]) -> dict[date, str]:
    names = {}
    for item in chain.get("expiryData") or []:
        try:
            day = datetime.strptime(str(item["date"]), "%d-%m-%Y").date()  # noqa: DTZ007
        except ValueError:
            continue
        names[day] = str(item["expiry"])
    return names


assert _FYERS_FOR.keys() == PLANS.keys()
