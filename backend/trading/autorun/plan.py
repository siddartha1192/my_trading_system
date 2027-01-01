"""Works out what a strategy would trade at this moment."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import ROUND_DOWN, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading.autorun.prices import LiveOption, LivePrices
from trading.backtest import pricing, rules
from trading.backtest.definition import Leg, Strategy
from trading.backtest.expiries import without_replaced
from trading.backtest.rules import Missing
from trading.core.config import IST
from trading.instruments.models import Broker, BrokerSymbol, Market
from trading.market_data.calendar import is_trading_day
from trading.orders import contracts
from trading.orders.contracts import Contract
from trading.orders.ledger import summarise
from trading.orders.models import Account, RiskLimits
from trading.orders.requests import EntryRequest, LegRequest
from trading.orders.risk import trade_limit

# Enough strikes on each side of the money to find any premium or delta worth trading, in
# four calls to Fyers.
_MOST_PRICED = 200


@dataclass(frozen=True, slots=True)
class Choice:
    leg: int  # position in the strategy
    option: LiveOption
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class Plan:
    spot: float
    days_to_expiry: int
    choices: tuple[Choice, ...]


def is_india(strategy: Strategy) -> bool:
    return strategy.underlying.market == Market.INDIA


def entry_time(strategy: Strategy, day: date) -> datetime:
    return datetime.combine(day, strategy.enter_at, IST)


def last_entry(strategy: Strategy, day: date) -> datetime:
    """The same, for strategies that wait for a signal until some time."""
    if strategy.signal is None:
        return entry_time(strategy, day)
    return datetime.combine(day, strategy.signal.until, IST)


def first_expiry(prices: LivePrices, strategy: Strategy, day: date) -> date:
    """That of the first leg, which is the one whose open interest a signal looks at."""
    return _expiry(prices, strategy, strategy.legs[0], entry_time(strategy, day))


def trades_on(strategy: Strategy, day: date) -> bool:
    return day.weekday() in strategy.weekdays and (not is_india(strategy) or is_trading_day(day))


def _expires_at(strategy: Strategy, expiry: date) -> datetime:
    minutes = rules.INDIA_EXPIRES if is_india(strategy) else rules.CRYPTO_EXPIRES
    return datetime.combine(expiry, time(minutes // 60, minutes % 60), IST)


def exit_time(strategy: Strategy, day: date, expires_at: datetime) -> datetime:
    """When an option opened by the trade of `day` is closed at the latest."""
    if strategy.hold_to_expiry:
        return expires_at
    last, left = day, strategy.exit_after_days
    while left:
        last += timedelta(days=1)
        left -= not is_india(strategy) or is_trading_day(last)
    return min(datetime.combine(last, strategy.exit_at, IST), expires_at)


def _expiry(prices: LivePrices, strategy: Strategy, leg: Leg, now: datetime) -> date:
    local = now.astimezone(IST)
    minute = local.hour * 60 + local.minute
    if not is_india(strategy):
        return rules.crypto_expiry(leg, local.date(), minute)
    first = rules.first_india_expiry(local.date(), minute)
    return rules.india_expiry(leg, prices.expiries(strategy.underlying, first))


def _monthly(prices: LivePrices, strategy: Strategy, now: datetime) -> list[date]:
    local = now.astimezone(IST)
    first = rules.first_india_expiry(local.date(), local.hour * 60 + local.minute)
    listed = prices.expiries(strategy.underlying, first)
    return rules.monthly(without_replaced(strategy.underlying, listed))


def cycle_expiry(
    prices: LivePrices,
    strategy: Strategy,
    now: datetime,
    began: date,
    last: date | None,
    ended: str | None,
) -> date | None:
    """The monthly expiry to open a trade for now, if it is time to.

    `last` is the expiry of the last trade, or None if there was none since the day it `began`,
    and `ended` is why that trade was closed.
    """
    assert strategy.cycle is not None
    today, upcoming = now.astimezone(IST).date(), _monthly(prices, strategy, now)
    if last is None:
        last = rules.cycle_start(
            strategy.cycle, upcoming, lambda expiry: rules.trading_days_until(began, expiry)
        )
    return rules.cycle_expiry(
        strategy.cycle,
        upcoming,
        lambda expiry: rules.trading_days_until(today, expiry),
        last,
        ended,
    )


def _closest(prices: LivePrices, strategy: Strategy, now: datetime) -> date:
    """To show what a monthly cycle would trade, on a day on which it would not."""
    assert strategy.cycle is not None
    today, wanted = now.astimezone(IST).date(), strategy.cycle.days_before
    found = _monthly(prices, strategy, now)
    if not found:
        raise Missing("No expiry was found")
    return min(found, key=lambda item: abs(rules.trading_days_until(today, item) - wanted))


def days_to_expiry(
    prices: LivePrices, strategy: Strategy, now: datetime, expiry: date | None = None
) -> int:
    today = now.astimezone(IST).date()
    expiry = expiry or _expiry(prices, strategy, strategy.legs[0], now)
    if is_india(strategy):
        return rules.trading_days_until(today, expiry)
    return (expiry - today).days


def choose(
    prices: LivePrices,
    strategy: Strategy,
    index: int,
    now: datetime,
    expiry: date | None = None,
) -> tuple[Choice, float]:
    """Pick the option for one leg, and return the underlying's price it was picked by."""
    leg = strategy.legs[index]
    expiry = expiry or _expiry(prices, strategy, leg, now)
    expires_at = _expires_at(strategy, expiry)
    chain = prices.chain(strategy.underlying, expiry)
    options = sorted(
        (
            option
            for option in chain.options
            if option.kind == leg.option and abs(option.strike / chain.spot - 1) <= rules.FURTHEST
        ),
        key=lambda option: option.strike,
    )
    if not options:
        raise Missing(f"No {leg.option} contracts were found for {expiry:%d %b %Y}")
    if leg.strike.by in ("premium", "delta"):
        chosen = _by_price(prices, strategy, leg, options, chain.spot, expires_at - now)
    else:
        chosen = options[rules.pick_strike(leg, [option.strike for option in options], chain.spot)]
    return Choice(index, chosen, expires_at), chain.spot


