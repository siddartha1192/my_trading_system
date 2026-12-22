"""Messages between the system and the sandbox: a line of JSON, then plain numbers.

Whatever comes out of the sandbox is untrusted. Nothing in it can become code or an object.
"""

import json
import socket
import struct
from typing import Any

import numpy as np
from numpy.typing import NDArray

_MOST_HEADER = 4 * 1024 * 1024
_MOST_NUMBERS = 256 * 1024 * 1024
_TYPES: dict[str, np.dtype[Any]] = {
    "f8": np.dtype("<f8"),
    "i8": np.dtype("<i8"),
    "i1": np.dtype("i1"),
}

type Arrays = dict[str, NDArray[Any]]


class Broken(Exception):
    """The other side ended the conversation or did not follow it."""


def send(connection: socket.socket, header: dict[str, Any], arrays: Arrays | None = None) -> None:
    shapes, parts = [], []
    for name, values in (arrays or {}).items():
        kind = "f8" if values.dtype.kind == "f" else "i1" if values.dtype.itemsize == 1 else "i8"
        data = np.ascontiguousarray(values, dtype=_TYPES[kind]).tobytes()
        shapes.append([name, kind, len(values)])
        parts.append(data)
    head = json.dumps({**header, "arrays": shapes}).encode()
    connection.sendall(struct.pack("<I", len(head)) + head)
    for data in parts:
        connection.sendall(data)


def receive(connection: socket.socket) -> tuple[dict[str, Any], Arrays]:
    [size] = struct.unpack("<I", _read(connection, 4))
    if size > _MOST_HEADER:
        raise Broken("the message is too long")
    try:
        header = json.loads(_read(connection, size))
        shapes = [(str(name), _TYPES[kind], int(count)) for name, kind, count in header["arrays"]]
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise Broken("the message could not be read") from exc
    if any(count < 0 for _, _, count in shapes) or (
        sum(kind.itemsize * count for _, kind, count in shapes) > _MOST_NUMBERS
    ):
        raise Broken("the message is too long")
    arrays: Arrays = {}
    for name, kind, count in shapes:
        arrays[name] = np.frombuffer(_read(connection, kind.itemsize * count), dtype=kind)
    return header, arrays


def _read(connection: socket.socket, size: int) -> bytes:
    data = bytearray(size)
    view, at = memoryview(data), 0
    while at < size:
        got = connection.recv_into(view[at:])
        if not got:
            raise Broken("the other side has gone")
        at += got
    return bytes(data)
