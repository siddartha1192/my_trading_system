"""Waits for jobs on a socket and starts a separate process for each.

This runs in a container that has no network, no secrets and nothing to write to. Even code
that breaks out of its process finds nothing there.
"""

import logging
import os
import select
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path

from trading.core.service import heartbeat, run_until_stopped

log = logging.getLogger(__name__)

NAME = "sandbox"
_AT_ONCE = 6
_LONGEST_JOB = 3600.0
_ENVIRONMENT = {
    # The strategies are what runs in parallel, not the arithmetic inside them.
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "PATH": os.defpath,
}


def _serve(connection: socket.socket, room: threading.Semaphore) -> None:
    child = None
    try:
        with connection:
            child = subprocess.Popen(  # noqa: S603
                [sys.executable, "-I", "-m", "trading.sandbox.child", str(connection.fileno())],
                pass_fds=[connection.fileno()],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=_ENVIRONMENT,
                cwd="/",
                start_new_session=True,
            )
            watch = select.poll()
            watch.register(connection, select.POLLRDHUP | select.POLLHUP)
            end = time.monotonic() + _LONGEST_JOB
            while child.poll() is None and time.monotonic() < end:
                if watch.poll(200):
                    # The other side has gone, perhaps because the code took too long.
                    break
    except OSError:
        log.exception("a job could not be started")
    finally:
        if child is not None:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)  # with anything it started
            child.wait()
        room.release()


def listen(path: Path, stop: threading.Event) -> None:
    path.unlink(missing_ok=True)
    room = threading.Semaphore(_AT_ONCE)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(path))
        path.chmod(0o600)
        server.listen(32)
        server.settimeout(1)
        while not stop.is_set():
            heartbeat(NAME)
            if not room.acquire(timeout=1):
                continue
            try:
                connection, _ = server.accept()
            except TimeoutError:
                room.release()
                continue
            connection.setblocking(True)
            threading.Thread(target=_serve, args=(connection, room), daemon=True).start()


def main(path: str) -> None:
    run_until_stopped(NAME, lambda stop: listen(Path(path), stop), every_seconds=1)
