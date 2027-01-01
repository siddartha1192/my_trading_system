"""Turns the trades of a test into numbers a person can judge."""

from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from datetime import date
from itertools import pairwise
from math import sqrt
from typing import Any

import numpy as np

from trading.backtest.definition import Period, Strategy
from trading.backtest.engine import Outcome, Trade
from trading.backtest.history import day_of, from_minute
from trading.instruments.models import Market

_SHUFFLES = 2000
_FEW_TRADES = 30
_SKIPPED_LISTED = 200


def build(outcome: Outcome, strategy: Strategy, period: Period) -> dict[str, Any]:
    trades = outcome.trades
    nets = [trade.net for trade in trades]
    curve = _curve(trades, period.capital)
    drawdown = _drawdown(curve, period.capital)
    report: dict[str, Any] = {
        "currency": strategy.underlying.currency,
        "capital": period.capital,
        "summary": _summary(outcome, strategy, period, drawdown),
        "curve": curve,
        "drawdown": drawdown,
        "months": _months(trades),
        "weekdays": _groups(trades, lambda trade: trade.day.weekday()),
        "days_to_expiry": _groups(trades, lambda trade: trade.days_to_expiry),
        "reasons": _groups(trades, lambda trade: trade.reason, by_count=True),
        "halves": _halves(outcome),
        "chance": _chance(nets, period.capital),
        "days": outcome.days,
        "quiet": outcome.quiet,
        "requests": outcome.requests,
        "skipped": [
            {"day": item.day.isoformat(), "reason": item.reason}
            for item in outcome.skipped[:_SKIPPED_LISTED]
        ],
        "skipped_count": len(outcome.skipped),
    }
    report["warnings"] = _warnings(outcome, period, report)
    return report


def summary_only(outcome: Outcome, strategy: Strategy, period: Period) -> dict[str, Any]:
    """The headline numbers, for comparing many tests."""
    drawdown = _drawdown(_curve(outcome.trades, period.capital), period.capital)
    return _summary(outcome, strategy, period, drawdown)


def _summary(
    outcome: Outcome, strategy: Strategy, period: Period, drawdown: dict[str, Any]
) -> dict[str, Any]:
    trades = outcome.trades
    nets = np.array([trade.net for trade in trades])
    wins, losses = nets[nets > 0], nets[nets < 0]
    net, slippage = float(nets.sum()), sum(trade.slippage for trade in trades)
    days = _daily(trades, outcome.calendar, period.capital)
    span = (outcome.calendar[-1] - outcome.calendar[0]).days + 1 if outcome.calendar else 0
    # Lots are fixed and profits are not reinvested, so returns add up rather than compound.
    # A shorter test says too little about a year to be scaled up to one.
    yearly = net / span * 365.25 if span >= 90 else None
    a_year = sqrt(365 if strategy.underlying.market == Market.CRYPTO else 252)
    spread, falls = float(days.std()), float(np.sqrt(np.mean(np.minimum(days, 0) ** 2)))
    margin = max((trade.margin for trade in trades), default=0.0)
    return {
        "trades": len(trades),
        "net": net,
        "gross": sum(trade.gross for trade in trades),
        "fees": sum(trade.fees for trade in trades),
        "slippage": slippage,
        "net_if_slippage_doubled": net - slippage,
        "return_pct": net / period.capital * 100,
        "yearly_pct": yearly / period.capital * 100 if yearly is not None else None,
        "yearly_on_margin_pct": yearly / margin * 100 if yearly is not None and margin else None,
        "highest_margin": margin,
        "win_rate": len(wins) / len(trades) * 100 if trades else None,
        "average": float(nets.mean()) if trades else None,
        "average_win": float(wins.mean()) if len(wins) else None,
        "average_loss": float(losses.mean()) if len(losses) else None,
        "best": float(nets.max()) if trades else None,
        "worst": float(nets.min()) if trades else None,
        "profit_factor": float(wins.sum() / -losses.sum()) if len(losses) else None,
        "losing_streak": _losing_streak(nets.tolist()),
        "max_drawdown": drawdown["amount"],
        "max_drawdown_pct": drawdown["percent"],
        "sharpe": float(days.mean()) / spread * a_year if spread else None,
        "sortino": float(days.mean()) / falls * a_year if falls else None,
        "calmar": (
            yearly / drawdown["amount"] if yearly is not None and drawdown["amount"] else None
        ),
    }


