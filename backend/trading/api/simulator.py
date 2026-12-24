"""The option simulator: past option chains, minute by minute, with invented positions."""

from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from typing import Annotated, Any, Literal, Self

import httpx
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from trading.api.deps import CurrentUser, Db
from trading.backtest.definition import MINUTES_A_DAY, Underlying
from trading.backtest.history import (
    HistoryError,
    NotSaved,
    day_of,
    from_minute,
    midnight,
    to_minute,
)
from trading.backtest.rules import CRYPTO_EXPIRES, INDIA_EXPIRES
from trading.core.audit import record
from trading.core.config import IST
from trading.core.db import get_engine
from trading.fyers import connection
from trading.instruments.models import Market
from trading.market_data.calendar import last_trading_day
from trading.simulator import view
from trading.simulator.models import Simulation
from trading.simulator.service import Desk, make_source, request_load
from trading.simulator.tape import Contract, Held, Need, Scene

router = APIRouter(prefix="/simulator", tags=["simulator"])

_LONGEST = 60  # days between opening a position and the moment shown
_FIRST = {Underlying.BTC: date(2024, 1, 26), Underlying.ETH: date(2024, 2, 9)}
_FIRST_INDIA, _FIRST_SENSEX = date(2018, 10, 10), date(2023, 8, 7)


@lru_cache
def desk() -> Desk:
    return Desk(get_engine(), make_source(get_engine(), httpx.Client()))


class UnderlyingOut(BaseModel):
    key: Underlying
    market: Market
    currency: str
    first_day: date
    last_day: date  # the latest day that is over


