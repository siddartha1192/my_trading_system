"""Intraday trades: cheaper to hold, and closed on the same day.

The broker closes what is still open at a fixed time, for a fee. The rules:

1. This system closes such a trade a few minutes before that, so the fee is not charged.
2. From the broker's time on, nothing is sent for it any more. The broker has closed it, so
   another order would open a new position the other way round.
3. The same holds as soon as the broker no longer shows it as intraday, for example because
   the user has turned it into a delivery there.

The risk monitor does the first, the account's worker the others (see engine.py).
"""

from collections.abc import Iterable
from datetime import date, datetime, time, timedelta

from trading.core.config import IST
from trading.instruments.models import Kind, Market
from trading.orders.contracts import Contract
from trading.orders.models import AccountKind

# When each broker closes shares, and futures and options. As published in December 2026:
# https://fyers.in/whats-new/revised-intraday-square-off-timings
# https://zerodha.com/z-connect/general/changes-to-closing-auction-session-cas
# https://www.kotakneo.com/support/what-are-the-auto-square-off-timings-for-open-intraday-positions/
_BROKER_CLOSES = {
    AccountKind.FYERS_LIVE: (time(15, 20), time(15, 20)),
    AccountKind.ZERODHA_LIVE: (time(15, 25), time(15, 26)),
    AccountKind.KOTAK_LIVE: (time(15, 5), time(15, 25)),
}
_AHEAD = timedelta(minutes=5)


def broker_closes_at(kind: str, contract: Contract) -> time:
    # Paper trading follows Fyers, whose prices it uses.
    times = _BROKER_CLOSES.get(AccountKind(kind), _BROKER_CLOSES[AccountKind.FYERS_LIVE])
    return times[0] if contract.kind == Kind.EQUITY else times[1]


def closes_at(kind: str, held: Iterable[Contract]) -> time | None:
    """When this system closes a trade: all of it together, before the broker's first time."""
    times = [broker_closes_at(kind, contract) for contract in held]
    return (datetime.combine(date.min, min(times)) - _AHEAD).time() if times else None


def is_offered(contract: Contract) -> bool:
    return contract.market == Market.INDIA


def is_over(opened_at: datetime, closing: time, now: datetime) -> bool:
    """Has this time passed on the day the trade was opened?"""
    local = now.astimezone(IST)
    return local.date() > opened_at.astimezone(IST).date() or local.time() >= closing
