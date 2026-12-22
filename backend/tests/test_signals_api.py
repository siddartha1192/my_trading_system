"""The address that TradingView calls, and the pages that set it up."""

import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from tests.exchange import Desk
from tests.test_api import sign_in
from trading.api.autoruns import live_prices
from trading.api.main import app
from trading.api.trading import brokers
from trading.backtest.models import SavedStrategy
from trading.instruments.models import BrokerSymbol
from trading.orders.models import Account
from trading.signals import receiver
from trading.signals.models import SignalTrade, WebhookEvent
from trading.signals.worker import SignalWorker

TRADINGVIEW = {"x-forwarded-for": "10.0.0.1, 52.89.214.238"}


class Page:
    def __init__(self, engine: Engine, db: Session, client: TestClient) -> None:
        self.db, self.client = db, client
        self.desk = desk = Desk(engine, db)
        desk.clock.now = datetime.now(UTC)
        for link in db.scalars(select(BrokerSymbol)):
            link.verified_at = desk.clock.now
        db.commit()
        self.worker = SignalWorker(engine, lambda _: desk.broker, desk.clock)

    def body(self, **more: Any) -> dict[str, Any]:
        side = {"type": "contract", "instrument_id": self.desk.perp}
        return {
            "name": "Supertrend",
            "market": "crypto",
            "mode": "position",
            "on_long": {**side, "side": "buy"},
            "on_short": {**side, "side": "sell"},
            "stop_pct": "2",
            "entries_from": "00:00",
            "entries_until": "23:59",
            "accounts": [{"account_id": self.desk.account.id, "size_by": "lots", "size": "10"}],
            **more,
        }

    def create(self, **more: Any) -> int:
        reply = self.client.post("/api/signals", json=self.body(**more))
        assert reply.status_code == 201, reply.text
        return int(reply.json()["id"])

    def show(self, signal_id: int) -> dict[str, Any]:
        found: dict[str, Any] = self.client.get(f"/api/signals/{signal_id}").json()
        return found

    def go(self, steps: int = 4) -> None:
        for _ in range(steps):
            self.worker.step()
            self.desk.step()


@pytest.fixture
def page(engine: Engine, db: Session, client: TestClient) -> Iterator[Page]:
    page = Page(engine, db, client)

    class Connect:
        def make(self, account: Account) -> Any:
            return page.desk.broker

    app.dependency_overrides[brokers] = Connect
    app.dependency_overrides[live_prices] = lambda: None
    sign_in(client, db)
    yield page
    app.dependency_overrides.clear()
    if page.desk.worker is not None:
        page.desk.worker.close()


@pytest.fixture
def outside(engine: Engine) -> Iterator[TestClient]:
    with TestClient(receiver.app) as caller:
        yield caller


def test_from_the_page_to_a_trade(page: Page, outside: TestClient) -> None:
    signal_id = page.create()
    shown = page.show(signal_id)
    assert shown["path"].startswith("/hooks/") and len(shown["path"]) > 45
    assert page.show(signal_id)["path"] == shown["path"]
    assert "path" not in page.client.get("/api/signals").json()[0]

    message = '{"position": "long", "before": "flat"}'
    tried = page.client.post(f"/api/signals/{signal_id}/try", json={"message": message}).json()
    assert tried["meaning"] == "The chart is long"
    [account] = tried["accounts"]
    assert account["ok"] and account["legs"][0]["side"] == "buy"
    assert "after losing 17.61 USD" in account["detail"]
    assert page.db.scalar(select(func.count()).select_from(WebhookEvent)) == 0

    reply = outside.post(shown["path"], content=message, headers=TRADINGVIEW)
    assert (reply.status_code, reply.json()) == (200, {"status": "Saved"})
    page.go()
    [event] = page.client.get(f"/api/signals/{signal_id}/events").json()
    assert (event["sender"], event["state"]) == ("52.89.214.238", "handled")
    [result] = event["results"]
    assert (result["state"], result["trade"]["state"]) == ("opened", "open")
    [held] = page.show(signal_id)["held"]
    assert (held["side"], held["name"]) == ("long", "Supertrend: long")

    url = f"/api/signals/{signal_id}"
    assert page.client.delete(url).status_code == 409  # it still holds something
    assert page.client.post(f"{url}/switch", json={"is_on": False, "close": True}).is_success
    page.go()
    shown = page.show(signal_id)
    assert (shown["is_on"], shown["held"]) == (False, [])
    [event] = page.client.get(f"{url}/events").json()
    assert event["results"][0]["trade"]["state"] == "closed"
    assert event["results"][0]["trade"]["detail"] == "Closed by hand"
    assert page.client.delete(url).status_code == 204
    assert page.client.get("/api/signals").json() == []


