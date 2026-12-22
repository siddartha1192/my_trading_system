"""Strategies in code that trade: the same decisions as in a test, and real orders for them."""

import json
import math
import threading
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any, Self

import numpy as np
import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from tests.fyers_market import MORNING, FyersDesk
from tests.lab_market import CROSS, Exchange, add_bitcoin, bitcoin_test
from tests.test_signals import add_signal, holds
from trading.alerts.models import Alert
from trading.instruments.models import Instrument
from trading.lab.bars import Bars
from trading.lab.engine import simulate
from trading.lab.live import Runner, last_bar
from trading.lab.market import Instruments, look_up
from trading.lab.models import LabLive, LabRun, LabStrategy, LabVersion
from trading.lab.prices import BarStore
from trading.lab.service import LabWorker
from trading.lab.settings import Market, SearchSettings, TestSettings, fit_values
from trading.sandbox.client import Sandbox
from trading.signals.models import CODE, Signal, SignalResult, WebhookEvent

WITH_STOPS = """
from lab import ta, Signals

inputs = {}


def strategy(bars, p):
    fast, slow = ta.ema(bars.close, 5), ta.ema(bars.close, 20)
    position = ta.hold(
        long_entry=ta.crossover(fast, slow), short_entry=ta.crossunder(fast, slow)
    )
    far = 1.5 * ta.atr(bars, 14)
    again = ta.crossover(ta.rsi(bars.close, 7), 50) & (position == 1)
    return Signals(position, stop_distance=far, target_distance=3 * far, entry=again)
"""
TRAILING = WITH_STOPS.replace("target_distance=3 * far", "trail_distance=2 * far")
MOVING = WITH_STOPS.replace(
    "stop_distance=far, target_distance=3 * far, entry=again",
    "stop=ta.ema(bars.close, 20) - position * far",
)


class Kept(Sandbox):
    """The same process for every bar, because starting one takes a second."""

    def __enter__(self) -> Self:
        return self if self._socket is not None else super().__enter__()

    def __exit__(self, *_: object) -> None:
        return None


def go_live(db: Session, signal: Signal, code: str, settings: dict[str, Any], since: date) -> None:
    strategy = LabStrategy(name="A", created_by="me")
    db.add(strategy)
    db.flush()
    version = LabVersion(
        strategy_id=strategy.id, number=1, origin="user", code=code, inputs=[], notes={}
    )
    db.add(version)
    db.flush()
    names = Market.model_fields.keys()
    wanted = Market.model_validate({k: v for k, v in settings.items() if k in names})
    db.add(
        LabLive(
            signal_id=signal.id,
            version_id=version.id,
            settings=wanted.model_dump(mode="json"),
            since=since,
        )
    )
    db.commit()


