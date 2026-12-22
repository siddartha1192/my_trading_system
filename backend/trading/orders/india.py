"""What the Indian brokers other than Fyers have in common.

Contracts carry the Fyers name, which the rest of the system uses. These brokers have their
own names for the same contracts, so names are translated here, on the way out and back.
"""

import contextlib
import logging
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol

import httpx
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, aliased

from trading.core.config import IST
from trading.instruments.models import Broker, BrokerSymbol, Instrument, Kind, LinkStatus
from trading.instruments.service import blocked_reason
from trading.orders.broker import BrokerDown, Mark, NoPrice, Terms
from trading.orders.contracts import Contract
from trading.orders.venues import FyersVenue, india_charges

log = logging.getLogger(__name__)

# An order book can lag a little behind an order it has just confirmed.
SHOWN_WITHIN = 20.0
_NAMES_LAST = 600.0


class Down(BrokerDown):
    """The question was refused before it was sent, so nothing can have happened."""


class Pace:
    """Keeps calls below a broker's limits, and stops them after it complained."""

    def __init__(self, broker: str, gap: float, per_minute: int) -> None:
        self._broker = broker
        self._gap = gap
        self._per_minute = per_minute
        self._calls: deque[float] = deque()
        self._paused_until = 0.0

    def wait(self) -> None:
        now = time.monotonic()
        while self._calls and now - self._calls[0] > 60:
            self._calls.popleft()
        if now < self._paused_until or len(self._calls) >= self._per_minute:
            raise Down(f"Waiting for {self._broker}'s limit on calls")
        if self._calls and (left := self._calls[-1] + self._gap - now) > 0:
            time.sleep(left)
        self._calls.append(time.monotonic())

    def pause(self, response: httpx.Response) -> None:
        try:
            seconds = float(response.headers.get("Retry-After") or 20)
        except ValueError:
            seconds = 20
        log.error("%s asked us to slow down for %s seconds", self._broker, seconds)
        self._paused_until = time.monotonic() + min(max(seconds, 1), 120)


@dataclass(frozen=True, slots=True)
class Name:
    symbol: str
    exchange: str
    token: str


class Names:
    """What a broker calls a contract, and which contract it means by a name."""

    def __init__(self, engine: Engine, broker: Broker, clock: Callable[[], datetime]) -> None:
        self._engine = engine
        self._broker = broker
        self._clock = clock
        self._saved: dict[int, tuple[float, Name | None, str | None]] = {}

    def look_up(self, instrument_id: int) -> tuple[Name | None, str | None]:
        """Its name, and why it must not be traded at this broker, if so."""
        now, saved = time.monotonic(), self._saved.get(instrument_id)
        if saved is None or now - saved[0] > _NAMES_LAST:
            with Session(self._engine) as session:
                instrument = session.get_one(Instrument, instrument_id)
                link = session.get(BrokerSymbol, (instrument_id, self._broker))
                blocked = blocked_reason(instrument, link, self._clock())
                name = Name(link.symbol, link.exchange, link.token) if link else None
            saved = (now, name, blocked)
            self._saved[instrument_id] = saved
        return saved[1], saved[2]

    def of(self, contract: Contract) -> Name:
        name, _ = self.look_up(contract.id)
        if name is None:
            raise Down(f"{contract.key} is not available at this broker")
        return name

    def ours(self, names: set[tuple[str, str]]) -> dict[tuple[str, str], str]:
        """Our symbols for a broker's (exchange, symbol) names. Unknown ones are left out."""
        if not names:
            return {}
        ours = aliased(BrokerSymbol)
        with Session(self._engine) as session:
            rows = session.execute(
                select(BrokerSymbol.exchange, BrokerSymbol.symbol, ours.symbol)
                .join(ours, ours.instrument_id == BrokerSymbol.instrument_id)
                .where(
                    BrokerSymbol.broker == self._broker,
                    BrokerSymbol.status != LinkStatus.CONFLICT,
                    ours.broker == Broker.FYERS,
                    BrokerSymbol.symbol.in_({symbol for _, symbol in names}),
                )
                # A name can be used again for a new contract. The newest one is meant.
                .order_by(BrokerSymbol.verified_at)
            ).tuples()
            found = {(exchange, symbol): fyers for exchange, symbol, fyers in rows}
        return {name: symbol for name, symbol in found.items() if name in names}


