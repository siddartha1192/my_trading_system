"""Turns a test into numbers that a person can judge."""

import re
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from itertools import pairwise
from math import sqrt
from typing import Any

import numpy as np
from numpy.typing import NDArray

from trading.lab.bars import Bars, date_of
from trading.lab.engine import Outcome, Trade, begins
from trading.lab.market import Instruments
from trading.lab.settings import TestSettings

type Floats = NDArray[np.float64]

_POINTS = 700
_RECENT_BARS = 300
_TRADES_KEPT = 5000
_FEW_TRADES = 30


def build(
    bars: Bars,
    outcome: Outcome,
    item: Instruments,
    settings: TestSettings,
    *,
    later_bars_used: bool,
) -> dict[str, Any]:
    trades = outcome.trades
    bars = bars.part(begins(bars, settings), len(bars))
    summary = summarise(outcome, item)
    summary["hold_pct"] = float(bars.close[-1] / bars.open[0] - 1) * 100
    held = sum(trade.exited - trade.entered + 1 for trade in trades)
    summary["in_market_pct"] = min(held / len(bars) * 100, 100.0)
    report: dict[str, Any] = {
        "name": item.name,
        "currency": item.currency,
        "is_india": item.is_india,
        "lot": item.lot,
        "lot_name": item.lot_name,
        "capital": outcome.capital,
        "bars": len(bars),
        "first_day": date_of(outcome.days[0]).isoformat(),
        "last_day": date_of(outcome.days[-1]).isoformat(),
        "summary": summary,
        "curve": _curve(bars, outcome),
        "months": _months(outcome),
        "sides": _groups(trades, lambda t: "long" if t.side > 0 else "short"),
        "reasons": _groups(trades, lambda t: t.reason),
        "halves": _halves(outcome),
        "chance": _chance([trade.net for trade in trades], outcome.capital),
        "recent": _recent(bars),
        "trades": [_row(trade) for trade in trades[-_TRADES_KEPT:]],
        "later_bars_used": later_bars_used,
        "too_small": outcome.too_small,
        "lot_value": float(bars.close[-1]) * item.lot,
    }
    report["checks"] = _checks(outcome, item, settings, report)
    return report


def summarise(outcome: Outcome, item: Instruments) -> dict[str, Any]:
    trades = outcome.trades
    nets = np.array([trade.net for trade in trades])
    wins, losses = nets[nets > 0], nets[nets < 0]
    net, slippage = float(nets.sum()), sum(trade.slippage for trade in trades)
    span = int(outcome.days[-1] - outcome.days[0]) + 1 if len(outcome.days) else 0
    daily = returns(outcome)
    a_year = sqrt(252 if item.is_india else 365)
    spread, falls = float(daily.std()), float(np.sqrt(np.mean(np.minimum(daily, 0) ** 2)))
    fall, fall_pct = deepest_fall(outcome.curve, outcome.capital)
    total = net / outcome.capital
    # A shorter test says too little about a year to be scaled up to one.
    yearly = ((1 + total) ** (365.25 / span) - 1) * 100 if span >= 90 and total > -1 else None
    return {
        "trades": len(trades),
        "net": net,
        "gross": sum(trade.gross for trade in trades),
        "fees": sum(trade.fees for trade in trades),
        "slippage": slippage,
        "net_if_slippage_doubled": net - slippage,
        "return_pct": total * 100,
        "yearly_pct": yearly,
        "win_rate": len(wins) / len(trades) * 100 if trades else None,
        "average": float(nets.mean()) if trades else None,
        "average_win": float(wins.mean()) if len(wins) else None,
        "average_loss": float(losses.mean()) if len(losses) else None,
        "best": float(nets.max()) if trades else None,
        "worst": float(nets.min()) if trades else None,
        "profit_factor": float(wins.sum() / -losses.sum()) if len(losses) else None,
        "max_drawdown": fall,
        "max_drawdown_pct": fall_pct,
        "sharpe": float(daily.mean()) / spread * a_year if spread else None,
        "sortino": float(daily.mean()) / falls * a_year if falls else None,
        "calmar": yearly / fall_pct if yearly is not None and fall_pct else None,
    }


def returns(outcome: Outcome) -> Floats:
    """What each day made, as a share of the money at its start."""
    before = np.r_[outcome.capital, outcome.money[:-1]]
    return np.where(before > 0, outcome.daily / np.where(before > 0, before, 1), 0.0)


