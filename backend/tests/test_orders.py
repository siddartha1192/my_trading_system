"""The order engine, including the failures it has to survive."""

import threading
import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from tests.exchange import EXPIRY, Desk, Killed
from trading.alerts.models import Alert
from trading.orders.broker import BrokerDown, Holding, OutsideFill, Terms
from trading.orders.engine import AccountWorker, NotTheWorker, Runner
from trading.orders.ledger import summarise
from trading.orders.models import (
    AccountProblem,
    Fill,
    Halt,
    Order,
    OrderEvent,
    OrderGroup,
    OrderLeg,
    PaperOrder,
    Position,
    RiskLimits,
    RiskSnapshot,
    Trade,
)
from trading.orders.requests import (
    BadRequest,
    EntryRequest,
    LegRequest,
    halt,
    request_entry,
    request_exit,
)


@pytest.fixture
def desk(engine: Engine, db: Session) -> Iterator[Desk]:
    desk = Desk(engine, db)
    yield desk
    if desk.worker is not None:
        desk.worker.close()


def group(desk: Desk, group_id: int) -> OrderGroup:
    return desk.db.get_one(OrderGroup, group_id, populate_existing=True)


def held(desk: Desk) -> dict[int, int]:
    rows = desk.db.execute(
        select(Position.instrument_id, func.sum(Position.quantity))
        .where(Position.quantity != 0)
        .group_by(Position.instrument_id)
    )
    return {instrument: int(quantity) for instrument, quantity in rows}


def at_broker(desk: Desk) -> dict[int, int]:
    totals: dict[int, int] = {}
    for order in desk.db.scalars(select(PaperOrder)):
        change = int(order.filled) * (1 if order.side == "buy" else -1)
        totals[order.instrument_id] = totals.get(order.instrument_id, 0) + change
    return {instrument: total for instrument, total in totals.items() if total}


def titles(desk: Desk) -> list[str]:
    return list(desk.db.scalars(select(Alert.title).order_by(Alert.id)))


def close(desk: Desk, trade_id: int = 1) -> int:
    trade = desk.db.get_one(Trade, trade_id)
    exit_group, _ = request_exit(
        desk.db, trade, source="test", by="test", note="test", now=desk.clock()
    )
    desk.db.commit()
    return exit_group.id


# Normal working


def test_a_trade_is_opened_and_closed(desk: Desk) -> None:
    entry = desk.enter((desk.perp, "buy", 10))
    desk.step()
    assert group(desk, entry).state == "filled"
    position = desk.db.scalars(select(Position)).one()
    assert (position.quantity, position.average_price, position.fees) == (10, 88001, Decimal("0.1"))

    desk.venue.prices[desk.perp] = ("89001", "89002")
    out = close(desk)
    desk.step()
    assert group(desk, out).state == "filled"
    desk.db.refresh(position)
    # 10 contracts of 0.001 BTC gained 1,000 each.
    assert (position.quantity, position.realised) == (0, Decimal(10))
    assert desk.db.get_one(Trade, 1).closed_at is not None


def test_cover_is_bought_before_options_are_sold_and_sold_after(desk: Desk) -> None:
    desk.condor()
    desk.step()
    assert [ticket.side for ticket in desk.broker.placed] == ["buy", "buy", "sell", "sell"]
    desk.broker.placed.clear()
    close(desk)
    desk.step()
    assert [ticket.side for ticket in desk.broker.placed] == ["buy", "buy", "sell", "sell"]
    assert {ticket.contract.id for ticket in desk.broker.placed[:2]} == {desk.call_90, desk.put_85}
    assert held(desk) == at_broker(desk) == {}


def test_nothing_is_sold_until_the_cover_is_complete(desk: Desk) -> None:
    desk.venue.sizes[desk.call_95] = "4"
    desk.enter((desk.call_90, "sell", 10), (desk.call_95, "buy", 10))
    desk.step()
    assert held(desk) == {desk.call_95: 4}
    desk.step(2, seconds=1)
    desk.step()
    assert held(desk) == {desk.call_95: 10, desk.call_90: -10}


def test_a_limit_order_waits_then_fills(desk: Desk) -> None:
    entry = desk.enter((desk.perp, "buy", 5), limit="87500", valid_for=timedelta(hours=1))
    desk.step(3, seconds=5)
    assert group(desk, entry).state == "working"
    assert len(desk.broker.placed) == 1
    desk.venue.prices[desk.perp] = ("87400", "87450")
    desk.step()
    assert group(desk, entry).state == "filled"
    assert desk.db.scalars(select(Fill)).one().price == 87450


