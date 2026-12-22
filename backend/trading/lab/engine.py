"""Turns what a strategy wants into trades, the way an account would have made them.

This part is trusted and runs outside the sandbox, so a strategy cannot report its own profit.

- A wish made at the end of a bar is filled at the open of the next one.
- Stops and targets are filled at their price, or at the open if the price jumped past them.
- If one bar reaches both the stop and the target, the stop counts, because nobody can know
  which came first.
- After a stop, a target or the daily close, the next trade waits until the strategy changes
  its mind or asks for a new entry. Live trading does the same.
"""

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from trading.lab.bars import Bars, day_number
from trading.lab.market import Instruments
from trading.lab.settings import TestSettings
from trading.sandbox.client import Wishes

type Floats = NDArray[np.float64]


@dataclass(slots=True)
class Trade:
    side: int
    entered: int  # number of the bar
    exited: int
    entered_at: int  # minutes since 1970
    exited_at: int
    entry_price: float
    exit_price: float
    units: float
    gross: float  # at market prices
    slippage: float
    fees: float
    net: float
    worst: float  # the lowest point while it was open
    reason: str  # signal, stop, target, trail, day_end, test_end


@dataclass
class Outcome:
    trades: list[Trade]
    days: NDArray[np.int64]  # days since 1970 that have prices
    money: Floats  # at the end of each of them, with open trades at the market price
    curve: Floats  # the same at the end of every bar
    capital: float
    too_small: int = 0  # entries that the capital did not cover

    @property
    def daily(self) -> Floats:
        """What each day made or lost."""
        return np.diff(self.money, prepend=self.capital)


def begins(bars: Bars, settings: TestSettings) -> int:
    """The first bar of the test. The ones before it only let averages settle."""
    return int(np.searchsorted(bars.days, day_number(settings.first)))


