"""Loads prices for the scanner, straight into arrays."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

import numpy as np
from sqlalchemy import Engine, text

from trading.core.config import IST
from trading.fundamentals import store
from trading.indicators.bars import NEVER, Bars, Bools, Ints, Rows
from trading.indicators.catalog import INTRADAY, MAX_BARS, Timeframe
from trading.indicators.company import CompanyHistory
from trading.market_data.calendar import LAST_CLOSE, OPEN

NIFTY = "NSE:NIFTY:INDEX"
_IST_OFFSET = 19_800
_OPEN = OPEN.hour * 3600 + OPEN.minute * 60
_CLOSE = LAST_CLOSE.hour * 3600 + LAST_CLOSE.minute * 60
_MINUTES: dict[Timeframe, int] = {"3m": 3, "15m": 15, "30m": 30, "60m": 60}
# Days of past candles loaded, chosen to give about MAX_BARS bars.
_FINE_DAYS, _COARSE_DAYS = 9, 60

_RECORD = np.dtype(
    [
        ("fields", ">i2"),
        *(
            part
            for name, kind in (
                ("instrument", ">i8"),
                ("start", ">i8"),
                ("open", ">f8"),
                ("high", ">f8"),
                ("low", ">f8"),
                ("close", ">f8"),
                ("volume", ">f8"),
            )
            for part in ((f"{name}_size", ">i4"), (name, kind))
        ),
    ]
)


@dataclass(frozen=True)
class Share:
    instrument_id: int
    symbol: str
    name: str
    is_active: bool
    has_futures: bool
    is_watched: bool


@dataclass(frozen=True)
class Shares:
    """The instruments in the arrays. The position in `rows` is the column number."""

    rows: list[Share]
    ids: Ints
    nifty: int | None  # the column that holds Nifty 50, which is not a share


def load_shares(engine: Engine) -> Shares:
    with engine.connect() as connection:
        found = connection.execute(
            text("""
            SELECT i.id, i.underlying, i.name, i.is_active, i.key,
                EXISTS (SELECT FROM instruments f WHERE f.kind = 'FUT' AND f.exchange = 'NFO'
                    AND f.is_active AND f.underlying = i.underlying) AS has_futures,
                EXISTS (SELECT FROM watched_instruments w WHERE w.instrument_id = i.id) AS watched
            FROM instruments i
            WHERE (i.exchange = 'NSE' AND i.kind = 'EQ') OR i.key = :nifty ORDER BY i.id"""),
            {"nifty": NIFTY},
        ).all()
    rows = [
        Share(row.id, row.underlying, row.name, row.is_active, row.has_futures, row.watched)
        for row in found
    ]
    nifty = next((n for n, row in enumerate(found) if row.key == NIFTY), None)
    return Shares(rows, np.array([row.instrument_id for row in rows], dtype=np.int64), nifty)


def _copy(engine: Engine, query: str, ids: Ints) -> Rows:
    """Run a query with the columns of _RECORD, ordered by instrument and time.

    PostgreSQL's binary format has a fixed width here because no value can be missing, so
    the reply is used as an array directly. Millions of rows take seconds instead of minutes.
    """
    raw = engine.raw_connection()
    try:
        driver = raw.driver_connection
        if driver is None:
            raise RuntimeError("no database connection")
        with driver.cursor() as cursor, cursor.copy(f"COPY ({query}) TO STDOUT BINARY") as copy:
            reply = b"".join(copy)
        raw.rollback()
    finally:
        raw.close()
    body = memoryview(reply)[19:-2]  # a fixed header, then an end marker
    if len(body) % _RECORD.itemsize:
        raise RuntimeError("unexpected reply from the database")
    data = np.frombuffer(body, dtype=_RECORD)
    column = np.searchsorted(ids, data["instrument"].astype(np.int64))
    known = (column < len(ids)) & (
        ids[np.minimum(column, max(len(ids) - 1, 0))] == data["instrument"]
        if len(ids)
        else np.zeros(len(data), dtype=bool)
    )
    data, column = data[known], column[known]
    start = data["start"].astype(np.int64)
    return Rows(
        column=column.astype(np.int64),
        day=(start + _IST_OFFSET) // 86_400,
        start=start,
        ends=np.zeros(len(start), dtype=np.int64),
        **{
            name: data[name].astype(np.float64)
            for name in ("open", "high", "low", "close", "volume")
        },
    )


def _with_ends(rows: Rows, ends: Ints) -> Rows:
    return Rows(**{**vars(rows), "ends": ends})


def _join(first: Rows, second: Rows) -> Rows:
    joined = Rows(
        **{
            name: np.concatenate([getattr(first, name), getattr(second, name)])
            for name in vars(first)
        }
    )
    return joined.take(np.lexsort((joined.start, joined.column)))


_DAILY = """
    SELECT instrument_id::int8, extract(epoch FROM day::timestamp - interval '330 minutes')::int8,
        open::float8, high::float8, low::float8, close::float8, volume::float8
    FROM candles_daily WHERE {where} ORDER BY instrument_id, day"""


_FEW = 50


def daily_rows(engine: Engine, ids: Ints, *, final: bool) -> Rows:
    where = (
        "is_final" if final else "NOT is_final AND day = (now() AT TIME ZONE 'Asia/Kolkata')::date"
    )
    if len(ids) < _FEW:  # then the rest of the market need not be read
        where += f" AND instrument_id IN ({', '.join(str(int(item)) for item in ids) or 'NULL'})"
    rows = _copy(engine, _DAILY.format(where=where), ids)
    # A day that is still trading has no end yet.
    ends = rows.start + _CLOSE if final else np.full(len(rows), NEVER)
    return _with_ends(rows, ends)


def weekly(daily: Rows) -> Rows:
    """Combine days into weeks. A week is complete at Friday's close, or later if it traded."""
    week = (daily.day + 3) // 7  # weeks start on Monday
    friday = week * 7 + 1
    ends = np.maximum(daily.ends, friday * 86_400 - _IST_OFFSET + _CLOSE)
    return _with_ends(daily, ends).merge(week)


