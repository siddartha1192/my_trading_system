"""Sends real orders to Kotak Neo with today's login.

An order carries our reference as its tag. Kotak's own package says it comes back as
"GuiOrdId", but the documentation of the order book does not list that field. So an order is
also recognised by the number Kotak gave it, and if that answer was lost, by being the same in
every way.

From https://github.com/Kotak-Neo/Kotak-Neo on 22 December 2026.
"""

import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import Engine, select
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
from trading.orders.india import AccountVenue, Down, Name, Names, Pace, recent
from trading.orders.models import Order, OrderState
from trading.orders.zerodha import Row, gather

log = logging.getLogger(__name__)

_BOOK_LASTS = 1.0
_SEGMENTS = {"NSE": "nse_cm", "BSE": "bse_cm", "NFO": "nse_fo", "BFO": "bse_fo"}
_EXCHANGES = {segment: exchange for exchange, segment in _SEGMENTS.items()}
_SHARES = ("NSE", "BSE")
_STATES = {
    "complete": OrderState.FILLED,
    "cancelled": OrderState.CANCELLED,
    "rejected": OrderState.REJECTED,
}  # anything else is on its way to the exchange, or waiting there
_INTERNAL_ERROR = 1005
_OURS = re.compile(r"^t[0-9a-f]{18}$")
_CLOCKS_DIFFER = timedelta(seconds=5)
_INDICES = {
    "NIFTY": "nse_cm|Nifty 50",
    "BANKNIFTY": "nse_cm|Nifty Bank",
    "FINNIFTY": "nse_cm|Nifty Fin Service",
    "MIDCPNIFTY": "nse_cm|NIFTY MID SELECT",
    "SENSEX": "bse_cm|SENSEX",
}


