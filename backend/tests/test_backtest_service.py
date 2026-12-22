"""The worker, the report and the API."""

import threading
from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from tests.test_api import sign_in
from tests.test_backtest import FakeSource, flat
from trading.backtest import report, service, variants
from trading.backtest.definition import Period, Strategy, Underlying
from trading.backtest.engine import LegResult, Outcome, Skipped, Trade
from trading.backtest.history import midnight
from trading.backtest.models import BacktestRun
from trading.backtest.service import Backtester
from trading.backtest.templates import templates

FIRST = date(2026, 1, 1)
STRADDLE = {
    "underlying": "BTC",
    "legs": [
        {"side": "sell", "option": "CE", "lots": 1000, "stop_pct": 30},
        {"side": "sell", "option": "PE", "lots": 1000, "stop_pct": 30},
    ],
    "enter_at": "09:30",
    "exit_at": "17:00",
}
PERIOD = {"first_day": "2026-12-01", "last_day": "2026-12-05", "capital": 1000, "slippage_pct": 1}


def trades(nets: list[float], worst: float = 0) -> Outcome:
    """One trade a day, each with the given result."""
    outcome = Outcome()
    for number, net in enumerate(nets):
        day = FIRST + timedelta(days=number)
        at = midnight(day) + 600
        leg = LegResult(
            0, "X", 1, "CE", day, "buy", 1, 1, at, 100, at + 60, 100 + net + 3, "time", 2, 3
        )
        lowest = min(net, worst)
        outcome.trades.append(Trade(day, day, 0, at, at + 60, "time", lowest, 50, 1, [leg]))
        outcome.calendar.append(day)
        outcome.days += 1
    return outcome


def build(outcome: Outcome, capital: float = 1000) -> dict[str, Any]:
    period = Period(first_day=FIRST, last_day=date(2026, 12, 1), capital=capital)
    return report.build(outcome, Strategy.model_validate(STRADDLE), period)


def test_the_headline_numbers() -> None:
    seen = build(trades([100, -50, -30, 200, -20], worst=-40))
    summary = seen["summary"]
    assert (summary["trades"], summary["net"], summary["fees"], summary["slippage"]) == (
        5, pytest.approx(200), 15, 10,
    )  # fmt: skip
    assert summary["gross"] == pytest.approx(225)
    assert summary["net_if_slippage_doubled"] == pytest.approx(190)
    assert summary["win_rate"] == 40
    assert summary["profit_factor"] == pytest.approx(3)
    assert summary["losing_streak"] == 2
    assert summary["yearly_pct"] is None  # five days say nothing about a year
    # From 1,100 it fell to 1,020 by the third day, and to 980 inside the fourth.
    fall = seen["drawdown"]
    assert (fall["amount"], fall["percent"]) == (pytest.approx(120), pytest.approx(120 / 11))
    assert fall["from"].startswith("2026-01-01") and fall["to"].startswith("2026-01-04")
    assert fall["recovered"].startswith("2026-01-04")
    assert [point["money"] for point in seen["curve"]] == pytest.approx(
        [1100, 1050, 1020, 1220, 1200]
    )
    assert seen["months"] == [{"year": 2026, "month": 1, "net": pytest.approx(200)}]


def test_a_year_and_its_two_parts() -> None:
    seen = build(trades([10.0] * 70 + [-5.0] * 30))
    assert seen["summary"]["yearly_pct"] == pytest.approx(550 / 100 * 365.25 / 1000 * 100)
    first, second = seen["halves"]
    assert (first["trades"], first["net"], second["trades"], second["net"]) == (70, 700, 30, -150)
    assert seen["chance"]["lost_money_pct"] == 0
    low, middle, high = seen["chance"]["net"]
    assert low < middle < high
    assert middle == pytest.approx(550, abs=20)
    assert seen["warnings"] == [
        "It made money in the first 70% of the period and lost money after that."
    ]


def test_warnings() -> None:
    outcome = trades([500.0] + [-11.0] * 39)
    outcome.skipped = [Skipped(FIRST, "No prices for X on 01 Jan 2026")] * 5
    outcome.unconfirmed_lots = 2
    words = " ".join(build(outcome, capital=30)["warnings"])
    for part in (
        "does not cover the estimated margin",
        "Without the best trade",
        "5 of 40 days were left out",
        "lot size of 2 early trades",
        "The profit disappears if slippage is twice as high",
    ):
        assert part in words
    assert "wiped out" in " ".join(build(trades([-600, -600]))["warnings"])
    assert "Only 2 trades" in " ".join(build(trades([1, 1]))["warnings"])


