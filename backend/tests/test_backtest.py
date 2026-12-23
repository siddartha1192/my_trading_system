"""The simulation, against results worked out by hand on invented prices."""

from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine

from trading.backtest import terms
from trading.backtest.definition import Leg, Period, Strategy, Strike, Underlying
from trading.backtest.engine import Backtest, Outcome
from trading.backtest.history import DayPrices, History, HistoryError, Option, each_day, midnight
from trading.core.config import IST
from trading.instruments.models import Kind
from trading.orders.contracts import Contract
from trading.orders.venues import india_charges

DAY = date(2026, 12, 14)  # a Monday
TODAY = date(2026, 12, 20)
ENTER, EXIT = 9 * 60 + 30, 17 * 60
type Prices = dict[int, float | tuple[float, float, float, float]]


def flat(price: float, changes: Prices | None = None) -> DayPrices:
    """A price that stays put all day, except in some minutes. A number changes it from then
    on, and a candle only affects its own minute."""
    rows, now = [], price
    for minute in range(24 * 60):
        change = (changes or {}).get(minute)
        if isinstance(change, tuple):
            rows.append((minute, *change))
            continue
        now = change if change is not None else now
        rows.append((minute, now, now, now, now))
    return DayPrices.from_candles(rows)


class FakeSource:
    """BTC at 50,000, with strikes every 1,000 and all options at 500 unless told otherwise."""

    name = "fake"
    threads = 2

    def __init__(self) -> None:
        self.prices: dict[str, DayPrices] = {}
        self.spot: dict[date, DayPrices] = {}
        self.asked: list[tuple[str, date, date]] = []
        self.settlement: float | None = None
        self.listed_at: dict[float, int] = {}

    def first_day(self, underlying: Underlying) -> date:
        return date(2026, 1, 1)

    def underlying_symbol(self, underlying: Underlying) -> str:
        return "SPOT"

    def expiries(self, underlying: Underlying, first: date, last: date) -> list[date]:
        return each_day(first, last)

    def contracts(self, underlying: Underlying, expiry: date, *, monthly: bool) -> list[Option]:
        return [
            Option(
                symbol=f"{kind}-{strike}-{expiry:%d%m}",
                underlying=underlying,
                expiry=expiry,
                expires_at=midnight(expiry) + 17 * 60 + 30,
                strike=strike,
                kind=kind,
                size=0.001,
                listed_at=self.listed_at.get(strike),
                settlement=self.settlement,
                fee_rate=0,
            )
            for strike in range(45_000, 56_000, 1000)
            for kind in ("CE", "PE")
        ]

    def fetch(
        self, symbol: str, first: date, last: date, expiry: date | None
    ) -> dict[date, DayPrices]:
        self.asked.append((symbol, first, last))
        if symbol == "SPOT":
            return {day: self.spot.get(day, flat(50_000)) for day in each_day(first, last)}
        return {day: self.prices.get(symbol, flat(500)) for day in each_day(first, last)}


@pytest.fixture
def source() -> FakeSource:
    return FakeSource()


type Run = Callable[..., Outcome]


@pytest.fixture
def run(engine: Engine, source: FakeSource) -> Run:
    def run(legs: list[Leg], *, days: int = 1, slippage: float = 0, **rules: Any) -> Outcome:
        strategy = Strategy(
            **({"underlying": "BTC", "enter_at": time(9, 30), "exit_at": time(17)} | rules),
            legs=legs,
        )
        period = Period(
            first_day=DAY,
            last_day=DAY + timedelta(days=days - 1),
            capital=1000,
            slippage_pct=slippage,
        )
        return Backtest(strategy, period, History(engine, source, TODAY)).run()

    return run


def sell(option: Any = "CE", **rules: Any) -> Leg:
    return Leg(side="sell", option=option, lots=1000, **rules)  # 1 BTC


def buy(option: Any = "CE", **rules: Any) -> Leg:
    return Leg(side="buy", option=option, lots=1000, **rules)


def minute(at: int) -> int:
    return midnight(DAY) + at


