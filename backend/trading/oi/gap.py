"""Puts minus calls: when open interest shifts to one side and RSI starts moving the same way.

Take the strikes around the money and subtract the open interest of the calls from that of the
puts. This is the gap.

- The gap grows when puts are written faster than calls, or call writers leave. Writers then
  expect the price to hold or rise, so this speaks for a call.
- The gap shrinks when calls are written faster than puts, or put writers leave. This speaks
  for a put.

A bought option loses to time every minute, so agreeing writers are not enough. The trade waits
until RSI of the underlying has just crossed out of its middle, which says that the price has
started to move, and it is skipped if RSI is already stretched.

What it takes for granted: that a rise in open interest means somebody is selling the option.
Every contract has a buyer too, so this is a habit of the market and not a fact.
"""

from dataclasses import dataclass
from typing import Literal

import numpy as np

from trading.indicators.core import rsi
from trading.oi.flow import STEP, Floats, Flow

type Direction = Literal["up", "down"]


@dataclass(frozen=True, slots=True)
class Values:
    lookback: int = 15  # minutes over which the change is measured
    strikes: int = 5  # on each side of the money
    min_push: float = 0.02  # change of the gap, as a share of all open interest looked at
    rsi_length: int = 14  # rows of 3 minutes
    rsi_start: float = 55.0  # a call needs RSI to cross above this, a put below 100 minus this
    rsi_stretched: float = 75.0  # and not beyond this, or 100 minus this
    fresh: int = 5  # rows within which RSI must have crossed


@dataclass(frozen=True, slots=True)
class Conditions:
    """What a trade in one direction needs. All of them have to hold."""

    pushed: bool  # the gap changed enough
    day_agrees: bool  # and is on the same side since the open
    crossed: bool  # RSI has just left its middle
    not_stretched: bool

    @property
    def hold(self) -> bool:
        return self.pushed and self.day_agrees and self.crossed and self.not_stretched


@dataclass(frozen=True, slots=True)
class Reading:
    minute: int
    spot: float
    put_change: float
    call_change: float
    gap: float  # puts minus calls, as a share of both. Above zero means more puts.
    gap_today: float  # its change since the first row of the day, in the same strikes
    push: float  # its change within the lookback
    rsi: float
    up: Conditions
    down: Conditions

    @property
    def direction(self) -> Direction | None:
        """None: no trade. Both at once cannot be, as the gap moves only one way."""
        return "up" if self.up.hold else "down" if self.down.hold else None


def strength(flow: Flow, rule: Values) -> Floats:
    """RSI of the underlying. It starts new each day, so the first rows have none."""
    return rsi(flow.spot, rule.rsi_length)


def read(flow: Flow, row: int, rule: Values, power: Floats) -> Reading | None:
    """What one moment says, or None if too little was known. `power` is from `strength`."""
    minute = int(flow.minutes[row])
    then = flow.row_at(minute - rule.lookback)
    if then is None or minute - int(flow.minutes[then]) > rule.lookback + 2 * STEP:
        return None
    if row < rule.fresh or not np.isfinite(power[row - rule.fresh]):
        return None
    # The strikes are chosen by the price now, and the same ones are compared with earlier.
    # Otherwise a moving price alone would look like a change in open interest.
    middle = flow.at_the_money(row)
    window = np.arange(max(middle - rule.strikes, 0), middle + rule.strikes + 1)
    window = window[window < len(flow.strikes)]
    window = window[
        np.isfinite(
            flow.calls[row, window]
            + flow.puts[row, window]
            + flow.calls[then, window]
            + flow.puts[then, window]
        )
    ]
    before = float((flow.calls[then, window] + flow.puts[then, window]).sum())
    calls, puts = float(flow.calls[row, window].sum()), float(flow.puts[row, window].sum())
    if len(window) < rule.strikes or before <= 0 or calls + puts <= 0:
        return None
    call_change = calls - float(flow.calls[then, window].sum())
    put_change = puts - float(flow.puts[then, window].sum())
    push = (put_change - call_change) / before
    today = float(
        np.nansum(
            (flow.puts[row, window] - flow.puts[0, window])
            - (flow.calls[row, window] - flow.calls[0, window])
        )
    )

    now, recent = float(power[row]), power[row - rule.fresh : row]

    def conditions(sign: int) -> Conditions:
        # For a put everything is mirrored, and RSI around 50.
        ahead, before_it = 50 + sign * (now - 50), 50 + sign * (recent - 50)
        return Conditions(
            pushed=push * sign >= rule.min_push,
            day_agrees=today * sign > 0,
            crossed=bool(before_it.min() <= rule.rsi_start < ahead),
            not_stretched=ahead < rule.rsi_stretched,
        )

    return Reading(
        minute=minute,
        spot=float(flow.spot[row]),
        put_change=put_change,
        call_change=call_change,
        gap=(puts - calls) / (puts + calls),
        gap_today=today / (puts + calls),
        push=push,
        rsi=now,
        up=conditions(1),
        down=conditions(-1),
    )
