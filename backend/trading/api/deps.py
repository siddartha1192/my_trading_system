from typing import Annotated

from fastapi import Cookie, Depends, HTTPException, status
from sqlalchemy.orm import Session

from trading.auth.models import User
from trading.auth.service import user_for_token
from trading.core.db import get_session

SESSION_COOKIE = "session"

Db = Annotated[Session, Depends(get_session)]
SessionToken = Annotated[str | None, Cookie(alias=SESSION_COOKIE)]


def current_user(db: Db, session: SessionToken = None) -> User:
    user = user_for_token(db, session) if session else None
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not signed in")
    return user


CurrentUser = Annotated[User, Depends(current_user)]
