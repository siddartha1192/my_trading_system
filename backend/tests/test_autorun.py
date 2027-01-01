"""Strategies trading by themselves, through the real order engine on a small market."""

import contextlib
from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, func, select, update
from sqlalchemy.orm import Session

from tests.exchange import Desk, Killed, add_crypto
from trading.alerts.models import Alert
from trading.autorun.models import AutoDay, AutoLeg, AutoRun
from trading.autorun.prices import Chain, LiveOption, NoPrices
from trading.autorun.runner import StrategyRunner
from trading.backtest.definition import Leg, Strategy, Strike, Underlying
from trading.backtest.models import SavedStrategy
from trading.backtest.rules import Missing
from trading.backtest.templates import templates
from trading.core.config import IST
from trading.instruments.models import BrokerSymbol
from trading.orders.models import (
    Fill,
    OrderGroup,
    Position,
    RiskLimits,
    Trade,
)
from trading.orders.requests import CLOSE_ALL, NO_ENTRIES, halt, request_exit

DAY = date(2026, 12, 22)
STRIKES = range(85_000, 92_000, 1000)


def at(clock: str, day: date = DAY) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), IST)


class Market:
    """Strategies, an order worker and a risk monitor over prices the test controls.

    BTC is at 88,000. Every option trades at 500, bid and ask alike.
    """

    def __init__(self, engine: Engine, db: Session) -> None:
        self.desk = desk = Desk(engine, db)
        self.db = db
        self.engine = engine
        self.spot = 88_000.0
        self.is_down = False
        self.options: dict[str, tuple[int, LiveOption]] = {}
        for day in (DAY, DAY + timedelta(days=1), DAY + timedelta(days=2)):
            for strike in STRIKES:
                for kind in ("CE", "PE"):
                    symbol = f"{kind[0]}-BTC-{strike}-{day:%d%m%y}"
                    expires = at("17:30", day).astimezone(UTC)
                    row = add_crypto(db, symbol, str(strike), kind, expires, commit=False)
                    option = LiveOption(symbol, Underlying.BTC, kind, float(strike), day)
                    self.options[symbol] = (row, option)
                    desk.venue.prices[row] = ("500", "500")
        limits = db.get_one(RiskLimits, desk.account.id)
        limits.allow_naked_options = True
        db.commit()
        desk.clock.now = at("09:00")
        self.runner = self.new_runner()

    def new_runner(self) -> StrategyRunner:
        return StrategyRunner(self.engine, lambda _: self, self.desk.clock)

    # Prices

    def expiries(self, underlying: Underlying, first: date) -> list[date]:
        raise AssertionError("Delta has one every day")

    def chain(self, underlying: Underlying, expiry: date) -> Chain:
        if self.is_down:
            raise NoPrices("Delta did not answer")
        return Chain(self.spot, tuple(o for _, o in self.options.values() if o.expiry == expiry))

    def prices(self, options: Sequence[LiveOption]) -> dict[str, float]:
        if self.is_down:
            raise NoPrices("Delta did not answer")
        return {
            option.symbol: float(self.desk.venue.prices[self.options[option.symbol][0]][0])
            for option in options
        }

    def set(self, symbol: str, price: float) -> None:
        self.desk.venue.prices[self.options[symbol][0]] = (f"{price}", f"{price}")

    # Time

    def go(self, clock: str | None = None, steps: int = 3, day: date = DAY) -> None:
        """Move to a time, and let every process take some steps."""
        if clock is not None:
            self.desk.clock.now = at(clock, day)
        for _ in range(steps):
            self.runner.step()
            self.desk.step()
            self.desk.clock.forward(1)
        self.desk.watch()

    # What happened

    def start(self, strategy: Strategy, max_loss: int = 100) -> AutoRun:
        saved = SavedStrategy(name="Test", definition=strategy.model_dump(mode="json"))
        self.db.add(saved)
        self.db.flush()
        run = AutoRun(
            strategy_id=saved.id,
            account_id=self.desk.account.id,
            definition=saved.definition,
            name="Test",
            tag="Test",
            max_loss=Decimal(max_loss),
            slippage_pct=1.0,
            is_on=True,
            started_by="me",
            started_at=self.desk.clock(),
        )
        self.db.add(run)
        self.db.commit()
        return run

    def day(self) -> AutoDay:
        self.db.expire_all()
        return self.db.scalars(select(AutoDay).order_by(AutoDay.id.desc()).limit(1)).one()

    def legs(self) -> list[tuple[str, str, float | None, str | None]]:
        self.db.expire_all()
        return [
            (leg.symbol.removesuffix("-221226"), leg.state, leg.closed_price, leg.reason)
            for leg in self.db.scalars(select(AutoLeg).order_by(AutoLeg.id))
        ]

    def held(self) -> dict[int, Decimal]:
        self.db.expire_all()
        return {
            position.instrument_id: position.quantity
            for position in self.db.scalars(select(Position).where(Position.quantity != 0))
        }

    def count(self, table: Any) -> int:
        return self.db.scalar(select(func.count()).select_from(table)) or 0


