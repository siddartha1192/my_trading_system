from collections import defaultdict
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from trading.api.deps import CurrentUser, Db
from trading.copilot.models import CopilotDraft
from trading.core.audit import record
from trading.core.crypto import encrypt
from trading.core.db import get_engine
from trading.instruments.models import Instrument, Market
from trading.orders import contracts, risk
from trading.orders.broker import BrokerDown, NoPrice, Venue
from trading.orders.ledger import summarise, unrealised
from trading.orders.models import (
    ACTIVE_GROUPS,
    LIVE_KINDS,
    LOGIN_KINDS,
    Account,
    AccountKind,
    AccountProblem,
    Halt,
    Order,
    OrderEvent,
    OrderGroup,
    OrderLeg,
    Position,
    Purpose,
    RiskLimits,
    Trade,
)
from trading.orders.requests import (
    BadRequest,
    EntryRequest,
    LegRequest,
    add_account,
    add_event,
    halt,
    request_entry,
    request_exit,
)
from trading.orders.service import Brokers
from trading.risk import report
from trading.risk.exposure import Worst

router = APIRouter(tags=["trading"])

_WORKER_SILENT_AFTER = timedelta(seconds=60)
_WITH_KEYS = (AccountKind.DELTA_TESTNET, AccountKind.DELTA_LIVE)

Money = Annotated[Decimal, Field(gt=0, max_digits=20, decimal_places=8)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
Strategy = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=40, pattern=r"^[\w .-]+$"),
]


def brokers() -> Iterator[Brokers]:
    with httpx.Client() as client:
        yield Brokers(get_engine(), client)


class LimitsOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    risk_per_trade_pct: Decimal
    strategy_day_loss_pct: Decimal
    day_loss_pct: Decimal
    drawdown_halve_pct: Decimal
    drawdown_stop_pct: Decimal
    margin_used_pct: Decimal
    max_slippage_pct: Decimal
    max_entries_per_minute: int
    allow_naked_options: bool
    max_lots: int | None


Share = Annotated[Decimal, Field(gt=0, le=100, decimal_places=3)]


class LimitsIn(BaseModel):
    risk_per_trade_pct: Share
    strategy_day_loss_pct: Share
    day_loss_pct: Share
    drawdown_halve_pct: Share
    drawdown_stop_pct: Share
    margin_used_pct: Share
    max_slippage_pct: Annotated[Decimal, Field(gt=0, le=20, decimal_places=3)]
    max_entries_per_minute: Annotated[int, Field(ge=1, le=100)]
    allow_naked_options: bool
    max_lots: Annotated[int, Field(ge=1, le=10_000)] | None = None


class ProblemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    message: str
    since: datetime
    accept_broker: bool


class AccountOut(BaseModel):
    id: int
    name: str
    kind: AccountKind
    market: Market
    currency: str
    capital: Decimal
    is_active: bool
    is_live: bool  # it trades real money
    worker_running: bool
    matched_at: datetime | None
    broker_funds: Decimal | None
    problems: list[ProblemOut]
    limits: LimitsOut
    equity: Decimal
    day_pnl: Decimal
    pnl: Decimal
    fees: Decimal
    margin: Decimal
    drawdown_pct: Decimal
    is_stale: bool


class AccountIn(BaseModel):
    name: Name
    kind: AccountKind
    market: Market
    capital: Annotated[Decimal, Field(ge=100, le=1_000_000_000, decimal_places=2)]
    api_key: SecretStr | None = None
    api_secret: SecretStr | None = None


class AccountChange(BaseModel):
    capital: Annotated[Decimal, Field(ge=100, le=1_000_000_000, decimal_places=2)] | None = None
    limits: LimitsIn | None = None
    is_active: bool | None = None
    # The account's name, typed by the user, before it may trade real money.
    confirm: Annotated[str, StringConstraints(max_length=60)] | None = None
    api_key: SecretStr | None = None
    api_secret: SecretStr | None = None


def _account(db: Session, account_id: int) -> Account:
    account = db.get(Account, account_id)
    if account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such account")
    return account