def deepest_fall(curve: Floats, capital: float) -> tuple[float, float]:
    """In money, and as a share of the highest point before it."""
    if not len(curve):
        return 0.0, 0.0
    peak = np.maximum(np.maximum.accumulate(curve), capital)
    fall = peak - curve
    return float(fall.max()), float(min((fall / peak).max() * 100, 100.0))


def _curve(bars: Bars, outcome: Outcome) -> list[dict[str, Any]]:
    """Money at the end of each day, next to having bought at the start."""
    days = bars.days
    last = np.flatnonzero(np.r_[days[1:] != days[:-1], True])
    held = outcome.capital * bars.close[last] / bars.open[0]
    count = len(outcome.days)
    chosen = np.unique(np.linspace(0, count - 1, min(count, _POINTS)).astype(int))
    return [
        {
            "day": date_of(int(outcome.days[i])).isoformat(),
            "money": round(float(outcome.money[i]), 2),
            "held": round(float(held[i]), 2),
        }
        for i in chosen
    ]


def _months(outcome: Outcome) -> list[dict[str, Any]]:
    months: dict[tuple[int, int], float] = defaultdict(float)
    for number, made in zip(outcome.days.tolist(), outcome.daily.tolist(), strict=True):
        day = date_of(number)
        months[day.year, day.month] += made
    return [{"year": year, "month": month, "net": net} for (year, month), net in months.items()]


def _groups(trades: Sequence[Trade], key: Any) -> list[dict[str, Any]]:
    groups: dict[str, list[float]] = defaultdict(list)
    for trade in trades:
        groups[key(trade)].append(trade.net)
    return [
        {
            "name": name,
            "trades": len(nets),
            "net": sum(nets),
            "average": sum(nets) / len(nets),
            "win_rate": sum(net > 0 for net in nets) / len(nets) * 100,
        }
        for name, nets in sorted(groups.items(), key=lambda pair: -len(pair[1]))
    ]


