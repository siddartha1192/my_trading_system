"""What the Open interest page shows, and what the co-pilot reads."""

from datetime import date
from math import isfinite
from typing import Any

import numpy as np

from trading.backtest import rules
from trading.backtest.definition import OiSignal
from trading.backtest.history import from_minute, midnight
from trading.instruments.models import Market
from trading.oi import flow as flows
from trading.oi.flow import Flow
from trading.oi.signal import Reading, as_json, first_signal, read


def day(flow: Flow, rule: OiSignal, start: int) -> dict[str, Any]:
    """Everything through the day."""
    readings = [read(flow, row, rule) for row in range(len(flow))]
    until = rule.until.hour * 60 + rule.until.minute
    found = first_signal(flow, rule, start, until)
    return {
        "day": flow.day.isoformat(),
        "expiry": flow.expiry.isoformat(),
        "minutes": flow.minutes.tolist(),
        "strikes": flow.strikes.tolist(),
        "spot": _list(flow.spot),
        "calls": [_list(row) for row in flow.calls],
        "puts": [_list(row) for row in flow.puts],
        "pcr": _list(flows.put_call_ratio(flow), 4),
        "max_pain": _list(flows.max_pain(flow)),
        "scores": [None if item is None else item.score for item in readings],
        "signal": None if found is None else as_json(found) | {"after": _after(flow, found)},
    }


def _after(flow: Flow, found: Reading) -> dict[str, Any] | None:
    """What the option at the money did from the signal until the close, without charges."""
    column = int(np.abs(flow.strikes - found.at_the_money).argmin())
    prices = (flow.call_prices if found.direction == "up" else flow.put_prices)[found.row :, column]
    if not isfinite(prices[0]) or not prices[0]:
        return None
    return {
        "strike": found.at_the_money,
        "kind": "CE" if found.direction == "up" else "PE",
        "price": float(prices[0]),
        "highest": float(np.nanmax(prices)),
        "lowest": float(np.nanmin(prices)),
        "last": float(prices[np.isfinite(prices)][-1]),
        "last_minute": int(flow.minutes[-1]),
    }


def moment(flow: Flow, row: int, rule: OiSignal, start: int) -> dict[str, Any]:
    """One moment in full."""
    found = read(flow, row, rule)
    gammas = flows.gammas(flow, row)
    then = flow.row_at(int(flow.minutes[row]) - rule.lookback)
    middle = flow.at_the_money(row)
    low, high = max(middle - 20, 0), middle + 21
    until = rule.until.hour * 60 + rule.until.minute
    minute = int(flow.minutes[row])
    table = {
        "strike": flow.strikes,
        "call": flow.calls[row],
        "put": flow.puts[row],
        "call_today": flow.calls[row] - flow.calls[0],
        "put_today": flow.puts[row] - flow.puts[0],
        "call_now": flow.calls[row] - flow.calls[then or 0],
        "put_now": flow.puts[row] - flow.puts[then or 0],
        "call_price": flow.call_prices[row],
        "put_price": flow.put_prices[row],
        "volatility": gammas.volatility,
        "gamma": gammas.by_strike,
    }
    columns = {name: _list(values[low:high], 6) for name, values in table.items()}
    today, _ = flow.left(row)
    return {
        "minute": minute,
        "at": from_minute(midnight(flow.day) + minute).isoformat(),
        "spot": float(flow.spot[row]),
        "minutes_left": today,
        "days_to_expiry": _days(
            flow.day, flow.expiry, crypto=flow.underlying.market == Market.CRYPTO
        ),
        "pcr": _number(flows.put_call_ratio(flow)[row]),
        "max_pain": _number(flows.max_pain(flow)[row]),
        "gamma": _number(gammas.total),
        "in_window": start <= minute <= until,
        "reading": None if found is None else in_full(found),
        "rows": [
            dict(zip(columns, values, strict=True))
            for values in zip(*columns.values(), strict=True)
        ],
    }


def in_full(found: Reading) -> dict[str, Any]:
    return {
        "minute": found.minute,
        "score": found.score,
        "direction": found.direction,
        "fires": found.fires,
        "parts": [
            {"key": part.key, "name": part.name, "points": round(part.points, 1),
             "most": part.most, "text": part.text}
            for part in found.parts
        ],
        "gates": [
            {"key": gate.key, "name": gate.name, "ok": bool(gate.ok), "text": gate.text}
            for gate in found.gates
        ],
        "at_the_money": found.at_the_money,
        "call_wall": found.call_wall,
        "put_wall": found.put_wall,
        "next_wall": found.next_wall,
        "straddle": found.straddle,
        "move": found.move,
    }  # fmt: skip


def _days(day: date, expiry: date, *, crypto: bool) -> int:
    return (expiry - day).days if crypto else rules.trading_days_until(day, expiry)


def _number(value: Any) -> float | None:
    number = float(value)
    return number if isfinite(number) else None


def _list(values: flows.Floats, digits: int = 7) -> list[float | None]:
    """Without the many digits that nobody sees and that would double the size."""
    return [float(f"{item:.{digits}g}") if isfinite(item) else None for item in values.tolist()]
