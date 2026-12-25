"""The picture of one share, from the same formulas and company figures as the scanner."""

from datetime import datetime
from typing import Any

import numpy as np
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from trading.core.config import IST
from trading.fundamentals import store
from trading.indicators.bars import Bars
from trading.indicators.catalog import INDICATORS, MAX_BARS, TIMEFRAMES, Context, compute
from trading.instruments.models import Instrument, Kind
from trading.market_data.models import DailyCandle
from trading.scanner.data import NIFTY, daily_rows, weekly
from trading.scanner.models import Scan, ScanMatch

_YEAR = 250
# What to show, with settings that differ from the scanner's usual ones
_DAILY: tuple[tuple[str, dict[str, float]], ...] = (
    ("sma", {"length": 20}),
    ("sma", {"length": 50}),
    ("sma", {"length": 200}),
    ("rsi", {}),
    ("macd", {}),
    ("macd_signal", {}),
    ("adx", {}),
    ("supertrend", {}),
    ("atr_percent", {}),
    ("band_upper", {}),
    ("band_lower", {}),
    ("volume_ratio", {}),
    ("strength", {}),
    ("highest", {"length": _YEAR}),
    ("lowest", {"length": _YEAR}),
)
_WEEKLY: tuple[tuple[str, dict[str, float]], ...] = (
    ("sma", {"length": 20}),
    ("rsi", {}),
    ("supertrend", {}),
)


def look(engine: Engine, session: Session, symbol: str, now: datetime) -> dict[str, Any] | None:
    name = symbol.strip().upper().removeprefix("NSE:")
    item = session.scalar(
        select(Instrument).where(
            Instrument.exchange == "NSE",
            Instrument.underlying == name,
            Instrument.kind.in_((Kind.EQUITY, Kind.INDEX)),
        )
    )
    if item is None:
        return None
    nifty = session.scalar(select(Instrument.id).where(Instrument.key == NIFTY))
    ids = np.array(sorted({item.id, nifty or item.id}), dtype=np.int64)
    daily = daily_rows(engine, ids, final=True).after_price_breaks()
    column = int(np.searchsorted(ids, item.id))
    bars = daily.to_bars(len(ids), MAX_BARS)
    if not bars.count[column]:
        return None
    benchmark = _only(bars, int(np.searchsorted(ids, nifty))) if nifty else None
    own = _only(bars, column)
    count = int(own.count[0])
    closes = own.close[:count, 0]
    weeks = weekly(daily)
    weeks = weeks.take(weeks.ends <= int(now.timestamp()))
    today = session.get(DailyCandle, (item.id, now.astimezone(IST).date()))
    return {
        "symbol": item.underlying,
        "name": item.name,
        "is_listed": item.is_active,
        "last_finished_day": str(np.datetime64(int(own.day[count - 1, 0]), "D")),
        "close": closes[-1],
        "today_so_far": {
            name: getattr(today, name) for name in ("open", "high", "low", "close", "volume")
        }
        if today is not None and not today.is_final
        else None,
        "days_of_history": count,
        "return_percent": {
            label: (closes[-1] / closes[-1 - days] - 1) * 100
            for label, days in (("1 day", 1), ("5 days", 5), ("20 days", 20), ("60 days", 60),
                                ("250 days", _YEAR))
            if count > days
        },
        "daily": _values(own, benchmark, _DAILY),
        "weekly": _values(_only(weeks.to_bars(len(ids), MAX_BARS), column), None, _WEEKLY),
        "company": store.about(session, item.id, now.astimezone(IST).date()),
        "matches_scans": list(
            session.scalars(
                select(Scan.name)
                .join(ScanMatch, ScanMatch.scan_id == Scan.id)
                .where(ScanMatch.instrument_id == item.id, ScanMatch.is_current)
                .order_by(Scan.name)
            )
        ),
    }  # fmt: skip


def _only(bars: Bars, column: int) -> Bars:
    size = int(bars.count[column])
    return Bars(
        **{
            name: values[column : column + 1]
            if name == "count"
            else values[:size, column : column + 1]
            for name, values in vars(bars).items()
            if name in Bars.__dataclass_fields__
        }
    )


def _values(
    bars: Bars, benchmark: Bars | None, wanted: tuple[tuple[str, dict[str, float]], ...]
) -> dict[str, float | None]:
    found: dict[str, float | None] = {}
    for key, given in wanted:
        indicator = INDICATORS[key]
        if key == "strength" and benchmark is None:
            continue
        params = {param.key: given.get(param.key, param.default) for param in indicator.params}
        settings = ", ".join(f"{value:g}" for value in params.values())
        values = compute(Context(bars, benchmark), key, params)
        last = float(values[-1, 0]) if len(values) else float("nan")
        name = f"{indicator.label} ({settings})" if settings else indicator.label
        # Not enough history gives no value, which is not the same as zero.
        found[name] = last if np.isfinite(last) else None
    return found


def filters() -> list[dict[str, Any]]:
    return [
        {
            "indicator": item.key,
            "label": item.label,
            "unit": item.unit,
            "params": {
                param.key: f"{param.least:g} to {param.most:g}, usually {param.default:g}"
                for param in item.params
            },
            "timeframes": [name for name in TIMEFRAMES if name in item.timeframes],
        }
        for item in INDICATORS.values()
    ]
