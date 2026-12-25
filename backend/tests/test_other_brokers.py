"""Real orders at Zerodha and Kotak Neo, against stand-ins that answer as documented."""

import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session

from tests.fyers_market import FUTURE, FyersDesk, option
from trading.brokers import logins
from trading.core.config import IST
from trading.fyers.connection import LoginRejected
from trading.fyers.models import BrokerConnection
from trading.instruments.models import BrokerSymbol
from trading.orders.models import (
    AccountKind,
    AccountProblem,
    Order,
    OrderGroup,
    RiskLimits,
    Trade,
)
from trading.orders.requests import EntryRequest, LegRequest, request_entry, request_exit

CALL, COVER = option(26_000, "CE"), option(26_200, "CE")


class OtherBroker:
    """The orders of Zerodha or Kotak. Prices and the matching are the test's own exchange."""

    def __init__(self, desk: FyersDesk, is_kotak: bool) -> None:
        self.desk = desk
        self.is_kotak = is_kotak
        self.fyers = desk.exchange
        self.orders: list[dict[str, Any]] = []
        self.next: list[str] = []
        self.is_down = False
        self.shares: dict[str, int] = {}
        self.returns_tags = True
        self.product = "NRML"  # what coming orders must be
        self.calls: list[str] = []
        self.host = "cis.kotaksecurities.com" if is_kotak else "api.kite.trade"
        self.names: dict[str, str] = {}  # theirs: ours

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != self.host:
            return self.fyers(request)
        path = request.url.path
        self.calls.append(f"{request.method} {path}")
        if self.is_down:
            raise httpx.ReadTimeout("nothing came back")
        for order in self.orders:
            price = self.fyers.prices[self.names[order["name"]]]
            if order["state"] == "trigger pending" and order["limit"] <= price <= order["stop"]:
                order |= {"state": "complete", "filled": order["quantity"], "price": price}
        return self._kotak(request, path) if self.is_kotak else self._zerodha(request, path)

    def fill(
        self,
        name: str,
        side: int,
        quantity: int,
        limit: float,
        tag: str,
        rests: bool,
        stop: float = 0,
        product: str = "NRML",
    ) -> str:
        price = self.fyers.prices[self.names[name]]
        crosses = limit >= price if side > 0 else limit <= price
        if stop:
            assert side < 0 and limit < stop <= price and rests
            crosses = False
        self.orders.append(
            {
                "number": str(261222000000 + len(self.orders)),
                "name": name,
                "side": side,
                "quantity": quantity,
                "filled": quantity if crosses else 0,
                "state": "trigger pending"
                if stop
                else "complete"
                if crosses
                else "open"
                if rests
                else "cancelled",
                "stop": stop,
                "product": product,
                "price": price if crosses else 0,
                "limit": limit,
                "tag": tag,
                "at": self.desk.clock().astimezone(IST),
            }
        )
        return str(self.orders[-1]["number"])

    def _totals(self) -> dict[tuple[str, str], int]:
        totals: dict[tuple[str, str], int] = {}
        for order in self.orders:
            key = (order["name"], order["product"])
            totals[key] = totals.get(key, 0) + order["filled"] * order["side"]
        return totals

    @property
    def filled(self) -> list[tuple[str, int]]:
        return [
            (self.names[order["name"]], order["filled"] * order["side"])
            for order in self.orders
            if order["filled"]
        ]

    # Zerodha

    def _zerodha(self, request: httpx.Request, path: str) -> httpx.Response:
        assert request.headers["authorization"] == "token kitekey1:today"
        assert request.headers["x-kite-version"] == "3"

        def ok(data: Any) -> httpx.Response:
            return httpx.Response(200, json={"status": "success", "data": data})

        def error(code: int, kind: str, message: str) -> httpx.Response:
            body = {"status": "error", "error_type": kind, "message": message}
            return httpx.Response(code, json=body)

        if path == "/orders/regular":
            event = self.next.pop(0) if self.next else ""
            if event == "lost on the way":
                raise httpx.ReadTimeout("the order never arrived")
            if event == "refused":
                return error(400, "MarginException", "Insufficient funds")
            if event == "no permission":
                return error(403, "PermissionException", "IP is not allowed")
            body = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
            stop = float(body.get("trigger_price", 0))
            assert (body["order_type"], body["product"], body["exchange"]) == (
                "SL" if stop else "LIMIT",
                self.product,
                "NFO",
            )
            assert len(body["tag"]) <= 20 and body["tag"].isalnum()
            number = self.fill(
                body["tradingsymbol"],
                1 if body["transaction_type"] == "BUY" else -1,
                int(body["quantity"]),
                float(body["price"]),
                body["tag"],
                body["validity"] == "DAY",
                stop,
                self.product,
            )
            if event == "answer lost":
                return error(503, "NetworkException", "Gateway timed out")
            return ok({"order_id": number})
        if path.startswith("/orders/regular/"):
            self._cancel(path.rpartition("/")[2])
            return ok({"order_id": path.rpartition("/")[2]})
        if path == "/orders":
            return ok(
                [
                    {
                        "order_id": order["number"],
                        "status": order["state"].upper(),
                        "filled_quantity": order["filled"],
                        "average_price": order["price"],
                        "transaction_type": "BUY" if order["side"] > 0 else "SELL",
                        "tag": order["tag"],
                        "status_message": None,
                    }
                    for order in self.orders
                ]
            )
        if path == "/portfolio/positions":
            net = [
                {
                    "exchange": "NFO",
                    "tradingsymbol": name,
                    "product": product,
                    "quantity": total,
                    "average_price": 100,
                }
                for (name, product), total in self._totals().items()
            ]
            return ok({"net": net, "day": []})
        if path == "/portfolio/holdings":
            return ok(
                [
                    {
                        "exchange": "NSE",
                        "tradingsymbol": symbol,
                        "quantity": count,
                        "t1_quantity": 0,
                        "average_price": 800,
                    }
                    for symbol, count in self.shares.items()
                ]
            )
        if path == "/margins/basket":
            legs = json.loads(request.content)
            assert request.url.params["consider_positions"] == "true"
            assert [leg["transaction_type"] for leg in legs] == sorted(
                leg["transaction_type"] for leg in legs
            )
            return ok({"initial": {"total": 143_210.5}, "final": {"total": 60_000}})
        if path == "/quote":
            quotes = {}
            for name in request.url.params.get_list("i"):
                price = self.fyers.prices[self.names[name.partition(":")[2]]]
                level = [{"price": price, "quantity": 5_000, "orders": 3}]
                quotes[name] = {"last_price": price, "depth": {"buy": level, "sell": level}}
            return ok(quotes)
        if path == "/user/margins/equity":
            return ok({"net": 500_000})
        assert path == "/trades", path
        return ok(
            [
                {
                    "order_id": order["number"],
                    "trade_id": "1",
                    "exchange": "NFO",
                    "tradingsymbol": order["name"],
                    "product": order["product"],
                    "quantity": order["filled"],
                    "average_price": order["price"],
                    "transaction_type": "BUY" if order["side"] > 0 else "SELL",
                    "fill_timestamp": f"{order['at']:%Y-%m-%d %H:%M:%S}",
                }
                for order in self.orders
                if order["filled"]
            ]
        )

    def _cancel(self, number: str) -> None:
        for order in self.orders:
            if order["number"] == number and order["state"] in ("open", "trigger pending"):
                order["state"] = "cancelled"

    # Kotak

    def _kotak(self, request: httpx.Request, path: str) -> httpx.Response:
        def ok(**fields: Any) -> httpx.Response:
            return httpx.Response(200, json={"stat": "Ok", "stCode": 200, **fields})

        if path.startswith("/script-details/1.0/quotes/neosymbol/"):
            assert request.headers["authorization"] == "app-token"
            assert "auth" not in request.headers
            tokens = path.split("/")[-2].split(",")
            rows = []
            for quoted in tokens:
                token = quoted.partition("|")[2]
                price = str(self.fyers.prices[self.names[f"K{token}"]])
                level = [{"price": price, "quantity": "5000", "orders": "3"}]
                rows.append(
                    {
                        "exchange_token": token,
                        "ltp": price,
                        "depth": {"buy": level, "sell": level},
                    }
                )
            return httpx.Response(200, json=rows)
        assert (request.headers["auth"], request.headers["sid"]) == ("trade-token", "trade-sid")
        assert request.headers["neo-fin-key"] == "neotradeapi"
        fields = parse_qs(request.content.decode())
        body = json.loads(fields["jData"][0]) if "jData" in fields else {}
        if path == "/quick/order/rule/ms/place":
            event = self.next.pop(0) if self.next else ""
            if event == "lost on the way":
                raise httpx.ReadTimeout("the order never arrived")
            if event in ("refused", "no permission"):
                words = "Insufficient funds" if event == "refused" else "IP is not allowed"
                reply = {"stat": "Not_Ok", "stCode": 1009, "emsg": words}
                return httpx.Response(200, json=reply)
            stop = float(body["tp"])
            assert (body["pt"], body["pc"], body["es"], body["am"]) == (
                "SL" if stop else "L",
                self.product,
                "nse_fo",
                "NO",
            )
            number = self.fill(
                body["ts"],
                1 if body["tt"] == "B" else -1,
                int(body["qt"]),
                float(body["pr"]),
                body["ig"],
                body["rt"] == "DAY",
                stop,
                self.product,
            )
            if event == "answer lost":
                reply = {"stat": "Not_Ok", "stCode": 1005, "emsg": "Internal Error"}
                return httpx.Response(200, json=reply)
            return ok(nOrdNo=number)
        if path == "/quick/order/cancel":
            self._cancel(body["on"])
            return ok(nOrdNo=body["on"])
        if path == "/quick/user/orders":
            if not self.orders:
                reply = {"stat": "Not_Ok", "emsg": "No Data", "stCode": 5203}
                return httpx.Response(200, json=reply)
            rows = [
                {
                    "nOrdNo": order["number"],
                    "ordSt": order["state"],
                    "trdSym": order["name"],
                    "qty": order["quantity"],
                    "prc": f"{order['limit']:.2f}",
                    "avgPrc": f"{order['price']:.2f}",
                    "trnsTp": "B" if order["side"] > 0 else "S",
                    "exSeg": "nse_fo",
                    "ordDtTm": f"{order['at']:%d-%b-%Y %H:%M:%S}",
                    "rejRsn": "--",
                    **(
                        {"GuiOrdId": order["tag"], "fldQty": order["filled"]}
                        if self.returns_tags
                        else {}
                    ),
                }
                for order in self.orders
            ]
            return ok(data=rows)
        if path == "/quick/user/trades":
            rows = [
                {
                    "nOrdNo": order["number"],
                    "trdSym": order["name"],
                    "exSeg": "nse_fo",
                    "fldQty": order["filled"],
                    "avgPrc": f"{order['price']:.2f}",
                    "exTm": f"{order['at']:%d-%b-%Y %H:%M:%S}",
                    "prod": order["product"],
                    "trnsTp": "B" if order["side"] > 0 else "S",
                }
                for order in self.orders
                if order["filled"]
            ]
            return ok(data=rows)
        if path == "/quick/user/positions":
            rows = [
                {
                    "exSeg": "nse_fo",
                    "trdSym": name,
                    "prod": product,
                    "flBuyQty": str(max(total, 0)),
                    "flSellQty": str(max(-total, 0)),
                    "cfBuyQty": "0",
                    "cfSellQty": "0",
                    "buyAmt": str(max(total, 0) * 100),
                    "sellAmt": str(max(-total, 0) * 100),
                }
                for (name, product), total in self._totals().items()
            ]
            return ok(data=rows)
        if path == "/portfolio/v1/holdings":
            rows = [
                {
                    "symbol": symbol,
                    "series": "EQ",
                    "exchangeSegment": "nse_cm",
                    "quantity": count,
                    "averagePrice": 800.0,
                }
                for symbol, count in self.shares.items()
            ]
            return httpx.Response(200, json={"data": rows})
        if path == "/quick/user/check-margin":
            return ok(ordMrgn="143210.50")
        assert path == "/quick/user/limits", path
        return ok(Net="500000.00")


