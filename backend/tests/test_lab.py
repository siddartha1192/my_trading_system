"""Tests of strategies written in code: the simulation, the reports and the search."""

import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from typing import Any

import numpy as np
import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from tests.lab_market import (
    CROSS,
    FROM_THE_FUTURE,
    NOW,
    Exchange,
    add_bitcoin,
    add_share,
    bitcoin_test,
)
from tests.test_sandbox import some_bars
from trading.lab.bars import Bars, date_of
from trading.lab.engine import Outcome, simulate
from trading.lab.market import Costs, Instruments, cannot_trade, look_up
from trading.lab.models import LabCandles, LabRun, LabStrategy, LabVersion
from trading.lab.prices import BarStore
from trading.lab.search import axes
from trading.lab.service import LabWorker
from trading.lab.settings import SearchSettings, TestSettings, fit_values
from trading.sandbox.client import Sandbox, Wishes

SHARE = Instruments(
    1, "SBIN", "fyers", "NSE:SBIN-EQ", True, "INR", True, "shares", 1.0, "shares",
    Costs(0.002, 0.0015), Costs(0.0003, 0.0005, 0.0003, 20),
)  # fmt: skip
PERPETUAL = Instruments(
    2, "BTCUSD", "delta", "BTCUSD", False, "USD", False, "perpetual", 0.001, "contracts",
    Costs(0.00059, 0.00059), Costs(0.00059, 0.00059), 0.1,
)  # fmt: skip


def settings(**more: Any) -> TestSettings:
    given = {
        "instrument_id": 1, "timeframe": "5m", "trade_as": "shares", "first": "2026-01-01",
        "last": "2026-12-01", "capital": 100_000, "slippage_pct": 0.05, **more,
    }  # fmt: skip
    return TestSettings.model_validate(given)


def wishes(position: Any, **levels: Any) -> Wishes:
    entry = levels.pop("entry", None)
    arrays = {"position": np.asarray(position, dtype=np.int8)} | {
        name: np.asarray(values, dtype=float) for name, values in levels.items()
    }
    if entry is not None:
        arrays["entry"] = np.asarray(entry, dtype=np.int8)
    return Wishes(arrays, len(position))