@pytest.fixture
def market(engine: Engine, db: Session) -> Iterator[Market]:
    market = Market(engine, db)
    yield market
    if market.desk.worker is not None:
        market.desk.worker.close()


def straddle(leg: dict[str, Any] | None = None, **rules: Any) -> Strategy:
    legs = [Leg(side="sell", option=option, lots=10, **(leg or {})) for option in ("CE", "PE")]
    usual = {"enter_at": time(9, 30), "exit_at": time(17, 0)}
    return Strategy(underlying=Underlying.BTC, legs=legs, **(usual | rules))


CALL, PUT = "C-BTC-88000-221226", "P-BTC-88000-221226"


def test_a_day_from_entry_to_exit(market: Market) -> None:
    market.start(straddle())
    market.go("09:29")
    assert market.count(AutoDay) == 0
    market.go("09:30")
    assert market.day().state == "open"
    assert sorted(market.held().values()) == [-10, -10]
    market.set(CALL, 400)
    market.go("16:59", steps=1)
    assert market.day().state == "open"
    market.go("17:00")
    day = market.day()
    assert (day.state, day.reason) == ("done", "time")
    # The call gained 100 on 0.01 BTC. Each of four orders was charged 0.1.
    assert day.net == Decimal("0.6")
    assert day.fees == Decimal("0.4")
    assert market.held() == {}
    trade = market.db.get_one(Trade, day.trade_id)
    assert trade.closed_at is not None
    assert trade.strategy == "Test"
    titles = market.db.scalars(select(Alert.title).order_by(Alert.id)).all()
    assert titles == ["Test: opened", "Test: closed, +0.60 USD"]
    # Nothing more happens today, and tomorrow brings another trade.
    market.go("17:10")
    assert market.count(AutoDay) == 1
    market.go("09:30", day=DAY + timedelta(days=1))
    assert market.day().state == "open"
    assert market.day().day == DAY + timedelta(days=1)


def test_one_leg_is_stopped_and_the_other_goes_on(market: Market) -> None:
    market.start(straddle({"stop_pct": 30}, move_to_cost=True))
    market.go("09:30")
    market.set(CALL, 649)
    market.go()
    assert market.day().state == "open"
    assert len(market.held()) == 2
    market.set(CALL, 660)
    market.set(PUT, 450)
    market.go()
    assert market.legs() == [
        ("C-BTC-88000", "closed", 660, "stop"),
        ("P-BTC-88000", "open", None, None),
    ]
    assert market.held() == {market.options[PUT][0]: -10}
    # The other leg's stop has moved to its cost.
    market.set(PUT, 500)
    market.go()
    assert market.legs()[1] == ("P-BTC-88000", "closed", 500, "stop")
    assert market.day().state == "done"
    assert market.day().net == Decimal("-2.0")


