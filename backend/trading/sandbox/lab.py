"""What strategy code can import as `lab`: its inputs, its result, and the indicators.

The indicators are named after TradingView's and give the same values. All of them take and
return pandas Series on the bars' index, are NaN until they have enough bars, and never use a
later bar.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import talib
from numpy.typing import NDArray
from scipy.signal import lfilter  # type: ignore[import-untyped]

type Series = pd.Series
type Floats = NDArray[np.float64]

_NOTHING = float("nan")


# Inputs


@dataclass(frozen=True)
class Int:
    """A whole number that can be changed without changing the code."""

    default: int
    min: int
    max: int
    step: int = 1
    title: str = ""


@dataclass(frozen=True)
class Float:
    default: float
    min: float
    max: float
    step: float = 0.1
    title: str = ""


@dataclass(frozen=True)
class Bool:
    default: bool
    title: str = ""


@dataclass(frozen=True)
class Choice:
    default: str
    options: Sequence[str]
    title: str = ""


def describe(inputs: Any) -> list[dict[str, Any]]:
    """Check the declared inputs and turn them into plain data."""
    if not isinstance(inputs, dict):
        raise ValueError("inputs has to be a dictionary")
    if len(inputs) > 30:
        raise ValueError("There can be at most 30 inputs")
    found: list[dict[str, Any]] = []
    for name, item in inputs.items():
        if not isinstance(name, str) or not name.isidentifier() or len(name) > 40:
            raise ValueError(f"{name!r} is not a usable name for an input")
        title = str(getattr(item, "title", "") or name.replace("_", " ").capitalize())[:80]
        row: dict[str, Any] = {"name": name, "title": title}
        match item:
            case Int() | Float():
                numbers = [float(n) for n in (item.default, item.min, item.max, item.step)]
                if not all(map(math.isfinite, numbers)) or numbers[3] <= 0:
                    raise ValueError(f"Input {name}: its numbers are not usable")
                if not numbers[1] <= numbers[0] <= numbers[2]:
                    raise ValueError(f"Input {name}: the default is outside min and max")
                kind = "int" if isinstance(item, Int) else "float"
                convert = int if kind == "int" else float
                row |= {"type": kind} | dict(
                    zip(("default", "min", "max", "step"), map(convert, numbers), strict=True)
                )
            case Bool():
                row |= {"type": "bool", "default": bool(item.default)}
            case Choice():
                options = [str(option)[:40] for option in item.options]
                if item.default not in options or not 2 <= len(options) <= 20:
                    raise ValueError(f"Input {name}: the default is not one of 2 to 20 options")
                row |= {"type": "choice", "default": str(item.default), "options": options}
            case _:
                raise ValueError(f"Input {name}: use Int, Float, Bool or Choice")
        found.append(row)
    return found


# Prices


class Bars:
    """Finished bars, oldest first. `time` is when each one opened, in the market's time."""

    def __init__(
        self,
        starts: NDArray[np.int64],  # minutes since 1970
        ends: NDArray[np.int64],
        columns: dict[str, Floats],
        *,
        is_india: bool,
        session_end: int = 930,  # minutes after midnight
    ) -> None:
        self._starts, self._ends = starts, ends
        self._is_india, self._session_end = is_india, session_end
        zone = "Asia/Kolkata" if is_india else "UTC"
        self.time = pd.DatetimeIndex(
            pd.to_datetime(starts * 60, unit="s", utc=True).tz_convert(zone), name="time"
        )
        self.open: Series = self._series(columns["open"])
        self.high: Series = self._series(columns["high"])
        self.low: Series = self._series(columns["low"])
        self.close: Series = self._series(columns["close"])
        self.volume: Series = self._series(columns["volume"])

    def _series(self, values: Any) -> Series:
        return pd.Series(np.array(values, dtype=np.float64), index=self.time)

    def __len__(self) -> int:
        return len(self._starts)

    @property
    def index(self) -> pd.DatetimeIndex:
        return self.time

    @property
    def hl2(self) -> Series:
        return (self.high + self.low) / 2

    @property
    def hlc3(self) -> Series:
        return (self.high + self.low + self.close) / 3

    @property
    def ohlc4(self) -> Series:
        return (self.open + self.high + self.low + self.close) / 4

    @property
    def _local(self) -> NDArray[np.int64]:
        return self._starts + (330 if self._is_india else 0)

    @property
    def day(self) -> Series:
        """A number for the day of each bar."""
        return pd.Series(self._local // 1440, index=self.time)

    @property
    def new_day(self) -> Series:
        """True on the first bar of each day."""
        day = self._local // 1440
        return pd.Series(np.r_[True, day[1:] != day[:-1]][: len(day)], index=self.time)

    @property
    def minute(self) -> Series:
        """Minutes after midnight at which each bar opened, such as 555 for 09:15."""
        return pd.Series(self._local % 1440, index=self.time)

    def source(self, name: str) -> Series:
        if name not in ("open", "high", "low", "close", "volume", "hl2", "hlc3", "ohlc4"):
            raise ValueError(f"There is no price called {name}")
        chosen: Series = getattr(self, name)
        return chosen

    def higher(self, timeframe: str) -> "Higher":
        """Bars of a longer timeframe, such as "1h", "1d" or "1w"."""
        return Higher(self, timeframe)


_SPANS = {
    "3m": 3, "5m": 5, "10m": 10, "15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240,
    "1d": 1440, "1w": 10080,
}  # fmt: skip


class Higher(Bars):
    """Longer bars made of the strategy's own. `align` brings a result back to them, and each
    bar then sees only longer bars that had already finished."""

    def __init__(self, base: Bars, timeframe: str) -> None:
        try:
            span = _SPANS[timeframe]
        except KeyError:
            raise ValueError(f"The timeframe has to be one of {', '.join(_SPANS)}") from None
        local, count = base._local, len(base)
        day, minute = local // 1440, local % 1440
        if span >= 1440:
            # 1 January 1970 was a Thursday, and weeks start on Monday.
            group = day if span == 1440 else (day + 3) // 7
            close = base._session_end if base._is_india else 1440
            last_day = day if span == 1440 else group * 7 + (1 if base._is_india else 3)
            ends = last_day * 1440 + close - (330 if base._is_india else 0)
        else:
            opens = 555 if base._is_india else 0
            part = np.maximum(minute - opens, 0) // span
            group = day * 1440 + part
            end_minute = opens + (part + 1) * span
            if base._is_india:
                end_minute = np.minimum(end_minute, base._session_end)
            ends = day * 1440 + end_minute - (330 if base._is_india else 0)
        first = np.flatnonzero(np.r_[True, group[1:] != group[:-1]][:count])
        self._base = base
        columns = {
            "open": base.open.to_numpy()[first],
            "high": np.maximum.reduceat(base.high.to_numpy(), first) if count else base.high,
            "low": np.minimum.reduceat(base.low.to_numpy(), first) if count else base.low,
            "close": base.close.to_numpy()[np.r_[first[1:] - 1, count - 1][: len(first)]],
            "volume": np.add.reduceat(base.volume.to_numpy(), first) if count else base.volume,
        }
        super().__init__(
            base._starts[first],
            ends[first],
            columns,
            is_india=base._is_india,
            session_end=base._session_end,
        )
        number = np.cumsum(np.r_[True, group[1:] != group[:-1]][:count]) - 1
        # The longer bar a bar belongs to counts once it has ended with it.
        self._known = np.where(ends <= base._ends, number, number - 1)

    def align(self, values: Any) -> Series:
        array = np.asarray(values, dtype=np.float64)
        if len(array) != len(self):
            raise ValueError("align needs a series made from the longer bars")
        padded = np.r_[array, _NOTHING]  # -1 means that none has finished
        return pd.Series(padded[self._known], index=self._base.time)


# The result


@dataclass
class Signals:
    """What the strategy wants after each bar. Orders fill at the open of the next bar, except
    for the ones that wait at a price.

    position        1 for long, -1 for short, 0 for flat
    stop, target    prices at which to get out during the next bar
    stop_distance, target_distance, trail_distance
                    the same, as a distance from the entry price, read on the bar that gave
                    the signal. The trail follows the best price since the entry.
    entry           True where a trade may start again after a stop or target ended the last one
                    while the position stayed the same
    long_at, short_at
                    prices at which to enter during the next bar, as stop orders: a buy at
                    long_at or above, a sale at short_at or below. They wait for one bar, and
                    only while the position is 0. From the bar that reached one, the position
                    has to say 1 or -1, or the trade ends at the next open. `stop`, `target` and
                    the distances of the bar that placed it already count in the bar it enters.
    """

    position: Any
    stop: Any = None
    target: Any = None
    stop_distance: Any = None
    target_distance: Any = None
    trail_distance: Any = None
    entry: Any = None
    long_at: Any = None
    short_at: Any = None


def hold(
    long_entry: Any = None,
    long_exit: Any = None,
    short_entry: Any = None,
    short_exit: Any = None,
) -> Series:
    """Turn entry and exit conditions into a position. A new entry turns the position around,
    and an entry wins over an exit on the same bar."""
    given = [item for item in (long_entry, long_exit, short_entry, short_exit) if item is not None]
    if not given:
        raise ValueError("hold needs at least one condition")
    count = len(given[0])
    index = next((item.index for item in given if isinstance(item, pd.Series)), None)

    def flags(item: Any) -> NDArray[np.bool_]:
        if item is None:
            return np.zeros(count, dtype=bool)
        return _true(item)

    enter, leave, enter_short, leave_short = map(
        flags, (long_entry, long_exit, short_entry, short_exit)
    )
    position, out = 0, np.zeros(count)
    for i in range(count):
        if position == 1 and leave[i] or position == -1 and leave_short[i]:
            position = 0
        if enter[i] and not enter_short[i]:
            position = 1
        elif enter_short[i] and not enter[i]:
            position = -1
        out[i] = position
    return pd.Series(out, index=index)


def _true(item: Any) -> NDArray[np.bool_]:
    values = np.asarray(item)
    if values.dtype == bool:
        found: NDArray[np.bool_] = values
        return found
    numbers = values.astype(np.float64)
    given: NDArray[np.bool_] = (numbers != 0) & ~np.isnan(numbers)
    return given


# Indicators


def _in(values: Any) -> tuple[Floats, Any]:
    index = values.index if isinstance(values, pd.Series) else None
    return np.asarray(values, dtype=np.float64), index


def _out(values: Any, index: Any) -> Series:
    return pd.Series(values, index=index)


def _length(length: Any) -> int:
    number = int(length)
    if number < 1:
        raise ValueError("A length has to be at least 1")
    return number


def sma(values: Any, length: int) -> Series:
    return pd.Series(values).rolling(_length(length)).mean()


def _smooth(values: Any, length: int, weight: float) -> Series:
    """Exponential smoothing that starts from the simple average of the first values."""
    numbers, index = _in(values)
    out = np.full(len(numbers), np.nan)
    usable = np.flatnonzero(~np.isnan(numbers))
    if len(usable) >= length:
        first = usable[0]
        clean = pd.Series(numbers[first:]).ffill().to_numpy()
        seed = clean[:length].mean()
        out[first + length - 1] = seed
        rest = clean[length:]
        if len(rest):
            smoothed, _ = lfilter([weight], [1, weight - 1], rest, zi=[(1 - weight) * seed])
            out[first + length :] = smoothed
    return _out(out, index)


def ema(values: Any, length: int) -> Series:
    return _smooth(values, _length(length), 2 / (_length(length) + 1))


def rma(values: Any, length: int) -> Series:
    """Wilder's smoothing, used by RSI, ATR and ADX."""
    return _smooth(values, _length(length), 1 / _length(length))


def wma(values: Any, length: int) -> Series:
    length = _length(length)
    weights = np.arange(1, length + 1) / (length * (length + 1) / 2)
    numbers, index = _in(values)
    out = np.full(len(numbers), np.nan)
    if len(numbers) >= length:
        out[length - 1 :] = np.convolve(numbers, weights[::-1], mode="valid")
    return _out(out, index)


def hma(values: Any, length: int) -> Series:
    half, root = max(_length(length) // 2, 1), max(int(math.sqrt(length)), 1)
    return wma(2 * wma(values, half) - wma(values, length), root)


def dema(values: Any, length: int) -> Series:
    once = ema(values, length)
    return 2 * once - ema(once, length)


def tema(values: Any, length: int) -> Series:
    once = ema(values, length)
    twice = ema(once, length)
    return 3 * (once - twice) + ema(twice, length)


def vwma(values: Any, volume: Any, length: int) -> Series:
    return sma(pd.Series(values) * pd.Series(volume), length) / sma(volume, length)


def linreg(values: Any, length: int, offset: int = 0) -> Series:
    numbers, index = _in(values)
    return _out(talib.LINEARREG(numbers, _length(length)), index) - offset * _out(
        talib.LINEARREG_SLOPE(numbers, _length(length)), index
    )


def stdev(values: Any, length: int) -> Series:
    """Of the whole population, as TradingView's Bollinger Bands use."""
    return pd.Series(values).rolling(_length(length)).std(ddof=0)


def highest(values: Any, length: int) -> Series:
    return pd.Series(values).rolling(_length(length)).max()


def lowest(values: Any, length: int) -> Series:
    return pd.Series(values).rolling(_length(length)).min()


def change(values: Any, length: int = 1) -> Series:
    return pd.Series(values).diff(_length(length))


def roc(values: Any, length: int) -> Series:
    series = pd.Series(values)
    return 100 * (series / series.shift(_length(length)) - 1)


mom = change


def rsi(values: Any, length: int = 14) -> Series:
    moved = change(values)
    up, down = rma(moved.clip(lower=0), length), rma(-moved.clip(upper=0), length)
    with np.errstate(divide="ignore", invalid="ignore"):
        result = 100 - 100 / (1 + up / down)
    return result.mask(down == 0, 100.0)


def tr(bars: Bars) -> Series:
    before = bars.close.shift(1)
    parts = pd.concat(
        [bars.high - bars.low, (bars.high - before).abs(), (bars.low - before).abs()], axis=1
    )
    return parts.max(axis=1)


def atr(bars: Bars, length: int = 14) -> Series:
    return rma(tr(bars), length)


def macd(
    values: Any, fast: int = 12, slow: int = 26, signal: int = 9
) -> tuple[Series, Series, Series]:
    """The MACD line, its signal line and the histogram."""
    line = ema(values, fast) - ema(values, slow)
    smooth = ema(line, signal)
    return line, smooth, line - smooth


def bollinger(values: Any, length: int = 20, mult: float = 2) -> tuple[Series, Series, Series]:
    """The middle, upper and lower band."""
    middle, width = sma(values, length), mult * stdev(values, length)
    return middle, middle + width, middle - width


def keltner(bars: Bars, length: int = 20, mult: float = 2) -> tuple[Series, Series, Series]:
    """The middle, upper and lower band."""
    middle, width = ema(bars.close, length), mult * atr(bars, length)
    return middle, middle + width, middle - width


def donchian(bars: Bars, length: int = 20) -> tuple[Series, Series, Series]:
    """The middle, upper and lower band, with this bar in them. Shift them by one to compare
    a close with the bars before it."""
    upper, lower = highest(bars.high, length), lowest(bars.low, length)
    return (upper + lower) / 2, upper, lower


def stoch(
    bars: Bars, length: int = 14, smooth_k: int = 1, smooth_d: int = 3
) -> tuple[Series, Series]:
    """%K and %D."""
    low = lowest(bars.low, length)
    span = highest(bars.high, length) - low
    k = sma((100 * (bars.close - low) / span).where(span != 0), smooth_k)
    return k, sma(k, smooth_d)


def stoch_rsi(
    values: Any, length: int = 14, stoch_length: int = 14, smooth_k: int = 3, smooth_d: int = 3
) -> tuple[Series, Series]:
    strength = rsi(values, length)
    low = lowest(strength, stoch_length)
    span = highest(strength, stoch_length) - low
    k = sma((100 * (strength - low) / span).where(span != 0), smooth_k)
    return k, sma(k, smooth_d)


def adx(
    bars: Bars, length: int = 14, smoothing: int | None = None
) -> tuple[Series, Series, Series]:
    """ADX, +DI and -DI."""
    up, down = bars.high.diff(), -bars.low.diff()
    plus = up.where((up > down) & (up > 0), 0.0).where(up.notna())
    minus = down.where((down > up) & (down > 0), 0.0).where(down.notna())
    size = rma(tr(bars).where(up.notna()), length)
    plus_di, minus_di = 100 * rma(plus, length) / size, 100 * rma(minus, length) / size
    total = plus_di + minus_di
    apart = (100 * (plus_di - minus_di).abs() / total).mask(total == 0, 0.0)
    return rma(apart, smoothing or length), plus_di, minus_di


def supertrend(bars: Bars, factor: float = 3, length: int = 10) -> tuple[Series, Series]:
    """The line, and its direction: 1 while the trend is up and -1 while it is down.
    TradingView's own direction has the opposite sign."""
    size = atr(bars, length).to_numpy()
    middle = bars.hl2.to_numpy()
    uppers, lowers = (middle + factor * size).tolist(), (middle - factor * size).tolist()
    closes = bars.close.to_numpy().tolist()
    line, side = np.full(len(bars), np.nan), np.full(len(bars), np.nan)
    upper = lower = _NOTHING
    trend = -1
    for i, close in enumerate(closes):
        up, low = uppers[i], lowers[i]
        if up != up:
            continue
        before = closes[i - 1] if i else close
        if upper != upper:
            upper, lower, trend = up, low, -1
        else:
            was_upper, was_lower = upper, lower
            upper = up if up < was_upper or before > was_upper else was_upper
            lower = low if low > was_lower or before < was_lower else was_lower
            trend = (1 if close > upper else -1) if trend == -1 else -1 if close < lower else 1
        line[i], side[i] = lower if trend == 1 else upper, trend
    return _out(line, bars.time), _out(side, bars.time)


def vwap(bars: Bars) -> Series:
    """The average price of everything traded so far each day. NaN without volume, which is
    always so for an index."""
    day = bars.day
    traded = bars.volume.groupby(day).cumsum()
    average: Series = (bars.hlc3 * bars.volume).groupby(day).cumsum() / traded
    return average.where(traded > 0)


def obv(bars: Bars) -> Series:
    result: Series = (np.sign(bars.close.diff().fillna(0)) * bars.volume).cumsum()
    return result


def mfi(bars: Bars, length: int = 14) -> Series:
    flow, moved = bars.hlc3 * bars.volume, bars.hlc3.diff()
    up = flow.where(moved > 0, 0.0).where(moved.notna()).rolling(_length(length)).sum()
    down = flow.where(moved < 0, 0.0).where(moved.notna()).rolling(_length(length)).sum()
    return (100 - 100 / (1 + up / down)).mask(down == 0, 100.0)


def cci(values: Any, length: int = 20) -> Series:
    series = pd.Series(values)
    middle = sma(series, length)
    numbers = series.to_numpy(dtype=np.float64)
    out = np.full(len(numbers), np.nan)
    if len(numbers) >= length:
        windows = np.lib.stride_tricks.sliding_window_view(numbers, _length(length))
        out[length - 1 :] = np.abs(windows - windows.mean(axis=1, keepdims=True)).mean(axis=1)
    return (series - middle) / (0.015 * _out(out, middle.index))


def williams_r(bars: Bars, length: int = 14) -> Series:
    top, low = highest(bars.high, length), lowest(bars.low, length)
    return 100 * (bars.close - top) / (top - low)


def psar(bars: Bars, start: float = 0.02, step: float = 0.02, most: float = 0.2) -> Series:
    if start != step:
        raise ValueError("start and step have to be the same")
    high, low = bars.high.to_numpy(), bars.low.to_numpy()
    return _out(talib.SAR(high, low, acceleration=step, maximum=most), bars.time)


def ichimoku(
    bars: Bars, conversion: int = 9, base: int = 26, span: int = 52
) -> tuple[Series, Series, Series, Series]:
    """Conversion line, base line, and the two edges of the cloud under the current bar."""

    def middle(length: int) -> Series:
        return (highest(bars.high, length) + lowest(bars.low, length)) / 2

    fast, slow = middle(conversion), middle(base)
    return fast, slow, ((fast + slow) / 2).shift(base - 1), middle(span).shift(base - 1)


def crossover(first: Any, second: Any) -> Series:
    """True on the bar where the first goes above the second."""
    first = pd.Series(first)
    if isinstance(second, int | float):
        second = pd.Series(float(second), index=first.index)
    result: Series = (first > second) & (first.shift(1) <= second.shift(1))
    return result


def crossunder(first: Any, second: Any) -> Series:
    first = pd.Series(first)
    if isinstance(second, int | float):
        second = pd.Series(float(second), index=first.index)
    result: Series = (first < second) & (first.shift(1) >= second.shift(1))
    return result


def cross(first: Any, second: Any) -> Series:
    return crossover(first, second) | crossunder(first, second)


def rising(values: Any, length: int) -> Series:
    return pd.Series(values).diff().gt(0).rolling(_length(length)).sum() == length


def falling(values: Any, length: int) -> Series:
    return pd.Series(values).diff().lt(0).rolling(_length(length)).sum() == length


def barssince(condition: Any) -> Series:
    """How many bars ago it was last true."""
    flags, index = _true(condition), getattr(condition, "index", None)
    at = np.arange(len(flags), dtype=np.float64)
    last = pd.Series(np.where(flags, at, np.nan)).ffill().to_numpy()
    return _out(at - last, index)


def valuewhen(condition: Any, values: Any, occurrence: int = 0) -> Series:
    """The value on the bar where it was last true, or the time before that."""
    flags, (numbers, index) = _true(condition), _in(values)
    hits = np.flatnonzero(flags)
    which = np.cumsum(flags) - 1 - occurrence
    out = np.full(len(numbers), np.nan)
    known = which >= 0
    out[known] = numbers[hits[which[known]]]
    return _out(out, index)


def pivothigh(values: Any, left: int, right: int) -> Series:
    """The value of a peak, given on the bar that confirms it, `right` bars later."""
    numbers, index = _in(values)
    width = _length(left) + _length(right) + 1
    out = np.full(len(numbers), np.nan)
    if len(numbers) >= width:
        windows = np.lib.stride_tricks.sliding_window_view(numbers, width)
        peak = windows[:, left]
        is_peak = (peak > windows[:, :left].max(axis=1)) & (
            peak >= windows[:, left + 1 :].max(axis=1)
        )
        out[width - 1 :] = np.where(is_peak, peak, np.nan)
    return _out(out, index)


def pivotlow(values: Any, left: int, right: int) -> Series:
    numbers, index = _in(values)
    return -pivothigh(_out(-numbers, index), left, right)


ta = SimpleNamespace(
    **{
        name: item
        for name, item in list(globals().items())
        if name
        in {
            "adx", "atr", "barssince", "bollinger", "cci", "change", "cross", "crossover",
            "crossunder", "dema", "donchian", "ema", "falling", "highest", "hma", "hold",
            "ichimoku", "keltner", "linreg", "lowest", "macd", "mfi", "mom", "obv", "pivothigh",
            "pivotlow", "psar", "rising", "rma", "roc", "rsi", "sma", "stdev", "stoch",
            "stoch_rsi", "supertrend", "tema", "tr", "valuewhen", "vwap", "vwma", "williams_r",
            "wma",
        }
    }
)  # fmt: skip
