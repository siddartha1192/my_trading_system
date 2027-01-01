"""Strategies that trade by themselves."""

import re
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from trading.api.deps import CurrentUser, Db
from trading.api.trading import CheckOut, brokers
from trading.autorun import plan
from trading.autorun.models import DONE, UNFINISHED, AutoDay, AutoLeg, AutoRun
from trading.autorun.plan import UnknownContract
from trading.autorun.prices import LivePrices, NoPrices, Prices
from trading.autorun.runner import REASONS
from trading.backtest.definition import Strategy, Underlying
from trading.backtest.models import SavedStrategy
from trading.backtest.rules import Missing
from trading.core.audit import record
from trading.core.db import get_engine
from trading.orders import risk
from trading.orders.ledger import summarise
from trading.orders.models import Account, AccountKind, RiskLimits, Trade
from trading.orders.requests import BadRequest, request_exit
from trading.orders.service import Brokers

router = APIRouter(prefix="/autoruns", tags=["autoruns"])

_SILENT_AFTER = 60  # seconds
_NONE_YET = (0, 0, Decimal(0))  # trades, those that made money, and the result
_PAGE = 60


def live_prices() -> Iterator[Prices]:
    with httpx.Client() as client:
        yield Prices(get_engine(), client)


class LegOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    leg: int
    symbol: str
    side: str
    kind: str
    strike: float
    expiry: date
    lots: int
    state: str
    opened_at: datetime | None
    opened_price: float | None
    stop: float | None
    target: float | None
    last: float | None
    closed_at: datetime | None
    closed_price: float | None
    reason: str | None
    fees: float
    net: float
    waits: bool


class DayOut(BaseModel):
    id: int
    day: date
    state: str
    reason: str | None
    entered_at: datetime | None
    exited_at: datetime | None
    ends_at: datetime | None
    stop: float | None
    target: float | None
    worst: float
    net: Decimal
    fees: Decimal
    legs: list[LegOut]
    comparison: dict[str, Any] | None
    signal: dict[str, Any] | None  # the open interest behind it


class RunOut(BaseModel):
    id: int
    strategy_id: int
    account_id: int
    account: str
    is_live: bool  # it trades real money
    signal_id: int | None  # the TradingView signal that started it
    currency: str
    name: str
    underlying: str
    enter_at: str
    enter_until: str | None  # it waits for a signal between the two
    days_before: int | None  # it trades each monthly expiry once, this many days ahead
    is_on: bool
    is_running: bool  # the process that trades it is alive
    is_outdated: bool  # the strategy was edited after this was started
    problem: str | None
    max_loss: Decimal
    slippage_pct: float
    started_at: datetime
    stopped_at: datetime | None
    trades: int
    won: int
    net: Decimal
    today: DayOut | None  # the trade that is open, or else the latest day


class FullRunOut(RunOut):
    definition: dict[str, Any]
    days: list[DayOut]


class StartIn(BaseModel):
    strategy_id: int
    account_id: int
    max_loss: Annotated[Decimal, Field(gt=0, le=1_000_000_000, decimal_places=2)]
    slippage_pct: Annotated[float, Field(ge=0, le=25, allow_inf_nan=False)] = 1.0
    real_money: bool = False  # the user knows that this account trades it


class StopIn(BaseModel):
    close: bool = False  # also close the trade that is open


class PlannedLeg(BaseModel):
    symbol: str
    side: str
    lots: int
    price: Decimal | None


class PlanOut(BaseModel):
    ok: bool
    problem: str | None  # why no contracts could be chosen
    spot: float | None = None
    days_to_expiry: int | None = None
    legs: list[PlannedLeg] = []
    checks: list[CheckOut] = []


