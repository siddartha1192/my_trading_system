"""The gate every new trade passes, wherever it came from.

Closing a trade does not come through here: it lowers risk, so no limit may block it.
"""

import contextlib
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from trading.core.config import IST
from trading.instruments.models import Kind, Market
from trading.orders import contracts, intraday
from trading.orders.broker import Book, BrokerDown, NoPrice, Terms, Venue
from trading.orders.contracts import INDICES, Contract
from trading.orders.ledger import Figures, summarise
from trading.orders.models import (
    Account,
    AccountProblem,
    OrderGroup,
    Position,
    Purpose,
    RiskLimits,
    Trade,
)
from trading.orders.payoff import Leg, has_naked_option, worst_loss
from trading.orders.requests import EntryRequest, active_halts, halt_for
from trading.orders.stops import rounded_down

MAX_BOOK_AGE = timedelta(seconds=30)
_WIDE_SPREAD_PCT = Decimal(10)
# Rough shares of contract value to set aside where a loss has no fixed limit. Real brokers
# work this out in more detail, and their own figure is used once orders go to them.
# The least that SEBI allows for intraday shares. Brokers ask for more on some of them.
_INTRADAY_SHARES = Decimal("0.20")
MARGIN_RATES = {"crypto": Decimal("0.10"), "index": Decimal("0.15"), "share": Decimal("0.25")}


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    result: str  # ok, warn, fail
    detail: str


@dataclass(slots=True)
class Assessment:
    checks: list[Check] = field(default_factory=list)
    prices: dict[int, Decimal] = field(default_factory=dict)
    margin: Decimal | None = None
    risk: Decimal | None = None
    worst: Decimal | None = None

    def add(self, name: str, ok: bool, detail: str) -> None:
        self.checks.append(Check(name, "ok" if ok else "fail", detail))

    @property
    def failures(self) -> list[Check]:
        return [check for check in self.checks if check.result == "fail"]


def assess(
    session: Session,
    account: Account,
    request: EntryRequest,
    venue: Venue,
    now: datetime,
    adds_to: Trade | None = None,
) -> Assessment:
    """Run every check, so that the user sees all the reasons at once.

    What is added to an open trade is judged together with what that trade holds.
    """
    result = Assessment()
    limits = session.get_one(RiskLimits, account.id)
    _check_account(session, account, request, limits, now, result)

    known = contracts.load(session, (leg.instrument_id for leg in request.legs), now)
    legs: list[Leg] = []
    for wanted in request.legs:
        contract = known.get(wanted.instrument_id)
        if contract is None or contract.market != account.market:
            result.add("Contract", False, "This account cannot trade it")
            continue
        if problem := contract.blocked or contract.closed_reason(now):
            result.add("Contract", False, f"{contract.key}: {problem}")
            continue
        try:
            terms, book = venue.terms(contract), venue.book(contract)
        except (NoPrice, BrokerDown) as exc:
            result.add("Price", False, f"{contract.key}: {exc}")
            continue
        # A testnet can use other sizes than the live exchange our contract list describes.
        contract = replace(
            contract,
            tick=terms.tick,
            multiplier=terms.multiplier,
            is_intraday=request.is_intraday,
        )
        signed = wanted.quantity if wanted.side == "buy" else -wanted.quantity
        _check_leg(session, account, contract, terms, signed, limits, result)
        if contract.is_near_delivery(now):
            detail = f"{contract.key} ends in delivery of the shares today. Choose a later expiry"
            result.add("Contract", False, detail)
        price = _check_price(
            contract, terms, book, wanted.side, wanted.limit_price, limits, now, result
        )
        if price is not None:
            result.prices[contract.id] = price
            legs.append(Leg(contract, signed, price))
    if request.is_intraday:
        _check_intraday(account, [known[number] for number in known], now, result)
    if len(legs) == len(request.legs):
        quoted = None
        if not result.failures:
            with contextlib.suppress(BrokerDown):  # then our own estimate has to do
                quoted = venue.margin([(leg.contract, leg.quantity) for leg in legs])
        _check_money(session, account, request, limits, legs, now, result, adds_to, quoted)
    return result


