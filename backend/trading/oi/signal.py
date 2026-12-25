"""When open interest says that an option is worth buying.

One function decides, for a backtest, a strategy on paper or with real money, an alert and the
Open interest page alike. So what was tested is what trades.

The idea. Most open interest near the money belongs to those who sold the options, and it is
largest where they expect the price to stop. When the price goes through such a strike all the
same, they lose more with every point and have to buy back, which pushes it further. That is
the moment in which a bought option can gain more than time takes from it.

What the idea takes for granted: that a rise in open interest means somebody is selling the
option. Every rise has a buyer too, so this is a habit of the market and not a fact. For that
reason nothing counts unless the price itself agrees.

The "rsi" setup is another idea with conditions of its own, which are in `trading/oi/gap.py`.
"""

from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

from trading.backtest.definition import OiRsi, OiSignal
from trading.oi import gap
from trading.oi.flow import STEP, Flow, heaviest

type Direction = Literal["up", "down"]

GAP, GAP_TODAY, RSI = 40, 20, 40  # points of the "rsi" setup. A trade has 80 or more.
FLOW, TODAY, WALL, PRICE = 35, 20, 20, 25  # points, 100 together
_BUSY_NOW, _BUSY_TODAY = 0.02, 0.10  # changes this large, as a share of all, count in full
_CROSSED_ONLY = 8  # points for a wall that broke while its writers stayed
_BEFORE = 120  # minutes whose range the price has to leave
_CALM = 0.001  # a price this far from its average of the day counts in full
_MOST_DECAY = 0.04  # of the straddle within the lookback
_ROOM = 0.3  # of the move to expect in the rest of the day
_STRADDLE = 0.8  # a straddle costs about this much of one standard deviation


@dataclass(frozen=True, slots=True)
class Part:
    """One reason. Points above zero speak for a rising price."""

    key: str
    name: str
    points: float
    most: int
    text: str


@dataclass(frozen=True, slots=True)
class Gate:
    """A condition without which there is no trade, whatever the score."""

    key: str
    name: str
    ok: bool
    text: str


@dataclass(frozen=True, slots=True)
class Reading:
    row: int
    minute: int
    spot: float
    score: int  # -100 to 100
    direction: Direction | None
    fires: bool
    parts: tuple[Part, ...]
    gates: tuple[Gate, ...]
    at_the_money: float
    call_wall: float | None
    put_wall: float | None
    next_wall: float | None  # in the direction of the signal
    straddle: float | None
    move: float | None  # one standard deviation until the end of the day