def _daily(trades: Sequence[Trade], calendar: Sequence[date], capital: float) -> Any:
    """Return on capital of every market day, with zero for days without a result."""
    results: dict[date, float] = dict.fromkeys(calendar, 0.0)
    for trade in trades:
        day = day_of(trade.exited_at)
        results[day] = results.get(day, 0.0) + trade.net
    return np.array(list(results.values()) or [0.0]) / capital


def _curve(trades: Sequence[Trade], capital: float) -> list[dict[str, Any]]:
    """Money after each trade, and the lowest it reached while that trade was open."""
    money, curve = capital, []
    for trade in trades:
        low = money + trade.worst
        money += trade.net
        at = from_minute(trade.exited_at).isoformat()
        curve.append({"at": at, "money": money, "low": low})
    return curve


def _drawdown(curve: list[dict[str, Any]], capital: float) -> dict[str, Any]:
    """The deepest fall from a high, counting the lows inside trades."""
    peak, since = capital, None
    deepest: dict[str, Any] = {
        "amount": 0.0, "percent": 0.0, "from": None, "to": None, "recovered": None,
    }  # fmt: skip
    for point in curve:
        fall = peak - min(point["low"], point["money"])
        if fall > deepest["amount"]:
            deepest = {
                "amount": fall,
                "percent": fall / peak * 100 if peak > 0 else 100.0,
                "from": since,
                "to": point["at"],
                "recovered": None,
            }
        if point["money"] >= peak:
            if deepest["to"] is not None and deepest["recovered"] is None:
                deepest["recovered"] = point["at"]
            peak, since = point["money"], point["at"]
    return deepest


def _losing_streak(nets: Sequence[float]) -> int:
    longest = current = 0
    for net in nets:
        current = current + 1 if net < 0 else 0
        longest = max(longest, current)
    return longest


def _months(trades: Sequence[Trade]) -> list[dict[str, Any]]:
    months: dict[tuple[int, int], float] = defaultdict(float)
    for trade in trades:
        day = day_of(trade.exited_at)
        months[(day.year, day.month)] += trade.net
    return [{"year": year, "month": month, "net": net} for (year, month), net in months.items()]


def _groups(
    trades: Sequence[Trade], key: Callable[[Trade], Any], *, by_count: bool = False
) -> list[dict[str, Any]]:
    groups: dict[Any, list[float]] = defaultdict(list)
    for trade in trades:
        groups[key(trade)].append(trade.net)
    names = sorted(groups, key=lambda name: -len(groups[name]) if by_count else name)
    return [
        {
            "name": name,
            "trades": len(groups[name]),
            "net": sum(groups[name]),
            "average": sum(groups[name]) / len(groups[name]),
            "win_rate": sum(net > 0 for net in groups[name]) / len(groups[name]) * 100,
        }
        for name in names
    ]


def _halves(outcome: Outcome) -> list[dict[str, Any]]:
    """The first 70% of the days against the rest. A real edge shows in both."""
    if len(outcome.calendar) < 10 or not outcome.trades:
        return []
    split = outcome.calendar[int(len(outcome.calendar) * 0.7)]
    parts = []
    for first, last, chosen in (
        (outcome.calendar[0], split, [t for t in outcome.trades if t.day < split]),
        (split, outcome.calendar[-1], [t for t in outcome.trades if t.day >= split]),
    ):
        nets = [trade.net for trade in chosen]
        parts.append(
            {
                "first_day": first.isoformat(),
                "last_day": last.isoformat(),
                "trades": len(nets),
                "net": sum(nets),
                "average": sum(nets) / len(nets) if nets else None,
                "win_rate": sum(net > 0 for net in nets) / len(nets) * 100 if nets else None,
            }
        )
    return parts


def _chance(nets: Sequence[float], capital: float) -> dict[str, Any] | None:
    """Draw the same number of trades again at random, many times.

    This shows how much of the result could be luck. It assumes that trades do not depend
    on each other, so a market that stays bad for weeks can do worse than this.
    """
    if len(nets) < 10:
        return None
    rng = np.random.default_rng(1)  # fixed, so that the same test gives the same report
    drawn = rng.choice(np.array(nets), size=(_SHUFFLES, len(nets)))
    money = capital + np.cumsum(drawn, axis=1)
    peaks = np.maximum(np.maximum.accumulate(money, axis=1), capital)
    falls = (peaks - money).max(axis=1)
    totals = money[:, -1] - capital
    return {
        "draws": _SHUFFLES,
        "net": [float(value) for value in np.percentile(totals, [5, 50, 95])],
        "drawdown": [float(value) for value in np.percentile(falls, [50, 95])],
        "lost_money_pct": float((totals < 0).mean() * 100),
    }


