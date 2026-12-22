"""Today's logins at Zerodha and Kotak Neo."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, SecretStr, StringConstraints
from sqlalchemy.orm import Session

from trading.api.deps import CurrentUser, Db
from trading.brokers import logins
from trading.core.audit import record
from trading.fyers.connection import LoginRejected
from trading.fyers.models import BrokerConnection
from trading.instruments.models import Broker

router = APIRouter(prefix="/brokers", tags=["brokers"])


class BrokerOut(BaseModel):
    broker: Literal["zerodha", "kotak"]
    app_id: str | None  # Zerodha's API key, or Kotak's client code
    connected_until: datetime | None


class ZerodhaApp(BaseModel):
    api_key: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[a-z0-9]{8,40}$")]
    secret: SecretStr


class KotakApp(BaseModel):
    client_code: Annotated[
        str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z0-9]{3,20}$")
    ]
    mobile: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^\+91\d{10}$")]
    access_token: SecretStr


class UrlOut(BaseModel):
    url: str


class ZerodhaReply(BaseModel):
    request_token: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    state: Annotated[str, StringConstraints(min_length=1, max_length=200)]


class KotakCodes(BaseModel):
    code: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^\d{6}$")]
    mpin: SecretStr


@router.get("")
def show(db: Db) -> list[BrokerOut]:
    found, now = [], datetime.now(UTC)
    for broker in (Broker.ZERODHA, Broker.KOTAK):
        saved = db.get(BrokerConnection, broker)
        until = saved.token_expires_at if saved else None
        found.append(
            BrokerOut(
                broker=broker.value,
                app_id=saved.app_id if saved else None,
                connected_until=until if until and until > now else None,
            )
        )
    return found


def _saved(db: Session, broker: Broker) -> BrokerConnection:
    saved = db.get(BrokerConnection, broker, with_for_update=True)
    if saved is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Save the app details first")
    return saved


def _text(secret: SecretStr) -> str:
    if not (value := secret.get_secret_value().strip()):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The secret is empty")
    return value


@contextmanager
def _logging_in(db: Session, email: str, broker: Broker) -> Iterator[httpx.Client]:
    try:
        with httpx.Client() as client:
            yield client
    except LoginRejected as exc:
        record(db, email, f"{broker}.login_failed", reason=str(exc))
        db.commit()  # also uses up this login attempt
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    record(db, email, f"{broker}.connected")
    db.commit()


@router.put("/zerodha/app", status_code=status.HTTP_204_NO_CONTENT)
def save_zerodha(db: Db, user: CurrentUser, body: ZerodhaApp) -> None:
    logins.save_zerodha(db, body.api_key, _text(body.secret))
    record(db, user.email, "zerodha.app_saved", api_key=body.api_key)
    db.commit()


@router.post("/zerodha/login")
def start_zerodha(db: Db) -> UrlOut:
    url = logins.start_zerodha(_saved(db, Broker.ZERODHA), datetime.now(UTC))
    db.commit()
    return UrlOut(url=url)


@router.post("/zerodha/login/complete", status_code=status.HTTP_204_NO_CONTENT)
def finish_zerodha(db: Db, user: CurrentUser, body: ZerodhaReply) -> None:
    saved = _saved(db, Broker.ZERODHA)
    with _logging_in(db, user.email, Broker.ZERODHA) as client:
        logins.finish_zerodha(saved, body.request_token, body.state, datetime.now(UTC), client)


@router.put("/kotak/app", status_code=status.HTTP_204_NO_CONTENT)
def save_kotak(db: Db, user: CurrentUser, body: KotakApp) -> None:
    logins.save_kotak(db, body.client_code, body.mobile, _text(body.access_token))
    record(db, user.email, "kotak.app_saved", client_code=body.client_code)
    db.commit()


@router.post("/kotak/login", status_code=status.HTTP_204_NO_CONTENT)
def login_kotak(db: Db, user: CurrentUser, body: KotakCodes) -> None:
    saved = _saved(db, Broker.KOTAK)
    with _logging_in(db, user.email, Broker.KOTAK) as client:
        logins.login_kotak(saved, body.code, _text(body.mpin), datetime.now(UTC), client)
