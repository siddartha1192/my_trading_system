import json

import numpy as np
import pytest

from tests.conftest import FIXTURES
from trading.fundamentals.figures import KEYS
from trading.indicators import core
from trading.indicators.bars import NEVER, Bars, Rows
from trading.indicators.catalog import INDICATORS, Context, compute
from trading.indicators.company import Companies, CompanyHistory, SourceHistory


def make_bars(columns: list[list[tuple[float, ...]]], limit: int = 1000) -> Bars:
    """Build daily bars from (open, high, low, close, volume) lists, one per share."""
    flat = [(c, d, *bar) for c, bars in enumerate(columns) for d, bar in enumerate(bars)]
    table = np.array(flat, dtype=np.float64).T
    column, day = table[0].astype(np.int64), table[1].astype(np.int64)
    rows = Rows(column, day, day * 86400, day * 86400 + 1, *table[2:])
    return rows.to_bars(len(columns), limit)


def random_bars(lengths: list[int], seed: int = 3) -> list[list[tuple[float, ...]]]:
    rng = np.random.default_rng(seed)
    columns = []
    for length in lengths:
        close = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, length)))
        opened = close * np.exp(rng.normal(0, 0.008, length))
        high = np.maximum(opened, close) * (1 + abs(rng.normal(0, 0.006, length)))
        low = np.minimum(opened, close) * (1 - abs(rng.normal(0, 0.006, length)))
        volume = rng.integers(1000, 100_000, length).astype(float)
        table = zip(opened, high, low, close, volume, strict=True)
        columns.append([tuple(float(value) for value in row) for row in table])
    return columns


def defaults(key: str) -> dict[str, float]:
    return {param.key: param.default for param in INDICATORS[key].params}


REFERENCE = json.loads((FIXTURES / "talib.json").read_text())


@pytest.mark.parametrize("key", REFERENCE["expected"])
def test_values_match_ta_lib(key: str) -> None:
    names = ("open", "high", "low", "close", "volume")
    bars = make_bars([list(zip(*(REFERENCE[name] for name in names), strict=True))])
    expected = REFERENCE["expected"][key]
    values = compute(Context(bars, None), key, defaults(key) | expected["params"])
    assert values[-3:, 0] == pytest.approx(expected["last"], rel=1e-6)


# These compare shares with each other, or need figures of the companies.
WIDE = [key for key, item in INDICATORS.items() if item.needs_company or key.endswith("_score")]


@pytest.mark.parametrize("key", [key for key in INDICATORS if key not in WIDE])
def test_no_indicator_uses_the_future(key: str) -> None:
    """The value on a day must not change when later days are added."""
    whole = random_bars([400, 400])
    cut = [whole[0][:330], whole[1][:290]]
    results = []
    for columns in (whole, cut):
        bars = make_bars(columns)
        results.append(compute(Context(bars, make_bars([whole[1]])), key, defaults(key)))
    full, partial = results
    for column, size in enumerate((330, 290)):
        np.testing.assert_allclose(
            partial[:size, column], full[:size, column], rtol=1e-9, equal_nan=True
        )
        assert np.isnan(partial[size:, column]).all()
    if key not in ("opening_high", "opening_low"):  # these need bars within a day
        assert not np.isnan(full[-1]).any()


def known_until(last: int, shares: int) -> CompanyHistory:
    """Figures that change every 40 days, as they looked on day `last`."""
    rng = np.random.default_rng(5)
    column = np.repeat(np.arange(shares), 10)
    seen = np.tile(np.arange(10) * 40, shares)
    values = {key: rng.uniform(1, 50, len(seen)) for key in KEYS}
    values["is_financial"] = np.zeros(len(seen))
    keep = seen <= last
    return CompanyHistory(
        [
            SourceHistory(
                column[keep],
                seen[keep],
                np.minimum(seen + 39, last)[keep],
                {key: row[keep] for key, row in values.items()},
            )
        ]
    )


