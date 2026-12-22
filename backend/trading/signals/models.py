"""Alerts from TradingView and what they lead to."""

from datetime import datetime, time
from decimal import Decimal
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
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from trading.core.db import Base

Moment = DateTime(timezone=True)

# What an alert can ask an account to hold.
LONG, SHORT, FLAT = "long", "short", "flat"
# What a signal does with its alerts.
POSITION, ORDERS = "position", "orders"
# Who sends its alerts: TradingView, or a strategy written in code (trading.lab.live).
TRADINGVIEW, CODE = "tradingview", "code"


class Signal(Base):
    """One address for TradingView to call, and what its alerts mean."""

    __tablename__ = "signals"
    __table_args__ = (
        CheckConstraint("mode IN ('position', 'orders')", name="mode"),
        CheckConstraint(
            "(mode = 'orders') = (on_long IS NULL AND on_short IS NULL)", name="has_a_side"
        ),
        CheckConstraint("entries_from < entries_until", name="hours"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(60))
    tag: Mapped[str] = mapped_column(String(40))  # its name in the order engine
    market: Mapped[str] = mapped_column(String(10))
    source: Mapped[str] = mapped_column(String(12), default=TRADINGVIEW, server_default=TRADINGVIEW)
    # The address is the only proof of who sends an alert. Alerts are matched by its hash,
    # and the text is kept, encrypted, so that it can be shown again.
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    token_encrypted: Mapped[bytes] = mapped_column(LargeBinary)
    mode: Mapped[str] = mapped_column(String(10))
    # What to hold while the chart says long or short: see definition.Contract and Options.
    on_long: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    on_short: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # How far the price may move against a contract. Strategies have their own stops.
    stop_pct: Mapped[Decimal | None] = mapped_column(Numeric(7, 3))
    # India time. Closing is allowed at any hour.
    entries_from: Mapped[time]
    entries_until: Mapped[time]
    close_at: Mapped[time | None]
    max_age_seconds: Mapped[int] = mapped_column(SmallInteger)
    max_trades_per_day: Mapped[int] = mapped_column(SmallInteger)
    any_sender: Mapped[bool]
    is_on: Mapped[bool]
    # The chart's side in the last alert, and when TradingView sent that.
    chart: Mapped[str | None] = mapped_column(String(5))
    last_sent: Mapped[datetime | None] = mapped_column(Moment)
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(Moment, server_default=func.now())
    removed_at: Mapped[datetime | None] = mapped_column(Moment)


class SignalAccount(Base):
    """An account that trades a signal, and how much."""

    __tablename__ = "signal_accounts"
    __table_args__ = (
        CheckConstraint("size_by IN ('lots', 'capital', 'risk')", name="size_by"),
        CheckConstraint("size > 0", name="size"),
        CheckConstraint("(next IS NULL) = (next_event_id IS NULL)", name="next"),
    )

    signal_id: Mapped[int] = mapped_column(ForeignKey(Signal.id), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("broker_accounts.id"), primary_key=True)
    size_by: Mapped[str] = mapped_column(String(10))
    size: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    # The side to open once there is a price and what is held now has been closed.
    next: Mapped[str | None] = mapped_column(String(5))
    next_event_id: Mapped[int | None] = mapped_column(ForeignKey("webhook_events.id"))


class WebhookEvent(Base):
    """An alert exactly as it arrived. It is saved before anything is done with it."""

    __tablename__ = "webhook_events"
    __table_args__ = (
        Index("ix_webhook_events_new", "id", postgresql_where=text("state = 'new'")),
        Index("ix_webhook_events_signal", "signal_id", "id"),
        Index("ix_webhook_events_digest", "signal_id", "digest"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    signal_id: Mapped[int] = mapped_column(ForeignKey(Signal.id))
    received_at: Mapped[datetime] = mapped_column(Moment)
    sender: Mapped[str] = mapped_column(String(320))  # an IP address, or the signed-in user
    source: Mapped[str] = mapped_column(String(12))  # webhook, dashboard, strategy
    body: Mapped[str]
    digest: Mapped[bytes] = mapped_column(LargeBinary)
    state: Mapped[str] = mapped_column(String(10))  # new, handled, ignored, refused
    meaning: Mapped[str | None]  # in words
    outcome: Mapped[str | None]  # why nothing was done
    handled_at: Mapped[datetime | None] = mapped_column(Moment)


class SignalTrade(Base):
    """A trade that an alert opened on one account."""

    __tablename__ = "signal_trades"
    __table_args__ = (
        # An account holds one side of a signal at a time, whatever goes wrong.
        Index(
            "uq_signal_trades_one_open",
            "signal_id",
            "account_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL AND side <> 'orders'"),
        ),
        Index("ix_signal_trades_open", "id", postgresql_where=text("ended_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    signal_id: Mapped[int] = mapped_column(ForeignKey(Signal.id))
    account_id: Mapped[int] = mapped_column(ForeignKey("broker_accounts.id"))
    side: Mapped[str] = mapped_column(String(6))  # long, short, orders
    # A contract is traded directly. A strategy is run once, and its run has the trade.
    trade_id: Mapped[int | None] = mapped_column(ForeignKey("trades.id"))
    run_id: Mapped[int | None] = mapped_column(ForeignKey("auto_runs.id", ondelete="SET NULL"))
    started_at: Mapped[datetime] = mapped_column(Moment)
    ended_at: Mapped[datetime | None] = mapped_column(Moment)
    closing: Mapped[str | None]  # why we asked for it to be closed


class SignalResult(Base):
    """What one alert did on one account."""

    __tablename__ = "signal_results"

    event_id: Mapped[int] = mapped_column(ForeignKey(WebhookEvent.id), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("broker_accounts.id"), primary_key=True)
    state: Mapped[str] = mapped_column(String(10))  # waiting, opened, closed, nothing, refused
    detail: Mapped[str]
    signal_trade_id: Mapped[int | None] = mapped_column(ForeignKey(SignalTrade.id))