def test_a_report_without_trades() -> None:
    seen = build(Outcome())
    assert (seen["summary"]["trades"], seen["summary"]["sharpe"], seen["chance"]) == (0, None, None)


def test_walk_forward_only_uses_what_was_known() -> None:
    good, bad = trades([5.0] * 50 + [-5.0] * 50), trades([-5.0] * 50 + [5.0] * 50)
    seen = report.walk_forward(
        {"As it is": good.trades, "Other": bad.trades}, good.calendar, parts=5
    )
    assert seen is not None
    # Parts of 20 days. The first is good until day 50, and stays ahead until the end.
    assert [step["version"] for step in seen["steps"]] == ["As it is"] * 4
    assert [step["net"] for step in seen["steps"]] == [100, 0, -100, -100]
    assert (seen["net"], seen["net_unchanged"]) == (-100, -100)


def test_nearby_versions() -> None:
    near = variants.nearby(Strategy.model_validate(STRADDLE))
    assert list(near) == [
        "Enter 15 minutes earlier",
        "Enter 15 minutes later",
        "Exit 15 minutes earlier",
        "Exit 15 minutes later",
        "Stops 20% tighter",
        "Stops 20% wider",
        "Strikes a step closer",
        "Strikes a step further away",
    ]
    assert near["Enter 15 minutes earlier"].enter_at.isoformat() == "09:15:00"
    assert near["Stops 20% wider"].legs[0].stop_pct == pytest.approx(36)
    assert [leg.strike.value for leg in near["Strikes a step closer"].legs] == [-1, -1]
    # 09:16 is the earliest entry in India, so one version is not possible.
    india = STRADDLE | {"underlying": "NIFTY", "enter_at": "09:20", "exit_at": "15:15"}
    assert "Enter 15 minutes earlier" not in variants.nearby(Strategy.model_validate(india))


@pytest.mark.parametrize("underlying", list(Underlying))
def test_templates_are_valid(underlying: Underlying) -> None:
    for name, about, strategy in templates(underlying):
        assert name and about
        assert Strategy.model_validate(strategy.model_dump(mode="json")) == strategy


@pytest.fixture
def source() -> FakeSource:
    return FakeSource()


@pytest.fixture
def worker(engine: Engine, source: FakeSource) -> Backtester:
    return Backtester(engine, lambda *_: source)


@pytest.fixture
def user(client: TestClient, db: Session) -> Iterator[TestClient]:
    sign_in(client, db)
    yield client


def start(user: TestClient, **more: Any) -> int:
    saved = user.post("/api/backtests/strategies", json={"name": "A", "definition": STRADDLE})
    strategy_id = saved.json()["id"] if saved.status_code == 201 else 1
    body = {"definition": STRADDLE, "period": PERIOD, **more}
    reply = user.post(f"/api/backtests/strategies/{strategy_id}/runs", json=body)
    assert reply.status_code == 202, reply.text
    return int(reply.json()["id"])


def test_from_request_to_report(user: TestClient, worker: Backtester) -> None:
    run_id = start(user)
    assert user.get(f"/api/backtests/runs/{run_id}").json()["status"] == "waiting"
    assert worker.step(threading.Event())
    assert not worker.step(threading.Event())
    seen = user.get(f"/api/backtests/runs/{run_id}").json()
    assert (seen["status"], seen["progress"], seen["strategy_name"]) == ("done", 100, "A")
    # Sold and bought back at 500 with 1% slippage, for 2 BTC on 5 days.
    assert seen["result"]["summary"]["net"] == pytest.approx(-5 * 2 * 10)
    assert seen["result"]["versions_tried"] == 1

    page = user.get(f"/api/backtests/runs/{run_id}/trades").json()
    assert page["total"] == len(page["trades"]) == 5
    assert page["trades"][0]["legs"][0]["opened_price"] == 495
    text = user.get(f"/api/backtests/runs/{run_id}/trades.csv").text.splitlines()
    assert len(text) == 11
    assert text[1] == (
        "1,sell,CE,50000,2026-12-01,1000,1,2026-12-01 09:30,495.00,"
        "2026-12-01 17:00,505.00,time,0.00,-10.00,-20.00"
    )
    [listed] = user.get("/api/backtests/strategies").json()
    assert listed["last_run"]["summary"]["trades"] == 5

    second = start(user, definition=STRADDLE | {"enter_at": "09:45"})
    worker.step(threading.Event())
    assert user.get(f"/api/backtests/runs/{second}").json()["result"]["versions_tried"] == 2