def connect(db: Session, is_kotak: bool, now: datetime) -> None:
    if is_kotak:
        logins.save_kotak(db, "ABC12", "+919999999999", "app-token")
        token = json.dumps(
            {
                "address": "https://cis.kotaksecurities.com",
                "token": "trade-token",
                "sid": "trade-sid",
            }
        )
    else:
        logins.save_zerodha(db, "kitekey1", "secret")
        token = "today"
    db.flush()
    connection = db.get_one(BrokerConnection, "kotak" if is_kotak else "zerodha")
    logins._logged_in(connection, token, now + timedelta(hours=8))
    db.commit()


@pytest.fixture(params=["zerodha", "kotak"])
def desk(
    request: pytest.FixtureRequest, engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch
) -> Iterator[FyersDesk]:
    is_kotak = request.param == "kotak"
    monkeypatch.setattr(f"trading.orders.{request.param}._BOOK_LASTS", 0)
    monkeypatch.setattr("trading.orders.india.Pace.wait", lambda _: None)
    desk = FyersDesk(engine, db, monkeypatch, AccountKind(f"{request.param}_live"))
    broker = OtherBroker(desk, is_kotak)
    desk.client._transport = httpx.MockTransport(broker)
    for link in db.scalars(select(BrokerSymbol).where(BrokerSymbol.broker == "fyers")).all():
        theirs = "Z" + link.symbol.partition(":")[2].replace("26D29", "26DEC")
        token = str(700_000 + link.instrument_id)
        broker.names |= {theirs: link.symbol, f"K{token}": link.symbol}
        db.add(
            BrokerSymbol(
                instrument_id=link.instrument_id,
                broker=request.param,
                exchange=link.exchange,
                symbol=theirs,
                token=token,
                status="ok",
                verified_at=link.verified_at,
            )
        )
    connect(db, is_kotak, desk.clock())
    desk.broker = broker  # type: ignore[attr-defined]
    yield desk
    desk.close()


