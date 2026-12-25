"""The figures kept about each company, and how they follow from its accounts.

Amounts are in crores of rupees and percentages are written as 5 for 5%. A figure that cannot
be calculated, or that would mislead, is left out. Then a scan says that it does not know,
which is safer than a wrong yes or no.
"""

import re
from dataclasses import dataclass
from datetime import date
from typing import Literal

type Facts = dict[str, float]
# What one line of the accounts was in each period, by the number of its month.
type History = dict[int, float]
type Statement = dict[str, History]

# Yearly accounts come out within about two months. Older ones say little about today.
_OLDEST_MONTHS = 18


@dataclass(frozen=True)
class Figure:
    key: str
    label: str
    group: str
    unit: Literal["number", "crore", "yes/no"]
    from_upstox: bool
    # What a file calls it, in small letters and without spaces or signs.
    columns: tuple[str, ...] = ()


_QUALITY, _GROWTH, _VALUE, _OWNERS, _SIZE = (
    f"Company: {name}" for name in ("quality", "growth", "value", "owners", "size")
)

FIGURES = [
    Figure("roe", "Return on equity %", _QUALITY, "number", True, ("returnonequity", "roe")),
    Figure(
        "roce",
        "Return on capital employed %",
        _QUALITY,
        "number",
        True,
        ("returnoncapitalemployed", "roce"),
    ),
    Figure(
        "roa", "Return on assets %", _QUALITY, "number", True, ("returnonassets", "roa", "roa12m")
    ),
    Figure("cash_to_profit", "Cash earned as % of profit, 3 years", _QUALITY, "number", True),
    Figure("health", "Improving accounts, 0 to 8", _QUALITY, "number", True),
    Figure("piotroski", "Piotroski score, 0 to 9", _QUALITY, "number", False, ("piotroskiscore",)),
    Figure("liabilities_to_equity", "Total liabilities, times equity", _QUALITY, "number", True),
    Figure(
        "debt_to_equity",
        "Debt, times equity",
        _QUALITY,
        "number",
        False,
        ("debttoequity", "debteq"),
    ),
    Figure("is_financial", "Is a bank, lender or insurer", _QUALITY, "yes/no", True),
    Figure(
        "sales_growth",
        "Sales growth % a year, 3 years",
        _GROWTH,
        "number",
        True,
        ("salesgrowth3years", "salesvar3yrs"),
    ),
    Figure(
        "profit_growth",
        "Profit growth % a year, 3 years",
        _GROWTH,
        "number",
        True,
        ("profitgrowth3years", "profitvar3yrs"),
    ),
    Figure(
        "sales_growth_quarter",
        "Sales growth %, latest quarter on a year ago",
        _GROWTH,
        "number",
        True,
        ("yoyquarterlysalesgrowth", "qtrsalesvar"),
    ),
    Figure(
        "profit_growth_quarter",
        "Profit growth %, latest quarter on a year ago",
        _GROWTH,
        "number",
        True,
        ("yoyquarterlyprofitgrowth", "qtrprofitvar"),
    ),
    Figure(
        "pe", "Price to earnings (P/E)", _VALUE, "number", True, ("pricetoearning", "pe", "peratio")
    ),
    Figure("pe_to_sector", "P/E, times that of its sector", _VALUE, "number", True),
    Figure("pb", "Price to book", _VALUE, "number", True, ("pricetobookvalue", "cmpbv")),
    Figure("ev_ebitda", "EV to EBITDA", _VALUE, "number", True, ("evebitda",)),
    Figure(
        "promoters", "Held by promoters %", _OWNERS, "number", True, ("promoterholding", "promhold")
    ),
    Figure("promoters_change", "Promoters' share, change over 3 quarters", _OWNERS, "number", True),
    Figure("institutions", "Held by funds and foreign investors %", _OWNERS, "number", True),
    Figure(
        "institutions_change",
        "Funds' and foreign investors' share, change over 3 quarters",
        _OWNERS,
        "number",
        True,
    ),
    Figure(
        "pledged",
        "Promoters' shares that are pledged %",
        _OWNERS,
        "number",
        False,
        ("pledgedpercentage", "pledged"),
    ),
    Figure(
        "market_cap",
        "Market value (crores)",
        _SIZE,
        "crore",
        False,
        ("marketcapitalization", "marcaprscr", "marketcap"),
    ),
    Figure("sales", "Yearly sales (crores)", _SIZE, "crore", True),
    Figure("profit", "Yearly profit (crores)", _SIZE, "crore", True),
]
KEYS = [figure.key for figure in FIGURES]

# A company that loses money can show a negative P/E, which would pass "P/E below 15".
_ONLY_ABOVE_ZERO = ("pe", "pe_to_sector", "pb", "ev_ebitda", "market_cap")
# A bank's borrowing is its raw material, so these say nothing about it.
_NOT_FOR_FINANCIALS = (
    "roce",
    "cash_to_profit",
    "health",
    "piotroski",
    "liabilities_to_equity",
    "debt_to_equity",
    "ev_ebitda",
)
_FINANCIAL = re.compile(r"\b(bank|banks|banking|financ\w*|nbfc|insurance|lending)\b", re.IGNORECASE)


