"""Everything the co-pilot can do: look things up, calculate, and write drafts.

This fixed list is what keeps the AI from trading. No function here can write to the database:
their connection is read-only, and a draft is only handed back to the caller. The figures come
from the same functions that fill the dashboard's pages, so both always show the same.
"""

import ast
import json
import logging
import operator
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from math import isfinite
from typing import Annotated, Any, Literal

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic_core import to_jsonable_python
from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session

from trading.alerts.models import Alert
from trading.api import autoruns, backtests, brokers, scanner, signals
from trading.api import lab as lab_api
from trading.api import trading as desk
from trading.autorun.prices import DeltaPrices, NoPrices
from trading.backtest.definition import Underlying
from trading.backtest.history import HistoryError
from trading.backtest.models import BacktestRun
from trading.backtest.templates import templates
from trading.copilot import shares
from trading.core.config import IST
from trading.fyers import connection
from trading.instruments.models import (
    Broker,
    BrokerSymbol,
    ContractSpec,
    Instrument,
    Kind,
    Market,
)
from trading.instruments.service import search_query
from trading.lab.models import LabRun, LabStrategy, LabVersion
from trading.lab.writer import figures
from trading.market_data.calendar import is_open, is_trading_day
from trading.market_data.models import FeedStatus, OptionSnapshot
from trading.oi import signal as oi_signal
from trading.oi import view as oi_view
from trading.oi.book import TodayBook, why_missing
from trading.orders import contracts
from trading.orders.broker import Venue
from trading.orders.models import Account, AccountKind
from trading.orders.venues import DELTA_LIVE, DELTA_TESTNET, DeltaVenue, FyersVenue
from trading.risk import history, report
from trading.scanner.rules import Definition, Group, Rule

log = logging.getLogger(__name__)

_LONGEST = 20_000  # characters of one result
_MOST_DRAFTS = 3
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


class Unusable(Exception):
    """The look-up cannot be done as asked. The AI is told why."""


class Prices:
    """Where a draft's prices come from. Nothing here holds a login that can place an order
    on Delta, and the Fyers one is only used to ask for quotes."""

    def __init__(self, engine: Engine, client: httpx.Client) -> None:
        self._delta = DeltaVenue(client, DELTA_LIVE)
        self._testnet = DeltaVenue(client, DELTA_TESTNET)
        self._fyers = FyersVenue(engine, client)
        self.delta_options = DeltaPrices(client)
        self.interest = TodayBook(engine, client)

    def venue(self, account: Account) -> Venue:
        if account.kind == AccountKind.DELTA_TESTNET:
            return self._testnet
        return self._delta if account.market == Market.CRYPTO else self._fyers


@dataclass
class Draft:
    kind: str
    body: dict[str, Any]
    preview: dict[str, Any]


@dataclass
class Desk:
    """What the functions work with while one question is answered."""

    engine: Engine  # read-only
    session: Session  # read-only
    prices: Prices
    now: datetime
    drafts: list[Draft] = field(default_factory=list)

    @property
    def today(self) -> date:
        return self.now.astimezone(IST).date()


def read_only(engine: Engine) -> Engine:
    """The same database, where PostgreSQL itself refuses every change."""
    return engine.execution_options(postgresql_readonly=True)


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


@dataclass(frozen=True)
class Tool:
    name: str
    doing: str  # shown to the user meanwhile
    about: str  # for the AI
    input: type[_Input]
    run: Callable[[Desk, Any], Any]


TOOLS: dict[str, Tool] = {}


def _tool(
    name: str, doing: str, about: str, takes: type[_Input]
) -> Callable[[Callable[[Desk, Any], Any]], Callable[[Desk, Any], Any]]:
    def add(run: Callable[[Desk, Any], Any]) -> Callable[[Desk, Any], Any]:
        TOOLS[name] = Tool(name, doing, " ".join(about.split()), takes, run)
        return run

    return add


def described() -> list[dict[str, Any]]:
    """The list for the AI service, always in the same order."""
    return [
        {"name": tool.name, "description": tool.about, "input_schema": _schema(tool.input)}
        for tool in TOOLS.values()
    ]


def _schema(model: type[BaseModel]) -> dict[str, Any]:
    schema = model.model_json_schema()
    schema.pop("title", None)
    return schema


