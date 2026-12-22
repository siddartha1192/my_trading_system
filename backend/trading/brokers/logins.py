"""The daily logins at Zerodha and Kotak Neo.

Both end a login every day, and the exchanges' rules want a person to make the new one. So
nothing that could log in by itself is kept: not the Kotak MPIN, and no password.

From https://kite.trade/docs/connect/v3/user/ and
https://github.com/Kotak-Neo/Kotak-Neo on 22 December 2026.
"""

import hashlib
import hmac
import json
import secrets
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
from sqlalchemy.orm import Session

from trading.core.config import IST
from trading.core.crypto import decrypt, encrypt
from trading.fyers.connection import LoginRejected, token_expiry
from trading.fyers.models import BrokerConnection
from trading.instruments.models import Broker

ZERODHA = "https://api.kite.trade"
KOTAK = "https://mis.kotaksecurities.com"
_KOTAK_HOSTS = (".kotaksecurities.com", ".kotakneo.com")
_LOGIN_WINDOW = timedelta(minutes=10)


@dataclass(frozen=True, slots=True)
class ZerodhaLogin:
    api_key: str
    access_token: str

    @property
    def headers(self) -> dict[str, str]:
        return {
            "X-Kite-Version": "3",
            "Authorization": f"token {self.api_key}:{self.access_token}",
        }


@dataclass(frozen=True, slots=True)
class KotakLogin:
    address: str
    app_token: str  # for prices
    token: str
    sid: str

    @property
    def headers(self) -> dict[str, str]:
        return {
            "Authorization": self.app_token,
            "Auth": self.token,
            "Sid": self.sid,
            "neo-fin-key": "neotradeapi",
        }


def _save(session: Session, broker: Broker, name: str, secret: str) -> None:
    connection = session.get(BrokerConnection, broker) or BrokerConnection(broker=broker)
    connection.app_id = name
    connection.secret_encrypted = encrypt(secret, context=f"{broker}:secret")
    connection.plan = "orders"
    connection.access_token_encrypted = connection.token_expires_at = None
    connection.login_state_hash = None
    session.add(connection)


def _logged_in(connection: BrokerConnection, token: str, until: datetime) -> None:
    connection.access_token_encrypted = encrypt(token, context=f"{connection.broker}:token")
    connection.token_expires_at = until


def _token(session: Session, broker: Broker, now: datetime) -> tuple[BrokerConnection, str] | None:
    connection = session.get(BrokerConnection, broker)
    if (
        connection is None
        or connection.access_token_encrypted is None
        or connection.token_expires_at is None
        or connection.token_expires_at <= now
    ):
        return None
    return connection, decrypt(connection.access_token_encrypted, context=f"{broker}:token")


def forget(session: Session, broker: Broker, token: str) -> None:
    """Drop a login the broker has refused, unless there is already a newer one."""
    connection = session.get(BrokerConnection, broker, with_for_update=True)
    if connection is None or connection.access_token_encrypted is None:
        return
    if decrypt(connection.access_token_encrypted, context=f"{broker}:token") == token:
        connection.access_token_encrypted = connection.token_expires_at = None


def _next(at: time, now: datetime) -> datetime:
    local = now.astimezone(IST)
    moment = datetime.combine(local.date(), at, IST)
    return (moment if moment > local else moment + timedelta(days=1)).astimezone(UTC)


# Zerodha


def save_zerodha(session: Session, api_key: str, secret: str) -> None:
    _save(session, Broker.ZERODHA, api_key, secret)


def start_zerodha(connection: BrokerConnection, now: datetime) -> str:
    """Return the Zerodha page to send the user to. It comes back to the address registered
    for the app, with our state."""
    state = secrets.token_urlsafe(24)
    connection.login_state_hash = hashlib.sha256(state.encode()).digest()
    connection.login_started_at = now
    back = urlencode({"broker": "zerodha", "state": state})
    query = urlencode({"v": 3, "api_key": connection.app_id, "redirect_params": back})
    return f"https://kite.zerodha.com/connect/login?{query}"


