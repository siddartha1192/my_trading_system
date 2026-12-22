import csv
import io
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from trading.api.deps import CurrentUser, Db
from trading.autorun.models import UNFINISHED, AutoDay, AutoRun
from trading.backtest.definition import Period, Strategy, Underlying
from trading.backtest.models import BacktestRun, BacktestTrade, SavedStrategy
from trading.backtest.templates import templates
from trading.core.audit import record
from trading.core.config import IST
from trading.fyers import connection
from trading.instruments.models import Market
from trading.signals.models import Signal

router = APIRouter(prefix="/backtests", tags=["backtests"])

_MOST_WAITING = 20
_PAGE = 50
_FIRST_PRICES = {Underlying.BTC: date(2024, 1, 26), Underlying.ETH: date(2024, 2, 9)}


class TemplateOut(BaseModel):
    name: str
    about: str
    definition: Strategy


class UnderlyingOut(BaseModel):
    key: Underlying
    market: Market
    currency: str
    first_day: date
    templates: list[TemplateOut]


class Options(BaseModel):
    underlyings: list[UnderlyingOut]
    fyers: Literal["none", "standard", "prime"]  # none: not connected now


class StrategyIn(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    definition: Strategy


class RunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    strategy_id: int
    kind: str
    status: str
    progress: int
    doing: str | None
    error: str | None
    period: dict[str, Any]
    created_at: datetime
    summary: dict[str, Any] | None = None


class FullRunOut(RunOut):
    strategy_name: str
    definition: dict[str, Any]
    result: dict[str, Any] | None


class StrategyOut(BaseModel):
    id: int
    name: str
    definition: dict[str, Any]
    updated_at: datetime
    last_run: RunOut | None


class StrategyWithRuns(StrategyOut):
    runs: list[RunOut]


class RunIn(BaseModel):
    kind: Literal["test", "robustness"] = "test"
    definition: Strategy
    period: Period


class TradeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    number: int
    entered_at: datetime
    exited_at: datetime
    expiry: date
    reason: str
    gross: float
    slippage: float
    fees: float
    net: float
    worst: float
    margin: float
    legs: list[dict[str, Any]]


class TradePage(BaseModel):
    total: int
    trades: list[TradeOut]


def _run_out(run: BacktestRun) -> RunOut:
    out = RunOut.model_validate(run)
    out.summary = (run.result or {}).get("summary")
    return out


@router.get("/options")
def options(db: Db) -> Options:
    login = connection.current_login(db, datetime.now(UTC))
    saved = connection.get(db)
    plan: Any = saved.plan if login and saved else "none"
    today = datetime.now(IST).date()
    # On the Standard plan, Fyers gives past option prices for the last two years.
    years = timedelta(days=729) if plan != "prime" else timedelta(days=365 * 8)
    return Options(
        underlyings=[
            UnderlyingOut(
                key=underlying,
                market=underlying.market,
                currency=underlying.currency,
                first_day=_FIRST_PRICES.get(underlying, today - years),
                templates=[
                    TemplateOut(name=name, about=about, definition=definition)
                    for name, about, definition in templates(underlying)
                ],
            )
            for underlying in Underlying
        ],
        fyers=plan,
    )


@router.get("/strategies")
def list_strategies(db: Db) -> list[StrategyOut]:
    newest = (
        select(BacktestRun)
        .distinct(BacktestRun.strategy_id)
        .where(BacktestRun.kind == "test")
        .order_by(BacktestRun.strategy_id, BacktestRun.id.desc())
    )
    runs = {run.strategy_id: _run_out(run) for run in db.scalars(newest)}
    return [
        StrategyOut(
            id=item.id,
            name=item.name,
            definition=item.definition,
            updated_at=item.updated_at,
            last_run=runs.get(item.id),
        )
        for item in db.scalars(select(SavedStrategy).order_by(SavedStrategy.name))
    ]


def _find(db: Db, strategy_id: int) -> SavedStrategy:
    found = db.get(SavedStrategy, strategy_id, with_for_update=True)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such strategy")
    return found


def _save(db: Db, name: str) -> None:
    try:
        db.commit()
    except IntegrityError:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"There is already a strategy called {name!r}"
        ) from None


@router.post("/strategies", status_code=status.HTTP_201_CREATED)
def create_strategy(db: Db, user: CurrentUser, body: StrategyIn) -> dict[str, int]:
    saved = SavedStrategy(name=body.name, definition=body.definition.model_dump(mode="json"))
    db.add(saved)
    record(db, user.email, "strategy.created", name=body.name)
    _save(db, body.name)
    return {"id": saved.id}


@router.get("/strategies/{strategy_id}")
def show_strategy(db: Db, strategy_id: int) -> StrategyWithRuns:
    saved = _find(db, strategy_id)
    runs = [
        _run_out(run)
        for run in db.scalars(
            select(BacktestRun)
            .where(BacktestRun.strategy_id == strategy_id)
            .order_by(BacktestRun.id.desc())
            .limit(50)
        )
    ]
    return StrategyWithRuns(
        id=saved.id,
        name=saved.name,
        definition=saved.definition,
        updated_at=saved.updated_at,
        last_run=next((run for run in runs if run.kind == "test"), None),
        runs=runs,
    )


