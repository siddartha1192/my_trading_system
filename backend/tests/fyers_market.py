"""Fyers as its documentation describes it, on a small market whose prices a test controls.

Orders, prices and strategies all go through the real clients, so a test here covers
everything except Fyers' own servers.
"""

import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from tests.exchange import Clock
from tests.market import add_share
from tests.test_market_data import log_in
from trading.autorun.prices import FyersPrices
from trading.autorun.runner import StrategyRunner
from trading.core.config import IST
from trading.instruments.models import BrokerSymbol, ContractSpec, Instrument
from trading.market_data.calendar import is_trading_day
from trading.orders.broker import Broker
from trading.orders.engine import AccountWorker
from trading.orders.models import Account, AccountKind, Position, RiskLimits
from trading.orders.monitor import Monitor
from trading.orders.paper import PaperBroker
from trading.orders.requests import add_account
from trading.orders.service import _WITH_LOGIN
from trading.orders.venues import FyersVenue
from trading.signals.worker import SignalWorker

MORNING = datetime(2026, 12, 22, 5, tzinfo=UTC)  # a Tuesday, 10:30 in India
EXPIRY = date(2026, 12, 29)
NIFTY = "NSE:NIFTY50-INDEX"
FUTURE = "NSE:NIFTY26DECFUT"
STRIKES = range(25_800, 26_300, 100)


def option(strike: int, kind: str) -> str:
    return f"NSE:NIFTY26D29{strike}{kind}"


