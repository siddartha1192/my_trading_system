"""Daily candles for every NSE share, on any Fyers plan.

The live feed covers only 100 instruments on the Standard plan. Quotes come 50 to a call,
so the whole market takes about 75 calls. A pass during the day gives today's candle so
far, and one after the close completes it. Older days are downloaded share by share.
"""

import logging
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Engine, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, aliased

from trading.core.config import IST, get_settings
from trading.fyers.connection import Login
from trading.fyers.rest import FyersError, FyersRest, LimitReached, LoginExpired
from trading.instruments.models import Broker, BrokerSymbol, Instrument, Kind, LinkStatus
from trading.market_data.calendar import is_trading_day, last_trading_day
from trading.market_data.models import DailyCandle, DailyCoverage, MarketSnapshot
from trading.market_data.universe import CORE_INDICES

log = logging.getLogger(__name__)

SYMBOLS_PER_CALL = 50
_FIRST_SWEEP = time(9, 20)
_LAST_SWEEP = time(15, 40)
_FINAL_SWEEP = time(16, 0)
_MAX_DAYS_PER_CALL = 366
_LONGEST_RETRY = 5  # as a power of 5 minutes, so about two days


class DailyCollector:
    def __init__(self, engine: Engine, rest: FyersRest) -> None:
        self._engine = engine
        self._rest = rest
        self._waiting: list[list[tuple[int, str]]] = []
        self._final = False
        self._day = date.min
        self._saved = 0
        self._last_started: datetime | None = None

    # --- today, from quotes

    def sweep(self, session: Session, login: Login, now: datetime) -> bool:
        """Fetch one call's worth of quotes. Returns False if none are needed now.

        Working a call at a time lets option chains go first when they are due.
        """
        local = now.astimezone(IST)
        if self._waiting and self._day != local.date():
            self._waiting = []
        if not self._waiting:
            if not self._is_due(session, login, now):
                return False
            self._start(session, now, final=local.time() >= _FINAL_SWEEP)
            if not self._waiting:
                return False
        batch = self._waiting[0]
        try:
            quotes = self._rest.quotes(login, [symbol for _, symbol in batch])
        except (LoginExpired, LimitReached):
            raise
        except FyersError:
            log.exception("quotes failed; this pass is abandoned")
            self._waiting = []
            return True
        self._saved += self._save(session, batch, quotes)
        self._waiting.pop(0)
        if not self._waiting:
            self._finish(session, now)
        session.commit()
        return True

    def _is_due(self, session: Session, login: Login, now: datetime) -> bool:
        local = now.astimezone(IST)
        if not is_trading_day(local.date()):
            return False
        gap = timedelta(minutes=login.plan.minutes_between_sweeps)
        if self._last_started is not None and now - self._last_started < gap:
            return False
        if _FIRST_SWEEP <= local.time() <= _LAST_SWEEP:
            return True
        if local.time() < _FINAL_SWEEP:
            return False
        done = select(MarketSnapshot.id).where(
            MarketSnapshot.day == local.date(), MarketSnapshot.is_final
        )
        return session.scalar(done.limit(1)) is None

    def _start(self, session: Session, now: datetime, *, final: bool) -> None:
        rows = [
            (row.id, row.symbol)
            for row in session.execute(
                select(Instrument.id, BrokerSymbol.symbol)
                .join(BrokerSymbol)
                .where(
                    BrokerSymbol.broker == Broker.FYERS,
                    BrokerSymbol.status == LinkStatus.OK,
                    Instrument.is_active,
                    _wanted(),
                )
                .order_by(Instrument.id)
            )
        ]
        self._waiting = [
            rows[start : start + SYMBOLS_PER_CALL]
            for start in range(0, len(rows), SYMBOLS_PER_CALL)
        ]
        self._final, self._day, self._saved = final, now.astimezone(IST).date(), 0
        self._last_started = now

    def _save(
        self,
        session: Session,
        batch: list[tuple[int, str]],
        quotes: dict[str, dict[str, Any]],
    ) -> int:
        ids = [instrument for instrument, _ in batch]
        previous = {
            row.instrument_id: row
            for row in session.scalars(
                select(DailyCandle).where(
                    DailyCandle.instrument_id.in_(ids),
                    DailyCandle.is_final,
                    DailyCandle.day == last_trading_day(self._day),
                )
            )
        }
        rows, answered = [], []
        for instrument, symbol in batch:
            quote = quotes.get(symbol)
            if quote is None:
                continue
            answered.append(instrument)
            row = _todays_candle(quote, self._day, is_index=symbol.endswith("-INDEX"))
            last = previous.get(instrument)
            if last is not None:
                self._compare_with_yesterday(session, last, quote, row)
            if row is not None:
                rows.append({"instrument_id": instrument, "is_final": self._final, **row})
        if rows:
            statement = insert(DailyCandle)
            session.execute(
                statement.on_conflict_do_update(
                    index_elements=["instrument_id", "day"],
                    set_={
                        name: statement.excluded[name]
                        for name in ("open", "high", "low", "close", "volume", "is_final")
                    },
                    where=~DailyCandle.is_final,
                ),
                rows,
            )
        if self._final and answered:
            # Only extend an unbroken range; anything older is downloaded instead.
            session.execute(
                text("""
                UPDATE daily_coverage SET to_day = :day
                WHERE instrument_id = ANY(:ids) AND to_day >= :before AND to_day < :day"""),
                {"day": self._day, "ids": answered, "before": last_trading_day(self._day)},
            )
        return len(rows)

    def _compare_with_yesterday(
        self,
        session: Session,
        last: DailyCandle,
        quote: dict[str, Any],
        today: dict[str, Any] | None,
    ) -> None:
        """Use the official previous close to correct ours, or to notice a split."""
        official = Decimal(str(quote.get("prev_close_price") or 0))
        if official <= 0 or last.close <= 0:
            return
        opened = today["open"] / last.close if today else Decimal(1)
        if abs(official / last.close - 1) > Decimal("0.05") or not (
            Decimal("0.82") < opened < Decimal("1.22")
        ):
            restarted = session.execute(
                text("""
                WITH restarted AS (
                    UPDATE daily_coverage SET from_day = NULL, to_day = NULL,
                        restarted_on = :day, attempts = 0, retry_after = NULL, error = NULL
                    WHERE instrument_id = :id AND restarted_on IS DISTINCT FROM :day
                    RETURNING instrument_id)
                DELETE FROM candles_daily c USING restarted r
                WHERE c.instrument_id = r.instrument_id AND c.day < :day
                RETURNING c.day"""),
                {"id": last.instrument_id, "day": self._day},
            ).all()
            if restarted:
                session.expunge(last)
                log.info("price jump in %s; downloading its history again", last.instrument_id)
        elif last.source == "quote" and official != last.close:
            last.close = official
            last.high, last.low = max(last.high, official), min(last.low, official)

    def _finish(self, session: Session, now: datetime) -> None:
        if self._final and self._was_closed(session):
            log.warning("quotes for %s repeat the day before; treating it as a holiday", self._day)
            session.execute(
                text("DELETE FROM candles_daily WHERE day = :day AND source = 'quote'"),
                {"day": self._day},
            )
            self._saved = 0
        session.add(
            MarketSnapshot(
                day=self._day,
                finished_at=datetime.now(UTC),
                is_final=self._final,
                shares=self._saved,
            )
        )

    def _was_closed(self, session: Session) -> bool:
        """On a holiday missing from our calendar, quotes still show the previous day."""
        same, compared = session.execute(
            text("""
            SELECT count(*) FILTER (WHERE (t.open, t.high, t.low, t.volume)
                                        = (p.open, p.high, p.low, p.volume)), count(*)
            FROM candles_daily t JOIN candles_daily p USING (instrument_id)
            WHERE t.day = :day AND p.day = :before AND t.volume > 0"""),
            {"day": self._day, "before": last_trading_day(self._day)},
        ).one()
        return bool(compared > 100 and same > compared / 2)

    # --- earlier days, from history

    def fill_history(self, session: Session, login: Login, today: date) -> bool:
        """Download one missing stretch of days. Returns False if nothing is missing."""
        yesterday = last_trading_day(today)
        target = first_day_wanted(today)
        future = aliased(Instrument)
        has_futures = select(future.underlying).where(
            future.kind == Kind.FUTURE, future.exchange == "NFO", future.is_active
        )
        row = session.execute(
            select(Instrument.id, BrokerSymbol.symbol, DailyCoverage)
            .join(BrokerSymbol, BrokerSymbol.instrument_id == Instrument.id)
            .outerjoin(DailyCoverage, DailyCoverage.instrument_id == Instrument.id)
            .where(
                BrokerSymbol.broker == Broker.FYERS,
                BrokerSymbol.status == LinkStatus.OK,
                Instrument.is_active,
                _wanted(),
                or_(
                    DailyCoverage.to_day.is_(None),
                    DailyCoverage.to_day < yesterday,
                    DailyCoverage.from_day > target,
                ),
                or_(DailyCoverage.retry_after.is_(None), DailyCoverage.retry_after <= func.now()),
            )
            .order_by(
                # Recent days for every share, then further back, starting with the shares
                # that are traded most.
                (func.coalesce(DailyCoverage.to_day, date.min) >= yesterday),
                Instrument.kind != Kind.INDEX,
                Instrument.underlying.not_in(has_futures),
                DailyCoverage.from_day.desc().nulls_first(),
                Instrument.id,
            )
            .limit(1)
        ).first()
        if row is None:
            return False
        instrument, symbol, coverage = row
        if coverage is None:
            coverage = DailyCoverage(instrument_id=instrument, attempts=0)
            session.add(coverage)
        if coverage.from_day is None or coverage.to_day is None:
            first, last = max(target, yesterday - _days(_MAX_DAYS_PER_CALL - 1)), yesterday
        elif coverage.to_day < yesterday:
            first = max(coverage.to_day + _days(1), yesterday - _days(_MAX_DAYS_PER_CALL - 1))
            last = yesterday
            if first > coverage.to_day + _days(1):
                coverage.from_day = first  # away for over a year, so start again
        else:
            last = coverage.from_day - _days(1)
            first = max(target, last - _days(_MAX_DAYS_PER_CALL - 1))
        try:
            candles = self._rest.daily_candles(login, symbol, first, last)
        except (LoginExpired, LimitReached):
            raise
        except FyersError as exc:
            coverage.attempts += 1
            coverage.error = str(exc)[:500]
            wait = 5 ** min(coverage.attempts, _LONGEST_RETRY)
            coverage.retry_after = datetime.now(UTC) + timedelta(minutes=wait)
            session.commit()
            log.warning("daily history for %s failed: %s", symbol, exc)
            return True
        rows = [
            {
                "instrument_id": instrument,
                "day": day,
                **dict(zip(("open", "high", "low", "close"), map(_price, values), strict=False)),
                "volume": int(values[4]),
                "is_final": True,
                "source": "history",
            }
            for day, values in candles
            if min(values[:4]) > 0
        ]
        if rows:
            statement = insert(DailyCandle)
            session.execute(
                statement.on_conflict_do_update(
                    index_elements=["instrument_id", "day"],
                    set_={
                        name: statement.excluded[name]
                        for name in ("open", "high", "low", "close", "volume", "is_final", "source")
                    },
                ),
                rows,
            )
        coverage.from_day = min(coverage.from_day or first, first)
        coverage.to_day = max(coverage.to_day or last, last)
        coverage.attempts, coverage.error, coverage.retry_after = 0, None, None
        session.commit()
        return True