@pytest.mark.parametrize("code", [CROSS, WITH_STOPS, TRAILING, MOVING])
def test_live_decisions_are_those_of_a_test(
    engine: Engine,
    db: Session,
    socket_path: str,
    code: str,
) -> None:
    """Two days of bars, one step at a time, against the simulation of the same days."""
    exchange, start = Exchange(seed=5), datetime(2026, 12, 10, 3, 7, tzinfo=UTC)
    item_id = add_bitcoin(db).id
    settings = bitcoin_test(item_id, slippage_pct=0)
    signal = Signal(
        name="Cross", tag="AI1", market="crypto", source=CODE, token_hash=b"1",
        token_encrypted=b"1", mode="position", on_long=holds(item_id, "buy"),
        on_short=holds(item_id, "sell"), entries_from=datetime.min.time(),
        entries_until=datetime.max.time().replace(microsecond=0), max_age_seconds=60,
        max_trades_per_day=500, any_sender=False, is_on=True, created_by="me",
    )  # fmt: skip
    db.add(signal)
    db.flush()
    since = date(2026, 12, 1)
    go_live(db, signal, code, settings, since)
    price = {"now": 0.0}

    def last(items: list[Instruments]) -> dict[str, float]:
        return {item.symbol: price["now"] for item in items}

    events: list[tuple[int, str]] = []
    with exchange.client as client:
        store = BarStore(engine, client, lambda: exchange.now)
        box = Kept(socket_path)
        runner = Runner(engine, store, last, lambda: box, lambda: exchange.now)
        # Its trade never exists here, so the check whether it still does is left out.
        runner._ended_elsewhere = lambda *_: False  # type: ignore[method-assign]
        bar = int(start.timestamp()) // 900 * 15
        end = bar + 2 * 1440
        while bar < end:
            candle = exchange.candle(bar)
            assert candle is not None
            long_first = [candle["open"], candle["low"], candle["high"], candle["close"]]
            row = db.get_one(LabLive, signal.id, populate_existing=True)
            if row.held is not None and row.held["side"] < 0:  # the bad side comes first
                long_first[1:3] = long_first[2:0:-1]
            for seconds, now in zip((3, 200, 500, 890), long_first, strict=True):
                exchange.now = datetime.fromtimestamp(bar * 60 + seconds, UTC)
                price["now"] = now
                if seconds == 200:  # the side may have changed at the start of the bar
                    row = db.get_one(LabLive, signal.id, populate_existing=True)
                    short = row.held is not None and row.held["side"] < 0
                    long_first = [
                        candle["open"],
                        candle["high" if short else "low"],
                        candle["low" if short else "high"],
                        candle["close"],
                    ]
                if seconds in (200, 500):
                    price["now"] = long_first[1 if seconds == 200 else 2]
                runner.step()
                for event in db.scalars(
                    select(WebhookEvent).where(WebhookEvent.state == "new")
                ).all():
                    events.append((bar, json.loads(event.body)["position"]))
                    event.state = "handled"
                db.commit()
            bar += 15
        exchange.now += timedelta(days=1)  # so that all of these days are over
        item = look_up(db, Market.model_validate(settings_of(settings)), exchange.now)
        bars = store.load(item, 15, since, exchange.now.date())
    expected = simulated(bars, code, item, settings, socket_path, start, end)
    shown = [
        (datetime.fromtimestamp(at * 60, UTC).strftime("%d %H:%M"), side) for at, side in events
    ]
    assert len(shown) > 5
    assert shown == [
        (datetime.fromtimestamp(at * 60, UTC).strftime("%d %H:%M"), side) for at, side in expected
    ]


def settings_of(settings: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in settings.items() if k in Market.model_fields}


def simulated(
    bars: Bars, code: str, item: Instruments, settings: dict[str, Any], path: str,
    start: datetime, end: int,
) -> list[tuple[int, str]]:  # fmt: skip
    """What the live strategy should have asked for, from its first new signal on."""
    with Sandbox(path) as box:
        values = fit_values(box.load(code), {})
        box.prices(bars)
        wishes = box.run(values)
    first = int(start.timestamp()) // 60
    # The bar in which it was switched on only shows what the strategy wants already. Before its
    # next new signal, the live strategy holds nothing.
    base = int((bars.starts <= first).sum())
    fresh = np.r_[False, wishes.position[1:] != wishes.position[:-1]]
    if wishes.entry is not None:
        fresh |= wishes.entry & (wishes.position != 0)
    signal = base - 1 + int(np.argmax(fresh[base - 1 :]))
    wishes.position[:signal] = 0
    trades = simulate(bars, wishes, item, TestSettings.model_validate(settings)).trades
    asked: dict[int, str] = {}
    for trade in trades:
        if trade.entered < base or bars.starts[trade.entered] >= end:
            continue
        asked[int(bars.starts[trade.entered])] = "long" if trade.side > 0 else "short"
    exits = [
        (int(bars.starts[trade.exited]), "flat")
        for trade in trades
        if trade.entered >= base and bars.starts[trade.exited] < end
        and trade.reason != "test_end"
        # A trade that turns around is asked for in one message.
        and not (trade.reason == "signal" and int(bars.starts[trade.exited]) in asked)
    ]  # fmt: skip
    entries = list(asked.items())
    return sorted(entries + exits, key=lambda pair: (pair[0], pair[1] == "flat"))


# In India, with orders


