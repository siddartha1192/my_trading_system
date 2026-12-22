from datetime import UTC, datetime
from decimal import Decimal

import pytest

from trading.orders.contracts import Contract
from trading.orders.payoff import Leg, has_naked_option, worst_loss


def leg(kind: str, quantity: int, price: float, strike: int | None = None, day: int = 24) -> Leg:
    expires = datetime(2026, 12, day, 10, tzinfo=UTC) if kind != "EQ" else None
    contract = Contract(
        id=1,
        key=f"{kind}{strike}{day}",
        market="india",
        exchange="NFO",
        kind="OPT" if strike else kind,
        underlying="NIFTY",
        expiry=expires.date() if expires else None,
        expires_at=expires,
        strike=Decimal(strike) if strike else None,
        option_type=kind if strike else None,
        symbol="",
        lot=Decimal(1),
        tick=Decimal("0.05"),
        multiplier=Decimal(1),
        trading_session=None,
        blocked=None,
    )
    return Leg(contract, Decimal(quantity), Decimal(str(price)))


@pytest.mark.parametrize(
    ("legs", "loss", "naked"),
    [
        ([leg("CE", 65, 100, 25000)], 6500, False),
        ([leg("CE", -65, 100, 25000)], None, True),
        ([leg("PE", -1, 100, 25000)], 24900, True),
        ([leg("CE", 1, 100, 25000), leg("CE", -1, 40, 25200)], 60, False),
        ([leg("CE", -1, 100, 25000), leg("CE", 1, 40, 25200)], 140, False),
        # Covers half of what is sold.
        ([leg("CE", -2, 100, 25000), leg("CE", 1, 40, 25200)], None, True),
        (
            [
                leg("CE", -1, 100, 25500),
                leg("CE", 1, 40, 25700),
                leg("PE", -1, 90, 24500),
                leg("PE", 1, 30, 24300),
            ],
            80,
            False,
        ),
        ([leg("FUT", 1, 25000)], 25000, False),
        ([leg("FUT", -1, 25000)], None, False),
        ([leg("FUT", -1, 25000), leg("CE", 1, 100, 25200)], 300, False),
        ([leg("EQ", 100, 50), leg("CE", -100, 2, 55)], 4800, False),
        # A cover that ends first leaves the sold option alone afterwards.
        ([leg("CE", -1, 100, 25000, day=31), leg("CE", 1, 40, 25000, day=24)], None, True),
        ([leg("CE", 1, 100, 25000, day=31), leg("CE", -1, 40, 25000, day=24)], 60, False),
    ],
)
def test_worst_loss(legs: list[Leg], loss: int | None, naked: bool) -> None:
    assert worst_loss(legs) == loss
    assert has_naked_option(legs) == naked
