"""Trades saved strategies by itself.

It decides, and the order engine does the rest: every order goes through the same queue,
risk checks and kill switch as one placed by hand.

Nothing is kept in memory between steps. A decision and the order it leads to are saved
together, so the process can end at any point and carry on from there. An entry that was
missed is reported and not made up for, because its price has gone.
"""

import logging
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import Engine, exists, func, or_, select
from sqlalchemy.orm import Session

from trading.alerts.service import raise_alert
from trading.autorun import plan
from trading.autorun.models import (
    DONE,
    ENTERING,
    LEAVING,
    OPEN,
    SKIPPED,
    UNFINISHED,
    AutoDay,
    AutoLeg,
    AutoRun,
)
from trading.autorun.plan import Choice, UnknownContract
from trading.autorun.prices import LiveOption, LivePrices, NoPrices, Prices
from trading.backtest.definition import Strategy, Underlying
from trading.backtest.history import HistoryError, to_minute
from trading.backtest.rules import FILL_WITHIN, LegLimits, Missing, TradeLimits, is_back_at_cost
from trading.core.config import IST
from trading.core.service import run_until_stopped
from trading.instruments.models import Market
from trading.instruments.sync import SyncAlreadyRunning, sync_market
from trading.market_data.calendar import is_open
from trading.oi import signal as oi
from trading.oi.book import NotYet, TodayBook, why_missing
from trading.oi.flow import STEP, Flow
from trading.orders.contracts import Contract
from trading.orders.models import (
    ACTIVE_GROUPS,
    Account,
    Fill,
    Order,
    OrderGroup,
    OrderLeg,
    Position,
    Purpose,
    Trade,
)
from trading.orders.requests import BadRequest, request_entry, request_exit

log = logging.getLogger(__name__)

NAME = "strategies"
SOURCE = "strategy"
_GRACE = timedelta(minutes=FILL_WITHIN)
_OLD = 10  # minutes. India's chains come every three.
_SEEN_EVERY = timedelta(seconds=10)
_REFRESH_EVERY = timedelta(minutes=10)
_LIVE = ("opening", "open", "closing")

# How a trade ended, from what asked the order engine to close it.
_ENDED_BY = {
    "dashboard": "by hand",
    "telegram": "by hand",
    "stop_loss": "loss limit",
    "kill_switch": "kill switch",
    "unwind": "incomplete",
    "tradingview": "signal",
}
REASONS = {
    "stop": "Stop loss",
    "target": "Target",
    "time": "Exit time",
    "expiry": "Expired",
    "overall stop": "Stop for the whole trade",
    "overall target": "Target for the whole trade",
    "by hand": "Closed by hand",
    "loss limit": "Reached the most it may lose",
    "kill switch": "Kill switch",
    "incomplete": "Only part of it could be bought or sold",
    "outside": "Closed outside this system",
    "signal": "TradingView alert",
}
QUIET = "The signal did not come"

type Flows = Callable[[Underlying, date, datetime], Flow | None]


@dataclass(frozen=True, slots=True)
class _Filled:
    quantity: Decimal
    price: float
    fee: float
    at: datetime


