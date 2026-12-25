"""The only ways to ask for an order or to stop trading. Each request is saved, and the
account's worker acts on it."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import Select, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from trading.core.audit import record
from trading.orders.ledger import lock_trade
from trading.orders.models import (
    ACTIVE_GROUPS,
    Account,
    GroupState,
    Halt,
    OrderEvent,
    OrderGroup,
    OrderLeg,
    Position,
    Purpose,
    RiskLimits,
    Trade,
)

NO_ENTRIES, CANCEL_ENTRIES, CLOSE_ALL = 1, 2, 3
MAX_LEGS = 8


class BadRequest(ValueError):
    """Safe to show to the user."""


@dataclass(frozen=True, slots=True)
class LegRequest:
    instrument_id: int
    side: str
    quantity: Decimal
    limit_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class EntryRequest:
    account_id: int
    legs: Sequence[LegRequest]
    strategy: str = "manual"
    name: str = "Manual trade"
    stop_loss: Decimal | None = None
    on_incomplete: str = "unwind"
    # An order that has not started by then is dropped. A limit order is cancelled then.
    valid_for: timedelta = timedelta(seconds=60)
    note: str | None = None
    # A stop order at the broker for everything bought: this far below what was paid, or at a
    # price. See stops.py.
    stop_order_pct: Decimal | None = None
    stop_order_price: Decimal | None = None
    is_intraday: bool = False

    @property
    def has_stop_order(self) -> bool:
        return self.stop_order_pct is not None or self.stop_order_price is not None

    @property
    def price_type(self) -> str:
        return "limit" if self.legs[0].limit_price is not None else "market"

    def check(self) -> None:
        if not 1 <= len(self.legs) <= MAX_LEGS:
            raise BadRequest(f"An order needs 1 to {MAX_LEGS} legs")
        if len({leg.instrument_id for leg in self.legs}) != len(self.legs):
            raise BadRequest("Each contract can only appear once")
        if any(leg.quantity <= 0 or leg.side not in ("buy", "sell") for leg in self.legs):
            raise BadRequest("Each leg needs a side and a quantity above zero")
        prices = [leg.limit_price for leg in self.legs if leg.limit_price is not None]
        if prices and len(self.legs) > 1:
            raise BadRequest("Limit prices only work with a single leg")
        if any(price <= 0 for price in prices):
            raise BadRequest("The limit price must be above zero")
        if self.stop_loss is not None and self.stop_loss <= 0:
            raise BadRequest("The stop loss must be above zero")
        if self.has_stop_order:
            self._check_stop_order()

    def _check_stop_order(self) -> None:
        if any(leg.side == "sell" for leg in self.legs):
            # Selling the bought cover at a stop would leave the sold option without any.
            raise BadRequest(
                "A stop order only works when every leg is bought. For this trade, use the stop"
                " loss for the whole trade, which closes all legs together"
            )
        if self.stop_order_pct is not None and self.stop_order_price is not None:
            raise BadRequest("Give the stop order a percentage or a price, not both")
        if self.stop_order_pct is not None and not 0 < self.stop_order_pct < 100:
            raise BadRequest("The stop order must be between 0 and 100% below the buying price")
        if self.stop_order_price is not None:
            limit = self.legs[0].limit_price
            if len(self.legs) > 1:
                raise BadRequest("With several legs, give the stop order as a percentage")
            if self.stop_order_price <= 0:
                raise BadRequest("The price of the stop order must be above zero")
            if limit is not None and self.stop_order_price >= limit:
                raise BadRequest("The stop order must be below the limit price")

    def fingerprint(self) -> bytes:
        content: list[object] = [
            self.account_id,
            self.strategy,
            str(self.stop_loss and self.stop_loss.normalize()),
            sorted(
                [
                    leg.instrument_id,
                    leg.side,
                    f"{leg.quantity.normalize():f}",
                    f"{leg.limit_price.normalize():f}" if leg.limit_price else "",
                ]
                for leg in self.legs
            ),
        ]
        if self.has_stop_order:
            content.append(
                [
                    f"{number.normalize():f}" if number is not None else ""
                    for number in (self.stop_order_pct, self.stop_order_price)
                ]
            )
        if self.is_intraday:
            content.append("intraday")
        return hashlib.sha256(json.dumps(content).encode()).digest()


def request_entry(
    session: Session,
    request: EntryRequest,
    *,
    key: str,
    source: str,
    by: str,
    now: datetime,
    trade: Trade | None = None,
) -> tuple[OrderGroup, bool]:
    """Queue a new trade, or an addition to one of the same account.

    The same key returns the first request instead of a second trade.
    """
    request.check()
    if (existing := _with_key(session, key, request)) is not None:
        return existing, False
    limits = session.get_one(RiskLimits, request.account_id)
    try:
        with session.begin_nested():
            if trade is None:
                trade = Trade(
                    account_id=request.account_id,
                    strategy=request.strategy,
                    name=request.name,
                    stop_loss=request.stop_loss,
                    stop_order_pct=request.stop_order_pct,
                    stop_order_price=request.stop_order_price,
                    stop_order_on=request.has_stop_order,
                    is_intraday=request.is_intraday,
                    margin=Decimal(0),
                    opened_at=now,
                )
                session.add(trade)
                session.flush()
            else:
                lock_trade(session, trade)
                trade.closed_at = None
            group = OrderGroup(
                account_id=request.account_id,
                trade_id=trade.id,
                dedupe_key=key,
                request_hash=request.fingerprint(),
                source=source,
                created_by=by,
                purpose=Purpose.ENTRY,
                state=GroupState.QUEUED,
                price_type=request.price_type,
                on_incomplete=request.on_incomplete,
                max_slippage_pct=limits.max_slippage_pct,
                cancel_requested=False,
                note=request.note,
                created_at=now,
                expires_at=now + request.valid_for,
            )
            session.add(group)
            session.flush()
            for leg in request.legs:
                session.add(
                    OrderLeg(
                        group_id=group.id,
                        instrument_id=leg.instrument_id,
                        side=leg.side,
                        quantity=leg.quantity,
                        limit_price=leg.limit_price,
                        filled=Decimal(0),
                        tries=0,
                    )
                )
            add_event(session, group, "requested", f"From {source}")
    except IntegrityError:
        # Another request with this key arrived at the same moment.
        if (existing := _with_key(session, key, request)) is None:
            raise
        return existing, False
    return group, True


def _with_key(session: Session, key: str, request: EntryRequest) -> OrderGroup | None:
    group = session.scalar(select(OrderGroup).where(OrderGroup.dedupe_key == key))
    if group is not None and group.request_hash != request.fingerprint():
        raise BadRequest("That key was already used for a different order")
    return group


def request_exit(
    session: Session,
    trade: Trade,
    *,
    source: str,
    by: str,
    note: str,
    now: datetime,
    only: Mapping[int, Decimal] | None = None,
) -> tuple[OrderGroup, bool]:
    """Queue the closing of a trade, or of `only` some contracts and how many of each.

    A trade has one exit at a time. If one is in progress, this adds to it, and closing
    everything takes over from closing a part. When everything is closed, the worker decides
    what to sell from the position it finds, once any entry still in progress has stopped.
    """
    if only is None:
        session.execute(
            update(OrderGroup)
            .where(
                OrderGroup.trade_id == trade.id,
                OrderGroup.purpose == Purpose.ENTRY,
                OrderGroup.state.in_(ACTIVE_GROUPS),
            )
            .values(cancel_requested=True)
        )
    limits = session.get_one(RiskLimits, trade.account_id)
    active = select(OrderGroup).where(
        OrderGroup.trade_id == trade.id,
        OrderGroup.purpose == Purpose.EXIT,
        OrderGroup.state.in_(ACTIVE_GROUPS),
    )
    if (existing := _add_to_exit(session, active, note, only)) is not None:
        return existing, False
    try:
        with session.begin_nested():
            group = OrderGroup(
                account_id=trade.account_id,
                trade_id=trade.id,
                dedupe_key=f"exit:{trade.id}:{now.timestamp()}",
                request_hash=b"",
                source=source,
                created_by=by,
                purpose=Purpose.EXIT,
                state=GroupState.QUEUED,
                price_type="market",
                on_incomplete="keep",
                max_slippage_pct=limits.max_slippage_pct,
                cancel_requested=False,
                closes_all=only is None,
                note=note,
                created_at=now,
            )
            session.add(group)
            session.flush()
            if only is not None:
                _add_exit_legs(session, group, only)
            add_event(session, group, "requested", note)
    except IntegrityError:
        if (existing := _add_to_exit(session, active, note, only)) is None:
            raise
        return existing, False
    return group, True


def _add_to_exit(
    session: Session,
    active: Select[OrderGroup],
    note: str,
    only: Mapping[int, Decimal] | None,
) -> OrderGroup | None:
    # The lock keeps the worker from finishing the exit before it has seen the addition.
    group = session.scalar(
        active.with_for_update(key_share=True).execution_options(populate_existing=True)
    )
    if group is None or group.closes_all:
        return group
    if only is None:
        group.closes_all = True
    else:
        _add_exit_legs(session, group, only)
    add_event(session, group, "extended", note)
    session.flush()
    return group


def _add_exit_legs(session: Session, group: OrderGroup, only: Mapping[int, Decimal]) -> None:
    for instrument_id, quantity in only.items():
        leg = session.scalar(
            select(OrderLeg)
            .where(OrderLeg.group_id == group.id, OrderLeg.instrument_id == instrument_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if leg is not None:
            leg.quantity += quantity
            continue
        held = session.get_one(Position, (group.trade_id, instrument_id), populate_existing=True)
        session.add(
            OrderLeg(
                group_id=group.id,
                instrument_id=instrument_id,
                side="sell" if held.quantity > 0 else "buy",
                quantity=quantity,
                filled=Decimal(0),
                tries=0,
            )
        )
    session.flush()


def add_event(
    session: Session, group: OrderGroup, what: str, detail: str, order_id: int | None = None
) -> None:
    session.add(OrderEvent(group_id=group.id, order_id=order_id, what=what, detail=detail))


def halt(
    session: Session,
    *,
    level: int,
    reason: str,
    by: str,
    now: datetime,
    account_id: int | None = None,
    strategy: str | None = None,
    rule: str | None = None,
    until: datetime | None = None,
) -> Halt:
    """Stop trading. The workers keep enforcing it until it is cleared."""
    row = Halt(
        level=level,
        reason=reason,
        set_by=by,
        set_at=now,
        account_id=account_id,
        strategy=strategy,
        rule=rule,
        until=until,
    )
    session.add(row)
    record(
        session, by, "halt.set", level=level, account=account_id, strategy=strategy, reason=reason
    )
    return row


def active_halts(session: Session, account_id: int, now: datetime) -> list[Halt]:
    return list(
        session.scalars(
            select(Halt)
            .where(
                Halt.cleared_at.is_(None),
                or_(Halt.until.is_(None), Halt.until > now),
                or_(Halt.account_id.is_(None), Halt.account_id == account_id),
            )
            .order_by(Halt.level.desc(), Halt.id)
        )
    )


def halt_for(halts: Sequence[Halt], strategy: str) -> Halt | None:
    """The strictest halt covering a strategy."""
    return next((halt for halt in halts if halt.strategy in (None, strategy)), None)


def add_account(session: Session, account: Account) -> None:
    session.add(account)
    session.flush()
    # Real money starts with the smallest size there is.
    session.add(RiskLimits(account_id=account.id, max_lots=1 if account.is_live else None))
