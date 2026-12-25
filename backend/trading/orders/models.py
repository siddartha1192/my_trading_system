from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from trading.core.db import Base

Money = Numeric(24, 8)
Percent = Numeric(6, 3)
Moment = DateTime(timezone=True)


class AccountKind(StrEnum):
    PAPER = "paper"
    DELTA_TESTNET = "delta_testnet"
    DELTA_LIVE = "delta_live"
    FYERS_LIVE = "fyers_live"
    ZERODHA_LIVE = "zerodha_live"
    KOTAK_LIVE = "kotak_live"


# These use a login made every day in the dashboard. Each broker has one, so one account each.
LOGIN_KINDS = (AccountKind.FYERS_LIVE, AccountKind.ZERODHA_LIVE, AccountKind.KOTAK_LIVE)
LIVE_KINDS = (AccountKind.DELTA_LIVE, *LOGIN_KINDS)


OUTSIDE = "outside"  # the strategy of trades that were not made by this system


class Purpose(StrEnum):
    ENTRY = "entry"
    EXIT = "exit"
    STOP = "stop"  # waits at the broker to sell what was bought, if its price falls


class GroupState(StrEnum):
    QUEUED = "queued"
    WORKING = "working"
    FILLED = "filled"
    PARTIAL = "partial"  # ended with less than was asked for
    REJECTED = "rejected"  # by our own risk checks
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    FAILED = "failed"  # ended with nothing filled


ACTIVE_GROUPS = (GroupState.QUEUED, GroupState.WORKING)


class OrderState(StrEnum):
    SUBMITTING = "submitting"  # saved, and may or may not have reached the broker
    UNKNOWN = "unknown"  # the broker's answer was lost
    OPEN = "open"
    PARTIAL = "partial"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


UNCLEAR_ORDERS = (OrderState.SUBMITTING, OrderState.UNKNOWN)
LIVE_ORDERS = (OrderState.OPEN, OrderState.PARTIAL)
_ACTIVE_GROUP_SQL = "state IN ('queued', 'working')"
_ACTIVE_ORDER_SQL = "state IN ('submitting', 'unknown', 'open', 'partial')"


class Account(Base):
    """One place orders can be sent. An account that uses real money starts switched off."""

    __tablename__ = "broker_accounts"
    __table_args__ = (
        CheckConstraint(
            "(kind = 'paper') OR (kind IN ('delta_testnet', 'delta_live') AND market = 'crypto')"
            " OR (kind IN ('fyers_live', 'zerodha_live', 'kotak_live') AND market = 'india')",
            name="kind",
        ),
        CheckConstraint("capital > 0", name="capital"),
        CheckConstraint(
            "(kind IN ('delta_testnet', 'delta_live')) = (api_key_encrypted IS NOT NULL) AND"
            " (kind IN ('delta_testnet', 'delta_live')) = (api_secret_encrypted IS NOT NULL)",
            name="keys",
        ),
        Index(
            "uq_broker_accounts_one_login",
            "kind",
            unique=True,
            postgresql_where=text("kind IN ('fyers_live', 'zerodha_live', 'kotak_live')"),
        ),
    )

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(60), unique=True)
    kind: Mapped[str] = mapped_column(String(20))
    market: Mapped[str] = mapped_column(String(10))
    currency: Mapped[str] = mapped_column(String(3))
    # What the user lets the system trade with. Every limit is a share of this plus profit.
    capital: Mapped[Decimal] = mapped_column(Money)
    peak_equity: Mapped[Decimal] = mapped_column(Money)
    api_key_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    api_secret_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    is_active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(Moment, server_default=func.now())
    worker_seen_at: Mapped[datetime | None] = mapped_column(Moment)
    # When our positions last agreed with the broker's.
    matched_at: Mapped[datetime | None] = mapped_column(Moment)
    broker_funds: Mapped[Decimal | None] = mapped_column(Money)
    # The last day whose result was sent as an alert.
    reported_day: Mapped[date | None]

    @property
    def is_live(self) -> bool:
        """Does it trade real money?"""
        return self.kind in LIVE_KINDS


class AccountProblem(Base):
    """Something that stops new entries on an account until it is resolved."""

    __tablename__ = "account_problems"

    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), primary_key=True)
    code: Mapped[str] = mapped_column(String(20), primary_key=True)
    message: Mapped[str]
    # The user has asked us to accept the broker's record.
    accept_broker: Mapped[bool] = mapped_column(default=False)
    since: Mapped[datetime] = mapped_column(Moment, server_default=func.now())