def test_a_limit_order_is_cancelled_when_its_time_ends(desk: Desk) -> None:
    entry = desk.enter((desk.perp, "buy", 5), limit="87500", valid_for=timedelta(hours=1))
    desk.step()
    desk.clock.forward(3600)
    desk.step(2)
    assert group(desk, entry).state == "failed"
    assert desk.db.scalars(select(PaperOrder.state)).one() == "cancelled"
    assert desk.db.get_one(Trade, 1).closed_at is not None


def test_an_order_the_broker_forgot_does_not_block_its_trade(desk: Desk) -> None:
    waiting = {"limit": "87500", "valid_for": timedelta(hours=1)}
    lost = desk.enter((desk.perp, "buy", 5), key="lost", **waiting)
    fine = desk.enter((desk.perp, "buy", 5), key="fine", **waiting)
    desk.step()
    desk.broker.forgotten = {desk.broker.placed[0].reference}
    desk.step(5, seconds=20)
    # Reported once, although the other order is found each time.
    alerts = select(Alert.body).where(Alert.title == "Paper: new trades paused")
    assert desk.db.scalars(alerts).all() == ["The broker no longer shows an order for DELTA:BTCUSD"]
    assert group(desk, lost).state == group(desk, fine).state == "working"
    desk.step(3, seconds=20)
    assert group(desk, lost).state == "failed"
    assert group(desk, fine).state == "working"
    assert desk.db.scalars(select(AccountProblem)).all() == []


def test_a_broken_safety_switch_is_reported_once(desk: Desk) -> None:
    checked: list[bool] = []

    def keep_alive(_: datetime, *, has_stops: bool = False) -> bool:
        checked.append(len(checked) % 2 == 0)  # every second time there is nothing to do
        if checked[-1]:
            raise BrokerDown("invalid key")
        return False

    desk.broker.keep_alive = keep_alive  # type: ignore[method-assign]
    desk.step(6, seconds=5)
    assert len(checked) == 6
    assert desk.db.scalars(select(func.count()).select_from(Alert)).one() == 1


def test_an_entry_does_not_chase_a_running_price(desk: Desk) -> None:
    entry = desk.enter((desk.perp, "buy", 10))
    desk.venue.sizes[desk.perp] = "3"
    desk.step()
    desk.venue.prices[desk.perp] = ("91000", "91001")  # over 2% away
    desk.step(8, seconds=1)
    assert (group(desk, entry).state, held(desk)) == ("partial", {desk.perp: 3})
    assert max(ticket.limit_price for ticket in desk.broker.placed) <= Decimal("88001") * Decimal(
        "1.02"
    )


def test_an_exit_keeps_trying_with_a_wider_limit_and_warns(desk: Desk) -> None:
    desk.enter((desk.call_90, "buy", 1))
    desk.step()
    desk.venue.prices[desk.call_90] = ("", "1010")  # no buyers
    out = close(desk)
    desk.step(70, seconds=1)
    assert group(desk, out).state == "working"
    assert "could not be closed yet" in titles(desk)[-1]
    desk.venue.prices[desk.call_90] = ("500", "1010")
    desk.clock.forward(10)
    desk.step()
    assert group(desk, out).state == "filled"


def test_large_orders_are_split(desk: Desk) -> None:
    desk.venue.rules[desk.perp] = Terms(
        Decimal(1), Decimal("0.5"), Decimal("0.001"), max_order=Decimal(4)
    )
    entry = desk.enter((desk.perp, "buy", 10))
    desk.step(3, seconds=1)
    assert [int(ticket.quantity) for ticket in desk.broker.placed] == [4, 4, 2]
    assert group(desk, entry).state == "filled"


def test_an_expired_option_is_settled(desk: Desk) -> None:
    desk.enter((desk.call_90, "buy", 10))
    desk.step()
    desk.clock.now = EXPIRY
    desk.step()
    assert held(desk) == {desk.call_90: 10}  # the price is not published yet
    desk.venue.settled[desk.call_90] = Decimal(2010)
    desk.clock.forward(31)
    desk.step()
    assert held(desk) == {}
    assert desk.db.scalars(select(Position.realised)).one() == Decimal(10)
    assert desk.db.get_one(Trade, 1).closed_at is not None


