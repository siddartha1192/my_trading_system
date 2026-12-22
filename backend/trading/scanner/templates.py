"""Well-known scans to start from. They are starting points, not recommendations."""

from typing import Any

from trading.scanner.rules import Definition


def _operand(
    indicator: str, timeframe: str = "day", ago: int = 0, **params: float
) -> dict[str, Any]:
    return {"indicator": indicator, "timeframe": timeframe, "ago": ago, "params": params}


def _scan(*rules: dict[str, Any], shares: str = "nse") -> Definition:
    return Definition.model_validate(
        {"shares": shares, "rules": {"type": "group", "match": "all", "items": rules}}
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
]
