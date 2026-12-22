"""Runs timed jobs. For now that is the daily instrument refresh."""

import logging
import signal
import threading
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading.core.config import IST, get_settings
from trading.core.db import get_engine
from trading.instruments.models import InstrumentSync, Market
from trading.instruments.sync import SyncAlreadyRunning, sync_market

log = logging.getLogger(__name__)

RETRY_AFTER = timedelta(minutes=10)
HEARTBEAT = Path("/tmp/scheduler-heartbeat")  # noqa: S108 - read by the container health check


def is_due(
    now: datetime, sync_time: time, last_ok: datetime | None, last_attempt: datetime | None
) -> bool:
    """Due once a day after `sync_time` IST, and every 10 minutes until it succeeds."""
    local = now.astimezone(IST)
    latest_slot = datetime.combine(local.date(), sync_time, IST)
    if local < latest_slot:
        latest_slot -= timedelta(days=1)
    if last_ok is not None and last_ok >= latest_slot:
        return False
    return last_attempt is None or now - last_attempt >= RETRY_AFTER


def _started_at(session: Session, market: Market, *, only_ok: bool) -> datetime | None:
    query = select(InstrumentSync.started_at).where(InstrumentSync.market == market)
    if only_ok:
        query = query.where(InstrumentSync.status == "ok")
    return session.scalar(query.order_by(InstrumentSync.started_at.desc()).limit(1))


def run_due_jobs() -> None:
    engine = get_engine()
    for market in Market:
        with Session(engine) as session:
            last_ok = _started_at(session, market, only_ok=True)
            last_attempt = _started_at(session, market, only_ok=False)
        sync_time = get_settings().instrument_sync_time
        if is_due(datetime.now(UTC), sync_time, last_ok, last_attempt):
            try:
                sync_market(engine, market)
            except SyncAlreadyRunning:
                log.info("instrument sync is already running elsewhere")


def main() -> None:
    stop = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: stop.set())
    while not stop.is_set():
        try:
            run_due_jobs()
            HEARTBEAT.touch()
        except Exception:
            # For example, the database restarting. The heartbeat goes stale if it persists.
            log.exception("scheduled jobs failed")
        stop.wait(30)
