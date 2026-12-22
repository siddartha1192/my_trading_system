"""Answers the user's questions, one at a time.

The AI gets the question and a list of look-up functions. It asks for look-ups, gets their
results, and goes on until it can answer. Everything it can call is in `tools`, where nothing
can place, change or save anything.
"""

import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any, Protocol

import httpx
from sqlalchemy import Engine, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from trading.alerts.service import raise_alert
from trading.copilot import guide, tools
from trading.copilot.figures import Known, unknown
from trading.copilot.models import CopilotChat, CopilotDraft, CopilotQuestion, CopilotSettings
from trading.core.config import IST
from trading.core.service import heartbeat, run_until_stopped
from trading.instruments.models import Market
from trading.lab import ai
from trading.lab.ai import AiBusy, AiFailed, Reply, Turn
from trading.market_data.calendar import is_trading_day
from trading.orders.models import Account

log = logging.getLogger(__name__)

NAME = "copilot"
_MOST_STEPS = 12  # each can hold several look-ups
_MOST_ATTEMPTS = 3
_REMEMBERED = 10  # earlier questions of the same conversation
BRIEF_AT = time(8, 40)
_BRIEF_UNTIL = time(12)  # later in the day it would be no morning brief


class Talker(Protocol):
    def talk(
        self, system: str, turns: list[Turn], tools: list[dict[str, Any]], *, may_call: bool
    ) -> Reply: ...


@dataclass
class Spent:
    tokens_in: int = 0
    tokens_out: int = 0

    def add(self, reply: Reply) -> None:
        self.tokens_in += reply.tokens_in
        self.tokens_out += reply.tokens_out


class _Cancelled(Exception):
    pass


def used_today(session: Session, now: datetime) -> int:
    """Tokens since midnight in India."""
    start = datetime.combine(now.astimezone(IST).date(), time(), IST)
    return int(
        session.scalar(
            select(
                func.coalesce(func.sum(CopilotQuestion.tokens_in + CopilotQuestion.tokens_out), 0)
            ).where(CopilotQuestion.created_at >= start)
        )
        or 0
    )


def start_brief(session: Session, settings: CopilotSettings, now: datetime) -> int | None:
    """Ask for the brief of this day, unless it was asked for before. The caller commits."""
    day = now.astimezone(IST).date()
    chat_id = session.scalar(
        insert(CopilotChat)
        .values(
            owner=settings.agreed_by,
            title=f"{guide.BRIEF_TITLE}, {day.day} {day:%b %Y}",
            brief_day=day,
        )
        .on_conflict_do_nothing()
        .returning(CopilotChat.id)
    )
    if chat_id is not None:
        session.add(CopilotQuestion(chat_id=chat_id, text=guide.BRIEF))
    return chat_id