class StrategyRunner:
    def __init__(
        self,
        engine: Engine,
        prices: Callable[[Underlying], LivePrices],
        clock: Callable[[], datetime],
        refresh_contracts: Callable[[], None] = lambda: None,
        flows: Flows = lambda *_: None,
    ) -> None:
        """`flows` returns today's open interest, or raises NotYet instead of waiting."""
        self._engine = engine
        self._prices = prices
        self._clock = clock
        self._refresh_contracts = refresh_contracts
        self._flows = flows
        self._refreshed_at: datetime | None = None

    def step(self) -> None:
        unfinished = exists().where(AutoDay.run_id == AutoRun.id, AutoDay.state.in_(UNFINISHED))
        with Session(self._engine) as session:
            ids = session.scalars(
                select(AutoRun.id).where(or_(AutoRun.is_on, unfinished)).order_by(AutoRun.id)
            ).all()
        failed: Exception | None = None
        for run_id in ids:
            try:
                self._follow(run_id)
                self._consider(run_id)
                self._retire(run_id)
            except Exception as exc:  # one strategy's trouble must not stop the others
                log.exception("strategy run %d could not be handled", run_id)
                failed = exc
        if failed is not None:
            raise failed

    # Entering

    def _consider(self, run_id: int) -> None:
        """Enter today's trade if it is time to."""
        now = self._clock()
        today = now.astimezone(IST).date()
        with Session(self._engine) as session:
            run = _lock(session, run_id)
            if run.seen_at is None or now - run.seen_at > _SEEN_EVERY:
                run.seen_at = now
            strategy = Strategy.model_validate(run.definition)
            wants = run.is_on and self._is_due(session, run, strategy, now, today)
            session.commit()
            if not wants:
                return
            account_id, tag, name, begun = run.account_id, run.tag, run.name, run.started_at
            max_loss = plan.loss_limit(session, account_id, run.max_loss, now)
            last = session.execute(
                select(AutoLeg.expiry, AutoDay.reason)
                .join(AutoDay, AutoDay.id == AutoLeg.day_id)
                .where(AutoDay.run_id == run_id, AutoLeg.opened_at.is_not(None))
                .order_by(AutoLeg.id.desc())
                .limit(1)
            ).one_or_none()
        expiry: date | None = None
        prices = self._prices(strategy.underlying)
        allowed = strategy.days_to_expiry
        problem = ""
        reading: oi.Reading | None = None
        # A signal belongs to the contracts of when it began to look, as in a backtest.
        moment = plan.entry_time(strategy, today) if strategy.signal else now
        try:
            if allowed and plan.days_to_expiry(prices, strategy, moment) not in allowed:
                self._note(run_id, None, considered=today)
                return
            if strategy.cycle is not None:
                first_day = begun.astimezone(IST).date()
                expiry = plan.cycle_expiry(
                    prices, strategy, now, first_day, *(last or (None, None))
                )
                if expiry is None:
                    self._note(run_id, None, considered=today)
                    return
            if strategy.signal is not None:
                reading = self._signal(run_id, prices, strategy, begun, now)
                if reading is None:
                    return
                strategy = strategy.pointing(reading.direction == "up")
            chosen = plan.make_plan(prices, strategy, now, expiry)
            with Session(self._engine) as session:
                known = plan.find_contracts(session, strategy, chosen.choices, now)
            request = plan.make_request(
                strategy,
                chosen.choices,
                known,
                account_id=account_id,
                tag=tag,
                name=f"{name}, {today:%d %b}",
                max_loss=max_loss,
            )
            request.check()
        except (NoPrices, Missing, BadRequest, HistoryError) as exc:
            problem = str(exc)
        except UnknownContract as exc:
            problem = f"{exc} is not in the contract list yet"
            self._refresh(strategy, now)
        if problem:
            # It is tried again until the entry window ends.
            self._note(run_id, problem)
            return

        with Session(self._engine) as session:
            run = _lock(session, run_id)
            if not run.is_on or (run.considered is not None and run.considered >= today):
                return
            day = AutoDay(run_id=run.id, day=today, state=ENTERING, spot=chosen.spot)
            day.signal = oi.as_json(reading) if reading else None
            group, _ = request_entry(
                session,
                request,
                key=f"auto:{run.id}:{today}",
                source=SOURCE,
                by=run.started_by,
                now=now,
            )
            day.trade_id = group.trade_id
            session.add(day)
            session.flush()
            for choice in chosen.choices:
                ends_at = plan.exit_time(strategy, today, choice.expires_at)
                reentries = strategy.legs[choice.leg].reentries
                contract = known[choice.option.symbol]
                session.add(_new_leg(day, strategy, choice, contract, group, ends_at, reentries))
            run.considered, run.problem = today, None
            session.commit()
        log.info("strategy run %d: entry requested for %s", run_id, today)

    def _signal(
        self, run_id: int, prices: LivePrices, strategy: Strategy, begun: datetime, now: datetime
    ) -> oi.Reading | None:
        """The signal to trade at this moment. None if it has not come, or is over."""
        rule = strategy.signal
        assert rule is not None
        today = now.astimezone(IST).date()
        midnight = datetime.combine(today, datetime.min.time(), IST)
        first, last = (
            to_minute(moment) - to_minute(midnight)
            for moment in (plan.entry_time(strategy, today), plan.last_entry(strategy, today))
        )
        try:
            flow = self._flows(strategy.underlying, plan.first_expiry(prices, strategy, today), now)
        except NotYet:
            return None
        if flow is None:
            raise Missing(why_missing(strategy.underlying))
        found = oi.first_signal(flow, rule, first, last)
        if found is None:
            seen = int(flow.minutes[-1])
            if seen + STEP > last:
                self._pass(run_id, today, QUIET)
                return None
            old = None
            if to_minute(now) - to_minute(midnight) - seen > _OLD:
                old = f"No new open interest since {seen // 60:02}:{seen % 60:02}"
            self._note(run_id, old)
            return None
        came = midnight + timedelta(minutes=found.minute)
        if came < begun - timedelta(minutes=1):
            self._pass(run_id, today, f"The signal came at {came:%H:%M}, before this was started")
            return None
        if now - came > _GRACE:
            with Session(self._engine) as session:
                run = _lock(session, run_id)
                why = run.problem or "nothing was running then, or the last trade was still open"
                reason = f"The signal came at {came:%H:%M} and was missed: {why}"
                self._skip(session, run, today, reason)
                run.considered, run.problem = today, None
                session.commit()
            return None
        return found

    def _pass(self, run_id: int, day: date, reason: str) -> None:
        """A day without a trade, as it should be. Nobody needs an alert about it."""
        with Session(self._engine) as session:
            run = _lock(session, run_id)
            if run.considered is None or run.considered < day:
                session.add(AutoDay(run_id=run.id, day=day, state=SKIPPED, reason=reason))
                run.considered, run.problem = day, None
            session.commit()

    def _retire(self, run_id: int) -> None:
        """A run that an alert started has only one trade, so then it is over."""
        with Session(self._engine) as session:
            run = _lock(session, run_id)
            if run.signal_id is None or not run.is_on or run.considered is None:
                return
            open_day = exists().where(AutoDay.run_id == run.id, AutoDay.state.in_(UNFINISHED))
            if not session.scalar(select(open_day)):
                run.is_on, run.stopped_at = False, self._clock()
                session.commit()

    def _is_due(
        self, session: Session, run: AutoRun, strategy: Strategy, now: datetime, today: date
    ) -> bool:
        """Settle everything that can be decided without prices."""
        started = run.started_at.astimezone(IST).date()
        first = run.considered + timedelta(days=1) if run.considered else started
        clock = f"{plan.last_entry(strategy, today).astimezone(IST):%H:%M}"
        for back in range((today - first).days, 0, -1):
            day = today - timedelta(days=back)
            run.considered = day
            missed = plan.last_entry(strategy, day) >= run.started_at
            # Whether the days to expiry were right is no longer known, so nothing is said.
            only_some = strategy.days_to_expiry or strategy.cycle
            if missed and plan.trades_on(strategy, day) and not only_some:
                self._skip(session, run, day, f"The system was not running at {clock}")
        due, last = plan.entry_time(strategy, today), plan.last_entry(strategy, today)
        if now < due or (run.considered is not None and run.considered >= today):
            return False
        if last < run.started_at or not plan.trades_on(strategy, today):
            run.considered = today
            return False
        # After the last row of open interest is due, there is one more grace period for it.
        late = now - last > (_GRACE if strategy.signal is None else 2 * _GRACE)
        waiting = False
        for state, ends_at, expires_at in session.execute(
            select(AutoDay.state, func.max(AutoLeg.ends_at), func.max(AutoLeg.expires_at))
            .join(AutoLeg, AutoLeg.day_id == AutoDay.id)
            .where(
                AutoDay.run_id == run.id,
                AutoDay.state.in_(UNFINISHED),
                or_(AutoLeg.state.in_(_LIVE), AutoLeg.waits),
            )
            .group_by(AutoDay.id)
        ).tuples():
            if ends_at > last and state != LEAVING:
                # As in a backtest: one trade at a time, and the next day starts afresh.
                run.considered = today
                return False
            # What has expired only waits for its settlement price.
            waiting |= expires_at > now
        if late:
            reason = run.problem or f"The system was not running at {clock}"
            if waiting:
                reason = "The last trade had not closed yet"
            self._skip(session, run, today, reason)
            run.considered, run.problem = today, None
            return False
        return not waiting

    def _skip(self, session: Session, run: AutoRun, day: date, reason: str) -> None:
        session.add(AutoDay(run_id=run.id, day=day, state=SKIPPED, reason=reason))
        raise_alert(session, f"{run.name}: no trade on {day:%d %b}", reason)

    def _note(self, run_id: int, problem: str | None, *, considered: date | None = None) -> None:
        with Session(self._engine) as session:
            run = _lock(session, run_id)
            if run.problem != problem:
                run.problem = problem
            if considered is not None:
                run.considered = considered
            session.commit()

    def _refresh(self, strategy: Strategy, now: datetime) -> None:
        """Delta adds strikes during the day, when the price moves a lot."""
        recent = self._refreshed_at is not None and now - self._refreshed_at < _REFRESH_EVERY
        if strategy.underlying.market == Market.CRYPTO and not recent:
            self._refreshed_at = now
            self._refresh_contracts()

    # Following an open trade

    def _follow(self, run_id: int) -> None:
        with Session(self._engine) as session:
            run = _lock(session, run_id)
            strategy = Strategy.model_validate(run.definition)
            ids = []
            for day in session.scalars(
                select(AutoDay)
                .where(AutoDay.run_id == run_id, AutoDay.state.in_(UNFINISHED))
                .order_by(AutoDay.id)
            ).all():
                self._catch_up(session, run, strategy, day)
                if day.state == OPEN:
                    ids.append(day.id)
            session.commit()
        for day_id in ids:
            self._watch(run_id, strategy, day_id)

    def _catch_up(self, session: Session, run: AutoRun, strategy: Strategy, day: AutoDay) -> None:
        """Take over what the order engine has done since the last step."""
        now = self._clock()
        legs = _legs(session, day)
        assert day.trade_id is not None
        trade = session.get_one(Trade, day.trade_id)
        for leg in legs:
            if leg.state == "opening":
                self._check_opened(session, strategy, leg)
        wanted: dict[tuple[int, int], Decimal] = defaultdict(Decimal)
        for leg in legs:
            if leg.state == "closing" and leg.exit_group_id is not None:
                wanted[leg.exit_group_id, leg.instrument_id] += leg.quantity
        if day.state == OPEN and (reason := self._closed_from_outside(session, trade)):
            day.state, day.reason = LEAVING, reason
        for leg in legs:
            if leg.state in ("open", "closing"):
                self._check_closed(session, trade, leg, wanted)
                if leg.state == "closed" and leg.reason == "stop" and leg.reentries:
                    leg.waits = day.state == OPEN and run.is_on and now < leg.ends_at
        if day.state == ENTERING and not any(leg.state == "opening" for leg in legs):
            self._begin(session, run, strategy, day, legs)
        if day.state in (LEAVING, DONE, SKIPPED):
            for leg in legs:
                leg.waits = False
        busy = any(leg.state in _LIVE or leg.waits for leg in legs)
        if day.state in (OPEN, LEAVING) and not busy and trade.closed_at is not None:
            self._end(session, run, day, legs, trade)

    def _check_opened(self, session: Session, strategy: Strategy, leg: AutoLeg) -> None:
        group = session.get_one(OrderGroup, leg.entry_group_id)
        if group.state in ACTIVE_GROUPS:
            return
        ordered = _order_leg(session, group.id, leg.instrument_id)
        filled = _filled(session, ordered)
        if filled is None:
            leg.state = "failed"
            return
        # Legs that picked the same contract share what was filled.
        got = leg.quantity * filled.quantity / ordered.quantity
        leg.units *= float(got / leg.quantity)
        leg.fees = filled.fee * float(got / filled.quantity)
        leg.quantity = got
        leg.state, leg.opened_at, leg.opened_price = "open", filled.at, filled.price
        leg.last = filled.price
        _store(leg, LegLimits.at_entry(strategy.legs[leg.leg], filled.price))

    def _closed_from_outside(self, session: Session, trade: Trade) -> str | None:
        """Why the whole trade is being closed, if that was not decided here."""
        query = select(OrderGroup).where(
            OrderGroup.trade_id == trade.id,
            OrderGroup.purpose == Purpose.EXIT,
            OrderGroup.closes_all,
        )
        if trade.closed_at is None:
            query = query.where(OrderGroup.state.in_(ACTIVE_GROUPS))
        group = session.scalars(query.order_by(OrderGroup.id.desc()).limit(1)).first()
        # A partial exit that somebody else extended to everything still carries our name.
        return None if group is None else _ENDED_BY.get(group.source, "by hand")

    def _check_closed(
        self,
        session: Session,
        trade: Trade,
        leg: AutoLeg,
        wanted: dict[tuple[int, int], Decimal],
    ) -> None:
        if leg.state == "closing":
            assert leg.exit_group_id is not None
            group = session.get_one(OrderGroup, leg.exit_group_id)
            if group.state in ACTIVE_GROUPS:
                return
            filled = _filled(session, _order_leg(session, group.id, leg.instrument_id))
            if filled and filled.quantity >= wanted[group.id, leg.instrument_id]:
                self._close_leg(leg, filled, leg.reason or "")
                return
        position = session.get_one(Position, (trade.id, leg.instrument_id), populate_existing=True)
        if position.quantity != 0:
            if leg.state == "closing":  # it ended early, so the next step decides again
                leg.state, leg.exit_group_id, leg.reason = "open", None, None
            return
        # It is gone without having been asked for here.
        last = session.scalars(
            select(Fill)
            .where(
                Fill.trade_id == trade.id,
                Fill.instrument_id == leg.instrument_id,
                Fill.side != leg.side,
            )
            .order_by(Fill.id.desc())
            .limit(1)
        ).one()
        if last.order_id is None:
            reason = "expiry" if last.source == "settlement" else "outside"
            by_fill = _Filled(last.quantity, float(last.price), float(last.fee), last.at)
            self._close_leg(leg, by_fill, reason)
            return
        order = session.get_one(Order, last.order_id)
        ordered = session.get_one(OrderLeg, order.leg_id)
        by_group = _filled(session, ordered)
        assert by_group is not None
        source = session.get_one(OrderGroup, ordered.group_id).source
        self._close_leg(leg, by_group, _ENDED_BY.get(source, leg.reason or "by hand"))

    def _close_leg(self, leg: AutoLeg, filled: _Filled, reason: str) -> None:
        leg.state, leg.reason = "closed", reason
        leg.closed_at, leg.closed_price = filled.at, filled.price
        leg.fees += filled.fee * float(min(leg.quantity / filled.quantity, Decimal(1)))

    def _begin(
        self,
        session: Session,
        run: AutoRun,
        strategy: Strategy,
        day: AutoDay,
        legs: Sequence[AutoLeg],
    ) -> None:
        group = session.get_one(OrderGroup, legs[0].entry_group_id)
        opened = [leg for leg in legs if leg.opened_at is not None]
        if not opened:
            # The order engine has already sent an alert about it.
            day.state, day.reason = SKIPPED, group.outcome
            return
        day.entered_at = max(leg.opened_at for leg in opened if leg.opened_at)
        trade = session.get_one(Trade, group.trade_id)
        if reason := self._closed_from_outside(session, trade):
            day.state, day.reason = LEAVING, reason
            return
        premium = sum(leg.sign * leg.units * (leg.opened_price or 0) for leg in opened)
        limits = TradeLimits.at_entry(strategy, premium)
        day.state, day.stop, day.target = OPEN, limits.stop, limits.target
        lines = [
            f"{'Bought' if leg.side == 'buy' else 'Sold'} {leg.lots} x {leg.symbol}"
            f" at {leg.opened_price:,.2f}"
            for leg in opened
        ]
        raise_alert(session, f"{run.name}: opened", "\n".join(lines))

    def _end(
        self,
        session: Session,
        run: AutoRun,
        day: AutoDay,
        legs: Sequence[AutoLeg],
        trade: Trade,
    ) -> None:
        closed = [leg for leg in legs if leg.closed_at is not None]
        last = max(closed, key=lambda leg: (leg.closed_at, leg.id), default=None)
        day.exited_at = last.closed_at if last else trade.closed_at
        day.reason = day.reason or (last.reason if last else None)
        # The account's own books, which every fill has gone through.
        realised, fees = session.execute(
            select(
                func.coalesce(func.sum(Position.realised), 0),
                func.coalesce(func.sum(Position.fees), 0),
            ).where(Position.trade_id == trade.id)
        ).one()
        day.net, day.fees, day.state = realised - fees, fees, DONE
        day.worst = min(day.worst, float(day.net))
        if day.reason == "signal":
            why = "A TradingView alert closed it, which a backtest does not know about"
            day.comparison = {"status": "failed", "reason": why}
        currency = session.get_one(Account, run.account_id).currency
        raise_alert(
            session,
            f"{run.name}: closed, {day.net:+,.2f} {currency}",
            f"{REASONS.get(day.reason or '', day.reason or '')}. Charges were {fees:,.2f}.",
        )

    def _watch(self, run_id: int, strategy: Strategy, day_id: int) -> None:
        """Compare an open trade with its rules, and close or open what they say."""
        now = self._clock()
        source = self._prices(strategy.underlying)
        with Session(self._engine, expire_on_commit=False) as session:
            legs = _legs(session, session.get_one(AutoDay, day_id))
        problem = None
        known: dict[str, float] = {}
        again: dict[int, Choice | None] = {}
        try:
            held = [
                _option(strategy, leg)
                for leg in legs
                if (leg.state in _LIVE or leg.waits) and now < leg.expires_at
            ]
            if held and (strategy.underlying.market == Market.CRYPTO or is_open(now)):
                known = source.prices(held)
                again = self._choose_again(source, strategy, legs, now)
        except NoPrices as exc:
            problem = str(exc)
        with Session(self._engine) as session:
            run = _lock(session, run_id)
            day = session.get_one(AutoDay, day_id)
            if run.problem != problem:
                run.problem = problem
            # Prices may be missing, but the time to leave still counts.
            self._decide(session, run, strategy, day, known, again, now)
            session.commit()

    def _choose_again(
        self, source: LivePrices, strategy: Strategy, legs: Sequence[AutoLeg], now: datetime
    ) -> dict[int, Choice | None]:
        """Pick new contracts for stopped legs that are opened again at once."""
        found: dict[int, Choice | None] = {}
        for leg in legs:
            if leg.waits and strategy.legs[leg.leg].reenter == "now":
                try:
                    # A strategy that follows a signal may have been turned around.
                    way = strategy.pointing(leg.kind == strategy.legs[leg.leg].option)
                    expiry = leg.expiry if strategy.cycle else None
                    found[leg.id] = plan.choose(source, way, leg.leg, now, expiry)[0]
                except Missing:
                    found[leg.id] = None  # it can no longer be opened, so it stays closed
        return found

    def _decide(
        self,
        session: Session,
        run: AutoRun,
        strategy: Strategy,
        day: AutoDay,
        known: dict[str, float],
        again: dict[int, Choice | None],
        now: datetime,
    ) -> None:
        legs = _legs(session, day)
        assert day.trade_id is not None
        trade = session.get_one(Trade, day.trade_id)
        closing: dict[int, str] = {}  # by leg id
        for leg in legs:
            if leg.state != "open" or now >= leg.expires_at:
                continue  # after expiry the order engine settles it
            if now >= leg.ends_at:
                closing[leg.id] = "time"
            elif (price := known.get(leg.symbol)) is not None:
                leg.last = price
                limits = _limits(strategy, leg)
                found = limits.check(price, price, price)
                _store(leg, limits)
                if found is not None:
                    closing[leg.id] = found[0]
        if strategy.move_to_cost and "stop" in closing.values():
            for leg in legs:
                if leg.state == "open" and leg.id not in closing:
                    limits = _limits(strategy, leg)
                    limits.move_to_cost()
                    _store(leg, limits)

        live = [leg for leg in legs if leg.state in ("opening", "open") and now < leg.expires_at]
        if not live and not any(leg.waits for leg in legs):
            return  # only settlement prices are missing
        overall = TradeLimits(day.stop, day.target, strategy.trail, day.peak, day.worst)
        reason = overall.check(sum(leg.result for leg in legs))
        day.peak, day.worst = overall.peak, overall.worst
        if reason is None and live and all(closing.get(leg.id) == "time" for leg in live):
            reason = "time"
        if reason is not None:
            self._leave(session, run, day, trade, legs, closing, reason, now)
        elif closing:
            self._close_some(session, run, trade, legs, closing, now)
        for leg in legs:
            if leg.waits:
                self._reopen(session, run, strategy, day, trade, legs, leg, known, again, now)

    def _leave(
        self,
        session: Session,
        run: AutoRun,
        day: AutoDay,
        trade: Trade,
        legs: Sequence[AutoLeg],
        closing: dict[int, str],
        reason: str,
        now: datetime,
    ) -> None:
        day.state, day.reason = LEAVING, reason
        for leg in legs:
            leg.waits = False
        if not any(leg.state in _LIVE for leg in legs):
            return  # everything was closed already, and was waiting to be opened again
        group, _ = request_exit(
            session, trade, source=SOURCE, by=run.started_by, note=REASONS[reason], now=now
        )
        for leg in legs:
            if leg.state == "open":
                leg.state, leg.exit_group_id = "closing", group.id
                leg.reason = closing.get(leg.id, reason)

    def _close_some(
        self,
        session: Session,
        run: AutoRun,
        trade: Trade,
        legs: Sequence[AutoLeg],
        closing: dict[int, str],
        now: datetime,
    ) -> None:
        chosen = [leg for leg in legs if leg.id in closing]
        only: dict[int, Decimal] = defaultdict(Decimal)
        for leg in chosen:
            only[leg.instrument_id] += leg.quantity
        note = "; ".join(f"{REASONS[closing[leg.id]]} on {leg.symbol}" for leg in chosen)
        group, _ = request_exit(
            session, trade, source=SOURCE, by=run.started_by, note=note, now=now, only=only
        )
        for leg in chosen:
            leg.state, leg.exit_group_id, leg.reason = "closing", group.id, closing[leg.id]

    def _reopen(
        self,
        session: Session,
        run: AutoRun,
        strategy: Strategy,
        day: AutoDay,
        trade: Trade,
        legs: Sequence[AutoLeg],
        old: AutoLeg,
        known: dict[str, float],
        again: dict[int, Choice | None],
        now: datetime,
    ) -> None:
        rule = strategy.legs[old.leg]
        if day.state != OPEN or not run.is_on or now >= old.ends_at:
            old.waits = False
            return
        choice: Choice | None
        if rule.reenter == "now":
            if old.id not in again:
                return  # no prices this time
            choice = again[old.id]
        else:
            price, cost = known.get(old.symbol), old.opened_price
            if price is None or cost is None or not is_back_at_cost(rule, cost, price, price):
                return
            choice = Choice(old.leg, _option(strategy, old), old.expires_at)
        if choice is None:
            old.waits = False
            return
        try:
            contracts = plan.find_contracts(session, strategy, [choice], now)
        except UnknownContract:
            self._refresh(strategy, now)
            return
        contract = contracts[choice.option.symbol]
        old.waits = False
        if any(
            leg.instrument_id == contract.id and leg.side != rule.side and leg.state in _LIVE
            for leg in legs
        ):
            return  # they would cancel out
        request = plan.make_request(
            strategy,
            [choice],
            contracts,
            account_id=run.account_id,
            tag=run.tag,
            name=trade.name,
            max_loss=run.max_loss if trade.stop_loss is None else trade.stop_loss,
            on_incomplete="keep",
        )
        number = sum(leg.leg == old.leg for leg in legs) + 1
        note = f"Opening leg {old.leg + 1} again"
        group, _ = request_entry(
            session,
            replace(request, note=note),
            key=f"auto:{run.id}:{day.day}:{old.leg}:{number}",
            source=SOURCE,
            by=run.started_by,
            now=now,
            trade=trade,
        )
        ends_at = min(plan.exit_time(strategy, day.day, choice.expires_at), old.ends_at)
        session.add(_new_leg(day, strategy, choice, contract, group, ends_at, old.reentries - 1))


