import logging
import time
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import Engine, text

from trading.core.config import IST
from trading.fyers.connection import Login, Plan
from trading.instruments.models import Broker
from trading.market_data.calendar import is_trading_day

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


class BulkLimitReached(LimitReached):
    """Downloads of old data must wait for tomorrow. Live work can continue."""


def wait_for_turn(
    engine: Engine, plan: Plan, *, bulk: bool = False, for_trades: bool = True
) -> None:
    """Block until this call may be made.

    Calls are spaced evenly, which satisfies the per-second and per-minute limits however
    Fyers measures them. The schedule is in the database, so restarts and other processes
    are counted. `bulk` marks downloads of old data, which leave calls for live work. Live
    work that is not `for_trades` leaves the last calls of the day for those that are.
    """
    today = datetime.now(IST).date()
    limit = plan.bulk_calls_per_day if bulk and is_trading_day(today) else plan.calls_per_day
    if not for_trades:
        limit = min(limit, plan.calls_per_day - plan.kept_for_trades)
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
                "today": today,
            },
        ).one()
        if count > limit:
            connection.rollback()  # the call is not made, so it is not counted
            if bulk:
                raise BulkLimitReached("Old data can continue tomorrow")
            if not for_trades:
                raise LimitReached("The last Fyers calls of today are kept for open trades")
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
    def __init__(self, engine: Engine, client: httpx.Client, *, for_trades: bool = True) -> None:
        self._engine = engine
        self._client = client
        self._for_trades = for_trades

    def _get(
        self, login: Login, path: str, params: dict[str, str], *, bulk: bool = False
    ) -> dict[str, Any]:
        wait_for_turn(self._engine, login.plan, bulk=bulk, for_trades=self._for_trades)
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
        self, login: Login, symbol: str, first: date, last: date, *, bulk: bool = False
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
            bulk=bulk,
        )
        # The minute in progress is included in the reply, but is not final yet.
        current_minute = int(datetime.now(UTC).timestamp()) // 60 * 60
        return [row for row in body.get("candles") or [] if row[0] < current_minute]

    def past_expiries(self, login: Login, symbol: str, first: date, last: date) -> list[date]:
        """Return the option expiries of an index or share between two days, a year at most."""
        body = self._get(
            login,
            "/history/fno/expired/expiry-dates",
            {
                "symbol": symbol,
                "date_format": "1",
                "range_from": first.isoformat(),
                "range_to": last.isoformat(),
            },
            bulk=True,
        )
        dates = ((body.get("data") or {}).get("expiry_dates") or {}).get("options") or []
        return [date.fromisoformat(day) for day in dates]

    def past_contracts(self, login: Login, symbol: str, expiry: date) -> list[str]:
        """Return the symbols of every option that expired on a day."""
        body = self._get(
            login,
            "/history/fno/expired/underlying-symbols",
            {"symbol": symbol, "expiry_date": expiry.isoformat()},
            bulk=True,
        )
        return ((body.get("data") or {}).get("contracts") or {}).get("options") or []

    def past_minute_candles(
        self, login: Login, symbol: str, first: date, last: date
    ) -> list[list[Any]]:
        """Like `minute_candles`, for a contract that has expired. The last value of each candle
        is the open interest, or None where Fyers has none."""
        body = self._get(
            login,
            "/history/fno/expired/historical-data",
            {
                "symbol": symbol,
                "resolution": "1",
                "date_format": "1",
                "range_from": first.isoformat(),
                "range_to": last.isoformat(),
                "include_oi": "1",
            },
            bulk=True,
        )
        # Fyers asks to find optional columns by name, because their place may change.
        columns = body.get("columns") or []
        place = columns.index("open_interest") if "open_interest" in columns else 6
        return [
            [*row[:6], row[place] if len(row) > place else None]
            for row in body.get("candles") or []
        ]

    def daily_candles(
        self, login: Login, symbol: str, first: date, last: date
    ) -> list[tuple[date, list[Any]]]:
        """Return daily candles as (day, [open, high, low, close, volume])."""
        body = self._get(
            login,
            "/history",
            {
                "symbol": symbol,
                "resolution": "1D",
                "date_format": "1",
                "range_from": first.isoformat(),
                "range_to": last.isoformat(),
                "cont_flag": "0",
            },
            bulk=True,
        )
        days = (
            (datetime.fromtimestamp(row[0], IST).date(), row[1:6])
            for row in body.get("candles") or []
        )
        return [(day, values) for day, values in days if first <= day <= last]

    def quotes(self, login: Login, symbols: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Return today's prices so far, for up to 50 symbols. Unknown ones are left out."""
        body = self._get(login, "/quotes", {"symbols": ",".join(symbols)})
        return {
            row["n"]: row["v"]
            for row in body.get("d") or []
            if row.get("s") == "ok" and isinstance(row.get("v"), dict)
        }

    def depth(self, login: Login, symbol: str) -> dict[str, Any]:
        """Return the best five bids and asks, and today's price limits."""
        body = self._get(login, "/depth", {"symbol": symbol, "ohlcv_flag": "1"})
        found = (body.get("d") or {}).get(symbol)
        if not isinstance(found, dict):
            raise FyersError(f"No prices for {symbol}")
        return found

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
