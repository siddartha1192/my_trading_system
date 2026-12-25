"""Puts minus calls with RSI: when it trades, how it leaves, and that it never sees ahead."""

from dataclasses import fields, replace
from datetime import date

import numpy as np
import pytest

from trading.backtest.definition import Underlying
from trading.oi.flow import Flow
from trading.oi.gap import Reading, read, strength
from trading.oi.pcr_rsi import _HELP, Rule, Trade, changed, trade

RULE = Rule()
TURN = 12 * 60 + 1  # the row at which the price and the writers start to move
DAY = date(2026, 12, 22)


def no_fee(side: str, price: float, spot: float) -> float:
    return 0


def a_day(*, up: bool = True, writers: bool = True) -> Flow:
    """Quiet until noon, then a steady move with writers adding on the other side."""
    minutes = np.arange(9 * 60 + 19, 15 * 60 + 31, 3)
    strikes = np.arange(24_000.0, 26_001, 50)
    sign, moving = 1 if up else -1, np.maximum((minutes - TURN) // 3, 0)
    # It wanders a little, so that RSI stays in its middle until then.
    spot = 25_000 + 4.0 * (-1) ** np.arange(len(minutes)) + sign * 6.0 * moving
    flat = np.full((len(minutes), len(strikes)), 1000.0)
    grown = flat + (20.0 * np.minimum(moving, 20))[:, None] * writers
    away = spot[:, None] - strikes
    return Flow(
        underlying=Underlying.NIFTY, day=DAY, expiry=DAY, minutes=minutes, strikes=strikes,
        spot=spot, calls=flat if up else grown, puts=grown if up else flat,
        call_prices=np.maximum(100 + away / 2, 1), put_prices=np.maximum(100 - away / 2, 1),
        closes=930, expires=930, days_after=0,
    )  # fmt: skip


def readings(flow: Flow, rule: Rule = RULE) -> list[Reading | None]:
    power = strength(flow, rule)
    return [read(flow, row, rule, power) for row in range(len(flow))]


def traded(flow: Flow, rule: Rule = RULE) -> Trade:
    found = trade(flow, rule, no_fee)
    assert found is not None
    return found


@pytest.mark.parametrize("up", [True, False])
def test_writers_and_rsi_together_are_a_trade(up: bool) -> None:
    found = traded(a_day(up=up))
    assert found.direction == ("up" if up else "down")
    assert TURN < found.entered <= TURN + 15
    assert abs(found.strike - 25_000) <= 50


def test_neither_is_enough_alone() -> None:
    assert trade(a_day(writers=False), RULE, no_fee) is None
    flow = a_day()
    still = replace(flow, spot=25_000 + 4.0 * (-1) ** np.arange(len(flow)))
    assert trade(still, RULE, no_fee) is None
    # Writers on the side that contradicts the price.
    assert trade(replace(flow, calls=flow.puts, puts=flow.calls), RULE, no_fee) is None


def test_no_trade_when_rsi_is_stretched_or_the_time_is_over() -> None:
    assert trade(a_day(), replace(RULE, rsi_stretched=55.01), no_fee) is None
    assert trade(a_day(), replace(RULE, until=TURN), no_fee) is None


def test_puts_minus_calls_by_hand() -> None:
    flow = a_day()
    row = flow.row_at(TURN + 15)
    assert row is not None
    found = readings(flow)[row]
    assert found is not None
    # 11 strikes, each with 5 x 20 more puts than 15 minutes earlier, over 11 x 2,000.
    assert (found.put_change, found.call_change) == (1100, 0)
    assert found.push == pytest.approx(0.05)
    assert found.gap == pytest.approx(100 / 2100)


def test_a_moving_price_alone_does_not_change_the_gap() -> None:
    """Other strikes come near the money, with other open interest. That is no new writing."""
    flow = a_day(writers=False)
    heavy = np.tile(1000 + 10 * np.arange(len(flow.strikes), dtype=float), (len(flow), 1))
    pushes = [item.push for item in readings(replace(flow, puts=heavy)) if item]
    assert pushes and set(pushes) == {0}


def test_it_never_sees_ahead() -> None:
    whole = readings(a_day())
    flow = a_day()
    later = flow.minutes > TURN + 9
    changed = replace(
        flow,
        spot=np.where(later, 20_000, flow.spot),
        calls=np.where(later[:, None], 9e9, flow.calls),
        puts=np.where(later[:, None], np.nan, flow.puts),
    )
    count = int((~later).sum())
    assert readings(changed)[:count] == whole[:count]


def test_exits() -> None:
    flow = a_day()
    assert traded(flow).reason == "target"
    entry = flow.row_at(traded(flow).entered)
    assert entry is not None

    def after(table: np.ndarray, value: float) -> np.ndarray:
        out = table.copy()
        out[entry + 1 :] = value
        return out

    stopped = traded(replace(flow, call_prices=after(flow.call_prices, 10)))
    assert (stopped.reason, stopped.exited) == ("stop", stopped.entered + 3)
    assert stopped.got == pytest.approx(9.9)

    still = after(flow.call_prices, 100)
    assert traded(replace(flow, call_prices=still)).reason == "time"
    fell = flow.spot.copy()
    fell[entry + 1 :] = 24_900
    assert traded(replace(flow, call_prices=still, spot=fell)).reason == "RSI turned"
    calls = flow.calls.copy()
    calls[entry + 1 :] = 5000
    assert traded(replace(flow, call_prices=still, calls=calls)).reason == "writers turned"


def test_costs_come_off_the_result() -> None:
    flow = replace(a_day(), call_prices=np.full_like(a_day().call_prices, 100))
    found = trade(flow, RULE, lambda side, price, spot: 1)
    assert found is not None
    assert (found.paid, found.got, found.fees) == (101, 99, 2)
    assert found.result == pytest.approx(-4 / 101)


def test_missing_figures_mean_no_trade() -> None:
    flow = a_day()
    assert trade(replace(flow, puts=np.full_like(flow.puts, np.nan)), RULE, no_fee) is None


def test_values_can_be_changed() -> None:
    assert changed(RULE, {"stop": 0.3, "target": None}) == replace(RULE, stop=0.3)
    assert set(_HELP) == {item.name for item in fields(Rule)}
    for wrong in ({"stop": 1.5}, {"rsi_start": 80}, {"until": 16 * 60}, {"min_push": 0}):
        with pytest.raises(ValueError, match="ha(s|ve) to"):
            changed(RULE, wrong)