def _day_out(day: AutoDay, legs: list[AutoLeg]) -> DayOut:
    out = [
        LegOut(
            leg=leg.leg,
            symbol=leg.symbol,
            side=leg.side,
            kind=leg.kind,
            strike=leg.strike,
            expiry=leg.expiry,
            lots=leg.lots,
            state=leg.state,
            opened_at=leg.opened_at,
            opened_price=leg.opened_price,
            stop=leg.stop,
            target=leg.target,
            last=leg.last,
            closed_at=leg.closed_at,
            closed_price=leg.closed_price,
            reason=REASONS.get(leg.reason, leg.reason) if leg.reason else None,
            fees=leg.fees,
            net=leg.result,
            waits=leg.waits,
        )
        for leg in legs
    ]
    return DayOut(
        id=day.id,
        day=day.day,
        state=day.state,
        reason=REASONS.get(day.reason, day.reason) if day.reason else None,
        entered_at=day.entered_at,
        exited_at=day.exited_at,
        ends_at=max((leg.ends_at for leg in legs), default=None),
        stop=day.stop,
        target=day.target,
        worst=day.worst,
        net=day.net if day.net is not None else Decimal(str(sum(leg.net for leg in out))),
        fees=day.fees if day.fees is not None else Decimal(str(sum(leg.fees for leg in out))),
        legs=out,
        comparison=day.comparison,
        signal=day.signal,
    )


def _days(db: Session, days: list[AutoDay]) -> list[DayOut]:
    legs: dict[int, list[AutoLeg]] = {day.id: [] for day in days}
    for leg in db.scalars(
        select(AutoLeg).where(AutoLeg.day_id.in_(legs)).order_by(AutoLeg.leg, AutoLeg.id)
    ):
        legs[leg.day_id].append(leg)
    return [_day_out(day, legs[day.id]) for day in days]


def _describe(db: Session, runs: list[AutoRun]) -> list[RunOut]:
    now = datetime.now(UTC)
    ids = [run.id for run in runs]
    totals = {
        run_id: (count, won, net or Decimal(0))
        for run_id, count, won, net in db.execute(
            select(
                AutoDay.run_id,
                func.count(),
                func.count().filter(AutoDay.net > 0),
                func.sum(AutoDay.net),
            )
            .where(AutoDay.run_id.in_(ids), AutoDay.state == DONE)
            .group_by(AutoDay.run_id)
        ).tuples()
    }
    newest = db.scalars(
        select(AutoDay)
        .where(AutoDay.run_id.in_(ids))
        .distinct(AutoDay.run_id)
        .order_by(AutoDay.run_id, AutoDay.state.in_(UNFINISHED).desc(), AutoDay.id.desc())
    ).all()
    run_of = {day.id: day.run_id for day in newest}
    latest = {run_of[day.id]: day for day in _days(db, list(newest))}
    accounts = {account.id: account for account in db.scalars(select(Account))}
    definitions = {
        item.id: item.definition
        for item in db.scalars(
            select(SavedStrategy).where(SavedStrategy.id.in_([run.strategy_id for run in runs]))
        )
    }
    return [
        RunOut(
            id=run.id,
            strategy_id=run.strategy_id,
            account_id=run.account_id,
            account=accounts[run.account_id].name,
            is_live=accounts[run.account_id].is_live,
            signal_id=run.signal_id,
            currency=accounts[run.account_id].currency,
            name=run.name,
            underlying=run.definition["underlying"],
            enter_at=run.definition["enter_at"][:5],
            days_before=(run.definition.get("cycle") or {}).get("days_before"),
            enter_until=(run.definition.get("signal") or {}).get("until", "")[:5] or None,
            is_on=run.is_on,
            is_running=run.seen_at is not None
            and (now - run.seen_at).total_seconds() < _SILENT_AFTER,
            is_outdated=definitions[run.strategy_id] != run.definition,
            problem=run.problem,
            max_loss=run.max_loss,
            slippage_pct=run.slippage_pct,
            started_at=run.started_at,
            stopped_at=run.stopped_at,
            trades=totals.get(run.id, _NONE_YET)[0],
            won=totals.get(run.id, _NONE_YET)[1],
            net=totals.get(run.id, _NONE_YET)[2],
            today=latest.get(run.id),
        )
        for run in runs
    ]


