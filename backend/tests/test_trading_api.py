from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from tests.exchange import Desk
from tests.test_api import sign_in
from trading.api.main import app
from trading.api.trading import brokers
from trading.core.audit import AuditLog
from trading.instruments.models import BrokerSymbol
from trading.orders.models import Account, AccountProblem, Halt, OrderGroup, Trade


@pytest.fixture
def desk(engine: Engine, db: Session, client: TestClient) -> Iterator[Desk]:
    desk = Desk(engine, db)
    desk.clock.now = datetime.now(UTC)
    for link in db.scalars(select(BrokerSymbol)):
        link.verified_at = desk.clock.now
    db.commit()

    class Connect:
        def make(self, account: Account) -> Any:
            return desk.broker

    app.dependency_overrides[brokers] = Connect
    sign_in(client, db)
    yield desk
    app.dependency_overrides.clear()
    if desk.worker is not None:
        desk.worker.close()


def order(desk: Desk, **more: Any) -> dict[str, Any]:
    return {
        "account_id": desk.account.id,
        "name": "Long Bitcoin",
        "legs": [{"instrument_id": desk.perp, "side": "buy", "quantity": "10"}],
        "stop_loss": "50",
        **more,
    }


def test_from_preview_to_closed(desk: Desk, client: TestClient) -> None:
    seen = client.post("/api/orders/preview", json=order(desk)).json()
    assert seen["ok"] and Decimal(seen["risk"]) == 50
    assert client.get("/api/orders").json() == []

    body = order(desk, key="abcd-1234")
    first = client.post("/api/orders", json=body)
    again = client.post("/api/orders", json=body)
    assert (first.status_code, first.json()["is_new"], again.json()["is_new"]) == (202, True, False)
    desk.step()
    trade = client.get("/api/trades").json()[0]
    assert Decimal(trade["positions"][0]["quantity"]) == 10
    account = client.get("/api/accounts").json()[0]
    assert account["worker_running"] and Decimal(account["pnl"]) == Decimal("-0.1")

    group = client.get("/api/orders").json()[0]
    assert (group["state"], Decimal(group["legs"][0]["average_price"])) == ("filled", 88001)
    history = client.get(f"/api/orders/{group['id']}").json()
    assert [event["what"] for event in history["events"]] == [
        "requested",
        "approved",
        "sent",
        "filled",
        "filled",
    ]
    assert all(check["result"] == "ok" for check in history["checks"])

    assert client.post(f"/api/trades/{trade['id']}/close").json()["is_new"]
    assert not client.post(f"/api/trades/{trade['id']}/close").json()["is_new"]
    desk.step()
    assert client.get("/api/trades").json() == []
    assert len(client.get("/api/trades?closed=true").json()) == 1
    assert client.post(f"/api/trades/{trade['id']}/close").status_code == 409


def test_a_preview_shows_every_reason(desk: Desk, client: TestClient) -> None:
    body = order(
        desk,
        legs=[{"instrument_id": desk.call_90, "side": "sell", "quantity": "10"}],
        stop_loss=None,
    )
    client.post("/api/halts", json={"level": 1})
    seen = client.post("/api/orders/preview", json=body).json()
    failed = {check["name"] for check in seen["checks"] if check["result"] == "fail"}
    assert failed == {"Kill switch", "Sold options", "Risk"}


@pytest.mark.parametrize(
    "change",
    [
        {"legs": []},
        {"legs": [{"instrument_id": 999, "side": "buy", "quantity": "1"}]},
        {"stop_loss": "-1"},
        {"strategy": "<script>"},
        {"key": "x"},
    ],
)
def test_bad_orders(desk: Desk, client: TestClient, change: dict[str, Any]) -> None:
    body = {**order(desk, key="abcd-1234"), **change}
    assert client.post("/api/orders", json=body).status_code in (400, 422)


def test_accounts(desk: Desk, client: TestClient, db: Session) -> None:
    body = {"name": "Practice", "kind": "paper", "market": "india", "capital": "1000000"}
    made = client.post("/api/accounts", json=body)
    assert (made.status_code, made.json()["currency"]) == (201, "INR")
    assert client.post("/api/accounts", json=body).status_code == 409
    delta = {"name": "Testnet", "kind": "delta_testnet", "market": "crypto", "capital": "1000"}
    assert client.post("/api/accounts", json=delta).status_code == 400
    made = client.post("/api/accounts", json={**delta, "api_key": "k1", "api_secret": "s1-very"})
    assert made.status_code == 201 and "s1-very" not in made.text
    account = db.get_one(Account, made.json()["id"])
    assert b"s1-very" not in (account.api_secret_encrypted or b"")
    assert "s1-very" not in str([row.detail for row in db.scalars(select(AuditLog))])
    live = {**delta, "name": "Real", "kind": "delta"}
    assert client.post("/api/accounts", json=live).status_code == 422


def test_limits_and_switching_off(desk: Desk, client: TestClient, db: Session) -> None:
    address = f"/api/accounts/{desk.account.id}"
    limits = client.get("/api/accounts").json()[0]["limits"]
    changed = client.patch(address, json={"limits": {**limits, "risk_per_trade_pct": "0.25"}})
    assert Decimal(changed.json()["limits"]["risk_per_trade_pct"]) == Decimal("0.25")
    assert not client.post("/api/orders/preview", json=order(desk)).json()["ok"]
    desk.enter((desk.perp, "buy", 1), stop_loss=Decimal(5))
    assert client.patch(address, json={"is_active": False}).status_code == 409
    changed = client.patch(address, json={"capital": "20000"}).json()
    assert Decimal(changed["drawdown_pct"]) == 0


def test_a_stop_can_only_move_closer(desk: Desk, client: TestClient, db: Session) -> None:
    desk.enter((desk.perp, "buy", 10))
    trade = client.get("/api/trades").json()[0]["id"]
    assert client.put(f"/api/trades/{trade}/stop", json={"stop_loss": "60"}).status_code == 409
    assert client.put(f"/api/trades/{trade}/stop", json={"stop_loss": "40"}).status_code == 204
    assert db.get_one(Trade, trade, populate_existing=True).stop_loss == 40


def test_kill_switch(desk: Desk, client: TestClient, db: Session) -> None:
    made = client.post("/api/halts", json={"level": 3, "reason": "Lunch"}).json()
    assert client.get("/api/halts").json()[0]["reason"] == "Lunch"
    assert client.delete(f"/api/halts/{made['id']}").status_code == 204
    assert client.get("/api/halts").json() == []
    rule = Halt(
        level=1,
        reason="Lost",
        rule="day_loss",
        set_by="system",
        account_id=desk.account.id,
        until=datetime.now(UTC) + timedelta(hours=1),
    )
    db.add(rule)
    db.commit()
    assert client.delete(f"/api/halts/{rule.id}").status_code == 409


def test_cancel_and_accept(desk: Desk, client: TestClient, db: Session) -> None:
    entry = desk.enter((desk.perp, "buy", 10))
    assert client.post(f"/api/orders/{entry}/cancel").status_code == 204
    desk.step()
    assert db.get_one(OrderGroup, entry).state == "cancelled"
    assert client.post(f"/api/orders/{entry}/cancel").status_code == 409
    address = f"/api/accounts/{desk.account.id}/accept-broker"
    assert client.post(address).status_code == 409
    db.add(AccountProblem(account_id=desk.account.id, code="difference", message="x"))
    db.commit()
    assert client.post(address).status_code == 204