def _halves(outcome: Outcome) -> list[dict[str, Any]]:
    """The first 70% of the days against the rest."""
    count = len(outcome.days)
    if count < 10 or not outcome.trades:
        return []
    split = int(count * 0.7)
    parts = []
    for first, last in ((0, split), (split, count)):
        inside = [
            trade
            for trade in outcome.trades
            if first <= np.searchsorted(outcome.days, trade.entered_at // 1440, "left") < last
        ]
        parts.append(
            {
                "first_day": date_of(outcome.days[first]).isoformat(),
                "last_day": date_of(outcome.days[last - 1]).isoformat(),
                "trades": len(inside),
                "net": float(outcome.daily[first:last].sum()),
            }
        )
    return parts


def _chance(nets: Sequence[float], capital: float) -> dict[str, Any] | None:
    """Draw the same number of trades again at random, many times."""
    if len(nets) < 10:
        return None
    rng = np.random.default_rng(1)  # fixed, so that the same test gives the same report
    chosen = np.array(nets[-3000:])
    drawn = rng.choice(chosen, size=(1000, len(chosen)))
    money = capital + np.cumsum(drawn, axis=1)
    peaks = np.maximum(np.maximum.accumulate(money, axis=1), capital)
    totals = np.maximum(money[:, -1] - capital, -capital)
    return {
        "draws": 1000,
        "net": [float(value) for value in np.percentile(totals, [5, 50, 95])],
        "drawdown": [
            float(value) for value in np.percentile((peaks - money).max(axis=1), [50, 95])
        ],
        "lost_money_pct": float((totals < 0).mean() * 100),
    }


def _recent(bars: Bars) -> list[list[float]]:
    part = bars.part(max(len(bars) - _RECENT_BARS, 0), len(bars))
    columns = (part.starts, part.open, part.high, part.low, part.close)
    return [[float(value) for value in row] for row in zip(*columns, strict=True)]


def _row(trade: Trade) -> dict[str, Any]:
    return {
        "side": "long" if trade.side > 0 else "short",
        "entered_at": moment(trade.entered_at),
        "exited_at": moment(trade.exited_at),
        "entry_price": trade.entry_price,
        "exit_price": trade.exit_price,
        "units": trade.units,
        "gross": round(trade.gross, 4),
        "slippage": round(trade.slippage, 4),
        "fees": round(trade.fees, 4),
        "net": round(trade.net, 4),
        "worst": round(trade.worst, 4),
        "reason": trade.reason,
    }


def moment(minute: int) -> str:
    return datetime.fromtimestamp(minute * 60, UTC).isoformat()


def check(name: str, ok: bool | None, detail: str) -> dict[str, Any]:
    """`ok` is None if it could not be judged."""
    return {"name": name, "ok": ok, "detail": detail}


def _checks(
    outcome: Outcome, item: Instruments, settings: TestSettings, report: dict[str, Any]
) -> list[dict[str, Any]]:
    """What to look at before trusting a result."""
    summary, trades = report["summary"], outcome.trades
    count, net = summary["trades"], summary["net"]
    found = [
        check(
            "Uses only past prices",
            not report["later_bars_used"],
            "Its signals change when later prices are left out, so this result could not have been"
            " earned"
            if report["later_bars_used"]
            else "Leaving out later prices does not change its earlier signals",
        ),
        check(
            "Enough trades",
            count >= _FEW_TRADES,
            f"{count} trades" + ("" if count >= _FEW_TRADES else ", too few to rule out luck"),
        ),
        check("Made money after costs", net > 0, f"{summary['return_pct']:+.1f}% in total"),
        check(
            "Survives twice the slippage",
            summary["net_if_slippage_doubled"] > 0,
            f"{max(summary['net_if_slippage_doubled'] / outcome.capital, -1) * 100:+.1f}% in total",
        ),
    ]
    halves = report["halves"]
    if len(halves) == 2:
        found.append(
            check(
                "Held up later on",
                halves[0]["net"] > 0 and halves[1]["net"] > 0,
                f"{halves[0]['net'] / outcome.capital * 100:+.1f}% in the first 70% of the period,"
                f" {halves[1]['net'] / outcome.capital * 100:+.1f}% in the rest",
            )
        )
    if count >= _FEW_TRADES and net > 0:
        best = sorted((trade.net for trade in trades), reverse=True)[: max(count // 50, 1)]
        found.append(
            check(
                "Does not depend on a few trades",
                sum(best) < net,
                f"The best {len(best)} of {count} made {sum(best) / net * 100:.0f}% of the profit",
            )
        )
    if outcome.too_small:
        unit, value = "share" if item.trade_as == "shares" else "lot", report["lot_value"]
        if settings.size_by == "lots":
            why = (
                f"the account did not have the {value * settings.size * item.margin:,.0f} or so"
                " that a trade needs. Choose more capital or a smaller size"
            )
        else:
            why = (
                f"{settings.size:g}% of the money is less than one {unit}, worth about"
                f" {value:,.0f}. Choose more capital, or a number of {unit}s as the size"
            )
        detail = f"{outcome.too_small} trades were left out, because {why}"
        found.append(check("Capital was enough", False, detail))
    if float(outcome.curve.min()) <= 0:
        found.append(check("Capital was enough", False, "It lost all of the capital"))
    return found


_VOLUME = re.compile(r"\b(volume|vwap|vwma|obv|mfi)\b", re.IGNORECASE)


def notes(item: Instruments, settings: TestSettings, code: str) -> list[str]:
    """What the test leaves out, for this market."""
    said = []
    if item.trade_as == "futures":
        said.append(
            "It uses the prices of the share or index itself. A future costs a little more or"
            " less, and moving to the next month costs extra."
        )
    if item.is_india and not item.is_share and _VOLUME.search(code):
        said.append(
            "An index has no volume. Rules of this strategy that use volume or VWAP cannot work"
            " on it, so test it on a share."
        )
    if item.trade_as == "perpetual":
        said.append("Funding payments of the perpetual are left out.")
    if settings.size_by == "capital" and settings.size > 100:
        said.append("It uses more than the capital, which a margin call could end early.")
    return said


def walk_forward(
    results: dict[str, tuple[Floats, dict[str, Any]]], days: NDArray[np.int64], parts: int = 5
) -> dict[str, Any] | None:
    """In each part, use the values that did best in all parts before it.

    This is what someone would have earned who kept picking the best so far. `results` holds
    what each choice made every day. The first one is what was started with.
    """
    count = len(days)
    if count < parts * 10 or len(results) < 5:
        return None
    edges = [count * n // parts for n in range(parts + 1)]
    steps, total = [], 0.0
    for start, end in pairwise(edges[1:]):
        chosen = max(results, key=lambda name: float(results[name][0][:start].sum()))
        daily, values = results[chosen]
        net = float(daily[start:end].sum())
        total += net
        steps.append({"first_day": date_of(days[start]).isoformat(), "values": values, "net": net})
    first = next(iter(results.values()))[0]
    return {"steps": steps, "net": total, "net_unchanged": float(first[edges[1] :].sum())}
