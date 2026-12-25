"""Sends real orders to Zerodha with today's login.

Zerodha accepts orders only from the fixed IP address registered for the app. An order
carries our reference as its tag, which is how one whose answer was lost is found again.

From https://kite.trade/docs/connect/v3/ and https://zerodha.com/charges/ on 22 December 2026.
"""

import logging
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from trading.brokers import logins
from trading.core.config import IST
from trading.instruments.models import Broker, Kind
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
from trading.orders.india import AccountVenue, Down, Names, Pace, recent
from trading.orders.models import OrderState
from trading.orders.venues import fyers_brokerage

log = logging.getLogger(__name__)

_BOOK_LASTS = 1.0
_SHARES = ("NSE", "BSE")
_STATES = {
    "COMPLETE": OrderState.FILLED,
    "CANCELLED": OrderState.CANCELLED,
    "REJECTED": OrderState.REJECTED,
}  # anything else is on its way to the exchange, or waiting there
# Zerodha's own checks answer with these before an order goes anywhere.
_REFUSALS = frozenset(
    {
        "InputException",
        "OrderException",
        "MarginException",
        "HoldingException",
        "PermissionException",
        "UserException",
        "TokenException",
    }
)


class ZerodhaLive:
    def __init__(
        self,
        engine: Engine,
        client: httpx.Client,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._names = Names(engine, Broker.ZERODHA, clock)
        self.venue = AccountVenue(engine, client, clock, self, self._names, _brokerage)
        self._engine = engine
        self._client = client
        self._clock = clock
        # It allows 10 calls a second, 400 orders a minute, and one price question a second.
        self._pace = Pace("Zerodha", 0.11, 350)
        self._price_pace = Pace("Zerodha", 1.05, 55)
        self._book: tuple[float, list[dict[str, Any]]] | None = None
        self._confirmed: dict[str, tuple[float, str]] = {}  # reference: when, order number

    # Calling

    def _call(self, method: str, path: str, **content: Any) -> httpx.Response:
        with Session(self._engine) as session:
            login = logins.zerodha_login(session, self._clock())
            if login is None:
                raise Down("Zerodha is not connected today. Connect it under Accounts and limits")
            (self._price_pace if path == "/quote" else self._pace).wait()
            response = self._client.request(
                method, f"{logins.ZERODHA}{path}", headers=login.headers, timeout=10, **content
            )
            if response.status_code == 429:
                self._pace.pause(response)
            elif response.status_code == 403 and "TokenException" in response.text:
                logins.forget(session, Broker.ZERODHA, login.access_token)
                session.commit()
        return response

    def ask(self, method: str, path: str, **content: Any) -> Any:
        """For anything except placing an order."""
        try:
            response = self._call(method, path, **content)
            reply = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise BrokerDown(f"Zerodha did not answer ({type(exc).__name__})") from exc
        if (
            response.status_code != 200
            or not isinstance(reply, dict)
            or reply.get("status") != "success"
        ):
            raise BrokerDown(f"Zerodha: {_reason(reply, response)}")
        return reply.get("data")

    # Orders

    def place(self, ticket: Ticket) -> Update:
        self._book = None
        try:
            name = self._names.of(ticket.contract)
            body = {
                "tradingsymbol": name.symbol,
                "exchange": name.exchange,
                "transaction_type": ticket.side.upper(),
                "order_type": "LIMIT" if ticket.trigger_price is None else "SL",
                "quantity": str(int(ticket.quantity)),
                "product": _product(ticket.contract),
                "price": f"{ticket.limit_price.normalize():f}",
                "validity": "DAY" if ticket.rests else "IOC",
                "tag": ticket.reference,
            }
            if ticket.trigger_price is not None:
                body["trigger_price"] = f"{ticket.trigger_price.normalize():f}"
            response = self._call("POST", "/orders/regular", data=body)
        except (httpx.ConnectError, httpx.ConnectTimeout, Down) as exc:
            reason = str(exc) if isinstance(exc, Down) else "Could not connect to Zerodha"
            raise Refused(reason, can_retry=True) from exc
        except httpx.HTTPError as exc:
            raise Unclear(f"Zerodha did not answer ({type(exc).__name__})") from exc
        if response.status_code == 429:
            raise Refused("Zerodha asked us to slow down", can_retry=True)
        try:
            reply = response.json()
        except ValueError:
            reply = None
        if not isinstance(reply, dict):
            raise Unclear(f"Zerodha answered with an error ({response.status_code})")
        number = str((reply.get("data") or {}).get("order_id") or "")
        if reply.get("status") == "success" and number:
            self._confirmed[ticket.reference] = (time.monotonic(), number)
            # Whether it was filled is not in this answer. The next look at the book tells.
            return Update(number, OrderState.OPEN, Decimal(0), None, Decimal(0))
        kind = reply.get("error_type")
        if response.status_code >= 500 or kind not in _REFUSALS or number:
            # It may have reached the exchange, so the order book has to say what happened.
            raise Unclear(f"Zerodha: {_reason(reply, response)}")
        raise Refused(f"Zerodha: {_reason(reply, response)}", can_retry=kind == "TokenException")

    def _orders(self) -> list[dict[str, Any]]:
        """Today's orders. One answer serves every order that is asked about in a step."""
        now = time.monotonic()
        if self._book is None or now - self._book[0] > _BOOK_LASTS:
            rows = self.ask("GET", "/orders")
            if not isinstance(rows, list):
                raise BrokerDown("Zerodha's order book could not be read")
            self._book = (now, rows)
        return self._book[1]

    def find(self, ticket_reference: str, contract: Contract, since: datetime) -> Update | None:
        for row in self._orders():
            if row.get("tag") == ticket_reference or ticket_reference in (row.get("tags") or []):
                self._confirmed.pop(ticket_reference, None)
                return self._update(row, contract)
        if number := recent(self._confirmed, ticket_reference):
            return Update(number, OrderState.OPEN, Decimal(0), None, Decimal(0))
        return None

    def _update(self, row: dict[str, Any], contract: Contract) -> Update:
        try:
            filled = Decimal(int(row.get("filled_quantity") or 0))
            price = Decimal(str(row.get("average_price") or 0))
            state = _STATES.get(str(row["status"]).removesuffix(" AMO"), OrderState.OPEN)
            number, side = str(row["order_id"]), str(row["transaction_type"]).lower()
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            raise BrokerDown("Zerodha's answer about an order could not be read") from exc
        if filled and price <= 0:
            raise BrokerDown("Zerodha shows a filled order without its price")
        if state == OrderState.OPEN and filled:
            state = OrderState.PARTIAL
        return Update(
            broker_order_id=number,
            state=state,
            filled=filled,
            average_price=price if filled else None,
            # Zerodha has no charges in its order book, so they are worked out.
            fee=self.venue.fee(contract, side, filled, price) if filled else Decimal(0),
            reason=row.get("status_message") or None,
        )

    def cancel(self, reference: str, broker_order_id: str, contract: Contract) -> None:
        self._book = None
        try:
            self.ask("DELETE", f"/orders/regular/{broker_order_id}")
        except BrokerDown as exc:
            # It may have just filled. Asking for the order again shows what happened.
            log.warning("cancel of %s not confirmed: %s", reference, exc)

    # The account

    def holdings(self) -> dict[str, Holding]:
        """Open futures and options, and every share in the account."""
        rows: list[Row] = []
        for row in (self.ask("GET", "/portfolio/positions") or {}).get("net") or []:
            quantity = Decimal(int(row.get("quantity") or 0))
            # Shares sold today are already missing from the holdings below.
            if quantity > 0 or (quantity and row["exchange"] not in _SHARES):
                name = (row["exchange"], row["tradingsymbol"])
                price = Decimal(str(row.get("average_price") or 0))
                rows.append((name, quantity, price, row.get("product") == "MIS"))
        for row in self.ask("GET", "/portfolio/holdings") or []:
            quantity = Decimal(int(row.get("quantity") or 0) + int(row.get("t1_quantity") or 0))
            if quantity > 0:
                name = (row["exchange"], row["tradingsymbol"])
                rows.append((name, quantity, Decimal(str(row.get("average_price") or 0)), False))
        return gather(self._names, rows, _SHARES)

    def fills(self, since: datetime) -> list[OutsideFill]:
        """Today's trades."""
        rows = [
            (row, at)
            for row in self.ask("GET", "/trades") or []
            if (at := _moment(row.get("fill_timestamp"), self._clock())) >= since
        ]
        ours = self._names.ours({(row["exchange"], row["tradingsymbol"]) for row, _ in rows})
        return [
            OutsideFill(
                key=f"{row['order_id']}:{row['trade_id']}",
                broker_order_id=str(row["order_id"]),
                symbol=ours.get(
                    (row["exchange"], row["tradingsymbol"]),
                    f"{row['exchange']}:{row['tradingsymbol']}",
                ),
                side=str(row["transaction_type"]).lower(),
                quantity=Decimal(int(row["quantity"])),
                price=Decimal(str(row["average_price"])),
                fee=Decimal(0),  # not stated
                at=at,
                kind="normal",
                is_share=row["exchange"] in _SHARES,
                is_intraday=row.get("product") == "MIS",
            )
            for row, at in rows
        ]

    def funds(self) -> Decimal | None:
        net = (self.ask("GET", "/user/margins/equity") or {}).get("net")
        return None if net is None else Decimal(str(net))

    def keep_alive(self, now: datetime, *, has_stops: bool = False) -> bool:
        return False  # Zerodha cancels nothing by itself when we vanish

    # Prices and margin

    def _quotes(self, names: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Up to 500 at a time. These need Zerodha's paid plan."""
        found = self.ask("GET", "/quote", params=[("i", name) for name in names])
        return found if isinstance(found, dict) else {}

    def depth(self, contract: Contract) -> dict[str, Any]:
        name = self._names.of(contract)
        key = f"{name.exchange}:{name.symbol}"
        quote = self._quotes([key]).get(key)
        if quote is None:
            raise BrokerDown(f"Zerodha has no price for {contract.key}")
        levels = quote.get("depth") or {}
        return {
            "bids": _levels(levels.get("buy")),
            "ask": _levels(levels.get("sell")),
            "lower_ckt": quote.get("lower_circuit_limit"),
            "upper_ckt": quote.get("upper_circuit_limit"),
        }

    def last_prices(self, contracts: Sequence[Contract]) -> dict[int, Decimal]:
        names = {contract.id: self._names.of(contract) for contract in contracts}
        keys = {number: f"{name.exchange}:{name.symbol}" for number, name in names.items()}
        quotes = self._quotes(list(keys.values()))
        return {
            number: price
            for number, key in keys.items()
            if (price := Decimal(str((quotes.get(key) or {}).get("last_price") or 0))) > 0
        }

    def underlying_price(self, contract: Contract, index_id: int | None) -> Decimal | None:
        name = self._names.look_up(index_id)[0] if index_id is not None else None
        if name is None:
            return None
        key = f"{name.exchange}:{name.symbol}"
        price = (self._quotes([key]).get(key) or {}).get("last_price")
        return Decimal(str(price)) if price else None

    def margin(self, legs: Sequence[tuple[Contract, Decimal]]) -> Decimal | None:
        orders = []
        # Bought cover first, as the orders will be, because it lowers the margin.
        for contract, quantity in sorted(legs, key=lambda leg: leg[1] < 0):
            name = self._names.of(contract)
            orders.append(
                {
                    "exchange": name.exchange,
                    "tradingsymbol": name.symbol,
                    "transaction_type": "BUY" if quantity > 0 else "SELL",
                    "variety": "regular",
                    "product": _product(contract),
                    "order_type": "MARKET",  # only for the estimate; every order is a limit
                    "quantity": int(abs(quantity)),
                    "price": 0,
                    "trigger_price": 0,
                }
            )
        reply = self.ask("POST", "/margins/basket?consider_positions=true", json=orders)
        # "initial" is what is blocked while the orders go in one after another.
        total = ((reply or {}).get("initial") or {}).get("total")
        return None if total is None else max(Decimal(str(total)), Decimal(0))


# Their name, the quantity, its price, and whether it is intraday, if the broker says so.
Row = tuple[tuple[str, str], Decimal, Decimal, bool | None]


def gather(
    names: Names,
    rows: Sequence[Row],
    shares: tuple[str, ...],
) -> dict[str, Holding]:
    """Add up what a broker lists, under our names."""
    ours = names.ours({name for name, *_ in rows})
    held: dict[str, Holding] = {}
    for name, quantity, price, is_intraday in rows:
        symbol = ours.get(name)
        if symbol is None:
            if name[0] in shares:
                continue  # the user's own, of a kind this system does not trade
            symbol = ":".join(name)
        before = held.get(symbol) or Holding(Decimal(0), price, Decimal(0))
        intraday = None
        if before.intraday is not None and is_intraday is not None:
            intraday = before.intraday + (quantity if is_intraday else Decimal(0))
        held[symbol] = Holding(before.quantity + quantity, before.price, intraday)
    return held


def _brokerage(contract: Contract, value: Decimal) -> Decimal:
    """The same as at Fyers, except that delivery is free."""
    is_free = contract.kind == Kind.EQUITY and not contract.is_intraday
    return Decimal(0) if is_free else fyers_brokerage(contract, value)


def _product(contract: Contract) -> str:
    if contract.is_intraday:
        return "MIS"
    # Kept overnight if need be: our own rules decide when to close, not the broker's clock.
    return "CNC" if contract.kind == Kind.EQUITY else "NRML"


def _levels(rows: Any) -> list[dict[str, Any]]:
    return [{"price": row["price"], "volume": row["quantity"]} for row in rows or []]


def _reason(reply: Any, response: httpx.Response) -> str:
    message = str(reply.get("message") or "") if isinstance(reply, dict) else ""
    if isinstance(reply, dict) and reply.get("error_type") == "PermissionException":
        return (
            f"{message}. Orders need this server's fixed IP address in your app's settings at"
            " developers.kite.trade, and prices need the paid plan"
        )
    return message or f"error {response.status_code}"


def _moment(value: Any, otherwise: datetime) -> datetime:
    try:
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
    except ValueError:
        return otherwise