def _describe(db: Session, account: Account, now: datetime) -> AccountOut:
    figures = summarise(db, account, now).account
    problems = db.scalars(
        select(AccountProblem)
        .where(AccountProblem.account_id == account.id)
        .order_by(AccountProblem.since)
    )
    seen = account.worker_seen_at
    return AccountOut(
        id=account.id,
        name=account.name,
        kind=AccountKind(account.kind),
        market=Market(account.market),
        currency=account.currency,
        capital=account.capital,
        is_active=account.is_active,
        is_live=account.is_live,
        worker_running=seen is not None and now - seen < _WORKER_SILENT_AFTER,
        matched_at=account.matched_at,
        broker_funds=account.broker_funds,
        problems=[ProblemOut.model_validate(problem) for problem in problems],
        limits=LimitsOut.model_validate(db.get_one(RiskLimits, account.id)),
        equity=figures.equity,
        day_pnl=figures.day_pnl,
        pnl=figures.pnl,
        fees=figures.fees,
        margin=figures.margin,
        drawdown_pct=figures.drawdown_pct,
        is_stale=figures.is_stale,
    )


@router.get("/accounts")
def accounts(db: Db) -> list[AccountOut]:
    now = datetime.now(UTC)
    rows = db.scalars(select(Account).order_by(Account.is_active.desc(), Account.id)).all()
    return [_describe(db, account, now) for account in rows]


def _set_keys(account: Account, key: SecretStr | None, secret: SecretStr | None) -> None:
    key_text = key.get_secret_value().strip() if key else ""
    secret_text = secret.get_secret_value().strip() if secret else ""
    if not key_text or not secret_text:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Enter both the API key and the secret")
    account.api_key_encrypted = encrypt(key_text, context=f"{account.kind}:key")
    account.api_secret_encrypted = encrypt(secret_text, context=f"{account.kind}:secret")


@router.post("/accounts", status_code=status.HTTP_201_CREATED)
def create_account(db: Db, user: CurrentUser, body: AccountIn) -> AccountOut:
    account = Account(
        name=body.name,
        kind=body.kind,
        market=body.market,
        currency="USD" if body.market == Market.CRYPTO else "INR",
        capital=body.capital,
        peak_equity=body.capital,
        is_active=body.kind not in LIVE_KINDS,  # real money needs a second, separate step
    )
    if body.kind in _WITH_KEYS:
        if body.market != Market.CRYPTO:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Delta only trades crypto")
        _set_keys(account, body.api_key, body.api_secret)
    elif body.api_key or body.api_secret:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This kind of account has no API key")
    if body.kind in LOGIN_KINDS:
        broker = body.kind.removesuffix("_live").capitalize()
        if body.market != Market.INDIA:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{broker} only trades Indian markets")
        if db.scalar(select(Account.id).where(Account.kind == body.kind)):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"There is a {broker} account already, and one {broker} login",
            )
    try:
        add_account(db, account)
    except IntegrityError:
        raise HTTPException(status.HTTP_409_CONFLICT, "Another account has that name") from None
    record(db, user.email, "account.created", name=body.name, kind=body.kind)
    db.commit()
    db.refresh(account)
    return _describe(db, account, datetime.now(UTC))


@router.patch("/accounts/{account_id}")
def change_account(db: Db, user: CurrentUser, account_id: int, body: AccountChange) -> AccountOut:
    account, now = _account(db, account_id), datetime.now(UTC)
    if body.capital is not None and body.capital != account.capital:
        # Money moved in or out is not a profit or a loss, so the peak moves with it.
        account.peak_equity += body.capital - account.capital
        account.capital = body.capital
    if body.limits is not None:
        limits = db.get_one(RiskLimits, account.id)
        for name, value in body.limits.model_dump().items():
            setattr(limits, name, value)
        # The risk monitor sets these again within seconds if the new limit is also passed.
        db.execute(
            update(Halt)
            .where(Halt.account_id == account.id, Halt.rule.is_not(None), Halt.cleared_at.is_(None))
            .values(cleared_at=now, cleared_by=user.email)
        )
    if body.is_active is not None:
        if not body.is_active and db.scalar(
            select(Trade.id)
            .where(Trade.account_id == account.id, Trade.closed_at.is_(None))
            .limit(1)
        ):
            raise HTTPException(status.HTTP_409_CONFLICT, "Close its open trades first")
        if body.is_active and not account.is_active and account.is_live:
            if body.confirm != account.name:
                raise HTTPException(
                    status.HTTP_409_CONFLICT, "Type the account's name to let it trade real money"
                )
            account.matched_at = None  # its positions are compared again before the first trade
        account.is_active = body.is_active
    if body.api_key or body.api_secret:
        if account.kind not in _WITH_KEYS:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "This account has no API key")
        _set_keys(account, body.api_key, body.api_secret)
    changes = body.model_dump(
        mode="json", exclude_none=True, exclude={"api_key", "api_secret", "confirm"}
    )
    record(db, user.email, "account.changed", account=account.id, **changes)
    db.commit()
    return _describe(db, account, now)


