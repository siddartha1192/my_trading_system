"""Runs saved scans when new prices arrive, and answers requests from the dashboard."""

import dataclasses
import logging
import threading
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock

import httpx
from sqlalchemy import Engine, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from trading.alerts.service import raise_alert, send_waiting
from trading.core.config import IST
from trading.core.service import run_until_stopped
from trading.fundamentals import store
from trading.market_data.calendar import OPEN, is_trading_day
from trading.market_data.chains import current_slot
from trading.market_data.models import DailyCoverage, MarketSnapshot
from trading.scanner.data import PriceStore
from trading.scanner.models import Scan, ScanMatch, ScanRun
from trading.scanner.rules import Definition
from trading.scanner.run import Match, Result, run_scan, try_on_past

log = logging.getLogger(__name__)

# The feed saves a minute's candles 2 to 4 seconds after it ends.
_SAVE_DELAY = timedelta(seconds=5)
_PREPARE = clock(8, 50)
_RELOAD_EVERY = timedelta(minutes=10)
_KEEP_RUNS = timedelta(days=7)
_LISTED = 500
_NAMES_IN_ALERT = 25


@dataclass(frozen=True)
class News:
    """Which prices changed since the last look."""

    finished: bool  # a trading day was completed
    today: bool  # today's daily candles moved
    history: bool  # more past days were downloaded
    minutes: bool  # new three-minute candles
    company: bool = False  # a company's figures changed
    companies: bool = False  # figures of more companies arrived


