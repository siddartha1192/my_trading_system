"""The strategy lab: code written by the AI or by hand, its tests, and going live."""

import csv
import io
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field, SecretStr, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from trading.api import signals
from trading.api.deps import CurrentUser, Db
from trading.backtest.history import HistoryError
from trading.core.audit import record
from trading.instruments.models import Instrument, Kind
from trading.instruments.models import Market as Region
from trading.lab import ai
from trading.lab.ai import AiFailed, Claude, MakeClaude
from trading.lab.examples import EXAMPLES
from trading.lab.market import cannot_trade, look_up
from trading.lab.models import (
    AiSettings,
    LabLive,
    LabMessage,
    LabRun,
    LabStrategy,
    LabVersion,
)
from trading.lab.prices import warm_from
from trading.lab.settings import Market, SearchSettings, TestSettings, fit_values
from trading.lab.trial import try_out
from trading.lab.writer import add_version
from trading.orders.models import Position, Trade
from trading.sandbox.check import LONGEST
from trading.sandbox.client import Sandbox, SandboxDown
from trading.signals import definition
from trading.signals.models import Signal

router = APIRouter(prefix="/lab", tags=["lab"])

_ACTIVE = ("waiting", "running")

type Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
type Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
type Code = Annotated[str, StringConstraints(min_length=1, max_length=LONGEST)]


def make_claude() -> MakeClaude:
    return Claude


def make_sandbox() -> type[Sandbox]:
    return Sandbox


# The AI's key


class ModelOut(BaseModel):
    id: str
    name: str


class AiOut(BaseModel):
    model: ModelOut | None  # None until a key has been saved
    saved_by: str | None
    saved_at: datetime | None


class AiIn(BaseModel):
    key: SecretStr | None = None  # None keeps the saved one
    model: Annotated[str, StringConstraints(max_length=100)] | None = None  # None for the newest


@router.get("/ai")
def ai_settings(db: Db) -> AiOut:
    row = db.get(AiSettings, 1)
    if row is None:
        return AiOut(model=None, saved_by=None, saved_at=None)
    return AiOut(
        model=ModelOut(id=row.model, name=row.model_name),
        saved_by=row.saved_by,
        saved_at=row.saved_at,
    )


@router.put("/ai")
def save_ai(
    db: Db, user: CurrentUser, body: AiIn, connect: Annotated[MakeClaude, Depends(make_claude)]
) -> list[ModelOut]:
    """Check the key by asking which models it can use, and save it. Returns those models."""
    key = body.key.get_secret_value().strip() if body.key else ai.saved_key(db)
    if not key:
        raise HTTPException(status.HTTP_409_CONFLICT, "Enter a key first")
    try:
        models = connect(key, "").models()
    except AiFailed as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    current = db.get(AiSettings, 1)
    wanted = body.model or (current.model if current else None)
    chosen = next((item for item in models if item.id == wanted), None)
    if chosen is None and body.model:
        raise HTTPException(status.HTTP_409_CONFLICT, "This key cannot use that model")
    if chosen is None:
        if not models:
            raise HTTPException(status.HTTP_409_CONFLICT, "This key has no model for this work")
        chosen = models[0]
    if body.key is not None or current is None or current.model != chosen.id:
        ai.save_key(db, key, chosen, user.email)
        record(db, user.email, "ai.key_saved" if body.key else "ai.model_chosen", model=chosen.id)
        db.commit()
    return [ModelOut(id=item.id, name=item.name) for item in models]


@router.delete("/ai", status_code=status.HTTP_204_NO_CONTENT)
def forget_ai(db: Db, user: CurrentUser) -> None:
    if (row := db.get(AiSettings, 1)) is not None:
        db.delete(row)
        record(db, user.email, "ai.key_removed")
        db.commit()


# Strategies


class ExampleOut(BaseModel):
    key: str
    name: str
    about: str