def use(desk: Desk, name: str, given: Any) -> tuple[str, bool]:
    """Run one function. Returns its result as text, and whether it worked."""
    tool = TOOLS.get(name)
    if tool is None:
        return f"There is no function called {name}", False
    try:
        wanted = tool.input.model_validate(given)
    except ValidationError as exc:
        return f"This input is wrong. {_problems(exc)}", False
    try:
        with desk.session.no_autoflush:
            # A look-up that takes longer would only slow trading down.
            desk.session.execute(text("SET LOCAL statement_timeout = '20s'"))
            return _written(tool.run(desk, wanted)), True
    except (Unusable, NoPrices) as exc:
        return str(exc), False
    except HTTPException as exc:
        return str(exc.detail), False
    except Exception:
        log.exception("look-up %s failed", name)
        return "This could not be looked up because of an error in the platform", False
    finally:
        desk.session.rollback()


def _problems(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(map(str, item['loc']))}: {item['msg'].removeprefix('Value error, ')}"
        for item in exc.errors()[:6]
    )


def _written(value: Any) -> str:
    """As compact JSON. A long result loses the ends of its lists, and says so."""
    plain = to_jsonable_python(value)
    for most in (60, 30, 15, 8, 4):
        written = json.dumps(_tidy(plain, most), ensure_ascii=False, separators=(",", ":"))
        if len(written) <= _LONGEST:
            break
    # Names of the user's own making can contain an address, which nobody else needs.
    return _EMAIL.sub("(e-mail address)", written[: _LONGEST * 2])


_DECIMAL = re.compile(r"-?\d+\.\d+")


def _tidy(value: Any, most: int) -> Any:
    match value:
        case dict():
            return {key: _tidy(item, most) for key, item in value.items()}
        case list():
            kept = [_tidy(item, most) for item in value[:most]]
            return [*kept, f"{len(value) - most} more are not shown"] if len(value) > most else kept
        case str() if _DECIMAL.fullmatch(value):
            return _rounded(float(value))
        case float():
            return _rounded(value)
    return value


def _rounded(value: float) -> float:
    return round(value, 2) if abs(value) >= 1 else float(f"{value:.4g}")


def _picked(row: BaseModel, *names: str) -> dict[str, Any]:
    return {name: getattr(row, name) for name in names}


def _account(desk_: Desk, account_id: int) -> Account:
    account = desk_.session.get(Account, account_id)
    if account is None:
        raise Unusable(f"There is no account {account_id}. Use `accounts` to see them")
    return account


# The state of things


class _Nothing(_Input):
    pass


@_tool(
    "system_state",
    "Checking logins, prices and alerts",
    """Whether everything is working: today's logins, live prices, whether the markets are open,
    trading that has been stopped by a limit or the kill switch, and the latest alerts. Use it
    first when something did not happen that should have.""",
    _Nothing,
)
def _system_state(desk_: Desk, _: _Nothing) -> Any:
    db, now = desk_.session, desk_.now
    feed = db.get(FeedStatus, Broker.FYERS)
    return {
        "india_is_trading_day": is_trading_day(desk_.today),
        "india_is_open": is_open(now),
        "crypto_is_open": True,
        "logged_in_today": {
            "fyers": connection.current_login(db, now) is not None,
            **{row.broker: row.connected_until is not None for row in brokers.show(db)},
        },
        "live_prices_india": {
            "state": feed.state,
            "detail": feed.detail,
            "last_price_at": feed.last_data_at,
        }
        if feed
        else "The live price service has never run",
        "trading_is_stopped": [
            _picked(row, "level", "account_id", "strategy", "reason", "set_at", "until")
            for row in desk.halts(db)
        ],
        "stop_levels": "1 blocks new trades, 2 also cancels entries, 3 also closes everything",
        "latest_alerts": [
            {"at": row.created_at, "title": row.title, "text": row.body[:300]}
            for row in db.scalars(
                select(Alert)
                .where(Alert.created_at > now - timedelta(days=2))
                .order_by(Alert.id.desc())
                .limit(12)
            )
        ],
    }


@_tool(
    "accounts",
    "Looking at your accounts",
    """All trading accounts: their number, broker, whether they trade real money, capital, value
    now (equity), today's result, margin in use, problems and risk limits.""",
    _Nothing,
)
def _accounts(desk_: Desk, _: _Nothing) -> Any:
    return [
        {
            **_picked(
                row, "id", "name", "kind", "market", "currency", "is_active", "capital", "equity",
                "day_pnl", "pnl", "fees", "margin", "broker_funds", "drawdown_pct",
            ),
            "is_real_money": row.is_live,
            "order_service_is_running": row.worker_running,
            "prices_are_old": row.is_stale,
            "problems": row.problems,
            "limits": row.limits,
        }
        for row in desk.accounts(desk_.session)
    ]  # fmt: skip


# Positions, risk and results


class _MaybeAccount(_Input):
    account_id: Annotated[int | None, Field(description="Leave out for every active account")] = (
        None
    )


