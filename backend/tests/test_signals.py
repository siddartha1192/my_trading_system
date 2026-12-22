"""TradingView alerts, from their text to the orders at Fyers and at Delta."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from tests.exchange import Desk, add_crypto
from tests.fyers_market import FUTURE, FyersDesk, option
from tests.test_autorun import Market
from trading.autorun.models import AutoDay, AutoRun
from trading.backtest.definition import Leg, Strategy, Underlying
from trading.backtest.models import SavedStrategy
from trading.instruments.models import Instrument
from trading.orders.models import Account, OrderGroup, RiskLimits, Trade
from trading.signals import symbols
from trading.signals.message import Unreadable, read
from trading.signals.models import (
    ORDERS,
    POSITION,
    Signal,
    SignalAccount,
    SignalResult,
    SignalTrade,
    WebhookEvent,
)
from trading.signals.receiver import add_event
from trading.signals.symbols import UnknownSymbol
from trading.signals.worker import SignalWorker


@pytest.fixture
def desk(engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[FyersDesk]:
    desk = FyersDesk(engine, db, monkeypatch)
    desk.go(3, seconds=31)  # the live account's positions are compared first
    yield desk
    desk.close()


def add_signal(db: Session, accounts: list[Account], **more: Any) -> Signal:
    settings: dict[str, Any] = {
        "name": "Supertrend",
        "tag": "TV1 Supertrend",
        "market": accounts[0].market,
        "token_hash": b"1",
        "token_encrypted": b"1",
        "mode": POSITION,
        "entries_from": time(9, 15),
        "entries_until": time(23, 0),
        "max_age_seconds": 60,
        "max_trades_per_day": 10,
        "any_sender": False,
        "is_on": True,
        "created_by": "me",
    }
    size = more.pop("size", ("lots", 1))
    signal = Signal(**settings | more)
    db.add(signal)
    db.flush()
    for account in accounts:
        db.add(
            SignalAccount(
                signal_id=signal.id, account_id=account.id, size_by=size[0], size=Decimal(size[1])
            )
        )
    db.commit()
    return signal


def alert(db: Session, signal: Signal, now: datetime, message: Any) -> WebhookEvent:
    body = message if isinstance(message, str) else json.dumps(message)
    event = add_event(db, signal.id, body, sender="52.32.178.7", source="webhook", now=now)
    db.commit()
    return event


def results(db: Session, event: WebhookEvent) -> list[tuple[str, str]]:
    db.expire_all()
    rows = db.scalars(
        select(SignalResult)
        .where(SignalResult.event_id == event.id)
        .order_by(SignalResult.account_id)
    )
    return [(row.state, row.detail) for row in rows]


def holds(instrument_id: int, side: str) -> dict[str, Any]:
    return {"type": "contract", "instrument_id": instrument_id, "side": side}


# Reading


@pytest.mark.parametrize(
    ("body", "words"),
    [
        ('{"position": "long", "before": "flat"}', "The chart is long"),
        ("buy", "Go long"),
        (' "EXIT" ', "Go flat"),
        ('{"action": "sell"}', "Go short"),
    ],
)
def test_reading_a_side(body: str, words: str) -> None:
    assert read(body, POSITION).words == words


@pytest.mark.parametrize(
    ("body", "words"),
    [
        ("SBIN buy 5", "Buy 5 SBIN"),
        ("NSE:SBIN buy, NIFTY261229C26000 sell 2", "Buy NSE:SBIN, Sell 2 NIFTY261229C26000"),
        ('{"symbol": "BTCUSD", "side": "close"}', "Close BTCUSD"),
        ('{"orders": [{"ticker": "X", "action": "buy", "lots": 1}]}', "Buy 1 X"),
        ("close all", "Close everything"),
    ],
)
def test_reading_orders(body: str, words: str) -> None:
    assert read(body, ORDERS).words == words


@pytest.mark.parametrize(
    ("body", "mode", "words"),
    [
        ("", POSITION, "empty"),
        ("{{strategy.market_position}}", POSITION, "did not fill in"),
        ('{"position": "long"', POSITION, "mistake"),
        ('{"position": "up"}', POSITION, "is not one of"),
        ("[1]", POSITION, "is not one of"),
        ("SBIN", ORDERS, "should be a symbol"),
        ("SBIN hold 1", ORDERS, "needs a side"),
        ("SBIN buy 1.5", ORDERS, "whole number"),
        ("SBIN buy NaN", ORDERS, "whole number"),
        ("SBIN buy 1, SBIN sell 1", ORDERS, "only appear once"),
        (",".join(f"S{n} buy 1" for n in range(9)), ORDERS, "1 to 8"),
        ('{"position": "long", "sent": "noon"}', POSITION, "timenow"),
    ],
)
def test_what_cannot_be_read(body: str, mode: str, words: str) -> None:
    with pytest.raises(Unreadable, match=words):
        read(body, mode)


@pytest.mark.parametrize(
    ("symbol", "key"),
    [
        ("SBIN", "NSE:SBIN:EQ"),
        ("NSE:SBIN", "NSE:SBIN:EQ"),
        ("NSE:SBIN-EQ", "NSE:SBIN:EQ"),
        ("NIFTY1!", "NFO:NIFTY:FUT"),
        ("NSE:NIFTYZ2026", "NFO:NIFTY:FUT"),
        (FUTURE, "NFO:NIFTY:FUT"),
        ("NSE:NIFTY261229C26000", "NFO:NIFTY:26000CE"),
        ("NIFTY261229P25800", "NFO:NIFTY:25800PE"),
        (option(26_100, "CE"), "NFO:NIFTY:26100CE"),
    ],
)
def test_indian_symbols(desk: FyersDesk, symbol: str, key: str) -> None:
    found = symbols.find(desk.db, "india", symbol, desk.clock())
    assert desk.db.get_one(Instrument, found).key == key


def test_symbols_that_mean_nothing(desk: FyersDesk) -> None:
    for symbol, words in (
        ("NIFTY", "is an index"),
        ("NIFTY2!", "not found on NSE or BSE"),
        ("NIFTY261229C99000", "not found"),
        ("NIFTY269999C26000", "not found"),
        ("BSE:SBIN", "not found"),
    ):
        with pytest.raises(UnknownSymbol, match=words):
            symbols.find(desk.db, "india", symbol, desk.clock())


def test_crypto_symbols(engine: Engine, db: Session) -> None:
    crypto = Desk(engine, db)
    dated = add_crypto(db, "C-BTC-90000-251226", "90000")
    for symbol in ("BTCUSD", "DELTAIN:BTCUSD.P", "BINANCE:BTCUSDT.P"):
        assert symbols.find(db, "crypto", symbol, crypto.clock()) == crypto.perp
    assert symbols.find(db, "crypto", "C-BTC-90000-251226", crypto.clock()) == dated


# Following a chart, at Fyers


def test_long_short_flat_on_a_live_and_a_paper_account(desk: FyersDesk) -> None:
    signal = add_signal(
        desk.db,
        [desk.live, desk.paper],
        on_long=holds(desk.future, "buy"),
        on_short=holds(desk.future, "sell"),
        stop_pct=Decimal("0.2"),
    )
    first = alert(desk.db, signal, desk.clock(), {"position": "long", "before": "flat"})
    desk.go()
    assert results(desk.db, first) == [("opened", "Went long")] * 2
    assert desk.held(desk.live) == desk.held(desk.paper) == {desk.future: 65}
    assert desk.exchange.filled == [(FUTURE, 65)]  # paper orders never reach Fyers
    trade = desk.db.scalars(select(Trade).where(Trade.account_id == desk.live.id)).one()
    assert trade.stop_loss == Decimal("3386.50")  # 0.2% of 65 at 26,050

    # The chart turns around: the old trade ends before the new one starts.
    second = alert(desk.db, signal, desk.clock(), {"position": "short", "before": "long"})
    desk.go(8)
    assert results(desk.db, second) == [("opened", "Went short")] * 2
    assert desk.held(desk.live) == desk.held(desk.paper) == {desk.future: -65}
    assert desk.exchange.filled == [(FUTURE, 65), (FUTURE, -65), (FUTURE, -65)]

    third = alert(desk.db, signal, desk.clock(), {"position": "flat", "before": "short"})
    desk.go(6)
    assert results(desk.db, third) == [("closed", "Closing what it held")] * 2
    assert desk.held(desk.live) == desk.held(desk.paper) == {}
    assert desk.exchange.filled[3:] == [(FUTURE, 65)]
    assert desk.db.scalar(select(func.count()).where(SignalTrade.ended_at.is_(None))) == 0
    assert desk.db.scalars(select(Trade.strategy).distinct()).all() == ["TV1 Supertrend"]


def nifty_straddle(**more: Any) -> Strategy:
    legs = tuple(Leg(side="sell", option=kind, lots=1) for kind in ("CE", "PE"))
    return Strategy(
        underlying=Underlying.NIFTY,
        enter_at=time(9, 20),
        exit_at=time(15, 15),
        legs=legs,
        **more,
    )


def save(db: Session, strategy: Strategy, name: str = "Straddle") -> int:
    saved = SavedStrategy(name=name, definition=strategy.model_dump(mode="json"))
    db.add(saved)
    db.commit()
    return saved.id


def test_an_alert_starts_a_nifty_option_strategy(desk: FyersDesk) -> None:
    strategy = save(desk.db, nifty_straddle())
    signal = add_signal(
        desk.db,
        [desk.live, desk.paper],
        on_long={"type": "strategy", "strategy_id": strategy},
    )
    alert(desk.db, signal, desk.clock(), "buy")
    desk.go(6)
    sold = {desk.options[26_000, "CE"]: -65, desk.options[26_000, "PE"]: -65}
    assert desk.held(desk.live) == desk.held(desk.paper) == sold
    assert sorted(desk.exchange.filled) == [
        (option(26_000, "CE"), -65),
        (option(26_000, "PE"), -65),
    ]
    runs = desk.db.scalars(select(AutoRun)).all()
    assert [run.signal_id for run in runs] == [signal.id] * 2

    alert(desk.db, signal, desk.clock(), "exit")
    desk.go(8)
    assert desk.held(desk.live) == desk.held(desk.paper) == {}
    assert len(desk.exchange.filled) == 4
    assert {day.reason for day in desk.db.scalars(select(AutoDay))} == {"signal"}
    assert not any(run.is_on for run in desk.db.scalars(select(AutoRun)))

    # It can be started again on the same day, and its own rules still end it.
    alert(desk.db, signal, desk.clock(), "buy")
    desk.go(6)
    assert desk.held(desk.live) == sold
    desk.clock.now = datetime(2026, 12, 22, 9, 45, 1, tzinfo=UTC)
    desk.go(8)
    assert desk.held(desk.live) == desk.held(desk.paper) == {}
    assert desk.db.scalar(select(func.count()).where(SignalTrade.ended_at.is_(None))) == 0


def test_a_strategy_that_is_not_for_today(desk: FyersDesk) -> None:
    signal = add_signal(
        desk.db,
        [desk.paper],
        on_long={"type": "strategy", "strategy_id": save(desk.db, nifty_straddle(weekdays=[0]))},
        on_short={
            "type": "strategy",
            "strategy_id": save(desk.db, nifty_straddle(days_to_expiry=[0]), "Expiry day"),
        },
    )
    first = alert(desk.db, signal, desk.clock(), "buy")
    second = alert(desk.db, signal, desk.clock(), "sell")
    desk.go(6)
    assert results(desk.db, first) == [("nothing", "A newer alert came")]
    assert results(desk.db, second) == [("opened", "Went short")]
    assert desk.held(desk.paper) == {}
    assert desk.db.scalar(select(func.count()).where(SignalTrade.ended_at.is_(None))) == 0
    desk.clock.forward(10)
    third = alert(desk.db, signal, desk.clock(), "buy")
    desk.go(3)
    assert results(desk.db, third) == [("refused", "Straddle does not trade on Tuesdays")]


def test_orders_that_name_contracts(desk: FyersDesk) -> None:
    signal = add_signal(desk.db, [desk.live], mode=ORDERS)
    call, cover = desk.options[26_000, "CE"], desk.options[26_200, "CE"]
    first = alert(
        desk.db, signal, desk.clock(), "NIFTY261229C26000 sell 1, NIFTY261229C26200 buy 1"
    )
    desk.go()
    assert results(desk.db, first) == [("opened", "Placed")]
    assert desk.held(desk.live) == {call: -65, cover: 65}
    # Buying it back closes it, instead of opening a second trade against the first.
    second = alert(desk.db, signal, desk.clock(), "NIFTY261229C26000 buy 1")
    desk.go()
    assert results(desk.db, second) == [("closed", "Closing NFO:NIFTY:26000CE")]
    assert desk.held(desk.live) == {cover: 65}
    # More than it holds: the first lot closes and the second opens.
    third = alert(desk.db, signal, desk.clock(), "NIFTY261229C26200 sell 2")
    desk.go(6)
    assert results(desk.db, third)[0][0] == "opened"
    assert desk.held(desk.live) == {cover: -65}
    alert(desk.db, signal, desk.clock(), "close all")
    desk.go(6)
    assert desk.held(desk.live) == {}
    assert sum(quantity for _, quantity in desk.exchange.filled) == 0

    wrong = alert(desk.db, signal, desk.clock(), "NIFTY1! buy 1, NOTHING buy 1")
    desk.go(2)
    assert results(desk.db, wrong) == [("refused", "NOTHING was not found on NSE or BSE")]
    assert desk.held(desk.live) == {}


def test_two_quick_sells_do_not_close_the_same_lot_twice(desk: FyersDesk) -> None:
    signal = add_signal(desk.db, [desk.paper], mode=ORDERS)
    alert(desk.db, signal, desk.clock(), "NIFTY1! buy 2")
    desk.go()
    assert desk.held(desk.paper) == {desk.future: 130}
    for number in (1, 2, 3):
        alert(desk.db, signal, desk.clock(), f"NIFTY1! sell 1{' ' * number}")
    desk.signals.step()  # all three before the order worker has done anything
    desk.go(6)
    assert desk.held(desk.paper) == {desk.future: -65}


@pytest.mark.parametrize(("by", "size", "lots"), [("capital", 60, 2), ("risk", 1, 1)])
def test_sizing(desk: FyersDesk, by: str, size: int, lots: int) -> None:
    # A lot is worth 16.9 lakh, and 0.5% of that is 8,466.
    desk.db.get_one(RiskLimits, desk.paper.id).risk_per_trade_pct = Decimal(5)
    signal = add_signal(
        desk.db,
        [desk.paper],
        on_long=holds(desk.future, "buy"),
        stop_pct=Decimal("0.5"),
        size=(by, size),
    )
    seen = alert(desk.db, signal, desk.clock(), "buy")
    desk.go()
    assert results(desk.db, seen) == [("opened", "Went long")]
    group = desk.db.scalars(select(OrderGroup)).one()
    assert desk.held(desk.paper) == {desk.future: 65 * lots}, group.outcome


# What must not happen, on Delta's market


class Alerts:
    """A signal that is long or short of Bitcoin, or sells a straddle."""

    def __init__(self, engine: Engine, db: Session) -> None:
        self.market = Market(engine, db)
        self.market.go("09:30", steps=0)
        self.desk, self.db = self.market.desk, db
        self.worker = SignalWorker(engine, lambda _: self.desk.broker, self.desk.clock)
        self.signal: Signal

    def use(self, **more: Any) -> None:
        settings: dict[str, Any] = {
            "on_long": holds(self.desk.perp, "buy"),
            "on_short": holds(self.desk.perp, "sell"),
            "stop_pct": Decimal(2),
            "size": ("lots", 10),
        }
        self.signal = add_signal(self.db, [self.desk.account], **settings | more)

    def send(self, message: Any) -> WebhookEvent:
        return alert(self.db, self.signal, self.desk.clock(), message)

    def go(self, steps: int = 4) -> None:
        for _ in range(steps):
            self.worker.step()
            self.market.go(steps=1)

    @property
    def held(self) -> int:
        return int(self.market.held().get(self.desk.perp, 0))

    def outcome(self, event: WebhookEvent) -> str:
        found = results(self.db, event)
        self.db.refresh(event)
        return found[0][1] if found else str(event.outcome)


@pytest.fixture
def alerts(engine: Engine, db: Session) -> Iterator[Alerts]:
    alerts = Alerts(engine, db)
    yield alerts
    if alerts.desk.worker is not None:
        alerts.desk.worker.close()


def chart(position: str, before: str, sent: datetime) -> dict[str, str]:
    return {"position": position, "before": before, "sent": f"{sent:%Y-%m-%dT%H:%M:%SZ}"}


def utc(alerts: Alerts) -> datetime:
    return alerts.desk.clock().astimezone(UTC)


def test_the_same_alert_twice_is_one_trade(alerts: Alerts) -> None:
    alerts.use()
    alerts.send("buy")
    second = alerts.send("buy")
    alerts.go()
    assert (alerts.held, alerts.outcome(second)) == (10, "The same alert arrived twice")
    alerts.desk.clock.forward(30)
    later = alerts.send("buy")
    alerts.go()
    assert (alerts.held, alerts.outcome(later)) == (10, "It is long already")
    # Closing is never taken for a repetition.
    alerts.send("exit")
    alerts.go()
    alerts.desk.clock.forward(3)
    alerts.send("sell")
    alerts.go()
    assert alerts.held == -10
    alerts.send("exit")
    alerts.go()
    assert alerts.held == 0


def test_alerts_in_the_wrong_order(alerts: Alerts) -> None:
    alerts.use()
    now = utc(alerts)
    alerts.send(chart("long", "flat", now))
    alerts.go()
    earlier = alerts.send(chart("flat", "short", now - timedelta(seconds=30)))
    # Sent in one second when the chart turned: "short" arrives before the "flat" it followed.
    alerts.send(chart("short", "flat", now + timedelta(seconds=5)))
    swapped = alerts.send(chart("flat", "long", now + timedelta(seconds=5)))
    alerts.go(8)
    assert alerts.outcome(earlier) == "A newer alert had already arrived"
    assert "belongs before the last alert" in alerts.outcome(swapped)
    assert alerts.held == -10


def test_an_old_alert_closes_but_does_not_open(alerts: Alerts) -> None:
    alerts.use()
    alerts.send("buy")
    alerts.go()
    late = alerts.send("sell")
    alerts.desk.clock.forward(300)  # the system was not running
    alerts.go()
    assert "seconds old, so its price has gone" in alerts.outcome(late)
    assert alerts.held == 0


def test_a_stopped_trade_is_not_opened_again(alerts: Alerts) -> None:
    """A chart that adds to its position says "long" again."""
    alerts.use()
    alerts.send({"position": "long", "note": 1})
    alerts.go()
    assert alerts.held == 10
    alerts.desk.venue.prices[alerts.desk.perp] = ("80000", "80001")
    alerts.go()
    assert alerts.held == 0  # its stop loss closed it
    again = alerts.send({"position": "long", "note": 2})
    alerts.go()
    assert alerts.held == 0
    assert alerts.outcome(again) == "This trade of the chart had already ended here"
    alerts.send({"position": "flat"})
    alerts.send({"position": "long", "note": 3})
    alerts.go()
    assert alerts.held == 10


@pytest.mark.parametrize(
    ("change", "words"),
    [
        ({"is_on": False}, "switched off"),
        ({"entries_until": time(9, 20)}, "only allowed from 09:15 to 09:20"),
        ({"max_trades_per_day": 1}, "already made 1 trades today"),
    ],
)
def test_new_trades_that_are_not_allowed(
    alerts: Alerts, change: dict[str, Any], words: str
) -> None:
    alerts.market.go("10:00", steps=0)
    alerts.use()
    alerts.send("buy")
    alerts.go()
    for name, value in change.items():
        setattr(alerts.signal, name, value)
    alerts.db.commit()
    turned = alerts.send("sell")
    alerts.go(6)
    assert words in alerts.outcome(turned)
    assert alerts.held == 0  # it is still closed


def test_the_daily_closing_time(alerts: Alerts) -> None:
    alerts.use(close_at=time(23, 15))
    alerts.market.go("10:00", steps=0)
    alerts.send("buy")
    alerts.go()
    assert alerts.held == 10
    alerts.market.go("23:15", steps=0)
    alerts.go()
    assert alerts.held == 0
    trade = alerts.db.scalars(select(SignalTrade)).one()
    assert trade.closing == "The daily closing time, 23:15"


def test_no_price_is_waited_for_until_the_alert_is_old(alerts: Alerts) -> None:
    alerts.use()
    prices = alerts.desk.venue.prices.pop(alerts.desk.perp)
    first = alerts.send("buy")
    alerts.go(3)
    assert results(alerts.db, first)[0][0] == "waiting"
    alerts.desk.venue.prices[alerts.desk.perp] = prices
    alerts.go(3)
    assert alerts.held == 10
    alerts.send("exit")
    alerts.go()
    del alerts.desk.venue.prices[alerts.desk.perp]
    alerts.desk.clock.forward(20)
    second = alerts.send("buy")
    alerts.go(3)
    alerts.desk.clock.forward(60)
    alerts.go(2)
    assert results(alerts.db, second)[0][0] == "refused"


def test_a_dead_process_carries_on(
    alerts: Alerts, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever moment it dies at, each alert has its effect once."""
    alerts.use()
    commit, countdown = Session.commit, [0]

    class Died(BaseException):
        pass

    def dying(self: Session) -> None:
        countdown[0] -= 1
        if countdown[0] == 0:
            self.rollback()
            raise Died
        commit(self)

    monkeypatch.setattr(Session, "commit", dying)
    wanted = 0
    for moment in range(1, 9):
        side, wanted = ("sell", -10) if wanted == 10 else ("buy", 10)
        alerts.send(f"{side}{' ' * moment}")
        countdown[0] = moment
        try:
            alerts.worker.step()
        except Died:
            alerts.worker = SignalWorker(engine, lambda _: alerts.desk.broker, alerts.desk.clock)
        countdown[0] = 0
        alerts.go(8)
        assert alerts.held == wanted, moment
    assert alerts.db.scalar(select(func.count()).select_from(SignalTrade)) == 8
    entries = select(func.count()).where(OrderGroup.source == "tradingview")
    assert alerts.db.scalar(entries) == 15  # eight entries and seven exits


def test_one_broken_signal_does_not_stop_the_others(
    alerts: Alerts, monkeypatch: pytest.MonkeyPatch
) -> None:
    alerts.use()
    broken = add_signal(
        alerts.db,
        [alerts.desk.account],
        name="Broken",
        token_hash=b"2",
        on_long={"type": "nonsense"},
    )
    alert(alerts.db, broken, alerts.desk.clock(), "buy")
    alerts.send("buy")
    with pytest.raises(ValueError, match="nonsense"):
        alerts.worker.step()
    alerts.market.go(steps=3)
    assert alerts.held == 10