class StrategyRow(BaseModel):
    id: int
    name: str
    versions: int
    state: str | None  # what is going on: writing, testing, searching
    return_pct: float | None  # of the last test
    tested_on: str | None
    live: int  # how many of it are trading
    created_at: datetime


class VersionOut(BaseModel):
    id: int
    number: int
    origin: str
    code: str
    inputs: list[dict[str, Any]]
    notes: dict[str, Any]
    created_at: datetime


class MessageOut(BaseModel):
    id: int
    role: str
    text: str
    source: str | None
    state: str
    doing: str | None
    error: str | None
    version: int | None  # its number
    option_strategy_id: int | None
    tokens_in: int
    tokens_out: int
    created_at: datetime


class StrategyOut(BaseModel):
    id: int
    name: str
    versions: list[VersionOut]
    messages: list[MessageOut]


class RequestIn(BaseModel):
    """A strategy in words, a script to convert, or both."""

    text: Text
    source: Annotated[str, StringConstraints(max_length=60_000)] | None = None


class CodeIn(BaseModel):
    name: Name | None = None
    code: Code


class ExampleIn(BaseModel):
    example: str


class NameIn(BaseModel):
    name: Name


def _find(db: Session, strategy_id: int, *, lock: bool = False) -> LabStrategy:
    row = db.get(LabStrategy, strategy_id, with_for_update=lock)
    if row is None or row.removed_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such strategy")
    return row


@router.get("/examples")
def examples() -> list[ExampleOut]:
    return [ExampleOut(key=item.key, name=item.name, about=item.about) for item in EXAMPLES]


@router.get("/strategies")
def strategies(db: Db) -> list[StrategyRow]:
    rows = db.scalars(
        select(LabStrategy).where(LabStrategy.removed_at.is_(None)).order_by(LabStrategy.id.desc())
    ).all()
    versions = dict(
        db.execute(select(LabVersion.strategy_id, func.count()).group_by(LabVersion.strategy_id))
        .tuples()
        .all()
    )
    writing = set(
        db.scalars(
            select(LabMessage.strategy_id).where(LabMessage.state.in_(("waiting", "working")))
        )
    )
    busy = dict(
        db.execute(
            select(LabVersion.strategy_id, LabRun.kind)
            .join(LabRun, LabRun.version_id == LabVersion.id)
            .where(LabRun.status.in_(_ACTIVE))
        )
        .tuples()
        .all()
    )
    last = {
        strategy_id: (name, value)
        for strategy_id, name, value in db.execute(
            select(
                LabVersion.strategy_id,
                LabRun.result["name"].astext,
                LabRun.result["summary"]["return_pct"].as_float(),
            )
            .distinct(LabVersion.strategy_id)
            .join(LabRun, LabRun.version_id == LabVersion.id)
            .where(LabRun.kind == "test", LabRun.status == "done")
            .order_by(LabVersion.strategy_id, LabRun.id.desc())
        )
    }
    live = dict(
        db.execute(
            select(LabVersion.strategy_id, func.count())
            .join(LabLive, LabLive.version_id == LabVersion.id)
            .join(Signal, Signal.id == LabLive.signal_id)
            .where(Signal.removed_at.is_(None))
            .group_by(LabVersion.strategy_id)
        )
        .tuples()
        .all()
    )
    kinds = {"test": "testing", "search": "searching"}
    return [
        StrategyRow(
            id=row.id,
            name=row.name,
            versions=versions.get(row.id, 0),
            state="writing" if row.id in writing else kinds.get(busy.get(row.id, "")),
            return_pct=last[row.id][1] if row.id in last else None,
            tested_on=last[row.id][0] if row.id in last else None,
            live=live.get(row.id, 0),
            created_at=row.created_at,
        )
        for row in rows
    ]


