"""Well-known strategies to start from. They are examples, not advice."""

from datetime import time
from typing import Any

from trading.backtest.definition import (
    Leg,
    MonthlyCycle,
    OiRsi,
    OiSignal,
    Strategy,
    Strike,
    Underlying,
)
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


def _on_open_interest(underlying: Underlying, legs: list[Leg], **signal: Any) -> dict[str, Any]:
    """What the strategies that wait for open interest share."""
    india = underlying.market == Market.INDIA
    return {
        "legs": legs,
        # The first half hour is left to settle, and late trades have too little time left.
        "enter_at": time(9, 45) if india else time(9, 30),
        "signal": OiSignal(until=time(14, 0) if india else time(15, 0), **signal),
    }


def templates(underlying: Underlying) -> list[tuple[str, str, Strategy]]:
    """Return a name, an explanation and the strategy of each."""
    found = _all(underlying)
    if underlying.market == Market.INDIA:
        return [*found, _batman(underlying)]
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


def _batman(underlying: Underlying) -> tuple[str, str, Strategy]:
    """A ratio spread on each side. Its payoff has two peaks with a flat part between them,
    and that part is worth the premium received. Stop and target are measured against it."""
    near, far = Strike(by="delta", value=0.20), Strike(by="delta", value=0.16)
    return (
        "Batman",
        "On each side, buys one option at delta 0.20 and sells two at 0.16, 40 trading days"
        " before a monthly expiry. Stop and target are each the profit of the flat middle. Then"
        " it goes on with the next month. Losses can be large when the price runs away.",
        _strategy(
            underlying,
            _pair("buy", near, expiry="monthly") + _pair("sell", far, lots=2, expiry="monthly"),
            enter_at=time(10, 0),  # these options hardly trade in the first minutes
            hold_to_expiry=True,
            stop=100,
            target=100,
            limit_unit="premium",
            cycle=MonthlyCycle(),
        ),
    )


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
        (
            "OI wall break",
            "Buys the option at the money when the price goes through the strike with the most"
            " open interest and its writers start to leave. A call on the way up, a put on the"
            " way down. Many days have no trade.",
            _strategy(
                underlying,
                **_on_open_interest(
                    underlying,
                    [Leg(side="buy", option="CE", stop_pct=25, target_pct=60, trail=True)],
                    setup="wall",
                ),
            ),
        ),
        (
            "OI wall break, spread",
            "The same signal, but it also sells an option two strikes further out. That costs"
            " less and loses less to time, and limits the gain.",
            _strategy(
                underlying,
                **_on_open_interest(
                    underlying,
                    [
                        Leg(side="buy", option="CE"),
                        Leg(side="sell", option="CE", strike=Strike(by="steps", value=2)),
                    ],
                    setup="wall",
                ),
                stop=35,
                target=70,
                limit_unit="premium",
            ),
        ),
        (
            "OI flow",
            "Buys the option at the money when new positions, today's positions and the price"
            " all point the same way strongly, whether or not a wall broke. It trades more"
            " often.",
            _strategy(
                underlying,
                **_on_open_interest(
                    underlying,
                    [Leg(side="buy", option="CE", stop_pct=25, target_pct=60, trail=True)],
                    setup="flow",
                    min_score=70,
                ),
            ),
        ),
        (
            "OI puts minus calls, with RSI",
            "Buys the option at the money when puts minus calls near the money shifts to one side"
            " and RSI has just started to move the same way. A call when puts gain, a put when"
            " calls gain.",
            _strategy(
                underlying,
                **_on_open_interest(
                    underlying,
                    [Leg(side="buy", option="CE", stop_pct=25, target_pct=60)],
                    setup="rsi",
                    strikes=5,
                    min_score=80,
                    rsi=OiRsi(),
                ),
            ),
        ),
    ]
