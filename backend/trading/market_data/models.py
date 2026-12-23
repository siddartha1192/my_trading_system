from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Numeric,
    SmallInteger,
    String,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from trading.core.db import Base

Price = Numeric(20, 8)


class Candle(Base):
    """One minute of trading. `candles_3m` is built from this table by the database."""

    __tablename__ = "candles_1m"

    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"), primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)  # start
    open: Mapped[Decimal] = mapped_column(Price)
    high: Mapped[Decimal] = mapped_column(Price)
    low: Mapped[Decimal] = mapped_column(Price)
    close: Mapped[Decimal] = mapped_column(Price)
    volume: Mapped[int] = mapped_column(BigInteger)
    oi: Mapped[int | None] = mapped_column(BigInteger)
    # "live" was built from the feed; "history" came from the broker's own record.
    source: Mapped[str] = mapped_column(String(7))


class OptionSnapshot(Base):
    """The option chain every three minutes. It cannot be downloaded again later."""

    __tablename__ = "option_snapshots"
    __table_args__ = (Index("ix_option_snapshots_ts", "ts"),)

    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"), primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    # When it was really fetched. A backtest must not use it before this moment.
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    spot: Mapped[Decimal | None] = mapped_column(Price)
    ltp: Mapped[Decimal | None] = mapped_column(Price)
    bid: Mapped[Decimal | None] = mapped_column(Price)
    ask: Mapped[Decimal | None] = mapped_column(Price)
    volume: Mapped[int | None] = mapped_column(BigInteger)
    oi: Mapped[int | None] = mapped_column(BigInteger)
    iv: Mapped[float | None]
    delta: Mapped[float | None]
    gamma: Mapped[float | None]
    theta: Mapped[float | None]
    vega: Mapped[float | None]


class WatchedInstrument(Base):
    __tablename__ = "watched_instruments"

    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"), primary_key=True)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class HistoryJob(Base):
    """One download of past candles."""

    __tablename__ = "history_jobs"
    __table_args__ = (
        CheckConstraint("to_day >= from_day", name="day_range"),
        # Repeated disconnections widen one waiting repair instead of queueing many.
        Index(
            "uq_history_jobs_waiting_repair",
            "instrument_id",
            unique=True,
            postgresql_where=text("status = 'waiting' AND kind = 'repair'"),
        ),
        Index("ix_history_jobs_queue", "status", "priority", "run_after"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"))
    kind: Mapped[str] = mapped_column(String(10))  # repair, check, import
    priority: Mapped[int] = mapped_column(SmallInteger)
    from_day: Mapped[date]
    to_day: Mapped[date]
    status: Mapped[str] = mapped_column(String(10), default="waiting")  # waiting, done, failed
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0)
    rows: Mapped[int | None]
    error: Mapped[str | None]
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CandleCheck(Base):
    """After each close, live candles are compared with the broker's own record."""

    __tablename__ = "candle_checks"

    day: Mapped[date] = mapped_column(primary_key=True)
    instruments: Mapped[int]
    compared: Mapped[int] = mapped_column(default=0)
    price_differs: Mapped[int] = mapped_column(default=0)
    volume_differs: Mapped[int] = mapped_column(default=0)
    missing: Mapped[int] = mapped_column(default=0)


class DailyCandle(Base):
    """One trading day. Kept for shares that are later delisted."""

    __tablename__ = "candles_daily"

    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"), primary_key=True)
    day: Mapped[date] = mapped_column(primary_key=True)
    open: Mapped[Decimal] = mapped_column(Price)
    high: Mapped[Decimal] = mapped_column(Price)
    low: Mapped[Decimal] = mapped_column(Price)
    close: Mapped[Decimal] = mapped_column(Price)
    volume: Mapped[int] = mapped_column(BigInteger)
    is_final: Mapped[bool]  # False while the day is still trading
    # "quote" was taken from the day's last quote; "history" is the broker's own record.
    source: Mapped[str] = mapped_column(String(7))


class DailyCoverage(Base):
    """The unbroken range of days we hold for an instrument, including days it did not trade."""

    __tablename__ = "daily_coverage"

    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"), primary_key=True)
    from_day: Mapped[date | None]
    to_day: Mapped[date | None]
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0)
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None]
    # Prices are downloaded again after a split, at most once a day.
    restarted_on: Mapped[date | None]


class MarketSnapshot(Base):
    """One pass over the quotes of the whole market."""

    __tablename__ = "market_snapshots"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    day: Mapped[date]
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    is_final: Mapped[bool]
    shares: Mapped[int]


class FeedStatus(Base):
    __tablename__ = "feed_status"

    broker: Mapped[str] = mapped_column(String(10), primary_key=True)
    state: Mapped[str] = mapped_column(String(20))  # needs_login, connecting, live, problem
    detail: Mapped[str | None]
    last_data_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    subscribed: Mapped[int] = mapped_column(default=0)
    left_out: Mapped[int] = mapped_column(default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Everything in `live_quotes` is right as of this moment. Old or empty: do not use it.
    quotes_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LiveQuote(Base):
    """The latest price of something that is being watched, straight from the live feed.

    A reader adds the name, and the feed fills in the rest. See `live_quotes.py`.
    """

    __tablename__ = "live_quotes"

    symbol: Mapped[str] = mapped_column(String(80), primary_key=True)  # as Fyers names it
    wanted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    since: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    price: Mapped[Decimal | None] = mapped_column(Price)  # of the last trade
    bid: Mapped[Decimal | None] = mapped_column(Price)
    ask: Mapped[Decimal | None] = mapped_column(Price)
    volume: Mapped[int | None] = mapped_column(BigInteger)  # today; empty for an index
    # When the feed last mentioned it. Empty: not on the present connection.
    heard_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
