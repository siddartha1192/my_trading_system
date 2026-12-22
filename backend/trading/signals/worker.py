"""Turns saved alerts into trades.

An alert states what a chart wants to be: long, short or flat. For each account this closes
what does not fit, waits until that is done, and then opens the new side. Every order goes
through the same queue, risk checks and kill switch as one placed by hand.

An alert and what it leads to are saved together, so this can stop at any point and carry on.
Closing is always allowed. Opening is refused once the alert is old, because its price has
gone.
"""

import json
import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import Engine, exists, or_, select
from sqlalchemy.orm import Session

from trading.alerts.service import raise_alert
from trading.autorun.models import UNFINISHED, AutoDay, AutoRun
from trading.autorun.plan import loss_limit
from trading.core.config import IST
from trading.core.service import run_until_stopped
from trading.instruments.models import Instrument, Kind, Market
from trading.orders import contracts
from trading.orders.broker import Broker
from trading.orders.contracts import BEFORE_DELIVERY
from trading.orders.models import (
    ACTIVE_GROUPS,
    Account,
    OrderGroup,
    OrderLeg,
    Position,
    Purpose,
    Trade,
)
from trading.orders.requests import BadRequest, request_entry, request_exit
from trading.orders.service import Brokers
from trading.signals import definition, entry, symbols
from trading.signals.entry import CannotEnter, NotYet, Wanted
from trading.signals.message import Message, SymbolOrder, Unreadable, read
from trading.signals.models import (
    FLAT,
    LONG,
    ORDERS,
    TRADINGVIEW,
    Signal,
    SignalAccount,
    SignalResult,
    SignalTrade,
    WebhookEvent,
)
from trading.signals.receiver import add_event

log = logging.getLogger(__name__)

NAME = "signals"
SOURCE = "tradingview"
_REPEATED_WITHIN = timedelta(seconds=10)
_NO_LIMIT = Decimal(10**15)

ROLL_FROM = time(14, 45)  # on a future's last day