def test_a_target_and_a_trailing_stop(market: Market) -> None:
    legs = [
        Leg(side="buy", option="CE", lots=10, target_pct=20),
        Leg(side="buy", option="PE", lots=10, stop_pct=10, trail=True),
    ]
    market.start(straddle().model_copy(update={"legs": legs}))
    market.go("09:30")
    market.set(CALL, 610)
    market.set(PUT, 700)
    market.go()
    assert market.legs()[0] == ("C-BTC-88000", "closed", 610, "target")
    market.set(PUT, 651)  # the stop has followed to 650
    market.go()
    assert market.legs()[1][1] == "open"
    market.set(PUT, 649)
    market.go()
    assert market.legs()[1] == ("P-BTC-88000", "closed", 649, "stop")


def test_a_leg_is_opened_again_when_its_price_returns(market: Market) -> None:
    market.start(straddle({"stop_pct": 30, "reentries": 1}))
    market.go("09:30")
    market.set(CALL, 700)
    market.go()
    market.set(CALL, 501)
    market.go()
    assert [leg[1] for leg in market.legs()] == ["closed", "open"]
    market.set(CALL, 499)
    market.go()
    assert [leg[1] for leg in market.legs()] == ["closed", "open", "open"]
    assert market.count(Trade) == 1
    # It was the only time that this is allowed.
    market.set(CALL, 700)
    market.go()
    market.set(CALL, 400)
    market.go()
    assert [leg[1] for leg in market.legs()] == ["closed", "open", "closed"]


def test_a_trade_waits_with_nothing_open(market: Market) -> None:
    """The order engine closes a trade that holds nothing, and adding to it opens it again."""
    market.start(straddle({"stop_pct": 30, "reentries": 1}))
    market.go("09:30")
    market.set(CALL, 700)
    market.set(PUT, 700)
    market.go()
    assert market.held() == {}
    trade = market.db.scalars(select(Trade)).one()
    assert trade.closed_at is not None
    assert market.day().state == "open"
    market.set(PUT, 480)
    market.go()
    market.db.expire_all()
    assert trade.closed_at is None
    assert market.held() == {market.options[PUT][0]: -10}
    market.go("17:00")
    assert (market.day().state, market.day().reason) == ("done", "time")
    market.db.expire_all()
    assert trade.closed_at is not None


def test_opening_again_at_once_picks_a_new_strike(market: Market) -> None:
    market.start(straddle({"stop_pct": 30, "reentries": 1, "reenter": "now"}))
    market.go("09:30")
    market.set(CALL, 700)
    market.spot = 89_100
    market.go(steps=4)
    assert market.legs()[2][:2] == ("C-BTC-89000", "open")


def test_the_whole_trade_has_a_stop_and_a_target(market: Market) -> None:
    market.start(straddle(stop=2))
    market.go("09:30")
    market.set(CALL, 690)  # down 1.90, and 0.20 in charges
    market.go()
    day = market.day()
    assert (day.state, day.reason) == ("done", "overall stop")
    assert market.held() == {}


def test_a_day_is_missed_if_nothing_was_running(market: Market) -> None:
    market.start(straddle())
    market.go("09:36")
    day = market.day()
    assert (day.state, day.reason) == ("skipped", "The system was not running at 09:30")
    assert market.count(OrderGroup) == 0
    # It was down for the whole of the next day too.
    market.db.execute(update(BrokerSymbol).values(verified_at=at("09:00", DAY + timedelta(days=2))))
    market.db.commit()
    market.go("09:30", day=DAY + timedelta(days=2))
    days = market.db.scalars(select(AutoDay).order_by(AutoDay.day)).all()
    assert [(day.day.day, day.state) for day in days] == [
        (22, "skipped"),
        (23, "skipped"),
        (24, "open"),
    ]


def test_starting_after_the_entry_time_waits_for_tomorrow(market: Market) -> None:
    market.desk.clock.now = at("12:00")
    market.start(straddle())
    market.go()
    assert market.count(AutoDay) == 0
    market.go("09:30", day=DAY + timedelta(days=1))
    assert market.count(AutoDay) == 1


def test_prices_that_come_back_in_time_are_used(market: Market) -> None:
    run = market.start(straddle())
    market.is_down = True
    market.go("09:30")
    market.db.refresh(run)
    assert run.problem == "Delta did not answer"
    assert market.count(AutoDay) == 0
    market.is_down = False
    market.go("09:33")
    market.db.refresh(run)
    assert run.problem is None
    assert market.day().state == "open"


