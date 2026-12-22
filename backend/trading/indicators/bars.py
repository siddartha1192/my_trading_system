"""Price bars for many instruments at once, as arrays shaped (bar, instrument).

Each column holds one instrument's own bars from oldest to newest with no holes, so
"20 bars ago" always means 20 bars that really traded. Shorter columns end in NaN.
"""

from dataclasses import dataclass, replace
from functools import cached_property

import numpy as np
from numpy.typing import NDArray

type Floats = NDArray[np.float64]
type Ints = NDArray[np.int64]
type Bools = NDArray[np.bool_]

NEVER = np.iinfo(np.int64).max


@dataclass(frozen=True)
class Rows:
    """Bars one after another, sorted by instrument and then by time."""

    column: Ints  # which instrument
    day: Ints  # days since 1970, in India
    start: Ints  # epoch seconds
    ends: Ints  # when the bar is complete, in epoch seconds
    open: Floats
    high: Floats
    low: Floats
    close: Floats
    volume: Floats

    def __len__(self) -> int:
        return len(self.column)

    def take(self, chosen: Bools | Ints) -> "Rows":
        return replace(self, **{name: getattr(self, name)[chosen] for name in self.__annotations__})

    def merge(self, period: Ints) -> "Rows":
        """Combine neighbouring bars that have the same instrument and period."""
        if not len(self):
            return self
        new = np.ones(len(self), dtype=bool)
        new[1:] = (np.diff(self.column) != 0) | (np.diff(period) != 0)
        first = np.flatnonzero(new)
        last = np.append(first[1:], len(self)) - 1
        return Rows(
            column=self.column[first],
            day=self.day[last],
            start=self.start[first],
            ends=np.maximum.reduceat(self.ends, first),
            open=self.open[first],
            high=np.maximum.reduceat(self.high, first),
            low=np.minimum.reduceat(self.low, first),
            close=self.close[last],
            volume=np.add.reduceat(self.volume, first),
        )

    def after_price_breaks(self) -> "Rows":
        """Drop bars from before an overnight jump too large to be trading.

        NSE limits most shares to moves of 20% a day. A larger jump is almost always a split
        or bonus that the history was not adjusted for, and an average across it is wrong.
        """
        if not len(self):
            return self
        overnight = (np.diff(self.column) == 0) & (np.diff(self.day) != 0)
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio = self.open[1:] / self.close[:-1]
        broken = np.zeros(len(self), dtype=bool)
        broken[1:] = overnight & ((ratio < 0.67) | (ratio > 1.5))
        if not broken.any():
            return self
        starts = np.zeros(int(self.column.max()) + 1, dtype=np.int64)
        np.maximum.at(starts, self.column[broken], np.flatnonzero(broken))
        return self.take(np.arange(len(self)) >= starts[self.column])

    def to_bars(self, columns: int, limit: int) -> "Bars":
        """Arrange as arrays, keeping the newest `limit` bars of each instrument."""
        count = np.bincount(self.column, minlength=columns).astype(np.int64)
        offset = np.cumsum(count) - count
        position = (
            np.arange(len(self)) - offset[self.column] - np.maximum(count - limit, 0)[self.column]
        )
        keep = position >= 0
        count = np.minimum(count, limit)
        shape = (int(count.max(initial=0)), columns)
        at = (position[keep], self.column[keep])

        def floats(values: Floats) -> Floats:
            out = np.full(shape, np.nan)
            out[at] = values[keep]
            return out

        def ints(values: Ints) -> Ints:
            out = np.full(shape, NEVER)
            out[at] = values[keep]
            return out

        return Bars(
            count=count,
            day=ints(self.day),
            start=ints(self.start),
            ends=ints(self.ends),
            open=floats(self.open),
            high=floats(self.high),
            low=floats(self.low),
            close=floats(self.close),
            volume=floats(self.volume),
        )


@dataclass(frozen=True)
class Bars:
    count: Ints  # bars in each column
    day: Ints
    start: Ints
    ends: Ints
    open: Floats
    high: Floats
    low: Floats
    close: Floats
    volume: Floats

    @property
    def columns(self) -> int:
        return len(self.count)

    def last[T: np.generic](self, values: NDArray[T]) -> NDArray[T]:
        """Return each column's value at its newest bar. Check `count` for empty columns."""
        if not len(values):
            raise ValueError("there are no bars")
        newest: NDArray[T] = values[np.maximum(self.count - 1, 0), np.arange(self.columns)]
        return newest

    @cached_property
    def new_day(self) -> Bools:
        """Mark the first bar of each day."""
        out = np.ones(self.day.shape, dtype=bool)
        out[1:] = self.day[1:] != self.day[:-1]
        return out