class OptionsOut(BaseModel):
    underlyings: list[UnderlyingOut]
    last_day: date
    fyers: Literal["none", "standard", "prime"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


Moment = Annotated[datetime, Field(description="With its offset from UTC")]


class PositionIn(_Strict):
    id: Annotated[str, StringConstraints(min_length=1, max_length=40)]
    expiry: date
    strike: float = Field(gt=0, le=1e9, allow_inf_nan=False)
    kind: Literal["CE", "PE"]
    side: Literal["buy", "sell"]
    lots: int = Field(ge=1, le=1_000_000)
    opened_at: Moment
    closed_at: Moment | None = None
    counts: bool = True

    @model_validator(mode="after")
    def _in_order(self) -> Self:
        moments = [self.opened_at] + ([self.closed_at] if self.closed_at else [])
        if any(moment.tzinfo is None for moment in moments):
            raise ValueError("Times need an offset from UTC")
        if self.closed_at is not None and self.closed_at < self.opened_at:
            raise ValueError("A position cannot be closed before it was opened")
        return self


class Setup(_Strict):
    """What the user sees: a moment, a chain and positions."""

    underlying: Underlying
    at: Moment
    expiry: date | None = None
    positions: list[PositionIn] = Field(default=[], max_length=40)

    @model_validator(mode="after")
    def _fits(self) -> Self:
        if self.at.tzinfo is None:
            raise ValueError("Times need an offset from UTC")
        if len({item.id for item in self.positions}) < len(self.positions):
            raise ValueError("Every position needs its own id")
        return self


class ViewIn(_Strict):
    setup: Setup
    # Where to go if the exchange was closed on that day.
    step: Literal[-1, 1] = -1
    around: int = Field(default=8, ge=1, le=60)
    vol_shift: float = Field(default=0, ge=-0.9, le=5, allow_inf_nan=False)
    target_at: datetime | None = None
    again: bool = False  # try a failed download once more


class PrepareIn(_Strict):
    """The screen the user is looking at."""

    setup: Setup
    around: int = Field(default=8, ge=1, le=60)
    days: int = Field(default=2, ge=1, le=3)


class NextDay(BaseModel):
    day: date
    state: Literal["ready", "loading", "failed", "skipped"]
    progress: int = 0


class PrepareOut(BaseModel):
    days: list[NextDay]
    last: bool  # there is no day after these


class Loading(BaseModel):
    state: Literal["loading", "failed"]
    progress: int = 0
    doing: str | None = None
    error: str | None = None


class Ready(BaseModel):
    state: Literal["ready"] = "ready"
    view: dict[str, Any]


class SimulationIn(_Strict):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    setup: Setup


class SimulationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    setup: dict[str, Any]
    updated_at: datetime


@router.get("/options")
def options(db: Db) -> OptionsOut:
    login, saved = connection.current_login(db, datetime.now(UTC)), connection.get(db)
    plan: Any = saved.plan if login and saved else "none"

    today = datetime.now(IST).date()

    def first_day(underlying: Underlying) -> date:
        india = _FIRST_SENSEX if underlying == Underlying.SENSEX else _FIRST_INDIA
        return _FIRST.get(underlying, india)

    return OptionsOut(
        underlyings=[
            UnderlyingOut(
                key=item,
                market=item.market,
                currency=item.currency,
                first_day=first_day(item),
                last_day=_last_day(item, today),
            )
            for item in Underlying
        ],
        last_day=today - timedelta(days=1),
        fyers=plan,
    )


def _last_day(underlying: Underlying, today: date) -> date:
    """The latest day that is over and had trading."""
    if underlying.market == Market.CRYPTO:
        return today - timedelta(days=1)
    return last_trading_day(today)


def _need(body: ViewIn) -> tuple[Need, list[view.Position]]:
    setup = body.setup
    minute = to_minute(setup.at)
    day = day_of(minute)
    expires = CRYPTO_EXPIRES if setup.underlying.market == Market.CRYPTO else INDIA_EXPIRES
    positions: list[view.Position] = []
    held: dict[Contract, date] = {}
    for item in setup.positions:
        contract = Contract(item.expiry, item.strike, item.kind)
        opened = to_minute(item.opened_at)
        if day_of(opened) <= day:
            if (day - day_of(opened)).days > _LONGEST:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    f"A position can be followed for {_LONGEST} days at most",
                )
            first = min(day_of(opened), held.get(contract, day))
            held[contract] = first
        positions.append(
            view.Position(
                id=item.id,
                contract=contract,
                bought=item.side == "buy",
                lots=item.lots,
                opened_at=opened,
                closed_at=to_minute(item.closed_at) if item.closed_at else None,
                counts=item.counts,
            )
        )
    need = Need(
        underlying=setup.underlying,
        day=day,
        step=body.step,
        expiry=setup.expiry,
        late=minute - midnight(day) >= expires,
        around=body.around,
        held=tuple(
            Held(contract, first, min(day, contract.expiry))
            for contract, first in sorted(
                held.items(), key=lambda item: (item[0].expiry, item[0].strike, item[0].kind)
            )
            if first <= contract.expiry
        ),
    )
    return need, positions


@router.post("/view")
def show(db: Db, body: ViewIn) -> Ready | Loading:
    """One moment, if its prices are saved. Otherwise they are downloaded first, once."""
    need, positions = _need(body)
    try:
        scene = desk().scene(need)
    except NotSaved:
        load = request_load(db, need, again=body.again)
        if load.status != "failed":
            return Loading(state="loading", progress=load.progress, doing=load.doing)
        try:  # a day recorded in part is better than nothing
            scene = desk().scene(need, partly=True)
        except HistoryError:
            return Loading(state="failed", error=load.error)
    except HistoryError as exc:
        return Loading(state="failed", error=str(exc))
    return Ready(view=_draw(scene, body, positions))


@router.post("/prepare")
def prepare(db: Db, body: PrepareIn) -> PrepareOut:
    """Get the days after the one on the screen, before the clock reaches them.

    The dashboard asks again until they are ready. They are found one after the other, because
    only the prices tell on which day the exchange was open next.
    """
    end = _last_day(body.setup.underlying, datetime.now(IST).date())
    day, days = day_of(to_minute(body.setup.at)), list[NextDay]()
    if (rest := _prepare_day(db, body, day)) is not None and rest.state != "ready":
        return PrepareOut(days=[rest], last=day >= end)  # the evening of this day
    while len(days) < body.days and day < end:
        found = _prepare_day(db, body, day + timedelta(days=1))
        if found is None:
            break
        day = found.day
        days.append(found)
        if found.state != "ready":
            break
    return PrepareOut(days=days, last=day >= end)


