from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    Double,
    ForeignKey,
    Identity,
    Index,
    SmallInteger,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from trading.core.db import Base


class PastPrices(Base):
    """One contract's minutes on one day, packed into one row.

    A day without trades has empty lists, which shows that it was asked for.
    """

    __tablename__ = "past_prices"

    source: Mapped[str] = mapped_column(String(10), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(60), primary_key=True)
    day: Mapped[date] = mapped_column(primary_key=True)  # in India time
    minutes: Mapped[list[int]] = mapped_column(ARRAY(SmallInteger))  # since midnight in India
    open: Mapped[list[float]] = mapped_column(ARRAY(Double))
    high: Mapped[list[float]] = mapped_column(ARRAY(Double))
    low: Mapped[list[float]] = mapped_column(ARRAY(Double))
    close: Mapped[list[float]] = mapped_column(ARRAY(Double))
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PastList(Base):
    """Which expiries there were, or which contracts one expiry had.

    A list that can still change is used for some hours, and then asked for again.
    """

    __tablename__ = "past_lists"

    source: Mapped[str] = mapped_column(String(10), primary_key=True)
    name: Mapped[str] = mapped_column(String(60), primary_key=True)
    items: Mapped[list[Any]] = mapped_column(JSONB)
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SavedStrategy(Base):
    __tablename__ = "strategies"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BacktestRun(Base):
    __tablename__ = "backtest_runs"
    __table_args__ = (
        Index("ix_backtest_runs_status", "status", "id"),
        Index("ix_backtest_runs_strategy", "strategy_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    strategy_id: Mapped[int] = mapped_column(ForeignKey("strategies.id", ondelete="CASCADE"))
    # test, or robustness: the same test with its settings changed a little
    kind: Mapped[str] = mapped_column(String(10))
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB)
    period: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(10), default="waiting")
    # waiting, running, done, failed, cancelled
    progress: Mapped[int] = mapped_column(SmallInteger, default=0)  # percent
    doing: Mapped[str | None] = mapped_column(String(200))
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0)
    cancel_requested: Mapped[bool] = mapped_column(default=False)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BacktestTrade(Base):
    __tablename__ = "backtest_trades"

    run_id: Mapped[int] = mapped_column(
        ForeignKey("backtest_runs.id", ondelete="CASCADE"), primary_key=True
    )
    number: Mapped[int] = mapped_column(primary_key=True)
    entered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    exited_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expiry: Mapped[date]
    reason: Mapped[str] = mapped_column(String(20))
    gross: Mapped[float]  # at market prices, before slippage and charges
    slippage: Mapped[float]
    fees: Mapped[float]
    net: Mapped[float]
    worst: Mapped[float]  # the lowest point while it was open
    margin: Mapped[float]
    legs: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
