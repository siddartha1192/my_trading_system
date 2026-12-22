from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    SmallInteger,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from trading.core.db import Base

Moment = DateTime(timezone=True)


class CopilotSettings(Base):
    """There is at most one row. Without it, or while it is off, nothing is sent to the AI."""

    __tablename__ = "copilot_settings"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    is_on: Mapped[bool]
    # Who agreed that balances, positions and orders are sent to the AI service, and when.
    agreed_by: Mapped[str] = mapped_column(String(320))
    agreed_at: Mapped[datetime] = mapped_column(Moment)
    daily_tokens: Mapped[int]
    brief_on: Mapped[bool] = mapped_column(default=False)


class CopilotChat(Base):
    __tablename__ = "copilot_chats"
    __table_args__ = (Index("ix_copilot_chats_owner", "owner", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    owner: Mapped[str] = mapped_column(String(320))
    title: Mapped[str] = mapped_column(String(80))
    # Set on the morning brief of that day, which is written once.
    brief_day: Mapped[date | None] = mapped_column(unique=True)
    created_at: Mapped[datetime] = mapped_column(Moment, server_default=func.now())
    # Its texts are erased then. The rest stays, because it counts towards the daily limit.
    removed_at: Mapped[datetime | None] = mapped_column(Moment)


class CopilotQuestion(Base):
    """A question, the job of answering it, and the answer."""

    __tablename__ = "copilot_questions"
    __table_args__ = (
        Index("ix_copilot_questions_state", "state", "id"),
        Index("ix_copilot_questions_chat", "chat_id", "id"),
        Index("ix_copilot_questions_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey(CopilotChat.id, ondelete="CASCADE"))
    text: Mapped[str]
    page: Mapped[str | None] = mapped_column(String(300))  # where in the dashboard it was asked
    state: Mapped[str] = mapped_column(String(10), default="waiting")
    # waiting, working, done, failed, cancelled
    doing: Mapped[str | None] = mapped_column(String(200))
    answer: Mapped[str | None]
    error: Mapped[str | None]
    # Every look-up behind the answer: what, with which input, and whether it worked
    looked_at: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    # Figures in the answer that none of the look-ups contained
    unchecked: Mapped[list[str]] = mapped_column(JSONB, default=list)
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(Moment, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(Moment)


class CopilotDraft(Base):
    """An order or scan that the AI wrote. It does nothing until the user opens and places it."""

    __tablename__ = "copilot_drafts"
    __table_args__ = (Index("ix_copilot_drafts_question", "question_id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    question_id: Mapped[int] = mapped_column(ForeignKey(CopilotQuestion.id, ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(10))  # order, scan
    body: Mapped[dict[str, Any]] = mapped_column(JSONB)
    # How it looked when it was written: the checks, the margin and the worst loss
    preview: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(Moment, server_default=func.now())
    # The order the user placed from it
    group_id: Mapped[int | None] = mapped_column(ForeignKey("order_groups.id"))