def _intraday_rows(engine: Engine, ids: Ints, minutes: int, since: date, until: date) -> Rows:
    first = datetime.combine(since, time(), IST).isoformat()
    last = datetime.combine(until, time(), IST).isoformat()
    # Every value put into this query is a number or date made in this file.
    where = f"""
        ts >= '{first}' AND ts < '{last}' AND instrument_id IN (SELECT id FROM instruments
            WHERE exchange = 'NSE' AND (kind = 'EQ' OR key = '{NIFTY}'))"""  # noqa: S608
    if minutes == 3:
        query = f"""
            SELECT instrument_id::int8, extract(epoch FROM ts)::int8, open::float8, high::float8,
                low::float8, close::float8, volume::float8
            FROM candles_3m WHERE {where} ORDER BY 1, 2"""  # noqa: S608
    else:
        bucket = f"time_bucket(INTERVAL '{minutes} minutes', ts)"
        query = f"""
            SELECT instrument_id::int8, extract(epoch FROM {bucket})::int8,
                first(open, ts)::float8, max(high)::float8, min(low)::float8,
                last(close, ts)::float8, sum(volume)::float8
            FROM candles_3m WHERE {where} GROUP BY instrument_id, {bucket}
            ORDER BY 1, 2"""  # noqa: S608
    return _copy(engine, query, ids)


def group_minutes(rows: Rows, minutes: int) -> Rows:
    """Combine bars into longer ones, counted from the open at 09:15."""
    midnight = rows.day * 86_400 - _IST_OFFSET
    part = (rows.start - midnight - _OPEN) // (minutes * 60)
    ends = midnight + np.minimum(_OPEN + (part + 1) * minutes * 60, _CLOSE)
    return _with_ends(rows, ends).merge(rows.day * 1000 + part)


