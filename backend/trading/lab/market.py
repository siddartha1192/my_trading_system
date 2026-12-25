"""What a strategy is tested on: which prices, in what sizes, and at what cost."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading.backtest.history import HistoryError
from trading.instruments.models import (
    Broker,
    BrokerSymbol,
    ContractSpec,
    Instrument,
    Kind,
    LinkStatus,
    Market,
)
from trading.lab.settings import Market as MarketSettings
from trading.lab.settings import TestSettings
from trading.orders.margin import MARGIN_RATES

_GST = 1.18


@dataclass(frozen=True)
class Costs:
    """Charges on one order, as shares of its value and a brokerage with a ceiling."""

    buy: float
    sell: float
    brokerage: float = 0.0
    ceiling: float = 0.0

    def of(self, value: float, side: int) -> float:
        fixed = min(value * self.brokerage, self.ceiling) * _GST
        return value * (self.buy if side > 0 else self.sell) + fixed


@dataclass(frozen=True)
class Instruments:
    """The chart a strategy reads, and what its trades would be made in."""

    id: int
    name: str
    source: str  # delta, fyers
    symbol: str  # what the source calls it
    is_india: bool
    currency: str
    is_share: bool  # splits change its past prices
    trade_as: str
    lot: float  # in units of the price
    lot_name: str
    costs: Costs
    day_costs: Costs  # when bought and sold on the same day
    margin: float = 1.0  # the share of a trade's value that has to be in the account


def _india_costs(kind: str, *, bse: bool, same_day: bool) -> Costs:
    """Fyers' brokerage, and the taxes that every broker charges.

    From https://fyers.in/charges-list on 22 December 2026, as in the order engine.
    """
    percent = 0.01
    if kind == "futures":
        exchange, clearing, buy_tax, sell_tax, stamp = 0.0018299, 0.0005, 0.0, 0.05, 0.002
        brokerage = 0.03
    elif same_day:
        exchange, clearing, buy_tax, sell_tax, stamp = 0.0030699, 0.0, 0.0, 0.025, 0.003
        brokerage = 0.03
    else:
        exchange, clearing, buy_tax, sell_tax, stamp = 0.0030699, 0.0, 0.1, 0.1, 0.015
        brokerage = 0.3
    if bse and kind != "futures":
        exchange = 0.00375
    shared = (exchange + clearing + 0.0001) * _GST
    return Costs(
        (shared + buy_tax + stamp) * percent, (shared + sell_tax) * percent, brokerage / 100, 20
    )


def cannot_trade(wanted: MarketSettings) -> str | None:
    """Shares are bought and held for delivery, so they cannot be sold first. A test that did
    would show trades that the account can never make."""
    if wanted.trade_as == "shares" and wanted.direction != "long":
        return "Shares cannot be sold before they are bought. Choose long only, or its future"
    if (
        wanted.trade_as == "shares"
        and isinstance(wanted, TestSettings)
        and wanted.size_by == "capital"
        and wanted.size > 100
    ):
        return "Shares are paid in full, so a trade can use at most 100% of the capital"
    return None


def look_up(session: Session, wanted: MarketSettings, now: datetime) -> Instruments:
    row = session.get(Instrument, wanted.instrument_id)
    if row is None:
        raise HistoryError("That symbol is not in the contract list any more")
    if row.market == Market.CRYPTO:
        if row.kind != Kind.PERPETUAL:
            raise HistoryError("In crypto, choose a perpetual such as BTCUSD")
        if wanted.trade_as != "perpetual":
            raise HistoryError("In crypto, strategies trade the perpetual")
        source, broker = "delta", Broker.DELTA
    else:
        if row.kind not in (Kind.EQUITY, Kind.INDEX):
            raise HistoryError("Choose a share or an index. Futures on it can be traded")
        if wanted.trade_as == "perpetual" or (
            row.kind == Kind.INDEX and wanted.trade_as != "futures"
        ):
            raise HistoryError("An index is traded with futures")
        source, broker = "fyers", Broker.FYERS
    symbol = session.scalar(
        select(BrokerSymbol.symbol).where(
            BrokerSymbol.instrument_id == row.id,
            BrokerSymbol.broker == broker,
            BrokerSymbol.status == LinkStatus.OK,
        )
    )
    if symbol is None:
        raise HistoryError(f"{broker.capitalize()} does not have {row.name}")
    is_india = row.market == Market.INDIA
    if not is_india:
        spec = _spec(session, row.id)
        lot = float(spec.lot_size * spec.contract_value) if spec else 1.0
        costs = Costs(0.0005 * _GST, 0.0005 * _GST)
        return Instruments(
            row.id, symbol, source, symbol, False, "USD", False, "perpetual", lot, "contracts",
            costs, costs, float(MARGIN_RATES["crypto"]),
        )  # fmt: skip
    lot = 1.0
    if wanted.trade_as == "futures":
        lot = float(_futures_lot(session, row, now.astimezone(UTC).date()))
    bse = row.exchange == "BSE"
    return Instruments(
        row.id,
        row.underlying if row.kind == Kind.INDEX else row.key.split(":")[1],
        source,
        symbol,
        True,
        "INR",
        row.kind == Kind.EQUITY,
        wanted.trade_as,
        lot,
        "shares" if wanted.trade_as == "shares" else "lots",
        _india_costs(wanted.trade_as, bse=bse, same_day=False),
        _india_costs(wanted.trade_as, bse=bse, same_day=True),
        float(MARGIN_RATES["index" if row.kind == Kind.INDEX else "share"])
        if wanted.trade_as == "futures"
        else 1.0,
    )


def _spec(session: Session, instrument_id: int) -> ContractSpec | None:
    return session.scalar(
        select(ContractSpec).where(
            ContractSpec.instrument_id == instrument_id, ContractSpec.valid_to.is_(None)
        )
    )


def _futures_lot(session: Session, row: Instrument, today: date) -> Decimal:
    lot = session.scalar(
        select(ContractSpec.lot_size)
        .join(Instrument, Instrument.id == ContractSpec.instrument_id)
        .where(
            Instrument.kind == Kind.FUTURE,
            Instrument.underlying == row.underlying,
            Instrument.market == Market.INDIA,
            Instrument.expiry >= today,
            Instrument.is_active,
            ContractSpec.valid_to.is_(None),
        )
        .order_by(Instrument.expiry)
        .limit(1)
    )
    if lot is None:
        raise HistoryError(f"There are no futures on {row.underlying}")
    return lot