@router.post("/accounts/{account_id}/accept-broker", status_code=status.HTTP_204_NO_CONTENT)
def accept_broker(db: Db, user: CurrentUser, account_id: int) -> None:
    """Change our positions to match the broker's."""
    problem = db.get(AccountProblem, (account_id, "difference"))
    if problem is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "There is no difference any more")
    problem.accept_broker = True
    record(db, user.email, "account.accept_broker", account=account_id, detail=problem.message)
    db.commit()


# Orders


class LegIn(BaseModel):
    instrument_id: int
    side: Literal["buy", "sell"]
    quantity: Money
    limit_price: Money | None = None


class OrderIn(BaseModel):
    account_id: int
    legs: Annotated[list[LegIn], Field(min_length=1, max_length=8)]
    strategy: Strategy = "manual"
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    stop_loss: Money | None = None
    on_incomplete: Literal["unwind", "keep"] = "unwind"
    # Only limit orders use this. Others are dropped if they cannot start within a minute.
    valid_minutes: Annotated[int, Field(ge=1, le=1440)] = 1


class PlaceIn(OrderIn):
    # Made by the page when the order is written, so a double click is one order.
    key: Annotated[str, StringConstraints(min_length=8, max_length=80, pattern=r"^[\w-]+$")]
    draft_id: int | None = None  # the co-pilot's draft that it came from


class CheckOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    result: str
    detail: str


class PreviewOut(BaseModel):
    ok: bool
    checks: list[CheckOut]
    prices: dict[int, Decimal]
    margin: Decimal | None
    risk: Decimal | None
    worst: Decimal | None
    # What a market move of up to 5% could do to the whole account, before and after.
    account_worst: float | None
    account_worst_after: float | None


class PlacedOut(BaseModel):
    group_id: int
    is_new: bool


def _entry(body: OrderIn) -> EntryRequest:
    request = EntryRequest(
        account_id=body.account_id,
        legs=[
            LegRequest(leg.instrument_id, leg.side, leg.quantity, leg.limit_price)
            for leg in body.legs
        ],
        strategy=body.strategy,
        name=body.name,
        stop_loss=body.stop_loss,
        on_incomplete=body.on_incomplete,
        valid_for=timedelta(
            minutes=body.valid_minutes if body.legs[0].limit_price is not None else 1
        ),
    )
    try:
        request.check()
    except BadRequest as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    return request


@router.post("/orders/preview")
def preview(db: Db, body: OrderIn, connect: Annotated[Brokers, Depends(brokers)]) -> PreviewOut:
    """Run the risk checks without placing anything."""
    return check_order(db, body, connect.make(_account(db, body.account_id)).venue)


def check_order(db: Session, body: OrderIn, venue: Venue) -> PreviewOut:
    account, request, now = _account(db, body.account_id), _entry(body), datetime.now(UTC)
    result = risk.assess(db, account, request, venue, now)
    changed = _effect(db, account, body, result.prices, venue, now)
    return PreviewOut(
        ok=not result.failures,
        checks=[CheckOut.model_validate(check) for check in result.checks],
        prices=result.prices,
        margin=result.margin,
        risk=result.risk,
        worst=result.worst,
        account_worst=changed[0].result if changed else None,
        account_worst_after=changed[1].result if changed else None,
    )


