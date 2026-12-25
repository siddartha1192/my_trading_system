"""What accounts made and lost: one day in detail, and many days together."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from math import sqrt
from typing import Any

import numpy as np
from sqlalchemy import ColumnElement, Date, case, cast, func, select
from sqlalchemy.orm import Session

from trading.core.config import IST
from trading.instruments.models import Instrument, Market
from trading.orders.ledger import summarise
from trading.orders.models import (
    Account,
    Fill,
    GroupState,
    Halt,
    Order,
    OrderGroup,
    OrderLeg,
    Position,
    Purpose,
    RiskSnapshot,
    Trade,
)
from trading.risk.models import ExposureSnapshot

ZERO = Decimal(0)
_FEW_DAYS = 20


def bounds(day: date) -> tuple[datetime, datetime]:
    """A day starts and ends at midnight in India, for every market."""
    start = datetime.combine(day, time(), IST)
    return start, start + timedelta(days=1)


def _day_of(moment: Any) -> ColumnElement[date]:
    return cast(func.timezone("Asia/Kolkata", moment), Date)


@dataclass(frozen=True, slots=True)
class _Books:
    """Totals since the account was added, at one moment."""

    pnl: Decimal = ZERO
    fees: Decimal = ZERO


def _books_before(session: Session, account_id: int, moment: datetime) -> dict[str, _Books]:
    """By strategy, with the whole account under an empty name."""
    return {
        strategy: _Books(pnl, fees)
        for strategy, pnl, fees in session.execute(
            select(RiskSnapshot.strategy, RiskSnapshot.pnl, RiskSnapshot.fees)
            .where(RiskSnapshot.account_id == account_id, RiskSnapshot.at < moment)
            .distinct(RiskSnapshot.strategy)
            .order_by(RiskSnapshot.strategy, RiskSnapshot.at.desc())
        ).tuples()
    }


def _books_at_end(
    session: Session, account: Account, end: datetime, now: datetime
) -> dict[str, _Books]:
    """The last figures saved before `end`, or those of this moment if it is still to come."""
    if now >= end:
        return _books_before(session, account.id, end)
    summary = summarise(session, account, now)
    figures = {"": summary.account, **summary.strategies}
    return {name: _Books(row.pnl, row.fees) for name, row in figures.items()}


def day(session: Session, account: Account, wanted: date, now: datetime) -> dict[str, Any]:
    start, end = bounds(wanted)
    opening = _books_before(session, account.id, start)
    closing = _books_at_end(session, account, end, now) if now >= start else opening
    course = session.execute(
        select(RiskSnapshot.at, RiskSnapshot.day_pnl, RiskSnapshot.margin, RiskSnapshot.is_stale)
        .where(
            RiskSnapshot.account_id == account.id,
            RiskSnapshot.strategy == "",
            RiskSnapshot.at >= start,
            RiskSnapshot.at < end,
        )
        .order_by(RiskSnapshot.at)
    ).all()
    exposures = session.scalars(
        select(ExposureSnapshot)
        .where(
            ExposureSnapshot.account_id == account.id,
            ExposureSnapshot.at >= start,
            ExposureSnapshot.at < end,
        )
        .order_by(ExposureSnapshot.at)
    ).all()
    results = {
        name: (
            books.pnl - opening.get(name, _Books()).pnl,
            books.fees - opening.get(name, _Books()).fees,
        )
        for name, books in closing.items()
    }
    net, fees = results.pop("", (ZERO, ZERO))
    fills = day_fills(session, account.id, wanted)
    return {
        "day": wanted,
        "account_id": account.id,
        "account": account.name,
        "currency": account.currency,
        "is_live": account.is_live,
        "matched_at": account.matched_at,
        # Without records the system was off, and a result of zero would be wrong.
        "is_recorded": bool(course),
        "is_estimate": bool(course) and course[-1].is_stale,
        "opening_equity": account.capital + opening.get("", _Books()).pnl,
        "closing_equity": account.capital + closing.get("", _Books()).pnl,
        "net": net,
        "charges": fees,
        "gross": net + fees,
        "lowest": min((row.day_pnl for row in course), default=ZERO),
        "highest": max((row.day_pnl for row in course), default=ZERO),
        "most_margin": max((row.margin for row in course), default=ZERO),
        "worst_exposure": min((row.worst for row in exposures), default=None),
        "most_at_risk": max(
            (row.loss_99 for row in exposures if row.loss_99 is not None), default=None
        ),
        "course": [{"at": row.at, "value": row.day_pnl} for row in _thin(course)],
        "strategies": sorted(
            (
                {"name": name, "net": result, "charges": charged}
                for name, (result, charged) in results.items()
                if result or charged
            ),
            key=lambda row: row["net"],
        ),
        **_traded(fills),
        **_orders(session, account.id, start, end),
        "trades": _trades(session, account.id, start, end),
        "held": _held(session, account.id, end),
        "stops": _halts(session, account.id, start, end),
    }


def _thin(rows: Any) -> Any:
    """Few enough points for a chart, always with the last one."""
    step = max(len(rows) // 240, 1)
    return [row for n, row in enumerate(rows) if n % step == 0 or n == len(rows) - 1]


@dataclass(frozen=True, slots=True)
class DayFill:
    at: datetime
    trade: str
    strategy: str
    instrument: str
    side: str
    quantity: Decimal
    price: Decimal
    value: Decimal
    fee: Decimal
    source: str
    order_id: str | None  # the broker's own number


def day_fills(session: Session, account_id: int, wanted: date) -> list[DayFill]:
    start, end = bounds(wanted)
    rows = session.execute(
        select(Fill, Trade, Instrument.key, Position.multiplier, Order.broker_order_id)
        .join(Trade, Trade.id == Fill.trade_id)
        .join(Instrument, Instrument.id == Fill.instrument_id)
        .join(
            Position,
            (Position.trade_id == Fill.trade_id) & (Position.instrument_id == Fill.instrument_id),
        )
        .outerjoin(Order, Order.id == Fill.order_id)
        .where(Fill.account_id == account_id, Fill.at >= start, Fill.at < end)
        .order_by(Fill.at, Fill.id)
    ).tuples()
    return [
        DayFill(
            fill.at,
            trade.name,
            trade.strategy,
            key,
            fill.side,
            fill.quantity,
            fill.price,
            fill.quantity * fill.price * multiplier,
            fill.fee,
            fill.source,
            order_id,
        )
        for fill, trade, key, multiplier, order_id in rows
    ]


def _traded(fills: list[DayFill]) -> dict[str, Any]:
    """The totals that a broker's contract note also shows."""
    return {
        "fills": len(fills),
        "bought": sum((fill.value for fill in fills if fill.side == "buy"), ZERO),
        "sold": sum((fill.value for fill in fills if fill.side == "sell"), ZERO),
        "fill_charges": sum((fill.fee for fill in fills), ZERO),
    }