def _ask(db: Session, strategy: LabStrategy, body: RequestIn) -> None:
    if db.get(AiSettings, 1) is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Add an AI key first")
    waiting = select(LabMessage.id).where(
        LabMessage.strategy_id == strategy.id, LabMessage.state.in_(("waiting", "working"))
    )
    if db.scalar(waiting.limit(1)) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "The AI is still answering the last message")
    db.add(
        LabMessage(
            strategy_id=strategy.id,
            role="user",
            text=body.text,
            source=(body.source or "").replace("\x00", "").strip() or None,
            state="waiting",
        )
    )


@router.post("/strategies", status_code=status.HTTP_201_CREATED)
def describe(db: Db, user: CurrentUser, body: RequestIn) -> dict[str, int]:
    """Ask the AI for a new strategy."""
    strategy = LabStrategy(name=body.text.split("\n")[0][:60], created_by=user.email)
    db.add(strategy)
    db.flush()
    _ask(db, strategy, body)
    record(db, user.email, "lab.strategy_asked", id=strategy.id)
    db.commit()
    return {"id": strategy.id}


def _checked(code: str, make_box: type[Sandbox]) -> list[dict[str, Any]]:
    try:
        with make_box() as box:
            tried = try_out(box, code)
    except SandboxDown as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from None
    if tried.problem:
        raise HTTPException(status.HTTP_409_CONFLICT, tried.problem)
    return tried.inputs


@router.post("/strategies/code", status_code=status.HTTP_201_CREATED)
def bring_code(
    db: Db,
    user: CurrentUser,
    body: CodeIn | ExampleIn,
    make_box: Annotated[type[Sandbox], Depends(make_sandbox)],
) -> dict[str, int]:
    """Start from an example or from the user's own code, without the AI."""
    if isinstance(body, ExampleIn):
        example = next((item for item in EXAMPLES if item.key == body.example), None)
        if example is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No such example")
        name, code, origin = example.name, example.code, "example"
        notes: dict[str, Any] = {"summary": example.about}
    else:
        name, code, origin, notes = body.name or "My strategy", body.code, "user", {}
    inputs = _checked(code, make_box)
    strategy = LabStrategy(name=name, created_by=user.email)
    db.add(strategy)
    db.flush()
    add_version(db, strategy.id, code, inputs, origin, notes)
    record(db, user.email, "lab.strategy_added", id=strategy.id, origin=origin)
    db.commit()
    return {"id": strategy.id}


@router.get("/strategies/{strategy_id}")
def strategy(db: Db, strategy_id: int) -> StrategyOut:
    row = _find(db, strategy_id)
    versions = db.scalars(
        select(LabVersion)
        .where(LabVersion.strategy_id == row.id)
        .order_by(LabVersion.number.desc())
    ).all()
    numbers = {version.id: version.number for version in versions}
    messages = db.scalars(
        select(LabMessage).where(LabMessage.strategy_id == row.id).order_by(LabMessage.id)
    )
    return StrategyOut(
        id=row.id,
        name=row.name,
        versions=[VersionOut.model_validate(item, from_attributes=True) for item in versions],
        messages=[
            MessageOut(
                version=numbers.get(item.version_id) if item.version_id else None,
                **{
                    name: getattr(item, name)
                    for name in MessageOut.model_fields
                    if name != "version"
                },
            )
            for item in messages
        ],
    )


@router.patch("/strategies/{strategy_id}", status_code=status.HTTP_204_NO_CONTENT)
def rename(db: Db, user: CurrentUser, strategy_id: int, body: NameIn) -> None:
    row = _find(db, strategy_id, lock=True)
    row.name = body.name
    record(db, user.email, "lab.strategy_renamed", id=row.id, name=row.name)
    db.commit()


