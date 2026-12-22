"""How much a set of positions would gain or lose if the market moved."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

import numpy as np

from trading.instruments.models import Kind, Market
from trading.risk.options import Floats, implied_volatility, value

MOVES = (-10, -5, -3, -2, -1, 0, 1, 2, 3, 5, 10)  # percent
VOLATILITY_CHANGES = (-25, 0, 25, 50)  # percent of what it is now
# The worst result is looked for within this move. Larger ones are shown, but are rare.
LARGE_MOVE = 5
_YEAR = 365 * 86400
# Interest less dividends, close to what index futures cost to hold. Crypto options are
# priced on the price of now.
_CARRY = {Market.INDIA: 0.05, Market.CRYPTO: 0.0}
# For an option whose price implies nothing, and no other option on the same underlying does.
_USUAL = {Market.INDIA: 0.20, Market.CRYPTO: 0.60}


@dataclass(frozen=True, slots=True)
class Holding:
    """One contract held by one trade."""

    account_id: int
    trade_id: int
    trade: str
    key: str
    market: str
    kind: str
    underlying: str
    expiry: date | None
    expires_at: datetime | None
    strike: float | None
    option_type: str | None
    quantity: float  # negative if sold
    multiplier: float
    price: float
    spot: float | None  # the underlying's price at the same moment
    priced_at: datetime
    unrealised: float = 0.0  # what it has gained since it was opened, before charges
    is_old: bool = False

    @property
    def is_option(self) -> bool:
        return self.kind == Kind.OPTION


@dataclass(frozen=True, slots=True)
class Greeks:
    """Each column has one number for each holding, in money."""

    delta: Floats  # the value of the underlying it moves like
    gamma: Floats  # how much that changes if the market rises 1%
    theta: Floats  # what one day costs or earns, if nothing moves
    vega: Floats  # the gain if volatility rises by one point, such as 14% to 15%


class Exposure:
    """Positions that can still gain or lose. Leave out the ones that have expired."""

    def __init__(self, holdings: Sequence[Holding]) -> None:
        # Without the underlying's price nothing can be said about an option.
        self.unknown = [h for h in holdings if h.is_option and not h.spot]
        self.holdings = [h for h in holdings if not h.is_option or h.spot]
        rows = self.holdings
        self._size = np.array([h.quantity * h.multiplier for h in rows], dtype=float)
        self._price = np.array([h.price for h in rows], dtype=float)
        self._option = np.array([h.is_option for h in rows], dtype=bool)
        # The rest of the columns are only used for options.
        self._spot = np.array([h.spot or h.price for h in rows], dtype=float)
        self._strike = np.array([h.strike or 1.0 for h in rows], dtype=float)
        self._call = np.array([-1.0 if h.option_type == "PE" else 1.0 for h in rows])
        self._carry = np.array([_CARRY[Market(h.market)] for h in rows], dtype=float)
        self._years = np.array(
            [
                # Counted from its price, which can be from the last close.
                max((h.expires_at - h.priced_at).total_seconds(), 60) / _YEAR
                if h.expires_at
                else 0.0
                for h in rows
            ],
            dtype=float,
        )
        implied = implied_volatility(
            self._price, self._spot, self._strike, self._years, self._call, self._carry
        )
        self.is_implied = np.isfinite(implied) | ~self._option
        self.volatility = np.where(self.is_implied, implied, self._stand_ins(implied))
        self._now = self._value(self._spot, self.volatility, self._years)

    def __len__(self) -> int:
        return len(self.holdings)

    def _stand_ins(self, implied: Floats) -> Floats:
        """For options without a volatility of their own: the middle one of those next to them."""
        found = []
        for holding in self.holdings:
            others = [
                implied[n]
                for n, other in enumerate(self.holdings)
                if other.is_option
                and other.underlying == holding.underlying
                and np.isfinite(implied[n])
            ]
            found.append(float(np.median(others)) if others else _USUAL[Market(holding.market)])
        return np.array(found, dtype=float)

    def _value(self, spot: Floats, volatility: Floats, years: Floats) -> Floats:
        return value(spot, self._strike, years, volatility, self._call, self._carry)

    def change(self, moves: Floats | float, volatility_change: float = 0.0) -> Floats:
        """The gain of each holding if its underlying moves by a share of its price.

        `moves` has one column for each holding, or one for all of them.
        """
        moves = np.asarray(moves, dtype=float)
        option = self._value(
            self._spot * (1 + moves), self.volatility * (1 + volatility_change), self._years
        )
        return np.asarray(
            self._size * np.where(self._option, option - self._now, self._price * moves)
        )

    def greeks(self) -> Greeks:
        # Small steps in both directions, so that the figures fit the stress table.
        step = 0.0005
        up, down = self.change(step), self.change(-step)
        delta = (up - down) / (2 * step)
        gamma = (up + down) / step**2 * 0.01
        tomorrow = np.maximum(self._years - 1 / 365, 0)
        aged = self._value(self._spot, self.volatility, tomorrow) - self._now
        shifted = self._value(self._spot, self.volatility + 0.01, self._years) - self._now
        nothing = np.zeros(len(self))
        return Greeks(
            delta=delta,
            gamma=np.where(self._option, gamma, nothing),
            theta=np.where(self._option, self._size * aged, nothing),
            vega=np.where(self._option, self._size * shifted, nothing),
        )

    def grid(self) -> Floats:
        """Gains by volatility change, market move and holding."""
        moves = np.array(MOVES, dtype=float)[:, None] / 100
        return np.array([self.change(moves, change / 100) for change in VOLATILITY_CHANGES])

    @property
    def gross(self) -> Floats:
        """The value of what each holding controls, whichever way it is held."""
        return np.asarray(np.abs(self._size) * np.where(self._option, self._spot, self._price))


@dataclass(frozen=True, slots=True)
class Worst:
    result: float  # negative for a loss
    move: int
    volatility_change: int


def worst(grid: Floats) -> Worst:
    """The lowest result for a market move of up to 5%. `grid` is by volatility and move."""
    found = Worst(0.0, 0, 0)
    for row, change in enumerate(VOLATILITY_CHANGES):
        for column, move in enumerate(MOVES):
            if abs(move) <= LARGE_MOVE and grid[row, column] < found.result:
                found = Worst(float(grid[row, column]), move, change)
    return found


# Value at Risk

FEWEST_DAYS = 100
MOST_DAYS = 500


@dataclass(frozen=True, slots=True)
class ValueAtRisk:
    """What past days would have done to the positions of now. Losses are positive."""

    days: int
    first: date
    last: date
    loss_95: float  # 19 days of 20 would have been better than this
    loss_99: float
    beyond_95: float  # the average of the days that were worse
    worst: float
    worst_day: date


def daily_moves(days: Sequence[date], closes: Sequence[float]) -> dict[date, float]:
    return {
        day: close / before - 1
        for day, close, before in zip(days[1:], closes[1:], closes, strict=False)
        if before > 0
    }


def value_at_risk(
    exposure: Exposure, moves: dict[str, dict[date, float]]
) -> ValueAtRisk | str | None:
    """Apply each past day's moves to today's positions. Returns why, if that is not possible.

    Every underlying moves as it did on the same day, so what they have in common is kept.
    """
    if not len(exposure):
        return None
    names = {holding.underlying for holding in exposure.holdings}
    if missing := sorted(name for name in names if len(moves.get(name, {})) < FEWEST_DAYS):
        return f"There are not enough past prices of {', '.join(missing)} yet"
    shared = sorted(set.intersection(*(set(moves[name]) for name in names)))[-MOST_DAYS:]
    if len(shared) < FEWEST_DAYS:
        return "These underlyings have too few past days in common"
    table = np.array([[moves[h.underlying][day] for h in exposure.holdings] for day in shared])
    results = exposure.change(table).sum(axis=1)
    limit = float(np.quantile(results, 0.05))
    lowest = int(results.argmin())
    return ValueAtRisk(
        days=len(shared),
        first=shared[0],
        last=shared[-1],
        loss_95=max(-limit, 0.0),
        loss_99=max(-float(np.quantile(results, 0.01)), 0.0),
        beyond_95=max(-float(results[results <= limit].mean()), 0.0),
        worst=max(-float(results[lowest]), 0.0),
        worst_day=shared[lowest],
    )