class OwnPrices(Protocol):
    """Prices from the broker itself, for when Fyers is not connected."""

    def depth(self, contract: Contract) -> dict[str, Any]:
        """The order book as Fyers gives it: bids, ask, lower_ckt, upper_ckt."""

    def last_prices(self, contracts: Sequence[Contract]) -> dict[int, Decimal]: ...

    def underlying_price(self, contract: Contract, index_id: int | None) -> Decimal | None: ...

    def margin(self, legs: Sequence[tuple[Contract, Decimal]]) -> Decimal | None: ...


class AccountVenue(FyersVenue):
    """Prices from Fyers if it is connected, and from the account's own broker if not, so
    that one missing login does not keep a position from being closed."""

    def __init__(
        self,
        engine: Engine,
        client: httpx.Client,
        clock: Callable[[], datetime],
        broker: OwnPrices,
        names: Names,
        charges: Callable[[Contract, Decimal], Decimal],
    ) -> None:
        super().__init__(engine, client, clock)
        self._broker = broker
        self._names = names
        self._charges = charges

    def terms(self, contract: Contract) -> Terms:
        _, blocked = self._names.look_up(contract.id)
        terms = super().terms(contract)
        return replace(terms, blocked=f"{blocked} at this broker") if blocked else terms

    def _ask_depth(self, contract: Contract) -> dict[str, Any]:
        try:
            return super()._ask_depth(contract)
        except NoPrice as exc:
            try:
                return self._broker.depth(contract)
            except BrokerDown as own:
                raise NoPrice(f"{exc}. {own}") from own

    def marks(self, contracts: Sequence[Contract]) -> dict[int, Mark]:
        marks = super().marks(contracts)
        if left := [contract for contract in contracts if contract.id not in marks]:
            try:
                prices = self._broker.last_prices(left)
            except BrokerDown:
                return marks  # those left out grow old, which the risk monitor reports
            at, spots = self._clock(), self._own_spots(left)
            marks |= {
                contract.id: Mark(prices[contract.id], at, spots.get(contract.underlying))
                for contract in left
                if contract.id in prices
            }
        return marks

    def _own_spots(self, contracts: Sequence[Contract]) -> dict[str, Decimal]:
        found = {}
        for contract in {c.underlying: c for c in contracts if c.kind != Kind.EQUITY}.values():
            index = self._underlying(contract)
            with contextlib.suppress(BrokerDown):  # then only its risk is not known
                price = self._broker.underlying_price(contract, index[0] if index else None)
                if price is not None:
                    found[contract.underlying] = price
        return found

    def margin(self, legs: Sequence[tuple[Contract, Decimal]]) -> Decimal | None:
        return self._broker.margin(legs)

    def _ended_at(self, contract: Contract) -> Decimal | None:
        price = super()._ended_at(contract)
        # The broker only knows the price of now, which is of no use on a later day.
        if price is None and contract.expiry == self._clock().astimezone(IST).date():
            index = self._underlying(contract)
            try:
                price = self._broker.underlying_price(contract, index[0] if index else None)
            except BrokerDown:
                return None
        return price

    def fee(self, contract: Contract, side: str, quantity: Decimal, price: Decimal) -> Decimal:
        value = quantity * contract.multiplier * price
        return india_charges(contract, side, value, brokerage=self._charges(contract, value))


def recent(confirmed: dict[str, tuple[float, str]], reference: str) -> str | None:
    """The number of an order that was confirmed moments ago."""
    at, number = confirmed.get(reference, (0.0, ""))
    return number if number and time.monotonic() - at < SHOWN_WITHIN else None