def by_hand(
    bars: Bars, want: Wishes, item: Instruments, test: TestSettings
) -> list[tuple[Any, ...]]:
    """The same rules once more, one bar at a time. Slow, and written without looking."""
    money, trades = test.capital, []
    trade: dict[str, Any] | None = None
    seen, count = 0, len(bars)
    slip = test.slippage_pct / 100

    def level(name: str, i: int) -> float | None:
        if name not in want.levels or np.isnan(want.levels[name][i]):
            return None
        return float(want.levels[name][i])

    def order(name: str, i: int) -> float | None:
        if name not in want.orders or np.isnan(want.orders[name][i]):
            return None
        return float(want.orders[name][i])

    def leave(i: int, price: float, reason: str) -> None:
        nonlocal trade, money
        assert trade is not None
        side, units, paid = trade["side"], trade["units"], trade["price"]
        same = bars.days[i] == bars.days[trade["bar"]]
        cost = item.day_costs if same else item.costs
        in_, out = paid * (1 + side * slip), price * (1 - side * slip)
        net = side * (out - in_) * units - cost.of(in_ * units, side) - cost.of(out * units, -side)
        money += net
        trades.append((side, trade["bar"], i, paid, price, reason, round(net, 6)))
        trade = None

    for i in range(1, count):
        side = int(want.position[i - 1])
        if test.direction == "long":
            side = max(side, 0)
        if test.direction == "short":
            side = min(side, 0)
        last_of_day = i == count - 1 or bars.days[i + 1] != bars.days[i]
        minute = int(bars.local[i] % 1440)
        late = test.close_at is not None and minute >= test.close_at
        opened = float(bars.open[i])
        if date_of(bars.days[i]) < test.first:
            seen = side
            continue
        if trade is not None:
            if side != trade["side"]:
                leave(i, opened, "signal")
            elif late:
                leave(i, opened, "day_end")
        again = want.entry is not None and bool(want.entry[i - 1])
        waits = side == 0
        if trade is None and side != 0 and (side != seen or again) and not late:
            lots = np.floor(money * test.size / 100 / (opened * item.lot) + 1e-9)
            if lots * item.lot * opened * item.margin > money:
                lots = 0
            if lots > 0:
                trade = {
                    "side": side, "bar": i, "units": lots * item.lot, "price": opened,
                    "best": opened, "from": i - 1,
                }  # fmt: skip
        seen = side
        high, low, close = float(bars.high[i]), float(bars.low[i]), float(bars.close[i])
        if waits:
            # Walk along the bar: first to the end that is nearer to the open.
            path = [opened, low, high, close]
            if high - opened < opened - low:
                path = [opened, high, low, close]
            for step, at in enumerate(path):
                up, down = order("long_at", i - 1), order("short_at", i - 1)
                way = 0
                if up is not None and at >= up and test.direction != "short":
                    way, fill = 1, max(up, opened)
                elif down is not None and at <= down and test.direction != "long":
                    way, fill = -1, min(down, opened)
                if way == 0:
                    continue
                seen = way
                if not late:
                    lots = np.floor(money * test.size / 100 / (fill * item.lot) + 1e-9)
                    if lots > 0 and lots * item.lot * fill * item.margin <= money:
                        trade = {
                            "side": way, "bar": i, "units": lots * item.lot, "price": fill,
                            "best": fill, "from": i - 1,
                        }  # fmt: skip
                        after = [fill, *path[step:]]
                        high, low, opened = max(after), min(after), fill
                break
        if trade is None:
            continue
        side, begun = trade["side"], trade["from"]
        stops, trailing = [], None
        if (at := level("stop", i - 1)) is not None:
            stops.append(at)
        if (far := level("stop_distance", begun)) is not None:
            stops.append(trade["price"] - side * far)
        if (far := level("trail_distance", begun)) is not None:
            trailing = trade["best"] - side * far
            stops.append(trailing)
        targets = []
        if (at := level("target", i - 1)) is not None:
            targets.append(at)
        if (far := level("target_distance", begun)) is not None:
            targets.append(trade["price"] + side * far)
        worst, best = (low, high) if side > 0 else (high, low)
        if stops:
            stop = max(stops) if side > 0 else min(stops)
            if (worst - stop) * side <= 0:
                filled = min(stop, opened) if side > 0 else max(stop, opened)
                leave(i, filled, "trail" if stop == trailing else "stop")
                continue
        if targets:
            target = min(targets) if side > 0 else max(targets)
            if (best - target) * side >= 0:
                leave(i, max(target, opened) if side > 0 else min(target, opened), "target")
                continue
        trade["best"] = max(trade["best"], best) if side > 0 else min(trade["best"], best)
        if last_of_day and test.close_at is not None:
            leave(i, float(bars.close[i]), "day_end")
        elif i == count - 1:
            leave(i, float(bars.close[i]), "test_end")
    return trades


def rows(outcome: Outcome) -> list[tuple[Any, ...]]:
    return [
        (t.side, t.entered, t.exited, t.entry_price, t.exit_price, t.reason, round(t.net, 6))
        for t in outcome.trades
    ]


@pytest.mark.parametrize("seed", range(40))
def test_the_simulation_agrees_with_one_done_by_hand(seed: int) -> None:
    rng = np.random.default_rng(seed)
    is_india = seed % 3 != 0
    minutes = [5, 15, 60][seed % 3 if is_india else 1]
    bars = some_bars(700, minutes, is_india, seed)
    # Prices that jump between bars, as they do overnight
    jump = 1 + rng.normal(0, 0.002, len(bars)) * (rng.random(len(bars)) < 0.1)
    opened = bars.open * jump
    bars = Bars(
        is_india, bars.starts, bars.ends, opened, np.maximum(bars.high, opened),
        np.minimum(bars.low, opened), bars.close, bars.volume,
    )  # fmt: skip
    position = np.repeat(rng.integers(-1, 2, 700), rng.integers(1, 25, 700))[:700]
    levels: dict[str, Any] = {}
    near = bars.close * 0.004
    if seed % 2:
        levels["stop_distance"] = near * rng.uniform(0.5, 2, 700)
        levels["target_distance"] = near * rng.uniform(0.5, 3, 700)
    if seed % 5 == 0:
        levels["trail_distance"] = near
    if seed % 7 == 0:
        levels["stop"] = bars.close - position * near
        levels["target"] = bars.close + position * near * 2
        levels["stop"][rng.random(700) < 0.3] = np.nan
    if seed % 4 == 0:
        levels["entry"] = rng.random(700) < 0.1
    want = wishes(position, **levels)
    test = settings(
        direction=["both", "both", "long", "short"][seed % 4],
        close_at=915 if is_india and seed % 2 else None,
        trade_as="shares" if is_india else "perpetual",
        size=[100, 50, 80 if is_india else 300][seed % 3],
        # Every fifth starts two days after the first price
        first=date_of(bars.days[0] + (2 if seed % 5 == 0 else 0)),
        last="2030-01-01",
    )
    item = SHARE if is_india else PERPETUAL
    outcome = simulate(bars, want, item, test)
    expected = by_hand(bars, want, item, test)
    assert len(expected) > (0 if seed % 5 == 0 else 5)
    assert rows(outcome) == expected
    # The curve ends with the capital and everything that was made.
    total = test.capital + sum(trade.net for trade in outcome.trades)
    assert outcome.money[-1] == pytest.approx(total)
    assert outcome.daily.sum() == pytest.approx(total - test.capital)


