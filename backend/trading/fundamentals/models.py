from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, LargeBinary, SmallInteger, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from trading.core.db import Base


class CompanyFacts(Base):
    """What one source said about a company, from the day we first saw it.

    A change adds a row and never alters an old one, so that a test on the past can use what
    was known on each day.
    """

    __tablename__ = "company_facts"

    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"), primary_key=True)
    source: Mapped[str] = mapped_column(String(10), primary_key=True)  # upstox, file
    seen_on: Mapped[date] = mapped_column(Date, primary_key=True)
    checked_on: Mapped[date]  # the last day on which the source still said this
    sector: Mapped[str | None] = mapped_column(String(120))
    accounts: Mapped[str | None] = mapped_column(String(10))  # the newest year, as "Mar 2026"
    facts: Mapped[dict[str, float]] = mapped_column(JSONB)


class CompanyCheck(Base):
    """When a share was last asked for, and what went wrong."""

    __tablename__ = "company_checks"

    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"), primary_key=True)
    tried_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    problem: Mapped[str | None]


class CompanyLink(Base):
    """The user's own Upstox token, which can only read. There is at most one row."""

    __tablename__ = "company_link"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False, default=1)
    token_encrypted: Mapped[bytes] = mapped_column(LargeBinary)
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    problem: Mapped[str | None]
