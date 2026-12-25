"""Buy an option when open interest shifts to one side and RSI starts moving the same way.

The idea. Take the strikes around the money and subtract the open interest of the calls from
that of the puts. This is the gap.

- The gap grows when puts are written faster than calls, or call writers leave. Writers then
  expect the price to hold or rise, so this speaks for a call.
- The gap shrinks when calls are written faster than puts, or put writers leave. This speaks
  for a put.

A bought option loses to time every minute, so agreeing writers are not enough. The trade waits
until RSI of the underlying has just crossed out of its middle, which says that the price has
started to move, and it is skipped if RSI is already stretched.

What it takes for granted: that a rise in open interest means somebody is selling the option.
Every contract has a buyer too, so this is a habit of the market and not a fact.

This is an experiment. It only reads and calculates, and nothing that places orders uses it.

    uv run python -m trading.oi.pcr_rsi BTC 2026-12-01 2026-12-20
    uv run python -m trading.oi.pcr_rsi BTC 2026-12-01 2026-12-20 --stop 0.3 --rsi-start 60
"""

import argparse
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields, replace
from datetime import date, time
from typing import Literal

import httpx
import numpy as np

from trading.backtest.definition import Underlying
from trading.backtest.history import DayPrices, each_day, interest_symbol
from trading.backtest.sources import DeltaSource
from trading.backtest.terms import delta_option_charges, india_option_charges, lot_size
from trading.core.db import get_engine
from trading.indicators.core import rsi
from trading.instruments.models import Market
from trading.oi import flow as flows
from trading.oi.book import _reached
from trading.oi.flow import STEP, Floats, Flow
from trading.simulator.tape import Recordings

type Direction = Literal["up", "down"]
type Fee = Callable[[str, float, float], float]  # side, premium and spot, for one unit

_DELTA_RATE, _DELTA_CAP = 0.0001, 0.035  # used only if the contract does not state its own


@dataclass(frozen=True, slots=True)
class Rule:
    lookback: int = 15  # minutes over which the change is measured
    strikes: int = 5  # on each side of the money
    min_push: float = 0.02  # change of the gap, as a share of all open interest looked at
    rsi_length: int = 14  # rows of 3 minutes
    rsi_start: float = 55.0  # a call needs RSI to cross above this, a put below 100 minus this
    rsi_stretched: float = 75.0  # and not beyond this, or 100 minus this
    fresh: int = 5  # rows within which RSI must have crossed
    start: int = 10 * 60  # minutes since midnight in India
    until: int = 14 * 60
    exit_at: int = 15 * 60 + 15
    stop: float = 0.25  # share of the premium
    target: float = 0.60
    slippage: float = 0.01  # share of the premium, on each order


_HELP = {
    "lookback": "minutes over which the change is measured (15)",
    "strikes": "strikes on each side of the money (5)",
    "min_push": "change of puts minus calls that counts, as a share of open interest (0.02)",
    "rsi_length": "rows of 3 minutes in RSI (14)",
    "rsi_start": "a call needs RSI above this, a put below 100 minus this (55)",
    "rsi_stretched": "no call above this, no put below 100 minus this (75)",
    "fresh": "rows of 3 minutes within which RSI must have crossed (5)",
    "start": "first entry (10:00, crypto 09:30)",
    "until": "last entry (14:00, crypto 15:00)",
    "exit_at": "close at the latest (15:15, crypto 17:00)",
    "stop": "loss at which to leave, as a share of the premium (0.25)",
    "target": "gain at which to leave, as a share of the premium (0.6)",
    "slippage": "cost of each order, as a share of the premium (0.01)",
}

CRYPTO = Rule(start=9 * 60 + 30, until=15 * 60, exit_at=17 * 60)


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
    direction: Direction | None  # None: no trade


@dataclass(frozen=True, slots=True)
class Trade:
    day: date
    direction: Direction
    strike: float
    entered: int  # minutes since midnight
    exited: int
    paid: float  # premium, after slippage
    got: float
    fees: float  # for one unit, both orders
    reason: str

    @property
    def result(self) -> float:
        """Profit or loss after costs, as a share of the premium paid."""
        return (self.got - self.paid - self.fees) / self.paid


def strength(flow: Flow, rule: Rule) -> Floats:
    """RSI of the underlying. It starts new each day, so the first rows have none."""
    return rsi(flow.spot, rule.rsi_length)


