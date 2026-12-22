"""The most a set of contracts can lose, held to expiry."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from trading.orders.contracts import Contract

ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class Leg:
    contract: Contract
    quantity: Decimal  # negative if sold
    price: Decimal

    @property
    def size(self) -> Decimal:
        return self.quantity * self.contract.multiplier


def _value(leg: Leg, underlying: Decimal) -> Decimal:
    strike = leg.contract.strike
    if strike is None:
        return leg.size * underlying
    gain = underlying - strike if leg.contract.option_type == "CE" else strike - underlying
    return leg.size * max(gain, ZERO)


def _together(legs: Sequence[Leg]) -> list[list[Leg]]:
    """Split legs into sets that can be judged as one.

    A bought option only protects a sold one if it lasts at least as long. Where that is
    not so, each expiry stands alone. Adding up their separate worst cases can overstate
    the loss, but never understates it.
    """
    by_underlying: dict[str, list[Leg]] = defaultdict(list)
    for leg in legs:
        by_underlying[leg.contract.underlying].append(leg)
    sets = []
    for group in by_underlying.values():
        bought = [leg.contract.expiry for leg in group if leg.contract.expiry and leg.size > 0]
        sold = [leg.contract.expiry for leg in group if leg.contract.expiry and leg.size < 0]
        if not bought or not sold or max(sold) <= min(bought):
            sets.append(group)
        else:
            by_expiry = defaultdict(list)
            for leg in group:
                by_expiry[leg.contract.expiry].append(leg)
            sets.extend(by_expiry.values())
    return sets


def worst_loss(legs: Sequence[Leg]) -> Decimal | None:
    """Return the largest possible loss as a positive number, or None if it has no limit."""
    total = ZERO
    for group in _together(legs):
        rises = [leg for leg in group if leg.contract.option_type != "PE"]
        if sum(leg.size for leg in rises) < 0:
            return None
        # The result is a line that only bends at strikes, so its lowest point is at one
        # of them or at zero.
        cost = sum((leg.size * leg.price for leg in group), ZERO)
        prices = {ZERO, *(leg.contract.strike for leg in group if leg.contract.strike is not None)}
        lowest = min(sum((_value(leg, price) for leg in group), ZERO) for price in prices) - cost
        total += max(-lowest, ZERO)
    return total


def has_naked_option(legs: Sequence[Leg]) -> bool:
    """Is any sold option not covered by a bought one, or by the underlying for calls?"""
    for group in _together(legs):
        options = [leg for leg in group if leg.contract.is_option]
        for option_type in ("CE", "PE"):
            covered = sum(
                (leg.size for leg in options if leg.contract.option_type == option_type), ZERO
            )
            if option_type == "CE" and any(
                leg.size < 0 for leg in options if leg.contract.option_type == "CE"
            ):
                covered += sum((leg.size for leg in group if not leg.contract.is_option), ZERO)
            if covered < 0:
                return True
    return False
