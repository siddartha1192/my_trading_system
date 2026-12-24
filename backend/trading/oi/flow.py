"""Open interest of one expiry through one day, and what is usually read from it.

A row counts only what was known when its minute began, so nothing here can see ahead.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

import numpy as np
from numpy.typing import NDArray

from trading.backtest import rules
from trading.backtest.definition import INDIA_CLOSES, INDIA_OPENS, Underlying
from trading.backtest.history import DayPrices, Option, midnight
from trading.instruments.models import Market
from trading.simulator import maths

type Floats = NDArray[np.float64]
type Ints = NDArray[np.int64]
type Key = tuple[float, str]  # strike, and CE or PE

STEP = 3  # minutes between rows. NSE itself publishes open interest about as often.
_INDIA_FIRST = 9 * 60 + 19  # the first chain is recorded at 09:18, and known a minute later
_SPOT_AGE, _PRICE_AGE = 10, 30  # minutes after which a price no longer counts
_ANY_AGE = 24 * 60  # open interest stays as it is until somebody trades
INDIA_DAY = 375  # minutes of trading


@dataclass(frozen=True, slots=True)
class Flow:
    """Rows are moments and columns are strikes. NaN means that nothing is known."""

    underlying: Underlying
    day: date
    expiry: date
    minutes: Ints  # since midnight in India
    strikes: Floats
    spot: Floats
    calls: Floats  # open interest, in units of the underlying
    puts: Floats
    call_prices: Floats
    put_prices: Floats
    closes: int  # when this expiry stops trading today, in minutes since midnight
    expires: int  # when it expires, in minutes since midnight today
    days_after: int  # trading days left after this one

    def __len__(self) -> int:
        return len(self.minutes)

    def left(self, row: int) -> tuple[int, int]:
        """Minutes of trading left today, and until expiry."""
        today = max(self.closes - int(self.minutes[row]), 1)
        if self.underlying.market == Market.CRYPTO:
            return today, max(self.expires - int(self.minutes[row]), 1)
        return today, today + INDIA_DAY * self.days_after

    def at_the_money(self, row: int) -> int:
        """The nearest strike among those that were listed by then."""
        away = np.abs(self.strikes - self.spot[row])
        listed = np.isfinite(self.calls[row] + self.puts[row])
        return int(np.where(listed, away, np.inf).argmin() if listed.any() else away.argmin())

    def row_at(self, minute: int) -> int | None:
        """The latest row that was known at this minute."""
        row = int(np.searchsorted(self.minutes, minute, side="right")) - 1
        return row if row >= 0 else None


def grid(underlying: Underlying, last: int) -> Ints:
    if underlying.market == Market.CRYPTO:
        return np.arange(STEP, last + 1, STEP, dtype=np.int64)
    return np.arange(_INDIA_FIRST, last + 1, STEP, dtype=np.int64)


def build(
    underlying: Underlying,
    day: date,
    expiry: date,
    spot: DayPrices,
    options: Mapping[Key, Option],
    prices: Mapping[Key, DayPrices],
    interest: Mapping[Key, DayPrices],
    *,
    until: int = 24 * 60,
) -> Flow | None:
    """`until` is the present, in minutes since midnight. None if there is nothing yet."""
    if not options:
        return None
    crypto = underlying.market == Market.CRYPTO
    expires = next(iter(options.values())).expires_at - midnight(day)
    closes = min(expires, 24 * 60 if crypto else INDIA_CLOSES.hour * 60 + INDIA_CLOSES.minute)
    minutes = grid(underlying, min(until, closes))
    level = _sample(spot, minutes, _SPOT_AGE)
    minutes, level = minutes[known := np.isfinite(level)], level[known]
    if not len(minutes):
        return None
    strikes = sorted({strike for strike, _ in options})

    def table(source: Mapping[Key, DayPrices], kind: str, age: int) -> Floats:
        columns = [
            _sample(source[strike, kind], minutes, age)
            if (strike, kind) in source
            else np.full(len(minutes), np.nan)
            for strike in strikes
        ]
        return np.stack(columns, axis=1)

    return Flow(
        underlying=underlying,
        day=day,
        expiry=expiry,
        minutes=minutes,
        strikes=np.asarray(strikes, dtype=np.float64),
        spot=level,
        calls=table(interest, "CE", _ANY_AGE),
        puts=table(interest, "PE", _ANY_AGE),
        call_prices=table(prices, "CE", _PRICE_AGE),
        put_prices=table(prices, "PE", _PRICE_AGE),
        closes=closes,
        expires=expires,
        days_after=0 if crypto else rules.trading_days_until(day, expiry),
    )


def _sample(prices: DayPrices, minutes: Ints, age: int) -> Floats:
    """The last value of the minutes that were over when each of these began."""
    if not len(prices):
        return np.full(len(minutes), np.nan)
    index = np.searchsorted(prices.minutes, minutes - 1, side="right") - 1
    found = prices.close[np.maximum(index, 0)]
    fresh = (index >= 0) & (minutes - 1 - prices.minutes[np.maximum(index, 0)] <= age)
    sampled: Floats = np.where(fresh, found, np.nan)
    return sampled


# What is usually read from it


def put_call_ratio(flow: Flow) -> Floats:
    calls, puts = np.nansum(flow.calls, axis=1), np.nansum(flow.puts, axis=1)
    ratio: Floats = np.divide(puts, calls, out=np.full(len(flow), np.nan), where=calls > 0)
    return ratio


def max_pain(flow: Flow) -> Floats:
    """The strike at which all options together would pay the least."""
    away = flow.strikes[:, None] - flow.strikes[None, :]  # where it ends, and each strike
    paid = np.nan_to_num(flow.calls) @ np.maximum(away, 0).T
    paid = paid + np.nan_to_num(flow.puts) @ np.maximum(-away, 0).T
    pain: Floats = flow.strikes[paid.argmin(axis=1)].astype(np.float64)
    pain[np.nansum(flow.calls, axis=1) + np.nansum(flow.puts, axis=1) <= 0] = np.nan
    return pain


@dataclass(frozen=True, slots=True)
class Gammas:
    """What dealers would have to buy or sell to stay hedged when the price moves 1%.

    It takes for granted that they hold the calls and have sold the puts. Nobody outside
    the exchange knows whether that is so, which is why the signal does not use it.
    """

    volatility: Floats  # by strike, from the option that is out of the money
    by_strike: Floats  # money for a move of 1%: calls count up and puts down
    total: float


def gammas(flow: Flow, row: int) -> Gammas:
    spot, strikes = float(flow.spot[row]), flow.strikes
    calls, puts = flow.call_prices[row], flow.put_prices[row]
    pairs = np.isfinite(calls) & np.isfinite(puts)
    ahead = maths.forward(
        spot, strikes[pairs].tolist(), calls[pairs].tolist(), puts[pairs].tolist()
    )
    years = max(flow.expires - int(flow.minutes[row]), 1) / maths.YEAR
    is_call = np.where(strikes >= ahead, 1.0, -1.0)
    price = np.where(strikes >= ahead, calls, puts)
    vol = maths.volatility(np.nan_to_num(price), ahead, strikes, years, is_call)
    vol = np.where(np.isfinite(price), vol, np.nan)
    gamma = maths.greeks(np.full_like(strikes, ahead), strikes, years, vol, is_call)[1]
    held = np.nan_to_num(flow.calls[row]) - np.nan_to_num(flow.puts[row])
    by_strike = np.nan_to_num(gamma) * held * spot * spot / 100
    return Gammas(vol, by_strike, float(by_strike.sum()))


def heaviest(strikes: Floats, interest: Floats, chosen: Sequence[int] | Ints) -> int | None:
    """The column with the most open interest among some."""
    if not len(chosen) or not np.isfinite(interest[chosen]).any():
        return None
    return int(chosen[int(np.nanargmax(interest[chosen]))])


assert (INDIA_CLOSES.hour - INDIA_OPENS.hour) * 60 + INDIA_CLOSES.minute - INDIA_OPENS.minute == (
    INDIA_DAY
)
