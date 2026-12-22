"""Builds small markets for scanner tests."""

from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from decimal import Decimal

from sqlalchemy.orm import Session

from trading.core.config import IST
from trading.instruments.models import BrokerSymbol, Instrument
from trading.market_data.calendar import last_trading_day
from trading.market_data.models import DailyCandle, DailyCoverage

TODAY = date(2026, 12, 22)


def at(clock: str, day: date = TODAY) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), IST)


def add_share(db: Session, symbol: str, kind: str = "EQ") -> int:
    row = Instrument(
        key=f"NSE:{symbol}:{kind}",
        market="india",
        exchange="NSE",
        kind=kind,
        underlying=symbol,
        name=f"{symbol} Limited",
        search_text=symbol.lower(),
        is_active=True,
    )
    db.add(row)
    db.flush()
    suffix = "-INDEX" if kind == "INDEX" else "-EQ"
    db.add(
        BrokerSymbol(
            instrument_id=row.id,
            broker="fyers",
            exchange="NSE",
            symbol=f"NSE:{symbol}{suffix}",
            token=str(row.id),
            status="ok",
            verified_at=datetime.now(UTC),
        )
    )
    db.commit()
    return row.id


def add_future(db: Session, symbol: str) -> None:
    expires = datetime(2026, 12, 29, 10, tzinfo=UTC)
    db.add(
        Instrument(
            key=f"NFO:{symbol}:FUT",
            market="india",
            exchange="NFO",
            kind="FUT",
            underlying=symbol,
            name=symbol,
            expiry=expires.date(),
            expires_at=expires,
            search_text=symbol.lower(),
            is_active=True,
        )
    )
    db.commit()


def trading_days(count: int, last: date) -> list[date]:
    days = [last]
    while len(days) < count:
        days.append(last_trading_day(days[-1]))
    return days[::-1]


def add_days(
    db: Session,
    instrument: int,
    closes: Sequence[float],
    *,
    last: date = date(2026, 12, 21),
    volume: int = 1000,
    source: str = "history",
    final: bool = True,
) -> list[date]:
    """Add one flat-bodied candle for each close, ending on `last`."""
    days = trading_days(len(closes), last)
    for day, close in zip(days, closes, strict=True):
        price = Decimal(str(close))
        db.add(
            DailyCandle(
                instrument_id=instrument,
                day=day,
                open=price,
                high=price + 1,
                low=price - 1,
                close=price,
                volume=volume,
                is_final=final,
                source=source,
            )
        )
    if final:
        db.merge(DailyCoverage(instrument_id=instrument, from_day=days[0], to_day=days[-1]))
    db.commit()
    return days