def _check_intraday(
    account: Account, held: Sequence[Contract], now: datetime, result: Assessment
) -> None:
    if not all(intraday.is_offered(contract) for contract in held):
        result.add("Intraday", False, "Only shares, futures and options in India can be intraday")
    elif (ours := intraday.closes_at(account.kind, held)) is not None:
        broker = min(intraday.broker_closes_at(account.kind, contract) for contract in held)
        detail = f"Closed by this system at {ours:%H:%M}, before the broker does it"
        if account.is_live:
            detail += f" at {broker:%H:%M} for a fee"
        is_late = now.astimezone(IST).time() >= ours
        if is_late:
            detail = f"Too late for today. Intraday trades are closed from {ours:%H:%M}"
        result.add("Intraday", not is_late, detail)


def _check_account(
    session: Session,
    account: Account,
    request: EntryRequest,
    limits: RiskLimits,
    now: datetime,
    result: Assessment,
) -> None:
    halt = halt_for(active_halts(session, account.id, now), request.strategy)
    result.add(
        "Kill switch", halt is None, f"On: {halt.reason}" if halt is not None else "Not in use"
    )
    problems = session.scalars(
        select(AccountProblem.message).where(AccountProblem.account_id == account.id)
    ).all()
    ready = account.is_active and not problems
    detail = "; ".join(problems) or ("Ready" if ready else "Switched off")
    if ready and account.is_live and account.matched_at is None:
        ready, detail = False, "Its positions have not been compared with the broker's yet"
    result.add("Account", ready, detail)
    recent = (
        session.scalar(
            select(func.count()).where(
                OrderGroup.account_id == account.id,
                OrderGroup.purpose == Purpose.ENTRY,
                OrderGroup.started_at > now - timedelta(minutes=1),
            )
        )
        or 0
    )
    result.add(
        "Order rate",
        recent < limits.max_entries_per_minute,
        f"{recent} new trades in the last minute, limit {limits.max_entries_per_minute}",
    )


def _check_leg(
    session: Session,
    account: Account,
    contract: Contract,
    terms: Terms,
    signed: Decimal,
    limits: RiskLimits,
    result: Assessment,
) -> None:
    if terms.blocked:
        result.add("Contract", False, f"{contract.key}: {terms.blocked}")
    if signed % terms.lot != 0:
        result.add("Quantity", False, f"{contract.key} trades in lots of {terms.lot.normalize():f}")
    lots = abs(signed) / terms.lot
    if contract.kind != Kind.EQUITY and limits.max_lots is not None and lots > limits.max_lots:
        detail = f"{contract.key}: {lots:.0f} lots, limit {limits.max_lots}"
        result.add("Lots per order", False, detail)
    if contract.kind == Kind.EQUITY and signed < 0:
        result.add("Contract", False, "Shares cannot be sold before they are bought")
    if terms.max_position is not None:
        held = session.scalar(
            select(func.coalesce(func.sum(Position.quantity), 0)).where(
                Position.account_id == account.id, Position.instrument_id == contract.id
            )
        ) or Decimal(0)
        if abs(held + signed) > terms.max_position:
            result.add("Quantity", False, f"{contract.key}: above the exchange's position limit")