def first_day_wanted(today: date) -> date:
    years = get_settings().daily_history_years
    return last_trading_day(today) - timedelta(days=round(365.25 * years))


def _wanted() -> Any:
    return or_(
        (Instrument.exchange == "NSE") & (Instrument.kind == Kind.EQUITY),
        Instrument.key.in_(CORE_INDICES),
    )


def _days(count: int) -> timedelta:
    return timedelta(days=count)


def _price(value: Any) -> Decimal:
    return Decimal(str(value))


def _todays_candle(quote: dict[str, Any], day: date, *, is_index: bool) -> dict[str, Any] | None:
    """Turn a quote into today's candle, or None if the share has not traded today."""
    prices = {
        "open": quote.get("open_price"),
        "high": quote.get("high_price"),
        "low": quote.get("low_price"),
        "close": quote.get("lp"),
    }
    if not all(isinstance(price, int | float) and price > 0 for price in prices.values()):
        return None
    volume = int(quote.get("volume") or 0)
    if volume == 0 and not is_index:
        return None
    try:
        stamped = datetime.fromtimestamp(int(quote["tt"]), IST).date()
    except (KeyError, TypeError, ValueError, OverflowError):
        stamped = day
    if stamped != day:
        return None
    candle = {name: _price(price) for name, price in prices.items()}
    # The last price can come from the closing session, outside the day's reported range.
    candle["high"] = max(candle["high"], candle["close"])
    candle["low"] = min(candle["low"], candle["close"])
    return {"day": day, **candle, "volume": volume, "source": "quote"}
