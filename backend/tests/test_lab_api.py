"""The strategy lab's pages: from an idea to a test, a search and trading."""

import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from tests.lab_market import CROSS, NOW, Exchange, add_bitcoin, add_share, bitcoin_test
from tests.test_api import sign_in
from tests.test_lab import FROM_THE_FUTURE
from trading.api import lab as page
from trading.api.main import app
from trading.instruments.models import Instrument
from trading.lab.ai import AiFailed, Model
from trading.lab.models import AiSettings, LabLive, LabMessage
from trading.lab.prices import BarStore
from trading.lab.service import LabWorker
from trading.orders.models import Account, AccountKind, Position, Trade
from trading.orders.requests import add_account
from trading.sandbox.client import Sandbox
from trading.signals.models import CODE, Signal


class Lab:
    def __init__(self, client: TestClient, worker: LabWorker, item: Instrument) -> None:
        self.client, self.worker, self.item = client, worker, item

    def post(self, path: str, body: Any = None, expect: int = 201) -> Any:
        reply = self.client.post(f"/api/lab/{path}", json=body)
        assert reply.status_code == expect, reply.text
        return reply.json() if reply.content else None

    def get(self, path: str) -> Any:
        reply = self.client.get(f"/api/lab/{path}")
        assert reply.status_code == 200, reply.text
        return reply.json()

    def version(self, code: str = CROSS) -> tuple[int, int]:
        made = self.post("strategies/code", {"code": code, "name": "Cross"})["id"]
        return made, self.get(f"strategies/{made}")["versions"][0]["id"]

    def run(self, version: int, kind: str = "test", **more: Any) -> Any:
        body = {"kind": kind, "settings": bitcoin_test(self.item.id, **more)}
        run = self.post(f"versions/{version}/runs", body)["id"]
        assert self.worker.step(threading.Event())
        return self.get(f"runs/{run}")


@pytest.fixture
def lab(engine: Engine, db: Session, client: TestClient, socket_path: str) -> Iterator[Lab]:
    sign_in(client, db)

    class Box(Sandbox):
        def __init__(self) -> None:
            super().__init__(socket_path)

    app.dependency_overrides[page.make_sandbox] = lambda: Box
    with Exchange().client as prices:
        worker = LabWorker(engine, lambda: BarStore(engine, prices, lambda: NOW), Box, lambda: NOW)
        yield Lab(client, worker, add_bitcoin(db))
    app.dependency_overrides.clear()


def account(db: Session, kind: AccountKind = AccountKind.PAPER) -> int:
    row = Account(
        name=f"My {kind}", kind=kind, market="crypto", currency="USD", capital=10_000,
        peak_equity=10_000, is_active=True, created_at=datetime.now(UTC),
        api_key_encrypted=None if kind == AccountKind.PAPER else b"1",
        api_secret_encrypted=None if kind == AccountKind.PAPER else b"1",
    )  # fmt: skip
    add_account(db, row)
    db.commit()
    return row.id


def test_code_test_and_search(lab: Lab) -> None:
    strategy, version = lab.version()
    run = lab.run(version, values={"fast": 8})
    assert run["status"] == "done", run["error"]
    assert run["symbol"] == "BTCUSD"
    [row] = lab.get("strategies")
    assert (row["tested_on"], row["versions"], row["state"]) == ("BTCUSD", 1, None)
    assert row["return_pct"] == run["result"]["summary"]["return_pct"]
    csv = lab.client.get(f"/api/lab/runs/{run['id']}/trades.csv").text.splitlines()
    assert len(csv) == run["result"]["summary"]["trades"] + 1
    ranges = {"fast": {"min": 5, "max": 10, "step": 5}, "slow": {"min": 20, "max": 40, "step": 20}}
    found = lab.run(version, "search", ranges=ranges, tries=20)
    assert found["result"]["tried"] == 4
    assert [item["kind"] for item in lab.get(f"strategies/{strategy}/runs")] == ["search", "test"]
    # A changed version keeps the old one.
    lab.post(f"strategies/{strategy}/versions", {"code": CROSS.replace("Int(5", "Int(7")})
    assert [item["number"] for item in lab.get(f"strategies/{strategy}")["versions"]] == [2, 1]


def test_what_is_refused(lab: Lab) -> None:
    strategy, version = lab.version()
    said = lab.post("strategies/code", {"code": FROM_THE_FUTURE}, 409)
    assert "prices from the future" in said["detail"]
    said = lab.post("strategies/code", {"code": "import os"}, 409)
    assert "os cannot be used" in said["detail"]
    for change, words in (
        ({"values": {"fast": 500}}, "between 2 and 60"),
        ({"capital": -1}, "capital"),
        ({"instrument_id": 999}, "contract list"),
    ):
        body = {"kind": "test", "settings": bitcoin_test(lab.item.id) | change}
        reply = lab.client.post(f"/api/lab/versions/{version}/runs", json=body)
        assert reply.status_code in (409, 422)
        assert words in reply.json()["detail"]
    assert "AI key" in lab.post(f"strategies/{strategy}/messages", {"text": "x"}, 409)["detail"]


