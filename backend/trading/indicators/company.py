"""Company figures as arrays shaped like the prices, using only what was known on each day."""

from dataclasses import dataclass, field

import numpy as np

from trading.indicators.bars import NEVER, Floats, Ints

# After a quarter without a fresh look, a figure is no longer trusted.
KEEP_DAYS = 100
_SPAN = 1_000_000  # more days than any date here


@dataclass(frozen=True)
class SourceHistory:
    """What one source said, sorted by column and then by day."""

    column: Ints
    seen: Ints  # the day we first saw it, counted from 1970
    checked: Ints  # the last day on which it was still so
    values: dict[str, Floats]

    def find(self, days: Ints) -> Ints:
        """For each bar, find the newest row that was known by then, or -1."""
        columns = np.broadcast_to(np.arange(days.shape[1]), days.shape)
        if not len(self.column):
            return np.full(days.shape, -1, dtype=np.int64)
        usable = days != NEVER
        wanted = columns * _SPAN + np.where(usable, days, 0)
        at = np.searchsorted(self.column * _SPAN + self.seen, wanted, side="right") - 1
        row = np.maximum(at, 0)
        good = usable & (at >= 0) & (self.column[row] == columns)
        good &= days <= self.checked[row] + KEEP_DAYS
        return np.where(good, at, -1)


@dataclass(frozen=True)
class CompanyHistory:
    sources: list[SourceHistory]

    @property
    def first_day(self) -> int | None:
        """The first day on which anything was known."""
        days = [int(source.seen.min()) for source in self.sources if len(source.seen)]
        return min(days, default=None)


@dataclass(frozen=True)
class Companies:
    """The figures for one set of bars, each on the day given for it."""

    history: CompanyHistory
    days: Ints
    _rows: list[Ints] = field(default_factory=list, repr=False)
    # Scores take a while, and one scan often uses the same ones several times.
    scores: dict[str, Floats] = field(default_factory=dict, repr=False)

    def figure(self, key: str) -> Floats:
        if not self._rows:
            self._rows.extend(source.find(self.days) for source in self.history.sources)
        out = np.full(self.days.shape, np.nan)
        for source, rows in zip(self.history.sources, self._rows, strict=True):
            if len(source.column):
                values = np.where(rows >= 0, source.values[key][np.maximum(rows, 0)], np.nan)
                out = np.where(np.isnan(out), values, out)
        return out
