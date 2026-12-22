"""TradingView alerts: where to send them, what they trade, and what each one did."""

import secrets
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime, time
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from trading.api.autoruns import clean_tag, live_prices, preview
from trading.api.deps import CurrentUser, Db
from trading.api.trading import CheckOut, brokers
from trading.auth.models import User
from trading.autorun.models import AutoDay, AutoRun
from trading.autorun.plan import loss_limit
from trading.autorun.prices import Prices
from trading.backtest.definition import Strategy, Underlying
from trading.backtest.models import SavedStrategy
from trading.core.audit import record
from trading.core.crypto import decrypt, encrypt
from trading.instruments.models import Instrument, Kind, Market
from trading.orders import contracts, risk
from trading.orders.ledger import unrealised
from trading.orders.models import Account, AccountKind, OrderGroup, Position, Purpose, Trade
from trading.orders.requests import BadRequest
from trading.orders.service import Brokers
from trading.signals import definition, entry, symbols
from trading.signals.entry import CannotEnter, NotYet, Wanted
from trading.signals.message import Message, Unreadable, read
from trading.signals.models import (
    FLAT,
    LONG,
    ORDERS,
    POSITION,
    TRADINGVIEW,
    Signal,
    SignalAccount,
    SignalResult,
    SignalTrade,
    WebhookEvent,
)
from trading.signals.receiver import LONGEST, add_event, hash_token
from trading.signals.worker import close_trade

router = APIRouter(prefix="/signals", tags=["signals"])

_NO_LIMIT = Decimal(10**15)


class MemberIn(BaseModel):
    account_id: int
    size_by: Literal["lots", "capital", "risk"] = "lots"
    size: Annotated[Decimal, Field(gt=0, le=1_000_000, decimal_places=3)]

    @model_validator(mode="after")
    def _fits(self) -> Self:
        if self.size_by == "lots" and self.size != int(self.size):
            raise ValueError("Lots must be a whole number")
        if self.size_by != "lots" and self.size > 100:
            raise ValueError("A share of the capital can be at most 100%")
        return self