@pytest.mark.parametrize("seed", range(40))
def test_waiting_entries_agree_with_ones_done_by_hand(seed: int) -> None:
    rng = np.random.default_rng(100 + seed)
    is_india = seed % 3 != 0
    bars = some_bars(900, [5, 15, 60][seed % 3 if is_india else 1], is_india, seed)
    jump = 1 + rng.normal(0, 0.003, len(bars)) * (rng.random(len(bars)) < 0.2)
    opened = bars.open * jump
    bars = replace(
        bars, open=opened, high=np.maximum(bars.high, opened), low=np.minimum(bars.low, opened)
    )
    near = bars.close * 0.002
    orders = {
        "long_at": bars.close + near * rng.uniform(0.1, 2, 900),
        "short_at": bars.close - near * rng.uniform(0.1, 2, 900),
    }
    for values in orders.values():
        values[rng.random(900) < 0.4] = np.nan
    direction = ["both", "both", "long", "short"][seed % 4]
    # Mostly it goes on wanting what an order entered, for a while. Sometimes it does not, and
    # sometimes it wants something without an order.
    position, left = np.zeros(900, dtype=np.int8), 0
    for i in range(1, 900):
        if left > 0:
            position[i], left = position[i - 1], left - 1
        elif position[i - 1] == 0:
            up = bars.high[i] >= orders["long_at"][i - 1]
            down = bars.low[i] <= orders["short_at"][i - 1]
            if (up or down) and rng.random() < 0.9:
                position[i], left = 1 if up else -1, int(rng.integers(0, 12))
            elif rng.random() < 0.05:
                position[i], left = rng.choice([-1, 1]), int(rng.integers(0, 12))
    levels: dict[str, Any] = {}
    if seed % 2:
        levels["stop_distance"] = near * rng.uniform(0.2, 3, 900)
        levels["target_distance"] = near * rng.uniform(0.2, 5, 900)
    if seed % 5 == 0:
        levels["trail_distance"] = near
    if seed % 7 == 0:
        levels["stop"] = np.where(position < 0, bars.close + near * 2, bars.close - near * 2)
    if seed % 6 == 0:
        levels["entry"] = rng.random(900) < 0.1
    want = wishes(position, **orders, **levels)
    test = settings(
        direction=direction,
        close_at=915 if is_india and seed % 2 else None,
        trade_as="shares" if is_india else "perpetual",
        first=date_of(bars.days[0] + (2 if seed % 5 == 0 else 0)),
        last="2030-01-01",
    )
    item = SHARE if is_india else PERPETUAL
    outcome = simulate(bars, want, item, test)
    expected = by_hand(bars, want, item, test)
    assert len(expected) > 5
    assert rows(outcome) == expected
    total = test.capital + sum(trade.net for trade in outcome.trades)
    assert outcome.money[-1] == pytest.approx(total)


def _one_order(second: tuple[float, float, float, float], **levels: Any) -> list[tuple[Any, ...]]:
    """A quiet bar at 100, the given one, and a quiet one where it ended."""
    bars = some_bars(3, 5, True)
    end = second[3]
    columns = np.array([(100, 100, 100, 100), second, (end, end, end, end)], dtype=float).T
    bars = replace(bars, open=columns[0], high=columns[1], low=columns[2], close=columns[3])
    found = simulate(bars, wishes([0, levels.pop("then", 1), 0], **levels), SHARE, settings())
    return [(t.side, t.entered, t.exited, t.entry_price, t.exit_price, t.reason)
            for t in found.trades]  # fmt: skip


