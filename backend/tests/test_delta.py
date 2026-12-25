"""The Delta connection, against a small imitation of its order API."""

import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from tests.exchange import START, Desk
from trading.orders import contracts
from trading.orders.broker import BrokerDown, Refused, Ticket, Unclear
from trading.orders.contracts import Contract
from trading.orders.delta import DeltaBroker
from trading.orders.engine import AccountWorker
from trading.orders.models import OrderGroup, OrderState, Position
from trading.orders.venues import DELTA_LIVE, DELTA_TESTNET, DeltaVenue


class DeltaServer:
    """Follows the documented API. Bitcoin costs 88,000 and has 5 contracts on offer."""

    def __init__(self) -> None:
        self.orders: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.fail: str = ""
        self.available = 1000
        self.heartbeats: list[dict[str, Any]] = []
        self.client = httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith(DELTA_TESTNET)
        path = request.url.raw_path.decode()
        self.calls.append(f"{request.method} {path.partition('?')[0]}")
        route = self.calls[-1]
        if route.startswith("GET /v2/products/"):
            return self.ok(
                {
                    "id": 84,
                    "state": "live",
                    "trading_status": "operational",
                    "notional_type": "vanilla",
                    "tick_size": "0.1",
                    "contract_value": "0.001",
                    "position_size_limit": 229167,
                    "taker_commission_rate": "0.0005",
                }
            )
        if route.startswith("GET /v2/tickers/"):
            band = {"lower_limit": "83600", "upper_limit": "92400"}
            return self.ok({"spot_price": "88000", "price_band": band})
        if route.startswith("GET /v2/l2orderbook/"):
            moment = int(time.time() * 1_000_000)
            level = {"price": "88000", "size": self.available}
            return self.ok({"buy": [level], "sell": [level], "last_updated_at": moment})
        self.check_signature(request, path)
        if route == "POST /v2/orders":
            return self.place(json.loads(request.content))
        if route.startswith("GET /v2/orders/client_order_id/"):
            reference = path.rpartition("/")[2]
            for order in self.orders:
                if order["client_order_id"] == reference:
                    return self.ok(order)
            return self.error("order_not_found", 404)
        if route == "DELETE /v2/orders":
            order = next(o for o in self.orders if o["id"] == json.loads(request.content)["id"])
            order["state"], order["cancellation_reason"] = "cancelled", "cancelled_by_user"
            return self.ok(order)
        if route == "GET /v2/positions/margined":
            size = sum(o["size"] - o["unfilled_size"] for o in self.orders)
            row = {"product_symbol": "BTCUSD", "size": size, "entry_price": "88000"}
            return self.ok([row] if size else [])
        if route == "GET /v2/wallet/balances":
            return self.ok([{"asset_symbol": "USD", "available_balance": "5000"}])
        if route in ("GET /v2/orders/history", "GET /v2/fills"):
            return self.ok([])
        if route.startswith("POST /v2/heartbeat"):
            self.heartbeats.append(json.loads(request.content))
            return self.ok({})
        if route.endswith("/orders/leverage"):
            return self.ok({})
        raise AssertionError(route)

    def place(self, body: dict[str, Any]) -> httpx.Response:
        if self.fail == "refuse":
            return self.error("insufficient_margin", 400)
        if self.fail == "thin":
            return self.error("order_size_not_available_in_orderbook", 400)
        if self.fail == "blocked":
            raise httpx.ConnectError("no route")
        if self.fail == "never arrives":
            raise httpx.ReadTimeout("slow")
        waits = "stop_order_type" in body
        filled = min(body["size"], self.available) if body["limit_price"] >= "88000" else 0
        left = body["size"] - filled
        rests = body["time_in_force"] == "gtc"
        order = {
            "id": 1000 + len(self.orders),
            "size": body["size"],
            "unfilled_size": left,
            "state": "pending"
            if waits
            else ("open" if rests else "cancelled")
            if left
            else "closed",
            "sent": body,
            "average_fill_price": "88000" if filled else None,
            "paid_commission": str(Decimal("0.044") * filled),
            "client_order_id": body["client_order_id"],
            "cancellation_reason": None,
        }
        self.orders.append(order)
        if self.fail == "answer lost":
            raise httpx.ReadTimeout("slow")
        if self.fail == "bad gateway":
            return httpx.Response(502, text="<html>")
        return self.ok(order)

    def check_signature(self, request: httpx.Request, path: str) -> None:
        moment = request.headers["timestamp"]
        signed = f"{request.method}{moment}{path}{request.content.decode()}"
        expected = hmac.new(b"secret", signed.encode(), hashlib.sha256).hexdigest()
        assert request.headers["signature"] == expected
        assert request.headers["api-key"] == "key"
        assert request.headers["user-agent"]

    @staticmethod
    def ok(result: Any) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "result": result, "meta": {}})

    @staticmethod
    def error(code: str, status: int) -> httpx.Response:
        return httpx.Response(status, json={"success": False, "error": {"code": code}})


@pytest.fixture
def server() -> DeltaServer:
    return DeltaServer()


@pytest.fixture
def broker(server: DeltaServer) -> DeltaBroker:
    return DeltaBroker(1, "key", "secret", server.client, DELTA_TESTNET)


@pytest.fixture
def contract(engine: Engine, db: Session) -> Contract:
    desk = Desk(engine, db)
    return contracts.load(db, [desk.perp], START)[desk.perp]


def ticket(contract: Contract, *, size: int = 10, price: str = "88000", rests=False) -> Ticket:
    return Ticket("tabc123", contract, "buy", Decimal(size), Decimal(price), rests, False)


