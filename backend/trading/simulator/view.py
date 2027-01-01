"""One moment of the past: the option chain, the positions, and what they could become.

Nothing here comes from after that moment. A price at 10:05 is the last one up to 10:04.
"""

from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from datetime import date
from typing import Any

import numpy as np

from trading.backtest import terms
from trading.backtest.definition import Underlying
from trading.backtest.engine import as_payoff, settle
from trading.backtest.expiries import describe
from trading.backtest.history import DayPrices, Option, day_of, from_minute, midnight
from trading.backtest.rules import Missing
from trading.instruments.models import Market
from trading.orders import payoff
from trading.orders.margin import estimate_margin
from trading.simulator import maths
from trading.simulator.maths import YEAR, Floats, Holding
from trading.simulator.tape import Chain, Contract, Scene

_OLD = 5  # minutes. A price older than this is shown with its time.
_MOST_POINTS = 400  # in a line over time
_ALL_DAY = 24 * 60


@dataclass(frozen=True, slots=True)
class Position:
    id: str
    contract: Contract
    bought: bool
    lots: int
    opened_at: int  # minute
    closed_at: int | None
    counts: bool  # switched off, it is shown but left out of every total
    entry: float | None = None  # what was paid or received, if not the price at that time


@dataclass(frozen=True, slots=True)
class Row:
    """What one option looks like at a moment."""

    price: float
    minute: int  # when that price was made


def _now(prices: DayPrices, since: int) -> Row | None:
    """The last price before a time of the day."""
    index = int(np.searchsorted(prices.minutes, since)) - 1
    if index < 0:
        return None
    return Row(float(prices.close[index]), int(prices.minutes[index]))


def hours(spot: DayPrices) -> tuple[int, int]:
    """The first and last time of a day that has something to show, in minutes."""
    return int(spot.minutes[0]) + 1, int(spot.minutes[-1]) + 1


@dataclass(frozen=True, slots=True)
class _Smile:
    """What the options of one expiry say about its forward price and volatility."""

    basis: float
    usual: float | None  # the volatility at the money
    each: dict[tuple[float, str], float]


def _smile(chain: Chain, spot: float, minute: int, since: int) -> _Smile:
    options = {
        key: option
        for key, option in chain.options.items()
        if option.listed_at is None or option.listed_at < minute
    }
    known = {key: row.price for key in options if (row := _now(chain.prices[key], since))}
    both = [strike for strike, kind in known if kind == "CE" and (strike, "PE") in known]
    ahead = maths.forward(
        spot, both, [known[item, "CE"] for item in both], [known[item, "PE"] for item in both]
    )
    if not known:
        return _Smile(1, None, {})
    years = (next(iter(options.values())).expires_at - minute) / YEAR
    keys = list(known)
    found = maths.volatility(
        np.array([known[key] for key in keys]),
        ahead,
        np.array([strike for strike, _ in keys]),
        years,
        np.array([1.0 if kind == "CE" else -1.0 for _, kind in keys]),
    )
    each = {key: float(vol) for key, vol in zip(keys, found, strict=True) if vol == vol}
    # The one away from the money says more, because all of its price is time.
    side = {key: vol for key, vol in each.items() if (key[0] >= ahead) == (key[1] == "CE")}
    nearest = min(side or each, key=lambda key: abs(key[0] - ahead), default=None)
    return _Smile(ahead / spot, each[nearest] if nearest else None, each)


def build(
    scene: Scene,
    underlying: Underlying,
    minute: int,
    positions: Sequence[Position],
    *,
    vol_shift: float = 0,
    target: int | None = None,
) -> dict[str, Any]:
    """`minute` is moved into the trading hours of the day of the scene."""
    start, day_spot = midnight(scene.day), scene.spots[scene.day]
    first, last = hours(day_spot)
    since = min(max(minute - start, first), last)
    minute = start + since
    seen = _now(day_spot, since)
    assert seen is not None
    spot = seen.price
    before = [prices for day, prices in sorted(scene.spots.items()) if day < scene.day]
    out: dict[str, Any] = {
        "at": from_minute(minute),
        "day": scene.day,
        "first": from_minute(start + first),
        "last": from_minute(start + last),
        "recorded": scene.recorded,
        "spot": spot,
        "day_open": float(day_spot.open[0]),
        "previous_close": next((float(p.close[-1]) for p in reversed(before) if len(p)), None),
        "expiries": scene.expiries,
        "expiry_notes": [asdict(note) for note in describe(underlying, scene.expiries)],
        "strikes": {
            expiry.isoformat(): _strikes(chain, minute) for expiry, chain in scene.middles.items()
        },
        "chain": None,
        "straddle": [],
        "positions": [],
        "totals": None,
    }
    if scene.chain is not None:
        smile = _smile(scene.chain, spot, minute, since)
        out["chain"] = _chain(scene.chain, smile, spot, minute, since)
        out["straddle"] = _straddle(scene.chain, day_spot, start, since)
    if positions:
        book = _Book(scene, underlying, minute, spot)
        out["positions"] = [book.describe(item) for item in positions]
        out["totals"] = book.totals(positions, vol_shift, target)
    return out