def test_where_a_waiting_entry_is_filled() -> None:
    nan = float("nan")
    long = {"long_at": [102, nan, nan]}
    # At its price, and at the open if the market jumped past it
    assert _one_order((101, 104, 100, 103), **long) == [(1, 1, 2, 102, 103, "test_end")]
    assert _one_order((103, 104, 100, 103), **long) == [(1, 1, 2, 103, 103, "test_end")]
    assert _one_order((101, 101.9, 100, 101), **long, then=0) == []
    # The low came before the entry, so it does not reach the stop. In the next bar it did.
    stop = long | {"stop": [99, nan, nan]}
    assert _one_order((99.5, 105, 98, 104), **stop) == [(1, 1, 2, 102, 104, "test_end")]
    assert _one_order((101, 102.5, 98, 100), **stop) == [(1, 1, 1, 102, 99, "stop")]
    # A target in the same bar, and both in the same bar, where the stop counts
    target = stop | {"target": [104, nan, nan]}
    assert _one_order((101, 105, 100.5, 103), **target) == [(1, 1, 1, 102, 104, "target")]
    assert _one_order((103, 105, 98, 100), **target) == [(1, 1, 1, 103, 99, "stop")]
    # With both sides waiting, the first one that is reached ends the other.
    both = {"long_at": [102, nan, nan], "short_at": [98, nan, nan]}
    assert _one_order((101, 103, 97, 97), **both, then=1)[0][:4] == (1, 1, 2, 102)
    assert _one_order((99, 103, 97, 99), **both, then=-1)[0][:4] == (-1, 1, 2, 98)
    # Without the strategy's agreement the trade ends at the next open.
    assert _one_order((101, 104, 100, 103), **long, then=0) == [(1, 1, 2, 102, 103, "signal")]


def test_bars_are_built_like_tradingviews() -> None:
    whole = some_bars(750, minutes=1)  # two days of minutes
    minute = np.column_stack(
        [whole.starts, whole.open, whole.high, whole.low, whole.close, whole.volume]
    )
    hours = Bars.build(minute, 60, is_india=True)
    assert len(hours) == 14
    assert (hours.local[:7] % 1440).tolist() == [555, 615, 675, 735, 795, 855, 915]
    assert hours.ends[6] - hours.starts[6] == 15  # the last hour is cut off at 15:30
    assert hours.close[0] == whole.close[59]
    assert hours.high[1] == whole.high[60:120].max()
    assert hours.volume.sum() == whole.volume.sum()
    days = Bars.build(minute, 1440, is_india=True)
    assert days.open.tolist() == [whole.open[0], whole.open[375]]


# With prices from a stand-in


@pytest.fixture
def exchange() -> Exchange:
    return Exchange()


@pytest.fixture
def worker(engine: Engine, exchange: Exchange, socket_path: str) -> Iterator[LabWorker]:
    with exchange.client as client:
        yield LabWorker(
            engine,
            lambda: BarStore(engine, client, lambda: NOW),
            lambda: Sandbox(socket_path),
            lambda: NOW,
        )


def ask(db: Session, code: str, kind: str, wanted: dict[str, Any]) -> int:
    strategy = LabStrategy(name="A", created_by="me")
    db.add(strategy)
    db.flush()
    version = LabVersion(
        strategy_id=strategy.id, number=1, origin="user", code=code, inputs=[], notes={}
    )
    db.add(version)
    db.flush()
    run = LabRun(version_id=version.id, kind=kind, settings=wanted)
    db.add(run)
    db.commit()
    return run.id


def finish(db: Session, worker: LabWorker, run_id: int) -> LabRun:
    assert worker.step(threading.Event())
    db.expire_all()
    return db.get_one(LabRun, run_id)


def test_from_code_to_report(db: Session, worker: LabWorker, exchange: Exchange) -> None:
    item = add_bitcoin(db)
    run = finish(db, worker, ask(db, CROSS, "test", bitcoin_test(item.id, values={"fast": 9})))
    assert run.error is None
    assert run.result is not None
    result = run.result
    assert result["values"] == {"fast": 9, "slow": 20}
    assert result["summary"]["trades"] > 100
    assert result["later_bars_used"] is False
    assert result["versions_tried"] == 1
    assert result["bars"] == 200 * 96
    assert result["curve"][-1]["money"] == pytest.approx(10_000 + result["summary"]["net"], abs=0.1)
    # The finished stretches are kept, so a second test asks for nothing.
    calls = len(exchange.calls)
    assert db.scalar(select(LabCandles.symbol)) == "BTCUSD"
    again = finish(db, worker, ask(db, CROSS, "test", bitcoin_test(item.id, values={"fast": 9})))
    assert len(exchange.calls) == calls
    assert again.result is not None
    assert again.result["summary"] == result["summary"]


