"""Where past option prices come from: Delta for crypto, and Fyers for India."""

import re
import threading
import time
from collections import OrderedDict, defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from trading.backtest.definition import Underlying
from trading.backtest.history import (
    DayPrices,
    HistoryError,
    Option,
    day_of,
    each_day,
    midnight,
    to_minute,
    without_interest,
)
from trading.backtest.terms import lot_size
from trading.core.config import IST
from trading.fyers import connection
from trading.fyers.connection import PLANS, Login
from trading.fyers.rest import BulkLimitReached, FyersError, FyersRest, LimitReached, LoginExpired
from trading.instruments.models import Broker, BrokerSymbol, Instrument, Kind, LinkStatus
from trading.orders.venues import DELTA_LIVE

_DELTA_EXPIRY = 17 * 60 + 30  # 17:30 in India
_DELTA_PAGE = 1000


def _pack(
    rows: list[tuple[int, float, float, float, float]], days: list[date]
) -> dict[date, DayPrices]:
    """Split candles by day in India, giving an empty day where there are none."""
    by_day: dict[date, list[tuple[int, float, float, float, float]]] = defaultdict(list)
    for minute, *prices in rows:
        day = day_of(minute)
        by_day[day].append((minute - midnight(day), *prices))  # type: ignore[arg-type]
    return {day: DayPrices.from_candles(by_day.get(day, [])) for day in days}


