"""The same strategy with one setting moved a little.

An edge that is real survives small changes. One that was found by trying many settings
usually does not.
"""

from datetime import datetime, time, timedelta

from pydantic import ValidationError

from trading.backtest.definition import Strategy

_MINUTES = 15


def _shift(moment: time, minutes: int) -> str:
    moved = datetime(2000, 1, 1, moment.hour, moment.minute) + timedelta(minutes=minutes)  # noqa: DTZ001
    return moved.time().isoformat()


def nearby(strategy: Strategy) -> dict[str, Strategy]:
    """Return each version by name. Versions that make no sense are left out."""
    plain = strategy.model_dump(mode="json")
    changes: dict[str, dict[str, object]] = {
        f"Enter {_MINUTES} minutes earlier": {"enter_at": _shift(strategy.enter_at, -_MINUTES)},
        f"Enter {_MINUTES} minutes later": {"enter_at": _shift(strategy.enter_at, _MINUTES)},
    }
    if not strategy.hold_to_expiry:
        changes |= {
            f"Exit {_MINUTES} minutes earlier": {"exit_at": _shift(strategy.exit_at, -_MINUTES)},
            f"Exit {_MINUTES} minutes later": {"exit_at": _shift(strategy.exit_at, _MINUTES)},
        }
    if strategy.cycle is not None:
        for words, days in (("earlier", 5), ("later", -5)):
            cycle = strategy.cycle
            changes[f"Enter 5 days {words}"] = {
                "cycle": {
                    "days_before": cycle.days_before + days,
                    "at_least": cycle.at_least + days,
                }
            }
    for words, share in (("tighter", 0.8), ("wider", 1.2)):
        moved: dict[str, object] = {}
        if any(leg.stop_pct for leg in strategy.legs):
            moved["legs"] = [
                leg | ({"stop_pct": leg["stop_pct"] * share} if leg["stop_pct"] else {})
                for leg in plain["legs"]
            ]
        if strategy.stop:
            moved["stop"] = strategy.stop * share
        if moved:
            changes[f"Stops 20% {words}"] = moved
    for words, sign in (("closer", -1), ("further away", 1)):
        legs = [leg | {"strike": _move(leg["strike"], sign)} for leg in plain["legs"]]
        changes[f"Strikes a step {words}"] = {"legs": legs}
    versions = {}
    for name, change in changes.items():
        try:
            versions[name] = Strategy.model_validate(plain | change)
        except ValidationError:
            continue
    return versions


def _move(strike: dict[str, object], sign: int) -> dict[str, object]:
    """One step out of the money (1) or towards it (-1), in the strike's own terms."""
    by, value = strike["by"], float(str(strike["value"]))
    if by == "steps":
        value += sign
    elif by == "percent":
        value += sign * 0.5
    else:  # a further strike has a lower premium and delta
        value *= 1 - 0.1 * sign
    return {"by": by, "value": value}
