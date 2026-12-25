"""A broker that fills orders against real prices without sending them anywhere."""

import contextlib
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import Engine, case, func, or_, select
from sqlalchemy.orm import Session

from trading.instruments.models import Broker, BrokerSymbol, Instrument, Market
from trading.orders.broker import (
    Holding,
    NoPrice,
    OutsideFill,
    Refused,
    Ticket,
    Update,
    Venue,
)
from trading.orders.contracts import Contract
from trading.orders.models import LIVE_ORDERS, OrderState, PaperOrder


class PaperBroker:
    """Each call commits by itself, as a real broker would, whatever the caller does next."""

    def __init__(
        self,
        engine: Engine,
        account_id: int,
        venue: Venue,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.venue = venue
        self._engine = engine
        self._account_id = account_id
        self._clock = clock

    def place(self, ticket: Ticket) -> Update:
        if closed := ticket.contract.closed_reason(self._clock()):
            raise Refused(closed)
        order = PaperOrder(
            account_id=self._account_id,
            reference=ticket.reference,
            instrument_id=ticket.contract.id,
            side=ticket.side,
            quantity=ticket.quantity,
            limit_price=ticket.limit_price,
            trigger_price=ticket.trigger_price,
            rests=ticket.rests,
            state=OrderState.OPEN,
            filled=Decimal(0),
            value=Decimal(0),
            fee=Decimal(0),
        )
        try:
            self._match(order, ticket.contract)
        except NoPrice as exc:
            raise Refused(str(exc), can_retry=True) from exc
        if not order.rests and order.state != OrderState.FILLED:
            order.state = OrderState.CANCELLED
        with Session(self._engine) as session:
            session.add(order)
            session.commit()
            return _update(order)

    def _match(self, order: PaperOrder, contract: Contract) -> None:
        """Take what the real order book offers, level by level."""
        if order.trigger_price is not None:
            # The price is looked at first, because that costs no call where there is a feed.
            mark = self.venue.marks([contract]).get(contract.id)
            if mark is None:
                return
            passed = mark.price - order.trigger_price
            if passed < 0 if order.side == "buy" else passed > 0:
                return
            order.trigger_price = None
        book = self.venue.book(contract)
        buying = order.side == "buy"
        filled = value = Decimal(0)
        for level in book.asks if buying else book.bids:
            beyond = level.price > order.limit_price if buying else level.price < order.limit_price
            wanted = order.quantity - order.filled - filled
            if beyond or wanted <= 0:
                break
            taken = min(wanted, level.size)
            filled += taken
            value += taken * level.price
        if filled > 0:
            order.filled += filled
            order.value += value
            order.fee += self.venue.fee(contract, order.side, filled, value / filled)
            order.state = (
                OrderState.FILLED if order.filled == order.quantity else OrderState.PARTIAL
            )

    def find(self, ticket_reference: str, contract: Contract, since: datetime) -> Update | None:
        with Session(self._engine) as session:
            order = session.scalar(
                select(PaperOrder).where(PaperOrder.reference == ticket_reference).with_for_update()
            )
            if order is None:
                return None
            if order.state in LIVE_ORDERS:
                if contract.closed_reason(self._clock()):
                    order.state = OrderState.CANCELLED
                else:
                    with contextlib.suppress(NoPrice):  # then it keeps waiting
                        self._match(order, contract)
            session.commit()
            return _update(order)

    def cancel(self, reference: str, broker_order_id: str, contract: Contract) -> None:
        with Session(self._engine) as session:
            order = session.scalar(
                select(PaperOrder).where(PaperOrder.reference == reference).with_for_update()
            )
            if order is not None and order.state in LIVE_ORDERS:
                order.state = OrderState.CANCELLED
                session.commit()

    def holdings(self) -> dict[str, Holding]:
        signed = case((PaperOrder.side == "buy", 1), else_=-1)
        quantity = func.sum(signed * PaperOrder.filled)
        with Session(self._engine) as session:
            rows = session.execute(
                select(
                    BrokerSymbol.symbol,
                    quantity,
                    func.sum(PaperOrder.value) / func.nullif(func.sum(PaperOrder.filled), 0),
                )
                .join(Instrument, Instrument.id == PaperOrder.instrument_id)
                .join(BrokerSymbol, BrokerSymbol.instrument_id == Instrument.id)
                .where(
                    PaperOrder.account_id == self._account_id,
                    or_(Instrument.expires_at.is_(None), Instrument.expires_at > self._clock()),
                    ((Instrument.market == Market.INDIA) & (BrokerSymbol.broker == Broker.FYERS))
                    | (
                        (Instrument.market == Market.CRYPTO) & (BrokerSymbol.broker == Broker.DELTA)
                    ),
                )
                .group_by(BrokerSymbol.symbol)
                .having(quantity != 0)
            )
            return {symbol: Holding(size, price) for symbol, size, price in rows}

    def fills(self, since: datetime) -> list[OutsideFill]:
        return []  # nothing else can trade on a paper account

    def funds(self) -> Decimal | None:
        return None

    def keep_alive(self, now: datetime, *, has_stops: bool = False) -> bool:
        return False


def _update(order: PaperOrder) -> Update:
    return Update(
        broker_order_id=f"paper-{order.id}",
        state=OrderState(order.state),
        filled=order.filled,
        average_price=order.value / order.filled if order.filled else None,
        fee=order.fee,
        reason=None if order.state != OrderState.CANCELLED or order.rests else "Not enough offered",
    )
