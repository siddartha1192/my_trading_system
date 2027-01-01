"""One trade for each monthly expiry, such as a Batman opened 40 trading days ahead."""

from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Any

import numpy as np
import pytest
from pydantic import ValidationError
from sqlalchemy import Engine

from trading.autorun import plan
from trading.autorun.prices import Chain, LiveOption
from trading.backtest import pricing, report, rules
from trading.backtest.definition import Leg, MonthlyCycle, Period, Strategy, Underlying
from trading.backtest.engine import STILL_OPEN, Backtest, Outcome
from trading.backtest.history import DayPrices, History, Option, each_day, midnight
from trading.backtest.rules import Missing
from trading.backtest.templates import templates
from trading.backtest.variants import nearby
from trading.core.config import IST
from trading.market_data.calendar import is_trading_day
from trading.risk.options import value

NIFTY = Underlying.NIFTY
# The last Tuesdays. The calendar knows the holidays of 2027: 26 January moves to the 25th.
MONTHS = [
    date(2027, 1, 25), date(2027, 2, 23), date(2027, 3, 30), date(2027, 4, 27),
    date(2027, 5, 25), date(2027, 6, 29), date(2027, 7, 27), date(2027, 8, 31),
]  # fmt: skip
TODAY = date(2027, 9, 30)
OPEN_MINUTES = np.arange(9 * 60 + 15, 15 * 60 + 30, 5)  # fewer prices make faster tests
NOTHING = DayPrices((), (), (), (), ())


class Nifty:
    """An index at 25,000 with a volatility of 13%, unless a test moves it."""

    name = "nifty"
    threads = 2

    def __init__(self) -> None:
        self.level: Callable[[date], float] = lambda _: 25_000.0
        self.silent: set[tuple[str, date]] = set()
        self.step = 100

    def first_day(self, underlying: Underlying) -> date:
        return date(2027, 1, 1)

    def underlying_symbol(self, underlying: Underlying) -> str:
        return "SPOT"

    def expiries(self, underlying: Underlying, first: date, last: date) -> list[date]:
        weekly = [
            day for day in each_day(date(2027, 1, 1), date(2027, 8, 31)) if day.weekday() == 1
        ]
        return [
            day for day in sorted({*weekly, *MONTHS} - {date(2027, 1, 26)}) if first <= day <= last
        ]

    def contracts(self, underlying: Underlying, expiry: date, *, monthly: bool) -> list[Option]:
        return [
            Option(
                symbol=f"{kind}-{strike}-{expiry}", underlying=underlying, expiry=expiry,
                expires_at=midnight(expiry) + 930, strike=strike, kind=kind, size=65,
            )
            for strike in range(20_000, 30_100, self.step)
            for kind in ("CE", "PE")
        ]  # fmt: skip

    def fetch(
        self, symbol: str, first: date, last: date, expiry: date | None
    ) -> dict[date, DayPrices]:
        return {day: self._day(symbol, day) for day in each_day(first, last)}

    def _day(self, symbol: str, day: date) -> DayPrices:
        if not is_trading_day(day) or (symbol, day) in self.silent:
            return NOTHING
        minutes, level = OPEN_MINUTES, self.level(day)
        if symbol == "SPOT":
            minutes = np.arange(9 * 60 + 15, 15 * 60 + 30)
            return _flat(minutes, np.full(len(minutes), level))
        return _flat(minutes, self.price(symbol, day, level, minutes))

    def price(self, symbol: str, day: date, level: float, minutes: Any) -> Any:
        kind, strike, expiry = symbol.split("-", 2)
        left = midnight(date.fromisoformat(expiry)) + 930 - (midnight(day) + minutes)
        ones = np.ones(len(minutes))
        sign = ones if kind == "CE" else -ones
        years = np.maximum(left, 1) / (365 * 1440)
        found = value(level * ones, float(strike) * ones, years, 0.13 * ones, sign, 0 * ones)
        return np.maximum(found, 0.05)