def test_who_may_call(page: Page, outside: TestClient) -> None:
    signal_id = page.create()
    path = page.show(signal_id)["path"]
    stranger = {"x-forwarded-for": "52.89.214.238, 203.0.113.9"}  # it claims to be TradingView
    assert outside.post(path, content="buy", headers=stranger).status_code == 403
    assert outside.post("/hooks/guess", content="buy", headers=TRADINGVIEW).status_code == 404
    page.go()
    [event] = page.client.get(f"/api/signals/{signal_id}/events").json()
    assert event["outcome"] == "It came from 203.0.113.9, which is not TradingView"
    assert page.db.scalar(select(func.count()).select_from(SignalTrade)) == 0

    body = page.body(any_sender=True)
    assert page.client.put(f"/api/signals/{signal_id}", json=body).status_code == 204
    assert outside.post(path, content="buy", headers=stranger).status_code == 200
    # A new address ends the old one.
    assert page.client.post(f"/api/signals/{signal_id}/new-address").status_code == 204
    assert outside.post(path, content="buy", headers=TRADINGVIEW).status_code == 404
    page.client.cookies.clear()
    assert page.client.get("/api/signals").status_code == 401


def test_odd_requests(page: Page, outside: TestClient, engine: Engine) -> None:
    path = page.show(page.create())["path"]
    assert outside.get("/health").json() == {"status": "ok"}
    assert outside.get(path).status_code == 405
    long = outside.post(path, content="x" * 9_000, headers=TRADINGVIEW)
    assert long.status_code == 413
    odd = outside.post(path, content=b"\xff\x00buy", headers=TRADINGVIEW)
    assert odd.status_code == 200
    for _ in range(59):
        assert outside.post(path, content="?", headers=TRADINGVIEW).status_code == 200
    assert outside.post(path, content="?", headers=TRADINGVIEW).status_code == 429
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE webhook_events RENAME TO gone"))
    try:
        assert outside.post(path, content="buy", headers=TRADINGVIEW).status_code == 503
    finally:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE gone RENAME TO webhook_events"))


@pytest.mark.parametrize(
    ("change", "words"),
    [
        ({"on_long": None, "on_short": None}, "Choose what to trade"),
        ({"mode": "orders"}, "leave nothing to choose"),
        ({"entries_until": "00:00"}, "end after they start"),
        ({"close_at": "12:00"}, "before the daily closing time"),
        ({"max_age_seconds": 5}, "greater than or equal to 10"),
        ({"stop_pct": None, "accounts": [("risk", "1")]}, "needs a stop loss"),
        ({"accounts": [("lots", "1.5")]}, "whole number"),
        ({"accounts": [("capital", "150")]}, "at most 100%"),
        ({"accounts": [("lots", "1"), ("lots", "1")]}, "only appear once"),
        ({"market": "india"}, "is for another market"),
        ({"on_short": {"type": "strategy", "strategy_id": 9}}, "No such strategy"),
        ({"on_short": {"type": "contract", "instrument_id": 999, "side": "buy"}}, "No such con"),
    ],
)
def test_settings_that_cannot_work(page: Page, change: dict[str, Any], words: str) -> None:
    if "accounts" in change:
        change["accounts"] = [
            {"account_id": page.desk.account.id, "size_by": by, "size": size}
            for by, size in change["accounts"]
        ]
    reply = page.client.post("/api/signals", json=page.body(**change))
    assert reply.status_code in (404, 409, 422)
    assert words in reply.text


def test_real_money_needs_a_clear_yes(page: Page, db: Session) -> None:
    live = {
        "name": "Delta",
        "kind": "delta_live",
        "market": "crypto",
        "capital": 1000,
        "api_key": "k",
        "api_secret": "s",
    }
    reply = page.client.post("/api/accounts", json=live)
    assert reply.status_code == 201, reply.text
    account = next(
        item for item in page.client.get("/api/accounts").json() if item["name"] == "Delta"
    )
    assert (account["is_live"], account["is_active"]) == (True, False)
    assert account["limits"]["max_lots"] == 1
    url = f"/api/accounts/{account['id']}"
    assert page.client.patch(url, json={"is_active": True}).status_code == 409
    assert page.client.patch(url, json={"is_active": True, "confirm": "delta"}).status_code == 409
    assert page.client.patch(url, json={"is_active": True, "confirm": "Delta"}).is_success

    members = [{"account_id": account["id"], "size_by": "lots", "size": "1"}]
    refused = page.client.post("/api/signals", json=page.body(accounts=members))
    assert (refused.status_code, "real money" in refused.text) == (409, True)
    signal_id = page.create(accounts=members, real_money=True)
    # Changing something else does not ask again.
    change = page.body(accounts=members, name="Other")
    assert page.client.put(f"/api/signals/{signal_id}", json=change).status_code == 204
    send = f"/api/signals/{signal_id}/send"
    assert page.client.post(send, json={"message": "buy"}).status_code == 409
    assert page.client.post(send, json={"message": "buy", "real_money": True}).is_success


