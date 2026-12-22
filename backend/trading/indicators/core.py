"""The indicator formulas, shared by the scanner, strategies, backtests and charts.

They follow TradingView's published definitions. Every function works down the first axis,
gives NaN until it has enough bars, and never uses a later bar.
"""

import numpy as np

from trading.indicators.bars import Bars, Bools, Floats


def shift(values: Floats, bars: int) -> Floats:
    """Return the value from `bars` bars earlier."""
    if bars == 0:
        return values
    out = np.full(values.shape, np.nan)
    out[bars:] = values[:-bars]
    return out


def change(values: Floats) -> Floats:
    return values - shift(values, 1)


def _windowed(combine: np.ufunc, values: Floats, length: int) -> Floats:
    """Combine every run of `length` bars.

    Values are accumulated forwards and backwards within blocks of `length`, and any window
    is the end of one block plus the start of the next. Nothing is ever subtracted, so there
    is no rounding drift, and a NaN affects only the windows that contain it.
    """
    out = np.full(values.shape, np.nan)
    bars = len(values)
    if bars < length:
        return out
    if length == 1:
        return values.copy()
    padded = np.full((-(-bars // length) * length, *values.shape[1:]), np.nan)
    padded[:bars] = values
    blocks = padded.reshape(-1, length, *values.shape[1:])
    forward = combine.accumulate(blocks, axis=1).reshape(padded.shape)[:bars]
    backward = combine.accumulate(blocks[:, ::-1], axis=1)[:, ::-1].reshape(padded.shape)[:bars]
    ends = np.arange(length - 1, bars)
    whole = (ends + 1) % length == 0  # the window is exactly one block
    joined = combine(backward[ends - length + 1], forward[ends])
    joined[whole] = forward[ends[whole]]
    out[length - 1 :] = joined
    return out


def highest(values: Floats, length: int) -> Floats:
    return _windowed(np.maximum, values, length)


def lowest(values: Floats, length: int) -> Floats:
    return _windowed(np.minimum, values, length)


def sma(values: Floats, length: int) -> Floats:
    return _windowed(np.add, values, length) / length


def stdev(values: Floats, length: int) -> Floats:
    """Population standard deviation, as TradingView's Bollinger Bands use."""
    # Measured from a nearby value, so that squaring large prices does not lose precision.
    usable = np.where(np.isfinite(values), values, 0.0)
    centre = usable.sum(axis=0) / np.maximum(np.isfinite(values).sum(axis=0), 1)
    near = values - centre
    variance = sma(near * near, length) - sma(near, length) ** 2
    return np.sqrt(np.maximum(variance, 0.0))


def _smooth(values: Floats, length: int, weight: float) -> Floats:
    """Exponential smoothing that starts from the simple average of the first `length` values."""
    out = np.full(values.shape, np.nan)
    seed = sma(values, length)
    current = np.full(values.shape[1:], np.nan)
    for i in range(len(values)):
        current = np.where(np.isnan(current), seed[i], current + weight * (values[i] - current))
        out[i] = current
    return out


def ema(values: Floats, length: int) -> Floats:
    return _smooth(values, length, 2 / (length + 1))


def rma(values: Floats, length: int) -> Floats:
    """Wilder's smoothing, used by RSI, ATR and ADX."""
    return _smooth(values, length, 1 / length)


def rsi(values: Floats, length: int) -> Floats:
    moved = change(values)
    up = rma(np.maximum(moved, 0), length)
    down = rma(np.maximum(-moved, 0), length)
    with np.errstate(divide="ignore", invalid="ignore"):
        result = 100 - 100 / (1 + up / down)
    return np.where(down == 0, 100.0, result)


def true_range(bars: Bars) -> Floats:
    previous = shift(bars.close, 1)
    reach = np.maximum(np.abs(bars.high - previous), np.abs(bars.low - previous))
    size = bars.high - bars.low
    return np.where(np.isnan(previous), size, np.maximum(size, reach))


def atr(bars: Bars, length: int) -> Floats:
    return rma(true_range(bars), length)


def macd(values: Floats, fast: int, slow: int, signal: int) -> tuple[Floats, Floats]:
    """Return the MACD line and its signal line."""
    line = ema(values, fast) - ema(values, slow)
    return line, ema(line, signal)


def stochastic(bars: Bars, length: int, smooth_k: int, smooth_d: int) -> tuple[Floats, Floats]:
    low = lowest(bars.low, length)
    span = highest(bars.high, length) - low
    with np.errstate(divide="ignore", invalid="ignore"):
        raw = 100 * (bars.close - low) / span
    raw = np.where(span == 0, np.nan, raw)
    k = sma(raw, smooth_k)
    return k, sma(k, smooth_d)


def directional(bars: Bars, length: int) -> tuple[Floats, Floats, Floats]:
    """Return ADX, +DI and -DI."""
    up, down = change(bars.high), -change(bars.low)
    unknown = np.isnan(up)
    plus = np.where(unknown, np.nan, np.where((up > down) & (up > 0), up, 0.0))
    minus = np.where(unknown, np.nan, np.where((down > up) & (down > 0), down, 0.0))
    size = rma(np.where(unknown, np.nan, true_range(bars)), length)
    with np.errstate(divide="ignore", invalid="ignore"):
        plus_di = 100 * rma(plus, length) / size
        minus_di = 100 * rma(minus, length) / size
        total = plus_di + minus_di
        strength = np.abs(plus_di - minus_di) / np.where(total == 0, 1, total)
    return 100 * rma(strength, length), plus_di, minus_di


def supertrend(bars: Bars, length: int, factor: float) -> tuple[Floats, Floats]:
    """Return the line, and its direction: 1 while rising and -1 while falling."""
    middle = (bars.high + bars.low) / 2
    reach = factor * atr(bars, length)
    upper, lower = middle + reach, middle - reach
    line = np.full(middle.shape, np.nan)
    direction = np.full(middle.shape, np.nan)
    for i in range(len(middle)):
        if i == 0:
            rising = np.zeros(middle.shape[1:], dtype=bool)
        else:
            before = bars.close[i - 1]
            started = ~np.isnan(lower[i - 1]) & ~np.isnan(lower[i])
            hold = started & ~((lower[i] > lower[i - 1]) | (before < lower[i - 1]))
            lower[i] = np.where(hold, lower[i - 1], lower[i])
            hold = started & ~((upper[i] < upper[i - 1]) | (before > upper[i - 1]))
            upper[i] = np.where(hold, upper[i - 1], upper[i])
            was_rising = direction[i - 1] == 1
            rising = started & np.where(
                was_rising, ~(bars.close[i] < lower[i]), bars.close[i] > upper[i]
            )
        known = ~np.isnan(upper[i])
        direction[i] = np.where(known, np.where(rising, 1.0, -1.0), np.nan)
        line[i] = np.where(rising, lower[i], upper[i])
    return line, direction


def cloud(bars: Bars, conversion: int, base: int, span: int) -> tuple[Floats, Floats]:
    """Return the top and bottom of the Ichimoku cloud drawn at each bar."""

    def middle(length: int) -> Floats:
        return (highest(bars.high, length) + lowest(bars.low, length)) / 2

    # TradingView draws the cloud `base` bars ahead, counting the current bar as the first.
    a = shift((middle(conversion) + middle(base)) / 2, base - 1)
    b = shift(middle(span), base - 1)
    return np.maximum(a, b), np.minimum(a, b)


def vwap(bars: Bars) -> Floats:
    """Average price paid today, weighted by volume. Starts again each day."""
    typical = (bars.high + bars.low + bars.close) / 3
    out = np.full(typical.shape, np.nan)
    paid = np.zeros(typical.shape[1:])
    traded = np.zeros(typical.shape[1:])
    for i in range(len(typical)):
        fresh = bars.new_day[i]
        paid = np.where(fresh, 0, paid) + typical[i] * bars.volume[i]
        traded = np.where(fresh, 0, traded) + bars.volume[i]
        with np.errstate(divide="ignore", invalid="ignore"):
            out[i] = np.where(traded > 0, paid / traded, np.nan)
    return out


def opening_range(bars: Bars, minutes: int, open_second: int) -> tuple[Floats, Floats]:
    """Return today's high and low from the first `minutes`, once those minutes are over."""
    # Bars start at a multiple of their length after the open, in India time.
    second_of_day = (bars.start + 19_800) % 86_400
    inside = second_of_day < open_second + minutes * 60
    high = np.full(bars.high.shape, np.nan)
    low = np.full(bars.low.shape, np.nan)
    top = np.full(bars.high.shape[1:], np.nan)
    bottom = top.copy()
    for i in range(len(high)):
        fresh = bars.new_day[i]
        top, bottom = np.where(fresh, np.nan, top), np.where(fresh, np.nan, bottom)
        top = np.where(inside[i], np.fmax(top, bars.high[i]), top)
        bottom = np.where(inside[i], np.fmin(bottom, bars.low[i]), bottom)
        high[i] = np.where(inside[i], np.nan, top)
        low[i] = np.where(inside[i], np.nan, bottom)
    return high, low


def rate_of_change(values: Floats, length: int) -> Floats:
    earlier = shift(values, length)
    return 100 * (values - earlier) / earlier


def as_number(condition: Bools, *needed: Floats) -> Floats:
    """Turn a yes/no pattern into 1 and 0, or NaN where any input is missing."""
    known = np.ones(condition.shape, dtype=bool)
    for values in needed:
        known &= ~np.isnan(values)
    return np.where(known, condition.astype(np.float64), np.nan)
