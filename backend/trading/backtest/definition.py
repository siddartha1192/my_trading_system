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


class OiRsi(_Strict):
    """What the "rsi" setup looks at besides `lookback` and `strikes`. See `trading/oi/gap.py`."""

    # Change of puts minus calls within the lookback, in % of the open interest looked at.
    min_push_pct: float = Field(default=2, gt=0, le=50, allow_inf_nan=False)
    length: int = Field(default=14, ge=2, le=50)  # steps of 3 minutes
    # A call needs RSI to cross above this, and a put below 100 minus this.
    start: float = Field(default=55, gt=50, le=90, allow_inf_nan=False)
    stretched: float = Field(default=75, gt=50, le=100, allow_inf_nan=False)  # and not beyond
    fresh: int = Field(default=15, ge=3, le=60, multiple_of=3)  # minutes since it crossed

    @model_validator(mode="after")
    def _in_order(self) -> Self:
        if self.stretched <= self.start:
            raise ValueError("RSI must count as stretched only beyond the level it has to cross")
        return self


class OiSignal(_Strict):
    """Wait for open interest to show a direction, instead of entering at a fixed time.

    The legs are written for a rising market. When the signal points down, calls and puts
    change places. What the signal looks at is in `trading/oi/signal.py`.
    """

    # wall: the price has just gone through the strike with the most open interest, and its
    # writers are leaving. flow: new positions and the price agree, wall or not.
    # rsi: puts minus calls shifts to one side, and RSI has just started to move with it.
    setup: Literal["wall", "flow", "rsi"] = "wall"
    until: time  # no entry after this. The strategy's `enter_at` is when it starts looking.
    lookback: int = Field(default=15, ge=6, le=90, multiple_of=3)  # minutes
    strikes: int = Field(default=6, ge=3, le=15)  # looked at on each side of the money
    min_score: int = Field(default=60, ge=30, le=95)  # out of 100
    # Left out for the other setups, so that strategies saved before it existed stay the same.
    rsi: OiRsi | None = Field(default=None, exclude_if=lambda rsi: rsi is None)

    @model_validator(mode="after")
    def _has_its_values(self) -> Self:
        if (self.setup == "rsi") != (self.rsi is not None):
            raise ValueError("The RSI values belong to the setup with RSI, which needs them")
        return self


class MonthlyCycle(_Strict):
    """One trade for each monthly expiry in India, opened weeks ahead.

    Only one trade is open at a time, and the next one is always for a later expiry. It is
    opened `days_before` trading days before that expiry. If that day has passed:

    - After a stop or target, the next month is taken at once (`after_limit`).
    - Otherwise, such as after an expiry, a month with fewer than `at_least` days left is
      passed over. Or every later trade would be opened when the last one expired, which is
      never `days_before` ahead.
    """

    days_before: int = Field(default=40, ge=2, le=50)
    at_least: int = Field(default=30, ge=1, le=50)
    after_limit: Literal["next_month", "schedule"] = "next_month"

    @model_validator(mode="after")
    def _in_order(self) -> Self:
        if self.at_least > self.days_before:
            raise ValueError("The latest entry cannot come before the usual one")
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
    # Left out when there is none, so that strategies saved before it existed stay the same.
    signal: OiSignal | None = Field(default=None, exclude_if=lambda signal: signal is None)

    cycle: MonthlyCycle | None = Field(default=None, exclude_if=lambda cycle: cycle is None)

    @model_validator(mode="after")
    def _cycle_fits(self) -> Self:
        if self.cycle is None:
            return self
        if self.underlying.market != Market.INDIA:
            raise ValueError("One trade for each monthly expiry is only possible in India")
        if any(leg.expiry != "monthly" for leg in self.legs):
            raise ValueError("With one trade for each monthly expiry, every leg must be monthly")
        if self.signal is not None or self.days_to_expiry:
            raise ValueError(
                "One trade for each monthly expiry sets the day of the entry, so it cannot be"
                " combined with a signal or with other days before expiry"
            )
        return self

    @model_validator(mode="after")
    def _fits_together(self) -> Self:
        moments = [self.enter_at, self.exit_at] + ([self.signal.until] if self.signal else [])
        for moment in moments:
            if moment.second or moment.microsecond or moment.tzinfo:
                raise ValueError("Times must be whole minutes in India time")
            if self.underlying.market == Market.INDIA and not (INDIA_OPENS < moment < INDIA_CLOSES):
                raise ValueError("Indian strategies must trade between 09:16 and 15:29")
        if not self.hold_to_expiry and not self.exit_after_days and self.exit_at <= self.enter_at:
            raise ValueError("The exit must come after the entry")
        if self.signal is not None:
            if self.signal.until <= self.enter_at:
                raise ValueError("The last entry must come after the first")
            if (
                not self.hold_to_expiry
                and not self.exit_after_days
                and self.exit_at <= self.signal.until
            ):
                raise ValueError("The exit must come after the last entry")
        if self.trail and self.stop is None:
            raise ValueError("Trailing needs a stop loss for the whole trade")
        return self

    def pointing(self, up: bool) -> Self:
        """The strategy for a rising or a falling market."""
        if up:
            return self
        turned = [
            leg.model_copy(update={"option": "PE" if leg.option == "CE" else "CE"})
            for leg in self.legs
        ]
        return self.model_copy(update={"legs": turned})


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
