"""What to test a strategy on."""

from datetime import date
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from trading.lab.bars import TIMEFRAMES

Timeframe = Literal["3m", "5m", "15m", "30m", "1h", "2h", "4h", "1d"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Market(_Strict):
    """The part that a live strategy shares with its test."""

    instrument_id: int
    timeframe: Timeframe
    values: dict[str, int | float | bool | str] = {}
    direction: Literal["both", "long", "short"] = "both"
    # Shares, or futures on them. An index always means futures, and crypto a perpetual.
    trade_as: Literal["shares", "futures", "perpetual"]
    # Close everything at this time each day, in minutes after midnight in India
    close_at: Annotated[int, Field(ge=570, le=930)] | None = None

    @property
    def minutes(self) -> int:
        return TIMEFRAMES[self.timeframe]


class TestSettings(Market):
    first: date
    last: date
    capital: Annotated[float, Field(gt=0, le=1e12)]
    size_by: Literal["lots", "capital"] = "capital"
    size: Annotated[float, Field(gt=0, le=1_000_000)] = 100
    slippage_pct: Annotated[float, Field(ge=0, le=5)] = 0.03

    @model_validator(mode="after")
    def _fits(self) -> Self:
        if self.first > self.last:
            raise ValueError("The first day must be before the last")
        if self.size_by == "capital" and self.size > 1000:
            raise ValueError("At most 1,000% of the capital can be used")
        if self.close_at is not None and self.minutes >= 1440:
            raise ValueError("Closing every day needs bars shorter than a day")
        return self


type Goal = Literal["balanced", "net", "sharpe", "profit_factor"]
type Method = Literal["auto", "bayes", "genetic", "evolution", "random", "grid"]


class Range(_Strict):
    """The values to try for one input. Inputs that are not named keep their value."""

    min: float | None = None
    max: float | None = None
    step: Annotated[float, Field(gt=0)] | None = None
    options: list[str] | None = None


class SearchSettings(TestSettings):
    ranges: Annotated[dict[str, Range], Field(min_length=1, max_length=12)]
    method: Method = "auto"
    goal: Goal = "balanced"
    tries: Annotated[int, Field(ge=20, le=2000)] = 200
    least_trades: Annotated[int, Field(ge=1, le=10_000)] = 20

    def test(self) -> TestSettings:
        names = TestSettings.model_fields.keys()
        return TestSettings.model_validate(self.model_dump(include=set(names)))


def fit_values(inputs: list[dict[str, Any]], values: dict[str, Any]) -> dict[str, Any]:
    """Check the values for a strategy's inputs, and fill in the ones that are missing."""
    known = {row["name"]: row for row in inputs}
    if unknown := values.keys() - known.keys():
        raise ValueError(f"The strategy has no input called {sorted(unknown)[0]}")
    fitted: dict[str, Any] = {}
    for name, row in known.items():
        value, title = values.get(name, row["default"]), row["title"]
        match row["type"]:
            case "bool":
                if not isinstance(value, bool):
                    raise ValueError(f"{title} has to be on or off")
            case "choice":
                if value not in row["options"]:
                    raise ValueError(f"{title} has to be one of {', '.join(row['options'])}")
            case kind:
                if isinstance(value, bool) or not isinstance(value, int | float):
                    raise ValueError(f"{title} has to be a number")
                if not row["min"] <= value <= row["max"]:
                    raise ValueError(f"{title} has to be between {row['min']:g} and {row['max']:g}")
                if kind == "int":
                    if value != int(value):
                        raise ValueError(f"{title} has to be a whole number")
                    value = int(value)
                else:
                    value = float(value)
        fitted[name] = value
    return fitted