def test_a_strategy_that_sees_the_future_is_caught(db: Session, worker: LabWorker) -> None:
    item = add_bitcoin(db)
    run = finish(db, worker, ask(db, FROM_THE_FUTURE, "test", bitcoin_test(item.id)))
    assert run.result is not None
    assert run.result["later_bars_used"] is True
    first = run.result["checks"][0]
    assert first["ok"] is False
    search = bitcoin_test(item.id, ranges={"x": {"min": 1, "max": 5}}, tries=20)
    run = finish(db, worker, ask(db, FROM_THE_FUTURE, "search", search))
    assert run.status == "failed"


@pytest.mark.parametrize(
    ("change", "words"),
    [
        ({"values": {"fast": 1000}}, "Fast EMA has to be between 2 and 60"),
        ({"values": {"other": 1}}, "no input called other"),
        ({"trade_as": "shares"}, "trade the perpetual"),
        ({"first": "2026-12-21"}, None),
        ({"first": "2030-01-01", "last": "2030-01-02"}, "only 0 bars"),
    ],
)
def test_problems_are_explained(
    db: Session, worker: LabWorker, change: dict[str, Any], words: str | None
) -> None:
    item = add_bitcoin(db)
    run = finish(db, worker, ask(db, CROSS, "test", bitcoin_test(item.id, **change)))
    if words is None:
        assert run.status == "done"
        return
    assert run.status == "failed"
    assert words in (run.error or "")


# The search


def search_for(db: Session, worker: LabWorker, **more: Any) -> dict[str, Any]:
    item = add_bitcoin(db)
    wanted = bitcoin_test(
        item.id, ranges={"fast": {}, "slow": {}}, tries=60, slippage_pct=0, **more
    )
    run = finish(db, worker, ask(db, CROSS, "search", wanted))
    assert run.error is None
    assert run.result is not None
    return run.result


def test_a_search_in_noise_is_not_trusted(db: Session, worker: LabWorker) -> None:
    result = search_for(db, worker)
    assert result["tried"] >= 55
    assert {row["name"].split()[0] for row in result["methods"]} == {
        "Random", "Bayesian", "Genetic", "Differential",
    }  # fmt: skip
    verdict = {row["name"]: row["ok"] for row in result["checks"]}
    assert verdict["Better than luck"] is False
    assert result["top"][0]["score"] >= result["top"][-1]["score"]
    # The same search gives the same answer.
    assert result["best"].keys() == {"fast", "slow"}


def test_a_search_finds_what_is_there(engine: Engine, db: Session, socket_path: str) -> None:
    """Prices with long waves, which slow averages can follow."""
    exchange = Exchange(drift=lambda i: 0.0012 * np.sign(np.sin(i / 250)))
    with exchange.client as client:
        worker = LabWorker(
            engine,
            lambda: BarStore(engine, client, lambda: NOW),
            lambda: Sandbox(socket_path),
            lambda: NOW,
        )
        result = search_for(db, worker, goal="sharpe")
    best, start = result["parts"]["best"], result["parts"]["start"]
    assert best[1]["net"] > start[1]["net"]
    assert best[1]["net"] > 0
    assert result["walk_forward"]["net"] > 0
    assert all(row["ok"] for row in result["checks"]), result["checks"]


def test_every_combination(db: Session, worker: LabWorker) -> None:
    item = add_bitcoin(db)
    ranges = {"fast": {"min": 5, "max": 9, "step": 2}, "slow": {"min": 20, "max": 60, "step": 20}}
    wanted = bitcoin_test(item.id, ranges=ranges, method="grid")
    run = finish(db, worker, ask(db, CROSS, "search", wanted))
    assert run.result is not None, run.error
    assert run.result["tried"] == run.result["combinations"] == 9