def clean(facts: Facts, sector: str | None) -> Facts:
    """Drop the figures that would mislead, and mark banks and lenders."""
    kept = {key: value for key, value in facts.items() if value == value and abs(value) < 1e12}
    for key in _ONLY_ABOVE_ZERO:
        if kept.get(key, 1) <= 0:
            del kept[key]
    if sector:
        financial = bool(_FINANCIAL.search(sector))
        kept["is_financial"] = float(financial)
        if financial:
            kept = {key: value for key, value in kept.items() if key not in _NOT_FOR_FINANCIALS}
    # Six digits are more than any filter needs, and keep tiny changes from looking like news.
    return {key: float(f"{value:.6g}") for key, value in kept.items()}


def month_of(day: date) -> int:
    return day.year * 12 + day.month - 1


def month_name(month: int) -> str:
    return date(month // 12, month % 12 + 1, 1).strftime("%b %Y")


def growth(history: History, *, years: int, now: int | None = None) -> float | None:
    """Percent a year from `years` before the newest period to the newest."""
    if not history:
        return None
    last = max(history) if now is None else now
    end, start = history.get(last), history.get(last - 12 * years)
    if end is None or start is None or start <= 0:
        return None  # growth from a loss has no meaning
    if years == 1:
        return 100 * (end / start - 1)
    ratio: float = (max(end, 0.0) / start) ** (1 / years)
    return 100 * (ratio - 1)


def from_accounts(
    income: Statement,
    quarters: Statement,
    balance: Statement,
    cash: Statement,
    today: date,
) -> tuple[Facts, str | None]:
    """Work out figures from yearly and quarterly accounts. Also names the newest year used."""
    oldest = month_of(today) - _OLDEST_MONTHS
    found: dict[str, float | None] = {}
    sales, profit = income.get("sales", {}), income.get("profit", {})
    newest = max(profit, default=None)
    if newest is not None and newest >= oldest:
        found["sales"], found["profit"] = sales.get(newest), profit[newest]
        found["sales_growth"] = growth(sales, years=3, now=newest)
        found["profit_growth"] = growth(profit, years=3, now=newest)
    earned = cash.get("operating", {})
    both = sorted(profit.keys() & earned.keys())[-3:]
    if len(both) == 3 and both[-1] >= oldest:
        total = sum(profit[month] for month in both)
        if total > 0:
            found["cash_to_profit"] = 100 * sum(earned[month] for month in both) / total
    found["health"] = _health(income, balance, cash, oldest)
    equity = balance.get("equity", {})
    last = max(equity, default=None)
    if last is not None and last >= oldest and equity[last] > 0:
        owed = [balance.get(name, {}).get(last) for name in ("current_debts", "long_debts")]
        if owed[0] is not None and owed[1] is not None:
            found["liabilities_to_equity"] = (owed[0] + owed[1]) / equity[last]
    quarter = max(quarters.get("profit", {}), default=None)
    if quarter is not None and quarter >= month_of(today) - 7:
        for key, name in (("sales_growth_quarter", "sales"), ("profit_growth_quarter", "profit")):
            found[key] = growth(quarters.get(name, {}), years=1, now=quarter)
    facts = {key: value for key, value in found.items() if value is not None}
    return facts, month_name(newest) if newest is not None else None


def _health(income: Statement, balance: Statement, cash: Statement, oldest: int) -> float | None:
    """Count how many of eight signs of health the newest accounts show.

    These are Piotroski's tests, as far as the accounts we get allow. The change in profit
    before tax stands in for gross margin, all long-term debts for borrowing, and his ninth
    test, that no new shares were sold, is missing.
    """
    lines = {
        "profit": income.get("profit", {}),
        "sales": income.get("sales", {}),
        "before_tax": income.get("before_tax", {}),
        "assets": balance.get("assets", {}),
        "current_assets": balance.get("current_assets", {}),
        "current_debts": balance.get("current_debts", {}),
        "long_debts": balance.get("long_debts", {}),
        "cash": cash.get("operating", {}),
    }
    shared = set.intersection(*(set(line) for line in lines.values()))
    years = [month for month in shared if month - 12 in shared]
    if not years or max(years) < oldest:
        return None
    last = max(years)
    now = {name: line[last] for name, line in lines.items()}
    before = {name: line[last - 12] for name, line in lines.items()}
    if any(year[name] <= 0 for year in (now, before) for name in ("assets", "sales")) or any(
        year["current_debts"] <= 0 for year in (now, before)
    ):
        return None

    def rose(top: str, bottom: str) -> bool:
        return now[top] / now[bottom] > before[top] / before[bottom]

    borrowed, borrowed_before = (year["long_debts"] / year["assets"] for year in (now, before))
    signs = (
        now["profit"] > 0,
        now["cash"] > 0,
        now["cash"] > now["profit"],
        rose("profit", "assets"),
        borrowed < borrowed_before or now["long_debts"] == 0,
        rose("current_assets", "current_debts"),
        rose("before_tax", "sales"),
        rose("sales", "assets"),
    )
    return float(sum(signs))


def from_owners(owners: Statement) -> Facts:
    """Work out who owns the company, and how that changed over the last three quarters."""
    found: Facts = {}
    promoters = owners.get("promoters", {})
    funds = [owners.get(name, {}) for name in ("fii", "other_dii", "mutual_funds")]
    shared = set.intersection(*(set(line) for line in funds))
    together = {month: sum(line[month] for line in funds) for month in shared}
    for key, line in (("promoters", promoters), ("institutions", together)):
        if line:
            last = max(line)
            found[key] = line[last]
            if last - 9 in line:
                found[f"{key}_change"] = line[last] - line[last - 9]
    return found
