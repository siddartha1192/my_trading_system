"""Stop orders at Fyers over days: delivery shares, and what the user does in Fyers' own app."""

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from tests.fyers_market import FyersDesk, option
from trading.alerts.models import Alert
from trading.orders.models import AccountProblem, Trade
from trading.orders.requests import EntryRequest, LegRequest, request_entry, request_exit

SHARE = "NSE:SBIN-EQ"
CALL = option(26_000, "CE")


@pytest.fixture
def desk(engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[FyersDesk]:
    desk = FyersDesk(engine, db, monkeypatch)
    yield desk
    desk.close()


def buy(desk: FyersDesk, what: str) -> None:
    desk.go(3, seconds=31)  # the account's positions are compared first
    item, quantity = (desk.share, 10) if what == SHARE else (desk.options[26_000, "CE"], 65)
    request = EntryRequest(
        account_id=desk.live.id,
        legs=[LegRequest(item, "buy", Decimal(quantity))],
        stop_order_pct=Decimal(5),
    )
    request_entry(desk.db, request, key="1", source="test", by="me", now=desk.clock())
    desk.db.commit()
    desk.go(6)


def waiting(desk: FyersDesk) -> list[tuple[int, float]]:
    return [
        (order["qty"], order["stop"])
        for order in desk.exchange.orders
        if order["status"] == 6 and order.get("stop")
    ]


def sold(desk: FyersDesk) -> int:
    return -sum(quantity for _, quantity in desk.exchange.filled if quantity < 0)


def trade(desk: FyersDesk) -> Trade:
    desk.db.expire_all()
    return desk.db.scalars(select(Trade)).one()


def morning(desk: FyersDesk, day: int = 23) -> None:
    """The next trading day at 09:20."""
    desk.exchange.next_day()
    desk.clock.now = datetime(2026, 12, day, 3, 50, tzinfo=UTC)


@pytest.mark.parametrize(("what", "stop"), [(SHARE, (10, 950.0)), (CALL, (65, 95.0))])
def test_it_is_placed_again_every_morning(
    desk: FyersDesk, what: str, stop: tuple[int, float]
) -> None:
    buy(desk, what)
    assert waiting(desk) == [stop]
    # After the close nothing is sent.
    desk.clock.now = datetime(2026, 12, 22, 12, tzinfo=UTC)
    desk.go(4, seconds=31)
    assert len(desk.exchange.orders) == 2
    morning(desk)
    desk.go(8, seconds=5)
    assert waiting(desk) == [stop]
    desk.exchange.prices[what] = stop[1] - 0.05
    desk.go(6)
    assert sold(desk) == stop[0] and trade(desk).closed_at is not None
    desk.go(6, seconds=31)
    assert sold(desk) == stop[0]
    assert desk.db.scalars(select(AccountProblem)).all() == []


def test_after_a_night_it_waits_until_positions_are_known(desk: FyersDesk) -> None:
    """While this system was off, the shares may have been sold."""
    buy(desk, SHARE)
    morning(desk)
    desk.exchange.shares[SHARE] = 0
    desk.go(8, seconds=5)
    assert desk.exchange.orders == []
    [problem] = desk.db.scalars(select(AccountProblem)).all()
    assert "the broker has 0, we have 10" in problem.message


def test_the_price_opens_below_it(desk: FyersDesk) -> None:
    buy(desk, SHARE)
    morning(desk)
    desk.exchange.prices[SHARE] = 900.0
    desk.go(10, seconds=5)
    assert sold(desk) == 10 and trade(desk).closed_at is not None
    assert waiting(desk) == []


@pytest.mark.parametrize("days", [0, 1])
@pytest.mark.parametrize("what", [SHARE, CALL])
def test_sold_by_hand_in_the_fyers_app(desk: FyersDesk, what: str, days: int) -> None:
    buy(desk, what)
    if days:
        morning(desk)
        desk.go(8, seconds=5)
    assert len(waiting(desk)) == 1
    quantity = waiting(desk)[0][0]
    desk.exchange.sell_by_hand(what, quantity)
    desk.go(12, seconds=5)
    assert waiting(desk) == [], "it would sell the same thing again"
    assert trade(desk).closed_at is not None
    assert desk.held(desk.live) == {}
    desk.exchange.prices[what] *= 0.9
    desk.go(6, seconds=5)
    assert sold(desk) == quantity
    assert desk.db.scalars(select(AccountProblem)).all() == []


def test_a_part_sold_by_hand(desk: FyersDesk) -> None:
    buy(desk, SHARE)
    desk.exchange.sell_by_hand(SHARE, 4)
    desk.go(14, seconds=5)
    assert desk.held(desk.live) == {desk.share: 6}
    assert waiting(desk) == [(6, 950.0)]


def test_the_users_own_shares_are_not_sold(desk: FyersDesk) -> None:
    desk.exchange.shares[SHARE] = 40
    buy(desk, SHARE)
    assert waiting(desk) == [(10, 950.0)]
    desk.exchange.prices[SHARE] = 945.0
    desk.go(6)
    assert sold(desk) == 10


def test_shares_that_are_hidden_while_the_order_waits(desk: FyersDesk) -> None:
    """It must not be withdrawn and placed again all day."""
    buy(desk, SHARE)
    morning(desk)
    desk.go(8, seconds=5)
    held = desk.exchange.shares
    for _ in range(30):
        held[SHARE] = 0 if waiting(desk) else 10
        desk.go(1, seconds=5)
    assert len(desk.exchange.orders) == 1 and waiting(desk) == []
    titles = desk.db.scalars(select(Alert.title)).all()
    assert sum("no stop order at the broker" in title for title in titles) == 1
    desk.exchange.prices[SHARE] = 940.0
    desk.go(1)  # the risk monitor sees it at the end of this
    desk.go(6)
    assert sold(desk) == 10, "this system still watches the price"


def test_closing_a_delivery_trade(desk: FyersDesk) -> None:
    buy(desk, SHARE)
    morning(desk)
    desk.go(8, seconds=5)
    seen: list[Any] = []
    place = desk.exchange._place

    def watch(body: dict[str, Any]) -> Any:
        seen.append(waiting(desk))
        return place(body)

    desk.exchange._place = watch  # type: ignore[method-assign]
    request_exit(desk.db, trade(desk), source="test", by="me", note="done", now=desk.clock())
    desk.db.commit()
    desk.go(6)
    assert seen == [[]] and sold(desk) == 10
    assert trade(desk).closed_at is not None


def test_fyers_wants_an_authorisation(desk: FyersDesk) -> None:
    desk.exchange.next = ["", "refused"]
    buy(desk, SHARE)
    desk.go(6, seconds=5)
    assert len(desk.exchange.orders) == 1 and waiting(desk) == []
    morning(desk)
    desk.go(8, seconds=5)
    assert waiting(desk) == [(10, 950.0)], "asked again on the next day"
