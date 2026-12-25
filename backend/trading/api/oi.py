"""Open interest: through a day, at one moment, and what it means for a trade."""

from concurrent.futures import TimeoutError as TooSlow
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from typing import Annotated, Any, Literal, Self

import httpx
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from trading.api.builder import market
from trading.api.deps import CurrentUser, Db
from trading.api.simulator import UnderlyingOut, desk
from trading.api.simulator import options as simulator_options
from trading.autorun.prices import NoPrices
from trading.backtest.definition import OiSignal, Strategy, Underlying
from trading.backtest.history import DayPrices, HistoryError, NotSaved
from trading.backtest.models import BacktestRun, BacktestTrade, SavedStrategy
from trading.backtest.templates import templates
from trading.core.audit import record
from trading.core.config import IST
from trading.core.db import get_engine
from trading.instruments.models import Market
from trading.market_data.calendar import is_trading_day
from trading.oi import goal, view
from trading.oi.book import InterestNeed, TodayBook, why_missing
from trading.oi.candles import CandleBook
from trading.oi.flow import Flow
from trading.oi.models import OiWatch
from trading.simulator.service import request_load

router = APIRouter(prefix="/oi", tags=["open interest"])

_LOOK_BACK = 7  # days, for the last one that was recorded
_WATCHER_SILENT = timedelta(minutes=2)
_FEWEST_TRADES = 10


@lru_cache
def today_book() -> TodayBook:
    return TodayBook(get_engine(), httpx.Client())


@lru_cache
def candle_book() -> CandleBook:
    # The names are looked up at each call, because the desk starts anew every day.
    def past(underlying: Underlying, day: date) -> DayPrices:
        return desk().history(underlying).underlying(underlying, day, day)[day]

    return CandleBook(get_engine(), past, today_book().index_prices)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RuleIn(_Strict):
    start: time
    signal: OiSignal

    @model_validator(mode="after")
    def _in_order(self) -> Self:
        if self.start.tzinfo or self.start.second or self.signal.until <= self.start:
            raise ValueError("The last entry must come after the first")
        return self

    @property
    def begins(self) -> int:
        return self.start.hour * 60 + self.start.minute


class DayIn(_Strict):
    underlying: Underlying
    day: date | None = None  # None: today, as far as it has come
    expiry: date | None = None  # None: the nearest
    rule: RuleIn
    again: bool = False


class MomentIn(DayIn):
    minute: int | None = Field(default=None, ge=0, le=24 * 60)  # None: the latest


class WatchOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    underlying: Underlying
    start: time
    rule: dict[str, Any]
    decided_on: date | None
    outcome: dict[str, Any] | None
    problem: str | None
    is_running: bool


class SetupOut(BaseModel):
    template: int  # its place among the strategies to start from
    name: str
    about: str
    definition: Strategy


class IndexOut(UnderlyingOut):
    setups: list[SetupOut]  # the strategies that wait for open interest


class OptionsOut(BaseModel):
    underlyings: list[IndexOut]
    today: date
    fyers: Literal["none", "standard", "prime"]
    watches: list[WatchOut]


class Shown(BaseModel):
    state: Literal["ready"] = "ready"
    live: bool
    partly: bool  # recorded only in part
    expiries: list[date]
    view: dict[str, Any]


class NotShown(BaseModel):
    state: Literal["loading", "failed"]
    progress: int = 0
    doing: str | None = None
    error: str | None = None
    last_day: date | None = None  # a day that can be shown instead


@router.get("/options")
def options(db: Db) -> OptionsOut:
    known = simulator_options(db)
    found = []
    for item in known.underlyings:
        setups = [
            SetupOut(template=number, name=name, about=about, definition=strategy)
            for number, (name, about, strategy) in enumerate(templates(item.key))
            if strategy.signal is not None
        ]
        found.append(IndexOut(**item.model_dump(), setups=setups))
    return OptionsOut(
        underlyings=found,
        today=datetime.now(IST).date(),
        fyers=known.fyers,
        watches=[_watch_out(item) for item in db.scalars(select(OiWatch))],
    )


@router.post("/day")
def show_day(db: Db, body: DayIn) -> Shown | NotShown:
    """A whole day, or today so far."""
    found = _find(db, body)
    if isinstance(found, NotShown):
        return found
    flow, expiries, live, partly = found
    shown = view.day(flow, body.rule.signal, body.rule.begins)
    return Shown(live=live, partly=partly, expiries=expiries, view=shown)


@router.post("/moment")
def show_moment(db: Db, body: MomentIn) -> Shown | NotShown:
    """One moment in full, with the contracts of the setup if it is now."""
    found = _find(db, body)
    if isinstance(found, NotShown):
        return found
    flow, expiries, live, partly = found
    row = len(flow) - 1 if body.minute is None else flow.row_at(body.minute)
    row = row or 0
    shown = view.moment(flow, row, body.rule.signal, body.rule.begins)
    if live and row == len(flow) - 1:
        shown["contracts"] = _contracts(flow)
    return Shown(live=live, partly=partly, expiries=expiries, view=shown)


