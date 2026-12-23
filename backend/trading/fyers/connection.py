import base64
import binascii
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import httpx
from sqlalchemy.orm import Session

from trading.core.crypto import decrypt, encrypt
from trading.fyers.models import BrokerConnection
from trading.instruments.models import Broker

API = "https://api-t1.fyers.in/api/v3"
_LOGIN_WINDOW = timedelta(minutes=10)


@dataclass(frozen=True, slots=True)
class Plan:
    """Limits we hold ourselves to. They are below Fyers' own, because passing the
    per-minute limit more than three times blocks the account for the rest of the day."""

    symbols: int
    seconds_between_calls: float
    calls_per_day: int
    # On a trading day, downloads of old data stop here so that live work always has calls.
    bulk_calls_per_day: int
    # How often the whole market is quoted, 50 shares to a call.
    minutes_between_sweeps: int
    # The last calls of a day are only for open trades and orders.
    kept_for_trades: int = 0


PLANS = {
    "standard": Plan(
        symbols=100,
        seconds_between_calls=1.5,
        calls_per_day=4_500,
        bulk_calls_per_day=1_900,
        minutes_between_sweeps=30,
        kept_for_trades=500,
    ),
    "prime": Plan(
        symbols=5_000,
        seconds_between_calls=0.15,
        calls_per_day=450_000,
        bulk_calls_per_day=400_000,
        minutes_between_sweeps=3,
        kept_for_trades=10_000,
    ),
}


@dataclass(frozen=True, slots=True)
class Login:
    app_id: str
    access_token: str
    plan: Plan

    @property
    def authorization(self) -> str:
        return f"{self.app_id}:{self.access_token}"


class LoginRejected(Exception):
    """Safe to show to the user."""


def get(session: Session) -> BrokerConnection | None:
    return session.get(BrokerConnection, Broker.FYERS)


def save_app(session: Session, app_id: str, secret: str, plan: str) -> None:
    """Store app credentials. Any existing login belongs to the old app, so it is dropped."""
    connection = get(session) or BrokerConnection(broker=Broker.FYERS)
    connection.app_id = app_id
    connection.secret_encrypted = encrypt(secret, context="fyers:secret")
    connection.plan = plan
    connection.access_token_encrypted = None
    connection.token_expires_at = None
    connection.login_state_hash = None
    session.add(connection)


def start_login(connection: BrokerConnection, redirect_uri: str, now: datetime) -> str:
    """Return the Fyers page to send the user to."""
    state = secrets.token_urlsafe(24)
    connection.login_state_hash = hashlib.sha256(state.encode()).digest()
    connection.login_started_at = now
    query = {
        "client_id": connection.app_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "state": state,
    }
    return f"{API}/generate-authcode?{urlencode(query)}"


def finish_login(
    connection: BrokerConnection,
    auth_code: str,
    state: str,
    now: datetime,
    client: httpx.Client,
) -> None:
    """Exchange the one-time code for today's access token."""
    expected, started = connection.login_state_hash, connection.login_started_at
    connection.login_state_hash = None  # each login attempt can be completed once
    if (
        expected is None
        or started is None
        or now - started > _LOGIN_WINDOW
        or not hmac.compare_digest(expected, hashlib.sha256(state.encode()).digest())
    ):
        raise LoginRejected("This login link has expired or was already used. Start again.")

    secret = decrypt(connection.secret_encrypted, context="fyers:secret")
    app_hash = hashlib.sha256(f"{connection.app_id}:{secret}".encode()).hexdigest()
    body = {"grant_type": "authorization_code", "appIdHash": app_hash, "code": auth_code}
    try:
        reply = client.post(f"{API}/validate-authcode", json=body, timeout=15).json()
    except (httpx.HTTPError, ValueError) as exc:
        raise LoginRejected("Fyers did not answer. Try again.") from exc
    if not isinstance(reply, dict) or reply.get("s") != "ok" or not reply.get("access_token"):
        message = reply.get("message") if isinstance(reply, dict) else None
        raise LoginRejected(f"Fyers refused the login: {message or 'no reason given'}")
    token = str(reply["access_token"])
    connection.access_token_encrypted = encrypt(token, context="fyers:token")
    connection.token_expires_at = token_expiry(token)


def token_expiry(token: str) -> datetime:
    """Read the expiry written inside the token itself."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return datetime.fromtimestamp(int(claims["exp"]), UTC)
    except (IndexError, KeyError, TypeError, ValueError, binascii.Error) as exc:
        raise LoginRejected("Fyers sent a login in an unexpected format") from exc


def current_login(session: Session, now: datetime) -> Login | None:
    connection = get(session)
    if (
        connection is None
        or connection.access_token_encrypted is None
        or connection.token_expires_at is None
        or connection.token_expires_at <= now
    ):
        return None
    return Login(
        app_id=connection.app_id,
        access_token=decrypt(connection.access_token_encrypted, context="fyers:token"),
        plan=PLANS[connection.plan],
    )


def forget_login(session: Session, rejected: Login) -> None:
    """Drop a login Fyers has refused, unless the user has already made a new one."""
    connection = session.get(BrokerConnection, Broker.FYERS, with_for_update=True)
    if connection is None or connection.access_token_encrypted is None:
        return
    if decrypt(connection.access_token_encrypted, context="fyers:token") == rejected.access_token:
        connection.access_token_encrypted = None
        connection.token_expires_at = None
