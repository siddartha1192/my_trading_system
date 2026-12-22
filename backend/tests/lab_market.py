"""A stand-in for Delta's and Fyers' past prices, and helpers for lab tests."""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
import numpy as np
from sqlalchemy.orm import Session

from trading.instruments.models import (
    Broker,
    BrokerSymbol,
    ContractSpec,
    Instrument,
    Kind,
    LinkStatus,
    Market,
)

NOW = datetime(2026, 12, 22, 9, 30, tzinfo=UTC)
CROSS = """
from lab import ta, Int, Signals

inputs = {"fast": Int(5, 2, 60, 1, "Fast EMA"), "slow": Int(20, 5, 200, 5, "Slow EMA")}


def strategy(bars, p):
    fast, slow = ta.ema(bars.close, p.fast), ta.ema(bars.close, p.slow)
    return ta.hold(
        long_entry=ta.crossover(fast, slow), short_entry=ta.crossunder(fast, slow)
    )
"""
FROM_THE_FUTURE = """
inputs = {}


def strategy(bars, p):
    return (bars.close.shift(-1) > bars.close) * 1
"""


def add_bitcoin(db: Session) -> Instrument:
    row = Instrument(
        key="DELTA:BTCUSD", market=Market.CRYPTO, exchange="DELTA", kind=Kind.PERPETUAL,
        underlying="BTC", name="Bitcoin Perpetual", search_text="BTCUSD BITCOIN", is_active=True,
    )  # fmt: skip
    return _add(db, row, Broker.DELTA, "BTCUSD", contract_value="0.001")


def add_share(db: Session, name: str = "SBIN") -> Instrument:
    row = Instrument(
        key=f"NSE:{name}", market=Market.INDIA, exchange="NSE", kind=Kind.EQUITY, underlying=name,
        name=f"{name} LTD", search_text=name, is_active=True,
    )  # fmt: skip
    return _add(db, row, Broker.FYERS, f"NSE:{name}-EQ")


def _add(
    db: Session, row: Instrument, broker: Broker, symbol: str, contract_value: str = "1"
) -> Instrument:
    from decimal import Decimal

    db.add(row)
    db.flush()
    db.add_all(
        [
            ContractSpec(
                instrument_id=row.id, valid_from=date(2020, 1, 1), lot_size=1,
                tick_size=Decimal("0.05"), contract_value=Decimal(contract_value),
            ),
            BrokerSymbol(
                instrument_id=row.id, broker=broker, exchange=row.exchange, symbol=symbol,
                token="1", status=LinkStatus.OK, verified_at=NOW,
            ),
        ]
    )  # fmt: skip
    db.commit()
    return row


class Exchange:
    """Gives the same prices for the same time, whatever part of them is asked for."""

    def __init__(self, seed: int = 3, drift: Callable[[np.ndarray[Any, Any]], Any] | None = None):
        self.start = int(datetime(2025, 9, 1, tzinfo=UTC).timestamp()) // 60
        count = 480 * 1440 // 15
        rng = np.random.default_rng(seed)
        steps = rng.normal(0, 0.003, count)
        if drift is not None:
            steps += drift(np.arange(count))
        self.close = 50_000 * np.exp(np.cumsum(steps))
        self.calls: list[str] = []
        self.now = NOW

    def candle(self, minute: int) -> dict[str, float] | None:
        i = (minute - self.start) // 15
        if not 0 < i < len(self.close):
            return None
        before, last = float(self.close[i - 1]), float(self.close[i])
        return {
            "time": minute * 60, "open": before, "close": last, "volume": 10.0,
            "high": max(before, last) * 1.001, "low": min(before, last) * 0.999,
        }  # fmt: skip

    def __call__(self, request: httpx.Request) -> httpx.Response:
        query = {key: values[0] for key, values in parse_qs(request.url.query.decode()).items()}
        self.calls.append(request.url.path)
        assert query["resolution"] == "15m"
        start, end = int(query["start"]) // 60, int(query["end"]) // 60
        until = min(end, int(self.now.timestamp()) // 60)
        rows = [self.candle(minute) for minute in range(-(-start // 15) * 15, until + 1, 15)]
        found = [row for row in rows if row is not None][-4000:]
        return httpx.Response(200, json={"success": True, "result": found[::-1]})

    @property
    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


def bitcoin_test(instrument_id: int, **more: Any) -> dict[str, Any]:
    first = NOW.date() - timedelta(days=200)
    return {
        "instrument_id": instrument_id, "timeframe": "15m", "trade_as": "perpetual",
        "first": first.isoformat(), "last": (NOW.date() - timedelta(days=1)).isoformat(),
        "capital": 10_000, "size_by": "capital", "size": 100, "slippage_pct": 0.02, **more,
    }  # fmt: skip
