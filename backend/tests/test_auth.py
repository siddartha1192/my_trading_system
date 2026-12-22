from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pyotp
import pytest
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from trading.auth import service
from trading.auth.models import User, UserSession
from trading.core.crypto import decrypt, encrypt

EMAIL, PASSWORD = "trader@example.com", "correct horse battery"


@pytest.fixture
def totp(db: Session) -> pyotp.TOTP:
    return pyotp.parse_uri(service.create_user(db, EMAIL, PASSWORD))  # type: ignore[return-value]


def attempt(client: TestClient, code: str, password: str = PASSWORD) -> int:
    body = {"email": EMAIL, "password": password, "code": code}
    return client.post("/api/auth/login", json=body).status_code


def test_sign_in_and_out(client: TestClient, totp: pyotp.TOTP) -> None:
    assert client.get("/api/auth/me").status_code == 401
    body = {"email": " Trader@Example.com", "password": PASSWORD, "code": totp.now()}
    response = client.post("/api/auth/login", json=body)
    assert response.status_code == 200
    cookie = response.headers["set-cookie"].lower()
    assert all(flag in cookie for flag in ("httponly", "secure", "samesite=strict"))
    assert client.get("/api/auth/me").json() == {"email": EMAIL}

    token = client.cookies["session"]
    assert client.post("/api/auth/logout").status_code == 204
    # The session must be dead on the server, not just forgotten by the browser.
    client.cookies.set("session", token)
    assert client.get("/api/auth/me").status_code == 401


def test_both_factors_are_required(client: TestClient, totp: pyotp.TOTP) -> None:
    code = totp.now()
    wrong = f"{(int(code) + 1) % 1_000_000:06}"
    assert attempt(client, code, password="wrong") == 401
    assert attempt(client, wrong) == 401
    assert attempt(client, code) == 200


def test_code_works_only_once(client: TestClient, totp: pyotp.TOTP) -> None:
    code = totp.now()
    assert attempt(client, code) == 200
    assert attempt(client, code) == 401


def test_code_works_once_even_when_sent_in_parallel(engine: Engine, totp: pyotp.TOTP) -> None:
    now = datetime.now(UTC)
    code = totp.at(now)

    def try_login(_: int) -> bool:
        with Session(engine) as session:
            try:
                service.login(session, EMAIL, PASSWORD, code, now)
            except service.LoginFailed:
                return False
            return True

    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(try_login, range(4))) == 1


def test_account_locks_then_unlocks(db: Session, totp: pyotp.TOTP) -> None:
    now = datetime.now(UTC)
    for _ in range(5):
        with pytest.raises(service.LoginFailed):
            service.login(db, EMAIL, "wrong", totp.at(now), now)
    with pytest.raises(service.LoginFailed):
        service.login(db, EMAIL, PASSWORD, totp.at(now), now)
    later = now + timedelta(minutes=16)
    assert service.login(db, EMAIL, PASSWORD, totp.at(later), later)


def test_expired_session_is_refused(client: TestClient, db: Session, totp: pyotp.TOTP) -> None:
    assert attempt(client, totp.now()) == 200
    row = db.scalars(select(UserSession)).one()
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()
    assert client.get("/api/auth/me").status_code == 401


def test_short_password_is_refused(db: Session) -> None:
    with pytest.raises(ValueError, match="at least 12"):
        service.create_user(db, EMAIL, "short")


def test_authenticator_secret_is_encrypted_and_bound_to_its_user(
    db: Session, totp: pyotp.TOTP
) -> None:
    stored = db.scalars(select(User.totp_secret_encrypted)).one()
    assert totp.secret.encode() not in stored
    assert decrypt(stored, context=f"totp:{EMAIL}") == totp.secret
    with pytest.raises(InvalidTag):
        decrypt(stored, context="totp:someone@example.com")
    assert encrypt("x", context="a") != encrypt("x", context="a")


@pytest.mark.parametrize("change", ["UPDATE audit_log SET actor = 'x'", "DELETE FROM audit_log"])
def test_audit_log_cannot_be_altered(db: Session, totp: pyotp.TOTP, change: str) -> None:
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(text(change))
