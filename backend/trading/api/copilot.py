"""Questions to the AI co-pilot, its answers and its drafts."""

import re
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from trading.api.deps import CurrentUser, Db
from trading.copilot.models import CopilotChat, CopilotDraft, CopilotQuestion, CopilotSettings
from trading.copilot.service import start_brief, used_today
from trading.core.audit import record
from trading.core.config import IST
from trading.lab.models import AiSettings

router = APIRouter(prefix="/copilot", tags=["copilot"])

_ACTIVE = ("waiting", "working")
_SILENT_AFTER = timedelta(seconds=30)
_LISTED = 50

# What the AI is told about where a question comes from. A path that is not here is left out,
# so nothing else from the address bar can get into a question.
_PAGES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(pattern), about)
    for pattern, about in (
        (r"/", "the overview page"),
        (r"/market-data", "the page with logins and live prices"),
        (r"/scanner", "the list of stock scans"),
        (r"/scanner/(\d+)", "the page of scan {0}"),
        (r"/trading", "the page with open and closed trades"),
        (r"/trading/new", "the form for a new order"),
        (r"/trading/orders", "the order history"),
        (r"/trading/accounts", "the page with accounts and limits"),
        (r"/risk", "the live risk page"),
        (r"/risk/days", "the daily report"),
        (r"/risk/history", "the page with past results"),
        (r"/trading/strategies", "the option strategies that trade by themselves"),
        (r"/trading/strategies/(\d+)", "the page of running option strategy {0}"),
        (r"/backtests", "the list of option strategies"),
        (r"/backtests/(\d+)", "the page of option strategy {0}"),
        (r"/backtests/runs/(\d+)", "the report of test {0} (kind options)"),
        (r"/lab", "the list of strategies in the Strategy lab"),
        (r"/lab/(\d+)", "the page of strategy {0} in the Strategy lab"),
        (r"/lab/runs/(\d+)", "the report of test {0} (kind code)"),
        (r"/signals", "the page with TradingView signals"),
        (r"/signals/(\d+)", "the page of TradingView signal {0}"),
    )
]

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class SettingsOut(BaseModel):
    has_key: bool
    model: str | None
    is_on: bool
    agreed_by: str | None
    agreed_at: datetime | None
    brief_on: bool
    daily_tokens: int
    used_today: int


class SettingsIn(BaseModel):
    is_on: bool
    # The page shows what is sent to the AI service. It has to be agreed to once.
    agrees: bool = False
    brief_on: bool = False
    daily_tokens: Annotated[int, Field(ge=50_000, le=50_000_000)] = 1_000_000


class AskIn(BaseModel):
    text: Text
    path: Annotated[str, StringConstraints(max_length=300)] | None = None


class DraftOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: str
    body: dict[str, Any]
    preview: dict[str, Any]
    created_at: datetime
    group_id: int | None


class LookOut(BaseModel):
    label: str
    ok: bool


class QuestionOut(BaseModel):
    id: int
    text: str
    state: str
    doing: str | None
    answer: str | None
    error: str | None
    looked_at: list[LookOut]
    unchecked: list[str]
    drafts: list[DraftOut]
    tokens: int
    created_at: datetime
    is_stuck: bool  # nothing has picked it up, so the co-pilot is probably not running


