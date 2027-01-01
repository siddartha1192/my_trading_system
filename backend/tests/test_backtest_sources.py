"""Past prices from Delta and Fyers, in the formats they send."""

import json
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from tests.conftest import fixture_for
from trading.backtest import sources
from trading.backtest.definition import Leg, Period, Strategy, Strike, Underlying
from trading.backtest.engine import Backtest
from trading.backtest.history import History, HistoryError, NotSaved, day_of, midnight
from trading.backtest.sources import DeltaSource, FyersSource
from trading.core.crypto import encrypt
from trading.fyers import connection
from trading.instruments.models import Market
from trading.instruments.sync import sync_market

TODAY = date(2026, 12, 22)
NOW = datetime(2026, 12, 22, 5, 0, tzinfo=UTC)


def product(kind: str, strike: int, **more: Any) -> dict[str, Any]:
    """From GET /v2/products, with the fields that are used."""
    return {
        "symbol": f"{kind}-BTC-{strike}-011226",
        "contract_type": "call_options" if kind == "C" else "put_options",
        "strike_price": str(strike),
        "launch_time": "2026-11-28T14:30:16Z",
        "settlement_time": "2026-12-01T12:00:00Z",
        "settlement_price": "0",
        "notional_type": "vanilla",
        "contract_value": "0.001",
        "taker_commission_rate": "0.0001",
        "product_specs": {"premium_commission_rate": "0.035"},
        **more,
    }


def delta(reply: Any) -> DeltaSource:
    return DeltaSource(httpx.Client(transport=httpx.MockTransport(reply)), pause=0)


def test_delta_calls_may_go_out_together_but_not_too_many(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"now": 100.0}
    sent: list[float] = []
    limited = {"left": 0}

    def reply(_: httpx.Request) -> httpx.Response:
        sent.append(clock["now"])
        if limited["left"]:
            limited["left"] -= 1
            return httpx.Response(429, json={}, headers={"x-rate-limit-reset": "60000"})
        return httpx.Response(200, json={"success": True, "result": []})

    def sleep(seconds: float) -> None:
        clock["now"] += seconds

    monkeypatch.setattr("trading.backtest.sources.time.monotonic", lambda: clock["now"])
    monkeypatch.setattr("trading.backtest.sources.time.sleep", sleep)
    client = httpx.Client(transport=httpx.MockTransport(reply))
    source = DeltaSource(client, pause=0.1, burst=5)

    def ask(times: int) -> list[float]:
        sent.clear()
        for _ in range(times):
            source.fetch("X", date(2026, 12, 1), date(2026, 12, 1), None)
        return [round(at - 100, 3) for at in sent]

    assert ask(7) == [0, 0, 0, 0, 0, 0.1, 0.2]
    clock["now"] += 0.2  # two more may go out early by now
    assert ask(3) == [0.4, 0.4, 0.5]
    # After Delta says no, nothing is sent until it allows it, and then one by one.
    clock["now"] = 200.0
    limited["left"] = 1
    assert ask(3) == [100, 160, 160.1, 160.2]


