import threading
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from trading.backtest.terms import india_exercise_tax
from trading.core.config import IST
from trading.fyers import connection
from trading.fyers.rest import FyersError, FyersRest
from trading.instruments.models import Broker, BrokerSymbol, Instrument, Kind
from trading.market_data import live_quotes
from trading.market_data.calendar import CLOSE
from trading.orders.broker import Book, BrokerDown, Level, Mark, NoPrice, Terms
from trading.orders.contracts import Contract

DELTA_LIVE = "https://api.india.delta.exchange"
DELTA_TESTNET = "https://cdn-ind.testnet.deltaex.org"
_GST = Decimal("1.18")
_PAISE = Decimal("0.01")


class _Remembered[T]:
    """Keeps recent answers, so that one decision does not ask the same thing repeatedly."""

    def __init__(self, seconds: float) -> None:
        self._seconds = seconds
        self._saved: dict[int, tuple[float, T]] = {}
        self._lock = threading.Lock()

    def get(self, key: int, ask: Callable[[], T]) -> T:
        now = time.monotonic()
        with self._lock:
            saved = self._saved.get(key)
        if saved is not None and now - saved[0] < self._seconds:
            return saved[1]
        value = ask()
        with self._lock:
            self._saved[key] = (time.monotonic(), value)
        return value


