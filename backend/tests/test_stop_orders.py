"""Stop orders that wait at the broker, and everything that must not go wrong with them."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from tests.exchange import Desk, Killed
from tests.test_api import sign_in
from tests.test_orders import at_broker, close, group, held, titles
from trading.instruments.models import BrokerSymbol, Instrument
from trading.orders.broker import OutsideFill, Refused, Terms, Ticket, Update
from trading.orders.models import Order, OrderGroup, PaperOrder, Position, Trade
from trading.orders.requests import (
    CANCEL_ENTRIES,
    CLOSE_ALL,
    BadRequest,
    EntryRequest,
    halt,
    request_exit,
)

TEN = Decimal(10)


@pytest.fixture
def desk(engine: Engine, db: Session) -> Iterator[Desk]:
    desk = Desk(engine, db)
    yield desk
    if desk.worker is not None:
        desk.worker.close()


def buy(desk: Desk, instrument: int = 0, quantity: int = 10, **more: Any) -> None:
    """Buy, with a stop order 10% below."""
    more.setdefault("stop_order_pct", TEN)
    desk.enter((instrument or desk.call_90, "buy", quantity), stop_loss=None, **more)
    desk.step(2)


def stop_orders(desk: Desk) -> list[Order]:
    desk.db.expire_all()
    return list(
        desk.db.scalars(select(Order).where(Order.trigger_price.is_not(None)).order_by(Order.id))
    )


def waiting(desk: Desk) -> list[tuple[int, int, str]]:
    """What waits at the broker, as the broker sees it: contract, quantity, limit."""
    return [
        (
            order.instrument_id,
            int(order.quantity - order.filled),
            f"{order.limit_price.normalize():f}",
        )
        for order in desk.db.scalars(
            select(PaperOrder).where(PaperOrder.state.in_(["open", "partial"]))
        )
    ]


def is_closed(desk: Desk, trade_id: int = 1) -> bool:
    return desk.db.get_one(Trade, trade_id, populate_existing=True).closed_at is not None


def price(desk: Desk, bid: str, ask: str, instrument: int = 0) -> None:
    desk.venue.prices[instrument or desk.call_90] = (bid, ask)


# Normal working


def test_it_is_placed_after_the_buying_and_only_then(desk: Desk) -> None:
    desk.enter((desk.call_90, "buy", 10), stop_loss=None, stop_order_pct=TEN)
    assert not waiting(desk)
    desk.step()
    bought, stop = desk.broker.placed
    assert (bought.side, bought.trigger_price) == ("buy", None)
    # Bought at 1010, so 10% below is 909, and the limit is another 2% lower.
    assert (stop.side, stop.quantity, stop.trigger_price) == ("sell", 10, 909)
    assert (stop.limit_price, stop.rests, stop.reduce_only) == (891, True, True)
    desk.step(20, seconds=5)
    assert len(desk.broker.placed) == 2


def test_no_tick_no_stop_order(desk: Desk) -> None:
    desk.enter((desk.call_90, "buy", 10), stop_loss=None)
    desk.step(5, seconds=5)
    assert len(desk.broker.placed) == 1


def test_it_sells_when_the_price_gets_there(desk: Desk) -> None:
    buy(desk)
    price(desk, "905", "907")
    desk.watch()
    desk.step(3, seconds=1)
    assert held(desk) == at_broker(desk) == {}
    assert is_closed(desk) and not waiting(desk)
    stop = desk.db.scalars(select(OrderGroup).where(OrderGroup.purpose == "stop")).one()
    assert stop.state == "filled"
    assert "Manual trade: stop order filled" in titles(desk)
    desk.step(5, seconds=15)
    desk.watch()
    assert len(desk.broker.placed) == 2


def test_every_bought_contract_gets_its_own(desk: Desk) -> None:
    desk.enter(
        (desk.call_90, "buy", 10), (desk.put_85, "buy", 10), stop_loss=None, stop_order_pct=TEN
    )
    desk.step(2)
    assert {(row[0], row[1]) for row in waiting(desk)} == {(desk.call_90, 10), (desk.put_85, 10)}
    price(desk, "810", "812", desk.put_85)
    desk.watch()
    desk.step(3, seconds=1)
    assert held(desk) == {desk.call_90: 10}
    assert not is_closed(desk)
    assert [row[0] for row in waiting(desk)] == [desk.call_90]


# Closing a trade


@pytest.mark.parametrize("how", ["by hand", "kill switch"])
def test_it_is_withdrawn_before_anything_is_sold(desk: Desk, how: str) -> None:
    buy(desk)
    at_that_moment: list[list[Any]] = []
    place = desk.broker.place

    def watch(ticket: Ticket) -> Update:
        desk.db.expire_all()
        at_that_moment.append(waiting(desk))
        return place(ticket)

    desk.broker.place = watch  # type: ignore[method-assign]
    if how == "by hand":
        close(desk)
    else:
        halt(desk.db, level=CLOSE_ALL, reason="test", by="test", now=desk.clock())
        desk.db.commit()
    desk.step(3, seconds=1)
    assert at_that_moment == [[]]
    assert held(desk) == at_broker(desk) == {}
    assert is_closed(desk) and not waiting(desk)
    assert not any("no stop order" in title for title in titles(desk))


def test_blocking_new_trades_keeps_it(desk: Desk) -> None:
    buy(desk)
    halt(desk.db, level=CANCEL_ENTRIES, reason="test", by="test", now=desk.clock())
    desk.db.commit()
    desk.step(3, seconds=5)
    assert len(waiting(desk)) == 1


def test_nothing_is_sold_while_the_broker_does_not_confirm(desk: Desk) -> None:
    buy(desk)
    cancel = desk.broker.cancel
    desk.broker.cancel = lambda *_: None  # type: ignore[method-assign]
    close(desk)
    desk.step(35, seconds=2)
    assert len(desk.broker.placed) == 2 and held(desk) == {desk.call_90: 10}
    assert "Manual trade: could not be closed yet" in titles(desk)
    desk.broker.cancel = cancel  # type: ignore[method-assign]
    desk.step(3, seconds=2)
    assert held(desk) == at_broker(desk) == {}
    assert is_closed(desk)


def test_it_fills_while_it_is_being_withdrawn(desk: Desk) -> None:
    """Both would have sold the same contracts."""
    buy(desk)
    price(desk, "905", "907")
    desk.broker.cancel = lambda *_: None  # type: ignore[method-assign]
    close(desk)
    desk.step(3, seconds=1)
    assert held(desk) == at_broker(desk) == {}
    assert is_closed(desk)
    assert len(desk.broker.placed) == 2


def test_after_closing_a_part_it_covers_the_rest(desk: Desk) -> None:
    buy(desk)
    trade = desk.db.get_one(Trade, 1)
    request_exit(
        desk.db,
        trade,
        source="test",
        by="test",
        note="half",
        now=desk.clock(),
        only={desk.call_90: Decimal(4)},
    )
    desk.db.commit()
    desk.step(3, seconds=1)
    assert held(desk) == {desk.call_90: 6}
    assert [row[1] for row in waiting(desk)] == [6]


def test_a_position_closed_at_the_broker(desk: Desk) -> None:
    buy(desk)
    desk.broker.outside = [
        OutsideFill(
            "f1", "x9", "C-BTC-90000", "sell", TEN, Decimal(990), Decimal(0), desk.clock(), "normal"
        )
    ]
    desk.step(3, seconds=10)
    assert is_closed(desk) and not waiting(desk)
    assert len(desk.broker.placed) == 2


# Changes


def test_a_limit_order_that_fills_in_parts(desk: Desk) -> None:
    desk.venue.sizes[desk.call_90] = "4"
    desk.enter(
        (desk.call_90, "buy", 10),
        stop_loss=None,
        stop_order_pct=TEN,
        limit="1010",
        valid_for=timedelta(hours=1),
    )
    desk.step()
    assert waiting(desk)[-1][:2] == (desk.call_90, 4)
    desk.step(20, seconds=3)
    assert held(desk) == {desk.call_90: 10}
    assert [row[1] for row in waiting(desk)] == [10]


def test_larger_than_the_broker_takes(desk: Desk) -> None:
    desk.venue.rules[desk.call_90] = Terms(
        Decimal(1), Decimal("0.5"), Decimal("0.001"), max_order=Decimal(6)
    )
    buy(desk)
    desk.step(5, seconds=5)
    assert [row[1] for row in waiting(desk)] == [6]
    price(desk, "905", "907")
    desk.watch()
    desk.step(2, seconds=1)
    desk.watch()
    desk.step(3, seconds=1)
    assert held(desk) == at_broker(desk) == {}


def test_the_price_jumps_past_the_limit(desk: Desk) -> None:
    buy(desk)
    price(desk, "700", "702")
    desk.watch()
    desk.step(3, seconds=1)
    assert held(desk) == {desk.call_90: 10}, "nobody pays 891"
    desk.clock.forward(10)
    desk.watch()
    desk.step(3, seconds=1)
    assert held(desk) == at_broker(desk) == {}
    assert is_closed(desk)


def test_the_price_was_there_before_it_could_be_placed(desk: Desk) -> None:
    desk.enter((desk.call_90, "buy", 10), stop_loss=None, stop_order_pct=TEN)
    place = desk.broker.place

    def then_it_falls(ticket: Ticket) -> Update:
        news = place(ticket)
        price(desk, "800", "802")
        return news

    desk.broker.place = then_it_falls  # type: ignore[method-assign]
    desk.step(3, seconds=1)
    assert held(desk) == at_broker(desk) == {}
    assert [ticket.trigger_price for ticket in desk.broker.placed] == [None, None]


# Trouble at the broker


@pytest.mark.parametrize("event", ["killed before sending", "killed after sending"])
def test_a_worker_killed_while_placing_it(desk: Desk, event: str) -> None:
    desk.broker.next = ["", event]
    desk.enter((desk.call_90, "buy", 10), stop_loss=None, stop_order_pct=TEN)
    with pytest.raises(Killed):
        desk.step()
    desk.die()
    desk.step(5, seconds=10)
    assert [row[1] for row in waiting(desk)] == [10]


@pytest.mark.parametrize("event", ["answer lost", "lost on the way"])
def test_the_answer_is_lost(desk: Desk, event: str) -> None:
    desk.broker.next = ["", event]
    buy(desk)
    desk.step(5, seconds=10)
    assert [row[1] for row in waiting(desk)] == [10]


def test_the_broker_refuses_it(desk: Desk) -> None:
    place = desk.broker.place

    def no_stops(ticket: Ticket) -> Update:
        if ticket.trigger_price is not None:
            desk.broker.placed.append(ticket)
            raise Refused("Holdings are not authorised")
        return place(ticket)

    desk.broker.place = no_stops  # type: ignore[method-assign]
    buy(desk)
    desk.step(10, seconds=10)
    assert len(desk.broker.placed) == 2, "it must not ask over and over"
    assert titles(desk).count("Manual trade: no stop order at the broker") == 1
    price(desk, "905", "907")
    desk.watch()
    desk.step(2)
    assert held(desk) == {} and is_closed(desk)


def test_the_user_cancels_it_at_the_broker(desk: Desk) -> None:
    buy(desk)
    desk.db.scalars(select(PaperOrder).where(PaperOrder.state == "open")).one().state = "cancelled"
    desk.db.commit()
    desk.step(10, seconds=10)
    assert not waiting(desk) and len(desk.broker.placed) == 2
    assert titles(desk).count("Manual trade: no stop order at the broker") == 1
    price(desk, "905", "907")
    desk.watch()
    desk.step(2)
    assert is_closed(desk)


def test_an_order_the_broker_forgot(desk: Desk) -> None:
    buy(desk)
    desk.broker.forgotten.add(stop_orders(desk)[0].reference)
    desk.step(20, seconds=10)
    states = [order.state for order in stop_orders(desk)]
    assert states == ["cancelled", "open"]


def test_the_delta_switch_is_off_while_it_waits(desk: Desk) -> None:
    told: list[bool] = []

    def keep_alive(_: Any, *, has_stops: bool = False) -> bool:
        told.append(has_stops)
        return False

    desk.broker.keep_alive = keep_alive  # type: ignore[method-assign]
    desk.step()
    assert told == [False]
    buy(desk)
    assert told[-1] and told[1], "before the stop order was sent"
    close(desk)
    desk.step(3)
    assert told[-1] is False


# What can be asked for


@pytest.mark.parametrize(
    ("legs", "more", "words"),
    [
        ("condor", {"stop_order_pct": TEN}, "every leg is bought"),
        ("two", {"stop_order_price": TEN}, "as a percentage"),
        ("one", {"stop_order_price": TEN, "stop_order_pct": TEN}, "not both"),
        ("one", {"stop_order_pct": Decimal(100)}, "between 0 and 100"),
        ("one", {"stop_order_price": Decimal(1000), "limit": "1000"}, "below the limit"),
    ],
)
def test_what_is_not_accepted(desk: Desk, legs: str, more: dict[str, Any], words: str) -> None:
    with pytest.raises(BadRequest, match=words):
        if legs == "condor":
            desk.condor(**more)
        elif legs == "two":
            desk.enter((desk.call_90, "buy", 1), (desk.put_85, "buy", 1), **more)
        else:
            desk.enter((desk.call_90, "buy", 1), **more)


def test_it_counts_as_the_risk_of_the_trade(desk: Desk) -> None:
    """A Bitcoin future could lose without limit. Selling 1% lower loses about 8.80."""
    entry = desk.enter((desk.perp, "buy", 10), stop_loss=None, stop_order_pct=Decimal(1))
    desk.step(2)
    assert group(desk, entry).state == "filled"
    trade = desk.db.get_one(Trade, 1)
    assert trade.risk is not None and Decimal("8.7") < trade.risk < Decimal("8.9")
    too_far = desk.enter(
        (desk.perp, "buy", 10), stop_loss=None, stop_order_pct=Decimal(20), key="signal-2"
    )
    desk.step()
    assert group(desk, too_far).state == "rejected"


def test_requests_without_one_keep_their_fingerprint(desk: Desk) -> None:
    """So a signal that is repeated just after an update is still recognised."""
    plain = EntryRequest(account_id=1, legs=[])
    assert plain.fingerprint().hex().startswith("faa0bbc85119")
    assert EntryRequest(account_id=1, legs=[], stop_order_pct=TEN).fingerprint() != (
        plain.fingerprint()
    )


# From the pages


def place(desk: Desk, client: TestClient, **more: Any) -> None:
    body = {
        "account_id": desk.account.id,
        "name": "Bitcoin call",
        "legs": [{"instrument_id": desk.call_90, "side": "buy", "quantity": "10"}],
        "key": "abcdefgh1",
        **more,
    }
    answer = client.post("/api/orders", json=body)
    assert answer.status_code == 202, answer.text
    desk.step(2)
    desk.watch()
    entry = desk.db.scalars(select(OrderGroup).where(OrderGroup.purpose == "entry")).one()
    assert entry.state == "filled", entry.outcome


@pytest.fixture
def now(desk: Desk, db: Session, client: TestClient) -> None:
    """The API uses the real time, so the desk has to as well."""
    desk.clock.now = datetime.now(UTC)
    for number in (desk.call_90, desk.put_85):
        row = db.get_one(Instrument, number)
        row.expires_at = desk.clock.now + timedelta(days=5)
        row.expiry = row.expires_at.date()
    for link in db.scalars(select(BrokerSymbol)):
        link.verified_at = desk.clock.now
    db.commit()
    sign_in(client, db)


@pytest.mark.usefixtures("now")
def test_from_the_order_page_to_the_trade(desk: Desk, client: TestClient) -> None:
    place(desk, client, stop_order={"percent": "10"})
    [trade] = client.get("/api/trades").json()
    assert trade["stop_order_on"] and trade["can_have_stop_order"]
    stop = trade["positions"][0]["stop_order"]
    assert (stop["state"], float(stop["price"]), float(stop["quantity"])) == ("waiting", 909, 10)

    address = f"/api/trades/{trade['id']}/stop-order"
    number = desk.call_90

    def change(**body: Any) -> tuple[int, str]:
        answer = client.put(address, json=body)
        return answer.status_code, answer.text

    assert change(on=True, instrument_id=number, price="800")[0] == 409, "further away"
    assert change(on=True, instrument_id=number, price="1005")[0] == 409, "above the market"
    assert change(on=True, instrument_id=number, price="950")[0] == 204
    desk.step(2)
    assert [float(order.trigger_price or 0) for order in stop_orders(desk)] == [909, 950]
    assert len(waiting(desk)) == 1

    assert change(on=False)[0] == 204
    desk.step(2)
    assert not waiting(desk)
    [trade] = client.get("/api/trades").json()
    assert trade["positions"][0]["stop_order"]["state"] == "watched"
    assert change(on=True)[0] == 204
    desk.step(2)
    assert [row[2] for row in waiting(desk)] == ["931"]

    listed = client.get("/api/orders").json()
    stop_group = next(row for row in listed if row["purpose"] == "stop" and not row["finished_at"])
    assert client.post(f"/api/orders/{stop_group['id']}/cancel").status_code == 409


@pytest.mark.usefixtures("now")
def test_adding_one_to_an_open_trade(desk: Desk, client: TestClient) -> None:
    place(desk, client)
    assert not waiting(desk)
    address = "/api/trades/1/stop-order"
    assert client.put(address, json={"on": True}).status_code == 400
    assert client.put(address, json={"on": True, "percent": "10"}).status_code == 204
    desk.step(2)
    assert len(waiting(desk)) == 1
    assert client.put(address, json={"on": True, "percent": "5"}).status_code == 409


@pytest.mark.usefixtures("now")
def test_a_strategys_trade_is_left_alone(desk: Desk, client: TestClient) -> None:
    desk.enter((desk.call_90, "buy", 10), stop_loss=None)
    desk.step(2)
    [trade] = client.get("/api/trades").json()
    assert trade["can_have_stop_order"] is False
    answer = client.put("/api/trades/1/stop-order", json={"on": True, "percent": "10"})
    assert answer.status_code == 409


def test_what_the_user_moved_stays_with_the_position(desk: Desk) -> None:
    buy(desk)
    desk.db.scalars(select(Position)).one().stop_price = Decimal(950)
    desk.db.commit()
    desk.step(3, seconds=5)
    assert [row[1:] for row in waiting(desk)] == [(10, "931")]
