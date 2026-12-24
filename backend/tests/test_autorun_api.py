"""Starting, watching and stopping from the dashboard, where prices come from, and the
comparison with a backtest of the same day."""

from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from tests.market import add_share
from tests.test_api import sign_in
from tests.test_autorun import CALL, DAY, PUT, Market, at, straddle
from tests.test_backtest import FakeSource, flat
from tests.test_market_data import log_in
from trading.api.autoruns import live_prices
from trading.api.main import app
from trading.api.trading import brokers
from trading.autorun import plan
from trading.autorun.compare import compare_next
from trading.autorun.models import AutoDay, AutoRun
from trading.autorun.prices import Chain, DeltaPrices, FyersPrices, LiveOption, NoPrices
from trading.backtest.definition import Strategy, Underlying
from trading.backtest.history import HistoryError
from trading.instruments.models import BrokerSymbol, Instrument
from trading.orders import contracts
from trading.orders.models import Account, RiskLimits
from trading.orders.venues import DeltaVenue, FyersVenue

BTC = Underlying.BTC


@pytest.fixture
def market(engine: Engine, db: Session, client: TestClient) -> Iterator[Market]:
    """The API uses the real time, so the contracts have to be open now."""
    market = Market(engine, db)
    now = market.desk.clock.now = datetime.now(UTC)
    later = now + timedelta(days=3)
    db.execute(update(BrokerSymbol).values(verified_at=now))
    db.execute(update(Instrument).where(Instrument.kind == "OPT").values(expires_at=later))
    db.commit()
    everything = Chain(market.spot, tuple(o for _, o in market.options.values() if o.expiry == DAY))
    market.chain = lambda underlying, expiry: everything  # type: ignore[method-assign]

    class Connect:
        def make(self, account: Account) -> Any:
            return market.desk.broker

    app.dependency_overrides[brokers] = Connect
    app.dependency_overrides[live_prices] = lambda: lambda underlying: market
    sign_in(client, db)
    yield market
    app.dependency_overrides.clear()
    if market.desk.worker is not None:
        market.desk.worker.close()


def save(client: TestClient, strategy: Strategy, name: str = "Straddle: 30%") -> int:
    body = {"name": name, "definition": strategy.model_dump(mode="json")}
    return int(client.post("/api/backtests/strategies", json=body).json()["id"])


def test_check_start_and_stop(market: Market, client: TestClient, db: Session) -> None:
    strategy = save(client, straddle())
    body = {"strategy_id": strategy, "account_id": market.desk.account.id, "max_loss": "50"}
    seen = client.post("/api/autoruns/check", json=body).json()
    assert seen["ok"], seen
    assert [leg["symbol"] for leg in seen["legs"]] == [CALL, PUT]
    assert Decimal(seen["legs"][0]["price"]) == 500
    assert client.get("/api/orders").json() == []

    run = client.post("/api/autoruns", json=body).json()["id"]
    assert client.post("/api/autoruns", json=body).status_code == 409
    listed = client.get("/api/autoruns", params={"strategy_id": strategy}).json()
    assert [(item["name"], item["is_on"], item["is_running"]) for item in listed] == [
        ("Straddle: 30%", True, False)
    ]
    assert db.get_one(AutoRun, run).tag == "Straddle 30"
    market.runner.step()
    assert client.get(f"/api/autoruns/{run}").json()["is_running"]

    # While it runs it cannot be deleted, and editing it changes nothing by itself.
    address = f"/api/backtests/strategies/{strategy}"
    assert client.delete(address).status_code == 409
    changed = straddle({"stop_pct": 10}).model_dump(mode="json")
    client.put(address, json={"name": "Straddle: 30%", "definition": changed})
    shown = client.get(f"/api/autoruns/{run}").json()
    assert shown["is_outdated"]
    assert shown["definition"]["legs"][0]["stop_pct"] is None

    assert client.post(f"/api/autoruns/{run}/stop", json={}).status_code == 204
    assert not client.get(f"/api/autoruns/{run}").json()["is_on"]
    assert client.delete(address).status_code == 204
    assert client.get("/api/autoruns").json() == []


