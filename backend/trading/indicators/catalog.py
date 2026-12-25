"""Every value a scan or strategy can use, by name."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

import numpy as np

from trading.fundamentals.figures import FIGURES
from trading.indicators import core, scores
from trading.indicators.bars import NEVER, Bars, Bools, Floats
from trading.indicators.company import Companies
from trading.market_data.calendar import OPEN

Timeframe = Literal["3m", "15m", "30m", "60m", "day", "week"]
TIMEFRAMES: dict[Timeframe, str] = {
    "3m": "3 minutes",
    "15m": "15 minutes",
    "30m": "30 minutes",
    "60m": "1 hour",
    "day": "Day",
    "week": "Week",
}  # finest first
INTRADAY: frozenset[Timeframe] = frozenset({"3m", "15m", "30m", "60m"})
_ALL = frozenset(TIMEFRAMES)
# The newest bars kept for each share: about three years of days.
MAX_BARS = 750

type Unit = Literal["price", "volume", "rupees", "number", "crore", "yes/no"]
type Values = dict[str, float]


@dataclass(frozen=True)
class Context:
    bars: Bars
    benchmark: Bars | None  # Nifty 50, as a single column
    # Only known when the whole market is loaded, for daily bars. Then values that need them
    # can be calculated, and otherwise they are blank.
    companies: Companies | None = None
    shares: Bools | None = None  # which columns are shares and not an index


@dataclass(frozen=True)
class Param:
    key: str
    label: str
    default: float
    least: float
    most: float
    whole: bool = True


@dataclass(frozen=True)
class Indicator:
    key: str
    label: str
    group: str
    unit: Unit
    compute: Callable[[Context, Values], Floats]
    params: tuple[Param, ...] = ()
    timeframes: frozenset[Timeframe] = _ALL
    # Bars needed before the value is trustworthy. Smoothed averages carry their starting
    # point for a while, so they need more bars than their length.
    warm_up: Callable[[Values], int] = field(default=lambda _: 1)
    # Needs company figures, which are only known from the day they were first downloaded.
    needs_company: bool = False


def _length(default: int, most: int = 250, label: str = "Length") -> Param:
    return Param("length", label, default, 1, most)


def _n(values: Values, key: str = "length") -> int:
    return int(values[key])


def _body(bars: Bars) -> Floats:
    return np.abs(bars.close - bars.open)


def _engulfing(ctx: Context, rising: bool) -> Floats:
    bars = ctx.bars
    was_open, was_close = core.shift(bars.open, 1), core.shift(bars.close, 1)
    if rising:
        found = (was_close < was_open) & (bars.close > bars.open)
        found &= (bars.close >= was_open) & (bars.open <= was_close)
    else:
        found = (was_close > was_open) & (bars.close < bars.open)
        found &= (bars.close <= was_open) & (bars.open >= was_close)
    return core.as_number(
        found & (_body(bars) > np.abs(was_close - was_open)), bars.close, was_open
    )


def _hammer(ctx: Context, _: Values) -> Floats:
    bars, body = ctx.bars, _body(ctx.bars)
    below = np.minimum(bars.open, bars.close) - bars.low
    above = bars.high - np.maximum(bars.open, bars.close)
    span = bars.high - bars.low
    return core.as_number((span > 0) & (below >= 2 * body) & (above <= 0.1 * span), bars.close)


def _doji(ctx: Context, _: Values) -> Floats:
    span = ctx.bars.high - ctx.bars.low
    return core.as_number((span > 0) & (_body(ctx.bars) <= 0.1 * span), ctx.bars.close)


def _inside(ctx: Context, _: Values) -> Floats:
    high, low = core.shift(ctx.bars.high, 1), core.shift(ctx.bars.low, 1)
    return core.as_number((ctx.bars.high < high) & (ctx.bars.low > low), high, ctx.bars.high)


def _narrowest(ctx: Context, values: Values) -> Floats:
    span = ctx.bars.high - ctx.bars.low
    least = core.lowest(span, _n(values))
    return core.as_number(span <= least, least)


def _bands(ctx: Context, values: Values) -> tuple[Floats, Floats, Floats]:
    middle = core.sma(ctx.bars.close, _n(values))
    reach = values["width"] * core.stdev(ctx.bars.close, _n(values))
    return middle, middle + reach, middle - reach


def _band_width(ctx: Context, values: Values) -> Floats:
    middle, upper, lower = _bands(ctx, values)
    return 100 * (upper - lower) / middle


def _squeeze(ctx: Context, values: Values) -> Floats:
    """Bollinger Bands entirely inside the Keltner channel."""
    middle, upper, lower = _bands(ctx, values | {"width": 2.0})
    reach = 1.5 * core.sma(core.true_range(ctx.bars), _n(values))
    return core.as_number((upper < middle + reach) & (lower > middle - reach), upper, reach)


def _range_position(ctx: Context, _: Values) -> Floats:
    span = ctx.bars.high - ctx.bars.low
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(span > 0, 100 * (ctx.bars.close - ctx.bars.low) / span, np.nan)


def _strength(ctx: Context, values: Values) -> Floats:
    """The share's change minus Nifty's, between the same two dates."""
    bars, length = ctx.bars, _n(values)
    if ctx.benchmark is None or not ctx.benchmark.count[0]:
        return np.full(bars.close.shape, np.nan)
    size = int(ctx.benchmark.count[0])
    days, closes = ctx.benchmark.day[:size, 0], ctx.benchmark.close[:size, 0]
    at = np.minimum(np.searchsorted(days, bars.day), size - 1)
    nifty = np.where(days[at] == bars.day, closes[at], np.nan)
    before = core.shift(nifty, length)
    return core.rate_of_change(bars.close, length) - 100 * (nifty - before) / before


def _opening(ctx: Context, values: Values, which: int) -> Floats:
    opened = OPEN.hour * 3600 + OPEN.minute * 60
    return core.opening_range(ctx.bars, _n(values, "minutes"), opened)[which]


def _vs_average(ctx: Context, values: Values) -> Floats:
    """Volume as a multiple of the average of the bars before it."""
    before = core.shift(core.sma(ctx.bars.volume, _n(values)), 1)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(before > 0, ctx.bars.volume / before, np.nan)


def _macd(ctx: Context, v: Values, which: int) -> Floats:
    line, signal = core.macd(ctx.bars.close, _n(v, "fast"), _n(v, "slow"), _n(v, "signal"))
    return (line, signal, line - signal)[which]


def _figure(key: str) -> Callable[[Context, Values], Floats]:
    def read(ctx: Context, _: Values) -> Floats:
        if ctx.companies is None:
            return np.full(ctx.bars.close.shape, np.nan)
        return ctx.companies.figure(key)

    return read


def _score(name: str) -> Callable[[Context, Values], Floats]:
    def calculate(ctx: Context, _: Values) -> Floats:
        if ctx.companies is None or ctx.shares is None:
            return np.full(ctx.bars.close.shape, np.nan)
        return scores.Scores(ctx.bars, ctx.companies, ctx.shares).score(name)

    return calculate


_DAY: frozenset[Timeframe] = frozenset({"day"})
_MOMENTUM_BARS = 274  # a year, the month that is left out, and one day to compare with

_WIDTH = Param("width", "Width", 2, 0.1, 10, whole=False)
_BANDS = (_length(20), _WIDTH)
_MACD = (
    Param("fast", "Fast", 12, 1, 100),
    Param("slow", "Slow", 26, 2, 100),
    Param("signal", "Signal", 9, 1, 50),
)
_STOCHASTIC = (_length(14), Param("k", "Smooth %K", 3, 1, 20), Param("d", "Smooth %D", 3, 1, 20))
_SUPERTREND = (_length(10, label="ATR length"), Param("factor", "Factor", 3, 0.1, 20, whole=False))
_CLOUD = (
    Param("conversion", "Conversion", 9, 1, 100),
    Param("base", "Base", 26, 1, 200),
    Param("span", "Span", 52, 1, 250),
)
_OPENING = (Param("minutes", "Minutes", 15, 15, 120),)


def _always(bars: int) -> Callable[[Values], int]:
    return lambda _: bars


def _plus_one(v: Values) -> int:
    return _n(v) + 1


def _wilder(v: Values) -> int:
    return 5 * _n(v)


def _macd_warm_up(v: Values) -> int:
    return 3 * _n(v, "slow") + 3 * _n(v, "signal")


def _stochastic_warm_up(v: Values) -> int:
    return _n(v) + _n(v, "k") + _n(v, "d")


def _cloud_warm_up(v: Values) -> int:
    return max(_n(v, "span"), _n(v, "base"), _n(v, "conversion")) + _n(v, "base")


_LIST = [
    Indicator("close", "Price (close)", "Price", "price", lambda c, _: c.bars.close),
    Indicator("open", "Open", "Price", "price", lambda c, _: c.bars.open),
    Indicator("high", "High", "Price", "price", lambda c, _: c.bars.high),
    Indicator("low", "Low", "Price", "price", lambda c, _: c.bars.low),
    Indicator(
        "change",
        "Change %",
        "Price",
        "number",
        lambda c, v: core.rate_of_change(c.bars.close, _n(v)),
        (_length(1, label="Over bars"),),
        warm_up=_plus_one,
    ),
    Indicator(
        "gap",
        "Opening gap %",
        "Price",
        "number",
        lambda c, _: 100 * (c.bars.open / core.shift(c.bars.close, 1) - 1),
        timeframes=frozenset({"day", "week"}),
        warm_up=lambda _: 2,
    ),
    Indicator(
        "highest",
        "Highest high",
        "Price",
        "price",
        lambda c, v: core.highest(c.bars.high, _n(v)),
        (_length(20),),
        warm_up=_n,
    ),
    Indicator(
        "lowest",
        "Lowest low",
        "Price",
        "price",
        lambda c, v: core.lowest(c.bars.low, _n(v)),
        (_length(20),),
        warm_up=_n,
    ),
    Indicator("range_position", "Position in range %", "Price", "number", _range_position),
    Indicator(
        "sma",
        "Simple average",
        "Trend",
        "price",
        lambda c, v: core.sma(c.bars.close, _n(v)),
        (_length(50),),
        warm_up=_n,
    ),
    Indicator(
        "ema",
        "Exponential average",
        "Trend",
        "price",
        lambda c, v: core.ema(c.bars.close, _n(v)),
        (_length(20),),
        warm_up=lambda v: 3 * _n(v),
    ),
    Indicator(
        "supertrend",
        "Supertrend line",
        "Trend",
        "price",
        lambda c, v: core.supertrend(c.bars, _n(v), v["factor"])[0],
        _SUPERTREND,
        warm_up=_wilder,
    ),
    Indicator(
        "adx",
        "ADX",
        "Trend",
        "number",
        lambda c, v: core.directional(c.bars, _n(v))[0],
        (_length(14, 50),),
        warm_up=lambda v: 10 * _n(v),
    ),
    Indicator(
        "plus_di",
        "+DI",
        "Trend",
        "number",
        lambda c, v: core.directional(c.bars, _n(v))[1],
        (_length(14, 100),),
        warm_up=_wilder,
    ),
    Indicator(
        "minus_di",
        "-DI",
        "Trend",
        "number",
        lambda c, v: core.directional(c.bars, _n(v))[2],
        (_length(14, 100),),
        warm_up=_wilder,
    ),
    Indicator(
        "cloud_top",
        "Ichimoku cloud top",
        "Trend",
        "price",
        lambda c, v: core.cloud(c.bars, _n(v, "conversion"), _n(v, "base"), _n(v, "span"))[0],
        _CLOUD,
        warm_up=_cloud_warm_up,
    ),
    Indicator(
        "cloud_bottom",
        "Ichimoku cloud bottom",
        "Trend",
        "price",
        lambda c, v: core.cloud(c.bars, _n(v, "conversion"), _n(v, "base"), _n(v, "span"))[1],
        _CLOUD,
        warm_up=_cloud_warm_up,
    ),
    Indicator(
        "rsi",
        "RSI",
        "Momentum",
        "number",
        lambda c, v: core.rsi(c.bars.close, _n(v)),
        (_length(14, 100),),
        warm_up=_wilder,
    ),
    Indicator(
        "macd",
        "MACD line",
        "Momentum",
        "price",
        lambda c, v: _macd(c, v, 0),
        _MACD,
        warm_up=_macd_warm_up,
    ),
    Indicator(
        "macd_signal",
        "MACD signal",
        "Momentum",
        "price",
        lambda c, v: _macd(c, v, 1),
        _MACD,
        warm_up=_macd_warm_up,
    ),
    Indicator(
        "macd_histogram",
        "MACD histogram",
        "Momentum",
        "price",
        lambda c, v: _macd(c, v, 2),
        _MACD,
        warm_up=_macd_warm_up,
    ),
    Indicator(
        "stochastic_k",
        "Stochastic %K",
        "Momentum",
        "number",
        lambda c, v: core.stochastic(c.bars, _n(v), _n(v, "k"), _n(v, "d"))[0],
        _STOCHASTIC,
        warm_up=_stochastic_warm_up,
    ),
    Indicator(
        "stochastic_d",
        "Stochastic %D",
        "Momentum",
        "number",
        lambda c, v: core.stochastic(c.bars, _n(v), _n(v, "k"), _n(v, "d"))[1],
        _STOCHASTIC,
        warm_up=_stochastic_warm_up,
    ),
    Indicator(
        "strength",
        "Change % above Nifty's",
        "Momentum",
        "number",
        _strength,
        (_length(20, label="Over days"),),
        timeframes=_DAY,
        warm_up=_plus_one,
    ),
    Indicator(
        "momentum",
        "Steady momentum, 6 and 12 months",
        "Momentum",
        "number",
        lambda c, _: scores.steady_momentum(c.bars),
        timeframes=_DAY,
        warm_up=_always(_MOMENTUM_BARS),
    ),
    Indicator(
        "atr",
        "ATR",
        "Volatility",
        "price",
        lambda c, v: core.atr(c.bars, _n(v)),
        (_length(14, 100),),
        warm_up=_wilder,
    ),
    Indicator(
        "atr_percent",
        "ATR as % of price",
        "Volatility",
        "number",
        lambda c, v: 100 * core.atr(c.bars, _n(v)) / c.bars.close,
        (_length(14, 100),),
        warm_up=_wilder,
    ),
    Indicator(
        "volatility",
        "Volatility, % a year",
        "Volatility",
        "number",
        lambda c, v: scores.yearly_volatility(c.bars, _n(v)),
        (_length(250, label="Over days"),),
        timeframes=_DAY,
        warm_up=_plus_one,
    ),
    Indicator(
        "band_upper",
        "Bollinger upper",
        "Volatility",
        "price",
        lambda c, v: _bands(c, v)[1],
        _BANDS,
        warm_up=_n,
    ),
    Indicator(
        "band_lower",
        "Bollinger lower",
        "Volatility",
        "price",
        lambda c, v: _bands(c, v)[2],
        _BANDS,
        warm_up=_n,
    ),
    Indicator(
        "band_width",
        "Bollinger width %",
        "Volatility",
        "number",
        _band_width,
        _BANDS,
        warm_up=_n,
    ),
    Indicator(
        "squeeze",
        "Bollinger squeeze is on",
        "Volatility",
        "yes/no",
        _squeeze,
        (_length(20),),
        warm_up=_n,
    ),
    Indicator(
        "narrowest",
        "Narrowest range of the last",
        "Volatility",
        "yes/no",
        _narrowest,
        (_length(7, 50, "Bars"),),
        warm_up=_n,
    ),
    Indicator("volume", "Volume", "Volume", "volume", lambda c, _: c.bars.volume),
    Indicator(
        "volume_average",
        "Average volume",
        "Volume",
        "volume",
        lambda c, v: core.sma(c.bars.volume, _n(v)),
        (_length(20),),
        warm_up=_n,
    ),
    Indicator(
        "volume_ratio",
        "Volume, times its average",
        "Volume",
        "number",
        _vs_average,
        (_length(20),),
        warm_up=_plus_one,
    ),
    Indicator(
        "turnover",
        "Turnover (rupees)",
        "Volume",
        "rupees",
        lambda c, _: c.bars.volume * c.bars.close,
    ),
    Indicator(
        "turnover_average",
        "Average turnover (rupees)",
        "Volume",
        "rupees",
        lambda c, v: core.sma(c.bars.volume * c.bars.close, _n(v)),
        (_length(20),),
        warm_up=_n,
    ),
    Indicator(
        "vwap", "VWAP", "Intraday", "price", lambda c, _: core.vwap(c.bars), timeframes=INTRADAY
    ),
    Indicator(
        "opening_high",
        "Opening range high",
        "Intraday",
        "price",
        lambda c, v: _opening(c, v, 0),
        _OPENING,
        timeframes=frozenset({"3m", "15m"}),
    ),
    Indicator(
        "opening_low",
        "Opening range low",
        "Intraday",
        "price",
        lambda c, v: _opening(c, v, 1),
        _OPENING,
        timeframes=frozenset({"3m", "15m"}),
    ),
    Indicator(
        "bullish_engulfing",
        "Bullish engulfing",
        "Patterns",
        "yes/no",
        lambda c, _: _engulfing(c, True),
        warm_up=lambda _: 2,
    ),
    Indicator(
        "bearish_engulfing",
        "Bearish engulfing",
        "Patterns",
        "yes/no",
        lambda c, _: _engulfing(c, False),
        warm_up=lambda _: 2,
    ),
    Indicator("hammer", "Hammer", "Patterns", "yes/no", _hammer),
    Indicator("doji", "Doji", "Patterns", "yes/no", _doji),
    Indicator("inside_bar", "Inside bar", "Patterns", "yes/no", _inside, warm_up=lambda _: 2),
    *(
        Indicator(
            f"{name}_score",
            f"{label} score, 0 to 100",
            "Scores against other shares",
            "number",
            _score(name),
            timeframes=_DAY,
            warm_up=_always(bars),
            needs_company=name != "momentum",
        )
        for name, label, bars in (
            ("overall", "Overall", _MOMENTUM_BARS),
            ("quality", "Quality", 20),
            ("value", "Value", 20),
            ("growth", "Growth", 20),
            ("momentum", "Momentum", _MOMENTUM_BARS),
        )
    ),
    *(
        Indicator(
            figure.key,
            figure.label,
            figure.group,
            figure.unit,
            _figure(figure.key),
            timeframes=_DAY,
            needs_company=True,
        )
        for figure in FIGURES
    ),
]
INDICATORS = {item.key: item for item in _LIST}


def compute(ctx: Context, key: str, params: Values) -> Floats:
    """Calculate an indicator, blanking values that have too little history behind them."""
    indicator = INDICATORS[key]
    values = np.array(indicator.compute(ctx, params))
    values[: indicator.warm_up(params) - 1] = np.nan
    values[ctx.bars.day == NEVER] = np.nan
    return values