class RiskLimits(Base):
    __tablename__ = "risk_limits"

    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), primary_key=True)
    risk_per_trade_pct: Mapped[Decimal] = mapped_column(Percent, default=Decimal(1))
    strategy_day_loss_pct: Mapped[Decimal] = mapped_column(Percent, default=Decimal(2))
    day_loss_pct: Mapped[Decimal] = mapped_column(Percent, default=Decimal(3))
    drawdown_halve_pct: Mapped[Decimal] = mapped_column(Percent, default=Decimal(10))
    drawdown_stop_pct: Mapped[Decimal] = mapped_column(Percent, default=Decimal(15))
    margin_used_pct: Mapped[Decimal] = mapped_column(Percent, default=Decimal(60))
    max_slippage_pct: Mapped[Decimal] = mapped_column(Percent, default=Decimal(2))
    max_entries_per_minute: Mapped[int] = mapped_column(SmallInteger, default=10)
    allow_naked_options: Mapped[bool] = mapped_column(default=False)
    # The most lots of one future or option in an order. None means no such limit.
    max_lots: Mapped[int | None]
    # How far below the buying price the order page suggests a stop order. None suggests none.
    stop_order_pct: Mapped[Decimal | None] = mapped_column(Percent)
    # Whether the order page suggests intraday.
    prefers_intraday: Mapped[bool] = mapped_column(default=False, server_default=text("false"))


