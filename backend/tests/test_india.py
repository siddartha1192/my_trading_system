"""What only happens on the Indian exchanges: delivery at expiry, monthly futures, the auction."""

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from tests.fyers_market import EXPIRY, FUTURE, FyersDesk, add_contract
from tests.test_signals import add_signal, alert, holds, results
from trading.alerts.models import Alert
from trading.instruments.models import BrokerSymbol, Instrument
from trading.orders import contracts
from trading.orders.models import Trade
from trading.orders.requests import (
    BadRequest,
    EntryRequest,
    LegRequest,
    request_entry,
    request_exit,
)
from trading.signals.models import WebhookEvent

NEXT_MONTH = "NSE:NIFTY27JANFUT"


@pytest.fixture
def desk(engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[FyersDesk]:
    desk = FyersDesk(engine, db, monkeypatch)
    desk.go(3, seconds=31)
    yield desk
    desk.close()


def at(hour: int, minute: int, day: date = EXPIRY) -> datetime:
    """A time in India."""
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC) - timedelta(minutes=330)


def test_a_future_moves_to_the_next_month(desk: FyersDesk, db: Session) -> None:
    january = add_contract(db, "NFO:NIFTY:2", NEXT_MONTH, "FUT", expiry=date(2027, 1, 25))
    desk.exchange.prices[NEXT_MONTH] = 26_200.0
    signal = add_signal(
        db, [desk.live, desk.paper], on_long=holds(desk.future, "buy"),
        on_short=holds(desk.future, "sell"),
    )  # fmt: skip
    first = alert(db, signal, desk.clock(), {"position": "short", "before": "flat"})
    desk.go()
    assert results(db, first) == [("opened", "Went short")] * 2
    assert desk.held(desk.live) == desk.held(desk.paper) == {desk.future: -65}
    # The paper trade was closed by hand, so there is nothing to move there.
    trade = db.scalars(select(Trade).where(Trade.account_id == desk.paper.id)).one()
    request_exit(db, trade, source="dashboard", by="me", note="", now=desk.clock())
    db.commit()
    desk.go()

    desk.clock.now = at(14, 30)
    desk.go(4)
    assert desk.held(desk.live) == {desk.future: -65}
    # It is not left without a trade because the list of contracts is out of date.
    desk.clock.now = at(14, 45)
    desk.go(4)
    assert desk.held(desk.live) == {desk.future: -65}
    db.execute(update(BrokerSymbol).values(verified_at=desk.clock()))
    db.commit()
    desk.go(8)
    assert desk.held(desk.live) == {january: -65}
    assert desk.held(desk.paper) == {}
    assert desk.exchange.filled == [(FUTURE, -65), (FUTURE, 65), (NEXT_MONTH, -65)]
    event = db.scalars(select(WebhookEvent).order_by(WebhookEvent.id.desc())).first()
    assert event is not None
    assert (event.source, event.meaning) == ("expiry", "NIFTY: the next month, still short")
    assert results(db, event) == [("opened", "Went short")]
    desk.go(8)  # and only once
    assert len(desk.exchange.filled) == 3


def test_share_contracts_are_closed_before_delivery(desk: FyersDesk, db: Session) -> None:
    symbol = "NSE:SBIN26DECFUT"
    sbin = add_contract(db, "NFO:SBIN:FUT", symbol, "FUT", underlying="SBIN")
    desk.exchange.prices[symbol] = 1_005.0
    db.commit()

    def buy(contract: int) -> None:
        request_entry(
            db,
            EntryRequest(
                desk.live.id, [LegRequest(contract, "buy", Decimal(65))], stop_loss=Decimal(5_000)
            ),
            key=f"{contract}{desk.clock()}", source="test", by="me", now=desk.clock(),
        )  # fmt: skip
        db.commit()
        desk.go()

    for contract in (sbin, desk.future):
        buy(contract)
    assert desk.held(desk.live) == {sbin: 65, desk.future: 65}
    desk.clock.now = at(14, 55)
    desk.go(3)
    assert desk.held(desk.live) == {sbin: 65, desk.future: 65}
    desk.clock.now = at(15, 0)
    desk.go(3)
    desk.go(3)
    assert desk.held(desk.live) == {desk.future: 65}  # an index ends in money
    assert any("delivery" in row.title for row in db.scalars(select(Alert)))
    try:
        buy(sbin)
    except BadRequest as exc:
        assert "delivery" in str(exc)
    assert desk.held(desk.live) == {desk.future: 65}


def test_shares_stop_before_the_closing_auction(desk: FyersDesk, db: Session) -> None:
    # As Fyers lists shares that have futures
    db.get_one(Instrument, desk.share).trading_session = "0915-1540|1815-1915"
    db.commit()
    today = date(2026, 12, 22)
    contract = contracts.load(db, [desk.share], desk.clock())[desk.share]
    assert contract.closed_reason(at(15, 29, today)) is None
    assert contract.closed_reason(at(15, 30, today)) == "The market is closed"
    future = contracts.load(db, [desk.future], desk.clock())[desk.future]
    assert future.closed_reason(at(15, 44, today)) is None
