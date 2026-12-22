import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
import websockets
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from tests import fyers_wire as wire
from tests.conftest import fixture_for
from tests.test_fyers import make_token
from trading.core.config import IST
from trading.core.crypto import encrypt
from trading.fyers import connection
from trading.fyers.connection import PLANS, Login, Plan
from trading.fyers.rest import FyersRest
from trading.instruments.models import BrokerSymbol, Instrument, Market
from trading.instruments.sync import sync_market
from trading.market_data import chains, jobs
from trading.market_data.candles import history_rows, save_staged, stage
from trading.market_data.collector import Collector
from trading.market_data.feed import Feed
from trading.market_data.models import (
    Candle,
    CandleCheck,
    FeedStatus,
    HistoryJob,
    OptionSnapshot,
    WatchedInstrument,
)
from trading.market_data.universe import choose

DAY = date(2026, 12, 22)
TEN = datetime.combine(DAY, time(10), IST)
LOGIN = Login("ABC-100", "token", Plan(100, 0.0, 100_000, 100_000, 30))


@pytest.fixture
def synced(engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setitem(PLANS, "standard", LOGIN.plan)
    sync_market(engine, Market.INDIA, fixture_for)
    return db


def log_in(db: Session, token: str | None = None) -> None:
    connection.save_app(db, "ABC-100", "secret", "standard")
    db.flush()
    saved = connection.get(db)
    assert saved is not None
    saved.token_expires_at = datetime(2030, 1, 1, tzinfo=UTC)
    token = token or make_token(saved.token_expires_at)
    saved.access_token_encrypted = encrypt(token, context="fyers:token")
    db.commit()


def nifty(db: Session) -> Instrument:
    return db.scalars(select(Instrument).where(Instrument.key == "NSE:NIFTY:INDEX")).one()


def a_share(db: Session) -> tuple[int, str, str]:
    """Return a share's id, Fyers symbol and feed topic."""
    row = db.execute(
        select(Instrument.id, BrokerSymbol.symbol, BrokerSymbol.token)
        .join(BrokerSymbol)
        .where(
            Instrument.kind == "EQ", Instrument.exchange == "NSE", BrokerSymbol.broker == "fyers"
        )
        .order_by(Instrument.id)
        .limit(1)
    ).one()
    return row.id, row.symbol, f"sf|nse_cm|{row.token[10:]}"


# --- choosing what to stream


def test_indices_come_first_then_the_watchlist(synced: Session) -> None:
    share, symbol, _ = a_share(synced)
    synced.add(WatchedInstrument(instrument_id=share))
    synced.commit()
    universe = choose(synced, LOGIN.plan, TEN)
    symbols = [item.symbol for item in universe.subscriptions]
    assert symbols[-1] == symbol
    assert "NSE:NIFTY50-INDEX" in symbols[:-1]
    smaller = choose(synced, Plan(len(symbols) - 1, 0, 0, 0, 30), TEN)
    assert (len(smaller.subscriptions), smaller.left_out) == (len(symbols) - 1, 1)


def test_every_share_only_on_a_plan_with_room(synced: Session) -> None:
    share, symbol, _ = a_share(synced)
    assert symbol not in [s.symbol for s in choose(synced, LOGIN.plan, TEN).subscriptions]
    assert symbol in [s.symbol for s in choose(synced, Plan(5000, 0, 0, 0, 30), TEN).subscriptions]


# --- storing candles


def save(db: Session, source: str, instrument: int, *rows: list[Any]) -> None:
    stage(db, history_rows(instrument, rows))
    save_staged(db, source)
    db.commit()


def test_live_candles_never_replace_the_brokers_record(synced: Session) -> None:
    share = a_share(synced)[0]
    minute = int(TEN.timestamp())
    save(synced, "live", share, [minute, 1, 2, 1, 2, 10])
    save(synced, "history", share, [minute, 1, 3, 0.05, 2, 12, 7])
    save(synced, "live", share, [minute, 9, 9, 9, 9, 9])
    row = synced.scalars(select(Candle)).one()
    assert (row.high, row.low, row.volume, row.oi, row.source) == (
        3,
        Decimal("0.05"),
        12,
        7,
        "history",
    )


def test_three_minute_candles_start_with_the_market(engine: Engine, synced: Session) -> None:
    share = a_share(synced)[0]
    start = int(datetime.combine(DAY, time(9, 15), IST).timestamp())
    rows = [[start + 60 * i, 10 + i, 20 + i, 5 - i, 11 + i, 100] for i in range(4)]
    save(synced, "live", share, *rows)
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        c.execute(text("CALL refresh_continuous_aggregate('candles_3m', NULL, NULL)"))
        found = c.execute(
            text("SELECT ts, open, high, low, close, volume FROM candles_3m ORDER BY ts")
        ).all()
    assert [row.ts.astimezone(IST).time() for row in found] == [time(9, 15), time(9, 18)]
    assert tuple(found[0][1:]) == (10, 22, 3, 13, 300)


# --- past candles


def rest_with(engine: Engine, reply: Callable[[httpx.Request], Any]) -> FyersRest:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=reply(request))

    return FyersRest(engine, httpx.Client(transport=httpx.MockTransport(handle)))


