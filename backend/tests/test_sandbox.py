"""Strategy code: what may run, what it can see, and that its indicators are right."""

import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import talib

from trading.indicators import core
from trading.indicators.bars import Bars as Columns
from trading.lab.bars import Bars
from trading.sandbox import lab
from trading.sandbox.check import BadCode, check
from trading.sandbox.client import Sandbox, StrategyFailed

HEAD = "from lab import ta, Int, Float, Bool, Choice, Signals\n"
CROSS = (
    HEAD
    + """
inputs = {"fast": Int(5, 2, 50), "slow": Int(20, 5, 200), "on": Bool(True)}

def strategy(bars, p):
    fast, slow = ta.ema(bars.close, p.fast), ta.ema(bars.close, p.slow)
    return ta.hold(long_entry=ta.crossover(fast, slow), long_exit=ta.crossunder(fast, slow))
"""
)


def some_bars(count: int = 800, minutes: int = 5, is_india: bool = True, seed: int = 1) -> Bars:
    """A random walk on real trading times."""
    rng = np.random.default_rng(seed)
    close = 1000 * np.exp(np.cumsum(rng.normal(0, 0.002, count)))
    before = np.r_[1000, close[:-1]]
    spread = np.abs(rng.normal(0, 0.001, (2, count)))
    day_length = 375 // minutes if is_india else 1440 // minutes
    day, part = np.divmod(np.arange(count), day_length)
    starts = (20_800 + day) * 1440 + part * minutes + (225 if is_india else 0)
    return Bars(
        is_india,
        starts,
        starts + minutes,
        before,
        np.maximum(before, close) * (1 + spread[0]),
        np.minimum(before, close) * (1 - spread[1]),
        close,
        rng.integers(1, 1000, count).astype(float),
    )


def test_a_strategy_runs(socket_path: str) -> None:
    bars = some_bars()
    with Sandbox(socket_path) as box:
        inputs = box.load(CROSS)
        assert [(item["name"], item["default"]) for item in inputs] == [
            ("fast", 5),
            ("slow", 20),
            ("on", True),
        ]
        box.prices(bars)
        first = box.run({})
        assert set(first.position.tolist()) == {0, 1}
        assert box.run({}).same(first, len(bars))
        assert not box.run({"fast": 9}).same(first, len(bars))
        # The same prices with the end missing give the same answers.
        assert box.run({}, bars=300).same(first, 300)


@pytest.mark.parametrize(
    ("line", "words"),
    [
        ("import os", "os cannot be used"),
        ("from subprocess import run", "subprocess cannot be used"),
        ("x = open('/etc/passwd')", "open cannot be used"),
        ("x = ().__class__", "__class__ cannot be used"),
        ("x = eval('1')", "eval cannot be used"),
        ("import pandas as pd\nx = pd.read_csv('a')", "read_csv cannot be used"),
        ("def f(:", "not valid Python in line"),
    ],
)
def test_code_that_does_not_belong_is_refused(line: str, words: str) -> None:
    with pytest.raises(BadCode, match=words):
        check(f"{HEAD}{line}\ninputs = {{}}\ndef strategy(bars, p):\n    return bars.close * 0\n")


@pytest.mark.parametrize(
    ("body", "words"),
    [
        ("return bars.close / 0 + missing", "Line 5: NameError"),
        ("return [1, 2]", r"position has \(2,\) values for 800 bars"),
        ("return bars.close", "position can only be 1, 0 or -1"),
        ("return None", "returned nothing"),
        ("return [0] * 10**10", "too much memory"),
        ("while True: pass", "longer than 2 seconds"),
    ],
)
def test_mistakes_are_explained(socket_path: str, body: str, words: str) -> None:
    code = f"{HEAD}inputs = {{}}\n\ndef strategy(bars, p):\n    {body}\n"
    with Sandbox(socket_path) as box:
        box.load(code)
        box.prices(some_bars())
        with pytest.raises(StrategyFailed, match=words):
            box.run({}, seconds=2 if "while" in body else 30)


