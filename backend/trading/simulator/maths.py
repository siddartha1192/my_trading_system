"""What a set of options is worth when the price, the time or the volatility changes.

Everything is priced on the forward price that the options themselves imply. A call and a put
with the same strike then agree on the volatility, and no interest rate has to be guessed.
"""

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray
from scipy.special import ndtr  # type: ignore[import-untyped]

from trading.risk.options import LOWEST, implied_volatility, value

type Floats = NDArray[np.float64]

YEAR = 365 * 24 * 60  # minutes
_FURTHEST_FORWARD = 0.1  # a forward further from the price than this is a bad quote


@dataclass(frozen=True, slots=True)
class Holding:
    """One option that is held. The first four are what it is, and the rest is how it stands."""

    call: bool
    strike: float
    expires_at: int  # minute
    units: float  # of the underlying, negative if sold
    price: float  # paid or received
    volatility: float
    basis: float  # the forward price of its expiry, as a multiple of the spot price


def forward(
    spot: float, strikes: Sequence[float], calls: Sequence[float], puts: Sequence[float]
) -> float:
    """The price at which the call and put nearest to the money say it can be bought later."""
    if not strikes:
        return spot
    # Where the two cost about the same, a mistake in either matters least.
    best = min(range(len(strikes)), key=lambda n: abs(calls[n] - puts[n]))
    found = strikes[best] + calls[best] - puts[best]
    return found if abs(found / spot - 1) <= _FURTHEST_FORWARD else spot


def volatility(price: Floats, forward: float, strike: Floats, years: float, call: Floats) -> Floats:
    """NaN where the price is below its exercise value, or there is no price."""
    shape = np.ones_like(price)
    found = implied_volatility(price, forward * shape, strike, years * shape, call, 0 * shape)
    return np.asarray(found)


def greeks(forward: Floats, strike: Floats, years: float, vol: Floats, call: Floats) -> Floats:
    """Return delta, gamma, theta for a day, and vega for one point, as four rows."""
    root = np.sqrt(max(years, 1e-9))
    spread = np.maximum(vol * root, 1e-9)
    d1 = np.log(forward / strike) / spread + spread / 2
    density = np.exp(-d1 * d1 / 2) / np.sqrt(2 * np.pi)
    return np.stack(
        [
            call * ndtr(call * d1),
            density / (forward * spread),
            -forward * density * vol / (2 * root) / 365,
            forward * density * root / 100,
        ]
    )


def result(holdings: Sequence[Holding], spots: Floats, minute: int, vol_shift: float = 0) -> Floats:
    """Profit or loss at each price of the underlying, if it is there at this minute.

    `vol_shift` is a share: 0.1 makes a volatility of 20% into 22%.
    """
    total = np.zeros_like(spots)
    for item in holdings:
        sign = 1.0 if item.call else -1.0
        if minute >= item.expires_at:
            worth = np.maximum(sign * (spots - item.strike), 0)
        else:
            years = (item.expires_at - minute) / YEAR
            vol = max(item.volatility * (1 + vol_shift), LOWEST)
            shape = np.ones_like(spots)
            worth = value(
                spots * item.basis,
                item.strike * shape,
                years * shape,
                vol * shape,
                sign * shape,
                0 * shape,
            )
        total += item.units * (worth - item.price)
    return total


@dataclass(frozen=True, slots=True)
class Outlook:
    """How the holdings end at the first expiry among them."""

    spots: Floats
    results: Floats
    best: float | None  # None: it has no limit
    worst: float | None
    breakevens: list[float]
    chance: float | None  # of ending with a profit, from 0 to 1


def outlook(
    holdings: Sequence[Holding],
    booked: float,
    spot: float,
    now: int,
    vol: float | None,
) -> Outlook:
    """`booked` is the result of what is closed already, and `vol` that of the market."""
    end = min(item.expires_at for item in holdings)
    years = max(end - now, 0) / YEAR
    usual = spot * (vol or 0.2) * np.sqrt(years)
    strikes = sorted({item.strike for item in holdings})
    room = max(3 * usual, 0.35 * (strikes[-1] - strikes[0]), 0.015 * spot)
    low = max(min(strikes[0], spot) - room, spot * 0.01)
    high = max(strikes[-1], spot) + room
    # The line bends at strikes, so they are always among the points.
    spots = np.unique(np.concatenate([np.linspace(low, high, 241), strikes, [spot]]))
    results = result(holdings, spots, end) + booked

    # The most and least are looked for over every price there could be, not only those shown.
    everywhere = np.unique(
        np.concatenate([spots, np.geomspace(spot * 1e-4, low, 200), np.geomspace(high, spot * 20)])
    )
    outcomes = result(holdings, everywhere, end) + booked
    rising = sum(item.units for item in holdings if item.call)
    tiny = 1e-9 * sum(abs(item.units) for item in holdings)
    best = None if rising > tiny else float(outcomes.max())
    worst = None if rising < -tiny else float(outcomes.min())

    gaining = outcomes > 0
    crossings = np.flatnonzero(gaining[:-1] != gaining[1:])
    left, right = everywhere[crossings], everywhere[crossings + 1]
    before, after = outcomes[crossings], outcomes[crossings + 1]
    breakevens = left + (right - left) * before / (before - after)

    chance = None
    if vol and years > 0:
        basis = next(item.basis for item in holdings if item.expires_at == end)
        spread = vol * np.sqrt(years)
        edges = np.concatenate([[0.0], breakevens, [np.inf]])
        with np.errstate(divide="ignore"):
            below = ndtr((np.log(edges / (spot * basis)) + spread**2 / 2) / spread)
        # Between two crossings the result has one sign, so any point there tells it.
        middles = np.concatenate([[everywhere[0]], (edges[1:-2] + edges[2:-1]) / 2])
        if len(breakevens):
            middles = np.append(middles, everywhere[-1])
        gains = np.interp(middles, everywhere, outcomes) > 0
        chance = float((np.diff(below) * gains).sum())
    return Outlook(spots, results, best, worst, [float(item) for item in breakevens], chance)


def most_painful(strikes: Sequence[float], calls: Sequence[float], puts: Sequence[float]) -> float:
    """The strike at which the holders of all options together would receive the least."""
    levels = np.asarray(strikes, dtype=np.float64)
    away = levels[:, None] - levels[None, :]
    paid = np.maximum(away, 0) @ np.asarray(calls) + np.maximum(-away, 0) @ np.asarray(puts)
    return float(levels[int(paid.argmin())])
