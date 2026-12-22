"""Keeps the row of a long job up to date while it runs."""

import logging
import threading
from typing import Any

from sqlalchemy import Engine, update
from sqlalchemy.orm import Session

from trading.core.service import heartbeat

log = logging.getLogger(__name__)


class Watch:
    """Saves progress and notices a request to stop, once a second while a job runs.

    The table needs the columns id, progress, doing and cancel_requested.
    """

    def __init__(
        self, engine: Engine, table: Any, run_id: int, service: str, stop: threading.Event
    ) -> None:
        self._engine = engine
        self._table = table
        self._run_id = run_id
        self._service = service
        self._stop = stop
        self._now: tuple[float, str] = (0.0, "Starting")
        self._finished = threading.Event()
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self.cancelled = False

    def report(self, share: float, doing: str) -> None:
        self._now = (share, doing)

    def over(self, stopped: threading.Event) -> "Watch":
        """`stopped` is set when the job has to end."""
        self._stopped = stopped
        return self

    def __enter__(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def __exit__(self, *_: object) -> None:
        self._finished.set()
        assert self._thread is not None
        self._thread.join()

    def _run(self) -> None:
        table = self._table
        while not self._finished.wait(1):
            heartbeat(self._service)
            if self._stop.is_set():
                self._stopped.set()
                return
            share, doing = self._now
            try:
                with Session(self._engine) as session:
                    found = session.execute(
                        update(table)
                        .where(table.id == self._run_id)
                        .values(progress=min(int(share * 100), 99), doing=doing[:200])
                        .returning(table.cancel_requested)
                    ).first()
                    session.commit()
            except Exception:
                log.exception("could not save the progress of job %d", self._run_id)
                continue
            if found is None or found.cancel_requested:
                self.cancelled = True
                self._stopped.set()
                return
