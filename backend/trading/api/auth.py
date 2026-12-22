from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Response, status
from pydantic import BaseModel, Field

from trading.api.deps import SESSION_COOKIE, CurrentUser, Db, SessionToken
from trading.auth import service
from trading.core.config import get_settings

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=1024)
    code: str = Field(pattern=r"^[0-9]{6}$")


class Me(BaseModel):
    email: str


@router.post("/login")
def login(body: LoginRequest, response: Response, db: Db) -> Me:
    try:
        token = service.login(db, body.email, body.password, body.code, datetime.now(UTC))
    except service.LoginFailed:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Email, password or code is wrong, or the account is temporarily locked",
        ) from None
    settings = get_settings()
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=settings.session_hours * 3600,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",  # other sites cannot make requests with this cookie
    )
    return Me(email=body.email.strip().lower())


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(response: Response, db: Db, session: SessionToken = None) -> None:
    if session:
        service.logout(db, session)
    response.delete_cookie(SESSION_COOKIE)


@router.get("/me")
def me(user: CurrentUser) -> Me:
    return Me(email=user.email)