class ChatRow(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    brief_day: date | None
    created_at: datetime


class ChatOut(ChatRow):
    questions: list[QuestionOut]


@router.get("/settings")
def settings(db: Db) -> SettingsOut:
    row, key = db.get(CopilotSettings, 1), db.get(AiSettings, 1)
    return SettingsOut(
        has_key=key is not None,
        model=key.model_name if key else None,
        is_on=row is not None and row.is_on,
        agreed_by=row.agreed_by if row else None,
        agreed_at=row.agreed_at if row else None,
        brief_on=row is not None and row.brief_on,
        daily_tokens=row.daily_tokens if row else 1_000_000,
        used_today=used_today(db, datetime.now(UTC)),
    )


@router.put("/settings")
def change_settings(db: Db, user: CurrentUser, body: SettingsIn) -> SettingsOut:
    row = db.get(CopilotSettings, 1)
    if body.is_on:
        if db.get(AiSettings, 1) is None:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "Add an AI key under Strategy lab, AI settings first"
            )
        if not body.agrees and (row is None or not row.is_on):
            raise HTTPException(
                status.HTTP_409_CONFLICT, "Agree first to what is sent to the AI service"
            )
    if row is None:
        row = CopilotSettings(id=1, is_on=False, agreed_by=user.email, agreed_at=datetime.now(UTC))
        db.add(row)
    if body.is_on and not row.is_on:
        row.agreed_by, row.agreed_at = user.email, datetime.now(UTC)
    row.is_on, row.brief_on, row.daily_tokens = body.is_on, body.brief_on, body.daily_tokens
    if not body.is_on:
        db.execute(
            update(CopilotQuestion)
            .where(CopilotQuestion.state.in_(_ACTIVE))
            .values(state="cancelled", doing=None)
        )
    record(
        db, user.email, "copilot.settings", on=row.is_on, brief=row.brief_on,
        daily_tokens=row.daily_tokens,
    )  # fmt: skip
    db.commit()
    return settings(db)


def _on(db: Session) -> CopilotSettings:
    row = db.get(CopilotSettings, 1)
    if row is None or not row.is_on:
        raise HTTPException(status.HTTP_409_CONFLICT, "Switch the co-pilot on in its settings")
    if used_today(db, datetime.now(UTC)) >= row.daily_tokens:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Today's limit for the co-pilot is reached. You can raise it in its settings",
        )
    return row


def _chat(db: Session, owner: str, chat_id: int, *, lock: bool = False) -> CopilotChat:
    chat = db.get(CopilotChat, chat_id, with_for_update=lock)
    if chat is None or chat.owner != owner or chat.removed_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such conversation")
    return chat


def _page(path: str | None) -> str | None:
    for pattern, about in _PAGES:
        if path is not None and (match := pattern.fullmatch(path)):
            return about.format(*match.groups())
    return None


def _ask(db: Session, chat: CopilotChat, body: AskIn) -> None:
    db.add(CopilotQuestion(chat_id=chat.id, text=body.text, page=_page(body.path)))


def _out(db: Session, chat: CopilotChat) -> ChatOut:
    rows = db.scalars(
        select(CopilotQuestion)
        .where(CopilotQuestion.chat_id == chat.id)
        .order_by(CopilotQuestion.id)
    ).all()
    drafts: dict[int, list[DraftOut]] = {row.id: [] for row in rows}
    for draft in db.scalars(
        select(CopilotDraft)
        .where(CopilotDraft.question_id.in_(list(drafts)))
        .order_by(CopilotDraft.id)
    ):
        drafts[draft.question_id].append(DraftOut.model_validate(draft))
    now = datetime.now(UTC)
    return ChatOut(
        **ChatRow.model_validate(chat).model_dump(),
        questions=[
            QuestionOut(
                id=row.id,
                text=row.text,
                state=row.state,
                doing=row.doing,
                answer=row.answer,
                error=row.error,
                looked_at=[LookOut(label=item["label"], ok=item["ok"]) for item in row.looked_at],
                unchecked=row.unchecked,
                drafts=drafts[row.id],
                tokens=row.tokens_in + row.tokens_out,
                created_at=row.created_at,
                is_stuck=row.state == "waiting"
                and not row.attempts
                and now - row.created_at > _SILENT_AFTER,
            )
            for row in rows
        ],
    )


@router.get("/chats")
def chats(db: Db, user: CurrentUser) -> list[ChatRow]:
    rows = db.scalars(
        select(CopilotChat)
        .where(CopilotChat.owner == user.email, CopilotChat.removed_at.is_(None))
        .order_by(CopilotChat.id.desc())
        .limit(_LISTED)
    )
    return [ChatRow.model_validate(row) for row in rows]


