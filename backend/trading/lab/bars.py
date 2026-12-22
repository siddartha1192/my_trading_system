"""Prices as bars of any length, for testing and running strategies written in code."""

from dataclasses import dataclass
from datetime import date

import numpy as np
from numpy.typing import NDArray

type Floats = NDArray[np.float64]
type Ints = NDArray[np.int64]

INDIA_OPENS = 555  # 09:15, in minutes after midnight
INDIA_CLOSES = 930
_INDIA_AHEAD = 330
_EPOCH = date(1970, 1, 1).toordinal()

TIMEFRAMES = {
    "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240, "1d": 1440,
}  # fmt: skip


@dataclass(frozen=True)
class Bars:
    """Finished bars, oldest first. Times are minutes since 1970."""

    is_india: bool
    starts: Ints
    ends: Ints
    open: Floats
    high: Floats
    low: Floats
    close: Floats
    volume: Floats
    session_end: int = INDIA_CLOSES

    def __len__(self) -> int:
        return len(self.starts)

    @property
    def local(self) -> Ints:
        """Opening times by the market's own clock, which is UTC for crypto."""
        return self.starts + (_INDIA_AHEAD if self.is_india else 0)

    @property
    def days(self) -> Ints:
        return self.local // 1440

    def _columns(self) -> tuple[Ints, Ints, Floats, Floats, Floats, Floats, Floats]:
        return (
            self.starts, self.ends, self.open, self.high, self.low, self.close, self.volume,
        )  # fmt: skip

    def part(self, first: int, last: int) -> "Bars":
        cut = slice(first, last)
        starts, ends, o, h, low, c, v = self._columns()
        return Bars(
            self.is_india, starts[cut], ends[cut], o[cut], h[cut], low[cut], c[cut], v[cut],
            self.session_end,
        )  # fmt: skip

    def joined(self, other: "Bars") -> "Bars":
        starts, ends, o, h, low, c, v = (
            np.concatenate(pair) for pair in zip(self._columns(), other._columns(), strict=True)
        )
        return Bars(self.is_india, starts, ends, o, h, low, c, v, self.session_end)

    @classmethod
    def build(
        cls,
        rows: NDArray[np.float64],
        minutes: int,
        *,
        is_india: bool,
        session_end: int = INDIA_CLOSES,
    ) -> "Bars":
        """Join shorter candles into bars of `minutes`.

        A row is the opening minute since 1970, open, high, low, close and volume. In India bars
        are counted from the opening of the market, as on TradingView, so the last one of a
        day can be shorter. Elsewhere they are counted from midnight UTC.
        """
        rows = rows[np.argsort(rows[:, 0], kind="stable")] if len(rows) else rows.reshape(0, 6)
        starts = rows[:, 0].astype(np.int64)
        local = starts + (_INDIA_AHEAD if is_india else 0)
        day, minute = local // 1440, local % 1440
        if is_india:
            inside = (minute >= INDIA_OPENS) & (minute < session_end)
            rows, day, minute = rows[inside], day[inside], minute[inside]
        if minutes >= 1440:
            group = day
            opens = day * 1440 + (INDIA_OPENS if is_india else 0)
            ends = day * 1440 + (session_end if is_india else 1440)
        else:
            offset = INDIA_OPENS if is_india else 0
            part = (minute - offset) // minutes
            group = day * 1440 + part
            opens = day * 1440 + offset + part * minutes
            ends = opens + minutes
            if is_india:
                ends = np.minimum(ends, day * 1440 + session_end)
        ahead = _INDIA_AHEAD if is_india else 0
        count = len(rows)
        if not count:
            nothing, whole = np.empty(0), np.empty(0, dtype=np.int64)
            return cls(
                is_india, whole, whole, nothing, nothing, nothing, nothing, nothing, session_end
            )
        first = np.flatnonzero(np.r_[True, group[1:] != group[:-1]])
        last = np.r_[first[1:], count] - 1
        return cls(
            is_india,
            (opens - ahead)[first],
            (ends - ahead)[first],
            rows[first, 1].copy(),
            np.maximum.reduceat(rows[:, 2], first),
            np.minimum.reduceat(rows[:, 3], first),
            rows[last, 4].copy(),
            np.add.reduceat(rows[:, 5], first),
            session_end,
        )


def day_number(day: date) -> int:
    return day.toordinal() - _EPOCH


def date_of(number: int) -> date:
    return date.fromordinal(_EPOCH + int(number))