def test_going_live(lab: Lab, db: Session) -> None:
    strategy, version = lab.version()
    paper = account(db)
    held = {"type": "contract", "instrument_id": lab.item.id}
    shared = {
        "instrument_id": lab.item.id, "timeframe": "15m", "trade_as": "perpetual",
        "values": {"fast": 8},
    }  # fmt: skip
    body = {
        "name": "Cross",
        "settings": shared,
        "on_long": held | {"side": "buy"},
        "on_short": held | {"side": "sell"},
        "stop_pct": "5",
        "accounts": [{"account_id": paper, "size_by": "lots", "size": "1"}],
    }
    lab.post(f"versions/{version}/live", body)
    [live] = lab.get("live")
    assert (live["symbol"], live["strategy_id"], live["version"]) == ("BTCUSD", strategy, 1)
    assert live["settings"]["values"] == {"fast": 8, "slow": 20}
    signal = db.scalars(select(Signal)).one()
    assert (signal.source, signal.tag) == (CODE, "AI1 Cross")
    # It is not one of TradingView's, and a strategy that trades cannot be removed.
    assert lab.client.get("/api/signals").json() == []
    assert lab.client.delete(f"/api/lab/strategies/{strategy}").status_code == 409

    # Real money needs a test of exactly these settings.
    real = account(db, AccountKind.DELTA_LIVE)
    db.get_one(Account, real).is_active = True
    db.commit()
    body["accounts"] = [{"account_id": real, "size_by": "lots", "size": "1"}]
    assert "real money" in lab.post(f"versions/{version}/live", body, 409)["detail"]
    body["real_money"] = True
    assert "Test this version" in lab.post(f"versions/{version}/live", body, 409)["detail"]
    lab.run(version, values={"fast": 9})
    assert "Test this version" in lab.post(f"versions/{version}/live", body, 409)["detail"]
    lab.run(version, values={"fast": 8})
    lab.post(f"versions/{version}/live", body)
    assert len(db.scalars(select(LabLive)).all()) == 2


def test_the_results_of_a_forward_test(lab: Lab, db: Session) -> None:
    """Closed and open trades, by account, next to the test of the same settings."""
    _, version = lab.version()
    first, second = account(db), account(db, AccountKind.DELTA_LIVE)
    db.get_one(Account, second).is_active = True
    db.commit()
    run = lab.run(version, values={"fast": 8})
    members = [{"account_id": each, "size_by": "lots", "size": "1"} for each in (first, second)]
    body = {
        "name": "Cross",
        "settings": {
            "instrument_id": lab.item.id, "timeframe": "15m", "trade_as": "perpetual",
            "values": {"fast": 8},
        },
        "on_long": {"type": "contract", "instrument_id": lab.item.id, "side": "buy"},
        "on_short": {"type": "contract", "instrument_id": lab.item.id, "side": "sell"},
        "accounts": members,
        "real_money": True,
    }  # fmt: skip
    lab.post(f"versions/{version}/live", body)
    [live] = lab.get("live")
    assert live["results"] == []
    summary = run["result"]["summary"]
    assert live["test"] == {
        "run_id": run["id"], "trades": summary["trades"], "win_rate": summary["win_rate"],
        "return_pct": summary["return_pct"],
    }  # fmt: skip

    tag, now = live_tag(db), datetime.now(UTC)
    for account_id, realised, held in (
        (first, 30, 0),
        (first, -10, 0),
        (first, 0, 2),
        (second, 5, 0),
    ):
        trade = Trade(
            account_id=account_id, strategy=tag, name="BTC", margin=0,
            closed_at=None if held else now,
        )  # fmt: skip
        db.add(trade)
        db.flush()
        db.add(
            Position(
                trade_id=trade.id, instrument_id=lab.item.id, account_id=account_id, quantity=held,
                average_price=100, multiplier=1, realised=realised, fees=1, mark=110, mark_at=now,
            )
        )  # fmt: skip
    db.commit()
    [live] = lab.get("live")
    figures = [
        (item["trades"], item["won"], *(float(item[name]) for name in ("net", "open_net", "fees")))
        for item in live["results"]
    ]
    assert figures == [(2, 1, 18, 19, 3), (1, 1, 4, 0, 1)]


def live_tag(db: Session) -> str:
    return db.scalars(select(Signal.tag)).one()


def test_what_can_be_held(lab: Lab, db: Session) -> None:
    share = add_share(db)
    assert [item["name"] for item in lab.get(f"choices/{share.id}")] == ["NSE:SBIN"]
    assert lab.get(f"choices/{lab.item.id}")[0]["kind"] == "PERP"


def test_the_ai_key(lab: Lab, db: Session) -> None:
    class Fake:
        def __init__(self, key: str, _: str) -> None:
            self.key = key

        def models(self) -> list[Model]:
            if self.key != "good":
                raise AiFailed("The AI key was not accepted")
            return [Model("new", "New"), Model("old", "Old")]

    app.dependency_overrides[page.make_claude] = lambda: Fake
    assert lab.get("ai")["model"] is None
    assert lab.client.put("/api/lab/ai", json={"key": "bad"}).status_code == 409
    assert db.get(AiSettings, 1) is None
    assert len(lab.client.put("/api/lab/ai", json={"key": "good"}).json()) == 2
    assert lab.get("ai")["model"] == {"id": "new", "name": "New"}
    lab.client.put("/api/lab/ai", json={"model": "old"})
    shown = lab.get("ai")
    assert shown["model"]["id"] == "old"
    assert "good" not in str(shown)

    made = lab.post("strategies", {"text": "Buy low\nSell high", "source": "plot(close)"})["id"]
    found = lab.get(f"strategies/{made}")
    assert found["name"] == "Buy low"
    assert found["messages"][0]["state"] == "waiting"
    assert lab.get("strategies")[0]["state"] == "writing"
    lab.post(f"strategies/{made}/messages", {"text": "Hurry"}, 409)
    lab.post(f"messages/{found['messages'][0]['id']}/cancel", None, 204)
    assert db.scalars(select(LabMessage.state)).one() == "cancelled"
    assert lab.client.delete("/api/lab/ai").status_code == 204
    assert lab.get("ai")["model"] is None


def test_everything_needs_a_login(client: TestClient) -> None:
    for path in ("ai", "strategies", "live", "runs/1", "examples"):
        assert client.get(f"/api/lab/{path}").status_code == 401