def test_an_order_is_sent_as_documented(
    broker: DeltaBroker, server: DeltaServer, contract: Contract
) -> None:
    news = broker.place(ticket(contract, price="88000.50"))
    assert (news.state, news.filled, news.average_price) == (OrderState.FILLED, 10, 88000)
    assert news.fee == Decimal("0.44")
    # Leverage is set once, before the first order. Delta's own default is up to 200.
    broker.place(ticket(contract))
    assert server.calls.count("POST /v2/products/84/orders/leverage") == 1


def test_part_filled_and_waiting_orders(
    broker: DeltaBroker, server: DeltaServer, contract: Contract
) -> None:
    server.available = 4
    news = broker.place(ticket(contract))
    assert (news.state, news.filled) == (OrderState.CANCELLED, 4)
    news = broker.place(ticket(contract, price="80000", rests=True))
    assert (news.state, news.filled, news.average_price) == (OrderState.OPEN, 0, None)
    broker.cancel("tabc123", news.broker_order_id, contract)
    assert server.orders[1]["state"] == "cancelled"


@pytest.mark.parametrize(
    ("failure", "can_retry"), [("refuse", False), ("thin", True), ("blocked", True)]
)
def test_refusals(
    broker: DeltaBroker, server: DeltaServer, contract: Contract, failure: str, can_retry: bool
) -> None:
    server.fail = failure
    with pytest.raises(Refused) as caught:
        broker.place(ticket(contract))
    assert caught.value.can_retry == can_retry


@pytest.mark.parametrize("failure", ["answer lost", "bad gateway"])
def test_a_lost_answer_is_never_called_a_refusal(
    broker: DeltaBroker, server: DeltaServer, contract: Contract, failure: str
) -> None:
    server.fail = failure
    with pytest.raises(Unclear):
        broker.place(ticket(contract))
    found = broker.find("tabc123", contract, START)
    assert found is not None and found.filled == 10
    assert broker.find("tother", contract, START) is None


def test_no_answer_is_not_an_absent_order(contract: Contract) -> None:
    def broken(_: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="<html>blocked</html>")

    client = httpx.Client(transport=httpx.MockTransport(broken))
    with pytest.raises(BrokerDown):
        DeltaBroker(1, "key", "secret", client, DELTA_TESTNET).find("tabc123", contract, START)


def test_the_safety_switch_is_kept_alive(broker: DeltaBroker, server: DeltaServer) -> None:
    for seconds in range(0, 25, 5):
        broker.keep_alive(START + timedelta(seconds=seconds))
    assert server.calls == [
        "POST /v2/heartbeat/create",
        "POST /v2/heartbeat",
        "POST /v2/heartbeat",
        "POST /v2/heartbeat",
    ]


def test_a_stop_order_as_documented(
    broker: DeltaBroker, server: DeltaServer, contract: Contract
) -> None:
    size, limit, level = Decimal(10), Decimal(78_000), Decimal(80_000)
    news = broker.place(Ticket("tstop1", contract, "sell", size, limit, True, True, level))
    assert news.state == OrderState.OPEN
    sent = server.orders[0]["sent"]
    assert (sent["order_type"], sent["stop_order_type"]) == ("limit_order", "stop_loss_order")
    assert (sent["stop_price"], sent["limit_price"]) == ("80000", "78000")
    assert sent["stop_trigger_method"] == "mark_price" and sent["reduce_only"] is True


def test_the_safety_switch_is_off_while_a_stop_order_waits(
    broker: DeltaBroker, server: DeltaServer
) -> None:
    """It would cancel the stop order a minute after this system stops."""
    broker.keep_alive(START)
    for seconds in range(1, 60, 5):
        broker.keep_alive(START + timedelta(seconds=seconds), has_stops=True)
    assert [body.get("ttl") for body in server.heartbeats] == [None, 60_000, 0]
    broker.keep_alive(START + timedelta(seconds=61))
    assert [body.get("ttl") for body in server.heartbeats][3:] == [None, 60_000]


def test_the_engine_trades_through_delta(
    engine: Engine, db: Session, broker: DeltaBroker, server: DeltaServer
) -> None:
    """A timeout after Delta accepted the order must leave exactly one order."""
    desk = Desk(engine, db)
    desk.clock.now = datetime.now(UTC)
    desk.account.created_at = desk.clock.now
    db.execute(text("UPDATE broker_symbols SET verified_at = :now"), {"now": desk.clock.now})
    entry = desk.enter((desk.perp, "buy", 10))
    server.fail = "answer lost"
    worker = AccountWorker(engine, desk.account.id, broker, desk.clock)
    worker.step()
    server.fail = ""
    worker.step()
    worker.close()
    db.expire_all()
    assert db.get_one(OrderGroup, entry).state == "filled"
    assert len(server.orders) == 1
    position = db.scalars(select(Position)).one()
    assert (position.quantity, position.fees) == (10, Decimal("0.44"))
    assert desk.account.broker_funds == 5000
    assert desk.account.matched_at is not None


def test_option_fees_are_capped(engine: Engine, db: Session) -> None:
    """Charged on the underlying's value, but at most 3.5% of the premium, plus GST."""

    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith(DELTA_LIVE)
        if "/products/" in request.url.path:
            specs = {"premium_commission_rate": 0.035}
            return DeltaServer.ok({"taker_commission_rate": "0.0001", "product_specs": specs})
        return DeltaServer.ok({"spot_price": "88000"})

    desk = Desk(engine, db)
    option = contracts.load(db, [desk.call_90], START)[desk.call_90]
    venue = DeltaVenue(httpx.Client(transport=httpx.MockTransport(handle)))
    fee = venue.fee(option, "buy", Decimal(10), Decimal(1000))
    assert fee == Decimal("0.088") * Decimal("1.18")
    fee = venue.fee(option, "buy", Decimal(10), Decimal(10))
    assert fee == Decimal("0.0035") * Decimal("1.18")