def test_buys_at_the_open_and_sells_at_the_exit(run: Run, source: FakeSource) -> None:
    # Only the minute of the entry opens at 510, and it closes at 520.
    source.prices["CE-50000-1412"] = flat(
        500, {ENTER: (510, 530, 505, 520), ENTER + 1: 520, EXIT: (600, 700, 600, 650)}
    )
    [trade] = run([buy()]).trades
    assert (trade.entered_at, trade.exited_at) == (minute(ENTER), minute(EXIT))
    [leg] = trade.legs
    assert (leg.opened_price, leg.closed_price) == (510, 600)
    assert trade.net == pytest.approx(90)
    assert trade.reason == "time"
    # The lowest close while it was open is what the chart of lows uses.
    assert trade.worst == 0


def test_slippage_makes_both_orders_worse(run: Run) -> None:
    [trade] = run([buy(), sell("PE")], slippage=2).trades
    bought, sold = trade.legs
    assert (bought.opened_price, bought.closed_price) == (510, 490)
    assert (sold.opened_price, sold.closed_price) == (490, 510)
    assert trade.slippage == pytest.approx(40)
    assert trade.gross == pytest.approx(0)
    assert trade.net == pytest.approx(-40)


def test_cheap_options_still_cost_a_least_amount(run: Run, source: FakeSource) -> None:
    source.prices["CE-50000-1412"] = flat(10)
    [trade] = run([buy()], slippage=1).trades
    assert trade.legs[0].opened_price == pytest.approx(10 + 50_000 * 0.00007)


@pytest.mark.parametrize(
    ("candle", "price"),
    [
        ((500, 660, 500, 510), 650),  # touched during the minute
        ((700, 720, 690, 710), 700),  # opened beyond it
    ],
)
def test_a_stop_fills_at_its_price_or_worse(
    run: Run, source: FakeSource, candle: tuple[float, float, float, float], price: float
) -> None:
    source.prices["CE-50000-1412"] = flat(500, {600: candle})
    [trade] = run([sell(stop_pct=30)]).trades
    assert trade.legs[0].closed_price == pytest.approx(price)
    assert (trade.reason, trade.exited_at) == ("stop", minute(600))


def test_the_stop_wins_when_a_minute_reached_both(run: Run, source: FakeSource) -> None:
    source.prices["CE-50000-1412"] = flat(500, {600: (500, 700, 300, 500)})
    [trade] = run([sell(stop_pct=30, target_pct=30)]).trades
    assert trade.reason == "stop"
    source.prices["PE-50000-1412"] = flat(500, {600: (500, 600, 300, 500)})
    [trade] = run([sell("PE", stop_pct=30, target_pct=30)]).trades
    assert (trade.reason, trade.legs[0].closed_price) == ("target", 350)


def test_a_bought_leg_stops_below(run: Run, source: FakeSource) -> None:
    source.prices["CE-50000-1412"] = flat(500, {600: 380})
    [trade] = run([buy(stop_pct=20)]).trades
    assert (trade.legs[0].closed_price, trade.worst) == (380, -120)


def test_trailing_uses_the_best_price_of_earlier_minutes(run: Run, source: FakeSource) -> None:
    # It falls to 400 and back to 540 in one minute. The stop was 600 then, so it holds, and
    # moves to 500 for the minutes after.
    source.prices["CE-50000-1412"] = flat(500, {600: (500, 540, 400, 420), 601: 420, 610: 500})
    [trade] = run([sell(stop_pct=20, trail=True)]).trades
    assert (trade.exited_at, trade.legs[0].closed_price) == (minute(610), 500)


def test_opens_again_when_the_price_returns(run: Run, source: FakeSource) -> None:
    source.prices["CE-50000-1412"] = flat(500, {600: 650, 700: 480, 800: 700})
    [trade] = run([sell(stop_pct=30, reentries=1)]).trades
    first, second = trade.legs
    assert (first.closed_at, first.closed_price) == (minute(600), 650)
    # It jumped from 650 to 480, so selling at 500 was no longer possible.
    assert (second.opened_at, second.opened_price) == (minute(700), 480)
    assert (second.closed_at, second.closed_price) == (minute(800), 700)
    assert trade.net == pytest.approx(-150 - 220)
    assert trade.reason == "stop"