@router.delete("/strategies/{strategy_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove(db: Db, user: CurrentUser, strategy_id: int) -> None:
    row = _find(db, strategy_id, lock=True)
    trading = db.scalar(
        select(Signal.id)
        .join(LabLive, LabLive.signal_id == Signal.id)
        .join(LabVersion, LabVersion.id == LabLive.version_id)
        .where(LabVersion.strategy_id == row.id, Signal.removed_at.is_(None))
        .limit(1)
    )
    if trading is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Take it out of trading first")
    row.removed_at = datetime.now(UTC)
    record(db, user.email, "lab.strategy_removed", id=row.id, name=row.name)
    db.commit()


@router.post("/strategies/{strategy_id}/messages", status_code=status.HTTP_201_CREATED)
def ask(db: Db, user: CurrentUser, strategy_id: int, body: RequestIn) -> None:
    """Ask the AI for a change, or about a result."""
    _ask(db, _find(db, strategy_id, lock=True), body)
    record(db, user.email, "lab.change_asked", id=strategy_id)
    db.commit()


@router.post("/messages/{message_id}/cancel", status_code=status.HTTP_204_NO_CONTENT)
def cancel_message(db: Db, message_id: int) -> None:
    row = db.get(LabMessage, message_id, with_for_update=True)
    if row is not None and row.state in ("waiting", "working"):
        row.state, row.doing = "cancelled", None
        db.commit()


@router.post("/strategies/{strategy_id}/versions", status_code=status.HTTP_201_CREATED)
def save_code(
    db: Db,
    user: CurrentUser,
    strategy_id: int,
    body: CodeIn,
    make_box: Annotated[type[Sandbox], Depends(make_sandbox)],
) -> dict[str, int]:
    """Save code that the user changed, as a new version."""
    inputs = _checked(body.code, make_box)
    row = _find(db, strategy_id, lock=True)
    version = add_version(db, row.id, body.code, inputs, "user", {})
    record(db, user.email, "lab.version_saved", id=row.id, version=version.number)
    db.commit()
    return {"id": version.id}


# Tests and searches


class RunIn(BaseModel):
    kind: Literal["test", "search"]
    settings: dict[str, Any]


class RunRow(BaseModel):
    id: int
    kind: str
    version: int  # its number
    version_id: int
    strategy_id: int
    strategy_name: str
    status: str
    progress: int
    doing: str | None
    error: str | None
    settings: dict[str, Any]
    symbol: str
    summary: dict[str, Any] | None
    created_at: datetime


class RunOut(RunRow):
    result: dict[str, Any] | None


def _version(db: Session, version_id: int) -> LabVersion:
    version = db.get(LabVersion, version_id)
    if version is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such version")
    _find(db, version.strategy_id)
    return version


def _problem(exc: Exception) -> HTTPException:
    if isinstance(exc, HistoryError):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    errors = getattr(exc, "errors", None)
    if callable(errors):
        first = errors()[0]
        where = " ".join(str(part) for part in first["loc"])
        said = first["msg"].removeprefix("Value error, ")
        return HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"{where}: {said}" if where else said
        )
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))


@router.post("/versions/{version_id}/runs", status_code=status.HTTP_201_CREATED)
def start(db: Db, user: CurrentUser, version_id: int, body: RunIn) -> dict[str, int]:
    version = _version(db, version_id)
    settings: TestSettings
    try:
        settings = (SearchSettings if body.kind == "search" else TestSettings).model_validate(
            body.settings
        )
        settings.values = fit_values(version.inputs, settings.values)
        if (why := cannot_trade(settings)) is not None:
            raise ValueError(why)
        look_up(db, settings, datetime.now(UTC))
    except (ValueError, HistoryError) as exc:
        raise _problem(exc) from None
    run = LabRun(version_id=version.id, kind=body.kind, settings=settings.model_dump(mode="json"))
    db.add(run)
    db.flush()
    record(db, user.email, f"lab.{body.kind}_started", id=run.id, version=version.id)
    db.commit()
    return {"id": run.id}


def _run(db: Session, run_id: int, *, lock: bool = False) -> LabRun:
    run = db.get(LabRun, run_id, with_for_update=lock)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such test")
    return run