def test_two_trades_can_hold_opposite_sides(desk: Desk) -> None:
    desk.enter((desk.perp, "buy", 10), key="long")
    desk.enter((desk.perp, "sell", 4), key="short")
    desk.step()
    close(desk, 2)
    desk.step()
    closing = desk.broker.placed[-1]
    assert (closing.side, closing.quantity) == ("buy", 4)
    # The account as a whole is long, so to the broker this buys more.
    assert not closing.reduce_only
    close(desk, 1)
    desk.step()
    assert desk.broker.placed[-1].reduce_only
    assert held(desk) == at_broker(desk) == {}


# The failures in section 10 of the plan


@pytest.mark.parametrize("moment", ["killed before sending", "killed after sending"])
def test_a_worker_killed_during_an_order(desk: Desk, moment: str) -> None:
    entry = desk.enter((desk.perp, "buy", 10))
    desk.broker.next = [moment]
    with pytest.raises(Killed):
        desk.step()
    desk.die()
    desk.step(8, seconds=5)
    assert group(desk, entry).state == "filled"
    assert held(desk) == at_broker(desk) == {desk.perp: 10}


def test_every_leg_survives_a_worker_killed_each_time(desk: Desk) -> None:
    entry = desk.condor()
    for _ in range(4):
        desk.broker.next = ["killed after sending"]
        with pytest.raises(Killed):
            desk.step(2)
        desk.die()
    desk.step(2)
    assert group(desk, entry).state == "filled"
    assert held(desk) == at_broker(desk)
    assert len(at_broker(desk)) == 4
    assert desk.db.scalar(select(func.count(PaperOrder.id))) == 4


def test_the_broker_accepts_an_order_but_the_answer_is_lost(desk: Desk) -> None:
    entry = desk.enter((desk.perp, "buy", 10))
    desk.broker.next = ["answer lost"]
    desk.step()
    assert desk.db.scalars(select(Order.state)).one() == "unknown"
    desk.step()
    assert group(desk, entry).state == "filled"
    assert len(desk.broker.placed) == 1
    assert held(desk) == at_broker(desk) == {desk.perp: 10}


def test_a_lost_order_is_only_sent_again_once_it_cannot_arrive(desk: Desk) -> None:
    entry = desk.enter((desk.perp, "buy", 10))
    desk.broker.next = ["lost on the way"]
    desk.step(5, seconds=5)
    assert len(desk.broker.placed) == 1
    desk.clock.forward(5)
    desk.step(2)
    assert len(desk.broker.placed) == 2
    assert group(desk, entry).state == "filled"
    assert at_broker(desk) == {desk.perp: 10}


def test_nothing_is_sent_while_an_order_is_unclear(desk: Desk) -> None:
    desk.enter((desk.perp, "buy", 10), key="one")
    other = desk.enter((desk.call_90, "buy", 1), key="two")
    desk.broker.next = ["answer lost"]
    desk.broker.is_down = False
    desk.step()
    desk.broker.is_down = True
    desk.step(30, seconds=5)
    assert len(desk.broker.placed) == 1
    assert desk.db.scalars(select(AccountProblem.code)).all() == ["unclear_order"]
    assert sum("new trades paused" in title for title in titles(desk)) == 1
    desk.broker.is_down = False
    desk.step(2)
    assert held(desk) == {desk.perp: 10}
    assert desk.db.scalars(select(AccountProblem.code)).all() == []
    assert group(desk, other).state == "expired"