class SignalWorker:
    def __init__(
        self,
        engine: Engine,
        make_broker: Callable[[Account], Broker],
        clock: Callable[[], datetime],
    ) -> None:
        self._engine = engine
        self._make_broker = make_broker
        self._clock = clock

    def step(self) -> None:
        failed: Exception | None = None
        waiting: set[int] = set()
        with Session(self._engine) as session:
            events = session.execute(
                select(WebhookEvent.id, WebhookEvent.signal_id)
                .where(WebhookEvent.state == "new")
                .order_by(WebhookEvent.id)
                .limit(100)
            ).all()
        self._end_finished()
        for event_id, signal_id in events:
            if signal_id in waiting:
                continue  # alerts of one signal are handled in the order they came
            try:
                if not self._handle(event_id):
                    waiting.add(signal_id)
            except Exception as exc:  # one signal's trouble must not stop the others
                log.exception("alert %d could not be handled", event_id)
                waiting.add(signal_id)
                failed = exc
        self._close_on_time()
        self._roll()
        self._end_finished()
        with Session(self._engine) as session:
            members = session.execute(
                select(SignalAccount.signal_id, SignalAccount.account_id).where(
                    SignalAccount.next.is_not(None)
                )
            ).all()
        for signal_id, account_id in members:
            try:
                self._open_next(signal_id, account_id)
            except Exception as exc:
                log.exception("signal %d, account %d: could not go on", signal_id, account_id)
                failed = exc
        if failed is not None:
            raise failed

    # Alerts

    def _handle(self, event_id: int) -> bool:
        """Act on one alert. Returns False if some account has to try again."""
        now = self._clock()
        with Session(self._engine) as session:
            event = session.get_one(WebhookEvent, event_id, with_for_update=True)
            if event.state != "new":
                return True
            signal = session.get_one(Signal, event.signal_id, with_for_update=True)
            done = True
            try:
                message = read(event.body, signal.mode)
            except Unreadable as exc:
                self._finish(session, signal, event, "refused", str(exc))
            else:
                event.meaning = message.words
                if (reason := self._skip(session, signal, event, message)) is not None:
                    self._finish(session, signal, event, "ignored", reason)
                elif not (members := self._members(session, signal)):
                    self._finish(session, signal, event, "ignored", "No account trades this signal")
                else:
                    old = self._too_old(signal, event, message, now)
                    if signal.mode == ORDERS:
                        done = self._place_orders(session, signal, event, message, members, old)
                    else:
                        self._follow_chart(session, signal, event, message, members, old)
                    if done:
                        self._finish(session, signal, event, "handled", None)
            session.commit()
        return done

    def _finish(
        self, session: Session, signal: Signal, event: WebhookEvent, state: str, why: str | None
    ) -> None:
        event.state, event.outcome, event.handled_at = state, why, self._clock()
        if state == "refused" and why:
            raise_alert(session, f"{signal.name}: an alert could not be used", why)

    def _members(self, session: Session, signal: Signal) -> Sequence[SignalAccount]:
        return session.scalars(
            select(SignalAccount)
            .where(SignalAccount.signal_id == signal.id)
            .order_by(SignalAccount.account_id)
            .with_for_update()
        ).all()

    def _skip(
        self, session: Session, signal: Signal, event: WebhookEvent, message: Message
    ) -> str | None:
        """Why an alert changes nothing for any account."""
        again = _REPEATED_WITHIN if message.sent is None else timedelta(days=1)
        repeated = exists().where(
            WebhookEvent.signal_id == signal.id,
            WebhookEvent.digest == event.digest,
            WebhookEvent.id < event.id,
            WebhookEvent.state == "handled",
            WebhookEvent.received_at > event.received_at - again,
        )
        # Closing twice does no harm, and not closing would.
        if message.side != FLAT and session.scalar(select(repeated)):
            return "The same alert arrived twice"
        if message.side is None or message.sent is None or signal.last_sent is None:
            return None
        if message.sent < signal.last_sent:
            return "A newer alert had already arrived"
        # A chart that turns around sends "flat" and the new side in the same second, and they
        # can arrive the wrong way round. The side it says it left shows which came first.
        if (
            message.sent == signal.last_sent
            and message.before is not None
            and signal.chart is not None
            and message.before != signal.chart
        ):
            return f"It belongs before the last alert, after which the chart was {signal.chart}"
        return None

    def _too_old(
        self, signal: Signal, event: WebhookEvent, message: Message, now: datetime
    ) -> str | None:
        since = min(message.sent or event.received_at, event.received_at)
        age = (now - since).total_seconds()
        if age <= signal.max_age_seconds:
            return None
        return f"The alert was {age:.0f} seconds old, so its price has gone"

    def _not_allowed(
        self, session: Session, signal: Signal, account: Account, too_old: str | None
    ) -> str | None:
        if not signal.is_on:
            return "The signal is switched off"
        return too_old or entry.not_now(session, signal, account, self._clock())

    # Following a chart

    def _follow_chart(
        self,
        session: Session,
        signal: Signal,
        event: WebhookEvent,
        message: Message,
        members: Sequence[SignalAccount],
        too_old: str | None,
    ) -> None:
        side = message.side
        assert side is not None
        repeats = message.is_position and side == signal.chart
        signal.chart = side
        signal.last_sent = message.sent or signal.last_sent
        settings = signal.on_long if side == LONG else signal.on_short
        for member in members:
            held = self._held(session, member)
            keeps = held is not None and held.side == side and held.closing is None
            if keeps:
                assert held is not None
                self._result(session, event, member, "nothing", f"It is {side} already", held)
                member.next = member.next_event_id = None
                continue
            self._give_up_next(session, member, "A newer alert came")
            if held is not None:
                self._close(session, held, f"The chart went {side}")
            if side == FLAT or settings is None:
                closing = held is not None
                what = "Closing what it held" if closing else "It held nothing"
                self._result(session, event, member, "closed" if closing else "nothing", what, held)
                continue
            account = session.get_one(Account, member.account_id)
            refusal = self._not_allowed(session, signal, account, too_old)
            if refusal is None and repeats and held is None:
                refusal = "This trade of the chart had already ended here"
            if refusal is not None:
                self._refuse(session, signal, event, member, refusal, held)
                continue
            member.next, member.next_event_id = side, event.id
            detail = "Closing what it held first" if held is not None else "Waiting for a price"
            self._result(session, event, member, "waiting", detail, held)

    def _open_next(self, signal_id: int, account_id: int) -> None:
        """Open the side an alert asked for, once nothing else is held."""
        now = self._clock()
        with Session(self._engine) as session:
            signal = session.get_one(Signal, signal_id, with_for_update=True)
            member = session.get_one(SignalAccount, (signal_id, account_id), with_for_update=True)
            if member.next is None or member.next_event_id is None:
                return
            event = session.get_one(WebhookEvent, member.next_event_id)
            side, account = member.next, session.get_one(Account, account_id)
            late = (now - event.received_at).total_seconds() > signal.max_age_seconds
            held = self._held(session, member)
            if held is not None:
                if late:
                    reason = "What it held before took too long to close"
                    self._refuse(session, signal, event, member, reason, held)
                    session.commit()
                return
            try:
                if (refusal := entry.not_now(session, signal, account, now)) is not None:
                    raise CannotEnter(refusal)
                trade = self._enter(session, signal, member, account, side, event, now)
            except NotYet as exc:
                if late:
                    self._refuse(session, signal, event, member, str(exc), None)
                else:
                    self._result(session, event, member, "waiting", str(exc), None)
            except (CannotEnter, BadRequest) as exc:
                self._refuse(session, signal, event, member, str(exc), None)
            else:
                member.next = member.next_event_id = None
                self._result(session, event, member, "opened", f"Went {side}", trade)
            session.commit()

    def _enter(
        self,
        session: Session,
        signal: Signal,
        member: SignalAccount,
        account: Account,
        side: str,
        event: WebhookEvent,
        now: datetime,
    ) -> SignalTrade:
        settings = definition.HOLDING.validate_python(
            signal.on_long if side == LONG else signal.on_short
        )
        trade = SignalTrade(signal_id=signal.id, account_id=account.id, side=side, started_at=now)
        if isinstance(settings, definition.Options):
            name, strategy = entry.strategy_now(
                session, settings.strategy_id, int(member.size), now
            )
            if strategy.underlying.market != account.market:
                raise CannotEnter(f"{account.name} cannot trade {strategy.underlying} options")
            run = AutoRun(
                strategy_id=settings.strategy_id,
                account_id=account.id,
                definition=strategy.model_dump(mode="json"),
                name=name,
                tag=signal.tag,
                max_loss=loss_limit(session, account.id, _NO_LIMIT, now),
                slippage_pct=1.0,
                is_on=True,
                signal_id=signal.id,
                started_by=_by(signal),
                started_at=now.replace(second=0, microsecond=0),
            )
            session.add(run)
            session.flush()
            trade.run_id = run.id
        else:
            contract = entry.load_contract(session, settings, now)
            request = entry.make_request(
                session,
                signal,
                member,
                account,
                [Wanted(contract, settings.side)],
                f"{signal.name}: {side}",
                self._make_broker(account).venue,
                now,
            )
            group, _ = request_entry(
                session,
                request,
                key=f"tradingview:{event.id}:{account.id}",
                source=SOURCE,
                by=_by(signal),
                now=now,
            )
            trade.trade_id = group.trade_id
        session.add(trade)
        session.flush()
        return trade

    def _held(self, session: Session, member: SignalAccount) -> SignalTrade | None:
        return session.scalar(
            select(SignalTrade).where(
                SignalTrade.signal_id == member.signal_id,
                SignalTrade.account_id == member.account_id,
                SignalTrade.side != ORDERS,
                SignalTrade.ended_at.is_(None),
            )
        )

    def _give_up_next(self, session: Session, member: SignalAccount, why: str) -> None:
        if member.next_event_id is not None:
            result = session.get(SignalResult, (member.next_event_id, member.account_id))
            if result is not None:
                result.state, result.detail = "nothing", why
        member.next = member.next_event_id = None

    # Orders that name their contracts

    def _place_orders(
        self,
        session: Session,
        signal: Signal,
        event: WebhookEvent,
        message: Message,
        members: Sequence[SignalAccount],
        too_old: str | None,
    ) -> bool:
        done = True
        for member in members:
            if session.get(SignalResult, (event.id, member.account_id)) is not None:
                continue  # done in an earlier step
            try:
                with session.begin_nested():
                    self._orders_for(session, signal, event, message.orders, member, too_old)
            except NotYet as exc:
                if too_old is not None:
                    self._refuse(session, signal, event, member, str(exc), None)
                else:
                    done = False
            except (CannotEnter, BadRequest, symbols.UnknownSymbol) as exc:
                self._refuse(session, signal, event, member, str(exc), None)
        return done

    def _orders_for(
        self,
        session: Session,
        signal: Signal,
        event: WebhookEvent,
        orders: Sequence[SymbolOrder],
        member: SignalAccount,
        too_old: str | None,
    ) -> None:
        """An order against what the signal holds closes that first. The rest is a new trade."""
        now, account = self._clock(), session.get_one(Account, member.account_id)
        wanted: list[Wanted] = []
        closed: list[str] = []
        for order in orders:
            if order.symbol == "*":
                for trade in self._open_order_trades(session, member):
                    self._close(session, trade, "The alert closed everything")
                    closed.append("everything")
                continue
            found = symbols.find(session, account.market, order.symbol, now)
            contract = contracts.load(session, [found], now)[found]
            lots = None if order.side == "close" else Decimal(order.lots or 1) * member.size
            left = None if lots is None else lots * contract.lot
            shut = self._reduce(session, member, contract.id, order.side, left)
            if shut:
                closed.append(contract.key)
            if left is not None and left > shut:
                if problem := contract.blocked or contract.closed_reason(now):
                    raise CannotEnter(f"{contract.key}: {problem}")
                wanted.append(Wanted(contract, order.side, (left - shut) / contract.lot))
        said = f"Closing {', '.join(dict.fromkeys(closed))}" if closed else ""
        if not wanted:
            state = "closed" if closed else "nothing"
            self._result(session, event, member, state, said or "It held nothing to close", None)
            return
        refusal = self._not_allowed(session, signal, account, too_old)
        if refusal is not None:
            self._refuse(session, signal, event, member, f"{said}. {refusal}".lstrip(". "), None)
            return
        venue = self._make_broker(account).venue
        name = f"{signal.name}: {', '.join(item.contract.key for item in wanted)}"
        request = entry.make_request(session, signal, member, account, wanted, name, venue, now)
        group, _ = request_entry(
            session,
            request,
            key=f"tradingview:{event.id}:{account.id}",
            source=SOURCE,
            by=_by(signal),
            now=now,
        )
        opened = SignalTrade(
            signal_id=signal.id,
            account_id=account.id,
            side=ORDERS,
            trade_id=group.trade_id,
            started_at=now,
        )
        session.add(opened)
        session.flush()
        placed = f"{said}. Placed the rest" if said else "Placed"
        self._result(session, event, member, "opened", placed, opened)

    def _open_order_trades(self, session: Session, member: SignalAccount) -> Sequence[SignalTrade]:
        return session.scalars(
            select(SignalTrade)
            .where(
                SignalTrade.signal_id == member.signal_id,
                SignalTrade.account_id == member.account_id,
                SignalTrade.side == ORDERS,
                SignalTrade.ended_at.is_(None),
            )
            .order_by(SignalTrade.id)
        ).all()

    def _reduce(
        self,
        session: Session,
        member: SignalAccount,
        instrument_id: int,
        side: str,
        most: Decimal | None,
    ) -> Decimal:
        """Close what is held against an order, oldest first. Returns how much that was."""
        now, total = self._clock(), Decimal(0)
        for row in self._open_order_trades(session, member):
            if row.closing is not None:
                continue
            trade = session.get_one(Trade, row.trade_id)
            entering = session.execute(
                select(OrderLeg.side, OrderLeg.quantity)
                .join(OrderGroup, OrderGroup.id == OrderLeg.group_id)
                .where(
                    OrderGroup.trade_id == trade.id,
                    OrderGroup.purpose == Purpose.ENTRY,
                    OrderGroup.state.in_(ACTIVE_GROUPS),
                    OrderLeg.instrument_id == instrument_id,
                )
            ).first()
            if entering is not None and entering.side != side:
                # It is still being opened, so it is stopped and whatever it got is closed.
                self._close(session, row, "The next alert closed it")
                total += entering.quantity
                continue
            position = session.get(Position, (trade.id, instrument_id), populate_existing=True)
            if position is None or position.quantity == 0:
                continue
            if (position.quantity > 0) == (side == "buy") and side != "close":
                continue  # the same side, so nothing is closed
            quantity = abs(position.quantity) - self._being_closed(session, trade, position)
            if most is not None:
                quantity = min(quantity, most - total)
            if quantity <= 0:
                continue
            request_exit(
                session,
                trade,
                source=SOURCE,
                by=_by(session.get_one(Signal, member.signal_id)),
                note="TradingView alert",
                now=now,
                only={instrument_id: quantity},
            )
            total += quantity
        return total

    def _being_closed(self, session: Session, trade: Trade, position: Position) -> Decimal:
        """How much of it an exit that is still in progress will take."""
        group = session.scalar(
            select(OrderGroup).where(
                OrderGroup.trade_id == trade.id,
                OrderGroup.purpose == Purpose.EXIT,
                OrderGroup.state.in_(ACTIVE_GROUPS),
            )
        )
        if group is None:
            return Decimal(0)
        if group.closes_all:
            return abs(position.quantity)
        left = session.scalar(
            select(OrderLeg.quantity - OrderLeg.filled).where(
                OrderLeg.group_id == group.id, OrderLeg.instrument_id == position.instrument_id
            )
        )
        return left or Decimal(0)

    # Closing and keeping track

    def _close(self, session: Session, held: SignalTrade, why: str) -> None:
        signal = session.get_one(Signal, held.signal_id)
        held.closing = why
        close_trade(session, held, by=_by(signal), source=SOURCE, note=why, now=self._clock())

    def _close_on_time(self) -> None:
        now = self._clock()
        local = now.astimezone(IST)
        with Session(self._engine) as session:
            for held, signal in session.execute(
                select(SignalTrade, Signal)
                .join(Signal, Signal.id == SignalTrade.signal_id)
                .where(
                    SignalTrade.ended_at.is_(None),
                    SignalTrade.closing.is_(None),
                    Signal.close_at.is_not(None),
                )
            ).tuples():
                assert signal.close_at is not None
                last = datetime.combine(local.date(), signal.close_at, IST)
                if last > now:
                    last -= timedelta(days=1)
                if held.started_at < last:
                    self._close(session, held, f"The daily closing time, {signal.close_at:%H:%M}")
            session.commit()

    def _roll(self) -> None:
        """Move from a future that ends today to the next month's, on the same side."""
        now = self._clock()
        local = now.astimezone(IST)
        if not ROLL_FROM <= local.time() < BEFORE_DELIVERY:
            return
        with Session(self._engine) as session:
            ending = session.execute(
                select(SignalTrade, Instrument)
                .join(Position, Position.trade_id == SignalTrade.trade_id)
                .join(Instrument, Instrument.id == Position.instrument_id)
                .where(
                    SignalTrade.ended_at.is_(None),
                    SignalTrade.closing.is_(None),
                    SignalTrade.side != ORDERS,
                    Position.quantity != 0,
                    Instrument.kind == Kind.FUTURE,
                    Instrument.market == Market.INDIA,
                    Instrument.expiry == local.date(),
                )
            ).tuples()
            for held, future in ending.all():
                key = (held.signal_id, held.account_id)
                signal = session.get_one(Signal, held.signal_id, with_for_update=True)
                member = session.get(SignalAccount, key, with_for_update=True)
                account = session.get_one(Account, held.account_id)
                if member is None or member.next is not None or not signal.is_on:
                    continue
                # If the new month cannot be opened, the old one is left to end by itself.
                try:
                    later = definition.Contract(instrument_id=future.id, side="buy")
                    entry.load_contract(session, later, now)
                except CannotEnter:
                    continue
                if entry.not_now(session, signal, account, now) is not None:
                    continue
                body = json.dumps({"position": held.side, "sent": now.isoformat()})
                event = add_event(
                    session, signal.id, body, sender="Expiry", source="expiry", now=now
                )
                event.state, event.handled_at = "handled", now
                event.meaning = f"{future.underlying}: the next month, still {held.side}"
                self._close(session, held, f"{future.key} ends today")
                member.next, member.next_event_id = held.side, event.id
                self._result(session, event, member, "waiting", "Closing the old month", held)
            session.commit()

    def _end_finished(self) -> None:
        """Notice trades that are over, whoever closed them."""
        with Session(self._engine) as session:
            unfinished = exists().where(AutoDay.run_id == AutoRun.id, AutoDay.state.in_(UNFINISHED))
            for held in session.scalars(
                select(SignalTrade)
                .outerjoin(Trade, Trade.id == SignalTrade.trade_id)
                .outerjoin(AutoRun, AutoRun.id == SignalTrade.run_id)
                .where(
                    SignalTrade.ended_at.is_(None),
                    or_(Trade.closed_at.is_not(None), AutoRun.is_on.is_(False) & ~unfinished),
                )
                .with_for_update(of=SignalTrade)
            ):
                held.ended_at = self._clock()
            session.commit()

    # Results

    def _result(
        self,
        session: Session,
        event: WebhookEvent,
        member: SignalAccount,
        state: str,
        detail: str,
        trade: SignalTrade | None,
    ) -> None:
        result = session.get(SignalResult, (event.id, member.account_id))
        if result is None:
            result = SignalResult(event_id=event.id, account_id=member.account_id)
            session.add(result)
        result.state, result.detail = state, detail[:500]
        result.signal_trade_id = trade.id if trade is not None else None

    def _refuse(
        self,
        session: Session,
        signal: Signal,
        event: WebhookEvent,
        member: SignalAccount,
        why: str,
        trade: SignalTrade | None,
    ) -> None:
        member.next = member.next_event_id = None
        self._result(session, event, member, "refused", why, trade)
        account = session.get_one(Account, member.account_id)
        raise_alert(session, f"{signal.name}: no trade on {account.name}", why)


def close_trade(
    session: Session, held: SignalTrade, *, by: str, source: str, note: str, now: datetime
) -> None:
    """Ask for everything an alert opened to be closed."""
    trade_id = held.trade_id
    if held.run_id is not None:
        run = session.get_one(AutoRun, held.run_id, with_for_update=True, populate_existing=True)
        # From here on it opens nothing more. The strategy runner sees the trade out.
        run.is_on, run.stopped_at = False, run.stopped_at or now
        trade_id = session.scalar(
            select(AutoDay.trade_id).where(AutoDay.run_id == run.id, AutoDay.state.in_(UNFINISHED))
        )
    trade = session.get(Trade, trade_id) if trade_id is not None else None
    if trade is not None and trade.closed_at is None:
        request_exit(session, trade, source=source, by=by, note=note, now=now)


def _by(signal: Signal) -> str:
    return f"{'TradingView' if signal.source == TRADINGVIEW else 'Strategy'}: {signal.name}"


def main(engine: Engine) -> None:
    with httpx.Client() as client:
        worker = SignalWorker(engine, Brokers(engine, client).make, lambda: datetime.now(UTC))
        run_until_stopped(NAME, lambda _: worker.step(), every_seconds=0.3)
