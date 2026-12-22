import logging
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import Engine, text

from trading.core.config import IST
from trading.fyers.connection import Login, Plan
from trading.instruments.models import Broker

log = logging.getLogger(__name__)

DATA = "https://api-t1.fyers.in/data"
_LOGIN_CODES = frozenset({-8, -15, -16, -17})
_LIMIT_CODES = frozenset({-360, -429})
_BACK_OFF = timedelta(seconds=90)
_LONGEST_WAIT = 10.0


class FyersError(Exception):
    """Fyers answered with an error, or did not answer properly."""


class LoginExpired(FyersError):
    pass


class LimitReached(FyersError):
    pass


def wait_for_turn(engine: Engine, plan: Plan, *, day_share: float = 1.0) -> None:
    """Block until this call may be made.

    Calls are spaced evenly, which satisfies the per-second and per-minute limits however
    Fyers measures them. The schedule is in the database, so restarts and other processes
    are counted. `day_share` lets bulk work stop early and leave calls for live work.
    """
    with engine.begin() as connection:
        delay, count = connection.execute(
            text("""
            INSERT INTO api_pace AS p (broker, next_at, day, day_count)
            VALUES (:broker, clock_timestamp() + :gap, :today, 1)
            ON CONFLICT (broker) DO UPDATE SET
                next_at = greatest(p.next_at, clock_timestamp()) + :gap,
                day_count = CASE WHEN p.day = :today THEN p.day_count + 1 ELSE 1 END,
                day = :today
            RETURNING extract(epoch FROM next_at - :gap - clock_timestamp()), day_count"""),
            {
                "broker": Broker.FYERS,
                "gap": timedelta(seconds=plan.seconds_between_calls),
                "today": datetime.now(IST).date(),
            },
        ).one()
        if count > plan.calls_per_day * day_share:
            connection.rollback()  # the call is not made, so it is not counted
            raise LimitReached("Today's share of Fyers calls is used up")
        if delay > _LONGEST_WAIT:
            connection.rollback()
            raise LimitReached("Paused after reaching Fyers' limit")
    if delay > 0:
        time.sleep(float(delay))


def _back_off(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE api_pace SET next_at = clock_timestamp() + :pause WHERE broker = :broker"),
            {"pause": _BACK_OFF, "broker": Broker.FYERS},
        )


class FyersRest:
    def __init__(self, engine: Engine, client: httpx.Client) -> None:
        self._engine = engine
        self._client = client

    def _get(
        self, login: Login, path: str, params: dict[str, str], *, day_share: float = 1.0
    ) -> dict[str, Any]:
        wait_for_turn(self._engine, login.plan, day_share=day_share)
        try:
            response = self._client.get(
                f"{DATA}{path}",
                params=params,
                headers={"Authorization": login.authorization},
                timeout=30,
            )
        except httpx.HTTPError as exc:
            raise FyersError(f"{type(exc).__name__} calling {path}") from exc
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            body = {}
        code = body.get("code")
        if response.status_code == 429 or code in _LIMIT_CODES:
            log.error("Fyers rate limit reached on %s; pausing all calls", path)
            _back_off(self._engine)
            raise LimitReached(str(body.get("message") or "Rate limit reached"))
        if response.status_code == 401 or code in _LOGIN_CODES:
            raise LoginExpired(str(body.get("message") or "Login expired"))
        # Errors can arrive with HTTP status 200, so the body decides.
        if body.get("s") not in ("ok", "no_data"):
            raise FyersError(f"{path}: {body.get('message') or response.status_code} ({code})")
        return body

    def minute_candles(
        self, login: Login, symbol: str, first: date, last: date, *, day_share: float = 1.0
    ) -> list[list[Any]]:
        """Return completed 1-minute candles as [epoch, open, high, low, close, volume, oi?]."""
        body = self._get(
            login,
            "/history",
            {
                "symbol": symbol,
                "resolution": "1",
                "date_format": "1",
                "range_from": first.isoformat(),
                "range_to": last.isoformat(),
                "cont_flag": "0",
                "oi_flag": "1",
            },
            day_share=day_share,
        )
        # The minute in progress is included in the reply, but is not final yet.
        current_minute = int(datetime.now(UTC).timestamp()) // 60 * 60
        return [row for row in body.get("candles") or [] if row[0] < current_minute]

    def option_chain(self, login: Login, symbol: str, expiry: str = "") -> dict[str, Any]:
        """Return the chain for one expiry. An empty `expiry` means the nearest."""
        body = self._get(
            login,
            "/options-chain-v3",
            {"symbol": symbol, "strikecount": "50", "timestamp": expiry, "greeks": "1"},
        )
        data = body.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("optionsChain"), list):
            raise FyersError(f"Option chain for {symbol} has an unexpected format")
        return data