@pytest.fixture
def desk(engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[FyersDesk]:
    desk = FyersDesk(engine, db, monkeypatch)
    # The real clock is ahead of or behind the test's.
    monkeypatch.setattr(
        "trading.fyers.rest.datetime", type("Now", (datetime,), {"now": lambda tz: desk.clock()})
    )
    desk.go(3, seconds=31)
    yield desk
    desk.close()


UP_AND_DOWN = """
from lab import ta, Signals

inputs = {}


def strategy(bars, p):
    # Long from the first close above 1,010, out below 990
    position = ta.hold(long_entry=bars.close > 1010, long_exit=bars.close < 990)
    return Signals(position, stop_distance=bars.close * 0 + 15)
"""


@pytest.fixture
def live(desk: FyersDesk, db: Session, socket_path: str) -> Iterator[Any]:
    signal = add_signal(
        db, [desk.live, desk.paper], on_long=holds(desk.share, "buy"), name="Up", source=CODE,
    )  # fmt: skip
    settings = {"instrument_id": desk.share, "timeframe": "5m", "trade_as": "shares"}
    go_live(db, signal, UP_AND_DOWN, settings, date(2026, 12, 14))
    exchange = desk.exchange
    past: dict[int, float] = {}
    exchange.minutes = lambda symbol, minute: past.get(minute, 1000.0)

    from trading.lab.live import last_prices

    store = BarStore(desk.engine, desk.client, desk.clock)
    runner = Runner(
        desk.engine,
        store,
        last_prices(desk.engine, desk.client),
        lambda: Sandbox(socket_path),
        desk.clock,
    )

    class Live:
        def until(self, minutes: int, price: float) -> None:
            """Let some minutes pass at a price."""
            exchange.prices["NSE:SBIN-EQ"] = price
            for _ in range(minutes):
                past[int(desk.clock().timestamp()) // 60] = price
                desk.clock.now += timedelta(seconds=60)
                runner.step()
                desk.go(4, seconds=0)

        def sides(self) -> list[str]:
            db.expire_all()
            return [
                json.loads(event.body)["position"]
                for event in db.scalars(select(WebhookEvent).order_by(WebhookEvent.id))
            ]

    yield Live()


def test_a_share_on_a_live_and_a_paper_account(desk: FyersDesk, db: Session, live: Any) -> None:
    desk.clock.now = MORNING + timedelta(seconds=5)
    live.until(6, 1000)
    assert live.sides() == []
    live.until(6, 1012)
    assert live.sides() == ["long"]
    db.expire_all()
    results = db.scalars(select(SignalResult.detail)).all()
    assert desk.held(desk.live) == {desk.share: 1}, results
    assert desk.held(desk.paper) == {desk.share: 1}
    # The stop is 15 below the entry. It counts at once, not at the end of the bar.
    live.until(1, 996)
    assert live.sides() == ["long", "flat"]
    assert desk.held(desk.live) == {}
    # The strategy still wants to be long, and does not go in again by itself.
    live.until(10, 1015)
    assert live.sides() == ["long", "flat"]
    live.until(6, 985)
    live.until(6, 1020)
    assert live.sides() == ["long", "flat", "long"]
    assert desk.exchange.filled == [
        ("NSE:SBIN-EQ", 1), ("NSE:SBIN-EQ", -1), ("NSE:SBIN-EQ", 1),
    ]  # fmt: skip


def test_testing_a_share_and_an_index_on_fyers(
    engine: Engine, desk: FyersDesk, db: Session, socket_path: str
) -> None:
    """The same test and search as for bitcoin, with Fyers' prices and Indian costs."""
    desk.exchange.minutes = lambda _, minute: 1000 + 30 * math.sin(minute / 400) + minute % 7
    index = db.scalars(select(Instrument.id).where(Instrument.kind == "INDEX")).one()
    make = lambda: BarStore(engine, desk.client, desk.clock)  # noqa: E731
    worker = LabWorker(engine, make, lambda: Sandbox(socket_path), desk.clock)
    strategy = LabStrategy(name="A", created_by="me")
    db.add(strategy)
    db.flush()
    with Sandbox(socket_path) as box:
        described = box.load(CROSS)
    version = LabVersion(
        strategy_id=strategy.id, number=1, origin="user", code=CROSS, inputs=described, notes={}
    )
    db.add(version)
    db.flush()
    ranges = {"fast": {"min": 5, "max": 10, "step": 5}, "slow": {"min": 20, "max": 40, "step": 20}}
    wanted: list[tuple[str, int, str, dict[str, Any]]] = [
        ("test", desk.share, "shares", {}),
        ("test", index, "futures", {"close_at": 915}),
        ("search", desk.share, "shares", {"ranges": ranges, "tries": 20}),
    ]
    runs = []
    for kind, item, trade_as, more in wanted:
        settings = {
            "instrument_id": item, "timeframe": "5m", "trade_as": trade_as, "values": {},
            "first": "2026-11-02", "last": "2026-12-18", "capital": 1_000_000,
        }  # fmt: skip
        model = SearchSettings if kind == "search" else TestSettings
        dump = model.model_validate(settings | more).model_dump(mode="json")
        runs.append(LabRun(version_id=version.id, kind=kind, settings=dump))
        db.add(runs[-1])
        db.commit()
        assert worker.step(threading.Event())
    db.expire_all()
    assert [run.error for run in runs] == [None] * 3
    shares, futures, search = (run.result or {} for run in runs)
    assert (shares["name"], shares["currency"]) == ("SBIN", "INR")
    assert (futures["name"], futures["lot"]) == ("NIFTY", 65)
    for report in (shares, futures):
        assert report["summary"]["trades"] > 5
        assert report["summary"]["fees"] > 0
    # Everything is closed on the day it was opened.
    assert all(trade["entered_at"][:10] == trade["exited_at"][:10] for trade in futures["trades"])
    assert search["tried"] == 4


def test_switched_off_and_on(desk: FyersDesk, db: Session, live: Any) -> None:
    desk.clock.now = MORNING + timedelta(seconds=5)
    live.until(6, 1000)
    signal = db.scalars(select(Signal)).one()
    signal.is_on = False
    db.commit()
    live.until(6, 1012)
    signal.is_on = True
    db.commit()
    # It was not there when the signal came, so it does not join in the middle.
    live.until(11, 1013)
    assert live.sides() == []


def test_a_login_that_has_ended_is_reported_once(desk: FyersDesk, db: Session, live: Any) -> None:
    from trading.fyers.models import BrokerConnection

    for row in db.scalars(select(BrokerConnection)):
        row.token_expires_at = None
        row.access_token_encrypted = None
    db.commit()
    desk.clock.now = MORNING + timedelta(seconds=5)
    live.until(3, 1000)
    db.expire_all()
    assert "Connect Fyers" in (db.scalars(select(LabLive.problem)).one() or "")
    alerts = [title for title in db.scalars(select(Alert.title)) if "cannot read" in title]
    assert len(alerts) == 1


@pytest.mark.parametrize(
    ("now", "minutes", "end", "since"),
    [
        ("2026-12-22 09:14", 15, None, None),
        # The last bar of the day before is acted on when the market opens. Monday follows Friday.
        ("2026-12-21 09:16", 15, "2026-12-18 15:30", "2026-12-21 09:15"),
        ("2026-12-22 09:31", 15, "2026-12-22 09:30", "2026-12-22 09:30"),
        ("2026-12-22 15:29", 60, "2026-12-22 15:15", "2026-12-22 15:15"),
        ("2026-12-22 11:00", 1440, "2026-12-21 15:30", "2026-12-22 09:15"),
        ("2026-12-22 15:31", 15, None, None),
        ("2026-12-25 11:00", 15, None, None),
    ],
)
def test_when_bars_end_in_india(now: str, minutes: int, end: str | None, since: str | None) -> None:
    def moment(value: str) -> datetime:
        return datetime.fromisoformat(value + "+05:30")

    due = last_bar(moment(now), minutes, is_india=True)
    if end is None or since is None:
        assert due is None
        return
    assert due is not None
    assert (due.end, due.since) == (moment(end), moment(since))
