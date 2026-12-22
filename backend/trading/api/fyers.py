from datetime import UTC, datetime
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, HTTPException, status
from pydantic import AnyHttpUrl, BaseModel, SecretStr, StringConstraints

from trading.api.deps import CurrentUser, Db
from trading.core.audit import record
from trading.fyers import connection
from trading.fyers.connection import LoginRejected

router = APIRouter(prefix="/fyers", tags=["fyers"])


class ConnectionOut(BaseModel):
    app_id: str | None
    plan: str | None
    connected_until: datetime | None


class AppIn(BaseModel):
    app_id: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Z0-9]+-\d+$")]
    secret: SecretStr
    plan: Literal["standard", "prime"]


class LoginIn(BaseModel):
    # Fyers refuses any address other than the one registered for the app.
    redirect_uri: AnyHttpUrl


class LoginOut(BaseModel):
    url: str


class CompleteIn(BaseModel):
    auth_code: Annotated[str, StringConstraints(min_length=1, max_length=4096)]
    state: Annotated[str, StringConstraints(min_length=1, max_length=200)]


@router.get("")
def show(db: Db) -> ConnectionOut:
    saved = connection.get(db)
    if saved is None:
        return ConnectionOut(app_id=None, plan=None, connected_until=None)
    expires = saved.token_expires_at
    return ConnectionOut(
        app_id=saved.app_id,
        plan=saved.plan,
        connected_until=expires if expires and expires > datetime.now(UTC) else None,
    )


@router.put("/app", status_code=status.HTTP_204_NO_CONTENT)
def save_app(db: Db, user: CurrentUser, body: AppIn) -> None:
    secret = body.secret.get_secret_value().strip()
    if not secret:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The secret is empty")
    connection.save_app(db, body.app_id, secret, body.plan)
    record(db, user.email, "fyers.app_saved", app_id=body.app_id, plan=body.plan)
    db.commit()


@router.post("/login")
def start_login(db: Db, body: LoginIn) -> LoginOut:
    saved = connection.get(db)
    if saved is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Save the Fyers app details first")
    url = connection.start_login(saved, str(body.redirect_uri), datetime.now(UTC))
    db.commit()
    return LoginOut(url=url)


@router.post("/login/complete", status_code=status.HTTP_204_NO_CONTENT)
def complete_login(db: Db, user: CurrentUser, body: CompleteIn) -> None:
    saved = connection.get(db)
    if saved is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Save the Fyers app details first")
    try:
        with httpx.Client() as client:
            connection.finish_login(saved, body.auth_code, body.state, datetime.now(UTC), client)
    except LoginRejected as exc:
        record(db, user.email, "fyers.login_failed", reason=str(exc))
        db.commit()  # also uses up this login attempt
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    record(db, user.email, "fyers.connected")
    db.commit()
