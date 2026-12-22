"""The risk figures, checked against textbook formulas and by adding things up another way."""

import csv
import io
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from math import erf, exp, log, pi, sqrt

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, func, select
from sqlalchemy.orm import Session

from tests.exchange import Desk
from tests.fyers_market import FyersDesk, option
from tests.test_trading_api import desk as desk  # noqa: F401 - a fixture
from tests.test_trading_api import order
from trading.alerts.models import Alert
from trading.backtest.history import HistoryError
from trading.core.config import IST
from trading.lab.bars import Bars
from trading.orders.broker import BrokerDown
from trading.orders.models import Account, Fill, Position, RiskSnapshot
from trading.orders.requests import EntryRequest, LegRequest, request_entry
from trading.risk import closes, history, jobs, report
from trading.risk.exposure import (
    MOVES,
    VOLATILITY_CHANGES,
    Exposure,
    Holding,
    ValueAtRisk,
    value_at_risk,
    worst,
)
from trading.risk.models import ExposureSnapshot, UnderlyingCloses
from trading.risk.options import implied_volatility, value

NOW = datetime(2026, 12, 22, 5, tzinfo=UTC)


def one(number: float) -> np.ndarray:
    return np.array([number], dtype=float)


def held(**more: object) -> Holding:
    values: dict = {
        "account_id": 1, "trade_id": 1, "trade": "Test", "key": "X", "market": "india",
        "kind": "OPT", "underlying": "NIFTY", "expiry": date(2026, 12, 29),
        "expires_at": NOW + timedelta(days=30), "strike": 26_000.0, "option_type": "CE",
        "quantity": -65.0, "multiplier": 1.0, "price": 400.0, "spot": 26_000.0, "priced_at": NOW,
    }  # fmt: skip
    return Holding(**{**values, **more})  # type: ignore[arg-type]


def test_option_values_match_the_textbook() -> None:
    # Hull, Options, Futures and Other Derivatives: S 42, K 40, r 10%, volatility 20%, 6 months
    args = (one(42), one(40), one(0.5), one(0.2))
    call, put = value(*args, one(1), one(0.1))[0], value(*args, one(-1), one(0.1))[0]
    assert (round(call, 2), round(put, 2)) == (4.76, 0.81)
    assert call - put == pytest.approx(42 - 40 * exp(-0.05))
    # At expiry only the exercise value is left.
    assert value(one(42), one(40), one(0), one(0.2), one(1), one(0))[0] == pytest.approx(2)
    assert value(one(38), one(40), one(0), one(0.2), one(1), one(0))[0] == 0


def test_volatility_is_found_again_from_the_price() -> None:
    strikes = np.array([24_000.0, 26_000.0, 28_000.0])
    spot, years, call = np.full(3, 26_000.0), np.full(3, 7 / 365), np.array([-1.0, 1.0, 1.0])
    carry, chosen = np.full(3, 0.05), np.array([0.21, 0.12, 0.16])
    price = value(spot, strikes, years, chosen, call, carry)
    assert implied_volatility(price, spot, strikes, years, call, carry) == pytest.approx(
        chosen, rel=1e-4
    )
    # Nothing explains a call that costs less than exercising it brings.
    assert np.isnan(
        implied_volatility(one(900), one(26_000), one(25_000), one(0.02), one(1), one(0))
    )


def test_greeks_match_their_formulas() -> None:
    years, spot, strike = 30 / 365, 26_000.0, 26_000.0
    exposure = Exposure([held()])
    greeks, vol = exposure.greeks(), exposure.volatility[0]
    spread = vol * sqrt(years)
    d1 = (log(spot / strike) + 0.05 * years) / spread + spread / 2
    density = exp(-d1 * d1 / 2) / sqrt(2 * pi)
    cumulative = (1 + erf(d1 / sqrt(2))) / 2
    assert greeks.delta[0] == pytest.approx(-65 * cumulative * spot, rel=1e-4)
    # The value of the underlying it moves like changes by gamma, and with the price itself.
    gamma = density / (spot * spread) * spot * spot * 0.01
    assert greeks.gamma[0] == pytest.approx(-65 * gamma, rel=1e-3)
    assert greeks.vega[0] == pytest.approx(-65 * spot * density * sqrt(years) * 0.01, rel=1e-2)
    # Time passes in favour of the seller.
    assert greeks.theta[0] > 0


