from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from tests.market import add_share
from tests.test_market_data import log_in
from trading.instruments.models import ContractSpec
from trading.orders import contracts
from trading.orders.broker import NoPrice, Refused, Ticket
from trading.orders.contracts import Contract
from trading.orders.models import Account
from trading.orders.paper import PaperBroker
from trading.orders.requests import add_account
from trading.orders.venues import FyersVenue, india_charges

OPEN = datetime(2026, 12, 22, 5, tzinfo=UTC)  # 10:30 in India


def depth(**more: Any) -> dict[str, Any]:
    return {
        "bids": [
            {"price": 99.95, "volume": 50, "ord": 1},
            {"price": 99.9, "volume": 500, "ord": 4},
        ],
        "ask": [
            {"price": 100.05, "volume": 40, "ord": 1},
            {"price": 100.1, "volume": 60, "ord": 2},
        ],
        "lower_ckt": 90,
        "upper_ckt": 110,
        **more,
    }


@pytest.fixture
def share(engine: Engine, db: Session) -> Contract:
    instrument = add_share(db, "SBIN")
    db.add(
        ContractSpec(
            instrument_id=instrument,
            valid_from=OPEN.date(),
            lot_size=Decimal(1),
            tick_size=Decimal("0.05"),
            contract_value=Decimal(1),
        )
    )
    db.commit()
    return contracts.load(db, [instrument], datetime.now(UTC))[instrument]


def venue(engine: Engine, book: dict[str, Any]) -> FyersVenue:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/data/depth"
        return httpx.Response(200, json={"s": "ok", "d": {request.url.params["symbol"]: book}})

    return FyersVenue(engine, httpx.Client(transport=httpx.MockTransport(handle)))


def test_paper_orders_fill_level_by_level(engine: Engine, db: Session, share: Contract) -> None:
    log_in(db)
    account = Account(
        name="Paper",
        kind="paper",
        market="india",
        currency="INR",
        capital=Decimal(100_000),
        peak_equity=Decimal(100_000),
        is_active=True,
    )
    add_account(db, account)
    db.commit()
    broker = PaperBroker(engine, account.id, venue(engine, depth()), lambda: OPEN)

    def buy(reference: str, quantity: int, price: str):  # type: ignore[no-untyped-def]
        return broker.place(
            Ticket(reference, share, "buy", Decimal(quantity), Decimal(price), False, False)
        )

    news = buy("a", 80, "100.10")
    assert (news.state, news.average_price) == ("filled", Decimal("100.075"))
    news = buy("b", 80, "100.05")
    assert (news.state, news.filled) == ("cancelled", 40)
    assert {symbol: int(held.quantity) for symbol, held in broker.holdings().items()} == {
        "NSE:SBIN-EQ": 120
    }
    late = PaperBroker(
        engine, account.id, broker.venue, lambda: datetime(2026, 12, 22, 11, tzinfo=UTC)
    )
    with pytest.raises(Refused, match="market is closed"):
        late.place(Ticket("c", share, "buy", Decimal(1), Decimal(101), False, False))


def test_prices_need_a_login(engine: Engine, share: Contract) -> None:
    with pytest.raises(NoPrice, match="Connect Fyers"):
        venue(engine, depth()).book(share)


def test_india_terms_carry_todays_price_limits(
    engine: Engine, db: Session, share: Contract
) -> None:
    log_in(db)
    terms = venue(engine, depth()).terms(share)
    assert (terms.lowest_price, terms.highest_price, terms.tick) == (90, 110, Decimal("0.05"))
    assert db.scalars(select(ContractSpec)).one().lot_size == terms.lot


def _contract(share: Contract, kind: str, exchange: str) -> Contract:
    from dataclasses import replace

    strike = Decimal(25000) if kind == "OPT" else None
    return replace(share, kind=kind, exchange=exchange, strike=strike)


@pytest.mark.parametrize(
    ("kind", "exchange", "side", "value", "expected"),
    [
        # Nifty option: 65 x 100. Brokerage 20, exchange 2.31, clearing 0.59, SEBI 0.01, GST.
        ("OPT", "NFO", "buy", 6500, "27.22"),
        ("OPT", "NFO", "sell", 6500, "36.77"),
        ("FUT", "NFO", "sell", 1_625_000, "882.69"),
        ("EQ", "NSE", "buy", 100_000, "142.34"),
    ],
)
def test_india_charges(
    share: Contract, kind: str, exchange: str, side: str, value: int, expected: str
) -> None:
    charge = india_charges(_contract(share, kind, exchange), side, Decimal(value))
    assert charge == Decimal(expected)
