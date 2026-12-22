"""Real orders at Fyers, against a stand-in that answers as its documentation says."""

from collections.abc import Iterator
from datetime import UTC, datetime, time
from decimal import Decimal

import pytest
from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session

from tests.fyers_market import FUTURE, FyersDesk, option
from trading.autorun.models import AutoRun
from trading.backtest.definition import Leg, Strategy, Underlying
from trading.backtest.models import SavedStrategy
from trading.orders.models import (
    AccountProblem,
    Order,
    OrderGroup,
    Position,
    RiskLimits,
    Trade,
)
from trading.orders.requests import EntryRequest, LegRequest, request_entry, request_exit


@pytest.fixture
def desk(engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[FyersDesk]:
    desk = FyersDesk(engine, db, monkeypatch)
    yield desk
    desk.close()


def enter(desk: FyersDesk, *legs: tuple[int, str, int], stop: int = 5_000) -> OrderGroup:
    request = EntryRequest(
        account_id=desk.live.id,
        legs=[LegRequest(item, side, Decimal(quantity)) for item, side, quantity in legs],
        stop_loss=Decimal(stop),
    )
    group, _ = request_entry(desk.db, request, key="1", source="test", by="me", now=desk.clock())
    desk.db.commit()
    return group


def test_a_spread_is_opened_and_closed(desk: FyersDesk) -> None:
    desk.go(3, seconds=31)  # the account's positions are compared first
    call, cover = desk.options[26_000, "CE"], desk.options[26_200, "CE"]
    group = enter(desk, (call, "sell", 65), (cover, "buy", 65))
    desk.go()
    assert (group.state, group.outcome) == ("filled", "Done")
    # The bought cover goes first.
    assert desk.exchange.filled == [(option(26_200, "CE"), 65), (option(26_000, "CE"), -65)]
    assert {order["productType"] for order in desk.exchange.orders} == {"MARGIN"}
    margin = next(check for check in group.checks or [] if check["name"] == "Margin")
    assert "150,000" in margin["detail"]  # Fyers' own figure
    assert desk.held(desk.live) == {call: -65, cover: 65}

    trade = desk.db.get_one(Trade, group.trade_id)
    request_exit(desk.db, trade, source="test", by="me", note="", now=desk.clock())
    desk.db.commit()
    desk.go(6)
    assert desk.held(desk.live) == {}
    assert sum(quantity for _, quantity in desk.exchange.filled) == 0
    assert len(desk.exchange.filled) == 4
    assert trade.closed_at is not None


@pytest.mark.parametrize("event", ["answer lost", "lost on the way"])
def test_no_answer_never_means_two_orders(desk: FyersDesk, event: str) -> None:
    desk.go(3, seconds=31)
    desk.exchange.next = [event]
    group = enter(desk, (desk.future, "buy", 65))
    desk.go(6)
    if event == "lost on the way":
        assert desk.exchange.filled == []
        desk.go(6, seconds=10)  # it is only sent again once Fyers has not shown it for a while
    assert desk.exchange.filled == [(FUTURE, 65)]
    assert (group.state, desk.held(desk.live)) == ("filled", {desk.future: 65})
    references = desk.db.scalars(select(Order.reference)).all()
    assert len(references) == (1 if event == "answer lost" else 2)


@pytest.mark.parametrize(
    ("event", "words"),
    [
        ("refused", "Margin shortfall"),
        ("rejected later", "blocked for this scrip"),
        ("no permission", "fixed IP address"),
    ],
)
def test_a_refusal_ends_the_trade(desk: FyersDesk, event: str, words: str) -> None:
    desk.go(3, seconds=31)
    desk.exchange.next = [event] * 5
    group = enter(desk, (desk.future, "buy", 65))
    desk.go(6)
    assert group.state == "failed"
    assert words in (group.outcome or "")
    assert desk.db.get_one(Trade, group.trade_id).closed_at is not None
    assert desk.exchange.calls.count("POST /orders/sync") == 1


def test_a_live_account_starts_with_one_lot(desk: FyersDesk) -> None:
    desk.go(3, seconds=31)
    group = enter(desk, (desk.future, "buy", 130))
    desk.go()
    assert (group.state, desk.exchange.orders) == ("rejected", [])
    assert "2 lots, limit 1" in (group.outcome or "")
    desk.db.get_one(RiskLimits, desk.live.id).max_lots = None
    desk.db.commit()


def test_it_waits_until_positions_are_compared(desk: FyersDesk) -> None:
    group = enter(desk, (desk.future, "buy", 65))
    desk.exchange.is_down = True
    desk.go(1)
    desk.exchange.is_down = False
    assert group.state in ("queued", "rejected")
    assert desk.exchange.orders == []


def test_own_shares_are_left_alone_but_a_strange_position_stops_trading(desk: FyersDesk) -> None:
    desk.exchange.shares = {"NSE:SBIN-EQ": 40}
    desk.go(4, seconds=31)
    assert desk.db.scalars(select(AccountProblem)).all() == []
    # Someone sells an option in the Fyers app.
    desk.exchange.orders.append(
        {
            "id": "1",
            "symbol": option(26_100, "PE"),
            "side": -1,
            "status": 2,
            "qty": 65,
            "filledQty": 65,
            "tradedPrice": 100,
            "orderTag": "",
        }
    )
    desk.go(4, seconds=31)
    [problem] = desk.db.scalars(select(AccountProblem)).all()
    assert "the broker has -65, we have 0" in problem.message


def test_a_nifty_strategy_trades_by_itself(desk: FyersDesk) -> None:
    """The same strategy on a live and a paper account, with a stop, a re-entry and an exit."""
    legs = tuple(
        Leg(side="sell", option=kind, lots=1, stop_pct=30, reentries=1) for kind in ("CE", "PE")
    )
    strategy = Strategy(
        underlying=Underlying.NIFTY, enter_at=time(10, 31), exit_at=time(15, 15), legs=legs
    )
    saved = SavedStrategy(name="Straddle", definition=strategy.model_dump(mode="json"))
    desk.db.add(saved)
    desk.db.flush()
    for account in (desk.live, desk.paper):
        desk.db.add(
            AutoRun(
                strategy_id=saved.id,
                account_id=account.id,
                definition=saved.definition,
                name="Straddle",
                tag="Straddle",
                max_loss=Decimal(9_000),
                slippage_pct=1.0,
                is_on=True,
                started_by="me",
                started_at=desk.clock(),
            )
        )
    desk.db.commit()
    desk.go(2, seconds=31)
    desk.go()
    call, put = option(26_000, "CE"), option(26_000, "PE")
    sold = {desk.options[26_000, "CE"]: -65, desk.options[26_000, "PE"]: -65}
    assert desk.held(desk.live) == desk.held(desk.paper) == sold

    desk.exchange.prices[call] = 131.0  # past the stop at 130
    desk.go(4)
    assert desk.held(desk.live) == desk.held(desk.paper) == {desk.options[26_000, "PE"]: -65}
    desk.exchange.prices[call] = 99.0  # back at its cost, so it is sold again
    desk.go(4)
    assert desk.held(desk.live) == desk.held(desk.paper) == sold

    desk.clock.now = datetime(2026, 12, 22, 9, 45, 1, tzinfo=UTC)
    desk.go(5)
    assert desk.held(desk.live) == desk.held(desk.paper) == {}
    assert sorted(desk.exchange.filled) == [(call, -65), (call, -65), (call, 65), (call, 65)] + [
        (put, -65),
        (put, 65),
    ]
    trades = desk.db.scalars(select(Trade)).all()
    assert all(trade.closed_at for trade in trades)
    # Both accounts paid the same prices, so they made the same money.
    totals = {
        desk.db.scalar(select(func.sum(Position.realised)).where(Position.trade_id == trade.id))
        for trade in trades
    }
    assert totals == {Decimal(-31 * 65)}


def test_without_todays_login_nothing_is_sent(desk: FyersDesk) -> None:
    desk.go(3, seconds=31)
    group = enter(desk, (desk.future, "buy", 65))
    desk.db.execute(
        text("UPDATE broker_connections SET access_token_encrypted = NULL, token_expires_at = NULL")
    )
    desk.db.commit()
    before = len(desk.exchange.calls)
    desk.go(3)
    assert desk.exchange.calls[before:] == []
    assert group.state in ("queued", "rejected")