class SignalIn(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
    market: Market
    mode: Literal["position", "orders"]
    on_long: definition.Holding | None = None
    on_short: definition.Holding | None = None
    stop_pct: Annotated[Decimal, Field(gt=0, le=1000, decimal_places=3)] | None = None
    entries_from: time
    entries_until: time
    close_at: time | None = None
    max_age_seconds: Annotated[int, Field(ge=10, le=600)] = 60
    max_trades_per_day: Annotated[int, Field(ge=1, le=500)] = 10
    any_sender: bool = False
    accounts: Annotated[list[MemberIn], Field(max_length=20)]
    real_money: bool = False  # the user knows that one of the accounts trades it

    @model_validator(mode="after")
    def _fits_together(self) -> Self:
        settings = (self.on_long, self.on_short)
        if self.mode == POSITION and settings == (None, None):
            raise ValueError("Choose what to trade when the chart is long, short, or both")
        if self.mode == ORDERS and settings != (None, None):
            raise ValueError("Alerts that name their contracts leave nothing to choose here")
        if self.entries_from >= self.entries_until:
            raise ValueError("The hours for new trades must end after they start")
        if self.close_at is not None and self.close_at < self.entries_until:
            raise ValueError("New trades must stop before the daily closing time")
        if len({member.account_id for member in self.accounts}) != len(self.accounts):
            raise ValueError("Each account can only appear once")
        by = {member.size_by for member in self.accounts}
        strategy = any(isinstance(item, definition.Options) for item in settings)
        if (strategy or self.mode == ORDERS) and by - {"lots"}:
            raise ValueError("This kind of signal is sized in lots")
        if "risk" in by and self.stop_pct is None:
            raise ValueError("Sizing by risk needs a stop loss")
        return self


class SlotOut(BaseModel):
    type: str
    name: str
    side: str | None = None
    instrument_id: int | None = None
    strategy_id: int | None = None


class MemberOut(BaseModel):
    account_id: int
    account: str
    kind: AccountKind
    currency: str
    is_live: bool
    is_active: bool
    size_by: str
    size: Decimal


class HeldOut(BaseModel):
    """A trade that an alert opened."""

    id: int
    account_id: int
    side: str
    name: str
    state: str  # opening, open, closing, closed, refused
    detail: str | None
    pnl: Decimal | None
    trade_id: int | None
    run_id: int | None
    started_at: datetime
    ended_at: datetime | None


class SignalOut(BaseModel):
    id: int
    name: str
    market: Market
    mode: str
    on_long: SlotOut | None
    on_short: SlotOut | None
    stop_pct: Decimal | None
    entries_from: str
    entries_until: str
    close_at: str | None
    max_age_seconds: int
    max_trades_per_day: int
    any_sender: bool
    is_on: bool
    chart: str | None
    accounts: list[MemberOut]
    held: list[HeldOut]
    last_alert_at: datetime | None


class FullSignalOut(SignalOut):
    path: str  # of the address for TradingView, on this site


class ResultOut(BaseModel):
    account_id: int
    account: str
    state: str
    detail: str
    trade: HeldOut | None


class EventOut(BaseModel):
    id: int
    received_at: datetime
    sender: str
    source: str
    body: str
    state: str
    meaning: str | None
    outcome: str | None
    results: list[ResultOut]


class MessageIn(BaseModel):
    message: Annotated[str, StringConstraints(max_length=LONGEST)]


class SendIn(MessageIn):
    real_money: bool = False


class TryLeg(BaseModel):
    symbol: str
    side: str
    lots: Decimal
    price: Decimal | None


class TryAccount(BaseModel):
    account_id: int
    account: str
    ok: bool
    detail: str
    legs: list[TryLeg] = []
    checks: list[CheckOut] = []


class TryOut(BaseModel):
    meaning: str | None
    problem: str | None
    accounts: list[TryAccount] = []


def _find(db: Session, signal_id: int, *, lock: bool = False) -> Signal:
    signal = db.get(Signal, signal_id, with_for_update=lock)
    if signal is None or signal.removed_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such signal")
    return signal


def _members(db: Session, ids: Sequence[int]) -> dict[int, list[tuple[SignalAccount, Account]]]:
    members: dict[int, list[tuple[SignalAccount, Account]]] = defaultdict(list)
    for member, account in db.execute(
        select(SignalAccount, Account)
        .join(Account, Account.id == SignalAccount.account_id)
        .where(SignalAccount.signal_id.in_(ids))
        .order_by(SignalAccount.account_id)
    ).tuples():
        members[member.signal_id].append((member, account))
    return members


def _slot(db: Session, value: dict[str, Any] | None) -> SlotOut | None:
    if value is None:
        return None
    settings = definition.HOLDING.validate_python(value)
    if isinstance(settings, definition.Options):
        saved = db.get(SavedStrategy, settings.strategy_id)
        name = saved.name if saved else "A deleted strategy"
        return SlotOut(type="strategy", name=name, strategy_id=settings.strategy_id)
    instrument = db.get_one(Instrument, settings.instrument_id)
    name = instrument.key
    if instrument.kind == Kind.FUTURE:
        name = f"{instrument.underlying} future, nearest expiry"
    return SlotOut(
        type="contract", name=name, side=settings.side, instrument_id=settings.instrument_id
    )


def _describe_trades(db: Session, rows: Sequence[SignalTrade]) -> dict[int, HeldOut]:
    """What became of trades that alerts opened, from the order engine's own records."""
    now = datetime.now(UTC)
    runs = {
        run.id: run
        for run in db.scalars(
            select(AutoRun).where(AutoRun.id.in_([row.run_id for row in rows if row.run_id]))
        )
    }
    days = {
        day.run_id: day
        for day in db.scalars(select(AutoDay).where(AutoDay.run_id.in_(runs)).order_by(AutoDay.id))
    }
    found = {}
    for row in rows:
        run = runs.get(row.run_id) if row.run_id else None
        day = days.get(run.id) if run else None
        trade_id = row.trade_id or (day.trade_id if day else None)
        trade = db.get(Trade, trade_id) if trade_id else None
        state, detail, pnl, name = "opening", None, None, run.name if run else ""
        if trade is not None:
            name = name or trade.name
            entered = db.scalars(
                select(OrderGroup)
                .where(OrderGroup.trade_id == trade.id, OrderGroup.purpose == Purpose.ENTRY)
                .order_by(OrderGroup.id)
                .limit(1)
            ).one()
            positions = db.scalars(select(Position).where(Position.trade_id == trade.id)).all()
            if positions:
                state = "open" if trade.closed_at is None else "closed"
                pnl = sum(
                    (item.realised - item.fees + unrealised(item) for item in positions),
                    Decimal(0),
                )
            elif trade.closed_at is not None:
                state, detail = "refused", entered.outcome
        elif day is not None and day.reason:
            state, detail = "refused", day.reason
        elif run is not None and not run.is_on:
            state = "refused"
            detail = run.problem or row.closing or "Today is not one of the strategy's days"
        elif run is not None:
            silent = run.seen_at is None and (now - row.started_at).total_seconds() > 30
            detail = "The strategy runner is not running" if silent else run.problem
        if state in ("opening", "open") and row.closing is not None:
            state, detail = "closing", row.closing
        elif state == "closed":
            detail = row.closing
        found[row.id] = HeldOut(
            id=row.id,
            account_id=row.account_id,
            side=row.side,
            name=name,
            state=state,
            detail=detail,
            pnl=pnl,
            trade_id=trade_id,
            run_id=row.run_id,
            started_at=row.started_at,
            ended_at=row.ended_at,
        )
    return found


def describe(db: Session, signals: Sequence[Signal]) -> list[SignalOut]:
    ids = [signal.id for signal in signals]
    members = _members(db, ids)
    last = dict(
        db.execute(
            select(WebhookEvent.signal_id, func.max(WebhookEvent.received_at))
            .where(WebhookEvent.signal_id.in_(ids))
            .group_by(WebhookEvent.signal_id)
        )
        .tuples()
        .all()
    )
    rows = db.scalars(
        select(SignalTrade)
        .where(SignalTrade.signal_id.in_(ids), SignalTrade.ended_at.is_(None))
        .order_by(SignalTrade.id)
    ).all()
    described = _describe_trades(db, rows)
    return [
        SignalOut(
            id=signal.id,
            name=signal.name,
            market=Market(signal.market),
            mode=signal.mode,
            on_long=_slot(db, signal.on_long),
            on_short=_slot(db, signal.on_short),
            stop_pct=signal.stop_pct,
            entries_from=f"{signal.entries_from:%H:%M}",
            entries_until=f"{signal.entries_until:%H:%M}",
            close_at=f"{signal.close_at:%H:%M}" if signal.close_at else None,
            max_age_seconds=signal.max_age_seconds,
            max_trades_per_day=signal.max_trades_per_day,
            any_sender=signal.any_sender,
            is_on=signal.is_on,
            chart=signal.chart,
            accounts=[
                MemberOut(
                    account_id=account.id,
                    account=account.name,
                    kind=AccountKind(account.kind),
                    currency=account.currency,
                    is_live=account.is_live,
                    is_active=account.is_active,
                    size_by=member.size_by,
                    size=member.size,
                )
                for member, account in members[signal.id]
            ],
            held=[described[row.id] for row in rows if row.signal_id == signal.id],
            last_alert_at=last.get(signal.id),
        )
        for signal in signals
    ]


@router.get("")
def list_signals(db: Db) -> list[SignalOut]:
    """Those that TradingView calls. Strategies from the lab have their own list."""
    signals = db.scalars(
        select(Signal)
        .where(Signal.removed_at.is_(None), Signal.source == TRADINGVIEW)
        .order_by(Signal.id)
    )
    return describe(db, signals.all())


@router.get("/{signal_id}")
def show(db: Db, signal_id: int) -> FullSignalOut:
    signal = _find(db, signal_id)
    token = decrypt(signal.token_encrypted, context="signal:token")
    return FullSignalOut(**describe(db, [signal])[0].model_dump(), path=f"/hooks/{token}")


@router.get("/{signal_id}/events")
def events(
    db: Db,
    signal_id: int,
    before: int | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> list[EventOut]:
    _find(db, signal_id)
    query = select(WebhookEvent).where(WebhookEvent.signal_id == signal_id)
    if before is not None:
        query = query.where(WebhookEvent.id < before)
    found = db.scalars(query.order_by(WebhookEvent.id.desc()).limit(limit)).all()
    results = db.execute(
        select(SignalResult, Account.name, SignalTrade)
        .join(Account, Account.id == SignalResult.account_id)
        .outerjoin(SignalTrade, SignalTrade.id == SignalResult.signal_trade_id)
        .where(SignalResult.event_id.in_([event.id for event in found]))
        .order_by(SignalResult.account_id)
    ).all()
    trades = _describe_trades(db, [trade for _, _, trade in results if trade is not None])
    by_event: dict[int, list[ResultOut]] = defaultdict(list)
    for result, account, trade in results:
        by_event[result.event_id].append(
            ResultOut(
                account_id=result.account_id,
                account=account,
                state=result.state,
                detail=result.detail,
                trade=trades[trade.id] if trade is not None else None,
            )
        )
    return [
        EventOut(
            id=event.id,
            received_at=event.received_at,
            sender=event.sender,
            source=event.source,
            body=event.body,
            state=event.state,
            meaning=event.meaning,
            outcome=event.outcome,
            results=by_event[event.id],
        )
        for event in found
    ]


def _check(db: Session, body: SignalIn, already_live: set[int]) -> None:
    """Refuse what could never trade, instead of letting every alert be refused."""

    def refuse(problem: str) -> None:
        raise HTTPException(status.HTTP_409_CONFLICT, problem)

    chosen = [db.get(Account, member.account_id) for member in body.accounts]
    for account in chosen:
        if account is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No such account")
        if account.market != body.market:
            refuse(f"{account.name} is for another market")
        if account.is_live and account.id not in already_live and not body.real_money:
            refuse(f"{account.name} trades real money. Confirm that first")
    for settings in (body.on_long, body.on_short):
        if isinstance(settings, definition.Options):
            saved = db.get(SavedStrategy, settings.strategy_id)
            if saved is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "No such strategy")
            strategy = Strategy.model_validate(saved.definition)
            if strategy.underlying.market != body.market:
                refuse(f"{saved.name} is for another market")
        elif settings is not None:
            instrument = db.get(Instrument, settings.instrument_id)
            if instrument is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "No such contract")
            if instrument.market != body.market:
                refuse(f"{instrument.key} is for another market")
            if instrument.kind == Kind.INDEX:
                refuse("An index cannot be traded directly. Choose a future or an option strategy")
            if instrument.kind == Kind.EQUITY and settings.side == "sell":
                refuse("Shares cannot be sold before they are bought. Choose a future instead")