class Trade(Base):
    """An entry, everything it leads to, and its result."""

    __tablename__ = "trades"
    __table_args__ = (
        Index("ix_trades_open", "account_id", postgresql_where=text("closed_at IS NULL")),
        Index("ix_trades_closed", "account_id", "closed_at"),
        CheckConstraint(
            "stop_order_pct IS NULL OR stop_order_price IS NULL", name="one_kind_of_stop_order"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id))
    strategy: Mapped[str] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(120))
    # The whole trade is closed when its open loss reaches this.
    stop_loss: Mapped[Decimal | None] = mapped_column(Money)
    # What was bought is sold when its own price falls this far below the average paid, or to
    # this price. See stops.py.
    stop_order_pct: Mapped[Decimal | None] = mapped_column(Percent)
    # Its orders go out as intraday, so the broker closes it on the same day. See intraday.py.
    is_intraday: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    stop_order_price: Mapped[Decimal | None] = mapped_column(Money)
    # Whether an order waits at the broker for that. If not, only this system watches.
    stop_order_on: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    margin: Mapped[Decimal] = mapped_column(Money, default=Decimal(0))
    risk: Mapped[Decimal | None] = mapped_column(Money)
    opened_at: Mapped[datetime] = mapped_column(Moment, server_default=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(Moment)


class OrderGroup(Base):
    """One decision to trade. Rows that are queued or working are the order queue."""

    __tablename__ = "order_groups"
    __table_args__ = (
        Index(
            "ix_order_groups_queue", "account_id", "id", postgresql_where=text(_ACTIVE_GROUP_SQL)
        ),
        # Two requests to close the same trade must not both sell it.
        Index(
            "uq_order_groups_one_exit",
            "trade_id",
            unique=True,
            postgresql_where=text(f"purpose = 'exit' AND {_ACTIVE_GROUP_SQL}"),
        ),
        # Two of these would sell the same thing twice.
        Index(
            "uq_order_groups_one_stop",
            "trade_id",
            unique=True,
            postgresql_where=text(f"purpose = 'stop' AND {_ACTIVE_GROUP_SQL}"),
        ),
        CheckConstraint("purpose <> 'entry' OR expires_at IS NOT NULL", name="entries_expire"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id))
    trade_id: Mapped[int] = mapped_column(ForeignKey(Trade.id), index=True)
    # The same signal always carries the same key, so it can only be accepted once.
    dedupe_key: Mapped[str] = mapped_column(String(120), unique=True)
    request_hash: Mapped[bytes] = mapped_column(LargeBinary)
    source: Mapped[str] = mapped_column(String(20))
    created_by: Mapped[str] = mapped_column(String(320))
    purpose: Mapped[str] = mapped_column(String(10))
    state: Mapped[str] = mapped_column(String(10), default=GroupState.QUEUED)
    price_type: Mapped[str] = mapped_column(String(10), default="market")  # market, limit
    on_incomplete: Mapped[str] = mapped_column(String(10), default="unwind")  # unwind, keep
    max_slippage_pct: Mapped[Decimal] = mapped_column(Percent)
    cancel_requested: Mapped[bool] = mapped_column(default=False)
    # An exit normally closes the whole trade. Otherwise its legs say what to close.
    closes_all: Mapped[bool] = mapped_column(default=True, server_default=text("true"))
    # Why it was asked for, and how it ended.
    note: Mapped[str | None]
    outcome: Mapped[str | None]
    checks: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(Moment, server_default=func.now())
    expires_at: Mapped[datetime | None] = mapped_column(Moment)
    started_at: Mapped[datetime | None] = mapped_column(Moment)
    finished_at: Mapped[datetime | None] = mapped_column(Moment)
    warned_at: Mapped[datetime | None] = mapped_column(Moment)


class OrderLeg(Base):
    """One contract within a group. It may take several orders to fill."""

    __tablename__ = "order_legs"
    __table_args__ = (
        UniqueConstraint("group_id", "instrument_id"),
        CheckConstraint("quantity >= 0 AND filled BETWEEN 0 AND quantity", name="quantities"),
        CheckConstraint("side IN ('buy', 'sell')", name="side"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey(OrderGroup.id))
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"))
    side: Mapped[str] = mapped_column(String(4))
    quantity: Mapped[Decimal] = mapped_column(Money)
    filled: Mapped[Decimal] = mapped_column(Money, default=Decimal(0))
    limit_price: Mapped[Decimal | None] = mapped_column(Money)
    # The market price when we first tried, or the price a stop order waits for. Slippage is
    # measured from here.
    arrival_price: Mapped[Decimal | None] = mapped_column(Money)
    tries: Mapped[int] = mapped_column(SmallInteger, default=0)
    next_try_at: Mapped[datetime | None] = mapped_column(Moment)
    failure: Mapped[str | None]


class Order(Base):
    """One order sent to a broker. It is saved before it is sent."""

    __tablename__ = "orders"
    __table_args__ = (
        Index("ix_orders_active", "account_id", postgresql_where=text(_ACTIVE_ORDER_SQL)),
        # At most one order per leg can be working, which is what stops double fills.
        Index(
            "uq_orders_one_active", "leg_id", unique=True, postgresql_where=text(_ACTIVE_ORDER_SQL)
        ),
        CheckConstraint("quantity > 0 AND filled BETWEEN 0 AND quantity", name="quantities"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id))
    leg_id: Mapped[int] = mapped_column(ForeignKey(OrderLeg.id), index=True)
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"))
    # Sent to the broker with the order, so the order can always be found again.
    reference: Mapped[str] = mapped_column(String(20), unique=True)
    broker_order_id: Mapped[str | None] = mapped_column(String(64))
    side: Mapped[str] = mapped_column(String(4))
    quantity: Mapped[Decimal] = mapped_column(Money)
    limit_price: Mapped[Decimal] = mapped_column(Money)
    # It only joins the market once the price has reached this.
    trigger_price: Mapped[Decimal | None] = mapped_column(Money)
    rests: Mapped[bool]  # stays in the market until filled, instead of filling at once or not
    reduce_only: Mapped[bool]
    state: Mapped[str] = mapped_column(String(10), default=OrderState.SUBMITTING)
    filled: Mapped[Decimal] = mapped_column(Money, default=Decimal(0))
    average_price: Mapped[Decimal | None] = mapped_column(Money)
    fee: Mapped[Decimal] = mapped_column(Money, default=Decimal(0))
    reason: Mapped[str | None]
    submitted_at: Mapped[datetime] = mapped_column(Moment)
    updated_at: Mapped[datetime] = mapped_column(Moment)


class OrderEvent(Base):
    """Everything that happened to a group. A database trigger rejects changes."""

    __tablename__ = "order_events"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey(OrderGroup.id), index=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey(Order.id))
    at: Mapped[datetime] = mapped_column(Moment, server_default=func.clock_timestamp())
    what: Mapped[str] = mapped_column(String(20))
    detail: Mapped[str]


class Fill(Base):
    __tablename__ = "fills"
    __table_args__ = (UniqueConstraint("trade_id", "fill_key"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id))
    trade_id: Mapped[int] = mapped_column(ForeignKey(Trade.id))
    order_id: Mapped[int | None] = mapped_column(ForeignKey(Order.id), index=True)
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"))
    # Names the event, so that the same fill can never be counted twice.
    fill_key: Mapped[str] = mapped_column(String(80))
    source: Mapped[str] = mapped_column(String(12))  # order, settlement, outside, matched
    side: Mapped[str] = mapped_column(String(4))
    quantity: Mapped[Decimal] = mapped_column(Money)
    price: Mapped[Decimal] = mapped_column(Money)
    fee: Mapped[Decimal] = mapped_column(Money)
    at: Mapped[datetime] = mapped_column(Moment)


class Position(Base):
    """What a trade holds in one contract. Sold contracts are negative."""

    __tablename__ = "positions"
    __table_args__ = (
        Index("ix_positions_open", "account_id", postgresql_where=text("quantity <> 0")),
    )

    trade_id: Mapped[int] = mapped_column(ForeignKey(Trade.id), primary_key=True)
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id))
    quantity: Mapped[Decimal] = mapped_column(Money, default=Decimal(0))
    average_price: Mapped[Decimal] = mapped_column(Money, default=Decimal(0))
    multiplier: Mapped[Decimal] = mapped_column(Money)
    realised: Mapped[Decimal] = mapped_column(Money, default=Decimal(0))
    fees: Mapped[Decimal] = mapped_column(Money, default=Decimal(0))
    mark: Mapped[Decimal | None] = mapped_column(Money)
    mark_at: Mapped[datetime | None] = mapped_column(Moment)
    spot: Mapped[Decimal | None] = mapped_column(Money)  # the underlying's price at the time
    # Where the user has moved its stop order to.
    stop_price: Mapped[Decimal | None] = mapped_column(Money)


