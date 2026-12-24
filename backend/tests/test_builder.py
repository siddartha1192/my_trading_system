"""The strategy builder: live chains, what a plan costs, and what it could become."""

from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from tests.test_api import sign_in
from tests.test_market_data import log_in
from trading.backtest.definition import Underlying
from trading.builder.board import PlannedLeg, draw
from trading.builder.market import LiveMarket
from trading.instruments.models import BrokerSymbol, ContractSpec, Instrument
from trading.simulator.tape import Contract

NOON = datetime(2026, 12, 22, 6, 30, tzinfo=UTC)  # a Tuesday, 12:00 in India
NEAR, FAR = date(2026, 12, 24), date(2026, 12, 31)
STRIKES = range(45_000, 56_000, 1000)

type Ask = Callable[..., dict[str, Any]]


def add_options(
    db: Session,
    underlying: str,
    expiry: date,
    strikes: range,
    *,
    market: str,
    size: tuple[int, str],
    expires_at: datetime,
) -> None:
    broker, exchange = ("delta", "DELTA") if market == "crypto" else ("fyers", "NFO")
    for strike in strikes:
        for kind in ("CE", "PE"):
            symbol = f"{underlying}-{expiry:%d%m}-{strike}-{kind}"
            row = Instrument(
                key=f"{exchange}:{symbol}", market=market, exchange=exchange, kind="OPT",
                underlying=underlying, name=symbol, expiry=expiry, expires_at=expires_at,
                strike=strike, option_type=kind, search_text=symbol, is_active=True,
            )  # fmt: skip
            db.add(row)
            db.flush()
            db.add_all(
                [
                    ContractSpec(
                        instrument_id=row.id, valid_from=date(2026, 1, 1), lot_size=size[0],
                        tick_size=Decimal("0.05"), contract_value=Decimal(size[1]),
                    ),
                    BrokerSymbol(
                        instrument_id=row.id, broker=broker, exchange=exchange, symbol=symbol,
                        token=symbol, status="ok", verified_at=NOON,
                    ),
                ]
            )  # fmt: skip
    db.commit()


class Exchanges:
    """Delta and Fyers, with every option at 500 between 490 and 510 unless told otherwise."""

    def __init__(self) -> None:
        self.spot = 50_000.0
        self.price: dict[str, float] = {}
        self.no_offers: set[str] = set()
        self.calls: list[str] = []
        self.is_down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, request.url.params
        self.calls.append(path)
        if self.is_down:
            return httpx.Response(500, json={"error": "down"})
        if path.endswith("/options-chain-v3"):
            return httpx.Response(200, json=self._chain(params["timestamp"]))
        if path.endswith("/quotes"):
            rows = [
                {"n": name, "s": "ok", "v": {"lp": 5, "bid": 4, "ask": 6, "volume": 1}}
                for name in params["symbols"].split(",")
            ]
            return httpx.Response(200, json={"s": "ok", "d": rows})
        return httpx.Response(200, json={"success": True, "result": self._delta(path, params)})

    def _delta(self, path: str, params: httpx.QueryParams) -> Any:
        if path.startswith("/v2/products/"):
            return {
                "taker_commission_rate": "0.0002",
                "product_specs": {"premium_commission_rate": 0.1},
            }
        if path == "/v2/tickers/BTCUSD":
            return {"mark_change_24h": "-1.5"}
        expiry = datetime.strptime(params["expiry_date"], "%d-%m-%Y")  # noqa: DTZ007
        rows = []
        for strike in STRIKES:
            for kind in ("CE", "PE"):
                symbol = f"BTC-{expiry:%d%m}-{strike}-{kind}"
                price = self.price.get(symbol, 500.0)
                offers = {"best_bid": str(price - 10), "best_ask": str(price + 10)}
                rows.append(
                    {
                        "symbol": symbol,
                        "mark_price": str(price),
                        "spot_price": str(self.spot),
                        "product_trading_status": "operational",
                        "oi": "12.5",
                        "quotes": {} if symbol in self.no_offers else offers,
                    }
                )
        return rows

    def _chain(self, expiry: str) -> Any:
        rows: list[dict[str, Any]] = [
            {"symbol": "NSE:NIFTY50-INDEX", "option_type": "", "ltp": 26_000, "ltpchp": 0.4}
        ]
        for strike in range(25_800, 26_300, 100):  # Fyers leaves out the rest
            for kind in ("CE", "PE"):
                rows.append(
                    {
                        "symbol": f"NIFTY-2912-{strike}-{kind}", "option_type": kind, "ltp": 100,
                        "bid": 99, "ask": 101, "oi": 6500, "oich": -650, "volume": 10,
                    }
                )  # fmt: skip
        assert expiry in ("", "1798538400")
        listed = [{"date": "29-12-2026", "expiry": "1798538400"}]
        return {"s": "ok", "data": {"optionsChain": rows, "expiryData": listed}}