@_tool(
    "risk_now",
    "Working out what your positions could lose",
    """The risk of what is held right now, for one account or for all active ones: result for
    market moves of -10% to +10%, the worst for moves up to 5% (`worst`), the loss to expect on
    a bad day from the last 500 days (`value_at_risk`), delta, gamma, theta and vega by
    underlying and by position, days to expiry, how much of each limit is used, stops, and the
    platform's own warnings. Theta is per day, vega per point of volatility.""",
    _MaybeAccount,
)
def _risk_now(desk_: Desk, given: _MaybeAccount) -> Any:
    db = desk_.session
    if given.account_id is not None:
        groups = {"": [_account(desk_, given.account_id)]}
    else:
        active = db.scalars(select(Account).where(Account.is_active).order_by(Account.id)).all()
        groups = report.by_market(active)
    found = {}
    for name, members in groups.items():
        full = report.live(db, members, desk_.now)
        flat = full["volatility_changes"].index(0)
        found[name or members[0].name] = {
            **{
                key: full[key]
                for key in (
                    "currency", "equity", "day_pnl", "unrealised", "margin", "positions", "worst",
                    "value_at_risk", "no_value_at_risk", "delta", "gamma", "theta", "vega",
                    "gross", "accounts", "expiries", "holdings", "limits", "stops", "warnings",
                )
            },
            "result_by_market_move": {
                f"{move:+d}%": result
                for move, result in zip(full["moves"], full["grid"][flat], strict=True)
            },
            "underlyings": [
                {key: item for key, item in row.items() if key != "grid"}
                for row in full["underlyings"]
            ],
        }  # fmt: skip
    return found


class _Trades(_MaybeAccount):
    state: Literal["open", "closed"] = "open"
    limit: Annotated[int, Field(ge=1, le=60)] = 30


@_tool(
    "trades",
    "Looking at your trades",
    """Open trades with their positions, prices, stop loss and result so far, or the latest
    closed ones. `quantity` is negative for what was sold.""",
    _Trades,
)
def _trades(desk_: Desk, given: _Trades) -> Any:
    rows = desk.trades(desk_.session, closed=given.state == "closed", limit=200)
    return [row for row in rows if given.account_id in (None, row.account_id)][: given.limit]


class _Day(_Input):
    account_id: int
    day: Annotated[date, Field(description="A day in India's time, such as 2026-12-21")]


@_tool(
    "day_report",
    "Reading the report of the day",
    """One account on one day: result after charges, each strategy, trades that ended, refused
    orders and why, stops that were reached, slippage, and what was held overnight.""",
    _Day,
)
def _day_report(desk_: Desk, given: _Day) -> Any:
    if given.day > desk_.today:
        raise Unusable("That day has not come yet")
    found = history.day(desk_.session, _account(desk_, given.account_id), given.day, desk_.now)
    found.pop("course")
    found["stops"] = [{"at": row["at"], "reason": row["reason"]} for row in found["stops"]]
    return found


class _Period(_Input):
    account_id: int
    first_day: date
    last_day: date


@_tool(
    "past_results",
    "Reading your past results",
    """One account over a period: result by day and by month, deepest fall, best and worst day,
    each strategy's result, share of winning trades, average gain and loss. Use it to look for
    patterns.""",
    _Period,
)
def _past_results(desk_: Desk, given: _Period) -> Any:
    if not given.first_day <= given.last_day <= desk_.today:
        raise Unusable("Choose a first day that is not after the last one, up to today")
    account = _account(desk_, given.account_id)
    found = history.period(desk_.session, account, given.first_day, given.last_day, desk_.now)
    found["days"] = [{"weekday": f"{row['day']:%a}", **row} for row in found["days"] if row["net"]][
        -60:
    ]
    return found


class _Orders(_MaybeAccount):
    only_problems: Annotated[
        bool, Field(description="Only orders that were refused, failed, late or partly filled")
    ] = False
    limit: Annotated[int, Field(ge=1, le=50)] = 20


@_tool(
    "orders",
    "Looking at your orders",
    "The latest orders with their contracts, state and outcome, newest first.",
    _Orders,
)
def _orders(desk_: Desk, given: _Orders) -> Any:
    bad = ("rejected", "failed", "expired", "partial")
    return [
        row
        for row in desk.orders(desk_.session, limit=100)
        if given.account_id in (None, row.account_id)
        and (not given.only_problems or row.state in bad)
    ][: given.limit]


class _Order(_Input):
    order_id: int


@_tool(
    "order_details",
    "Reading what happened to the order",
    """Every step of one order with its time, and every risk check with its result. Use it to
    explain why an order was refused, late or only partly filled.""",
    _Order,
)
def _order_details(desk_: Desk, given: _Order) -> Any:
    found = desk.orders(desk_.session, before=given.order_id + 1, limit=1)
    if not found or found[0].id != given.order_id:
        raise Unusable(f"There is no order {given.order_id}")
    account = _account(desk_, found[0].account_id)
    steps = desk.order_history(desk_.session, given.order_id)
    return {
        "account": account.name,
        "is_real_money": account.is_live,
        "order": found[0],
        "steps": steps.events,
        "checks": steps.checks,
    }