def _orders(session: Session, account_id: int, start: datetime, end: datetime) -> dict[str, Any]:
    groups = session.execute(
        select(OrderGroup, Trade.name)
        .join(Trade, Trade.id == OrderGroup.trade_id)
        .where(
            OrderGroup.account_id == account_id,
            OrderGroup.created_at >= start,
            OrderGroup.created_at < end,
        )
        .order_by(OrderGroup.id)
    ).tuples()
    counts: dict[str, int] = defaultdict(int)
    refused = []
    for group, name in groups:
        if group.purpose == Purpose.STOP:  # it only counts once it has sold something
            counts["stopped"] += group.state == GroupState.FILLED
            continue
        counts["asked"] += 1
        counts["stopped"] += group.source == "stop_loss" and group.purpose == Purpose.EXIT
        if group.state == GroupState.FILLED:
            counts["filled"] += 1
        elif group.state in (GroupState.REJECTED, GroupState.FAILED, GroupState.EXPIRED):
            refused.append({"at": group.created_at, "trade": name, "reason": group.outcome or ""})
    # What waiting for the fill cost, against the price when the order was started.
    slippage = ZERO
    for side, filled, average, arrival, multiplier in session.execute(
        select(
            Order.side,
            Order.filled,
            Order.average_price,
            OrderLeg.arrival_price,
            Position.multiplier,
        )
        .join(OrderLeg, OrderLeg.id == Order.leg_id)
        .join(OrderGroup, OrderGroup.id == OrderLeg.group_id)
        .join(
            Position,
            (Position.trade_id == OrderGroup.trade_id)
            & (Position.instrument_id == Order.instrument_id),
        )
        .where(
            Order.account_id == account_id,
            Order.submitted_at >= start,
            Order.submitted_at < end,
            Order.filled > 0,
        )
    ).tuples():
        if average is not None and arrival is not None:
            slippage += (
                (average - arrival) * (1 if side == "buy" else -1) * filled * (multiplier or 1)
            )
    return {
        "orders": counts["asked"],
        "orders_filled": counts["filled"],
        "stops_reached": counts["stopped"],
        "refused": refused,
        "slippage": slippage,
    }