def _effect(
    db: Session,
    account: Account,
    body: OrderIn,
    prices: dict[int, Decimal],
    venue: Venue,
    now: datetime,
) -> tuple[Worst, Worst] | None:
    known = contracts.load(db, [leg.instrument_id for leg in body.legs], now)
    if any(leg.instrument_id not in prices for leg in body.legs):
        return None
    try:
        marks = venue.marks([known[leg.instrument_id] for leg in body.legs])
    except (BrokerDown, NoPrice):
        return None
    return report.effect(
        db,
        account,
        [
            (
                known[leg.instrument_id],
                leg.quantity if leg.side == "buy" else -leg.quantity,
                prices[leg.instrument_id],
            )
            for leg in body.legs
        ],
        {number: mark.spot for number, mark in marks.items()},
        now,
    )


@router.post("/orders", status_code=status.HTTP_202_ACCEPTED)
def place(db: Db, user: CurrentUser, body: PlaceIn) -> PlacedOut:
    account, request = _account(db, body.account_id), _entry(body)
    if not account.is_active:
        raise HTTPException(status.HTTP_409_CONFLICT, "This account is switched off")
    found = db.scalars(
        select(Instrument.id).where(Instrument.id.in_([leg.instrument_id for leg in body.legs]))
    ).all()
    if len(found) != len(body.legs):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "One of these contracts does not exist")
    try:
        group, is_new = request_entry(
            db,
            request,
            key=f"dashboard:{body.key}",
            source="dashboard",
            by=user.email,
            now=datetime.now(UTC),
        )
    except BadRequest as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    if is_new:
        draft = db.get(CopilotDraft, body.draft_id) if body.draft_id is not None else None
        if draft is not None and draft.kind == "order" and draft.group_id is None:
            draft.group_id = group.id
        about = {"draft": draft.id} if draft is not None else {}
        record(db, user.email, "order.requested", group=group.id, name=body.name, **about)
    db.commit()
    return PlacedOut(group_id=group.id, is_new=is_new)


class LegOut(BaseModel):
    instrument: str
    side: str
    quantity: Decimal
    filled: Decimal
    average_price: Decimal | None
    failure: str | None


class GroupOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    account_id: int
    trade_id: int
    trade: str
    strategy: str
    purpose: str
    source: str
    state: str
    note: str | None
    outcome: str | None
    cancel_requested: bool
    created_at: datetime
    finished_at: datetime | None
    legs: list[LegOut]


@router.get("/orders")
def orders(
    db: Db, before: int | None = None, limit: Annotated[int, Query(ge=1, le=100)] = 50
) -> list[GroupOut]:
    query = select(OrderGroup, Trade).join(Trade, Trade.id == OrderGroup.trade_id)
    if before is not None:
        query = query.where(OrderGroup.id < before)
    rows = db.execute(query.order_by(OrderGroup.id.desc()).limit(limit)).tuples().all()
    ids = [group.id for group, _ in rows]
    spent: dict[int, Decimal] = defaultdict(Decimal)
    for leg_id, filled, average in db.execute(
        select(Order.leg_id, Order.filled, Order.average_price)
        .join(OrderLeg, OrderLeg.id == Order.leg_id)
        .where(OrderLeg.group_id.in_(ids), Order.filled > 0)
    ).tuples():
        spent[leg_id] += filled * (average or Decimal(0))
    legs: dict[int, list[LegOut]] = defaultdict(list)
    for leg, key in db.execute(
        select(OrderLeg, Instrument.key)
        .join(Instrument, Instrument.id == OrderLeg.instrument_id)
        .where(OrderLeg.group_id.in_(ids))
        .order_by(OrderLeg.id)
    ).tuples():
        legs[leg.group_id].append(
            LegOut(
                instrument=key,
                side=leg.side,
                quantity=leg.quantity,
                filled=leg.filled,
                average_price=spent[leg.id] / leg.filled if leg.filled else None,
                failure=leg.failure,
            )
        )
    return [
        GroupOut(
            id=group.id,
            account_id=group.account_id,
            trade_id=trade.id,
            trade=trade.name,
            strategy=trade.strategy,
            purpose=group.purpose,
            source=group.source,
            state=group.state,
            note=group.note,
            outcome=group.outcome,
            cancel_requested=group.cancel_requested,
            created_at=group.created_at,
            finished_at=group.finished_at,
            legs=legs[group.id],
        )
        for group, trade in rows
    ]


class EventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    at: datetime
    what: str
    detail: str


class HistoryOut(BaseModel):
    events: list[EventOut]
    checks: list[CheckOut]


@router.get("/orders/{group_id}")
def order_history(db: Db, group_id: int) -> HistoryOut:
    group = db.get(OrderGroup, group_id)
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such order")
    events = db.scalars(
        select(OrderEvent).where(OrderEvent.group_id == group_id).order_by(OrderEvent.id)
    )
    return HistoryOut(
        events=[EventOut.model_validate(event) for event in events],
        checks=[CheckOut(**check) for check in group.checks or []],
    )


@router.post("/orders/{group_id}/cancel", status_code=status.HTTP_204_NO_CONTENT)
def cancel(db: Db, user: CurrentUser, group_id: int) -> None:
    group = db.get(OrderGroup, group_id)
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such order")
    if group.state not in ACTIVE_GROUPS:
        raise HTTPException(status.HTTP_409_CONFLICT, "It has already finished")
    if group.purpose == Purpose.EXIT:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Closing a trade cannot be stopped part of the way"
        )
    group.cancel_requested = True
    add_event(db, group, "cancel", f"Asked by {user.email}")
    db.commit()


# Trades


class PositionOut(BaseModel):
    instrument_id: int
    instrument: str
    quantity: Decimal
    average_price: Decimal
    mark: Decimal | None
    mark_at: datetime | None
    pnl: Decimal


class TradeOut(BaseModel):
    id: int
    account_id: int
    name: str
    strategy: str
    stop_loss: Decimal | None
    risk: Decimal | None
    margin: Decimal
    opened_at: datetime
    closed_at: datetime | None
    is_closing: bool
    pnl: Decimal
    fees: Decimal
    positions: list[PositionOut]


@router.get("/trades")
def trades(
    db: Db, closed: bool = False, limit: Annotated[int, Query(ge=1, le=200)] = 100
) -> list[TradeOut]:
    query = select(Trade)
    if closed:
        # An order that never filled is not a trade. It is in the order history.
        filled = select(Position.trade_id).where(Position.trade_id == Trade.id).exists()
        query = query.where(Trade.closed_at.is_not(None), filled).order_by(Trade.closed_at.desc())
    else:
        query = query.where(Trade.closed_at.is_(None)).order_by(Trade.id.desc())
    rows = db.scalars(query.limit(limit)).all()
    ids = [trade.id for trade in rows]
    closing = set(
        db.scalars(
            select(OrderGroup.trade_id).where(
                OrderGroup.trade_id.in_(ids),
                OrderGroup.purpose == Purpose.EXIT,
                OrderGroup.state.in_(ACTIVE_GROUPS),
            )
        )
    )
    positions: dict[int, list[tuple[Position, str]]] = defaultdict(list)
    for position, key in db.execute(
        select(Position, Instrument.key)
        .join(Instrument, Instrument.id == Position.instrument_id)
        .where(Position.trade_id.in_(ids))
        .order_by(Position.instrument_id)
    ).tuples():
        positions[position.trade_id].append((position, key))
    return [_trade_out(trade, positions[trade.id], trade.id in closing) for trade in rows]


def _trade_out(trade: Trade, held: list[tuple[Position, str]], is_closing: bool) -> TradeOut:
    fees = sum((position.fees for position, _ in held), Decimal(0))
    gains = {
        position.instrument_id: position.realised + unrealised(position) for position, _ in held
    }
    return TradeOut(
        id=trade.id,
        account_id=trade.account_id,
        name=trade.name,
        strategy=trade.strategy,
        stop_loss=trade.stop_loss,
        risk=trade.risk,
        margin=trade.margin,
        opened_at=trade.opened_at,
        closed_at=trade.closed_at,
        is_closing=is_closing,
        pnl=sum(gains.values(), Decimal(0)) - fees,
        fees=fees,
        positions=[
            PositionOut(
                instrument_id=position.instrument_id,
                instrument=key,
                quantity=position.quantity,
                average_price=position.average_price,
                mark=position.mark,
                mark_at=position.mark_at,
                pnl=gains[position.instrument_id],
            )
            for position, key in held
        ],
    )


