"""What options are worth when the market moves: Black-Scholes on the forward price.

Interest and dividends are one fixed yearly rate. That is close enough here, because the
volatility is worked out from the option's own market price with the same formula: today's
value is always the market's, and only the change from it is an estimate.
"""

import numpy as np
from numpy.typing import NDArray
from scipy.special import ndtr  # type: ignore[import-untyped]

type Floats = NDArray[np.float64]

LOWEST, HIGHEST = 0.01, 5.0  # yearly volatility that a real price can imply


def value(
    spot: Floats, strike: Floats, years: Floats, volatility: Floats, call: Floats, carry: Floats
) -> Floats:
    """The arguments can have any shapes that fit together. `call` is 1 for calls, -1 for puts."""
    discount = np.exp(-carry * years)
    forward = spot / discount
    # With no time or volatility left, this tends to the value at expiry.
    spread = np.maximum(volatility * np.sqrt(np.maximum(years, 0)), 1e-9)
    d1 = np.log(forward / strike) / spread + spread / 2
    result = discount * call * (forward * ndtr(call * d1) - strike * ndtr(call * (d1 - spread)))
    return np.asarray(np.maximum(result, 0.0))


def implied_volatility(
    price: Floats, spot: Floats, strike: Floats, years: Floats, call: Floats, carry: Floats
) -> Floats:
    """Return NaN where no volatility explains the price, as for one below its exercise value."""
    low, high = np.full(price.shape, LOWEST), np.full(price.shape, HIGHEST)
    possible = (
        (years > 0)
        & (price > value(spot, strike, years, low, call, carry))
        & (price < value(spot, strike, years, high, call, carry))
    )
    for _ in range(50):
        middle = (low + high) / 2
        below = value(spot, strike, years, middle, call, carry) < price
        low, high = np.where(below, middle, low), np.where(below, high, middle)
    return np.where(possible, (low + high) / 2, np.nan)
