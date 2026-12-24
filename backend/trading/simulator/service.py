"""Downloads what the simulator and the Open interest page need, once, and then answers from
what is saved.

The dashboard never waits for a broker. It asks for a moment; if its prices are saved, the
answer comes at once, and otherwise one download is queued for this process. Moving the clock
within a day that is loaded, forwards or back, never leads to a call.

While the user looks at one day, the next ones are downloaded in the background, so that the
clock can run on without a wait. That gives way at once to anything the user is waiting for.
"""

import hashlib
import json
import logging
import threading
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import Engine, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from trading.backtest.definition import Underlying
from trading.backtest.history import History, HistoryError, Source, Stopped
from trading.backtest.sources import DeltaSource, FyersSource
from trading.core.config import IST
from trading.core.jobs import Watch
from trading.core.service import heartbeat, run_until_stopped
from trading.instruments.models import Market
from trading.oi.book import InterestNeed, PastBook
from trading.simulator.models import SimulatorLoad
from trading.simulator.tape import Need, Recordings, Scene, Tape

log = logging.getLogger(__name__)

NAME = "simulator"
_MOST_ATTEMPTS = 3
_KEEP_LOADS = timedelta(days=2)
_REFRESH = timedelta(minutes=30)
_IN_USE = timedelta(seconds=20)  # the dashboard asks every second while it waits

type MakeSource = Callable[[Underlying, date], Source]


class Desk:
    """Answers from what is saved. Shared by all requests to the API."""

    def __init__(self, engine: Engine, make_source: MakeSource) -> None:
        self._engine = engine
        self._make_source = make_source
        self._lock = threading.Lock()
        self._recordings = Recordings(engine)
        self._saved: dict[Market, tuple[datetime, date, History]] = {}

    def history(self, underlying: Underlying) -> History:
        """Only what is saved. Raises NotSaved for the rest."""
        now = datetime.now(UTC)
        today = now.astimezone(IST).date()
        with self._lock:
            saved = self._saved.get(underlying.market)
            if saved is None or saved[1] != today or now - saved[0] > _REFRESH:
                source = self._make_source(underlying, today)
                saved = (now, today, History(self._engine, source, today, offline=True))
                self._saved[underlying.market] = saved
                self._recordings = Recordings(self._engine)
            return saved[2]

    def book(self, underlying: Underlying) -> PastBook:
        return PastBook(self.history(underlying), self._recordings)

    def scene(self, need: Need, *, partly: bool = False) -> Scene:
        """Raises NotSaved if something has to be downloaded first."""
        return Tape(self.history(need.underlying), self._recordings).scene(need, partly=partly)


def key_of(need: Need | InterestNeed) -> str:
    return hashlib.sha256(json.dumps(need.as_json(), sort_keys=True).encode()).hexdigest()


def request_load(
    session: Session, need: Need | InterestNeed, *, again: bool = False, background: bool = False
) -> SimulatorLoad:
    """Queue a download, or find the one that was queued already.

    One that failed stays so until the user asks `again`. Trying by itself would use up a
    daily limit without anyone noticing. With `background`, nobody waits for it yet.
    """
    key, now = key_of(need), datetime.now(UTC)
    values: dict[str, Any] = {
        "status": "waiting", "progress": 0, "doing": None, "attempts": 0, "error": None,
        "finished_at": None, "cancel_requested": False,
    }  # fmt: skip
    session.execute(
        insert(SimulatorLoad)
        .values(key=key, need=need.as_json(), asked_at=now, is_background=background, **values)
        .on_conflict_do_nothing(constraint="uq_simulator_loads_key")
    )
    load = session.scalars(
        select(SimulatorLoad).where(SimulatorLoad.key == key).with_for_update()
    ).one()
    load.asked_at = now
    if not background:
        if load.is_background and load.status == "failed":
            again = True  # the user has not seen it fail
        load.is_background = False
        if load.status != "failed" or again:
            # Make way. What it has downloaded so far is kept, and it goes on later.
            session.execute(
                update(SimulatorLoad)
                .where(
                    SimulatorLoad.status == "running",
                    SimulatorLoad.is_background,
                    SimulatorLoad.id != load.id,
                )
                .values(cancel_requested=True)
            )
    finished = load.finished_at
    if load.status == "done" and finished is not None:
        if now - finished > timedelta(minutes=1):
            again = True  # it was saved once, and is needed anew, such as a list that changed
        else:
            load.status, load.error = "failed", "The broker did not give all of these prices."
    if again and load.status in ("done", "failed"):
        for name, value in values.items():
            setattr(load, name, value)
    session.commit()
    return load


