"""How much money a broker sets aside for a trade: an estimate.

For futures and options in India this follows the rules of NSE Clearing, with today's rates:

- **Price risk** (called SPAN). The whole trade is revalued for 16 changes of price and
  volatility. The margin is what it would cost to get out after the worst of them. A bought
  option lowers this.
- **Exposure**, a share of the contract value for every sold option and for futures. A bought
  option does not lower it, so a trade that can lose little still needs a lot of margin.

https://www.nseindia.com/static/products-services/equity-derivatives-margins
"""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import numpy as np

from trading.core.config import IST
from trading.instruments.models import Kind, Market
from trading.orders.contracts import INDICES, Contract
from trading.orders.payoff import Leg
from trading.risk.options import Floats, implied_volatility, value

# Rough shares of contract value, for crypto, the strategy lab and the size of strategies.
MARGIN_RATES = {"crypto": Decimal("0.10"), "index": Decimal("0.15"), "share": Decimal("0.25")}
# The least that SEBI allows for intraday shares. Brokers ask for more on some of them.
_INTRADAY_SHARES = 0.20

# The price and volatility changes of NSE Clearing's file for 9 December 2026. Every share has
# a price change of its own, from 14% up. Three in four were below this one.
_INDEX_MOVE, _SHARE_MOVE = 0.093, 0.20
_OWN_MOVE = {"MIDCPNIFTY": 0.098}
_INDEX_VOLATILITY, _SHARE_VOLATILITY = 0.04, 0.10
# Shares of that price change, and of the loss that counts. The last two are extreme moves.
_SCENARIOS = tuple(
    (move / 3, volatility, 1.0) for move in range(-3, 4) for volatility in (-1.0, 1.0)
) + ((2.0, 0.0, 0.35), (-2.0, 0.0, 0.35))
_CALENDAR = 0.0175  # for what one expiry offsets of another, whose prices can drift apart
_EXPIRY_DAY = 0.02  # more for sold index options that end today

_CARRY = 0.05
_USUAL_INDEX, _USUAL_SHARE = 0.15, 0.25  # volatility, where no price tells it
_YEAR = 365 * 86400


@dataclass(frozen=True, slots=True)
class Margin:
    price_risk: float = 0.0
    exposure: float = 0.0
    # Paid for what is bought, less what is received for what is sold.
    premium: float = 0.0

    @property
    def total(self) -> Decimal:
        """What a broker's calculator shows, and the money for what is bought."""
        needed = self.price_risk + self.exposure + max(self.premium, 0.0)
        return Decimal(str(round(needed, 2)))


def estimate_margin(
    legs: Sequence[Leg],
    worst: Decimal | None,
    now: datetime,
    spots: Mapping[str, float] | None = None,
) -> Margin:
    """`worst` is the most the trade can lose. `spots` are the prices of the underlyings.

    One that is missing is worked out from the prices of the options.
    """
    risk = exposure = premium = 0.0
    crypto = [leg for leg in legs if leg.contract.market == Market.CRYPTO]
    if crypto:
        rough = sum((rough_margin(leg) for leg in crypto), Decimal(0))
        risk += float(rough if worst is None else min(rough, worst))
    groups: dict[tuple[str, bool], list[Leg]] = defaultdict(list)
    for leg in legs:
        contract = leg.contract
        if contract.market == Market.CRYPTO:
            continue
        if contract.kind == Kind.EQUITY:
            cost = float(abs(leg.size) * leg.price)
            premium += cost * (_INTRADAY_SHARES if contract.is_intraday else 1)
        else:
            # On its last day a contract no longer offsets those of later expiries.
            groups[contract.underlying, _ends_today(contract, now)].append(leg)
    for (underlying, ends_today), group in groups.items():
        found = _india(group, now, (spots or {}).get(underlying), ends_today=ends_today)
        risk += found.price_risk
        exposure += found.exposure
        premium += found.premium
    return Margin(risk, exposure, premium)


def rough_margin(leg: Leg) -> Decimal:
    """A share of the contract value. Strategies and alerts choose their size with it, on
    purpose with more than most contracts need, so that a trade is never too large."""
    contract, price = leg.contract, abs(leg.size) * leg.price
    if contract.kind == Kind.EQUITY or (contract.is_option and leg.size > 0):
        return price
    if contract.market == Market.CRYPTO:
        rate = MARGIN_RATES["crypto"]
    else:
        rate = MARGIN_RATES["index" if contract.underlying in INDICES else "share"]
    # A sold option carries the risk of the whole contract, not only of its premium.
    return rate * (abs(leg.size) * contract.strike if contract.strike else price)


