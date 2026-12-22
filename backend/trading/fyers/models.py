from datetime import date, datetime

from sqlalchemy import CheckConstraint, DateTime, LargeBinary, String
from sqlalchemy.orm import Mapped, mapped_column

from trading.core.db import Base


class BrokerConnection(Base):
    """App credentials and today's login for one broker."""

    __tablename__ = "broker_connections"
    __table_args__ = (
        CheckConstraint(
            "(access_token_encrypted IS NULL) = (token_expires_at IS NULL)", name="token_expiry"
        ),
    )

    broker: Mapped[str] = mapped_column(String(10), primary_key=True)
    app_id: Mapped[str] = mapped_column(String(40))
    secret_encrypted: Mapped[bytes] = mapped_column(LargeBinary)
    plan: Mapped[str] = mapped_column(String(10))
    access_token_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Ties the broker's reply to the login we started, so a forged link cannot connect
    # someone else's account.
    login_state_hash: Mapped[bytes | None] = mapped_column(LargeBinary)
    login_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApiPace(Base):
    """Shared by every process that calls the broker, so together they stay in the limits."""

    __tablename__ = "api_pace"

    broker: Mapped[str] = mapped_column(String(10), primary_key=True)
    next_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    day: Mapped[date]
    day_count: Mapped[int]