# Strategies and tests


@_tool(
    "running_strategies",
    "Looking at what trades by itself",
    """What trades by itself: option strategies, TradingView signals and strategies written in
    code, with their account, state, problem, today's trade and result.""",
    _Nothing,
)
def _running(desk_: Desk, _: _Nothing) -> Any:
    db = desk_.session
    return {
        "option_strategies": [
            _picked(
                row, "id", "name", "account", "is_live", "underlying", "enter_at", "is_on",
                "is_running", "problem", "max_loss", "currency", "trades", "net", "today",
            )
            for row in autoruns.list_runs(db)[:15]
        ],
        "tradingview_signals": [
            _picked(
                row, "id", "name", "market", "is_on", "accounts", "held", "entries_from",
                "entries_until", "max_trades_per_day", "last_alert_at",
            )
            for row in signals.list_signals(db)[:15]
        ],
        "strategies_in_code": [
            {
                "name": row.signal.name,
                "is_on": row.signal.is_on,
                "accounts": row.signal.accounts,
                "held": row.signal.held,
                **_picked(row, "symbol", "version", "wants", "last_bar", "problem"),
            }
            for row in lab_api.live(db)[:15]
        ],
    }  # fmt: skip


@_tool(
    "tests",
    "Looking at your tests",
    """The latest tests on past prices: option strategies (kind `options`) and strategies in code
    (kind `code`), with their number and main figures.""",
    _Nothing,
)
def _tests(desk_: Desk, _: _Nothing) -> Any:
    db = desk_.session
    options = db.scalars(select(BacktestRun).order_by(BacktestRun.id.desc()).limit(15)).all()
    names = {row.id: row.name for row in backtests.list_strategies(db)}
    code = db.execute(
        select(LabRun, LabVersion.number, LabStrategy.name)
        .join(LabVersion, LabVersion.id == LabRun.version_id)
        .join(LabStrategy, LabStrategy.id == LabVersion.strategy_id)
        .where(LabStrategy.removed_at.is_(None))
        .order_by(LabRun.id.desc())
        .limit(15)
    ).tuples()
    return {
        "options": [
            {
                "id": run.id,
                "strategy": names.get(run.strategy_id),
                "type": run.kind,
                "status": run.status,
                "error": run.error,
                "period": run.period,
                "summary": (run.result or {}).get("summary"),
            }
            for run in options
        ],
        "code": [
            {
                "id": run.id,
                "strategy": name,
                "version": number,
                "type": run.kind,
                "status": run.status,
                "error": run.error,
                "traded": (run.result or {}).get("name"),
                "summary": (run.result or {}).get("summary"),
            }
            for run, number, name in code
        ],
    }


class _Test(_Input):
    kind: Literal["options", "code"]
    id: int


@_tool(
    "test_report",
    "Reading the test report",
    """One test in full: rules, result, costs, months, weekdays, reasons for leaving, the first
    part of the period against the rest, how much luck could explain, and warnings.""",
    _Test,
)
def _test_report(desk_: Desk, given: _Test) -> Any:
    db = desk_.session
    if given.kind == "options":
        run = backtests.show_run(db, given.id)
        result = run.result or {}
        return {
            "strategy": run.strategy_name,
            "type": run.kind,
            "status": run.status,
            "error": run.error,
            "period": run.period,
            "rules": run.definition,
            **{key: item for key, item in result.items() if key not in ("curve", "drawdown")},
            "drawdown": _deepest(result.get("drawdown")),
        }
    found = db.get(LabRun, given.id)
    if found is None:
        raise Unusable(f"There is no test {given.id}")
    version = db.get_one(LabVersion, found.version_id)
    return {
        "strategy": db.get_one(LabStrategy, version.strategy_id).name,
        "version": version.number,
        "type": found.kind,
        "status": found.status,
        **figures(found),
    }


def _deepest(drawdown: Any) -> Any:
    """Without the points of its chart."""
    if not isinstance(drawdown, dict):
        return None
    return {key: item for key, item in drawdown.items() if not isinstance(item, list)}


# Shares and options


class _Share(_Input):
    symbol: Annotated[
        str, Field(description="NSE symbol such as SBIN, or NIFTY for the Nifty 50 index")
    ]