def test_the_values_to_try() -> None:
    known = [
        {"name": "n", "title": "N", "type": "int", "default": 5, "min": 1, "max": 9, "step": 1},
        {"name": "x", "title": "X", "type": "float", "default": 1, "min": 0.5, "max": 2,
         "step": 0.1},
        {"name": "b", "title": "B", "type": "bool", "default": True},
    ]  # fmt: skip

    def wanted(**ranges: Any) -> SearchSettings:
        return SearchSettings.model_validate(
            settings().model_dump() | {"ranges": ranges, "tries": 20}
        )

    found = axes(known, wanted(n={"min": 3, "max": 100, "step": 2}, x={"max": 0.8}, b={}))
    assert [axis.values for axis in found] == [
        (3, 5, 7, 9), (0.5, 0.6, 0.7, 0.8), (False, True),
    ]  # fmt: skip
    with pytest.raises(ValueError, match="two or more values"):
        axes(known, wanted(n={"min": 3, "max": 3}))
    with pytest.raises(ValueError, match="whole number"):
        fit_values(known, {"n": 2.5})


def test_what_a_share_costs(db: Session) -> None:
    item = look_up(db, settings(instrument_id=add_share(db).id), NOW)
    # Rs 1,00,000 of shares held overnight, then on one day. Compare any broker's calculator.
    assert item.costs.of(100_000, 1) + item.costs.of(100_000, -1) == pytest.approx(269.9, abs=0.5)
    both = item.day_costs.of(100_000, 1) + item.day_costs.of(100_000, -1)
    assert both == pytest.approx(82.7, abs=0.5)
    with pytest.raises(Exception, match="no futures"):
        look_up(db, settings(instrument_id=item.id, trade_as="futures"), NOW)


def test_a_trade_needs_its_margin() -> None:
    """An account that has lost too much for the margin of a lot stops trading."""
    n = np.arange(200)
    starts = n * 5 + 29_900_000
    # Ten times: up to 20,000, in at the next bar, out at 19,900
    price = np.where(n % 20 < 10, 20_000.0, 19_900.0)
    bars = Bars(True, starts, starts + 5, price, price, price, price, price * 0)
    want = wishes((n % 20 < 10).astype(int))
    nifty = replace(SHARE, trade_as="futures", lot=65.0, margin=0.15)
    outcome = simulate(bars, want, nifty, settings(capital=230_000, size_by="lots", size=1))
    # A lot is worth 13,00,000, and needs 1,95,000.
    assert 3 <= len(outcome.trades) <= 5
    assert outcome.too_small == 10 - len(outcome.trades)
    assert outcome.money[-1] < 195_000
    # The same with a size that never covers a whole lot
    outcome = simulate(bars, want, nifty, settings(capital=230_000))
    assert (len(outcome.trades), outcome.too_small) == (0, 10)


def test_shares_are_only_bought() -> None:
    wanted = settings(direction="both")
    assert "before they are bought" in (cannot_trade(wanted) or "")
    assert "100%" in (cannot_trade(settings(direction="long", size=200)) or "")
    assert cannot_trade(settings(direction="long")) is None
    assert cannot_trade(settings(direction="short", trade_as="futures")) is None


def test_dates(db: Session) -> None:
    with pytest.raises(ValueError, match="first day"):
        settings(first=date(2026, 5, 1), last=date(2026, 4, 1))


def test_a_lost_sandbox_is_waited_for(
    engine: Engine, db: Session, exchange: Exchange, socket_path: str
) -> None:
    """The first connection breaks in the middle, and the second try finds nobody there."""
    item = add_bitcoin(db)
    run_id = ask(db, CROSS, "test", bitcoin_test(item.id))

    class Cut(Sandbox):
        def prices(self, bars: Bars) -> None:
            assert self._socket is not None
            self._socket.shutdown(2)
            self._path = socket_path + "-gone"
            super().prices(bars)

    boxes = [Cut(socket_path), Sandbox(socket_path + "-gone"), Sandbox(socket_path)]
    with exchange.client as client:
        worker = LabWorker(
            engine,
            lambda: BarStore(engine, client, lambda: NOW),
            lambda: boxes.pop(0),
            lambda: NOW,
            pause=0,
        )
        states = [finish(db, worker, run_id).status for _ in range(3)]
        assert states == ["waiting", "waiting", "done"]

        db.get_one(LabRun, run_id).status = "waiting"
        db.commit()
        boxes.append(Sandbox(socket_path + "-gone"))
        run = finish(db, worker, run_id)
        assert (run.status, run.error) == (
            "failed", "The part that runs strategies is not running. Try again in a minute.",
        )  # fmt: skip