def simulate(bars: Bars, wishes: Wishes, item: Instruments, settings: TestSettings) -> Outcome:
    count = len(bars)
    position = wishes.position.astype(np.int64)
    if settings.direction == "long":
        position = np.maximum(position, 0)
    elif settings.direction == "short":
        position = np.minimum(position, 0)
    # What to hold during each bar: the wish made at the end of the bar before it.
    held = np.r_[0, position[:-1]] if count else position
    fresh = np.zeros(count, dtype=bool)  # a new trade may start here
    if count:
        fresh[1:] = held[1:] != held[:-1]
        if wishes.entry is not None:
            fresh[1:] |= wishes.entry[:-1] & (held[1:] != 0)
    # A trade that would have begun before the test is not joined halfway, as in live trading.
    begin = begins(bars, settings)
    fresh[:begin] = False
    changes = np.flatnonzero(np.r_[held[1:] != held[:-1], True]) + 1 if count else held
    chances = np.flatnonzero(fresh & (held != 0))
    closing = _closing(bars, settings.close_at) if settings.close_at is not None else None

    money, trades, too_small = settings.capital, [], 0
    open_pnl = np.zeros(count)
    banked = np.zeros(count)
    free_from = 0
    for start in chances.tolist():
        if start < free_from:
            continue
        side = int(held[start])
        # The bar at whose open the strategy no longer wants this.
        until = int(changes[np.searchsorted(changes, start, side="right")])
        end, exit_at_close, reason = until, False, "signal"
        if closing is not None:
            last, at_close = closing
            if last[start] < start:
                continue  # too late in the day to begin
            if last[start] < end:
                end, exit_at_close, reason = int(last[start]), bool(at_close[start]), "day_end"
        if end == start and not exit_at_close:
            continue
        if end >= count and not exit_at_close:
            end, exit_at_close, reason = count - 1, True, "test_end"
        price = float(bars.open[start])
        units = _units(settings, item, money, price)
        # A broker takes no trade that the money left in the account does not cover.
        if units <= 0 or units * price * item.margin > money * (1 + 1e-9):
            too_small += 1
            continue
        # The bars during which stops are watched
        stop_at = end + 1 if exit_at_close else end
        hit = _first_hit(bars, wishes, side, start, stop_at, price)
        if hit is not None:
            end, exit_price, reason = hit
            exited_at = int(bars.starts[end] + (bars.ends[end] - bars.starts[end]) // 2)
        elif exit_at_close:
            exit_price, exited_at = float(bars.close[end]), int(bars.ends[end])
        else:
            exit_price, exited_at = float(bars.open[end]), int(bars.starts[end])
        inside = end + 1 if hit is not None or exit_at_close else end
        trade = _trade(bars, item, settings, side, start, end, inside, price, exit_price, units)
        trade.exited_at, trade.reason = exited_at, reason
        trades.append(trade)
        open_pnl[start : max(end, start)] = (
            side * units * (bars.close[start : max(end, start)] - price)
        )
        banked[end] += trade.net
        money += trade.net
        free_from = end + 1 if hit is not None or exit_at_close else end
    days = bars.days[begin:]
    last = np.flatnonzero(np.r_[days[1:] != days[:-1], True]) if len(days) else days
    curve = (settings.capital + np.cumsum(banked) + open_pnl)[begin:]
    return Outcome(trades, days[last], curve[last], curve, settings.capital, too_small)


def _units(settings: TestSettings, item: Instruments, money: float, price: float) -> float:
    if settings.size_by == "lots":
        return settings.size * item.lot
    lots = money * settings.size / 100 / (price * item.lot)
    # A whole number of lots, allowing for the last digit of a float.
    return float(np.floor(lots + 1e-9)) * item.lot if lots > 0 else 0.0


def _closing(bars: Bars, close_at: int) -> tuple[NDArray[np.int64], NDArray[np.bool_]]:
    """For each bar, the bar that ends its day's trading, and whether at its close.

    It is the first bar that opens at the closing time. If the day has none, trades end with
    its last bar.
    """
    days, count = bars.days, len(bars)
    number = np.cumsum(np.r_[False, days[1:] != days[:-1]]) if count else days
    ends = np.flatnonzero(np.r_[days[1:] != days[:-1], True]) if count else days
    last = ends[number]
    late = np.flatnonzero(bars.local % 1440 >= close_at)
    first_late = np.full(len(ends), -1, dtype=np.int64)
    first_late[number[late[::-1]]] = late[::-1]  # the earliest one is written last
    has = first_late[number] >= 0
    return np.where(has, first_late[number], last), ~has


def _first_hit(
    bars: Bars, wishes: Wishes, side: int, start: int, end: int, entry: float
) -> tuple[int, float, str] | None:
    """The first bar in which a stop or target was reached, with its price."""
    levels = wishes.levels
    if not levels or end <= start:
        return None
    inside, before = slice(start, end), slice(start - 1, end - 1)
    against = bars.low[inside] if side > 0 else bars.high[inside]
    towards = bars.high[inside] if side > 0 else bars.low[inside]
    opens = bars.open[inside]
    none = np.full(end - start, np.nan)

    # The stop that is nearest to the price counts.
    tighter: Callable[[Floats, Floats], Floats] = np.fmax if side > 0 else np.fmin
    stop, trail = none, none
    if "stop" in levels:
        stop = levels["stop"][before]
    if "stop_distance" in levels:
        stop = tighter(
            stop, np.full(end - start, entry - side * levels["stop_distance"][start - 1])
        )
    if "trail_distance" in levels:
        # The best price up to the bar before, because the order inside a bar is unknown.
        best = np.r_[entry, towards[:-1]]
        best = np.maximum.accumulate(best) if side > 0 else np.minimum.accumulate(best)
        trail = best - side * levels["trail_distance"][start - 1]
    both = tighter(stop, trail)
    target = none
    if "target" in levels:
        target = levels["target"][before]
    if "target_distance" in levels:
        far = np.full(end - start, entry + side * levels["target_distance"][start - 1])
        target = np.fmin(target, far) if side > 0 else np.fmax(target, far)

    with np.errstate(invalid="ignore"):
        stopped = side * (against - both) <= 0
        reached = side * (towards - target) >= 0
    at = np.flatnonzero(stopped | reached)
    if not len(at):
        return None
    i = int(at[0])
    if stopped[i]:
        level = float(both[i])
        price = min(level, float(opens[i])) if side > 0 else max(level, float(opens[i]))
        is_trail = np.isfinite(trail[i]) and trail[i] == both[i]
        return start + i, price, "trail" if is_trail else "stop"
    level = float(target[i])
    price = max(level, float(opens[i])) if side > 0 else min(level, float(opens[i]))
    return start + i, price, "target"


def _trade(
    bars: Bars,
    item: Instruments,
    settings: TestSettings,
    side: int,
    start: int,
    end: int,
    inside: int,
    entry: float,
    exit_: float,
    units: float,
) -> Trade:
    slip = settings.slippage_pct / 100
    paid, got = entry * (1 + side * slip), exit_ * (1 - side * slip)
    same_day = bars.days[start] == bars.days[end]
    costs = item.day_costs if same_day else item.costs
    fees = costs.of(paid * units, side) + costs.of(got * units, -side)
    gross = side * (exit_ - entry) * units
    slippage = (entry + exit_) * slip * units
    against = bars.low[start:inside] if side > 0 else bars.high[start:inside]
    # The bar of the exit can go further after it, so the worst stops at the exit price.
    lows = side * (against - entry) * units
    if inside == end + 1 and len(lows):
        lows = lows[:-1]
    worst = min(float(lows.min()) if len(lows) else 0.0, gross, 0.0) - fees - slippage
    return Trade(
        side, start, end, int(bars.starts[start]), 0, entry, exit_, units, gross, slippage, fees,
        gross - slippage - fees, worst, "",
    )  # fmt: skip
