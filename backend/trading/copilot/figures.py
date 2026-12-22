"""Finds figures in an answer that the looked-up data does not contain.

An AI can misremember or miscalculate a number and sound just as sure. Every figure that the
user reads should come from our own calculations, so each one is looked for in them.
"""

import re
from bisect import bisect_left

_MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec"
# Dates and times are not figures.
_WHEN = re.compile(
    rf"\d{{4}}-\d\d-\d\d(?:T[\d:.+Z]+)?|\d{{1,2}}:\d\d(?::\d\d)?"
    rf"|\d{{1,2}}(?:st|nd|rd|th)?[ -](?:{_MONTHS})[a-z]*\.?(?:,?[ -]\d{{4}})?"
    rf"|(?:{_MONTHS})[a-z]*\.? \d{{1,2}}\b(?:,? \d{{4}})?",
    re.IGNORECASE,
)
_NUMBER = re.compile(
    r"(?<![\w.])(?P<digits>\d[\d,]*(?:\.\d+)?|\.\d+)(?:\s?(?P<unit>lakhs?|crores?|cr|k|mn|million)\b)?",
    re.IGNORECASE,
)
_PLAIN = re.compile(r"\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")
_UNITS = {"lakh": 1e5, "crore": 1e7, "cr": 1e7, "k": 1e3, "mn": 1e6, "million": 1e6}
_SMALL = 10  # counts such as "3 trades" are easy to check by eye


class Known:
    """Every number that was in the data."""

    def __init__(self) -> None:
        self._numbers: set[float] = set()
        self._sorted: list[float] = []

    def add(self, text: str) -> None:
        for part in _PLAIN.findall(text.replace(",", "")):
            value = float(part)
            # A share of 0.043 may be written as 4.3%.
            self._numbers |= {value, value * 100}
        self._sorted = sorted(self._numbers)

    def has(self, value: float, tolerance: float) -> bool:
        position = bisect_left(self._sorted, value - tolerance)
        return position < len(self._sorted) and self._sorted[position] <= value + tolerance


def unknown(answer: str, known: Known) -> list[str]:
    """The figures of an answer that match nothing, as written, each once."""
    found: list[str] = []
    for match in _NUMBER.finditer(_WHEN.sub(" ", answer)):
        digits = match["digits"].replace(",", "").rstrip(".")
        value = float(digits)
        if match["unit"] is None and (
            value == int(value) and (value <= _SMALL or 2000 <= value <= 2100)
        ):
            continue
        scale = _UNITS[match["unit"].lower().rstrip("s")] if match["unit"] else 1.0
        if not known.has(value * scale, _rounding(digits) * scale):
            text = match[0].strip().rstrip(",")
            if text not in found:
                found.append(text)
    return found


def _rounding(digits: str) -> float:
    """How far the exact value may be from one that was written like this."""
    whole, _, decimals = digits.partition(".")
    if decimals:
        return 0.5001 * 10.0 ** -len(decimals)
    zeros = len(whole) - len(whole.rstrip("0"))
    # "About 19,000" may stand for 18,890, but never for something over 1% away.
    return max(0.5001, min(0.5001 * 10.0**zeros, float(whole) * 0.01))
