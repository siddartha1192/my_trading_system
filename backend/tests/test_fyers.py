import base64
import hashlib
import json
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from trading.fyers import connection
from trading.fyers import rest as rest_module
from trading.fyers.connection import PLANS, Login, LoginRejected, Plan
from trading.fyers.models import BrokerConnection
from trading.fyers.rest import (
    BulkLimitReached,
    FyersError,
    FyersRest,
    LimitReached,
    LoginExpired,
    wait_for_turn,
)

NOW = datetime(2026, 12, 22, 9, 0, tzinfo=UTC)
FAST = Plan(100, 0.0, 1000, 1000, 30)
LOGIN = Login("ABC-100", "token", FAST)


def make_token(expires: datetime) -> str:
    claims = base64.urlsafe_b64encode(json.dumps({"exp": int(expires.timestamp())}).encode())
    return f"header.{claims.decode().rstrip('=')}.signature"


def replying(body: Any, status: int = 200, seen: list[httpx.Request] | None = None) -> httpx.Client:
    def reply(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(status, json=body)

    return httpx.Client(transport=httpx.MockTransport(reply))


def begin(db: Session) -> tuple[BrokerConnection, str]:
    connection.save_app(db, "ABC-100", "s3cret", "standard")
    db.flush()
    saved = connection.get(db)
    assert saved is not None
    query = parse_qs(urlparse(connection.start_login(saved, "https://x/fyers", NOW)).query)
    assert query["redirect_uri"] == ["https://x/fyers"]
    return saved, query["state"][0]


def test_login_round_trip(db: Session) -> None:
    saved, state = begin(db)
    expires = NOW + timedelta(hours=16)
    token = make_token(expires)
    seen: list[httpx.Request] = []
    client = replying({"s": "ok", "access_token": token}, seen=seen)
    connection.finish_login(saved, "code", state, NOW, client)
    db.commit()

    assert json.loads(seen[0].content) == {
        "grant_type": "authorization_code",
        "appIdHash": hashlib.sha256(b"ABC-100:s3cret").hexdigest(),
        "code": "code",
    }
    login = connection.current_login(db, NOW)
    assert login is not None
    assert login.authorization == f"ABC-100:{token}"
    assert connection.current_login(db, expires) is None
    stored = db.scalars(select(BrokerConnection)).one()
    assert b"s3cret" not in stored.secret_encrypted
    assert token.encode() not in (stored.access_token_encrypted or b"")


def test_login_link_works_once_and_only_with_its_own_state(db: Session) -> None:
    client = replying({"s": "ok", "access_token": make_token(NOW + timedelta(hours=1))})
    saved, state = begin(db)
    with pytest.raises(LoginRejected):
        connection.finish_login(saved, "code", "forged", NOW, client)
    with pytest.raises(LoginRejected):
        connection.finish_login(saved, "code", state, NOW, client)
    saved, state = begin(db)
    with pytest.raises(LoginRejected):
        connection.finish_login(saved, "code", state, NOW + timedelta(minutes=11), client)


def test_refused_login_shows_the_reason(db: Session) -> None:
    saved, state = begin(db)
    with pytest.raises(LoginRejected, match="invalid auth code"):
        connection.finish_login(
            saved, "code", state, NOW, replying({"s": "error", "message": "invalid auth code"})
        )
    assert connection.current_login(db, NOW) is None


def test_only_the_rejected_login_is_forgotten(db: Session) -> None:
    saved, state = begin(db)
    client = replying({"s": "ok", "access_token": make_token(NOW + timedelta(hours=1))})
    connection.finish_login(saved, "code", state, NOW, client)
    connection.forget_login(db, LOGIN)
    login = connection.current_login(db, NOW)
    assert login is not None
    connection.forget_login(db, login)
    assert connection.current_login(db, NOW) is None


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, {"s": "error", "code": -16, "message": "no token"}, LoginExpired),
        (401, {"s": "error", "code": -15, "message": "bad token"}, LoginExpired),
        (200, {"s": "error", "code": -429, "message": "slow down"}, LimitReached),
        (429, "not an object", LimitReached),
        (400, {"s": "error", "code": -300, "message": "bad symbol"}, FyersError),
        (200, {}, FyersError),
        (502, "Bad gateway", FyersError),
    ],
)
def test_errors(engine: Engine, status: int, body: Any, expected: type[Exception]) -> None:
    rest = FyersRest(engine, replying(body, status))
    with pytest.raises(FyersError) as caught:
        rest.minute_candles(LOGIN, "NSE:X", date(2026, 12, 21), date(2026, 12, 21))
    assert type(caught.value) is expected


def test_the_minute_in_progress_is_left_out(engine: Engine) -> None:
    minute = int(time.time()) // 60 * 60
    rows = [[minute - 60, 1, 1, 1, 1, 5], [minute, 1, 1, 1, 1, 5], [minute + 60, 1, 1, 1, 1, 5]]
    rest = FyersRest(engine, replying({"s": "ok", "candles": rows}))
    day = date(2026, 12, 21)
    assert rest.minute_candles(LOGIN, "NSE:X", day, day)[0][0] == minute - 60
    empty = FyersRest(engine, replying({"s": "no_data", "candles": []}))
    assert empty.minute_candles(LOGIN, "NSE:X", day, day) == []


def test_calls_are_spaced_out(engine: Engine) -> None:
    plan = Plan(1, 0.1, 1000, 1000, 30)
    started = time.monotonic()
    for _ in range(4):
        wait_for_turn(engine, plan)
    assert 0.3 <= time.monotonic() - started < 1


def test_bulk_work_stops_before_the_daily_limit(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rest_module, "is_trading_day", lambda _: True)
    plan = Plan(1, 0, 10, 7, 30)
    for _ in range(7):
        wait_for_turn(engine, plan, bulk=True)
    for _ in range(3):  # refused calls do not use up the rest of the day
        with pytest.raises(BulkLimitReached):
            wait_for_turn(engine, plan, bulk=True)
    for _ in range(3):
        wait_for_turn(engine, plan)
    with pytest.raises(LimitReached):
        wait_for_turn(engine, plan)


def test_all_calls_pause_after_a_limit_warning(engine: Engine) -> None:
    rest = FyersRest(engine, replying({"s": "error", "code": -429}))
    day = date(2026, 12, 21)
    for _ in range(2):
        with pytest.raises(LimitReached):
            rest.minute_candles(LOGIN, "NSE:X", day, day)
    with engine.connect() as c:
        wait = c.scalar(text("SELECT extract(epoch FROM next_at - now()) FROM api_pace"))
    assert 80 < float(wait) <= 90


def test_our_limits_are_below_those_of_fyers() -> None:
    # Per minute and per day, from the Fyers documentation.
    for name, per_minute, per_day in (("standard", 50, 5_000), ("prime", 500, 500_000)):
        assert 60 / PLANS[name].seconds_between_calls < per_minute
        assert PLANS[name].calls_per_day < per_day
