"""Prices from the live feed, for whoever watches an open trade.

Asking Fyers for the price of a held option every few seconds can use up the calls of a whole
day, and then its stop is no longer watched. The live feed costs no calls. So whoever needs a
price names it here, the feed streams it, and everyone reads it from the same table.

A price that is wrong is worse than none. One is only given out if the feed is alive and has
said something about that very contract within the last minute, or an ordinary call has
confirmed that nothing had changed. For everything else the reader asks Fyers, as before.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Engine, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from trading.instruments.models import Broker
from trading.market_data.models import FeedStatus, LiveQuote

# The indices trade every second, so a feed that is silent for longer is not working.
ALIVE = timedelta(seconds=5)
# An option can go without a change for minutes. After this long it is looked up once.
QUIET = timedelta(seconds=60)
# Names nobody has asked for in this time are no longer streamed.
WANTED = timedelta(minutes=2)
_RENEW = timedelta(seconds=30)


@dataclass(frozen=True, slots=True)
class Found:
    """`quotes` have the fields of Fyers' own answer: lp, and bid, ask and volume if known."""

    quotes: dict[str, dict[str, Any]]
    at: datetime | None  # the moment until which they are right


def read(engine: Engine, symbols: Sequence[str], now: datetime, *, watch: bool = True) -> Found:
    """The prices that can be relied on. The caller has to ask Fyers for the others.

    With `watch`, the feed is asked to supply them from now on.
    """
    names = sorted(set(symbols))
    if not names:
        return Found({}, None)
    with Session(engine) as session:
        alive_at = session.scalar(
            select(FeedStatus.quotes_at).where(FeedStatus.broker == Broker.FYERS)
        )
        rows = {
            row.symbol: row
            for row in session.scalars(select(LiveQuote).where(LiveQuote.symbol.in_(names)))
        }
        found: dict[str, dict[str, Any]] = {}
        if alive_at is not None and now - alive_at < ALIVE:
            found = {name: _fields(row) for name, row in rows.items() if _is_known(row, now)}
        late = [name for name in names if name not in rows or now - rows[name].wanted_at > _RENEW]
        if late and watch:
            session.execute(
                insert(LiveQuote)
                .values([{"symbol": name, "wanted_at": now, "since": now} for name in late])
                .on_conflict_do_update(index_elements=["symbol"], set_={"wanted_at": now})
            )
            session.commit()
    return Found(found, alive_at if found else None)


def confirm(engine: Engine, answers: Mapping[str, Mapping[str, Any]], now: datetime) -> None:
    """Compare an answer from Fyers with the feed. If they agree, silence meant no change.

    If they do not agree, the feed's price stays unused until the feed moves again.
    """
    rows = [
        (symbol, *(Decimal(str(quote.get(name) or 0)) for name in ("lp", "bid", "ask")))
        for symbol, quote in sorted(answers.items())
    ]
    if not rows:
        return
    quote = LiveQuote
    with Session(engine) as session:
        for symbol, price, bid, ask in rows:
            session.execute(
                update(quote)
                .where(
                    quote.symbol == symbol,
                    quote.heard_at.is_not(None),
                    quote.price == price,
                    or_(quote.bid.is_(None), quote.bid == bid),
                    or_(quote.ask.is_(None), quote.ask == ask),
                )
                .values(confirmed_at=now)
            )
        session.commit()


def count_streamed(session: Session, now: datetime) -> int:
    """How many prices the feed supplies at the moment to those who watch open trades."""
    return (
        session.scalar(
            select(func.count())
            .select_from(LiveQuote)
            .where(LiveQuote.heard_at.is_not(None), LiveQuote.wanted_at > now - WANTED)
        )
        or 0
    )


def _is_known(row: LiveQuote, now: datetime) -> bool:
    if row.heard_at is None or row.price is None:
        return False
    return now - max(row.heard_at, row.confirmed_at or row.heard_at) < QUIET


def _fields(row: LiveQuote) -> dict[str, Any]:
    values = {"lp": row.price, "bid": row.bid, "ask": row.ask, "volume": row.volume}
    return {name: value for name, value in values.items() if value is not None}
