"""Runs a scan now, or tests it on the past, and describes the result."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np

from trading.core.config import IST
from trading.indicators.bars import NEVER, Bars, Bools, Floats
from trading.indicators.catalog import INDICATORS, Timeframe
from trading.scanner.data import PriceStore, Shares, chosen, date_of, day_number, newest_day
from trading.scanner.engine import Evaluator, RuleValues, as_of
from trading.scanner.rules import Definition, Rule

HOLD_DAYS = (1, 5, 20, 60)
_TEST_DAYS = 500  # about two years
_EXAMPLES = 50
# Company figures need at least this many trading days before a test says anything.
_LEAST_KNOWN = 20
_COMPARE = {
    "above": "is above",
    "below": "is below",
    "crosses_above": "crossed above",
    "crosses_below": "crossed below",
    "is_true": "yes",
    "is_false": "no",
}


@dataclass(frozen=True)
class Match:
    instrument_id: int
    symbol: str
    name: str
    price: float
    change: float | None
    values: list[dict[str, Any]]
    score: float | None = None  # what the scan sorts by


@dataclass(frozen=True)
class Result:
    prices_at: datetime | None  # when the newest bar ended
    checked: int  # shares with a definite answer
    matches: list[Match]
    matched: set[int]
    # Shares with no answer: too little history, or no trade in the newest period.
    unknown: set[int]


def run_scan(store: PriceStore, definition: Definition, now: datetime) -> Result:
    timeframes = definition.timeframes
    panels, nifty = store.panels(_with_day(timeframes), now, early=definition.early)
    shares = store.shares
    listed = chosen(shares, definition.shares, definition.symbols)
    listed &= np.fromiter((row.is_active for row in shares.rows), np.bool_, len(shares.rows))
    if not listed.any() or any(not len(panels[timeframe].day) for timeframe in timeframes):
        ids = {int(shares.ids[column]) for column in np.flatnonzero(listed)}
        return Result(None, 0, [], set(), ids)

    evaluation = Evaluator(
        panels,
        nifty,
        live=True,
        history=store.company(),
        shares=_are_shares(shares),
        today=day_number(now),
    ).evaluate(definition)
    base = evaluation.base
    current = np.ones(len(shares.rows), dtype=np.bool_)
    for timeframe in timeframes:
        current &= _is_up_to_date(panels[timeframe], timeframe)
    known = listed & current & base.last(evaluation.verdict.known)
    matched = known & base.last(evaluation.verdict.true)

    price = np.array(base.last(base.close), dtype=np.float64)
    change = _daily_change(panels["day"], price, base)
    matches = [
        Match(
            instrument_id=int(shares.ids[column]),
            symbol=shares.rows[column].symbol,
            name=shares.rows[column].name,
            price=float(price[column]),
            change=_rounded(change[column]),
            values=[_describe(item, int(column)) for item in evaluation.values],
            score=_rounded(evaluation.best[column]) if evaluation.best is not None else None,
        )
        for column in np.flatnonzero(matched)
    ]
    matches.sort(key=lambda match: (match.score is None, -(match.score or 0), match.symbol))
    ends = base.last(base.ends)[listed & current & (base.count > 0)]
    return Result(
        prices_at=datetime.fromtimestamp(int(ends.max()), IST) if len(ends) else None,
        checked=int(known.sum()),
        matches=matches,
        matched={match.instrument_id for match in matches},
        unknown={int(shares.ids[column]) for column in np.flatnonzero(listed & ~known)},
    )


def _are_shares(shares: Shares) -> Bools:
    marked = np.ones(len(shares.rows), dtype=np.bool_)
    if shares.nifty is not None:
        marked[shares.nifty] = False
    return marked


def _with_day(timeframes: list[Timeframe]) -> list[Timeframe]:
    return timeframes if "day" in timeframes else [*timeframes, "day"]


def _is_up_to_date(bars: Bars, timeframe: Timeframe) -> Bools:
    """Find shares that traded on the newest day, or in the newest week."""
    newest = np.zeros(bars.columns, dtype=np.bool_)
    if timeframe == "week":
        ends = np.where(bars.count > 0, bars.last(bars.ends), -1)
        newest[ends == ends.max()] = True
    else:
        newest[as_of(bars) == newest_day(bars)] = True
    return newest


def _daily_change(daily: Bars, price: Floats, base: Bars) -> Floats:
    """Change from the last close before the day the price belongs to."""
    if not len(daily.day):
        return np.full(price.shape, np.nan)
    earlier = np.where((daily.day < as_of(base)) & (daily.day != NEVER), daily.close, np.nan)
    count = (~np.isnan(earlier)).sum(axis=0)
    before = earlier[np.maximum(count - 1, 0), np.arange(daily.columns)]
    return np.where(count > 0, 100 * (price / before - 1), np.nan)


def _rounded(value: float) -> float | None:
    """Keep six significant digits, which is more than any screen shows."""
    return float(f"{value:.6g}") if np.isfinite(value) else None


def rule_text(rule: Rule) -> str:
    text = f"{rule.left.label}: {_COMPARE[rule.compare]}"
    if rule.right is not None:
        times = f"{rule.times:g} × " if rule.times != 1 else ""
        text += f" {times}{rule.right.label}"
    elif rule.value is not None:
        text += f" {rule.value:,.15g}"
    return text


def _describe(item: RuleValues, column: int) -> dict[str, Any]:
    return {
        "rule": rule_text(item.rule),
        "unit": INDICATORS[item.rule.left.indicator].unit,
        "left": _rounded(item.left[column]),
        "right": _rounded(item.right[column]) if item.right is not None else item.rule.value,
    }


def try_on_past(store: PriceStore, definition: Definition, now: datetime) -> dict[str, Any]:
    """Measure what happened after each past day on which a share newly matched.

    Buying is assumed at the next day's open, because the signal is only known after the
    close. Each result is compared with the average share of the same list over the same
    days, since a rising market makes any scan look good.
    """
    if definition.is_intraday or definition.early:
        raise ValueError("Only scans that use completed days and weeks can be tested on the past")
    timeframes = definition.timeframes
    panels, nifty = store.panels(_with_day(timeframes), now, early=False)
    shares, base, daily = store.shares, panels[timeframes[0]], panels["day"]
    listed = chosen(shares, definition.shares, definition.symbols)
    if not listed.any() or not len(base.day):
        raise ValueError("There is no price history for these shares yet")

    days = np.unique(daily.day[daily.day != NEVER])[-_TEST_DAYS:]
    history = store.company()
    if definition.needs_company:
        # Today's figures would make a test of earlier days look better than it was.
        first = history.first_day
        days = days[days >= first] if first is not None else days[:0]
        if len(days) < _LEAST_KNOWN:
            since = (
                f"known since {date_of(first):%d %b %Y}" if first is not None else "not known yet"
            )
            raise ValueError(
                f"Company figures are {since}. A test needs at least {_LEAST_KNOWN} trading days"
                " with them, because using today's figures for earlier days would flatter the"
                " result. To test the price rules now, remove the company rules and scores"
            )

    evaluation = Evaluator(
        panels, nifty, live=False, history=history, shares=_are_shares(shares)
    ).evaluate(definition.model_copy(update={"best_first": None}))
    true, known = evaluation.verdict.true, evaluation.verdict.known
    signal = np.zeros(true.shape, dtype=np.bool_)
    signal[1:] = true[1:] & known[:-1] & ~true[:-1]
    signal &= listed
    if timeframes[0] == "week":
        signal = _on_days(signal, base, daily)

    signal &= daily.day >= days[0]
    tested = listed & (daily.count > 0)
    return {
        "from_day": date_of(int(days[0])).isoformat(),
        "to_day": date_of(int(days[-1])).isoformat(),
        "shares": int(tested.sum()),
        "signals": int(signal.sum()),
        "results": [_outcome(daily, signal, tested, days, hold) for hold in HOLD_DAYS],
        "examples": _examples(store, daily, signal),
    }


def _on_days(signal: Bools, weeks: Bars, daily: Bars) -> Bools:
    """Move weekly signals to the last trading day of their week."""
    out = np.zeros(daily.day.shape, dtype=np.bool_)
    for row, column in np.argwhere(signal):
        at = np.searchsorted(daily.day[: daily.count[column], column], weeks.day[row, column])
        out[at, column] = True
    return out


def _returns(daily: Bars, hold: int) -> Floats:
    """Percent gained from the next open to the close `hold` trading days after the signal."""
    out = np.full(daily.close.shape, np.nan)
    if len(out) > hold:
        out[:-hold] = 100 * (daily.close[hold:] / daily.open[1 : len(out) - hold + 1] - 1)
    return out


def _outcome(daily: Bars, signal: Bools, tested: Bools, days: Any, hold: int) -> dict[str, Any]:
    gained = _returns(daily, hold)
    usable = ~np.isnan(gained) & tested & (daily.day >= days[0]) & (daily.day != NEVER)
    index = np.searchsorted(days, daily.day[usable])
    total = np.bincount(index, weights=gained[usable], minlength=len(days))
    size = np.bincount(index, minlength=len(days))
    picked = signal & usable
    results = gained[picked]
    if not len(results):
        return {"days": hold, "signals": 0}
    at = np.searchsorted(days, daily.day[picked])
    market = total[at] / size[at]
    return {
        "days": hold,
        "signals": len(results),
        "average": _rounded(results.mean()),
        "median": _rounded(float(np.median(results))),
        "won_percent": _rounded(100 * float((results > 0).mean())),
        "worst": _rounded(results.min()),
        "best": _rounded(results.max()),
        "market_average": _rounded(market.mean()),
        "beat_market_percent": _rounded(100 * float((results > market).mean())),
    }


def _examples(store: PriceStore, daily: Bars, signal: Bools) -> list[dict[str, Any]]:
    """The most recent signals, so that they can be checked against a chart."""
    rows, columns = np.nonzero(signal)
    newest = np.argsort(daily.day[rows, columns], kind="stable")[::-1][:_EXAMPLES]
    gains = {hold: _returns(daily, hold) for hold in HOLD_DAYS}
    return [
        {
            "symbol": store.shares.rows[columns[n]].symbol,
            "day": date_of(int(daily.day[rows[n], columns[n]])).isoformat(),
            "close": _rounded(daily.close[rows[n], columns[n]]),
            "gains": [_rounded(gains[hold][rows[n], columns[n]]) for hold in HOLD_DAYS],
        }
        for n in newest
    ]