@router.put("/strategies/{strategy_id}", status_code=status.HTTP_204_NO_CONTENT)
def change_strategy(db: Db, user: CurrentUser, strategy_id: int, body: StrategyIn) -> None:
    saved = _find(db, strategy_id)
    saved.name, saved.definition = body.name, body.definition.model_dump(mode="json")
    saved.updated_at = datetime.now(UTC)
    record(db, user.email, "strategy.changed", id=strategy_id, name=body.name)
    _save(db, body.name)


@router.delete("/strategies/{strategy_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_strategy(db: Db, user: CurrentUser, strategy_id: int) -> None:
    """Also deletes its tests and paper results. A test that is running stops in seconds."""
    saved = _find(db, strategy_id)
    unfinished = select(AutoDay.run_id).where(AutoDay.state.in_(UNFINISHED))
    if db.scalar(
        select(AutoRun.id)
        .where(AutoRun.strategy_id == strategy_id, AutoRun.is_on | AutoRun.id.in_(unfinished))
        .limit(1)
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "It is trading by itself. Stop that and let its trade end."
        )
    wanted = {"type": "strategy", "strategy_id": strategy_id}
    signal = db.scalar(
        select(Signal.name)
        .where(
            Signal.removed_at.is_(None),
            Signal.on_long.contains(wanted) | Signal.on_short.contains(wanted),
        )
        .limit(1)
    )
    if signal is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"The TradingView signal {signal} trades it. Change it first.",
        )
    record(db, user.email, "strategy.deleted", id=strategy_id, name=saved.name)
    db.delete(saved)
    db.commit()


@router.post("/strategies/{strategy_id}/runs", status_code=status.HTTP_202_ACCEPTED)
def start_run(db: Db, strategy_id: int, body: RunIn) -> RunOut:
    _find(db, strategy_id)
    waiting = db.scalar(
        select(func.count()).select_from(BacktestRun).where(BacktestRun.status == "waiting")
    )
    if (waiting or 0) >= _MOST_WAITING:
        raise HTTPException(status.HTTP_409_CONFLICT, "Too many tests are waiting already")
    run = BacktestRun(
        strategy_id=strategy_id,
        kind=body.kind,
        definition=body.definition.model_dump(mode="json"),
        period=body.period.model_dump(mode="json"),
    )
    db.add(run)
    db.commit()
    return _run_out(run)


def _find_run(db: Db, run_id: int) -> BacktestRun:
    run = db.get(BacktestRun, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such test")
    return run


@router.get("/runs/{run_id}")
def show_run(db: Db, run_id: int) -> FullRunOut:
    run = _find_run(db, run_id)
    name = db.scalar(select(SavedStrategy.name).where(SavedStrategy.id == run.strategy_id))
    return FullRunOut(
        **_run_out(run).model_dump(),
        strategy_name=name or "",
        definition=run.definition,
        result=run.result,
    )


@router.post("/runs/{run_id}/cancel", status_code=status.HTTP_204_NO_CONTENT)
def cancel_run(db: Db, run_id: int) -> None:
    run = db.get(BacktestRun, run_id, with_for_update=True)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such test")
    if run.status == "waiting":
        run.status, run.finished_at = "cancelled", datetime.now(UTC)
    run.cancel_requested = True
    db.commit()


@router.get("/runs/{run_id}/trades")
def trades(db: Db, run_id: int, offset: int = 0) -> TradePage:
    _find_run(db, run_id)
    mine = BacktestTrade.run_id == run_id
    rows = db.scalars(
        select(BacktestTrade)
        .where(mine)
        .order_by(BacktestTrade.number)
        .offset(max(offset, 0))
        .limit(_PAGE)
    )
    return TradePage(
        total=db.scalar(select(func.count()).select_from(BacktestTrade).where(mine)) or 0,
        trades=[TradeOut.model_validate(row) for row in rows],
    )


@router.get("/runs/{run_id}/trades.csv")
def trades_csv(db: Db, run_id: int) -> Response:
    """One line for each leg, with the result of its whole trade at the end."""
    _find_run(db, run_id)
    text = io.StringIO()
    writer = csv.writer(text)
    writer.writerow(
        [
            "trade",
            "side",
            "option",
            "strike",
            "expiry",
            "lots",
            "units",
            "opened_at",
            "opened_price",
            "closed_at",
            "closed_price",
            "closed_by",
            "charges",
            "net",
            "trade_net",
        ]
    )

    def india(moment: str) -> str:
        return datetime.fromisoformat(moment).astimezone(IST).strftime("%Y-%m-%d %H:%M")

    for trade in db.scalars(
        select(BacktestTrade).where(BacktestTrade.run_id == run_id).order_by(BacktestTrade.number)
    ):
        for leg in trade.legs:
            writer.writerow(
                [
                    trade.number,
                    leg["side"],
                    leg["kind"],
                    leg["strike"],
                    leg["expiry"],
                    leg["lots"],
                    f"{leg['units']:g}",
                    india(leg["opened_at"]),
                    f"{leg['opened_price']:.2f}",
                    india(leg["closed_at"]),
                    f"{leg['closed_price']:.2f}",
                    leg["reason"],
                    f"{leg['fees']:.2f}",
                    f"{leg['net']:.2f}",
                    f"{trade.net:.2f}",
                ]
            )
    return Response(
        text.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="backtest-{run_id}.csv"'},
    )
