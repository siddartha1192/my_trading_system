"""The strategy builder: live option chains, planned legs and their payoff."""

from datetime import date, datetime
from functools import lru_cache
from typing import Annotated, Any, Literal, Self

import httpx
from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from trading.autorun.prices import NoPrices
from trading.backtest.definition import Underlying
from trading.builder.board import PlannedLeg, draw
from trading.builder.market import LiveMarket
from trading.core.db import get_engine
from trading.instruments.models import Market
from trading.simulator.tape import Contract

router = APIRouter(prefix="/builder", tags=["builder"])


@lru_cache
def market() -> LiveMarket:
    return LiveMarket(get_engine(), httpx.Client())


class BuilderUnderlying(BaseModel):
    key: Underlying
    market: Market
    currency: str


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class LegIn(_Strict):
    id: Annotated[str, StringConstraints(min_length=1, max_length=40)]
    expiry: date
    strike: float = Field(gt=0, le=1e9, allow_inf_nan=False)
    kind: Literal["CE", "PE"]
    side: Literal["buy", "sell"]
    lots: int = Field(ge=1, le=1_000_000)
    # What was paid or received. Without it, what an order would pay or get now.
    entry: float | None = Field(default=None, gt=0, le=1e9, allow_inf_nan=False)
    counts: bool = True


class BuilderIn(_Strict):
    underlying: Underlying
    expiry: date | None = None
    legs: list[LegIn] = Field(default=[], max_length=40)
    around: int = Field(default=8, ge=1, le=60)
    vol_shift: float = Field(default=0, ge=-0.9, le=5, allow_inf_nan=False)
    target_at: datetime | None = None

    @model_validator(mode="after")
    def _fits(self) -> Self:
        if self.target_at is not None and self.target_at.tzinfo is None:
            raise ValueError("Times need an offset from UTC")
        if len({leg.id for leg in self.legs}) < len(self.legs):
            raise ValueError("Every leg needs its own id")
        return self


class LiveView(BaseModel):
    state: Literal["ready"] = "ready"
    view: dict[str, Any]


class NoView(BaseModel):
    state: Literal["failed"] = "failed"
    error: str


@router.get("/options")
def options() -> list[BuilderUnderlying]:
    return [
        BuilderUnderlying(key=item, market=item.market, currency=item.currency)
        for item in Underlying
    ]


@router.post("/view")
def show(body: BuilderIn) -> LiveView | NoView:
    """The chain and the legs at this moment. The dashboard asks again every few seconds."""
    legs = [
        PlannedLeg(
            id=leg.id,
            contract=Contract(leg.expiry, leg.strike, leg.kind),
            bought=leg.side == "buy",
            lots=leg.lots,
            entry=leg.entry,
            counts=leg.counts,
        )
        for leg in body.legs
    ]
    try:
        seen = draw(
            market(),
            body.underlying,
            body.expiry,
            legs,
            around=body.around,
            vol_shift=body.vol_shift,
            target=body.target_at,
        )
    except NoPrices as exc:
        return NoView(error=str(exc))
    if seen is None:
        return NoView(
            error=f"No {body.underlying} options are in the contract list yet. It is updated every"
            " morning, and on the Market data page."
        )
    return LiveView(view=seen)