def _strikes(chain: Chain, minute: int) -> dict[str, list[float]]:
    """What a position of this expiry can be moved to."""
    return {
        kind: sorted(
            option.strike
            for option in chain.listed
            if option.kind == kind and (option.listed_at is None or option.listed_at < minute)
        )
        for kind in ("CE", "PE")
    }


def _chain(chain: Chain, smile: _Smile, spot: float, minute: int, since: int) -> dict[str, Any]:
    expires_at = next(iter(chain.options.values())).expires_at
    years = (expires_at - minute) / YEAR
    ahead = smile.basis * spot
    options: dict[tuple[float, str], dict[str, Any]] = {}
    for key, option in chain.options.items():
        row = _now(chain.prices[key], since)
        if row is None or (option.listed_at is not None and option.listed_at >= minute):
            continue
        vol = smile.each.get(key)
        delta = None
        if vol is not None and years > 0:
            sign = np.array([1.0 if key[1] == "CE" else -1.0])
            ones = np.ones(1)
            delta = float(maths.greeks(ahead * ones, key[0] * ones, years, vol * ones, sign)[0, 0])
        open_interest = _now(chain.interest[key], since) if key in chain.interest else None
        options[key] = {
            "price": row.price,
            "old": from_minute(minute - since + row.minute + 1)
            if since - row.minute > _OLD
            else None,
            "vol": vol,
            "delta": delta,
            "oi": open_interest.price if open_interest else None,
            "oi_change": open_interest.price - float(chain.interest[key].close[0])
            if open_interest
            else None,
        }
    strikes = sorted({strike for strike, _ in options})
    rows = [
        {"strike": item, "call": options.get((item, "CE")), "put": options.get((item, "PE"))}
        for item in strikes
    ]
    money = min(strikes, key=lambda item: abs(item - spot), default=None)
    pair = [options.get((money, kind)) for kind in ("CE", "PE")] if money else []
    held = {
        kind: [(options.get((item, kind)) or {}).get("oi") or 0 for item in strikes]
        for kind in ("CE", "PE")
    }
    calls, puts = sum(held["CE"]), sum(held["PE"])
    return {
        "expiry": chain.expiry,
        "expires_at": from_minute(expires_at),
        "lot": next(iter(chain.options.values())).size,
        "more": chain.more,
        "forward": ahead,
        "vol": smile.usual,
        "at_the_money": money,
        "straddle": sum(item["price"] for item in pair if item) if all(pair) and pair else None,
        "call_oi": calls or None,
        "put_oi": puts or None,
        "max_pain": maths.most_painful(strikes, held["CE"], held["PE"]) if calls + puts else None,
        "rows": rows,
    }


def _straddle(chain: Chain, spot: DayPrices, start: int, since: int) -> list[dict[str, Any]]:
    """The price of the call and put at the money, whichever strike that was at the time."""
    times = _times(np.array([minute + 1 for minute in spot.minutes if minute < since]))
    strikes = sorted({key[0] for key in chain.options if key[1] == "CE"})
    strikes = [item for item in strikes if (item, "PE") in chain.options]
    if not strikes or not len(times):
        return []
    levels = _filled(spot, times)
    at = np.abs(levels[:, None] - np.array(strikes)[None, :]).argmin(axis=1)
    total = np.full(len(times), np.nan)
    for index in np.unique(at):
        here = at == index
        total[here] = sum(
            _filled(chain.prices[strikes[index], kind], times[here]) for kind in ("CE", "PE")
        )
    return [
        {"at": from_minute(start + int(time)), "price": float(price), "strike": strikes[index]}
        for time, price, index in zip(times, total, at, strict=True)
        if price == price
    ]


