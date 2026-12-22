"""Well-known strategies to start from. They are examples, not advice."""

from datetime import time
from typing import Any

from trading.backtest.definition import Leg, Strategy, Strike, Underlying
from trading.instruments.models import Market


def _strategy(underlying: Underlying, legs: list[Leg], **rules: Any) -> Strategy:
    # India trades 09:15 to 15:30. A Delta option is made for one day and ends at 17:30.
    hours = (
        {"enter_at": time(9, 20), "exit_at": time(15, 15)}
        if underlying.market == Market.INDIA
        else {"enter_at": time(9, 30), "exit_at": time(17, 0)}
    )
    return Strategy(underlying=underlying, legs=legs, **(hours | rules))


def _pair(side: Any, strike: Strike, **rules: Any) -> list[Leg]:
    return [Leg(side=side, option=option, strike=strike, **rules) for option in ("CE", "PE")]


def templates(underlying: Underlying) -> list[tuple[str, str, Strategy]]:
    """Return a name, an explanation and the strategy of each."""
    found = _all(underlying)
    if underlying.market == Market.INDIA:
        return found
    # One Delta lot is only 0.001 BTC or 0.01 ETH.
    lots = 100
    return [
        (
            name,
            about,
            strategy.model_copy(
                update={"legs": [leg.model_copy(update={"lots": lots}) for leg in strategy.legs]}
            ),
        )
        for name, about, strategy in found
    ]


def _all(underlying: Underlying) -> list[tuple[str, str, Strategy]]:
    away = Strike(by="percent", value=1.0 if underlying.market == Market.INDIA else 2.0)
    further = Strike(by="percent", value=2 * away.value)
    return [
        (
            "Short straddle with stops",
            "Sells the call and put at the money, each with a 30% stop. Losses can be large"
            " when the price jumps.",
            _strategy(underlying, _pair("sell", Strike(), stop_pct=30)),
        ),
        (
            "Short strangle",
            "Sells a call and a put away from the money, each with a 50% stop.",
            _strategy(underlying, _pair("sell", away, stop_pct=50)),
        ),
        (
            "Iron condor",
            "Sells a strangle and buys options further out, which limits the loss. Held until"
            " expiry.",
            _strategy(underlying, _pair("buy", further) + _pair("sell", away), hold_to_expiry=True),
        ),
        (
            "Iron butterfly",
            "Sells the straddle and buys options further out, which limits the loss.",
            _strategy(underlying, _pair("buy", further) + _pair("sell", Strike())),
        ),
        (
            "Long straddle",
            "Buys the call and put at the money. It gains when the price moves far, either way.",
            _strategy(underlying, _pair("buy", Strike())),
        ),
        (
            "Bull put spread",
            "Sells a put at the money and buys one further down. It gains when the price stays"
            " or rises, with a limited loss.",
            _strategy(
                underlying,
                [
                    Leg(side="buy", option="PE", strike=away),
                    Leg(side="sell", option="PE"),
                ],
                hold_to_expiry=True,
            ),
        ),
    ]
