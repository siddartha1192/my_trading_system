"""Streams live prices from Fyers and saves a candle for every minute."""

import asyncio
import contextlib
import logging
import signal
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import websockets
from sqlalchemy import Engine, delete, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from trading.core.config import IST
from trading.core.service import heartbeat
from trading.fyers import connection, protocol
from trading.fyers.connection import Login
from trading.fyers.protocol import Decoder, FeedRefused, ProtocolError, Quote
from trading.instruments.models import Broker
from trading.market_data.calendar import is_open, missed_days
from trading.market_data.candles import (
    CandleBuilder,
    LiveCandle,
    live_rows,
    save_staged,
    stage,
)
from trading.market_data.jobs import queue_repair
from trading.market_data.live_quotes import WANTED
from trading.market_data.models import FeedStatus, LiveQuote
from trading.market_data.universe import Subscription, Universe, choose

log = logging.getLogger(__name__)

URL = "wss://socket.fyers.in/hsm/v1-5/prod"
_INDEX_NAMES_URL = "https://public.fyers.in/sym_details/index_hsm_mapping.json"
# Used only if that file cannot be read.
_MAIN_INDEX_NAMES = {
    "NSE:NIFTY50-INDEX": "Nifty 50",
    "NSE:NIFTYBANK-INDEX": "Nifty Bank",
    "NSE:FINNIFTY-INDEX": "Nifty Fin Service",
    "NSE:MIDCPNIFTY-INDEX": "NIFTY MID SELECT",
    "NSE:NIFTYNXT50-INDEX": "Nifty Next 50",
    "NSE:INDIAVIX-INDEX": "India VIX",
    "BSE:SENSEX-INDEX": "SENSEX",
    "BSE:BANKEX-INDEX": "BANKEX",
}
_LOGIN_TIMEOUT = 15
_SILENCE_LIMIT = 30
_RETRY_DELAYS = (1, 2, 5, 10, 30)
_PUBLISH_EVERY = 0.5  # seconds
_CHECK_EVERY = 10.0  # seconds, for what to stream


class _LoginChanged(Exception):
    pass


def fetch_index_names() -> dict[str, str]:
    try:
        names = httpx.get(_INDEX_NAMES_URL, timeout=15).raise_for_status().json()
        return {**_MAIN_INDEX_NAMES, **{str(k): str(v) for k, v in names.items()}}
    except (httpx.HTTPError, ValueError, AttributeError):
        log.warning("could not read Fyers' index names; using the main ones", exc_info=True)
        return _MAIN_INDEX_NAMES


