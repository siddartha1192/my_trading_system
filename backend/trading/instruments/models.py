from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Numeric,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from trading.core.db import Base


class Broker(StrEnum):
    FYERS = "fyers"
    ZERODHA = "zerodha"
    KOTAK = "kotak"
    DELTA = "delta"


class Kind(StrEnum):
    EQUITY = "EQ"
    INDEX = "INDEX"
    FUTURE = "FUT"
    OPTION = "OPT"
    PERPETUAL = "PERP"


class Market(StrEnum):
    INDIA = "india"
    CRYPTO = "crypto"


class LinkStatus(StrEnum):
    OK = "ok"
    CONFLICT = "conflict"  # the brokers disagree about what this contract is
    INACTIVE = "inactive"  # no longer in the broker's file


class Instrument(Base):
    """Our own identity for a tradable contract, independent of any broker."""

    __tablename__ = "instruments"
    __table_args__ = (
        CheckConstraint(
            "(kind = 'OPT') = (strike IS NOT NULL AND option_type IS NOT NULL)", name="option_terms"
        ),
        CheckConstraint("(kind IN ('FUT', 'OPT')) = (expires_at IS NOT NULL)", name="expiry_terms"),
        Index(
            "ix_instruments_search",
            "search_text",
            postgresql_using="gin",
            postgresql_ops={"search_text": "gin_trgm_ops"},
        ),
        Index("ix_instruments_chain", "underlying", "expiry", "strike"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    # Readable and permanent, e.g. NFO:NIFTY:2026-12-29:24000:CE
    key: Mapped[str] = mapped_column(String(80), unique=True)
    market: Mapped[str] = mapped_column(String(10))
    exchange: Mapped[str] = mapped_column(String(10))
    kind: Mapped[str] = mapped_column(String(5))
    underlying: Mapped[str] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(200))
    expiry: Mapped[date | None]
    # Some contracts stop trading at 15:30 on expiry day and others at 15:45.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    strike: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    option_type: Mapped[str | None] = mapped_column(String(2))
    isin: Mapped[str | None] = mapped_column(String(12))
    # Trading hours as published for this contract. Hours differ within an exchange.
    trading_session: Mapped[str | None] = mapped_column(String(64))
    search_text: Mapped[str] = mapped_column(String(300))
    is_active: Mapped[bool]


class ContractSpec(Base):
    """Lot and tick size over time, so a backtest uses the size valid on its own date."""

    __tablename__ = "contract_specs"
    __table_args__ = (
        CheckConstraint("valid_to > valid_from", name="valid_range"),
        CheckConstraint("lot_size > 0 AND tick_size > 0 AND contract_value > 0", name="positive"),
        Index(
            "uq_contract_specs_current",
            "instrument_id",
            unique=True,
            postgresql_where=text("valid_to IS NULL"),
        ),
    )

    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"), primary_key=True)
    valid_from: Mapped[date] = mapped_column(primary_key=True)
    valid_to: Mapped[date | None]  # exclusive
    lot_size: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    tick_size: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    # Units of the underlying in one contract: 1 in India, e.g. 0.001 BTC on Delta.
    contract_value: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    # The largest order the exchange takes, in whole lots. Larger ones are sent in parts.
    max_order: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))


class BrokerSymbol(Base):
    """What one broker calls an instrument."""

    __tablename__ = "broker_symbols"
    __table_args__ = (
        CheckConstraint("(status = 'conflict') = (conflict IS NOT NULL)", name="conflict_reason"),
        # One broker symbol must never point at two live instruments.
        Index(
            "uq_broker_symbols_live_symbol",
            "broker",
            "exchange",
            "symbol",
            unique=True,
            postgresql_where=text("status = 'ok'"),
        ),
        Index("ix_broker_symbols_status", "broker", "status"),
    )

    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"), primary_key=True)
    broker: Mapped[str] = mapped_column(String(10), primary_key=True)
    exchange: Mapped[str] = mapped_column(String(10))
    symbol: Mapped[str] = mapped_column(String(80))  # used when placing orders
    token: Mapped[str] = mapped_column(String(40))  # used when subscribing to prices
    status: Mapped[str] = mapped_column(String(10))
    conflict: Mapped[str | None] = mapped_column(String(300))
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class InstrumentSync(Base):
    __tablename__ = "instrument_syncs"
    __table_args__ = (Index("ix_instrument_syncs_latest", "market", "started_at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    market: Mapped[str] = mapped_column(String(10))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(10))  # running, ok, partial, failed
    stats: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    error: Mapped[str | None]
