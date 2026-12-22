import csv
import io
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from trading.api.deps import Db
from trading.core.config import IST
from trading.orders.models import Account, RiskSnapshot
from trading.risk import history, report
from trading.risk.models import ExposureSnapshot, UnderlyingCloses

router = APIRouter(prefix="/risk", tags=["risk"])


class ScopeOut(BaseModel):
    """One account, or several that can be added up."""

    id: str
    name: str
    is_live: bool


class WorstOut(BaseModel):
    result: float
    move: int
    volatility_change: int


class ValueAtRiskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    days: int
    first: date
    last: date
    loss_95: float
    loss_99: float
    beyond_95: float
    worst: float
    worst_day: date


class GreeksOut(BaseModel):
    delta: float
    gamma: float
    theta: float
    vega: float


class UnderlyingOut(GreeksOut):
    name: str
    price: float | None
    grid: list[list[float]]
    worst: WorstOut
    gross: float
    unrealised: float


class ExpiryOut(GreeksOut):
    underlying: str
    expiry: date
    days: int
    gross: float


class AccountOut(BaseModel):
    name: str
    kind: str
    equity: float
    day_pnl: float
    margin: float
    broker_funds: float | None  # what the broker says is still free
    worst: WorstOut


class HoldingOut(GreeksOut):
    account_id: int
    trade_id: int
    trade: str
    instrument: str
    quantity: float
    price: float
    volatility: float | None


class LimitOut(BaseModel):
    account_id: int
    account: str
    name: str
    used: float
    limit: float
    is_percent: bool
    share: float


class StopsOut(BaseModel):
    total: float
    trades: int
    without: list[str]


class LiveOut(GreeksOut):
    at: datetime
    currency: str
    equity: float
    day_pnl: float
    unrealised: float
    margin: float
    gross: float
    positions: int
    moves: list[int]
    volatility_changes: list[int]
    grid: list[list[float]]  # by volatility change, then by market move
    worst: WorstOut
    value_at_risk: ValueAtRiskOut | None
    no_value_at_risk: str | None
    underlyings: list[UnderlyingOut]
    accounts: list[AccountOut]
    expiries: list[ExpiryOut]
    holdings: list[HoldingOut]
    limits: list[LimitOut]
    stops: StopsOut
    warnings: list[str]


class RiskOut(BaseModel):
    scopes: list[ScopeOut]
    scope: str | None
    report: LiveOut | None


_GROUPS = {
    "india-real": "All Indian accounts, real money",
    "india-practice": "All Indian paper accounts",
    "crypto-real": "All crypto accounts, real money",
    "crypto-practice": "All crypto practice accounts",
}


def _scopes(db: Session) -> dict[str, tuple[ScopeOut, list[Account]]]:
    accounts = db.scalars(select(Account).where(Account.is_active).order_by(Account.id)).all()
    # Real money comes first, because it is what most needs watching.
    found = {}
    for name, members in sorted(
        report.by_market(accounts).items(), key=lambda pair: list(_GROUPS).index(pair[0])
    ):
        is_live = members[0].is_live
        if len(members) > 1:
            found[name] = (ScopeOut(id=name, name=_GROUPS[name], is_live=is_live), members)
        for account in members:
            scope = ScopeOut(id=str(account.id), name=account.name, is_live=is_live)
            found[scope.id] = (scope, [account])
    return found


def _members(db: Session, wanted: str | None) -> tuple[list[ScopeOut], str | None, list[Account]]:
    scopes = _scopes(db)
    if wanted is None:
        wanted = next(
            (key for key, (scope, _) in scopes.items() if scope.is_live), next(iter(scopes), None)
        )
    if wanted is not None and wanted not in scopes:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such account, or it is switched off")
    members = scopes[wanted][1] if wanted is not None else []
    return [scope for scope, _ in scopes.values()], wanted, members


@router.get("")
def live(db: Db, scope: str | None = None) -> RiskOut:
    scopes, chosen, members = _members(db, scope)
    if not members:
        return RiskOut(scopes=scopes, scope=None, report=None)
    now = datetime.now(UTC)
    return RiskOut(
        scopes=scopes,
        scope=chosen,
        report=LiveOut.model_validate(report.live(db, members, now), from_attributes=True),
    )


class CoursePoint(BaseModel):
    at: datetime
    value: float


class CourseOut(BaseModel):
    """How today went, every 3 minutes."""

    day_pnl: list[CoursePoint]
    worst: list[CoursePoint]


@router.get("/course")
def course(db: Db, scope: str) -> CourseOut:
    ids = [account.id for account in _members(db, scope)[2]]
    start, _ = history.bounds(datetime.now(IST).date())
    results = db.execute(
        select(RiskSnapshot.at, func.sum(RiskSnapshot.day_pnl))
        .where(
            RiskSnapshot.account_id.in_(ids), RiskSnapshot.strategy == "", RiskSnapshot.at >= start
        )
        .group_by(RiskSnapshot.at)
        .order_by(RiskSnapshot.at)
    ).tuples()
    # Accounts can be at their worst for different moves, so this sum is never too low.
    lowest = db.execute(
        select(ExposureSnapshot.at, func.sum(ExposureSnapshot.worst))
        .where(ExposureSnapshot.account_id.in_(ids), ExposureSnapshot.at >= start)
        .group_by(ExposureSnapshot.at)
        .order_by(ExposureSnapshot.at)
    ).tuples()
    return CourseOut(
        day_pnl=[CoursePoint(at=at, value=float(value)) for at, value in results],
        worst=[CoursePoint(at=at, value=float(value)) for at, value in lowest],
    )


