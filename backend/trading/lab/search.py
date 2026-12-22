"""Looks for the inputs of a strategy that worked best, and for whether that means anything.

The last 30% of the period is not looked at while searching. The winner is not simply the
highest score: the best few are tried again with slightly different values, and the one whose
neighbours do well too is taken. A result that stands alone is usually luck.
"""

import math
import threading
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import product
from statistics import median
from typing import Any

import numpy as np
import optuna
from numpy.typing import NDArray
from scipy import optimize, stats  # type: ignore[import-untyped]

from trading.backtest.history import Stopped
from trading.lab import report
from trading.lab.bars import Bars, date_of
from trading.lab.engine import Outcome, simulate
from trading.lab.market import Instruments
from trading.lab.prices import Progress
from trading.lab.run import uses_later_bars
from trading.lab.settings import SearchSettings, fit_values
from trading.sandbox.client import Sandbox, StrategyFailed

optuna.logging.set_verbosity(optuna.logging.WARNING)

TRAINING = 0.7
AT_ONCE = 3
_MOST_VALUES = 2000
_FINALISTS = 5
_MOST_NEIGHBOURS = 12
_ONE_RUN = 60.0  # seconds
_WORST = -1e9
METHODS = {
    "random": "Random values",
    "grid": "Every combination",
    "bayes": "Bayesian search (Optuna TPE)",
    "genetic": "Genetic search (Optuna NSGA-II)",
    "evolution": "Differential evolution (SciPy)",
}

type Point = tuple[int, ...]  # which value of each input
type Floats = NDArray[np.float64]


@dataclass(frozen=True)
class Axis:
    name: str
    title: str
    values: tuple[Any, ...]
    is_number: bool


@dataclass
class Try:
    method: str
    score: float  # on the training part only
    trades: int
    net: float
    daily: Floats  # of the whole period
    failed: bool = False


def axes(inputs: list[dict[str, Any]], settings: SearchSettings) -> list[Axis]:
    known = {row["name"]: row for row in inputs}
    found = []
    for name, wanted in settings.ranges.items():
        if name not in known:
            raise ValueError(f"The strategy has no input called {name}")
        row = known[name]
        values: tuple[Any, ...]
        if row["type"] == "bool":
            values = (False, True)
        elif row["type"] == "choice":
            values = tuple(wanted.options or row["options"])
            if set(values) - set(row["options"]):
                raise ValueError(f"{row['title']}: that is not one of its options")
        else:
            low = row["min"] if wanted.min is None else max(wanted.min, row["min"])
            high = row["max"] if wanted.max is None else min(wanted.max, row["max"])
            step = wanted.step or row["step"]
            if low > high:
                raise ValueError(f"{row['title']}: the lowest value is above the highest")
            count = int((high - low) / step + 1e-9) + 1
            if count > _MOST_VALUES:
                raise ValueError(f"{row['title']}: use a larger step. This gives {count:,} values")
            numbers = [low + n * step for n in range(count)]
            if row["type"] == "int":
                values = tuple(dict.fromkeys(round(n) for n in numbers))
            else:
                values = tuple(round(n, 10) for n in numbers)
        if len(set(values)) > 1:
            found.append(
                Axis(name, row["title"], values, is_number=row["type"] in ("int", "float"))
            )
    if not found:
        raise ValueError("Choose at least one input with two or more values to try")
    return found