def test_changes_while_it_holds_something(page: Page) -> None:
    signal_id = page.create()
    url = f"/api/signals/{signal_id}"
    page.client.post(f"{url}/send", json={"message": "buy"})
    page.go()
    assert page.show(signal_id)["held"][0]["state"] == "open"
    without = page.body(accounts=[])
    assert page.client.put(url, json=without).status_code == 409
    orders = page.body(mode="orders", on_long=None, on_short=None)
    assert page.client.put(url, json=orders).status_code == 409
    more = page.body(stop_pct="3")
    assert page.client.put(url, json=more).status_code == 204
    # Switched off, it still follows the chart out.
    page.client.post(f"{url}/switch", json={"is_on": False})
    page.desk.clock.forward(1)
    page.client.post(f"{url}/send", json={"message": "exit"})
    page.go()
    assert page.show(signal_id)["held"] == []


def test_a_strategy_in_use_is_kept(page: Page, db: Session) -> None:
    strategy = {
        "underlying": "BTC",
        "enter_at": "10:00",
        "exit_at": "17:00",
        "legs": [{"side": "sell", "option": "CE", "lots": 1}],
    }
    saved = SavedStrategy(name="Short call", definition=strategy)
    db.add(saved)
    db.commit()
    signal_id = page.create(
        on_long={"type": "strategy", "strategy_id": saved.id}, on_short=None, stop_pct=None
    )
    assert page.show(signal_id)["on_long"]["name"] == "Short call"
    reply = page.client.delete(f"/api/backtests/strategies/{saved.id}")
    assert (reply.status_code, "Supertrend" in reply.text) == (409, True)
    page.client.delete(f"/api/signals/{signal_id}")
    assert page.client.delete(f"/api/backtests/strategies/{saved.id}").status_code == 204


def test_only_one_fyers_account(page: Page, db: Session) -> None:
    body = {"name": "Fyers", "kind": "fyers_live", "market": "india", "capital": 100_000}
    assert page.client.post("/api/accounts", json=body | {"market": "crypto"}).status_code == 400
    assert page.client.post("/api/accounts", json=body).status_code == 201
    again = page.client.post("/api/accounts", json=body | {"name": "Second"})
    assert (again.status_code, "already" in again.text) == (409, True)


def test_old_alerts_can_be_paged(page: Page, db: Session) -> None:
    signal_id = page.create()
    now = datetime.now(UTC) - timedelta(hours=1)
    for number in range(5):
        receiver.add_event(db, signal_id, f"{number}", sender="me", source="webhook", now=now)
    db.commit()
    url = f"/api/signals/{signal_id}/events"
    first = page.client.get(url, params={"limit": 3}).json()
    rest = page.client.get(url, params={"limit": 3, "before": first[-1]["id"]}).json()
    assert [event["body"] for event in first + rest] == ["4", "3", "2", "1", "0"]


def test_an_alert_waits_for_the_database(
    page: Page, outside: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TradingView may send an alert only once, so it is kept until it can be saved."""
    save, away = receiver._save, threading.Event()
    away.set()

    def unless_away(*args: Any) -> tuple[int, str]:
        if away.is_set():
            raise OperationalError("insert", {}, Exception("the server closed the connection"))
        return save(*args)

    monkeypatch.setattr(receiver, "_save", unless_away)
    monkeypatch.setattr(receiver, "_ANSWER_WITHIN", 0.1)
    path = page.show(page.create())["path"]
    sent = datetime.now(UTC)
    reply = outside.post(path, content="buy", headers=TRADINGVIEW)
    assert (reply.status_code, reply.json()["status"]) == (503, "Not saved yet, still trying")
    assert db.scalar(select(func.count()).select_from(WebhookEvent)) == 0
    came_back = datetime.now(UTC)
    away.clear()
    for _ in range(50):
        if not receiver._waiting:
            break
        time.sleep(0.05)
    db.rollback()
    event = db.scalars(select(WebhookEvent)).one()
    assert (event.body, event.state) == ("buy", "new")
    assert sent - timedelta(seconds=1) < event.received_at < came_back, (
        "its age counts from arrival"
    )
