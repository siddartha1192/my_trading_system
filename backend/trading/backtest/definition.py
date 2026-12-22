"""What a strategy does, as the option builder describes it."""

from datetime import date, time
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from trading.instruments.models import Market

MINUTES_A_DAY = 24 * 60
INDIA_OPENS, INDIA_CLOSES = time(9, 15), time(15, 30)


class Underlying(StrEnum):
    NIFTY = "NIFTY"
    BANKNIFTY = "BANKNIFTY"
    FINNIFTY = "FINNIFTY"
    MIDCPNIFTY = "MIDCPNIFTY"
    SENSEX = "SENSEX"
    BTC = "BTC"
    ETH = "ETH"

    @property
    def market(self) -> Market:
        return Market.CRYPTO if self in (Underlying.BTC, Underlying.ETH) else Market.INDIA

    @property
    def currency(self) -> str:
        return "USD" if self.market == Market.CRYPTO else "INR"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


Percent = Annotated[float, Field(gt=0, le=1000, allow_inf_nan=False)]


class Strike(_Strict):
    """How to choose a strike at the moment of entry.

    steps: listed strikes away from the money. 0 is at the money, 2 is two strikes out of
    the money, -1 is one strike in the money. percent: distance out of the money.
    premium: the strike whose price is closest. delta: the strike whose delta is closest.
    """

    by: Literal["steps", "percent", "premium", "delta"] = "steps"
    value: float = Field(default=0, ge=-1_000_000, le=1_000_000, allow_inf_nan=False)

    @model_validator(mode="after")
    def _value_fits(self) -> Self:
        if self.by == "steps" and (self.value != int(self.value) or abs(self.value) > 50):
            raise ValueError("Strike steps must be a whole number from -50 to 50")
        if self.by == "percent" and abs(self.value) > 50:
            raise ValueError("A strike can be at most 50% away")
        if self.by == "premium" and self.value <= 0:
            raise ValueError("The premium must be above zero")
        if self.by == "delta" and not 0.01 <= self.value <= 0.99:
            raise ValueError("Delta must be between 0.01 and 0.99")
        return self


class Leg(_Strict):
    side: Literal["buy", "sell"]
    option: Literal["CE", "PE"]
    lots: int = Field(default=1, ge=1, le=100_000)
    # weekly is the next Friday on Delta, and the nearest expiry in India.
    expiry: Literal["nearest", "next", "weekly", "monthly"] = "nearest"
    strike: Strike = Strike()
    # Both are a share of the price it was opened at.
    stop_pct: Percent | None = None
    target_pct: Percent | None = None
    trail: bool = False  # the stop keeps its distance from the best price so far
    # After a stop: open it again at once, or when the price returns to where it was opened.
    reentries: int = Field(default=0, ge=0, le=5)
    reenter: Literal["now", "at_cost"] = "at_cost"

    @model_validator(mode="after")
    def _fits(self) -> Self:
        if self.side == "sell" and self.target_pct is not None and self.target_pct >= 100:
            raise ValueError("A sold option cannot gain more than 100% of its price")
        if self.side == "buy" and self.stop_pct is not None and self.stop_pct >= 100:
            raise ValueError("A bought option cannot lose more than 100% of its price")
        if (self.trail or self.reentries) and self.stop_pct is None:
            raise ValueError("Trailing and opening again need a stop loss on the leg")
        return self


class Strategy(_Strict):
    underlying: Underlying
    legs: list[Leg] = Field(min_length=1, max_length=8)
    enter_at: time  # India time, as everywhere
    exit_at: time
    exit_after_days: int = Field(default=0, ge=0, le=45)  # trading days in India
    hold_to_expiry: bool = False
    weekdays: list[Annotated[int, Field(ge=0, le=6)]] = Field(  # 0 is Monday
        default=[0, 1, 2, 3, 4, 5, 6], min_length=1, max_length=7
    )
    # Only enter this many days before the first leg expires. Empty means any day.
    days_to_expiry: list[Annotated[int, Field(ge=0, le=60)]] = Field(default=[], max_length=30)
    # For all legs together, after charges. `premium` is a share of the premium paid or
    # received at entry, so it keeps its meaning when prices change over the years.
    stop: float | None = Field(default=None, gt=0, le=1e9, allow_inf_nan=False)
    target: float | None = Field(default=None, gt=0, le=1e9, allow_inf_nan=False)
    limit_unit: Literal["money", "premium"] = "money"
    trail: bool = False
    # When one leg is stopped, the others are closed if they fall back to their entry price.
    move_to_cost: bool = False

    @model_validator(mode="after")
    def _fits_together(self) -> Self:
        for moment in (self.enter_at, self.exit_at):
            if moment.second or moment.microsecond or moment.tzinfo:
                raise ValueError("Times must be whole minutes in India time")
            if self.underlying.market == Market.INDIA and not (INDIA_OPENS < moment < INDIA_CLOSES):
                raise ValueError("Indian strategies must trade between 09:16 and 15:29")
        if not self.hold_to_expiry and not self.exit_after_days and self.exit_at <= self.enter_at:
            raise ValueError("The exit must come after the entry")
        if self.trail and self.stop is None:
            raise ValueError("Trailing needs a stop loss for the whole trade")
        return self


class Period(_Strict):
    """The test itself: which days, how much money, and how badly orders fill."""

    first_day: date
    last_day: date
    capital: float = Field(gt=0, le=1e12, allow_inf_nan=False)
    # Lost against the market price on each order, as a share of the option's price.
    slippage_pct: float = Field(default=1.0, ge=0, le=25, allow_inf_nan=False)

    @model_validator(mode="after")
    def _in_order(self) -> Self:
        if self.last_day < self.first_day:
            raise ValueError("The last day must not be before the first")
        if (self.last_day - self.first_day).days > 366 * 9:
            raise ValueError("A test can cover at most 9 years")
        return self