@pytest.fixture
def exchange() -> Exchanges:
    return Exchanges()


@pytest.fixture
def market(engine: Engine, db: Session, exchange: Exchanges) -> Iterator[LiveMarket]:
    for expiry in (NEAR, FAR):
        ends = datetime(expiry.year, expiry.month, expiry.day, 12, tzinfo=UTC)
        add_options(db, "BTC", expiry, STRIKES, market="crypto", size=(1, "0.001"), expires_at=ends)
    with httpx.Client(transport=httpx.MockTransport(exchange)) as client:
        yield LiveMarket(engine, client, lambda: NOON)


@pytest.fixture
def ask(
    client: TestClient, db: Session, market: LiveMarket, monkeypatch: pytest.MonkeyPatch
) -> Ask:
    sign_in(client, db)
    monkeypatch.setattr("trading.api.builder.market", lambda: market)

    def at_noon(*given: Any, **more: Any) -> Any:
        return draw(*given, **more, now=NOON)

    monkeypatch.setattr("trading.api.builder.draw", at_noon)

    def ask(legs: list[dict[str, Any]] | None = None, **more: Any) -> dict[str, Any]:
        body = {"underlying": "BTC", "legs": legs or [], **more}
        reply = client.post("/api/builder/view", json=body)
        assert reply.status_code == 200, reply.text
        found: dict[str, Any] = reply.json()
        return found["view"] if found["state"] == "ready" else found

    return ask


def leg(strike: float, kind: str, side: str, **more: Any) -> dict[str, Any]:
    return {
        "id": f"{strike}{kind}{side}{more.get('expiry', NEAR)}",
        "expiry": str(more.pop("expiry", NEAR)),
        "strike": strike,
        "kind": kind,
        "side": side,
        "lots": 1000,  # 1 BTC
        **more,
    }


def test_the_chain_can_be_traded(ask: Ask, db: Session) -> None:
    view = ask()
    assert (view["spot"], view["change_pct"], view["is_open"]) == (50_000, -1.5, True)
    assert view["expiries"] == [str(NEAR), str(FAR)]
    chain = view["chain"]
    assert (chain["expiry"], chain["lot"], chain["at_the_money"]) == (str(NEAR), 0.001, 50_000)
    call = next(row["call"] for row in chain["rows"] if row["strike"] == 51_000)
    assert (call["price"], call["bid"], call["ask"], call["oi"]) == (500, 490, 510, 12.5)
    found = db.get(Instrument, call["instrument_id"])
    assert found is not None
    assert (found.strike, found.option_type, found.expiry) == (51_000, "CE", NEAR)


def test_an_order_pays_what_is_asked(ask: Ask, exchange: Exchanges) -> None:
    held = [leg(50_000, "CE", "sell"), leg(50_000, "PE", "sell"), leg(53_000, "CE", "buy")]
    view = ask(held)
    assert [item["entry"] for item in view["positions"]] == [490, 490, 510]
    assert view["totals"]["premium"] == pytest.approx(490 + 490 - 510)
    # It would lose the spread at once: three times 10.
    assert view["totals"]["pnl"] == pytest.approx(-30)
    # At worst BTC is worth nothing, and the put that was sold is worth all of 50,000.
    assert view["totals"]["outlook"]["worst"] == pytest.approx(470 - 50_000, rel=0.02)
    # Fees are those Delta gives for the product: 0.02% of 1 BTC, with tax.
    assert view["totals"]["fees"] == pytest.approx(3 * 50_000 * 0.0002 * 1.18)
    # A price of one's own is kept while the market moves.
    exchange.no_offers.add(f"BTC-{NEAR:%d%m}-53000-CE")
    held[0]["entry"] = 700
    view = ask([held[0]])
    assert view["positions"][0]["pnl"] == pytest.approx(200)


def test_a_price_nobody_offers(ask: Ask, exchange: Exchanges) -> None:
    exchange.no_offers.add(f"BTC-{NEAR:%d%m}-50000-CE")
    [found] = ask([leg(50_000, "CE", "buy")])["positions"]
    assert (found["entry"], found["bid"], found["ask"]) == (500, None, None)


