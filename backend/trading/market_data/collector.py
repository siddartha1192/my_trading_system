"""Everything fetched by request: option chains, quotes of the whole market, past candles."""

import logging
import threading
from datetime import UTC, date, datetime, time, timedelta

import httpx
from sqlalchemy import Engine, delete, func, select
from sqlalchemy.orm import Session

from trading.core.config import IST, get_settings
from trading.core.service import heartbeat, run_until_stopped
from trading.fyers import connection
from trading.fyers.connection import Login
from trading.fyers.rest import BulkLimitReached, FyersError, FyersRest, LimitReached, LoginExpired
from trading.instruments.models import Broker, BrokerSymbol, Instrument, LinkStatus
from trading.market_data import chains, jobs
from trading.market_data.calendar import is_trading_day
from trading.market_data.daily import DailyCollector
from trading.market_data.models import HistoryJob, OptionSnapshot
from trading.market_data.universe import choose

log = logging.getLogger(__name__)

_CHECK_AFTER = time(16, 5)
_KEEP_FINISHED_JOBS = timedelta(days=30)


class Collector:
    def __init__(self, engine: Engine, rest: FyersRest) -> None:
        self._engine = engine
        self._rest = rest
        self._last_slot: datetime | None = None
        self._checked: date | None = None
        self._daily = DailyCollector(engine, rest)
        self._bulk_paused: date | None = None

    def step(self, now: datetime) -> bool:
        """Do the most urgent piece of work. Returns False if there was nothing to do."""
        with Session(self._engine) as session:
            login = connection.current_login(session, now)
            if login is None:
                return False
            try:
                return self._work(session, login, now)
            except LoginExpired as exc:
                session.rollback()
                log.warning("Fyers no longer accepts this login: %s", exc)
                connection.forget_login(session, login)
                session.commit()
            except LimitReached as exc:
                session.rollback()
                log.warning("waiting: %s", exc)
            return False

    def _work(self, session: Session, login: Login, now: datetime) -> bool:
        slot = chains.current_slot(now)
        if slot is not None and slot != self._last_slot:
            self._last_slot = slot  # a slot that fails is not retried late
            self._record_chains(session, login, slot)
            return True
        if self._daily.sweep(session, login, now):
            return True
        self._queue_daily_check(session, login, now)
        today = now.astimezone(IST).date()
        bulk = self._bulk_paused != today
        try:
            if jobs.run_next(session, self._rest, login, imports=bulk):
                return True
            return bulk and self._daily.fill_history(session, login, today)
        except BulkLimitReached as exc:
            session.rollback()
            self._bulk_paused = today
            log.info("%s", exc)
            return True

    def _record_chains(self, session: Session, login: Login, slot: datetime) -> None:
        settings = get_settings()
        symbols = session.scalars(
            select(BrokerSymbol.symbol)
            .join(Instrument, Instrument.id == BrokerSymbol.instrument_id)
            .where(
                BrokerSymbol.broker == Broker.FYERS,
                BrokerSymbol.status == LinkStatus.OK,
                Instrument.key.in_(settings.option_chains),
            )
            .order_by(Instrument.id)
        ).all()
        already = session.scalar(
            select(func.count()).select_from(OptionSnapshot).where(OptionSnapshot.ts == slot)
        )
        if already:
            return  # recorded before a restart
        for symbol in symbols:
            try:
                chain = self._rest.option_chain(login, symbol)
                chains.save_chain(session, chain, slot, datetime.now(UTC))
                for expiry in chains.expiries(chain)[1 : settings.option_chain_expiries]:
                    chain = self._rest.option_chain(login, symbol, expiry)
                    chains.save_chain(session, chain, slot, datetime.now(UTC))
                session.commit()
            except (LoginExpired, LimitReached):
                raise
            except FyersError:
                session.rollback()
                log.exception("option chain for %s was not recorded", symbol)

    def _queue_daily_check(self, session: Session, login: Login, now: datetime) -> None:
        local = now.astimezone(IST)
        today = local.date()
        if self._checked == today or local.time() < _CHECK_AFTER or not is_trading_day(today):
            return
        universe = choose(session, login.plan, now)
        instruments = [
            item.watched.instrument_id for item in universe.subscriptions if item.candles
        ]
        if instruments and jobs.queue_daily_check(session, instruments, today):
            log.info("checking today's candles for %d instruments", len(instruments))
        session.execute(
            delete(HistoryJob).where(HistoryJob.finished_at < now - _KEEP_FINISHED_JOBS)
        )
        session.commit()
        self._checked = today


def main(engine: Engine) -> None:
    with httpx.Client() as client:
        collector = Collector(engine, FyersRest(engine, client, for_trades=False))

        def work(stop: threading.Event) -> None:
            while not stop.is_set() and collector.step(datetime.now(UTC)):
                heartbeat("collector")

        run_until_stopped("collector", work, every_seconds=2)
