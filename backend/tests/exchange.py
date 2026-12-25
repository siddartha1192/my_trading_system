"""A small crypto market with prices the tests control, and ways for a broker to fail."""

import time
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from trading.instruments.models import BrokerSymbol, ContractSpec, Instrument
from trading.orders.broker import (
    Book,
    BrokerDown,
    Holding,
    Level,
    Mark,
    NoPrice,
    OutsideFill,
    Refused,
    Terms,
    Ticket,
    Unclear,
    Update,
)
from trading.orders.contracts import Contract
from trading.orders.engine import AccountWorker
from trading.orders.models import Account
from trading.orders.monitor import Monitor
from trading.orders.paper import PaperBroker
from trading.orders.requests import EntryRequest, LegRequest, add_account, request_entry

START = datetime(2026, 12, 22, 10, tzinfo=UTC)
EXPIRY = datetime(2026, 12, 25, 12, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def forward(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class FakeVenue:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self.prices: dict[int, tuple[str, str]] = {}  # bid, ask
        self.sizes: dict[int, str] = {}
        self.rules: dict[int, Terms] = {}
        self.settled: dict[int, Decimal] = {}
        self.frozen_at: datetime | None = None
        self.quoted: Decimal | None = None  # the broker's own margin figure
        self.spot: Decimal | None = Decimal(88_000)

    def terms(self, contract: Contract) -> Terms:
        return self.rules.get(contract.id) or Terms(
            contract.lot, contract.tick, contract.multiplier
        )

    def book(self, contract: Contract) -> Book:
        if contract.id not in self.prices:
            raise NoPrice("no price")
        bid, ask = self.prices[contract.id]
        size = Decimal(self.sizes.get(contract.id, "100000"))
        return Book(
            (Level(Decimal(bid), size),) if bid else (),
            (Level(Decimal(ask), size),) if ask else (),
            self.frozen_at or self._clock(),
        )

    def marks(self, contracts: Sequence[Contract]) -> dict[int, Mark]:
        marks = {}
        for contract in contracts:
            book = self.book(contract)
            if book.middle is not None:
                marks[contract.id] = Mark(book.middle, book.at, self.spot)
        return marks

    def margin(self, legs: Sequence[tuple[Contract, Decimal]]) -> Decimal | None:
        return self.quoted

    def settlement_price(self, contract: Contract) -> Decimal | None:
        return self.settled.get(contract.id)

    def fee(self, contract: Contract, side: str, quantity: Decimal, price: Decimal) -> Decimal:
        return Decimal("0.1")

    def settlement_fee(self, contract: Contract, held: Decimal, price: Decimal) -> Decimal:
        return Decimal("0.2") if price else Decimal(0)


class Killed(BaseException):
    """The process dying: no handler runs."""


class FlakyBroker(PaperBroker):
    """The paper broker, with failures switched on by a test."""

    def __init__(self, engine: Engine, account_id: int, venue: FakeVenue, clock: Clock) -> None:
        super().__init__(engine, account_id, venue, clock)
        self.placed: list[Ticket] = []
        self.next: list[str] = []  # what happens to coming orders
        self.refuse: set[int] = set()
        self.is_down = False
        self.forgotten: set[str] = set()  # orders it no longer shows
        self.outside: list[OutsideFill] = []
        self.extra: dict[str, Holding] = {}

    def place(self, ticket: Ticket) -> Update:
        self.placed.append(ticket)
        event = self.next.pop(0) if self.next else ""
        if ticket.contract.id in self.refuse:
            raise Refused("insufficient margin")
        if event == "lost on the way":
            raise Unclear("timed out")
        if event == "killed before sending":
            raise Killed
        news = super().place(ticket)
        if event == "answer lost":
            raise Unclear("timed out")
        if event == "killed after sending":
            raise Killed
        return news

    def find(self, ticket_reference: str, contract: Contract, since: datetime) -> Update | None:
        if self.is_down:
            raise BrokerDown("Delta did not answer")
        if ticket_reference in self.forgotten:
            return None
        return super().find(ticket_reference, contract, since)

    def holdings(self) -> dict[str, Holding]:
        if self.is_down:
            raise BrokerDown("Delta did not answer")
        return {**super().holdings(), **self.extra}

    def fills(self, since: datetime) -> list[OutsideFill]:
        return self.outside


def add_crypto(
    db: Session,
    symbol: str,
    strike: str | None = None,
    side: str = "CE",
    expires: datetime = EXPIRY,
    *,
    commit: bool = True,
) -> int:
    option = strike is not None
    row = Instrument(
        key=f"DELTA:{symbol}",
        market="crypto",
        exchange="DELTA",
        kind="OPT" if option else "PERP",
        underlying="BTC",
        name=symbol,
        expiry=expires.date() if option else None,
        expires_at=expires if option else None,
        strike=Decimal(strike) if strike else None,
        option_type=side if option else None,
        trading_session="24x7",
        search_text=symbol.lower(),
        is_active=True,
    )
    db.add(row)
    db.flush()
    db.add(
        ContractSpec(
            instrument_id=row.id,
            valid_from=date(2026, 1, 1),
            lot_size=Decimal(1),
            tick_size=Decimal("0.5"),
            contract_value=Decimal("0.001"),
        )
    )
    db.add(
        BrokerSymbol(
            instrument_id=row.id,
            broker="delta",
            exchange="DELTA",
            symbol=symbol,
            token=str(row.id),
            status="ok",
            verified_at=START,
        )
    )
    if commit:
        db.commit()
    return row.id


class Desk:
    """One paper account with a worker, a monitor and four Bitcoin contracts."""

    def __init__(self, engine: Engine, db: Session) -> None:
        self.engine = engine
        self.db = db
        self.clock = Clock()
        self.venue = FakeVenue(self.clock)
        self.perp = add_crypto(db, "BTCUSD")
        self.call_90 = add_crypto(db, "C-BTC-90000", "90000")
        self.call_95 = add_crypto(db, "C-BTC-95000", "95000")
        self.put_85 = add_crypto(db, "P-BTC-85000", "85000", "PE")
        self.put_80 = add_crypto(db, "P-BTC-80000", "80000", "PE")
        self.venue.prices = {
            self.perp: ("88000", "88001"),
            self.call_90: ("1000", "1010"),
            self.call_95: ("300", "305"),
            self.put_85: ("900", "910"),
            self.put_80: ("250", "255"),
        }
        self.account = self.add_account("Paper")
        self.broker = FlakyBroker(engine, self.account.id, self.venue, self.clock)
        self.worker: AccountWorker | None = None
        self.monitor = Monitor(engine, lambda _: self.broker, self.clock)

    def add_account(self, name: str) -> Account:
        account = Account(
            name=name,
            kind="paper",
            market="crypto",
            currency="USD",
            capital=Decimal(10_000),
            peak_equity=Decimal(10_000),
            is_active=True,
            created_at=START,
        )
        add_account(self.db, account)
        self.db.commit()
        return account

    def move_to_now(self) -> None:
        """For tests that go through the API, which uses the real time.

        The options move too, or they would all expire for good on the day in EXPIRY.
        """
        now = self.clock.now = datetime.now(UTC)
        expires = datetime.combine(now.date() + (EXPIRY - START), EXPIRY.timetz())
        for row in self.db.scalars(select(Instrument).where(Instrument.expires_at.is_not(None))):
            row.expires_at, row.expiry = expires, expires.date()
        for link in self.db.scalars(select(BrokerSymbol)):
            link.verified_at = now
        self.db.commit()

    def step(self, times: int = 1, seconds: float = 0) -> None:
        for _ in range(times):
            if self.worker is None:
                self.worker = AccountWorker(self.engine, self.account.id, self.broker, self.clock)
            self.worker.step()
            self.clock.forward(seconds)
        self.db.expire_all()

    def die(self) -> None:
        """End the worker, as the system does with whatever a dead process held open."""
        assert self.worker is not None
        self.worker.close()
        self.worker = None
        time.sleep(0.05)  # the server frees the lock once it sees the connection gone

    def watch(self) -> None:
        self.monitor.step()
        self.db.expire_all()

    def enter(
        self, *legs: tuple[int, str, int], key: str = "signal-1", limit: str | None = None, **more
    ) -> int:
        """Ask for a trade and return its order group."""
        more.setdefault("stop_loss", Decimal(50))
        request = EntryRequest(
            account_id=self.account.id,
            legs=[
                LegRequest(instrument, side, Decimal(quantity), Decimal(limit) if limit else None)
                for instrument, side, quantity in legs
            ],
            **more,
        )
        group, _ = request_entry(
            self.db, request, key=key, source="test", by="test", now=self.clock()
        )
        self.db.commit()
        return group.id

    def condor(self, **more) -> int:
        """Sell a call and a put, each covered by a bought one."""
        return self.enter(
            (self.call_90, "sell", 10),
            (self.call_95, "buy", 10),
            (self.put_85, "sell", 10),
            (self.put_80, "buy", 10),
            **more,
        )