def test_prices_that_stay_away_are_the_reason(market: Market) -> None:
    market.start(straddle())
    market.is_down = True
    market.go("09:30")
    market.go("09:36")
    assert (market.day().state, market.day().reason) == ("skipped", "Delta did not answer")


def test_it_leaves_on_time_without_prices(market: Market) -> None:
    market.start(straddle())
    market.go("09:30")
    market.is_down = True
    market.go("17:00")
    assert (market.day().state, market.day().reason) == ("done", "time")


def test_a_refused_entry_is_not_tried_again(market: Market) -> None:
    halt(market.db, level=NO_ENTRIES, reason="Pause", by="me", now=market.desk.clock())
    market.db.commit()
    market.start(straddle())
    market.go("09:30")
    market.go("09:32")
    assert market.day().state == "skipped"
    assert "Pause" in (market.day().reason or "")
    assert market.count(OrderGroup) == 1


def test_the_kill_switch_ends_the_trade_and_its_reentries(market: Market) -> None:
    market.start(straddle({"stop_pct": 30, "reentries": 3}))
    market.go("09:30")
    market.set(CALL, 700)
    market.go()
    halt(market.db, level=CLOSE_ALL, reason="Enough", by="me", now=market.desk.clock())
    market.db.commit()
    market.go(steps=4)
    assert (market.day().state, market.day().reason) == ("done", "kill switch")
    market.set(CALL, 400)
    market.go()
    assert market.held() == {}


def test_the_most_it_may_lose_is_enforced_by_the_risk_monitor(market: Market) -> None:
    market.start(straddle(), max_loss=5)
    market.go("09:30")
    market.set(CALL, 1100)
    market.go(steps=1)
    market.go(steps=4)
    assert (market.day().state, market.day().reason) == ("done", "loss limit")


def test_closing_by_hand_during_a_stop_closes_everything(market: Market) -> None:
    market.start(straddle({"stop_pct": 30}))
    market.go("09:30")
    market.set(CALL, 700)
    market.runner.step()  # asks for the call to be closed
    trade = market.db.scalars(select(Trade)).one()
    group, is_new = request_exit(
        market.db, trade, source="dashboard", by="me", note="Now", now=market.desk.clock()
    )
    market.db.commit()
    assert not is_new
    assert group.closes_all
    market.go(steps=4)
    assert market.held() == {}
    assert market.day().state == "done"
    assert [leg[3] for leg in market.legs()] == ["stop", "by hand"]


def test_a_second_stop_joins_the_exit_in_progress(market: Market) -> None:
    market.start(straddle({"stop_pct": 30}))
    market.go("09:30")
    call = market.options[CALL][0]
    market.set(CALL, 700)
    market.desk.venue.prices[call] = ("700", "")  # nobody sells, so it cannot be bought back
    market.go(steps=2)
    market.set(PUT, 660)
    market.go(steps=4)
    assert market.held() == {call: -10}
    market.set(CALL, 720)
    market.go(steps=4)
    assert market.held() == {}
    assert market.count(OrderGroup) == 2
    assert market.day().state == "done"


def test_it_carries_on_after_being_killed_at_any_step(market: Market) -> None:
    """A new process for every step of each part, with the order worker dying as well."""
    market.start(straddle({"stop_pct": 30, "reentries": 1}))

    def step(seconds: int) -> None:
        market.runner = market.new_runner()
        market.runner.step()
        with contextlib.suppress(Killed):
            market.desk.step()
        market.desk.die()
        market.desk.clock.forward(seconds)

    market.desk.clock.now = at("09:30")
    market.desk.broker.next = ["killed after sending", "killed after sending"]
    for _ in range(6):
        step(5)
    assert len(market.held()) == 2
    market.set(CALL, 700)
    market.desk.broker.next = ["killed before sending", "killed after sending"]
    for _ in range(5):
        step(35)
    market.set(CALL, 480)
    market.desk.broker.next = ["killed after sending"]
    for _ in range(4):
        step(5)
    assert sorted(market.held().values()) == [-10, -10]
    market.desk.clock.now = at("17:00")
    for _ in range(4):
        step(5)
    assert market.held() == {}
    assert market.day().state == "done"
    assert market.count(Trade) == 1
    assert market.count(Fill) == 6  # two opened, one stopped, one opened again, two closed
    assert market.day().net == Decimal("-2.6")  # 2.00 lost on the call, and six charges