def _apply(db: Session, signal: Signal, body: SignalIn) -> None:
    for name in (
        "name",
        "market",
        "mode",
        "stop_pct",
        "entries_from",
        "entries_until",
        "close_at",
        "max_age_seconds",
        "max_trades_per_day",
        "any_sender",
    ):
        setattr(signal, name, getattr(body, name))
    signal.on_long = body.on_long.model_dump() if body.on_long else None
    signal.on_short = body.on_short.model_dump() if body.on_short else None
    db.add(signal)
    db.flush()
    wanted = {member.account_id: member for member in body.accounts}
    for row in db.scalars(
        select(SignalAccount).where(SignalAccount.signal_id == signal.id).with_for_update()
    ).all():
        if row.account_id not in wanted:
            db.delete(row)
    for account_id, member in wanted.items():
        db.merge(
            SignalAccount(
                signal_id=signal.id, account_id=account_id, size_by=member.size_by, size=member.size
            )
        )
    db.flush()


def _new_address(signal: Signal) -> None:
    token = secrets.token_urlsafe(32)
    signal.token_hash = hash_token(token)
    signal.token_encrypted = encrypt(token, context="signal:token")


@router.post("", status_code=status.HTTP_201_CREATED)
def create(db: Db, user: CurrentUser, body: SignalIn) -> dict[str, int]:
    signal = add_signal(db, user, body, source=TRADINGVIEW)
    db.commit()
    return {"id": signal.id}