def _trades(
    session: Session, account_id: int, start: datetime, end: datetime
) -> list[dict[str, Any]]:
    """Those that ended on the day, with their whole result."""
    rows = session.execute(
        select(Trade, func.sum(Position.realised - Position.fees), func.sum(Position.fees))
        .join(Position, Position.trade_id == Trade.id)
        .where(Trade.account_id == account_id, Trade.closed_at >= start, Trade.closed_at < end)
        .group_by(Trade.id)
        .order_by(Trade.closed_at)
    ).tuples()
    return [
        {
            "id": trade.id,
            "name": trade.name,
            "strategy": trade.strategy,
            "opened_at": trade.opened_at,
            "closed_at": trade.closed_at,
            "net": net,
            "charges": fees,
        }
        for trade, net, fees in rows
    ]


def _held(session: Session, account_id: int, end: datetime) -> list[dict[str, Any]]:
    """What was open when the day ended, worked out from the fills until then."""
    signed = func.sum(case((Fill.side == "buy", Fill.quantity), else_=-Fill.quantity))
    rows = session.execute(
        select(Trade.name, Instrument.key, signed)
        .join(Trade, Trade.id == Fill.trade_id)
        .join(Instrument, Instrument.id == Fill.instrument_id)
        .where(Fill.account_id == account_id, Fill.at < end)
        .group_by(Trade.id, Trade.name, Instrument.key)
        .having(signed != 0)
        .order_by(Trade.id, Instrument.key)
    ).tuples()
    return [{"trade": name, "instrument": key, "quantity": held} for name, key, held in rows]


def _halts(session: Session, account_id: int, start: datetime, end: datetime) -> list[Any]:
    rows = session.scalars(
        select(Halt)
        .where(
            (Halt.account_id == account_id) | Halt.account_id.is_(None),
            Halt.set_at >= start,
            Halt.set_at < end,
        )
        .order_by(Halt.id)
    )
    return [{"at": row.set_at, "reason": row.reason, "by": row.set_by} for row in rows]


def period(
    session: Session, account: Account, first: date, last: date, now: datetime
) -> dict[str, Any]:
    """Results by day from `first` to `last`, and what they add up to."""
    start, end = bounds(first)[0], bounds(last)[1]
    opening = _books_before(session, account.id, start)
    closing = _books_at_end(session, account, end, now)
    local = _day_of(RiskSnapshot.at)
    rows = session.execute(
        select(local, RiskSnapshot.pnl, RiskSnapshot.fees)
        .where(
            RiskSnapshot.account_id == account.id,
            RiskSnapshot.strategy == "",
            RiskSnapshot.at >= start,
            RiskSnapshot.at < end,
        )
        .distinct(local)
        .order_by(local, RiskSnapshot.at.desc())
    ).tuples()
    before = opening.get("", _Books())
    days: list[dict[str, Any]] = []
    for on, pnl, fees in rows:
        if now < end and on == now.astimezone(IST).date():
            pnl, fees = closing[""].pnl, closing[""].fees
        days.append(
            {
                "day": on,
                "net": pnl - before.pnl,
                "charges": fees - before.fees,
                "equity": account.capital + pnl,
            }
        )
        before = _Books(pnl, fees)
    months: dict[str, list[Decimal]] = defaultdict(list)
    for row in days:
        months[f"{row['day']:%Y-%m}"].append(row["net"])
    return {
        "currency": account.currency,
        "capital": account.capital,
        "days": days,
        "summary": _summary(account, days, opening.get("", _Books()).pnl),
        "months": [
            {"month": month, "net": sum(nets, ZERO), "days": len(nets)}
            for month, nets in months.items()
        ],
        "strategies": sorted(
            (
                found
                for name, books in closing.items()
                if name
                and (found := _strategy(session, account.id, name, books, opening, start, end))
            ),
            key=lambda row: row["net"],
            reverse=True,
        ),
        "trades": _trade_figures(_closed(session, account.id, None, start, end)),
    }


