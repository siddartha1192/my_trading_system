"""Sends real orders to Fyers with the login made on the Market data page.

Fyers accepts orders only from an app whose fixed IP address is this server's. An order
carries our reference as its tag, which is how one whose answer was lost is found again.

From https://fyers.in/api-docs/v3 on 22 December 2026.
"""

import logging
import time
from collections import deque
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from trading.core.config import IST
from trading.fyers import connection
from trading.instruments.models import Kind
from trading.orders.broker import (
    BrokerDown,
    Holding,
    OutsideFill,
    Refused,
    Ticket,
    Unclear,
    Update,
)
from trading.orders.contracts import Contract
from trading.orders.models import OrderState
from trading.orders.venues import FyersVenue

log = logging.getLogger(__name__)

_LOGIN_CODES = frozenset({-8, -15, -16, -17})
_PLACED, _NOT_ACKNOWLEDGED = 1101, 201
_SHARES = 10  # Fyers' number for the segment
# Fyers allows 10 calls a second and 200 a minute, and blocks a user for the day who passes
# the second limit more than three times.
_GAP = 0.11
_CALLS_PER_MINUTE = 160
_BOOK_LASTS = 1.0
# Its order book can lag a little behind an order it has just confirmed.
_SHOWN_WITHIN = 20.0

_STATES = {
    1: OrderState.CANCELLED,
    2: OrderState.FILLED,
    4: OrderState.OPEN,  # on its way to the exchange
    5: OrderState.REJECTED,
    6: OrderState.OPEN,
    7: OrderState.CANCELLED,  # expired at the end of the day
}


class _Down(BrokerDown):
    """The question was refused before it was sent, so nothing can have happened."""