def _times(times: Any) -> Any:
    """Fewer of them, but always the last."""
    step = max(1, -(-len(times) // _MOST_POINTS))
    return times[::-1][::step][::-1]


def _filled(prices: DayPrices, times: Any) -> Floats:
    """The last price before each time of the day. NaN before the first."""
    if not len(prices):
        return np.full(len(times), np.nan)
    index = np.searchsorted(prices.minutes, times) - 1
    return np.where(index >= 0, prices.close[np.maximum(index, 0)], np.nan)


class _Book:
    """Works out the positions."""

    def __init__(self, scene: Scene, underlying: Underlying, minute: int, spot: float) -> None:
        self._scene = scene
        self._underlying = underlying
        self._minute = minute
        self._spot = spot
        self._smiles = {
            expiry: _smile(chain, spot, minute, minute - midnight(scene.day))
            for expiry, chain in scene.middles.items()
        }

    # One position

    def _price(self, contract: Contract, minute: int) -> tuple[float, bool] | None:
        """The last price before a minute, and whether that is its value at expiry."""
        option, days = self._scene.held[contract]
        if minute >= option.expires_at and len(self._scene.spots.get(option.expiry, ())):
            try:
                return settle(option, self._scene.spots[option.expiry])[0], True
            except Missing:
                pass
        # Shortly after the open an option may not have traded yet. Its last price of the day
        # before is then all that is known.
        for day in sorted(days, reverse=True):
            since = min(minute - midnight(day), _ALL_DAY)
            if since > 0 and (row := _now(days[day], since)):
                return row.price, False
        return None

    def _ended(self, item: Position) -> int | None:
        """When it was closed or expired, if that is not still to come."""
        ends = min(item.closed_at or 10**12, self._scene.held[item.contract][0].expires_at)
        return ends if ends <= self._minute else None

    def _charge(self, option: Option, bought: bool, units: float, price: float, at: int) -> float:
        day = day_of(at)
        if self._underlying.market == Market.INDIA:
            side = "buy" if bought else "sell"
            return terms.india_option_charges(self._underlying, side, units * price, day)
        spots = self._scene.spots.get(day)
        row = _now(spots, at - midnight(day)) if spots is not None else None
        spot = row.price if row else self._spot
        return terms.delta_option_charges(units, price, spot, option.fee_rate, option.fee_cap)

    def _figures(self, item: Position) -> dict[str, Any] | None:
        """None before it is opened, or if a price is not known."""
        option = self._scene.held[item.contract][0]
        if item.opened_at > self._minute or item.opened_at >= option.expires_at:
            return None
        opened = (
            (item.entry, False)
            if item.entry is not None
            else self._price(item.contract, item.opened_at)
        )
        ended = self._ended(item)
        now = self._price(item.contract, ended if ended is not None else self._minute)
        if opened is None or now is None:
            return None
        units = item.lots * option.size
        sign = 1 if item.bought else -1
        fees = self._charge(option, item.bought, units, opened[0], item.opened_at)
        if ended is not None and not now[1]:
            fees += self._charge(option, not item.bought, units, now[0], ended)
        elif now[1] and now[0] > 0:
            if self._underlying.market == Market.INDIA:
                if item.bought:
                    fees += terms.india_exercise_tax(now[0] * units, option.expiry)
            else:
                fees += self._charge(option, not item.bought, units, now[0], option.expires_at)
        return {
            "units": sign * units,
            "entry": opened[0],
            "price": now[0],
            "pnl": sign * units * (now[0] - opened[0]),
            "fees": fees,
            "expired": now[1],
            "ended": ended is not None,
        }

    def _volatility(self, item: Position, price: float) -> tuple[float, float]:
        """The volatility its price implies, and the forward price as a multiple of the spot."""
        option, contract = self._scene.held[item.contract][0], item.contract
        smile = self._smiles.get(contract.expiry) or _Smile(1, None, {})
        years = (option.expires_at - self._minute) / YEAR
        found = maths.volatility(
            np.array([price]),
            self._spot * smile.basis,
            np.array([contract.strike]),
            years,
            np.array([1.0 if contract.kind == "CE" else -1.0]),
        )[0]
        if found == found:
            return float(found), smile.basis
        # Deep in the money the price says nothing about it, so take that of the market.
        return smile.usual or 0.15, smile.basis

    def _greeks(self, item: Position, price: float, units: float) -> dict[str, float]:
        option = self._scene.held[item.contract][0]
        vol, basis = self._volatility(item, price)
        ones, years = np.ones(1), (option.expires_at - self._minute) / YEAR
        sign = ones if item.contract.kind == "CE" else -ones
        ahead = self._spot * basis * ones
        values = maths.greeks(ahead, item.contract.strike * ones, years, vol * ones, sign)[:, 0]
        return {
            "vol": vol,
            "delta": float(values[0]),
            **{
                name: float(value) * units
                for name, value in zip(
                    ("position_delta", "gamma", "theta", "vega"), values, strict=True
                )
            },
        }

    def describe(self, item: Position) -> dict[str, Any]:
        figures = self._figures(item)
        option = self._scene.held[item.contract][0]
        out: dict[str, Any] = {
            "id": item.id,
            "strike": item.contract.strike,
            "lot": option.size,
            "state": "open",
        }
        if figures is None:
            out["state"] = "waiting" if item.opened_at > self._minute else "no price"
            return out
        out |= {name: figures[name] for name in ("units", "entry", "price", "pnl", "fees")}
        if figures["ended"]:
            out["state"] = "expired" if figures["expired"] else "closed"
        else:
            out |= self._greeks(item, figures["price"], figures["units"])
        return out

    # All of them together

    def totals(
        self, positions: Sequence[Position], vol_shift: float, target: int | None
    ) -> dict[str, Any] | None:
        found = [(item, self._figures(item)) for item in positions if item.counts]
        known = [(item, figures) for item, figures in found if figures is not None]
        if not known:
            return None
        booked = sum(figures["pnl"] for _, figures in known if figures["ended"])
        holdings, legs, worth = [], [], []  # `legs` at what was paid, `worth` at today's price
        first: tuple[int, date] | None = None  # the expiry that comes first
        greeks = dict.fromkeys(("position_delta", "gamma", "theta", "vega"), 0.0)
        for item, figures in known:
            if figures["ended"]:
                continue
            option = self._scene.held[item.contract][0]
            values = self._greeks(item, figures["price"], figures["units"])
            greeks = {name: total + values[name] for name, total in greeks.items()}
            basis = self._volatility(item, figures["price"])[1]
            holdings.append(
                Holding(
                    call=item.contract.kind == "CE",
                    strike=item.contract.strike,
                    expires_at=option.expires_at,
                    units=figures["units"],
                    price=figures["entry"],
                    volatility=values["vol"],
                    basis=basis,
                )
            )
            legs.append(as_payoff(option, figures["units"], figures["entry"]))
            worth.append(as_payoff(option, figures["units"], figures["price"]))
            first = min(
                first or (option.expires_at, option.expiry), (option.expires_at, option.expiry)
            )
        out: dict[str, Any] = {
            "pnl": sum(figures["pnl"] for _, figures in known),
            "fees": sum(figures["fees"] for _, figures in known),
            "booked": booked,
            "premium": -sum(
                figures["units"] * figures["entry"] for _, figures in known if not figures["ended"]
            ),
            "missing": sum(
                figures is None and item.opened_at <= self._minute for item, figures in found
            ),
            "outlook": None,
            "course": self._course([item for item, _ in known]),
        }
        if first is None:
            return out
        end, expiry = first
        smile = self._smiles.get(expiry)
        usual = (smile.usual if smile else None) or (
            min(holdings, key=lambda each: abs(each.strike - self._spot)).volatility
        )
        seen = maths.outlook(holdings, booked, self._spot, self._minute, usual)
        wanted = min(max(target or self._minute, self._minute), end)
        spread = self._spot * usual * float(np.sqrt((end - self._minute) / YEAR))
        in_india = self._underlying.market == Market.INDIA
        margin = replace(
            estimate_margin(
                worth if in_india else legs,
                payoff.worst_loss(legs),
                from_minute(self._minute),
                {self._underlying: self._spot},
            ),
            premium=-out["premium"] if in_india else 0.0,
        )
        out["outlook"] = {
            "expires_at": from_minute(end),
            "target_at": from_minute(wanted),
            "best": seen.best,
            "worst": seen.worst,
            "breakevens": seen.breakevens,
            "chance": seen.chance,
            "margin": float(margin.total),
            "margin_parts": {"price_risk": margin.price_risk, "exposure": margin.exposure},
            "spread": spread,  # one standard deviation until the first expiry
            "greeks": greeks,
            "spots": seen.spots.tolist(),
            "at_expiry": seen.results.tolist(),
            "at_target": (maths.result(holdings, seen.spots, wanted, vol_shift) + booked).tolist(),
        }
        return out

    def _course(self, positions: Sequence[Position]) -> list[dict[str, Any]]:
        """The result at each moment since the first position was opened."""
        begin = min(item.opened_at for item in positions)
        pieces = []
        for day, spot in sorted(self._scene.spots.items()):
            if len(spot):
                minutes = midnight(day) + spot.minutes + 1
                pieces.append(minutes[(minutes >= begin) & (minutes <= self._minute)])
        times = _times(np.unique(np.concatenate([*pieces, [begin, self._minute]])))
        total = np.zeros(len(times))
        for item in positions:
            option, days = self._scene.held[item.contract]
            ended = self._ended(item)
            until = ended if ended is not None else self._minute
            prices = np.full(len(times), np.nan)
            for day in sorted(days):
                here = times > midnight(day)
                since = np.minimum(times[here] - midnight(day), _ALL_DAY)
                found = _filled(days[day], since)
                prices[here] = np.where(np.isnan(found), prices[here], found)
            figures = self._figures(item)
            assert figures is not None
            prices[times >= until] = figures["price"]
            prices = np.where(np.isnan(prices), figures["entry"], prices)
            held = times >= item.opened_at
            total += np.where(held, figures["units"] * (prices - figures["entry"]), 0)
        return [
            {"at": from_minute(int(time)), "pnl": float(pnl)}
            for time, pnl in zip(times, total, strict=True)
        ]