@router.get("")
def list_runs(db: Db, strategy_id: int | None = None) -> list[RunOut]:
    """Those that an alert started are shown with their signal instead."""
    query = (
        select(AutoRun)
        .where(AutoRun.signal_id.is_(None))
        .order_by(AutoRun.is_on.desc(), AutoRun.id.desc())
        .limit(100)
    )
    if strategy_id is not None:
        query = query.where(AutoRun.strategy_id == strategy_id)
    return _describe(db, list(db.scalars(query)))


def _find(db: Session, run_id: int, *, lock: bool = False) -> AutoRun:
    run = db.get(AutoRun, run_id, with_for_update=lock)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such run")
    return run


@router.get("/{run_id}")
def show_run(db: Db, run_id: int) -> FullRunOut:
    run = _find(db, run_id)
    days = db.scalars(
        select(AutoDay).where(AutoDay.run_id == run.id).order_by(AutoDay.day.desc()).limit(_PAGE)
    ).all()
    return FullRunOut(
        **_describe(db, [run])[0].model_dump(),
        definition=run.definition,
        days=_days(db, list(days)),
    )


def _check(db: Session, body: StartIn) -> tuple[SavedStrategy, Strategy, Account]:
    """Refuse what could never trade, instead of letting every day be refused."""
    saved, account = db.get(SavedStrategy, body.strategy_id), db.get(Account, body.account_id)
    if saved is None or account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such strategy or account")
    strategy = Strategy.model_validate(saved.definition)
    problem = None
    limits = db.get_one(RiskLimits, account.id)
    allowed, _ = risk.trade_limit(summarise(db, account, datetime.now(UTC)).account, limits)
    if account.kind == AccountKind.DELTA_TESTNET:
        problem = "Prices on Delta's testnet are not real, so a strategy would mean nothing there"
    elif not account.is_active:
        problem = "This account is switched off"
    elif account.market != strategy.underlying.market:
        problem = f"This account cannot trade {strategy.underlying} options"
    elif _sells_uncovered(strategy) and not limits.allow_naked_options:
        problem = (
            "This strategy sells options without buying others to cover them, which"
            f" {account.name} does not allow. You can allow it in the account's limits"
        )
    elif body.max_loss > allowed * Decimal("1.01"):  # it moves a little with open trades
        problem = (
            f"{account.name} may lose at most {allowed:,.2f} {account.currency} per trade"
            " now. Enter that or less, or change the account's limits"
        )
    if problem:
        raise HTTPException(status.HTTP_409_CONFLICT, problem)
    return saved, strategy, account


def _sells_uncovered(strategy: Strategy) -> bool:
    """Certain cases only. The risk checks judge the contracts themselves at each entry."""
    return any(
        sum(
            leg.lots if leg.side == "buy" else -leg.lots
            for leg in strategy.legs
            if leg.option == option
        )
        < 0
        for option in ("CE", "PE")
    )


@router.post("/check")
def check(
    db: Db,
    body: StartIn,
    prices: Annotated[Prices, Depends(live_prices)],
    connect: Annotated[Brokers, Depends(brokers)],
) -> PlanOut:
    """Show what the strategy would trade at this moment, without placing anything."""
    saved, strategy, account = _check(db, body)
    return preview(
        db,
        strategy,
        account,
        prices(Underlying(strategy.underlying)),
        connect,
        tag=tag_for(db, saved.name, saved.id),
        name=saved.name,
        max_loss=body.max_loss,
    )