def _lock(session: Session, run_id: int) -> AutoRun:
    return session.get_one(AutoRun, run_id, with_for_update=True, populate_existing=True)


def _legs(session: Session, day: AutoDay) -> Sequence[AutoLeg]:
    return session.scalars(
        select(AutoLeg).where(AutoLeg.day_id == day.id).order_by(AutoLeg.id)
    ).all()


def _option(strategy: Strategy, leg: AutoLeg) -> LiveOption:
    return LiveOption(leg.symbol, strategy.underlying, leg.kind, leg.strike, leg.expiry)


def _new_leg(
    day: AutoDay,
    strategy: Strategy,
    choice: Choice,
    contract: Contract,
    group: OrderGroup,
    ends_at: datetime,
    reentries: int,
) -> AutoLeg:
    rule, option = strategy.legs[choice.leg], choice.option
    quantity = rule.lots * contract.lot
    return AutoLeg(
        day_id=day.id,
        leg=choice.leg,
        instrument_id=contract.id,
        symbol=option.symbol,
        side=rule.side,
        kind=option.kind,
        strike=option.strike,
        expiry=option.expiry,
        expires_at=choice.expires_at,
        lots=rule.lots,
        quantity=quantity,
        units=float(quantity * contract.multiplier),
        state="opening",
        entry_group_id=group.id,
        ends_at=ends_at,
        reentries=reentries,
        waits=False,
        fees=0.0,
    )