class Scanner:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._store = PriceStore(engine)
        self._snapshot = 0
        self._coverage: object = None
        self._loaded_at = datetime.min.replace(tzinfo=UTC)
        self._companies: tuple[int, object] = (0, None)
        self._companies_at = datetime.min.replace(tzinfo=UTC)
        self._slot: datetime | None = None
        self._prepared: date | None = None

    def step(self, now: datetime) -> None:
        news = self._look_for_prices(now)
        with Session(self._engine) as session:
            self._prepare(session, now)
            while self._answer_next(session, now):
                pass
            for scan_id in session.scalars(
                select(Scan.id).where(Scan.is_active).order_by(Scan.id)
            ).all():
                self._run_if_due(session, scan_id, news, now)

    def _prepare(self, session: Session, now: datetime) -> None:
        """Before the market opens, load past minutes if a saved scan will need them."""
        local = now.astimezone(IST)
        if self._prepared == local.date() or not (_PREPARE <= local.time() < OPEN):
            return
        self._prepared = local.date()
        for stored in session.scalars(select(Scan.definition).where(Scan.is_active)):
            try:
                needed = Definition.model_validate(stored).is_intraday
            except ValueError:
                continue
            if needed and is_trading_day(local.date()):
                self._store.load_past_minutes(local.date())
                return

    def _look_for_prices(self, now: datetime) -> News:
        with Session(self._engine) as session:
            snapshot = session.execute(
                select(MarketSnapshot.id, MarketSnapshot.is_final)
                .order_by(MarketSnapshot.id.desc())
                .limit(1)
            ).first()
            coverage = session.execute(
                select(
                    func.count(DailyCoverage.to_day),
                    func.sum(DailyCoverage.to_day - DailyCoverage.from_day),
                )
            ).one()
        today = snapshot is not None and snapshot.id != self._snapshot
        finished = today and snapshot is not None and snapshot.is_final
        history = coverage != self._coverage and now - self._loaded_at > _RELOAD_EVERY
        if snapshot is not None:
            self._snapshot = snapshot.id
        # Prices during the day are read for each scan, so only finished days need a reload.
        if history or finished:
            self._store.refresh()
            self._coverage, self._loaded_at = coverage, now
        company = companies = False
        if now - self._companies_at > _RELOAD_EVERY:
            latest = store.version(self._engine)
            company, companies = latest != self._companies, latest[0] > self._companies[0]
            self._companies, self._companies_at = latest, now
        slot = current_slot(now - _SAVE_DELAY)
        minutes = slot is not None and slot != self._slot
        self._slot = slot
        return News(finished, today, history, minutes, company, companies)

    def _answer_next(self, session: Session, now: datetime) -> bool:
        run = session.scalar(
            select(ScanRun)
            .where(ScanRun.status == "waiting")
            .order_by(ScanRun.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if run is None:
            return False
        try:
            definition = Definition.model_validate(run.definition)
            if run.kind == "history":
                run.result = try_on_past(self._store, definition, now)
            else:
                run.result = _as_json(run_scan(self._store, definition, now))
            run.status = "done"
        except ValueError as exc:
            run.status, run.error = "failed", str(exc)
        except Exception:
            log.exception("scan request %d failed", run.id)
            run.status, run.error = "failed", "Something went wrong. The server log has details."
        session.execute(delete(ScanRun).where(ScanRun.created_at < now - _KEEP_RUNS))
        session.commit()
        return True

    def _run_if_due(self, session: Session, scan_id: int, news: News, now: datetime) -> None:
        scan = session.get(Scan, scan_id, populate_existing=True)
        if scan is None:
            return
        version, name, first = scan.version, scan.name, scan.prices_at is None
        never_ran, stored = scan.run_at is None, scan.definition
        session.rollback()  # do not hold a transaction open while calculating
        started = time.perf_counter()
        try:
            definition = Definition.model_validate(stored)
            changed = news.company and definition.needs_company
            fresh = (
                news.finished
                or (news.today and definition.early)
                or (news.minutes and definition.is_intraday)
                or (changed and not news.companies)
            )
            if not (never_ran or fresh or news.history or changed):
                return
            result = run_scan(self._store, definition, now)
        except Exception:
            log.exception("scan %r failed", name)
            session.execute(
                update(Scan)
                .where(Scan.id == scan_id, Scan.version == version)
                .values(run_at=now, error="The last run failed. The server log has details.")
            )
            session.commit()
            return
        saved = session.execute(
            update(Scan)
            .where(Scan.id == scan_id, Scan.version == version)
            .values(
                run_at=now,
                prices_at=result.prices_at,
                checked=result.checked,
                no_data=len(result.unknown),
                error=None,
            )
            .returning(Scan.alerts)
        ).first()
        if saved is None:
            session.rollback()  # edited or deleted meanwhile
            return
        new = _save_matches(session, scan_id, result, now)
        # A first run, more history, or the first figures of a company find shares that already
        # matched. That is not news.
        if new and saved.alerts and not first and fresh:
            _alert(session, scan_id, name, new, now)
        session.commit()
        log.info(
            "scan %r: %d of %d matched, %d new, %.2f s",
            name,
            len(result.matches),
            result.checked,
            len(new),
            time.perf_counter() - started,
        )


def _as_json(result: Result) -> dict[str, object]:
    return {
        "prices_at": result.prices_at.isoformat() if result.prices_at else None,
        "checked": result.checked,
        "no_data": len(result.unknown),
        "found": len(result.matches),
        "matches": [dataclasses.asdict(match) for match in result.matches[:_LISTED]],
    }


def _save_matches(session: Session, scan_id: int, result: Result, now: datetime) -> list[Match]:
    """Update who matches, and return those that did not match before."""
    current = set(
        session.scalars(
            select(ScanMatch.instrument_id).where(
                ScanMatch.scan_id == scan_id, ScanMatch.is_current
            )
        )
    )
    # A share whose data is missing for a moment has not stopped matching.
    ended = current - result.matched - result.unknown
    if ended:
        session.execute(
            update(ScanMatch)
            .where(ScanMatch.scan_id == scan_id, ScanMatch.instrument_id.in_(ended))
            .values(is_current=False)
        )
    if result.matches:
        statement = insert(ScanMatch)
        session.execute(
            statement.on_conflict_do_update(
                index_elements=["scan_id", "instrument_id"],
                set_={
                    "is_current": True,
                    "since": text(
                        "CASE WHEN scan_matches.is_current THEN scan_matches.since"
                        " ELSE excluded.since END"
                    ),
                    "price": statement.excluded.price,
                    "change": statement.excluded.change,
                    "values": statement.excluded["values"],
                    "score": statement.excluded.score,
                },
            ),
            [
                {
                    "scan_id": scan_id,
                    "instrument_id": match.instrument_id,
                    "is_current": True,
                    "since": now,
                    "price": match.price,
                    "change": match.change,
                    "values": match.values,
                    "score": match.score,
                }
                for match in result.matches
            ],
        )
    return [match for match in result.matches if match.instrument_id not in current]


def _alert(session: Session, scan_id: int, name: str, new: list[Match], now: datetime) -> None:
    """Alert about each share at most once a day, however often it stops and starts."""
    today = now.astimezone(IST).date()
    fresh = set(
        session.scalars(
            update(ScanMatch)
            .where(
                ScanMatch.scan_id == scan_id,
                ScanMatch.instrument_id.in_([match.instrument_id for match in new]),
                ScanMatch.alerted_on.is_distinct_from(today),
            )
            .values(alerted_on=today)
            .returning(ScanMatch.instrument_id)
        )
    )
    lines = [
        f"{match.symbol} {match.price:,.2f}"
        + (f" ({match.change:+.2f}%)" if match.change is not None else "")
        for match in new
        if match.instrument_id in fresh
    ]
    if not lines:
        return
    more = [f"and {len(lines) - _NAMES_IN_ALERT} more"] if len(lines) > _NAMES_IN_ALERT else []
    title = f"{name}: {len(lines)} new match{'es' if len(lines) > 1 else ''}"
    raise_alert(session, title, "\n".join(lines[:_NAMES_IN_ALERT] + more))


def main(engine: Engine) -> None:
    scanner = Scanner(engine)
    with httpx.Client() as client:

        def work(_: threading.Event) -> None:
            scanner.step(datetime.now(UTC))
            with Session(engine) as session:
                send_waiting(session, client)

        run_until_stopped("scanner", work, every_seconds=1)
