import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from functools import lru_cache

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from trading.auth.models import User, UserSession
from trading.core import audit
from trading.core.config import get_settings
from trading.core.crypto import decrypt, encrypt

MIN_PASSWORD_LENGTH = 12
_TOTP_STEP_SECONDS = 30
_hasher = PasswordHasher()


class LoginFailed(Exception):
    """Deliberately carries no reason: callers must not reveal which part was wrong."""


@lru_cache
def _decoy_hash() -> str:
    return _hasher.hash(secrets.token_hex())


def _password_matches(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return False


def _hash_token(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def _matching_step(secret: str, code: str, now: datetime) -> int | None:
    """Return the time step `code` belongs to, allowing one step of clock drift."""
    totp = pyotp.TOTP(secret)
    current = int(now.timestamp()) // _TOTP_STEP_SECONDS
    for step in (current, current - 1, current + 1):
        if hmac.compare_digest(totp.at(step * _TOTP_STEP_SECONDS).encode(), code.encode()):
            return step
    return None


def create_user(session: Session, email: str, password: str) -> str:
    """Create a user and return the authenticator setup URI. It cannot be shown again."""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
    email = email.strip().lower()
    secret = pyotp.random_base32()
    session.add(
        User(
            email=email,
            password_hash=_hasher.hash(password),
            totp_secret_encrypted=encrypt(secret, context=f"totp:{email}"),
        )
    )
    audit.record(session, "cli", "user.created", email=email)
    session.commit()
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name="Trading System")


def login(session: Session, email: str, password: str, code: str, now: datetime) -> str:
    """Check password and authenticator code together and return a new session token."""
    settings = get_settings()
    email = email.strip().lower()
    # The row lock makes attempts run one at a time, so neither the failure count
    # nor the single use of a code can be bypassed with parallel requests.
    user = session.scalar(select(User).where(User.email == email).with_for_update())
    if user is None:
        # Spend the same time as a real check so timing does not reveal valid emails.
        _password_matches(_decoy_hash(), password)
        raise LoginFailed

    if user.locked_until is not None and user.locked_until > now:
        _password_matches(_decoy_hash(), password)
        raise LoginFailed

    password_ok = _password_matches(user.password_hash, password)
    secret = decrypt(user.totp_secret_encrypted, context=f"totp:{email}")
    step = _matching_step(secret, code, now)
    if not password_ok or step is None or step <= user.totp_last_step:
        user.failed_logins += 1
        if user.failed_logins >= settings.max_failed_logins:
            user.locked_until = now + timedelta(minutes=settings.lockout_minutes)
            user.failed_logins = 0
            audit.record(session, email, "login.locked")
        else:
            audit.record(session, email, "login.failed")
        session.commit()
        raise LoginFailed

    user.failed_logins = 0
    user.locked_until = None
    user.totp_last_step = step
    token = secrets.token_urlsafe(32)
    session.execute(delete(UserSession).where(UserSession.expires_at <= now))
    session.add(
        UserSession(
            token_hash=_hash_token(token),
            user_id=user.id,
            expires_at=now + timedelta(hours=settings.session_hours),
        )
    )
    audit.record(session, email, "login.succeeded")
    session.commit()
    return token


def user_for_token(session: Session, token: str) -> User | None:
    return session.scalar(
        select(User)
        .join(UserSession, UserSession.user_id == User.id)
        .where(
            UserSession.token_hash == _hash_token(token),
            UserSession.expires_at > datetime.now(UTC),
        )
    )


def logout(session: Session, token: str) -> None:
    session.execute(delete(UserSession).where(UserSession.token_hash == _hash_token(token)))
    session.commit()