def test_opens_a_new_strike_at_once(run: Run, source: FakeSource) -> None:
    source.prices["CE-50000-1412"] = flat(500, {600: 650})
    source.spot[DAY] = flat(50_000, {599: 52_000})
    [trade] = run([sell(stop_pct=30, reentries=1, reenter="now")]).trades
    assert [(leg.strike, leg.opened_at) for leg in trade.legs] == [
        (50_000, minute(ENTER)),
        (52_000, minute(601)),
    ]


def test_others_close_at_their_cost_after_a_stop(run: Run, source: FakeSource) -> None:
    source.prices["CE-50000-1412"] = flat(500, {600: 650})
    source.prices["PE-50000-1412"] = flat(500, {590: 300, 700: (450, 520, 440, 510)})
    [trade] = run([sell(stop_pct=30), sell("PE")], move_to_cost=True).trades
    assert [(leg.closed_at, leg.closed_price) for leg in trade.legs] == [
        (minute(600), 650),
        (minute(700), 500),
    ]


def test_the_overall_stop_leaves_in_the_next_minute(run: Run, source: FakeSource) -> None:
    source.prices["CE-50000-1412"] = flat(500, {600: 560, 601: 580, 602: 900})
    [trade] = run([sell(), sell("PE")], stop=70).trades
    # 60 lost at 10:00 is within the limit. 80 at 10:01 is not, and the order fills at 10:02.
    assert trade.reason == "overall stop"
    assert [leg.closed_price for leg in trade.legs] == [900, 500]
    assert trade.exited_at == minute(602)


def test_overall_limits_as_a_share_of_the_premium(run: Run, source: FakeSource) -> None:
    source.prices["CE-50000-1412"] = flat(500, {600: 390})
    [trade] = run([sell(), sell("PE")], target=10, limit_unit="premium").trades
    assert (trade.reason, trade.net) == ("overall target", pytest.approx(110))


def test_the_overall_stop_can_trail(run: Run, source: FakeSource) -> None:
    source.prices["CE-50000-1412"] = flat(500, {600: 300, 700: 420})
    [trade] = run([sell()], stop=100, trail=True).trades
    assert (trade.reason, trade.exited_at, trade.net) == ("overall stop", minute(701), 80)


@pytest.mark.parametrize(("settlement", "value"), [(None, 1015.0), (1020.0, 1020.0)])
def test_expiry_pays_the_average_of_the_last_half_hour(
    run: Run, source: FakeSource, settlement: float | None, value: float
) -> None:
    # 15 minutes at 51,000 and 15 at 51,030.
    source.spot[DAY] = flat(50_000, {16 * 60: 51_000, 17 * 60 + 15: 51_030, 17 * 60 + 30: 60_000})
    source.settlement = settlement
    [trade] = run([buy()], hold_to_expiry=True).trades
    assert (trade.reason, trade.legs[0].closed_price) == ("expiry", pytest.approx(value))
    assert trade.exited_at == minute(17 * 60 + 30)


def test_picks_strikes_from_the_minute_before(run: Run, source: FakeSource) -> None:
    # At 09:30 the price jumps. A trader deciding at 09:30 has not seen it yet.
    source.spot[DAY] = flat(50_400, {ENTER: 53_000})
    legs = [
        buy(),
        buy("PE", strike=Strike(by="steps", value=2)),
        buy(strike=Strike(by="steps", value=-1)),
        buy(strike=Strike(by="percent", value=4)),
    ]
    [trade] = run(legs).trades
    assert [leg.strike for leg in trade.legs] == [50_000, 48_000, 49_000, 52_000]


