"""Exchange trading days, used to decide when missing data is a problem.

It never decides whether to save data: anything the exchange sends is kept.
"""

from datetime import date, datetime, time, timedelta

from trading.core.config import IST

OPEN, CLOSE = time(9, 15), time(15, 30)
# F&O contracts trade a little longer than the cash market.
LAST_CLOSE = time(15, 45)

# From https://zerodha.com/marketintel/holiday-calendar/ on 22 December 2026.
# Check against the NSE circular, and add 2028 when it is published.
_HOLIDAYS = frozenset(
    {
        date(2026, 12, 25),
        date(2027, 1, 26),
        date(2027, 3, 10),
        date(2027, 3, 22),
        date(2027, 3, 26),
        date(2027, 4, 14),
        date(2027, 4, 15),
        date(2027, 4, 19),
        date(2027, 5, 17),
        date(2027, 6, 16),
        date(2027, 10, 29),
    }
)


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in _HOLIDAYS


def last_trading_day(before: date) -> date:
    day = before - timedelta(days=1)
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


def is_open(now: datetime, close: time = CLOSE) -> bool:
    local = now.astimezone(IST)
    return is_trading_day(local.date()) and OPEN <= local.time() < close


def missed_days(last_data_at: datetime | None, now: datetime) -> tuple[date, date] | None:
    """Return the first and last day on which trading happened since data last arrived."""
    today = now.astimezone(IST)
    first = last_data_at.astimezone(IST) if last_data_at else datetime.combine(today, OPEN, IST)
    missed = []
    day = first.date()
    while day <= today.date():
        opened = datetime.combine(day, OPEN, IST)
        closed = datetime.combine(day, LAST_CLOSE, IST)
        if is_trading_day(day) and max(first, opened) < min(today, closed):
            missed.append(day)
        day += timedelta(days=1)
    return (missed[0], missed[-1]) if missed else None