def test_import_is_split_newest_first(engine: Engine, synced: Session) -> None:
    share = a_share(synced)[0]
    assert jobs.queue_import(synced, share, date(2026, 1, 1), DAY) == 4
    synced.commit()
    asked = []

    def reply(request: httpx.Request) -> Any:
        params = request.url.params
        asked.append(
            (date.fromisoformat(params["range_from"]), date.fromisoformat(params["range_to"]))
        )
        return {"s": "no_data", "candles": []}

    rest = rest_with(engine, reply)
    while jobs.run_next(synced, rest, LOGIN):
        pass
    assert asked[0][1] == DAY
    assert asked[-1][0] == date(2026, 1, 1)
    assert all((last - first).days < 100 for first, last in asked)
    for newer, older in zip(asked, asked[1:], strict=False):
        assert older[1] == newer[0] - timedelta(days=1)


def test_repeated_repairs_become_one(synced: Session) -> None:
    share = a_share(synced)[0]
    jobs.queue_repair(synced, [share], DAY, DAY, TEN)
    jobs.queue_repair(synced, [share], date(2026, 12, 21), date(2026, 12, 21), TEN)
    job = synced.scalars(select(HistoryJob)).one()
    assert (job.from_day, job.to_day) == (date(2026, 12, 21), DAY)


def test_failed_download_is_retried_then_reported(engine: Engine, synced: Session) -> None:
    jobs.queue_import(synced, a_share(synced)[0], DAY, DAY)
    synced.commit()
    rest = rest_with(engine, lambda _: {"s": "error", "code": -300, "message": "bad symbol"})
    for _ in range(5):
        assert jobs.run_next(synced, rest, LOGIN)
        assert not jobs.run_next(synced, rest, LOGIN)  # waits before trying again
        synced.execute(text("UPDATE history_jobs SET run_after = now()"))
        synced.commit()
    job = synced.scalars(select(HistoryJob)).one()
    synced.refresh(job)
    assert (job.status, job.attempts) == ("failed", 5)
    assert "bad symbol" in (job.error or "")


def test_daily_check_counts_differences_and_corrects_them(engine: Engine, synced: Session) -> None:
    share = a_share(synced)[0]
    minute = int(TEN.timestamp())
    save(
        synced,
        "live",
        share,
        [minute, 1, 1, 1, 1, 10],
        [minute + 60, 1, 1, 1, 1, 10],
        [minute + 120, 1, 1, 1, 1, 10],
    )
    assert jobs.queue_daily_check(synced, [share], DAY)
    assert not jobs.queue_daily_check(synced, [share], DAY)
    synced.commit()
    candles = [
        [minute, 1, 1, 1, 1, 10],
        [minute + 60, 1, 2, 1, 1, 10],
        [minute + 120, 1, 1, 1, 1, 11],
        [minute + 180, 1, 1, 1, 1, 10],
    ]
    rest = rest_with(engine, lambda _: {"s": "ok", "candles": candles})
    assert jobs.run_next(synced, rest, LOGIN)
    check = synced.scalars(select(CandleCheck)).one()
    synced.refresh(check)
    assert (check.compared, check.price_differs, check.volume_differs, check.missing) == (
        3,
        1,
        1,
        1,
    )
    assert synced.scalars(select(Candle.source)).all() == ["history"] * 4


