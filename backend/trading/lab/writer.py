"""Answers what the user asks the AI, and only keeps code that works.

New code is run on made-up prices first. If it fails, or uses prices from the future, the AI
gets the message and corrects it, a few times at most.
"""

import json
import logging
import threading
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError
from sqlalchemy import Engine, func, select, update
from sqlalchemy.orm import Session

from trading.backtest.definition import Strategy
from trading.backtest.models import SavedStrategy
from trading.core.service import heartbeat, run_until_stopped
from trading.lab import ai, guide
from trading.lab.ai import Ai, AiBusy, AiFailed, Turn
from trading.lab.models import LabMessage, LabRun, LabStrategy, LabVersion
from trading.lab.trial import try_out
from trading.sandbox.client import Sandbox, SandboxDown

log = logging.getLogger(__name__)

NAME = "ai-writer"
_CORRECTIONS = 4
_MOST_ATTEMPTS = 3
_REMEMBERED = 12  # earlier messages
_LISTS = ("rules", "assumptions", "unsupported", "questions")


class Writer:
    def __init__(
        self,
        engine: Engine,
        connect: Callable[[Session], Ai | None] = ai.connect,
        make_box: Callable[[], Sandbox] = Sandbox,
    ) -> None:
        self._engine = engine
        self._connect = connect
        self._make_box = make_box
        self._system = guide.instructions()

    def recover(self) -> None:
        with Session(self._engine) as session:
            session.execute(
                update(LabMessage)
                .where(LabMessage.state == "working")
                .values(state="waiting", doing=None)
            )
            session.commit()

    def step(self) -> bool:
        """Answer the oldest request, if there is one."""
        with Session(self._engine) as session:
            request = session.scalar(
                select(LabMessage)
                .where(LabMessage.state == "waiting")
                .order_by(LabMessage.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if request is None:
                return False
            request.state, request.attempts = "working", request.attempts + 1
            request.doing = "Reading your request"
            session.commit()
            request_id, attempts = request.id, request.attempts
        try:
            self._answer(request_id)
        except AiBusy as exc:
            if attempts < _MOST_ATTEMPTS:
                self._set(request_id, state="waiting", doing=f"{exc}. Trying again")
                threading.Event().wait(2.0 * attempts)
            else:
                self._set(request_id, state="failed", doing=None, error=f"{exc}. Try again later")
        except AiFailed as exc:
            self._set(request_id, state="failed", doing=None, error=str(exc))
        except SandboxDown as exc:
            error = f"{exc}. Try again in a minute"
            self._set(request_id, state="failed", doing=None, error=error)
        except Exception:
            log.exception("request %d could not be answered", request_id)
            error = "Something went wrong. The server log has details"
            self._set(request_id, state="failed", doing=None, error=error)
        return True

    def _set(self, request_id: int, **values: Any) -> bool:
        """Returns False if the user has cancelled it."""
        heartbeat(NAME)
        with Session(self._engine) as session:
            found = session.execute(
                update(LabMessage)
                .where(LabMessage.id == request_id, LabMessage.state == "working")
                .values(**values)
                .returning(LabMessage.id)
            ).first()
            session.commit()
        return found is not None

    def _answer(self, request_id: int) -> None:
        with Session(self._engine) as session:
            claude = self._connect(session)
            if claude is None:
                raise AiFailed("Add an AI key under AI settings first")
            turns = _conversation(session, session.get_one(LabMessage, request_id))
        tokens_in = tokens_out = 0
        self._set(request_id, doing="Working out the rules and writing the code")
        problem: str | None = None
        for attempt in range(_CORRECTIONS + 1):
            answer = claude.ask(self._system, turns, guide.ANSWER)
            tokens_in, tokens_out = tokens_in + answer.tokens_in, tokens_out + answer.tokens_out
            data = answer.data
            if not self._set(
                request_id,
                doing="Trying the strategy on made-up prices",
                tokens_in=tokens_in,
                tokens_out=tokens_out,
            ):
                return  # cancelled
            inputs: list[dict[str, Any]] = []
            strategy: Strategy | None = None
            if data["kind"] == "code":
                with self._make_box() as box:
                    tried = try_out(box, data["code"])
                inputs, problem = tried.inputs, tried.problem
                if problem is None and not tried.trades and not attempt:
                    problem = (
                        "It runs, but never trades on three made-up markets of 1,000 to 5,000 bars."
                        " Check that the conditions can be true at the same time and that nothing"
                        " stays NaN. If such rare trades are what the user asked for, give the same"
                        " code again and tell them."
                    )
            elif data["kind"] == "options":
                try:
                    strategy = Strategy.model_validate_json(data["options"])
                    problem = None
                except ValidationError as exc:
                    problem = "; ".join(
                        f"{'.'.join(map(str, item['loc']))}: {item['msg']}"
                        for item in exc.errors()[:6]
                    )
            else:
                problem = None
            if problem is None:
                self._save(request_id, data, inputs, strategy, tokens_in, tokens_out)
                return
            log.info("request %d, answer %d: %s", request_id, attempt + 1, problem[:200])
            self._set(request_id, doing=f"Correcting a mistake, try {attempt + 2}")
            turns = [
                *turns,
                {"role": "assistant", "content": answer.content},
                {
                    "role": "user",
                    "content": f"The platform tried it and found this problem:\n\n{problem}\n\n"
                    "Correct it and give the complete answer again. The user has not seen the"
                    " previous one, so do not mention it.",
                },
            ]
        raise AiFailed(
            f"The AI could not write working code in {_CORRECTIONS + 1} tries. The last"
            f" problem was: {problem}. Describing the strategy in smaller steps can help"
        )

    def _save(
        self,
        request_id: int,
        data: dict[str, Any],
        inputs: list[dict[str, Any]],
        options: Strategy | None,
        tokens_in: int,
        tokens_out: int,
    ) -> None:
        with Session(self._engine) as session:
            request = session.get_one(LabMessage, request_id, with_for_update=True)
            if request.state != "working":
                return
            strategy = session.get_one(LabStrategy, request.strategy_id, with_for_update=True)
            name = data["name"].strip()[:80]
            answer = LabMessage(
                strategy_id=strategy.id,
                role="ai",
                text=data["reply"],
                state="done",
                tokens_in=tokens_in,
                tokens_out=tokens_out,
            )
            if data["kind"] == "code":
                first = session.scalar(
                    select(LabVersion.id).where(LabVersion.strategy_id == strategy.id).limit(1)
                )
                if first is None and name:
                    strategy.name = name
                version = add_version(
                    session,
                    strategy.id,
                    data["code"],
                    inputs,
                    "ai",
                    {"summary": data["reply"], **{key: data[key] for key in _LISTS}},
                )
                answer.version_id = version.id
            elif options is not None:
                saved = SavedStrategy(
                    name=_free_name(session, name or strategy.name),
                    definition=options.model_dump(mode="json"),
                )
                session.add(saved)
                session.flush()
                answer.option_strategy_id = saved.id
            if data["kind"] != "code":
                answer.source = json.dumps({key: data[key] for key in _LISTS})
            session.add(answer)
            request.state, request.doing = "done", None
            session.commit()


def add_version(
    session: Session,
    strategy_id: int,
    code: str,
    inputs: list[dict[str, Any]],
    origin: str,
    notes: dict[str, Any],
) -> LabVersion:
    number = session.scalar(
        select(func.max(LabVersion.number)).where(LabVersion.strategy_id == strategy_id)
    )
    version = LabVersion(
        strategy_id=strategy_id,
        number=(number or 0) + 1,
        origin=origin,
        code=code,
        inputs=inputs,
        notes=notes,
    )
    session.add(version)
    session.flush()
    return version


def _free_name(session: Session, name: str) -> str:
    taken = set(
        session.scalars(select(SavedStrategy.name).where(SavedStrategy.name.startswith(name[:70])))
    )
    number, wanted = 1, name
    while wanted in taken:
        number += 1
        wanted = f"{name[:74]} {number}"
    return wanted


def _conversation(session: Session, request: LabMessage) -> list[Turn]:
    """Earlier messages as text, and then the request with all it needs."""
    earlier = session.scalars(
        select(LabMessage)
        .where(LabMessage.strategy_id == request.strategy_id, LabMessage.id < request.id)
        .where(LabMessage.state == "done")
        .order_by(LabMessage.id.desc())
        .limit(_REMEMBERED)
    ).all()
    parts = []
    if earlier:
        lines = [
            f"{'User' if item.role == 'user' else 'You'}: {item.text}" for item in reversed(earlier)
        ]
        parts.append("<earlier_messages>\n" + "\n\n".join(lines) + "\n</earlier_messages>")
    version = session.scalar(
        select(LabVersion)
        .where(LabVersion.strategy_id == request.strategy_id)
        .order_by(LabVersion.number.desc())
        .limit(1)
    )
    if version is not None:
        parts.append(f"<current_code version='{version.number}'>\n{version.code}\n</current_code>")
        run = session.scalar(
            select(LabRun)
            .where(LabRun.version_id == version.id, LabRun.status.in_(("done", "failed")))
            .order_by(LabRun.id.desc())
            .limit(1)
        )
        if run is not None:
            parts.append(f"<last_{run.kind}>\n{json.dumps(_figures(run))}\n</last_{run.kind}>")
    if request.source:
        parts.append(f"<script>\n{request.source}\n</script>")
    parts.append(f"<request>\n{request.text}\n</request>")
    return [{"role": "user", "content": "\n\n".join(parts)}]


def _figures(run: LabRun) -> dict[str, Any]:
    """The parts of a result that help to explain it."""
    if run.result is None:
        return {"error": run.error}
    keys = (
        "name", "first_day", "last_day", "values", "summary", "months", "sides", "reasons",
        "halves", "checks", "best", "start", "parts", "neighbours",
    )  # fmt: skip
    found = {key: run.result[key] for key in keys if key in run.result}
    settings = {
        key: run.settings.get(key)
        for key in ("timeframe", "trade_as", "direction", "close_at", "slippage_pct")
    }
    return {"settings": settings, **found}


def main(engine: Engine) -> None:
    writer = Writer(engine)
    recovered = False

    def work(stop: threading.Event) -> None:
        nonlocal recovered
        if not recovered:
            writer.recover()
            recovered = True
        while not stop.is_set() and writer.step():
            heartbeat(NAME)

    run_until_stopped(NAME, work, every_seconds=1)