class FyersExchange:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self.prices: dict[str, float] = {}
        self.orders: list[dict[str, Any]] = []
        self.shares: dict[str, int] = {}
        self.is_down = False
        self.next: list[str] = []  # what happens to coming orders
        self.carried: dict[str, int] = {}  # futures and options from earlier days
        self.margin = 150_000.0
        self.calls: list[str] = []
        self.minutes: Callable[[str, int], float] = lambda symbol, _: self.prices[symbol]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v3")
        self.calls.append(f"{request.method} {path}")
        assert request.headers["authorization"].startswith("ABC-100:")
        if self.is_down:
            raise httpx.ReadTimeout("nothing came back")
        body = json.loads(request.content) if request.content else {}
        self._trigger_stops()
        if path == "/orders/sync" and request.method == "POST":
            return self._place(body)
        if path == "/orders/sync" and request.method == "DELETE":
            for order in self.orders:
                if order["id"] == body["id"] and order["status"] == 6:
                    order["status"] = 1
            return httpx.Response(200, json={"s": "ok", "code": 1103, "id": body["id"]})
        answers: dict[str, Any] = {
            "/orders": {
                "orderBook": [
                    {key: value for key, value in order.items() if key != "at"}
                    for order in self.orders
                ]
            },
            "/tradebook": {"tradeBook": self._trades()},
            "/positions": {"netPositions": self._positions()},
            "/holdings": {
                "holdings": [
                    {"symbol": symbol, "remainingQuantity": quantity, "costPrice": 800}
                    for symbol, quantity in self.shares.items()
                ]
            },
            "/funds": {"fund_limit": [{"title": "Available Balance", "equityAmount": 500_000}]},
            "/multiorder/margin": {"data": {"margin_total": self.margin}},
        }
        if path in answers:
            return httpx.Response(200, json={"s": "ok", "code": 200, **answers[path]})
        if path == "/data/depth":
            symbol = request.url.params["symbol"]
            return httpx.Response(200, json={"s": "ok", "d": {symbol: self._depth(symbol)}})
        if path == "/data/history":
            return self._history(request.url.params)
        assert path == "/data/quotes", path
        rows = [
            {"n": symbol, "s": "ok", "v": self._quote(symbol)}
            for symbol in request.url.params["symbols"].split(",")
        ]
        return httpx.Response(200, json={"s": "ok", "d": rows})

    def _history(self, query: Any) -> httpx.Response:
        """Minutes that `minutes` makes up, up to the present."""
        assert query["resolution"] == "1"
        first, last = (date.fromisoformat(query[name]) for name in ("range_from", "range_to"))
        now, rows = int(self._clock().timestamp()) // 60, []
        for number in range(first.toordinal(), last.toordinal() + 1):
            day = date.fromordinal(number)
            if not is_trading_day(day):
                continue
            opened = (number - date(1970, 1, 1).toordinal()) * 1440 + 225
            for minute in range(opened, opened + 375):
                if minute <= now:
                    price = self.minutes(query["symbol"], minute)
                    rows.append([minute * 60, price, price + 1, price - 1, price, 100])
        return httpx.Response(200, json={"s": "ok", "candles": rows})

    def _quote(self, symbol: str) -> dict[str, float]:
        price = self.prices[symbol]
        return {"lp": price, "bid": price, "ask": price, "volume": 1000}

    def _depth(self, symbol: str) -> dict[str, Any]:
        level = [{"price": self.prices[symbol], "volume": 100_000, "ord": 9}]
        return {"bids": level, "ask": level, "lower_ckt": 0.05, "upper_ckt": 90_000}

    def _place(self, body: dict[str, Any]) -> httpx.Response:
        event = self.next.pop(0) if self.next else ""
        if event == "lost on the way":
            raise httpx.ReadTimeout("the order never arrived")
        if event == "refused":
            reply = {"s": "error", "code": -99, "message": "RED:Margin shortfall"}
            return httpx.Response(400, json=reply)
        if event == "no permission":
            reply = {"s": "error", "code": -50, "message": "Algo orders are not allowed"}
            return httpx.Response(400, json=reply)
        assert body["type"] == (4 if body["stopPrice"] else 1)
        price, limit = self.prices[body["symbol"]], body["limitPrice"]
        if body["stopPrice"]:
            assert body["side"] == -1 and limit < body["stopPrice"] and body["validity"] == "DAY"
            if body["stopPrice"] > price:
                reply = {"s": "error", "code": -99, "message": "Trigger price above LTP"}
                return httpx.Response(400, json=reply)
        crosses = limit >= price if body["side"] == 1 else limit <= price
        number = str(26122200000000 + len(self.orders))
        crosses = crosses and not body["stopPrice"]
        if body["symbol"].endswith("-EQ") and body["productType"] == "CNC" and body["side"] < 0:
            held = self.shares.get(body["symbol"], 0) + self._net(body["symbol"], "CNC")
            assert body["qty"] <= held, "delivery shares are sold that are not there"
        status = 2 if crosses else 6 if body["validity"] == "DAY" else 1
        if event == "rejected later":
            status = 5
        self.orders.append(
            {
                "id": number,
                "symbol": body["symbol"],
                "qty": body["qty"],
                "side": body["side"],
                "status": status,
                "filledQty": body["qty"] if status == 2 else 0,
                "tradedPrice": price if status == 2 else 0,
                "orderTag": f"1:{body['orderTag']}",
                "productType": body["productType"],
                "stop": body["stopPrice"],
                "limit": limit,
                "at": self._clock(),
                "message": "RMS: blocked for this scrip" if status == 5 else "",
            }
        )
        if event == "answer lost":
            raise httpx.ReadTimeout("the order arrived")
        reply = {"s": "ok", "code": 1101, "message": "Order submitted", "id": number}
        return httpx.Response(200, json=reply)

    def _trigger_stops(self) -> None:
        for order in self.orders:
            price = self.prices.get(order["symbol"], 0)
            if order["status"] != 6 or not order.get("stop"):
                continue
            order["triggered"] = order.get("triggered") or price <= order["stop"]
            if order["triggered"] and price >= order["limit"]:
                order |= {"status": 2, "filledQty": order["qty"], "tradedPrice": price}

    def _net(self, symbol: str, product: str) -> int:
        return sum(
            order["filledQty"] * order["side"]
            for order in self.orders
            if order["symbol"] == symbol and order.get("productType") == product
        )

    def square_off(self) -> None:
        """Fyers closes what is held as intraday, and cancels its orders."""
        for order in self.orders:
            if order["status"] == 6 and order.get("productType") == "INTRADAY":
                order["status"] = 1
        for symbol in {order["symbol"] for order in self.orders}:
            if quantity := self._net(symbol, "INTRADAY"):
                self.trade_by_hand(symbol, -quantity, "INTRADAY")

    def sell_by_hand(self, symbol: str, quantity: int, product: str = "CNC") -> None:
        """The user sells in the Fyers app."""
        self.trade_by_hand(symbol, -quantity, product)
        if symbol in self.shares and product == "CNC":
            self.shares[symbol] -= quantity

    def trade_by_hand(self, symbol: str, quantity: int, product: str) -> None:
        self.orders.append(
            {
                "id": str(9_000 + len(self.orders)),
                "symbol": symbol,
                "side": 1 if quantity > 0 else -1,
                "status": 2,
                "qty": abs(quantity),
                "filledQty": abs(quantity),
                "tradedPrice": self.prices[symbol],
                "orderTag": "",
                "productType": product,
                "at": self._clock(),
            }
        )

    def next_day(self) -> None:
        """Orders end. Shares bought become holdings, and contracts are carried over."""
        for row in self._positions():
            symbol, quantity = row["symbol"], row["netQty"]
            if row["segment"] == 11:
                self.carried[symbol] = quantity
            elif quantity > 0:  # shares that were sold have left the holdings already
                self.shares[symbol] = self.shares.get(symbol, 0) + quantity
        self.orders.clear()

    def _trades(self) -> list[dict[str, Any]]:
        return [
            {
                "orderNumber": order["id"],
                "tradeNumber": "1",
                "symbol": order["symbol"],
                "side": order["side"],
                "tradedQty": order["filledQty"],
                "tradePrice": order["tradedPrice"],
                "orderDateTime": f"{order['at'].astimezone(IST):%d-%b-%Y %H:%M:%S}",
                "segment": 10 if order["symbol"].endswith("-EQ") else 11,
                "productType": order.get("productType"),
            }
            for order in self.orders
            if order["filledQty"] and "at" in order
        ]

    def _positions(self) -> list[dict[str, Any]]:
        total = {(symbol, "MARGIN"): quantity for symbol, quantity in self.carried.items()}
        for order in self.orders:
            change = order["filledQty"] * order["side"]
            key = (order["symbol"], order.get("productType") or "MARGIN")
            total[key] = total.get(key, 0) + change
        return [
            {
                "symbol": symbol,
                "netQty": quantity,
                "netAvg": self.prices[symbol],
                "segment": 10 if symbol.endswith("-EQ") else 11,
                "productType": product,
            }
            for (symbol, product), quantity in total.items()
        ]

    @property
    def filled(self) -> list[tuple[str, int]]:
        """Every order that was filled: the symbol, and the quantity bought or sold."""
        return [
            (order["symbol"], order["filledQty"] * order["side"])
            for order in self.orders
            if order["filledQty"]
        ]