@_tool(
    "share",
    "Looking at the share",
    """One NSE share, or Nifty 50: latest price, returns, moving averages, RSI, MACD, ADX,
    Supertrend, volatility, volume, strength against Nifty, one-year range, daily and weekly,
    which saved scans it matches now, and the company's figures if they were downloaded:
    returns, growth, valuation and owners. Based on finished days, plus today's price.""",
    _Share,
)
def _share(desk_: Desk, given: _Share) -> Any:
    found = shares.look(desk_.engine, desk_.session, given.symbol, desk_.now)
    if found is None:
        raise Unusable(f"{given.symbol} is not an NSE share or Nifty 50 with saved prices")
    return found


@_tool(
    "scan_matches",
    "Looking at your scans",
    "The user's saved stock scans, and the shares that match each one now.",
    _Nothing,
)
def _scan_matches(desk_: Desk, _: _Nothing) -> Any:
    db = desk_.session
    return [
        {
            **_picked(scan, "id", "name", "is_active", "prices_at", "matches", "error"),
            "shares": [
                _picked(row, "symbol", "since", "price", "change")
                for row in scanner.matches(db, scan.id)[:25]
            ],
        }
        for scan in scanner.list_scans(db)[:20]
    ]


class _Contracts(_Input):
    words: Annotated[
        str,
        Field(description="Every word must match, such as 'SBIN', 'NIFTY 24500 CE' or 'BTCUSD'"),
    ]
    kind: Annotated[
        Kind | None,
        Field(description="EQ share, FUT future, OPT option, PERP perpetual, INDEX index"),
    ] = None


@_tool(
    "find_contracts",
    "Finding the contract",
    """Finds shares, futures, options and perpetuals, soonest expiry first, with the contract id
    and lot size that a draft needs. For several options of one expiry, use `option_chain`.""",
    _Contracts,
)
def _find(desk_: Desk, given: _Contracts) -> Any:
    db = desk_.session
    rows = db.scalars(search_query(given.words, given.kind, None).limit(25)).all()
    if not rows:
        raise Unusable("Nothing matches these words")
    known = contracts.load(db, [row.id for row in rows], desk_.now)
    return [
        {
            "contract_id": row.id,
            "contract": row.key,
            "name": row.name,
            "expiry": row.expiry,
            "lot_size": known[row.id].lot,
            "cannot_be_traded": known[row.id].blocked,
        }
        for row in rows
    ]


class _Chain(_Input):
    underlying: Annotated[str, Field(description="NIFTY, BANKNIFTY, FINNIFTY, BTC or ETH, …")]
    expiry: Annotated[
        date | None, Field(description="Leave out for the nearest that has not expired")
    ] = None
    strikes_each_side: Annotated[int, Field(ge=2, le=25)] = 10


@_tool(
    "option_chain",
    "Reading option prices",
    """The options of one expiry around the current price, with contract ids and lot size. For
    Indian indices also open interest, how it changed today, implied volatility and delta; for
    crypto only prices. Indian figures are saved every 3 minutes while the market is open:
    `prices_at` says when. Do not read more into open interest than it shows.""",
    _Chain,
)
def _option_chain(desk_: Desk, given: _Chain) -> Any:
    name = given.underlying.strip().upper()
    crypto = name in (Underlying.BTC, Underlying.ETH)
    expiries = _expiries(desk_, name, crypto)
    if not expiries:
        raise Unusable(f"There are no listed options on {name}")
    expiry = given.expiry or expiries[0]
    if expiry not in expiries:
        nearest = ", ".join(str(item) for item in expiries[:8])
        raise Unusable(f"{name} has no options for {expiry}. The next ones are {nearest}")
    found = (
        _crypto_chain(desk_, Underlying(name), expiry)
        if crypto
        else _india_chain(desk_, name, expiry)
    )
    spot, rows = found["price_of_underlying"], found.pop("rows")
    strikes = sorted({row["strike"] for row in rows}, key=lambda strike: abs(strike - spot))
    near = set(strikes[: 2 * given.strikes_each_side])
    by_strike: dict[float, dict[str, Any]] = {strike: {"strike": strike} for strike in sorted(near)}
    for row in rows:
        if row["strike"] in near:
            side = "call" if row.pop("type") == "CE" else "put"
            by_strike[row.pop("strike")][side] = row
    return {
        "underlying": name,
        "expiry": expiry,
        "days_left": (expiry - desk_.today).days,
        "other_expiries": [item for item in expiries if item != expiry][:8],
        **found,
        "strikes": list(by_strike.values()),
    }


def _expiries(desk_: Desk, name: str, crypto: bool) -> list[date]:
    return [
        expiry
        for expiry in desk_.session.scalars(
            select(Instrument.expiry)
            .where(
                Instrument.market == (Market.CRYPTO if crypto else Market.INDIA),
                Instrument.underlying == name,
                Instrument.kind == Kind.OPTION,
                Instrument.is_active,
                Instrument.expires_at > desk_.now,
            )
            .distinct()
            .order_by(Instrument.expiry)
        )
        if expiry is not None
    ]