def add_signal(db: Session, user: User, body: SignalIn, *, source: str) -> Signal:
    _check(db, body, set())
    signal = Signal(tag="", is_on=True, created_by=user.email, source=source)
    _new_address(signal)
    _apply(db, signal, body)
    # Different from every strategy's, so that each has its own loss limit for the day.
    prefix = "TV" if source == TRADINGVIEW else "AI"
    signal.tag = f"{prefix}{signal.id} {clean_tag(body.name)}"[:40].strip()
    record(db, user.email, "signal.created", id=signal.id, name=signal.name, source=source)
    return signal


def _is_holding(db: Session, signal_id: int, account_ids: set[int] | None = None) -> bool:
    query = exists().where(SignalTrade.signal_id == signal_id, SignalTrade.ended_at.is_(None))
    if account_ids is not None:
        query = query.where(SignalTrade.account_id.in_(account_ids))
    return bool(db.scalar(select(query)))


@router.put("/{signal_id}", status_code=status.HTTP_204_NO_CONTENT)
def change(db: Db, user: CurrentUser, signal_id: int, body: SignalIn) -> None:
    signal = _find(db, signal_id, lock=True)
    members = _members(db, [signal.id])[signal.id]
    _check(db, body, {account.id for _, account in members if account.is_live})
    dropped = {account.id for _, account in members} - {item.account_id for item in body.accounts}
    if (body.mode, body.market) != (signal.mode, signal.market):
        if _is_holding(db, signal.id):
            raise HTTPException(status.HTTP_409_CONFLICT, "Close what it holds first")
        signal.chart = signal.last_sent = None
    elif dropped and _is_holding(db, signal.id, dropped):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Close what it holds on an account before taking that away"
        )
    _apply(db, signal, body)
    record(db, user.email, "signal.changed", id=signal.id, **body.model_dump(mode="json"))
    db.commit()


