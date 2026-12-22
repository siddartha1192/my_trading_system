import logging
from collections.abc import Callable
from datetime import UTC, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from trading.core.config import IST
from trading.instruments.models import Broker, BrokerSymbol, LinkStatus
from trading.market_data.calendar import LAST_CLOSE, is_trading_day
from trading.market_data.models import OptionSnapshot

log = logging.getLogger(__name__)

_FIRST = time(9, 18)  # the first three-minute period ends here
SLOT_SECONDS = 180


def current_slot(now: datetime) -> datetime | None:
    """Return the three-minute mark to record now, or None outside trading."""
    slot = datetime.fromtimestamp(int(now.timestamp()) // SLOT_SECONDS * SLOT_SECONDS, UTC)
    local = slot.astimezone(IST)
    if is_trading_day(local.date()) and _FIRST <= local.time() <= LAST_CLOSE:
        return slot
    return None


def _number[T](row: dict[str, Any], name: str, convert: Callable[[Any], T]) -> T | None:
    value = row.get(name)
    return None if value is None or value == "" else convert(value)


def _price(value: Any) -> Decimal:
    return Decimal(str(value))


def expiries(chain: dict[str, Any]) -> list[str]:
    return [str(item["expiry"]) for item in chain.get("expiryData") or []]


def save_chain(
    session: Session, chain: dict[str, Any], slot: datetime, captured_at: datetime
) -> int:
    """Store one chain and return how many options were saved."""
    entries = chain["optionsChain"]
    options = {row["symbol"]: row for row in entries if row.get("option_type") in ("CE", "PE")}
    spot = next(
        (_number(row, "ltp", _price) for row in entries if not row.get("option_type")), None
    )
    known = {
        symbol: instrument_id
        for symbol, instrument_id in session.execute(
            select(BrokerSymbol.symbol, BrokerSymbol.instrument_id).where(
                BrokerSymbol.broker == Broker.FYERS,
                BrokerSymbol.status == LinkStatus.OK,
                BrokerSymbol.symbol.in_(options),
            )
        )
    }
    if len(known) < len(options):
        log.warning("%d options in the chain are not known", len(options) - len(known))
    rows = []
    for symbol, instrument_id in known.items():
        row = options[symbol]
        greeks = row.get("greeks") or {}
        rows.append(
            {
                "instrument_id": instrument_id,
                "ts": slot,
                "captured_at": captured_at,
                "spot": spot,
                "ltp": _number(row, "ltp", _price),
                "bid": _number(row, "bid", _price),
                "ask": _number(row, "ask", _price),
                "volume": _number(row, "volume", int),
                "oi": _number(row, "oi", int),
                **{
                    name: _number(greeks, name, float)
                    for name in ("iv", "delta", "gamma", "theta", "vega")
                },
            }
        )
    if rows:
        session.execute(insert(OptionSnapshot).on_conflict_do_nothing(), rows)
    return len(rows)