# --- option chains


def test_snapshot_times() -> None:
    def slot(clock: str, day: date = DAY) -> str | None:
        found = chains.current_slot(datetime.combine(day, time.fromisoformat(clock), IST))
        return found.astimezone(IST).strftime("%H:%M") if found else None

    assert slot("09:17:59") is None
    assert slot("09:18:00") == slot("09:20:59") == "09:18"
    assert slot("15:45:10") == "15:45"
    assert slot("15:48:00") is None
    assert slot("10:00:00", date(2026, 12, 25)) is None


def test_records_each_chain_once(engine: Engine, synced: Session) -> None:
    log_in(synced)
    option = synced.scalar(
        select(BrokerSymbol.symbol)
        .join(Instrument)
        .where(BrokerSymbol.broker == "fyers", Instrument.key == "NFO:NIFTY:2026-12-29:24000:CE")
    )
    chain = [
        {"symbol": "NSE:NIFTY50-INDEX", "option_type": "", "strike_price": -1, "ltp": 24010.55},
        {
            "symbol": option,
            "option_type": "CE",
            "strike_price": 24000,
            "ltp": 101.05,
            "bid": 101,
            "ask": 101.1,
            "oi": 5000,
            "volume": 900,
            "greeks": {"delta": 0.51, "gamma": 0.001, "theta": -9.1, "vega": 12, "iv": 13.2},
        },
        {"symbol": "NSE:UNKNOWN", "option_type": "PE", "strike_price": 1, "ltp": 1},
    ]
    expiries = [{"date": "29-12-2026", "expiry": "1798538400"}, {"date": "x", "expiry": "2"}]
    asked: list[str] = []

    def reply(request: httpx.Request) -> Any:
        if request.url.path.endswith("/history"):
            return {"s": "no_data", "candles": []}
        if request.url.path.endswith("/quotes"):
            return {"s": "ok", "d": []}
        if request.url.params["symbol"] != "NSE:NIFTY50-INDEX":
            return {"s": "error", "code": -300, "message": "not today"}
        asked.append(request.url.params["timestamp"])
        rows = chain if asked[-1] == "" else chain[:1]
        return {"s": "ok", "data": {"optionsChain": rows, "expiryData": expiries}}

    now = TEN + timedelta(seconds=30)
    collector = Collector(engine, rest_with(engine, reply))
    collector.step(now)
    collector.step(now + timedelta(seconds=60))
    Collector(engine, rest_with(engine, reply)).step(now)  # after a restart
    assert asked == ["", "2"]
    row = synced.scalars(select(OptionSnapshot)).one()
    assert (row.ts, row.ltp, row.spot) == (TEN, Decimal("101.05"), Decimal("24010.55"))
    assert (row.oi, row.iv, row.delta) == (5000, 13.2, 0.51)


def test_collector_drops_a_login_fyers_refuses(engine: Engine, synced: Session) -> None:
    log_in(synced)
    rest = rest_with(engine, lambda _: {"s": "error", "code": -15, "message": "expired"})
    assert not Collector(engine, rest).step(TEN)
    assert connection.current_login(synced, datetime.now(UTC)) is None


# --- the live feed, against a server that speaks the Fyers format