def _limits(strategy: Strategy, leg: AutoLeg) -> LegLimits:
    assert leg.opened_price is not None and leg.best is not None
    return LegLimits(
        sold=leg.side == "sell",
        trail=strategy.legs[leg.leg].trail,
        cost=leg.opened_price,
        stop=leg.stop,
        target=leg.target,
        best=leg.best,
    )


def _store(leg: AutoLeg, limits: LegLimits) -> None:
    leg.stop, leg.target, leg.best = limits.stop, limits.target, limits.best


def _order_leg(session: Session, group_id: int, instrument_id: int) -> OrderLeg:
    return session.scalars(
        select(OrderLeg)
        .where(OrderLeg.group_id == group_id, OrderLeg.instrument_id == instrument_id)
        .execution_options(populate_existing=True)
    ).one()


def _filled(session: Session, leg: OrderLeg) -> _Filled | None:
    """What an order leg traded, over all the orders it took."""
    quantity, value, fee, at = session.execute(
        select(
            func.sum(Fill.quantity),
            func.sum(Fill.quantity * Fill.price),
            func.sum(Fill.fee),
            func.max(Fill.at),
        )
        .join(Order, Order.id == Fill.order_id)
        .where(Order.leg_id == leg.id)
    ).one()
    if not quantity:
        return None
    return _Filled(quantity, float(value / quantity), float(fee), at)


def main(engine: Engine) -> None:
    def refresh() -> None:
        try:
            sync_market(engine, Market.CRYPTO)
        except SyncAlreadyRunning:
            log.info("the contract list is being updated already")

    with httpx.Client() as client:
        runner = StrategyRunner(
            engine,
            Prices(engine, client),
            lambda: datetime.now(UTC),
            refresh,
            TodayBook(engine, client).flow_soon,
        )
        run_until_stopped(NAME, lambda _: runner.step(), every_seconds=1)