def _india_chain(desk_: Desk, name: str, expiry: date) -> dict[str, Any]:
    db = desk_.session
    ours = select(Instrument.id).where(
        Instrument.market == Market.INDIA,
        Instrument.underlying == name,
        Instrument.kind == Kind.OPTION,
        Instrument.expiry == expiry,
    )
    since = desk_.now - timedelta(days=5)
    times = select(func.max(OptionSnapshot.ts)).where(
        OptionSnapshot.instrument_id.in_(ours), OptionSnapshot.ts > since
    )
    latest = db.scalar(times)
    if latest is None:
        raise Unusable(
            f"No option prices are saved for {name} {expiry}. They are saved for the main indices"
            " and their two nearest expiries. Use `find_contracts` for the contract ids"
        )
    start = datetime.combine(latest.astimezone(IST).date(), datetime.min.time(), IST)
    first = db.scalar(
        select(func.min(OptionSnapshot.ts)).where(
            OptionSnapshot.instrument_id.in_(ours), OptionSnapshot.ts >= start
        )
    )
    opening: dict[int, int | None] = dict(
        db.execute(
            select(OptionSnapshot.instrument_id, OptionSnapshot.oi).where(
                OptionSnapshot.instrument_id.in_(ours), OptionSnapshot.ts == first
            )
        )
        .tuples()
        .all()
    )
    rows = db.execute(
        select(OptionSnapshot, Instrument, ContractSpec.lot_size)
        .join(Instrument, Instrument.id == OptionSnapshot.instrument_id)
        .outerjoin(
            ContractSpec,
            (ContractSpec.instrument_id == Instrument.id) & ContractSpec.valid_to.is_(None),
        )
        .where(OptionSnapshot.instrument_id.in_(ours), OptionSnapshot.ts == latest)
    ).tuples()
    options = []
    lot, spot = None, None
    for snap, item, lot_size in rows:
        lot, spot = lot_size or lot, snap.spot or spot
        before = opening.get(item.id)
        options.append(
            {
                "contract_id": item.id,
                "strike": float(item.strike or 0),
                "type": item.option_type,
                "price": snap.ltp,
                "bid": snap.bid,
                "ask": snap.ask,
                "open_interest": snap.oi,
                "open_interest_change_today": None
                if snap.oi is None or before is None
                else snap.oi - before,
                "implied_volatility": snap.iv,
                "delta": snap.delta,
            }
        )
    if spot is None:
        raise Unusable(f"The price of {name} is missing from the saved option prices")
    return {
        "price_of_underlying": float(spot),
        "prices_at": latest,
        "lot_size": lot,
        "open_interest": _open_interest(options),
        "rows": options,
    }


def _open_interest(options: Sequence[dict[str, Any]]) -> dict[str, Any]:
    sums: dict[str, int] = {}
    highest: dict[str, float] = {}
    for kind, name in (("CE", "calls"), ("PE", "puts")):
        own = [row for row in options if row["type"] == kind and row["open_interest"]]
        sums[name] = sum(row["open_interest"] for row in own)
        if own:
            highest[name] = max(own, key=lambda row: row["open_interest"])["strike"]
    return {
        "all_calls": sums["calls"],
        "all_puts": sums["puts"],
        "puts_per_call": sums["puts"] / sums["calls"] if sums["calls"] else None,
        "strike_with_most_calls": highest.get("calls"),
        "strike_with_most_puts": highest.get("puts"),
    }


def _crypto_chain(desk_: Desk, underlying: Underlying, expiry: date) -> dict[str, Any]:
    chain = desk_.prices.delta_options.chain(underlying, expiry)
    prices = desk_.prices.delta_options.prices(chain.options)
    ids = dict(
        desk_.session.execute(
            select(BrokerSymbol.symbol, BrokerSymbol.instrument_id).where(
                BrokerSymbol.broker == Broker.DELTA,
                BrokerSymbol.symbol.in_([option.symbol for option in chain.options]),
            )
        )
        .tuples()
        .all()
    )
    return {
        "price_of_underlying": chain.spot,
        "prices_at": desk_.now,
        "lot_size": 1,
        "rows": [
            {
                "contract_id": ids[option.symbol],
                "strike": option.strike,
                "type": option.kind,
                "price": prices.get(option.symbol),
            }
            for option in chain.options
            if option.symbol in ids
        ],
    }


class _Interest(_Input):
    underlying: Underlying
    strategy: Annotated[
        Literal["wall", "flow", "rsi"],
        Field(description="wall: OI wall break. flow: OI flow. rsi: OI puts minus calls, with RSI"),
    ] = "wall"