def _run_row(
    run: LabRun, version: LabVersion, strategy: LabStrategy, symbol: str
) -> dict[str, Any]:
    result, summary = run.result, None
    if result is not None and run.kind == "test":
        summary = result["summary"]
    elif result is not None:
        summary = {"best": result["best"], "unseen": result["parts"]["best"][1]}
    return {
        "version": version.number,
        "strategy_id": strategy.id,
        "strategy_name": strategy.name,
        "symbol": symbol,
        "summary": summary,
        **{
            name: getattr(run, name)
            for name in RunRow.model_fields
            if name not in ("version", "strategy_id", "strategy_name", "symbol", "summary")
        },
    }


@router.get("/strategies/{strategy_id}/runs")
def runs(db: Db, strategy_id: int) -> list[RunRow]:
    strategy = _find(db, strategy_id)
    found = db.execute(
        select(LabRun, LabVersion, Instrument.key)
        .join(LabVersion, LabVersion.id == LabRun.version_id)
        .outerjoin(Instrument, Instrument.id == LabRun.settings["instrument_id"].as_integer())
        .where(LabVersion.strategy_id == strategy_id)
        .order_by(LabRun.id.desc())
        .limit(50)
    )
    return [
        RunRow(**_run_row(run, version, strategy, key.split(":")[1] if key else "?"))
        for run, version, key in found
    ]


@router.get("/runs/{run_id}")
def show_run(db: Db, run_id: int) -> RunOut:
    run = _run(db, run_id)
    version = db.get_one(LabVersion, run.version_id)
    item = db.get(Instrument, run.settings["instrument_id"])
    symbol = item.key.split(":")[1] if item else "?"
    strategy = db.get_one(LabStrategy, version.strategy_id)
    return RunOut(**_run_row(run, version, strategy, symbol), result=run.result)


@router.post("/runs/{run_id}/cancel", status_code=status.HTTP_204_NO_CONTENT)
def cancel(db: Db, run_id: int) -> None:
    run = _run(db, run_id, lock=True)
    if run.status == "waiting":
        run.status, run.finished_at = "cancelled", datetime.now(UTC)
    elif run.status == "running":
        run.cancel_requested = True
    db.commit()