class CandlesOut(BaseModel):
    """Real minutes of the index. The page joins them into longer candles."""

    day: date
    opens: int  # minutes since midnight in India
    closes: int
    is_open: bool
    minutes: list[int]
    open: list[float]
    high: list[float]
    low: list[float]
    close: list[float]
    missing: int
    before_day: date | None
    before: float | None  # the last price of the trading day before
    instrument_id: int | None
    problem: str | None


@router.get("/candles")
def candles(underlying: Underlying, day: date | None = None) -> CandlesOut:
    """The price of the index through a day, or through today so far."""
    now = datetime.now(UTC)
    if day is not None and day > now.astimezone(IST).date():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "That day is in the future")
    found = candle_book().read(underlying, day, now)
    columns = [list(column) for column in zip(*found.rows.values(), strict=True)] or [[]] * 4
    return CandlesOut(
        day=found.day,
        opens=found.opens,
        closes=found.closes,
        is_open=found.is_open,
        minutes=list(found.rows),
        open=columns[0],
        high=columns[1],
        low=columns[2],
        close=columns[3],
        missing=found.missing,
        before_day=found.before[0] if found.before else None,
        before=found.before[1] if found.before else None,
        instrument_id=found.instrument_id,
        problem=found.problem,
    )


def _find(db: Db, body: DayIn) -> tuple[Flow, list[date], bool, bool] | NotShown:
    now = datetime.now(UTC)
    today = now.astimezone(IST).date()
    if body.day is None or body.day == today:
        return _today(body, now)
    if body.day > today:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "That day is in the future")
    if body.underlying.market == Market.INDIA and not is_trading_day(body.day):
        return NotShown(state="failed", error=f"The market was closed on {body.day:%d %b %Y}")
    try:
        return _past(body, partly=False)
    except NotSaved:
        need = InterestNeed(body.underlying, body.day, body.expiry)
        load = request_load(db, need, again=body.again)
        if load.status != "failed":
            return NotShown(state="loading", progress=load.progress, doing=load.doing)
        try:  # a day recorded in part is better than nothing
            return _past(body, partly=True)
        except HistoryError:
            return NotShown(state="failed", error=load.error)
    except HistoryError as exc:
        return NotShown(state="failed", error=str(exc))


def _past(body: DayIn, *, partly: bool) -> tuple[Flow, list[date], bool, bool]:
    assert body.day is not None
    book = desk().book(body.underlying)
    expiries = book.expiries(body.underlying, body.day, partly=partly)
    expiry = body.expiry if body.expiry in expiries else next(iter(expiries), None)
    if expiry is None:
        raise HistoryError(f"No option expiries are known after {body.day:%d %b %Y}")
    flow = book.flow(body.underlying, body.day, expiry, partly=partly)
    if flow is None:
        raise HistoryError(f"There is no open interest for {body.day:%d %b %Y}")
    return flow, expiries, False, partly


def _today(body: DayIn, now: datetime) -> tuple[Flow, list[date], bool, bool] | NotShown:
    underlying, book = body.underlying, today_book()
    try:
        expiries = book.expiries(underlying, now)
        expiry = body.expiry if body.expiry in expiries else next(iter(expiries), None)
        flow = book.flow(underlying, expiry, now) if expiry else None
    except (HistoryError, TooSlow) as exc:
        return NotShown(state="failed", error=str(exc) or "Delta takes too long to answer")
    if flow is not None:
        return flow, expiries, True, False
    past = desk().book(underlying) if underlying.market == Market.INDIA else None
    last = now.astimezone(IST).date()
    for back in range(1, _LOOK_BACK + 1) if past else ():
        day = last - timedelta(days=back)
        if past and is_trading_day(day) and past.has_recording(underlying, day):
            return NotShown(state="failed", error=why_missing(underlying), last_day=day)
    return NotShown(state="failed", error=why_missing(underlying))


def _contracts(flow: Flow) -> dict[str, Any] | None:
    """The call and the put at the money, as they can be bought now."""
    try:
        board = market().board(flow.underlying, flow.expiry)
    except NoPrices:
        return None
    if board is None:
        return None
    strike = min({key[0] for key in board.listed}, key=lambda item: abs(item - board.spot))
    found: dict[str, Any] = {"spot": board.spot}
    for kind in ("CE", "PE"):
        listed, quote = board.listed.get((strike, kind)), board.quotes.get((strike, kind))
        if listed is None or quote is None:
            return None
        found[kind] = {
            "instrument_id": listed.id,
            "symbol": listed.symbol,
            "strike": strike,
            "units": listed.option.size,  # of the underlying in one lot
            "price": quote.entry(True),
            "spread_pct": (
                (quote.ask - quote.bid) / quote.ask * 100 if quote.ask and quote.bid else None
            ),
        }
    return found


