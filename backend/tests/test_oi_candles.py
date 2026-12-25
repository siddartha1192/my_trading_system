"""The price chart of the Open interest page: only real minutes, and what is missing."""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from tests.test_api import sign_in
from trading.api import oi as oi_api
from trading.backtest.definition import Underlying
from trading.backtest.history import DayPrices, HistoryError, NotSaved, from_minute, midnight
from trading.instruments.models import BrokerSymbol, Instrument
from trading.market_data.models import Candle, FeedStatus, LiveQuote
from trading.oi.candles import CandleBook, Minutes

DAY = date(2026, 12, 23)  # a Wednesday
EVE = date(2026, 12, 22)
OPEN, CLOSE = 555, 930


def nothing(*_: object) -> DayPrices:
    raise NotSaved("These prices are not downloaded yet")


def at(minute: int, seconds: int = 30, day: date = DAY) -> datetime:
    return from_minute(midnight(day) + minute) + timedelta(seconds=seconds)


@pytest.fixture
def index(db: Session) -> int:
    row = Instrument(
        key="NSE:NIFTY:INDEX", market="india", exchange="NSE", kind="INDEX", underlying="NIFTY",
        name="NIFTY", search_text="NIFTY", is_active=True,
    )  # fmt: skip
    db.add(row)
    db.flush()
    db.add(
        BrokerSymbol(
            instrument_id=row.id, broker="fyers", exchange="NSE", symbol="NSE:NIFTY50-INDEX",
            token="1", status="ok", verified_at=at(OPEN),
        )
    )  # fmt: skip
    db.commit()
    return row.id


@pytest.fixture
def save(db: Session, index: int) -> Callable[..., None]:
    def save(first: int, end: int, day: date = DAY, close: float = 25_010) -> None:
        for minute in range(first, end):
            db.add(
                Candle(
                    instrument_id=index, ts=at(minute, 0, day), open=25_000, high=25_020.5,
                    low=24_990, close=close, volume=0, source="live",
                )
            )  # fmt: skip
        db.commit()

    return save


def read(engine: Engine, now: datetime, day: date | None = None) -> Minutes:
    return CandleBook(engine, nothing, nothing).read(Underlying.NIFTY, day, now)


def test_today_has_real_minutes_and_the_price_of_now(
    engine: Engine, db: Session, save: Callable[..., None]
) -> None:
    save(OPEN, 600)
    save(OPEN, CLOSE, EVE, close=25_100)
    now = at(600)
    found = read(engine, now)
    assert found.rows[599] == (25_000, 25_020.5, 24_990, 25_010)
    assert (found.missing, found.is_open, found.before) == (0, True, (EVE, 25_100))
    assert 600 not in found.rows  # the feed has not said what the price is
    db.add(FeedStatus(broker="fyers", state="live", updated_at=now, quotes_at=now))
    quote = db.get_one(LiveQuote, "NSE:NIFTY50-INDEX")  # the page asked for it
    quote.price, quote.heard_at = 25_033, now  # type: ignore[assignment]
    db.commit()
    assert read(engine, now).rows[600] == (25_033,) * 4
    # A price that nobody has confirmed for minutes is not the price of now.
    assert 603 not in read(engine, at(603)).rows


def test_missing_minutes_are_counted_and_never_filled(
    engine: Engine, save: Callable[..., None], index: int
) -> None:
    save(OPEN, 600)
    save(610, CLOSE)
    save(OPEN, 700, EVE)
    found = read(engine, at(100, day=date(2026, 12, 24)), DAY)
    assert (len(found.rows), found.missing, found.is_open) == (365, 10, False)
    assert found.instrument_id == index
    assert found.before is None  # that day broke off before the close


def test_what_a_backtest_downloaded_fills_the_gaps(
    engine: Engine, save: Callable[..., None]
) -> None:
    save(OPEN, 600)

    def past(underlying: Underlying, day: date) -> DayPrices:
        if day != DAY:
            raise HistoryError("Connect Fyers")
        return DayPrices.from_candles((m, 1.0, 4.0, 0.5, 2.0) for m in range(500, 1000))

    found = CandleBook(engine, past, nothing).read(
        Underlying.NIFTY, DAY, at(0, day=date(2026, 12, 24))
    )
    assert (list(found.rows)[0], list(found.rows)[-1], found.missing) == (OPEN, CLOSE - 1, 0)
    assert (found.rows[599][0], found.rows[600]) == (25_000, (1, 4, 0.5, 2))


def test_an_index_nobody_knows_yet(engine: Engine) -> None:
    found = read(engine, at(600))
    assert (found.rows, found.instrument_id, found.before) == ({}, None, None)


def test_crypto_asks_delta_once_for_several_pages(engine: Engine) -> None:
    asked: list[date] = []

    def today(underlying: Underlying, day: date) -> DayPrices:
        asked.append(day)
        return DayPrices.from_candles((m, 1.0, 4.0, 0.5, 2.0) for m in range(1440))

    book = CandleBook(engine, nothing, today)
    for _ in range(3):
        found = book.read(Underlying.BTC, None, at(600))
        # Delta fills in the rest of the day with a flat price. That is not on the chart.
        assert (max(found.rows), found.missing, found.closes) == (600, 0, 1440)
    assert asked == [DAY]
    # A past day comes from what is saved. The reason is told if there is nothing.
    assert "not downloaded" in (book.read(Underlying.BTC, EVE, at(600)).problem or "")
    assert asked == [DAY]


def test_the_page_gets_columns(
    client: TestClient, db: Session, engine: Engine, save: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    save(OPEN, CLOSE)
    path = f"/api/oi/candles?underlying=NIFTY&day={DAY}"
    assert client.get(path).status_code == 401
    sign_in(client, db)
    monkeypatch.setattr(oi_api, "candle_book", lambda: CandleBook(engine, nothing, nothing))
    found = client.get(path).json()
    assert {len(found[name]) for name in ("minutes", "open", "high", "low", "close")} == {375}
    assert (found["high"][0], found["opens"], found["closes"]) == (25_020.5, OPEN, CLOSE)
    empty = client.get("/api/oi/candles?underlying=NIFTY&day=2026-12-21").json()
    assert (empty["minutes"], empty["open"], empty["missing"]) == ([], [], 375)
    ahead = datetime.now(UTC).date() + timedelta(days=9)
    assert client.get(f"/api/oi/candles?underlying=NIFTY&day={ahead}").status_code == 422
