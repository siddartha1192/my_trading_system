import logging
import signal
import threading
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger(__name__)


def heartbeat(name: str) -> None:
    """Show the container health check that work is still getting done."""
    Path(f"/tmp/{name}-heartbeat").touch()  # noqa: S108


def run_until_stopped(
    name: str, work: Callable[[threading.Event], None], *, every_seconds: float
) -> None:
    """Call `work` repeatedly until the process is asked to stop.

    An error is logged and the next call goes ahead, so a database restart heals by
    itself. If errors persist the heartbeat goes stale and the container shows unhealthy.
    """
    stop = threading.Event()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signal_number, lambda *_: stop.set())
    while not stop.is_set():
        try:
            work(stop)
            heartbeat(name)
        except Exception:
            log.exception("%s failed; trying again", name)
        stop.wait(every_seconds)