# Alerts


def _watch_out(watch: OiWatch) -> WatchOut:
    seen = watch.seen_at
    return WatchOut(
        underlying=Underlying(watch.underlying),
        start=watch.start,
        rule=watch.rule,
        decided_on=watch.decided_on,
        outcome=watch.outcome,
        problem=watch.problem,
        is_running=seen is not None and datetime.now(UTC) - seen < _WATCHER_SILENT,
    )


@router.put("/watches/{underlying}")
def watch(db: Db, user: CurrentUser, underlying: Underlying, body: RuleIn) -> WatchOut:
    """Be told when the signal comes. One rule for each index."""
    values = {
        "start": body.start,
        "rule": body.signal.model_dump(mode="json"),
        "created_by": user.email,
        "decided_on": None,
        "outcome": None,
        "problem": None,
    }
    db.execute(
        insert(OiWatch)
        .values(underlying=underlying, **values)
        .on_conflict_do_update(index_elements=[OiWatch.underlying], set_=values)
    )
    record(db, user.email, "oi_watch.saved", underlying=underlying)
    db.commit()
    return _watch_out(db.get_one(OiWatch, underlying))


@router.delete("/watches/{underlying}", status_code=status.HTTP_204_NO_CONTENT)
def unwatch(db: Db, user: CurrentUser, underlying: Underlying) -> None:
    saved = db.get(OiWatch, underlying)
    if saved is not None:
        db.delete(saved)
        record(db, user.email, "oi_watch.deleted", underlying=underlying)
        db.commit()


# The monthly goal


class GoalIn(_Strict):
    target: Annotated[float, Field(gt=0, le=1e10, allow_inf_nan=False)]
    risk_pct: Annotated[float, Field(gt=0, le=100, allow_inf_nan=False)] = 1.0
    run_id: int | None = None  # a finished backtest. Without one, the four below count.
    win_pct: Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)] = 40
    win: Annotated[float, Field(ge=0, le=1e10, allow_inf_nan=False)] = 0
    loss: Annotated[float, Field(gt=0, le=1e10, allow_inf_nan=False)] = 1
    trades: Annotated[float, Field(gt=0, le=1000, allow_inf_nan=False)] = 10  # a month


class GoalOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    average: float
    low: float
    high: float
    losing_months_pct: float
    reached_pct: float
    losing_year_pct: float
    trades: float
    times: float | None
    capital: float | None
    worst_fall: float
    currency: str | None = None
    tested: int | None = None  # trades in the test


class TestOut(BaseModel):
    id: int
    name: str
    currency: str
    trades: int
    net: float


@router.get("/tests")
def tests(db: Db) -> list[TestOut]:
    """The latest finished tests that a goal can be worked out from."""
    rows = db.execute(
        select(BacktestRun.id, SavedStrategy.name, BacktestRun.result)
        .join(SavedStrategy, SavedStrategy.id == BacktestRun.strategy_id)
        .where(BacktestRun.status == "done", BacktestRun.kind == "test")
        .order_by(BacktestRun.id.desc())
        .limit(30)
    ).all()
    return [
        TestOut(
            id=run_id,
            name=name,
            currency=result["currency"],
            trades=result["summary"]["trades"],
            net=result["summary"]["net"],
        )
        for run_id, name, result in rows
        if result and result["summary"]["trades"] >= _FEWEST_TRADES
    ]


@router.post("/goal")
def check_goal(db: Db, body: GoalIn) -> GoalOut:
    if body.run_id is None:
        results = goal.invented(body.win_pct, body.win, body.loss)
        found = goal.check(
            results,
            trades_a_month=body.trades,
            target=body.target,
            usual_loss=body.loss,
            risk_pct=body.risk_pct,
        )
        return GoalOut.model_validate(found)
    run = db.get(BacktestRun, body.run_id)
    if run is None or run.status != "done" or run.result is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such finished test")
    nets = list(db.scalars(select(BacktestTrade.net).where(BacktestTrade.run_id == run.id)))
    if len(nets) < _FEWEST_TRADES:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"This test has only {len(nets)} trades, which says nothing"
        )
    period = run.period
    span = date.fromisoformat(period["last_day"]) - date.fromisoformat(period["first_day"])
    losses = [-net for net in nets if net < 0]
    found = goal.check(
        nets,
        trades_a_month=len(nets) / max((span.days + 1) / 30.44, 1),
        target=body.target,
        usual_loss=sum(losses) / len(losses) if losses else 0,
        risk_pct=body.risk_pct,
    )
    out = GoalOut.model_validate(found)
    out.currency, out.tested = run.result["currency"], len(nets)
    return out
