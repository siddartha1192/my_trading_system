"""Builds messages in the format the Fyers feed sends, so tests can act as the server."""

import struct

MISSING = -(2**31)


def login_ok(ack_every: int = 0) -> bytes:
    body = bytes([1, 2]) + b"\x01\x00\x01K" + b"\x02\x00\x04" + struct.pack(">I", ack_every)
    return struct.pack("!H", len(body)) + body


def login_refused() -> bytes:
    return b"\x00\x0d\x01\x02\x01\x00\x01E\x02\x00\x04\x00\x00\x00\x00"


def accepted(kind: int) -> bytes:
    return b"\x00\x06" + bytes([kind, 1]) + b"\x01\x00\x01K"


def data(number: int, *items: bytes) -> bytes:
    body = b"\x06" + struct.pack(">IH", number, len(items)) + b"".join(items)
    return struct.pack("!H", len(body) & 0xFFFF) + body


def snapshot(
    topic_id: int, name: str, values: list[int], *, multiplier: int = 100, precision: int = 0
) -> bytes:
    text = b"".join(bytes([len(t)]) + t for t in (b"nse_cm", b"1", b"X"))
    return (
        struct.pack("<BHB", 83, topic_id, len(name))
        + name.encode()
        + struct.pack(f">B{len(values)}i", len(values), *values)
        + b"\0\0"
        + struct.pack(">HB", multiplier, precision)
        + text
    )


def update(topic_id: int, values: list[int]) -> bytes:
    return struct.pack("<BH", 85, topic_id) + struct.pack(f">B{len(values)}i", len(values), *values)


def stock(
    price: int, volume: int, at: int, *, high: int = MISSING, low: int = MISSING
) -> list[int]:
    """Field values for a share or contract, with prices in hundredths."""
    values = [MISSING] * 21
    values[0:4] = [price, volume, at, at]
    values[13:15] = [low, high]
    return values