@router.delete("/runs/{run_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_run(db: Db, run_id: int) -> None:
    run = _run(db, run_id, lock=True)
    if run.status in _ACTIVE:
        raise HTTPException(status.HTTP_409_CONFLICT, "Stop it first")
    db.delete(run)
    db.commit()


@router.get("/runs/{run_id}/trades.csv")
def trades(db: Db, run_id: int) -> Response:
    run = _run(db, run_id)
    rows = (run.result or {}).get("trades") or []
    out = io.StringIO()
    if rows:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return Response(
        out.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="strategy-test-{run.id}.csv"'},
    )


# Trading


class GoLiveIn(BaseModel):
    """What to trade when the strategy is long and short, and on which accounts."""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
    settings: Market
    on_long: definition.Holding | None = None
    on_short: definition.Holding | None = None
    stop_pct: Annotated[Decimal, Field(gt=0, le=1000, decimal_places=3)] | None = None
    max_trades_per_day: Annotated[int, Field(ge=1, le=500)] = 10
    accounts: Annotated[list[signals.MemberIn], Field(max_length=20)]
    real_money: bool = False


class ResultOut(BaseModel):
    """What it made on one account since it was started, after charges."""

    account_id: int
    trades: int  # closed ones
    won: int
    net: Decimal  # of the closed ones
    open_net: Decimal
    fees: Decimal


class TestedOut(BaseModel):
    """The backtest of exactly this version and these settings."""

    run_id: int
    trades: int
    win_rate: float | None
    return_pct: float | None


class LiveOut(BaseModel):
    signal: signals.SignalOut
    strategy_id: int
    version: int
    symbol: str
    settings: dict[str, Any]
    wants: int | None
    last_bar: datetime | None
    held: dict[str, Any] | None
    waiting: dict[str, Any] | None
    problem: str | None
    version_id: int
    started_at: datetime
    results: list[ResultOut]
    test: TestedOut | None


@router.post("/versions/{version_id}/live", status_code=status.HTTP_201_CREATED)
def go_live(db: Db, user: CurrentUser, version_id: int, body: GoLiveIn) -> dict[str, int]:
    version, now = _version(db, version_id), datetime.now(UTC)
    settings = body.settings
    try:
        settings.values = fit_values(version.inputs, settings.values)
        if (why := cannot_trade(settings)) is not None:
            raise ValueError(why)
        item = look_up(db, settings, now)
    except (ValueError, HistoryError) as exc:
        raise _problem(exc) from None
    if settings.close_at is not None and settings.minutes >= 1440:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Closing every day needs bars shorter than a day"
        )
    unsafe = _not_ready(db, version, settings, needs_test=body.real_money)
    if unsafe is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, unsafe)
    close = time(settings.close_at // 60, settings.close_at % 60) if settings.close_at else None
    try:
        wanted = signals.SignalIn(
            name=body.name,
            market=Region.INDIA if item.is_india else Region.CRYPTO,
            mode="position",
            on_long=None if settings.direction == "short" else body.on_long,
            on_short=None if settings.direction == "long" else body.on_short,
            stop_pct=body.stop_pct,
            entries_from=time(9, 15) if item.is_india else time(0),
            entries_until=close or (time(15, 30) if item.is_india else time(23, 59, 59)),
            close_at=close,
            max_age_seconds=120,
            max_trades_per_day=body.max_trades_per_day,
            accounts=body.accounts,
            real_money=body.real_money,
        )
    except ValueError as exc:
        raise _problem(exc) from None
    signal = signals.add_signal(db, user, wanted, source="code")
    today = now.date()
    db.add(
        LabLive(
            signal_id=signal.id,
            version_id=version.id,
            settings=settings.model_dump(mode="json"),
            since=warm_from(settings, today, is_india=item.is_india),
        )
    )
    record(db, user.email, "lab.went_live", signal=signal.id, version=version.id)
    db.commit()
    return {"id": signal.id}


def _results(db: Session, tags: Sequence[str]) -> dict[str, list[ResultOut]]:
    """Added up by strategy and account from the order engine's own records."""
    worth = (Position.mark - Position.average_price) * Position.quantity * Position.multiplier
    trades = (
        select(
            Trade.strategy,
            Trade.account_id,
            Trade.closed_at.is_not(None).label("is_closed"),
            func.sum(Position.realised - Position.fees + func.coalesce(worth, 0)).label("net"),
            func.sum(Position.fees).label("fees"),
        )
        .join(Position, Position.trade_id == Trade.id)
        .where(Trade.strategy.in_(tags))
        .group_by(Trade.id)
        .subquery()
    )
    closed, net = trades.c.is_closed, trades.c.net
    found: dict[str, list[ResultOut]] = defaultdict(list)
    for strategy, account_id, count, won, made, still_open, fees in db.execute(
        select(
            trades.c.strategy,
            trades.c.account_id,
            func.count().filter(closed),
            func.count().filter(closed, net > 0),
            func.coalesce(func.sum(net).filter(closed), 0),
            func.coalesce(func.sum(net).filter(~closed), 0),
            func.sum(trades.c.fees),
        )
        .group_by(trades.c.strategy, trades.c.account_id)
        .order_by(trades.c.account_id)
    ):
        found[strategy].append(
            ResultOut(
                account_id=account_id,
                trades=count,
                won=won,
                net=made,
                open_net=still_open,
                fees=fees,
            )
        )
    return found


@dataclass(frozen=True, slots=True)
class _Tested:
    """A finished test, without its long lists of trades and prices."""

    run_id: int
    version_id: int
    settings: Market  # those that trading has too
    summary: dict[str, Any]
    later_bars_used: bool


def _finished_tests(db: Session, version_ids: Iterable[int]) -> list[_Tested]:
    """The latest first."""
    rows = db.execute(
        select(
            LabRun.id,
            LabRun.version_id,
            LabRun.settings,
            LabRun.result["summary"],
            LabRun.result["later_bars_used"],
        )
        .where(LabRun.version_id.in_(version_ids), LabRun.kind == "test", LabRun.status == "done")
        .order_by(LabRun.id.desc())
    )
    return [
        _Tested(
            run_id,
            version_id,
            Market.model_validate(
                {name: settings[name] for name in Market.model_fields if name in settings}
            ),
            summary,
            bool(later_bars_used),
        )
        for run_id, version_id, settings, summary, later_bars_used in rows
    ]


def _not_ready(
    db: Session, version: LabVersion, settings: Market, *, needs_test: bool
) -> str | None:
    """Real money needs a finished test of exactly this version and these inputs."""
    found = False
    for test in _finished_tests(db, [version.id]):
        if test.later_bars_used:
            return "Its test showed that it uses prices from the future, so it cannot be traded"
        found = found or test.settings == settings
    if needs_test and not found:
        return "Test this version with exactly these settings before it trades real money"
    return None


@router.get("/live")
def live(db: Db, strategy_id: int | None = None) -> list[LiveOut]:
    query = (
        select(LabLive, LabVersion, Signal, Instrument.key)
        .join(LabVersion, LabVersion.id == LabLive.version_id)
        .join(Signal, Signal.id == LabLive.signal_id)
        .outerjoin(Instrument, Instrument.id == LabLive.settings["instrument_id"].as_integer())
        .where(Signal.removed_at.is_(None))
        .order_by(LabLive.signal_id)
    )
    if strategy_id is not None:
        query = query.where(LabVersion.strategy_id == strategy_id)
    rows = db.execute(query).tuples().all()
    described = {
        item.id: item for item in signals.describe(db, [signal for _, _, signal, _ in rows])
    }
    results = _results(db, [signal.tag for _, _, signal, _ in rows])
    tests = _finished_tests(db, {version.id for _, version, _, _ in rows})

    def tested(row: LabLive) -> TestedOut | None:
        settings = Market.model_validate(row.settings)
        for test in tests:
            if test.version_id == row.version_id and test.settings == settings:
                return TestedOut(
                    run_id=test.run_id,
                    trades=test.summary["trades"],
                    win_rate=test.summary["win_rate"],
                    return_pct=test.summary["return_pct"],
                )
        return None

    return [
        LiveOut(
            signal=described[row.signal_id],
            strategy_id=version.strategy_id,
            version=version.number,
            symbol=key.split(":")[1] if key else "?",
            settings=row.settings,
            wants=row.wants,
            last_bar=row.last_bar,
            held=row.held,
            waiting=row.waiting,
            problem=row.problem,
            version_id=version.id,
            started_at=signal.created_at,
            results=results.get(signal.tag, []),
            test=tested(row),
        )
        for row, version, signal, key in rows
    ]


class ChoiceOut(BaseModel):
    """Something that could be held while the strategy is long or short."""

    instrument_id: int
    name: str
    kind: Kind


@router.get("/choices/{instrument_id}")
def choices(db: Db, instrument_id: int) -> list[ChoiceOut]:
    """The share itself, and the nearest future on it."""
    item = db.get(Instrument, instrument_id)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such contract")
    found = []
    if item.kind in (Kind.EQUITY, Kind.PERPETUAL):
        found.append(ChoiceOut(instrument_id=item.id, name=item.key, kind=Kind(item.kind)))
    future = db.scalar(
        select(Instrument)
        .where(
            Instrument.kind == Kind.FUTURE,
            Instrument.underlying == item.underlying,
            Instrument.market == item.market,
            Instrument.expiry >= date.today(),  # noqa: DTZ011 - the nearest is chosen when trading
            Instrument.is_active,
        )
        .order_by(Instrument.expiry)
        .limit(1)
    )
    if future is not None and item.market == Region.INDIA:
        found.append(
            ChoiceOut(
                instrument_id=future.id,
                name=f"{future.underlying} future, nearest expiry",
                kind=Kind.FUTURE,
            )
        )
    return found
