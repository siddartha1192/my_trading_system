"""Runs one strategy's code. Started for each job by the server, in the sealed container.

It is given a socket, limits itself, and then answers until the other side hangs up.
"""

import resource
import socket
import sys
import traceback
from types import CodeType, ModuleType, SimpleNamespace
from typing import Any

import numpy as np

from trading.sandbox import lab, wire
from trading.sandbox.check import BadCode, check

_NAME = "<strategy>"
_MEMORY = 1536 * 1024 * 1024
_PRICES = ("open", "high", "low", "close", "volume")
_LEVELS = ("stop", "target", "stop_distance", "target_distance", "trail_distance")
_ORDERS = ("long_at", "short_at")


class Failed(Exception):
    """The strategy's code did something wrong. The message is for its author."""


class Job:
    def __init__(self) -> None:
        self._code: CodeType | None = None
        self._inputs: dict[str, dict[str, Any]] = {}
        self._bars: lab.Bars | None = None
        self._space: dict[str, Any] = {}

    def load(self, header: dict[str, Any]) -> dict[str, Any]:
        text = str(header["code"])
        check(text)
        self._code = compile(text, _NAME, "exec")
        self._start()
        described = lab.describe(self._space.get("inputs"))
        self._inputs = {row["name"]: row for row in described}
        return {"inputs": described}

    def _start(self) -> None:
        """Run the module from the beginning, so that no run can see what another left."""
        assert self._code is not None
        self._space = {"__name__": "strategy", "__builtins__": __builtins__}
        exec(self._code, self._space)  # noqa: S102

    def prices(self, header: dict[str, Any], arrays: wire.Arrays) -> dict[str, Any]:
        self._bars = lab.Bars(
            arrays["starts"],
            arrays["ends"],
            {name: arrays[name].astype(np.float64) for name in _PRICES},
            is_india=bool(header["is_india"]),
            session_end=int(header["session_end"]),
        )
        return {}

    def run(self, header: dict[str, Any]) -> tuple[dict[str, Any], wire.Arrays]:
        assert self._bars is not None
        count = min(int(header.get("bars") or len(self._bars)), len(self._bars))
        first = max(int(header.get("first") or 0), 0)
        bars = self._bars
        if count < len(bars) or first:
            part = slice(first, count)
            bars = lab.Bars(
                bars._starts[part],
                bars._ends[part],
                {name: getattr(bars, name).to_numpy()[part] for name in _PRICES},
                is_india=bars._is_india,
                session_end=bars._session_end,
            )
        else:
            # A fresh copy, because the code may have changed its prices.
            bars = lab.Bars(
                bars._starts,
                bars._ends,
                {name: getattr(bars, name).to_numpy() for name in _PRICES},
                is_india=bars._is_india,
                session_end=bars._session_end,
            )
        values = {name: row["default"] for name, row in self._inputs.items()}
        values |= {name: value for name, value in header["values"].items() if name in values}
        self._start()
        result = self._space["strategy"](bars, SimpleNamespace(**values))
        return {}, _result(result, len(bars))


def _result(result: Any, count: int) -> wire.Arrays:
    if not isinstance(result, lab.Signals):
        result = lab.Signals(position=result)

    def numbers(name: str, value: Any) -> Any:
        try:
            array = np.asarray(value, dtype=np.float64)
        except (TypeError, ValueError):
            raise Failed(f"{name} has to be a list of numbers") from None
        if array.ndim == 0:
            array = np.full(count, float(array))
        if array.shape != (count,):
            raise Failed(f"{name} has {array.shape} values for {count} bars")
        return array

    if result.position is None:
        raise Failed("strategy returned nothing. It has to return a position or Signals")
    position = np.nan_to_num(numbers("position", result.position))
    if not np.isin(position, (-1, 0, 1)).all():
        raise Failed("position can only be 1, 0 or -1")
    out: wire.Arrays = {"position": position.astype(np.int8)}
    for name in (*_LEVELS, *_ORDERS):
        if (value := getattr(result, name)) is not None:
            out[name] = numbers(name, value)
    if result.entry is not None:
        out["entry"] = (np.nan_to_num(numbers("entry", result.entry)) != 0).astype(np.int8)
    return out


def explain(exc: BaseException) -> str:
    """What went wrong, and in which line of the strategy."""
    lines = [
        frame.lineno for frame in traceback.extract_tb(exc.__traceback__) if frame.filename == _NAME
    ]
    said = str(exc)[:600]
    if isinstance(exc, Failed | BadCode):
        return said
    if isinstance(exc, MemoryError):
        said = "it needs too much memory"
    where = f"Line {lines[-1]}: " if lines else ""
    return f"{where}{type(exc).__name__}: {said}" if said else f"{where}{type(exc).__name__}"


def answer(job: Job, connection: socket.socket) -> None:
    header, arrays = wire.receive(connection)
    found: wire.Arrays = {}
    try:
        with np.errstate(all="ignore"):
            match header.get("do"):
                case "load":
                    reply = job.load(header)
                case "prices":
                    reply = job.prices(header, arrays)
                case "run":
                    reply, found = job.run(header)
                case _:
                    raise Failed("unknown request")
    except (Exception, SystemExit) as exc:
        wire.send(connection, {"error": explain(exc)})
        return
    wire.send(connection, reply, found)


def main() -> None:
    connection = socket.socket(fileno=int(sys.argv[1]))
    resource.setrlimit(resource.RLIMIT_AS, (_MEMORY, _MEMORY))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    resource.setrlimit(resource.RLIMIT_NPROC, (32, 32))
    # Strategies import it as `lab`, whatever this package is called.
    module = ModuleType("lab")
    module.__dict__.update({k: v for k, v in vars(lab).items() if not k.startswith("_")})
    sys.modules["lab"] = module
    sys.setrecursionlimit(500)
    job = Job()
    try:
        while True:
            answer(job, connection)
    except (wire.Broken, OSError):
        return


if __name__ == "__main__":
    main()