def enter(desk: FyersDesk, *legs: tuple[int, str, int]) -> OrderGroup:
    request = EntryRequest(
        account_id=desk.live.id,
        legs=[LegRequest(item, side, Decimal(quantity)) for item, side, quantity in legs],
        stop_loss=Decimal(5_000),
    )
    group, _ = request_entry(desk.db, request, key="1", source="test", by="me", now=desk.clock())
    desk.db.commit()
    return group


def test_a_spread_is_opened_and_closed(desk: FyersDesk) -> None:
    broker = desk.broker  # type: ignore[attr-defined]
    desk.go(3, seconds=31)
    call, cover = desk.options[26_000, "CE"], desk.options[26_200, "CE"]
    group = enter(desk, (call, "sell", 65), (cover, "buy", 65))
    desk.go()
    assert (group.state, group.outcome) == ("filled", "Done")
    assert broker.filled == [(COVER, 65), (CALL, -65)]
    assert desk.exchange.orders == []  # nothing went to Fyers
    margin = next(check for check in group.checks or [] if check["name"] == "Margin")
    assert ("143,210" in margin["detail"]) == (not broker.is_kotak)
    assert desk.held(desk.live) == {call: -65, cover: 65}
    desk.go(4, seconds=31)
    assert desk.db.scalars(select(AccountProblem)).all() == []  # the broker's positions agree

    trade = desk.db.get_one(Trade, group.trade_id)
    request_exit(desk.db, trade, source="test", by="me", note="", now=desk.clock())
    desk.db.commit()
    desk.go(6)
    assert desk.held(desk.live) == {}
    assert sum(quantity for _, quantity in broker.filled) == 0
    assert trade.closed_at is not None
    fees = desk.db.scalar(select(func.sum(Order.fee)))
    assert fees is not None
    # Four orders of 20 rupees and tax at Zerodha. Kotak has no brokerage, so only taxes.
    assert (fees > 94) == (not broker.is_kotak)