def _warnings(outcome: Outcome, period: Period, report: dict[str, Any]) -> list[str]:
    summary, warnings = report["summary"], []
    count, net = summary["trades"], summary["net"]
    if 0 < count < _FEW_TRADES:
        warnings.append(f"Only {count} trades. That is too few to tell skill from luck.")
    if any(point["low"] <= 0 for point in report["curve"]):
        warnings.append(
            "The capital would have been wiped out. Later trades could not have been placed."
        )
    if summary["highest_margin"] > period.capital:
        warnings.append(
            "The capital does not cover the estimated margin, so a broker would have refused"
            " some of these trades."
        )
    if net > 0 and summary["net_if_slippage_doubled"] <= 0:
        warnings.append("The profit disappears if slippage is twice as high as assumed.")
    if count >= _FEW_TRADES and net > 0:
        top = sorted((trade.net for trade in outcome.trades), reverse=True)[: max(count // 50, 1)]
        if sum(top) >= net:
            many = f"the best {len(top)} trades" if len(top) > 1 else "the best trade"
            warnings.append(f"Without {many}, it would have made nothing or lost money.")
    halves = report["halves"]
    if len(halves) == 2 and halves[0]["net"] > 0 and halves[1]["net"] < 0:
        warnings.append("It made money in the first 70% of the period and lost money after that.")
    if outcome.days and report["skipped_count"] / outcome.days > 0.05:
        common = Counter(item.reason.split(" on ")[0] for item in outcome.skipped).most_common(1)
        warnings.append(
            f"{report['skipped_count']} of {outcome.days} days were left out because prices were"
            f" missing. The most common reason: {common[0][0]}."
        )
    if untraded := sum(trade.untraded for trade in outcome.trades):
        held = sum(trade.untraded > 0 for trade in outcome.trades)
        warnings.append(
            f"In {held} of {count} trades, an option had days without any trade or price,"
            f" {untraded} in all. Its last price was used, so the stop and target of the whole"
            " trade may have come later than they really would."
        )
    if outcome.unconfirmed_lots:
        warnings.append(
            f"The lot size of {outcome.unconfirmed_lots} early trades could not be confirmed,"
            " so check their amounts."
        )
    return warnings


def trade_row(run_id: int, number: int, trade: Trade) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "number": number,
        "entered_at": from_minute(trade.entered_at),
        "exited_at": from_minute(trade.exited_at),
        "expiry": trade.expiry,
        "reason": trade.reason,
        "gross": trade.gross,
        "slippage": trade.slippage,
        "fees": trade.fees,
        "net": trade.net,
        "worst": trade.worst,
        "margin": trade.margin,
        "legs": [
            {
                "leg": leg.leg,
                "side": leg.side,
                "kind": leg.kind,
                "strike": leg.strike,
                "expiry": leg.expiry.isoformat(),
                "lots": leg.lots,
                "units": leg.units,
                "opened_at": from_minute(leg.opened_at).isoformat(),
                "opened_price": leg.opened_price,
                "closed_at": from_minute(leg.closed_at).isoformat(),
                "closed_price": leg.closed_price,
                "reason": leg.reason,
                "fees": leg.fees,
                "net": leg.net,
            }
            for leg in trade.legs
        ],
    }


def walk_forward(
    results: dict[str, list[Trade]], calendar: Sequence[date], parts: int = 5
) -> dict[str, Any] | None:
    """In each part, use the version that did best in all parts before it.

    This is what someone would have earned who kept picking the best version so far.
    """
    if len(calendar) < parts * 10:
        return None
    edges = [calendar[len(calendar) * n // parts] for n in range(parts)] + [date.max]
    steps, total = [], 0.0
    for start, end in pairwise(edges[1:]):
        before = {
            name: sum(trade.net for trade in trades if day_of(trade.exited_at) < start)
            for name, trades in results.items()
        }
        chosen = max(before, key=lambda name: before[name])
        net = sum(trade.net for trade in results[chosen] if start <= trade.day < end)
        total += net
        steps.append({"first_day": start.isoformat(), "version": chosen, "net": net})
    first = next(iter(results.values()))
    unchanged = sum(trade.net for trade in first if trade.day >= edges[1])
    return {"steps": steps, "net": total, "net_unchanged": unchanged}
