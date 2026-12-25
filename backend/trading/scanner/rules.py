"""What a scan is: a list of shares and a set of rules."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from trading.indicators.catalog import INDICATORS, INTRADAY, TIMEFRAMES, Timeframe

MAX_RULES = 20
MAX_DEPTH = 3
MAX_BARS_AGO = 50


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Operand(_Strict):
    """An indicator value, such as the 14-bar RSI on 15-minute bars, 1 bar ago."""

    indicator: str
    params: dict[str, float] = {}
    timeframe: Timeframe = "day"
    ago: Annotated[int, Field(ge=0, le=MAX_BARS_AGO)] = 0

    @model_validator(mode="after")
    def _check(self) -> "Operand":
        indicator = INDICATORS.get(self.indicator)
        if indicator is None:
            raise ValueError(f"There is no filter called {self.indicator!r}")
        if self.timeframe not in indicator.timeframes:
            raise ValueError(f"{indicator.label} does not work on {TIMEFRAMES[self.timeframe]}")
        known = {param.key: param for param in indicator.params}
        if unknown := self.params.keys() - known.keys():
            raise ValueError(f"{indicator.label} has no setting {sorted(unknown)[0]!r}")
        self.params = {key: self.params.get(key, param.default) for key, param in known.items()}
        for key, param in known.items():
            value = self.params[key]
            if not param.least <= value <= param.most or (param.whole and value != int(value)):
                raise ValueError(
                    f"{indicator.label}: {param.label} must be between"
                    f" {param.least:g} and {param.most:g}"
                )
        if self.indicator.startswith("macd") and self.params["fast"] >= self.params["slow"]:
            raise ValueError("MACD: Fast must be smaller than Slow")
        if self.indicator.startswith("opening") and self.params["minutes"] % 15:
            raise ValueError(f"{indicator.label}: Minutes must be a multiple of 15")
        return self

    @property
    def label(self) -> str:
        indicator = INDICATORS[self.indicator]
        settings = ", ".join(f"{self.params[param.key]:g}" for param in indicator.params)
        text = f"{indicator.label} ({settings})" if settings else indicator.label
        ago = f", {self.ago} bar{'s' if self.ago > 1 else ''} ago" if self.ago else ""
        return f"{text}, {TIMEFRAMES[self.timeframe].lower()}{ago}"


Comparison = Literal["above", "below", "crosses_above", "crosses_below", "is_true", "is_false"]


class Rule(_Strict):
    type: Literal["rule"] = "rule"
    left: Operand
    compare: Comparison
    # Compared with either a number, or another indicator times `times`.
    value: float | None = None
    right: Operand | None = None
    times: Annotated[float, Field(gt=0, le=1000)] = 1

    @model_validator(mode="after")
    def _check(self) -> "Rule":
        unit = INDICATORS[self.left.indicator].unit
        label = INDICATORS[self.left.indicator].label
        if (unit == "yes/no") != (self.compare in ("is_true", "is_false")):
            raise ValueError(f"{label} cannot be compared that way")
        if unit == "yes/no":
            if self.value is not None or self.right is not None:
                raise ValueError(f"{label} is yes or no, so it needs nothing to compare with")
            return self
        if (self.value is None) == (self.right is None):
            raise ValueError(f"{label}: compare with either a number or another filter")
        if self.right is not None and INDICATORS[self.right.indicator].unit != unit:
            other = INDICATORS[self.right.indicator].label
            raise ValueError(f"{label} and {other} measure different things")
        return self


class Group(_Strict):
    type: Literal["group"] = "group"
    match: Literal["all", "any", "none"] = "all"
    items: Annotated[list["Item"], Field(min_length=1, max_length=MAX_RULES)]


type Item = Annotated[Rule | Group, Field(discriminator="type")]
Symbol = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, max_length=40)]


class Definition(_Strict):
    shares: Literal["nse", "fno", "watchlist", "custom"] = "nse"
    symbols: Annotated[list[Symbol], Field(max_length=5000)] = []
    # Also use bars still in progress. Their signals can disappear before the bar ends.
    early: bool = False
    rules: Group
    # Which matches to show first: those with the highest value of this. Without it, by name.
    best_first: Operand | None = None

    @model_validator(mode="after")
    def _check(self) -> "Definition":
        if (self.shares == "custom") != bool(self.symbols):
            raise ValueError("Add at least one symbol to your own list")
        if len(self.all_rules()) > MAX_RULES:
            raise ValueError(f"A scan can have at most {MAX_RULES} rules")
        if _depth(self.rules) > MAX_DEPTH:
            raise ValueError("The groups are nested too deeply")
        if self.best_first is not None:
            indicator = INDICATORS[self.best_first.indicator]
            if indicator.unit == "yes/no" or self.best_first.timeframe != "day":
                raise ValueError(f"{indicator.label} cannot be used to put the best first")
        return self

    def all_rules(self) -> list[Rule]:
        return list(_flatten(self.rules))

    @property
    def timeframes(self) -> list[Timeframe]:
        """Every timeframe used, finest first."""
        used = {
            operand.timeframe
            for rule in self.all_rules()
            for operand in (rule.left, rule.right)
            if operand is not None
        }
        return [timeframe for timeframe in TIMEFRAMES if timeframe in used]

    @property
    def needs_company(self) -> bool:
        """Whether a rule depends on company figures."""
        return any(
            INDICATORS[operand.indicator].needs_company
            for rule in self.all_rules()
            for operand in (rule.left, rule.right)
            if operand is not None
        )

    @property
    def is_intraday(self) -> bool:
        return self.timeframes[0] in INTRADAY


def _flatten(group: Group) -> list[Rule]:
    rules: list[Rule] = []
    for item in group.items:
        rules += _flatten(item) if isinstance(item, Group) else [item]
    return rules


def _depth(group: Group) -> int:
    return 1 + max((_depth(item) for item in group.items if isinstance(item, Group)), default=0)
