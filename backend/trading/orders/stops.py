"""Stop orders: what was bought is sold when its price falls to a level.

The order waits at the broker, so it works while this system is off. The rules:

1. It is placed once the buying is done, for what is really held, and again whenever that
   or the level changes. Indian brokers end every order at the close, so it is placed again
   each morning.
2. Nothing else is sold until the broker has confirmed that the stop order is gone, or the
   same thing could be sold twice. A trade is not over before then either.
3. This system watches the same level. It sells by itself if the broker refused the order, or
   if the price jumped past the order's limit.

The account's worker does the first two (see engine.py), the risk monitor the third.
"""

from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from sqlalchemy import Select, exists, select
from sqlalchemy.orm import Session

from trading.orders.contracts import Contract
from trading.orders.models import (
    ACTIVE_GROUPS,
    LIVE_ORDERS,
    UNCLEAR_ORDERS,
    Order,
    OrderGroup,
    OrderLeg,
    Position,
    Purpose,
    Trade,
)
from trading.orders.requests import request_exit

MIN_ROOM_TICKS = 5


def is_wanted(trade: Trade) -> bool:
    return trade.stop_order_pct is not None or trade.stop_order_price is not None


def level(trade: Trade, position: Position, tick: Decimal) -> Decimal | None:
    """The price at which a position is sold, or None if it has none."""
    if position.quantity <= 0:
        return None
    if position.stop_price is not None:
        price = position.stop_price
    elif trade.stop_order_price is not None:
        price = trade.stop_order_price
    elif trade.stop_order_pct is not None:
        price = position.average_price * (1 - trade.stop_order_pct / 100)
    else:
        return None
    return max(rounded_down(price, tick), tick)


def lowest_sale(trigger: Decimal, slippage_pct: Decimal, tick: Decimal) -> Decimal:
    """The limit of a stop order. NSE takes no stop orders without one for options, and one
    without a limit could sell at any price in an empty market."""
    room = max(trigger * slippage_pct / 100, tick * MIN_ROOM_TICKS)
    return max((trigger - room) / tick, Decimal(1)).to_integral_value(ROUND_CEILING) * tick


def rounded_down(price: Decimal, tick: Decimal) -> Decimal:
    return (price / tick).to_integral_value(ROUND_FLOOR) * tick


def waiting(trade_id: int) -> Select[Order]:
    """The stop orders of a trade that the broker has, or may have."""
    return (
        select(Order)
        .join(OrderLeg, OrderLeg.id == Order.leg_id)
        .join(OrderGroup, OrderGroup.id == OrderLeg.group_id)
        .where(
            OrderGroup.trade_id == trade_id,
            OrderGroup.purpose == Purpose.STOP,
            Order.state.in_((*LIVE_ORDERS, *UNCLEAR_ORDERS)),
        )
    )


def is_closing(session: Session, trade_id: int, instrument_id: int) -> bool:
    """Is this contract, or the whole trade, being closed?"""
    leg = exists().where(
        OrderLeg.group_id == OrderGroup.id, OrderLeg.instrument_id == instrument_id
    )
    return bool(
        session.scalar(
            select(
                exists().where(
                    OrderGroup.trade_id == trade_id,
                    OrderGroup.purpose == Purpose.EXIT,
                    OrderGroup.state.in_(ACTIVE_GROUPS),
                    OrderGroup.closes_all | leg,
                )
            )
        )
    )


def sell(
    session: Session, trade: Trade, position: Position, contract: Contract, note: str, now: datetime
) -> bool:
    """Sell a position at the market, whose price has passed its level. Returns False if that
    has been asked for already."""
    if is_closing(session, trade.id, position.instrument_id):
        return False
    others = session.scalar(
        select(
            exists().where(
                Position.trade_id == trade.id,
                Position.instrument_id != position.instrument_id,
                Position.quantity != 0,
            )
        )
    )
    request_exit(
        session,
        trade,
        source="stop_loss",
        by="system",
        note=f"{contract.key}: {note}",
        now=now,
        only={position.instrument_id: position.quantity} if others else None,
    )
    return True