class FakeFyers:
    """Accepts logins, records requests, and sends whatever a test puts in `outbox`."""

    def __init__(self) -> None:
        self.logins = 0
        self.subscribed: list[bytes] = []
        self.refuse = False
        self.sockets: list[websockets.ServerConnection] = []

    async def handle(self, socket: websockets.ServerConnection) -> None:
        self.sockets.append(socket)
        async for message in socket:
            assert isinstance(message, bytes)
            if message[2] == 1:
                self.logins += 1
                await socket.send(wire.login_refused() if self.refuse else wire.login_ok())
            elif message[2] == 4:
                self.subscribed.append(message)
                await socket.send(wire.accepted(4))

    async def send(self, *messages: bytes) -> None:
        for message in messages:
            await self.sockets[-1].send(message)


async def until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.02)


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@asynccontextmanager
async def running_feed(engine: Engine, clock: Clock) -> AsyncIterator[tuple[FakeFyers, Feed]]:
    server = FakeFyers()
    async with websockets.serve(server.handle, "127.0.0.1", 0) as listener:
        port = next(iter(listener.sockets)).getsockname()[1]
        names = {"NSE:NIFTY50-INDEX": "Nifty 50"}
        feed = Feed(engine, f"ws://127.0.0.1:{port}", lambda: names, clock)
        stop = asyncio.Event()
        task = asyncio.create_task(feed.run(stop))
        try:
            yield server, feed
        finally:
            stop.set()
            async with asyncio.timeout(10):
                await task


def test_feed_saves_candles_and_repairs_after_a_break(engine: Engine, synced: Session) -> None:
    log_in(synced)
    share, _, topic = a_share(synced)
    synced.add(WatchedInstrument(instrument_id=share))
    synced.commit()
    base = int(TEN.timestamp())
    clock = Clock(TEN)

    def count(table: str) -> int:
        with engine.connect() as c:
            return int(c.scalar(text(f"SELECT count(*) FROM {table}")) or 0)

    async def scenario() -> None:
        async with running_feed(engine, clock) as (server, feed):
            await until(lambda: len(server.subscribed) == 1)
            assert topic.encode() in server.subscribed[0]
            assert b"if|nse_cm|Nifty 50" in server.subscribed[0]
            await server.send(
                wire.data(1, wire.snapshot(3, topic, wire.stock(10000, 500, base - 5))),
                wire.data(2, wire.update(3, [10100, 510, base + 1])),
                wire.data(3, wire.update(3, [10050, 525, base + 30])),
            )
            await until(lambda: bool(feed._builder._open))
            clock.now = TEN + timedelta(seconds=63)
            await until(lambda: count("candles_1m") == 1)

            before = count("history_jobs")
            await server.sockets[-1].close()
            await until(lambda: server.logins == 2)
            assert before >= 1
            await until(lambda: feed._state[0] == "live")

    asyncio.run(scenario())
    row = synced.scalars(select(Candle)).one()
    assert (row.instrument_id, row.ts, row.open, row.close) == (share, TEN, 101, Decimal("100.5"))
    assert (row.volume, row.source) == (25, "live")
    repair = synced.scalars(select(HistoryJob).where(HistoryJob.instrument_id == share)).one()
    assert (repair.kind, repair.from_day, repair.to_day) == ("repair", DAY, DAY)
    assert repair.run_after == TEN + timedelta(seconds=63 + 90)


def test_feed_reports_a_refusal_and_keeps_trying(engine: Engine, synced: Session) -> None:
    log_in(synced)

    def state() -> str:
        with Session(engine) as session:
            status = session.get(FeedStatus, "fyers")
            return status.state if status else ""

    async def scenario() -> None:
        async with running_feed(engine, Clock(TEN)) as (server, _):
            server.refuse = True
            await until(lambda: state() == "problem")
            server.refuse = False
            await until(lambda: state() == "live")

    asyncio.run(scenario())


def test_feed_waits_for_a_login(engine: Engine, synced: Session) -> None:
    async def scenario() -> None:
        async with running_feed(engine, Clock(TEN)) as (server, feed):
            await until(lambda: feed._state[0] == "needs_login")
            assert server.logins == 0
            log_in(synced)
            await until(lambda: server.logins == 1)

    asyncio.run(scenario())
