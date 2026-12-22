import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from trading.alerts.models import Alert, TelegramLink
from trading.core.crypto import decrypt, encrypt

log = logging.getLogger(__name__)

API = "https://api.telegram.org"
_MAX_ATTEMPTS = 5
# A scan alert that arrives much later is misleading, so it is dropped.
_EXPIRES = timedelta(minutes=30)
_LONGEST = 4000  # Telegram refuses messages over 4,096 characters


class TelegramError(Exception):
    """Safe to show to the user: it never contains the token."""

    def __init__(self, message: str, *, permanent: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent


def raise_alert(session: Session, title: str, body: str) -> None:
    link = session.get(TelegramLink, 1)
    linked = link is not None and link.chat_id is not None
    session.add(Alert(title=title[:200], body=body, telegram="waiting" if linked else "off"))


def call(client: httpx.Client, token: str, method: str, **params: Any) -> Any:
    try:
        response = client.post(f"{API}/bot{token}/{method}", json=params, timeout=10)
        body = response.json()
    except (httpx.HTTPError, ValueError):
        # The address contains the token, so the original error is not passed on.
        raise TelegramError("Telegram did not answer") from None
    if not isinstance(body, dict) or not body.get("ok"):
        reason = body.get("description") if isinstance(body, dict) else None
        permanent = response.status_code in (400, 401, 403, 404)
        raise TelegramError(f"Telegram refused: {reason or 'no reason'}", permanent=permanent)
    return body["result"]


def save_bot(session: Session, client: httpx.Client, token: str) -> None:
    if not re.fullmatch(r"\d{5,20}:[\w-]{20,100}", token, re.ASCII):
        raise TelegramError("That is not a bot token. BotFather shows it as 123456789:ABC…")
    bot = call(client, token, "getMe")
    link = session.get(TelegramLink, 1) or TelegramLink(id=1)
    link.bot_name = str(bot["username"])
    link.token_encrypted = encrypt(token, context="telegram:token")
    link.code = f"{secrets.randbelow(10**8):08d}"
    link.chat_id = None
    link.last_update_id = None
    session.add(link)


def find_chat(session: Session, client: httpx.Client) -> bool:
    """Look for the chat that sent our code. Returns False if it has not arrived yet."""
    link = session.get(TelegramLink, 1)
    if link is None or link.code is None:
        return False
    token = decrypt(link.token_encrypted, context="telegram:token")
    for update in call(client, token, "getUpdates", allowed_updates=["message"]):
        message = update.get("message") or {}
        if str(message.get("text") or "").strip() == link.code:
            link.chat_id, link.code = int(message["chat"]["id"]), None
            link.last_update_id = int(update["update_id"])
            call(client, token, "sendMessage", chat_id=link.chat_id, text="Alerts are connected.")
            return True
    return False


def send_waiting(session: Session, client: httpx.Client) -> None:
    now = datetime.now(UTC)
    waiting = session.scalars(
        select(Alert)
        .where(
            Alert.telegram == "waiting",
            or_(Alert.retry_after.is_(None), Alert.retry_after <= now),
        )
        .order_by(Alert.id)
        .limit(10)
        .with_for_update(skip_locked=True)
    ).all()
    if not waiting:
        return
    link = session.get(TelegramLink, 1)
    for alert in waiting:
        if link is None or link.chat_id is None or now - alert.created_at > _EXPIRES:
            alert.telegram = "failed"
            continue
        token = decrypt(link.token_encrypted, context="telegram:token")
        message = f"{alert.title}\n{alert.body}"
        if len(message) > _LONGEST:
            message = message[: _LONGEST - 1] + "…"
        try:
            call(client, token, "sendMessage", chat_id=link.chat_id, text=message)
            alert.telegram = "sent"
        except TelegramError as exc:
            alert.attempts += 1
            log.warning("alert %d not sent: %s", alert.id, exc)
            if exc.permanent or alert.attempts >= _MAX_ATTEMPTS:
                alert.telegram = "failed"
            else:
                alert.retry_after = now + timedelta(seconds=15 * 2**alert.attempts)
                break  # Telegram is unreachable, and scans must not wait for every message
    session.commit()
