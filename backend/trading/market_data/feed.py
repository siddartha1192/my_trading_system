"""Streams live prices from Fyers and saves a candle for every minute."""

import asyncio
import contextlib
import logging
import signal
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import websockets
from sqlalchemy import Engine
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from trading.core.service import heartbeat
from trading.fyers import connection, protocol
from trading.fyers.connection import Login
from trading.fyers.protocol import Decoder, FeedRefused, ProtocolError
from trading.instruments.models import Broker
from trading.market_data.calendar import is_open, missed_days
from trading.market_data.candles import (
    CandleBuilder,
    LiveCandle,
    Watched,
    live_rows,
    save_staged,
    stage,
)
from trading.market_data.jobs import queue_repair
from trading.market_data.models import FeedStatus
from trading.market_data.universe import Universe, choose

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
        self._topics: dict[str, Watched] = {}
        self._left_out = 0
        self._last_data_at: datetime | None = None
        self._state = ("connecting", "")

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
            self._topics = {}
            await self._update_subscriptions(socket, login, names)
            await asyncio.to_thread(self._queue_missed)
            self._state = ("live", "")
            log.info("live: %d instruments", len(self._topics))
            tasks = [
                asyncio.create_task(self._receive(socket, decoder)),
                asyncio.create_task(self._maintain(socket, login, names)),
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
                watched = self._topics.get(quote.topic)
                if watched is not None:
                    self._builder.add(watched, quote)
            if quotes:
                self._last_data_at = self._clock()

    async def _maintain(
        self, socket: websockets.ClientConnection, login: Login, names: dict[str, str]
    ) -> None:
        while True:
            await asyncio.sleep(10)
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
        """Bring the feed in line with the watchlist and today's contracts."""

        def read() -> Universe:
            with Session(self._engine) as session:
                return choose(session, login.plan, self._clock())

        universe = await asyncio.to_thread(read)
        wanted = {}
        for item in universe.subscriptions:
            topic = protocol.topic_for(item.symbol, item.token, names)
            if topic is None:
                log.warning("%s is not on the live feed", item.symbol)
            else:
                wanted[topic] = item.watched
        added = [topic for topic in wanted if topic not in self._topics]
        removed = [topic for topic in self._topics if topic not in wanted]
        # Unsubscribe first, so the total never passes the plan's limit.
        for topics, message in (
            (removed, protocol.unsubscribe_message),
            (added, protocol.subscribe_message),
        ):
            for start in range(0, len(topics), protocol.MAX_SYMBOLS_PER_MESSAGE):
                part = topics[start : start + protocol.MAX_SYMBOLS_PER_MESSAGE]
                await socket.send(message(part, login.authorization))
        for topic in removed:
            self._builder.forget(self._topics[topic].instrument_id)
        self._topics, self._left_out = wanted, universe.left_out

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
                [watched.instrument_id for watched in self._topics.values()],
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
