"""Margins, against the figures of NSE Clearing's own file (SPAN) for 9 December 2026."""

from datetime import UTC, date, datetime, time
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from trading.instruments.models import Kind
from trading.orders.broker import BrokerDown
from trading.orders.contracts import Contract
from trading.orders.margin import Margin, estimate_margin, rough_margin
from trading.orders.payoff import Leg
from trading.orders.risk import spots

NOW = datetime(2026, 12, 9, 10, tzinfo=UTC)
SPOT = 25_963.35
LOT = 65
END = date(2026, 12, 29)
PRICES = {"25750PE": 198.9, "25850PE": 232.2, "26050CE": 337.55, "26150CE": 285.0}


def contract(kind: str, strike: int = 0, expiry: date | None = END, **more: Any) -> Contract:
    is_option = kind in ("CE", "PE")
    values: dict[str, Any] = {
        "id": 1,
        "key": f"{strike}{kind}",
        "market": "india",
        "exchange": "NFO",
        "kind": Kind.OPTION if is_option else kind,
        "underlying": "NIFTY",
        "expiry": expiry,
        "expires_at": datetime.combine(expiry, time(10), UTC) if expiry else None,
        "strike": Decimal(strike) if is_option else None,
        "option_type": kind if is_option else None,
        "symbol": "",
        "lot": Decimal(1),
        "tick": Decimal(1),
        "multiplier": Decimal(1),
        "trading_session": None,
        "blocked": None,
        **more,
    }
    return Contract(**values)


def option(name: str, quantity: int, price: float | None = None, **more: Any) -> Leg:
    cost = PRICES[name] if price is None else price
    kind, strike = name[-2:], int(name[:-2])
    return Leg(contract(kind, strike, **more), Decimal(quantity), Decimal(str(cost)))


def margin(*legs: Leg, now: datetime = NOW, worst: Decimal | None = None) -> Margin:
    return estimate_margin(legs, worst, now, {"NIFTY": SPOT})


# What NSE's file gives: the worst of its 16 scenarios, and what the options are worth.
@pytest.mark.parametrize(
    ("legs", "price_risk", "sold"),
    [
        (("25750PE", 1, "25850PE", -1, "26050CE", -1, "26150CE", 1), 1194 + 5580, 2),
        (("25850PE", -1, "26050CE", -1), 116_152 + 37_034, 2),
        (("26050CE", -1), 131_245 + 21_941, 1),
        (("26050CE", -1, "26150CE", 1), 3359 + 3416, 1),
    ],
)
def test_as_the_exchange_does_it(legs: tuple[Any, ...], price_risk: float, sold: int) -> None:
    found = margin(
        *(option(name, side * LOT) for name, side in zip(legs[::2], legs[1::2], strict=True))
    )
    exposure = sold * LOT * SPOT * 0.02
    assert found.exposure == pytest.approx(exposure)
    assert found.price_risk == pytest.approx(price_risk, rel=0.05)
    assert float(found.total) == pytest.approx(price_risk + exposure, rel=0.03)


def test_what_is_bought_needs_only_its_price() -> None:
    found = margin(option("26150CE", LOT))
    assert found.price_risk == found.exposure == 0
    assert float(found.total) == pytest.approx(PRICES["26150CE"] * LOT)


def test_a_small_loss_does_not_mean_a_small_margin() -> None:
    """It used to be cut to the most the trade can lose, which no broker in India does."""
    legs = [option("26050CE", -LOT), option("26150CE", LOT)]
    assert margin(*legs, worst=Decimal(1000)).total > 35_000


def test_without_the_price_of_the_index() -> None:
    legs = [option("25850PE", -LOT), option("26050CE", -LOT)]
    guessed = estimate_margin(legs, None, NOW)
    assert float(guessed.total) == pytest.approx(float(margin(*legs).total), rel=0.05)


def test_the_last_day_costs_more_and_later_months_no_longer_help() -> None:
    legs = [option("26050CE", -LOT, 60), option("26150CE", LOT, 500, expiry=date(2027, 1, 25))]
    before = margin(*legs, now=datetime(2026, 12, 28, 6, tzinfo=UTC))
    last = margin(*legs, now=datetime(2026, 12, 29, 6, tzinfo=UTC))
    assert last.exposure == pytest.approx(2 * before.exposure)
    assert last.price_risk > 4 * before.price_risk


def test_far_strikes_and_far_months_have_more_exposure() -> None:
    share = LOT * SPOT / 100
    assert margin(option("29000CE", -LOT, 2)).exposure == pytest.approx(3 * share)
    later = date(2027, 12, 28)
    assert margin(option("26000CE", -LOT, 1500, expiry=later)).exposure == pytest.approx(5 * share)


def test_futures_and_shares() -> None:
    future = Leg(contract(Kind.FUTURE), Decimal(-LOT), Decimal(26_000))
    found = margin(future)
    assert float(found.total) == pytest.approx(26_000 * LOT * (0.093 + 0.02), rel=0.001)
    share = contract(Kind.EQUITY, expiry=None, underlying="SBIN")
    assert margin(Leg(share, Decimal(10), Decimal(1000))).total == 10_000
    today = contract(Kind.EQUITY, expiry=None, underlying="SBIN", is_intraday=True)
    assert margin(Leg(today, Decimal(10), Decimal(1000))).total == 2_000


def test_crypto_stays_a_rough_figure() -> None:
    sold = Leg(contract("CE", 90_000, market="crypto"), Decimal("-0.01"), Decimal(1000))
    assert margin(sold).total == 90
    assert margin(sold, worst=Decimal(40)).total == 40


def test_strategies_keep_their_careful_size() -> None:
    future = Leg(contract(Kind.FUTURE), Decimal(LOT), Decimal(26_000))
    assert rough_margin(future) == 26_000 * LOT * Decimal("0.15") > margin(future).total


def test_the_price_of_the_index_comes_from_the_venue() -> None:
    call = contract("CE", 26_000)
    answers: dict[int, Any] = {1: SimpleNamespace(spot=Decimal(26_010))}
    venue: Any = SimpleNamespace(marks=lambda _: answers)
    assert spots(venue, [call]) == {"NIFTY": 26_010.0}
    answers.clear()
    assert spots(venue, [call]) == {}

    def down(_: object) -> None:
        raise BrokerDown("no answer")

    assert spots(SimpleNamespace(marks=down), [call]) == {}  # type: ignore[arg-type]
