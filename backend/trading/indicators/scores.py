"""Scores from 0 to 100 that place a share among the others on the same day.

A fixed limit such as "P/E below 15" picks many shares in one year and none in another. A
place among the rest does not have that problem. Shares that hardly trade are left out, since
their prices say little and they cannot be bought in any size.
"""

import numpy as np

from trading.indicators import core
from trading.indicators.bars import NEVER, Bars, Bools, Floats, Ints
from trading.indicators.company import Companies

LEAST_TURNOVER = 10_000_000  # rupees a day, on average over 20 days
_LEAST_PEERS = 10
PARTS = ("quality", "value", "growth", "momentum")
_YEAR, _HALF, _SKIP = 252, 126, 21


def percentile(values: Floats, day: Ints, among: Bools) -> Floats:
    """Place each value among those of the same day: 0 is the lowest and 100 the highest."""
    out = np.full(values.shape, np.nan)
    usable = among & np.isfinite(values) & (day != NEVER)
    found, days = values[usable], day[usable]
    if not len(found):
        return out
    order = np.lexsort((found, days))
    found, days = found[order], days[order]
    place = np.arange(len(found))
    new_day = np.append(True, days[1:] != days[:-1])
    new_value = new_day | np.append(True, found[1:] != found[:-1])
    start = np.maximum.accumulate(np.where(new_day, place, 0))
    size = np.diff(np.append(np.flatnonzero(new_day), len(found)))
    count = np.repeat(size, size)
    # Equal values share the middle of their places.
    runs = np.flatnonzero(new_value)
    lengths = np.diff(np.append(runs, len(found)))
    middle = np.repeat(runs + (lengths - 1) / 2, lengths)
    with np.errstate(divide="ignore", invalid="ignore"):
        score = np.where(count >= _LEAST_PEERS, 100 * (middle - start) / (count - 1), np.nan)
    placed = np.empty(len(found))
    placed[order] = score
    out[usable] = placed
    return out


def _average(parts: list[Floats], least: int) -> Floats:
    """Average the parts that are known, if there are at least `least` of them."""
    stacked = np.stack(parts)
    known = np.isfinite(stacked).sum(axis=0)
    total = np.where(np.isfinite(stacked), stacked, 0.0).sum(axis=0)
    return np.where(known >= least, total / np.maximum(known, 1), np.nan)


def yearly_volatility(bars: Bars, length: int) -> Floats:
    """How much the daily change varies, as percent a year."""
    with np.errstate(divide="ignore", invalid="ignore"):
        daily = np.log(bars.close / core.shift(bars.close, 1))
    out: Floats = 100 * np.sqrt(_YEAR) * core.stdev(daily, length)
    return out


def steady_momentum(bars: Bars) -> Floats:
    """The average of the 6 and 12-month gains, divided by the yearly volatility.

    It leaves out the latest month, which tends to reverse, as NSE's momentum indices do.
    """
    before = core.shift(bars.close, _SKIP)
    gains = (core.rate_of_change(before, _HALF) + core.rate_of_change(before, _YEAR)) / 2
    volatility = yearly_volatility(bars, _YEAR)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(volatility > 0, gains / volatility, np.nan)


class Scores:
    def __init__(self, bars: Bars, companies: Companies, shares: Bools) -> None:
        turnover = core.sma(bars.volume * bars.close, 20)
        with np.errstate(invalid="ignore"):
            self._among = shares & (turnover >= LEAST_TURNOVER)
        self._bars = bars
        self._companies = companies

    def score(self, name: str) -> Floats:
        """Return the score with this name, calculated once for these bars."""
        saved = self._companies.scores
        if name not in saved:
            saved[name] = getattr(self, f"_{name}")()
        return saved[name]

    def _place(self, key: str, among: Bools | None = None, *, low: bool = False) -> Floats:
        """Where a figure places the share, with a low figure being good if `low`."""
        values = self._companies.figure(key)
        chosen = self._among if among is None else self._among & among
        return percentile(-values if low else values, self._bars.day, chosen)

    def _momentum(self) -> Floats:
        return percentile(steady_momentum(self._bars), self._bars.day, self._among)

    def _quality(self) -> Floats:
        """Return on capital, real cash and low debt. Lenders are compared with lenders."""
        lender = self._companies.figure("is_financial") == 1
        others = _average(
            [
                self._place("roe", ~lender),
                self._place("roce", ~lender),
                self._place("cash_to_profit", ~lender),
                percentile(-self._debt(), self._bars.day, self._among & ~lender),
            ],
            least=2,
        )
        lenders = _average([self._place("roe", lender), self._place("roa", lender)], least=1)
        return np.where(lender, lenders, others)

    def _debt(self) -> Floats:
        borrowed = self._companies.figure("debt_to_equity")
        owed = self._companies.figure("liabilities_to_equity")
        return np.where(np.isnan(owed), borrowed, owed)

    def _value(self) -> Floats:
        """Cheap for its profit, assets and sector. A company without profit has no score."""
        earns = np.isfinite(self._companies.figure("pe"))
        keys = ("pe", "pe_to_sector", "pb", "ev_ebitda")
        score = _average([self._place(key, low=True) for key in keys], least=2)
        return np.where(earns, score, np.nan)

    def _growth(self) -> Floats:
        keys = ("sales_growth", "profit_growth", "sales_growth_quarter", "profit_growth_quarter")
        return _average([self._place(key) for key in keys], least=2)

    def _overall(self) -> Floats:
        """The four scores with equal weight. All four are needed."""
        return _average([self.score(name) for name in PARTS], least=4)