@_tool(
    "open_interest",
    "Reading open interest",
    """What open interest of the nearest expiry says today, as the Open interest page shows it:
    the score from -100 (down) to 100 (up) with its reasons, the conditions for a trade and
    which of them fail, the strikes with the most open interest, put-call ratio, max pain, and
    whether the signal of the strategy came today. `fires` true means that all conditions hold
    now. The score is a rule and not a probability. That a rise in open interest means somebody
    is selling the option is an assumption. Say how the strategy did in tests, from `tests`,
    before you say anything about how good a signal is.""",
    _Interest,
)
def _interest(desk_: Desk, given: _Interest) -> Any:
    underlying, book = given.underlying, desk_.prices.interest
    strategy = next(
        item
        for _, _, item in templates(underlying)
        if item.signal and item.signal.setup == given.strategy
    )
    rule = strategy.signal
    assert rule is not None
    try:
        expiries = book.expiries(underlying, desk_.now)
        flow = book.flow(underlying, expiries[0], desk_.now) if expiries else None
    except (HistoryError, TimeoutError) as exc:
        raise Unusable(str(exc) or "Delta takes too long to answer") from None
    if flow is None:
        raise Unusable(why_missing(underlying))
    start = strategy.enter_at.hour * 60 + strategy.enter_at.minute
    now = oi_view.moment(flow, len(flow) - 1, rule, start)
    del now["rows"], now["minute"]
    until = rule.until.hour * 60 + rule.until.minute
    came = oi_signal.first_signal(flow, rule, start, until)
    return {
        "underlying": underlying,
        "expiry": flow.expiry,
        "looks_for_a_trade": f"{strategy.enter_at:%H:%M} to {rule.until:%H:%M}",
        **now,
        "signal_today": None
        if came is None
        else {
            "at": f"{came.minute // 60:02}:{came.minute % 60:02}",
            "direction": came.direction,
            "score": came.score,
            "price_then": came.spot,
        },
    }


# Arithmetic


class _Sum(_Input):
    expression: Annotated[
        str,
        Field(max_length=300, description="Such as (23710.5 - 23480) / 23480 * 100"),
    ]


_OPERATORS: dict[type[ast.AST], Callable[..., float]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}


@_tool(
    "calculate",
    "Calculating",
    "Works out a sum with + - * / and brackets. Use it for every figure no look-up gives.",
    _Sum,
)
def _calculate(_: Desk, given: _Sum) -> Any:
    try:
        result = _worked_out(ast.parse(given.expression, mode="eval").body)
    except (SyntaxError, ValueError, RecursionError):
        raise Unusable("Only numbers, + - * / and brackets work here") from None
    except (ZeroDivisionError, OverflowError):
        raise Unusable("This has no result") from None
    if not isfinite(result):
        raise Unusable("This has no result")
    return {"result": result}


def _worked_out(node: ast.expr) -> float:
    match node:
        case ast.Constant(value=int() | float() as value) if not isinstance(value, bool):
            return float(value)
        case ast.BinOp(left=left, op=op, right=right) if type(op) in _OPERATORS:
            return _OPERATORS[type(op)](_worked_out(left), _worked_out(right))
        case ast.UnaryOp(op=op, operand=operand) if type(op) in _OPERATORS:
            return _OPERATORS[type(op)](_worked_out(operand))
    raise ValueError


# Drafts


class _Leg(_Input):
    contract_id: Annotated[int, Field(description="From `option_chain` or `find_contracts`")]
    side: Literal["buy", "sell"]
    lots: Annotated[
        int, Field(ge=1, le=100_000, description="Shares have a lot size of 1, so lots are shares")
    ]


class _OrderDraft(_Input):
    account_id: int
    name: Annotated[
        str, Field(min_length=1, max_length=120, description="Short, such as 'Nifty iron condor'")
    ]
    legs: Annotated[list[_Leg], Field(min_length=1, max_length=8)]
    stop_loss: Annotated[
        float | None,
        Field(gt=0, description="Close the trade at this loss, in the account's currency"),
    ] = None
    limit_price: Annotated[
        float | None, Field(gt=0, description="Only for a single leg. Leave out to trade now")
    ] = None