@pytest.mark.parametrize("key", WIDE)
def test_nothing_that_compares_shares_uses_the_future(key: str) -> None:
    whole = [[(*bar[:4], bar[4] * 1000) for bar in share] for share in random_bars([400] * 12)]
    results = []
    for size in (400, 330):
        bars = make_bars([share[:size] for share in whole])
        companies = Companies(known_until(size - 1, 12), bars.day)
        context = Context(bars, None, companies, np.ones(12, dtype=np.bool_))
        results.append(compute(context, key, defaults(key)))
    full, partial = results
    np.testing.assert_allclose(partial, full[:330], rtol=1e-9, equal_nan=True)
    assert not np.isnan(full[-1]).any()


def test_too_little_history_gives_no_value() -> None:
    bars = make_bars(random_bars([69, 70]))
    values = compute(Context(bars, None), "rsi", {"length": 14})
    assert np.isnan(values[:, 0]).all()
    assert np.flatnonzero(~np.isnan(values[:, 1])).tolist() == [69]


def test_vwap_and_opening_range_start_again_each_day() -> None:
    open_second = 9 * 3600 + 15 * 60
    start = np.array([d * 86400 - 19800 + open_second + 900 * i for d in (1, 2) for i in range(3)])
    prices = np.array([10.0, 13, 12, 20, 22, 25])
    rows = Rows(
        np.zeros(6, dtype=np.int64),
        np.array([1, 1, 1, 2, 2, 2]),
        start,
        start + 900,
        prices,
        prices + 1,
        prices - 1,
        prices,
        np.array([1.0, 1, 2, 1, 3, 0]),
    )
    bars = rows.to_bars(1, 100)
    assert core.vwap(bars)[:, 0] == pytest.approx([10, 11.5, 11.75, 20, 21.5, 21.5])
    high, low = core.opening_range(bars, 15, open_second)
    np.testing.assert_array_equal(high[:, 0], [np.nan, 11, 11, np.nan, 21, 21])
    np.testing.assert_array_equal(low[:, 0], [np.nan, 9, 9, np.nan, 19, 19])


def test_patterns() -> None:
    quiet = (10.0, 10.5, 9.5, 10.2, 1.0)

    def last(key: str, *bars: tuple[float, ...]) -> float:
        found = compute(Context(make_bars([[quiet, *bars]]), None), key, defaults(key))
        return float(found[-1, 0])

    down, up = (11.0, 11.2, 9.9, 10.0, 1.0), (9.8, 11.6, 9.7, 11.5, 1.0)
    assert last("bullish_engulfing", down, up) == 1
    assert last("bearish_engulfing", down, up) == 0
    assert last("hammer", (10.0, 10.12, 9.0, 10.1, 1.0)) == 1
    assert last("doji", (10.0, 10.5, 9.5, 10.05, 1.0)) == 1
    assert last("doji", (10.0, 10.0, 10.0, 10.0, 1.0)) == 0
    assert last("inside_bar", (10.0, 10.4, 9.6, 10.1, 1.0)) == 1


def test_prices_before_a_split_are_ignored() -> None:
    bars = [(100.0, 101.0, 99.0, 100.0, 1.0)] * 3 + [(50.0, 51.0, 49.0, 50.0, 1.0)] * 2
    table = np.array(bars).T
    day = np.arange(5)
    rows = Rows(np.zeros(5, dtype=np.int64), day, day, day, *table).after_price_breaks()
    assert rows.day.tolist() == [3, 4]


def test_shorter_columns_are_padded() -> None:
    bars = make_bars(random_bars([5, 3]), limit=4)
    assert bars.count.tolist() == [4, 3]
    assert bars.day[:, 0].tolist() == [1, 2, 3, 4]
    assert bars.day[3, 1] == NEVER
    assert np.isnan(bars.close[3, 1])
    assert bars.last(bars.day).tolist() == [4, 2]