def _flat(minutes: Any, prices: Any) -> DayPrices:
    return DayPrices(minutes, prices, prices, prices, prices)


def batman(**changes: Any) -> Strategy:
    found = next(strategy for name, _, strategy in templates(NIFTY) if name == "Batman")
    return Strategy.model_validate(found.model_dump() | changes)


@pytest.fixture
def source() -> Nifty:
    return Nifty()


@pytest.fixture
def run(engine: Engine, source: Nifty) -> Callable[..., Outcome]:
    def run(
        strategy: Strategy | None = None,
        first: date = date(2027, 1, 4),
        last: date = date(2027, 4, 30),
        **more: Any,
    ) -> Outcome:
        period = Period(first_day=first, last_day=last, capital=500_000, slippage_pct=0)
        return Backtest(strategy or batman(), period, History(engine, source, TODAY), **more).run()

    return run


def left(day: date, expiry: date) -> int:
    return rules.trading_days_until(day, expiry)


def test_a_batman_is_what_it_is_called(run: Any) -> None:
    trade = run(batman(stop=None, target=None)).trades[0]
    # The first expiry that is still 40 trading days away, and on that very day.
    assert (trade.expiry, trade.days_to_expiry) == (MONTHS[2], 40)
    assert left(trade.day, trade.expiry) == 40
    assert [(leg.side, leg.kind, leg.lots) for leg in trade.legs] == [
        ("buy", "CE", 1), ("buy", "PE", 1), ("sell", "CE", 2), ("sell", "PE", 2),
    ]  # fmt: skip
    minutes = midnight(trade.expiry) + 930 - trade.legs[0].opened_at
    for leg, wanted in zip(trade.legs, (0.20, 0.20, 0.16, 0.16), strict=True):
        found = pricing.delta(leg.opened_price, 25_000, leg.strike, minutes, call=leg.kind == "CE")
        assert found == pytest.approx(wanted, abs=0.012)
    call, put, sold_call, sold_put = (leg.strike for leg in trade.legs)
    assert sold_put < put < 25_000 < call < sold_call


def test_in_the_middle_it_earns_the_premium(run: Any) -> None:
    """That is the flat part of the payoff, against which stop and target are measured."""
    trade = run(batman(stop=None, target=None)).trades[0]
    middle = -sum(leg.sign * leg.units * leg.opened_price for leg in trade.legs)
    assert middle > 0
    assert trade.reason == "expiry"
    assert trade.net + trade.fees == pytest.approx(middle)


@pytest.mark.parametrize(
    ("moves_after", "next_left"),
    [
        (7, 40),  # stopped early: the day for the next month is still to come
        (40, 29),  # stopped late: that day has passed, so it enters at 10:00 the same morning
    ],
)
def test_after_a_stop(run: Any, source: Nifty, moves_after: int, next_left: int) -> None:
    begins = next(d for d in each_day(date(2027, 1, 4), MONTHS[2]) if left(d, MONTHS[2]) == 40)
    jump = begins + timedelta(days=moves_after)
    source.level = lambda day: 25_000.0 if day < jump else 27_500.0
    one, two = run().trades[:2]
    assert (one.day, one.expiry, one.reason) == (begins, MONTHS[2], "overall stop")
    middle = -sum(leg.sign * leg.units * leg.opened_price for leg in one.legs)
    assert one.net < -middle  # it jumped over the stop, and fills where it landed
    assert two.expiry == MONTHS[3]
    assert two.entered_at > one.exited_at
    assert two.days_to_expiry == left(two.day, two.expiry) == next_left


def test_a_late_stop_can_wait_for_the_schedule(run: Any, source: Nifty) -> None:
    source.level = lambda day: 25_000.0 if day < date(2027, 3, 9) else 27_500.0
    cycle = {"days_before": 40, "at_least": 30, "after_limit": "schedule"}
    one, two = run(batman(cycle=cycle)).trades[:2]
    assert (one.expiry, one.reason) == (MONTHS[2], "overall stop")
    assert (two.expiry, two.days_to_expiry) == (MONTHS[4], 40)