class SwitchIn(BaseModel):
    is_on: bool
    close: bool = False  # also close what it holds


@router.post("/{signal_id}/switch", status_code=status.HTTP_204_NO_CONTENT)
def switch(db: Db, user: CurrentUser, signal_id: int, body: SwitchIn) -> None:
    """Off means no new trades. An alert to close is still followed."""
    signal, now = _find(db, signal_id, lock=True), datetime.now(UTC)
    if body.is_on and not signal.is_on:
        signal.chart = None  # what the chart did meanwhile is not known
    signal.is_on = body.is_on
    if not body.is_on:
        for member, _ in _members(db, [signal.id])[signal.id]:
            if member.next_event_id is not None:
                result = db.get(SignalResult, (member.next_event_id, member.account_id))
                if result is not None:
                    result.state, result.detail = "refused", "The signal was switched off"
                member.next = member.next_event_id = None
    if body.close:
        for held in db.scalars(
            select(SignalTrade)
            .where(SignalTrade.signal_id == signal.id, SignalTrade.ended_at.is_(None))
            .with_for_update()
        ).all():
            held.closing = "Closed by hand"
            close_trade(db, held, by=user.email, source="dashboard", note="Closed by hand", now=now)
    record(db, user.email, "signal.switched", id=signal.id, on=body.is_on, close=body.close)
    db.commit()


@router.post("/{signal_id}/new-address", status_code=status.HTTP_204_NO_CONTENT)
def new_address(db: Db, user: CurrentUser, signal_id: int) -> None:
    """The old address stops working at once."""
    signal = _find(db, signal_id, lock=True)
    _new_address(signal)
    record(db, user.email, "signal.new_address", id=signal.id)
    db.commit()