def _prepare_day(db: Db, body: PrepareIn, day: date) -> NextDay | None:
    """None if the positions cannot be followed that far."""
    moments = [midnight(day)]
    if body.setup.underlying.market == Market.CRYPTO:
        # Trading goes on after the contracts of the day have expired, with other contracts.
        moments.append(midnight(day) + CRYPTO_EXPIRES)
    for minute in moments:
        setup = body.setup.model_copy(update={"at": from_minute(minute)})
        try:
            need, _ = _need(ViewIn(setup=setup, step=1, around=body.around))
        except HTTPException:
            return None
        try:
            day = desk().scene(need).day
        except NotSaved:
            return _queue(db, need)
        except HistoryError:
            return NextDay(day=day, state="failed")
    return NextDay(day=day, state="ready")


def _queue(db: Db, need: Need) -> NextDay:
    if need.underlying.market == Market.INDIA:
        # Without Prime, Fyers gives past options only a few times a day. The user decides
        # what those are used for.
        saved = connection.get(db)
        prime = saved is not None and saved.plan == "prime"
        if not prime or connection.current_login(db, datetime.now(UTC)) is None:
            return NextDay(day=need.day, state="skipped")
    load = request_load(db, need, background=True)
    if load.status == "failed":
        return NextDay(day=need.day, state="failed")
    return NextDay(day=need.day, state="loading", progress=load.progress)


def _draw(scene: Scene, body: ViewIn, positions: list[view.Position]) -> dict[str, Any]:
    minute = to_minute(body.setup.at)
    # Moved to another day, because the exchange was closed on this one.
    minute += midnight(scene.day) - midnight(day_of(minute))
    assert midnight(scene.day) <= minute < midnight(scene.day) + MINUTES_A_DAY
    seen = view.build(
        scene,
        body.setup.underlying,
        minute,
        [item for item in positions if item.contract in scene.held],
        vol_shift=body.vol_shift,
        target=to_minute(body.target_at) if body.target_at else None,
    )
    return seen


@router.get("/saved")
def list_saved(db: Db) -> list[SimulationOut]:
    rows = db.scalars(select(Simulation).order_by(Simulation.updated_at.desc()))
    return [SimulationOut.model_validate(row) for row in rows]


def _commit(db: Db, name: str) -> None:
    try:
        db.commit()
    except IntegrityError:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"There is already a simulation called {name!r}"
        ) from None


@router.post("/saved", status_code=status.HTTP_201_CREATED)
def save(db: Db, user: CurrentUser, body: SimulationIn) -> dict[str, int]:
    saved = Simulation(name=body.name, setup=body.setup.model_dump(mode="json"))
    db.add(saved)
    record(db, user.email, "simulation.created", name=body.name)
    _commit(db, body.name)
    return {"id": saved.id}


@router.put("/saved/{simulation_id}", status_code=status.HTTP_204_NO_CONTENT)
def change(db: Db, simulation_id: int, body: SimulationIn) -> None:
    saved = db.get(Simulation, simulation_id, with_for_update=True)
    if saved is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such simulation")
    saved.name, saved.setup = body.name, body.setup.model_dump(mode="json")
    saved.updated_at = datetime.now(UTC)
    _commit(db, body.name)


@router.delete("/saved/{simulation_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove(db: Db, user: CurrentUser, simulation_id: int) -> None:
    name = db.scalar(
        delete(Simulation).where(Simulation.id == simulation_id).returning(Simulation.name)
    )
    if name is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such simulation")
    record(db, user.email, "simulation.deleted", name=name)
    db.commit()