class PriceStore:
    """Keeps past prices in memory, and reads only today's again for each scan."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self.shares = Shares([], np.zeros(0, dtype=np.int64), None)
        self._daily: Rows | None = None
        self._past: dict[int, Rows] = {}  # by minutes in a bar
        self._past_day: date | None = None
        # Scans that run together share one reading of today's prices.
        self._bars: dict[Timeframe, Rows] = {}
        self._bars_at: datetime | None = None
        self._company: CompanyHistory | None = None
        self._company_key: object = None

    def company(self) -> CompanyHistory:
        """Everything known about the companies, read again only after a change."""
        key = (store.version(self._engine)[1], self.shares.ids.tobytes())
        if self._company is None or key != self._company_key:
            self._company, self._company_key = store.load(self._engine, self.shares.ids), key
        return self._company

    def refresh(self) -> None:
        """Read finished days again, for when a day ends or more history has arrived."""
        self.shares = load_shares(self._engine)
        self._daily = daily_rows(self._engine, self.shares.ids, final=True).after_price_breaks()
        self._past.clear()
        self._bars.clear()

    def load_past_minutes(self, today: date) -> None:
        """Read the candles of earlier days, which takes a while, ahead of the first scan."""
        if self._daily is None:
            self.refresh()
        for minutes in (3, 15):
            self._past_rows(minutes, today)

    def _past_rows(self, minutes: int, today: date) -> Rows:
        if self._past_day != today:
            self._past.clear()
            self._past_day = today
        rows = self._past.get(minutes)
        if rows is None:
            since = today - timedelta(days=_FINE_DAYS if minutes == 3 else _COARSE_DAYS)
            rows = _intraday_rows(self._engine, self.shares.ids, minutes, since, today)
            self._past[minutes] = rows
        return rows

    def panels(
        self, timeframes: list[Timeframe], now: datetime, *, early: bool
    ) -> tuple[dict[Timeframe, Bars], Bars | None]:
        """Return bars for each timeframe, and Nifty 50's daily bars.

        Only completed bars are included, unless `early` asks for those in progress too.
        """
        shares = load_shares(self._engine)
        if self._daily is None or not np.array_equal(shares.ids, self.shares.ids):
            self.refresh()  # the columns have moved
        else:
            self.shares = shares  # picks up changes to the watchlist
        daily = self._daily
        if daily is None:
            raise RuntimeError("daily prices did not load")
        if early:
            forming = daily_rows(self._engine, self.shares.ids, final=False)
            daily = _join(daily, forming).after_price_breaks()
        ready: dict[Timeframe, Rows] = {"day": daily}
        if "week" in timeframes:
            ready["week"] = weekly(daily)
        ready |= self._intraday([item for item in timeframes if item in INTRADAY], now)
        columns, stamp = len(self.shares.rows), int(now.timestamp())
        bars = {
            timeframe: _known_by(rows, stamp, early).to_bars(columns, MAX_BARS)
            for timeframe, rows in ready.items()
        }
        nifty = _column(bars["day"], self.shares.nifty) if self.shares.nifty is not None else None
        return {timeframe: bars[timeframe] for timeframe in timeframes}, nifty

    def _intraday(self, timeframes: list[Timeframe], now: datetime) -> dict[Timeframe, Rows]:
        if self._bars_at != now:
            self._bars, self._bars_at = {}, now
        missing = [timeframe for timeframe in timeframes if timeframe not in self._bars]
        if missing:
            today = now.astimezone(IST).date()
            tomorrow = today + timedelta(days=1)
            current = _intraday_rows(self._engine, self.shares.ids, 3, today, tomorrow)
            for timeframe in missing:
                minutes = _MINUTES[timeframe]
                past = self._past_rows(3 if minutes == 3 else 15, today)
                rows = group_minutes(_join(past, current), minutes).after_price_breaks()
                self._bars[timeframe] = rows
        return {timeframe: self._bars[timeframe] for timeframe in timeframes}


def _known_by(rows: Rows, stamp: int, early: bool) -> Rows:
    if early:
        return _with_ends(rows, np.minimum(rows.ends, stamp))
    return rows.take(rows.ends <= stamp)


def _column(bars: Bars, column: int) -> Bars:
    return Bars(
        **{
            name: values[..., column : column + 1]
            for name, values in vars(bars).items()
            if name != "new_day"
        }
    )


def newest_day(bars: Bars) -> int:
    days = bars.day[bars.day != NEVER]
    return int(days.max()) if len(days) else -1


def chosen(shares: Shares, kind: str, symbols: list[str]) -> Bools:
    """Mark the columns that belong to a scan's list."""
    names = set(symbols)
    marked = np.zeros(len(shares.rows), dtype=np.bool_)
    for column, share in enumerate(shares.rows):
        marked[column] = (
            kind == "nse"
            or (kind == "fno" and share.has_futures)
            or (kind == "watchlist" and share.is_watched)
            or (kind == "custom" and share.symbol in names)
        )
    if shares.nifty is not None:
        marked[shares.nifty] = False
    return marked


def day_number(moment: datetime) -> int:
    """The date in India as days since 1970, which is how the arrays count."""
    return (int(moment.timestamp()) + _IST_OFFSET) // 86_400


def date_of(day: int) -> date:
    return datetime.fromtimestamp(day * 86_400, UTC).date()