@router.delete("/{signal_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove(db: Db, user: CurrentUser, signal_id: int) -> None:
    signal = _find(db, signal_id, lock=True)
    if _is_holding(db, signal.id):
        raise HTTPException(status.HTTP_409_CONFLICT, "Close what it holds first")
    signal.is_on, signal.removed_at = False, datetime.now(UTC)
    record(db, user.email, "signal.removed", id=signal.id, name=signal.name)
    db.commit()


# Trying it out


@router.post("/{signal_id}/try")
def try_out(
    db: Db,
    signal_id: int,
    body: MessageIn,
    prices: Annotated[Prices, Depends(live_prices)],
    connect: Annotated[Brokers, Depends(brokers)],
) -> TryOut:
    """Show what an alert would do at this moment to an account that holds nothing."""
    signal = _find(db, signal_id)
    try:
        message = read(body.message, signal.mode)
    except Unreadable as exc:
        return TryOut(meaning=None, problem=str(exc))
    return TryOut(
        meaning=message.words,
        problem=None,
        accounts=[
            _try_account(db, signal, member, account, message, prices, connect)
            for member, account in _members(db, [signal.id])[signal.id]
        ],
    )


def _try_account(
    db: Session,
    signal: Signal,
    member: SignalAccount,
    account: Account,
    message: Message,
    prices: Prices,
    connect: Brokers,
) -> TryAccount:
    now = datetime.now(UTC)

    def answer(ok: bool, detail: str, **more: Any) -> TryAccount:
        return TryAccount(account_id=account.id, account=account.name, ok=ok, detail=detail, **more)

    settings = signal.on_long if message.side == LONG else signal.on_short
    if message.side == FLAT or (message.side is not None and settings is None):
        return answer(True, "It would close whatever it holds")
    if (reason := entry.not_now(db, signal, account, now)) is not None:
        return answer(False, reason)
    try:
        if message.side is not None:
            chosen = definition.HOLDING.validate_python(settings)
            if isinstance(chosen, definition.Options):
                name, strategy = entry.strategy_now(db, chosen.strategy_id, int(member.size), now)
                planned = preview(
                    db,
                    strategy,
                    account,
                    prices(Underlying(strategy.underlying)),
                    connect,
                    tag=signal.tag,
                    name=name,
                    max_loss=loss_limit(db, account.id, _NO_LIMIT, now),
                )
                return answer(
                    planned.ok,
                    planned.problem or f"It would start {name}",
                    legs=[
                        TryLeg(symbol=leg.symbol, side=leg.side, lots=leg.lots, price=leg.price)
                        for leg in planned.legs
                    ],
                    checks=planned.checks,
                )
            wanted = [Wanted(entry.load_contract(db, chosen, now), chosen.side)]
        else:
            wanted = []
            for order in message.orders:
                if order.side == "close":
                    continue
                found = symbols.find(db, account.market, order.symbol, now)
                contract = contracts.load(db, [found], now)[found]
                lots = Decimal(order.lots or 1) * member.size
                wanted.append(Wanted(contract, order.side, lots))
            if not wanted:
                return answer(True, "It would close what it holds")
        venue = connect.make(account).venue
        request = entry.make_request(db, signal, member, account, wanted, signal.name, venue, now)
        request.check()
    except (CannotEnter, NotYet, BadRequest, symbols.UnknownSymbol) as exc:
        return answer(False, str(exc))
    result = risk.assess(db, account, request, venue, now)
    return answer(
        not result.failures,
        f"It would close by itself after losing {request.stop_loss:,.2f} {account.currency}",
        legs=[
            TryLeg(
                symbol=item.contract.key,
                side=item.side,
                lots=leg.quantity / item.contract.lot,
                price=result.prices.get(item.contract.id),
            )
            for item, leg in zip(wanted, request.legs, strict=True)
        ],
        checks=[CheckOut.model_validate(check) for check in result.checks],
    )


@router.post("/{signal_id}/send", status_code=status.HTTP_202_ACCEPTED)
def send(db: Db, user: CurrentUser, signal_id: int, body: SendIn) -> dict[str, int]:
    """Handle a message as if TradingView had sent it. This places orders."""
    signal = _find(db, signal_id)
    live = [account.name for _, account in _members(db, [signal.id])[signal.id] if account.is_live]
    if live and not body.real_money:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"{', '.join(live)} trades real money. Confirm that first"
        )
    event = add_event(
        db, signal.id, body.message, sender=user.email, source="dashboard", now=datetime.now(UTC)
    )
    record(db, user.email, "signal.sent", id=signal.id, event=event.id)
    db.commit()
    return {"id": event.id}