def test_the_stress_table() -> None:
    future = held(kind="FUT", strike=None, option_type=None, quantity=65, price=26_050.0)
    exposure = Exposure([held(), future])
    grid = exposure.grid()
    today = VOLATILITY_CHANGES.index(0), MOVES.index(0)
    assert grid[today] == pytest.approx([0, 0], abs=1e-6)  # nothing moved, nothing lost
    up, down = MOVES.index(5), MOVES.index(-5)
    assert grid[0, up, 1] == pytest.approx(65 * 26_050 * 0.05)
    # A sold call loses when the market rises or becomes nervous, never more than it moved.
    assert -65 * 1_300 < grid[1, up, 0] < 0 < grid[1, down, 0] < 65 * 400
    assert grid[3, MOVES.index(0), 0] < 0
    found = worst(grid[:, :, :1].sum(axis=2))
    assert (found.move, found.volatility_change) == (5, 50)
    assert worst(np.zeros_like(grid[:, :, 0])).result == 0


def test_holdings_that_cannot_be_judged() -> None:
    lost = held(spot=None)
    exposure = Exposure([lost])
    assert (len(exposure), exposure.unknown) == (0, [lost])
    assert exposure.grid().sum(axis=2).shape == (len(VOLATILITY_CHANGES), len(MOVES))
    # An impossible price borrows the volatility of its neighbour.
    odd = held(strike=25_000.0, price=500.0)
    both = Exposure([held(), odd])
    assert list(both.is_implied) == [True, False]
    assert both.volatility[1] == both.volatility[0]
    assert Exposure([odd]).volatility[0] == 0.20


def test_value_at_risk_reprices_past_days() -> None:
    days = [date(2026, 1, 1) + timedelta(days=n) for n in range(200)]
    rise = {day: (n - 100) / 1000 for n, day in enumerate(days)}  # -10% to +9.9%
    share = held(kind="EQ", strike=None, option_type=None, expires_at=None, quantity=10,
                 price=1000.0, underlying="SBIN")  # fmt: skip
    found = value_at_risk(Exposure([share]), {"SBIN": rise})
    assert isinstance(found, ValueAtRisk)
    results = sorted(10_000 * move for move in rise.values())
    assert found.loss_95 == pytest.approx(-(results[9] * 0.05 + results[10] * 0.95))
    assert found.beyond_95 == pytest.approx(-sum(results[:10]) / 10)
    assert (found.worst, found.worst_day, found.days) == (pytest.approx(1000), days[0], 200)
    assert found.loss_95 < found.loss_99 < found.worst
    # What is held against something that moves the same way is safe.
    against = held(kind="FUT", strike=None, option_type=None, quantity=-1, price=10_000.0)
    hedged = value_at_risk(Exposure([share, against]), {"SBIN": rise, "NIFTY": rise})
    assert isinstance(hedged, ValueAtRisk) and hedged.worst == pytest.approx(0, abs=1e-6)

    few = {"SBIN": dict(list(rise.items())[:50])}
    assert value_at_risk(Exposure([share]), few) == "There are not enough past prices of SBIN yet"
    assert value_at_risk(Exposure([]), {}) is None


def past_days(desk: Desk, name: str = "BTC", market: str = "crypto", count: int = 300) -> None:
    generator = np.random.default_rng(1)
    prices = 88_000 * np.cumprod(1 + generator.normal(0, 0.025, count))
    desk.db.add(
        UnderlyingCloses(
            market=market, underlying=name, tried_at=desk.clock(), error=None,
            days=[date(2026, 1, 1) + timedelta(days=n) for n in range(count)],
            closes=prices.tolist(),
        )
    )  # fmt: skip
    desk.db.commit()


