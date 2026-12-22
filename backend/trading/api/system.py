from datetime import datetime

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import distinct_on

from trading.api.deps import Db
from trading.instruments.models import (
    Broker,
    BrokerSymbol,
    Instrument,
    InstrumentSync,
    LinkStatus,
    Market,
)

router = APIRouter(prefix="/system", tags=["system"])


class SyncOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    market: Market
    status: str
    started_at: datetime
    finished_at: datetime | None
    error: str | None


class BrokerStatus(BaseModel):
    broker: Broker
    linked: int
    conflicts: int
    verified_at: datetime | None


class SystemStatus(BaseModel):
    active_instruments: dict[Market, int]
    brokers: list[BrokerStatus]
    syncs: list[SyncOut]


@router.get("/status")
def system_status(db: Db) -> SystemStatus:
    instruments: dict[str, int] = {
        market: count
        for market, count in db.execute(
            select(Instrument.market, func.count())
            .where(Instrument.is_active)
            .group_by(Instrument.market)
        )
    }
    links = {
        broker: (linked, conflicts, verified_at)
        for broker, linked, conflicts, verified_at in db.execute(
            select(
                BrokerSymbol.broker,
                func.count().filter(BrokerSymbol.status == LinkStatus.OK),
                func.count().filter(BrokerSymbol.status == LinkStatus.CONFLICT),
                func.max(BrokerSymbol.verified_at),
            ).group_by(BrokerSymbol.broker)
        )
    }
    latest = db.scalars(
        select(InstrumentSync)
        .ext(distinct_on(InstrumentSync.market))
        .order_by(InstrumentSync.market, InstrumentSync.started_at.desc())
    )
    brokers = []
    for broker in Broker:
        linked, conflicts, verified_at = links.get(broker, (0, 0, None))
        brokers.append(
            BrokerStatus(broker=broker, linked=linked, conflicts=conflicts, verified_at=verified_at)
        )
    return SystemStatus(
        active_instruments={market: instruments.get(market, 0) for market in Market},
        brokers=brokers,
        syncs=[SyncOut.model_validate(run) for run in latest],
    )
