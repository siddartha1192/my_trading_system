"""Tries new code on made-up prices, to find mistakes before it is saved."""

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from trading.lab.bars import Bars
from trading.lab.run import uses_later_bars
from trading.sandbox.check import BadCode, check
from trading.sandbox.client import Sandbox, StrategyFailed

_SECONDS = 20.0


@dataclass
class Tried:
    inputs: list[dict[str, Any]] = field(default_factory=list)
    problem: str | None = None
    trades: int = 0  # changes of position on all of the made-up markets


def made_up(minutes: int, *, is_india: bool, count: int, seed: int, wild: float = 1) -> Bars:
    """A market that drifts, turns and jumps, on real trading times."""
    rng = np.random.default_rng(seed)
    size = 0.0006 * np.sqrt(minutes) * wild
    waves = np.sin(np.arange(count) / 90) * size * 0.35
    calm = 0.6 + 0.8 * (np.sin(np.arange(count) / 250) > 0)
    close = 1000 * np.exp(np.cumsum(rng.normal(0, size, count) * calm + waves))
    opened = np.r_[1000, close[:-1]] * (1 + rng.normal(0, size * 0.1, count))
    reach = np.abs(rng.normal(0, size * 0.6, (2, count)))
    day_length = 1 if minutes >= 1440 else -(-375 // minutes) if is_india else 1440 // minutes
    day, part = np.divmod(np.arange(count), day_length)
    if is_india:  # leave out weekends
        day = day + day // 5 * 2
    opens = 225 if is_india else 0
    starts = (20_454 + day) * 1440 + opens + part * minutes
    ends = starts + (375 if is_india and minutes >= 1440 else minutes)
    if is_india:
        ends = np.minimum(ends, (20_454 + day) * 1440 + 600)
    return Bars(
        is_india,
        starts,
        ends,
        opened,
        np.maximum(opened, close) * (1 + reach[0]),
        np.minimum(opened, close) * (1 - reach[1]),
        close,
        rng.integers(1_000, 50_000, count).astype(float),
    )


def _markets() -> list[tuple[str, Bars]]:
    return [
        ("15-minute bars in India", made_up(15, is_india=True, count=5000, seed=1)),
        ("1-hour crypto bars", made_up(60, is_india=False, count=4000, seed=2, wild=1.5)),
        ("daily bars in India", made_up(1440, is_india=True, count=1000, seed=3)),
    ]


def try_out(box: Sandbox, code: str) -> Tried:
    """Load the code, run it on several markets, and look for signals from the future."""
    tried = Tried()
    try:
        check(code)
        tried.inputs = box.load(code)
        for name, bars in _markets():
            box.prices(bars)
            try:
                wishes = box.run({}, seconds=_SECONDS)
                if uses_later_bars(box, {}, wishes, len(bars)):
                    tried.problem = (
                        f"It uses prices from the future. On {name}, its earlier signals change"
                        " when the last bars are left out."
                    )
                    return tried
            except StrategyFailed as exc:
                tried.problem = f"On {name}: {exc}"
                return tried
            tried.trades += int(np.count_nonzero(np.diff(wishes.position)))
    except (BadCode, StrategyFailed) as exc:
        tried.problem = str(exc)
    return tried