def _check_price(
    contract: Contract,
    terms: Terms,
    book: Book,
    side: str,
    limit_price: Decimal | None,
    limits: RiskLimits,
    now: datetime,
    result: Assessment,
) -> Decimal | None:
    """Return the price the leg should trade at, if it can be judged."""
    touch = book.touch(side)
    if now - book.at > MAX_BOOK_AGE:
        result.add("Price", False, f"{contract.key}: the last price is too old")
        return None
    if touch is None:
        missing = "selling" if side == "buy" else "buying"
        result.add("Price", False, f"{contract.key}: nobody is {missing}")
        return None
    price = touch
    if limit_price is not None:
        price = limit_price
        beyond = (limit_price - touch) * (1 if side == "buy" else -1) * 100 / touch
        if beyond > limits.max_slippage_pct:
            result.add("Price", False, f"{contract.key}: far past the market price of {touch}")
        if limit_price % terms.tick != 0:
            step = f"{terms.tick.normalize():f}"
            result.add("Price", False, f"{contract.key} moves in steps of {step}")
    low, high = terms.lowest_price, terms.highest_price
    if (low is not None and price < low) or (high is not None and price > high):
        result.add("Price", False, f"{contract.key}: outside today's price limits")
    bid, ask, middle = book.touch("sell"), book.touch("buy"), book.middle
    if bid is not None and ask is not None and middle:
        spread = (ask - bid) * 100 / middle
        if limit_price is None and spread > _WIDE_SPREAD_PCT:
            detail = f"{contract.key}: buyers and sellers are {spread:.0f}% apart"
            result.checks.append(Check("Price", "warn", detail))
    return price


def estimate_margin(legs: Sequence[Leg], worst: Decimal | None) -> Decimal:
    margin = Decimal(0)
    for leg in legs:
        contract = leg.contract
        value = abs(leg.size) * leg.price
        if contract.kind == Kind.EQUITY and contract.is_intraday:
            margin += value * _INTRADAY_SHARES
            continue
        if contract.kind == Kind.EQUITY or (contract.is_option and leg.size > 0):
            margin += value
            continue
        if contract.market == Market.CRYPTO:
            rate = MARGIN_RATES["crypto"]
        else:
            rate = MARGIN_RATES["index" if contract.underlying in INDICES else "share"]
        # A sold option carries the risk of the whole contract, not only of its premium.
        margin += rate * (abs(leg.size) * contract.strike if contract.strike else value)
    return margin if worst is None else min(margin, worst)


def _check_stop_order(
    request: EntryRequest, legs: Sequence[Leg], account: Account, result: Assessment
) -> Decimal | None:
    """Return what is lost if every stop order sells at its price."""
    if not request.has_stop_order:
        return None
    lost = Decimal(0)
    for leg in legs:
        contract, price = leg.contract, leg.price
        if request.stop_order_price is not None:
            stop = request.stop_order_price
        else:
            stop = price * (1 - (request.stop_order_pct or Decimal(0)) / 100)
        stop = max(rounded_down(stop, contract.tick), contract.tick)
        if stop >= price:
            detail = f"{contract.key}: {stop.normalize():f} is not below the price of {price:.8g}"
            result.add("Stop order", False, detail)
            continue
        lost += (price - stop) * leg.size
        detail = f"{contract.key}: sells when it falls to about {stop.normalize():f}"
        if contract.max_order is not None and leg.quantity > contract.max_order:
            # The rest is sold by the risk monitor once the price is there.
            detail += (
                f". The broker takes at most {contract.max_order.normalize():f} per order, so"
                " this system has to sell the rest and must be running"
            )
            result.checks.append(Check("Stop order", "warn", detail))
        elif contract.kind == Kind.EQUITY and account.is_live and not contract.is_intraday:
            detail += (
                ". From the next day on, your broker only sells delivery shares if you have"
                " DDPI, or have authorised them that day with your TPIN"
            )
            result.checks.append(Check("Stop order", "warn", detail))
        else:
            result.add("Stop order", True, detail)
    return lost


def _already_in(session: Session, trade: Trade, now: datetime) -> tuple[list[Leg], Decimal]:
    """Return what a trade holds, and its profit from what it has closed."""
    positions = session.scalars(select(Position).where(Position.trade_id == trade.id)).all()
    known = contracts.load(session, (item.instrument_id for item in positions), now)
    legs = [
        Leg(
            replace(
                known[item.instrument_id],
                multiplier=item.multiplier,
                is_intraday=trade.is_intraday,
            ),
            item.quantity,
            item.average_price,
        )
        for item in positions
        if item.quantity
    ]
    return legs, sum((item.realised - item.fees for item in positions), Decimal(0))