def test_the_same_signal_ten_times_is_one_order(desk: Desk, engine: Engine) -> None:
    request = EntryRequest(
        account_id=desk.account.id,
        legs=[LegRequest(desk.perp, "buy", Decimal(10))],
        stop_loss=Decimal(50),
    )
    results: list[bool] = []
    ready = threading.Barrier(10)

    def send() -> None:
        with Session(engine) as session:
            ready.wait()
            _, is_new = request_entry(
                session, request, key="alert-7", source="test", by="test", now=desk.clock()
            )
            session.commit()
            results.append(is_new)

    threads = [threading.Thread(target=send) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    desk.step(3)
    assert sorted(results) == [False] * 9 + [True]
    assert at_broker(desk) == {desk.perp: 10}
    assert desk.db.scalar(select(func.count(Trade.id))) == 1


def test_one_key_cannot_be_used_for_two_different_orders(desk: Desk) -> None:
    desk.enter((desk.perp, "buy", 10))
    with pytest.raises(BadRequest, match="different order"):
        desk.enter((desk.perp, "buy", 11))


def test_leg_three_of_four_is_refused(desk: Desk) -> None:
    entry = desk.condor()
    desk.broker.refuse = {desk.call_90}
    desk.step(3)
    assert group(desk, entry).state == "partial"
    assert "insufficient margin" in (group(desk, entry).outcome or "")
    assert held(desk) == at_broker(desk) == {}
    assert desk.db.get_one(Trade, 1).closed_at is not None
    assert any("only partly filled" in title for title in titles(desk))


def test_an_incomplete_trade_can_be_kept(desk: Desk) -> None:
    entry = desk.condor(on_incomplete="keep")
    desk.broker.refuse = {desk.call_90}
    desk.step(3)
    assert group(desk, entry).state == "partial"
    assert held(desk) == {desk.call_95: 10, desk.put_80: 10}


def test_prices_freeze_with_a_position_open(desk: Desk) -> None:
    desk.enter((desk.perp, "buy", 10))
    desk.step()
    desk.watch()
    assert titles(desk) == []
    desk.venue.frozen_at = desk.clock()
    desk.clock.forward(61)
    desk.watch()
    desk.watch()
    problem = desk.db.scalars(select(AccountProblem)).one()
    assert "stop losses cannot be checked" in problem.message
    assert len(titles(desk)) == 1
    blocked = desk.enter((desk.call_90, "buy", 1), key="second")
    out = close(desk)
    desk.step()
    assert group(desk, blocked).state == "rejected"
    # Nobody knows the price, so the exit waits for one instead of guessing.
    assert group(desk, out).state == "working"
    desk.venue.frozen_at = None
    desk.clock.forward(5)
    desk.step()
    desk.watch()
    assert held(desk) == {}
    assert desk.db.scalars(select(AccountProblem)).all() == []


def test_the_database_restarts(desk: Desk, engine: Engine) -> None:
    """Its connections all end, first between steps and then while an order is being sent."""
    runner = Runner(engine, desk.account.id, lambda _: desk.broker, desk.clock)

    others = "datname = current_database() AND pid <> pg_backend_pid() AND backend_type LIKE 'cl%'"

    def restart() -> None:
        with engine.connect() as connection:
            query = f"SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity WHERE {others}"
            assert all(connection.scalars(text(query)))

    assert runner.step()
    entry = desk.enter((desk.perp, "buy", 10))
    desk.db.close()
    restart()
    assert not runner.step()
    assert desk.broker.placed == []

    place = desk.broker.place

    def place_during_restart(ticket):  # type: ignore[no-untyped-def]
        news = place(ticket)
        restart()
        return news

    desk.broker.place = place_during_restart  # type: ignore[method-assign]
    assert not runner.step()
    desk.broker.place = place  # type: ignore[method-assign]
    for _ in range(3):
        assert runner.step()
    runner.close()
    assert group(desk, entry).state == "filled"
    assert len(desk.broker.placed) == 1
    assert held(desk) == at_broker(desk) == {desk.perp: 10}


# One worker only


def test_a_second_worker_stays_out(desk: Desk, engine: Engine) -> None:
    desk.step()
    with pytest.raises(NotTheWorker):
        AccountWorker(engine, desk.account.id, desk.broker, desk.clock)
    assert desk.worker is not None
    desk.worker.close()
    for _ in range(100):  # the server notices a closed connection a moment later
        try:
            desk.worker = AccountWorker(engine, desk.account.id, desk.broker, desk.clock)
            return
        except NotTheWorker:
            time.sleep(0.02)
    pytest.fail("the lock was not released")


def test_a_worker_that_lost_its_lock_cannot_send(desk: Desk, engine: Engine) -> None:
    desk.step()
    desk.enter((desk.perp, "buy", 10))
    assert desk.worker is not None
    pid = desk.worker._connection.scalar(text("SELECT pg_backend_pid()"))
    desk.worker._connection.commit()
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid})
    with pytest.raises(DBAPIError):
        desk.worker.step()
    assert desk.broker.placed == []
    desk.worker = None


# The kill switch


def test_level_1_blocks_new_trades_but_not_exits(desk: Desk) -> None:
    desk.enter((desk.perp, "buy", 10))
    desk.step()
    halt(desk.db, level=1, reason="Enough", by="test", now=desk.clock())
    entry = desk.enter((desk.perp, "buy", 10), key="second")
    out = close(desk)
    desk.step()
    assert group(desk, entry).state == "rejected"
    assert "Kill switch: On: Enough" in (group(desk, entry).outcome or "")
    assert group(desk, out).state == "filled"


