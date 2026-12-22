"""Runs one test: prices, the strategy in the sandbox, the simulation and the report."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from trading.lab import report
from trading.lab.bars import Bars
from trading.lab.engine import Outcome, begins, simulate
from trading.lab.market import Instruments, look_up
from trading.lab.prices import BarStore, Progress, need, warm_from
from trading.lab.settings import TestSettings, fit_values
from trading.sandbox.client import Sandbox, Wishes

_CUTS = (0.45, 0.7, 0.9)


@dataclass
class Tested:
    bars: Bars
    item: Instruments
    values: dict[str, Any]
    wishes: Wishes
    outcome: Outcome


def prepare(
    engine: Engine, store: BarStore, settings: TestSettings, now: datetime, progress: Progress
) -> tuple[Instruments, Bars]:
    with Session(engine) as session:
        item = look_up(session, settings, now)
    since = warm_from(settings, settings.first, is_india=item.is_india)
    bars = store.load(item, settings.minutes, since, settings.last, progress)
    need(bars.part(begins(bars, settings), len(bars)), item)
    return item, bars


def uses_later_bars(box: Sandbox, values: dict[str, Any], whole: Wishes, count: int) -> bool:
    """Does it say something else about the past once the future is hidden?"""
    for share in _CUTS:
        cut = int(count * share)
        if not box.run(values, bars=cut).same(whole, cut):
            return True
    return False


def test(
    box: Sandbox,
    code: str,
    item: Instruments,
    bars: Bars,
    settings: TestSettings,
    progress: Progress,
) -> dict[str, Any]:
    """`box` already has the code and the prices."""
    values = fit_values(box.inputs, settings.values)
    progress(0.6, "Running the strategy")
    wishes = box.run(values)
    progress(0.8, "Checking that it does not use later prices")
    looks_ahead = uses_later_bars(box, values, wishes, len(bars))
    progress(0.9, "Making the report")
    outcome = simulate(bars, wishes, item, settings)
    result = report.build(bars, outcome, item, settings, later_bars_used=looks_ahead)
    result["values"] = values
    result["notes"] = report.notes(item, settings, code)
    return result
