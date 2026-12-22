"""Keeps the daily closing prices of whatever is held, for Value at Risk."""

import logging
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from trading.backtest.history import HistoryError
from trading.core.config import IST
from trading.instruments.models import Instrument, Kind, Market
from trading.lab.bars import Bars
from trading.lab.market import Instruments, look_up
from trading.lab.settings import Market as Wanted
from trading.market_data.calendar import last_trading_day
from trading.orders.models import Position
from trading.risk.exposure import MOST_DAYS
from trading.risk.models import UnderlyingCloses

log = logging.getLogger(__name__)

_RETRY = timedelta(minutes=30)
_LOOK_BACK = {Market.INDIA: timedelta(days=MOST_DAYS * 3 // 2), Market.CRYPTO: timedelta(days=501)}
_EPOCH = date(1970, 1, 1)

type Load = Callable[[Instruments, date, date], Bars]


def _last_finished(market: Market, now: datetime) -> date:
    if market == Market.CRYPTO:
        return now.astimezone(UTC).date() - timedelta(days=1)
    return last_trading_day(now.astimezone(IST).date())


def refresh(engine: Engine, load: Load, now: datetime) -> None:
    """Fetch what is missing for the underlyings of open positions."""
    with Session(engine) as session:
        held = session.execute(
            select(Instrument.market, Instrument.underlying)
            .join(Position, Position.instrument_id == Instrument.id)
            .where(Position.quantity != 0)
            .distinct()
        ).tuples()
        saved = {
            (row.market, row.underlying): row for row in session.scalars(select(UnderlyingCloses))
        }
        due = []
        for market, underlying in held:
            row, last = saved.get((market, underlying)), _last_finished(Market(market), now)
            is_current = row is not None and bool(row.days) and row.days[-1] >= last
            if not is_current and (row is None or now - row.tried_at >= _RETRY):
                due.append((Market(market), underlying, last))
    for market, underlying, last in due:
        _fetch(engine, load, market, underlying, last, now)


def _fetch(
    engine: Engine, load: Load, market: Market, underlying: str, last: date, now: datetime
) -> None:
    days: list[date] = []
    closes: list[float] = []
    error = None
    try:
        with Session(engine) as session:
            item = _chart_of(session, market, underlying, now)
        bars = load(item, last - _LOOK_BACK[market], last)
        days = [_EPOCH + timedelta(days=int(day)) for day in bars.days]
        closes = bars.close.tolist()
        if not days:
            error = "No past prices were found"
    except HistoryError as exc:
        error = str(exc)
        log.warning("no closing prices of %s: %s", underlying, exc)
    with Session(engine) as session:
        row = session.get(UnderlyingCloses, (market, underlying))
        if row is None:
            row = UnderlyingCloses(market=market, underlying=underlying, days=[], closes=[])
            session.add(row)
        if days:  # older ones are better than none
            row.days, row.closes = days, closes
        row.tried_at, row.error = now, error
        session.commit()


def _chart_of(session: Session, market: Market, underlying: str, now: datetime) -> Instruments:
    """The share, index or perpetual whose daily chart shows how the underlying moves."""
    kinds = [Kind.PERPETUAL] if market == Market.CRYPTO else [Kind.INDEX, Kind.EQUITY]
    rows: Sequence[Instrument] = session.scalars(
        select(Instrument)
        .where(
            Instrument.market == market,
            Instrument.underlying == underlying,
            Instrument.kind.in_(kinds),
        )
        # Indices before shares, the NSE before the BSE, and contracts that still trade first.
        .order_by(Instrument.is_active.desc(), Instrument.kind.desc(), Instrument.exchange.desc())
    ).all()
    if market == Market.CRYPTO:
        rows = [row for row in rows if row.key.endswith(f":{underlying}USD")] or rows
    if not rows:
        raise HistoryError(f"There is no chart for {underlying}")
    trade_as = {Kind.PERPETUAL: "perpetual", Kind.INDEX: "futures", Kind.EQUITY: "shares"}
    wanted = Wanted.model_validate(
        {
            "instrument_id": rows[0].id,
            "timeframe": "1d",
            "trade_as": trade_as[Kind(rows[0].kind)],
        }
    )
    return look_up(session, wanted, now)
