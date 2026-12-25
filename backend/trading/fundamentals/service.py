"""Keeps the figures of every NSE company fresh, with the user's own Upstox token."""

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import Engine, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from trading.alerts.service import raise_alert
from trading.core.config import IST
from trading.core.crypto import decrypt, encrypt
from trading.core.service import run_until_stopped
from trading.fundamentals import store
from trading.fundamentals.models import CompanyCheck, CompanyLink
from trading.fundamentals.upstox import Refused, TooMany, Unavailable, Upstox

log = logging.getLogger(__name__)

NAME = "fundamentals"
_CONTEXT = "upstox:fundamentals"
_CHECK_EVERY = timedelta(days=7)
# Upstox allows 2,000 requests in 30 minutes. This stays under 1,500.
_BETWEEN_REQUESTS = 1.2
_AFTER_TOO_MANY = timedelta(minutes=31)
_AFTER_FAILURE = timedelta(minutes=5)
_AFTER_REFUSAL = timedelta(hours=1)
REFUSED = "Upstox does not accept the token. Make a new one and save it here"


def save_token(session: Session, token: str) -> None:
    session.merge(
        CompanyLink(
            id=1,
            token_encrypted=encrypt(token, context=_CONTEXT),
            saved_at=datetime.now(UTC),
            problem=None,
        )
    )


class Downloader:
    """Reads one company at a time, starting with those that have futures."""

    def __init__(
        self,
        engine: Engine,
        client: httpx.Client,
        clock: Callable[[], datetime],
        pause: Callable[[float], object],
    ) -> None:
        self._engine = engine
        self._client = client
        self._clock = clock
        self._pause = pause
        self._until = datetime.min.replace(tzinfo=UTC)
        self._token: bytes | None = None

    def step(self) -> bool:
        """Read the next company that is due. Return whether there was one."""
        now = self._clock()
        with Session(self._engine) as session:
            link = session.get(CompanyLink, 1)
            sealed = link.token_encrypted if link is not None else None
            if sealed is None:
                return False
            if sealed != self._token:  # a new token is tried at once
                self._token, self._until = sealed, datetime.min.replace(tzinfo=UTC)
            if now < self._until:
                return False
            due = session.execute(
                text("""
                SELECT i.id, i.isin FROM instruments i
                LEFT JOIN company_checks c ON c.instrument_id = i.id
                WHERE i.exchange = 'NSE' AND i.kind = 'EQ' AND i.is_active
                    AND i.isin LIKE 'INE%' AND (c.tried_at IS NULL OR c.tried_at < :before)
                ORDER BY c.tried_at NULLS FIRST, NOT EXISTS (SELECT FROM instruments f
                    WHERE f.kind = 'FUT' AND f.exchange = 'NFO' AND f.is_active
                        AND f.underlying = i.underlying), i.id
                LIMIT 1"""),
                {"before": now - _CHECK_EVERY},
            ).first()
        if due is None:
            return False
        upstox = Upstox(
            self._client,
            decrypt(sealed, context=_CONTEXT),
            self._breathe,
        )
        today = now.astimezone(IST).date()
        try:
            company = upstox.company(due.isin, today)
        except Refused:
            self._until = now + _AFTER_REFUSAL
            self._say(sealed, REFUSED)
            return False
        except TooMany:
            self._until = now + _AFTER_TOO_MANY
            log.warning("Upstox asked us to slow down")
            return False
        except Unavailable as exc:
            self._until = now + _AFTER_FAILURE
            log.warning("Upstox could not be read: %s", exc)
            self._say(sealed, "Upstox does not answer. It is tried again every few minutes")
            return False
        with Session(self._engine) as session:
            if company.facts:
                store.save(
                    session,
                    due.id,
                    store.UPSTOX,
                    company.facts,
                    company.sector,
                    company.accounts,
                    today,
                )
            # Old figures stay when none come, and stop counting after a while.
            problem = None if company.facts else "Upstox has no figures"
            values = {"tried_at": now, "problem": problem}
            session.execute(
                insert(CompanyCheck)
                .values(instrument_id=due.id, **values)
                .on_conflict_do_update(index_elements=["instrument_id"], set_=values)
            )
            session.commit()
        self._say(sealed, None)
        return True

    def _breathe(self) -> None:
        self._pause(_BETWEEN_REQUESTS)

    def _say(self, sealed: bytes, problem: str | None) -> None:
        with Session(self._engine) as session:
            link = session.get(CompanyLink, 1, with_for_update=True)
            if link is None or link.token_encrypted != sealed or link.problem == problem:
                return
            if problem == REFUSED:
                raise_alert(
                    session,
                    "Company figures are no longer updated",
                    f"{REFUSED}, on the Scanner page.",
                )
            link.problem = problem
            session.commit()


def main(engine: Engine) -> None:
    with httpx.Client() as client:
        stopping = threading.Event()

        def work(stop: threading.Event) -> None:
            nonlocal stopping
            stopping = stop
            downloader.step()

        downloader = Downloader(
            engine, client, lambda: datetime.now(UTC), lambda seconds: stopping.wait(seconds)
        )
        run_until_stopped(NAME, work, every_seconds=1)
