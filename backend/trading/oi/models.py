from datetime import date, datetime, time
from typing import Any

from sqlalchemy import DateTime, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from trading.core.db import Base


class OiWatch(Base):
    """An index whose signal the user wants to be told about. At most one alert a day."""

    __tablename__ = "oi_watches"

    underlying: Mapped[str] = mapped_column(String(20), primary_key=True)
    start: Mapped[time]
    rule: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    decided_on: Mapped[date | None]  # the last day that is settled, with an alert or without
    outcome: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # the signal of that day
    problem: Mapped[str | None]  # what holds it up at the moment
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # by the watcher
