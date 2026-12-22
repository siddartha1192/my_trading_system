from datetime import datetime

import httpx
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, SecretStr
from sqlalchemy import select

from trading.alerts import service
from trading.alerts.models import Alert, TelegramLink
from trading.alerts.service import TelegramError
from trading.api.deps import CurrentUser, Db
from trading.core.audit import record

router = APIRouter(prefix="/alerts", tags=["alerts"])


class AlertOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    title: str
    body: str
    telegram: str


class TelegramOut(BaseModel):
    bot_name: str | None
    code: str | None
    connected: bool


class BotIn(BaseModel):
    token: SecretStr


@router.get("")
def latest(db: Db) -> list[AlertOut]:
    rows = db.scalars(select(Alert).order_by(Alert.id.desc()).limit(50))
    return [AlertOut.model_validate(row) for row in rows]


@router.get("/telegram")
def telegram(db: Db) -> TelegramOut:
    link = db.get(TelegramLink, 1)
    if link is None:
        return TelegramOut(bot_name=None, code=None, connected=False)
    return TelegramOut(bot_name=link.bot_name, code=link.code, connected=link.chat_id is not None)


@router.put("/telegram", status_code=status.HTTP_204_NO_CONTENT)
def save_bot(db: Db, user: CurrentUser, body: BotIn) -> None:
    try:
        with httpx.Client() as client:
            service.save_bot(db, client, body.token.get_secret_value().strip())
    except TelegramError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    record(db, user.email, "telegram.bot_saved")
    db.commit()


@router.post("/telegram/link")
def link(db: Db, user: CurrentUser) -> TelegramOut:
    try:
        with httpx.Client() as client:
            if service.find_chat(db, client):
                record(db, user.email, "telegram.connected")
    except TelegramError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    db.commit()
    return telegram(db)


@router.delete("/telegram", status_code=status.HTTP_204_NO_CONTENT)
def disconnect(db: Db, user: CurrentUser) -> None:
    saved = db.get(TelegramLink, 1)
    if saved is not None:
        db.delete(saved)
        record(db, user.email, "telegram.disconnected")
        db.commit()
