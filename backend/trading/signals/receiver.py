"""Takes alerts in from the internet.

It runs by itself and does one thing: save the alert and answer. TradingView gives up after
3 seconds, so nothing here waits for a price or a broker, and the rest of the system can be
restarted without losing an alert. TradingView does not say that it sends an alert again, so
while the database is away an alert is kept here until it can be saved.
"""

import asyncio
import hashlib
import ipaddress
import logging
import time
from datetime import UTC, datetime, timedelta

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.exc import InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session

from trading.core.config import get_settings
from trading.core.db import get_engine
from trading.signals.models import TRADINGVIEW, Signal, WebhookEvent

log = logging.getLogger(__name__)

LONGEST = 8_000  # bytes
_MOST_PER_MINUTE = 60
_ANSWER_WITHIN = 2.0  # seconds
_KEEP_FOR = 120.0  # seconds; an alert this old can still close a trade
_MOST_WAITING = 200

_waiting: set[asyncio.Task[tuple[int, str]]] = set()

app = FastAPI(title="Alerts", docs_url=None, openapi_url=None, redoc_url=None)


def hash_token(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def add_event(
    session: Session, signal_id: int, body: str, *, sender: str, source: str, now: datetime
) -> WebhookEvent:
    event = WebhookEvent(
        signal_id=signal_id,
        received_at=now,
        sender=sender[:320],
        source=source,
        body=body,
        digest=hashlib.sha256(body.encode()).digest(),
        state="new",
    )
    session.add(event)
    session.flush()
    return event


def _sender(request: Request) -> str:
    """Caddy puts the address that called it last, whatever the caller claims before that."""
    forwarded = request.headers.get("x-forwarded-for", "").rpartition(",")[2].strip()
    address = forwarded or (request.client.host if request.client else "")
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address[:60]
    mapped = getattr(parsed, "ipv4_mapped", None)
    return str(mapped or parsed)


def _save(token: str, body: str, sender: str, now: datetime) -> tuple[int, str]:
    with Session(get_engine()) as session:
        signal = session.scalar(
            select(Signal).where(
                Signal.token_hash == hash_token(token),
                Signal.removed_at.is_(None),
                Signal.source == TRADINGVIEW,
            )
        )
        if signal is None:
            log.warning("an alert from %s used an address that does not exist", sender)
            return 404, "No such address"
        recent = session.scalar(
            select(func.count()).where(
                WebhookEvent.signal_id == signal.id,
                WebhookEvent.received_at > now - timedelta(minutes=1),
            )
        )
        if (recent or 0) >= _MOST_PER_MINUTE:
            return 429, "Too many alerts in one minute"
        event = add_event(session, signal.id, body, sender=sender, source="webhook", now=now)
        allowed = signal.any_sender or sender in get_settings().webhook_senders
        if not allowed:
            event.state, event.handled_at = "refused", now
            event.outcome = f"It came from {sender}, which is not TradingView"
        session.commit()
        return (200, "Saved") if allowed else (403, "Not from TradingView")


async def _save_when_possible(token: str, body: str, sender: str) -> tuple[int, str]:
    now, started = datetime.now(UTC), time.monotonic()
    while True:
        try:
            return await run_in_threadpool(_save, token, body, sender, now)
        except (OperationalError, InterfaceError, PoolTimeoutError):
            if time.monotonic() - started > _KEEP_FOR:
                raise
            await asyncio.sleep(0.3)


def _finished(task: asyncio.Task[tuple[int, str]]) -> None:
    _waiting.discard(task)
    if not task.cancelled() and (problem := task.exception()):
        log.error("an alert could not be saved and is lost", exc_info=problem)


@app.post("/hooks/{token}")
async def receive(request: Request, token: str) -> JSONResponse:
    content = b""
    async for part in request.stream():
        content += part
        if len(content) > LONGEST:
            return JSONResponse({"status": "Too long"}, 413)
    # Postgres cannot store a zero byte, and no alert needs one.
    body = content.decode("utf-8", "replace").replace("\x00", "")
    if len(_waiting) >= _MOST_WAITING:
        return JSONResponse({"status": "Too many alerts are waiting"}, 503)
    task = asyncio.create_task(_save_when_possible(token, body, _sender(request)))
    _waiting.add(task)
    task.add_done_callback(_finished)
    try:
        code, status = await asyncio.wait_for(asyncio.shield(task), _ANSWER_WITHIN)
    except TimeoutError:
        code, status = 503, "Not saved yet, still trying"
    except SQLAlchemyError:
        code, status = 503, "Not saved"
    return JSONResponse({"status": status}, code)


@app.get("/health")
def health() -> dict[str, str]:
    with get_engine().connect() as connection:
        connection.execute(text("SELECT 1"))
    return {"status": "ok"}
