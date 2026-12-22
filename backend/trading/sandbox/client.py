"""Runs strategy code in the sandbox, from the outside."""

import socket
from types import TracebackType
from typing import Any, Self

import numpy as np
from numpy.typing import NDArray

from trading.core.config import get_settings
from trading.lab.bars import Bars
from trading.sandbox import wire

_PRICES = ("open", "high", "low", "close", "volume")
_LEVELS = ("stop", "target", "stop_distance", "target_distance", "trail_distance")


class StrategyFailed(Exception):
    """The strategy's code did not work. Safe to show to the user."""


class SandboxDown(Exception):
    """The sandbox did not answer, which says nothing about the code."""


class Wishes:
    """What a strategy wants after each bar. Checked, because the code is not trusted."""

    __slots__ = ("entry", "levels", "position")

    def __init__(self, arrays: wire.Arrays, count: int) -> None:
        def column(name: str) -> NDArray[Any]:
            values = arrays[name]
            if len(values) != count:
                raise StrategyFailed(f"{name} does not have one value for each bar")
            return values

        if "position" not in arrays:
            raise StrategyFailed("It gave no position")
        self.position = np.clip(column("position"), -1, 1).astype(np.int8)
        self.entry = column("entry") != 0 if "entry" in arrays else None
        self.levels: dict[str, NDArray[np.float64]] = {}
        for name in _LEVELS:
            if name in arrays:
                values = column(name).astype(np.float64)
                # A price or a distance of zero or less means that there is none.
                self.levels[name] = np.where(np.isfinite(values) & (values > 0), values, np.nan)

    def same(self, other: "Wishes", count: int, skip: int = 0) -> bool:
        """Do the first `count` bars say the same? `skip` leaves out the first ones."""
        part = slice(skip, count)
        if not np.array_equal(self.position[part], other.position[part]):
            return False
        held = self.position[part] != 0  # levels only matter while something is held
        for name in _LEVELS:
            mine, theirs = self.levels.get(name), other.levels.get(name)
            if (mine is None) != (theirs is None):
                return False
            if mine is not None and theirs is not None:
                one, two = mine[part][held], theirs[part][held]
                if not np.allclose(one, two, rtol=1e-6, atol=1e-9, equal_nan=True):
                    return False
        return True


class Sandbox:
    """One conversation with the sandbox, which keeps the code and prices between runs."""

    def __init__(self, path: str | None = None) -> None:
        self._path = path or get_settings().sandbox_socket
        self._socket: socket.socket | None = None
        self._bars = 0
        self.inputs: list[dict[str, Any]] = []

    def __enter__(self) -> Self:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(60)
        try:
            connection.connect(self._path)
        except OSError as exc:
            connection.close()
            raise SandboxDown("The part that runs strategies is not running") from exc
        self._socket = connection
        return self

    def __exit__(
        self, kind: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        if self._socket is not None:
            self._socket.close()

    def _ask(
        self, header: dict[str, Any], arrays: wire.Arrays | None = None, seconds: float = 60
    ) -> tuple[dict[str, Any], wire.Arrays]:
        assert self._socket is not None
        self._socket.settimeout(seconds)
        try:
            wire.send(self._socket, header, arrays)
            reply, found = wire.receive(self._socket)
        except TimeoutError as exc:
            self._socket.close()
            raise StrategyFailed(f"It took longer than {seconds:.0f} seconds") from exc
        except (wire.Broken, OSError) as exc:
            self._socket.close()
            if not self._is_up():  # then it is not the strategy's fault
                raise SandboxDown("The part that runs strategies is not running") from exc
            raise StrategyFailed(
                "It stopped before it was done. It may need too much memory"
            ) from exc
        if "error" in reply:
            raise StrategyFailed(str(reply["error"])[:1000])
        return reply, found

    def _is_up(self) -> bool:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(5)
            try:
                connection.connect(self._path)
            except OSError:
                return False
        return True

    def load(self, code: str) -> list[dict[str, Any]]:
        reply, _ = self._ask({"do": "load", "code": code})
        inputs = reply.get("inputs")
        if not isinstance(inputs, list):
            raise StrategyFailed("Its inputs could not be read")
        self.inputs = inputs
        return self.inputs

    def prices(self, bars: Bars) -> None:
        self._bars = len(bars)
        self._ask(
            {"do": "prices", "is_india": bars.is_india, "session_end": bars.session_end},
            {
                "starts": bars.starts,
                "ends": bars.ends,
                **{name: getattr(bars, name) for name in _PRICES},
            },
        )

    def run(
        self,
        values: dict[str, Any],
        *,
        bars: int | None = None,
        first: int = 0,
        seconds: float = 60,
    ) -> Wishes:
        """`bars` and `first` leave out prices at the end or the beginning."""
        count = self._bars if bars is None else min(bars, self._bars)
        _, found = self._ask(
            {"do": "run", "values": values, "bars": count, "first": first}, seconds=seconds
        )
        return Wishes(found, count - first)
