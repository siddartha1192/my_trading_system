"""What it would take to earn a wanted sum each month.

It draws months at random from the results of a test, or from a win rate and the usual win and
loss. So it says what those results are worth, and nothing about whether they will repeat.
"""

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

_MONTHS = 20_000


@dataclass(frozen=True, slots=True)
class Goal:
    average: float  # of a month, at the size given
    low: float  # one month in ten is worse than this
    high: float  # one in ten is better
    losing_months_pct: float
    reached_pct: float  # months that reach the wanted sum at the size given
    losing_year_pct: float
    trades: float  # in a month
    times: float | None  # the size it takes for an average month to reach it. None: no size does
    capital: float | None  # so that one losing trade costs no more than `risk_pct` of it
    worst_fall: float  # one year in ten falls by more than this from its peak, at that size


def check(
    results: Sequence[float],
    *,
    trades_a_month: float,
    target: float,
    usual_loss: float,
    risk_pct: float,
) -> Goal:
    """`results` are those of single trades, after charges."""
    rng = np.random.default_rng(1)  # fixed, so that the same question has the same answer
    drawn = np.asarray(results, dtype=np.float64)
    counts = rng.poisson(trades_a_month, _MONTHS)
    picked = rng.choice(drawn, int(counts.sum())) if counts.sum() else np.zeros(0)
    ends = np.concatenate([[0], np.cumsum(counts)])
    sums = np.concatenate([[0.0], np.cumsum(picked)])
    months = sums[ends[1:]] - sums[ends[:-1]]
    years = months[: _MONTHS // 12 * 12].reshape(-1, 12)
    average = float(drawn.mean() * trades_a_month)
    times = target / average if average > 0 else None
    paths = np.concatenate([np.zeros((len(years), 1)), np.cumsum(years, axis=1)], axis=1)
    falls = (np.maximum.accumulate(paths, axis=1) - paths).max(axis=1)
    return Goal(
        average=average,
        low=float(np.percentile(months, 10)),
        high=float(np.percentile(months, 90)),
        losing_months_pct=float((months < 0).mean() * 100),
        reached_pct=float((months >= target).mean() * 100),
        losing_year_pct=float((years.sum(axis=1) < 0).mean() * 100),
        trades=trades_a_month,
        times=times,
        capital=usual_loss * times / risk_pct * 100 if times is not None else None,
        worst_fall=float(np.percentile(falls, 90)) * (times or 1),
    )


def invented(win_pct: float, win: float, loss: float) -> list[float]:
    """A thousand trades with this win rate, each winning or losing the usual sum."""
    wins = round(win_pct * 10)
    return [win] * wins + [-loss] * (1000 - wins)
