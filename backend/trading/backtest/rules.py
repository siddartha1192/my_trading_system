"""The decisions a strategy makes.

A backtest and a strategy running on live prices both make them here, so that a result on
past prices says something about what the same strategy does next.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Self

from trading.backtest.definition import Leg, MonthlyCycle, Strategy
from trading.market_data.calendar import is_trading_day

FILL_WITHIN = 5  # minutes. An entry that takes longer is missed.
DELTA_WITHIN = 0.03  # further from the delta that was asked for, it is another trade
SOONEST = 10  # trading days that the month after a stop or target must have left
LIMITS = ("stop", "target", "overall stop", "overall target")  # reasons to have closed
FURTHEST = 0.4  # strikes further from the money than this are never looked at
INDIA_EXPIRES = 15 * 60 + 30  # minutes since midnight in India
CRYPTO_EXPIRES = 17 * 60 + 30


class Missing(Exception):
    """This day cannot be traded. The message says why."""


# Choosing contracts


def crypto_expiry(leg: Leg, day: date, minute: int) -> date:
    """Delta has one expiry every day. `minute` counts from midnight in India."""
    first = day if minute < CRYPTO_EXPIRES else day + timedelta(days=1)
    match leg.expiry:
        case "nearest":
            return first
        case "next":
            return first + timedelta(days=1)
        case "weekly":
            return first + timedelta(days=(4 - first.weekday()) % 7)
        case "monthly":
            friday = _last_friday(first)
            return friday if friday >= first else _last_friday(friday + timedelta(days=7))


def first_india_expiry(day: date, minute: int) -> date:
    return day if minute < INDIA_EXPIRES else day + timedelta(days=1)


def monthly(upcoming: Sequence[date]) -> list[date]:
    """The last expiry of each month."""
    return sorted({(item.year, item.month): item for item in sorted(upcoming)}.values())


def cycle_expiry(
    cycle: MonthlyCycle,
    upcoming: Sequence[date],
    left: Callable[[date], int],
    after: date,
    ended: str | None,
) -> date | None:
    """The monthly expiry to open a trade for today. None if it is not time.

    `left` counts the trading days until an expiry. `after` is the last one that is done with,
    and `ended` is why its trade was closed.
    """
    fewest = cycle.at_least
    if ended in LIMITS and cycle.after_limit == "next_month":
        fewest = min(fewest, SOONEST)
    return next(
        (
            expiry
            for expiry in monthly(upcoming)
            if expiry > after and fewest <= left(expiry) <= cycle.days_before
        ),
        None,
    )


def cycle_start(cycle: MonthlyCycle, upcoming: Sequence[date], left: Callable[[date], int]) -> date:
    """The last expiry whose day to enter had passed when it all began. It is left alone, so
    that the first trade is opened as early as it should be."""
    passed = [expiry for expiry in monthly(upcoming) if left(expiry) < cycle.days_before]
    return max(passed, default=date.min)


def india_expiry(leg: Leg, upcoming: Sequence[date]) -> date:
    """Pick from the listed expiries that are still to come, in order."""
    if leg.expiry == "monthly":
        upcoming = monthly(upcoming)
    index = 1 if leg.expiry == "next" else 0
    if len(upcoming) <= index:
        raise Missing("No expiry was found")
    return upcoming[index]


def _last_friday(day: date) -> date:
    last = (day.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - 4) % 7)


def pick_strike(leg: Leg, strikes: Sequence[float], spot: float) -> int:
    """Return the position of the strike to trade, for rules that need no option prices."""
    away = 1 if leg.option == "CE" else -1
    rule = leg.strike
    aim = spot * (1 + away * rule.value / 100) if rule.by == "percent" else spot
    chosen = min(range(len(strikes)), key=lambda n: abs(strikes[n] - aim))
    if rule.by == "steps":
        chosen += away * int(rule.value)
    if not 0 <= chosen < len(strikes):
        raise Missing(f"No strike was listed {abs(int(rule.value))} steps away")
    return chosen


def is_other_delta(strategy: Strategy, leg: Leg, found: float) -> bool:
    """Is the closest delta too far from the one wanted? Weeks from expiry, few strikes trade
    at a time, and the next best one can make a very different trade."""
    return (
        strategy.cycle is not None
        and leg.strike.by == "delta"
        and abs(found - leg.strike.value) > DELTA_WITHIN
    )


def trading_days_until(day: date, expiry: date) -> int:
    later = (day + timedelta(days=n) for n in range(1, (expiry - day).days + 1))
    return sum(is_trading_day(item) for item in later)


# Leaving


@dataclass(slots=True)
class LegLimits:
    """A leg's own stop and target. They can move as its price does."""

    sold: bool
    trail: bool
    cost: float  # what it was opened at
    stop: float | None
    target: float | None
    best: float  # the best price so far

    @classmethod
    def at_entry(cls, leg: Leg, cost: float) -> Self:
        against = 1 if leg.side == "sell" else -1
        return cls(
            sold=leg.side == "sell",
            trail=leg.trail,
            cost=cost,
            stop=cost * (1 + against * leg.stop_pct / 100) if leg.stop_pct is not None else None,
            target=(
                cost * (1 - against * leg.target_pct / 100) if leg.target_pct is not None else None
            ),
            best=cost,
        )

    def check(self, opened: float, high: float, low: float) -> tuple[str, float] | None:
        """Return why to close and at what price, or move the stop along.

        Live there is a single price, which is then given for all three.
        """
        sold = self.sold
        if self.stop is not None and (high >= self.stop if sold else low <= self.stop):
            return "stop", max(self.stop, opened) if sold else min(self.stop, opened)
        if self.target is not None and (low <= self.target if sold else high >= self.target):
            return "target", self.target
        if self.trail and self.stop is not None:
            best = min(self.best, low) if sold else max(self.best, high)
            self.stop += best - self.best
            self.best = best
        return None

    def move_to_cost(self) -> None:
        """After another leg was stopped, give up no more than this one's gain."""
        if self.stop is None or (self.cost < self.stop if self.sold else self.cost > self.stop):
            self.stop = self.cost


def is_back_at_cost(leg: Leg, cost: float, high: float, low: float) -> bool:
    """Has a stopped leg's price returned to where it was opened?"""
    return low <= cost if leg.side == "sell" else high >= cost


@dataclass(slots=True)
class TradeLimits:
    """The stop and target for all legs together, in money and after charges."""

    stop: float | None
    target: float | None
    trail: bool
    peak: float = 0.0
    worst: float = 0.0

    @classmethod
    def at_entry(cls, strategy: Strategy, premium: float) -> Self:
        """`premium` is the money paid or received for all legs together."""
        scale = abs(premium) / 100 if strategy.limit_unit == "premium" else 1.0
        return cls(
            strategy.stop * scale if strategy.stop else None,
            strategy.target * scale if strategy.target else None,
            strategy.trail,
        )

    def check(self, result: float) -> str | None:
        self.worst, self.peak = min(self.worst, result), max(self.peak, result)
        if self.stop is not None and result <= (self.peak if self.trail else 0) - self.stop:
            return "overall stop"
        if self.target is not None and result >= self.target:
            return "overall target"
        return None
