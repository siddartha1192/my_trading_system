"""Reads company figures from a table that the user exported, such as from Screener.in."""

import csv
import re
from dataclasses import dataclass

from trading.fundamentals.figures import FIGURES, Facts, clean

_SYMBOL = ("nsecode", "nsesymbol", "symbol", "tradingsymbol", "nse")
_ISIN = ("isin", "isincode")
_SECTOR = ("industrygroup", "industry", "sector", "broadindustry")
# Figures that are made from two columns.
_SECTOR_PE = ("industrype", "indpe")
_FOREIGN, _FUNDS = ("fiiholding", "fiihold"), ("diiholding", "diihold")
_COLUMNS = {name: figure.key for figure in FIGURES for name in figure.columns}
_SIGNS = re.compile(r"[^a-z0-9]")
# The largest company in India is worth about 20 lakh crores.
_MOST_CRORES = 1e8


class FileProblem(ValueError):
    """What the user has to change about the file."""


@dataclass(frozen=True)
class Row:
    symbol: str | None
    isin: str | None
    facts: Facts
    sector: str | None


@dataclass(frozen=True)
class Table:
    rows: list[Row]
    used: list[str]  # the columns that were understood, as the file calls them
    ignored: list[str]


def _plain(header: str) -> str:
    return _SIGNS.sub("", header.lower())


def _number(text: str) -> float | None:
    try:
        value = float(text.replace(",", "").strip().removesuffix("%"))
    except ValueError:
        return None
    return value if abs(value) < 1e15 else None  # also leaves out "nan" and "inf"


def read(text: str) -> Table:
    lines = text.lstrip("\ufeff").splitlines()
    try:
        rows = [row for row in csv.reader(lines) if any(cell.strip() for cell in row)]
    except csv.Error as exc:
        raise FileProblem(f"This is not a CSV file: {exc}") from None
    if len(rows) < 2:
        raise FileProblem("The file has no rows. Save the table as CSV and try again")
    headers = [_plain(cell) for cell in rows[0]]

    def place(names: tuple[str, ...]) -> int | None:
        return next((headers.index(name) for name in names if name in headers), None)

    symbol, isin, sector = place(_SYMBOL), place(_ISIN), place(_SECTOR)
    if symbol is None and isin is None:
        raise FileProblem("The file needs a column called NSE Code, Symbol or ISIN")
    figures: dict[int, str] = {}
    for at, header in enumerate(headers):
        key = _COLUMNS.get(header)
        if key is not None and key not in figures.values():
            figures[at] = key
    sector_pe, foreign, funds = place(_SECTOR_PE), place(_FOREIGN), place(_FUNDS)
    known = {at for at in (symbol, isin, sector) if at is not None}
    if sector_pe is not None and "pe" in figures.values():
        known.add(sector_pe)
    if foreign is not None and funds is not None:
        known |= {foreign, funds}
    if not figures:
        raise FileProblem("The file has no column that the scanner knows, such as ROCE or P/E")

    def cell(row: list[str], at: int | None) -> str:
        return row[at].strip() if at is not None and at < len(row) else ""

    found = []
    for row in rows[1:]:
        code, number = cell(row, symbol).upper().removeprefix("NSE:"), cell(row, isin).upper()
        if not code and not number:
            continue  # listed on BSE only
        facts: Facts = {}
        for at, key in figures.items():
            value = _number(cell(row, at))
            if value is not None:
                facts[key] = value
        if facts.get("market_cap", 0) > _MOST_CRORES:
            raise FileProblem("The market value has to be in crores of rupees")
        industry_pe = _number(cell(row, sector_pe))
        if industry_pe is not None and industry_pe > 0 and "pe" in facts:
            facts["pe_to_sector"] = facts["pe"] / industry_pe
        held = [_number(cell(row, at)) for at in (foreign, funds)]
        if held[0] is not None and held[1] is not None:
            facts["institutions"] = held[0] + held[1]
        name = cell(row, sector)[:120] or None
        if facts:
            found.append(Row(code or None, number or None, clean(facts, name), name))
    if not found:
        raise FileProblem("No row has both an NSE code and a figure")
    used = sorted(known | figures.keys())
    return Table(
        found,
        [rows[0][at].strip() for at in used],
        [name.strip() for at, name in enumerate(rows[0]) if at not in used and name.strip()],
    )