def read(flow: Flow, row: int, rule: OiSignal) -> Reading | None:
    """What one moment says, or None if too little was known."""
    if rule.rsi is not None:
        return _with_rsi(flow, row, rule, rule.rsi)
    minute = int(flow.minutes[row])
    then = flow.row_at(minute - rule.lookback)
    if then is None or minute - int(flow.minutes[then]) > rule.lookback + 2 * STEP:
        return None
    spot, middle = float(flow.spot[row]), flow.at_the_money(row)
    # The range is chosen by the price now, and compared with the same strikes then.
    window = np.arange(max(middle - rule.strikes, 0), middle + rule.strikes + 1)
    window = window[window < len(flow.strikes)]
    known = np.isfinite(flow.calls[row] + flow.puts[row] + flow.calls[then] + flow.puts[then])
    window = window[known[window]]
    if len(window) < rule.strikes:
        return None
    before = float((flow.calls[then, window] + flow.puts[then, window]).sum())
    if before <= 0:
        return None

    def agreed(since: int, busy: float) -> tuple[float, float, float]:
        """How far calls and puts moved apart, from -1 to 1, and the change of each."""
        calls = float(np.nansum(flow.calls[row, window] - flow.calls[since, window]))
        puts = float(np.nansum(flow.puts[row, window] - flow.puts[since, window]))
        size = abs(calls) + abs(puts)
        if not size:
            return 0.0, 0.0, 0.0
        return (puts - calls) / size * min(1.0, size / before / busy), calls, puts

    now, calls_now, puts_now = agreed(then, _BUSY_NOW)
    today, calls_today, puts_today = agreed(0, _BUSY_TODAY)
    parts = [
        Part("flow", f"Last {rule.lookback} minutes", FLOW * now, FLOW, _told(calls_now, puts_now)),
        Part("today", "Since the open", TODAY * today, TODAY, _told(calls_today, puts_today)),
    ]

    call_wall = heaviest(flow.strikes, flow.calls[then], window)
    put_wall = heaviest(flow.strikes, flow.puts[then], window)
    broken = _broken_wall(flow, row, then, call_wall, put_wall)
    parts.append(broken)

    past = flow.spot[max(0, row - _BEFORE // STEP) : then + 1]
    high, low, usual = float(past.max()), float(past.min()), float(flow.spot[: row + 1].mean())
    place = (2 * (spot - low) / (high - low) - 1) if high > low else 0.0
    left_range = 15.0 if spot > high else -15.0 if spot < low else 7 * place
    leaning = 10 * float(np.clip((spot / usual - 1) / _CALM, -1, 1))
    where = "above" if spot > high else "below" if spot < low else "inside"
    beside = "above" if spot > usual else "below"
    parts.append(
        Part(
            "price",
            "The price itself",
            left_range + leaning,
            PRICE,
            f"{where.capitalize()} its range before, {low:,.0f} to {high:,.0f},"
            f" and {beside} the average of the day",
        )
    )

    score = round(sum(part.points for part in parts))
    direction: Direction | None = "up" if score > 0 else "down" if score < 0 else None
    sign = -1 if score < 0 else 1
    straddle = _straddle(flow, row, middle)
    earlier = _straddle(flow, then, middle)
    left_today, left = flow.left(row)
    move = straddle / _STRADDLE * float(np.sqrt(left_today / left)) if straddle else None
    beyond = window[(flow.strikes[window] - spot) * sign > 0]
    side = flow.calls if sign > 0 else flow.puts
    following = heaviest(flow.strikes, side[row], beyond)
    gates = [
        Gate(
            "score",
            f"Score of {rule.min_score} or more",
            abs(score) >= rule.min_score,
            f"It is {abs(score)}",
        ),
        Gate(
            "writers",
            "Option writers agree",
            parts[0].points * sign > 0,
            "Puts are written faster than calls"
            if now > 0
            else "Calls are written faster"
            if now < 0
            else "Nothing changed",
        ),
        Gate("price", "The price agrees", parts[3].points * sign > 0, parts[3].text),
        _premium_holds(straddle, earlier),
        _has_room(flow, spot, following, move),
    ]
    if rule.setup == "wall":
        gates.append(
            Gate("wall", "A wall has just broken", broken.points * sign >= WALL, broken.text)
        )
    return Reading(
        row=row,
        minute=minute,
        spot=spot,
        score=max(-100, min(100, score)),
        direction=direction,
        fires=direction is not None and all(gate.ok for gate in gates),
        parts=tuple(parts),
        gates=tuple(gates),
        at_the_money=float(flow.strikes[middle]),
        call_wall=_strike(flow, call_wall),
        put_wall=_strike(flow, put_wall),
        next_wall=_strike(flow, following),
        straddle=straddle,
        move=move,
    )


def _with_rsi(flow: Flow, row: int, rule: OiSignal, asked: OiRsi) -> Reading | None:
    values = gap.Values(
        lookback=rule.lookback,
        strikes=rule.strikes,
        min_push=asked.min_push_pct / 100,
        rsi_length=asked.length,
        rsi_start=asked.start,
        rsi_stretched=asked.stretched,
        fresh=asked.fresh // STEP,
    )
    found = gap.read(flow, row, values, gap.strength(flow, values))
    if found is None:
        return None

    def share(value: float) -> float:
        return float(np.clip(value, -1, 1))

    parts = (
        Part(
            "gap",
            f"Puts minus calls, last {rule.lookback} minutes",
            GAP * share(found.push / values.min_push),
            GAP,
            _told(found.call_change, found.put_change),
        ),
        Part(
            "gap_today",
            "Puts minus calls since the open",
            GAP_TODAY * share(found.gap_today / values.min_push),
            GAP_TODAY,
            f"Changed by {found.gap_today:+.1%} of the open interest near the money",
        ),
        Part(
            "rsi",
            "RSI",
            RSI * share((found.rsi - 50) / (values.rsi_start - 50)),
            RSI,
            f"It is {found.rsi:.0f}",
        ),
    )
    score = round(sum(part.points for part in parts))
    sign = -1 if score < 0 else 1
    met = found.up if sign > 0 else found.down
    level, limit = (50 + sign * (value - 50) for value in (values.rsi_start, values.rsi_stretched))
    beyond, side = ("above", "Puts") if sign > 0 else ("below", "Calls")
    gates = (
        Gate(
            "score",
            f"Score of {rule.min_score} or more",
            abs(score) >= rule.min_score,
            f"It is {abs(score)}",
        ),
        Gate(
            "gap",
            f"{side} gain by {asked.min_push_pct:g}% or more",
            met.pushed,
            f"Puts minus calls changed by {found.push:+.1%} in {rule.lookback} minutes",
        ),
        Gate("gap_today", "The day agrees", met.day_agrees, parts[1].text),
        Gate(
            "rsi",
            f"RSI has just gone {beyond} {level:g}",
            met.crossed,
            f"It is {found.rsi:.0f}, and has to have crossed within {asked.fresh} minutes",
        ),
        Gate("stretched", f"RSI is not {beyond} {limit:g}", met.not_stretched, parts[2].text),
    )
    # The walls and the usual move are shown with it, and decide nothing here.
    middle = flow.at_the_money(row)
    window = np.arange(max(middle - rule.strikes, 0), middle + rule.strikes + 1)
    window = window[window < len(flow.strikes)]
    ahead = window[(flow.strikes[window] - found.spot) * sign > 0]
    straddle, (left_today, left) = _straddle(flow, row, middle), flow.left(row)
    direction: Direction | None = "up" if score > 0 else "down" if score < 0 else None
    return Reading(
        row=row,
        minute=found.minute,
        spot=found.spot,
        score=score,
        direction=direction,
        fires=direction is not None and all(gate.ok for gate in gates),
        parts=parts,
        gates=gates,
        at_the_money=float(flow.strikes[middle]),
        call_wall=_strike(flow, heaviest(flow.strikes, flow.calls[row], window)),
        put_wall=_strike(flow, heaviest(flow.strikes, flow.puts[row], window)),
        next_wall=_strike(
            flow, heaviest(flow.strikes, (flow.calls if sign > 0 else flow.puts)[row], ahead)
        ),
        straddle=straddle,
        move=straddle / _STRADDLE * float(np.sqrt(left_today / left)) if straddle else None,
    )


def first_signal(flow: Flow, rule: OiSignal, start: int, until: int) -> Reading | None:
    """The first moment from `start` to `until`, in minutes since midnight, that is a trade."""
    for row in np.flatnonzero((flow.minutes >= start) & (flow.minutes <= until)):
        found = read(flow, int(row), rule)
        if found is not None and found.fires:
            return found
    return None


def as_json(reading: Reading) -> dict[str, Any]:
    """To keep with a trade or an alert, so that it can be explained later."""
    return {
        "minute": reading.minute,
        "spot": reading.spot,
        "score": reading.score,
        "direction": reading.direction,
        "parts": [
            {"name": part.name, "points": part.points, "text": part.text} for part in reading.parts
        ],
    }


def in_words(reading: Reading) -> str:
    """Why, in one line for each reason that agrees."""
    sign = 1 if reading.score > 0 else -1
    agree = [part for part in reading.parts if part.points * sign > 0]
    return "\n".join(f"{part.name}: {part.text}" for part in agree)


def _broken_wall(
    flow: Flow, row: int, then: int, call_wall: int | None, put_wall: int | None
) -> Part:
    """Did the price go through the heaviest strike since then, and are its writers leaving?"""
    spot, path = flow.spot[row], flow.spot[then:row]
    for wall, side, sign, name in (
        (call_wall, flow.calls, 1, "call"),
        (put_wall, flow.puts, -1, "put"),
    ):
        if wall is None:
            continue
        level = flow.strikes[wall]
        crossed = path.min() < level <= spot if sign > 0 else path.max() > level >= spot
        if not crossed:
            continue
        leaving = side[row, wall] < side[then, wall]
        text = f"Through the {name} wall at {level:,.0f}, " + (
            "and its writers are leaving" if leaving else "but its writers stay"
        )
        points = sign * (WALL if leaving else _CROSSED_ONLY)
        return Part("wall", "The wall", points, WALL, text)
    if call_wall is not None and spot >= flow.strikes[call_wall]:
        text = f"Already above the call wall at {flow.strikes[call_wall]:,.0f}"
    elif put_wall is not None and spot <= flow.strikes[put_wall]:
        text = f"Already below the put wall at {flow.strikes[put_wall]:,.0f}"
    else:
        ends = [f"{flow.strikes[item]:,.0f}" for item in (put_wall, call_wall) if item is not None]
        text = f"Between the walls, {' and '.join(ends)}"
    return Part("wall", "The wall", 0, WALL, text)


def _premium_holds(straddle: float | None, earlier: float | None) -> Gate:
    name = "The premium holds"
    if not straddle or not earlier:
        return Gate("premium", name, False, "No price at the money")
    change = straddle / earlier - 1
    return Gate(
        "premium",
        name,
        change >= -_MOST_DECAY,
        f"Call and put at the money together: {change:+.1%}",
    )


def _has_room(flow: Flow, spot: float, following: int | None, move: float | None) -> Gate:
    name = "Room to move"
    if move is None:
        return Gate("room", name, False, "No price at the money")
    if following is None:
        return Gate("room", name, True, "No wall ahead")
    away = abs(float(flow.strikes[following]) - spot)
    return Gate(
        "room",
        name,
        away >= _ROOM * move,
        f"Next wall {flow.strikes[following]:,.0f} is {away:,.0f} away."
        f" The usual move until the close is {move:,.0f}",
    )


def _straddle(flow: Flow, row: int, column: int) -> float | None:
    price = float(flow.call_prices[row, column] + flow.put_prices[row, column])
    return price if np.isfinite(price) and price > 0 else None


def _strike(flow: Flow, column: int | None) -> float | None:
    return None if column is None else float(flow.strikes[column])


def _told(calls: float, puts: float) -> str:
    return f"Calls {_short(calls)}, puts {_short(puts)}"


def _short(value: float) -> str:
    size = abs(value)
    for unit, name in ((1e7, " crore"), (1e5, " lakh")):
        if size >= unit:
            return f"{value / unit:+,.2f}{name}"
    return f"{value:+,.0f}" if size >= 100 else f"{value:+,.1f}"