class Search:
    def __init__(
        self,
        make_box: Callable[[], Sandbox],
        item: Instruments,
        bars: Bars,
        settings: SearchSettings,
        stopped: threading.Event,
        progress: Progress,
    ) -> None:
        self._make_box = make_box
        self._item, self._bars, self._settings = item, bars, settings
        self._stopped, self._progress = stopped, progress
        self._boxes: list[Sandbox] = []
        self._tries: dict[Point, Try] = {}
        self._axes: list[Axis] = []
        self._start: dict[str, Any] = {}
        self._mistake: str | None = None
        self._rng = np.random.default_rng(1)

    # Trying values

    def _values(self, point: Point) -> dict[str, Any]:
        chosen = {axis.name: axis.values[i] for axis, i in zip(self._axes, point, strict=True)}
        return {**self._start, **chosen}

    def _run(self, box: Sandbox, values: dict[str, Any]) -> Outcome:
        wishes = box.run(values, seconds=_ONE_RUN)
        return simulate(self._bars, wishes, self._item, self._settings)

    def _attempt(self, box: Sandbox, point: Point, method: str) -> Try:
        if self._stopped.is_set():
            raise Stopped
        try:
            outcome = self._run(box, self._values(point))
        except StrategyFailed as exc:
            # Some values may not make sense, such as a slow average shorter than a fast one.
            self._mistake = str(exc)
            if "longer than" in str(exc) or "stopped before" in str(exc):
                raise  # this conversation has ended
            return Try(method, _WORST, 0, 0.0, np.zeros(1), failed=True)
        split = self._split(outcome)
        entered = [self._day(outcome, trade.entered) for trade in outcome.trades]
        nets = [
            trade.net for trade, day in zip(outcome.trades, entered, strict=True) if day < split
        ]
        score = self._score(outcome, split, nets)
        return Try(method, score, len(nets), float(outcome.daily[:split].sum()), outcome.daily)

    def _day(self, outcome: Outcome, bar: int) -> int:
        return int(np.searchsorted(outcome.days, self._bars.days[bar]))

    def _split(self, outcome: Outcome) -> int:
        return int(len(outcome.days) * TRAINING)

    def _score(self, outcome: Outcome, split: int, nets: Sequence[float]) -> float:
        least = self._settings.least_trades
        if len(nets) < least:
            return _WORST / 2 + len(nets)  # more trades are a step in the right direction
        daily = report.returns(outcome)[:split]
        match self._settings.goal:
            case "net":
                return float(outcome.daily[:split].sum()) / outcome.capital * 100
            case "sharpe":
                spread = float(daily.std())
                return float(daily.mean()) / spread * math.sqrt(252) if spread else 0.0
            case "profit_factor":
                lost = -sum(net for net in nets if net < 0)
                won = sum(net for net in nets if net > 0)
                return won / lost if lost else 100.0
            case _:
                money = outcome.money[:split]
                fall, _ = report.deepest_fall(money, outcome.capital)
                return float(money[-1] - outcome.capital) / max(fall, outcome.capital / 100)

    def _evaluate(self, points: Sequence[Point], method: str) -> list[float]:
        """Try some points at the same time, leaving out the ones already known."""
        fresh = [point for point in dict.fromkeys(points) if point not in self._tries]
        with ThreadPoolExecutor(AT_ONCE) as pool:
            for start in range(0, len(fresh), AT_ONCE):
                batch = fresh[start : start + AT_ONCE]
                done = pool.map(
                    self._attempt, self._boxes[: len(batch)], batch, [method] * len(batch)
                )
                self._tries.update(zip(batch, done, strict=True))
                share = min(len(self._tries) / max(self._settings.tries, 1), 1.0)
                self._progress(0.15 + 0.65 * share, f"{METHODS[method]}: {len(self._tries)} tried")
        return [self._tries[point].score for point in points]

    # Ways of choosing what to try next

    def _random(self, many: int) -> None:
        sizes = [len(axis.values) for axis in self._axes]
        target, misses = len(self._tries) + many, 0
        while len(self._tries) < target and misses < 50:
            drawn = [
                tuple(int(self._rng.integers(size)) for size in sizes)
                for _ in range(min(AT_ONCE * 4, target - len(self._tries)))
            ]
            before = len(self._tries)
            self._evaluate(drawn, "random")
            misses = misses + 1 if len(self._tries) == before else 0

    def _grid(self) -> None:
        sizes = [range(len(axis.values)) for axis in self._axes]
        self._evaluate(list(product(*sizes)), "grid")

    def _optuna(self, method: str, many: int) -> None:
        sampler: optuna.samplers.BaseSampler
        if method == "bayes":
            sampler = optuna.samplers.TPESampler(seed=1, n_startup_trials=0, multivariate=True)
        else:
            sampler = optuna.samplers.NSGAIISampler(seed=1, population_size=20)
        spaces: dict[str, optuna.distributions.BaseDistribution] = {
            axis.name: (
                optuna.distributions.IntDistribution(0, len(axis.values) - 1)
                if axis.is_number
                else optuna.distributions.CategoricalDistribution(range(len(axis.values)))
            )
            for axis in self._axes
        }
        study = optuna.create_study(direction="maximize", sampler=sampler)
        if method == "bayes":  # it learns from everything tried so far
            for point, done in self._tries.items():
                chosen = {axis.name: i for axis, i in zip(self._axes, point, strict=True)}
                study.add_trial(
                    optuna.trial.create_trial(params=chosen, distributions=spaces, value=done.score)
                )
        target = len(self._tries) + many
        for _ in range(many * 3):  # it can suggest the same values again
            asked = [study.ask(spaces) for _ in range(AT_ONCE)]
            points = [tuple(int(trial.params[axis.name]) for axis in self._axes) for trial in asked]
            for trial, score in zip(asked, self._evaluate(points, method), strict=True):
                study.tell(trial, score)
            if len(self._tries) >= target:
                return

    def _evolution(self, many: int) -> None:
        target = len(self._tries) + many

        class Enough(Exception):
            pass

        def together(_: Any, population: Any) -> list[float]:
            points = [tuple(round(x) for x in row) for row in population]
            scores = self._evaluate(points, "evolution")
            if len(self._tries) >= target:
                raise Enough
            return [-score for score in scores]

        try:
            optimize.differential_evolution(
                lambda _: 0.0,  # every call goes through `together`
                [(0, len(axis.values) - 1) for axis in self._axes],
                integrality=[True] * len(self._axes),
                popsize=max(20 // len(self._axes), 4),
                maxiter=max(many // 10, 5),
                workers=together,
                updating="deferred",
                polish=False,
                rng=np.random.default_rng(1),
            )
        except Enough:
            return

    # The search

    def run(self) -> dict[str, Any]:
        try:
            return self._search()
        finally:
            for box in self._boxes:
                box.__exit__(None, None, None)

    def _search(self) -> dict[str, Any]:
        settings, bars = self._settings, self._bars
        self._progress(0.12, "Starting the strategy")
        for _ in range(AT_ONCE):
            self._boxes.append(self._make_box())
        box = self._boxes[0]
        self._start = fit_values(box.inputs, settings.values)
        self._axes = axes(box.inputs, settings)
        whole = box.run(self._start)
        if uses_later_bars(box, self._start, whole, len(bars)):
            raise StrategyFailed(
                "The strategy uses prices from the future, so its best inputs would mean nothing."
                " Correct that first."
            )
        started_with = simulate(bars, whole, self._item, settings)

        combinations = math.prod(len(axis.values) for axis in self._axes)
        if settings.method == "grid" and combinations > 5000:
            raise ValueError(
                f"There are {combinations:,} combinations, and at most 5,000 can all be tried."
                " Use larger steps or another method."
            )
        if settings.method == "grid" or combinations <= settings.tries:
            self._grid()
        else:
            self._guided(settings.tries)
        good = {point: done for point, done in self._tries.items() if not done.failed}
        if not good:
            raise StrategyFailed(f"It failed with every value tried. {self._mistake or ''}")
        if max(done.score for done in good.values()) < _WORST / 4:
            most = max(done.trades for done in good.values())
            raise ValueError(
                f"No values gave {settings.least_trades} trades in the first 70% of the period."
                f" The most was {most}. Use a longer period, shorter bars or a lower minimum."
            )

        searched = list(self._tries.items())
        self._progress(0.82, "Trying values close to the best ones")
        best, finalists = self._steadiest(good)
        self._progress(0.95, "Checking on the part it has not seen")
        chosen = self._run(box, self._values(best))
        return self._result(best, chosen, started_with, searched, finalists, combinations)

    def _guided(self, tries: int) -> None:
        method = self._settings.method
        # A share is always random. Only those can be used for the walk forward, because the
        # other methods have seen the whole training part when they choose.
        self._random(max(tries // 4, 15))
        rest = tries - len(self._tries)
        if method == "auto":
            self._optuna("bayes", rest // 3)
            self._optuna("genetic", rest // 3)
            self._evolution(rest // 3)
        elif method == "evolution":
            self._evolution(rest)
        elif method == "random":
            self._random(rest)
        else:
            self._optuna(method, rest)

    def _neighbours(self, point: Point) -> list[Point]:
        found: list[Point] = []
        for number, axis in enumerate(self._axes):
            if not axis.is_number:
                continue
            step = max(1, round(len(axis.values) * 0.05))
            for moved in (point[number] - step, point[number] + step):
                if 0 <= moved < len(axis.values):
                    found.append((*point[:number], moved, *point[number + 1 :]))
        if len(found) > _MOST_NEIGHBOURS:
            picked = self._rng.choice(len(found), _MOST_NEIGHBOURS, replace=False)
            found = [found[i] for i in sorted(picked)]
        return found

    def _steadiest(self, good: dict[Point, Try]) -> tuple[Point, list[dict[str, Any]]]:
        """Of the best few, the one that depends least on its exact values."""
        order = sorted(good, key=lambda point: -good[point].score)[:_FINALISTS]
        rows: list[dict[str, Any]] = []
        for point in order:
            near = self._neighbours(point)
            method = good[point].method
            scores = [score for score in self._evaluate(near, method) if score > _WORST / 4]
            typical = median([good[point].score, *scores]) if scores else good[point].score
            rows.append(
                {
                    "point": point,
                    "typical": typical,
                    "near": len(near),
                    "near_good": sum(
                        self._tries[item].net > 0 for item in near if item in self._tries
                    ),
                }
            )
        best = max(rows, key=lambda row: row["typical"])
        return best["point"], rows

    # What to show

    def _result(
        self,
        best: Point,
        chosen: Outcome,
        started: Outcome,
        searched: list[tuple[Point, Try]],
        finalists: list[dict[str, Any]],
        combinations: int,
    ) -> dict[str, Any]:
        split = self._split(chosen)
        days = chosen.days
        near = next(row for row in finalists if row["point"] == best)
        ranked = sorted(
            (pair for pair in searched if not pair[1].failed), key=lambda pair: -pair[1].score
        )
        unguided = {
            str(point): (done.daily, self._shown(point))
            for point, done in searched
            if done.method in ("random", "grid") and not done.failed
        }
        start_point = {"start": (started.daily, {k: self._start[k] for k in self._names()})}
        forward = report.walk_forward({**start_point, **unguided}, days)
        luck = _luck(
            [done.daily[:split] / self._settings.capital for _, done in ranked],
            report.returns(chosen)[:split],
        )
        result: dict[str, Any] = {
            "name": self._item.name,
            "currency": self._item.currency,
            "is_india": self._item.is_india,
            "capital": self._settings.capital,
            "goal": self._settings.goal,
            "method": self._settings.method,
            "inputs": [
                {"name": axis.name, "title": axis.title, "count": len(axis.values)}
                for axis in self._axes
            ],
            "combinations": combinations,
            "tried": len(searched),
            "failed": sum(done.failed for _, done in searched),
            "methods": self._by_method(searched),
            "split_day": date_of(days[split]).isoformat(),
            "best": self._values(best),
            "start": self._start,
            "parts": {
                "best": self._parts(chosen, split),
                "start": self._parts(started, split),
            },
            "top": [
                {
                    "values": self._shown(point),
                    "score": done.score,
                    "net": done.net,
                    "trades": done.trades,
                    "method": done.method,
                    "is_best": point == best,
                }
                for point, done in ranked[:10]
            ],
            "neighbours": {"tried": near["near"], "profitable": near["near_good"]},
            "profiles": self._profiles(ranked),
            "walk_forward": forward,
            "luck": luck,
        }
        result["checks"] = self._checks(result)
        return result

    def _names(self) -> list[str]:
        return [axis.name for axis in self._axes]

    def _shown(self, point: Point) -> dict[str, Any]:
        return {axis.name: axis.values[i] for axis, i in zip(self._axes, point, strict=True)}

    def _by_method(self, searched: list[tuple[Point, Try]]) -> list[dict[str, Any]]:
        rows = []
        for key, name in METHODS.items():
            scores = [done.score for _, done in searched if done.method == key]
            if scores:
                top = max(scores)
                rows.append(
                    {
                        "name": name,
                        "tried": len(scores),
                        "best": top if top > _WORST / 4 else None,
                    }
                )
        return rows

    def _parts(self, outcome: Outcome, split: int) -> list[dict[str, Any]]:
        rows = []
        for first, last in ((0, split), (split, len(outcome.days))):
            daily = report.returns(outcome)[first:last]
            before = outcome.capital if first == 0 else float(outcome.money[first - 1])
            inside = [
                trade.net
                for trade in outcome.trades
                if first <= self._day(outcome, trade.entered) < last
            ]
            spread = float(daily.std()) if len(daily) else 0.0
            net = float(outcome.daily[first:last].sum())
            rows.append(
                {
                    "first_day": date_of(outcome.days[first]).isoformat(),
                    "last_day": date_of(outcome.days[last - 1]).isoformat(),
                    "net": net,
                    "return_pct": net / before * 100 if before > 0 else -100.0,
                    "trades": len(inside),
                    "win_rate": (
                        sum(net > 0 for net in inside) / len(inside) * 100 if inside else None
                    ),
                    "max_drawdown_pct": report.deepest_fall(outcome.money[first:last], before)[1],
                    "sharpe": (
                        float(daily.mean())
                        / spread
                        * math.sqrt(252 if self._item.is_india else 365)
                        if spread
                        else None
                    ),
                }
            )
        return rows

    def _profiles(self, ranked: list[tuple[Point, Try]]) -> list[dict[str, Any]]:
        """For each input, the best and the typical score of its values."""
        found = []
        for number, axis in enumerate(self._axes):
            by_value: dict[int, list[float]] = {}
            for point, done in ranked:
                if done.score > _WORST / 4:
                    by_value.setdefault(point[number], []).append(done.score)
            groups = list(_grouped(axis, by_value))
            found.append({"name": axis.name, "title": axis.title, "points": groups})
        return found

    def _checks(self, result: dict[str, Any]) -> list[dict[str, Any]]:
        seen, unseen = result["parts"]["best"]
        _, before = result["parts"]["start"]
        near, forward, luck = result["neighbours"], result["walk_forward"], result["luck"]
        capital = result["capital"]
        if result["goal"] == "sharpe":
            old, new = before["sharpe"] or 0.0, unseen["sharpe"] or 0.0
            better, compared = new > old, f"A Sharpe ratio of {new:.2f} against {old:.2f}"
        else:  # in percent, because by then the two do not have the same money
            old, new = before["return_pct"], unseen["return_pct"]
            better, compared = new > old, f"{new:+.1f}% against {old:+.1f}%"
        rows = [
            report.check(
                "Made money on days it had not seen",
                unseen["net"] > 0 if unseen["trades"] else None,
                f"{unseen['return_pct']:+.1f}% in the last 30% of the period, against"
                f" {seen['return_pct']:+.1f}% in the part it learned from",
            ),
            report.check(
                "Better than the values you started with",
                better if unseen["trades"] else None,
                f"{compared} on those unseen days",
            ),
            report.check(
                "Enough trades",
                seen["trades"] >= 30 and unseen["trades"] >= 10,
                f"{seen['trades']} while learning and {unseen['trades']} after",
            ),
        ]
        if near["tried"]:
            rows.append(
                report.check(
                    "Close values work too",
                    near["profitable"] >= near["tried"] * 0.7,
                    f"{near['profitable']} of {near['tried']} slightly different choices made"
                    " money",
                )
            )
        if forward is not None:
            rows.append(
                report.check(
                    "Choosing this way would have worked",
                    forward["net"] > 0,
                    f"Always using the best values so far made {forward['net'] / capital:+.1%}",
                )
            )
        if luck is not None:
            rows.append(
                report.check(
                    "Better than luck",
                    luck["confidence"] >= 0.95,
                    f"After {result['tried']} tries, it is {luck['confidence']:.0%} likely that"
                    " this is more than the best of many random results",
                )
            )
        return rows


def _grouped(axis: Axis, by_value: dict[int, list[float]]) -> Iterator[dict[str, Any]]:
    """At most 24 points, so that each has several tries behind it."""
    size = max(1, math.ceil(len(axis.values) / 24)) if axis.is_number else 1
    groups: dict[int, list[float]] = {}
    for index, scores in by_value.items():
        groups.setdefault(index // size, []).extend(scores)
    for number in sorted(groups):
        first = axis.values[number * size]
        last = axis.values[min(number * size + size, len(axis.values)) - 1]
        yield {
            "from": first,
            "to": last,
            "best": max(groups[number]),
            "typical": median(groups[number]),
            "tried": len(groups[number]),
        }


def _luck(tried: Sequence[Floats], chosen: Floats) -> dict[str, Any] | None:
    """The deflated Sharpe ratio of Bailey and López de Prado.

    The best of many tries looks good even if none of them has an edge. This is how likely it
    is that the true Sharpe ratio is above what the best of that many would show by chance.
    """
    if len(tried) < 10 or len(chosen) < 30 or not chosen.std():
        return None
    sharpes = np.array([daily.mean() / daily.std() if daily.std() else 0.0 for daily in tried])
    many, gamma = len(sharpes), 0.5772156649
    expected = float(sharpes.std(ddof=1)) * (
        (1 - gamma) * stats.norm.ppf(1 - 1 / many) + gamma * stats.norm.ppf(1 - 1 / (many * math.e))
    )
    sharpe = float(chosen.mean() / chosen.std())
    skew, tails = float(stats.skew(chosen)), float(stats.kurtosis(chosen, fisher=False))
    spread = 1 - skew * sharpe + (tails - 1) / 4 * sharpe**2
    if spread <= 0:
        return None
    confidence = stats.norm.cdf((sharpe - expected) * math.sqrt(len(chosen) - 1) / spread**0.5)
    return {"confidence": float(confidence), "tries": many}