def test_level_2_cancels_entries_in_progress(desk: Desk) -> None:
    entry = desk.enter((desk.perp, "buy", 5), limit="87500", valid_for=timedelta(hours=1))
    desk.step()
    halt(desk.db, level=2, reason="Enough", by="test", now=desk.clock())
    desk.db.commit()
    desk.step(2)
    assert group(desk, entry).state == "cancelled"
    assert desk.db.scalars(select(PaperOrder.state)).one() == "cancelled"


def test_level_3_closes_everything_even_half_open_trades(desk: Desk) -> None:
    desk.condor(key="open")
    desk.step()
    desk.venue.sizes[desk.call_95] = "4"
    desk.enter((desk.call_90, "sell", 10), (desk.call_95, "buy", 10), key="half open")
    desk.step()
    assert held(desk)[desk.call_95] == 14
    halt(desk.db, level=3, reason="Enough", by="test", now=desk.clock())
    desk.db.commit()
    desk.venue.sizes.clear()
    desk.step(3, seconds=1)
    assert held(desk) == at_broker(desk) == {}
    assert desk.db.scalars(select(Trade.id).where(Trade.closed_at.is_(None))).all() == []


def test_a_halt_can_cover_one_strategy(desk: Desk) -> None:
    desk.enter((desk.perp, "buy", 10), key="a", strategy="breakout")
    desk.enter((desk.perp, "buy", 7), key="b", strategy="trend")
    desk.step()
    halt(desk.db, level=3, reason="Enough", by="test", now=desk.clock(), strategy="breakout")
    desk.db.commit()
    desk.step(2)
    assert held(desk) == {desk.perp: 7}


# Keeping in step with the broker


def test_a_difference_pauses_entries_until_it_is_accepted(desk: Desk) -> None:
    desk.enter((desk.perp, "buy", 10))
    desk.step()
    desk.broker.extra = {"BTCUSD": Holding(Decimal(25), Decimal(87000))}
    desk.clock.forward(31)
    desk.step()
    assert desk.db.scalars(select(AccountProblem)).all() == []  # one check proves nothing
    desk.clock.forward(31)
    desk.step()
    problem = desk.db.scalars(select(AccountProblem)).one()
    assert problem.message == "BTCUSD: the broker has 25, we have 10"
    entry = desk.enter((desk.call_90, "buy", 1), key="second")
    desk.step()
    assert group(desk, entry).state == "rejected"

    problem.accept_broker = True
    desk.db.commit()
    desk.clock.forward(31)
    desk.step()
    assert held(desk) == {desk.perp: 25}
    outside = desk.db.scalars(select(Trade).where(Trade.strategy == "outside")).one()
    assert desk.db.get_one(Position, (outside.id, desk.perp)).average_price == 87000
    desk.clock.forward(31)
    desk.step()
    assert desk.db.scalars(select(AccountProblem)).all() == []


def test_a_liquidation_at_the_broker_is_recorded_once(desk: Desk) -> None:
    desk.enter((desk.perp, "buy", 10))
    desk.step()
    desk.broker.outside = [
        OutsideFill(
            key="9",
            broker_order_id="77",
            symbol="BTCUSD",
            side="sell",
            quantity=Decimal(10),
            price=Decimal(80000),
            fee=Decimal(1),
            at=desk.clock(),
            kind="liquidation",
        )
    ]
    for _ in range(3):
        desk.clock.forward(31)
        desk.step()
    assert held(desk) == {}
    assert desk.db.scalars(select(Position.realised)).one() == Decimal("-80.01")
    assert desk.db.get_one(Trade, 1).closed_at is not None
    assert sum("liquidation" in title for title in titles(desk)) == 1


def test_history_cannot_be_changed(desk: Desk) -> None:
    desk.enter((desk.perp, "buy", 10))
    with pytest.raises(DBAPIError, match="order_events is append-only"):
        desk.db.execute(text("DELETE FROM order_events"))
    desk.db.rollback()
    assert desk.db.scalars(select(OrderEvent.what)).all() == ["requested"]


# Risk


def reasons(desk: Desk, group_id: int) -> str:
    return group(desk, group_id).outcome or ""


