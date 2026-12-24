from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    Double,
    ForeignKey,
    Identity,
    Index,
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
from trading.signals.models import Signal

Money = Numeric(24, 8)
Moment = DateTime(timezone=True)

# A day that has not ended yet is in one of the first three.
ENTERING, OPEN, LEAVING, DONE, SKIPPED = "entering", "open", "leaving", "done", "skipped"
UNFINISHED = (ENTERING, OPEN, LEAVING)
_UNFINISHED_SQL = "state IN ('entering', 'open', 'leaving')"


class AutoRun(Base):
    """A strategy that trades by itself on one account, from being switched on to off.

    One that an alert started trades once, at the minute the alert came.
    """

    __tablename__ = "auto_runs"
    __table_args__ = (
        Index(
            "uq_auto_runs_one_on",
            "strategy_id",
            "account_id",
            unique=True,
            postgresql_where=text("is_on AND signal_id IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    strategy_id: Mapped[int] = mapped_column(ForeignKey("strategies.id", ondelete="CASCADE"))
    account_id: Mapped[int] = mapped_column(ForeignKey("broker_accounts.id"))
    # A copy, so that editing the strategy cannot change a trade that is open.
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB)
    name: Mapped[str] = mapped_column(String(80))
    tag: Mapped[str] = mapped_column(String(40))  # its name in the order engine
    # The risk monitor closes a whole trade once it has lost this much.
    max_loss: Mapped[Decimal] = mapped_column(Money)
    slippage_pct: Mapped[float]  # assumed by the backtest of the same day
    is_on: Mapped[bool] = mapped_column(default=True)
    considered: Mapped[date | None]  # the last day whose entry was decided, either way
    signal_id: Mapped[int | None] = mapped_column(ForeignKey(Signal.id))
    started_by: Mapped[str] = mapped_column(String(320))
    started_at: Mapped[datetime] = mapped_column(Moment, server_default=func.now())
    stopped_at: Mapped[datetime | None] = mapped_column(Moment)
    seen_at: Mapped[datetime | None] = mapped_column(Moment)  # by the runner
    problem: Mapped[str | None]  # what holds it up at the moment


class AutoDay(Base):
    """One day's trade, or the reason there was none."""

    __tablename__ = "auto_days"
    __table_args__ = (
        # What stops a day from being traded twice, whatever goes wrong.
        UniqueConstraint("run_id", "day"),
        Index("ix_auto_days_unfinished", "run_id", postgresql_where=text(_UNFINISHED_SQL)),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey(AutoRun.id, ondelete="CASCADE"))
    day: Mapped[date]
    state: Mapped[str] = mapped_column(String(10))
    reason: Mapped[str | None]  # why it ended or was skipped
    trade_id: Mapped[int | None] = mapped_column(ForeignKey("trades.id"))
    spot: Mapped[float | None]
    signal: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # the open interest behind it
    entered_at: Mapped[datetime | None] = mapped_column(Moment)
    exited_at: Mapped[datetime | None] = mapped_column(Moment)
    # The limits for the whole trade, and how far it has gone each way.
    stop: Mapped[float | None]
    target: Mapped[float | None]
    peak: Mapped[float] = mapped_column(default=0.0)
    worst: Mapped[float] = mapped_column(default=0.0)
    net: Mapped[Decimal | None] = mapped_column(Money)
    fees: Mapped[Decimal | None] = mapped_column(Money)
    # What a backtest of the same day gives, once the day is over.
    comparison: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    compare_tries: Mapped[int] = mapped_column(SmallInteger, default=0)
    compare_after: Mapped[datetime | None] = mapped_column(Moment)


class AutoLeg(Base):
    """One option of a day's trade. Opening a leg again after its stop adds another."""

    __tablename__ = "auto_legs"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    day_id: Mapped[int] = mapped_column(ForeignKey(AutoDay.id, ondelete="CASCADE"), index=True)
    leg: Mapped[int] = mapped_column(SmallInteger)  # position in the strategy
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"))
    symbol: Mapped[str] = mapped_column(String(64))
    side: Mapped[str] = mapped_column(String(4))
    kind: Mapped[str] = mapped_column(String(2))
    strike: Mapped[float]
    expiry: Mapped[date]
    expires_at: Mapped[datetime] = mapped_column(Moment)
    lots: Mapped[int]
    quantity: Mapped[Decimal] = mapped_column(Money)
    units: Mapped[float]  # of the underlying
    state: Mapped[str] = mapped_column(String(10))  # opening, open, closing, closed, failed
    entry_group_id: Mapped[int] = mapped_column(ForeignKey("order_groups.id"))
    exit_group_id: Mapped[int | None] = mapped_column(ForeignKey("order_groups.id"))
    ends_at: Mapped[datetime] = mapped_column(Moment)
    reentries: Mapped[int] = mapped_column(SmallInteger)  # left
    waits: Mapped[bool] = mapped_column(default=False)  # to be opened again
    opened_at: Mapped[datetime | None] = mapped_column(Moment)
    opened_price: Mapped[float | None]
    stop: Mapped[float | None]
    target: Mapped[float | None]
    best: Mapped[float | None]
    last: Mapped[float | None]  # the latest price
    closed_at: Mapped[datetime | None] = mapped_column(Moment)
    closed_price: Mapped[float | None]
    reason: Mapped[str | None] = mapped_column(String(20))
    fees: Mapped[float] = mapped_column(Double, default=0.0)

    @property
    def sign(self) -> int:
        return 1 if self.side == "buy" else -1

    @property
    def result(self) -> float:
        """Profit or loss so far, after the charges so far."""
        price = self.last if self.closed_price is None else self.closed_price
        if self.opened_price is None or price is None:
            return 0.0
        return self.sign * self.units * (price - self.opened_price) - self.fees
