"""The Open interest page's API, its alerts and the monthly goal."""

import threading
from collections.abc import Iterator
from datetime import date, datetime, time, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select, update
from sqlalchemy.orm import Session

from tests.test_api import sign_in
from tests.test_autorun import at
from tests.test_backtest import DAY, FakeSource
from tests.test_oi import BREAK, RULE, LiveFlow, a_day
from trading.alerts.models import Alert
from trading.api import oi as oi_api
from trading.backtest.definition import Underlying
from trading.backtest.history import HistoryError
from trading.backtest.models import BacktestRun, BacktestTrade, SavedStrategy
from trading.oi import goal
from trading.oi.flow import Flow
from trading.oi.models import OiWatch
from trading.oi.watcher import Watcher
from trading.simulator.models import SimulatorLoad
from trading.simulator.service import Desk, Loader

RULES = {"start": "09:30", "signal": {"until": "15:00"}}


@pytest.fixture
def signed_in(client: TestClient, db: Session) -> TestClient:
    sign_in(client, db)
    return client


@pytest.fixture
def source(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> FakeSource:
    source = a_day()
    desk = Desk(engine, lambda *_: source)
    monkeypatch.setattr(oi_api, "desk", lambda: desk)
    return source


def test_a_past_day_is_downloaded_once(
    signed_in: TestClient, engine: Engine, source: FakeSource, db: Session
) -> None:
    body = {"underlying": "BTC", "day": str(DAY), "rule": RULES}
    first = signed_in.post("/api/oi/day", json=body).json()
    assert first["state"] == "loading"
    assert Loader(engine, lambda *_: source).step(threading.Event()) is True
    assert db.scalars(select(SimulatorLoad.status)).all() == ["done"]
    calls = len(source.asked)
    found = signed_in.post("/api/oi/day", json=body).json()
    assert (found["state"], found["live"]) == ("ready", False)
    view = found["view"]
    assert view["signal"]["minute"] == BREAK + 12
    assert view["signal"]["after"]["price"] == 500
    rows, strikes = len(view["minutes"]), len(view["strikes"])
    for name in ("spot", "pcr", "max_pain", "scores"):
        assert len(view[name]) == rows
    assert (len(view["calls"]), len(view["calls"][0])) == (rows, strikes)
    moment = signed_in.post("/api/oi/moment", json=body | {"minute": BREAK + 13}).json()["view"]
    assert moment["minute"] == BREAK + 12
    assert moment["reading"]["fires"] is True
    assert "contracts" not in moment
    assert [row["strike"] for row in moment["rows"]] == view["strikes"]
    assert len(source.asked) == calls


def test_days_without_a_market(signed_in: TestClient, source: FakeSource) -> None:
    body = {"underlying": "NIFTY", "day": "2026-12-13", "rule": RULES}
    found = signed_in.post("/api/oi/day", json=body).json()
    assert (found["state"], found["error"]) == ("failed", "The market was closed on 13 Dec 2026")
    ahead = str(date.today() + timedelta(days=9))  # noqa: DTZ011
    assert signed_in.post("/api/oi/day", json=body | {"day": ahead}).status_code == 422
    wrong = body | {"rule": {"start": "15:30", "signal": {"until": "15:00"}}}
    assert signed_in.post("/api/oi/day", json=wrong).status_code == 422
    today = signed_in.post("/api/oi/day", json=body | {"day": None}).json()
    assert "needs a Fyers login" in today["error"]


def test_options_and_watches(signed_in: TestClient, db: Session) -> None:
    found = signed_in.get("/api/oi/options").json()
    assert {item["key"] for item in found["underlyings"]} == {str(item) for item in Underlying}
    assert found["underlyings"][0]["setups"][0]["definition"]["signal"]["setup"] == "wall"
    assert found["watches"] == []
    saved = signed_in.put("/api/oi/watches/NIFTY", json=RULES).json()
    assert (saved["start"], saved["is_running"]) == ("09:30:00", False)
    signed_in.put("/api/oi/watches/NIFTY", json=RULES | {"start": "10:00"})
    [watch] = signed_in.get("/api/oi/options").json()["watches"]
    assert watch["start"] == "10:00:00"
    assert signed_in.delete("/api/oi/watches/NIFTY").status_code == 204
    assert db.scalar(select(func.count()).select_from(OiWatch)) == 0


class Book:
    def __init__(self) -> None:
        self.live = LiveFlow()

    def expiries(self, underlying: Underlying, now: datetime) -> list[date]:
        return [now.date()]

    def flow(self, underlying: Underlying, expiry: date, now: datetime) -> Flow | None:
        return self.live(underlying, expiry, now)


@pytest.fixture
def watched(engine: Engine, db: Session) -> Iterator[tuple[Book, Any]]:
    book, clock = Book(), [at("09:00")]
    watcher = Watcher(engine, book, lambda: clock[0])  # type: ignore[arg-type]
    db.add(
        OiWatch(
            underlying="BTC", start=time(9, 30), rule=RULE.model_dump(mode="json"), created_by="me"
        )
    )
    db.commit()

    def look(moment: str) -> OiWatch:
        clock[0] = at(moment)
        watcher.step()
        db.expire_all()
        return db.get_one(OiWatch, "BTC")

    yield book, look


def test_one_alert_when_the_signal_comes(watched: tuple[Book, Any], db: Session) -> None:
    _, look = watched
    assert look("09:00").decided_on is None
    assert look("12:11").decided_on is None
    watch = look("12:12")
    assert watch.decided_on == at("12:12").date()
    assert watch.outcome is not None and watch.outcome["direction"] == "up"
    look("12:15")
    [alert] = db.scalars(select(Alert)).all()
    assert alert.title.startswith("BTC: open interest points up, score ")
    assert "buy the 51,000 call" in alert.body and "Nothing was ordered" in alert.body


def test_old_news_and_quiet_days_send_no_alert(watched: tuple[Book, Any], db: Session) -> None:
    book, look = watched
    book.live.problem = HistoryError("Delta did not answer")
    assert look("12:12").problem == "Delta did not answer"
    book.live.problem = None
    watch = look("12:40")
    assert (watch.outcome or {})["minute"] == BREAK + 12
    book.live.source = a_day(leave=False, day=at("00:00").date())
    db.execute(update(OiWatch).values(decided_on=None))
    db.commit()
    watch = look("15:11")
    assert (watch.decided_on, watch.outcome) == (at("15:11").date(), None)
    assert db.scalar(select(func.count()).select_from(Alert)) == 0


# The monthly goal


def test_a_goal_from_a_win_rate() -> None:
    found = goal.check(
        goal.invented(50, 200, 100), trades_a_month=20, target=2000, usual_loss=100, risk_pct=1
    )
    assert found.average == pytest.approx(1000)  # 50 a trade
    assert found.times == pytest.approx(2)
    assert found.capital == pytest.approx(20_000)  # 200 at risk is 1%
    assert 5 < found.losing_months_pct < 10
    assert found.low < 1000 < found.high
    losing = goal.check(
        goal.invented(30, 200, 100), trades_a_month=20, target=2000, usual_loss=100, risk_pct=1
    )
    assert (losing.times, losing.capital) == (None, None)
    assert losing.losing_year_pct > 80


def test_a_goal_from_a_test(signed_in: TestClient, db: Session) -> None:
    saved = SavedStrategy(name="Mine", definition={})
    db.add(saved)
    db.flush()
    run = BacktestRun(
        strategy_id=saved.id, kind="test", status="done", definition={},
        period={"first_day": "2026-01-01", "last_day": "2026-03-31"},
        result={"currency": "INR", "summary": {"trades": 12, "net": 600.0}},
    )  # fmt: skip
    db.add(run)
    db.flush()
    for number in range(1, 13):
        db.add(
            BacktestTrade(
                run_id=run.id,
                number=number,
                entered_at=at("10:00"),
                exited_at=at("11:00"),
                expiry=DAY,
                reason="time",
                gross=0,
                slippage=0,
                fees=0,
                worst=0,
                margin=0,
                legs=[],
                net=200.0 if number % 2 else -100.0,
            )  # fmt: skip
        )
    db.commit()
    [listed] = signed_in.get("/api/oi/tests").json()
    assert (listed["name"], listed["trades"]) == ("Mine", 12)
    found = signed_in.post("/api/oi/goal", json={"target": 20_000, "run_id": run.id}).json()
    assert found["currency"] == "INR"
    assert found["trades"] == pytest.approx(12 / (90 / 30.44))
    assert found["average"] == pytest.approx(50 * found["trades"])
    assert found["capital"] == pytest.approx(100 * found["times"] / 0.01)
    assert signed_in.post("/api/oi/goal", json={"target": 1, "run_id": 0}).status_code == 404
