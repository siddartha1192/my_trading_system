from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Identity, SmallInteger, String, false, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from trading.core.db import Base


class SimulatorLoad(Base):
    """A request to download prices that the simulator needs and that are not saved yet.

    `key` says what is needed, so that asking twice makes one download.
    """

    __tablename__ = "simulator_loads"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    key: Mapped[str] = mapped_column(String(64), unique=True)
    need: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(10), default="waiting")
    # waiting, running, done, failed
    progress: Mapped[int] = mapped_column(SmallInteger, default=0)  # percent
    doing: Mapped[str | None] = mapped_column(String(200))
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0)
    cancel_requested: Mapped[bool] = mapped_column(default=False)
    # Nobody waits for it yet: it is the day after the one on the screen.
    is_background: Mapped[bool] = mapped_column(default=False, server_default=false())
    error: Mapped[str | None]
    asked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Simulation(Base):
    """A saved set of positions and the moment it was left at."""

    __tablename__ = "simulations"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    setup: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