def add_contract(
    db: Session,
    key: str,
    symbol: str,
    kind: str,
    strike: int | None = None,
    side: str | None = None,
    *,
    underlying: str = "NIFTY",
    expiry: date = EXPIRY,
) -> int:
    row = Instrument(
        key=key,
        market="india",
        exchange="NFO",
        kind=kind,
        underlying=underlying,
        name=key,
        expiry=expiry,
        expires_at=datetime(expiry.year, expiry.month, expiry.day, 10, tzinfo=UTC),
        strike=strike,
        option_type=side,
        trading_session="0915-1545",
        search_text=key.lower(),
        is_active=True,
    )
    db.add(row)
    db.flush()
    _add_spec(db, row.id, 65, "0.05")
    db.add(
        BrokerSymbol(
            instrument_id=row.id,
            broker="fyers",
            exchange="NFO",
            symbol=symbol,
            token=str(row.id),
            status="ok",
            verified_at=MORNING,
        )
    )
    return row.id


def _add_spec(db: Session, instrument_id: int, lot: int, tick: str) -> None:
    db.add(
        ContractSpec(
            instrument_id=instrument_id,
            valid_from=date(2026, 1, 1),
            lot_size=Decimal(lot),
            tick_size=Decimal(tick),
            contract_value=Decimal(1),
        )
    )


