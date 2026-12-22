"""Runs the backtests that the dashboard asks for, one at a time."""

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import Engine, func, insert, select, update
from sqlalchemy.orm import Session

from trading.autorun.compare import compare_next
from trading.backtest import report, variants
from trading.backtest.definition import Period, Strategy
from trading.backtest.engine import Backtest, Outcome, Progress
from trading.backtest.history import History, HistoryError, Source, Stopped
from trading.backtest.models import BacktestRun, BacktestTrade
from trading.backtest.sources import DeltaSource, FyersSource
from trading.core.config import IST
from trading.core.service import heartbeat, run_until_stopped
from trading.instruments.models import Market

log = logging.getLogger(__name__)

NAME = "backtester"
_MOST_ATTEMPTS = 3

type MakeSource = Callable[[Strategy, datetime], Source]


class Backtester:
    def __init__(self, engine: Engine, make_source: MakeSource) -> None:
        self._engine = engine
        self._make_source = make_source

    def recover(self) -> None:
        """Queue tests again that were cut off when this process last ended."""
        with Session(self._engine) as session:
            session.execute(
                update(BacktestRun)
                .where(BacktestRun.status == "running", BacktestRun.attempts >= _MOST_ATTEMPTS)
                .values(status="failed", error="It was cut off three times. Try a shorter period.")
            )
            session.execute(
                update(BacktestRun).where(BacktestRun.status == "running").values(status="waiting")
            )
            session.commit()

    def step(self, stop: threading.Event) -> bool:
        """Run the next test, if there is one."""
        with Session(self._engine) as session:
            run = session.scalar(
                select(BacktestRun)
                .where(BacktestRun.status == "waiting")
                .order_by(BacktestRun.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if run is None:
                return False
            run.status, run.attempts = "running", run.attempts + 1
            run.progress, run.doing = 0, "Starting"
            session.commit()
            run_id, kind = run.id, run.kind
            definition, period = run.definition, run.period

        watch = _Watch(self._engine, run_id, stop)
        values: dict[str, Any]
        rows: list[dict[str, Any]] = []
        try:
            strategy = Strategy.model_validate(definition)
            now = datetime.now(UTC)
            history = History(
                self._engine, self._make_source(strategy, now), now.astimezone(IST).date()
            )
            with watch.over(history):
                chosen = Period.model_validate(period)
                if kind == "robustness":
                    result = _robustness(strategy, chosen, history, watch.report)
                else:
                    outcome = Backtest(strategy, chosen, history).run(watch.report)
                    result = report.build(outcome, strategy, chosen)
                    result["versions_tried"] = self._versions_tried(run_id)
                    rows = [
                        report.trade_row(run_id, number, trade)
                        for number, trade in enumerate(outcome.trades, 1)
                    ]
            values = {"status": "done", "result": result, "progress": 100}
        except Stopped:
            # Asked to stop by the user, or because this process is ending.
            values = {"status": "cancelled" if watch.cancelled else "waiting"}
        except (HistoryError, ValueError) as exc:
            values = {"status": "failed", "error": str(exc)}
        except Exception:
            log.exception("backtest %d failed", run_id)
            values = {
                "status": "failed",
                "error": "Something went wrong. The server log has details.",
            }
        if values["status"] == "waiting":
            values["attempts"] = BacktestRun.attempts - 1  # a restart is not its fault
        else:
            values["finished_at"] = datetime.now(UTC)
        with Session(self._engine) as session:
            saved = session.execute(
                update(BacktestRun)
                .where(BacktestRun.id == run_id)
                .values(doing=None, **values)
                .returning(BacktestRun.id)
            ).first()
            if saved and rows:  # it may have been deleted meanwhile
                session.execute(insert(BacktestTrade), rows)
            session.commit()
        log.info("backtest %d: %s", run_id, values["status"])
        return True

    def _versions_tried(self, run_id: int) -> int:
        """Different settings tested for this strategy so far, with this one."""
        with Session(self._engine) as session:
            strategy = select(BacktestRun.strategy_id).where(BacktestRun.id == run_id)
            return (
                session.scalar(
                    select(func.count(func.distinct(BacktestRun.definition))).where(
                        BacktestRun.strategy_id == strategy.scalar_subquery(),
                        BacktestRun.kind == "test",
                        (BacktestRun.status == "done") | (BacktestRun.id == run_id),
                    )
                )
                or 1
            )


class _Watch:
    """Saves progress and notices a request to stop, once a second while a test runs."""

    def __init__(self, engine: Engine, run_id: int, stop: threading.Event) -> None:
        self._engine = engine
        self._run_id = run_id
        self._stop = stop
        self._now: tuple[float, str] = (0.0, "Starting")
        self._finished = threading.Event()
        self._history: History | None = None
        self._thread: threading.Thread | None = None
        self.cancelled = False

    def report(self, share: float, doing: str) -> None:
        self._now = (share, doing)

    def over(self, history: History) -> "_Watch":
        self._history = history
        return self

    def __enter__(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def __exit__(self, *_: object) -> None:
        self._finished.set()
        assert self._thread is not None
        self._thread.join()

    def _run(self) -> None:
        assert self._history is not None
        while not self._finished.wait(1):
            heartbeat(NAME)
            if self._stop.is_set():
                self._history.stopped.set()
                return
            share, doing = self._now
            try:
                with Session(self._engine) as session:
                    found = session.execute(
                        update(BacktestRun)
                        .where(BacktestRun.id == self._run_id)
                        .values(progress=min(int(share * 100), 99), doing=doing)
                        .returning(BacktestRun.cancel_requested)
                    ).first()
                    session.commit()
            except Exception:
                log.exception("could not save the progress of backtest %d", self._run_id)
                continue
            if found is None or found.cancel_requested:
                self.cancelled = True
                self._history.stopped.set()
                return


def _robustness(
    strategy: Strategy, period: Period, history: History, progress: Progress
) -> dict[str, Any]:
    versions = {"As it is": strategy} | variants.nearby(strategy)
    outcomes: dict[str, Outcome] = {}
    for number, (name, version) in enumerate(versions.items()):

        def scaled(share: float, doing: str, number: int = number, name: str = name) -> None:
            progress((number + share) / len(versions), f"{name}: {doing}")

        outcomes[name] = Backtest(version, period, history).run(scaled)
    rows = []
    for name, outcome in outcomes.items():
        summary = report.summary_only(outcome, versions[name], period)
        shown = ("trades", "net", "average", "win_rate", "profit_factor", "max_drawdown", "sharpe")
        rows.append({"name": name, **{key: summary[key] for key in shown}})
    others = [row for row in rows[1:] if row["trades"]]
    return {
        "currency": strategy.underlying.currency,
        "capital": period.capital,
        "versions": rows,
        "profitable": sum(row["net"] > 0 for row in others),
        "compared": len(others),
        "walk_forward": report.walk_forward(
            {name: outcome.trades for name, outcome in outcomes.items()},
            outcomes["As it is"].calendar,
        ),
    }


def main(engine: Engine) -> None:
    with httpx.Client() as client:

        def make_source(strategy: Strategy, now: datetime) -> Source:
            if strategy.underlying.market == Market.CRYPTO:
                return DeltaSource(client)
            return FyersSource(engine, client, now.astimezone(IST).date())

        backtester = Backtester(engine, make_source)
        recovered = False

        def work(stop: threading.Event) -> None:
            nonlocal recovered
            if not recovered:
                backtester.recover()
                recovered = True
            while not stop.is_set() and (
                backtester.step(stop) or compare_next(engine, make_source, datetime.now(UTC))
            ):
                heartbeat(NAME)

        run_until_stopped(NAME, work, every_seconds=1)