def test_waiting_entries_come_through_and_are_compared(socket_path: str) -> None:
    body = "return Signals(bars.close * 0, stop=bars.low, long_at=HERE, short_at=-bars.low)"
    code = f"{HEAD}inputs = {{}}\n\ndef strategy(bars, p):\n    {body}\n"
    bars = some_bars()
    with Sandbox(socket_path) as box:
        box.prices(bars)
        box.load(code.replace("HERE", "bars.high"))
        whole = box.run({})
        assert whole.orders["long_at"].tolist() == bars.high.tolist()
        assert np.isnan(whole.orders["short_at"]).all()  # not a price
        assert box.run({}, bars=300).same(whole, 300)
        # An order that knows the next bar is noticed, although the position never changes.
        box.load(code.replace("HERE", "bars.high.shift(-1)"))
        assert not box.run({}, bars=300).same(box.run({}), 300)


def test_the_sandbox_checks_the_code_itself(socket_path: str) -> None:
    code = HEAD + "import pandas as pd\ninputs = {}\ndef strategy(bars, p):\n    pd.io.common.os\n"
    with Sandbox(socket_path) as box, pytest.raises(StrategyFailed, match="cannot be used"):
        box.load(code)


def test_a_stuck_job_is_ended(socket_path: str) -> None:
    code = HEAD + "inputs = {}\ndef strategy(bars, p):\n    while True: pass\n"

    def running() -> int:
        found = 0
        for item in Path("/proc").glob("[0-9]*/cmdline"):
            try:
                found += b"trading.sandbox.child" in item.read_bytes()
            except OSError:
                continue
        return found

    before = running()
    with Sandbox(socket_path) as box:
        box.load(code)
        box.prices(some_bars())
        with pytest.raises(StrategyFailed, match="longer than 1 seconds"):
            box.run({}, seconds=1)
    end = time.monotonic() + 5
    while running() > before and time.monotonic() < end:
        time.sleep(0.05)
    assert running() <= before


# The indicators


@pytest.fixture(scope="module")
def prices() -> tuple[lab.Bars, Columns]:
    bars = some_bars(1500)
    names = ("open", "high", "low", "close", "volume")
    mine = lab.Bars(bars.starts, bars.ends, {n: getattr(bars, n) for n in names}, is_india=True)
    columns = Columns(
        np.array([len(bars)]),
        bars.days[:, None],
        bars.starts[:, None] * 60,
        bars.ends[:, None] * 60,
        *(getattr(bars, n)[:, None] for n in names),
    )
    return mine, columns


def close(mine: pd.Series, theirs: object, tolerance: float = 1e-7) -> None:
    np.testing.assert_allclose(np.asarray(mine), np.asarray(theirs).reshape(-1), rtol=tolerance)


def test_indicators_agree_with_the_scanners(prices: tuple[lab.Bars, Columns]) -> None:
    bars, wide = prices
    close(lab.ema(bars.close, 21), core.ema(wide.close, 21))
    close(lab.rma(bars.close, 14), core.rma(wide.close, 14))
    close(lab.sma(bars.close, 20), core.sma(wide.close, 20))
    close(lab.stdev(bars.close, 20), core.stdev(wide.close, 20), 1e-5)
    close(lab.rsi(bars.close, 14), core.rsi(wide.close, 14))
    close(lab.atr(bars, 14), core.atr(wide, 14))
    close(lab.vwap(bars), core.vwap(wide))
    for mine, theirs in zip(lab.supertrend(bars, 3, 10), core.supertrend(wide, 10, 3), strict=True):
        close(mine, theirs)
    for mine, theirs in zip(lab.adx(bars, 14), core.directional(wide, 14), strict=True):
        close(mine, theirs)
    for mine, theirs in zip(
        lab.stoch(bars, 14, 3, 3), core.stochastic(wide, 14, 3, 3), strict=True
    ):
        close(mine, theirs, 1e-6)
    line, signal, _ = lab.macd(bars.close)
    for mine, theirs in zip((line, signal), core.macd(wide.close, 12, 26, 9), strict=True):
        close(mine, theirs, 1e-5)


