from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import ARRAY, Date, DateTime, Double, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from trading.core.db import Base
from trading.orders.models import Account, Money


class ExposureSnapshot(Base):
    """What an account stood to lose, saved every 3 minutes while it holds something."""

    __tablename__ = "exposure_snapshots"

    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    delta: Mapped[Decimal] = mapped_column(Money)
    gamma: Mapped[Decimal] = mapped_column(Money)
    theta: Mapped[Decimal] = mapped_column(Money)
    vega: Mapped[Decimal] = mapped_column(Money)
    gross: Mapped[Decimal] = mapped_column(Money)
    worst: Mapped[Decimal] = mapped_column(Money)  # for a market move of up to 5%
    loss_99: Mapped[Decimal | None] = mapped_column(Money)  # one-day Value at Risk


class UnderlyingCloses(Base):
    """Daily closing prices of something that is traded, for Value at Risk."""

    __tablename__ = "underlying_closes"

    market: Mapped[str] = mapped_column(String(10), primary_key=True)
    underlying: Mapped[str] = mapped_column(String(40), primary_key=True)
    days: Mapped[list[date]] = mapped_column(ARRAY(Date))
    closes: Mapped[list[float]] = mapped_column(ARRAY(Double))
    tried_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None]