def test_an_expired_leg_is_settled_and_the_next_day_starts(market: Market) -> None:
    market.start(straddle(hold_to_expiry=True, enter_at=time(17, 31)))
    market.go("17:31")
    tomorrow = DAY + timedelta(days=1)
    call, put = (market.options[f"{kind}-BTC-88000-231226"][0] for kind in ("C", "P"))
    assert market.held() == {call: -10, put: -10}
    market.go("17:30", day=tomorrow)
    assert market.day().state == "open"
    # The price at expiry comes late, and does not hold up the next trade.
    market.go("17:31", day=tomorrow)
    assert market.count(AutoDay) == 2
    market.desk.venue.settled = {call: Decimal(300), put: Decimal(0)}
    market.go("17:32", day=tomorrow)
    first = market.db.scalars(select(AutoDay).order_by(AutoDay.id)).first()
    assert first is not None
    assert (first.state, first.reason) == ("done", "expiry")
    # 10.00 received, 3.00 paid out, two orders at 0.1 and one settlement at 0.2
    assert first.net == Decimal("6.6")


def test_a_trade_that_stays_open_skips_the_next_entry(market: Market) -> None:
    leg = {"expiry": "next"}
    market.start(straddle(leg, exit_after_days=1))
    market.go("09:30")
    market.go("09:30", day=DAY + timedelta(days=1))
    assert market.count(AutoDay) == 1
    market.go("17:00", day=DAY + timedelta(days=1))
    assert market.day().state == "done"
    market.go("17:05", day=DAY + timedelta(days=1))
    assert market.count(AutoDay) == 1


def test_only_the_chosen_days_to_expiry_are_traded(market: Market) -> None:
    run = market.start(straddle(days_to_expiry=[1]))
    market.go("09:30")
    assert market.count(AutoDay) == 0
    market.db.refresh(run)
    assert run.considered == DAY


def test_switched_off_it_ends_the_open_trade_only(market: Market) -> None:
    run = market.start(straddle({"stop_pct": 30, "reentries": 1}))
    market.go("09:30")
    market.db.refresh(run)
    run.is_on = False
    market.db.commit()
    market.set(CALL, 700)
    market.go()
    market.set(CALL, 400)
    market.go()
    assert [leg[1] for leg in market.legs()] == ["closed", "open"]
    market.go("17:00")
    assert market.day().state == "done"
    market.go("09:30", day=DAY + timedelta(days=1))
    assert market.count(AutoDay) == 1


def test_a_stopped_wing_seller_is_judged_with_its_wings(market: Market) -> None:
    """Without permission to sell uncovered, a covered leg can still be opened again."""
    limits = market.db.get_one(RiskLimits, market.desk.account.id)
    limits.allow_naked_options = False
    market.db.commit()
    legs = [
        Leg(side="sell", option="CE", lots=10, stop_pct=30, reentries=1),
        Leg(side="buy", option="CE", lots=10, strike=Strike(by="steps", value=2)),
    ]
    market.start(straddle().model_copy(update={"legs": legs}))
    market.go("09:30")
    assert market.day().state == "open"
    market.set(CALL, 700)
    market.go()
    market.set(CALL, 450)
    market.go()
    assert [leg[1] for leg in market.legs()] == ["closed", "open", "open"]