def _open_trade(db: Session, trade_id: int) -> Trade:
    trade = db.get(Trade, trade_id)
    if trade is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such trade")
    if trade.closed_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "It is already closed")
    return trade


@router.post("/trades/{trade_id}/close", status_code=status.HTTP_202_ACCEPTED)
def close_trade(db: Db, user: CurrentUser, trade_id: int) -> PlacedOut:
    trade, now = _open_trade(db, trade_id), datetime.now(UTC)
    group, is_new = request_exit(
        db, trade, source="dashboard", by=user.email, note="Closed from the dashboard", now=now
    )
    if is_new:
        record(db, user.email, "trade.close", trade=trade.id)
    db.commit()
    return PlacedOut(group_id=group.id, is_new=is_new)


class StopIn(BaseModel):
    stop_loss: Money


@router.put("/trades/{trade_id}/stop", status_code=status.HTTP_204_NO_CONTENT)
def change_stop(db: Db, user: CurrentUser, trade_id: int, body: StopIn) -> None:
    trade = _open_trade(db, trade_id)
    if trade.stop_loss is not None and body.stop_loss > trade.stop_loss:
        # The risk checks approved the old one. Moving it away would go round them.
        raise HTTPException(
            status.HTTP_409_CONFLICT, "A stop loss can only be moved closer, not further away"
        )
    record(
        db,
        user.email,
        "trade.stop",
        trade=trade.id,
        before=str(trade.stop_loss),
        after=str(body.stop_loss),
    )
    trade.stop_loss = body.stop_loss
    db.commit()


# Kill switch


class HaltIn(BaseModel):
    level: Annotated[int, Field(ge=1, le=3)]
    account_id: int | None = None
    strategy: Strategy | None = None
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""


class HaltOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    level: int
    account_id: int | None
    strategy: str | None
    reason: str
    rule: str | None
    set_by: str
    set_at: datetime
    until: datetime | None


@router.get("/halts")
def halts(db: Db) -> list[HaltOut]:
    now = datetime.now(UTC)
    rows = db.scalars(
        select(Halt)
        .where(Halt.cleared_at.is_(None), or_(Halt.until.is_(None), Halt.until > now))
        .order_by(Halt.level.desc(), Halt.id)
    )
    return [HaltOut.model_validate(row) for row in rows]


@router.post("/halts", status_code=status.HTTP_201_CREATED)
def set_halt(db: Db, user: CurrentUser, body: HaltIn) -> HaltOut:
    if body.account_id is not None:
        _account(db, body.account_id)
    row = halt(
        db,
        level=body.level,
        reason=body.reason or "Stopped from the dashboard",
        by=user.email,
        now=datetime.now(UTC),
        account_id=body.account_id,
        strategy=body.strategy,
    )
    db.commit()
    return HaltOut.model_validate(row)


@router.delete("/halts/{halt_id}", status_code=status.HTTP_204_NO_CONTENT)
def resume(db: Db, user: CurrentUser, halt_id: int) -> None:
    now = datetime.now(UTC)
    row = db.get(Halt, halt_id)
    if row is None or row.cleared_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "It is no longer active")
    if row.rule in ("day_loss", "strategy_day_loss"):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "A daily loss limit lasts until tomorrow. To trade today, change the limit itself.",
        )
    if row.rule == "drawdown" and row.account_id is not None:
        # Carrying on means measuring from here, or the limit would stop trading again at once.
        account = _account(db, row.account_id)
        account.peak_equity = summarise(db, account, now).account.equity
    row.cleared_at, row.cleared_by = now, user.email
    record(db, user.email, "halt.cleared", halt=row.id, reason=row.reason)
    db.commit()