@pytest.mark.parametrize(
    ("change", "words"),
    [
        ({"max_loss": "102"}, "may lose at most 100.00 USD"),
        ({"naked": False}, "does not allow"),
        ({"market": "india"}, "cannot trade BTC"),
        ({"is_active": False}, "switched off"),
    ],
)
def test_what_could_never_trade_is_refused(
    market: Market, client: TestClient, db: Session, change: dict[str, Any], words: str
) -> None:
    account = db.get_one(Account, market.desk.account.id)
    if "naked" in change:
        db.get_one(RiskLimits, account.id).allow_naked_options = False
    for name in ("market", "is_active"):
        if name in change:
            setattr(account, name, change[name])
    db.commit()
    body = {
        "strategy_id": save(client, straddle()),
        "account_id": account.id,
        "max_loss": change.get("max_loss", "50"),
    }
    answer = client.post("/api/autoruns", json=body)
    assert answer.status_code == 409
    assert words in answer.json()["detail"]


def test_stopping_can_also_close_the_trade(market: Market, client: TestClient, db: Session) -> None:
    run = market.start(straddle())
    now = market.desk.clock.now
    # Enter now instead of at 09:30.
    run.definition = {**run.definition, "enter_at": f"{now.astimezone(at('00:00').tzinfo):%H:%M}"}
    run.definition |= {"hold_to_expiry": True}
    run.started_at = now - timedelta(minutes=2)
    db.commit()
    market.go(steps=3)
    shown = client.get(f"/api/autoruns/{run.id}").json()
    assert shown["today"]["state"] == "open"
    assert [leg["state"] for leg in shown["today"]["legs"]] == ["open", "open"]
    assert Decimal(shown["today"]["net"]) == Decimal("-0.2")
    client.post(f"/api/autoruns/{run.id}/stop", json={"close": True})
    market.go(steps=3)
    shown = client.get(f"/api/autoruns/{run.id}").json()
    assert (shown["today"]["state"], shown["today"]["reason"]) == ("done", "Closed by hand")
    assert (shown["trades"], shown["won"], Decimal(shown["net"])) == (1, 0, Decimal("-0.4"))


# Prices


def ticker(symbol: str, mark: str, **more: Any) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "mark_price": mark,
        "spot_price": "45226.2",
        "strike_price": symbol.split("-")[2],
        "contract_type": "call_options" if symbol[0] == "C" else "put_options",
        "product_trading_status": "operational",
        **more,
    }


def test_delta_prices_come_in_one_call() -> None:
    calls = []

    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(dict(request.url.params))
        rows = [
            ticker("C-BTC-45200-231226", "630.26"),
            ticker("P-BTC-45200-231226", "601.5"),
            ticker("P-BTC-45400-231226", "700", product_trading_status="disrupted"),
        ]
        return httpx.Response(200, json={"success": True, "result": rows})

    source = DeltaPrices(httpx.Client(transport=httpx.MockTransport(answer)))
    chain = source.chain(BTC, date(2026, 12, 23))
    assert chain.spot == 45226.2
    assert [(option.symbol, option.kind) for option in chain.options] == [
        ("C-BTC-45200-231226", "CE"),
        ("P-BTC-45200-231226", "PE"),
    ]
    assert source.prices(chain.options[:1]) == {"C-BTC-45200-231226": 630.26}
    assert len(calls) == 1
    assert calls[0]["expiry_date"] == "23-12-2026"


def test_delta_without_an_answer_gives_no_prices() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow")

    source = DeltaPrices(httpx.Client(transport=httpx.MockTransport(answer)))
    with pytest.raises(NoPrices, match="did not answer"):
        source.chain(BTC, DAY)