def test_an_order_that_waited_too_long_is_dropped(desk: Desk) -> None:
    entry = desk.enter((desk.perp, "buy", 10))
    desk.clock.forward(61)
    desk.step()
    assert group(desk, entry).state == "expired"
    assert desk.broker.placed == []
    assert titles(desk) == ["Manual trade: not placed"]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"stop_loss": None}, "needs a stop loss"),
        ({"stop_loss": Decimal("100.5")}, "Could lose 100.50 USD, limit 100.00"),
    ],
)
def test_risk_per_trade(desk: Desk, change: dict[str, Decimal | None], expected: str) -> None:
    entry = desk.enter((desk.perp, "sell", 10), **change)
    desk.step()
    assert expected in reasons(desk, entry)


def test_a_covered_trade_needs_no_stop_loss(desk: Desk) -> None:
    entry = desk.condor(stop_loss=None)
    desk.step()
    assert group(desk, entry).state == "filled"
    # A 5,000 wide spread on 0.01 BTC, less 13.40 received for both sides.
    assert desk.db.get_one(Trade, 1).risk == Decimal("36.60")


def test_selling_an_option_without_cover(desk: Desk) -> None:
    entry = desk.enter((desk.call_90, "sell", 10))
    desk.step()
    assert "without buying one to cover it" in reasons(desk, entry)
    desk.db.get_one(RiskLimits, desk.account.id).allow_naked_options = True
    entry = desk.enter((desk.call_90, "sell", 10), key="second")
    desk.step()
    assert group(desk, entry).state == "filled"


def test_margin_limit(desk: Desk) -> None:
    entry = desk.enter((desk.perp, "buy", 700))  # 61,600 of Bitcoin, a tenth of it as margin
    desk.step()
    assert "Would use 6,160.07 USD, limit 6,000.00" in reasons(desk, entry)


def test_order_rate(desk: Desk) -> None:
    desk.db.get_one(RiskLimits, desk.account.id).max_entries_per_minute = 2
    groups = [desk.enter((desk.perp, "buy", 1), key=str(number)) for number in range(3)]
    desk.step()
    assert [group(desk, number).state for number in groups] == ["filled", "filled", "rejected"]


def test_a_stop_loss_closes_the_trade(desk: Desk) -> None:
    desk.enter((desk.perp, "buy", 10))
    desk.step()
    desk.venue.prices[desk.perp] = ("83100", "83101")
    desk.watch()
    desk.step()
    assert held(desk) == {desk.perp: 10}  # down 49.10
    desk.venue.prices[desk.perp] = ("82900", "82901")
    desk.watch()
    desk.watch()
    desk.step()
    assert held(desk) == {}
    assert sum("stop loss reached" in title for title in titles(desk)) == 1
    assert desk.db.scalar(select(func.count(OrderLeg.id))) == 2


def test_the_daily_loss_limit_stops_entries_until_tomorrow(desk: Desk) -> None:
    desk.enter((desk.perp, "buy", 60), stop_loss=Decimal(100))
    desk.step()
    desk.venue.prices[desk.perp] = ("82900", "82901")  # down 306 of 10,000
    desk.watch()
    desk.watch()
    rules = desk.db.scalars(select(Halt.rule).order_by(Halt.rule)).all()
    assert rules == ["day_loss", "strategy_day_loss"]
    entry = desk.enter((desk.call_90, "buy", 1), key="second")
    desk.step()
    assert group(desk, entry).state == "rejected"
    assert held(desk) == {}  # its own stop loss was not blocked
    desk.clock.forward(24 * 3600)
    entry = desk.enter((desk.call_90, "buy", 1), key="third")
    desk.step()
    assert "Kill switch" not in reasons(desk, entry)


def test_risk_is_saved_every_three_minutes_and_starts_each_day(desk: Desk) -> None:
    desk.enter((desk.perp, "buy", 10))
    desk.step()
    desk.venue.prices[desk.perp] = ("87000", "87001")
    for _ in range(80):
        desk.watch()
        desk.clock.forward(5)
    rows = desk.db.scalars(select(RiskSnapshot).where(RiskSnapshot.strategy == "")).all()
    assert [row.at.minute for row in rows] == [0, 3, 6]
    assert rows[0].day_pnl == Decimal("-10.105")
    desk.clock.forward(24 * 3600)
    desk.venue.prices[desk.perp] = ("87100", "87101")
    desk.watch()
    figures = summarise(desk.db, desk.account, desk.clock()).account
    assert (figures.day_pnl, figures.equity) == (Decimal(1), Decimal("9990.895"))