def trade_limit(figures: Figures, limits: RiskLimits) -> tuple[Decimal, bool]:
    """The most one new trade may lose now, and whether a deep fall has halved it."""
    allowed = figures.equity * limits.risk_per_trade_pct / 100
    halved = figures.drawdown_pct >= limits.drawdown_halve_pct
    return allowed / 2 if halved else allowed, halved


def _check_money(
    session: Session,
    account: Account,
    request: EntryRequest,
    limits: RiskLimits,
    legs: Sequence[Leg],
    now: datetime,
    result: Assessment,
    adds_to: Trade | None,
    quoted: Decimal | None,
) -> None:
    summary = summarise(session, account, now)
    figures = summary.account
    money = account.currency
    equity = figures.equity
    if equity <= 0:
        result.add("Capital", False, "This account has nothing left to trade with")
        return

    booked = Decimal(0)
    if adds_to is not None:
        held, booked = _already_in(session, adds_to, now)
        legs = [*legs, *held]
    if has_naked_option(legs):
        result.add(
            "Sold options",
            limits.allow_naked_options,
            "Sells an option without buying one to cover it",
        )

    worst = worst_loss(legs)
    result.worst = None if worst is None else max(worst - booked, Decimal(0))
    stop_order = _check_stop_order(request, legs, account, result) if adds_to is None else None
    candidates = [
        loss for loss in (result.worst, request.stop_loss, stop_order) if loss is not None
    ]
    allowed, halved = trade_limit(figures, limits)
    if adds_to is not None and adds_to.risk is not None:
        # Its first loss lowers the capital a little, but the whole trade was approved.
        allowed = max(allowed, adds_to.risk)
    because = f", halved because the account is down {figures.drawdown_pct:.1f}%" if halved else ""
    if not candidates:
        result.add("Risk", False, "Its loss has no limit, so it needs a stop loss")
    else:
        result.risk = min(candidates)
        result.add(
            "Risk",
            result.risk <= allowed,
            f"Could lose {result.risk:,.2f} {money}, limit {allowed:,.2f}{because}",
        )

    before = adds_to.margin if adds_to is not None else Decimal(0)
    # A broker's figure is for the new legs alone, given everything held already.
    result.margin = estimate_margin(legs, worst) if quoted is None else before + quoted
    used = figures.margin + result.margin - before
    ceiling = equity * limits.margin_used_pct / 100
    result.add("Margin", used <= ceiling, f"Would use {used:,.2f} {money}, limit {ceiling:,.2f}")
    if account.broker_funds is not None:
        needed = result.margin if quoted is None else quoted
        about = "about " if quoted is None else ""
        result.add(
            "Broker funds",
            needed <= account.broker_funds,
            f"Needs {about}{needed:,.2f}, {account.broker_funds:,.2f} free",
        )

    day_limit = equity * limits.day_loss_pct / 100
    result.add(
        "Loss today",
        -figures.day_pnl < day_limit,
        f"Today {figures.day_pnl:+,.2f} {money}, stops at {-day_limit:,.2f}",
    )
    strategy = summary.strategies.get(request.strategy)
    if strategy is not None:
        strategy_limit = equity * limits.strategy_day_loss_pct / 100
        result.add(
            "Strategy loss today",
            -strategy.day_pnl < strategy_limit,
            f"Today {strategy.day_pnl:+,.2f} {money}, stops at {-strategy_limit:,.2f}",
        )
    result.add(
        "Drawdown",
        figures.drawdown_pct < limits.drawdown_stop_pct,
        f"Down {figures.drawdown_pct:.1f}% from the peak, stops at {limits.drawdown_stop_pct:.0f}%",
    )
