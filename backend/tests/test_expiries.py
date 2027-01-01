"""Which expiries are real. The days are those of the exchange."""

from datetime import date, timedelta

import pytest

from trading.backtest.definition import Underlying
from trading.backtest.expiries import describe, offered, without_replaced

NIFTY, SENSEX = Underlying.NIFTY, Underlying.SENSEX
TUESDAYS = [date(2026, 12, 1) + timedelta(days=7 * n) for n in range(5)]


@pytest.mark.parametrize("index", ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"])
def test_a_day_that_was_moved_is_left_out(index: str) -> None:
    last, old = date(2026, 12, 29), date(2026, 12, 31)
    assert without_replaced(Underlying(index), [last, old]) == [last]
    assert without_replaced(SENSEX, [last, old]) == [old]  # BSE has Thursdays


def test_holidays_keep_their_expiry() -> None:
    days = [
        date(2023, 3, 23), date(2023, 3, 29), date(2023, 4, 6),  # the 30th was a holiday
        date(2025, 8, 28), date(2025, 9, 2),  # the first Tuesday
        date(2026, 11, 17), date(2026, 11, 23), *TUESDAYS, date(2027, 1, 25),
    ]  # fmt: skip
    assert without_replaced(NIFTY, days) == days
    # Moved over a weekend, it is in the same week as the expiry before.
    friday = [date(2026, 12, 1), date(2026, 12, 4)]
    assert without_replaced(NIFTY, friday) == friday


def test_only_a_replacement_hides_a_day() -> None:
    """Should the exchange choose another weekday, its list is still right."""
    wednesdays = [day + timedelta(days=1) for day in TUESDAYS]
    assert without_replaced(NIFTY, wednesdays) == wednesdays
    assert without_replaced(NIFTY, [date(2026, 12, 31)]) == [date(2026, 12, 31)]


def test_days_without_a_known_rule_are_kept() -> None:
    days = [date(2024, 1, 24), date(2024, 1, 25)]
    assert without_replaced(Underlying.BANKNIFTY, days) == days
    assert [note.monthly for note in describe(Underlying.BANKNIFTY, days)] == [None, None]
    assert without_replaced(Underlying.BTC, days) == days


def test_four_weeks_and_two_months() -> None:
    december, january = date(2026, 12, 29), date(2027, 1, 25)
    weeks = [*TUESDAYS[:4], date(2027, 1, 5), date(2027, 1, 12), date(2027, 1, 19)]
    listed = sorted([date(2026, 11, 23), *weeks, december, january, date(2027, 2, 23)])

    def on(day: date) -> list[date]:
        return offered([item for item in listed if item >= day], day)

    first_four = weeks[:4]
    assert on(date(2026, 11, 20)) == [date(2026, 11, 23), *first_four, december]
    # It expires today, and the next two months are there too.
    assert on(date(2026, 11, 23)) == [date(2026, 11, 23), *first_four, december, january]
    assert on(date(2026, 11, 25)) == [*first_four, december, january]
    assert on(december) == [december, *weeks[4:], january, date(2027, 2, 23)]


def test_an_index_without_weekly_expiries() -> None:
    months = [date(2026, 12, 29), date(2027, 1, 25), date(2027, 2, 23), date(2027, 3, 30)]
    assert offered(months, date(2026, 12, 1)) == months[:2]
