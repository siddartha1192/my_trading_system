"""Intraday trades at Fyers: closed in time, and never sold a second time after the broker has."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from tests.exchange import Desk
from tests.fyers_market import FyersDesk, option
from tests.test_api import sign_in
from trading.alerts.models import Alert
from trading.orders import contracts, intraday
from trading.orders.models import AccountProblem, OrderGroup, Trade
from trading.orders.requests import EntryRequest, LegRequest, request_entry, request_exit
from trading.orders.venues import india_charges

SHARE = "NSE:SBIN-EQ"
CALL = option(26_000, "CE")
BOTH = pytest.mark.parametrize("what", [SHARE, CALL])


@pytest.fixture
def desk(engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[FyersDesk]:
    desk = FyersDesk(engine, db, monkeypatch)
    desk.go(3, seconds=31)  # the account's positions are compared first
    yield desk
    desk.close()


def buy(desk: FyersDesk, what: str, key: str = "1", account: Any = None, **more: Any) -> OrderGroup:
    item, quantity = (desk.share, 10) if what == SHARE else (desk.options[26_000, "CE"], 65)
    more = {"stop_order_pct": Decimal(5), "is_intraday": True, **more}
    limit = more.pop("limit", None)
    request = EntryRequest(
        account_id=(account or desk.live).id,
        legs=[LegRequest(item, "buy", Decimal(quantity), limit)],
        **more,
    )
    group, _ = request_entry(desk.db, request, key=key, source="test", by="me", now=desk.clock())
    desk.db.commit()
    desk.go(6)
    return group


def at(desk: FyersDesk, clock: str, day: int = 22) -> None:
    """Move to a time in India, on a day in December."""
    moment = datetime.combine(date(2026, 12, day), time.fromisoformat(clock), UTC)
    desk.clock.now = moment - timedelta(hours=5, minutes=30)


def live_orders(desk: FyersDesk) -> int:
    return sum(order["status"] == 6 for order in desk.exchange.orders)


def net(desk: FyersDesk, what: str) -> dict[str, int]:
    """What Fyers shows, by product."""
    return {
        row["productType"]: row["netQty"]
        for row in desk.exchange._positions()
        if row["symbol"] == what and row["netQty"]
    }


def open_trades(desk: FyersDesk) -> int:
    desk.db.expire_all()
    return len(desk.db.scalars(select(Trade).where(Trade.closed_at.is_(None))).all())


def problems(desk: FyersDesk) -> list[str]:
    return list(desk.db.scalars(select(AccountProblem.message)))


@BOTH
def test_every_order_is_intraday_and_it_ends_before_fyers_does_it(
    desk: FyersDesk, what: str
) -> None:
    buy(desk, what)
    assert live_orders(desk) == 1, "its stop order"
    at(desk, "15:14:30")
    desk.go(4)
    assert open_trades(desk) == 1
    at(desk, "15:15:01")
    desk.go(1)
    desk.go(6)
    assert open_trades(desk) == live_orders(desk) == 0
    assert net(desk, what) == {}
    assert {order["productType"] for order in desk.exchange.orders} == {"INTRADAY"}
    orders = len(desk.exchange.orders)
    desk.exchange.square_off()
    at(desk, "15:25")
    desk.go(6, seconds=31)
    assert len(desk.exchange.orders) == orders == 3
    assert problems(desk) == []


@BOTH
def test_delivery_is_left_alone(desk: FyersDesk, what: str) -> None:
    buy(desk, what, is_intraday=False)
    at(desk, "15:16")
    desk.go(6)
    assert open_trades(desk) == 1
    assert "INTRADAY" not in {order["productType"] for order in desk.exchange.orders}


@BOTH
@pytest.mark.parametrize("own", [0, 40])
def test_fyers_closed_it_while_this_system_was_off(desk: FyersDesk, what: str, own: int) -> None:
    """Selling again would open a sold position, or sell the user's own shares."""
    if own:
        desk.exchange.shares[SHARE] = own
    buy(desk, what)
    at(desk, "15:20")
    desk.exchange.square_off()
    orders = len(desk.exchange.orders)
    at(desk, "15:22")
    desk.go(8, seconds=20)
    assert len(desk.exchange.orders) == orders
    assert net(desk, what) == {} and desk.exchange.shares.get(SHARE, 0) == own
    assert open_trades(desk) == 0
    assert problems(desk) == []


