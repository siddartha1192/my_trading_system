from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import BigInteger, DateTime, ForeignKey, Identity, Index, Numeric, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from trading.core.db import Base


class Scan(Base):
    """A saved scan. It runs by itself whenever new prices arrive."""

    __tablename__ = "scans"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB)
    is_active: Mapped[bool] = mapped_column(default=True)
    alerts: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Goes up with every change, so results from an older version are never saved.
    version: Mapped[int] = mapped_column(default=1)
    run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # None: not yet run
    prices_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checked: Mapped[int | None]
    no_data: Mapped[int | None]
    error: Mapped[str | None]


class ScanMatch(Base):
    __tablename__ = "scan_matches"

    scan_id: Mapped[int] = mapped_column(
        ForeignKey("scans.id", ondelete="CASCADE"), primary_key=True
    )
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"), primary_key=True)
    is_current: Mapped[bool]
    since: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    price: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    change: Mapped[float | None]
    values: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    alerted_on: Mapped[date | None]
    score: Mapped[float | None]  # what the scan puts first


class ScanRun(Base):
    """A one-off request from the dashboard: try a scan, or test it on the past."""

    __tablename__ = "scan_runs"
    __table_args__ = (Index("ix_scan_runs_status", "status", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    kind: Mapped[str] = mapped_column(String(10))  # try, history
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(10), default="waiting")  # waiting, done, failed
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
