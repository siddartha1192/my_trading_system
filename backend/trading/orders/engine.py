"""Sends one account's orders and keeps our records equal to the broker's.

Four rules make this safe to interrupt at any point:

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
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from sqlalchemy import Engine, case, func, or_, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from trading.alerts.service import raise_alert
from trading.instruments.models import Broker as BrokerName
from trading.instruments.models import BrokerSymbol, Instrument, Kind, Market
from trading.orders import contracts, ledger, risk
from trading.orders.broker import (
    Broker,
    BrokerDown,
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
_ENTRY_MAY_TAKE = timedelta(seconds=60)
_EXIT_WARNING_AFTER = timedelta(seconds=60)
_MAX_TRIES = 5
_MIN_SLIPPAGE_TICKS = 5
_MAX_EXIT_SLIPPAGE_PCT = Decimal(20)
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
            .where(OrderGroup.account_id == account.id, OrderGroup.state.in_(ACTIVE_GROUPS))
            # Closing comes first, because it lowers risk.
            .order_by(case((OrderGroup.purpose == Purpose.EXIT, 0), else_=1), OrderGroup.id)
            .execution_options(populate_existing=True)
        ).all()
        for group in groups:
            clear = self._advance(account, group)
            session.commit()
            if not clear:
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
            contract = self._contract(order.instrument_id)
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
            contract = self._contract(order.instrument_id)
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
                    order.reason = "The broker no longer shows it"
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
        contract = self._contract(leg.instrument_id)
        if closed := contract.closed_reason(now):
            if exiting:
                leg.next_try_at = now + timedelta(seconds=15)
            else:
                leg.failure = f"{contract.key}: {closed}"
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
        # Once this succeeds, the order is on record and we still hold the lock.
        session.commit()
        ticket = Ticket(
            order.reference, contract, leg.side, quantity, price, order.rests, order.reduce_only
        )
        try:
            news = self._broker.place(ticket)
        except Refused as exc:
            order.state, order.reason, order.updated_at = (
                OrderState.REJECTED,
                str(exc),
                self._clock(),
            )
            add_event(session, group, "refused", str(exc), order.id)
            if exiting or exc.can_retry:
                self._try_later(group, trade, leg, contract, str(exc))
            else:
                leg.failure = f"{contract.key}: {exc}"
            return True
        except Unclear as exc:
            order.state, order.updated_at = OrderState.UNKNOWN, self._clock()
            add_event(session, group, "unclear", str(exc), order.id)
            session.commit()
            return False
        self._apply(order, leg, group, contract, news)
        if order.state not in LIVE_ORDERS and leg.filled < leg.quantity:
            if order.filled:
                leg.next_try_at = self._clock() + timedelta(seconds=1)
            else:
                self._try_later(group, trade, leg, contract, news.reason or "Nothing was filled")
        return True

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
        assert group.started_at is not None
        if group.warned_at is None and now - group.started_at >= _EXIT_WARNING_AFTER:
            group.warned_at = now
            detail = f"{contract.key}: {reason}. Still trying. Check it at your broker."
            add_event(self._session, group, "warning", detail)
            raise_alert(self._session, f"{trade.name}: could not be closed yet", detail)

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

    # Comparing with the broker

    def _reconcile(self, account: Account) -> None:
        session, now = self._session, self._clock()
        self._keep_alive(account, now)
        if self._reconciled_at is not None and now - self._reconciled_at < _RECONCILE_EVERY:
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
            self._book_outside(account, fill)
        session.commit()
        self._compare(account, {symbol: holding.quantity for symbol, holding in held.items()})
        problem = session.get(AccountProblem, (account.id, "difference"), populate_existing=True)
        if problem is not None and problem.accept_broker:
            for symbol, change in self._differences.items():
                holding = held.get(symbol)
                self._accept(account, symbol, change, holding.price if holding else None)
            session.delete(problem)
            self._differences = {}
        session.commit()

    def _keep_alive(self, account: Account, now: datetime) -> None:
        try:
            if self._broker.keep_alive(now):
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

    def _compare(self, account: Account, held: dict[str, Decimal]) -> None:
        """Report a difference once two checks in a row have found the same one.

        Brokers can take some seconds to show a new position, so one check proves nothing.
        """
        session, now = self._session, self._clock()
        busy = session.scalar(
            select(func.count()).where(
                Order.account_id == account.id, Order.state.in_((*LIVE_ORDERS, *UNCLEAR_ORDERS))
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
        if not differences:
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
        )
        raise_alert(
            session,
            f"{account.name}: {fill.kind} trade at the broker",
            f"{fill.side} {fill.quantity.normalize():f} {fill.symbol} at {fill.price} was not"
            " placed by this system. It has been added to your positions.",
        )

    def _accept(
        self, account: Account, symbol: str, change: Decimal, price: Decimal | None
    ) -> None:
        now = self._clock()
        self._spread(
            account, symbol, change, price, ZERO, f"matched:{now.timestamp()}", "matched", now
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
    ) -> None:
        """Take a change out of the trades it closes, oldest first. The rest is a new trade."""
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
            .order_by(Trade.id)
        ).tuples():
            taken = min(left, abs(position.quantity))
            if taken > 0:
                shares.append((trade, taken, price or position.mark or position.average_price))
                left -= taken
        if left > 0 and price is not None:
            trade = Trade(
                account_id=account.id,
                strategy="outside",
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
            contract = self._contract(position.instrument_id)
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

    def _contract(self, instrument_id: int) -> Contract:
        return contracts.load(self._session, [instrument_id], self._clock())[instrument_id]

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