def test_fyers_prices(engine: Engine, db: Session) -> None:
    today = datetime.now(UTC).date()
    index = add_share(db, "NIFTY", "INDEX")
    option = add_share(db, "NIFTYX")
    row = db.get_one(Instrument, option)
    row.underlying, row.kind, row.option_type = "NIFTY", "OPT", "CE"
    row.strike, row.expiry = Decimal(26000), today + timedelta(days=5)
    row.expires_at = datetime.now(UTC) + timedelta(days=5)
    db.commit()
    symbols = dict(
        db.execute(select(BrokerSymbol.instrument_id, BrokerSymbol.symbol)).tuples().all()
    )
    quotes = {symbols[index]: {"lp": 26010.5}, symbols[option]: {"lp": 5, "volume": 0}}

    def answer(request: httpx.Request) -> httpx.Response:
        wanted = request.url.params["symbols"].split(",")
        rows = [{"n": name, "s": "ok", "v": quotes[name]} for name in wanted]
        return httpx.Response(200, json={"s": "ok", "d": rows})

    client = httpx.Client(transport=httpx.MockTransport(answer))
    with pytest.raises(NoPrices, match="Connect Fyers"):
        FyersPrices(engine, client).chain(Underlying.NIFTY, today)
    log_in(db)
    source = FyersPrices(engine, client)
    assert source.expiries(Underlying.NIFTY, today) == [today + timedelta(days=5)]
    chain = source.chain(Underlying.NIFTY, today + timedelta(days=5))
    assert chain.spot == 26010.5
    assert [option.strike for option in chain.options] == [26000]
    # It has not traded today, so its last price is from another day.
    quotes[symbols[option]] |= {"bid": 40, "ask": 42}
    assert list(source.prices(chain.options).values()) == [41]


# Charges at expiry


def test_charges_at_expiry(engine: Engine, db: Session) -> None:
    market = Market(engine, db)
    call = market.options[CALL][0]
    contract = contracts.load(db, [call], market.desk.clock())[call]

    def answer(request: httpx.Request) -> httpx.Response:
        product = {
            "taker_commission_rate": "0.0001",
            "product_specs": {"premium_commission_rate": "0.035"},
        }
        return httpx.Response(200, json={"success": True, "result": product})

    delta = DeltaVenue(httpx.Client(transport=httpx.MockTransport(answer)))
    ten = Decimal(10)
    # 0.01 BTC at 88,400 and 0.01%, plus tax. For a small gain, 3.5% of it is less.
    assert delta.settlement_fee(contract, -ten, Decimal(400)) == Decimal("0.104312")
    assert delta.settlement_fee(contract, ten, Decimal(2)) == Decimal("0.0008260")
    assert delta.settlement_fee(contract, ten, Decimal(0)) == 0
    fyers = FyersVenue(engine, httpx.Client())
    assert fyers.settlement_fee(contract, -ten, Decimal(400)) == 0
    assert fyers.settlement_fee(contract, ten * 100_000, Decimal(400)) > 0


# The same day in a backtest


def finish(market: Market) -> None:
    market.start(straddle())
    market.go("09:30")
    market.set(CALL, 400)
    market.go("17:00")
    assert market.day().state == "done"


def test_a_finished_day_is_compared_the_day_after(engine: Engine, db: Session) -> None:
    market = Market(engine, db)
    finish(market)
    source = FakeSource()
    source.prices[f"CE-50000-{DAY:%d%m}"] = flat(500, {600: 400})
    source.spot[DAY] = flat(50_000)
    assert not compare_next(engine, lambda *_: source, at("23:59"))
    later = at("00:01", DAY + timedelta(days=1))
    assert compare_next(engine, lambda *_: source, later)
    assert not compare_next(engine, lambda *_: source, later)
    seen = market.day().comparison
    assert seen is not None
    assert seen["status"] == "traded"
    assert [leg["lots"] for leg in seen["legs"]] == [10, 10]
    assert seen["gross"] == pytest.approx(1.0)
    assert datetime.fromisoformat(seen["entered_at"]) == at("09:30")
    market.desk.worker.close()  # type: ignore[union-attr]


def test_a_failed_comparison_is_tried_three_times(engine: Engine, db: Session) -> None:
    market = Market(engine, db)
    finish(market)

    class Broken(FakeSource):
        def fetch(self, *_: Any) -> Any:
            raise HistoryError("Delta is away")

    now = at("00:01", DAY + timedelta(days=1))
    for _ in range(3):
        assert market.day().comparison is None
        assert compare_next(engine, lambda *_: Broken(), now)
        assert not compare_next(engine, lambda *_: Broken(), now)
        now += timedelta(hours=1)
    assert market.day().comparison == {"status": "failed", "reason": "Delta is away"}
    market.desk.worker.close()  # type: ignore[union-attr]


