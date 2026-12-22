from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from tests.market import TODAY, add_days, add_future, add_share, at
from tests.test_market_data import LOGIN, log_in, rest_with
from trading.core.config import IST
from trading.fyers.connection import PLANS, Plan
from trading.market_data.collector import Collector
from trading.market_data.daily import DailyCollector, first_day_wanted
from trading.market_data.models import DailyCandle, DailyCoverage, MarketSnapshot

MONDAY = date(2026, 12, 21)


def quote(close: float, before: float, **changes: Any) -> dict[str, Any]:
    midnight = datetime(2026, 12, 22, 5, 30, tzinfo=IST).timestamp()
    return {
        "lp": close,
        "open_price": before,
        "high_price": max(close, before),
        "low_price": min(close, before),
        "prev_close_price": before,
        "volume": 500,
        "tt": str(int(midnight)),
        **changes,
    }


class Quotes:
    """Answers quote requests, and history requests with nothing."""

    def __init__(self, engine: Engine) -> None:
        self.prices: dict[str, dict[str, Any]] = {}
        self.calls: list[int] = []
        self.daily = DailyCollector(engine, rest_with(engine, self.reply))

    def reply(self, request: httpx.Request) -> Any:
        symbols = request.url.params["symbols"].split(",")
        self.calls.append(len(symbols))
        found = [
            {"n": symbol, "s": "ok", "v": self.prices[symbol]}
            if symbol in self.prices
            else {"n": symbol, "s": "error", "v": {"errmsg": "unknown"}}
            for symbol in symbols
        ]
        return {"s": "ok", "code": 200, "d": found}

    def sweep(self, db: Session, now: datetime) -> bool:
        did = False
        while self.daily.sweep(db, LOGIN, now):
            did = True
        db.expire_all()
        return did


def candles(db: Session, instrument: int) -> list[DailyCandle]:
    rows = select(DailyCandle).where(DailyCandle.instrument_id == instrument)
    return list(db.scalars(rows.order_by(DailyCandle.day)))


def test_quotes_become_todays_candle_and_then_final(engine: Engine, db: Session) -> None:
    share = add_share(db, "AAA")
    idle = add_share(db, "IDLE")
    add_days(db, share, [100, 101])
    add_days(db, idle, [50, 50])
    market = Quotes(engine)
    market.prices = {
        "NSE:AAA-EQ": quote(103, 101),
        "NSE:IDLE-EQ": quote(50, 50, volume=0),
    }
    assert market.sweep(db, at("10:00"))
    today = candles(db, share)[-1]
    assert (today.day, today.close, today.volume, today.is_final) == (TODAY, 103, 500, False)
    assert len(candles(db, idle)) == 2  # it did not trade

    assert not market.sweep(db, at("10:10"))  # not due yet
    assert not market.sweep(db, at("15:50"))  # the closing price is not settled
    market.prices["NSE:AAA-EQ"] = quote(104, 101)
    assert market.sweep(db, at("16:00"))
    today = candles(db, share)[-1]
    assert (today.close, today.is_final) == (104, True)
    for instrument in (share, idle):  # a day without a trade is still accounted for
        coverage = db.get(DailyCoverage, instrument)
        assert coverage is not None
        assert coverage.to_day == TODAY
    assert not market.sweep(db, at("17:00"))
    assert not Quotes(engine).sweep(db, at("17:00"))  # after a restart


def test_fifty_shares_are_asked_for_at_a_time(engine: Engine, db: Session) -> None:
    for number in range(60):
        add_share(db, f"S{number}")
    market = Quotes(engine)
    assert market.sweep(db, at("10:00"))
    assert market.calls == [50, 10]


def test_no_quotes_on_a_holiday(engine: Engine, db: Session) -> None:
    add_share(db, "AAA")
    assert not Quotes(engine).sweep(db, at("10:00", date(2026, 12, 25)))


def test_old_quotes_are_not_taken_for_today(engine: Engine, db: Session) -> None:
    share = add_share(db, "AAA")
    market = Quotes(engine)
    yesterday = datetime(2026, 12, 21, 5, 30, tzinfo=IST).timestamp()
    market.prices = {"NSE:AAA-EQ": quote(103, 101, tt=str(int(yesterday)))}
    market.sweep(db, at("10:00"))
    assert candles(db, share) == []