@pytest.mark.parametrize("tags", [True, False])
@pytest.mark.parametrize("event", ["", "answer lost", "lost on the way"])
def test_every_order_is_placed_exactly_once(desk: FyersDesk, event: str, tags: bool) -> None:
    broker = desk.broker  # type: ignore[attr-defined]
    if not tags and not broker.is_kotak:
        pytest.skip("Zerodha documents its tags")
    broker.returns_tags = tags
    desk.go(3, seconds=31)
    broker.next = [event]
    group = enter(desk, (desk.future, "buy", 65))
    desk.go(6)
    if event == "lost on the way":
        assert broker.filled == []
        desk.go(6, seconds=10)  # it is only sent again once it has not been shown for a while
    assert broker.filled == [(FUTURE, 65)]
    assert (group.state, desk.held(desk.live)) == ("filled", {desk.future: 65})
    references = desk.db.scalars(select(Order.reference)).all()
    assert len(references) == (2 if event == "lost on the way" else 1)


@pytest.mark.parametrize(
    ("event", "words"), [("refused", "Insufficient funds"), ("no permission", "IP is not allowed")]
)
def test_a_refusal_ends_the_trade(desk: FyersDesk, event: str, words: str) -> None:
    desk.go(3, seconds=31)
    desk.broker.next = [event] * 5  # type: ignore[attr-defined]
    group = enter(desk, (desk.future, "buy", 65))
    desk.go(6)
    assert (group.state, desk.held(desk.live)) == ("failed", {})
    assert words in (group.outcome or "")


def test_a_live_account_starts_with_one_lot(desk: FyersDesk) -> None:
    desk.go(3, seconds=31)
    group = enter(desk, (desk.future, "buy", 130))
    desk.go()
    assert group.state == "rejected"
    assert "2 lots, limit 1" in (group.outcome or "")