def test_picks_strikes_by_premium_and_delta(run: Run, source: FakeSource) -> None:
    for strike in range(45_000, 56_000, 1000):
        source.prices[f"CE-{strike}-1412"] = flat(max(50_000 - strike, 0) + 300 - strike / 1000)
        source.prices[f"PE-{strike}-1412"] = flat(max(strike - 50_000, 0) + 200 + strike / 1000)
    source.prices["CE-52000-1412"] = flat(90)
    source.prices["PE-48000-1412"] = flat(100)
    for strike in range(53_000, 56_000, 1000):
        source.prices[f"CE-{strike}-1412"] = flat(5)
    for strike in range(45_000, 48_000, 1000):
        source.prices[f"PE-{strike}-1412"] = flat(5)
    legs = [
        sell(strike=Strike(by="premium", value=95)),
        sell("PE", strike=Strike(by="premium", value=95)),
        sell(strike=Strike(by="delta", value=0.5)),
    ]
    [trade] = run(legs).trades
    assert [leg.strike for leg in trade.legs] == [52_000, 48_000, 50_000]


def test_a_strike_cannot_be_chosen_before_it_was_listed(run: Run, source: FakeSource) -> None:
    source.listed_at[50_000] = minute(ENTER)  # opened that very minute
    [trade] = run([buy()]).trades
    assert trade.legs[0].strike in (49_000, 51_000)


def test_days_without_prices_are_reported(run: Run, source: FakeSource) -> None:
    source.prices["CE-50000-1412"] = flat(500)
    source.prices["CE-50000-1512"] = DayPrices.from_candles([])
    source.prices["CE-50000-1612"] = DayPrices.from_candles(
        [(at, 5.0, 5.0, 5.0, 5.0) for at in range(ENTER + 30, 1000)]
    )
    source.spot[DAY + timedelta(days=3)] = DayPrices.from_candles([])
    outcome = run([buy()], days=5)
    assert [trade.day.day for trade in outcome.trades] == [14, 18]
    assert [(item.day.day, item.reason) for item in outcome.skipped] == [
        (15, "No prices for BTC 50000 CE 15 Dec 2026 on 15 Dec 2026"),
        (16, "BTC 50000 CE 16 Dec 2026 did not trade at 09:30"),
        (17, "BTC prices are incomplete"),
    ]
    assert outcome.days == 5


def test_holds_over_days_without_overlapping(run: Run) -> None:
    outcome = run([buy(expiry="monthly")], days=6, exit_after_days=2)
    # The trade of the 14th ends on the 16th at 17:00, so the next begins on the 17th. A
    # trade from the 18th or 19th would not be over before today.
    assert [(t.day.day, t.legs[0].expiry) for t in outcome.trades] == [
        (14, date(2026, 12, 25)),
        (17, date(2026, 12, 25)),
    ]
    [trade] = run([buy(expiry="next")], days=1, hold_to_expiry=True).trades
    assert (trade.expiry.day, trade.days_to_expiry) == (15, 1)
    assert run([buy(expiry="weekly")], days=1).trades[0].expiry == date(2026, 12, 18)


def test_only_enters_on_the_days_asked_for(run: Run) -> None:
    assert [t.day.day for t in run([buy()], days=5, weekdays=[1, 3]).trades] == [15, 17]
    legs = [buy(expiry="weekly")]
    assert [t.day.day for t in run(legs, days=5, days_to_expiry=[0, 1]).trades] == [17, 18]


def test_nothing_later_than_the_entry_changes_it(run: Run, source: FakeSource) -> None:
    """The same day with a different future must begin with the same orders."""
    legs = [sell(strike=Strike(by="premium", value=400)), sell("PE", stop_pct=30)]
    [before] = run(legs).trades
    source.spot[DAY] = flat(50_000, {ENTER: 40_000})
    source.prices["CE-50000-1412"] = flat(500, {ENTER + 1: 3000})
    [after] = run(legs).trades
    key = [(leg.symbol, leg.opened_at, leg.opened_price) for leg in before.legs]
    assert key == [(leg.symbol, leg.opened_at, leg.opened_price) for leg in after.legs]


def test_prices_are_downloaded_once(run: Run, source: FakeSource) -> None:
    first = run([sell(), sell("PE")], days=5)
    asked = len(source.asked)
    assert asked == 1 + 2 * 5
    second = run([sell(), sell("PE")], days=5)
    assert len(source.asked) == asked  # a new History, so this came from the database
    assert [t.net for t in first.trades] == [t.net for t in second.trades]


