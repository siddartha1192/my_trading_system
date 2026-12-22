from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest

from trading.core.config import IST
from trading.fyers.protocol import Quote
from trading.market_data.calendar import is_open, is_trading_day, missed_days
from trading.market_data.candles import CandleBuilder, LiveCandle, Watched
from trading.market_data.universe import trading_hours

SHARE = Watched(1, time(9, 15), time(15, 30))


def at(clock: str, day: int = 22) -> datetime:
    return datetime.combine(date(2026, 12, day), time.fromisoformat(clock), IST)


def quote(
    clock: str,
    price: str,
    volume: int | None,
    *,
    high: str | None = None,
    low: str | None = None,
    day: int = 22,
) -> Quote:
    return Quote(
        topic="sf|nse_cm|1",
        price=Decimal(price),
        high=Decimal(high) if high else None,
        low=Decimal(low) if low else None,
        volume=volume,
        traded_at=int(at(clock, day).timestamp()),
    )


def build(*quotes: Quote, now: str = "15:59:59") -> list[LiveCandle]:
    builder = CandleBuilder()
    for item in quotes:
        builder.add(SHARE, item)
    return builder.take_closed(at(now))


def summary(candle: LiveCandle) -> tuple[str, ...]:
    values = (candle.open, candle.high, candle.low, candle.close, candle.volume)
    return tuple(str(value) for value in values)


def test_builds_one_candle_per_minute() -> None:
    first, second = build(
        quote("09:59:58", "100", 1000),
        quote("10:00:01", "101", 1010),
        quote("10:00:20", "99", 1030),
        quote("10:00:59", "100.5", 1035),
        quote("10:01:00", "102", 1040),
    )
    assert summary(first) == ("101", "101", "99", "100.5", "35")
    assert first.minute == int(at("10:00").timestamp())
    assert summary(second) == ("102", "102", "102", "102", "5")


def test_the_first_quote_is_only_a_starting_point() -> None:
    assert build(quote("10:00:01", "101", 1010)) == []


def test_a_change_of_bid_or_ask_is_not_a_trade() -> None:
    assert build(quote("10:00:01", "101", 1010), quote("10:00:01", "101", 1010)) == []


def test_catches_a_high_or_low_the_feed_skipped() -> None:
    (candle,) = build(
        quote("10:00:01", "100", 10, high="105", low="95"),
        quote("10:00:05", "101", 20, high="107", low="95"),
        quote("10:00:09", "102", 30, high="107", low="94"),
    )
    assert summary(candle) == ("101", "107", "94", "102", "20")


def test_first_trade_of_the_day_starts_a_new_total() -> None:
    (candle,) = build(
        quote("15:29:59", "100", 5000, high="120", low="80", day=21),
        quote("09:15:02", "103", 40, high="103", low="103"),
    )
    assert summary(candle) == ("103", "103", "103", "103", "40")


def test_ignores_trades_outside_the_instruments_own_hours() -> None:
    assert (
        build(
            quote("09:00:00", "1", 1),
            quote("09:08:00", "2", 2),
            quote("15:30:00", "3", 3),
            quote("15:41:00", "4", 4),
        )
        == []
    )


def test_waits_for_late_trades_then_closes_the_minute_for_good() -> None:
    builder = CandleBuilder()
    builder.add(SHARE, quote("10:00:00", "100", 10))
    builder.add(SHARE, quote("10:00:30", "101", 20))
    assert builder.take_closed(at("10:01:01")) == []
    assert len(builder.take_closed(at("10:01:02"))) == 1
    builder.add(SHARE, quote("10:00:59", "150", 30))
    assert builder.take_closed(at("10:05:00")) == []


def test_volume_missed_while_disconnected_is_not_put_in_one_minute() -> None:
    builder = CandleBuilder()
    builder.add(SHARE, quote("10:00:00", "100", 10))
    builder.reset()
    builder.add(SHARE, quote("10:20:00", "100", 90_000))
    builder.add(SHARE, quote("10:20:05", "101", 90_005))
    (candle,) = builder.take_closed(at("10:30:00"))
    assert candle.volume == 5


def test_index_candle_has_no_volume() -> None:
    (candle,) = build(quote("10:00:01", "24000", None), quote("10:00:02", "24001", None))
    assert summary(candle) == ("24001", "24001", "24001", "24001", "0")


def test_trading_hours() -> None:
    assert trading_hours("0915-1545|1815-1915") == (time(9, 15), time(15, 45))
    assert trading_hours("0915-1530|1815-1915:") == (time(9, 15), time(15, 30))
    assert trading_hours(None) == trading_hours("") == (time(9, 15), time(15, 30))


def test_calendar() -> None:
    assert is_trading_day(date(2026, 12, 24))
    assert not is_trading_day(date(2026, 12, 25))  # Christmas
    assert not is_trading_day(date(2026, 12, 26))  # Saturday
    assert is_open(at("09:15"))
    assert not is_open(at("15:30"))


@pytest.mark.parametrize(
    ("last", "now", "expected"),
    [
        (at("10:00"), at("10:01"), (22, 22)),
        (at("15:50"), at("08:00", 23), None),
        (at("15:50"), at("09:20", 23), (23, 23)),
        (at("11:00", 24), at("10:00", 28), (24, 28)),  # over Christmas and a weekend
        (at("15:50", 24), at("12:00", 27), None),
        (None, at("11:00"), (22, 22)),
        (None, at("08:00"), None),
    ],
)
def test_missed_days(
    last: datetime | None, now: datetime, expected: tuple[int, int] | None
) -> None:
    found = missed_days(last, now)
    assert (found and (found[0].day, found[1].day)) == expected
    assert missed_days(now + timedelta(seconds=1), now) is None