def test_a_contract_the_brokers_disagree_about_is_not_traded(desk: FyersDesk) -> None:
    broker = desk.broker  # type: ignore[attr-defined]
    desk.db.execute(
        text(
            "UPDATE broker_symbols SET status = 'conflict', conflict = 'the lot size'"
            " WHERE instrument_id = :id AND broker = :broker"
        ),
        {"id": desk.future, "broker": "kotak" if broker.is_kotak else "zerodha"},
    )
    desk.db.commit()
    desk.go(3, seconds=31)
    group = enter(desk, (desk.future, "buy", 65))
    desk.go()
    assert (group.state, broker.orders) == ("rejected", [])
    assert "disagree" in (group.outcome or "")


def test_a_position_can_be_closed_without_fyers(desk: FyersDesk) -> None:
    broker = desk.broker  # type: ignore[attr-defined]
    desk.go(3, seconds=31)
    group = enter(desk, (desk.future, "buy", 65))
    desk.go()
    assert desk.held(desk.live) == {desk.future: 65}
    desk.db.execute(
        text(
            "UPDATE broker_connections SET access_token_encrypted = NULL, token_expires_at = NULL"
            " WHERE broker = 'fyers'"
        )
    )
    trade = desk.db.get_one(Trade, group.trade_id)
    request_exit(desk.db, trade, source="test", by="me", note="", now=desk.clock())
    desk.db.commit()
    desk.go(6)
    assert broker.filled == [(FUTURE, 65), (FUTURE, -65)]
    assert trade.closed_at is not None


def test_own_shares_are_left_alone_and_a_trade_made_by_hand_is_noticed(desk: FyersDesk) -> None:
    broker = desk.broker  # type: ignore[attr-defined]
    broker.shares = {"SBIN": 40, "SMALLCO": 7}
    desk.go(4, seconds=31)
    assert desk.db.scalars(select(AccountProblem)).all() == []
    put = next(name for name, ours in broker.names.items() if ours == option(26_100, "PE"))
    broker.fill(put, -1, 65, 1.0, "", True)
    desk.go(4, seconds=31)
    assert desk.held(desk.live) == {desk.options[26_100, "PE"]: -65}
    assert "outside" in desk.db.scalars(select(Trade.name)).one()


@pytest.mark.parametrize("how", ["closed by hand", "price falls"])
def test_a_stop_order(desk: FyersDesk, how: str) -> None:
    broker = desk.broker  # type: ignore[attr-defined]
    desk.go(3, seconds=31)  # the account's positions are compared first
    request = EntryRequest(
        account_id=desk.live.id,
        legs=[LegRequest(desk.options[26_000, "CE"], "buy", Decimal(65))],
        stop_order_pct=Decimal(10),
    )
    request_entry(desk.db, request, key="1", source="test", by="me", now=desk.clock())
    desk.db.commit()
    desk.go(6)
    [_, stop] = broker.orders
    assert (stop["state"], stop["stop"], stop["limit"]) == ("trigger pending", 90, 88.2)
    if how == "price falls":
        desk.exchange.prices[CALL] = 89.0
    else:
        trade = desk.db.scalars(select(Trade)).one()
        request_exit(desk.db, trade, source="test", by="me", note="done", now=desk.clock())
        desk.db.commit()
    desk.go(6)
    assert broker.filled == [(CALL, 65), (CALL, -65)]
    assert desk.held(desk.live) == {}
    assert not [order for order in broker.orders if order["state"] == "trigger pending"]
    assert desk.db.scalars(select(Trade)).one().closed_at is not None


def test_an_intraday_trade(desk: FyersDesk) -> None:
    broker = desk.broker  # type: ignore[attr-defined]
    desk.go(3, seconds=31)  # the account's positions are compared first
    broker.product = "MIS"  # asserted for every order that arrives
    request = EntryRequest(
        account_id=desk.live.id,
        legs=[
            LegRequest(desk.options[26_000, "CE"], "sell", Decimal(65)),
            LegRequest(desk.options[26_200, "CE"], "buy", Decimal(65)),
        ],
        stop_loss=Decimal(5_000),
        is_intraday=True,
    )
    request_entry(desk.db, request, key="1", source="test", by="me", now=desk.clock())
    desk.db.commit()
    desk.go(6)
    assert broker.filled == [(COVER, 65), (CALL, -65)]
    desk.clock.now = datetime(2026, 12, 22, 9, 51, 5, tzinfo=UTC)  # 15:21:05 in India
    desk.go(1)
    desk.go(6)
    # Before Kotak does it at 15:25, and Zerodha at 15:26.
    assert broker.filled[2:] == [(CALL, 65), (COVER, -65)]
    assert desk.held(desk.live) == {}


