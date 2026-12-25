"""Sends one account's orders and keeps our records equal to the broker's.

Stop orders that wait at the broker have their own rules, in stops.py. For all orders, four
rules make this safe to interrupt at any point:

1. An order is saved before it is sent, with a reference the broker also stores.
2. If the answer is lost, the order is looked up by that reference. It is only tried again
   once the broker has confirmed, after a delay, that it never arrived.
3. One worker per account, held by a database lock. Orders are saved over the same
   connection that holds the lock, so a worker that has lost it cannot send anything.
4. A leg has at most one working order, which the database enforces.
"""

import logging
import secrets
import threading
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from sqlalchemy import Engine, case, exists, func, or_, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from trading.alerts.service import raise_alert
from trading.core.config import IST
from trading.instruments.models import Broker as BrokerName
from trading.instruments.models import BrokerSymbol, Instrument, Kind, Market
from trading.orders import contracts, intraday, ledger, risk, stops
from trading.orders.broker import (
    Broker,
    BrokerDown,
    Holding,
    NoPrice,
    OutsideFill,
    Refused,
    Ticket,
    Unclear,
    Update,
)
from trading.orders.contracts import Contract
from trading.orders.models import (
    ACTIVE_GROUPS,
    LIVE_ORDERS,
    OUTSIDE,
    UNCLEAR_ORDERS,
    Account,
    AccountProblem,
    Fill,
    GroupState,
    Order,
    OrderGroup,
    OrderLeg,
    OrderState,
    Position,
    Purpose,
    RiskLimits,
    Trade,
)
from trading.orders.requests import (
    CANCEL_ENTRIES,
    CLOSE_ALL,
    EntryRequest,
    LegRequest,
    active_halts,
    add_event,
    halt_for,
    request_exit,
)

log = logging.getLogger(__name__)

_LOCK_SPACE = 7301
# Longer than our own timeout plus the time a broker accepts a late request, so an order
# that is absent by then will not appear later.
ABSENT_AFTER = timedelta(seconds=30)
_UNCLEAR_ALERT_AFTER = timedelta(minutes=2)
_MISSING_IS_GONE_AFTER = timedelta(minutes=2)
_RECONCILE_EVERY = timedelta(seconds=30)
# With a stop order waiting, a position that was closed at the broker by hand must be noticed
# before the stop order can sell it a second time.
_RECONCILE_WITH_STOPS = timedelta(seconds=10)
# How often a stop order is looked at, depending on how close the price is to it.
_LOOK_FAR, _LOOK_NEAR = timedelta(seconds=10), timedelta(seconds=1)
_NEAR = Decimal("1.03")
_ASK_AGAIN = timedelta(seconds=2)
_GROWS_AFTER = timedelta(seconds=10)
_LONGEST_WAIT = 60
_ENTRY_MAY_TAKE = timedelta(seconds=60)
_EXIT_WARNING_AFTER = timedelta(seconds=60)
_MAX_TRIES = 5
_MIN_SLIPPAGE_TICKS = 5
_MAX_EXIT_SLIPPAGE_PCT = Decimal(20)
_LOST = "The broker no longer shows it"
ZERO = Decimal(0)


class NotTheWorker(Exception):
    """Another worker has this account."""