def _ends_today(contract: Contract, now: datetime) -> bool:
    return contract.expiry is not None and contract.expiry <= now.astimezone(IST).date()


def _india(legs: Sequence[Leg], now: datetime, spot: float | None, *, ends_today: bool) -> Margin:
    first = legs[0].contract
    is_index = first.underlying in INDICES
    size = np.array([float(leg.size) for leg in legs])
    price = np.array([float(leg.price) for leg in legs])
    option = np.array([leg.contract.is_option for leg in legs])
    strike = np.array([float(leg.contract.strike or 1) for leg in legs])
    call = np.array([-1.0 if leg.contract.option_type == "PE" else 1.0 for leg in legs])
    years = np.array(
        [
            max((leg.contract.expires_at - now).total_seconds(), 60) / _YEAR
            if leg.contract.expires_at
            else 0.0
            for leg in legs
        ]
    )
    carry = np.full(len(legs), _CARRY)
    usual = np.full(len(legs), _USUAL_INDEX if is_index else _USUAL_SHARE)
    if spot is None:
        implied = np.where(option, _spot_from(price, strike, years, usual, call, carry), price)
        spot = float(np.median(implied))
    at = np.full(len(legs), spot)

    seen = implied_volatility(price, at, strike, years, call, carry)
    if (known := np.isfinite(seen) & option).any():
        usual = np.full(len(legs), float(np.median(seen[known])))
    volatility = np.where(known, seen, usual)

    def change(move: float, more: float) -> Floats:
        moved = value(
            at * (1 + move), strike, years, np.maximum(volatility + more, 0.01), call, carry
        )
        now_worth = value(at, strike, years, volatility, call, carry)
        return np.asarray(size * np.where(option, moved - now_worth, price * move))

    furthest = _OWN_MOVE.get(first.underlying, _INDEX_MOVE) if is_index else _SHARE_MOVE
    wider = _INDEX_VOLATILITY if is_index else _SHARE_VOLATILITY
    worst = max(
        -share * float(change(move * furthest, more * wider).sum())
        for move, more, share in _SCENARIOS
    )
    # What the options could be sold for. Below zero if more is owed for them.
    worth = float((size * price)[option].sum())
    step = 0.001
    delta = (change(step, 0.0) - change(-step, 0.0)) / (2 * step)  # in money
    by_expiry: dict[object, float] = defaultdict(float)
    for leg, one in zip(legs, delta, strict=True):
        by_expiry[leg.contract.expiry] += float(one)
    up = sum(one for one in by_expiry.values() if one > 0)
    down = -sum(one for one in by_expiry.values() if one < 0)
    risk = max(worst, 0.0) + min(up, down) * _CALENDAR - worth

    exposure = 0.0
    futures: dict[object, float] = defaultdict(float)
    for leg, days in zip(legs, years * 365, strict=True):
        if not leg.contract.is_option:
            futures[leg.contract.expiry] += float(leg.size * leg.price)
        elif leg.size < 0:
            rate = _exposure_rate(leg.contract, spot, float(days), is_index=is_index)
            exposure += float(-leg.size) * spot * (rate + (is_index and ends_today) * _EXPIRY_DAY)
    exposure += sum(abs(one) for one in futures.values()) * (0.02 if is_index else 0.035)
    return Margin(max(risk, 0.0), exposure, worth)


def _exposure_rate(contract: Contract, spot: float, days: float, *, is_index: bool) -> float:
    assert contract.strike is not None
    away = float(contract.strike) / spot - 1
    if contract.option_type == "PE":
        away = -away
    if not is_index:
        return 0.0525 if away > 0.30 else 0.035
    if days > 270:
        return 0.05
    return 0.03 if away > 0.10 else 0.02


def _spot_from(
    price: Floats, strike: Floats, years: Floats, volatility: Floats, call: Floats, carry: Floats
) -> Floats:
    """The price of the underlying at which an option would cost what it does."""
    low, high = strike * 0.2, strike * 5
    for _ in range(50):
        middle = (low + high) / 2
        above = (value(middle, strike, years, volatility, call, carry) - price) * call > 0
        low, high = np.where(above, low, middle), np.where(above, middle, high)
    return np.asarray((low + high) / 2)
