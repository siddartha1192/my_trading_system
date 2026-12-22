"""Lot sizes and charges as they were on the day, not as they are now."""

from bisect import bisect_right
from dataclasses import dataclass
from datetime import date

from trading.backtest.definition import Underlying

_GST = 1.18
_LONG_AGO = date(2000, 1, 1)


@dataclass(frozen=True, slots=True)
class _Lot:
    size: int
    monthly_from: date  # the first monthly expiry with this size
    weekly_from: date


def _lot(size: int, monthly: date, weekly: date | None = None) -> _Lot:
    return _Lot(size, monthly, weekly or monthly)


# From the exchanges' notices, read on 22 December 2026:
#   NSE/FAOP/47854 (March 2021), and Zerodha bulletins 347941 (April 2023), 375282 (April
#   2024), 393605 (October 2024), 411352 (April 2025) and 429705 (October 2025).
# Sensex at 25 is from the contract file of 21 December 2026.
_LOTS: dict[Underlying, list[_Lot]] = {
    Underlying.NIFTY: [
        _lot(75, _LONG_AGO),
        _lot(50, date(2021, 7, 29), date(2021, 8, 1)),
        _lot(25, date(2024, 5, 30), date(2024, 5, 2)),
        _lot(75, date(2025, 2, 27), date(2025, 1, 2)),
        _lot(65, date(2026, 1, 27), date(2026, 1, 6)),
    ],
    Underlying.BANKNIFTY: [
        _lot(25, _LONG_AGO),
        _lot(15, date(2023, 7, 1)),
        _lot(30, date(2025, 2, 26)),
        _lot(35, date(2025, 7, 1)),
        _lot(30, date(2026, 1, 27)),
    ],
    Underlying.FINNIFTY: [
        _lot(40, _LONG_AGO),
        _lot(25, date(2024, 7, 30), date(2024, 8, 6)),
        _lot(65, date(2025, 2, 25)),
        _lot(60, date(2026, 1, 27)),
    ],
    Underlying.MIDCPNIFTY: [
        _lot(75, _LONG_AGO),
        _lot(50, date(2024, 7, 29), date(2024, 8, 5)),
        _lot(120, date(2025, 2, 24)),
        _lot(140, date(2025, 7, 1)),
        _lot(120, date(2026, 1, 27)),
    ],
    Underlying.SENSEX: [
        _lot(10, _LONG_AGO),
        _lot(20, date(2025, 2, 28), date(2025, 1, 10)),
        _lot(25, date(2027, 1, 1)),
    ],
}
# Before these expiries, no notice was found that confirms the size.
_CONFIRMED_FROM: dict[Underlying, date] = {
    Underlying.NIFTY: date(2021, 3, 31),
    Underlying.BANKNIFTY: date(2021, 3, 31),
    Underlying.FINNIFTY: date(2021, 3, 31),
    Underlying.MIDCPNIFTY: date(2023, 4, 3),
    Underlying.SENSEX: date(2024, 10, 19),
}


def lot_size(underlying: Underlying, expiry: date, *, monthly: bool) -> int:
    size = 0
    for lot in _LOTS[underlying]:
        if expiry >= (lot.monthly_from if monthly else lot.weekly_from):
            size = lot.size
    return size


def lot_is_confirmed(underlying: Underlying, expiry: date) -> bool:
    return underlying not in _CONFIRMED_FROM or expiry >= _CONFIRMED_FROM[underlying]


class _Dated:
    """A percentage that changed over time."""

    def __init__(self, first: float, *changes: tuple[date, float]) -> None:
        self._days = [day for day, _ in changes]
        self._rates = [first, *(rate for _, rate in changes)]

    def on(self, day: date) -> float:
        return self._rates[bisect_right(self._days, day)]


# Transaction tax on the premium of a sold option, and on the value of an exercised one.
_TAX = _Dated(0.05, (date(2023, 4, 1), 0.0625), (date(2024, 10, 1), 0.1), (date(2026, 4, 1), 0.15))
_EXERCISE_TAX = _Dated(0.125, (date(2026, 4, 1), 0.15))
# The last NSE step is today's rate at Fyers. The day it began was not found, but it
# differs from the one before by only 0.0005% of the premium.
_NSE = _Dated(
    0.05, (date(2024, 4, 1), 0.0495), (date(2024, 10, 1), 0.03503), (date(2026, 4, 1), 0.0355299)
)
_BSE = _Dated(0.0495, (date(2024, 10, 1), 0.0325))
_CLEARING, _SEBI, _STAMP, _BROKERAGE = 0.009, 0.0001, 0.003, 20.0


def india_option_charges(underlying: Underlying, side: str, value: float, day: date) -> float:
    """Charges on one option order at Fyers. `value` is the premium times the quantity."""
    exchange = (_BSE if underlying == Underlying.SENSEX else _NSE).on(day)
    percent = value / 100
    total = (_BROKERAGE + percent * (exchange + _CLEARING + _SEBI)) * _GST
    return total + percent * (_TAX.on(day) if side == "sell" else _STAMP)


def india_exercise_tax(value: float, day: date) -> float:
    """Paid by the holder of an option that expires in the money."""
    return value / 100 * _EXERCISE_TAX.on(day)


def delta_option_charges(size: float, price: float, spot: float, rate: float, cap: float) -> float:
    """Delta charges on the value of the underlying, up to a share of the premium."""
    return min(size * spot * rate, size * price * cap) * _GST