class FyersLive:
    def __init__(
        self,
        engine: Engine,
        client: httpx.Client,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.venue = FyersAccountVenue(engine, client, clock, self)
        self._engine = engine
        self._client = client
        self._clock = clock
        self._calls: deque[float] = deque()
        self._paused_until = 0.0
        self._book: tuple[float, list[dict[str, Any]]] | None = None
        self._confirmed: dict[str, tuple[float, str]] = {}  # reference: when, order number

    # Calling

    def _call(self, method: str, path: str, **content: Any) -> httpx.Response:
        with Session(self._engine) as session:
            login = connection.current_login(session, self._clock())
        if login is None:
            raise _Down("Fyers is not connected today. Connect it on the Market data page")
        self._wait()
        return self._client.request(
            method,
            f"{connection.API}{path}",
            headers={"Authorization": login.authorization},
            timeout=10,
            **content,
        )

    def _wait(self) -> None:
        now = time.monotonic()
        while self._calls and now - self._calls[0] > 60:
            self._calls.popleft()
        if now < self._paused_until or len(self._calls) >= _CALLS_PER_MINUTE:
            raise _Down("Waiting for Fyers' limit on calls")
        if self._calls and (left := self._calls[-1] + _GAP - now) > 0:
            time.sleep(left)
        self._calls.append(time.monotonic())

    def _pause(self, response: httpx.Response) -> None:
        try:
            seconds = float(response.headers.get("Retry-After") or 20)
        except ValueError:
            seconds = 20
        log.error("Fyers asked us to slow down for %s seconds", seconds)
        self._paused_until = time.monotonic() + min(max(seconds, 1), 120)

    def ask(self, method: str, path: str, **content: Any) -> dict[str, Any]:
        """For anything except placing an order."""
        try:
            response = self._call(method, path, **content)
            reply = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise BrokerDown(f"Fyers did not answer ({type(exc).__name__})") from exc
        if response.status_code == 429:
            self._pause(response)
        if response.status_code != 200 or not isinstance(reply, dict) or reply.get("s") != "ok":
            raise BrokerDown(f"Fyers: {_reason(reply, response)}")
        return reply

    # Orders

    def place(self, ticket: Ticket) -> Update:
        contract = ticket.contract
        body = {
            "symbol": contract.symbol,
            "qty": int(ticket.quantity),
            "type": 1 if ticket.trigger_price is None else 4,  # limit, or stop with a limit
            "side": 1 if ticket.side == "buy" else -1,
            "productType": _product(contract),
            "limitPrice": float(ticket.limit_price),
            "stopPrice": float(ticket.trigger_price or 0),
            "validity": "DAY" if ticket.rests else "IOC",
            "disclosedQty": 0,
            "offlineOrder": False,
            "orderTag": ticket.reference,
        }
        self._book = None
        try:
            response = self._call("POST", "/orders/sync", json=body)
        except (httpx.ConnectError, httpx.ConnectTimeout, _Down) as exc:
            reason = str(exc) if isinstance(exc, _Down) else "Could not connect to Fyers"
            raise Refused(reason, can_retry=True) from exc
        except httpx.HTTPError as exc:
            raise Unclear(f"Fyers did not answer ({type(exc).__name__})") from exc
        if response.status_code == 429:
            self._pause(response)
            raise Refused("Fyers asked us to slow down", can_retry=True)
        try:
            reply = response.json()
        except ValueError:
            reply = None
        if response.status_code >= 500 or not isinstance(reply, dict):
            raise Unclear(f"Fyers answered with an error ({response.status_code})")
        number = str(reply.get("id") or "")
        if reply.get("s") == "ok" and reply.get("code") == _PLACED and number:
            self._confirmed[ticket.reference] = (time.monotonic(), number)
            # Whether it was filled is not in this answer. The next look at the book tells.
            return Update(number, OrderState.OPEN, Decimal(0), None, Decimal(0))
        if reply.get("s") != "error" or reply.get("code") == _NOT_ACKNOWLEDGED or number:
            # It may have reached the exchange, so its order book has to say what happened.
            raise Unclear(f"Fyers: {_reason(reply, response)}")
        can_retry = response.status_code == 401 or reply.get("code") in _LOGIN_CODES
        raise Refused(f"Fyers: {_reason(reply, response)}", can_retry=can_retry)

    def _orders(self) -> list[dict[str, Any]]:
        """Today's orders. One answer serves every order that is asked about in a step."""
        now = time.monotonic()
        if self._book is None or now - self._book[0] > _BOOK_LASTS:
            rows = self.ask("GET", "/orders").get("orderBook")
            if not isinstance(rows, list):
                raise BrokerDown("Fyers' order book could not be read")
            self._book = (now, rows)
        return self._book[1]

    def find(self, ticket_reference: str, contract: Contract, since: datetime) -> Update | None:
        for row in self._orders():
            if str(row.get("orderTag") or "").removeprefix("1:") == ticket_reference:
                self._confirmed.pop(ticket_reference, None)
                return self._update(row, contract)
        confirmed = self._confirmed.get(ticket_reference)
        if confirmed is not None and time.monotonic() - confirmed[0] < _SHOWN_WITHIN:
            return Update(confirmed[1], OrderState.OPEN, Decimal(0), None, Decimal(0))
        return None

    def _update(self, row: dict[str, Any], contract: Contract) -> Update:
        try:
            filled = Decimal(int(row.get("filledQty") or 0))
            price = Decimal(str(row.get("tradedPrice") or 0))
            state = _STATES[int(row["status"])]
            number = str(row["id"])
            side = "buy" if int(row["side"]) == 1 else "sell"
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            raise BrokerDown("Fyers' answer about an order could not be read") from exc
        if filled and price <= 0:
            raise BrokerDown("Fyers shows a filled order without its price")
        if state == OrderState.OPEN and filled:
            state = OrderState.PARTIAL
        return Update(
            broker_order_id=number,
            state=state,
            filled=filled,
            average_price=price if filled else None,
            # Fyers has no charges in its order book, so they are worked out.
            fee=self.venue.fee(contract, side, filled, price) if filled else Decimal(0),
            reason=row.get("message") or None,
        )

    def cancel(self, reference: str, broker_order_id: str, contract: Contract) -> None:
        self._book = None
        try:
            self.ask("DELETE", "/orders/sync", json={"id": broker_order_id})
        except BrokerDown as exc:
            # It may have just filled. Asking for the order again shows what happened.
            log.warning("cancel of %s not confirmed: %s", reference, exc)

    # The account

    def holdings(self) -> dict[str, Holding]:
        """Open futures and options, and every share in the account."""
        held: dict[str, Holding] = {}

        def add(symbol: str, quantity: Decimal, price: Decimal, intraday: Decimal) -> None:
            before = held.get(symbol) or Holding(Decimal(0), price, Decimal(0))
            held[symbol] = Holding(
                before.quantity + quantity,
                before.price,
                (before.intraday or Decimal(0)) + intraday,
            )

        for row in self.ask("GET", "/positions").get("netPositions") or []:
            quantity = Decimal(int(row.get("netQty") or 0))
            intraday = quantity if row.get("productType") == "INTRADAY" else Decimal(0)
            # Shares sold today are already missing from the holdings below.
            if quantity > 0 or (quantity and row.get("segment") != _SHARES):
                add(row["symbol"], quantity, Decimal(str(row.get("netAvg") or 0)), intraday)
        for row in self.ask("GET", "/holdings").get("holdings") or []:
            quantity = Decimal(int(row.get("remainingQuantity") or 0))
            if quantity > 0:
                price = Decimal(str(row.get("costPrice") or 0))
                add(row["symbol"], quantity, price, Decimal(0))
        return held

    def fills(self, since: datetime) -> list[OutsideFill]:
        """Today's trades."""
        fills = []
        for row in self.ask("GET", "/tradebook").get("tradeBook") or []:
            at = _moment(row.get("orderDateTime"), self._clock())
            if at < since:
                continue
            fills.append(
                OutsideFill(
                    key=f"{row['orderNumber']}:{row['tradeNumber']}",
                    broker_order_id=str(row["orderNumber"]),
                    symbol=row["symbol"],
                    side="buy" if row["side"] == 1 else "sell",
                    quantity=Decimal(int(row["tradedQty"])),
                    price=Decimal(str(row["tradePrice"])),
                    fee=Decimal(0),  # not stated
                    at=at,
                    kind="normal",
                    is_share=row.get("segment") == _SHARES,
                    is_intraday=row.get("productType") == "INTRADAY",
                )
            )
        return fills

    def funds(self) -> Decimal | None:
        for row in self.ask("GET", "/funds").get("fund_limit") or []:
            if row.get("title") == "Available Balance":
                return Decimal(str(row["equityAmount"]))
        return None

    def keep_alive(self, now: datetime, *, has_stops: bool = False) -> bool:
        return False  # Fyers cancels nothing by itself when we vanish


class FyersAccountVenue(FyersVenue):
    """Prices as for paper trading, and the margin that Fyers itself would block."""

    def __init__(
        self,
        engine: Engine,
        client: httpx.Client,
        clock: Callable[[], datetime],
        broker: FyersLive,
    ) -> None:
        super().__init__(engine, client, clock)
        self._broker = broker

    def margin(self, legs: Sequence[tuple[Contract, Decimal]]) -> Decimal | None:
        orders = [
            {
                "symbol": contract.symbol,
                "qty": int(abs(quantity)),
                "side": 1 if quantity > 0 else -1,
                "type": 2,  # only for the estimate; every order sent is a limit order
                "productType": _product(contract),
                "limitPrice": 0.0,
                "stopPrice": 0.0,
                "stopLoss": 0.0,
                "takeProfit": 0.0,
            }
            # Bought cover first, as the orders will be, because it lowers the margin.
            for contract, quantity in sorted(legs, key=lambda leg: leg[1] < 0)
        ]
        reply = self._broker.ask("POST", "/multiorder/margin", json={"data": orders})
        total = (reply.get("data") or {}).get("margin_total")
        return None if total is None else max(Decimal(str(total)), Decimal(0))


def _product(contract: Contract) -> str:
    if contract.is_intraday:
        return "INTRADAY"
    # Kept overnight if need be: our own rules decide when to close, not the broker's clock.
    return "CNC" if contract.kind == Kind.EQUITY else "MARGIN"


def _reason(reply: Any, response: httpx.Response) -> str:
    message = str(reply.get("message") or "") if isinstance(reply, dict) else ""
    if "algo orders are not allowed" in message.lower():
        return (
            f"{message}. Orders need an app at myapi.fyers.in that has order permission and"
            " this server's fixed IP address"
        )
    return message or f"error {response.status_code}"


def _moment(value: Any, otherwise: datetime) -> datetime:
    for form in ("%d-%b-%Y %H:%M:%S", "%d-%m-%Y %H:%M:%S"):
        try:
            return datetime.strptime(str(value), form).replace(tzinfo=IST)
        except ValueError:
            continue
    return otherwise
