import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session

from trading.alerts import service
from trading.alerts.models import Alert, TelegramLink
from trading.alerts.service import TelegramError

TOKEN = "123456789:AAbbCCddEEffGGhhIIjjKKllMMnnOOppQQr"


class Telegram:
    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []
        self.status = 200
        self.client = httpx.Client(transport=httpx.MockTransport(self.reply))

    def reply(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.startswith(f"/bot{TOKEN}/")
        if self.status == 0:
            raise httpx.ConnectError(f"failed: {request.url}")
        if self.status != 200:
            return httpx.Response(self.status, json={"ok": False, "description": "blocked"})
        method = request.url.path.rpartition("/")[2]
        if method == "sendMessage":
            self.sent.append(json.loads(request.content))
        results = {"getMe": {"username": "my_bot"}, "getUpdates": self.updates}
        return httpx.Response(200, json={"ok": True, "result": results.get(method, {})})


def connect(db: Session, telegram: Telegram) -> None:
    service.save_bot(db, telegram.client, TOKEN)
    db.commit()
    link = db.get(TelegramLink, 1)
    assert link is not None
    stranger = {"update_id": 1, "message": {"text": "hello", "chat": {"id": 666}}}
    telegram.updates = [stranger]
    assert not service.find_chat(db, telegram.client)
    telegram.updates = [
        stranger,
        {"update_id": 2, "message": {"text": f" {link.code} ", "chat": {"id": 42}}},
    ]
    assert service.find_chat(db, telegram.client)
    db.commit()
    telegram.sent.clear()


def test_only_the_chat_with_the_code_is_linked(db: Session) -> None:
    telegram = Telegram()
    connect(db, telegram)
    link = db.get(TelegramLink, 1)
    assert link is not None
    assert (link.chat_id, link.code) == (42, None)
    assert TOKEN.encode() not in link.token_encrypted
    service.raise_alert(db, "High: 1 new match", "AAA 16.00")
    db.commit()
    for _ in range(2):
        service.send_waiting(db, telegram.client)
    assert telegram.sent == [{"chat_id": 42, "text": "High: 1 new match\nAAA 16.00"}]


def test_sending_is_retried_without_leaking_the_token(
    db: Session, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, "trading")
    telegram = Telegram()
    connect(db, telegram)
    service.raise_alert(db, "Title", "body")
    db.commit()
    telegram.status = 0
    service.send_waiting(db, telegram.client)
    alert = db.query(Alert).one()
    assert (alert.telegram, alert.attempts) == ("waiting", 1)
    assert "Telegram did not answer" in caplog.text
    assert TOKEN not in caplog.text
    telegram.status = 200
    service.send_waiting(db, telegram.client)
    assert telegram.sent == []  # still waiting
    alert.retry_after = datetime.now(UTC)
    db.commit()
    service.send_waiting(db, telegram.client)
    assert len(telegram.sent) == 1


def test_blocked_and_late_alerts_are_dropped(db: Session) -> None:
    telegram = Telegram()
    connect(db, telegram)
    late = datetime.now(UTC) - timedelta(hours=1)
    db.add(Alert(title="Late", body="", telegram="waiting", created_at=late))
    service.raise_alert(db, "Title", "body")
    db.commit()
    telegram.status = 403
    service.send_waiting(db, telegram.client)
    assert [alert.telegram for alert in db.query(Alert)] == ["failed", "failed"]
    assert telegram.sent == []


def test_a_wrong_token_is_explained(db: Session) -> None:
    telegram = Telegram()
    with pytest.raises(TelegramError, match="not a bot token"):
        service.save_bot(db, telegram.client, "https://example.com/x")
    telegram.status = 401
    with pytest.raises(TelegramError, match="blocked"):
        service.save_bot(db, telegram.client, TOKEN)