def test_two_legs_on_one_contract_share_an_order(market: Market) -> None:
    legs = [
        Leg(side="sell", option="CE", lots=10, stop_pct=20),
        Leg(side="sell", option="CE", lots=5, stop_pct=50),
    ]
    market.start(straddle().model_copy(update={"legs": legs}))
    market.go("09:30")
    call = market.options[CALL][0]
    assert market.held() == {call: -15}
    market.set(CALL, 610)
    market.go()
    assert market.held() == {call: -5}
    market.set(CALL, 800)
    market.go()
    assert market.held() == {}
    day = market.day()
    legs_net = sum(leg.result for leg in market.db.scalars(select(AutoLeg)))
    assert float(day.net or 0) == pytest.approx(legs_net)


def test_an_unfilled_entry_is_closed_and_reported(market: Market) -> None:
    market.start(straddle())
    market.desk.broker.refuse = {market.options[PUT][0]}
    market.go("09:30", steps=6)
    assert market.held() == {}
    assert (market.day().state, market.day().reason) == ("done", "incomplete")


def test_strikes_by_premium_and_delta(market: Market) -> None:
    for strike in STRIKES:
        market.set(f"C-BTC-{strike}-221226", 100 + (91_000 - strike) / 10)
        market.set(f"P-BTC-{strike}-221226", 100 + (strike - 85_000) / 10)
    legs = [
        Leg(side="sell", option="CE", lots=10, strike=Strike(by="premium", value=190)),
        Leg(side="sell", option="PE", lots=10, strike=Strike(by="percent", value=2)),
    ]
    market.start(straddle().model_copy(update={"legs": legs}))
    market.go("09:30")
    assert [leg[0] for leg in market.legs()] == ["C-BTC-90000", "P-BTC-86000"]


def test_a_losing_trade_does_not_block_the_next_days(market: Market) -> None:
    """The limit chosen at the start is the account's own, which falls with every loss."""
    market.start(straddle(), max_loss=100)
    market.go("09:30")
    market.set(CALL, 900)
    market.go("17:00")
    assert market.day().net is not None and market.day().net < 0
    tomorrow = DAY + timedelta(days=1)
    market.db.execute(update(BrokerSymbol).values(verified_at=at("09:00", tomorrow)))
    market.db.commit()
    market.go("09:30", day=tomorrow)
    second = market.day()
    assert second.day == tomorrow
    assert second.state == "open", second.reason
    limit = market.db.get_one(Trade, second.trade_id).stop_loss
    assert limit is not None and 90 < limit < 99  # 1% of 10,000, less the loss and a little room


@pytest.mark.parametrize(
    ("reason", "expiry"),
    [
        ("overall stop", date(2027, 4, 27)),  # the next month at once, with 29 days left
        ("expiry", None),  # back to the schedule: nothing is 30 to 40 days away
    ],
)
def test_a_monthly_cycle_goes_on_from_its_last_trade(
    market: Market, monkeypatch: pytest.MonkeyPatch, reason: str, expiry: date | None
) -> None:
    run = market.start(straddle(stop=5))
    market.go("09:30")
    market.set(CALL, 2000)
    market.go("10:00")
    assert market.day().state == "done"
    # The same trade, as if it had been a Batman for March.
    batman = next(rules for name, _, rules in templates(Underlying.NIFTY) if name == "Batman")
    market.day().reason = reason
    market.db.execute(update(AutoLeg).values(expiry=date(2027, 3, 30)))
    market.db.execute(update(AutoRun).values(definition=batman.model_dump(mode="json")))
    market.db.commit()
    asked: list[Any] = []

    def make_plan(prices: Any, strategy: Strategy, now: datetime, wanted: date | None) -> Any:
        asked.append(wanted)
        raise Missing("Enough was seen")

    months = [date(2027, 3, 30), date(2027, 4, 27), date(2027, 6, 29)]
    monkeypatch.setattr(market, "expiries", lambda _, first: [d for d in months if d >= first])
    monkeypatch.setattr("trading.autorun.plan.make_plan", make_plan)
    market.desk.clock.now = at("10:00", date(2027, 3, 9))
    market.runner.step()
    assert set(asked) == ({expiry} if expiry else set())
    market.db.expire_all()
    assert run.considered == (date(2027, 3, 9) if expiry is None else date(2027, 3, 8))