class Halt(Base):
    """The kill switch. Without an account or a strategy it covers everything."""

    __tablename__ = "halts"
    __table_args__ = (
        CheckConstraint("level BETWEEN 1 AND 3", name="level"),
        Index("ix_halts_active", "id", postgresql_where=text("cleared_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    level: Mapped[int] = mapped_column(SmallInteger)  # 1 no entries, 2 also cancel, 3 also close
    account_id: Mapped[int | None] = mapped_column(ForeignKey(Account.id))
    strategy: Mapped[str | None] = mapped_column(String(40))
    reason: Mapped[str]
    rule: Mapped[str | None] = mapped_column(String(20))  # set when a limit caused it
    set_by: Mapped[str] = mapped_column(String(320))
    set_at: Mapped[datetime] = mapped_column(Moment, server_default=func.now())
    until: Mapped[datetime | None] = mapped_column(Moment)
    cleared_at: Mapped[datetime | None] = mapped_column(Moment)
    cleared_by: Mapped[str | None] = mapped_column(String(320))


class RiskSnapshot(Base):
    """Saved every 3 minutes. An empty strategy means the whole account."""

    __tablename__ = "risk_snapshots"

    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), primary_key=True)
    strategy: Mapped[str] = mapped_column(String(40), primary_key=True)
    at: Mapped[datetime] = mapped_column(Moment, primary_key=True)
    pnl: Mapped[Decimal] = mapped_column(Money)  # since the account was added, after fees
    realised: Mapped[Decimal] = mapped_column(Money)
    unrealised: Mapped[Decimal] = mapped_column(Money)
    fees: Mapped[Decimal] = mapped_column(Money)
    day_pnl: Mapped[Decimal] = mapped_column(Money)
    margin: Mapped[Decimal] = mapped_column(Money)
    drawdown_pct: Mapped[Decimal] = mapped_column(Percent)
    is_stale: Mapped[bool]  # a price was missing or old, so the figures are estimates


class PaperOrder(Base):
    """The paper broker's own books. The order engine only sees them through the broker
    interface, so paper trading exercises the same recovery paths as a real broker."""

    __tablename__ = "paper_orders"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), index=True)
    reference: Mapped[str] = mapped_column(String(20), unique=True)
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"))
    side: Mapped[str] = mapped_column(String(4))
    quantity: Mapped[Decimal] = mapped_column(Money)
    limit_price: Mapped[Decimal] = mapped_column(Money)
    # Removed once the price has reached it, because then it is an ordinary order.
    trigger_price: Mapped[Decimal | None] = mapped_column(Money)
    rests: Mapped[bool]
    state: Mapped[str] = mapped_column(String(10))
    filled: Mapped[Decimal] = mapped_column(Money, default=Decimal(0))
    value: Mapped[Decimal] = mapped_column(Money, default=Decimal(0))  # filled x price
    fee: Mapped[Decimal] = mapped_column(Money, default=Decimal(0))