@router.post("/chats", status_code=status.HTTP_201_CREATED)
def start(db: Db, user: CurrentUser, body: AskIn) -> ChatOut:
    _on(db)
    title = " ".join(body.text.split())
    chat = CopilotChat(
        owner=user.email, title=title if len(title) <= 80 else f"{title[:79].rstrip()}…"
    )
    db.add(chat)
    db.flush()
    _ask(db, chat, body)
    db.commit()
    return _out(db, chat)


@router.get("/chats/{chat_id}")
def show(db: Db, user: CurrentUser, chat_id: int) -> ChatOut:
    return _out(db, _chat(db, user.email, chat_id))


@router.post("/chats/{chat_id}/questions", status_code=status.HTTP_201_CREATED)
def ask(db: Db, user: CurrentUser, chat_id: int, body: AskIn) -> ChatOut:
    _on(db)
    chat = _chat(db, user.email, chat_id, lock=True)
    busy = db.scalar(
        select(CopilotQuestion.id)
        .where(CopilotQuestion.chat_id == chat.id, CopilotQuestion.state.in_(_ACTIVE))
        .limit(1)
    )
    if busy is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Wait for the answer first, or cancel it")
    _ask(db, chat, body)
    db.commit()
    return _out(db, chat)


@router.post("/questions/{question_id}/cancel", status_code=status.HTTP_204_NO_CONTENT)
def cancel(db: Db, user: CurrentUser, question_id: int) -> None:
    question = db.get(CopilotQuestion, question_id, with_for_update=True)
    if question is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such question")
    _chat(db, user.email, question.chat_id)
    if question.state in _ACTIVE:
        question.state, question.doing = "cancelled", None
        db.commit()


@router.delete("/chats/{chat_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove(db: Db, user: CurrentUser, chat_id: int) -> None:
    chat = _chat(db, user.email, chat_id, lock=True)
    chat.removed_at, chat.title = datetime.now(UTC), "Deleted"
    ids = select(CopilotQuestion.id).where(CopilotQuestion.chat_id == chat.id)
    db.execute(delete(CopilotDraft).where(CopilotDraft.question_id.in_(ids)))
    db.execute(
        update(CopilotQuestion)
        .where(CopilotQuestion.chat_id == chat.id, CopilotQuestion.state.in_(_ACTIVE))
        .values(state="cancelled")
    )
    db.execute(
        update(CopilotQuestion)
        .where(CopilotQuestion.chat_id == chat.id)
        .values(text="", page=None, doing=None, answer=None, error=None, looked_at=[], unchecked=[])
    )
    db.commit()


@router.get("/brief")
def brief(db: Db, user: CurrentUser) -> ChatOut | None:
    """Today's morning brief, if one was asked for."""
    chat = db.scalar(
        select(CopilotChat).where(
            CopilotChat.owner == user.email,
            CopilotChat.brief_day == datetime.now(IST).date(),
            CopilotChat.removed_at.is_(None),
        )
    )
    return _out(db, chat) if chat else None


@router.post("/brief", status_code=status.HTTP_201_CREATED)
def write_brief(db: Db, user: CurrentUser) -> ChatOut:
    """Write today's now, or write it again."""
    row = _on(db)
    now = datetime.now(UTC)
    # One that was removed, or that belongs to someone else, makes room for this one.
    old = db.scalar(
        select(CopilotChat)
        .where(CopilotChat.brief_day == now.astimezone(IST).date())
        .with_for_update()
    )
    if old is not None:
        old.brief_day = None
        db.flush()
    chat_id = start_brief(db, row, now)
    if chat_id is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "It is being written already")
    chat = db.get_one(CopilotChat, chat_id)
    chat.owner = user.email
    db.commit()
    return _out(db, chat)


@router.get("/drafts/{draft_id}")
def draft(db: Db, user: CurrentUser, draft_id: int) -> DraftOut:
    found = db.get(CopilotDraft, draft_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such draft")
    _chat(db, user.email, db.get_one(CopilotQuestion, found.question_id).chat_id)
    return DraftOut.model_validate(found)