def test_a_test_trade_that_has_not_ended_is_waited_for(engine: Engine, db: Session) -> None:
    market = Market(engine, db)
    run = market.start(straddle({"expiry": "monthly"}, exit_after_days=2))
    db.add(AutoDay(run_id=run.id, day=DAY, state="skipped", reason="Down"))
    db.commit()
    now = at("00:01", DAY + timedelta(days=1))
    assert compare_next(engine, lambda *_: FakeSource(), now)
    assert (market.day().comparison, market.day().compare_tries) == (None, 0)


# India


class IndiaPrices:
    """Weekly expiries on Tuesdays, and a 50-point grid around 26,000."""

    def expiries(self, underlying: Underlying, first: date) -> list[date]:
        listed = [date(2026, 12, 22) + timedelta(weeks=week) for week in range(6)]
        return [day for day in listed if day >= first]

    def chain(self, underlying: Underlying, expiry: date) -> Chain:
        options = [
            LiveOption(f"{expiry:%d%m}{strike}{kind}", underlying, kind, float(strike), expiry)
            for strike in range(25_000, 27_050, 50)
            for kind in ("CE", "PE")
        ]
        return Chain(26_010.0, tuple(options))

    def prices(self, options: Any) -> dict[str, float]:
        return {}


def nifty(expiry: str = "nearest", **rules: Any) -> Strategy:
    leg = {"side": "sell", "option": "CE", "lots": 1, "expiry": expiry}
    body = {"underlying": "NIFTY", "enter_at": "09:20", "exit_at": "15:15", "legs": [leg]}
    return Strategy.model_validate(body | rules)


@pytest.mark.parametrize(
    ("now", "expiry", "chosen", "left"),
    [
        (at("09:20"), "nearest", date(2026, 12, 22), 0),
        (at("15:31"), "nearest", date(2026, 12, 29), 4),  # today's has ended
        (at("09:20"), "next", date(2026, 12, 29), 4),  # Christmas is not a trading day
        (at("09:20"), "monthly", date(2026, 12, 29), 4),
    ],
)
def test_indian_expiries(now: datetime, expiry: str, chosen: date, left: int) -> None:
    seen = plan.make_plan(IndiaPrices(), nifty(expiry), now)
    choice = seen.choices[0]
    assert (choice.option.expiry, choice.option.strike) == (chosen, 26_000)
    assert choice.expires_at == at("15:30", chosen)
    assert seen.days_to_expiry == left


def test_indian_trades_end_on_trading_days() -> None:
    far = at("15:30", date(2027, 1, 26))
    thursday, friday = date(2026, 12, 24), date(2026, 12, 25)
    assert not plan.trades_on(nifty(), friday)
    assert not plan.trades_on(nifty(), date(2026, 12, 26))
    assert plan.exit_time(nifty(), thursday, far) == at("15:15", thursday)
    monday = date(2026, 12, 28)
    assert plan.exit_time(nifty(exit_after_days=1), thursday, far) == at("15:15", monday)
    ended = at("15:30", date(2026, 12, 29))
    assert plan.exit_time(nifty(exit_after_days=5), thursday, ended) == ended
    assert plan.exit_time(nifty(hold_to_expiry=True), thursday, ended) == ended


def test_strategies_share_calls_for_indian_prices(
    engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock, asked = [0.0], []
    monkeypatch.setattr("trading.autorun.prices.time.monotonic", lambda: clock[0])
    source = FyersPrices(engine, httpx.Client())

    def ask(symbols: Sequence[str]) -> dict[str, float]:
        asked.append(list(symbols))
        return {name: clock[0] for name in symbols if name != "SILENT"}

    monkeypatch.setattr(source, "_ask", ask)
    expiry = date(2026, 12, 29)
    pairs = [
        [LiveOption(name, Underlying.NIFTY, "CE", 1, expiry) for name in names]
        for names in (("A", "B"), ("B", "C"), ("D", "SILENT"))
    ]
    for second in range(60):
        clock[0] = float(second)
        for pair in pairs:
            found = source.prices(pair)
            assert found.keys() == {item.symbol for item in pair} - {"SILENT"}
            assert all(second - at < 3 for at in found.values())  # none is older than before
    # One call every 3 seconds, after the first look of each strategy.
    assert len(asked) == 20 + 2
    # What nobody holds any more is not asked for.
    clock[0] = 100
    source.prices(pairs[0])
    assert asked[-1] == ["A", "B"]
