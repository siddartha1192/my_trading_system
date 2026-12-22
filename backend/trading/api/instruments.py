from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from trading.api.deps import Db
from trading.instruments.models import (
    Broker,
    BrokerSymbol,
    ContractSpec,
    Instrument,
    Kind,
    Market,
)
from trading.instruments.service import blocked_reason, search_query

router = APIRouter(prefix="/instruments", tags=["instruments"])

_MARKET_BROKERS = {
    Market.INDIA: (Broker.FYERS, Broker.ZERODHA, Broker.KOTAK),
    Market.CRYPTO: (Broker.DELTA,),
}


class InstrumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    key: str
    exchange: str
    kind: Kind
    underlying: str
    name: str
    expiry: date | None
    strike: Decimal | None
    option_type: str | None


class SpecOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    valid_from: date
    valid_to: date | None
    lot_size: Decimal
    tick_size: Decimal
    contract_value: Decimal


class BrokerOut(BaseModel):
    broker: Broker
    symbol: str | None
    token: str | None
    verified_at: datetime | None
    tradable: bool
    reason: str | None


class InstrumentDetail(InstrumentOut):
    expires_at: datetime | None
    trading_session: str | None
    specs: list[SpecOut]
    brokers: list[BrokerOut]


@router.get("")
def search(
    db: Db,
    q: Annotated[str, Query(min_length=2, max_length=60)],
    kind: Kind | None = None,
    exchange: Annotated[str | None, Query(max_length=10)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[InstrumentOut]:
    rows = db.scalars(search_query(q, kind, exchange).limit(limit))
    return [InstrumentOut.model_validate(row) for row in rows]


@router.get("/{instrument_id}")
def detail(db: Db, instrument_id: int) -> InstrumentDetail:
    instrument = db.get(Instrument, instrument_id)
    if instrument is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such instrument")
    specs = db.scalars(
        select(ContractSpec)
        .where(ContractSpec.instrument_id == instrument_id)
        .order_by(ContractSpec.valid_from.desc())
    )
    links = {
        link.broker: link
        for link in db.scalars(
            select(BrokerSymbol).where(BrokerSymbol.instrument_id == instrument_id)
        )
    }
    now = datetime.now(UTC)
    brokers = []
    for broker in _MARKET_BROKERS[Market(instrument.market)]:
        link = links.get(broker)
        reason = blocked_reason(instrument, link, now)
        brokers.append(
            BrokerOut(
                broker=broker,
                symbol=link.symbol if link else None,
                token=link.token if link else None,
                verified_at=link.verified_at if link else None,
                tradable=reason is None,
                reason=reason,
            )
        )
    return InstrumentDetail(
        **InstrumentOut.model_validate(instrument).model_dump(),
        expires_at=instrument.expires_at,
        trading_session=instrument.trading_session,
        specs=[SpecOut.model_validate(spec) for spec in specs],
        brokers=brokers,
    )
