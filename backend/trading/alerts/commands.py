"""The kill switch from Telegram. Resuming is only possible from the dashboard."""

import logging
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from trading.alerts.models import TelegramLink
from trading.alerts.service import TelegramError, call
from trading.core.crypto import decrypt
from trading.orders.ledger import summarise
from trading.orders.models import Account
from trading.orders.requests import (
    CANCEL_ENTRIES,
    CLOSE_ALL,
    NO_ENTRIES,
    active_halts,
    halt,
)

log = logging.getLogger(__name__)

# A command that arrives late, after an outage, may no longer be what the user wants.
_VALID_FOR = timedelta(minutes=5)
_HELP = (
    "/status shows each account\n"
    "/stop blocks new trades\n"
    "/cancel also cancels entries in progress\n"
    "/closeall also closes every trade\n"
    "You can resume from the dashboard."
)


def check(engine: Engine, client: httpx.Client, now: datetime) -> None:
    with Session(engine) as session:
        link = session.get(TelegramLink, 1)
        if link is None or link.chat_id is None:
            return
        token = decrypt(link.token_encrypted, context="telegram:token")
        chat_id, last = link.chat_id, link.last_update_id
    try:
        updates = call(
            client,
            token,
            "getUpdates",
            allowed_updates=["message"],
            offset=last + 1 if last is not None else -1,
        )
    except TelegramError as exc:
        log.warning("%s", exc)
        return
    for update in updates:
        message = update.get("message") or {}
        reply = None
        with Session(engine) as session:
            link = session.get(TelegramLink, 1, with_for_update=True)
            if link is None or link.chat_id != chat_id:
                return
            # Saved together with what the command does, so it is carried out only once.
            link.last_update_id = int(update["update_id"])
            if (message.get("chat") or {}).get("id") == chat_id:
                sent = datetime.fromtimestamp(int(message.get("date") or 0), UTC)
                reply = _answer(session, str(message.get("text") or ""), sent, now)
            session.commit()
        if reply is not None:
            try:
                call(client, token, "sendMessage", chat_id=chat_id, text=reply)
            except TelegramError as exc:
                log.warning("could not reply: %s", exc)


def _answer(session: Session, text: str, sent: datetime, now: datetime) -> str | None:
    words = text.lower().split()
    if not words or not words[0].startswith("/"):
        return None
    command = words[0].partition("@")[0]
    if command == "/status":
        return _status(session, now)
    levels = {"/stop": NO_ENTRIES, "/cancel": CANCEL_ENTRIES, "/closeall": CLOSE_ALL}
    level = levels.get(command)
    if level is None:
        return _HELP
    if now - sent > _VALID_FOR:
        return f"{command} arrived too late, so it was ignored. Send it again if you still want it."
    if level == CLOSE_ALL and words[1:] != ["yes"]:
        return "This closes every open trade at the market price. To go ahead, send: /closeall yes"
    halt(session, level=level, reason="Stopped from Telegram", by="telegram", now=now)
    done = {
        NO_ENTRIES: "New trades are blocked.",
        CANCEL_ENTRIES: "New trades are blocked and entries in progress are being cancelled.",
        CLOSE_ALL: "New trades are blocked and every open trade is being closed.",
    }
    return f"{done[level]} Resume from the dashboard."


def _status(session: Session, now: datetime) -> str:
    lines = []
    for account in session.scalars(select(Account).where(Account.is_active).order_by(Account.id)):
        figures = summarise(session, account, now).account
        stopped = active_halts(session, account.id, now)
        lines.append(
            f"{account.name}: {figures.equity:,.2f} {account.currency},"
            f" today {figures.day_pnl:+,.2f}"
            + (" (some prices are old)" if figures.is_stale else "")
            + (f"\n  Stopped: {stopped[0].reason}" if stopped else "")
        )
    return "\n".join(lines) or "There are no accounts yet."