def read(flow: Flow, row: int, rule: Rule, power: Floats) -> Reading | None:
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
    direction: Direction | None = None
    if (
        push >= rule.min_push
        and today > 0
        and recent.min() <= rule.rsi_start < now < rule.rsi_stretched
    ):
        direction = "up"
    elif (
        push <= -rule.min_push
        and today < 0
        and recent.max() >= 100 - rule.rsi_start > now > 100 - rule.rsi_stretched
    ):
        direction = "down"
    return Reading(
        minute=minute,
        spot=float(flow.spot[row]),
        put_change=put_change,
        call_change=call_change,
        gap=(puts - calls) / (puts + calls),
        gap_today=today / (puts + calls),
        push=push,
        rsi=now,
        direction=direction,
    )


def trade(flow: Flow, rule: Rule, fee: Fee) -> Trade | None:
    """The one trade of a day: the first signal, in the option at the money.

    Prices are looked at every 3 minutes, so a stop fills at the price seen then, which can be
    worse than the stop itself.
    """
    power = strength(flow, rule)
    for row in np.flatnonzero((flow.minutes >= rule.start) & (flow.minutes <= rule.until)):
        found = read(flow, int(row), rule, power)
        if found is None or found.direction is None:
            continue
        column = flow.at_the_money(int(row))
        prices = flow.call_prices if found.direction == "up" else flow.put_prices
        price = float(prices[row, column])
        if np.isfinite(price) and price > 0:
            return _follow(flow, rule, fee, int(row), column, prices[:, column], found.direction)
    return None


def _follow(
    flow: Flow,
    rule: Rule,
    fee: Fee,
    entry: int,
    column: int,
    prices: Floats,
    direction: Direction,
) -> Trade:
    power, sign = strength(flow, rule), 1 if direction == "up" else -1
    paid = float(prices[entry]) * (1 + rule.slippage)
    last, row, reason = float(prices[entry]), entry, "end of data"
    for row in range(entry + 1, len(flow)):
        price = float(prices[row])
        if np.isfinite(price):
            last = price
        now = read(flow, row, rule, power)
        if last <= paid * (1 - rule.stop):
            reason = "stop"
        elif last >= paid * (1 + rule.target):
            reason = "target"
        elif (float(power[row]) - 50) * sign < 0:
            reason = "RSI turned"
        elif now is not None and now.push * sign <= -rule.min_push:
            reason = "writers turned"
        elif int(flow.minutes[row]) >= rule.exit_at:
            reason = "time"
        else:
            continue
        break
    got = last * (1 - rule.slippage)
    return Trade(
        day=flow.day,
        direction=direction,
        strike=float(flow.strikes[column]),
        entered=int(flow.minutes[entry]),
        exited=int(flow.minutes[row]),
        paid=paid,
        got=got,
        fees=fee("buy", paid, float(flow.spot[entry])) + fee("sell", got, float(flow.spot[row])),
        reason=reason,
    )


# Past days


def crypto_days(
    underlying: Underlying, first: date, last: date, rule: Rule
) -> Iterator[tuple[Flow, Fee]]:
    """From Delta, which needs no login. Always the options that expire on the day itself."""
    with httpx.Client() as client, ThreadPoolExecutor(12) as pool:
        source = DeltaSource(client, burst=20)
        for day in each_day(first, last):

            def fetch(symbol: str, day: date = day) -> DayPrices:
                return source.fetch(symbol, day, day, day)[day]

            spot = fetch(source.underlying_symbol(underlying))
            chosen = _reached(
                source.contracts(underlying, day, monthly=False), spot, rule.strikes + 1, 24 * 60
            )
            if not chosen:
                continue
            options = chosen.values()
            prices = pool.map(fetch, [option.symbol for option in options])
            interest = pool.map(fetch, [interest_symbol(option) for option in options])
            found = flows.build(
                underlying,
                day,
                day,
                spot,
                chosen,
                dict(zip(chosen, prices, strict=True)),
                dict(zip(chosen, interest, strict=True)),
            )
            some = next(iter(chosen.values()))
            rate, cap = some.fee_rate or _DELTA_RATE, some.fee_cap or _DELTA_CAP

            def fee(side: str, price: float, spot: float, r: float = rate, c: float = cap) -> float:
                return delta_option_charges(1, price, spot, r, c)

            if found is not None:
                yield found, fee