def test_delta_reads_the_next_day_along() -> None:
    asked = []

    def reply(request: httpx.Request) -> httpx.Response:
        start, end = (int(request.url.params[name]) // 60 for name in ("start", "end"))
        asked.append((day_of(start), day_of(end)))
        return httpx.Response(200, json={"success": True, "result": []})

    client = httpx.Client(transport=httpx.MockTransport(reply))
    source = DeltaSource(client, pause=0, ahead=1)
    first, second = date(2026, 12, 1), date(2026, 12, 2)
    assert list(source.fetch("X", first, first, date(2026, 12, 9))) == [first, second]
    assert list(source.fetch("X", first, first, first)) == [first]  # it expires that day
    assert list(DeltaSource(client, pause=0).fetch("X", first, first, None)) == [first]
    assert asked == [(first, second), (first, first), (first, first)]


def test_delta_contracts() -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v2/products"
        assert request.url.params["expiry"] == "2026-12-01"
        rows = [
            product("C", 62000),
            product("P", 62000, settlement_price="721.64194444442"),
            product("C", 61800, settlement_price=None),  # listed, but never opened
            product("C", 60000, notional_type="inverse"),
        ]
        return httpx.Response(200, json={"success": True, "result": rows, "meta": {}})

    call, put = delta(reply).contracts(Underlying.BTC, date(2026, 12, 1), monthly=False)
    assert (call.symbol, call.kind, call.strike, call.size) == (
        "MARK:C-BTC-62000-011226", "CE", 62000, 0.001,
    )  # fmt: skip
    assert call.expires_at == midnight(date(2026, 12, 1)) + 17 * 60 + 30
    assert (put.kind, put.settlement) == ("PE", 721.64194444442)
    assert (put.fee_rate, put.fee_cap) == (0.0001, 0.035)


def test_delta_candles_are_split_by_day_in_india() -> None:
    start = midnight(date(2026, 12, 1)) * 60
    asked: list[dict[str, str]] = []

    def reply(request: httpx.Request) -> httpx.Response:
        asked.append(dict(request.url.params))
        candle = {"open": 1, "high": 4, "low": 0.5, "close": 2, "volume": None}
        # Newest first, as it sends them.
        rows = [{**candle, "time": start + offset * 60} for offset in (1441, 1440, 5, 0, -1)]
        return httpx.Response(200, json={"success": True, "result": rows})

    days = delta(reply).fetch("MARK:X", date(2026, 12, 1), date(2026, 12, 20), None)
    assert {day.day: prices.minutes.tolist() for day, prices in days.items()} == {
        1: [0, 5],
        2: [0, 1],
    }
    assert days[date(2026, 12, 1)].high.tolist() == [4, 4]
    [query] = asked
    # Two days at a time, because a reply is cut off after 4,000 minutes.
    assert int(query["end"]) - int(query["start"]) == (2 * 1440 - 1) * 60


def test_delta_waits_when_it_is_told_to(monkeypatch: pytest.MonkeyPatch) -> None:
    waited: list[float] = []
    monkeypatch.setattr(sources.time, "sleep", waited.append)
    replies = iter(
        [
            httpx.Response(429, json={"success": False}, headers={"X-RATE-LIMIT-RESET": "4000"}),
            httpx.Response(502, text="bad gateway"),
            httpx.Response(200, json={"success": True, "result": []}),
        ]
    )
    source = delta(lambda _: next(replies))
    assert source.fetch("X", TODAY, TODAY, None)[TODAY].minutes.tolist() == []
    assert max(waited) == pytest.approx(4, abs=0.1)

    source = delta(lambda _: httpx.Response(400, json={"success": False}))
    with pytest.raises(HistoryError, match="error 400"):
        source.fetch("X", TODAY, TODAY, None)


class FakeFyers:
    """Nifty at 25,900 from 14 to 21 December 2026, with an expiry on the 15th."""

    def __init__(self) -> None:
        self.calls: Counter[str] = Counter()
        self.asked: list[dict[str, str]] = []
        self.error: dict[str, Any] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        name = request.url.path.rpartition("/")[2]
        query = dict(request.url.params)
        self.calls[name] += 1
        self.asked.append({"path": request.url.path, **query})
        assert request.headers["Authorization"] == "ABC-100:token"
        if self.error and "expired" in request.url.path:
            return httpx.Response(200, json=self.error)
        if name == "expiry-dates":
            dates = {"futures": ["2026-11-24"], "options": ["2026-12-08", "2026-12-15"]}
            return httpx.Response(200, json={"s": "ok", "data": {"expiry_dates": dates}})
        if name == "underlying-symbols":
            symbols = [
                f"NSE:NIFTY26D15{k}{t}" for k in range(25_500, 26_350, 50) for t in ("CE", "PE")
            ]
            contracts = {"futures": [], "options": symbols}
            return httpx.Response(200, json={"s": "ok", "data": {"contracts": contracts}})
        first, last = (date.fromisoformat(query[k]) for k in ("range_from", "range_to"))
        assert (last - first).days < 100
        candles = []
        for day in (date(2026, 12, 14) + timedelta(days=n) for n in (0, 1, 2, 3, 4, 7)):
            if not first <= day <= last:
                continue
            for minute in range(9 * 60 + 15, 15 * 60 + 30):
                at = (midnight(day) + minute) * 60
                if name == "historical-data":
                    price = 100 if minute < 15 * 60 + 15 else 120
                    if minute == 600:
                        candles.append([at, 900, 900, 900, 900, 0])  # nothing was traded
                    else:
                        candles.append([at, price, price, price, price, 650])
                else:
                    candles.append([at, 25_900, 25_900, 25_900, 25_900, 0])
        return httpx.Response(200, json={"s": "ok", "candles": candles})


@pytest.fixture
def fyers(engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch) -> FakeFyers:
    sync_market(engine, Market.INDIA, fixture_for)
    connection.save_app(db, "ABC-100", "secret", "prime")
    db.flush()
    saved = connection.get(db)
    assert saved is not None
    saved.access_token_encrypted = encrypt("token", context="fyers:token")
    saved.token_expires_at = NOW + timedelta(hours=5)
    db.commit()
    monkeypatch.setattr("trading.fyers.rest.wait_for_turn", lambda *_, **__: None)
    monkeypatch.setattr(sources.time, "sleep", lambda _: None)
    return FakeFyers()


def history(engine: Engine, fyers: FakeFyers, now: datetime = NOW) -> History:
    client = httpx.Client(transport=httpx.MockTransport(fyers))
    source = FyersSource(engine, client, TODAY, lambda: NOW)
    return History(engine, source, TODAY, clock=lambda: now)


def nifty(legs: list[Leg], **rules: Any) -> Strategy:
    hours = {"enter_at": time(9, 20), "exit_at": time(15, 15)}
    return Strategy(**({"underlying": "NIFTY", **hours} | rules), legs=legs)


PERIOD = Period(
    first_day=date(2026, 12, 14), last_day=date(2026, 12, 21), capital=100_000, slippage_pct=0
)


def test_an_indian_strategy(engine: Engine, fyers: FakeFyers) -> None:
    legs = [Leg(side="sell", option=option, stop_pct=50) for option in ("CE", "PE")]
    strategy = nifty(legs, days_to_expiry=[0, 1])
    outcome = Backtest(strategy, PERIOD, history(engine, fyers)).run()
    first, second = outcome.trades
    assert (first.day.day, first.days_to_expiry, second.day.day, second.days_to_expiry) == (
        14, 1, 15, 0,
    )  # fmt: skip
    call = first.legs[0]
    assert (call.symbol, call.units) == ("NSE:NIFTY26D1525900CE", 65)
    # The minute at 10:00 had no trades, so its price of 900 does not trigger the stop.
    assert (call.opened_price, call.closed_price, call.reason) == (100, 120, "time")
    sold = (20 + 65 * (0.0355299 + 0.009 + 0.0001)) * 1.18 + 65 * 0.15
    bought = (20 + 78 * (0.0355299 + 0.009 + 0.0001)) * 1.18 + 78 * 0.003
    assert call.net == pytest.approx(-20 * 65 - sold - bought)
    # The weekend and the days after the 15th were not traded, and nothing was missing.
    assert outcome.skipped == []
    assert outcome.days == 6

    # One call for each contract, and none the second time.
    assert fyers.calls["historical-data"] == 2
    before = fyers.calls.total()
    Backtest(strategy, PERIOD, history(engine, fyers)).run()
    # This year's expiries and last weekend could still change, but not from one test to the next.
    assert fyers.calls.total() == before
    expired = next(call for call in fyers.asked if "historical-data" in call["path"])
    assert expired["path"] == "/data/history/fno/expired/historical-data"
    assert expired["range_to"] == "2026-12-15"


def test_exercise_is_taxed_for_the_holder(engine: Engine, fyers: FakeFyers) -> None:
    in_the_money = Strike(by="steps", value=-4)
    legs = [Leg(side=side, option="CE", strike=in_the_money) for side in ("buy", "sell")]
    strategy = nifty(legs, hold_to_expiry=True, days_to_expiry=[0])
    [trade] = Backtest(strategy, PERIOD, history(engine, fyers)).run().trades
    held, sold = trade.legs
    assert (held.strike, held.closed_price, held.reason) == (25_700, 200, "expiry")
    value = 200 * 65
    opening = (20 + 65 * (0.0355299 + 0.009 + 0.0001)) * 1.18
    assert held.fees == pytest.approx(opening + 65 * 0.003 + value * 0.0015)
    assert sold.fees == pytest.approx(opening + 65 * 0.15)


def test_trades_that_are_not_over_are_left_out(engine: Engine, fyers: FakeFyers) -> None:
    # From the 16th on, the nearest expiry is today or later.
    strategy = nifty([Leg(side="buy", option="CE")], hold_to_expiry=True)
    outcome = Backtest(strategy, PERIOD, history(engine, fyers)).run()
    assert [trade.day.day for trade in outcome.trades] == [14]
    assert {item.reason for item in outcome.skipped} == {"It would still be open today"}


@pytest.mark.parametrize(
    ("change", "words"),
    [
        ("logout", "Connect Fyers"),
        ({"s": "error", "code": -50, "message": "Not allowed"}, "Not allowed.*need Fyers Prime"),
        ({"s": "error", "code": -16, "message": "Expired"}, "login has ended"),
        ({"s": "error", "code": -429, "message": "Too many"}, "Fyers has paused downloads"),
    ],
)
def test_what_the_user_is_told(
    engine: Engine, db: Session, fyers: FakeFyers, change: Any, words: str
) -> None:
    if change == "logout":
        saved = connection.get(db)
        assert saved is not None
        saved.access_token_encrypted = saved.token_expires_at = None
        db.commit()
    else:
        fyers.error = json.loads(json.dumps(change))
    with pytest.raises(HistoryError, match=words):
        Backtest(nifty([Leg(side="buy", option="CE")]), PERIOD, history(engine, fyers)).run()


def test_what_could_still_change_is_asked_for_again_later(engine: Engine, fyers: FakeFyers) -> None:
    saturday, monday = date(2026, 12, 19), date(2026, 12, 21)

    def calls(hours: int) -> int:
        """Read an empty day, a full one and an open list, some hours from now."""
        before = fyers.calls.total()
        past = history(engine, fyers, NOW + timedelta(hours=hours))
        found = past.underlying(Underlying.NIFTY, saturday, monday)
        assert [len(day) for day in found.values()] == [0, 0, 375]
        past.expiries(Underlying.NIFTY, 2026)
        return fyers.calls.total() - before

    # Within hours nothing is asked again. Later the empty day and the open list are, once.
    assert [calls(hours) for hours in (0, 0, 5, 24, 25)] == [2, 0, 0, 2, 0]
    # A week after an empty day nothing more will come, but the year is not over.
    assert [calls(hours) for hours in (24 * 7, 24 * 8)] == [2, 1]
    # A day that has prices is never asked for again.
    before = fyers.calls.total()
    late = history(engine, fyers, NOW + timedelta(days=5))
    late.underlying(Underlying.NIFTY, monday, monday)
    assert fyers.calls.total() == before


def test_prices_that_come_late_are_added(engine: Engine, fyers: FakeFyers) -> None:
    day, late = date(2026, 12, 21), True

    def reply(request: httpx.Request) -> httpx.Response:
        answer = fyers(request)
        return httpx.Response(200, json={"s": "no_data", "candles": []}) if late else answer

    def ask(hours: int) -> int:
        now = NOW + timedelta(hours=hours)
        client = httpx.Client(transport=httpx.MockTransport(reply))
        source = FyersSource(engine, client, TODAY, lambda: NOW)
        past = History(engine, source, TODAY, clock=lambda: now)
        return len(past.underlying(Underlying.NIFTY, day, day)[day])

    assert ask(0) == 0
    late = False
    assert [ask(1), ask(24)] == [0, 375]


def test_offline_never_downloads(engine: Engine, fyers: FakeFyers) -> None:
    client = httpx.Client(transport=httpx.MockTransport(fyers))
    source = FyersSource(engine, client, TODAY, lambda: NOW)
    day, expiry = date(2026, 12, 14), date(2026, 12, 15)
    offline = History(engine, source, TODAY, offline=True)
    with pytest.raises(NotSaved):
        offline.underlying(Underlying.NIFTY, day, day)
    assert fyers.calls.total() == 0

    online = history(engine, fyers)
    options = online.contracts(Underlying.NIFTY, expiry)[:4]
    for option in options:
        online.option(option, day, day)
    before = fyers.calls.total()
    offline.preload(options, day, day)
    assert [len(offline.option(option, day, day)[day]) for option in options] == [374] * 4
    assert fyers.calls.total() == before


def test_another_entry_day_does_not_download_an_option_again(
    engine: Engine, fyers: FakeFyers
) -> None:
    legs = [Leg(side="sell", option=option) for option in ("CE", "PE")]
    last_day = Backtest(nifty(legs, days_to_expiry=[0]), PERIOD, history(engine, fyers)).run()
    # One more, for the contracts of the 22nd, was answered by this system's own list.
    assert last_day.requests == sum(fyers.calls.values()) + 1
    [query] = {
        (each["range_from"], each["range_to"])
        for each in fyers.asked
        if each["path"].endswith("historical-data")
    }
    assert query == ("2026-11-16", "2026-12-15")
    asked = sum(fyers.calls.values())
    # A day earlier, with other rules, and as a new test that shares only the database.
    earlier = nifty(legs, days_to_expiry=[1], stop=500, limit_unit="money")
    outcome = Backtest(earlier, PERIOD, history(engine, fyers)).run()
    assert len(outcome.trades) == 1
    assert outcome.requests == 0
    assert sum(fyers.calls.values()) == asked


def test_options_are_read_from_fixed_days_before_expiry(engine: Engine, fyers: FakeFyers) -> None:
    source = history(engine, fyers).source
    expiry = date(2026, 12, 15)
    for before, days in ((0, 30), (29, 30), (30, 90), (60, 90), (95, 90)):
        first = expiry - timedelta(days=before)
        found = source.fetch("NSE:NIFTY26D1525900CE", first, expiry, expiry)
        assert first in found and len(found) == days
