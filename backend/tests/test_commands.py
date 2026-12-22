from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from tests.exchange import Desk
from trading.alerts import commands
from trading.alerts.models import TelegramLink
from trading.core.crypto import encrypt
from trading.orders.models import Halt

NOW = datetime(2026, 12, 22, 10, tzinfo=UTC)


class Chat:
    def __init__(self, engine: Engine, db: Session) -> None:
        self.engine = engine
        self.updates: list[dict[str, Any]] = []
        self.replies: list[str] = []
        self.client = httpx.Client(transport=httpx.MockTransport(self.handle))
        token = encrypt("123:abc", context="telegram:token")
        db.add(TelegramLink(id=1, bot_name="bot", token_encrypted=token, chat_id=7))
        db.commit()

    def handle(self, request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content)
        if request.url.path.endswith("sendMessage"):
            self.replies.append(body["text"])
            return httpx.Response(200, json={"ok": True, "result": {}})
        offset = body["offset"]
        found = (
            self.updates[-1:]
            if offset < 0
            else [update for update in self.updates if update["update_id"] >= offset]
        )
        return httpx.Response(200, json={"ok": True, "result": found})

    def say(self, text: str, chat: int = 7, age: int = 0) -> str | None:
        message = {"chat": {"id": chat}, "text": text, "date": int(NOW.timestamp()) - age}
        self.updates.append({"update_id": len(self.updates) + 1, "message": message})
        self.replies.clear()
        for _ in range(3):  # each message must only count once
            commands.check(self.engine, self.client, NOW)
        assert len(self.replies) <= 1
        return self.replies[0] if self.replies else None


@pytest.fixture
def chat(engine: Engine, db: Session) -> Chat:
    return Chat(engine, db)


def levels(db: Session) -> list[int]:
    return list(db.scalars(select(Halt.level).order_by(Halt.id)))


def test_stopping_from_telegram(chat: Chat, db: Session) -> None:
    assert "blocked" in (chat.say("/stop") or "")
    assert "being cancelled" in (chat.say("/cancel@mybot") or "")
    assert "/closeall yes" in (chat.say("/closeall") or "")
    assert levels(db) == [1, 2]
    assert "being closed" in (chat.say("/closeall yes") or "")
    assert levels(db) == [1, 2, 3]


def test_strangers_and_late_messages_are_ignored(chat: Chat, db: Session) -> None:
    assert chat.say("/stop", chat=8) is None
    assert "too late" in (chat.say("/closeall yes", age=600) or "")
    assert chat.say("hello") is None
    assert "/status" in (chat.say("/help") or "")
    assert levels(db) == []


def test_status(chat: Chat, engine: Engine, db: Session) -> None:
    desk = Desk(engine, db)
    desk.enter((desk.perp, "buy", 10))
    desk.step()
    assert chat.say("/status") == "Paper: 9,999.90 USD, today -0.10"
    if desk.worker is not None:
        desk.worker.close()