def test_a_target_goes_on_with_the_next_month(run: Any) -> None:
    strategy = batman(target=30)
    trades = run(strategy).trades
    assert len(trades) >= 3
    for one, two in zip(trades, trades[1:], strict=False):
        assert one.reason == "overall target"
        middle = -sum(leg.sign * leg.units * leg.opened_price for leg in one.legs)
        assert one.net >= 0.3 * middle * 0.95
        assert two.expiry > one.expiry and two.entered_at > one.exited_at
        assert 10 <= two.days_to_expiry <= 40
        assert (two.expiry - one.expiry).days < 40  # the very next month


def test_an_expiry_that_is_too_close_is_passed_over(run: Any) -> None:
    """Held to the end, the next month has about 20 days left. So it takes the one after."""
    trades = run(batman(stop=None, target=None), last=date(2027, 7, 30)).trades
    assert [trade.expiry for trade in trades] == [MONTHS[2], MONTHS[4], MONTHS[6]]
    assert all(30 <= trade.days_to_expiry <= 40 for trade in trades)
    # With a lower limit, it goes on with the next month at once.
    close = batman(stop=None, target=None, cycle={"days_before": 40, "at_least": 5})
    trades = run(close).trades
    assert [trade.expiry for trade in trades[:2]] == MONTHS[2:4]


def test_a_trade_that_cannot_end_is_reported_once(run: Any) -> None:
    outcome = run(last=date(2027, 9, 29), first=date(2027, 7, 1))
    assert all(item.reason != STILL_OPEN for item in outcome.skipped)
    # Nothing from after the last finished day is used.
    assert all(trade.expiry < TODAY for trade in outcome.trades)


def test_days_without_a_trade_keep_the_last_price(run: Any, source: Nifty) -> None:
    begins = next(d for d in each_day(date(2027, 1, 4), MONTHS[2]) if left(d, MONTHS[2]) == 40)
    quiet = begins + timedelta(days=7)
    for strike in range(20_000, 30_100, 100):
        source.silent.add((f"CE-{strike}-{MONTHS[2]}", quiet))
    strategy = batman(stop=None, target=None)
    outcome = run(strategy)
    assert outcome.trades[0].expiry == MONTHS[2]
    assert outcome.trades[0].untraded == 2  # both calls
    period = Period(first_day=begins, last_day=MONTHS[7], capital=500_000)
    warnings = report.build(outcome, strategy, period)["warnings"]
    assert any("days without any trade or price, 2 in all" in text for text in warnings)


def test_a_strike_with_another_delta_is_refused(run: Any, source: Nifty) -> None:
    source.step = 1000
    outcome = run()
    assert outcome.trades == [] or all(
        abs(leg.strike - 25_000) > 1000 for trade in outcome.trades for leg in trade.legs
    )
    assert any(
        "delta near" in item.reason or "buy and sell the same" in item.reason
        for item in outcome.skipped
    )


def test_one_day_of_a_live_run_is_compared_with_its_expiry(run: Any) -> None:
    """Live, a trade can begin with 35 days left. Its test has to begin there too."""
    day = next(d for d in each_day(date(2027, 1, 4), MONTHS[2]) if left(d, MONTHS[2]) == 35)
    assert run(first=day, last=day).trades == []  # on its own it would wait for 40
    [trade] = run(first=day, last=day, after=MONTHS[2] - timedelta(days=1), ended="stop").trades
    assert (trade.expiry, trade.days_to_expiry) == (MONTHS[2], 35)