# Days that are over


class AmountOut(BaseModel):
    name: str
    net: Decimal
    charges: Decimal


class RefusedOut(BaseModel):
    at: datetime
    trade: str
    reason: str


class EndedOut(BaseModel):
    id: int
    name: str
    strategy: str
    opened_at: datetime
    closed_at: datetime
    net: Decimal
    charges: Decimal


class HeldOut(BaseModel):
    trade: str
    instrument: str
    quantity: Decimal


class StoppedOut(BaseModel):
    at: datetime
    reason: str
    by: str


class DayOut(BaseModel):
    day: date
    account_id: int
    account: str
    currency: str
    is_live: bool
    matched_at: datetime | None
    is_recorded: bool
    is_estimate: bool
    opening_equity: Decimal
    closing_equity: Decimal
    net: Decimal
    charges: Decimal
    gross: Decimal
    lowest: Decimal
    highest: Decimal
    most_margin: Decimal
    worst_exposure: Decimal | None
    most_at_risk: Decimal | None
    course: list[CoursePoint]
    strategies: list[AmountOut]
    fills: int
    bought: Decimal
    sold: Decimal
    fill_charges: Decimal
    orders: int
    orders_filled: int
    stops_reached: int
    refused: list[RefusedOut]
    slippage: Decimal
    trades: list[EndedOut]
    held: list[HeldOut]
    stops: list[StoppedOut]


def _account(db: Session, account_id: int) -> Account:
    account = db.get(Account, account_id)
    if account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such account")
    return account


@router.get("/accounts/{account_id}/days/{day}")
def day_report(db: Db, account_id: int, day: date) -> DayOut:
    return DayOut.model_validate(history.day(db, _account(db, account_id), day, datetime.now(UTC)))


@router.get("/accounts/{account_id}/days/{day}/fills.csv")
def fills_csv(db: Db, account_id: int, day: date) -> Response:
    """Everything that traded, to compare with the broker's contract note."""
    account = _account(db, account_id)
    text = io.StringIO()
    writer = csv.writer(text)
    writer.writerow(
        ["time_ist", "contract", "side", "quantity", "price", "value", "charges", "how",
         "broker_order_id", "trade", "strategy"]
    )  # fmt: skip
    for fill in history.day_fills(db, account_id, day):
        writer.writerow(
            [
                f"{fill.at.astimezone(IST):%Y-%m-%d %H:%M:%S}",
                fill.instrument,
                fill.side,
                *(f"{amount.normalize():f}" for amount in (fill.quantity, fill.price)),
                f"{fill.value:.2f}",
                f"{fill.fee:.2f}",
                fill.source,
                fill.order_id or "",
                _plain(fill.trade),
                fill.strategy,
            ]
        )
    return Response(
        text.getvalue(),
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="fills-{account.id}-{day}.csv"',
        },
    )


def _plain(name: str) -> str:
    """A name that a spreadsheet would run as a formula is kept as text."""
    return f"'{name}" if name[:1] in ("=", "+", "-", "@") else name


class ResultOut(BaseModel):
    day: date
    net: Decimal


class DayResultOut(ResultOut):
    charges: Decimal
    equity: Decimal


class SummaryOut(BaseModel):
    net: Decimal
    charges: Decimal
    return_pct: float | None
    days: int
    days_gained: int
    average_day: float
    best_day: ResultOut | None
    worst_day: ResultOut | None
    deepest_fall: float
    deepest_fall_pct: float
    fell_from: date | None
    fell_until: date | None
    sharpe: float | None


class MonthOut(BaseModel):
    month: str
    net: Decimal
    days: int


class TradeFiguresOut(BaseModel):
    count: int
    gained: int
    average_gain: float | None
    average_loss: float | None
    profit_factor: float | None


class StrategyOut(TradeFiguresOut):
    name: str
    net: Decimal
    charges: Decimal


class PeriodOut(BaseModel):
    currency: str
    capital: Decimal
    days: list[DayResultOut]
    summary: SummaryOut | None
    months: list[MonthOut]
    strategies: list[StrategyOut]
    trades: TradeFiguresOut


@router.get("/accounts/{account_id}/history")
def past(db: Db, account_id: int, days: Annotated[int, Query(ge=1, le=3660)] = 90) -> PeriodOut:
    now = datetime.now(IST)
    today, account = now.date(), _account(db, account_id)
    return PeriodOut.model_validate(
        history.period(db, account, today - timedelta(days=days - 1), today, now)
    )


class ClosesOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    underlying: str
    tried_at: datetime
    error: str | None


@router.get("/past-prices")
def past_prices(db: Db) -> list[ClosesOut]:
    """Where past prices could not be fetched, and why."""
    rows = db.scalars(select(UnderlyingCloses).where(UnderlyingCloses.error.is_not(None)))
    return [ClosesOut.model_validate(row) for row in rows]
