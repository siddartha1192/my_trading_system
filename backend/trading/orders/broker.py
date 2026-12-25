"""What the order engine expects of a broker. Every broker is reached only through this."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from trading.orders.contracts import Contract
from trading.orders.models import OrderState


class Refused(Exception):
    """The broker definitely did not accept the order."""

    def __init__(self, message: str, *, can_retry: bool = False) -> None:
        super().__init__(message)
        self.can_retry = can_retry


class Unclear(Exception):
    """The order may or may not have been accepted. It must not simply be sent again."""


class BrokerDown(Exception):
    """A question got no usable answer. Nothing was changed by asking."""


class NoPrice(Exception):
    """There is no price we would trade on."""


@dataclass(frozen=True, slots=True)
class Terms:
    """The venue's own rules for a contract."""

    lot: Decimal
    tick: Decimal
    multiplier: Decimal
    blocked: str | None = None
    max_position: Decimal | None = None
    # Larger orders are sent in parts of this size.
    max_order: Decimal | None = None
    lowest_price: Decimal | None = None
    highest_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Level:
    price: Decimal
    size: Decimal


@dataclass(frozen=True, slots=True)
class Book:
    bids: tuple[Level, ...]  # best first
    asks: tuple[Level, ...]
    at: datetime

    def touch(self, side: str) -> Decimal | None:
        """The best price available now to someone who wants to buy or sell."""
        levels = self.asks if side == "buy" else self.bids
        return levels[0].price if levels else None

    @property
    def middle(self) -> Decimal | None:
        bid, ask = self.touch("sell"), self.touch("buy")
        if bid is None or ask is None:
            return bid or ask
        return (bid + ask) / 2


@dataclass(frozen=True, slots=True)
class Mark:
    price: Decimal
    at: datetime
    # The underlying's price at the same moment, which a contract's risk depends on.
    spot: Decimal | None = None


class Venue(Protocol):
    """Prices and rules for one market."""

    def terms(self, contract: Contract) -> Terms: ...
    def book(self, contract: Contract) -> Book: ...
    def marks(self, contracts: Sequence[Contract]) -> dict[int, Mark]: ...
    def settlement_price(self, contract: Contract) -> Decimal | None: ...

    def margin(self, legs: Sequence[tuple[Contract, Decimal]]) -> Decimal | None:
        """The broker's own figure for what new legs would block, if it gives one. Sold legs
        have a negative quantity."""

    def fee(self, contract: Contract, side: str, quantity: Decimal, price: Decimal) -> Decimal: ...

    def settlement_fee(self, contract: Contract, held: Decimal, price: Decimal) -> Decimal:
        """What it costs to have `held` settled at expiry. Sold contracts are negative."""


@dataclass(frozen=True, slots=True)
class Ticket:
    reference: str
    contract: Contract
    side: str
    quantity: Decimal
    limit_price: Decimal
    rests: bool
    reduce_only: bool
    # Set for a stop order: it stays out of the market until the price has reached this.
    trigger_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Update:
    """The broker's latest word on one order. Quantities and fees are totals so far."""

    broker_order_id: str
    state: OrderState
    filled: Decimal
    average_price: Decimal | None
    fee: Decimal
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class OutsideFill:
    """Something that traded on the account."""

    key: str
    broker_order_id: str
    symbol: str
    side: str
    quantity: Decimal
    price: Decimal
    fee: Decimal
    at: datetime
    kind: str  # normal, liquidation, settlement…
    # The user's own investments are in the same account, so a trade in shares only matters
    # if something of ours is missing.
    is_share: bool = False
    is_intraday: bool | None = None  # None if the broker does not say


@dataclass(frozen=True, slots=True)
class Holding:
    quantity: Decimal
    price: Decimal
    # The part held as intraday, below zero if it was sold. None if the broker does not say.
    intraday: Decimal | None = None


class Broker(Protocol):
    @property
    def venue(self) -> Venue: ...

    def place(self, ticket: Ticket) -> Update:
        """Send an order. Raises Refused or Unclear."""

    def find(self, ticket_reference: str, contract: Contract, since: datetime) -> Update | None:
        """Look for an order by our reference. None means the broker has no such order."""

    def cancel(self, reference: str, broker_order_id: str, contract: Contract) -> None:
        """Ask for a cancellation. The result is learned by asking for the order again."""

    def holdings(self) -> dict[str, Holding]:
        """Open positions by the venue's symbol."""

    def fills(self, since: datetime) -> list[OutsideFill]: ...

    def funds(self) -> Decimal | None:
        """Money free to trade with, or None if the broker has no such figure."""

    def keep_alive(self, now: datetime, *, has_stops: bool = False) -> bool:
        """Tell the broker we are still here, where it can cancel orders if we vanish.

        With `has_stops`, stop orders are waiting. They are there for when we vanish, so then
        nothing may be cancelled. Returns False if there was nothing to do yet.
        """
