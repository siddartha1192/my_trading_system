"""Past prices with volume, for any share, index or perpetual.

Finished stretches are kept in the database. A share's are kept for the day only, because a
split or bonus changes all of its earlier prices.
"""

import threading
import zlib
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

import httpx
import numpy as np
from numpy.typing import NDArray
from sqlalchemy import Engine
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from trading.backtest.history import HistoryError, Stopped
from trading.backtest.sources import DeltaSource, FyersSource
from trading.core.config import IST
from trading.lab.bars import INDIA_CLOSES, INDIA_OPENS, Bars, day_number
from trading.lab.market import Instruments
from trading.lab.models import LabCandles
from trading.lab.settings import Market as MarketSettings

type Rows = NDArray[np.float64]  # opening minute since 1970, open, high, low, close, volume
type Progress = Callable[[float, str], None]

_DELTA_NAMES = {
    3: "3m", 5: "5m", 15: "15m", 30: "30m", 60: "1h", 120: "2h", 240: "4h", 1440: "1d",
}  # fmt: skip
_DELTA_POINTS = 3900  # it gives 4,000 at most
_EMPTY = np.empty((0, 6))
_WARM_UP_BARS = 3000
FIRST = {"delta": date(2023, 12, 18), "fyers": date(2017, 7, 3)}


def warm_from(settings: MarketSettings, first: date, *, is_india: bool) -> date:
    """Enough history for slow averages to settle, and the same start every time.

    A test and a live strategy both read this much from before their first day.
    """
    if settings.minutes >= 1440:
        return first - timedelta(days=365 * 4)
    a_day = (INDIA_CLOSES - INDIA_OPENS if is_india else 1440) / settings.minutes
    days = _WARM_UP_BARS / a_day * (1.5 if is_india else 1)
    return first - timedelta(days=int(days) + 5)


def _nothing(_: float, __: str) -> None:
    return None


class BarStore:
    def __init__(
        self,
        engine: Engine,
        client: httpx.Client,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self._client = client
        self._clock = clock
        self._delta = DeltaSource(client)
        self.stopped = threading.Event()

    def load(
        self,
        item: Instruments,
        minutes: int,
        first: date,
        last: date,
        progress: Progress = _nothing,
    ) -> Bars:
        """Bars of finished days, from `first` to `last` at the latest."""
        today = self._today(item)
        first, last = max(first, FIRST[item.source]), min(last, today - timedelta(days=1))
        base = _base(item, minutes)
        span = _span(item, base)
        parts: list[Rows] = []
        start = first - timedelta(days=first.toordinal() % span)
        starts = [
            start + timedelta(days=n) for n in range(0, max((last - start).days + 1, 0), span)
        ]
        for number, day in enumerate(starts):
            if self.stopped.is_set():
                raise Stopped
            progress(number / len(starts), f"Loading prices of {item.name}, {day:%B %Y}")
            end = min(day + timedelta(days=span - 1), today - timedelta(days=1))
            parts.append(self._stretch(item, base, day, end, whole=end < today, today=today))
        rows = np.concatenate(parts) if parts else _EMPTY
        return _build(item, _within(item, rows, first, last), minutes)

    def current(self, item: Instruments, minutes: int, since: date) -> Bars:
        """All bars since a day, with those of today that have finished."""
        today = self._today(item)
        past = self.load(item, minutes, since, today)
        rows = self._download(item, _base(item, minutes), today, today)
        fresh = _build(item, _within(item, rows, today, today), minutes)
        now = self._clock().timestamp() / 60
        fresh = fresh.part(0, int((fresh.ends <= now).sum()))
        return past.joined(fresh)

    def _today(self, item: Instruments) -> date:
        return self._clock().astimezone(IST if item.is_india else UTC).date()

    def _stretch(
        self, item: Instruments, base: int, first: date, last: date, *, whole: bool, today: date
    ) -> Rows:
        with Session(self._engine) as session:
            saved = session.get(LabCandles, (item.source, item.symbol, base, first))
            if saved is not None and saved.last_day >= last:
                same_day = (
                    saved.saved_at.astimezone(IST).date() == self._clock().astimezone(IST).date()
                )
                if same_day or not item.is_share:
                    return np.frombuffer(zlib.decompress(saved.rows)).reshape(-1, 6)
        rows = self._download(item, base, first, last)
        values = {
            "last_day": last,
            "rows": zlib.compress(rows.astype("<f8").tobytes(), 3),
            "saved_at": self._clock(),
        }
        with Session(self._engine) as session:
            session.execute(
                insert(LabCandles)
                .values(
                    source=item.source,
                    symbol=item.symbol,
                    minutes=base,
                    first_day=first,
                    **values,
                )
                .on_conflict_do_update(constraint="pk_lab_candles", set_=values)
            )
            session.commit()
        return rows

    def _download(self, item: Instruments, base: int, first: date, last: date) -> Rows:
        if item.source == "delta":
            start = day_number(first) * 86400
            end = (day_number(last) + 1) * 86400 - 1
            body = self._delta._get(
                "/v2/history/candles",
                {
                    "symbol": item.symbol,
                    "resolution": _DELTA_NAMES[base],
                    "start": start,
                    "end": end,
                },
            )
            found = [
                [row["time"] / 60, *(row[name] or 0 for name in _COLUMNS)]
                for row in body["result"]
                if start <= row["time"] <= end
            ]
        else:
            fyers = FyersSource(self._engine, self._client, last, self._clock)
            if base == 1440:
                days = fyers._ask(
                    lambda login: fyers._rest.daily_candles(login, item.symbol, first, last)
                )
                opens = INDIA_OPENS - 330
                found = [[day_number(day) * 1440 + opens, *values] for day, values in days]
            else:
                candles = fyers._ask(
                    lambda login: fyers._rest.minute_candles(
                        login, item.symbol, first, last, bulk=first < self._today(item)
                    )
                )
                found = [[row[0] / 60, *row[1:6]] for row in candles]
        if not found:
            return _EMPTY
        rows = np.array(found, dtype=np.float64)
        rows = rows[np.argsort(rows[:, 0], kind="stable")]
        usable = np.isfinite(rows).all(axis=1) & (rows[:, 1:5] > 0).all(axis=1)
        return rows[usable]


_COLUMNS = ("open", "high", "low", "close", "volume")


def _base(item: Instruments, minutes: int) -> int:
    """The length of the candles to download. In India bars are made of minutes."""
    if item.source == "delta" or minutes >= 1440:
        return minutes
    return 1


def _span(item: Instruments, base: int) -> int:
    """Days in one download."""
    if item.source == "delta":
        return min(_DELTA_POINTS * base // 1440, 1000)
    return 360 if base == 1440 else 90


def _within(item: Instruments, rows: Rows, first: date, last: date) -> Rows:
    ahead = 330 if item.is_india else 0
    days = (rows[:, 0] + ahead) // 1440
    return rows[(days >= day_number(first)) & (days <= day_number(last))]


def _build(item: Instruments, rows: Rows, minutes: int) -> Bars:
    return Bars.build(rows, minutes, is_india=item.is_india)


def need(bars: Bars, item: Instruments) -> None:
    if len(bars) < 50:
        raise HistoryError(
            f"There are only {len(bars)} bars of {item.name} in this period. Choose a longer"
            " period or shorter bars."
        )