def test_the_live_report(desk: Desk, client: TestClient) -> None:  # noqa: F811
    empty = client.get("/api/risk").json()
    assert empty["scope"] == str(desk.account.id) and empty["report"]["positions"] == 0
    assert empty["report"]["worst"] == {"result": 0, "move": 0, "volatility_change": 0}
    assert empty["report"]["warnings"] == [] and empty["report"]["value_at_risk"] is None

    desk.condor()
    desk.step(4)
    desk.watch()
    seen = client.get("/api/risk").json()["report"]
    assert seen["positions"] == 4 and seen["currency"] == "USD"
    assert seen["value_at_risk"] is None and "BTC" in seen["no_value_at_risk"]
    # 5,000 USD between the strikes of 0.01 BTC, so it can never lose more than this.
    assert -50 < seen["worst"]["result"] < 0
    assert seen["theta"] > 0 > seen["vega"]
    lines = seen["holdings"]
    for name in ("delta", "gamma", "theta", "vega"):
        assert seen[name] == pytest.approx(sum(line[name] for line in lines))
        assert seen[name] == pytest.approx(sum(row[name] for row in seen["expiries"]))
    assert [row["name"] for row in seen["underlyings"]] == ["BTC"]
    assert seen["underlyings"][0]["grid"] == seen["grid"]
    assert seen["underlyings"][0]["unrealised"] == pytest.approx(seen["unrealised"]) != 0
    assert {row["name"] for row in seen["limits"]} >= {"Loss today", "Margin", "Drawdown"}
    assert seen["stops"] == {"total": 50, "trades": 1, "without": []}

    past_days(desk)
    seen = client.get("/api/risk").json()["report"]
    assert seen["no_value_at_risk"] is None
    assert 0 < seen["value_at_risk"]["loss_95"] <= seen["value_at_risk"]["loss_99"] < 50
    assert client.get("/api/risk?scope=999").status_code == 404


def test_what_is_missing_is_said(desk: Desk, client: TestClient) -> None:  # noqa: F811
    desk.venue.spot = None
    desk.condor()
    desk.step(4)
    desk.watch()
    seen = client.get("/api/risk").json()["report"]
    assert seen["positions"] == 4 and seen["holdings"] == []
    assert any("leaves out" in warning for warning in seen["warnings"])

    # Without cover, a jump can cost more than any limit for the day.
    desk.venue.spot = Decimal(88_000)
    desk.db.expire_all()
    short = desk.db.scalars(select(Position).where(Position.instrument_id == desk.call_95)).one()
    short.quantity = Decimal(-5000)
    desk.db.commit()
    desk.watch()
    warnings = " ".join(client.get("/api/risk").json()["report"]["warnings"])
    assert "sold options without bought ones" in warnings
    assert "A daily loss limit cannot stop a sudden gap" in warnings


def test_accounts_are_added_up_only_with_their_own_kind(
    desk: Desk,
    client: TestClient,  # noqa: F811
) -> None:
    second = desk.add_account("Second")
    rupees = Account(
        name="India", kind="paper", market="india", currency="INR", capital=Decimal(500_000),
        peak_equity=Decimal(500_000), is_active=True, created_at=desk.clock(),
    )  # fmt: skip
    from trading.orders.requests import add_account

    add_account(desk.db, rupees)
    desk.db.commit()
    seen = client.get("/api/risk").json()
    assert [scope["id"] for scope in seen["scopes"]] == [
        str(rupees.id), "crypto-practice", str(desk.account.id), str(second.id),
    ]  # fmt: skip
    both = client.get("/api/risk?scope=crypto-practice").json()["report"]
    assert both["equity"] == 20_000
    assert [row["name"] for row in both["accounts"]] == ["Paper", "Second"]


def test_an_order_shows_what_it_changes(desk: Desk, client: TestClient) -> None:  # noqa: F811
    seen = client.post("/api/orders/preview", json=order(desk)).json()
    assert seen["account_worst"] == 0
    assert seen["account_worst_after"] == pytest.approx(-88_001 * 0.01 * 0.05)
    # The order can still be checked when the price for this is missing.
    desk.venue.marks = lambda _: (_ for _ in ()).throw(BrokerDown("no"))  # type: ignore[method-assign]
    seen = client.post("/api/orders/preview", json=order(desk)).json()
    assert seen["ok"] and seen["account_worst_after"] is None