class DeltaVenue:
    """Delta Exchange India's public data, from the live exchange or its testnet."""

    def __init__(self, client: httpx.Client, address: str = DELTA_LIVE) -> None:
        self._client = client
        self._address = address
        self._products = _Remembered[dict[str, Any] | None](600)
        self._tickers = _Remembered[dict[str, Any]](20)

    def _get(self, path: str) -> Any:
        """Return the result, or None if there is no such thing."""
        try:
            response = self._client.get(f"{self._address}{path}", timeout=10)
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise BrokerDown(f"Delta did not answer ({type(exc).__name__})") from exc
        if response.status_code == 404:
            return None
        if response.status_code != 200 or not isinstance(body, dict) or not body.get("success"):
            raise BrokerDown(f"Delta answered with an error ({response.status_code})")
        return body["result"]

    def product(self, contract: Contract) -> dict[str, Any] | None:
        return self._products.get(contract.id, lambda: self._get(f"/v2/products/{contract.symbol}"))

    def _ticker(self, contract: Contract) -> dict[str, Any]:
        return self._tickers.get(
            contract.id, lambda: self._get(f"/v2/tickers/{contract.symbol}") or {}
        )

    def terms(self, contract: Contract) -> Terms:
        product = self.product(contract)
        if product is None:
            return Terms(contract.lot, contract.tick, contract.multiplier, "Not listed there")
        specs = product.get("product_specs") or {}
        blocked = None
        if product["state"] != "live" or product["trading_status"] != "operational":
            blocked = f"Not trading normally ({product['trading_status']})"
        elif specs.get("only_reduce_only_orders_allowed"):
            blocked = "Only closing orders are allowed"
        elif product.get("notional_type") != "vanilla":
            blocked = "Its value is worked out in a way we do not support"
        band = self._ticker(contract).get("price_band") or {}
        low, high = band.get("lower_limit"), band.get("upper_limit")
        limit = product.get("position_size_limit")
        return Terms(
            lot=Decimal(1),
            tick=Decimal(product["tick_size"]),
            multiplier=Decimal(product["contract_value"]),
            blocked=blocked,
            max_position=Decimal(limit) if limit else None,
            lowest_price=Decimal(low) if low else None,
            highest_price=Decimal(high) if high else None,
        )

    def book(self, contract: Contract) -> Book:
        try:
            result = self._get(f"/v2/l2orderbook/{contract.symbol}?depth=20")
        except BrokerDown as exc:
            raise NoPrice(str(exc)) from exc
        if result is None:
            raise NoPrice("Not listed there")
        return Book(
            bids=_levels(result.get("buy"), "size"),
            asks=_levels(result.get("sell"), "size"),
            at=datetime.fromtimestamp(result["last_updated_at"] / 1_000_000, UTC),
        )

    def marks(self, contracts: Sequence[Contract]) -> dict[int, Mark]:
        # The ticker's own time does not change with its price, so it cannot show that a
        # price is old. The order book's time can.
        marks = {}
        spots: dict[str, Decimal | None] = {}
        for contract in contracts:
            try:
                book = self.book(contract)
            except NoPrice:
                continue
            if (price := book.middle) is None:
                continue
            if contract.is_option and contract.underlying not in spots:
                spots[contract.underlying] = self._spot(contract)
            spot = spots[contract.underlying] if contract.is_option else price
            marks[contract.id] = Mark(price, book.at, spot)
        return marks

    def _spot(self, contract: Contract) -> Decimal | None:
        try:
            ticker = self._get(f"/v2/tickers/{contract.symbol}") or {}
        except BrokerDown:
            return None
        return Decimal(str(ticker["spot_price"])) if ticker.get("spot_price") else None

    def margin(self, legs: Sequence[tuple[Contract, Decimal]]) -> Decimal | None:
        return None  # it has no such question to ask

    def settlement_price(self, contract: Contract) -> Decimal | None:
        product = self._get(f"/v2/products/{contract.symbol}")
        price = (product or {}).get("settlement_price")
        return Decimal(price) if price else None

    def fee(self, contract: Contract, side: str, quantity: Decimal, price: Decimal) -> Decimal:
        product = self.product(contract) or {}
        size = quantity * contract.multiplier
        rate = Decimal(product.get("taker_commission_rate") or "0.0005")
        if not contract.is_option:
            return size * price * rate * _GST
        # Options are charged on the value of the underlying, up to a share of the premium.
        spot = Decimal(str(self._ticker(contract).get("spot_price") or contract.strike or price))
        cap = Decimal(str((product.get("product_specs") or {}).get("premium_commission_rate") or 1))
        return min(size * spot * rate, size * price * cap) * _GST

    def settlement_fee(self, contract: Contract, held: Decimal, price: Decimal) -> Decimal:
        """The same as for a trade, on the price of the underlying at expiry."""
        if not contract.is_option or contract.strike is None or price <= 0:
            return Decimal(0)
        product = self.product(contract) or {}
        size = abs(held) * contract.multiplier
        spot = contract.strike + (price if contract.option_type == "CE" else -price)
        rate = Decimal(product.get("taker_commission_rate") or "0.0005")
        cap = Decimal(str((product.get("product_specs") or {}).get("premium_commission_rate") or 1))
        return min(size * spot * rate, size * price * cap) * _GST


