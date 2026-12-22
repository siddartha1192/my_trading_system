"""Runs tests of code strategies and searches for their best inputs, one at a time."""

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import Engine, func, select, update
from sqlalchemy.orm import Session

from trading.backtest.history import HistoryError, Stopped
from trading.core.jobs import Watch
from trading.core.service import heartbeat, run_until_stopped
from trading.lab.models import LabRun, LabVersion
from trading.lab.prices import BarStore
from trading.lab.run import prepare, test
from trading.lab.search import Search
from trading.lab.settings import SearchSettings, TestSettings
from trading.sandbox.client import Sandbox, SandboxDown, StrategyFailed

log = logging.getLogger(__name__)

NAME = "lab"
_MOST_ATTEMPTS = 3


class LabWorker:
    def __init__(
        self,
        engine: Engine,
        make_store: Callable[[], BarStore],
        make_box: Callable[[], Sandbox] = Sandbox,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        pause: float = 15,  # seconds before another try when the sandbox is down
    ) -> None:
        self._engine = engine
        self._pause = pause
        self._make_store = make_store
        self._make_box = make_box
        self._clock = clock

    def recover(self) -> None:
        """Queue work again that was cut off when this process last ended."""
        with Session(self._engine) as session:
            session.execute(
                update(LabRun)
                .where(LabRun.status == "running", LabRun.attempts >= _MOST_ATTEMPTS)
                .values(status="failed", error="It was cut off three times. Try a shorter period.")
            )
            session.execute(
                update(LabRun).where(LabRun.status == "running").values(status="waiting")
            )
            session.commit()

    def step(self, stop: threading.Event) -> bool:
        with Session(self._engine) as session:
            run = session.scalar(
                select(LabRun)
                .where(LabRun.status == "waiting")
                .order_by(LabRun.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if run is None:
                return False
            run.status, run.attempts = "running", run.attempts + 1
            run.progress, run.doing = 0, "Starting"
            code = session.get_one(LabVersion, run.version_id).code
            session.commit()
            run_id, kind, settings, attempt = run.id, run.kind, run.settings, run.attempts
        watch = Watch(self._engine, LabRun, run_id, NAME, stop)
        store = self._make_store()
        values: dict[str, Any]
        try:
            with watch.over(store.stopped):
                if kind == "search":
                    result = self._search(code, SearchSettings(**settings), store, watch)
                else:
                    result = self._test(code, TestSettings(**settings), store, watch)
                    result["versions_tried"] = self._tried(run_id)
            values = {"status": "done", "result": result, "progress": 100}
        except Stopped:
            values = {"status": "cancelled" if watch.cancelled else "waiting"}
        except SandboxDown as exc:
            if attempt < _MOST_ATTEMPTS:
                stop.wait(self._pause)
                values = {"status": "waiting"}
            else:
                values = {"status": "failed", "error": f"{exc}. Try again in a minute."}
        except (HistoryError, StrategyFailed, ValueError) as exc:
            values = {"status": "failed", "error": str(exc)}
        except Exception:
            log.exception("lab run %d failed", run_id)
            values = {
                "status": "failed",
                "error": "Something went wrong. The server log has details.",
            }
        if values["status"] == "waiting" and stop.is_set():
            values["attempts"] = LabRun.attempts - 1  # a restart is not its fault
        else:
            values["finished_at"] = self._clock()
        with Session(self._engine) as session:
            session.execute(update(LabRun).where(LabRun.id == run_id).values(doing=None, **values))
            session.commit()
        log.info("lab run %d: %s", run_id, values["status"])
        return True

    def _test(
        self, code: str, settings: TestSettings, store: BarStore, watch: Watch
    ) -> dict[str, Any]:
        item, bars = prepare(
            self._engine,
            store,
            settings,
            self._clock(),
            lambda share, doing: watch.report(share * 0.5, doing),
        )
        with self._make_box() as box:
            box.load(code)
            box.prices(bars)
            return test(box, code, item, bars, settings, watch.report)

    def _search(
        self, code: str, settings: SearchSettings, store: BarStore, watch: Watch
    ) -> dict[str, Any]:
        item, bars = prepare(
            self._engine,
            store,
            settings,
            self._clock(),
            lambda share, doing: watch.report(share * 0.1, doing),
        )

        def ready() -> Sandbox:
            box = self._make_box().__enter__()
            box.load(code)
            box.prices(bars)
            return box

        return Search(ready, item, bars, settings, store.stopped, watch.report).run()

    def _tried(self, run_id: int) -> int:
        """How many different tests this strategy has had, with this one."""
        with Session(self._engine) as session:
            strategy = (
                select(LabVersion.strategy_id)
                .join(LabRun, LabRun.version_id == LabVersion.id)
                .where(LabRun.id == run_id)
                .scalar_subquery()
            )
            return (
                session.scalar(
                    select(func.count(func.distinct(func.row(LabRun.version_id, LabRun.settings))))
                    .join(LabVersion, LabVersion.id == LabRun.version_id)
                    .where(
                        LabVersion.strategy_id == strategy,
                        LabRun.kind == "test",
                        (LabRun.status == "done") | (LabRun.id == run_id),
                    )
                )
                or 1
            )


def main(engine: Engine) -> None:
    with httpx.Client() as client:
        worker = LabWorker(engine, lambda: BarStore(engine, client))
        recovered = False

        def work(stop: threading.Event) -> None:
            nonlocal recovered
            if not recovered:
                worker.recover()
                recovered = True
            while not stop.is_set() and worker.step(stop):
                heartbeat(NAME)

        run_until_stopped(NAME, work, every_seconds=1)