def _need(saved: dict[str, Any]) -> Need | InterestNeed:
    return InterestNeed.from_json(saved) if "interest" in saved else Need.from_json(saved)


class Loader:
    """Does the downloads, one after the other."""

    def __init__(self, engine: Engine, make_source: MakeSource) -> None:
        self._engine = engine
        self._make_source = make_source

    def recover(self) -> None:
        with Session(self._engine) as session:
            stuck = SimulatorLoad.status == "running"
            session.execute(
                update(SimulatorLoad)
                .where(stuck, SimulatorLoad.attempts >= _MOST_ATTEMPTS)
                .values(status="failed", error="It was cut off three times.")
            )
            session.execute(update(SimulatorLoad).where(stuck).values(status="waiting"))
            session.commit()

    def step(self, stop: threading.Event) -> bool:
        """Do the newest request, because that is what the user is looking at now. What
        is only prepared comes after all others."""
        now = datetime.now(UTC)
        with Session(self._engine) as session:
            session.execute(
                delete(SimulatorLoad).where(
                    or_(
                        SimulatorLoad.asked_at < now - _KEEP_LOADS,
                        # Nobody waits for it any more, so it should not cost any calls.
                        (SimulatorLoad.status == "waiting")
                        & (SimulatorLoad.asked_at < now - _IN_USE),
                    )
                )
            )
            load = session.scalar(
                select(SimulatorLoad)
                .where(SimulatorLoad.status == "waiting")
                .order_by(SimulatorLoad.is_background, SimulatorLoad.asked_at.desc())
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if load is None:
                session.commit()
                return False
            load.status, load.attempts = "running", load.attempts + 1
            load_id, need = load.id, _need(load.need)
            session.commit()

        watch = Watch(self._engine, SimulatorLoad, load_id, NAME, stop)
        values: dict[str, Any]
        try:
            today = datetime.now(IST).date()
            source = self._make_source(need.underlying, today)
            history = History(self._engine, source, today)
            with watch.over(history.stopped):
                recordings = Recordings(self._engine)
                if isinstance(need, InterestNeed):
                    PastBook(history, recordings).download(need, watch.report)
                else:
                    Tape(history, recordings).scene(need, progress=watch.report)
            values = {"status": "done", "progress": 100, "finished_at": func.now()}
            log.info("loaded %s %s in %d calls", need.underlying, need.day, history.downloads)
        except Stopped:
            values = {
                "status": "waiting",
                "attempts": SimulatorLoad.attempts - 1,
                "cancel_requested": False,
            }
        except HistoryError as exc:
            values = {"status": "failed", "error": str(exc), "finished_at": func.now()}
        except Exception:
            log.exception("load %d failed", load_id)
            values = {
                "status": "failed",
                "error": "Something went wrong. The server log has details.",
                "finished_at": func.now(),
            }
        with Session(self._engine) as session:
            session.execute(
                update(SimulatorLoad)
                .where(SimulatorLoad.id == load_id)
                .values(doing=None, **values)
            )
            session.commit()
        return True


def make_source(engine: Engine, client: httpx.Client) -> MakeSource:
    # One for all downloads, because it counts the calls. A whole chain is about 80 of them.
    # In 5 minutes this makes at most 3,300 calls, which is half of what Delta allows.
    delta = DeltaSource(client, burst=300, ahead=1)

    def make(underlying: Underlying, today: date) -> Source:
        if underlying.market == Market.CRYPTO:
            return delta
        return FyersSource(engine, client, today)

    return make


def main(engine: Engine) -> None:
    with httpx.Client() as client:
        loader = Loader(engine, make_source(engine, client))
        recovered = False

        def work(stop: threading.Event) -> None:
            nonlocal recovered
            if not recovered:
                loader.recover()
                recovered = True
            while not stop.is_set() and loader.step(stop):
                heartbeat(NAME)

        run_until_stopped(NAME, work, every_seconds=0.3)