def test_legs_of_two_expiries(ask: Ask, exchange: Exchanges) -> None:
    exchange.price[f"BTC-{FAR:%d%m}-50000-CE"] = 1200
    held = [leg(50_000, "CE", "sell"), leg(50_000, "CE", "buy", expiry=FAR)]
    view = ask(held)
    outlook = view["totals"]["outlook"]
    assert outlook["expires_at"] == "2026-12-24T12:00:00Z"
    assert outlook["best"] > 0 > outlook["worst"]
    assert view["positions"][1]["price"] == 1200


def test_a_plan_from_last_week(ask: Ask) -> None:
    old = NEAR - timedelta(days=7)
    held = [
        leg(50_000, "CE", "sell", expiry=old),
        leg(49_500, "CE", "sell"),
        leg(50_000, "PE", "buy"),
    ]
    view = ask(held, expiry=str(old))
    assert view["chain"]["expiry"] == str(NEAR)  # the next one instead
    assert [item["state"] for item in view["positions"]] == ["expired", "no price", "open"]
    assert view["totals"]["premium"] == pytest.approx(-510)


def test_calls_are_shared(ask: Ask, exchange: Exchanges) -> None:
    for _ in range(5):
        ask([leg(50_000, "CE", "sell")])
    assert exchange.calls.count("/v2/tickers") == 1
    assert exchange.calls.count("/v2/tickers/BTCUSD") == 1


def test_when_delta_does_not_answer(ask: Ask, exchange: Exchanges) -> None:
    exchange.is_down = True
    assert ask() == {"state": "failed", "error": "Delta answered with an error (500)."}
    exchange.is_down = False
    assert ask()["spot"] == 50_000  # a failure is not remembered


def add_nifty(db: Session) -> None:
    index = Instrument(
        key="NSE:NIFTY:INDEX", market="india", exchange="NSE", kind="INDEX", underlying="NIFTY",
        name="Nifty 50", search_text="NIFTY", is_active=True,
    )  # fmt: skip
    db.add(index)
    db.flush()
    db.add(
        BrokerSymbol(
            instrument_id=index.id, broker="fyers", exchange="NSE", symbol="NSE:NIFTY50-INDEX",
            token="1", status="ok", verified_at=NOON,
        )
    )  # fmt: skip
    add_options(
        db, "NIFTY", date(2026, 12, 29), range(25_000, 27_100, 100), market="india", size=(65, "1"),
        expires_at=datetime(2026, 12, 29, 10, tzinfo=UTC),
    )  # fmt: skip


def test_nifty(ask: Ask, engine: Engine, db: Session, market: LiveMarket) -> None:
    assert "contract list" in ask(underlying="NIFTY")["error"]
    add_nifty(db)
    market._saved.clear()  # it looks for new contracts once a minute
    assert "Connect Fyers" in ask(underlying="NIFTY")["error"]
    log_in(db)
    expiry = date(2026, 12, 29)
    legs = [
        PlannedLeg("a", Contract(expiry, 26_000, "CE"), False, 1, None, True),
        PlannedLeg("b", Contract(expiry, 27_000, "CE"), True, 1, None, True),  # not in the chain
    ]
    view = draw(market, Underlying.NIFTY, None, legs, around=8, now=NOON)
    assert view is not None
    assert (view["spot"], view["change_pct"], view["refresh_seconds"]) == (26_000, 0.4, 10)
    assert view["chain"]["lot"] == 65
    row = view["chain"]["rows"][0]
    assert (row["strike"], row["call"]["oi_change"]) == (25_800, -650)
    assert [item["entry"] for item in view["positions"]] == [99, 6]
    # On a Sunday nothing changes, so it is hardly asked for.
    closed = LiveMarket(engine, httpx.Client(), lambda: NOON - timedelta(days=2))
    assert not closed.is_open(Underlying.NIFTY)
    assert closed.refresh_seconds(Underlying.NIFTY) == 60


def test_what_is_refused(ask: Ask, client: TestClient) -> None:
    for change in ({"legs": [leg(1, "CE", "buy")] * 2}, {"target_at": "2026-12-23T10:00:00"}):
        body = {"underlying": "BTC", **change}
        assert client.post("/api/builder/view", json=body).status_code == 422
    assert {item["key"] for item in client.get("/api/builder/options").json()} >= {"BTC", "NIFTY"}