def _by_price(
    prices: LivePrices,
    strategy: Strategy,
    leg: Leg,
    options: list[LiveOption],
    spot: float,
    left: timedelta,
) -> LiveOption:
    near = sorted(options, key=lambda option: abs(option.strike - spot))[:_MOST_PRICED]
    known = prices.prices(near)
    minutes = left.total_seconds() / 60
    found: list[tuple[float, LiveOption]] = []
    for option in near:
        value: float | None = known.get(option.symbol)
        if value is not None and leg.strike.by == "delta":
            value = pricing.delta(value, spot, option.strike, minutes, call=leg.option == "CE")
        if value is not None:
            found.append((abs(value - leg.strike.value), option))
    if not found:
        raise Missing(f"No {leg.option} price was found")
    off, chosen = min(found, key=lambda item: item[0])
    if rules.is_other_delta(strategy, leg, leg.strike.value + off):
        raise Missing(f"No {leg.option} has a delta near {leg.strike.value:g}")
    return chosen


def make_plan(
    prices: LivePrices, strategy: Strategy, now: datetime, expiry: date | None = None
) -> Plan:
    """Choose every leg. Raises Missing or NoPrices if that is not possible now."""
    if strategy.cycle is not None and expiry is None:
        expiry = _closest(prices, strategy, now)
    picked = [choose(prices, strategy, index, now, expiry) for index in range(len(strategy.legs))]
    return Plan(
        spot=picked[0][1],
        days_to_expiry=days_to_expiry(prices, strategy, now, expiry),
        choices=tuple(choice for choice, _ in picked),
    )


class UnknownContract(Exception):
    """A contract that is newer than our contract list."""


def find_contracts(
    session: Session, strategy: Strategy, choices: Sequence[Choice], now: datetime
) -> dict[str, Contract]:
    symbols = {choice.option.symbol for choice in choices}
    broker = Broker.FYERS if is_india(strategy) else Broker.DELTA
    ids = dict(
        session.execute(
            select(BrokerSymbol.symbol, BrokerSymbol.instrument_id).where(
                BrokerSymbol.broker == broker, BrokerSymbol.symbol.in_(symbols)
            )
        )
        .tuples()
        .all()
    )
    if missing := symbols - ids.keys():
        raise UnknownContract(", ".join(sorted(missing)))
    known = contracts.load(session, ids.values(), now)
    return {symbol: known[instrument_id] for symbol, instrument_id in ids.items()}


def loss_limit(session: Session, account_id: int, wanted: Decimal, now: datetime) -> Decimal:
    """What a trade may lose: as wanted, or less once the account allows less.

    Without this, a limit equal to the account's would refuse every trade after its first loss.
    """
    account = session.get_one(Account, account_id)
    figures = summarise(session, account, now).account
    allowed, _ = trade_limit(figures, session.get_one(RiskLimits, account_id))
    # Prices move a little before the risk checks run, so it stays just below the limit.
    allowed = (allowed * Decimal("0.99")).quantize(Decimal("0.01"), ROUND_DOWN)
    return min(wanted, allowed) if allowed > 0 else wanted


def make_request(
    strategy: Strategy,
    choices: Sequence[Choice],
    known: dict[str, Contract],
    *,
    account_id: int,
    tag: str,
    name: str,
    max_loss: Decimal,
    on_incomplete: str = "unwind",
) -> EntryRequest:
    """Legs that picked the same contract become one order."""
    wanted: dict[str, Decimal] = {}
    sides: dict[str, str] = {}
    for choice in choices:
        leg, symbol = strategy.legs[choice.leg], choice.option.symbol
        if sides.setdefault(symbol, leg.side) != leg.side:
            raise Missing(f"Two legs would buy and sell the same option, {symbol}")
        wanted[symbol] = wanted.get(symbol, Decimal(0)) + leg.lots * known[symbol].lot
    return EntryRequest(
        account_id=account_id,
        legs=[
            LegRequest(known[symbol].id, sides[symbol], quantity)
            for symbol, quantity in wanted.items()
        ],
        strategy=tag,
        name=name,
        stop_loss=max_loss,
        on_incomplete=on_incomplete,
    )
