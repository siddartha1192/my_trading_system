"""What the open positions of one or more accounts could lose now."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from trading.core.config import IST
from trading.instruments.models import Market
from trading.orders import contracts
from trading.orders.ledger import Summary, is_old, summarise, unrealised
from trading.orders.models import Account, Position, RiskLimits, Trade
from trading.orders.payoff import Leg, has_naked_option
from trading.risk.exposure import (
    MOVES,
    VOLATILITY_CHANGES,
    Exposure,
    Greeks,
    Holding,
    ValueAtRisk,
    Worst,
    daily_moves,
    value_at_risk,
    worst,
)
from trading.risk.models import ExposureSnapshot, UnderlyingCloses
from trading.risk.options import Floats

_CONCENTRATED = 0.6
_NEAR_LIMIT = 0.8


@dataclass(slots=True)
class Held:
    """Open positions, ready to be measured."""

    holdings: list[Holding] = field(default_factory=list)
    legs: list[Leg] = field(default_factory=list)
    # Their last day is over, so they wait for the settlement price and can no longer move.
    expired: list[str] = field(default_factory=list)


def load(session: Session, account_ids: Sequence[int], now: datetime) -> Held:
    rows = (
        session.execute(
            select(Trade, Position)
            .join(Position, Position.trade_id == Trade.id)
            .where(Position.account_id.in_(account_ids), Position.quantity != 0)
            .order_by(Position.trade_id, Position.instrument_id)
        )
        .tuples()
        .all()
    )
    known = contracts.load(session, {position.instrument_id for _, position in rows}, now)
    held = Held()
    for trade, position in rows:
        contract = known[position.instrument_id]
        if contract.expires_at is not None and contract.expires_at <= now:
            held.expired.append(contract.key)
            continue
        price = position.average_price if position.mark is None else position.mark
        held.legs.append(Leg(contract, position.quantity, price))
        held.holdings.append(
            holding(
                contract,
                position.quantity,
                price,
                position.spot,
                position.mark_at or now,
                account_id=trade.account_id,
                trade_id=trade.id,
                trade=trade.name,
                multiplier=position.multiplier,
                unrealised=float(unrealised(position)),
                is_old=is_old(position, contract, now),
            )
        )
    return held


def holding(
    contract: contracts.Contract,
    quantity: Decimal,
    price: Decimal,
    spot: Decimal | None,
    at: datetime,
    *,
    account_id: int = 0,
    trade_id: int = 0,
    trade: str = "",
    multiplier: Decimal | None = None,
    unrealised: float = 0.0,
    is_old: bool = False,
) -> Holding:
    return Holding(
        account_id=account_id,
        trade_id=trade_id,
        trade=trade,
        key=contract.key,
        market=contract.market,
        kind=contract.kind,
        underlying=contract.underlying,
        expiry=contract.expiry,
        expires_at=contract.expires_at,
        strike=float(contract.strike) if contract.strike is not None else None,
        option_type=contract.option_type,
        quantity=float(quantity),
        multiplier=float(contract.multiplier if multiplier is None else multiplier),
        price=float(price),
        spot=float(spot) if spot else None,
        priced_at=at,
        unrealised=unrealised,
        is_old=is_old,
    )


def past_moves(session: Session, held: Sequence[Holding]) -> dict[str, dict[date, float]]:
    """Daily moves by underlying. All holdings are from one market."""
    if not held:
        return {}
    rows = session.scalars(
        select(UnderlyingCloses).where(
            UnderlyingCloses.market == held[0].market,
            UnderlyingCloses.underlying.in_({item.underlying for item in held}),
        )
    )
    return {row.underlying: daily_moves(row.days, row.closes) for row in rows}


def live(session: Session, accounts: Sequence[Account], now: datetime) -> dict[str, Any]:
    """The full report. The accounts share one market, and so one currency."""
    held = load(session, [account.id for account in accounts], now)
    exposure = Exposure(held.holdings)
    greeks, grid = exposure.greeks(), exposure.grid()
    total = grid.sum(axis=2)
    lowest = worst(total)
    risk = value_at_risk(exposure, past_moves(session, exposure.holdings))
    summaries = [summarise(session, account, now) for account in accounts]
    equity = float(sum(summary.account.equity for summary in summaries))
    names = list(dict.fromkeys(item.underlying for item in exposure.holdings))
    underlyings = sorted(
        (_underlying(exposure, greeks, grid, name) for name in names),
        key=lambda row: row["worst"]["result"],
    )
    limits = [
        row
        for account, summary in zip(accounts, summaries, strict=True)
        for row in _limits(session, account, summary)
    ]
    report = {
        "at": now,
        "currency": accounts[0].currency,
        "equity": equity,
        "day_pnl": float(sum(summary.account.day_pnl for summary in summaries)),
        "unrealised": float(sum(summary.account.unrealised for summary in summaries)),
        "margin": float(sum(summary.account.margin for summary in summaries)),
        "positions": len(held.holdings),
        "moves": list(MOVES),
        "volatility_changes": list(VOLATILITY_CHANGES),
        "grid": total.tolist(),
        "worst": _worst(lowest),
        "value_at_risk": risk if isinstance(risk, ValueAtRisk) else None,
        "no_value_at_risk": risk if isinstance(risk, str) else None,
        **_greeks(greeks, np.ones(len(exposure), dtype=bool)),
        "gross": float(exposure.gross.sum()),
        "underlyings": underlyings,
        "accounts": [
            _account(exposure, grid, account, summary)
            for account, summary in zip(accounts, summaries, strict=True)
        ],
        "expiries": _expiries(exposure, greeks, now),
        "holdings": _holdings(exposure, greeks),
        "limits": limits,
        "stops": _stops(session, accounts),
    }
    report["warnings"] = _warnings(report, held, exposure, accounts, now)
    return report


def _worst(found: Worst) -> dict[str, Any]:
    return {
        "result": found.result,
        "move": found.move,
        "volatility_change": found.volatility_change,
    }


def _greeks(greeks: Greeks, chosen: Any) -> dict[str, float]:
    return {
        "delta": float(greeks.delta[chosen].sum()),
        "gamma": float(greeks.gamma[chosen].sum()),
        "theta": float(greeks.theta[chosen].sum()),
        "vega": float(greeks.vega[chosen].sum()),
    }


def _underlying(exposure: Exposure, greeks: Greeks, grid: Floats, name: str) -> dict[str, Any]:
    chosen = np.array([item.underlying == name for item in exposure.holdings])
    own = grid[:, :, chosen].sum(axis=2)
    price = next(
        (item.spot for item in exposure.holdings if item.underlying == name and item.spot), None
    )
    return {
        "name": name,
        "price": price,
        "grid": own.tolist(),
        "worst": _worst(worst(own)),
        "gross": float(exposure.gross[chosen].sum()),
        "unrealised": sum(item.unrealised for item in exposure.holdings if item.underlying == name),
        **_greeks(greeks, chosen),
    }


def _account(
    exposure: Exposure, grid: Floats, account: Account, summary: Summary
) -> dict[str, Any]:
    chosen = np.array([item.account_id == account.id for item in exposure.holdings], dtype=bool)
    figures = summary.account
    return {
        "name": account.name,
        "kind": account.kind,
        "equity": float(figures.equity),
        "day_pnl": float(figures.day_pnl),
        "margin": float(figures.margin),
        "broker_funds": None if account.broker_funds is None else float(account.broker_funds),
        "worst": _worst(worst(grid[:, :, chosen].sum(axis=2))),
    }


def _expiries(exposure: Exposure, greeks: Greeks, now: datetime) -> list[dict[str, Any]]:
    today = now.astimezone(IST).date()
    rows = []
    for name, expiry in sorted(
        {(item.underlying, item.expiry) for item in exposure.holdings if item.expiry},
        key=lambda pair: (pair[1], pair[0]),
    ):
        chosen = np.array(
            [(item.underlying, item.expiry) == (name, expiry) for item in exposure.holdings]
        )
        rows.append(
            {
                "underlying": name,
                "expiry": expiry,
                "days": (expiry - today).days,
                "gross": float(exposure.gross[chosen].sum()),
                **_greeks(greeks, chosen),
            }
        )
    return rows


def _holdings(exposure: Exposure, greeks: Greeks) -> list[dict[str, Any]]:
    return [
        {
            "account_id": item.account_id,
            "trade_id": item.trade_id,
            "trade": item.trade,
            "instrument": item.key,
            "quantity": item.quantity,
            "price": item.price,
            "volatility": float(exposure.volatility[n])
            if item.is_option and exposure.is_implied[n]
            else None,
            "delta": float(greeks.delta[n]),
            "gamma": float(greeks.gamma[n]),
            "theta": float(greeks.theta[n]),
            "vega": float(greeks.vega[n]),
        }
        for n, item in enumerate(exposure.holdings)
    ]


def _limits(session: Session, account: Account, summary: Summary) -> list[dict[str, Any]]:
    """How much of each limit is used. The limits themselves are enforced elsewhere."""
    limits, figures = session.get_one(RiskLimits, account.id), summary.account
    equity = max(figures.equity, Decimal(0))
    rows = [
        ("Loss today", max(-figures.day_pnl, Decimal(0)), equity * limits.day_loss_pct / 100, ""),
        ("Margin", figures.margin, equity * limits.margin_used_pct / 100, ""),
        ("Drawdown", figures.drawdown_pct, limits.drawdown_stop_pct, "percent"),
        *(
            (
                f"Loss today, {name}",
                max(-strategy.day_pnl, Decimal(0)),
                equity * limits.strategy_day_loss_pct / 100,
                "",
            )
            for name, strategy in summary.strategies.items()
            if strategy.day_pnl < 0
        ),
    ]
    return [
        {
            "account_id": account.id,
            "account": account.name,
            "name": name,
            "used": float(used),
            "limit": float(limit),
            "is_percent": unit == "percent",
            "share": float(used / limit) if limit > 0 else (1.0 if used > 0 else 0.0),
        }
        for name, used, limit, unit in rows
    ]


def _stops(session: Session, accounts: Sequence[Account]) -> dict[str, Any]:
    """What it would cost if every stop loss were reached and worked exactly."""
    trades = session.scalars(
        select(Trade).where(
            Trade.account_id.in_([account.id for account in accounts]),
            Trade.closed_at.is_(None),
            Trade.id.in_(select(Position.trade_id).where(Position.quantity != 0)),
        )
    ).all()
    return {
        "total": float(sum((t.stop_loss for t in trades if t.stop_loss is not None), Decimal(0))),
        "trades": len(trades),
        "without": [t.name for t in trades if t.stop_loss is None],
    }


def _money(value: float, currency: str) -> str:
    return f"{abs(value):,.0f} {currency}"


def _warnings(
    report: dict[str, Any],
    held: Held,
    exposure: Exposure,
    accounts: Sequence[Account],
    now: datetime,
) -> list[str]:
    found, currency = [], report["currency"]
    if old := sorted({item.key for item in held.holdings if item.is_old}):
        found.append(f"These prices are old, so their risk may be wrong: {', '.join(old[:5])}.")
    if exposure.unknown:
        keys = ", ".join(sorted({item.key for item in exposure.unknown})[:5])
        found.append(f"The price of the underlying is missing, so this report leaves out {keys}.")
    if held.expired:
        keys = ", ".join(sorted(set(held.expired))[:5])
        found.append(f"Expired and waiting for its settlement price: {keys}.")
    guessed = [
        item.key
        for item, implied in zip(exposure.holdings, exposure.is_implied, strict=True)
        if not implied
    ]
    if guessed:
        keys = ", ".join(sorted(set(guessed))[:5])
        found.append(f"The price of {keys} implies no volatility, so a usual one is assumed.")
    # Cover only counts within one account.
    for account in accounts:
        own = [
            leg
            for leg, item in zip(held.legs, held.holdings, strict=True)
            if item.account_id == account.id
        ]
        if has_naked_option(own):
            found.append(f"{account.name} has sold options without bought ones to cover them.")
    loss, equity = -report["worst"]["result"], report["equity"]
    day_limit = sum(row["limit"] for row in report["limits"] if row["name"] == "Loss today")
    if loss > day_limit > 0:
        found.append(
            f"A market move of up to 5% could lose {_money(loss, currency)},"
            f" {loss / equity:.0%} of the capital. A daily loss limit cannot stop a sudden gap."
        )
    rows = report["underlyings"]
    alone = sum(-row["worst"]["result"] for row in rows)
    if len(rows) > 1 and alone > 0 and -rows[0]["worst"]["result"] > _CONCENTRATED * alone:
        share = -rows[0]["worst"]["result"] / alone
        found.append(f"{rows[0]['name']} carries {share:.0%} of the possible loss.")
    today = now.astimezone(IST).date()
    if ending := sorted({item.key for item in held.holdings if item.expiry == today}):
        found.append(f"Expires today, so its value can change quickly: {', '.join(ending[:5])}.")
    if names := report["stops"]["without"]:
        found.append(f"No stop loss: {', '.join(names[:5])}.")
    for row in report["limits"]:
        if row["share"] >= _NEAR_LIMIT:
            reached = "has reached" if row["share"] >= 1 else "is close to"
            found.append(f"{row['account']}: {row['name'].lower()} {reached} its limit.")
    return found


def effect(
    session: Session,
    account: Account,
    legs: Sequence[tuple[contracts.Contract, Decimal, Decimal]],
    spots: dict[int, Decimal | None],
    now: datetime,
) -> tuple[Worst, Worst] | None:
    """The worst result for a move of up to 5%, before and after new legs are added."""
    held = load(session, [account.id], now)
    added = [
        holding(contract, quantity, price, spots.get(contract.id), now)
        for contract, quantity, price in legs
    ]
    before, after = Exposure(held.holdings), Exposure([*held.holdings, *added])
    if after.unknown:
        return None
    return worst(before.grid().sum(axis=2)), worst(after.grid().sum(axis=2))


def save_exposure(session: Session, account_id: int, at: datetime, now: datetime) -> None:
    """Keep the main figures of an account that holds something. The caller commits."""
    held = load(session, [account_id], now)
    if not held.holdings:
        return
    exposure = Exposure(held.holdings)
    risk = value_at_risk(exposure, past_moves(session, exposure.holdings))
    figures = _greeks(exposure.greeks(), np.ones(len(exposure), dtype=bool))
    figures["gross"] = float(exposure.gross.sum())
    figures["worst"] = worst(exposure.grid().sum(axis=2)).result
    session.merge(
        ExposureSnapshot(
            account_id=account_id,
            at=at,
            **{name: _exact(value) for name, value in figures.items()},
            loss_99=_exact(risk.loss_99) if isinstance(risk, ValueAtRisk) else None,
        )
    )


def _exact(value: float) -> Decimal:
    return Decimal(str(round(value, 8)))


def by_market(accounts: Sequence[Account]) -> dict[str, list[Account]]:
    """Accounts that can be added up: the same market, and all or none with real money."""
    groups: dict[str, list[Account]] = defaultdict(list)
    for account in accounts:
        groups[f"{Market(account.market)}-{'real' if account.is_live else 'practice'}"].append(
            account
        )
    return dict(groups)
