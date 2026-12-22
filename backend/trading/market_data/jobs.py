import logging
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select, text, true, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from trading.fyers.connection import Login
from trading.fyers.rest import FyersError, FyersRest, LimitReached, LoginExpired
from trading.instruments.models import Broker, BrokerSymbol, LinkStatus
from trading.market_data.candles import compare_staged, history_rows, save_staged, stage
from trading.market_data.models import CandleCheck, HistoryJob

log = logging.getLogger(__name__)

REPAIR, CHECK, IMPORT = ("repair", 0), ("check", 1), ("import", 2)
MAX_DAYS_PER_CALL = 100
_MAX_ATTEMPTS = 5


def queue_repair(
    session: Session, instruments: Iterable[int], first: date, last: date, run_after: datetime
) -> None:
    kind, priority = REPAIR
    first = max(first, last - timedelta(days=MAX_DAYS_PER_CALL - 1))
    rows = [
        {
            "instrument_id": instrument,
            "kind": kind,
            "priority": priority,
            "from_day": first,
            "to_day": last,
            "status": "waiting",
            "run_after": run_after,
        }
        for instrument in instruments
    ]
    if not rows:
        return
    statement = insert(HistoryJob)
    session.execute(
        statement.on_conflict_do_update(
            index_elements=["instrument_id"],
            index_where=text("status = 'waiting' AND kind = 'repair'"),
            set_={
                "from_day": func.least(HistoryJob.from_day, statement.excluded.from_day),
                "to_day": func.greatest(HistoryJob.to_day, statement.excluded.to_day),
                "run_after": statement.excluded.run_after,
            },
        ),
        rows,
    )


def queue_import(session: Session, instrument_id: int, first: date, last: date) -> int:
    """Queue past candles, newest first, in pieces Fyers will accept."""
    kind, priority = IMPORT
    pieces = 0
    while last >= first:
        start = max(first, last - timedelta(days=MAX_DAYS_PER_CALL - 1))
        session.add(
            HistoryJob(
                instrument_id=instrument_id,
                kind=kind,
                priority=priority,
                from_day=start,
                to_day=last,
            )
        )
        last = start - timedelta(days=1)
        pieces += 1
    return pieces


def queue_daily_check(session: Session, instruments: list[int], day: date) -> bool:
    """Queue the comparison for one day. Returns False if it was already queued."""
    created = session.execute(
        insert(CandleCheck)
        .values(day=day, instruments=len(instruments))
        .on_conflict_do_nothing()
        .returning(CandleCheck.day)
    ).first()
    if created is None:
        return False
    kind, priority = CHECK
    session.add_all(
        HistoryJob(instrument_id=instrument, kind=kind, priority=priority, from_day=day, to_day=day)
        for instrument in instruments
    )
    return True


def run_next(session: Session, rest: FyersRest, login: Login, *, imports: bool = True) -> bool:
    """Do one waiting download. Returns False if there was none.

    The job's row stays locked while it runs. If this process dies, the database releases
    it and the job is still waiting.
    """
    job = session.scalar(
        select(HistoryJob)
        .where(
            HistoryJob.status == "waiting",
            HistoryJob.run_after <= func.now(),
            true() if imports else HistoryJob.kind != IMPORT[0],
        )
        .order_by(HistoryJob.priority, HistoryJob.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if job is None:
        return False
    symbol = session.scalar(
        select(BrokerSymbol.symbol).where(
            BrokerSymbol.instrument_id == job.instrument_id,
            BrokerSymbol.broker == Broker.FYERS,
            BrokerSymbol.status == LinkStatus.OK,
        )
    )
    try:
        if symbol is None:
            raise FyersError("Not available at Fyers")
        bulk = job.kind == IMPORT[0]
        rows = rest.minute_candles(login, symbol, job.from_day, job.to_day, bulk=bulk)
    except (LoginExpired, LimitReached):
        session.rollback()  # not this job's fault, so it is not counted against it
        raise
    except FyersError as exc:
        job.attempts += 1
        job.error = str(exc)[:500]
        if job.attempts >= _MAX_ATTEMPTS:
            job.status, job.finished_at = "failed", datetime.now(UTC)
            log.error("history for %s failed: %s", symbol or job.instrument_id, exc)
        else:
            job.run_after = datetime.now(UTC) + timedelta(minutes=2**job.attempts)
        session.commit()
        return True

    stage(session, history_rows(job.instrument_id, rows))
    if job.kind == CHECK[0]:
        found = compare_staged(session)
        session.execute(
            update(CandleCheck)
            .where(CandleCheck.day == job.from_day)
            .values(
                compared=CandleCheck.compared + found.compared,
                price_differs=CandleCheck.price_differs + found.price_differs,
                volume_differs=CandleCheck.volume_differs + found.volume_differs,
                missing=CandleCheck.missing + found.missing,
            )
        )
    save_staged(session, "history")
    job.status, job.rows, job.error = "done", len(rows), None
    job.finished_at = datetime.now(UTC)
    session.commit()
    return True