class KotakLive:
    def __init__(
        self,
        engine: Engine,
        client: httpx.Client,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._names = Names(engine, Broker.KOTAK, clock)
        # Kotak charges no brokerage on orders sent this way, only taxes and exchange fees:
        # https://www.kotakneo.com/pricing/trade-free-plan/
        self.venue = AccountVenue(
            engine, client, clock, self, self._names, lambda _contract, _value: Decimal(0)
        )
        self._engine = engine
        self._client = client
        self._clock = clock
        self._pace = Pace("Kotak", 0.11, 250)  # it allows 10 calls a second
        self._book: tuple[float, list[dict[str, Any]]] | None = None
        self._confirmed: dict[str, tuple[float, str]] = {}  # reference: when, order number

    # Calling

    def _call(
        self, method: str, path: str, body: dict[str, str] | None = None, *, prices: bool = False
    ) -> httpx.Response:
        with Session(self._engine) as session:
            login = logins.kotak_login(session, self._clock())
        if login is None:
            raise Down("Kotak Neo is not connected today. Connect it under Accounts and limits")
        self._pace.wait()
        response = self._client.request(
            method,
            f"{login.address}{path}",
            headers={"Authorization": login.app_token} if prices else login.headers,
            data=None if body is None else {"jData": json.dumps(body)},
            timeout=10,
        )
        if response.status_code == 429:
            self._pace.pause(response)
        return response

    def ask(self, method: str, path: str, body: dict[str, str] | None = None) -> dict[str, Any]:
        """For anything except placing an order."""
        try:
            response = self._call(method, path, body)
            reply = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise BrokerDown(f"Kotak did not answer ({type(exc).__name__})") from exc
        if not isinstance(reply, dict):
            raise BrokerDown(f"Kotak answered with an error ({response.status_code})")
        if "no data" in _said(reply).lower():
            return {"data": []}  # an empty list is an error to Kotak
        is_ok = reply.get("stat", "Ok") == "Ok" and "data" in reply or reply.get("stat") == "Ok"
        if response.status_code != 200 or not is_ok:
            raise BrokerDown(f"Kotak: {_reason(reply, response)}")
        return reply

    # Orders

    def place(self, ticket: Ticket) -> Update:
        self._book = None
        try:
            name = self._names.of(ticket.contract)
            body = {
                "am": "NO",
                "dq": "0",
                "es": _SEGMENTS[name.exchange],
                "mp": "0",
                "pc": _product(ticket.contract),
                "pf": "N",
                "pr": f"{ticket.limit_price.normalize():f}",
                "pt": "L" if ticket.trigger_price is None else "SL",
                "qt": str(int(ticket.quantity)),
                "rt": "DAY" if ticket.rests else "IOC",
                "tp": f"{(ticket.trigger_price or Decimal(0)).normalize():f}",
                "ts": name.symbol,
                "tt": "B" if ticket.side == "buy" else "S",
                "ig": ticket.reference,
                "os": "NEOTRADEAPI",
            }
            response = self._call("POST", "/quick/order/rule/ms/place", body)
        except (httpx.ConnectError, httpx.ConnectTimeout, Down) as exc:
            reason = str(exc) if isinstance(exc, Down) else "Could not connect to Kotak"
            raise Refused(reason, can_retry=True) from exc
        except httpx.HTTPError as exc:
            raise Unclear(f"Kotak did not answer ({type(exc).__name__})") from exc
        if response.status_code == 429:
            raise Refused("Kotak asked us to slow down", can_retry=True)
        try:
            reply = response.json()
        except ValueError:
            reply = None
        if response.status_code in (401, 403):
            raise Refused(f"Kotak: {_reason(reply, response)}", can_retry=True)
        if response.status_code >= 500 or not isinstance(reply, dict):
            raise Unclear(f"Kotak answered with an error ({response.status_code})")
        number = str(reply.get("nOrdNo") or "")
        if reply.get("stat") == "Ok" and number:
            self._confirmed[ticket.reference] = (time.monotonic(), number)
            # Whether it was filled is not in this answer. The next look at the book tells.
            return Update(number, OrderState.OPEN, Decimal(0), None, Decimal(0))
        code = reply.get("stCode")
        clear = reply.get("stat") == "Not_Ok" and isinstance(code, int) and code != _INTERNAL_ERROR
        if number or not clear or response.status_code == 424:
            raise Unclear(f"Kotak: {_reason(reply, response)}")
        ended = "session" in _said(reply).lower()
        raise Refused(f"Kotak: {_reason(reply, response)}", can_retry=ended)

    def _orders(self) -> list[dict[str, Any]]:
        """Today's orders. One answer serves every order that is asked about in a step."""
        now = time.monotonic()
        if self._book is None or now - self._book[0] > _BOOK_LASTS:
            rows = self.ask("GET", "/quick/user/orders").get("data")
            if not isinstance(rows, list):
                raise BrokerDown("Kotak's order book could not be read")
            self._book = (now, rows)
        return self._book[1]

    def find(self, ticket_reference: str, contract: Contract, since: datetime) -> Update | None:
        with Session(self._engine) as session:
            order = session.scalar(select(Order).where(Order.reference == ticket_reference))
            saved = order.broker_order_id if order is not None else None
            number = saved or self._confirmed.get(ticket_reference, (0.0, None))[1]
            rows = self._orders()
            for row in rows:
                if row.get("GuiOrdId") == ticket_reference or (
                    number is not None and str(row.get("nOrdNo")) == number
                ):
                    return self._update(row, contract)
            if number is not None:
                if recent(self._confirmed, ticket_reference) == number:
                    return Update(number, OrderState.OPEN, Decimal(0), None, Decimal(0))
                raise BrokerDown(f"Kotak confirmed order {number} but does not show it")
            if order is None:
                return None
            for row in rows:
                if self._is_same(session, row, order, contract, since):
                    return self._update(row, contract)
        return None

    def _is_same(
        self,
        session: Session,
        row: dict[str, Any],
        order: Order,
        contract: Contract,
        since: datetime,
    ) -> bool:
        """Is this unmarked order the one whose answer was lost? It counts as ours if it is the
        same in every way, was placed since, and belongs to no other order of ours. Even if
        the user placed it by hand, the account then holds exactly what was asked for."""
        return (
            not _OURS.match(str(row.get("GuiOrdId") or ""))
            and row.get("trdSym") == self._names.of(contract).symbol
            and row.get("trnsTp") == ("B" if order.side == "buy" else "S")
            and _number(row, "qty") == order.quantity
            and _number(row, "prc") == order.limit_price
            and _moment(row.get("ordDtTm"), self._clock()) >= since - _CLOCKS_DIFFER
            and not session.scalar(
                select(Order.id).where(Order.broker_order_id == str(row.get("nOrdNo")))
            )
        )

    def _update(self, row: dict[str, Any], contract: Contract) -> Update:
        try:
            number, side = str(row["nOrdNo"]), "buy" if row["trnsTp"] == "B" else "sell"
            state = _STATES.get(str(row["ordSt"]).lower(), OrderState.OPEN)
            price = Decimal(str(row.get("avgPrc") or 0))
            if row.get("fldQty") is not None:
                filled = Decimal(int(row["fldQty"]))
            elif state == OrderState.FILLED:
                filled = Decimal(int(row["qty"]))
            else:
                filled = sum(
                    (
                        Decimal(int(trade["fldQty"]))
                        for trade in self._trades()
                        if str(trade["nOrdNo"]) == number
                    ),
                    Decimal(0),
                )
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            raise BrokerDown("Kotak's answer about an order could not be read") from exc
        if filled and price <= 0:
            raise BrokerDown("Kotak shows a filled order without its price")
        if state == OrderState.OPEN and filled:
            state = OrderState.PARTIAL
        reason = str(row.get("rejRsn") or "").strip("- ")
        return Update(
            broker_order_id=number,
            state=state,
            filled=filled,
            average_price=price if filled else None,
            # Kotak has no charges in its order book, so they are worked out.
            fee=self.venue.fee(contract, side, filled, price) if filled else Decimal(0),
            reason=reason or None,
        )

    def cancel(self, reference: str, broker_order_id: str, contract: Contract) -> None:
        self._book = None
        try:
            self.ask("POST", "/quick/order/cancel", {"on": broker_order_id, "am": "NO"})
        except BrokerDown as exc:
            # It may have just filled. Asking for the order again shows what happened.
            log.warning("cancel of %s not confirmed: %s", reference, exc)

    # The account

    def _trades(self) -> list[dict[str, Any]]:
        rows = self.ask("GET", "/quick/user/trades").get("data")
        if not isinstance(rows, list):
            raise BrokerDown("Kotak's trades could not be read")
        return rows

    def holdings(self) -> dict[str, Holding]:
        """Open futures and options, and every share in the account."""
        rows: list[Row] = []
        for row in self.ask("GET", "/quick/user/positions").get("data") or []:
            exchange = _EXCHANGES.get(row.get("exSeg", ""))
            if exchange is None:
                continue  # currencies and commodities
            bought = _number(row, "flBuyQty") + _number(row, "cfBuyQty")
            sold = _number(row, "flSellQty") + _number(row, "cfSellQty")
            quantity = bought - sold
            # Shares sold today are already missing from the holdings below.
            if quantity > 0 or (quantity and exchange not in _SHARES):
                paid = _number(row, "buyAmt") + _number(row, "cfBuyAmt")
                got = _number(row, "sellAmt") + _number(row, "cfSellAmt")
                price = paid / bought if quantity > 0 else got / sold
                is_intraday = row["prod"] == "MIS" if row.get("prod") else None
                rows.append(((exchange, row["trdSym"]), quantity, price, is_intraday))
        for row in self.ask("GET", "/portfolio/v1/holdings").get("data") or []:
            quantity = _number(row, "quantity")
            exchange = _EXCHANGES.get(row.get("exchangeSegment", ""))
            if quantity > 0 and exchange is not None:
                name = (exchange, f"{row['symbol']}-{row.get('series') or 'EQ'}")
                rows.append((name, quantity, _number(row, "averagePrice"), False))
        return gather(self._names, rows, _SHARES)

    def fills(self, since: datetime) -> list[OutsideFill]:
        """Today's trades."""
        rows = []
        for row in self._trades():
            exchange = _EXCHANGES.get(row.get("exSeg", ""), "")
            at = _moment(row.get("exTm"), self._clock())
            if exchange and at >= since:
                rows.append(((exchange, row["trdSym"]), row, at))
        ours = self._names.ours({name for name, _, _ in rows})
        return [
            OutsideFill(
                key=f"{row['nOrdNo']}:{row.get('flId') or f'{at:%H%M%S}-{number}'}",
                broker_order_id=str(row["nOrdNo"]),
                symbol=ours.get(name, ":".join(name)),
                side="buy" if row["trnsTp"] == "B" else "sell",
                quantity=_number(row, "fldQty"),
                price=_number(row, "avgPrc"),
                fee=Decimal(0),  # not stated
                at=at,
                kind="normal",
                is_share=name[0] in _SHARES,
                is_intraday=row.get("prod") == "MIS",
            )
            for number, (name, row, at) in enumerate(rows)
        ]

    def funds(self) -> Decimal | None:
        everything = {"seg": "ALL", "exch": "ALL", "prod": "ALL"}
        net = self.ask("POST", "/quick/user/limits", everything).get("Net")
        return None if net is None else Decimal(str(net))

    def keep_alive(self, now: datetime, *, has_stops: bool = False) -> bool:
        return False  # Kotak cancels nothing by itself when we vanish

    # Prices and margin

    def _quotes(self, names: Sequence[str]) -> list[dict[str, Any]]:
        """Prices, in the order asked for."""
        path = f"/script-details/1.0/quotes/neosymbol/{','.join(names)}/all"
        try:
            rows = self._call("GET", path, prices=True).json()
        except (httpx.HTTPError, ValueError) as exc:
            raise BrokerDown(f"Kotak did not give prices ({type(exc).__name__})") from exc
        if not isinstance(rows, list):
            raise BrokerDown("Kotak did not give prices")
        return rows

    def depth(self, contract: Contract) -> dict[str, Any]:
        rows = self._quotes([_quoted(self._names.of(contract))])
        if not rows:
            raise BrokerDown(f"Kotak has no price for {contract.key}")
        levels = rows[0].get("depth") or {}
        return {"bids": _levels(levels.get("buy")), "ask": _levels(levels.get("sell"))}

    def last_prices(self, contracts: Sequence[Contract]) -> dict[int, Decimal]:
        found: dict[int, Decimal] = {}
        for start in range(0, len(contracts), 50):
            part = contracts[start : start + 50]
            names = {self._names.of(contract).token: contract.id for contract in part}
            for row in self._quotes([_quoted(self._names.of(contract)) for contract in part]):
                number, price = names.get(str(row.get("exchange_token"))), _number(row, "ltp")
                if number is not None and price > 0:
                    found[number] = price
        return found

    def underlying_price(self, contract: Contract, index_id: int | None) -> Decimal | None:
        name = _INDICES.get(contract.underlying)
        if name is None:
            share = self._names.look_up(index_id)[0] if index_id is not None else None
            if share is None:
                return None
            name = _quoted(share)
        rows = self._quotes([name])
        price = _number(rows[0], "ltp") if rows else Decimal(0)
        return price if price > 0 else None

    def margin(self, legs: Sequence[tuple[Contract, Decimal]]) -> Decimal | None:
        """Kotak only answers for one contract at a time, which overstates a spread. Then the
        caller's own estimate is better."""
        if len(legs) != 1:
            return None
        [(contract, quantity)] = legs
        name = self._names.of(contract)
        body = {
            "brkName": "KOTAK",
            "brnchId": "ONLINE",
            "exSeg": _SEGMENTS[name.exchange],
            "prc": "0",
            "prcTp": "MKT",  # only for the estimate; every order sent is a limit order
            "prod": _product(contract),
            "qty": str(int(abs(quantity))),
            "tok": name.token,
            "trnsTp": "B" if quantity > 0 else "S",
        }
        needed = self.ask("POST", "/quick/user/check-margin", body).get("ordMrgn")
        return None if needed is None else max(Decimal(str(needed)), Decimal(0))


def _quoted(name: Name) -> str:
    return f"{_SEGMENTS[name.exchange]}|{name.token}"


def _product(contract: Contract) -> str:
    if contract.is_intraday:
        return "MIS"
    # Kept overnight if need be: our own rules decide when to close, not the broker's clock.
    return "CNC" if contract.kind == Kind.EQUITY else "NRML"


def _number(row: dict[str, Any], field: str) -> Decimal:
    value = row.get(field)
    return Decimal(str(value)) if value not in (None, "") else Decimal(0)


def _levels(rows: Any) -> list[dict[str, Any]]:
    return [{"price": row["price"], "volume": row["quantity"]} for row in rows or []]


def _said(reply: dict[str, Any]) -> str:
    said = reply.get("emsg") or reply.get("errMsg") or reply.get("message") or reply.get("error")
    return str(said or "")


def _reason(reply: Any, response: httpx.Response) -> str:
    message = _said(reply) if isinstance(reply, dict) else ""
    return message or f"error {response.status_code}"


def _moment(value: Any, otherwise: datetime) -> datetime:
    try:
        return datetime.strptime(str(value), "%d-%b-%Y %H:%M:%S").replace(tzinfo=IST)
    except ValueError:
        return otherwise