@pytest.mark.parametrize(
    "change",
    [
        {"underlying": "BTC"},
        {"days_to_expiry": [5]},
        {"legs": [{"side": "sell", "option": "CE"}]},
        {"cycle": {"days_before": 20, "at_least": 30}},
        {"cycle": {"days_before": 60}},
    ],
)
def test_what_does_not_fit_a_cycle(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        batman(**change)


def test_it_is_offered_in_india_only() -> None:
    for underlying in Underlying:
        names = [name for name, _, _ in templates(underlying)]
        assert ("Batman" in names) == (underlying.market == "india")
    near = nearby(batman())
    cycle = near["Enter 5 days earlier"].cycle
    assert cycle is not None and (cycle.days_before, cycle.at_least) == (45, 35)
    # Strategies saved before cycles existed stay as they were.
    plain = Strategy(
        underlying=NIFTY, legs=[Leg(side="buy", option="CE")],
        enter_at=time(10), exit_at=time(15),
    )  # fmt: skip
    assert "cycle" not in plain.model_dump()


# Live


class LiveNifty:
    def __init__(self, source: Nifty, now: datetime) -> None:
        self.source, self.now = source, now

    def expiries(self, underlying: Underlying, first: date) -> list[date]:
        return self.source.expiries(underlying, first, date(2027, 12, 31))

    def chain(self, underlying: Underlying, expiry: date) -> Chain:
        options = tuple(
            LiveOption(item.symbol, underlying, item.kind, item.strike, expiry)
            for item in self.source.contracts(underlying, expiry, monthly=True)
        )
        return Chain(25_000.0, options)

    def prices(self, options: Any) -> dict[str, float]:
        minute = np.array([self.now.hour * 60 + self.now.minute])
        return {
            item.symbol: float(self.source.price(item.symbol, self.now.date(), 25_000.0, minute)[0])
            for item in options
        }


def test_live_makes_the_same_choices(run: Any, source: Nifty) -> None:
    strategy = batman(stop=None, target=None)
    trade = run(strategy).trades[0]
    now = datetime.combine(trade.day, time(10), IST)
    live = LiveNifty(source, now)
    began = date(2027, 1, 4)
    expiry = plan.cycle_expiry(live, strategy, now, began, None, None)
    assert expiry == trade.expiry
    picked = plan.make_plan(live, strategy, now, expiry)
    assert picked.days_to_expiry == 40
    assert [choice.option.strike for choice in picked.choices] == [leg.strike for leg in trade.legs]
    # The day before is too early, and an expiry that was traded is done with.
    assert plan.cycle_expiry(live, strategy, now - timedelta(days=1), began, None, None) is None
    assert plan.cycle_expiry(live, strategy, now, began, expiry, "expiry") is None
    # On any other day, the check before starting shows the expiry that is closest to it.
    other = now - timedelta(days=5)
    assert plan.make_plan(LiveNifty(source, other), strategy, other).choices[0].option.expiry in (
        MONTHS[1], MONTHS[2],
    )  # fmt: skip


def test_live_refuses_a_contract_on_both_sides(source: Nifty) -> None:
    source.step = 5000
    now = datetime(2027, 2, 1, 10, tzinfo=IST)
    with pytest.raises(Missing, match="delta near"):
        plan.make_plan(LiveNifty(source, now), batman(), now, MONTHS[2])


def test_the_window() -> None:
    cycle = MonthlyCycle()
    days = {MONTHS[0]: 15, MONTHS[1]: 36, MONTHS[2]: 57}
    found = rules.cycle_expiry(cycle, MONTHS[:3], days.__getitem__, date.min, None)
    assert found == MONTHS[1]
    assert rules.cycle_expiry(cycle, MONTHS[:3], days.__getitem__, MONTHS[1], None) is None
    # A stop takes a month that the schedule would pass over.
    found = rules.cycle_expiry(cycle, MONTHS[:3], days.__getitem__, date.min, "overall stop")
    assert found == MONTHS[0]
    assert rules.cycle_start(cycle, MONTHS[:3], days.__getitem__) == MONTHS[1]
