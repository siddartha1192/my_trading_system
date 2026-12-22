"""The processes that run the order engine."""

import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

import httpx
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from trading.alerts import commands
from trading.core.crypto import decrypt
from trading.core.service import run_until_stopped
from trading.instruments.models import Market
from trading.orders.broker import Broker
from trading.orders.delta import DeltaBroker
from trading.orders.engine import Runner
from trading.orders.fyers import FyersLive
from trading.orders.kotak import KotakLive
from trading.orders.models import Account, AccountKind
from trading.orders.monitor import Monitor
from trading.orders.paper import PaperBroker
from trading.orders.venues import DELTA_LIVE, DELTA_TESTNET, DeltaVenue, FyersVenue
from trading.orders.zerodha import ZerodhaLive

log = logging.getLogger(__name__)

_STUCK_AFTER = 120
_WITH_LOGIN: dict[str, Callable[[Engine, httpx.Client], Broker]] = {
    AccountKind.FYERS_LIVE: FyersLive,
    AccountKind.ZERODHA_LIVE: ZerodhaLive,
    AccountKind.KOTAK_LIVE: KotakLive,
}


def utc_now() -> datetime:
    return datetime.now(UTC)


class Brokers:
    """Makes the connection for an account. Accounts share prices, which saves calls."""

    def __init__(self, engine: Engine, client: httpx.Client) -> None:
        self._engine = engine
        self._client = client
        self._delta = DeltaVenue(client)
        self._fyers = FyersVenue(engine, client)

    def make(self, account: Account) -> Broker:
        if (live := _WITH_LOGIN.get(account.kind)) is not None:
            return live(self._engine, self._client)
        if account.kind in (AccountKind.DELTA_TESTNET, AccountKind.DELTA_LIVE):
            assert account.api_key_encrypted is not None
            assert account.api_secret_encrypted is not None
            return DeltaBroker(
                account.id,
                decrypt(account.api_key_encrypted, context=f"{account.kind}:key"),
                decrypt(account.api_secret_encrypted, context=f"{account.kind}:secret"),
                self._client,
                DELTA_LIVE if account.is_live else DELTA_TESTNET,
            )
        venue = self._delta if account.market == Market.CRYPTO else self._fyers
        return PaperBroker(self._engine, account.id, venue)


class Workers:
    """One thread for each account, so a slow broker only delays its own orders."""

    def __init__(self, engine: Engine, kind: str, make_broker: Callable[[Account], Broker]) -> None:
        self._engine = engine
        self._kind = kind
        self._make_broker = make_broker
        self._threads: dict[int, tuple[threading.Thread, threading.Event]] = {}
        self._last_step: dict[int, float] = {}

    def check(self) -> None:
        """Start and stop threads as accounts change. Raises if one has stopped working."""
        with Session(self._engine) as session:
            wanted = set(
                session.scalars(
                    select(Account.id).where(Account.kind == self._kind, Account.is_active)
                )
            )
        for account_id in self._threads.keys() - wanted:
            thread, stop = self._threads.pop(account_id)
            stop.set()
            thread.join(30)
        for account_id in wanted:
            thread_and_stop = self._threads.get(account_id)
            if thread_and_stop is None or not thread_and_stop[0].is_alive():
                self._start(account_id)
        now = time.monotonic()
        stuck = [i for i in wanted if now - self._last_step[i] > _STUCK_AFTER]
        if stuck:
            raise RuntimeError(f"accounts {stuck} have not finished a step for 2 minutes")

    def _start(self, account_id: int) -> None:
        stop = threading.Event()
        runner = Runner(self._engine, account_id, self._make_broker, utc_now)
        self._last_step[account_id] = time.monotonic()

        def stepped() -> None:
            self._last_step[account_id] = time.monotonic()

        thread = threading.Thread(target=runner.run, args=(stop, stepped), name=f"a{account_id}")
        thread.start()
        self._threads[account_id] = (thread, stop)

    def stop(self) -> None:
        for _, stop in self._threads.values():
            stop.set()
        for thread, _ in self._threads.values():
            thread.join(30)


def run_worker(engine: Engine, kind: str) -> None:
    with httpx.Client() as client:
        workers = Workers(engine, kind, Brokers(engine, client).make)
        try:
            run_until_stopped("worker", lambda _: workers.check(), every_seconds=2)
        finally:
            workers.stop()


def run_monitor(engine: Engine) -> None:
    done = threading.Event()

    def listen() -> None:
        """Telegram has its own thread, so that waiting for it cannot delay a stop loss."""
        with httpx.Client() as client:
            while not done.wait(3):
                try:
                    commands.check(engine, client, utc_now())
                except Exception:
                    log.exception("could not check Telegram for commands")

    listener = threading.Thread(target=listen, name="telegram", daemon=True)
    listener.start()
    with httpx.Client() as client:
        monitor = Monitor(engine, Brokers(engine, client).make, utc_now)
        run_until_stopped("monitor", lambda _: monitor.step(), every_seconds=5)
    done.set()
