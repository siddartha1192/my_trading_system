"""Black-Scholes without interest, which is close enough to pick a strike by its delta."""

from math import erf, log, sqrt

_YEAR_MINUTES = 365 * 24 * 60


def _normal(x: float) -> float:
    return (1 + erf(x / sqrt(2))) / 2


def _value(spot: float, strike: float, spread: float, call: bool) -> float:
    d1 = log(spot / strike) / spread + spread / 2
    value = spot * _normal(d1) - strike * _normal(d1 - spread)
    return value if call else value - spot + strike


def delta(price: float, spot: float, strike: float, minutes: float, *, call: bool) -> float | None:
    """Return the size of the delta, from 0 to 1, or None if the price implies none."""
    if minutes <= 0 or price <= max(spot - strike if call else strike - spot, 0):
        return None
    years = minutes / _YEAR_MINUTES
    low, high = 1e-6, 10 * sqrt(years)
    if _value(spot, strike, high, call) < price:
        return None
    for _ in range(60):
        middle = (low + high) / 2
        if _value(spot, strike, middle, call) < price:
            low = middle
        else:
            high = middle
    call_delta = _normal(log(spot / strike) / high + high / 2)
    return call_delta if call else 1 - call_delta