def test_indicators_agree_with_talib(prices: tuple[lab.Bars, Columns]) -> None:
    bars, _ = prices
    high, low, last = (getattr(bars, n).to_numpy() for n in ("high", "low", "close"))
    close(lab.wma(bars.close, 9), talib.WMA(last, 9))
    close(lab.dema(bars.close, 9), talib.DEMA(last, 9))
    close(lab.tema(bars.close, 9), talib.TEMA(last, 9))
    close(lab.cci(bars.hlc3, 20), talib.CCI(high, low, last, 20), 1e-6)
    close(lab.williams_r(bars, 14), talib.WILLR(high, low, last, 14), 1e-6)
    close(lab.mfi(bars, 14), talib.MFI(high, low, last, bars.volume.to_numpy(), 14), 1e-6)
    close(lab.roc(bars.close, 10), talib.ROC(last, 10), 1e-6)
    middle, upper, lower = lab.bollinger(bars.close, 20, 2)
    for mine, theirs in zip((upper, middle, lower), talib.BBANDS(last, 20, 2, 2), strict=True):
        close(mine, theirs, 1e-6)


def test_nothing_uses_a_later_bar() -> None:
    whole = some_bars(1200)
    names = ("open", "high", "low", "close", "volume")

    def everything(count: int) -> pd.DataFrame:
        cut = whole.part(0, count)
        b = lab.Bars(cut.starts, cut.ends, {n: getattr(cut, n) for n in names}, is_india=True)
        t = lab.ta
        hour, day = b.higher("1h"), b.higher("1d")
        found = {
            "hma": t.hma(b.close, 9), "linreg": t.linreg(b.close, 14), "vwma":
            t.vwma(b.close, b.volume, 9), "psar": t.psar(b), "obv": t.obv(b),
            "high": t.pivothigh(b.high, 5, 5), "low": t.pivotlow(b.low, 5, 5),
            "cloud": t.ichimoku(b)[2], "keltner": t.keltner(b)[1], "stoch": t.stoch_rsi(b.close)[0],
            "since": t.barssince(t.crossover(b.close, t.sma(b.close, 20))),
            "when": t.valuewhen(b.new_day, b.open, 1), "rising": t.rising(b.close, 3) * 1.0,
            "hour": hour.align(t.ema(hour.close, 5)), "day": day.align(day.high),
        }  # fmt: skip
        return pd.DataFrame({name: np.asarray(item) for name, item in found.items()})

    full = everything(1200)
    for count in (400, 601, 975):
        pd.testing.assert_frame_equal(everything(count), full.iloc[:count], check_exact=False)


def test_longer_bars_count_once_they_have_ended() -> None:
    bars = some_bars(150, minutes=5)  # two days
    names = ("open", "high", "low", "close", "volume")
    base = lab.Bars(bars.starts, bars.ends, {n: getattr(bars, n) for n in names}, is_india=True)
    hour = base.higher("1h")
    assert len(hour) == 14  # six whole hours and a quarter, twice
    seen = hour.align(hour.close)
    # At 10:10 to 10:15 the first hour ends. The bar before does not know it yet.
    assert np.isnan(seen.iloc[10])
    assert seen.iloc[11] == bars.close[11]
    # The last quarter of an hour ends with the day.
    assert seen.iloc[74] == bars.close[74]
    day = base.higher("1d")
    known = day.align(day.high)
    assert np.isnan(known.iloc[73])
    assert known.iloc[74] == known.iloc[100] == bars.high[:75].max()


def test_hold_follows_entries_and_exits() -> None:
    yes = [0, 1, 0, 0, 0, 1, 0]
    no = [0, 0, 0, 1, 0, 1, 0]
    short = [0, 0, 0, 0, 1, 0, 0]
    assert lab.hold(yes, no).tolist() == [0, 1, 1, 0, 0, 1, 1]
    assert lab.hold(yes, no, short).tolist() == [0, 1, 1, 0, -1, 1, 1]