class FyersVenue:
    """Indian prices from the user's Fyers login."""

    def __init__(
        self,
        engine: Engine,
        client: httpx.Client,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self._rest = FyersRest(engine, client)
        self._clock = clock
        self._depths = _Remembered[tuple[dict[str, Any], datetime]](2)
        self._underlyings = _Remembered[tuple[int, str] | None](3600)

    def _login(self) -> connection.Login:
        with Session(self._engine) as session:
            login = connection.current_login(session, self._clock())
        if login is None:
            raise NoPrice("Connect Fyers to get prices")
        return login

    def _depth(self, contract: Contract) -> tuple[dict[str, Any], datetime]:
        return self._depths.get(contract.id, lambda: (self._ask_depth(contract), self._clock()))

    def _ask_depth(self, contract: Contract) -> dict[str, Any]:
        try:
            return self._rest.depth(self._login(), contract.symbol)
        except FyersError as exc:
            raise NoPrice(str(exc)) from exc

    def terms(self, contract: Contract) -> Terms:
        depth, _ = self._depth(contract)
        low, high = depth.get("lower_ckt"), depth.get("upper_ckt")
        return Terms(
            contract.lot,
            contract.tick,
            contract.multiplier,
            max_order=contract.max_order,
            lowest_price=Decimal(str(low)) if low else None,
            highest_price=Decimal(str(high)) if high else None,
        )

    def book(self, contract: Contract) -> Book:
        depth, at = self._depth(contract)
        return Book(
            bids=_levels(depth.get("bids"), "volume"),
            asks=_levels(depth.get("ask"), "volume"),
            at=at,
        )

    def marks(self, contracts: Sequence[Contract]) -> dict[int, Mark]:
        """Mid prices, from the live feed if it has them. The others are asked for, 50 to a
        call, with their underlyings in the same calls."""
        marks: dict[int, Mark] = {}
        names = {contract.id: self._spot_symbol(contract) for contract in contracts}
        symbols = [contract.symbol for contract in contracts]
        streamed = live_quotes.read(
            self._engine, symbols + [name for name in names.values() if name], self._clock()
        )
        left = []
        for contract in contracts:
            name = names[contract.id]
            is_complete = name is None or name in streamed.quotes
            mark = _mark(streamed.quotes, contract.symbol, name, streamed.at)
            if mark is not None and is_complete:
                marks[contract.id] = mark
            else:
                left.append(contract)
        if not left:
            return marks
        # Contracts on the same underlying are kept together, next to its own price.
        ordered = sorted(left, key=lambda contract: names[contract.id] or "")
        try:
            login = self._login()
            for start in range(0, len(ordered), 25):
                part = ordered[start : start + 25]
                symbols = [contract.symbol for contract in part]
                symbols += [name for contract in part if (name := names[contract.id])]
                quotes = self._rest.quotes(login, list(dict.fromkeys(symbols)))
                at = self._clock()
                live_quotes.confirm(self._engine, quotes, at)
                for contract in part:
                    mark = _mark(quotes, contract.symbol, names[contract.id], at)
                    if mark is not None:
                        marks[contract.id] = mark
        except (FyersError, NoPrice):
            pass  # those left out grow old, which the risk monitor reports
        return marks

    def margin(self, legs: Sequence[tuple[Contract, Decimal]]) -> Decimal | None:
        return None  # Fyers would count the real positions, which a paper account does not have

    def settlement_price(self, contract: Contract) -> Decimal | None:
        """Estimate it from the underlying's prices, so the broker's statement can differ a
        little."""
        if contract.expires_at is None or self._clock() < contract.expires_at + timedelta(
            minutes=10
        ):
            return None
        close = self._ended_at(contract)
        return intrinsic_value(contract, close) if close is not None and close > 0 else None

    def _spot_symbol(self, contract: Contract) -> str | None:
        if contract.kind in (Kind.EQUITY, Kind.INDEX):
            return contract.symbol
        found = self._underlyings.get(contract.id, lambda: self._underlying(contract))
        return found[1] if found else None

    def _underlying(self, contract: Contract) -> tuple[int, str] | None:
        with Session(self._engine) as session:
            found = session.execute(
                select(Instrument.id, BrokerSymbol.symbol)
                .join(Instrument, Instrument.id == BrokerSymbol.instrument_id)
                .where(
                    BrokerSymbol.broker == Broker.FYERS,
                    Instrument.underlying == contract.underlying,
                    Instrument.kind.in_([Kind.INDEX, Kind.EQUITY]),
                )
                .order_by(Instrument.kind.desc(), Instrument.exchange.desc())
                .limit(1)
            ).first()
        return found.tuple() if found else None

    def _ended_at(self, contract: Contract) -> Decimal | None:
        """The underlying's average from 15:00 to 15:30 on the contract's last day, as the
        exchange takes it. This can be asked days later, if the system was off."""
        found, day = self._underlying(contract), contract.expiry
        if found is None or day is None:
            return None
        try:
            rows = self._rest.minute_candles(self._login(), found[1], day, day)
        except (FyersError, NoPrice):
            return None
        end = datetime.combine(day, CLOSE, IST).timestamp()
        closes = [Decimal(str(row[4])) for row in rows if end - 1800 <= row[0] < end]
        return (sum(closes, Decimal(0)) / len(closes)).quantize(_PAISE) if closes else None

    def fee(self, contract: Contract, side: str, quantity: Decimal, price: Decimal) -> Decimal:
        return india_charges(contract, side, quantity * contract.multiplier * price)

    def settlement_fee(self, contract: Contract, held: Decimal, price: Decimal) -> Decimal:
        """Only the holder of an option that ends in the money pays, as a tax."""
        if held <= 0 or not contract.is_option or contract.expiry is None:
            return Decimal(0)
        value = float(held * contract.multiplier * price)
        return Decimal(str(india_exercise_tax(value, contract.expiry))).quantize(_PAISE)


def _mark(
    quotes: dict[str, dict[str, Any]], symbol: str, spot_symbol: str | None, at: datetime | None
) -> Mark | None:
    quote = quotes.get(symbol) or {}
    spot = (quotes.get(spot_symbol or "") or {}).get("lp")
    bid, ask = quote.get("bid") or 0, quote.get("ask") or 0
    price = (
        (Decimal(str(bid)) + Decimal(str(ask))) / 2
        if bid > 0 and ask > 0
        else Decimal(str(quote.get("lp") or 0))
    )
    if at is None or price <= 0:
        return None
    return Mark(price, at, Decimal(str(spot)) if spot else None)


def intrinsic_value(contract: Contract, underlying: Decimal) -> Decimal:
    if contract.strike is None:
        return underlying
    gain = (
        underlying - contract.strike
        if contract.option_type == "CE"
        else (contract.strike - underlying)
    )
    return max(gain, Decimal(0))


def india_charges(
    contract: Contract, side: str, value: Decimal, *, brokerage: Decimal | None = None
) -> Decimal:
    """Brokerage and taxes on one order. The brokerage is that of Fyers, unless given.

    From https://fyers.in/charges-list on 22 December 2026, and the same at the other
    brokers.
    """
    bse = contract.exchange in ("BSE", "BFO")
    percent = value / 100
    if brokerage is None:
        brokerage = fyers_brokerage(contract, value)
    if contract.is_option:
        exchange = percent * (Decimal("0.0325") if bse else Decimal("0.0355299"))
        clearing = percent * Decimal("0.009")
        tax = percent * Decimal("0.15") if side == "sell" else Decimal(0)
        stamp = Decimal("0.003")
    elif contract.kind == Kind.FUTURE:
        exchange = percent * Decimal("0.0018299")
        clearing = percent * Decimal("0.0005")
        tax = percent * Decimal("0.05") if side == "sell" else Decimal(0)
        stamp = Decimal("0.002")
    else:
        exchange = percent * (Decimal("0.00375") if bse else Decimal("0.0030699"))
        clearing = Decimal(0)
        if contract.is_intraday:
            tax = percent * Decimal("0.025") if side == "sell" else Decimal(0)
            stamp = Decimal("0.003")
        else:
            tax = percent * Decimal("0.1")
            stamp = Decimal("0.015")
    sebi = percent * Decimal("0.0001")
    duty = percent * stamp if side == "buy" else Decimal(0)
    total = (brokerage + exchange + clearing + sebi) * _GST + tax + duty
    return total.quantize(_PAISE)


def fyers_brokerage(contract: Contract, value: Decimal) -> Decimal:
    if contract.is_option:
        return Decimal(20)
    is_delivery = contract.kind == Kind.EQUITY and not contract.is_intraday
    percent = Decimal("0.3") if is_delivery else Decimal("0.03")
    return min(Decimal(20), value / 100 * percent)


def _levels(rows: Any, size: str) -> tuple[Level, ...]:
    levels = (Level(Decimal(str(row["price"])), Decimal(str(row[size]))) for row in rows or [])
    return tuple(level for level in levels if level.price > 0 and level.size > 0)