def india_days(
    underlying: Underlying, first: date, last: date, rule: Rule
) -> Iterator[tuple[Flow, Fee]]:
    """From the chains that `collector` recorded, in their nearest expiry."""
    recordings = Recordings(get_engine())
    for day in each_day(first, last):
        listed = recordings.expiries(underlying, day)
        if not listed:
            continue
        expiry = min(listed)
        seen = recordings.load(underlying, day, expiry)
        found = flows.build(
            underlying, day, expiry, seen.spot, seen.options, seen.prices, seen.interest
        )
        size = lot_size(underlying, expiry, monthly=False)

        # A part of the charges is a fixed amount for an order, so they are those of one lot.
        def fee(side: str, price: float, spot: float, day: date = day, size: int = size) -> float:
            return india_option_charges(underlying, side, price * size, day) / size

        if found is not None:
            yield found, fee


def summary(trades: list[Trade], days: int) -> str:
    if not trades:
        return f"{days} days, no trade"
    results = np.array([item.result for item in trades])
    won, lost = results[results > 0].sum(), -results[results <= 0].sum()
    error = results.std(ddof=1) / np.sqrt(len(results)) if len(results) > 1 else float("nan")
    return (
        f"{days} days, {len(trades)} trades, {np.mean(results > 0):.0%} won, "
        f"average {results.mean():+.1%} of the premium (± {error:.1%}), "
        f"profit factor {won / lost if lost else float('inf'):.2f}"
    )


def _moment(text: str) -> int:
    """A time such as 10:30, in minutes since midnight."""
    at = time.fromisoformat(text)
    return at.hour * 60 + at.minute


def changed(rule: Rule, given: dict[str, float | None]) -> Rule:
    """The rule with the values that were given. Raises ValueError if they make no sense."""
    rule = replace(rule, **{name: value for name, value in given.items() if value is not None})  # type: ignore[arg-type]
    checks = {
        "lookback has to be 3 to 120 minutes": 3 <= rule.lookback <= 120,
        "strikes has to be 1 to 15": 1 <= rule.strikes <= 15,
        "min-push has to be above 0": rule.min_push > 0,
        "rsi-length has to be 2 to 50": 2 <= rule.rsi_length <= 50,
        "rsi-start has to be 50 or more, and below rsi-stretched, which is at most 100": (
            50 <= rule.rsi_start < rule.rsi_stretched <= 100
        ),
        "fresh has to be 1 to 40": 1 <= rule.fresh <= 40,
        "start, until and exit-at have to follow each other": (
            rule.start <= rule.until < rule.exit_at
        ),
        "stop has to be between 0 and 1": 0 < rule.stop < 1,
        "target has to be above 0": rule.target > 0,
        "slippage has to be 0 or more, and below 1": 0 <= rule.slippage < 1,
    }
    for problem, fine in checks.items():
        if not fine:
            raise ValueError(problem)
    return rule


def main() -> None:
    parser = argparse.ArgumentParser(description="Test puts minus calls with RSI on past days")
    parser.add_argument("underlying", type=Underlying, choices=list(Underlying))
    parser.add_argument("first", type=date.fromisoformat)
    parser.add_argument("last", type=date.fromisoformat)
    for item in fields(Rule):
        is_time = item.name in ("start", "until", "exit_at")
        parser.add_argument(
            f"--{item.name.replace('_', '-')}",
            type=_moment if is_time else type(item.default),
            metavar="HH:MM" if is_time else "N",
            help=_HELP[item.name],
        )
    asked = parser.parse_args()
    crypto = asked.underlying.market == Market.CRYPTO
    rule, source = (CRYPTO, crypto_days) if crypto else (Rule(), india_days)
    try:
        rule = changed(rule, {item.name: getattr(asked, item.name) for item in fields(Rule)})
    except ValueError as exc:
        parser.error(str(exc))
    trades, days = list[Trade](), 0
    for flow, fee in source(asked.underlying, asked.first, asked.last, rule):
        days += 1
        found = trade(flow, rule, fee)
        if found is None:
            continue
        trades.append(found)
        print(
            f"{found.day}  {'CE' if found.direction == 'up' else 'PE'} {found.strike:>8,.0f}"
            f"  {found.entered // 60:02}:{found.entered % 60:02}"
            f" to {found.exited // 60:02}:{found.exited % 60:02}"
            f"  {found.paid:>9,.2f} to {found.got:>9,.2f}  {found.result:+7.1%}  {found.reason}"
        )
    print(summary(trades, days))


if __name__ == "__main__":
    main()