@BOTH
def test_nothing_is_sent_after_fyers_time_even_if_asked(desk: FyersDesk, what: str) -> None:
    buy(desk, what)
    at(desk, "15:20:05")  # Fyers has not got round to it yet
    trade = desk.db.scalars(select(Trade)).one()
    request_exit(desk.db, trade, source="test", by="me", note="done", now=desk.clock())
    desk.db.commit()
    desk.go(6)
    assert not any(order["side"] == -1 and order["filledQty"] for order in desk.exchange.orders)
    assert live_orders(desk) == 0
    desk.exchange.square_off()
    desk.go(8, seconds=20)
    assert net(desk, what) == {} and open_trades(desk) == 0
    titles = desk.db.scalars(select(Alert.title)).all()
    assert titles.count("Manual trade: check it at your broker") == 1


@BOTH
def test_this_system_was_off_until_the_next_day(desk: FyersDesk, what: str) -> None:
    desk.exchange.shares[SHARE] = 40
    buy(desk, what)
    at(desk, "15:20")
    desk.exchange.square_off()
    desk.exchange.next_day()
    at(desk, "09:20", day=23)
    desk.go(6, seconds=31)
    assert desk.exchange.orders == [], "the user's own shares are not sold"
    assert open_trades(desk) == 0 and problems(desk) == []
    [text] = desk.db.scalars(
        select(Alert.body).where(Alert.title == "Manual trade: check it at your broker")
    )
    assert "contract note" in text


@BOTH
def test_the_user_turns_it_into_a_delivery(desk: FyersDesk, what: str) -> None:
    """An intraday sale would leave that alone and open a sold position next to it."""
    buy(desk, what)
    for order in desk.exchange.orders:
        if order["filledQty"]:
            order["productType"] = "CNC" if what == SHARE else "MARGIN"
    desk.go(12, seconds=11)
    assert live_orders(desk) == 0
    at(desk, "15:16")
    desk.go(6)
    assert "INTRADAY" not in net(desk, what)
    assert sum(net(desk, what).values()) in (10, 65)


def test_shares_sold_by_hand_next_to_the_users_own(desk: FyersDesk) -> None:
    desk.exchange.shares[SHARE] = 40
    buy(desk, SHARE)
    desk.exchange.sell_by_hand(SHARE, 10, "INTRADAY")
    desk.go(12, seconds=11)
    assert open_trades(desk) == live_orders(desk) == 0
    assert net(desk, SHARE) == {} and desk.exchange.shares[SHARE] == 40


def test_the_users_own_intraday_trade_is_not_mistaken_for_ours(desk: FyersDesk) -> None:
    buy(desk, SHARE)
    desk.exchange.trade_by_hand(SHARE, 25, "INTRADAY")
    desk.go(4, seconds=11)
    desk.exchange.sell_by_hand(SHARE, 25, "INTRADAY")
    desk.go(12, seconds=11)
    assert open_trades(desk) == 1 and net(desk, SHARE) == {"INTRADAY": 10}


def test_both_kinds_of_the_same_share(desk: FyersDesk) -> None:
    buy(desk, SHARE, key="1", is_intraday=False)
    buy(desk, SHARE, key="2")
    assert net(desk, SHARE) == {"CNC": 10, "INTRADAY": 10}
    at(desk, "15:16")
    desk.go(1)
    desk.go(6)
    assert net(desk, SHARE) == {"CNC": 10}
    [left] = desk.db.scalars(select(Trade).where(Trade.closed_at.is_(None)))
    assert not left.is_intraday
    assert problems(desk) == []


def test_an_entry_that_still_waits_is_cancelled(desk: FyersDesk) -> None:
    group = buy(desk, SHARE, limit=Decimal(990), valid_for=timedelta(hours=24))
    assert live_orders(desk) == 1
    at(desk, "15:16")
    desk.go(1)
    desk.go(6)
    assert live_orders(desk) == open_trades(desk) == 0
    desk.db.refresh(group)
    assert group.state == "cancelled"
    exits = desk.db.scalars(select(OrderGroup).where(OrderGroup.purpose == "exit")).all()
    assert len(exits) <= 1


