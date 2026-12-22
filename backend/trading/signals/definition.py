"""What to hold while a chart says long or short."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Contract(_Strict):
    """A share, a perpetual, an option, or a future.

    For a future, whichever one is nearest to expiry at the time is traded, so the signal
    keeps working from month to month.
    """

    type: Literal["contract"] = "contract"
    instrument_id: int
    side: Literal["buy", "sell"]


class Options(_Strict):
    """A saved option strategy, entered at once and then run by its own rules."""

    type: Literal["strategy"] = "strategy"
    strategy_id: int


type Holding = Annotated[Contract | Options, Field(discriminator="type")]

HOLDING: TypeAdapter[Contract | Options] = TypeAdapter(Holding)