class Feed:
    def __init__(
        self,
        engine: Engine,
        url: str = URL,
        index_names: Callable[[], dict[str, str]] = fetch_index_names,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self._url = url
        self._index_names = index_names
        self._clock = clock
        self._builder = CandleBuilder()
        self._unsaved: list[LiveCandle] = []
        self._topics: dict[str, Subscription] = {}
        self._left_out = 0
        self._last_data_at: datetime | None = None
        self._state = ("connecting", "")
        # The latest price of everything on this connection, and when it was last mentioned.
        self._latest: dict[str, tuple[Quote, datetime]] = {}
        self._unpublished: set[str] = set()  # topics
        self._heard_at: datetime | None = None  # anything at all, on this connection
        # Writes run in threads, and one can finish late. It must then not bring back a price
        # that was withdrawn, for example because its connection ended.
        self._edition = 0
        self._publishing = threading.Lock()

    async def run(self, stop: asyncio.Event) -> None:
        self._last_data_at = await asyncio.to_thread(self._read_last_data_at)
        saver = asyncio.create_task(self._save_regularly(stop))
        failures = 0
        while not stop.is_set():
            try:
                login = await self._login()
            except SQLAlchemyError:
                log.exception("could not read the Fyers login")
                await _pause(stop, 3)
                continue
            if login is None:
                self._state = ("needs_login", "Connect Fyers to start live prices")
                await _pause(stop, 3)
                continue
            before = self._last_data_at
            try:
                await self._stream(login, stop)
            except _LoginChanged:
                log.info("Fyers login changed; reconnecting")
                failures = 0
                continue
            except FeedRefused as exc:
                log.error("feed refused: %s", exc)
                self._state = ("problem", str(exc))
            except (
                OSError,
                ProtocolError,
                SQLAlchemyError,
                websockets.WebSocketException,
            ) as exc:
                log.warning("feed disconnected: %s: %s", type(exc).__name__, exc)
                self._state = ("connecting", f"Reconnecting after: {exc or type(exc).__name__}")
            if stop.is_set():
                break
            # Data arrived on that connection, so it was working and this is a new problem.
            failures = 0 if self._last_data_at != before else failures + 1
            await _pause(stop, _RETRY_DELAYS[min(failures, len(_RETRY_DELAYS) - 1)])
        await saver
        # The minute in progress is dropped: it would be wrong, and repair will fetch it.
        self._unsaved += self._builder.take_closed(self._clock())
        await asyncio.to_thread(self._save)

    async def _login(self) -> Login | None:
        def read() -> Login | None:
            with Session(self._engine) as session:
                return connection.current_login(session, self._clock())

        return await asyncio.to_thread(read)

    async def _stream(self, login: Login, stop: asyncio.Event) -> None:
        self._state = ("connecting", "")
        names = await asyncio.to_thread(self._index_names)
        decoder = Decoder()
        async with websockets.connect(self._url, max_size=None, open_timeout=15) as socket:
            await socket.send(protocol.login_message(login.authorization))
            await socket.send(protocol.full_mode_message())
            async with asyncio.timeout(_LOGIN_TIMEOUT):
                while not decoder.logged_in:
                    decoder.decode(_binary(await socket.recv()))
            self._builder.reset()
            self._topics, self._latest, self._heard_at = {}, {}, None
            self._unpublished.clear()
            await asyncio.to_thread(self._forget_quotes)
            await self._update_subscriptions(socket, login, names)
            await asyncio.to_thread(self._queue_missed)
            self._state = ("live", "")
            log.info("live: %d instruments", len(self._topics))
            tasks = [
                asyncio.create_task(self._receive(socket, decoder)),
                asyncio.create_task(self._maintain(socket, login, names)),
                asyncio.create_task(self._publish_regularly()),
                asyncio.create_task(stop.wait()),
            ]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            for task in done:
                task.result()  # raises whatever ended the connection

    async def _receive(self, socket: websockets.ClientConnection, decoder: Decoder) -> None:
        connected = self._clock()
        while True:
            try:
                async with asyncio.timeout(_SILENCE_LIMIT):
                    message = _binary(await socket.recv())
            except TimeoutError:
                # Silence is normal overnight, but not while the market is open.
                if is_open(connected) and is_open(self._clock()) and self._topics:
                    raise TimeoutError(
                        "no prices for 30 seconds while the market is open"
                    ) from None
                connected = self._clock()
                continue
            quotes, acknowledgement = decoder.decode(message)
            if acknowledgement is not None:
                await socket.send(acknowledgement)
            for quote in quotes:
                self._latest[quote.topic] = (quote, self._clock())
                item = self._topics.get(quote.topic)
                if item is None:
                    continue
                if item.candles:
                    self._builder.add(item.watched, quote)
                if item.wanted:
                    self._unpublished.add(quote.topic)
            if quotes:
                self._last_data_at = self._heard_at = self._clock()

    async def _maintain(
        self, socket: websockets.ClientConnection, login: Login, names: dict[str, str]
    ) -> None:
        while True:
            await asyncio.sleep(_CHECK_EVERY)
            await socket.send(protocol.PING)
            try:
                if await self._login() != login:
                    raise _LoginChanged
                await self._update_subscriptions(socket, login, names)
            except SQLAlchemyError:
                # Prices do not need the database, and candles wait in memory until it is back.
                log.exception("could not check for changes")

    async def _update_subscriptions(
        self, socket: websockets.ClientConnection, login: Login, names: dict[str, str]
    ) -> None:
        """Bring the feed in line with open trades, the watchlist and today's contracts."""

        def read() -> Universe:
            with Session(self._engine) as session:
                old = (
                    select(LiveQuote.symbol)
                    .where(LiveQuote.wanted_at < self._clock() - WANTED)
                    .with_for_update(skip_locked=True)
                )
                session.execute(delete(LiveQuote).where(LiveQuote.symbol.in_(old)))
                session.commit()
                return choose(session, login.plan, self._clock())

        universe = await asyncio.to_thread(read)
        wanted = {}
        for item in universe.subscriptions:
            topic = protocol.topic_for(item.symbol, item.token, names)
            if topic is None:
                log.warning("%s is not on the live feed", item.symbol)
            else:
                wanted[topic] = item
        added = [topic for topic in wanted if topic not in self._topics]
        removed = [topic for topic in self._topics if topic not in wanted]
        for topic in added:
            self._latest.pop(topic, None)
        # Unsubscribe first, so the total never passes the plan's limit.
        for topics, message in (
            (removed, protocol.unsubscribe_message),
            (added, protocol.subscribe_message),
        ):
            for start in range(0, len(topics), protocol.MAX_SYMBOLS_PER_MESSAGE):
                part = topics[start : start + protocol.MAX_SYMBOLS_PER_MESSAGE]
                await socket.send(message(part, login.authorization))
        before, self._topics = self._topics, wanted
        self._left_out = universe.left_out
        for topic, item in before.items():
            if item.candles and not (topic in wanted and wanted[topic].candles):
                self._builder.forget(item.watched.instrument_id)
        for topic in removed:
            self._latest.pop(topic, None)
        released = [
            topic
            for topic, item in before.items()
            if item.wanted and not (topic in wanted and wanted[topic].wanted)
        ]
        self._unpublished.difference_update(released)
        if released:
            symbols = [before[topic].symbol for topic in released]
            await asyncio.to_thread(self._forget_quotes, symbols)
        # What was on the feed for another reason already has a price.
        self._unpublished |= {
            topic
            for topic in wanted
            if self._wants(topic) and not (topic in before and before[topic].wanted)
        }

    def _wants(self, topic: str) -> bool:
        """Is there a price of it, and somebody waiting for it?"""
        item = self._topics.get(topic)
        return item is not None and item.wanted and topic in self._latest

    async def _publish_regularly(self) -> None:
        """Hand the prices that are wanted to those who watch open trades."""
        while True:
            await asyncio.sleep(_PUBLISH_EVERY)
            if not any(item.wanted for item in self._topics.values()):
                continue
            # Both are read together, so the time is true for all prices written before it.
            topics, heard_at = sorted(self._unpublished), self._heard_at
            rows = [self._row(topic) for topic in topics]
            self._unpublished.clear()
            is_done = False
            try:
                is_done = await asyncio.to_thread(self._publish, self._edition, rows, heard_at)
            except SQLAlchemyError:
                # Readers see that the prices are old, and ask Fyers themselves.
                log.exception("could not publish prices")
            if not is_done:
                self._unpublished |= {topic for topic in topics if self._wants(topic)}

    def _row(self, topic: str) -> dict[str, object]:
        quote, heard_at = self._latest[topic]
        traded = datetime.fromtimestamp(quote.traded_at, IST).date()
        is_today = traded == self._clock().astimezone(IST).date()
        return {
            "symbol": self._topics[topic].symbol,
            "price": quote.price,
            "bid": quote.bid,
            "ask": quote.ask,
            # The feed repeats the total of the day before until the first trade of today.
            "volume": quote.volume if quote.volume is None or is_today else 0,
            "heard_at": heard_at,
        }

    def _publish(
        self, edition: int, rows: list[dict[str, object]], heard_at: datetime | None
    ) -> bool:
        with self._publishing, Session(self._engine) as session:
            if edition != self._edition:
                return False
            # Losing the last half second in a crash does no harm, and this saves disk writes.
            session.execute(text("SET LOCAL synchronous_commit = off"))
            for row in sorted(rows, key=lambda row: str(row["symbol"])):
                session.execute(
                    update(LiveQuote).where(LiveQuote.symbol == row["symbol"]).values(**row)
                )
            session.execute(
                update(FeedStatus)
                .where(FeedStatus.broker == Broker.FYERS)
                .values(quotes_at=heard_at)
            )
            session.commit()
        return True

    def _forget_quotes(self, symbols: list[str] | None = None) -> None:
        """These prices are no longer kept up to date. By default, those of the last connection."""
        with self._publishing, Session(self._engine) as session:
            forget = update(LiveQuote).where(LiveQuote.heard_at.is_not(None))
            self._edition += 1
            if symbols is None:
                session.execute(
                    update(FeedStatus)
                    .where(FeedStatus.broker == Broker.FYERS)
                    .values(quotes_at=None)
                )
            else:
                forget = forget.where(LiveQuote.symbol.in_(symbols))
            session.execute(forget.values(heard_at=None, confirmed_at=None))
            session.commit()

    def _read_last_data_at(self) -> datetime | None:
        with Session(self._engine) as session:
            status = session.get(FeedStatus, Broker.FYERS)
            return status.last_data_at if status else None

    def _queue_missed(self) -> None:
        """Ask for the broker's record of whatever traded while we were not connected."""
        now = self._clock()
        days = missed_days(self._last_data_at, now)
        if days is None:
            return
        with Session(self._engine) as session:
            queue_repair(
                session,
                [item.watched.instrument_id for item in self._topics.values() if item.candles],
                *days,
                # Wait for the current minute to finish, because we only saw part of it.
                run_after=now + timedelta(seconds=90),
            )
            session.commit()
        log.info("queued repair of missed prices from %s to %s", *days)

    async def _save_regularly(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                self._unsaved += self._builder.take_closed(self._clock())
                await asyncio.to_thread(self._save)
                heartbeat("feed")
            except Exception:
                # Unsaved candles stay in memory and are tried again.
                log.exception("could not save candles; %d waiting", len(self._unsaved))
            await _pause(stop, 1)

    def _save(self) -> None:
        now = self._clock()
        count = len(self._unsaved)
        state, detail = self._state
        values = {
            "state": state,
            "detail": detail or None,
            "last_data_at": self._last_data_at,
            "subscribed": len(self._topics) if state == "live" else 0,
            "left_out": self._left_out,
            "updated_at": now,
        }
        with Session(self._engine) as session:
            if count:
                stage(session, live_rows(self._unsaved[:count]))
                save_staged(session, "live")
            session.execute(
                insert(FeedStatus)
                .values(broker=Broker.FYERS, **values)
                .on_conflict_do_update(index_elements=["broker"], set_=values)
            )
            session.commit()
        del self._unsaved[:count]


def _binary(message: str | bytes) -> bytes:
    if isinstance(message, str):
        raise ProtocolError("unexpected text message")
    return message


async def _pause(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(seconds):
            await stop.wait()


def main(engine: Engine) -> None:
    async def run() -> None:
        stop = asyncio.Event()
        for signal_number in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(signal_number, stop.set)
        await Feed(engine).run(stop)

    asyncio.run(run())