class Copilot:
    def __init__(
        self,
        engine: Engine,
        prices: tools.Prices,
        connect: Callable[[Session], Talker | None] = ai.connect,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        pause: Callable[[float], Any] = threading.Event().wait,
    ) -> None:
        self._engine = engine
        self._prices = prices
        self._connect = connect
        self._clock = clock
        self._pause = pause
        self._tools = tools.described()

    def recover(self) -> None:
        with Session(self._engine) as session:
            session.execute(
                update(CopilotQuestion)
                .where(CopilotQuestion.state == "working")
                .values(state="waiting", doing=None)
            )
            session.commit()

    def step(self) -> bool:
        """Answer the oldest question, if there is one."""
        with Session(self._engine) as session:
            self._brief_if_due(session)
            question = session.scalar(
                select(CopilotQuestion)
                .where(CopilotQuestion.state == "waiting")
                .order_by(CopilotQuestion.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if question is None:
                return False
            question.state, question.attempts = "working", question.attempts + 1
            question.doing = "Reading your question"
            session.commit()
            number, attempts = question.id, question.attempts
        try:
            self._answer(number)
        except _Cancelled:
            pass
        except AiBusy as exc:
            if attempts < _MOST_ATTEMPTS:
                self._set(number, state="waiting", doing=f"{exc}. Trying again")
                self._pause(2.0 * attempts)
            else:
                self._fail(number, f"{exc}. Try again later")
        except AiFailed as exc:
            self._fail(number, str(exc))
        except Exception:
            log.exception("question %d could not be answered", number)
            self._fail(number, "Something went wrong. The server log has details")
        return True

    def _brief_if_due(self, session: Session) -> None:
        local = self._clock().astimezone(IST)
        if not BRIEF_AT <= local.time() < _BRIEF_UNTIL:
            return
        settings = session.get(CopilotSettings, 1)
        if settings is None or not settings.is_on or not settings.brief_on:
            return
        markets = set(session.scalars(select(Account.market).where(Account.is_active)))
        if not is_trading_day(local.date()) and Market.CRYPTO not in markets:
            return
        if start_brief(session, settings, self._clock()) is not None:
            session.commit()

    def _fail(self, number: int, error: str) -> None:
        self._set(number, state="failed", doing=None, error=error, finished_at=self._clock())

    def _set(self, number: int, **values: Any) -> None:
        """Raises _Cancelled if the user no longer waits for the answer."""
        heartbeat(NAME)
        with Session(self._engine) as session:
            found = session.execute(
                update(CopilotQuestion)
                .where(CopilotQuestion.id == number, CopilotQuestion.state == "working")
                .values(**values)
                .returning(CopilotQuestion.id)
            ).first()
            session.commit()
        if found is None and values.get("state") is None:
            raise _Cancelled

    def _answer(self, number: int) -> None:
        with Session(self._engine) as session:
            settings = session.get(CopilotSettings, 1)
            if settings is None or not settings.is_on:
                raise AiFailed("The co-pilot is switched off")
            talker = self._connect(session)
            if talker is None:
                raise AiFailed("Add an AI key under Strategy lab, AI settings first")
            question = session.get_one(CopilotQuestion, number)
            chat = session.get_one(CopilotChat, question.chat_id)
            left = settings.daily_tokens - used_today(session, self._clock())
            # What an earlier, broken-off attempt has used stays counted.
            spent = Spent(question.tokens_in, question.tokens_out)
            before = spent.tokens_in + spent.tokens_out
            turns, known = _conversation(session, question, chat, self._clock())
        desk = tools.open_desk(self._engine, self._prices, self._clock())
        looked_at: list[dict[str, Any]] = []
        was_checked = False
        try:
            for step in range(_MOST_STEPS + 1):
                if spent.tokens_in + spent.tokens_out - before >= left:
                    raise AiFailed(
                        "Today's limit for the co-pilot is reached. You can raise it in its"
                        " settings, or ask again tomorrow"
                    )
                may_call = step < _MOST_STEPS
                reply = talker.talk(guide.INSTRUCTIONS, turns, self._tools, may_call=may_call)
                spent.add(reply)
                self._set(number, tokens_in=spent.tokens_in, tokens_out=spent.tokens_out)
                turns.append({"role": "assistant", "content": reply.content})
                if reply.calls and may_call:
                    results = self._look_up(number, desk, reply, looked_at, known)
                    if step == _MOST_STEPS - 1:
                        results.append({"type": "text", "text": guide.NO_MORE})
                    turns.append({"role": "user", "content": results})
                    continue
                if not may_call and not reply.text:
                    break
                if not reply.text:
                    raise AiBusy("The AI gave an empty answer")
                missing = unknown(reply.text, known)
                if missing and may_call and not was_checked:
                    was_checked = True
                    self._set(number, doing="Checking the figures")
                    wanted = guide.CHECK_FIGURES.format(figures=", ".join(missing[:20]))
                    turns.append({"role": "user", "content": wanted})
                    continue
                self._save(number, reply.text, missing, looked_at, desk.drafts)
                return
        finally:
            desk.session.close()
        raise AiFailed("This needed too many look-ups. Ask about one thing at a time")

    def _look_up(
        self,
        number: int,
        desk: tools.Desk,
        reply: Reply,
        looked_at: list[dict[str, Any]],
        known: Known,
    ) -> list[dict[str, Any]]:
        results = []
        for call in reply.calls:
            tool = tools.TOOLS.get(call.name)
            self._set(number, doing=tool.doing if tool else "Looking something up")
            desk.now = self._clock()
            found, ok = tools.use(desk, call.name, call.input)
            known.add(found)
            looked_at.append(
                {
                    "name": call.name,
                    "label": tool.doing if tool else call.name,
                    "input": call.input if len(json.dumps(call.input)) <= 4000 else None,
                    "ok": ok,
                }
            )
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": call.id,
                    "content": found,
                    "is_error": not ok,
                }
            )
        self._set(number, doing="Thinking about what was found")
        return results

    def _save(
        self,
        number: int,
        answer: str,
        missing: list[str],
        looked_at: list[dict[str, Any]],
        drafts: list[tools.Draft],
    ) -> None:
        with Session(self._engine) as session:
            question = session.get_one(CopilotQuestion, number, with_for_update=True)
            if question.state != "working":
                return
            question.state, question.doing, question.answer = "done", None, answer
            question.unchecked, question.looked_at = missing, looked_at
            question.finished_at = self._clock()
            for draft in drafts:
                session.add(
                    CopilotDraft(
                        question_id=number, kind=draft.kind, body=draft.body, preview=draft.preview
                    )
                )
            chat = session.get_one(CopilotChat, question.chat_id)
            if chat.brief_day is not None and question.text == guide.BRIEF:
                raise_alert(session, chat.title, answer.replace("**", ""))
            session.commit()


def _conversation(
    session: Session, question: CopilotQuestion, chat: CopilotChat, now: datetime
) -> tuple[list[Turn], Known]:
    """Earlier questions with their answers, and then this one.

    What was looked up for earlier answers is left out. It is out of date, and the AI has to
    look again instead of repeating old figures.
    """
    earlier = session.scalars(
        select(CopilotQuestion)
        .where(
            CopilotQuestion.chat_id == question.chat_id,
            CopilotQuestion.id < question.id,
            CopilotQuestion.state == "done",
        )
        .order_by(CopilotQuestion.id.desc())
        .limit(_REMEMBERED)
    ).all()
    turns: list[Turn] = []
    known = Known()
    for item in reversed(earlier):
        turns.append({"role": "user", "content": item.text})
        turns.append({"role": "assistant", "content": item.answer or ""})
        # A follow-up may mention them again.
        known.add(f"{item.text} {item.answer}")
    local = now.astimezone(IST)
    parts = [f"It is {local:%A} {local.day} {local:%B %Y}, {local:%H:%M} in India."]
    if earlier and now - earlier[0].created_at > timedelta(minutes=1):
        parts.append("Time has passed since the last answer, so its figures may be old.")
    if question.page:
        parts.append(f"The user asks this from: {question.page}.")
    is_brief = chat.brief_day is not None and question.text == guide.BRIEF
    parts.append(f"{question.text}\n\n{guide.BRIEF_DETAILS}" if is_brief else question.text)
    turns.append({"role": "user", "content": "\n\n".join(parts)})
    known.add(question.text)
    return turns, known


def main(engine: Engine) -> None:
    with httpx.Client() as client:
        copilot = Copilot(engine, tools.Prices(engine, client))
        copilot.recover()

        def work(stop: threading.Event) -> None:
            while not stop.is_set() and copilot.step():
                heartbeat(NAME)

        run_until_stopped(NAME, work, every_seconds=1)
