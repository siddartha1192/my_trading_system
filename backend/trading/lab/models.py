"""Strategies written in code, their tests, and the ones that are trading."""

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from trading.core.db import Base

Moment = DateTime(timezone=True)


class AiSettings(Base):
    """The key for the AI service. There is one row at most."""

    __tablename__ = "ai_settings"
    __table_args__ = (CheckConstraint("id = 1", name="one_row"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    key_encrypted: Mapped[bytes] = mapped_column(LargeBinary)
    model: Mapped[str] = mapped_column(String(100))
    model_name: Mapped[str] = mapped_column(String(100))
    saved_by: Mapped[str] = mapped_column(String(320))
    saved_at: Mapped[datetime] = mapped_column(Moment, server_default=func.now())


class LabStrategy(Base):
    __tablename__ = "lab_strategies"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(Moment, server_default=func.now())
    removed_at: Mapped[datetime | None] = mapped_column(Moment)


class LabVersion(Base):
    """Code as it was at one time. It never changes, so a test always belongs to its code."""

    __tablename__ = "lab_versions"
    __table_args__ = (UniqueConstraint("strategy_id", "number"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    strategy_id: Mapped[int] = mapped_column(ForeignKey(LabStrategy.id, ondelete="CASCADE"))
    number: Mapped[int]
    origin: Mapped[str] = mapped_column(String(10))  # ai, user, example
    code: Mapped[str]
    inputs: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    # The AI's own account of the code: summary, rules, assumptions, unsupported, questions
    notes: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(Moment, server_default=func.now())


class LabMessage(Base):
    """The conversation with the AI about a strategy. A request is also the job of answering."""

    __tablename__ = "lab_messages"
    __table_args__ = (
        Index("ix_lab_messages_state", "state", "id"),
        Index("ix_lab_messages_strategy", "strategy_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    strategy_id: Mapped[int] = mapped_column(ForeignKey(LabStrategy.id, ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(String(4))  # user, ai
    text: Mapped[str]
    # What a request brought along, such as a Pine script
    source: Mapped[str | None]
    state: Mapped[str] = mapped_column(String(10))  # waiting, working, done, failed, cancelled
    doing: Mapped[str | None] = mapped_column(String(200))
    error: Mapped[str | None]
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0)
    # What an answer led to
    version_id: Mapped[int | None] = mapped_column(ForeignKey(LabVersion.id, ondelete="SET NULL"))
    option_strategy_id: Mapped[int | None] = mapped_column(
        ForeignKey("strategies.id", ondelete="SET NULL")
    )
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(Moment, server_default=func.now())


class LabRun(Base):
    """A test of one version, or a search for its best inputs."""

    __tablename__ = "lab_runs"
    __table_args__ = (
        CheckConstraint("kind IN ('test', 'search')", name="kind"),
        Index("ix_lab_runs_status", "status", "id"),
        Index("ix_lab_runs_version", "version_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    version_id: Mapped[int] = mapped_column(ForeignKey(LabVersion.id, ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(10))
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(10), default="waiting")
    # waiting, running, done, failed, cancelled
    progress: Mapped[int] = mapped_column(SmallInteger, default=0)  # percent
    doing: Mapped[str | None] = mapped_column(String(200))
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0)
    cancel_requested: Mapped[bool] = mapped_column(default=False)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(Moment, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(Moment)


class LabCandles(Base):
    """A stretch of past prices with volume, packed into one row."""

    __tablename__ = "lab_candles"

    source: Mapped[str] = mapped_column(String(10), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(60), primary_key=True)
    minutes: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    first_day: Mapped[date] = mapped_column(primary_key=True)
    last_day: Mapped[date]
    rows: Mapped[bytes] = mapped_column(LargeBinary)
    saved_at: Mapped[datetime] = mapped_column(Moment)


class LabLive(Base):
    """A version that trades. Its signal says what to trade and on which accounts."""

    __tablename__ = "lab_live"

    signal_id: Mapped[int] = mapped_column(ForeignKey("signals.id"), primary_key=True)
    version_id: Mapped[int] = mapped_column(ForeignKey(LabVersion.id))
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB)
    # The first day of prices it is given, so that it sees the same history every time.
    since: Mapped[date]
    # The last finished bar it was asked about (when that ended), and its answer
    last_bar: Mapped[datetime | None] = mapped_column(Moment)
    wants: Mapped[int | None] = mapped_column(SmallInteger)
    # The trade it is in: side, price, best price since, and its stop and target
    held: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # The prices at which it would enter during this bar, and the stop and target it would have
    waiting: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    problem: Mapped[str | None]
    checked_at: Mapped[datetime | None] = mapped_column(Moment)
