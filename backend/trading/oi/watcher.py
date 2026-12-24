"""Tells the user the moment an open interest signal comes. It never places an order."""

import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

import httpx
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from trading.alerts.service import raise_alert
from trading.backtest.definition import OiSignal, Underlying
from trading.backtest.history import HistoryError
from trading.core.config import IST
from trading.core.service import run_until_stopped
from trading.instruments.models import Market
from trading.market_data.calendar import is_trading_day
from trading.oi import signal
from trading.oi.book import TodayBook, why_missing
from trading.oi.models import OiWatch

log = logging.getLogger(__name__)

NAME = "oi-watcher"
_LATE = 10  # minutes after which a signal is no news any more


class Watcher:
    def __init__(self, engine: Engine, book: TodayBook, clock: Callable[[], datetime]) -> None:
        self._engine = engine
        self._book = book
        self._clock = clock

    def step(self) -> None:
        with Session(self._engine) as session:
            names = session.scalars(select(OiWatch.underlying)).all()
        for name in names:
            try:
                self._look(Underlying(name))
            except Exception:  # one index must not stop the others
                log.exception("%s could not be watched", name)

    def _look(self, underlying: Underlying) -> None:
        now = self._clock()
        local = now.astimezone(IST)
        today, minute = local.date(), local.hour * 60 + local.minute
        with Session(self._engine) as session:
            watch = session.get(OiWatch, underlying)
            if watch is None:
                return
            watch.seen_at = now
            rule = OiSignal.model_validate(watch.rule)
            start = watch.start.hour * 60 + watch.start.minute
            until = rule.until.hour * 60 + rule.until.minute
            closed = underlying.market == Market.INDIA and not is_trading_day(today)
            idle = closed or watch.decided_on == today or minute < start
            if idle:
                watch.problem = None
            session.commit()
        if idle:
            return
        found, problem = None, None
        try:
            found, problem = self._find(underlying, rule, now, start, until)
        except HistoryError as exc:
            problem = str(exc)
        with Session(self._engine) as session:
            watch = session.get(OiWatch, underlying, with_for_update=True)
            if watch is None or watch.rule != rule.model_dump(mode="json"):
                return  # changed meanwhile, so the next look decides
            watch.problem = problem
            if found is not None:
                watch.decided_on, watch.outcome = today, signal.as_json(found)
                if minute - found.minute <= _LATE:
                    raise_alert(session, *_message(underlying, found, today))
            elif minute > until + _LATE:
                watch.decided_on, watch.outcome = today, None
            session.commit()

    def _find(
        self, underlying: Underlying, rule: OiSignal, now: datetime, start: int, until: int
    ) -> tuple[signal.Reading | None, str | None]:
        # The nearest expiry when it begins to look, as in a backtest.
        begins = now.astimezone(IST).replace(hour=start // 60, minute=start % 60, second=0)
        expiries = self._book.expiries(underlying, begins)
        flow = self._book.flow(underlying, expiries[0], now) if expiries else None
        if flow is None:
            return None, why_missing(underlying)
        found = signal.first_signal(flow, rule, start, until)
        seen = int(flow.minutes[-1])
        midnight = now.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
        if found is None and seen + 3 <= until and now - midnight > timedelta(minutes=seen + _LATE):
            return None, f"No new open interest since {seen // 60:02}:{seen % 60:02}"
        return found, None


def _message(underlying: Underlying, found: signal.Reading, today: date) -> tuple[str, str]:
    kind = "call" if found.direction == "up" else "put"
    at = f"{found.minute // 60:02}:{found.minute % 60:02}"
    return (
        f"{underlying}: open interest points {found.direction}, score {abs(found.score)}",
        f"At {at} on {today:%d %b}, with {underlying} at {found.spot:,.2f}. The setup is to buy"
        f" the {found.at_the_money:,.0f} {kind}.\n{signal.in_words(found)}\n"
        "Nothing was ordered. Check the price and your stop before you do.",
    )


def main(engine: Engine) -> None:
    with httpx.Client() as client:
        watcher = Watcher(engine, TodayBook(engine, client), lambda: datetime.now(UTC))
        run_until_stopped(NAME, lambda _: watcher.step(), every_seconds=5)