def test_recent_empty_days_are_asked_for_again_a_day_later(
    engine: Engine, source: FakeSource
) -> None:
    source.prices["X"] = DayPrices.from_candles([])
    option = Option("X", Underlying.BTC, DAY, 0, 1.0, "CE", 1.0)
    old = Option("X", Underlying.BTC, date(2026, 3, 1), 0, 1.0, "CE", 1.0)
    for each, calls in ((option, 2), (old, 1)):
        source.asked.clear()
        for hour in (0, 1, 5, 24, 25):  # on the same day, one answer is enough
            now = datetime(2026, 12, 20, 5, tzinfo=UTC) + timedelta(hours=hour)
            past = History(engine, source, TODAY, clock=lambda now=now: now)  # type: ignore[misc]
            past.option(each, each.expiry, each.expiry)
        assert len(source.asked) == calls


def test_a_period_without_prices_is_refused(engine: Engine, source: FakeSource) -> None:
    strategy = Strategy(underlying="BTC", legs=[buy()], enter_at=time(9), exit_at=time(10))
    period = Period(first_day=TODAY, last_day=TODAY, capital=1)
    with pytest.raises(HistoryError, match="Prices are available from 2026-01-01 to 2026-12-19"):
        Backtest(strategy, period, History(engine, source, TODAY)).run()


@pytest.mark.parametrize(
    ("underlying", "expiry", "monthly", "size"),
    [
        ("NIFTY", date(2024, 4, 25), True, 50),
        ("NIFTY", date(2024, 5, 2), False, 25),
        ("NIFTY", date(2024, 12, 26), True, 25),
        ("NIFTY", date(2025, 1, 2), False, 75),
        ("NIFTY", date(2025, 1, 30), True, 25),
        ("NIFTY", date(2025, 12, 30), True, 75),
        ("NIFTY", date(2026, 1, 6), False, 65),
        ("BANKNIFTY", date(2025, 6, 26), True, 30),
        ("BANKNIFTY", date(2025, 7, 31), True, 35),
        ("SENSEX", date(2025, 1, 31), True, 10),
        ("SENSEX", date(2025, 1, 10), False, 20),
        ("SENSEX", date(2026, 12, 31), True, 20),
        ("SENSEX", date(2027, 1, 7), False, 25),
    ],
)
def test_lot_sizes_of_the_day(underlying: str, expiry: date, monthly: bool, size: int) -> None:
    assert terms.lot_size(Underlying(underlying), expiry, monthly=monthly) == size


def test_indian_charges_of_the_day() -> None:
    # Selling ₹10,000 of premium. The rates are per ₹100 of it.
    def charge(day: date) -> float:
        return terms.india_option_charges(Underlying.NIFTY, "sell", 10_000, day)

    assert charge(date(2023, 3, 31)) == pytest.approx((20 + 5.0 + 0.9 + 0.01) * 1.18 + 5)
    assert charge(date(2024, 9, 30)) == pytest.approx((20 + 4.95 + 0.9 + 0.01) * 1.18 + 6.25)
    assert charge(date(2024, 10, 1)) == pytest.approx((20 + 3.503 + 0.9 + 0.01) * 1.18 + 10)
    assert charge(date(2026, 4, 1)) == pytest.approx((20 + 3.55299 + 0.9 + 0.01) * 1.18 + 15)


def test_todays_charges_match_the_paper_broker() -> None:
    today = datetime.now(IST).date()
    for underlying, exchange in ((Underlying.NIFTY, "NFO"), (Underlying.SENSEX, "BFO")):
        contract = Contract(
            id=1,
            key="",
            market=underlying.market,
            exchange=exchange,
            kind=Kind.OPTION,
            underlying=underlying,
            expiry=today,
            expires_at=None,
            strike=Decimal(1),
            option_type="CE",
            symbol="",
            lot=Decimal(1),
            tick=Decimal(1),
            multiplier=Decimal(1),
            trading_session=None,
            blocked=None,
        )
        for side in ("buy", "sell"):
            ours = terms.india_option_charges(underlying, side, 10_000, today)
            theirs = india_charges(contract, side, Decimal(10_000))
            assert ours == pytest.approx(float(theirs), abs=0.01)