class AccountWorker:
    def __init__(
        self,
        engine: Engine,
        account_id: int,
        broker: Broker,
        clock: Callable[[], datetime],
    ) -> None:
        self._account_id = account_id
        self._broker = broker
        self._clock = clock
        self._reconciled_at: datetime | None = None
        self._differences: dict[str, Decimal] = {}
        # Of what the broker holds less than we do, seen twice in a row.
        self._short: set[str] = set()
        # Of what the broker no longer holds as intraday, and we do. Seen twice in a row too.
        self._gone: set[str] = set()
        self._going: set[str] = set()
        self._looked_at: dict[int, datetime] = {}  # stop orders
        self._withdrawn: dict[int, datetime] = {}  # when we last asked, by order
        self._safety_switch_failed = False
        self._connection = engine.connect()
        # Closing it then really disconnects, which releases the lock.
        self._connection.detach()
        locked = self._connection.scalar(
            text("SELECT pg_try_advisory_lock(:space, :account)"),
            {"space": _LOCK_SPACE, "account": account_id},
        )
        self._connection.commit()
        if not locked:
            self._connection.close()
            raise NotTheWorker
        self._session = Session(self._connection, expire_on_commit=False)

    def close(self) -> None:
        try:
            self._session.close()
        finally:
            self._connection.close()

    def step(self) -> None:
        """Do whatever can be done now.

        A database error must end this worker, because the lock may be gone. The caller
        then starts a new one, which finds everything in the database.
        """
        session = self._session
        session.expire_all()
        account = session.get_one(Account, self._account_id, populate_existing=True)
        if not self._settle_unclear_orders(account):
            return
        self._follow_live_orders(account)
        self._enforce_halts(account)
        groups = session.scalars(
            select(OrderGroup)
            .where(
                OrderGroup.account_id == account.id,
                OrderGroup.state.in_(ACTIVE_GROUPS),
                OrderGroup.purpose != Purpose.STOP,
            )
            # Closing comes first, because it lowers risk.
            .order_by(case((OrderGroup.purpose == Purpose.EXIT, 0), else_=1), OrderGroup.id)
            .execution_options(populate_existing=True)
        ).all()
        for group in groups:
            clear = self._advance(account, group)
            session.commit()
            if not clear:
                return
        if not self._keep_stop_orders(account):
            return
        self._reconcile(account)
        account.worker_seen_at = self._clock()
        session.commit()

    # Orders whose fate is not known

    def _settle_unclear_orders(self, account: Account) -> bool:
        """Find out what happened to them. Nothing new is sent until this returns True."""
        session, now = self._session, self._clock()
        orders = session.scalars(
            select(Order).where(Order.account_id == account.id, Order.state.in_(UNCLEAR_ORDERS))
        ).all()
        waiting = False
        for order in orders:
            leg, group = self._parents(order)
            if order.state == OrderState.SUBMITTING:
                # Only one step runs at a time, so a crash left it like this.
                order.state = OrderState.UNKNOWN
                add_event(session, group, "unclear", "We stopped before the answer came", order.id)
                session.commit()
            contract = self._contract(order.instrument_id, group.trade_id)
            try:
                found = self._broker.find(order.reference, contract, order.submitted_at)
            except BrokerDown as exc:
                log.warning("order %s still unclear: %s", order.reference, exc)
                waiting = True
                if now - order.submitted_at > _UNCLEAR_ALERT_AFTER:
                    self._set_problem(
                        account,
                        "unclear_order",
                        f"An order for {contract.key} may or may not have been placed: {exc}",
                    )
                    session.commit()
                continue
            if found is not None:
                add_event(session, group, "found", "The broker has this order", order.id)
                self._apply(order, leg, group, contract, found)
            elif now - order.submitted_at >= ABSENT_AFTER:
                order.state = OrderState.REJECTED
                order.reason = "It never reached the broker"
                order.updated_at = now
                add_event(session, group, "absent", order.reason, order.id)
            else:
                waiting = True
            session.commit()
        if not waiting:
            self._clear_problem(account, "unclear_order")
            session.commit()
        return not waiting

    # Orders working at the broker

    def _follow_live_orders(self, account: Account) -> None:
        session, now = self._session, self._clock()
        orders = session.scalars(
            select(Order).where(Order.account_id == account.id, Order.state.in_(LIVE_ORDERS))
        ).all()
        missing: list[str] = []
        unanswered = False
        for order in orders:
            leg, group = self._parents(order)
            contract = self._contract(order.instrument_id, group.trade_id)
            if group.purpose == Purpose.STOP:
                answered = self._follow_stop_order(order, leg, group, contract)
                session.commit()
                if answered is None:
                    unanswered = True
                elif not answered:
                    missing.append(contract.key)
                continue
            too_long = (
                group.expires_at is not None and now >= group.expires_at
                if order.rests
                else now - order.submitted_at > timedelta(seconds=5)
            )
            try:
                if (group.cancel_requested or too_long) and order.broker_order_id is not None:
                    self._broker.cancel(order.reference, order.broker_order_id, contract)
                found = self._broker.find(order.reference, contract, order.submitted_at)
            except BrokerDown as exc:
                log.warning("could not follow order %s: %s", order.reference, exc)
                unanswered = True
                continue
            if found is None:
                missing.append(contract.key)
                # Holding on to it for longer would stop its trade from ever being closed.
                # Anything it did fill shows up when positions are compared.
                if now - order.updated_at >= _MISSING_IS_GONE_AFTER:
                    order.state, order.updated_at = OrderState.CANCELLED, now
                    order.reason = _LOST
                    add_event(session, group, "cancelled", order.reason, order.id)
                    if leg.filled < leg.quantity and group.purpose == Purpose.ENTRY:
                        leg.failure = f"{contract.key}: {order.reason}"
            else:
                self._apply(order, leg, group, contract, found)
                if order.state not in LIVE_ORDERS and leg.filled < leg.quantity:
                    reason = order.reason or "Nothing was filled"
                    if order.state == OrderState.REJECTED and group.purpose == Purpose.ENTRY:
                        leg.failure = f"{contract.key}: {reason}"
                    elif order.rests and not group.cancel_requested and not too_long:
                        leg.failure = f"The broker cancelled it: {reason}"
                    elif not order.filled:
                        trade = session.get_one(Trade, group.trade_id)
                        self._try_later(group, trade, leg, contract, reason)
            session.commit()
        if missing:
            shown = f"The broker no longer shows an order for {', '.join(missing)}"
            self._set_problem(account, "missing_order", shown)
        elif not unanswered:
            self._clear_problem(account, "missing_order")
        session.commit()

    def _apply(
        self, order: Order, leg: OrderLeg, group: OrderGroup, contract: Contract, news: Update
    ) -> None:
        """Bring an order up to the broker's totals, and book whatever is new."""
        now = self._clock()
        order.broker_order_id = news.broker_order_id
        if news.filled < order.filled:
            log.error(
                "order %s went from %s to %s filled", order.reference, order.filled, news.filled
            )
            return
        added = news.filled - order.filled
        if added > 0:
            assert news.average_price is not None
            before = order.filled * (order.average_price or ZERO)
            price = (news.filled * news.average_price - before) / added
            ledger.add_fill(
                self._session,
                Fill(
                    account_id=order.account_id,
                    trade_id=group.trade_id,
                    order_id=order.id,
                    instrument_id=order.instrument_id,
                    fill_key=f"{order.reference}:{news.filled.normalize():f}",
                    source="order",
                    side=order.side,
                    quantity=added,
                    price=price,
                    fee=news.fee - order.fee,
                    at=now,
                ),
                self._multiplier(contract),
            )
            leg.filled += added
            order.average_price = news.average_price
            detail = f"{order.side} {added.normalize():f} {contract.key} at {price:.8g}"
            add_event(self._session, group, "filled", detail, order.id)
        if news.state != order.state and news.state not in (OrderState.FILLED, OrderState.PARTIAL):
            add_event(self._session, group, news.state, news.reason or "", order.id)
        order.filled, order.fee, order.state = news.filled, news.fee, news.state
        order.reason, order.updated_at = news.reason, now

    # The queue

    def _enforce_halts(self, account: Account) -> None:
        """Applied on every step, so nothing slips past a halt set while it was in progress."""
        session, now = self._session, self._clock()
        halts = [
            halt for halt in active_halts(session, account.id, now) if halt.level >= CANCEL_ENTRIES
        ]
        if not halts:
            return
        trades = session.scalars(
            select(Trade).where(Trade.account_id == account.id, Trade.closed_at.is_(None))
        ).all()
        for trade in trades:
            halt = halt_for(halts, trade.strategy)
            if halt is None:
                continue
            if halt.level == CLOSE_ALL:
                request_exit(
                    session, trade, source="kill_switch", by=halt.set_by, note=halt.reason, now=now
                )
            else:
                session.execute(
                    update(OrderGroup)
                    .where(
                        OrderGroup.trade_id == trade.id,
                        OrderGroup.purpose == Purpose.ENTRY,
                        OrderGroup.state.in_(ACTIVE_GROUPS),
                    )
                    .values(cancel_requested=True)
                )
        session.commit()

    def _advance(self, account: Account, group: OrderGroup) -> bool:
        """Move one group forward. Returns False if an order's fate became unclear."""
        trade = self._session.get_one(Trade, group.trade_id, populate_existing=True)
        if group.state == GroupState.QUEUED:
            started = (
                self._start_entry(account, group, trade)
                if group.purpose == Purpose.ENTRY
                else self._start_exit(group, trade)
            )
            self._session.commit()
            if not started:
                return True
        legs = self._session.scalars(
            select(OrderLeg)
            .where(OrderLeg.group_id == group.id)
            .order_by(OrderLeg.id)
            .execution_options(populate_existing=True)
        ).all()
        live = set(
            self._session.scalars(
                select(Order.leg_id).where(
                    Order.leg_id.in_([leg.id for leg in legs]), Order.state.in_(LIVE_ORDERS)
                )
            )
        )
        if group.purpose == Purpose.EXIT:
            if self._stops_in_the_way(group, trade, legs):
                return True
            if group.closes_all:
                legs = self._cover_position(group, trade, legs)
            self._trim_to_position(trade, legs, live)
        # Buying first means a sold option is never left without its cover: on the way in
        # the cover is bought first, and on the way out what was sold is bought back first.
        for side in ("buy", "sell"):
            unfinished = [leg for leg in legs if leg.side == side and leg.filled < leg.quantity]
            if not unfinished:
                continue
            if group.purpose == Purpose.ENTRY and (reason := self._must_stop(group, legs)):
                if not live:
                    self._stop_entry(group, trade, legs, reason)
                return True
            for leg in unfinished:
                now = self._clock()
                if leg.id in live or (leg.next_try_at is not None and leg.next_try_at > now):
                    continue
                if not self._try(group, trade, leg):
                    return False
                self._session.commit()
                if leg.failure:
                    break  # an entry that cannot be completed must not grow
            if any(leg.filled < leg.quantity for leg in unfinished):
                return True
        if group.purpose == Purpose.EXIT and self._was_extended(group, trade):
            return True
        self._finish(group, trade, GroupState.FILLED, "Done")
        return True

    def _start_entry(self, account: Account, group: OrderGroup, trade: Trade) -> bool:
        session, now = self._session, self._clock()
        assert group.expires_at is not None
        if group.cancel_requested:
            self._finish(group, trade, GroupState.CANCELLED, "Cancelled before it started")
            return False
        if now >= group.expires_at:
            waited = int((now - group.created_at).total_seconds())
            outcome = f"Dropped: it had waited {waited} seconds, so the price may have moved"
            self._finish(group, trade, GroupState.EXPIRED, outcome)
            raise_alert(session, f"{trade.name}: not placed", outcome)
            return False
        legs = session.scalars(select(OrderLeg).where(OrderLeg.group_id == group.id)).all()
        request = EntryRequest(
            account_id=account.id,
            legs=[
                LegRequest(leg.instrument_id, leg.side, leg.quantity, leg.limit_price)
                for leg in legs
            ],
            strategy=trade.strategy,
            stop_loss=trade.stop_loss,
            stop_order_pct=trade.stop_order_pct,
            stop_order_price=trade.stop_order_price,
            is_intraday=trade.is_intraday,
        )
        traded = session.scalar(select(func.count()).where(Position.trade_id == trade.id))
        adds_to = trade if traded else None
        result = risk.assess(session, account, request, self._broker.venue, now, adds_to)
        group.checks = [
            {"name": check.name, "result": check.result, "detail": check.detail}
            for check in result.checks
        ]
        if result.failures:
            outcome = "; ".join(f"{check.name}: {check.detail}" for check in result.failures)
            self._finish(group, trade, GroupState.REJECTED, outcome)
            raise_alert(session, f"{trade.name}: refused by risk checks", outcome)
            return False
        trade.margin = result.margin or ZERO
        if adds_to is None:
            trade.risk = result.risk
        elif trade.risk is not None and result.risk is not None:
            trade.risk = max(trade.risk, result.risk)
        group.state, group.started_at = GroupState.WORKING, now
        add_event(session, group, "approved", f"Passed {len(result.checks)} risk checks")
        return True

    def _start_exit(self, group: OrderGroup, trade: Trade) -> bool:
        session, now = self._session, self._clock()
        if group.closes_all:
            if self._is_entering(trade):
                return False  # it has been told to stop, and then we know what there is to close
            count = len(self._held(trade))
            if not count:
                self._finish(group, trade, GroupState.CANCELLED, "There was nothing to close")
                return False
        else:
            count = session.scalar(select(func.count()).where(OrderLeg.group_id == group.id)) or 0
        group.state, group.started_at = GroupState.WORKING, now
        add_event(session, group, "started", f"Closing {count} position(s)")
        return True

    def _is_entering(self, trade: Trade) -> bool:
        return bool(
            self._session.scalar(
                select(func.count()).where(
                    OrderGroup.trade_id == trade.id,
                    OrderGroup.purpose == Purpose.ENTRY,
                    OrderGroup.state.in_(ACTIVE_GROUPS),
                )
            )
        )

    def _held(self, trade: Trade) -> Sequence[Position]:
        return self._session.scalars(
            select(Position)
            .where(Position.trade_id == trade.id, Position.quantity != 0)
            .order_by(Position.instrument_id)
            .execution_options(populate_existing=True)
        ).all()

    def _cover_position(
        self, group: OrderGroup, trade: Trade, legs: Sequence[OrderLeg]
    ) -> Sequence[OrderLeg]:
        """Make an exit that closes everything include all that is held now."""
        known = {leg.instrument_id: leg for leg in legs}
        added = []
        for position in self._held(trade):
            leg = known.get(position.instrument_id)
            if leg is None:
                leg = OrderLeg(
                    group_id=group.id,
                    instrument_id=position.instrument_id,
                    side="sell" if position.quantity > 0 else "buy",
                    quantity=ZERO,
                    filled=ZERO,
                    tries=0,
                )
                self._session.add(leg)
                added.append(leg)
            leg.quantity = max(leg.quantity, leg.filled + abs(position.quantity))
        self._session.flush()
        return [*legs, *added]

    def _was_extended(self, group: OrderGroup, trade: Trade) -> bool:
        """Has more been asked of an exit since this step began?"""
        session = self._session
        session.refresh(group, with_for_update={"key_share": True})
        if group.closes_all and (self._is_entering(trade) or self._held(trade)):
            return True
        return bool(
            session.scalar(
                select(func.count()).where(
                    OrderLeg.group_id == group.id, OrderLeg.filled < OrderLeg.quantity
                )
            )
        )

    def _trim_to_position(self, trade: Trade, legs: Sequence[OrderLeg], live: set[int]) -> None:
        """Never close more than is held, even if the position shrank for another reason."""
        held = {
            position.instrument_id: position.quantity
            for position in self._session.scalars(
                select(Position)
                .where(Position.trade_id == trade.id)
                .execution_options(populate_existing=True)
            )
        }
        for leg in legs:
            quantity = held.get(leg.instrument_id, ZERO)
            left = max(quantity if leg.side == "sell" else -quantity, ZERO)
            if leg.id not in live and leg.quantity - leg.filled > left:
                leg.quantity = leg.filled + left

    def _must_stop(self, group: OrderGroup, legs: Sequence[OrderLeg]) -> str | None:
        """Why an entry should not go on, or None."""
        assert group.started_at is not None and group.expires_at is not None
        if group.cancel_requested:
            return "Cancelled"
        if failed := next((leg.failure for leg in legs if leg.failure), None):
            return failed
        ends = (
            group.expires_at if group.price_type == "limit" else group.started_at + _ENTRY_MAY_TAKE
        )
        return "It took too long to fill" if self._clock() >= ends else None

    def _stop_entry(
        self, group: OrderGroup, trade: Trade, legs: Sequence[OrderLeg], reason: str
    ) -> None:
        session, now = self._session, self._clock()
        if not any(leg.filled for leg in legs):
            state = GroupState.CANCELLED if group.cancel_requested else GroupState.FAILED
            self._finish(group, trade, state, f"{reason}. Nothing was traded")
            if state == GroupState.FAILED:
                raise_alert(session, f"{trade.name}: not placed", reason)
            return
        unwind = len(legs) > 1 and group.on_incomplete == "unwind"
        outcome = f"{reason}. Only part was filled" + (", so it is being closed" if unwind else "")
        if unwind:
            request_exit(session, trade, source="unwind", by="system", note=outcome, now=now)
        self._finish(group, trade, GroupState.PARTIAL, outcome)
        raise_alert(session, f"{trade.name}: only partly filled", outcome)

    def _finish(self, group: OrderGroup, trade: Trade, state: GroupState, outcome: str) -> None:
        now = self._clock()
        group.state, group.outcome, group.finished_at = state, outcome, now
        add_event(self._session, group, state, outcome)
        self._session.flush()
        ledger.close_if_done(self._session, trade, now)

    # Sending

    def _try(self, group: OrderGroup, trade: Trade, leg: OrderLeg) -> bool:
        """Send one order for what is left of a leg. Returns False if its fate is unclear."""
        session, now = self._session, self._clock()
        exiting = group.purpose == Purpose.EXIT
        contract = self._contract(leg.instrument_id, trade.id)
        if closed := contract.closed_reason(now):
            if exiting:
                leg.next_try_at = now + timedelta(seconds=15)
            else:
                leg.failure = f"{contract.key}: {closed}"
            return True
        if gone := self._closed_by_broker(trade, contract):
            if exiting:
                leg.next_try_at = now + timedelta(seconds=15)
                self._leave_to_broker(group, trade, contract, gone)
            else:
                leg.failure = f"{contract.key}: {gone}"
            return True
        try:
            terms = self._broker.venue.terms(contract)
            book = self._broker.venue.book(contract)
            touch = book.touch(leg.side)
            if now - book.at > risk.MAX_BOOK_AGE:
                raise NoPrice("The last price is too old")
            if touch is None:
                raise NoPrice("Nobody is on the other side")
        except (NoPrice, BrokerDown) as exc:
            self._try_later(group, trade, leg, contract, str(exc))
            return True
        if terms.blocked and not exiting:
            leg.failure = f"{contract.key}: {terms.blocked}"
            return True
        if leg.arrival_price is None:
            leg.arrival_price = touch
        price = leg.limit_price or _price(leg, group, touch, terms.tick, exiting=exiting)
        if price is None:
            self._try_later(group, trade, leg, contract, "The price has moved too far")
            return True

        quantity = leg.quantity - leg.filled
        if terms.max_order is not None:
            quantity = min(quantity, terms.max_order)
        order = Order(
            account_id=group.account_id,
            leg_id=leg.id,
            instrument_id=contract.id,
            reference="t" + secrets.token_hex(9),
            side=leg.side,
            quantity=quantity,
            limit_price=price,
            rests=leg.limit_price is not None,
            reduce_only=exiting and self._shrinks_account(leg, quantity),
            state=OrderState.SUBMITTING,
            filled=ZERO,
            fee=ZERO,
            submitted_at=now,
            updated_at=now,
        )
        session.add(order)
        session.flush()
        add_event(
            session,
            group,
            "sent",
            f"{leg.side} {quantity.normalize():f} {contract.key}, limit {price.normalize():f}",
            order.id,
        )
        try:
            news = self._send(order, group, contract)
        except Refused as exc:
            if exiting or exc.can_retry:
                self._try_later(group, trade, leg, contract, str(exc))
            else:
                leg.failure = f"{contract.key}: {exc}"
            return True
        except Unclear:
            return False
        self._apply(order, leg, group, contract, news)
        if order.state not in LIVE_ORDERS and leg.filled < leg.quantity:
            if order.filled:
                leg.next_try_at = self._clock() + timedelta(seconds=1)
            else:
                self._try_later(group, trade, leg, contract, news.reason or "Nothing was filled")
        return True

    def _send(self, order: Order, group: OrderGroup, contract: Contract) -> Update:
        """Send an order that was just added. Raises Refused or Unclear once that is saved."""
        session = self._session
        # Once this succeeds, the order is on record and we still hold the lock.
        session.commit()
        ticket = Ticket(
            order.reference,
            contract,
            order.side,
            order.quantity,
            order.limit_price,
            order.rests,
            order.reduce_only,
            order.trigger_price,
        )
        try:
            return self._broker.place(ticket)
        except Refused as exc:
            order.state, order.reason = OrderState.REJECTED, str(exc)
            order.updated_at = self._clock()
            add_event(session, group, "refused", str(exc), order.id)
            raise
        except Unclear as exc:
            order.state, order.updated_at = OrderState.UNKNOWN, self._clock()
            add_event(session, group, "unclear", str(exc), order.id)
            session.commit()
            raise

    def _try_later(
        self, group: OrderGroup, trade: Trade, leg: OrderLeg, contract: Contract, reason: str
    ) -> None:
        now = self._clock()
        leg.tries += 1
        if group.purpose == Purpose.ENTRY:
            leg.next_try_at = now + timedelta(seconds=1)
            if leg.tries >= _MAX_TRIES:
                leg.failure = f"{contract.key}: {reason}"
            return
        # A trade that must be closed is never given up on, only reported.
        leg.next_try_at = now + timedelta(seconds=min(1 + leg.tries // _MAX_TRIES, 10))
        self._warn_if_late(group, trade, contract, reason)

    def _warn_if_late(
        self, group: OrderGroup, trade: Trade, contract: Contract, reason: str
    ) -> None:
        now = self._clock()
        assert group.started_at is not None
        if group.warned_at is None and now - group.started_at >= _EXIT_WARNING_AFTER:
            group.warned_at = now
            detail = f"{contract.key}: {reason}. Still trying. Check it at your broker."
            add_event(self._session, group, "warning", detail)
            raise_alert(self._session, f"{trade.name}: could not be closed yet", detail)

    def _closed_by_broker(self, trade: Trade, contract: Contract) -> str | None:
        """Why nothing may be sent for an intraday trade any more, or None. An order would open
        a new position the other way round. See intraday.py."""
        account = self._session.get_one(Account, self._account_id)
        if not contract.is_intraday or not account.is_live:
            return None
        closing = intraday.broker_closes_at(account.kind, contract)
        if intraday.is_over(trade.opened_at, closing, self._clock()):
            return f"The broker closes intraday positions itself from {closing:%H:%M}"
        if contract.symbol in self._gone:
            return "The broker no longer holds it as intraday"
        return None

    def _leave_to_broker(
        self, group: OrderGroup, trade: Trade, contract: Contract, reason: str
    ) -> None:
        if group.warned_at is not None:
            return
        group.warned_at = self._clock()
        detail = f"{contract.key}: {reason}, so this system sends nothing more for it"
        add_event(self._session, group, "warning", detail)
        raise_alert(
            self._session,
            f"{trade.name}: check it at your broker",
            f"{detail}. Its result is recorded once the broker shows it, or on the next day.",
        )

    def _shrinks_account(self, leg: OrderLeg, quantity: Decimal) -> bool:
        """Two trades can hold opposite sides of a contract. The broker only sees the sum,
        so closing one of them can look like opening a position."""
        held = (
            self._session.scalar(
                select(func.coalesce(func.sum(Position.quantity), 0)).where(
                    Position.account_id == self._account_id,
                    Position.instrument_id == leg.instrument_id,
                )
            )
            or ZERO
        )
        return (held if leg.side == "sell" else -held) >= quantity

    # Stop orders that wait at the broker

    def _follow_stop_order(
        self, order: Order, leg: OrderLeg, group: OrderGroup, contract: Contract
    ) -> bool | None:
        """Withdraw a stop order that no longer fits, and learn what became of it.

        Returns False if the broker does not show it, and None if there was no answer.
        """
        session, now = self._session, self._clock()
        if contract.market == Market.INDIA and _day(order.submitted_at) < _day(now):
            # The broker no longer lists it. Before the next one is placed, our positions are
            # compared, in case it was filled while this system was off.
            order.state, order.updated_at = OrderState.CANCELLED, now
            order.reason = "It ended when the market closed"
            self._looked_at.pop(order.id, None)
            add_event(session, group, "cancelled", order.reason, order.id)
            return True
        fits = self._fits(order, leg, group, contract, now)
        if fits and not self._is_due(order, group, now):
            return True
        self._looked_at[order.id] = now
        try:
            asked = self._withdrawn.get(order.id)
            if (
                not fits
                and order.broker_order_id is not None
                and (asked is None or now - asked >= _ASK_AGAIN)
            ):
                self._withdrawn[order.id] = now
                self._broker.cancel(order.reference, order.broker_order_id, contract)
            found = self._broker.find(order.reference, contract, order.submitted_at)
        except BrokerDown as exc:
            log.warning("could not follow stop order %s: %s", order.reference, exc)
            return None
        if found is None:
            if now - order.updated_at < _MISSING_IS_GONE_AFTER:
                return False
            order.state, order.updated_at = OrderState.CANCELLED, now
            order.reason = _LOST
            self._looked_at.pop(order.id, None)
            add_event(session, group, "cancelled", order.reason, order.id)
            return True
        order.updated_at = now
        self._apply(order, leg, group, contract, found)
        if order.state in LIVE_ORDERS:
            return True
        self._looked_at.pop(order.id, None)
        was_asked = self._withdrawn.pop(order.id, None) is not None
        trade = session.get_one(Trade, group.trade_id)
        if order.filled:
            detail = (
                f"Sold {order.filled.normalize():f} {contract.key} at {order.average_price:.8g}"
            )
            raise_alert(session, f"{trade.name}: stop order filled", detail)
        if order.state == OrderState.FILLED or contract.closed_reason(now):
            return True
        if contract.symbol in self._short or (
            contract.is_intraday and contract.symbol in self._gone
        ):
            # Placed again today, it might only be withdrawn again in the same way.
            reason = "The broker shows fewer than this trade holds, so it was withdrawn"
            self._stop_failed(trade, leg, contract, reason)
        elif not was_asked:
            self._stop_failed(trade, leg, contract, order.reason or "The broker cancelled it")
        return True

    def _is_due(self, order: Order, group: OrderGroup, now: datetime) -> bool:
        """Look often while the price is close, and before positions are compared."""
        looked = self._looked_at.get(order.id)
        if looked is None or order.filled:
            return True
        if self._reconciled_at is None or now - self._reconciled_at >= _RECONCILE_WITH_STOPS:
            return True
        position = self._session.get(Position, (group.trade_id, order.instrument_id))
        mark = position.mark if position is not None else None
        assert order.trigger_price is not None
        near = mark is None or mark <= order.trigger_price * _NEAR
        return now - looked >= (_LOOK_NEAR if near else _LOOK_FAR)

    def _fits(
        self, order: Order, leg: OrderLeg, group: OrderGroup, contract: Contract, now: datetime
    ) -> bool:
        """Is this stop order still what the trade needs?"""
        session = self._session
        trade = session.get_one(Trade, group.trade_id, populate_existing=True)
        position = session.get(Position, (trade.id, order.instrument_id), populate_existing=True)
        if (
            not trade.stop_order_on
            or position is None
            or position.quantity <= 0
            or contract.symbol in self._short
            or self._closed_by_broker(trade, contract)
            or stops.is_closing(session, trade.id, order.instrument_id)
        ):
            return False
        left = order.quantity - order.filled
        if left > position.quantity:
            return False
        if order.filled:
            return True  # it is selling right now
        if stops.level(trade, position, contract.tick) != leg.arrival_price:
            return False
        if left == position.quantity:
            return True
        # While a limit order is still buying, do not start again with every part it buys.
        if self._is_entering(trade) and now - order.submitted_at < _GROWS_AFTER:
            return True
        try:
            largest = self._broker.venue.terms(contract).max_order
        except (NoPrice, BrokerDown):
            return True
        return largest is not None and left >= largest

    def _stop_failed(self, trade: Trade, leg: OrderLeg, contract: Contract, reason: str) -> None:
        """Leave it for today, and tell the user. Asking again would get the same answer, and
        if the user has cancelled it at the broker, it must not come back by itself."""
        now = self._clock()
        leg.failure = reason
        leg.next_try_at = ledger.day_start(now) + timedelta(days=1)
        raise_alert(
            self._session,
            f"{trade.name}: no stop order at the broker",
            f"{contract.key}: {reason}. While this system runs, it watches the price and sells"
            " by itself. You can place the stop order again under Trading.",
        )

    def _stops_in_the_way(self, group: OrderGroup, trade: Trade, legs: Sequence[OrderLeg]) -> bool:
        """Nothing may be sold while a stop order could sell it too. Orders are followed
        before groups are, so by now each has been told to go."""
        closing = {leg.instrument_id for leg in legs}
        for order in self._session.scalars(stops.waiting(trade.id)):
            if group.closes_all or order.instrument_id in closing:
                contract = self._contract(order.instrument_id)
                reason = "Its stop order has not been withdrawn yet"
                self._warn_if_late(group, trade, contract, reason)
                return True
        return False

    def _keep_stop_orders(self, account: Account) -> bool:
        """Give every trade the stop orders it needs. Returns False if one became unclear."""
        session = self._session
        has_group = exists().where(
            OrderGroup.trade_id == Trade.id,
            OrderGroup.purpose == Purpose.STOP,
            OrderGroup.state.in_(ACTIVE_GROUPS),
        )
        trades = session.scalars(
            select(Trade)
            .where(
                Trade.account_id == account.id,
                Trade.closed_at.is_(None),
                Trade.stop_order_on | has_group,
            )
            .order_by(Trade.id)
            .execution_options(populate_existing=True)
        ).all()
        for trade in trades:
            clear = self._keep_stop_order(account, trade)
            session.commit()
            if not clear:
                return False
        return True

    def _keep_stop_order(self, account: Account, trade: Trade) -> bool:
        session, now = self._session, self._clock()
        group = session.scalar(
            select(OrderGroup).where(
                OrderGroup.trade_id == trade.id,
                OrderGroup.purpose == Purpose.STOP,
                OrderGroup.state.in_(ACTIVE_GROUPS),
            )
        )
        bought = [position for position in self._held(trade) if position.quantity > 0]
        live = {order.instrument_id for order in session.scalars(stops.waiting(trade.id))}
        if group is not None and not live and not (trade.stop_order_on and bought):
            self._finish_stops(group, trade)
            return True
        if not trade.stop_order_on or self._is_buying(trade):
            return True
        for position in bought:
            contract = self._contract(position.instrument_id, trade.id)
            if (
                position.instrument_id in live
                or contract.closed_reason(now)
                or stops.is_closing(session, trade.id, position.instrument_id)
                or self._closed_by_broker(trade, contract)
                or not self._is_surely_held(account, trade, contract, now)
            ):
                continue
            if group is None:
                group = self._start_stops(account, trade)
            if not self._place_stop_order(account, group, trade, position, contract):
                return False
        return True

    def _start_stops(self, account: Account, trade: Trade) -> OrderGroup:
        now = self._clock()
        group = OrderGroup(
            account_id=account.id,
            trade_id=trade.id,
            dedupe_key=f"stop:{trade.id}:{secrets.token_hex(8)}",
            request_hash=b"",
            source="stop_order",
            created_by="system",
            purpose=Purpose.STOP,
            state=GroupState.WORKING,
            closes_all=False,
            price_type="limit",
            on_incomplete="keep",
            max_slippage_pct=self._session.get_one(RiskLimits, account.id).max_slippage_pct,
            cancel_requested=False,
            created_at=now,
            started_at=now,
        )
        self._session.add(group)
        self._session.flush()
        return group

    def _finish_stops(self, group: OrderGroup, trade: Trade) -> None:
        sold = self._session.scalar(
            select(func.sum(OrderLeg.filled)).where(OrderLeg.group_id == group.id)
        )
        if sold:
            self._finish(group, trade, GroupState.FILLED, "The price fell to the stop order")
        elif self._held(trade):
            self._finish(group, trade, GroupState.CANCELLED, "Withdrawn, as you asked")
        else:
            outcome = "Withdrawn, because the trade was closed"
            self._finish(group, trade, GroupState.CANCELLED, outcome)

    def _is_buying(self, trade: Trade) -> bool:
        """Is an order at the market price still filling? It takes seconds, so wait for it."""
        return bool(
            self._session.scalar(
                select(
                    exists().where(
                        OrderGroup.trade_id == trade.id,
                        OrderGroup.purpose == Purpose.ENTRY,
                        OrderGroup.state.in_(ACTIVE_GROUPS),
                        OrderGroup.price_type == "market",
                    )
                )
            )
        )

    def _is_surely_held(
        self, account: Account, trade: Trade, contract: Contract, now: datetime
    ) -> bool:
        """A stop order for something that is gone would sell the user's own shares, or open
        a sold position. So what we hold must be known, not remembered."""
        if contract.symbol in self._differences:
            return False
        since = ledger.day_start(now) if trade.opened_at < ledger.day_start(now) else None
        lost = self._session.scalar(
            select(func.max(Order.updated_at))
            .join(OrderLeg, OrderLeg.id == Order.leg_id)
            .join(OrderGroup, OrderGroup.id == OrderLeg.group_id)
            .where(
                OrderGroup.trade_id == trade.id,
                OrderGroup.purpose == Purpose.STOP,
                Order.instrument_id == contract.id,
                Order.reason == _LOST,
            )
        )
        needed = max((moment for moment in (since, lost) if moment is not None), default=None)
        return needed is None or (account.matched_at is not None and account.matched_at >= needed)

    def _place_stop_order(
        self,
        account: Account,
        group: OrderGroup,
        trade: Trade,
        position: Position,
        contract: Contract,
    ) -> bool:
        """Returns False if its fate is unclear."""
        session, now = self._session, self._clock()
        level = stops.level(trade, position, contract.tick)
        if level is None:
            return True
        leg = session.scalar(
            select(OrderLeg)
            .where(OrderLeg.group_id == group.id, OrderLeg.instrument_id == contract.id)
            .execution_options(populate_existing=True)
        )
        if leg is None:
            leg = OrderLeg(
                group_id=group.id,
                instrument_id=contract.id,
                side="sell",
                quantity=ZERO,
                filled=ZERO,
                tries=0,
            )
            session.add(leg)
            session.flush()
        if leg.next_try_at is not None and leg.next_try_at > now:
            return True
        leg.arrival_price = level
        try:
            terms = self._broker.venue.terms(contract)
            touch = self._broker.venue.book(contract).touch("sell")
        except (NoPrice, BrokerDown) as exc:
            self._stop_later(trade, leg, contract, str(exc))
            return True
        if touch is not None and touch <= level:
            # Brokers refuse a stop order whose price has already passed.
            note = f"The price of {touch.normalize():f} is at or below {level.normalize():f}"
            if stops.sell(session, trade, position, contract, note, now):
                raise_alert(session, f"{trade.name}: stop loss reached", f"{note}. Selling it.")
            return True
        trigger = level
        limit = stops.lowest_sale(trigger, group.max_slippage_pct, terms.tick)
        if terms.lowest_price is not None:
            limit = max(limit, terms.lowest_price)
        if limit >= trigger:
            reason = f"{trigger.normalize():f} is not above the lowest price allowed today"
            self._stop_failed(trade, leg, contract, reason)
            return True
        quantity = min(position.quantity, terms.max_order or position.quantity)
        leg.quantity, leg.failure = leg.filled + quantity, None
        order = Order(
            account_id=account.id,
            leg_id=leg.id,
            instrument_id=contract.id,
            reference="t" + secrets.token_hex(9),
            side="sell",
            quantity=quantity,
            limit_price=limit,
            trigger_price=trigger,
            rests=True,
            reduce_only=self._shrinks_account(leg, quantity),
            state=OrderState.SUBMITTING,
            filled=ZERO,
            fee=ZERO,
            submitted_at=now,
            updated_at=now,
        )
        self._keep_alive(account, now, has_stops=True)
        session.add(order)
        session.flush()
        detail = (
            f"sell {quantity.normalize():f} {contract.key} if it falls to"
            f" {trigger.normalize():f}, limit {limit.normalize():f}"
        )
        add_event(session, group, "sent", detail, order.id)
        try:
            news = self._send(order, group, contract)
        except Refused as exc:
            if exc.can_retry:
                self._stop_later(trade, leg, contract, str(exc))
            else:
                self._stop_failed(trade, leg, contract, str(exc))
            return True
        except Unclear:
            return False
        self._apply(order, leg, group, contract, news)
        if order.state in LIVE_ORDERS:
            leg.tries, leg.next_try_at = 0, None
            if news.state == OrderState.OPEN:
                add_event(session, group, "open", f"{contract.key}: waiting", order.id)
        elif order.state != OrderState.FILLED:
            self._stop_failed(trade, leg, contract, order.reason or "The broker cancelled it")
        return True

    def _stop_later(self, trade: Trade, leg: OrderLeg, contract: Contract, reason: str) -> None:
        now = self._clock()
        leg.tries += 1
        leg.failure = reason
        leg.next_try_at = now + timedelta(seconds=min(2**leg.tries, _LONGEST_WAIT))
        if leg.tries == _MAX_TRIES:
            raise_alert(
                self._session,
                f"{trade.name}: no stop order at the broker yet",
                f"{contract.key}: {reason}. Still trying.",
            )

    # Comparing with the broker

    def _reconcile(self, account: Account) -> None:
        session, now = self._session, self._clock()
        has_stops = self._has_stops(account)
        self._keep_alive(account, now, has_stops=has_stops)
        every = _RECONCILE_WITH_STOPS if self._looked_at else _RECONCILE_EVERY
        if self._reconciled_at is not None and now - self._reconciled_at < every:
            return
        self._reconciled_at = now
        self._settle_expired(account)
        since = (account.matched_at or account.created_at) - timedelta(minutes=10)
        try:
            traded = self._broker.fills(since)
            held = self._broker.holdings()
            funds = self._broker.funds()
        except BrokerDown as exc:
            self._set_problem(account, "broker", str(exc))
            session.commit()
            return
        self._clear_problem(account, "broker")
        account.broker_funds = funds
        for fill in traded:
            if not fill.is_share:
                self._book_outside(account, fill)
        self._close_past_days(account)
        session.commit()
        self._compare(account, held, [fill for fill in traded if fill.is_share])
        problem = session.get(AccountProblem, (account.id, "difference"), populate_existing=True)
        if problem is not None and problem.accept_broker:
            for symbol, change in self._differences.items():
                holding = held.get(symbol)
                self._accept(account, symbol, change, holding.price if holding else None)
            session.delete(problem)
            self._differences = {}
        session.commit()

    def _has_stops(self, account: Account) -> bool:
        return bool(
            self._session.scalar(
                select(
                    exists().where(
                        OrderGroup.account_id == account.id,
                        OrderGroup.purpose == Purpose.STOP,
                        OrderGroup.state.in_(ACTIVE_GROUPS),
                    )
                )
            )
        )

    def _keep_alive(self, account: Account, now: datetime, *, has_stops: bool) -> None:
        try:
            if self._broker.keep_alive(now, has_stops=has_stops):
                self._safety_switch_failed = False
        except BrokerDown as exc:
            log.warning("safety switch: %s", exc)
            if not self._safety_switch_failed:
                self._safety_switch_failed = True
                raise_alert(
                    self._session,
                    f"{account.name}: the broker's safety switch is not working",
                    f"{exc}. If this system stops, waiting orders may stay at the broker.",
                )

    def _compare(
        self, account: Account, holdings: dict[str, Holding], sold: Sequence[OutsideFill]
    ) -> None:
        """Report a difference once two checks in a row have found the same one.

        Brokers can take some seconds to show a new position, so one check proves nothing.
        """
        session, now = self._session, self._clock()
        busy = session.scalar(
            select(func.count())
            .select_from(Order)
            .join(OrderLeg, OrderLeg.id == Order.leg_id)
            .join(OrderGroup, OrderGroup.id == OrderLeg.group_id)
            .where(
                Order.account_id == account.id,
                Order.state.in_((*LIVE_ORDERS, *UNCLEAR_ORDERS)),
                # Stop orders wait for days. Nothing is traded while they do.
                or_(OrderGroup.purpose != Purpose.STOP, Order.filled > 0),
            )
        )
        if busy:
            return
        name = BrokerName.DELTA if account.market == Market.CRYPTO else BrokerName.FYERS
        ours = {
            symbol: quantity
            for symbol, quantity in session.execute(
                select(BrokerSymbol.symbol, func.sum(Position.quantity))
                .join(BrokerSymbol, BrokerSymbol.instrument_id == Position.instrument_id)
                .join(Instrument, Instrument.id == Position.instrument_id)
                .where(
                    Position.account_id == account.id,
                    Position.quantity != 0,
                    BrokerSymbol.broker == name,
                    or_(Instrument.expires_at.is_(None), Instrument.expires_at > now),
                )
                .group_by(BrokerSymbol.symbol)
            )
        }
        held = {symbol: holding.quantity for symbol, holding in holdings.items()}
        missing = self._missing_intraday(account, holdings)
        # Shares sold as intraday can be hidden behind the user's own.
        self._book_sold_intraday(account, missing, sold, ours)
        differences = {
            symbol: change
            for symbol in ours.keys() | held.keys()
            if (change := held.get(symbol, ZERO) - ours.get(symbol, ZERO)) != 0
        }
        if differences:
            for symbol, kind, expires_at in session.execute(
                select(BrokerSymbol.symbol, Instrument.kind, Instrument.expires_at)
                .join(Instrument, Instrument.id == BrokerSymbol.instrument_id)
                .where(BrokerSymbol.broker == name, BrokerSymbol.symbol.in_(differences))
            ).tuples():
                # More shares than we bought are the user's own investments, which this system
                # must not touch. An expired contract can stay on a broker's list for hours.
                expired = expires_at is not None and expires_at <= now
                if expired or (kind == Kind.EQUITY and differences[symbol] > 0):
                    del differences[symbol]
        if differences and differences == self._differences:
            for symbol, change in list(differences.items()):
                if change < 0 and self._book_sold_shares(account, symbol, -change, sold):
                    del differences[symbol]
            self._short = {
                symbol
                for symbol, change in differences.items()
                if change < 0 < ours.get(symbol, ZERO)
            }
            self._differences = dict(differences)
        if not differences:
            self._short = set()
            account.matched_at = now
            self._clear_problem(account, "difference")
        elif differences == self._differences:
            lines = [
                f"{symbol}: the broker has {held.get(symbol, ZERO).normalize():f},"
                f" we have {ours.get(symbol, ZERO).normalize():f}"
                for symbol in sorted(differences)
            ]
            self._set_problem(account, "difference", "; ".join(lines))
        self._differences = differences

    def _missing_intraday(
        self, account: Account, holdings: dict[str, Holding]
    ) -> dict[str, Decimal]:
        """How much of our intraday positions the broker does not hold as intraday."""
        ours: dict[str, Decimal] = {}
        for symbol, quantity in self._session.execute(
            select(BrokerSymbol.symbol, func.sum(Position.quantity))
            .join(BrokerSymbol, BrokerSymbol.instrument_id == Position.instrument_id)
            .join(Trade, Trade.id == Position.trade_id)
            .where(
                Position.account_id == account.id,
                Position.quantity != 0,
                BrokerSymbol.broker == BrokerName.FYERS,
                Trade.is_intraday,
            )
            .group_by(BrokerSymbol.symbol)
        ).tuples():
            ours[symbol] = quantity
        missing = {}
        for symbol, quantity in ours.items():
            holding = holdings.get(symbol)
            shown = holding.intraday if holding is not None else ZERO
            if shown is None:
                continue  # this broker does not say
            left = quantity - shown if quantity > 0 else shown - quantity
            if left > 0:
                missing[symbol] = min(left, abs(quantity))
        gone = set(missing) & self._going  # a new position can take some seconds to be shown
        self._going = set(missing)
        for symbol in sorted(gone - self._gone):
            log.warning("account %d: %s is no longer intraday at the broker", account.id, symbol)
        self._gone = gone
        return {symbol: missing[symbol] for symbol in gone}

    def _book_sold_intraday(
        self,
        account: Account,
        missing: dict[str, Decimal],
        sold: Sequence[OutsideFill],
        ours: dict[str, Decimal],
    ) -> None:
        for symbol, quantity in missing.items():
            if symbol in ours and self._book_sold_shares(
                account, symbol, quantity, sold, is_intraday=True
            ):
                ours[symbol] -= quantity
                self._gone.discard(symbol)
                self._going.discard(symbol)

    def _close_past_days(self, account: Account) -> None:
        """An intraday trade of an earlier day was closed by the broker, but it lists only the
        trades of today. So the last price we saw has to do."""
        session, now = self._session, self._clock()
        if not account.is_live:
            return
        rows = session.execute(
            select(Trade, Position)
            .join(Position, Position.trade_id == Trade.id)
            .where(Trade.account_id == account.id, Trade.is_intraday, Position.quantity != 0)
        ).tuples()
        for trade, position in rows.all():
            if _day(trade.opened_at) >= _day(now):
                continue
            contract = self._contract(position.instrument_id, trade.id)
            price = position.mark or position.average_price
            ledger.add_fill(
                session,
                Fill(
                    account_id=account.id,
                    trade_id=trade.id,
                    instrument_id=contract.id,
                    fill_key=f"intraday:{contract.id}",
                    source="matched",
                    side="sell" if position.quantity > 0 else "buy",
                    quantity=abs(position.quantity),
                    price=price,
                    fee=ZERO,
                    at=now,
                ),
                position.multiplier,
            )
            ledger.close_if_done(session, trade, now)
            raise_alert(
                session,
                f"{trade.name}: check it at your broker",
                f"{contract.key} was intraday and still open when its day ended, so the broker"
                f" has closed it. It is recorded at {price:.8g}, the last price seen here. The"
                " contract note has the real price and the fee. If you still hold it at the"
                " broker, it is yours to manage there.",
            )

    def _book_outside(self, account: Account, fill: OutsideFill) -> None:
        """Record trades on the account that we did not make, such as a liquidation."""
        session = self._session
        if fill.kind == "settlement":
            return  # expired contracts are settled from the exchange's published price
        known = session.scalar(
            select(func.count()).where(
                Order.account_id == account.id, Order.broker_order_id == fill.broker_order_id
            )
        )
        seen = session.scalar(
            select(func.count()).where(
                Fill.account_id == account.id, Fill.fill_key == f"broker:{fill.key}"
            )
        )
        if known or seen:
            return
        self._spread(
            account,
            fill.symbol,
            fill.quantity if fill.side == "buy" else -fill.quantity,
            fill.price,
            fill.fee,
            f"broker:{fill.key}",
            "outside",
            fill.at,
            is_intraday=fill.is_intraday,
        )
        raise_alert(
            session,
            f"{account.name}: {fill.kind} trade at the broker",
            f"{fill.side} {fill.quantity.normalize():f} {fill.symbol} at {fill.price} was not"
            " placed by this system. It has been added to your positions.",
        )

    def _book_sold_shares(
        self,
        account: Account,
        symbol: str,
        missing: Decimal,
        traded: Sequence[OutsideFill],
        *,
        is_intraday: bool | None = None,
    ) -> bool:
        """Shares of ours are missing. If the user sold them at the broker, close the trade."""
        session = self._session
        theirs = []
        for fill in traded:
            if fill.symbol != symbol or fill.side != "sell":
                continue
            if is_intraday and not fill.is_intraday:
                continue
            known = session.scalar(
                select(
                    exists().where(
                        Order.account_id == account.id,
                        Order.broker_order_id == fill.broker_order_id,
                    )
                    | exists().where(
                        Fill.account_id == account.id, Fill.fill_key == f"broker:{fill.key}"
                    )
                )
            )
            if not known:
                theirs.append(fill)
        if sum((fill.quantity for fill in theirs), ZERO) < missing:
            return False
        left = missing
        for fill in sorted(theirs, key=lambda fill: fill.at, reverse=True):
            # They may have sold more: some of their own investments as well.
            quantity = min(left, fill.quantity)
            if quantity <= 0:
                break
            left -= quantity
            key = f"broker:{fill.key}"
            self._spread(
                account,
                symbol,
                -quantity,
                fill.price,
                fill.fee,
                key,
                "outside",
                fill.at,
                is_intraday=fill.is_intraday,
            )
        raise_alert(
            session,
            f"{account.name}: shares sold at the broker",
            f"{missing.normalize():f} {symbol} were sold outside this system. The trade has been"
            " updated, and any stop order for them is withdrawn.",
        )
        return True

    def _accept(
        self, account: Account, symbol: str, change: Decimal, price: Decimal | None
    ) -> None:
        now = self._clock()
        self._spread(
            account,
            symbol,
            change,
            price,
            ZERO,
            f"matched:{now.timestamp()}",
            "matched",
            now,
            is_intraday=True if symbol in self._gone else None,
        )

    def _spread(
        self,
        account: Account,
        symbol: str,
        change: Decimal,
        price: Decimal | None,
        fee: Decimal,
        key: str,
        source: str,
        at: datetime,
        *,
        is_intraday: bool | None = None,
    ) -> None:
        """Take a change out of the trades it closes, oldest first. The rest is a new trade.

        If it is known to be intraday or not, trades of the same kind come first.
        """
        session = self._session
        name = BrokerName.DELTA if account.market == Market.CRYPTO else BrokerName.FYERS
        instrument_id = session.scalar(
            select(BrokerSymbol.instrument_id).where(
                BrokerSymbol.broker == name, BrokerSymbol.symbol == symbol
            )
        )
        if instrument_id is None:
            raise_alert(
                session,
                f"{account.name}: unknown contract {symbol}",
                "It traded at the broker, but is not in our contract list.",
            )
            return
        multiplier = self._multiplier(self._contract(instrument_id))
        opposite = Position.quantity < 0 if change > 0 else Position.quantity > 0
        shares: list[tuple[Trade, Decimal, Decimal]] = []
        left = abs(change)
        for trade, position in session.execute(
            select(Trade, Position)
            .join(Position, Position.trade_id == Trade.id)
            .where(
                Position.account_id == account.id, Position.instrument_id == instrument_id, opposite
            )
            .order_by(
                *([] if is_intraday is None else [Trade.is_intraday != is_intraday]), Trade.id
            )
        ).tuples():
            taken = min(left, abs(position.quantity))
            if taken > 0:
                shares.append((trade, taken, price or position.mark or position.average_price))
                left -= taken
        if left > 0 and price is not None:
            trade = Trade(
                account_id=account.id,
                strategy=OUTSIDE,
                is_intraday=bool(is_intraday),
                name=f"{symbol} from outside this system"[:120],
                margin=ZERO,
                opened_at=at,
            )
            session.add(trade)
            session.flush()
            shares.append((trade, left, price))
        for trade, quantity, at_price in shares:
            ledger.add_fill(
                session,
                Fill(
                    account_id=account.id,
                    trade_id=trade.id,
                    instrument_id=instrument_id,
                    fill_key=key,
                    source=source,
                    side="buy" if change > 0 else "sell",
                    quantity=quantity,
                    price=at_price,
                    fee=fee * quantity / abs(change),
                    at=at,
                ),
                multiplier,
            )
            ledger.close_if_done(session, trade, self._clock())

    def _settle_expired(self, account: Account) -> None:
        session, now = self._session, self._clock()
        rows = session.execute(
            select(Trade, Position)
            .join(Position, Position.trade_id == Trade.id)
            .join(Instrument, Instrument.id == Position.instrument_id)
            .where(
                Position.account_id == account.id,
                Position.quantity != 0,
                Instrument.expires_at <= now,
            )
        ).tuples()
        for trade, position in rows.all():
            contract = self._contract(position.instrument_id, trade.id)
            try:
                price = self._broker.venue.settlement_price(contract)
            except BrokerDown:
                price = None
            if price is None:
                continue  # not published yet
            fee = self._broker.venue.settlement_fee(contract, position.quantity, price)
            ledger.add_fill(
                session,
                Fill(
                    account_id=account.id,
                    trade_id=trade.id,
                    instrument_id=contract.id,
                    fill_key=f"settled:{contract.id}",
                    source="settlement",
                    side="sell" if position.quantity > 0 else "buy",
                    quantity=abs(position.quantity),
                    price=price,
                    fee=fee,
                    at=now,
                ),
                position.multiplier,
            )
            ledger.close_if_done(session, trade, now)
            raise_alert(
                session, f"{trade.name}: {contract.key} expired", f"Settled at {price:.8g}."
            )
        session.commit()

    # Small helpers

    def _contract(self, instrument_id: int, trade_id: int | None = None) -> Contract:
        """A contract, as the given trade trades it."""
        contract = contracts.load(self._session, [instrument_id], self._clock())[instrument_id]
        if trade_id is None or not self._session.get_one(Trade, trade_id).is_intraday:
            return contract
        return replace(contract, is_intraday=True)

    def _multiplier(self, contract: Contract) -> Decimal:
        try:
            return self._broker.venue.terms(contract).multiplier
        except (BrokerDown, NoPrice):
            return contract.multiplier

    def _parents(self, order: Order) -> tuple[OrderLeg, OrderGroup]:
        leg = self._session.get_one(OrderLeg, order.leg_id)
        return leg, self._session.get_one(OrderGroup, leg.group_id, populate_existing=True)

    def _set_problem(self, account: Account, code: str, message: str) -> None:
        set_problem(self._session, account, code, message)

    def _clear_problem(self, account: Account, code: str) -> None:
        clear_problem(self._session, account, code)


def _day(moment: datetime) -> date:
    return moment.astimezone(IST).date()


def set_problem(session: Session, account: Account, code: str, message: str) -> None:
    """Stop new entries on an account, and tell the user the first time."""
    session.flush()
    problem = session.get(AccountProblem, (account.id, code), populate_existing=True)
    if problem is not None:
        problem.message = message
        return
    session.add(AccountProblem(account_id=account.id, code=code, message=message))
    raise_alert(session, f"{account.name}: new trades paused", message)


def clear_problem(session: Session, account: Account, code: str) -> None:
    session.flush()
    problem = session.get(AccountProblem, (account.id, code), populate_existing=True)
    if problem is not None:
        session.delete(problem)
        raise_alert(session, f"{account.name}: problem resolved", problem.message)


def _price(
    leg: OrderLeg, group: OrderGroup, touch: Decimal, tick: Decimal, *, exiting: bool
) -> Decimal | None:
    """Choose a limit price: the market's own at first, then further towards our limit.

    An entry's limit is measured from where the market was when we started, so it does not
    chase. An exit's is measured from where the market is now, and widens, because it must
    get out.
    """
    direction = 1 if leg.side == "buy" else -1
    if exiting:
        times = 1 + leg.tries // _MAX_TRIES
        share = min(group.max_slippage_pct * times, _MAX_EXIT_SLIPPAGE_PCT)
        room = max(touch * share / 100, tick * _MIN_SLIPPAGE_TICKS * times)
        step = Decimal(1)
        furthest = touch + direction * room
    else:
        assert leg.arrival_price is not None
        room = max(leg.arrival_price * group.max_slippage_pct / 100, tick * _MIN_SLIPPAGE_TICKS)
        furthest = leg.arrival_price + direction * room
        if (touch - furthest) * direction > 0:
            return None
        step = min(Decimal(leg.tries) / (_MAX_TRIES - 1), Decimal(1))
    price = touch + (furthest - touch) * step
    rounding = ROUND_FLOOR if leg.side == "buy" else ROUND_CEILING
    price = (price / tick).to_integral_value(rounding) * tick
    # Rounding must not leave us just short of the market.
    price = max(price, touch) if leg.side == "buy" else min(price, touch)
    return max(price, tick)


class Runner:
    """Keeps a worker going for one account, starting a new one after any database error."""

    def __init__(
        self,
        engine: Engine,
        account_id: int,
        make_broker: Callable[[Account], Broker],
        clock: Callable[[], datetime],
    ) -> None:
        self._engine = engine
        self._account_id = account_id
        self._make_broker = make_broker
        self._clock = clock
        self._worker: AccountWorker | None = None
        self._key: bytes | None = None

    def step(self) -> bool:
        """Returns False if it could not do its work."""
        with Session(self._engine) as session:
            account = session.get_one(Account, self._account_id)
            broker = self._make_broker(account) if self._worker is None else None
            if self._worker is not None and account.api_key_encrypted != self._key:
                self.close()  # new keys; the next step starts with them
                return True
            self._key = account.api_key_encrypted
        try:
            if self._worker is None:
                assert broker is not None
                self._worker = AccountWorker(self._engine, self._account_id, broker, self._clock)
            self._worker.step()
            return True
        except NotTheWorker:
            log.info("account %d is handled by another worker", self._account_id)
            return True
        except Exception as exc:
            # Whatever happened, a fresh worker starts from what the database says.
            if not isinstance(exc, DBAPIError):
                log.exception("account %d: worker error", self._account_id)
            else:
                log.warning("account %d: database error: %s", self._account_id, exc.orig)
            self.close()
            return False

    def close(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            try:
                worker.close()
            except DBAPIError:
                log.info("account %d: the connection was already gone", self._account_id)

    def run(self, stop: threading.Event, on_step: Callable[[], None]) -> None:
        while not stop.is_set():
            worked = False
            try:
                if worked := self.step():
                    on_step()
            except DBAPIError as exc:
                log.warning("account %d: database not ready: %s", self._account_id, exc.orig)
            stop.wait(0.5 if worked else 2)
        self.close()