def _summary(
    account: Account, days: list[dict[str, Any]], opening: Decimal
) -> dict[str, Any] | None:
    if not days:
        return None
    # A day on which nothing was made or lost had no trade. It must not calm the figures down.
    active = [row for row in days if row["net"] or row["charges"]]
    nets = np.array([float(row["net"]) for row in active])
    start = float(account.capital + opening)
    peak, peak_day, fall, fall_from, fall_day = start, None, 0.0, None, None
    for row in days:
        equity = float(row["equity"])
        if equity > peak:
            peak, peak_day = equity, row["day"]
        elif peak - equity > fall:
            fall, fall_from, fall_day, fall_peak = peak - equity, peak_day, row["day"], peak
    best, lowest = (
        (max(active, key=lambda row: row["net"]), min(active, key=lambda row: row["net"]))
        if active
        else (None, None)
    )
    spread = float(nets.std(ddof=1)) if len(nets) > 1 else 0.0
    a_year = 365 if account.market == Market.CRYPTO else 252
    net = sum((row["net"] for row in days), ZERO)
    return {
        "net": net,
        "charges": sum((row["charges"] for row in days), ZERO),
        "return_pct": float(net) / start * 100 if start > 0 else None,
        "days": len(active),
        "days_gained": int((nets > 0).sum()),
        "average_day": float(nets.mean()) if len(nets) else 0.0,
        "best_day": {"day": best["day"], "net": best["net"]} if best else None,
        "worst_day": {"day": lowest["day"], "net": lowest["net"]} if lowest else None,
        "deepest_fall": fall,
        "deepest_fall_pct": fall / fall_peak * 100 if fall else 0.0,
        "fell_from": fall_from,
        "fell_until": fall_day,
        # Fewer days than this say nothing about a year.
        "sharpe": float(nets.mean()) / spread * sqrt(a_year)
        if len(nets) >= _FEW_DAYS and spread
        else None,
    }


def _closed(
    session: Session, account_id: int, strategy: str | None, start: datetime, end: datetime
) -> list[float]:
    query = (
        select(func.sum(Position.realised - Position.fees))
        .join(Trade, Trade.id == Position.trade_id)
        .where(Trade.account_id == account_id, Trade.closed_at >= start, Trade.closed_at < end)
        .group_by(Trade.id)
    )
    if strategy is not None:
        query = query.where(Trade.strategy == strategy)
    return [float(net) for net in session.scalars(query)]


def _trade_figures(nets: list[float]) -> dict[str, Any]:
    gains, losses = [n for n in nets if n > 0], [n for n in nets if n < 0]
    return {
        "count": len(nets),
        "gained": len(gains),
        "average_gain": sum(gains) / len(gains) if gains else None,
        "average_loss": sum(losses) / len(losses) if losses else None,
        "profit_factor": sum(gains) / -sum(losses) if gains and losses else None,
    }


def _strategy(
    session: Session,
    account_id: int,
    name: str,
    closing: _Books,
    opening: dict[str, _Books],
    start: datetime,
    end: datetime,
) -> dict[str, Any] | None:
    before = opening.get(name, _Books())
    net, fees = closing.pnl - before.pnl, closing.fees - before.fees
    if not net and not fees:
        return None
    figures = _trade_figures(_closed(session, account_id, name, start, end))
    return {"name": name, "net": net, "charges": fees, **figures}
