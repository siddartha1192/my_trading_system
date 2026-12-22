"""Strategies to start from. They also show how the code is written."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Example:
    key: str
    name: str
    about: str
    code: str


EXAMPLES = (
    Example(
        "ema_cross",
        "Moving average crossover",
        "Long while a fast average is above a slow one, short while it is below, with an ATR stop.",
        """from lab import Float, Int, Signals, ta

inputs = {
    "fast": Int(9, 3, 50, 1, "Fast EMA"),
    "slow": Int(21, 10, 200, 1, "Slow EMA"),
    "stop_atr": Float(3.0, 0.5, 8.0, 0.5, "Stop, in ATRs"),
}


def strategy(bars, p):
    fast = ta.ema(bars.close, p.fast)
    slow = ta.ema(bars.close, p.slow)
    position = ta.hold(
        long_entry=ta.crossover(fast, slow),
        short_entry=ta.crossunder(fast, slow),
    )
    return Signals(position, stop_distance=p.stop_atr * ta.atr(bars, 14))
""",
    ),
    Example(
        "supertrend",
        "Supertrend with a trend filter",
        "Follows Supertrend, but only on the side of a long moving average.",
        """from lab import Float, Int, ta

inputs = {
    "length": Int(10, 5, 30, 1, "ATR length"),
    "factor": Float(3.0, 1.0, 6.0, 0.25, "Factor"),
    "trend": Int(200, 50, 400, 10, "Trend EMA"),
}


def strategy(bars, p):
    _, side = ta.supertrend(bars, p.factor, p.length)
    trend = ta.ema(bars.close, p.trend)
    rising, falling = side == 1, side == -1
    return ta.hold(
        long_entry=rising & ~rising.shift(1, fill_value=False) & (bars.close > trend),
        long_exit=falling,
        short_entry=falling & ~falling.shift(1, fill_value=False) & (bars.close < trend),
        short_exit=rising,
    )
""",
    ),
    Example(
        "rsi_dip",
        "Buy the dip in an uptrend",
        "Buys when RSI is low while the price is above its long average. Sells when RSI recovers.",
        """from lab import Float, Int, Signals, ta

inputs = {
    "length": Int(14, 2, 30, 1, "RSI length"),
    "low": Int(30, 10, 45, 1, "Buy below"),
    "high": Int(55, 45, 85, 1, "Sell above"),
    "trend": Int(200, 50, 400, 10, "Trend average"),
    "stop_pct": Float(4.0, 0.5, 15.0, 0.5, "Stop, %"),
}


def strategy(bars, p):
    rsi = ta.rsi(bars.close, p.length)
    uptrend = bars.close > ta.sma(bars.close, p.trend)
    position = ta.hold(
        long_entry=ta.crossunder(rsi, p.low) & uptrend,
        long_exit=ta.crossover(rsi, p.high),
    )
    return Signals(position, stop_distance=bars.close * p.stop_pct / 100)
""",
    ),
    Example(
        "opening_range",
        "Opening range breakout",
        "Trades the break of the first minutes of the day. Set a daily closing time in the test.",
        """from lab import Float, Int, Signals, ta

inputs = {
    "minutes": Int(15, 5, 90, 5, "Opening range, minutes"),
    "last_entry": Int(840, 600, 915, 15, "No entries after, minutes from midnight"),
    "reward": Float(2.0, 0.5, 6.0, 0.25, "Target, times the range"),
}


def strategy(bars, p):
    day = bars.day
    since_open = bars.minute - bars.minute.groupby(day).transform("first")
    opening = since_open < p.minutes
    # Known only once the opening range is over, so it is blank until then.
    high = bars.high.where(opening).groupby(day).cummax().groupby(day).ffill().where(~opening)
    low = bars.low.where(opening).groupby(day).cummin().groupby(day).ffill().where(~opening)
    in_time = bars.minute < p.last_entry
    position = ta.hold(
        long_entry=ta.crossover(bars.close, high) & in_time,
        long_exit=bars.new_day,
        short_entry=ta.crossunder(bars.close, low) & in_time,
        short_exit=bars.new_day,
    )
    return Signals(
        position,
        stop=low.where(position == 1, high),
        target_distance=p.reward * (high - low),
    )
""",
    ),
)