def finish_zerodha(
    connection: BrokerConnection,
    request_token: str,
    state: str,
    now: datetime,
    client: httpx.Client,
) -> None:
    expected, started = connection.login_state_hash, connection.login_started_at
    connection.login_state_hash = None  # each login attempt can be completed once
    if (
        expected is None
        or started is None
        or now - started > _LOGIN_WINDOW
        or not hmac.compare_digest(expected, hashlib.sha256(state.encode()).digest())
    ):
        raise LoginRejected("This login link has expired or was already used. Start again.")
    key = connection.app_id
    secret = decrypt(connection.secret_encrypted, context="zerodha:secret")
    checksum = hashlib.sha256(f"{key}{request_token}{secret}".encode()).hexdigest()
    reply = _post(
        client,
        "Zerodha",
        f"{ZERODHA}/session/token",
        headers={"X-Kite-Version": "3"},
        data={"api_key": key, "request_token": request_token, "checksum": checksum},
    )
    data = reply.get("data")
    if reply.get("status") != "success" or not isinstance(data, dict):
        raise LoginRejected(f"Zerodha refused the login: {reply.get('message') or 'no reason'}")
    # The rules of the exchanges end it at 6 in the morning.
    _logged_in(connection, str(data["access_token"]), _next(time(6), now))


def zerodha_login(session: Session, now: datetime) -> ZerodhaLogin | None:
    found = _token(session, Broker.ZERODHA, now)
    return ZerodhaLogin(found[0].app_id, found[1]) if found else None


# Kotak Neo


def save_kotak(session: Session, client_code: str, mobile: str, app_token: str) -> None:
    secret = json.dumps({"mobile": mobile, "app_token": app_token})
    _save(session, Broker.KOTAK, client_code, secret)


def login_kotak(
    connection: BrokerConnection, code: str, mpin: str, now: datetime, client: httpx.Client
) -> None:
    """Log in with today's code from the authenticator app and the MPIN. Neither is kept."""
    saved = json.loads(decrypt(connection.secret_encrypted, context="kotak:secret"))
    headers = {"Authorization": saved["app_token"], "neo-fin-key": "neotradeapi"}
    body = {"mobileNumber": saved["mobile"], "ucc": connection.app_id, "totp": code}
    view = _kotak_step(client, "tradeApiLogin", headers, body)
    headers |= {"sid": view["sid"], "Auth": view["token"]}
    trade = _kotak_step(client, "tradeApiValidate", headers, {"mpin": mpin})
    address = str(trade.get("baseUrl") or "").rstrip("/")
    parts = urlsplit(address)
    # Orders and the login itself go to this address, so it has to be Kotak's.
    if parts.scheme != "https" or not (parts.hostname or "").endswith(_KOTAK_HOSTS):
        raise LoginRejected("Kotak sent an address that is not its own")
    token = json.dumps({"address": address, "token": trade["token"], "sid": trade["sid"]})
    until = _next(time(0), now)
    with suppress(LoginRejected):  # if it does not say, midnight has to do
        until = min(until, token_expiry(trade["token"]))
    _logged_in(connection, token, until)


def _kotak_step(
    client: httpx.Client, step: str, headers: dict[str, str], body: dict[str, str]
) -> dict[str, Any]:
    reply = _post(client, "Kotak", f"{KOTAK}/login/1.0/{step}", headers=headers, json=body)
    data = reply.get("data")
    if not isinstance(data, dict) or not data.get("token") or not data.get("sid"):
        reason = reply.get("message") or reply.get("emsg") or "no reason given"
        raise LoginRejected(f"Kotak refused the login: {reason}")
    return data


def kotak_login(session: Session, now: datetime) -> KotakLogin | None:
    found = _token(session, Broker.KOTAK, now)
    if found is None:
        return None
    saved = json.loads(decrypt(found[0].secret_encrypted, context="kotak:secret"))
    today = json.loads(found[1])
    return KotakLogin(today["address"], saved["app_token"], today["token"], today["sid"])


def _post(client: httpx.Client, name: str, address: str, **content: Any) -> dict[str, Any]:
    try:
        reply = client.post(address, timeout=15, **content).json()
    except (httpx.HTTPError, ValueError) as exc:
        raise LoginRejected(f"{name} did not answer. Try again.") from exc
    return reply if isinstance(reply, dict) else {}
