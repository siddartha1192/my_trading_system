"""Backtests each day that a strategy traded by itself, to show whether the two agree."""

import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, func, or_, select
from sqlalchemy.orm import Session

from trading.autorun.models import DONE, SKIPPED, AutoDay, AutoLeg, AutoRun
from trading.backtest import report
from trading.backtest.definition import Period, Strategy
from trading.backtest.engine import STILL_OPEN, Backtest
from trading.backtest.history import History, HistoryError, Source
from trading.core.config import IST
from trading.orders.models import Account

log = logging.getLogger(__name__)

_MOST_TRIES = 3


def compare_next(
    engine: Engine, make_source: Callable[[Strategy, datetime], Source], now: datetime
) -> bool:
    """Compare one finished day. Returns False if there is none to do.

    Past prices of a day are complete once the day is over, so this waits until then.
    """
    today = now.astimezone(IST).date()
    midnight = datetime.combine(today, datetime.min.time(), IST)
    with Session(engine) as session:
        row = (
            session.execute(
                select(AutoDay, AutoRun, Account.capital)
                .join(AutoRun, AutoRun.id == AutoDay.run_id)
                .join(Account, Account.id == AutoRun.account_id)
                .where(
                    AutoDay.state.in_([DONE, SKIPPED]),
                    AutoDay.comparison.is_(None),
                    AutoDay.day < today,
                    or_(AutoDay.exited_at.is_(None), AutoDay.exited_at < midnight),
                    or_(AutoDay.compare_after.is_(None), AutoDay.compare_after <= now),
                )
                .order_by(AutoDay.id)
                .limit(1)
            )
            .tuples()
            .first()
        )
        if row is None:
            return False
        day, run, capital = row
        day_id, definition = day.id, run.definition
        # A monthly cycle that starts on this day has to begin with the expiry that was traded,
        # however few days it had left, as if after a stop.
        traded = session.scalar(select(func.min(AutoLeg.expiry)).where(AutoLeg.day_id == day.id))
        after = traded - timedelta(days=1) if traded else date.min
        period = Period(
            first_day=day.day,
            last_day=day.day,
            capital=float(capital),
            slippage_pct=run.slippage_pct,
        )
    found: dict[str, Any] | None = None
    failure = ""
    try:
        strategy = Strategy.model_validate(definition)
        history = History(engine, make_source(strategy, now), today)
        outcome = Backtest(strategy, period, history, after=after, ended="stop")
        found = _describe(outcome)
    except (HistoryError, ValueError) as exc:
        failure = str(exc)
    except Exception:
        log.exception("day %d could not be compared", day_id)
        failure = "Something went wrong. The server log has details."
    with Session(engine) as session:
        saved = session.get(AutoDay, day_id, with_for_update=True)
        if saved is None:
            return True  # deleted meanwhile
        if found is not None:
            saved.comparison = found
        elif not failure:
            saved.compare_after = now + timedelta(hours=6)  # its test trade has not ended yet
        else:
            saved.compare_tries += 1
            saved.compare_after = now + timedelta(hours=1)
            if saved.compare_tries >= _MOST_TRIES:
                saved.comparison = {"status": "failed", "reason": failure}
        session.commit()
    return True


def _describe(test: Backtest) -> dict[str, Any] | None:
    outcome = test.run()
    if outcome.trades:
        row = report.trade_row(0, 1, outcome.trades[0])
        for name in ("run_id", "number"):
            del row[name]
        for name in ("entered_at", "exited_at", "expiry"):
            row[name] = row[name].isoformat()
        return {"status": "traded", **row}
    reason = outcome.skipped[0].reason if outcome.skipped else "The strategy does not trade then"
    if outcome.quiet:
        reason = "The signal did not come"
    return None if reason == STILL_OPEN else {"status": "skipped", "reason": reason}