def test_a_holiday_missing_from_the_calendar_is_noticed(engine: Engine, db: Session) -> None:
    market = Quotes(engine)
    shares = [add_share(db, f"S{number}") for number in range(110)]
    for number, share in enumerate(shares):
        add_days(db, share, [100])
        # Quotes still show the day before: open 100, high 101, low 99, volume 1000.
        market.prices[f"NSE:S{number}-EQ"] = quote(
            100, 100, high_price=101, low_price=99, volume=1000
        )
    market.sweep(db, at("16:00"))
    assert len(candles(db, shares[0])) == 1
    assert db.scalars(select(MarketSnapshot.shares)).one() == 0


def test_official_close_corrects_yesterday(engine: Engine, db: Session) -> None:
    share = add_share(db, "AAA")
    add_days(db, share, [100, 101], source="quote")
    market = Quotes(engine)
    market.prices = {"NSE:AAA-EQ": quote(103, 101, prev_close_price=101.35)}
    market.sweep(db, at("10:00"))
    assert [row.close for row in candles(db, share)] == [100, Decimal("101.35"), 103]


def test_a_split_downloads_the_history_again_once_a_day(engine: Engine, db: Session) -> None:
    share = add_share(db, "AAA")
    add_days(db, share, [100, 101])
    market = Quotes(engine)
    market.prices = {"NSE:AAA-EQ": quote(51, 50.5)}
    market.sweep(db, at("10:00"))
    assert [row.day for row in candles(db, share)] == [TODAY]
    coverage = db.get(DailyCoverage, share)
    assert coverage is not None
    assert (coverage.to_day, coverage.restarted_on) == (None, TODAY)

    db.query(DailyCandle).delete()
    add_days(db, share, [100, 101])  # the broker has not adjusted its history
    market.sweep(db, at("11:00"))
    assert len(candles(db, share)) == 3


def test_history_starts_with_recent_days_of_traded_shares(engine: Engine, db: Session) -> None:
    add_share(db, "QUIET")
    busy = add_share(db, "BUSY")
    add_future(db, "BUSY")
    asked: list[tuple[str, date, date]] = []

    def reply(request: httpx.Request) -> Any:
        params = request.url.params
        first, last = (date.fromisoformat(params[name]) for name in ("range_from", "range_to"))
        asked.append((params["symbol"], first, last))
        stamp = datetime(last.year, last.month, last.day, 5, 30, tzinfo=IST).timestamp()
        return {"s": "ok", "candles": [[stamp, 10, 12, 9, 11, 5000]]}

    daily = DailyCollector(engine, rest_with(engine, reply))
    while daily.fill_history(db, LOGIN, TODAY):
        pass
    target = first_day_wanted(TODAY)
    assert [symbol for symbol, *_ in asked[:2]] == ["NSE:BUSY-EQ", "NSE:QUIET-EQ"]
    assert all(last == MONDAY for _, _, last in asked[:2])
    assert {symbol for symbol, *_ in asked[2:4]} == {"NSE:BUSY-EQ"}
    mine = [(first, last) for symbol, first, last in asked if symbol == "NSE:BUSY-EQ"]
    assert mine[-1][0] == target
    for newer, older in zip(mine, mine[1:], strict=False):
        assert older[1] == newer[0] - timedelta(days=1)
    assert all((last - first).days < 366 for first, last in mine)
    assert candles(db, busy)[-1].close == 11

    asked.clear()  # the next day only the new day is missing
    assert daily.fill_history(db, LOGIN, date(2026, 12, 23))
    assert asked == [("NSE:BUSY-EQ", TODAY, TODAY)]


def test_a_failed_history_download_waits(engine: Engine, db: Session) -> None:
    share = add_share(db, "AAA")
    rest = rest_with(engine, lambda _: {"s": "error", "code": -300, "message": "bad symbol"})
    daily = DailyCollector(engine, rest)
    assert daily.fill_history(db, LOGIN, TODAY)
    assert not daily.fill_history(db, LOGIN, TODAY)
    coverage = db.get(DailyCoverage, share)
    assert coverage is not None
    assert "bad symbol" in (coverage.error or "")


def test_downloads_pause_but_quotes_continue(
    engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(PLANS, "standard", Plan(100, 0.0, 100, 0, 30))
    monkeypatch.setattr("trading.fyers.rest.is_trading_day", lambda _: True)
    log_in(db)
    share = add_share(db, "AAA")
    seen = []

    def reply(request: httpx.Request) -> Any:
        seen.append(request.url.path.rpartition("/")[2])
        return {"s": "ok", "d": [{"n": "NSE:AAA-EQ", "s": "ok", "v": quote(10, 10)}]}

    collector = Collector(engine, rest_with(engine, reply))
    while collector.step(at("16:10")):
        pass
    assert seen == ["quotes"]
    assert candles(db, share)[-1].is_final