class DeltaSource:
    """Public data, so it needs no login.

    Option prices are Delta's mark prices, which exist for every minute. Trades are too
    rare in many contracts to say what an option was worth. On the live order books of 22
    December 2026, the middle between buyers and sellers was within 0.1% of the mark.
    """

    name = "delta"
    threads = 16  # contract lists take seconds each. The pause limits the total.

    def __init__(
        self, client: httpx.Client, pause: float = 0.1, *, burst: int = 1, ahead: int = 0
    ) -> None:
        """`burst` is how many calls may go out at once after a quiet time, so that a screen
        does not wait for each of them. `ahead` is how many days more than asked for to read,
        up to the one that the same call can hold: it costs nothing extra.
        """
        self._client = client
        self._burst, self._ahead = burst, ahead
        # Delta allows 20,000 points in 5 minutes from one address, and each of these calls
        # costs 3. This uses at most half, because live orders need the same allowance.
        self._pause = pause
        self._lock = threading.Lock()
        self._next_at = 0.0

    def first_day(self, underlying: Underlying) -> date:
        return date(2024, 1, 26) if underlying == Underlying.BTC else date(2024, 2, 9)

    def underlying_symbol(self, underlying: Underlying) -> str:
        return ".DEXBTUSD" if underlying == Underlying.BTC else ".DEETHUSD"

    def _wait_for_turn(self) -> None:
        with self._lock:
            now = time.monotonic()
            # When a call may go out if none went out early. The burst is how early it may be.
            self._next_at = max(now, self._next_at) + self._pause
            at = self._next_at - self._pause * self._burst
        time.sleep(max(at - now, 0))

    def _get(self, path: str, query: dict[str, Any]) -> Any:
        problem = ""
        for attempt in range(4):
            self._wait_for_turn()
            try:
                response = self._client.get(f"{DELTA_LIVE}{path}?{urlencode(query)}", timeout=30)
                body = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                problem = type(exc).__name__
                time.sleep(attempt * self._pause * 10)
                continue
            if response.status_code == 429:
                wait = float(response.headers.get("x-rate-limit-reset", 10_000)) / 1000
                with self._lock:
                    # No burst after this either.
                    until = time.monotonic() + min(wait, 300) + self._pause * (self._burst - 1)
                    self._next_at = max(self._next_at, until)
                problem = "too many requests"
                continue
            if response.status_code == 200 and isinstance(body, dict) and body.get("success"):
                return body
            problem = f"error {response.status_code}"
            if response.status_code < 500:
                break
        raise HistoryError(f"Delta did not give past prices ({problem}). Try again later.")

    def expiries(self, underlying: Underlying, first: date, last: date) -> list[date]:
        return each_day(first, last)  # one every day

    def contracts(self, underlying: Underlying, expiry: date, *, monthly: bool) -> list[Option]:
        body = self._get(
            "/v2/products",
            {
                "contract_types": "call_options,put_options",
                "states": "live,expired",
                "underlying_asset_symbols": underlying,
                "expiry": expiry.isoformat(),
                "page_size": _DELTA_PAGE,
            },
        )
        if body.get("meta", {}).get("after"):
            raise HistoryError(
                f"Delta lists more {underlying} contracts for {expiry} than expected"
            )
        rows = [row for row in body["result"] if row["notional_type"] == "vanilla"]
        # A few contracts were listed but never opened. They have no prices, and after
        # expiry they are the only ones without a settlement price.
        settled_any = any(row.get("settlement_price") is not None for row in rows)
        options = []
        for row in rows:
            if settled_any and row.get("settlement_price") is None:
                continue
            settled = datetime.fromisoformat(row["settlement_time"])
            launched = row.get("launch_time")
            price = row.get("settlement_price")
            options.append(
                Option(
                    symbol=f"MARK:{row['symbol']}",
                    underlying=underlying,
                    expiry=settled.astimezone(IST).date(),
                    expires_at=to_minute(settled),
                    strike=float(row["strike_price"]),
                    kind="CE" if row["contract_type"] == "call_options" else "PE",
                    size=float(row["contract_value"]),
                    listed_at=to_minute(datetime.fromisoformat(launched)) if launched else None,
                    settlement=float(price) if price is not None else None,
                    fee_rate=float(row["taker_commission_rate"]),
                    fee_cap=float(row["product_specs"].get("premium_commission_rate") or 1),
                )
            )
        return options

    def fetch(
        self, symbol: str, first: date, last: date, expiry: date | None
    ) -> dict[date, DayPrices]:
        last = max(last, first + timedelta(days=self._ahead))
        last = min(last, first + timedelta(days=1))  # a reply holds 4,000 minutes at most
        last = max(first, min(last, expiry or last))
        start = midnight(first)
        end = midnight(last) + 24 * 60 - 1
        body = self._get(
            "/v2/history/candles",
            {"symbol": symbol, "resolution": "1m", "start": start * 60, "end": end * 60},
        )
        rows = [
            (row["time"] // 60, *(float(row[name]) for name in ("open", "high", "low", "close")))
            for row in body["result"]
            if start <= row["time"] // 60 <= end
        ]
        return _pack(rows, each_day(first, last))  # type: ignore[arg-type]


INDIA_INDEX_KEYS = {
    Underlying.NIFTY: "NSE:NIFTY:INDEX",
    Underlying.BANKNIFTY: "NSE:BANKNIFTY:INDEX",
    Underlying.FINNIFTY: "NSE:FINNIFTY:INDEX",
    Underlying.MIDCPNIFTY: "NSE:MIDCPNIFTY:INDEX",
    Underlying.SENSEX: "BSE:SENSEX:INDEX",
}
# Year, then a month such as MAR or a day such as 327 or O09, then the strike.
_FYERS_OPTION = re.compile(r"^\d\d(?:[A-Z]{3}|[1-9OND]\d\d)(\d+(?:\.\d+)?)(CE|PE)$")
_FYERS_DAYS = 90  # it allows 100 in one call
# Days before expiry from which an option is read, whichever day was asked for. So a test that
# enters on another day finds it saved. It is one call either way.
_OPTION_STARTS = (29, _FYERS_DAYS - 1)
_ANSWERS_KEPT = 16


class FyersSource:
    """Traded prices from the user's Fyers login. Minutes without a trade have no price."""

    name = "fyers"

    def __init__(
        self,
        engine: Engine,
        client: httpx.Client,
        today: date,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self._rest = FyersRest(engine, client)
        self._today = today
        self._clock = clock
        # Prices and open interest come in one answer, but are asked for one after the other.
        self._answers: OrderedDict[tuple[str, date, date], list[list[Any]]] = OrderedDict()
        self._lock = threading.Lock()
        with Session(engine) as session:
            self._symbols = {
                key: symbol
                for key, symbol in session.execute(
                    select(Instrument.key, BrokerSymbol.symbol)
                    .join(BrokerSymbol, BrokerSymbol.instrument_id == Instrument.id)
                    .where(
                        BrokerSymbol.broker == Broker.FYERS,
                        Instrument.key.in_(INDIA_INDEX_KEYS.values()),
                    )
                ).tuples()
            }

    @property
    def threads(self) -> int:
        """Few enough that none waits so long for its turn that it gives up."""
        return 4 if self._login().plan is PLANS["prime"] else 1

    def first_day(self, underlying: Underlying) -> date:
        return date(2023, 8, 7) if underlying == Underlying.SENSEX else date(2018, 10, 10)

    def underlying_symbol(self, underlying: Underlying) -> str:
        try:
            return self._symbols[INDIA_INDEX_KEYS[underlying]]
        except KeyError:
            raise HistoryError(
                f"{underlying} is not in the contract list yet. It is updated every morning."
            ) from None

    def _login(self) -> Login:
        with Session(self._engine) as session:
            login = connection.current_login(session, self._clock())
        if login is None:
            raise HistoryError("Connect Fyers on the Market data page, then run it again.")
        return login

    def _ask[T](self, call: Callable[[Login], T], *, expired: bool = False) -> T:
        for attempt in range(3):
            try:
                return call(self._login())
            except LoginExpired:
                raise HistoryError("The Fyers login has ended. Connect it and run again.") from None
            except BulkLimitReached:
                raise HistoryError(
                    "Today's allowance for old data is used up. What was downloaded is kept,"
                    " so run it again tomorrow."
                ) from None
            except LimitReached as exc:
                raise HistoryError(f"Fyers has paused downloads: {exc}. Try again later.") from exc
            except FyersError as exc:
                if attempt == 2:
                    raise HistoryError(
                        f"Fyers did not give prices of expired options: {exc}. Most of them need"
                        " Fyers Prime."
                        if expired
                        else f"Fyers did not give prices: {exc}. Try again in a few minutes."
                    ) from exc
                time.sleep(attempt)
        raise AssertionError

    def _listed(self, underlying: Underlying) -> list[tuple[Instrument, str]]:
        """Contracts that have not expired. Fyers' list of past ones leaves them out."""
        with Session(self._engine) as session:
            return list(
                session.execute(
                    select(Instrument, BrokerSymbol.symbol)
                    .join(BrokerSymbol, BrokerSymbol.instrument_id == Instrument.id)
                    .where(
                        Instrument.underlying == underlying,
                        Instrument.kind == Kind.OPTION,
                        Instrument.expiry >= self._today,
                        BrokerSymbol.broker == Broker.FYERS,
                        BrokerSymbol.status == LinkStatus.OK,
                    )
                ).tuples()
            )

    def expiries(self, underlying: Underlying, first: date, last: date) -> list[date]:
        found: set[date] = set()
        if first < self._today:
            symbol = self.underlying_symbol(underlying)
            until = min(last, self._today - timedelta(days=1))
            days = self._ask(
                lambda login: self._rest.past_expiries(login, symbol, first, until), expired=True
            )
            found.update(days)
        if last >= self._today:
            found.update(
                instrument.expiry
                for instrument, _ in self._listed(underlying)
                if instrument.expiry is not None and instrument.expiry <= last
            )
        return sorted(found)

    def contracts(self, underlying: Underlying, expiry: date, *, monthly: bool) -> list[Option]:
        symbols: list[tuple[str, float, str]] = []
        if expiry >= self._today:
            symbols = [
                (symbol, float(instrument.strike), str(instrument.option_type))
                for instrument, symbol in self._listed(underlying)
                if instrument.expiry == expiry and instrument.strike is not None
            ]
        else:
            index = self.underlying_symbol(underlying)
            for symbol in self._ask(
                lambda login: self._rest.past_contracts(login, index, expiry), expired=True
            ):
                rest = symbol.partition(":")[2].removeprefix(underlying)
                if match := _FYERS_OPTION.match(rest):
                    symbols.append((symbol, float(match[1]), match[2]))
        if not symbols:
            return []
        size = lot_size(underlying, expiry, monthly=monthly)
        closes = midnight(expiry) + 15 * 60 + 30
        return [
            Option(symbol, underlying, expiry, closes, strike, kind, size)
            for symbol, strike, kind in symbols
        ]

    def fetch(
        self, symbol: str, first: date, last: date, expiry: date | None
    ) -> dict[date, DayPrices]:
        yesterday = self._today - timedelta(days=1)
        if expiry is None:
            # The same stretches every time, so that tests of different periods share them.
            first -= timedelta(days=first.toordinal() % _FYERS_DAYS)
            last = first + timedelta(days=_FYERS_DAYS - 1)
        else:
            starts = [expiry - timedelta(days=days) for days in _OPTION_STARTS]
            first = next((start for start in starts if start <= first), first)
            last = min(expiry, first + timedelta(days=_FYERS_DAYS - 1))
        last = min(last, yesterday)
        name, wants_interest = without_interest(symbol)
        key = (name, first, last)
        with self._lock:
            kept = self._answers.pop(key, None)
        if kept is not None:
            rows = kept
        else:
            if expiry is not None and expiry < self._today:
                rows = self._ask(
                    lambda login: self._rest.past_minute_candles(login, name, first, last),
                    expired=True,
                )
            else:
                rows = self._ask(
                    lambda login: self._rest.minute_candles(login, name, first, last, bulk=True)
                )
            if expiry is not None:
                with self._lock:
                    self._answers[key] = rows
                    while len(self._answers) > _ANSWERS_KEPT:
                        self._answers.popitem(last=False)
        if wants_interest:
            packed = [
                (row[0] // 60, *([float(row[6])] * 4))
                for row in rows
                if len(row) > 6 and row[6] is not None
            ]
        else:
            # Volume is zero for an index. For an option it means that nothing was traded.
            packed = [
                (row[0] // 60, *(float(value) for value in row[1:5]))
                for row in rows
                if expiry is None or row[5]
            ]
        return _pack(packed, each_day(first, last))  # type: ignore[arg-type]