def test_robustness(user: TestClient, worker: Backtester) -> None:
    run_id = start(user, kind="robustness")
    worker.step(threading.Event())
    seen = user.get(f"/api/backtests/runs/{run_id}").json()
    assert seen["status"] == "done", seen["error"]
    result = seen["result"]
    assert result["versions"][0]["name"] == "As it is"
    assert (len(result["versions"]), result["compared"], result["profitable"]) == (9, 8, 0)
    assert result["walk_forward"] is None  # five days are too few


def test_a_test_can_be_cancelled(
    user: TestClient, worker: Backtester, source: FakeSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = start(user)
    assert user.post(f"/api/backtests/runs/{waiting}/cancel").status_code == 204
    assert user.get(f"/api/backtests/runs/{waiting}").json()["status"] == "cancelled"
    assert not worker.step(threading.Event())

    running, begun = start(user), threading.Event()
    slow = source.fetch

    def fetch(*args: Any) -> Any:
        begun.set()
        threading.Event().wait(0.6)
        return slow(*args)

    monkeypatch.setattr(source, "fetch", fetch)
    thread = threading.Thread(target=worker.step, args=(threading.Event(),))
    thread.start()
    assert begun.wait(5)
    user.post(f"/api/backtests/runs/{running}/cancel")
    thread.join(10)
    assert user.get(f"/api/backtests/runs/{running}").json()["status"] == "cancelled"


def test_a_restart_runs_it_again(
    user: TestClient, worker: Backtester, source: FakeSource, engine: Engine, db: Session
) -> None:
    run_id = start(user)
    # Asked to end while a test runs: it goes back to the queue and loses no attempt.
    stop = threading.Event()
    slow = source.fetch

    def fetch(*args: Any) -> Any:
        stop.set()
        threading.Event().wait(0.6)
        return slow(*args)

    source.fetch = fetch  # type: ignore[method-assign]
    worker.step(stop)
    run = db.scalars(select(BacktestRun)).one()
    assert (run.status, run.attempts) == ("waiting", 0)

    # Killed without warning: it still says running.
    db.execute(update(BacktestRun).values(status="running", attempts=1))
    db.commit()
    source.fetch = slow  # type: ignore[method-assign]
    worker.recover()
    worker.step(threading.Event())
    assert user.get(f"/api/backtests/runs/{run_id}").json()["status"] == "done"

    # Killed every time: give up instead of trying forever.
    db.execute(update(BacktestRun).values(status="running", attempts=3))
    db.commit()
    worker.recover()
    seen = user.get(f"/api/backtests/runs/{run_id}").json()
    assert (seen["status"], "three times" in seen["error"]) == ("failed", True)


def test_problems_are_explained(
    user: TestClient, worker: Backtester, source: FakeSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    late = start(user, period=PERIOD | {"first_day": "2030-01-01", "last_day": "2030-01-02"})
    worker.step(threading.Event())
    seen = user.get(f"/api/backtests/runs/{late}").json()
    assert (seen["status"], seen["error"][:20]) == ("failed", "Prices are available")

    broken = start(user)
    monkeypatch.setattr(service.Backtest, "run", lambda *_: 1 / 0)
    worker.step(threading.Event())
    seen = user.get(f"/api/backtests/runs/{broken}").json()
    assert "server log" in seen["error"]


def test_a_deleted_strategy_takes_its_tests_along(
    user: TestClient, worker: Backtester, db: Session
) -> None:
    run_id = start(user)
    worker.step(threading.Event())
    assert user.delete("/api/backtests/strategies/1").status_code == 204
    assert user.get(f"/api/backtests/runs/{run_id}").status_code == 404
    assert db.scalars(select(BacktestRun)).all() == []


def test_strategies_are_checked(user: TestClient) -> None:
    def save(name: str = "A", **change: Any) -> int:
        body = {"name": name, "definition": STRADDLE | change}
        return user.post("/api/backtests/strategies", json=body).status_code

    assert save() == 201
    assert save() == 409
    assert save("B", exit_at="09:00") == 422
    assert save("B", underlying="NIFTY") == 422  # 17:00 is after the market closes
    assert save("B", legs=[]) == 422
    assert save("B", trail=True) == 422
    options = user.get("/api/backtests/options").json()
    assert options["fyers"] == "none"
    assert [item["key"] for item in options["underlyings"]][:3] == [
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
    ]
    assert flat(1).minutes.size == 1440