def test_a_paper_trade_is_closed_too_and_on_the_next_day_if_need_be(desk: FyersDesk) -> None:
    buy(desk, SHARE, account=desk.paper)
    at(desk, "09:20", day=23)
    desk.go(1)
    desk.go(4)
    assert open_trades(desk) == 0


def test_too_late_for_a_new_one(desk: FyersDesk) -> None:
    at(desk, "15:15")
    group = buy(desk, SHARE)
    desk.db.refresh(group)
    assert group.state == "rejected" and "Too late for today" in (group.outcome or "")


def test_it_needs_less_margin_but_not_less_care(desk: FyersDesk) -> None:
    buy(desk, SHARE, account=desk.paper)
    buy(desk, SHARE, key="2", account=desk.paper, is_intraday=False)
    first, second = desk.db.scalars(select(Trade).order_by(Trade.id)).all()
    assert (first.margin, second.margin) == (2_000, 10_000)
    assert first.risk == second.risk


def test_charges(desk: FyersDesk) -> None:
    """One lakh of shares at NSE, by the price lists of Fyers and Zerodha."""
    share = contracts.load(desk.db, [desk.share], desk.clock())[desk.share]
    today = replace(share, is_intraday=True)
    value = Decimal(100_000)
    taxed = (Decimal(20) + Decimal("3.0699") + Decimal("0.1")) * Decimal("1.18")
    assert india_charges(today, "sell", value) == (taxed + 25).quantize(Decimal("0.01"))
    assert india_charges(today, "buy", value) == (taxed + 3).quantize(Decimal("0.01"))
    assert india_charges(share, "buy", value) == (taxed + 115).quantize(Decimal("0.01"))
    small = india_charges(today, "buy", Decimal(10_000))
    assert small < Decimal(5), "0.03%, not 20 rupees"


def test_each_broker_has_its_own_time(desk: FyersDesk) -> None:
    known = contracts.load(desk.db, [desk.share, desk.future], desk.clock())
    share, future = known[desk.share], known[desk.future]
    assert intraday.closes_at("fyers_live", [share]) == time(15, 15)
    assert intraday.closes_at("zerodha_live", [future]) == time(15, 21)
    assert intraday.closes_at("kotak_live", [share, future]) == time(15, 0)
    assert intraday.closes_at("paper", [future]) == time(15, 15)


def test_only_in_india(engine: Engine, db: Session) -> None:
    desk = Desk(engine, db)
    request = EntryRequest(
        account_id=desk.account.id,
        legs=[LegRequest(desk.call_90, "buy", Decimal(1))],
        is_intraday=True,
    )
    group, _ = request_entry(db, request, key="1", source="test", by="me", now=desk.clock())
    db.commit()
    desk.step()
    db.refresh(group)
    assert group.state == "rejected" and "in India" in (group.outcome or "")
    assert desk.worker is not None
    desk.worker.close()


def test_the_choice_is_part_of_the_request() -> None:
    """So the same key cannot be used for a delivery and then for an intraday order."""
    legs = [LegRequest(1, "buy", Decimal(1))]
    kinds = [EntryRequest(1, legs, is_intraday=choice).fingerprint for choice in (False, True)]
    assert kinds[0] != kinds[1]


def test_what_the_pages_show(desk: FyersDesk, client: TestClient) -> None:
    sign_in(client, desk.db)
    buy(desk, SHARE)
    buy(desk, SHARE, key="2", is_intraday=False)
    delivery, today = client.get("/api/trades").json()
    assert (delivery["is_intraday"], delivery["closes_at"]) == (False, None)
    assert (today["is_intraday"], today["closes_at"]) == (True, "15:15:00")
    account = next(row for row in client.get("/api/accounts").json() if row["name"] == "Live")
    assert account["limits"]["prefers_intraday"] is False
    limits = {**account["limits"], "prefers_intraday": True}
    answer = client.patch(f"/api/accounts/{account['id']}", json={"limits": limits})
    assert answer.status_code < 300, answer.text
    account = next(row for row in client.get("/api/accounts").json() if row["name"] == "Live")
    assert account["limits"]["prefers_intraday"] is True
