"""Works out what an alert would trade on one account."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from trading.autorun.plan import loss_limit
from trading.backtest.definition import INDIA_OPENS, Strategy
from trading.backtest.models import SavedStrategy
from trading.core.config import IST
from trading.instruments.models import Instrument, Kind, Market
from trading.orders import contracts
from trading.orders.broker import BrokerDown, NoPrice, Venue
from trading.orders.contracts import Contract
from trading.orders.ledger import summarise
from trading.orders.margin import rough_margin
from trading.orders.models import Account
from trading.orders.payoff import Leg
from trading.orders.requests import EntryRequest, LegRequest
from trading.signals import definition
from trading.signals.models import TRADINGVIEW, Signal, SignalAccount, SignalTrade
from trading.signals.symbols import nearest_future

_NO_LIMIT = Decimal(10**15)
_CENT = Decimal("0.01")


class CannotEnter(Exception):
    """The alert cannot become a trade. Safe to show to the user."""


class NotYet(Exception):
    """It cannot be done at this moment, but may be in the next seconds."""


@dataclass(frozen=True, slots=True)
class Wanted:
    contract: Contract
    side: str
    lots: Decimal | None = None  # None leaves it to the account's size


def not_now(session: Session, signal: Signal, account: Account, now: datetime) -> str | None:
    """Why this account may not open a trade for this signal at this moment."""
    local = now.astimezone(IST)
    if not signal.entries_from <= local.time() < signal.entries_until:
        return (
            f"New trades are only allowed from {signal.entries_from:%H:%M}"
            f" to {signal.entries_until:%H:%M}"
        )
    if not account.is_active:
        return "The account is switched off"
    midnight = datetime.combine(local.date(), time(), IST)
    count = session.scalar(
        select(func.count()).where(
            SignalTrade.signal_id == signal.id,
            SignalTrade.account_id == account.id,
            SignalTrade.started_at >= midnight,
        )
    )
    if (count or 0) >= signal.max_trades_per_day:
        return f"It has already made {count} trades today, which is the limit you set"
    return None


def load_contract(session: Session, held: definition.Contract, now: datetime) -> Contract:
    """The contract to trade now, which for a future is the one nearest to expiry."""
    instrument = session.get(Instrument, held.instrument_id)
    if instrument is None:
        raise CannotEnter("The contract no longer exists. Choose another one")
    wanted: int | None = instrument.id
    if instrument.kind == Kind.FUTURE:
        wanted = nearest_future(session, instrument, now)
        if wanted is None:
            raise CannotEnter(f"No {instrument.underlying} future is listed")
    assert wanted is not None
    contract = contracts.load(session, [wanted], now)[wanted]
    if problem := contract.blocked or contract.closed_reason(now):
        raise CannotEnter(f"{contract.key}: {problem}")
    return contract


def make_request(
    session: Session,
    signal: Signal,
    member: SignalAccount,
    account: Account,
    wanted: Sequence[Wanted],
    name: str,
    venue: Venue,
    now: datetime,
) -> EntryRequest:
    """Decide the size and the most it may lose."""
    equity = summarise(session, account, now).account.equity
    legs: list[LegRequest] = []
    at_stop = Decimal(0)  # what is lost if every contract moves as far as the stop
    for item in wanted:
        contract = item.contract
        lots = item.lots if item.lots is not None or member.size_by != "lots" else member.size
        if lots is None or signal.stop_pct is not None:
            price, one_lot = _price_of_a_lot(contract, item.side, venue)
            lot_loss = one_lot * (signal.stop_pct or 0) / 100
            if lots is None:
                lots = _affordable(member, equity, contract, item.side, price, lot_loss)
            at_stop += lots * lot_loss
        legs.append(LegRequest(contract.id, item.side, lots * contract.lot))
    stop = (
        at_stop.quantize(_CENT, ROUND_UP)
        if signal.stop_pct is not None
        else loss_limit(session, account.id, _NO_LIMIT, now)
    )
    return EntryRequest(
        account_id=account.id,
        legs=legs,
        strategy=signal.tag,
        name=name[:120],
        stop_loss=stop,
        valid_for=timedelta(seconds=signal.max_age_seconds),
        note=f"{'TradingView' if signal.source == TRADINGVIEW else 'Strategy'}: {signal.name}",
    )


def _price_of_a_lot(contract: Contract, side: str, venue: Venue) -> tuple[Decimal, Decimal]:
    try:
        price = venue.book(contract).touch(side)
        multiplier = venue.terms(contract).multiplier
    except (NoPrice, BrokerDown) as exc:
        raise NotYet(f"{contract.key}: {exc}") from exc
    if price is None:
        raise NotYet(f"{contract.key}: nobody is on the other side")
    return price, price * contract.lot * multiplier


def _affordable(
    member: SignalAccount,
    equity: Decimal,
    contract: Contract,
    side: str,
    price: Decimal,
    lot_loss: Decimal,
) -> Decimal:
    share = equity * member.size / 100
    if member.size_by == "risk":
        each, what = lot_loss, "risks"
    else:
        signed = contract.lot if side == "buy" else -contract.lot
        each, what = rough_margin(Leg(contract, signed, price)), "needs about"
    lots = (share / each).to_integral_value(ROUND_DOWN) if each > 0 else Decimal(0)
    if lots < 1:
        raise CannotEnter(
            f"Too small: one lot of {contract.key} {what} {each:,.2f}, and this account's"
            f" size for it is {share:,.2f}"
        )
    return lots


def strategy_now(
    session: Session, strategy_id: int, times: int, now: datetime
) -> tuple[str, Strategy]:
    """Return the name and rules of a saved strategy, entering this minute at `times` its size."""
    saved = session.get(SavedStrategy, strategy_id)
    if saved is None:
        raise CannotEnter("The strategy was deleted. Choose another one")
    local = now.astimezone(IST)
    before = Strategy.model_validate(saved.definition)
    if local.weekday() not in before.weekdays:
        raise CannotEnter(f"{saved.name} does not trade on {local:%A}s")
    if before.signal is not None:
        raise CannotEnter(
            f"{saved.name} waits for open interest itself, so an alert cannot start it"
        )
    if before.cycle is not None:
        raise CannotEnter(
            f"{saved.name} chooses its days by the monthly expiry, so an alert cannot start it"
        )
    minute = local.time().replace(second=0, microsecond=0)
    if before.underlying.market == Market.INDIA:
        minute = max(minute, time(INDIA_OPENS.hour, INDIA_OPENS.minute + 1))
    changed = before.model_dump(mode="json")
    changed["enter_at"] = minute.isoformat()
    changed["weekdays"] = [local.weekday()]
    for leg in changed["legs"]:
        leg["lots"] *= times
    if before.stop is not None and before.limit_unit == "money":
        changed["stop"] = before.stop * times
    if before.target is not None and before.limit_unit == "money":
        changed["target"] = before.target * times
    try:
        return saved.name, Strategy.model_validate(changed)
    except ValueError:
        raise CannotEnter(
            f"It is too late in the day for {saved.name}, which closes at {before.exit_at:%H:%M}"
        ) from None
