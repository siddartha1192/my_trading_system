"""What we need to know about a contract before trading it."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading.core.config import IST
from trading.instruments.models import (
    Broker,
    BrokerSymbol,
    ContractSpec,
    Instrument,
    Kind,
    Market,
)
from trading.instruments.service import blocked_reason
from trading.market_data.calendar import is_trading_day
from trading.market_data.universe import trading_hours


@dataclass(frozen=True, slots=True)
class Contract:
    id: int
    key: str
    market: str
    exchange: str
    kind: str
    underlying: str
    expiry: date | None
    expires_at: datetime | None
    strike: Decimal | None
    option_type: str | None
    symbol: str  # at the venue that supplies prices
    lot: Decimal
    tick: Decimal
    multiplier: Decimal
    trading_session: str | None
    blocked: str | None
    max_order: Decimal | None = None

    @property
    def is_option(self) -> bool:
        return self.kind == Kind.OPTION

    def closed_reason(self, now: datetime) -> str | None:
        """Why it cannot be traded at this moment, or None."""
        if self.expires_at is not None and self.expires_at <= now:
            return "It has expired"
        if self.market == Market.CRYPTO:
            return None
        local = now.astimezone(IST)
        opens, closes = trading_hours(self.trading_session)
        if not is_trading_day(local.date()) or not opens <= local.time() < closes:
            return "The market is closed"
        return None


def load(session: Session, ids: Iterable[int], now: datetime) -> dict[int, Contract]:
    wanted = set(ids)
    if not wanted:
        return {}
    rows = session.execute(
        select(Instrument, ContractSpec, BrokerSymbol)
        .outerjoin(
            ContractSpec,
            (ContractSpec.instrument_id == Instrument.id) & ContractSpec.valid_to.is_(None),
        )
        .outerjoin(
            BrokerSymbol,
            (BrokerSymbol.instrument_id == Instrument.id)
            & (
                ((Instrument.market == Market.INDIA) & (BrokerSymbol.broker == Broker.FYERS))
                | ((Instrument.market == Market.CRYPTO) & (BrokerSymbol.broker == Broker.DELTA))
            ),
        )
        .where(Instrument.id.in_(wanted))
    ).tuples()
    contracts = {}
    for instrument, spec, link in rows:
        blocked = blocked_reason(instrument, link, now)
        if blocked is None and spec is None:
            blocked = "Its lot size is not known"
        contracts[instrument.id] = Contract(
            id=instrument.id,
            key=instrument.key,
            market=instrument.market,
            exchange=instrument.exchange,
            kind=instrument.kind,
            underlying=instrument.underlying,
            expiry=instrument.expiry,
            expires_at=instrument.expires_at,
            strike=instrument.strike,
            option_type=instrument.option_type,
            symbol=link.symbol if link else "",
            lot=spec.lot_size if spec else Decimal(1),
            tick=spec.tick_size if spec else Decimal("0.01"),
            multiplier=spec.contract_value if spec else Decimal(1),
            trading_session=instrument.trading_session,
            blocked=blocked,
            max_order=spec.max_order if spec else None,
        )
    return contracts
