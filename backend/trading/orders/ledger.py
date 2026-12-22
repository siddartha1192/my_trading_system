"""Positions and profit, worked out from fills."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from trading.core.config import IST
from trading.orders import contracts
from trading.orders.models import (
    ACTIVE_GROUPS,
    Account,
    Fill,
    OrderGroup,
    Position,
    RiskSnapshot,
    Trade,
)

ZERO = Decimal(0)
# Beyond this age, a price says little about what a position is worth now.
MAX_MARK_AGE = timedelta(seconds=60)


def add_fill(session: Session, fill: Fill, multiplier: Decimal) -> None:
    """Record a fill and update the position. The caller commits both together."""
    session.add(fill)
    position = session.get(
        Position, (fill.trade_id, fill.instrument_id), with_for_update=True, populate_existing=True
    )
    if position is None:
        position = Position(
            trade_id=fill.trade_id,
            instrument_id=fill.instrument_id,
            account_id=fill.account_id,
            quantity=ZERO,
            average_price=ZERO,
            multiplier=multiplier,
            realised=ZERO,
            fees=ZERO,
            mark=fill.price,
            mark_at=fill.at,
        )
        session.add(position)
    held = position.quantity
    change = fill.quantity if fill.side == "buy" else -fill.quantity
    if held * change >= 0:
        cost = abs(held) * position.average_price + fill.quantity * fill.price
        position.average_price = cost / (abs(held) + fill.quantity)
    else:
        closed = min(abs(held), fill.quantity)
        gain = (fill.price - position.average_price) * closed * position.multiplier
        position.realised += gain if held > 0 else -gain
        if fill.quantity > abs(held):
            position.average_price = fill.price
    position.quantity = held + change
    position.fees += fill.fee
    session.flush()


def lock_trade(session: Session, trade: Trade) -> None:
    """Hold a trade while deciding whether it is over, or adding to it.

    Without this, a trade could be closed in the same moment that something is added.
    """
    session.refresh(trade, with_for_update={"key_share": True})


def close_if_done(session: Session, trade: Trade, now: datetime) -> bool:
    """Close a trade that holds nothing and has nothing left to do."""
    lock_trade(session, trade)
    if trade.closed_at is not None:
        return False
    busy = session.scalar(
        select(
            exists().where(OrderGroup.trade_id == trade.id, OrderGroup.state.in_(ACTIVE_GROUPS))
            | exists().where(Position.trade_id == trade.id, Position.quantity != 0)
        )
    )
    if busy:
        return False
    trade.closed_at = now
    trade.margin = ZERO
    return True


def unrealised(position: Position) -> Decimal:
    if position.quantity == 0 or position.mark is None:
        return ZERO
    return (position.mark - position.average_price) * position.quantity * position.multiplier


def is_old(position: Position, contract: contracts.Contract | None, now: datetime) -> bool:
    """Is its price too old to rely on? A closed market has no newer price to wait for."""
    if position.quantity == 0 or (contract is not None and contract.closed_reason(now)):
        return False
    return position.mark_at is None or now - position.mark_at > MAX_MARK_AGE


@dataclass(slots=True)
class Figures:
    realised: Decimal = ZERO
    unrealised: Decimal = ZERO
    fees: Decimal = ZERO
    margin: Decimal = ZERO
    pnl: Decimal = ZERO
    day_pnl: Decimal = ZERO
    equity: Decimal = ZERO
    drawdown_pct: Decimal = ZERO
    is_stale: bool = False


@dataclass(slots=True)
class Summary:
    account: Figures = field(default_factory=Figures)
    strategies: dict[str, Figures] = field(default_factory=dict)


def day_start(now: datetime) -> datetime:
    return datetime.combine(now.astimezone(IST).date(), time(), IST)


def summarise(session: Session, account: Account, now: datetime) -> Summary:
    strategies: dict[str, Figures] = defaultdict(Figures)
    for strategy, realised, fees in session.execute(
        select(Trade.strategy, func.sum(Position.realised), func.sum(Position.fees))
        .join(Position, Position.trade_id == Trade.id)
        .where(Trade.account_id == account.id)
        .group_by(Trade.strategy)
    ):
        strategies[strategy].realised, strategies[strategy].fees = realised, fees
    for strategy, margin in session.execute(
        select(Trade.strategy, func.sum(Trade.margin))
        .where(Trade.account_id == account.id, Trade.closed_at.is_(None))
        .group_by(Trade.strategy)
    ):
        strategies[strategy].margin = margin
    held = session.execute(
        select(Trade.strategy, Position)
        .join(Position, Position.trade_id == Trade.id)
        .where(Trade.account_id == account.id, Position.quantity != 0)
        .execution_options(populate_existing=True)
    ).all()
    known = contracts.load(session, {position.instrument_id for _, position in held}, now)
    for strategy, position in held:
        figures = strategies[strategy]
        figures.unrealised += unrealised(position)
        figures.is_stale |= is_old(position, known.get(position.instrument_id), now)

    opening: dict[str, Decimal] = {
        strategy: pnl
        for strategy, pnl in session.execute(
            select(RiskSnapshot.strategy, RiskSnapshot.pnl)
            .where(RiskSnapshot.account_id == account.id, RiskSnapshot.at < day_start(now))
            .distinct(RiskSnapshot.strategy)
            .order_by(RiskSnapshot.strategy, RiskSnapshot.at.desc())
        )
    }
    total = Figures()
    for strategy, figures in strategies.items():
        figures.pnl = figures.realised + figures.unrealised - figures.fees
        figures.day_pnl = figures.pnl - opening.get(strategy, ZERO)
        total.realised += figures.realised
        total.unrealised += figures.unrealised
        total.fees += figures.fees
        total.margin += figures.margin
        total.pnl += figures.pnl
        total.is_stale |= figures.is_stale
    total.day_pnl = total.pnl - opening.get("", ZERO)
    total.equity = account.capital + total.pnl
    peak = max(account.peak_equity, total.equity)
    total.drawdown_pct = (peak - total.equity) * 100 / peak
    return Summary(total, dict(strategies))
