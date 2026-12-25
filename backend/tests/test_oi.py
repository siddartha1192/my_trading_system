"""Open interest: the signal itself, and the same signal in a backtest and in a live strategy."""

from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date, datetime, time, timedelta

import httpx
import numpy as np
import pytest
from pydantic import ValidationError
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from tests.test_autorun import DAY as LIVE_DAY
from tests.test_autorun import Market, at
from tests.test_backtest import DAY, TODAY, FakeSource, buy, flat, minute
from trading.alerts.models import Alert
from trading.autorun.models import AutoDay
from trading.backtest.definition import Leg, OiRsi, OiSignal, Period, Strategy, Strike, Underlying
from trading.backtest.engine import Backtest, Outcome
from trading.backtest.history import DayPrices, History, HistoryError, interest_symbol
from trading.backtest.templates import templates
from trading.backtest.variants import nearby
from trading.oi import flow as flows
from trading.oi import gap
from trading.oi.book import NotYet, TodayBook
from trading.oi.flow import Flow
from trading.oi.signal import first_signal, read

BREAK = 12 * 60  # the minute from which the price moves
RULE = OiSignal(until=time(15))


def a_day(*, up: bool = True, leave: bool = True, day: date = DAY) -> FakeSource:
    """Quiet until noon. Then the price goes through the wall 1,000 points away."""
    source, sign = FakeSource(), 1 if up else -1
    path: dict[int, float | tuple[float, float, float, float]] = {
        BREAK + n: 50_000 + sign * 120 * n for n in range(1, 11)
    }
    # Before that it wanders, so that there is a range to leave.
    path |= {n: 50_000 + 60 * (-1) ** (n // 20) for n in range(0, BREAK, 20)}
    source.spot[day] = flat(50_000, path)
    walls = {"CE": 51_000, "PE": 49_000}
    ahead, behind = ("CE", "PE") if up else ("PE", "CE")
    for option in source.contracts(Underlying.BTC, day, monthly=False):
        start = 5000.0 if option.strike == walls[option.kind] else 1000.0
        change: dict[int, float | tuple[float, float, float, float]] = {}
        if option.kind == ahead and option.strike == walls[ahead]:
            change = {BREAK + 6: start * (0.8 if leave else 1.1)}
        if option.kind == behind and option.strike == 50_000:
            change = {BREAK + 6: start * 2.5}
        source.prices[interest_symbol(option)] = flat(start, change)
    return source


def an_even_day(*, up: bool) -> FakeSource:
    """The same, but the price goes up and down as much before, so that RSI is in its middle."""
    source, sign = a_day(up=up), 1 if up else -1
    path = {n: 50_000.0 + 30 * (-1) ** (n // 3) for n in range(0, BREAK, 3)}
    source.spot[DAY] = flat(
        50_000, path | {BREAK + n: 50_000.0 + sign * 120 * n for n in range(1, 11)}
    )
    return source


def flow_of(source: FakeSource, *, until: int = 24 * 60, day: date = DAY) -> Flow:
    options = {
        (option.strike, option.kind): option
        for option in source.contracts(Underlying.BTC, day, monthly=False)
    }

    def fetch(symbol: str) -> DayPrices:
        return source.fetch(symbol, day, day, day)[day]

    found = flows.build(
        Underlying.BTC, day, day, fetch("SPOT"), options,
        {key: fetch(option.symbol) for key, option in options.items()},
        {key: fetch(interest_symbol(option)) for key, option in options.items()},
        until=until,
    )  # fmt: skip
    assert found is not None
    return found


@pytest.mark.parametrize("up", [True, False])
def test_a_broken_wall_is_a_signal_in_its_direction(up: bool) -> None:
    flow = flow_of(a_day(up=up))
    found = first_signal(flow, RULE, 9 * 60 + 30, 15 * 60)
    assert found is not None
    assert found.direction == ("up" if up else "down")
    # Passed after nine minutes, and rows come every three.
    assert found.minute == BREAK + 12
    assert abs(found.score) >= 60
    assert {part.key: part.points > 0 for part in found.parts}["wall"] is up
    assert (found.call_wall, found.put_wall) == (51_000, 49_000)


def test_nothing_happens_on_a_quiet_day_or_while_writers_stay() -> None:
    assert first_signal(flow_of(a_day()), RULE, 9 * 60 + 30, BREAK) is None
    stays = flow_of(a_day(leave=False))
    assert first_signal(stays, RULE, 9 * 60 + 30, 15 * 60) is None


def test_every_condition_has_to_hold() -> None:
    flow = flow_of(a_day())
    row = flow.row_at(BREAK + 12)
    assert row is not None

    def failing(changed: Flow, rule: OiSignal = RULE) -> set[str]:
        found = read(changed, row, rule)
        assert found is not None
        assert found.fires is not any(not gate.ok for gate in found.gates)
        return {gate.key for gate in found.gates if not gate.ok}

    assert failing(flow) == set()
    assert failing(flow, RULE.model_copy(update={"min_score": 95})) <= {"score"}
    # The premium melted: both options at the money lost a tenth within the last minutes.
    melted = flow.call_prices.copy()
    melted[row:] *= 0.8
    assert failing(replace(flow, call_prices=melted)) == {"premium"}
    # Another wall right in front of the price.
    calls = flow.calls.copy()
    calls[row, list(flow.strikes).index(52_000)] = 50_000
    puts = flow.puts.copy()
    puts[row, list(flow.strikes).index(50_000)] = 200_000
    close = flow.spot.copy()
    close[row] = 51_800
    assert "room" in failing(replace(flow, calls=calls, puts=puts, spot=close))
    # The price fell back.
    spot = flow.spot.copy()
    spot[row] = 49_900
    assert "price" in failing(replace(flow, spot=spot))


def test_it_never_sees_ahead() -> None:
    """What was read at each moment stays the same, whatever happens afterwards."""
    whole = flow_of(a_day())
    for until in (BREAK, BREAK + 12, BREAK + 13, 14 * 60):
        part = flow_of(a_day(), until=until)
        assert part.minutes[-1] <= until
        for row in range(len(part)):
            assert read(part, row, RULE) == read(whole, row, RULE)
    # A candle of the minute that has just begun is not known yet.
    source = a_day()
    source.spot[DAY] = flat(50_000, {BREAK: 60_000})
    flow = flow_of(source)
    row = flow.row_at(BREAK)
    assert row is not None
    assert (flow.minutes[row], flow.spot[row], flow.spot[row + 1]) == (BREAK, 50_000, 60_000)


def test_the_price_reached_later_does_not_change_an_earlier_reading() -> None:
    """The engine loads fewer strikes than the page, which must not matter."""
    whole = flow_of(a_day())
    keep = slice(1, 9)  # 46,000 to 53,000
    fewer = replace(
        whole,
        strikes=whole.strikes[keep],
        **{
            name: getattr(whole, name)[:, keep]
            for name in ("calls", "puts", "call_prices", "put_prices")
        },
    )
    rule = OiSignal(until=time(15), strikes=3)
    for row in range(whole.row_at(BREAK) or 0):
        assert read(fewer, row, rule) == read(whole, row, rule)


def test_too_little_data_gives_no_reading() -> None:
    flow = flow_of(a_day())
    assert read(flow, 0, RULE) is None  # nothing to compare with yet
    unknown = np.full_like(flow.calls, np.nan)
    assert read(replace(flow, calls=unknown), 100, RULE) is None


def test_put_call_ratio_max_pain_and_gamma() -> None:
    flow = flow_of(a_day())
    assert flows.put_call_ratio(flow)[0] == 1
    # Heavy calls above and heavy puts below hurt nobody in between.
    assert 49_000 <= flows.max_pain(flow)[0] <= 51_000
    first = flows.gammas(flow, 0)
    by_strike = dict(zip(flow.strikes, first.by_strike, strict=True))
    assert by_strike[51_000] > 0 > by_strike[49_000]
    # Max pain by hand: one call at 100 and one put at 104 pay least anywhere between them.
    small = replace(
        flow, minutes=flow.minutes[:1], spot=flow.spot[:1], strikes=np.array([100.0, 102.0, 104.0]),
        calls=np.array([[3.0, 0, 0]]), puts=np.array([[0, 0, 1.0]]),
    )  # fmt: skip
    assert flows.max_pain(small).tolist() == [100]
    assert flows.put_call_ratio(small)[0] == pytest.approx(1 / 3)


def test_the_setup_with_rsi_agrees_with_its_own_rule() -> None:
    """It fires exactly when `gap` says so, and passes on every value."""
    for up in (True, False):
        flow = flow_of(an_even_day(up=up))
        rule = OiSignal(
            setup="rsi", until=time(15), strikes=4, lookback=9,
            rsi=OiRsi(min_push_pct=3, length=10, start=58, stretched=99, fresh=12),
        )  # fmt: skip
        values = gap.Values(9, 4, 0.03, 10, 58, 99, 4)
        power = gap.strength(flow, values)
        fired = []
        for row in range(len(flow)):
            found, plain = read(flow, row, rule), gap.read(flow, row, values, power)
            assert (found is None) == (plain is None)
            if found is None or plain is None:
                continue
            assert found.fires is (plain.direction is not None)
            if found.fires:
                fired.append(found)
                assert found.direction == plain.direction
                assert abs(found.score) >= 80
        assert fired and {item.direction for item in fired} == {"up" if up else "down"}
        first = first_signal(flow, rule, 9 * 60 + 30, 15 * 60)
        assert first == next(item for item in fired if item.minute >= 9 * 60 + 30)
        # A value that was changed counts.
        strict = rule.model_copy(update={"rsi": OiRsi(min_push_pct=50, stretched=99)})
        assert first_signal(flow, strict, 9 * 60 + 30, 15 * 60) is None


def test_the_rsi_values_belong_to_their_setup() -> None:
    with pytest.raises(ValidationError, match="RSI values belong"):
        OiSignal(until=time(15), setup="rsi")
    with pytest.raises(ValidationError, match="RSI values belong"):
        OiSignal(until=time(15), rsi=OiRsi())
    with pytest.raises(ValidationError, match="stretched only beyond"):
        OiRsi(start=80, stretched=75)
    # Strategies saved before it existed must not look edited.
    assert "rsi" not in RULE.model_dump(mode="json")
    rule = OiSignal(until=time(15), setup="rsi", rsi=OiRsi(start=60))
    assert OiSignal.model_validate(rule.model_dump(mode="json")) == rule


def test_the_rules_are_checked() -> None:
    def make(**rules: object) -> Strategy:
        given = {"underlying": "BTC", "legs": [buy()], "enter_at": time(9, 30), "exit_at": time(17)}
        return Strategy.model_validate(given | rules)

    with pytest.raises(ValidationError, match="last entry must come after the first"):
        make(signal=OiSignal(until=time(9)))
    with pytest.raises(ValidationError, match="exit must come after the last entry"):
        make(signal=OiSignal(until=time(17)))
    # Strategies saved before signals existed must not look edited.
    assert "signal" not in make().model_dump(mode="json")
    plain = make(signal=RULE).model_dump(mode="json")
    assert Strategy.model_validate(plain).signal == RULE


def test_every_index_has_the_strategies_and_their_variants() -> None:
    for underlying in Underlying:
        waiting = [item for item in templates(underlying) if item[2].signal]
        assert [name for name, _, _ in waiting] == [
            "OI wall break", "OI wall break, spread", "OI flow",
            "OI puts minus calls, with RSI",
        ]  # fmt: skip
        for _, _, strategy in waiting:
            assert all(leg.side == "buy" for leg in strategy.legs[:1])
            assert all(version.signal for version in nearby(strategy).values())


# In a backtest


type Run = Callable[..., Outcome]


@pytest.fixture
def run(engine: Engine) -> Run:
    def run(source: FakeSource, legs: list[Leg], **rules: object) -> Outcome:
        strategy = Strategy(
            underlying=Underlying.BTC, legs=legs, enter_at=time(9, 30), exit_at=time(17),
            signal=OiSignal.model_validate({"until": time(15)} | rules),
        )  # fmt: skip
        period = Period(first_day=DAY, last_day=DAY, capital=1000, slippage_pct=0)
        return Backtest(strategy, period, History(engine, source, TODAY)).run()

    return run


@pytest.mark.parametrize(("up", "kind", "sold"), [(True, "CE", 52_000), (False, "PE", 48_000)])
def test_a_backtest_enters_at_the_signal(run: Run, up: bool, kind: str, sold: float) -> None:
    source = a_day(up=up)
    spread = Leg(side="sell", option="CE", lots=1000, strike=Strike(by="steps", value=1))
    outcome = run(source, [buy(), spread])
    [trade] = outcome.trades
    assert trade.entered_at == minute(BREAK + 12)
    assert [(leg.kind, leg.strike) for leg in trade.legs] == [
        (kind, 51_000 if up else 49_000),
        (kind, sold),
    ]
    assert outcome.quiet == 0


@pytest.mark.parametrize(("up", "kind"), [(True, "CE"), (False, "PE")])
def test_a_backtest_enters_when_rsi_agrees(run: Run, up: bool, kind: str) -> None:
    source, rule = an_even_day(up=up), {"setup": "rsi", "rsi": {"stretched": 99}}
    [trade] = run(source, [buy()], **rule).trades
    assert trade.legs[0].kind == kind
    assert BREAK < trade.entered_at - minute(0) <= BREAK + 15


def test_a_day_without_a_signal_is_not_a_problem(run: Run) -> None:
    outcome = run(a_day(leave=False), [buy()])
    assert (outcome.trades, outcome.skipped, outcome.quiet) == ([], [], 1)


def test_missing_open_interest_is_reported(run: Run) -> None:
    source = a_day()
    for symbol in [name for name in source.prices if name.startswith("OI:")]:
        source.prices[symbol] = DayPrices.from_candles([])
    outcome = run(source, [buy()])
    assert outcome.trades == []
    assert "No open interest" in outcome.skipped[0].reason


# Live


class LiveFlow:
    """The same day, as it would arrive minute by minute."""

    def __init__(self) -> None:
        self.source = a_day(day=LIVE_DAY)
        self.problem: Exception | None = None
        self.stuck_at = 24 * 60

    def __call__(self, underlying: Underlying, expiry: date, now: datetime) -> Flow | None:
        assert expiry == LIVE_DAY
        if self.problem:
            raise self.problem
        until = int((now - at("00:00")).total_seconds() // 60)
        return flow_of(self.source, until=min(until, self.stuck_at), day=LIVE_DAY)


@pytest.fixture
def live(engine: Engine, db: Session) -> Iterator[tuple[Market, LiveFlow]]:
    market, flow = Market(engine, db), LiveFlow()
    market.runner._flows = flow
    yield market, flow
    if market.desk.worker is not None:
        market.desk.worker.close()


def waits(**rules: object) -> Strategy:
    given = {"underlying": "BTC", "enter_at": time(9, 30), "exit_at": time(17), "signal": RULE}
    leg = Leg(side="buy", option="CE", lots=10)
    return Strategy.model_validate(given | {"legs": [leg]} | rules)


def test_a_live_strategy_waits_for_the_signal(live: tuple[Market, LiveFlow]) -> None:
    market, _ = live
    market.start(waits())
    market.go("09:30")
    market.go("12:11")
    assert market.count(AutoDay) == 0
    market.go("12:12")
    day = market.day()
    assert day.state == "open"
    assert day.signal is not None
    assert (day.signal["minute"], day.signal["direction"]) == (BREAK + 12, "up")
    assert [symbol for symbol, *_ in market.legs()] == ["C-BTC-88000"]
    market.go("17:00")
    assert market.day().state == "done"


def test_a_live_strategy_buys_puts_on_the_way_down(live: tuple[Market, LiveFlow]) -> None:
    market, flow = live
    flow.source = a_day(up=False, day=LIVE_DAY)
    market.start(waits())
    market.go("12:12")
    assert [symbol for symbol, *_ in market.legs()] == ["P-BTC-88000"]


def test_a_quiet_day_is_noted_without_an_alert(live: tuple[Market, LiveFlow]) -> None:
    market, flow = live
    flow.source = a_day(leave=False, day=LIVE_DAY)
    market.start(waits())
    market.go("14:56")
    assert market.count(AutoDay) == 0
    market.go("15:00")
    day = market.day()
    assert (day.state, day.reason) == ("skipped", "The signal did not come")
    assert market.count(Alert) == 0


def test_a_signal_that_was_missed_is_not_made_up_for(live: tuple[Market, LiveFlow]) -> None:
    market, _ = live
    run = market.start(waits())
    market.go("12:30")
    day = market.day()
    assert day.state == "skipped"
    assert day.reason is not None and day.reason.startswith("The signal came at 12:12 and was")
    assert market.count(Alert) == 1
    market.db.refresh(run)
    assert run.considered == LIVE_DAY


def test_a_signal_from_before_the_start_is_left_alone(live: tuple[Market, LiveFlow]) -> None:
    market, _ = live
    market.desk.clock.now = at("12:14")
    market.start(waits())
    market.go("12:15")
    assert market.day().reason == "The signal came at 12:12, before this was started"
    assert market.count(Alert) == 0


def test_open_interest_that_does_not_come(live: tuple[Market, LiveFlow]) -> None:
    market, flow = live
    run = market.start(waits())
    flow.problem = NotYet()
    market.go("10:00")
    market.db.refresh(run)
    assert run.problem is None  # it is on its way
    flow.problem = HistoryError("Delta did not answer")
    market.go("10:01")
    market.db.refresh(run)
    assert run.problem == "Delta did not answer"
    flow.problem, flow.stuck_at = None, 10 * 60
    market.go("10:30")
    market.db.refresh(run)
    assert run.problem == "No new open interest since 10:00"
    market.go("15:11")
    day = market.day()
    assert (day.state, day.reason) == ("skipped", "No new open interest since 10:00")
    assert market.db.scalars(select(Alert)).one().title.endswith("no trade on 22 Dec")


# Reading the present day


def test_todays_book_asks_delta_once_for_each_row(engine: Engine) -> None:
    source = a_day(day=LIVE_DAY)
    asked: list[str] = []

    class Delta(FakeSource):
        def fetch(
            self, symbol: str, first: date, last: date, expiry: date | None
        ) -> dict[date, DayPrices]:
            asked.append(symbol)
            return source.fetch(symbol, first, last, expiry)

    with httpx.Client() as client:
        book = TodayBook(engine, client)
    book._delta = Delta()  # type: ignore[assignment]
    now = at("12:12") + timedelta(seconds=6)
    flow = book.flow(Underlying.BTC, LIVE_DAY, now)
    assert flow is not None and flow.minutes[-1] == BREAK + 12
    calls = len(asked)
    assert book.flow(Underlying.BTC, LIVE_DAY, now + timedelta(minutes=2)) is flow
    assert len(asked) == calls
    book._saved = {key: (0, item) for key, (_, item) in book._saved.items()}
    later = book.flow(Underlying.BTC, LIVE_DAY, now + timedelta(minutes=3))
    assert later is not None and later.minutes[-1] == BREAK + 15
    assert LIVE_DAY in book.expiries(Underlying.BTC, now)
    assert LIVE_DAY not in book.expiries(Underlying.BTC, at("17:31"))
