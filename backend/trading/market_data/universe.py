from dataclasses import dataclass
from datetime import datetime, time

from sqlalchemy import ColumnElement, case, or_, select
from sqlalchemy.orm import Session

from trading.fyers.connection import Plan
from trading.instruments.models import Broker, BrokerSymbol, Instrument, Kind, LinkStatus
from trading.market_data.calendar import CLOSE, OPEN
from trading.market_data.candles import Watched
from trading.market_data.models import WatchedInstrument

CORE_INDICES = (
    "NSE:NIFTY:INDEX",
    "NSE:BANKNIFTY:INDEX",
    "NSE:FINNIFTY:INDEX",
    "NSE:MIDCPNIFTY:INDEX",
    "NSE:NIFTYNXT50:INDEX",
    "NSE:INDIAVIX:INDEX",
    "BSE:SENSEX:INDEX",
    "BSE:BANKEX:INDEX",
)


@dataclass(frozen=True, slots=True)
class Subscription:
    watched: Watched
    symbol: str
    token: str


@dataclass(frozen=True, slots=True)
class Universe:
    subscriptions: list[Subscription]
    left_out: int


def trading_hours(session: str | None) -> tuple[time, time]:
    """Read "0915-1545|1815-1916", where only the first range is normal trading."""
    try:
        start, end = (session or "").split("|")[0].split("-")
        return time(int(start[:2]), int(start[2:])), time(int(end[:2]), int(end[2:]))
    except ValueError:
        return OPEN, CLOSE


def choose(session: Session, plan: Plan, now: datetime) -> Universe:
    """Pick what to stream: main indices, then the watchlist, then every NSE share.

    Shares are only added on a plan with room for them all, so that a scan never runs on
    an arbitrary part of the market.
    """
    is_core = Instrument.key.in_(CORE_INDICES)
    wanted: list[ColumnElement[bool]] = [is_core, WatchedInstrument.instrument_id.is_not(None)]
    if plan.symbols >= 5_000:
        wanted.append((Instrument.exchange == "NSE") & (Instrument.kind == Kind.EQUITY))
    rows = session.execute(
        select(Instrument.id, Instrument.trading_session, BrokerSymbol.symbol, BrokerSymbol.token)
        .join(BrokerSymbol, BrokerSymbol.instrument_id == Instrument.id)
        .outerjoin(WatchedInstrument, WatchedInstrument.instrument_id == Instrument.id)
        .where(
            BrokerSymbol.broker == Broker.FYERS,
            BrokerSymbol.status == LinkStatus.OK,
            Instrument.is_active,
            or_(Instrument.expires_at.is_(None), Instrument.expires_at > now),
            or_(*wanted),
        )
        .order_by(
            case((is_core, 0), (WatchedInstrument.instrument_id.is_not(None), 1), else_=2),
            WatchedInstrument.added_at,
            Instrument.id,
        )
    ).all()
    chosen = [
        Subscription(Watched(row.id, *trading_hours(row.trading_session)), row.symbol, row.token)
        for row in rows[: plan.symbols]
    ]
    return Universe(chosen, len(rows) - len(chosen))