@_tool(
    "draft_order",
    "Preparing the draft and running the risk checks",
    """Writes a draft of a new trade with up to 8 contracts, and runs the platform's risk checks
    on it. It places nothing: the user sees the draft below your answer and can open it in the
    order form. Returns the checks, the margin, the most it can lose (`worst`), and what a market
    move of up to 5% could do to the whole account before and after.""",
    _OrderDraft,
)
def _draft_order(desk_: Desk, given: _OrderDraft) -> Any:
    db = desk_.session
    account = _account(desk_, given.account_id)
    if not account.is_active:
        raise Unusable(f"{account.name} is switched off")
    known = contracts.load(db, [leg.contract_id for leg in given.legs], desk_.now)
    if missing := [leg.contract_id for leg in given.legs if leg.contract_id not in known]:
        raise Unusable(f"There is no contract {missing[0]}. Look the contracts up first")
    limit = None if given.limit_price is None else Decimal(str(given.limit_price))
    stop = None if given.stop_loss is None else Decimal(str(given.stop_loss))
    order = desk.OrderIn(
        account_id=account.id,
        name=given.name,
        legs=[
            desk.LegIn(
                instrument_id=leg.contract_id,
                side=leg.side,
                quantity=leg.lots * known[leg.contract_id].lot,
                limit_price=limit,
            )
            for leg in given.legs
        ],
        stop_loss=stop,
    )
    checked = desk.check_order(db, order, desk_.prices.venue(account))
    preview = {
        "account": account.name,
        "is_live": account.is_live,
        "currency": account.currency,
        "legs": [
            {
                "contract": known[leg.contract_id].key,
                "side": leg.side,
                "lots": leg.lots,
                "price": checked.prices.get(leg.contract_id),
            }
            for leg in given.legs
        ],
        **checked.model_dump(exclude={"prices", "checks"}),
        "failed": [
            f"{check.name}: {check.detail}" for check in checked.checks if check.result == "fail"
        ],
    }
    number = _keep(
        desk_,
        Draft(
            "order",
            {
                "account_id": account.id,
                "name": given.name,
                "stop_loss": stop,
                "limit_price": limit,
                "legs": [leg.model_dump() for leg in given.legs],
            },
            preview,
        ),
    )
    return {"draft": number, "placed": False, **preview, "checks": checked.checks}


def _keep(desk_: Desk, draft: Draft) -> int:
    """A corrected draft replaces the one with the same name."""
    names = [item.body["name"] for item in desk_.drafts]
    draft.body = to_jsonable_python(draft.body)
    draft.preview = to_jsonable_python(draft.preview)
    if draft.body["name"] in names:
        place = names.index(draft.body["name"])
        desk_.drafts[place] = draft
        return place + 1
    if len(desk_.drafts) >= _MOST_DRAFTS:
        raise Unusable(f"One answer can have at most {_MOST_DRAFTS} drafts")
    desk_.drafts.append(draft)
    return len(desk_.drafts)


@_tool(
    "scan_filters",
    "Reading the scanner's filters",
    "The filters a stock scan can use: key, unit, settings with their range, and bar lengths.",
    _Nothing,
)
def _scan_filters(_: Desk, __: _Nothing) -> Any:
    return shares.filters()


class _ScanDraft(_Input):
    name: Annotated[str, Field(min_length=1, max_length=80)]
    shares: Annotated[
        Literal["nse", "fno", "watchlist"],
        Field(description="All NSE shares, those with futures, or the user's watchlist"),
    ] = "nse"
    match: Literal["all", "any"] = "all"
    rules: Annotated[list[Rule], Field(min_length=1, max_length=20)]


@_tool(
    "draft_scan",
    "Preparing the scan",
    """Writes a draft of a stock scan. It saves nothing: the user can open it in the scanner, try
    it and save it. Compare a filter (`left`) with a `value`, or with another filter (`right`)
    times `times`. Percentages are written as 5 for 5%.""",
    _ScanDraft,
)
def _draft_scan(desk_: Desk, given: _ScanDraft) -> Any:
    try:
        definition = Definition(
            shares=given.shares, rules=Group(match=given.match, items=list(given.rules))
        )
    except ValidationError as exc:
        raise Unusable(_problems(exc)) from None
    rules = [_rule_text(rule) for rule in definition.all_rules()]
    number = _keep(
        desk_,
        Draft(
            "scan",
            {"name": given.name, "definition": definition.model_dump(mode="json")},
            {"shares": given.shares, "match": given.match, "rules": rules},
        ),
    )
    return {"draft": number, "saved": False, "rules": rules}


def _rule_text(rule: Rule) -> str:
    said = rule.compare.replace("_", " ")
    if rule.value is not None:
        return f"{rule.left.label} {said} {rule.value:g}"
    if rule.right is not None:
        times = f" × {rule.times:g}" if rule.times != 1 else ""
        return f"{rule.left.label} {said} {rule.right.label}{times}"
    return f"{rule.left.label} {said}"


def open_desk(engine: Engine, prices: Prices, now: datetime) -> Desk:
    reader = read_only(engine)
    return Desk(reader, Session(reader), prices, now)
