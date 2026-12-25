"""Reads company accounts from Upstox's fundamentals service, with a token that can only read.

See https://upstox.com/developer/api-documentation/announcements/company-fundamentals-api/
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import httpx

from trading.fundamentals.figures import (
    Facts,
    History,
    Statement,
    clean,
    from_accounts,
    from_owners,
    month_of,
)

_URL = "https://api.upstox.com/v2/fundamentals"
_RATIOS = {
    "P/E": "pe",
    "P/B": "pb",
    "ROA": "roa",
    "ROE": "roe",
    "ROCE": "roce",
    "EV/EBITDA": "ev_ebitda",
}
_NUMBER = re.compile(r"[-+]?\d+(\.\d+)?")


class Refused(Exception):
    """The token is not accepted, so nothing can be read until the user gives another."""


class TooMany(Exception):
    """We asked too often."""


class Unavailable(Exception):
    """The service cannot be reached at the moment."""


@dataclass(frozen=True)
class Company:
    facts: Facts
    sector: str | None
    accounts: str | None


class Upstox:
    def __init__(self, client: httpx.Client, token: str, wait: Callable[[], None]) -> None:
        self._client = client
        self._headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        self._wait = wait  # called before each request, to stay far below the limits

    def company(self, isin: str, today: date) -> Company:
        ratios = self._get(isin, "key-ratios")
        profile = self._get(isin, "profile")
        kind = "consolidated"
        income = self._get(isin, "income-statement", type=kind, time_period="yearly", fs="true")
        if not _categories(income, "income_statement").get("net_profit"):
            # A company without subsidiaries only has accounts of its own.
            kind = "standalone"
            income = self._get(isin, "income-statement", type=kind, time_period="yearly", fs="true")
        quarters = self._get(isin, "income-statement", type=kind, time_period="quarterly")
        balance = self._get(isin, "balance-sheet", type=kind, fs="true")
        cash = self._get(isin, "cash-flow", type=kind, fs="true")
        owners = self._get(isin, "share-holdings")

        lines = _lines(income) | _lines(balance)
        facts, accounts = from_accounts(
            income=_income(income) | {"before_tax": lines.get("Profit Before Tax", {})},
            quarters=_income(quarters),
            balance={
                "assets": lines.get("Total Assets", {}),
                "current_assets": lines.get("Current Assets", {}),
                "current_debts": lines.get("Current Liabilities", {}),
                "long_debts": lines.get("Non-Current Liabilities", {}),
                "equity": lines.get("Equity Capital", {}),
            },
            cash=_categories(cash, "cash_flow"),
            today=today,
        )
        facts |= from_owners(_histories(owners, "category"))
        facts |= _read_ratios(ratios)
        sector = profile.get("sector") if isinstance(profile, dict) else None
        sector = sector[:120] if isinstance(sector, str) and sector.strip() else None
        return Company(clean(facts, sector) if facts else {}, sector, accounts)

    def _get(self, isin: str, what: str, **params: str) -> Any:
        self._wait()
        try:
            reply = self._client.get(
                f"{_URL}/{isin}/{what}", params=params, headers=self._headers, timeout=20
            )
        except httpx.HTTPError as exc:
            raise Unavailable(type(exc).__name__) from None
        if reply.status_code in (401, 403):
            raise Refused
        if reply.status_code == 429:
            raise TooMany
        if reply.status_code >= 500:
            raise Unavailable(f"status {reply.status_code}")
        if reply.status_code != 200:
            return {}  # it has nothing of this kind for this company
        try:
            body = reply.json()
        except ValueError:
            raise Unavailable("an unreadable reply") from None
        return body.get("data") or {} if isinstance(body, dict) else {}


def _number(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        text = value.replace(",", "").strip().removesuffix("%").strip()
        return float(text) if _NUMBER.fullmatch(text) else None
    return None


def _month(period: Any) -> int | None:
    try:
        return month_of(datetime.strptime(str(period).strip(), "%b %Y"))  # noqa: DTZ007
    except ValueError:
        return None


def _history(rows: Any) -> History:
    found: History = {}
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict):
            month, value = _month(row.get("period")), _number(row.get("value"))
            if month is not None and value is not None:
                found[month] = value
    return found


def _histories(rows: Any, name: str) -> Statement:
    return {
        str(row.get(name)): _history(row.get("history"))
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict)
    }


def _categories(data: Any, which: str) -> Statement:
    return _histories(data.get(which), "category") if isinstance(data, dict) else {}


def _lines(data: Any) -> Statement:
    return _histories(data.get("full_statement"), "particular") if isinstance(data, dict) else {}


def _income(data: Any) -> Statement:
    found = _categories(data, "income_statement")
    return {"sales": found.get("revenue", {}), "profit": found.get("net_profit", {})}


def _read_ratios(rows: Any) -> Facts:
    found: Facts = {}
    for row in rows if isinstance(rows, list) else []:
        key = _RATIOS.get(str(row.get("name")).strip()) if isinstance(row, dict) else None
        if key is None:
            continue
        own, sector = _number(row.get("company_value")), _number(row.get("sector_value"))
        if own is not None:
            found[key] = own
        if key == "pe" and own is not None and sector is not None and sector > 0:
            found["pe_to_sector"] = own / sector
    return found
