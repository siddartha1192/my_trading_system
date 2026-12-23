"""Prices of open trades from the live feed: used when they are sure, never when in doubt."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select, update
from sqlalchemy.orm import Session

from tests import fyers_wire as wire
from tests.fyers_market import FUTURE, NIFTY, FyersDesk, option
from tests.test_api import sign_in
from tests.test_market_data import TEN, Clock, a_share, log_in, running_feed, until
from tests.test_market_data import synced as synced
from trading.autorun.prices import FyersPrices, LiveOption
from trading.backtest.definition import Underlying
from trading.core.config import IST
from trading.fyers.connection import PLANS, Plan
from trading.fyers.models import ApiPace
from trading.fyers.rest import LimitReached, wait_for_turn
from trading.instruments.models import BrokerSymbol, Instrument
from trading.market_data import feed as feeds
from trading.market_data import live_quotes
from trading.market_data.models import Candle, FeedStatus, HistoryJob, LiveQuote, WatchedInstrument
from trading.market_data.universe import choose
from trading.orders import contracts
from trading.orders.venues import FyersVenue

INDEX = "if|nse_cm|Nifty 50"


def quoted(price: int, volume: int, at: datetime, bid: int, ask: int) -> list[int]:
    values = wire.stock(price, volume, int(at.timestamp()))
    values[6:8] = [bid, ask]
    return values


def index(price: int, at: datetime) -> list[int]:
    return [price, price, int(at.timestamp()), price, price, price]


def test_the_feed_supplies_what_is_watched(
    engine: Engine, synced: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(feeds, "_CHECK_EVERY", 0.1)
    monkeypatch.setattr(feeds, "_PUBLISH_EVERY", 0.02)
    log_in(synced)
    share, symbol, topic = a_share(synced)
    clock = Clock(TEN)
    numbers = iter(range(1, 1000))

    def seen() -> dict[str, Any] | None:
        return live_quotes.read(engine, [symbol], clock.now).quotes.get(symbol)

    def rows() -> int:
        with Session(engine) as session:
            return session.scalar(select(func.count()).select_from(LiveQuote)) or 0

    def published() -> datetime | None:
        with Session(engine) as session:
            return session.scalar(select(FeedStatus.quotes_at))

    async def scenario() -> None:
        assert seen() is None  # which also tells the feed that it is wanted
        async with running_feed(engine, clock) as (server, feed):
            await until(lambda: len(server.subscribed) == 1)
            assert topic.encode() in server.subscribed[0]

            async def say(*items: bytes) -> None:
                await server.send(wire.data(next(numbers), *items))

            async def tick(seconds: float) -> None:
                """Only the index moves."""
                clock.now += timedelta(seconds=seconds)
                await say(wire.update(1, index(2600000, clock.now)))
                await until(lambda: published() == clock.now)

            await say(
                wire.snapshot(1, INDEX, index(2600000, TEN)),
                wire.snapshot(2, topic, quoted(10000, 500, TEN, 9990, 10010)),
            )
            await until(lambda: seen() is not None)
            assert seen() == {
                "lp": Decimal(100),
                "bid": Decimal("99.9"),
                "ask": Decimal("100.1"),
                "volume": 500,
            }
            # Only the offers move.
            await say(wire.update(2, quoted(10000, 500, TEN, 9900, 9980)))
            await until(lambda: (seen() or {}).get("bid") == 99)

            # A feed that has gone silent is not believed.
            clock.now += timedelta(seconds=6)
            assert seen() is None
            await tick(0)
            assert seen() is not None

            # Neither is a contract that has not been mentioned for a minute, until an ordinary
            # call gives the same price.
            for _ in range(6):
                await tick(10)
            assert seen() is None
            other = {"lp": 100, "bid": 98.0, "ask": 99.8, "volume": 500}
            live_quotes.confirm(engine, {symbol: other}, clock.now)
            assert seen() is None
            live_quotes.confirm(engine, {symbol: {**other, "bid": 99.0}}, clock.now)
            assert seen() is not None

            # Prices of an ended connection are not used on the next one.
            await server.sockets[-1].close()
            await until(lambda: len(server.subscribed) == 2)
            await say(wire.snapshot(1, INDEX, index(2600000, clock.now)))
            await until(lambda: published() == clock.now)
            assert seen() is None
            await say(wire.snapshot(2, topic, quoted(10200, 501, clock.now, 0, 10300)))
            await until(lambda: (seen() or {}).get("lp") == 102)

            # Nobody asks any more, so it is dropped.
            clock.now += timedelta(minutes=3)
            await until(lambda: topic not in feed._topics)
            assert rows() == 0

    asyncio.run(scenario())
    # Being watched for its price alone costs no candles and no downloads.
    for table in (Candle, HistoryJob):
        assert synced.scalar(select(func.count()).where(table.instrument_id == share)) == 0


def test_yesterdays_volume_is_not_todays(engine: Engine, synced: Session) -> None:
    """Without a trade today, the price is the middle of what is offered."""
    log_in(synced)
    _, symbol, topic = a_share(synced)
    clock = Clock(TEN)
    live_quotes.read(engine, [symbol], TEN)

    async def scenario() -> None:
        async with running_feed(engine, clock) as (server, _):
            await until(lambda: len(server.subscribed) == 1)
            old = quoted(5000, 900, TEN - timedelta(days=1), 9990, 10010)
            await server.send(wire.data(1, wire.snapshot(2, topic, old)))
            await until(lambda: bool(live_quotes.read(engine, [symbol], TEN).quotes))

    asyncio.run(scenario())
    assert live_quotes.read(engine, [symbol], TEN).quotes[symbol]["volume"] == 0


def test_open_trades_come_before_the_watchlist(engine: Engine, synced: Session) -> None:
    rows = synced.execute(
        select(BrokerSymbol.symbol, Instrument.id)
        .join(Instrument)
        .where(
            Instrument.kind != "INDEX",
            BrokerSymbol.broker == "fyers",
            BrokerSymbol.status == "ok",
            Instrument.is_active,
            Instrument.expires_at.is_(None) | (Instrument.expires_at > TEN),
        )
        .order_by(Instrument.id)
        .limit(9)
    ).all()
    assert len(rows) == 9
    synced.add_all(WatchedInstrument(instrument_id=row.id) for row in rows[:3])
    synced.commit()
    for minute, row in enumerate(rows[2:]):
        live_quotes.read(engine, [row.symbol], TEN + timedelta(seconds=minute))
    universe = choose(synced, Plan(12, 0, 0, 0, 30), TEN + timedelta(seconds=10))
    found = {item.symbol: item for item in universe.subscriptions}
    wanted = [row.symbol for row in rows[2:8]]  # at most half of the plan, oldest first
    assert [name for name, item in found.items() if item.wanted] == wanted
    # The first of them is on the watchlist too, and so keeps its candles.
    assert [found[name].candles for name in wanted] == [True] + [False] * 5


@pytest.fixture
def desk(engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch) -> Any:
    desk = FyersDesk(engine, db, monkeypatch)
    db.add(FeedStatus(broker="fyers", state="live", updated_at=desk.clock.now))
    db.commit()
    yield desk
    desk.close()


def stream(desk: FyersDesk, prices: dict[str, float]) -> None:
    """What the feed does twice a second."""
    now = desk.clock.now
    for symbol, price in prices.items():
        desk.db.execute(
            update(LiveQuote)
            .where(LiveQuote.symbol == symbol)
            .values(price=price, bid=price, ask=price, volume=1000, heard_at=now)
        )
    desk.db.execute(update(FeedStatus).values(quotes_at=now))
    desk.db.commit()


def test_watching_an_open_trade_costs_no_calls(desk: FyersDesk) -> None:
    call, put = option(26_000, "CE"), option(26_000, "PE")
    held = [LiveOption(name, Underlying.NIFTY, "CE", 26_000, TEN.date()) for name in (call, put)]
    ids = [desk.options[26_000, "CE"], desk.options[26_000, "PE"]]
    known = contracts.load(desk.db, ids, desk.clock())
    prices = FyersPrices(desk.engine, desk.client, desk.clock)
    venue = FyersVenue(desk.engine, desk.client, desk.clock)

    def watch(seconds: int, feed: dict[str, float] | None) -> int:
        before = desk.exchange.calls.count("GET /data/quotes")
        for second in range(seconds):
            if feed is not None:
                stream(desk, feed)
            assert prices.prices(held) == {call: 100, put: 100}
            if second % 5 == 0:
                marks = venue.marks(list(known.values()))
                assert {mark.price for mark in marks.values()} == {100}
                assert {mark.spot for mark in marks.values()} == {26_010}
                # Dated by when the feed last spoke, and not by when it was read.
                ages = [desk.clock.now - mark.at for mark in marks.values()]
                assert max(ages) < timedelta(seconds=5 if feed is None else 1)
            desk.clock.now += timedelta(seconds=1)
        return desk.exchange.calls.count("GET /data/quotes") - before

    everything = {call: 100.0, put: 100.0, NIFTY: 26_010.0}
    assert watch(20, None) > 0
    assert watch(120, everything) == 0
    # The index alone keeps moving: both options are looked up together, once a minute.
    assert watch(180, {NIFTY: 26_010.0}) <= 4
    # The feed stops. Within 5 seconds the ordinary calls are back.
    assert watch(4, None) == 0
    assert watch(6, None) > 0


def test_choosing_is_not_watching(desk: FyersDesk, monkeypatch: pytest.MonkeyPatch) -> None:
    """A strategy that looks through a whole chain does not fill the feed with it."""
    names = [name for name in desk.exchange.prices if name.endswith(("CE", "PE"))]
    options = [LiveOption(name, Underlying.NIFTY, "CE", 1, TEN.date()) for name in names]
    prices = FyersPrices(desk.engine, desk.client, desk.clock)
    monkeypatch.setattr("trading.autorun.prices._MOST_WATCHED", len(names) - 1)
    assert len(prices.prices(options)) == len(names)
    assert desk.db.scalar(select(func.count()).select_from(LiveQuote)) == 0
    prices.prices(options[1:])
    assert desk.db.scalar(select(func.count()).select_from(LiveQuote)) == len(names) - 1


def test_a_price_that_differs_is_not_taken_from_the_feed(desk: FyersDesk) -> None:
    """The feed is alive, but no longer passes on this one contract."""
    name, item = option(26_000, "CE"), desk.options[26_000, "CE"]
    [contract] = contracts.load(desk.db, [item], desk.clock()).values()
    venue = FyersVenue(desk.engine, desk.client, desk.clock)
    venue.marks([contract])
    stream(desk, {name: 100.0, NIFTY: 26_010.0})
    desk.exchange.prices[name] = 180.0
    desk.clock.now += timedelta(seconds=61)
    for _ in range(3):
        stream(desk, {NIFTY: 26_010.0})
        assert venue.marks([contract])[item].price == 180
        desk.clock.now += timedelta(seconds=5)


def test_a_stop_works_after_other_work_used_its_calls(
    desk: FyersDesk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The collector has to stop earlier, so an exit can still be ordered."""
    from trading.orders.models import OrderGroup, Position
    from trading.orders.requests import EntryRequest, LegRequest, request_entry

    monkeypatch.setattr("trading.fyers.rest.wait_for_turn", wait_for_turn)
    plan = Plan(100, 0.0, 200, 50, 30, kept_for_trades=60)
    monkeypatch.setitem(PLANS, "standard", plan)
    desk.go(3, seconds=31)
    request = EntryRequest(
        account_id=desk.paper.id,
        legs=[LegRequest(desk.future, "buy", Decimal(65))],
        stop_loss=Decimal(5_000),
    )
    request_entry(desk.db, request, key="1", source="test", by="me", now=desk.clock())
    desk.db.commit()
    desk.go(4)
    assert desk.held(desk.paper) == {desk.future: 65}
    with pytest.raises(LimitReached, match="kept for open trades"):
        for _ in range(200):
            wait_for_turn(desk.engine, plan, for_trades=False)
    prices = {FUTURE: 26_050.0, NIFTY: 26_010.0}
    for _ in range(100):  # more looks than there are calls left
        stream(desk, prices)
        desk.monitor.step()
        desk.clock.now += timedelta(seconds=1)
    desk.exchange.prices[FUTURE] = prices[FUTURE] = 25_900.0  # 9,750 down
    stream(desk, prices)
    desk.monitor.step()
    desk.go(4)
    assert desk.held(desk.paper) == {}
    assert desk.db.scalars(select(OrderGroup.source).order_by(OrderGroup.id.desc())).first() == (
        "stop_loss"
    )
    assert desk.db.scalar(select(func.sum(Position.realised))) == -150 * 65


def test_the_dashboard_shows_calls_and_streamed_prices(
    engine: Engine, client: TestClient, db: Session
) -> None:
    sign_in(client, db)
    assert client.get("/api/market-data/status").json()["calls"] is None
    log_in(db)
    now = datetime.now(UTC)
    db.add(FeedStatus(broker="fyers", state="live", subscribed=9, updated_at=now))
    db.add(ApiPace(broker="fyers", next_at=now, day=now.astimezone(IST).date(), day_count=1234))
    db.add(LiveQuote(symbol="A", wanted_at=now, since=now, price=1, heard_at=now))
    db.add(LiveQuote(symbol="B", wanted_at=now, since=now))
    db.commit()
    found = client.get("/api/market-data/status").json()
    assert found["calls"] == {"today": 1234, "limit": PLANS["standard"].calls_per_day}
    assert found["feed"]["for_trades"] == 1
