"""Well-known scans to start from. They are starting points, not recommendations."""

from typing import Any

from trading.scanner.rules import Definition


def _operand(
    indicator: str, timeframe: str = "day", ago: int = 0, **params: float
) -> dict[str, Any]:
    return {"indicator": indicator, "timeframe": timeframe, "ago": ago, "params": params}


def _scan(*rules: dict[str, Any], shares: str = "nse", best_first: str | None = None) -> Definition:
    return Definition.model_validate(
        {
            "shares": shares,
            "rules": {"type": "group", "match": "all", "items": rules},
            "best_first": _operand(best_first) if best_first else None,
        }
    )


def _daily(indicator: str, ago: int = 0, **params: float) -> dict[str, Any]:
    return _operand(indicator, "day", ago, **params)


def _rule(
    left: dict[str, Any],
    compare: str,
    right: dict[str, Any] | float | None = None,
    times: float = 1,
) -> dict[str, Any]:
    rule: dict[str, Any] = {"type": "rule", "left": left, "compare": compare, "times": times}
    if isinstance(right, dict):
        rule["right"] = right
    elif right is not None:
        rule["value"] = right
    return rule


# Leaves out shares that trade too little to buy and sell easily.
_LIQUID = _rule(_daily("turnover"), "above", 50_000_000)
# The same over 20 days, so that one busy day does not let a sleepy share in.
_EASY_TO_SELL = _rule(_daily("turnover_average", length=20), "above", 50_000_000)
# A cheap or good company whose price still falls can fall for years.
_NOT_FALLING = _rule(_daily("close"), "above", _daily("sma", length=200))

TEMPLATES: list[tuple[str, str, Definition]] = [
    (
        "20-day breakout on high volume",
        "Closes above the highest high of the 20 days before, on twice the usual volume",
        _scan(
            _rule(_daily("close"), "above", _daily("highest", 1, length=20)),
            _rule(_daily("volume_ratio", length=20), "above", 2),
            _LIQUID,
        ),
    ),
    (
        "Near the one-year high",
        "Within 3% of the highest high of the last 240 trading days, and above the 200-day average",
        _scan(
            _rule(_daily("close"), "above", _daily("highest", length=240), 0.97),
            _rule(_daily("close"), "above", _daily("sma", length=200)),
            _LIQUID,
        ),
    ),
    (
        "Golden cross",
        "The 50-day average crosses above the 200-day average",
        _scan(_rule(_daily("sma", length=50), "crosses_above", _daily("sma", length=200)), _LIQUID),
    ),
    (
        "Pullback in an uptrend",
        "RSI turns up through 40 while the price is above its 200-day average",
        _scan(
            _rule(_daily("rsi", length=14), "crosses_above", 40),
            _rule(_daily("close"), "above", _daily("sma", length=200)),
            _LIQUID,
        ),
    ),
    (
        "Supertrend turns up",
        "The price closes above the Supertrend line, in a weekly uptrend",
        _scan(
            _rule(_daily("close"), "crosses_above", _daily("supertrend", length=10, factor=3)),
            _rule(_operand("close", "week"), "above", _operand("sma", "week", length=30)),
            _LIQUID,
        ),
    ),
    (
        "Breakout from a squeeze",
        "Volatility was unusually low yesterday, and today closes above the upper Bollinger Band",
        _scan(
            _rule(_daily("squeeze", 1, length=20), "is_true"),
            _rule(_daily("close"), "above", _daily("band_upper", length=20, width=2)),
            _LIQUID,
        ),
    ),
    (
        "Stronger than Nifty",
        "Gained 10% more than Nifty over 20 days, with a strong trend",
        _scan(
            _rule(_daily("strength", length=20), "above", 10),
            _rule(_daily("adx", length=14), "above", 25),
            _LIQUID,
        ),
    ),
    (
        "Opening range breakout",
        "Breaks the high of the first 15 minutes, above VWAP. Needs live prices",
        _scan(
            _rule(
                _operand("close", "3m"), "crosses_above", _operand("opening_high", "3m", minutes=15)
            ),
            _rule(_operand("close", "3m"), "above", _operand("vwap", "3m")),
            shares="fno",
        ),
    ),
    (
        "Momentum leaders",
        "The top tenth by steady 6 and 12-month gains, within 20% of the one-year high."
        " Needs only prices",
        _scan(
            _rule(_daily("momentum_score"), "above", 90),
            _rule(_daily("close"), "above", _daily("highest", length=250), 0.8),
            _NOT_FALLING,
            _EASY_TO_SELL,
            best_first="momentum_score",
        ),
    ),
    (
        "Strong all round",
        "Among the best for quality, value, growth and momentum together, and weak in none",
        _scan(
            _rule(_daily("overall_score"), "above", 65),
            *(
                _rule(_daily(f"{name}_score"), "above", 40)
                for name in ("quality", "value", "growth", "momentum")
            ),
            _NOT_FALLING,
            _EASY_TO_SELL,
            best_first="overall_score",
        ),
    ),
    (
        "Quality companies in an uptrend",
        "High returns on capital, profit that arrives as cash, steady growth and a rising price."
        " Leaves out banks and lenders",
        _scan(
            _rule(_daily("roe"), "above", 15),
            _rule(_daily("roce"), "above", 15),
            _rule(_daily("cash_to_profit"), "above", 80),
            _rule(_daily("profit_growth"), "above", 10),
            _NOT_FALLING,
            _EASY_TO_SELL,
            best_first="quality_score",
        ),
    ),
    (
        "Growth at a fair price",
        "Sales and profit grow over 3 years and in the latest quarter, at no more than the"
        " sector's P/E",
        _scan(
            _rule(_daily("sales_growth"), "above", 12),
            _rule(_daily("profit_growth"), "above", 15),
            _rule(_daily("profit_growth_quarter"), "above", 10),
            _rule(_daily("roe"), "above", 12),
            _rule(_daily("pe_to_sector"), "below", 1),
            _NOT_FALLING,
            _EASY_TO_SELL,
            best_first="growth_score",
        ),
    ),
    (
        "Cheap and getting healthier",
        "Cheaper than most, with 6 or more of 8 signs of improving accounts and a price that"
        " has stopped falling. Leaves out banks and lenders",
        _scan(
            _rule(_daily("value_score"), "above", 70),
            _rule(_daily("health"), "above", 5),
            _NOT_FALLING,
            _EASY_TO_SELL,
            best_first="value_score",
        ),
    ),
    (
        "Owners and funds are buying",
        "Funds raised their share by over 1 point in 3 quarters, and promoters hold over 40%"
        " and did not sell",
        _scan(
            _rule(_daily("institutions_change"), "above", 1),
            _rule(_daily("promoters_change"), "above", -0.1),
            _rule(_daily("promoters"), "above", 40),
            _rule(_daily("roe"), "above", 12),
            _NOT_FALLING,
            _EASY_TO_SELL,
            best_first="institutions_change",
        ),
    ),
    (
        "Strong banks and lenders",
        "High returns on equity and assets, growing profit and a rising price",
        _scan(
            _rule(_daily("is_financial"), "is_true"),
            _rule(_daily("roe"), "above", 14),
            _rule(_daily("roa"), "above", 1.2),
            _rule(_daily("profit_growth"), "above", 12),
            _NOT_FALLING,
            _EASY_TO_SELL,
            best_first="quality_score",
        ),
    ),
]