def preview(
    db: Session,
    strategy: Strategy,
    account: Account,
    source: LivePrices,
    connect: Brokers,
    *,
    tag: str,
    name: str,
    max_loss: Decimal,
) -> PlanOut:
    """What a strategy would trade at this moment, and what the risk checks say to it."""
    now = datetime.now(UTC)
    try:
        chosen = plan.make_plan(source, strategy, now)
        known = plan.find_contracts(db, strategy, chosen.choices, now)
        request = plan.make_request(
            strategy,
            chosen.choices,
            known,
            account_id=account.id,
            tag=tag,
            name=name,
            max_loss=plan.loss_limit(db, account.id, max_loss, now),
        )
        request.check()
    except UnknownContract as exc:
        return PlanOut(ok=False, problem=f"{exc} is not in the contract list yet")
    except (NoPrices, Missing, BadRequest) as exc:
        return PlanOut(ok=False, problem=str(exc))
    result = risk.assess(db, account, request, connect.make(account).venue, now)
    return PlanOut(
        ok=not result.failures,
        problem=None,
        spot=chosen.spot,
        days_to_expiry=chosen.days_to_expiry,
        legs=[
            PlannedLeg(
                symbol=choice.option.symbol,
                side=strategy.legs[choice.leg].side,
                lots=strategy.legs[choice.leg].lots,
                price=result.prices.get(known[choice.option.symbol].id),
            )
            for choice in chosen.choices
        ],
        checks=[CheckOut.model_validate(item) for item in result.checks],
    )


def clean_tag(name: str) -> str:
    return " ".join(re.sub(r"[^\w .-]+", " ", name).split())[:40].strip()


def tag_for(db: Session, name: str, strategy_id: int) -> str:
    """The strategy's name as the order engine, its loss limits and its halts know it."""
    tag = clean_tag(name) or f"strategy {strategy_id}"
    others = select(AutoRun.id).where(
        AutoRun.tag == tag, AutoRun.strategy_id != strategy_id, AutoRun.signal_id.is_(None)
    )
    if db.scalar(others.limit(1)) is None and tag not in ("manual", "outside"):
        return tag
    ending = f" {strategy_id}"
    return tag[: 40 - len(ending)] + ending


@router.post("", status_code=status.HTTP_201_CREATED)
def start(db: Db, user: CurrentUser, body: StartIn) -> dict[str, int]:
    saved, _, account = _check(db, body)
    if account.is_live and not body.real_money:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"{account.name} trades real money. Confirm that first"
        )
    run = AutoRun(
        strategy_id=saved.id,
        account_id=account.id,
        definition=saved.definition,
        name=saved.name,
        tag=tag_for(db, saved.name, saved.id),
        max_loss=body.max_loss,
        slippage_pct=body.slippage_pct,
        is_on=True,
        started_by=user.email,
        started_at=datetime.now(UTC),
    )
    account_name = account.name
    db.add(run)
    try:
        db.flush()
    except IntegrityError:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"It is already running on {account_name}"
        ) from None
    record(db, user.email, "autorun.started", id=run.id, name=run.name, account=account.id)
    db.commit()
    return {"id": run.id}


@router.post("/{run_id}/stop", status_code=status.HTTP_204_NO_CONTENT)
def stop(db: Db, user: CurrentUser, run_id: int, body: StopIn) -> None:
    """No new trades. One that is open goes on by its rules, unless it is to be closed."""
    run, now = _find(db, run_id, lock=True), datetime.now(UTC)
    if run.is_on:
        run.is_on, run.stopped_at, run.problem = False, now, None
        record(db, user.email, "autorun.stopped", id=run.id, name=run.name, close=body.close)
    if body.close:
        for trade in db.scalars(
            select(Trade)
            .join(AutoDay, AutoDay.trade_id == Trade.id)
            .where(
                AutoDay.run_id == run.id,
                AutoDay.state.in_(UNFINISHED),
                Trade.closed_at.is_(None),
            )
        ).all():
            request_exit(
                db, trade, source="dashboard", by=user.email, note="Strategy stopped", now=now
            )
    db.commit()
