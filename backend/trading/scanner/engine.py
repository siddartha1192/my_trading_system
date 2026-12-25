"""Runs a scan over arrays of bars.

One calculation gives the answer at every past bar. A live scan reads the newest bar and a
history test reads them all, so the two cannot disagree.
"""

from dataclasses import dataclass
from functools import reduce

import numpy as np

from trading.indicators import core
from trading.indicators.bars import NEVER, Bars, Bools, Floats, Ints
from trading.indicators.catalog import TIMEFRAMES, Context, Timeframe, compute
from trading.indicators.company import Companies, CompanyHistory
from trading.scanner.rules import Definition, Group, Operand, Rule


@dataclass(frozen=True)
class Verdict:
    """Whether something is true, and whether there was enough data to tell."""

    true: Bools
    known: Bools


@dataclass(frozen=True)
class RuleValues:
    """The newest value on each side of one rule, for every share."""

    rule: Rule
    left: Floats
    right: Floats | None


@dataclass(frozen=True)
class Evaluation:
    base: Bars
    verdict: Verdict
    values: list[RuleValues]
    best: Floats | None  # what to sort by, for every share


class Evaluator:
    """Evaluates scans over one set of bars, reusing indicators that rules share."""

    def __init__(
        self,
        panels: dict[Timeframe, Bars],
        benchmark: Bars | None,
        *,
        live: bool,
        history: CompanyHistory | None = None,
        shares: Bools | None = None,
        today: int | None = None,
    ) -> None:
        self._panels = panels
        self._benchmark = benchmark
        # Live, the newest bar is judged as of now, so it may use anything known by now.
        self._live = live
        self._shares = shares
        self._companies: Companies | None = None
        if history is not None:
            daily = panels["day"]
            days = _as_of_today(daily, today) if live and today is not None else daily.day
            self._companies = Companies(history, days)
        self._indicators: dict[str, Floats] = {}
        self._positions: dict[tuple[Timeframe, Timeframe], Ints] = {}

    def evaluate(self, definition: Definition) -> Evaluation:
        base = definition.timeframes[0]
        values: list[RuleValues] = []
        verdict = self._group(definition.rules, base, values)
        best = None
        if definition.best_first is not None:
            daily = self._panels["day"]
            best = _newest(daily, self._operand(definition.best_first, "day"))
        self._indicators.clear()
        return Evaluation(self._panels[base], verdict, values, best)

    def _group(self, group: Group, base: Timeframe, values: list[RuleValues]) -> Verdict:
        parts = [
            self._group(item, base, values)
            if isinstance(item, Group)
            else self._rule(item, base, values)
            for item in group.items
        ]
        true = [part.true for part in parts]
        false = [part.known & ~part.true for part in parts]
        if group.match == "all":
            yes, no = reduce(np.logical_and, true), reduce(np.logical_or, false)
        else:
            yes, no = reduce(np.logical_or, true), reduce(np.logical_and, false)
            if group.match == "none":
                yes, no = no, yes
        # One rule can settle the answer even if another lacks data.
        return Verdict(yes, yes | no)

    def _rule(self, rule: Rule, base: Timeframe, values: list[RuleValues]) -> Verdict:
        # Work at the finer of the two timeframes, where both sides can change.
        used = {rule.left.timeframe, rule.right.timeframe if rule.right else rule.left.timeframe}
        timeframe = next(item for item in TIMEFRAMES if item in used)
        left = self._operand(rule.left, timeframe)
        right = None
        if rule.right is not None:
            right = self._operand(rule.right, timeframe) * rule.times
        verdict = _compare(rule, left, right)
        bars = self._panels[timeframe]
        values.append(
            RuleValues(
                rule,
                _newest(bars, left),
                _newest(bars, right) if right is not None else None,
            )
        )
        if timeframe == base:
            return verdict
        position = self._position(timeframe, base)
        return Verdict(_pick(verdict.true, position, False), _pick(verdict.known, position, False))

    def _operand(self, operand: Operand, timeframe: Timeframe) -> Floats:
        key = operand.model_dump_json(exclude={"ago"})
        values = self._indicators.get(key)
        if values is None:
            daily = operand.timeframe == "day"
            context = Context(
                self._panels[operand.timeframe],
                self._benchmark,
                self._companies if daily else None,
                self._shares if daily else None,
            )
            values = compute(context, operand.indicator, operand.params)
            self._indicators[key] = values
        values = core.shift(values, operand.ago)
        if operand.timeframe == timeframe:
            return values
        return _pick(values, self._position(operand.timeframe, timeframe), np.nan)

    def _position(self, coarse: Timeframe, fine: Timeframe) -> Ints:
        """For each fine bar, find the newest coarse bar that was complete by its end."""
        found = self._positions.get((coarse, fine))
        if found is None:
            large, small = self._panels[coarse], self._panels[fine]
            found = np.full(small.ends.shape, -1, dtype=np.int64)
            for column in range(small.columns):
                size, count = int(large.count[column]), int(small.count[column])
                if not count:
                    continue
                ends = np.searchsorted(
                    large.ends[:size, column], small.ends[:count, column], side="right"
                )
                if self._live:
                    ends[-1] = size
                found[:count, column] = ends - 1
            self._positions[coarse, fine] = found
        return found


def _as_of_today(bars: Bars, today: int) -> Ints:
    """Date each share's newest bar today, since figures that came after it are known by now."""
    days = bars.day.copy()
    if len(days):
        columns = np.flatnonzero(bars.count)
        rows = bars.count[columns] - 1
        days[rows, columns] = np.maximum(days[rows, columns], today)
    return days


def _pick[T: (Floats, Bools)](values: T, position: Ints, missing: float | bool) -> T:
    if not len(values):
        return np.full(position.shape, missing, dtype=values.dtype)
    picked = np.take_along_axis(values, np.maximum(position, 0), axis=0)
    picked[position < 0] = missing
    return picked


def _newest(bars: Bars, values: Floats) -> Floats:
    if not len(values):
        return np.full(bars.columns, np.nan)
    out = np.array(bars.last(values), dtype=np.float64)
    out[bars.count == 0] = np.nan
    return out


def _compare(rule: Rule, left: Floats, right: Floats | None) -> Verdict:
    if rule.compare in ("is_true", "is_false"):
        known = ~np.isnan(left)
        return Verdict(known & (left == (1.0 if rule.compare == "is_true" else 0.0)), known)
    other = right if right is not None else np.full(left.shape, rule.value)
    known = ~np.isnan(left) & ~np.isnan(other)
    if rule.compare == "above":
        return Verdict(known & (left > other), known)
    if rule.compare == "below":
        return Verdict(known & (left < other), known)
    left_before, other_before = core.shift(left, 1), core.shift(other, 1)
    known = known & ~np.isnan(left_before) & ~np.isnan(other_before)
    if rule.compare == "crosses_above":
        crossed = (left > other) & (left_before <= other_before)
    else:
        crossed = (left < other) & (left_before >= other_before)
    return Verdict(known & crossed, known)


def as_of(bars: Bars) -> Ints:
    """Return the day of each share's newest bar, or -1 if it has none."""
    if not len(bars.day):
        return np.full(bars.columns, -1, dtype=np.int64)
    days = np.array(bars.last(bars.day), dtype=np.int64)
    days[(bars.count == 0) | (days == NEVER)] = -1
    return days
