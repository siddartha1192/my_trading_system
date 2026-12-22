from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    Identity,
    Index,
    LargeBinary,
    SmallInteger,
    String,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from trading.core.db import Base


class Alert(Base):
    __tablename__ = "alerts"
    __table_args__ = (
        Index("ix_alerts_unsent", "id", postgresql_where=text("telegram = 'waiting'")),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str]
    telegram: Mapped[str] = mapped_column(String(10))  # off, waiting, sent, failed
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0)
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TelegramLink(Base):
    """The user's own Telegram bot. There is at most one row."""

    __tablename__ = "telegram_link"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False, default=1)
    bot_name: Mapped[str] = mapped_column(String(64))
    token_encrypted: Mapped[bytes] = mapped_column(LargeBinary)
    # The user sends this to the bot, which proves which chat is theirs.
    code: Mapped[str | None] = mapped_column(String(12))
    chat_id: Mapped[int | None] = mapped_column(BigInteger)
    # The last message we acted on.
    last_update_id: Mapped[int | None] = mapped_column(BigInteger)