def test_nothing_is_sent_without_todays_login(desk: FyersDesk) -> None:
    broker = desk.broker  # type: ignore[attr-defined]
    desk.go(3, seconds=31)
    group = enter(desk, (desk.future, "buy", 65))
    desk.db.execute(
        text(
            "UPDATE broker_connections SET access_token_encrypted = NULL, token_expires_at = NULL"
            " WHERE broker <> 'fyers'"
        )
    )
    desk.db.commit()
    before = len(broker.calls)
    desk.go(3)
    assert broker.calls[before:] == []
    assert group.state not in ("filled", "partial")
    assert desk.held(desk.live) == {}
    assert desk.db.get_one(RiskLimits, desk.live.id).max_lots == 1


# Logging in


def client(answer: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(answer))


NOW = datetime(2026, 12, 22, 3, tzinfo=UTC)  # 08:30 in India


def test_zerodha_login(db: Session) -> None:
    logins.save_zerodha(db, "kitekey1", "topsecret")
    db.flush()
    connection = db.get_one(BrokerConnection, "zerodha")
    query = parse_qs(urlsplit(logins.start_zerodha(connection, NOW)).query)
    back = parse_qs(query["redirect_params"][0])
    assert (query["api_key"], back["broker"]) == (["kitekey1"], ["zerodha"])

    def answer(request: httpx.Request) -> httpx.Response:
        body = parse_qs(request.content.decode())
        # sha256 of kitekey1 + rt + topsecret
        assert len(body["checksum"][0]) == 64
        return httpx.Response(200, json={"status": "success", "data": {"access_token": "tok"}})

    with pytest.raises(LoginRejected, match="already used"):
        logins.finish_zerodha(connection, "rt", "forged", NOW, client(answer))
    state = parse_qs(
        parse_qs(urlsplit(logins.start_zerodha(connection, NOW)).query)["redirect_params"][0]
    )["state"][0]
    logins.finish_zerodha(connection, "rt", state, NOW, client(answer))
    db.commit()
    login = logins.zerodha_login(db, NOW)
    assert login is not None
    assert login.headers["Authorization"] == "token kitekey1:tok"
    assert connection.token_expires_at == datetime(2026, 12, 23, 0, 30, tzinfo=UTC)  # 06:00
    logins.forget(db, connection.broker, "older")  # type: ignore[arg-type]
    assert logins.zerodha_login(db, NOW) is not None
    logins.forget(db, connection.broker, "tok")  # type: ignore[arg-type]
    assert logins.zerodha_login(db, NOW) is None


@pytest.mark.parametrize("address", ["https://cis.kotaksecurities.com", "https://evil.example"])
def test_kotak_login(db: Session, address: str) -> None:
    logins.save_kotak(db, "ABC12", "+919999999999", "app-token")
    db.flush()
    connection = db.get_one(BrokerConnection, "kotak")

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.headers["authorization"] == "app-token"
        if request.url.path.endswith("tradeApiLogin"):
            assert body == {"mobileNumber": "+919999999999", "ucc": "ABC12", "totp": "123456"}
            return httpx.Response(200, json={"data": {"token": "view", "sid": "s1"}})
        assert (request.headers["auth"], request.headers["sid"]) == ("view", "s1")
        assert body == {"mpin": "654321"}
        data = {"token": "trade", "sid": "s2", "baseUrl": address}
        return httpx.Response(200, json={"data": data})

    if "evil" in address:
        with pytest.raises(LoginRejected, match="not its own"):
            logins.login_kotak(connection, "123456", "654321", NOW, client(answer))
        return
    logins.login_kotak(connection, "123456", "654321", NOW, client(answer))
    login = logins.kotak_login(db, NOW)
    assert login is not None
    assert (login.address, login.token, login.sid) == (address, "trade", "s2")
    assert connection.token_expires_at == datetime(2026, 12, 22, 18, 30, tzinfo=UTC)  # midnight

    def refuse(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "error", "message": "Invalid MPIN."})

    with pytest.raises(LoginRejected, match="Invalid MPIN"):
        logins.login_kotak(connection, "123456", "654321", NOW, client(refuse))