def test_exposure_is_saved_every_three_minutes(desk: Desk, client: TestClient) -> None:  # noqa: F811
    now = desk.clock.now
    desk.clock.now = now.replace(minute=now.minute - now.minute % 3, second=0, microsecond=0)
    desk.watch()
    assert desk.db.scalar(select(func.count()).select_from(ExposureSnapshot)) == 0
    desk.condor()
    desk.step(4)
    for _ in range(6):
        desk.watch()
        desk.clock.forward(90)
    rows = desk.db.scalars(select(ExposureSnapshot).order_by(ExposureSnapshot.at)).all()
    assert len(rows) == 2 and all(row.at.minute % 3 == 0 for row in rows)
    assert rows[0].worst < 0 and rows[0].loss_99 is None
    results = client.get(f"/api/risk/course?scope={desk.account.id}").json()
    assert len(results["day_pnl"]) >= 2 and len(results["worst"]) >= 1


def test_a_failing_report_does_not_stop_the_stops(
    desk: Desk,
    monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    def fail(*_: object) -> None:
        raise RuntimeError("no figures")

    monkeypatch.setattr("trading.orders.monitor.save_exposure", fail)
    desk.enter((desk.perp, "buy", 10), stop_loss=Decimal(5))
    desk.step(3)
    desk.venue.prices[desk.perp] = ("80000", "80001")
    desk.watch()
    desk.step(3)
    assert desk.db.scalars(select(Position)).one().quantity == 0


# Days that are over


@pytest.fixture
def quiet(engine: Engine, db: Session) -> Iterator[Desk]:
    desk = Desk(engine, db)
    desk.clock.now = datetime(2026, 12, 21, 6, tzinfo=UTC)
    yield desk
    if desk.worker is not None:
        desk.worker.close()


def two_days(desk: Desk) -> tuple[date, date]:
    """Buy on one day, sell on the next, and be refused once."""
    desk.enter((desk.perp, "buy", 10), stop_loss=Decimal(50), strategy="Trend", name="Up")
    desk.step(3)
    desk.watch()
    desk.clock.forward(3600)
    desk.venue.prices[desk.perp] = ("88500", "88501")
    desk.watch()
    desk.clock.forward(86_400)
    desk.venue.prices[desk.perp] = ("87500", "87501")
    desk.watch()
    desk.clock.forward(180)
    desk.enter((desk.perp, "sell", 10), stop_loss=Decimal(50), strategy="Other", key="two")
    desk.step(3)
    desk.enter((desk.perp, "buy", 10), stop_loss=Decimal(5000), key="three", name="Too much")
    desk.step(3)
    desk.watch()
    return date(2026, 12, 21), date(2026, 12, 22)


def test_the_days_add_up(quiet: Desk) -> None:
    first, second = two_days(quiet)
    one_day = history.day(quiet.db, quiet.account, first, quiet.clock())
    # Bought at 88001 and worth 88500.5 at the end of the day, 0.01 BTC, 0.1 for the order.
    assert one_day["net"] == Decimal("4.895") and one_day["charges"] == Decimal("0.1")
    assert one_day["gross"] == one_day["net"] + one_day["charges"]
    assert one_day["opening_equity"] == 10_000
    assert one_day["held"] == [
        {"trade": "Up", "instrument": "DELTA:BTCUSD", "quantity": Decimal(10)}
    ]
    assert (one_day["fills"], one_day["bought"], one_day["sold"]) == (1, Decimal("880.01"), 0)
    assert one_day["is_recorded"] and one_day["trades"] == []

    next_day = history.day(quiet.db, quiet.account, second, quiet.clock())
    assert next_day["opening_equity"] == one_day["closing_equity"]
    assert next_day["net"] == Decimal("-0.105") - Decimal("10.005") + Decimal("0.005")
    assert sum(row["net"] for row in next_day["strategies"]) == next_day["net"]
    assert (next_day["orders"], next_day["orders_filled"]) == (2, 1)
    assert [row["trade"] for row in next_day["refused"]] == ["Too much"]
    # It was added up by the monitor. The fills say the same.
    fills = history.day_fills(quiet.db, quiet.account.id, second)
    assert sum(fill.fee for fill in fills) == next_day["charges"]

    # What happens after the last save is in the report of that day at once.
    quiet.enter((quiet.perp, "sell", 10), stop_loss=Decimal(50), strategy="Late", key="four")
    quiet.step(3)
    later = history.day(quiet.db, quiet.account, second, quiet.clock())
    assert later["charges"] == next_day["charges"] + Decimal("0.1")
    several = history.period(quiet.db, quiet.account, first, second, quiet.clock())
    assert several["days"][-1]["net"] == later["net"]
    assert several["summary"]["net"] == one_day["net"] + later["net"]

    nothing = history.day(quiet.db, quiet.account, first - timedelta(days=9), quiet.clock())
    assert not nothing["is_recorded"] and nothing["net"] == 0


def test_many_days(quiet: Desk) -> None:
    first, second = two_days(quiet)
    found = history.period(quiet.db, quiet.account, first, second, quiet.clock())
    assert [row["day"] for row in found["days"]] == [first, second]
    summary = found["summary"]
    assert summary["net"] == sum(row["net"] for row in found["days"])
    assert summary["best_day"]["day"] == first and summary["worst_day"]["day"] == second
    assert summary["deepest_fall"] == pytest.approx(-float(found["days"][1]["net"]))
    assert summary["sharpe"] is None  # two days say nothing
    assert found["months"][0]["net"] == summary["net"]
    assert {row["name"] for row in found["strategies"]} == {"Trend", "Other"}
    assert (
        history.period(quiet.db, quiet.account, first, first, quiet.clock())["summary"]["net"]
        == (found["days"][0]["net"])
    )


def test_figures_over_a_month(quiet: Desk) -> None:
    """Thirty days with known results, saved as the monitor saves them."""
    nets = [Decimal(20) if n % 3 else Decimal(-25) for n in range(30)]
    total, start = Decimal(0), datetime(2026, 11, 1, 12, tzinfo=UTC)
    for n, net in enumerate(nets):
        total += net
        quiet.db.add(
            RiskSnapshot(
                account_id=quiet.account.id, strategy="", at=start + timedelta(days=n), pnl=total,
                realised=total, unrealised=0, fees=n, day_pnl=net, margin=0, drawdown_pct=0,
                is_stale=False,
            )
        )  # fmt: skip
    quiet.db.commit()
    summary = history.period(
        quiet.db, quiet.account, date(2026, 11, 1), date(2026, 11, 30), quiet.clock()
    )["summary"]
    values = np.array([float(net) for net in nets])
    assert summary["net"] == sum(nets) and summary["days_gained"] == 20
    assert summary["sharpe"] == pytest.approx(values.mean() / values.std(ddof=1) * sqrt(365))
    assert summary["deepest_fall"] == 25
    assert summary["return_pct"] == pytest.approx(float(sum(nets)) / 100)


def test_the_pages_for_past_days(desk: Desk, client: TestClient) -> None:  # noqa: F811
    desk.enter((desk.perp, "buy", 10), stop_loss=Decimal(50), name="=1+1")
    desk.step(3)
    desk.watch()
    today = desk.clock().astimezone(IST).date()
    base = f"/api/risk/accounts/{desk.account.id}"
    seen = client.get(f"{base}/days/{today}").json()
    assert seen["is_recorded"] and seen["fills"] == 1
    file = client.get(f"{base}/days/{today}/fills.csv")
    rows = list(csv.DictReader(io.StringIO(file.text)))
    assert len(rows) == 1 and rows[0]["trade"] == "'=1+1"
    assert (rows[0]["price"], rows[0]["value"], rows[0]["charges"]) == ("88001", "880.01", "0.10")
    assert client.get(f"{base}/history?days=30").json()["summary"]["days"] == 1
    assert client.get("/api/risk/accounts/999/history").status_code == 404
    assert client.get("/api/risk/past-prices").json() == []


def test_a_day_is_reported_once(quiet: Desk, engine: Engine) -> None:
    two_days(quiet)
    quiet.db.execute(delete(Alert))  # the refused order's own
    quiet.db.commit()
    jobs.report_days(engine, datetime(2026, 12, 22, 14, tzinfo=UTC))  # the evening: not over
    assert quiet.db.scalars(select(Alert)).all() == []
    for _ in range(2):
        jobs.report_days(engine, datetime(2026, 12, 22, 19, tzinfo=UTC))
    alert = quiet.db.scalars(select(Alert)).one()
    assert alert.title == "Paper, 22 Dec: -10.10 USD"
    assert "Orders not filled: 1." in alert.body


# Past prices


def test_closing_prices_are_fetched_when_needed(quiet: Desk, engine: Engine) -> None:
    asked = []

    def load(item: object, first: date, last: date) -> Bars:
        asked.append((first, last))
        if len(asked) == 1:
            raise HistoryError("Delta did not answer")
        count = (last - first).days + 1
        at = np.array([(first - date(1970, 1, 1)).days + n for n in range(count)]) * 1440
        price = np.linspace(80_000, 88_000, count)
        return Bars(False, at, at + 1440, price, price, price, price, np.ones(count))

    now = quiet.clock()
    closes.refresh(engine, load, now)
    assert asked == []  # nothing is held
    quiet.enter((quiet.perp, "buy", 10), stop_loss=Decimal(50))
    quiet.step(3)
    closes.refresh(engine, load, now)
    closes.refresh(engine, load, now + timedelta(minutes=5))
    assert len(asked) == 1
    row = quiet.db.get_one(UnderlyingCloses, ("crypto", "BTC"))
    assert (row.error, row.days) == ("Delta did not answer", [])
    closes.refresh(engine, load, now + timedelta(minutes=31))
    closes.refresh(engine, load, now + timedelta(hours=2))
    quiet.db.refresh(row)
    assert len(asked) == 2 and row.error is None
    assert row.days[-1] == date(2026, 12, 20) and len(row.days) > 400
    closes.refresh(engine, load, now + timedelta(days=1))
    assert len(asked) == 3


# India


def test_an_indian_account(engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    desk = FyersDesk(engine, db, monkeypatch)
    prices = desk.exchange.prices
    prices |= {option(26_000, "CE"): 180.0, option(26_000, "PE"): 150.0}
    request = EntryRequest(
        account_id=desk.paper.id,
        legs=[
            LegRequest(desk.options[26_000, "CE"], "sell", Decimal(65)),
            LegRequest(desk.options[26_000, "PE"], "sell", Decimal(65)),
        ],
        stop_loss=Decimal(5_000),
    )
    request_entry(db, request, key="s", source="test", by="me", now=desk.clock())
    buy = EntryRequest(
        account_id=desk.paper.id,
        legs=[LegRequest(desk.share, "buy", Decimal(10))],
        stop_loss=Decimal(500),
    )
    request_entry(db, buy, key="t", source="test", by="me", now=desk.clock())
    db.commit()
    desk.go(6)
    spots = {
        position.instrument_id: position.spot
        for position in db.scalars(select(Position).where(Position.account_id == desk.paper.id))
    }
    assert spots == {
        desk.options[26_000, "CE"]: 26_010, desk.options[26_000, "PE"]: 26_010, desk.share: 1_000,
    }  # fmt: skip
    seen = report.live(db, [desk.paper], desk.clock())
    assert seen["currency"] == "INR" and len(seen["underlyings"]) == 2
    assert seen["underlyings"][0]["name"] == "NIFTY"  # the most dangerous first
    # A straddle that is sold loses about what the market moves, less what it brought in.
    up = seen["underlyings"][0]["grid"][1][MOVES.index(5)]
    assert -65 * 26_010 * 0.05 < up < -65 * (26_010 * 0.05 - 340)
    text = " ".join(seen["warnings"])
    assert "sold options without bought ones" in text and "NIFTY carries" in text
    fees = db.scalar(select(func.sum(Fill.fee)).where(Fill.account_id == desk.paper.id))
    today = history.day(db, desk.paper, date(2026, 12, 22), desk.clock())
    assert today["charges"] == fees and today["fills"] == 3
    desk.close()
