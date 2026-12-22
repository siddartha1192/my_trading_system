from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from trading.core.config import IST
from trading.fyers.protocol import Quote

# Trades can reach us slightly after the minute they belong to has ended.
_GRACE_SECONDS = 2


@dataclass(slots=True)
class LiveCandle:
    instrument_id: int
    minute: int  # epoch seconds at the start of the minute
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int = 0


@dataclass(frozen=True, slots=True)
class Watched:
    """What the candle builder needs to know about an instrument."""

    instrument_id: int
    opens: time
    closes: time


class CandleBuilder:
    """Turns quotes into one-minute candles, dated by the exchange's clock."""

    def __init__(self) -> None:
        self._previous: dict[int, Quote] = {}
        self._open: dict[tuple[int, int], LiveCandle] = {}
        self._closed_through = 0

    def reset(self) -> None:
        """Call after reconnecting: trades were missed, so earlier totals mean nothing."""
        self._previous.clear()

    def forget(self, instrument_id: int) -> None:
        self._previous.pop(instrument_id, None)

    def add(self, watched: Watched, quote: Quote) -> None:
        key = watched.instrument_id
        previous = self._previous.get(key)
        self._previous[key] = quote
        if previous is None:
            return  # this describes trades from before we were listening
        if quote.volume is not None and (quote.volume, quote.traded_at) == (
            previous.volume,
            previous.traded_at,
        ):
            return  # only the bid or ask moved; nothing was traded
        minute = quote.traded_at // 60 * 60
        traded = datetime.fromtimestamp(quote.traded_at, IST)
        if not watched.opens <= traded.time() < watched.closes or minute < self._closed_through:
            return

        candle = self._open.get((key, minute))
        if candle is None:
            candle = LiveCandle(key, minute, quote.price, quote.price, quote.price, quote.price)
            self._open[key, minute] = candle
        candle.close = quote.price
        candle.high = max(candle.high, quote.price)
        candle.low = min(candle.low, quote.price)

        if traded.date() != datetime.fromtimestamp(previous.traded_at, IST).date():
            candle.volume += quote.volume or 0  # daily totals start again each morning
            return
        # The feed can skip trades. A new high or low for the day reveals one it skipped.
        if quote.high and previous.high and quote.high > previous.high:
            candle.high = max(candle.high, quote.high)
        if quote.low and previous.low and quote.low < previous.low:
            candle.low = min(candle.low, quote.low)
        if quote.volume is not None and previous.volume is not None:
            candle.volume += max(0, quote.volume - previous.volume)

    def take_closed(self, now: datetime) -> list[LiveCandle]:
        """Remove and return candles whose minute has ended."""
        cutoff = (int(now.timestamp()) - _GRACE_SECONDS) // 60 * 60
        self._closed_through = max(self._closed_through, cutoff)
        ready = [key for key in self._open if key[1] < cutoff]
        return [self._open.pop(key) for key in ready]


type CandleRow = tuple[int, datetime, Any, Any, Any, Any, int, int | None]


def live_rows(candles: Iterable[LiveCandle]) -> list[CandleRow]:
    return [
        (
            item.instrument_id,
            datetime.fromtimestamp(item.minute, UTC),
            item.open,
            item.high,
            item.low,
            item.close,
            item.volume,
            None,
        )
        for item in candles
    ]


def history_rows(instrument_id: int, candles: Iterable[list[Any]]) -> list[CandleRow]:
    return [
        (
            instrument_id,
            datetime.fromtimestamp(row[0], UTC),
            # Through text, so 0.05 is stored as 0.05 and not its nearest binary fraction.
            *(Decimal(str(value)) for value in row[1:5]),  # type: ignore[misc]
            int(row[5]),
            int(row[6]) if len(row) > 6 and row[6] is not None else None,
        )
        for row in candles
    ]


@dataclass(frozen=True, slots=True)
class Comparison:
    compared: int
    price_differs: int
    volume_differs: int
    missing: int


def stage(session: Session, rows: Iterable[CandleRow]) -> None:
    """Load rows into a temporary table that lasts until the transaction ends."""
    session.execute(text("DROP TABLE IF EXISTS stage_candles"))
    session.execute(
        text("""
        CREATE TEMP TABLE stage_candles (
            instrument_id bigint, ts timestamptz, open numeric(20,8), high numeric(20,8),
            low numeric(20,8), close numeric(20,8), volume bigint, oi bigint
        ) ON COMMIT DROP""")
    )
    driver = session.connection().connection.driver_connection
    if driver is None:
        raise RuntimeError("no database connection")
    with driver.cursor() as cursor, cursor.copy("COPY stage_candles FROM STDIN") as copy:
        for row in rows:
            copy.write_row(row)


def compare_staged(session: Session) -> Comparison:
    """Compare staged history with the live candles it is about to replace."""
    row = session.execute(
        text("""
        SELECT count(*) FILTER (WHERE c.source = 'live'),
            count(*) FILTER (WHERE c.source = 'live' AND
                (c.open, c.high, c.low, c.close) <> (s.open, s.high, s.low, s.close)),
            count(*) FILTER (WHERE c.source = 'live' AND c.volume <> s.volume),
            count(*) FILTER (WHERE c.ts IS NULL)
        FROM stage_candles s LEFT JOIN candles_1m c USING (instrument_id, ts)""")
    ).one()
    return Comparison(*row)


def save_staged(session: Session, source: str) -> None:
    """Store staged candles. The broker's record replaces ours, never the other way round."""
    session.execute(
        text("""
        INSERT INTO candles_1m AS c
            (instrument_id, ts, open, high, low, close, volume, oi, source)
        SELECT instrument_id, ts, open, high, low, close, volume, oi, :source FROM stage_candles
        ON CONFLICT (instrument_id, ts) DO UPDATE SET
            open = excluded.open, high = excluded.high, low = excluded.low,
            close = excluded.close, volume = excluded.volume, oi = excluded.oi,
            source = excluded.source
        WHERE (c.source = 'live' OR excluded.source = 'history')
          AND (c.open, c.high, c.low, c.close, c.volume, c.oi, c.source) IS DISTINCT FROM
              (excluded.open, excluded.high, excluded.low, excluded.close, excluded.volume,
               excluded.oi, excluded.source)"""),
        {"source": source},
    )
