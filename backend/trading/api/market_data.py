from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import column, func, select, table, true
from sqlalchemy.dialects.postgresql import insert

from trading.api.deps import CurrentUser, Db
from trading.api.instruments import InstrumentOut
from trading.core.audit import record
from trading.core.config import IST
from trading.fyers import connection
from trading.fyers.connection import PLANS
from trading.fyers.models import ApiPace
from trading.instruments.models import Broker, BrokerSymbol, Instrument, LinkStatus
from trading.market_data.calendar import missed_days
from trading.market_data.jobs import queue_import, queue_repair
from trading.market_data.live_quotes import count_streamed
from trading.market_data.models import (
    Candle,
    CandleCheck,
    FeedStatus,
    HistoryJob,
    OptionSnapshot,
    WatchedInstrument,
)

router = APIRouter(prefix="/market-data", tags=["market data"])

FIRST_DAY = date(2017, 7, 3)  # Fyers has nothing earlier
_SILENT_AFTER = timedelta(seconds=30)

_candles_3m = table(
    "candles_3m",
    *(column(name) for name in ("instrument_id", "ts", "open", "high", "low", "close")),
    *(column(name) for name in ("volume", "oi")),
)


class FeedOut(BaseModel):
    state: str
    detail: str | None = None
    last_data_at: datetime | None = None
    subscribed: int = 0
    left_out: int = 0
    for_trades: int = 0  # prices it supplies to whoever watches open trades


class CheckOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    day: date
    instruments: int
    compared: int
    price_differs: int
    volume_differs: int
    missing: int


class FailedDownload(BaseModel):
    name: str
    from_day: date
    to_day: date
    error: str | None


class CallsOut(BaseModel):
    """What Fyers was asked today, and where we stop."""

    today: int
    limit: int


class DataStatus(BaseModel):
    feed: FeedOut
    calls: CallsOut | None  # None before Fyers is set up
    last_option_snapshot: datetime | None
    downloads_waiting: int
    downloads_failed: list[FailedDownload]
    last_check: CheckOut | None


class WatchedOut(InstrumentOut):
    price: Decimal | None
    price_at: datetime | None


class InstrumentIn(BaseModel):
    instrument_id: int


class ImportIn(InstrumentIn):
    from_day: date
    to_day: date


class CandleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    ts: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    oi: int | None


def _calls(db: Db) -> CallsOut | None:
    setup, pace = connection.get(db), db.get(ApiPace, Broker.FYERS)
    if setup is None:
        return None
    is_today = pace is not None and pace.day == datetime.now(IST).date()
    return CallsOut(
        today=pace.day_count if pace is not None and is_today else 0,
        limit=PLANS[setup.plan].calls_per_day,
    )


@router.get("/status")
def data_status(db: Db) -> DataStatus:
    saved = db.get(FeedStatus, Broker.FYERS)
    if saved is None or datetime.now(UTC) - saved.updated_at > _SILENT_AFTER:
        feed = FeedOut(
            state="stopped",
            detail="The live price service is not running",
            last_data_at=saved.last_data_at if saved else None,
        )
    else:
        feed = FeedOut.model_validate(saved, from_attributes=True)
        feed.for_trades = count_streamed(db, datetime.now(UTC)) if feed.state == "live" else 0
    failed = db.execute(
        select(Instrument.name, HistoryJob.from_day, HistoryJob.to_day, HistoryJob.error)
        .join(Instrument, Instrument.id == HistoryJob.instrument_id)
        .where(HistoryJob.status == "failed")
        .order_by(HistoryJob.finished_at.desc())
        .limit(20)
    )
    check = db.scalar(select(CandleCheck).order_by(CandleCheck.day.desc()).limit(1))
    return DataStatus(
        feed=feed,
        calls=_calls(db),
        last_option_snapshot=db.scalar(select(func.max(OptionSnapshot.ts))),
        downloads_waiting=db.scalar(
            select(func.count()).select_from(HistoryJob).where(HistoryJob.status == "waiting")
        )
        or 0,
        downloads_failed=[
            FailedDownload.model_validate(row, from_attributes=True) for row in failed
        ],
        last_check=CheckOut.model_validate(check) if check else None,
    )


@router.get("/watchlist")
def watchlist(db: Db) -> list[WatchedOut]:
    latest = (
        select(Candle.close, Candle.ts)
        .where(Candle.instrument_id == Instrument.id)
        .order_by(Candle.ts.desc())
        .limit(1)
        .lateral()
    )
    rows = db.execute(
        select(Instrument, latest.c.close, latest.c.ts)
        .join(WatchedInstrument, WatchedInstrument.instrument_id == Instrument.id)
        .outerjoin(latest, true())
        .order_by(WatchedInstrument.added_at)
    )
    return [
        WatchedOut(
            **InstrumentOut.model_validate(instrument).model_dump(),
            price=price,
            # A candle's price is from the end of its minute.
            price_at=ts + timedelta(minutes=1) if ts else None,
        )
        for instrument, price, ts in rows
    ]


def _require_fyers_symbol(db: Db, instrument_id: int) -> None:
    linked = db.scalar(
        select(BrokerSymbol.symbol).where(
            BrokerSymbol.instrument_id == instrument_id,
            BrokerSymbol.broker == Broker.FYERS,
            BrokerSymbol.status == LinkStatus.OK,
        )
    )
    if linked is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Fyers does not offer this instrument")


@router.post("/watchlist", status_code=status.HTTP_204_NO_CONTENT)
def watch(db: Db, body: InstrumentIn) -> None:
    _require_fyers_symbol(db, body.instrument_id)
    added = db.execute(
        insert(WatchedInstrument)
        .values(instrument_id=body.instrument_id)
        .on_conflict_do_nothing()
        .returning(WatchedInstrument.instrument_id)
    ).first()
    now = datetime.now(UTC)
    days = missed_days(None, now)
    if added is not None and days is not None:
        # Fill in today so far, once the live feed has picked the instrument up.
        queue_repair(db, [body.instrument_id], *days, run_after=now + timedelta(minutes=2))
    db.commit()


@router.delete("/watchlist/{instrument_id}", status_code=status.HTTP_204_NO_CONTENT)
def unwatch(db: Db, instrument_id: int) -> None:
    row = db.get(WatchedInstrument, instrument_id)
    if row is not None:
        db.delete(row)
        db.commit()


@router.post("/import", status_code=status.HTTP_204_NO_CONTENT)
def import_history(db: Db, user: CurrentUser, body: ImportIn) -> None:
    if not FIRST_DAY <= body.from_day <= body.to_day <= datetime.now(IST).date():
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Choose days between 3 July 2017 and today, with the first before the last",
        )
    _require_fyers_symbol(db, body.instrument_id)
    queue_import(db, body.instrument_id, body.from_day, body.to_day)
    record(
        db,
        user.email,
        "history.import",
        instrument_id=body.instrument_id,
        from_day=body.from_day.isoformat(),
        to_day=body.to_day.isoformat(),
    )
    db.commit()


@router.get("/candles/{instrument_id}")
def candles(db: Db, instrument_id: int) -> list[CandleOut]:
    """Return the latest three-minute candles, newest first."""
    rows = db.execute(
        select(_candles_3m)
        .where(_candles_3m.c.instrument_id == instrument_id)
        .order_by(_candles_3m.c.ts.desc())
        .limit(20)
    )
    return [CandleOut.model_validate(row) for row in rows]