class FyersDesk:
    """A live and a paper account at Fyers, with every process that trades on them."""

    def __init__(
        self,
        engine: Engine,
        db: Session,
        patch: pytest.MonkeyPatch,
        kind: AccountKind = AccountKind.FYERS_LIVE,
    ) -> None:
        # Pacing and remembered answers are for the real Fyers.
        patch.setattr("trading.fyers.rest.wait_for_turn", lambda *_, **__: None)
        patch.setattr("trading.autorun.prices._FYERS_REMEMBER", 0)
        patch.setattr("trading.orders.fyers._GAP", 0)
        patch.setattr("trading.orders.fyers._BOOK_LASTS", 0)
        self.engine, self.db = engine, db
        self.clock = Clock()
        self.clock.now = MORNING
        self.exchange = FyersExchange(self.clock)
        self.client = httpx.Client(transport=httpx.MockTransport(self.exchange))
        log_in(db)

        index = add_share(db, "NIFTY", "INDEX")
        db.scalars(
            select(BrokerSymbol).where(BrokerSymbol.instrument_id == index)
        ).one().symbol = NIFTY
        self.share = add_share(db, "SBIN")
        _add_spec(db, self.share, 1, "0.05")
        self.future = add_contract(db, "NFO:NIFTY:FUT", FUTURE, "FUT")
        self.options = {
            (strike, kind): add_contract(
                db, f"NFO:NIFTY:{strike}{kind}", option(strike, kind), "OPT", strike, kind
            )
            for strike in STRIKES
            for kind in ("CE", "PE")
        }
        db.commit()
        prices = self.exchange.prices
        prices |= {NIFTY: 26_010.0, FUTURE: 26_050.0, "NSE:SBIN-EQ": 1_000.0}
        prices |= {option(strike, kind): 100.0 for strike, kind in self.options}

        self.live = self._account("Live", kind)
        self.paper = self._account("Paper", AccountKind.PAPER)
        self.workers: dict[int, AccountWorker] = {}
        self.monitor = Monitor(engine, self.make, self.clock)
        self.runner = StrategyRunner(
            engine, lambda _: FyersPrices(engine, self.client, self.clock), self.clock
        )
        self.signals = SignalWorker(engine, self.make, self.clock)

    def _account(self, name: str, kind: AccountKind) -> Account:
        account = Account(
            name=name,
            kind=kind,
            market="india",
            currency="INR",
            capital=Decimal(1_000_000),
            peak_equity=Decimal(1_000_000),
            is_active=True,
            created_at=MORNING,
        )
        add_account(self.db, account)
        self.db.get_one(RiskLimits, account.id).allow_naked_options = True
        self.db.commit()
        return account

    def make(self, account: Account) -> Broker:
        broker: Broker
        if (live := _WITH_LOGIN.get(account.kind)) is not None:
            broker = live(self.engine, self.client, self.clock)  # type: ignore[call-arg]
        else:
            venue = FyersVenue(self.engine, self.client, self.clock)
            broker = PaperBroker(self.engine, account.id, venue, self.clock)
        broker.venue._depths._seconds = 0  # type: ignore[attr-defined]
        return broker

    def go(self, steps: int = 4, seconds: float = 1) -> None:
        for _ in range(steps):
            self.signals.step()
            self.runner.step()
            for account in (self.live, self.paper):
                if account.id not in self.workers:
                    self.workers[account.id] = AccountWorker(
                        self.engine, account.id, self.make(account), self.clock
                    )
                self.workers[account.id].step()
            self.clock.now += timedelta(seconds=seconds)
        self.monitor.step()
        self.db.expire_all()

    def held(self, account: Account) -> dict[int, Decimal]:
        self.db.expire_all()
        return {
            position.instrument_id: position.quantity
            for position in self.db.scalars(
                select(Position).where(Position.account_id == account.id, Position.quantity != 0)
            )
        }

    def close(self) -> None:
        for worker in self.workers.values():
            worker.close()
