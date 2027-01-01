"""The day of the week on which index options expire, and what that says about a list of them.

Brokers' lists of past expiries can still hold the day a contract was first listed for. NSE
moved its expiries from Thursday to Tuesday in September 2025, and contracts that were already
listed moved with them: Nifty's for 31 December 2026 became 29 December. Both can be in a list.

The list stays what counts. A day is only left out if another one in the list took its place,
so a rule that has changed since this was written never hides a real expiry.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from trading.backtest.definition import Underlying

_TUESDAY, _THURSDAY = 1, 3
_WEEK = timedelta(days=7)
# An expiry on a holiday moves to the trading day before. Over a weekend that is 4 days.
_FURTHEST_MOVE = timedelta(days=4)

# The last expiries under the old rules were on 28 August 2025 (NSE circular NSE/FAOP/68747).
_NEW_RULES = date(2025, 8, 29)
# Before that, only Nifty kept to one day for as long as there are prices. The others changed
# several times, so their lists are taken as they are.
_BEFORE = {Underlying.NIFTY: _THURSDAY}
_SINCE = {
    Underlying.NIFTY: _TUESDAY,
    Underlying.BANKNIFTY: _TUESDAY,
    Underlying.FINNIFTY: _TUESDAY,
    Underlying.MIDCPNIFTY: _TUESDAY,
    Underlying.SENSEX: _THURSDAY,
}


@dataclass(frozen=True, slots=True)
class Note:
    """What to tell the user about an expiry."""

    expiry: date
    monthly: bool | None  # None: not known
    moved_from: date | None  # the usual day, which was a holiday


def _usual(underlying: Underlying, day: date) -> date | None:
    """The first usual expiry day on or after a day. None if the rule is not known."""
    weekday = (_SINCE if day >= _NEW_RULES else _BEFORE).get(underlying)
    if weekday is None:
        return None
    return day + timedelta(days=(weekday - day.weekday()) % 7)


def without_replaced(underlying: Underlying, listed: Iterable[date]) -> list[date]:
    """Leave out days whose contracts were moved to another day in the list."""
    days = set(listed)

    def is_replaced(day: date) -> bool:
        usual = _usual(underlying, day)
        if usual is None or usual == day:
            return False
        if usual in days:
            return True
        # Too early to be that expiry, moved for a holiday. Then it belongs to the one before.
        before = usual - _WEEK
        return usual - day > _FURTHEST_MOVE and any(
            before - _FURTHEST_MOVE <= other <= before for other in days
        )

    return sorted(day for day in days if not is_replaced(day))


def offered(
    upcoming: Sequence[date], today: date, *, weeklies: int = 4, months: int = 2
) -> list[date]:
    """The next weekly expiries and the next monthly ones.

    A monthly one that expires today can still be traded, so it is shown as well, but it is
    not one of the next. Weekly ones count today, because the exchange lists only four.
    """
    monthly = sorted({(day.year, day.month): day for day in upcoming}.values())
    months += today in monthly
    weekly = [day for day in upcoming if day not in monthly]
    return sorted([*weekly[:weeklies], *monthly[:months]])


def describe(underlying: Underlying, expiries: Sequence[date]) -> list[Note]:
    notes = []
    for day in expiries:
        usual = _usual(underlying, day)
        if usual is None or usual - day > _FURTHEST_MOVE:
            notes.append(Note(day, None, None))
            continue
        monthly = (usual + _WEEK).month != usual.month
        notes.append(Note(day, monthly, usual if usual != day else None))
    return notes
