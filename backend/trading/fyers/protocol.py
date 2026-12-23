"""The binary format of the Fyers live price feed.

Fyers documents this feed only through its own Python package. That package pins old
libraries that break current Python, so the format is implemented here instead, using
fyers-apiv3 3.3.0 (MIT licence) as the reference.

This module only converts bytes. It does no networking, so it can be tested completely.
"""

import struct
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal

SOURCE = "trading-system"
_CHANNEL = 11
_MISSING = -(2**31)
PING = bytes([0, 1, 11])
MAX_SYMBOLS_PER_MESSAGE = 1500

_AUTH, _ACK, _SUBSCRIBE, _UNSUBSCRIBE, _DATA, _MODE, _NOTICE = 1, 3, 4, 5, 6, 12, 51
_SNAPSHOT, _UPDATE = 83, 85

_STOCK_FIELDS = (
    "ltp", "volume", "traded_at", "sent_at", "bid_size", "ask_size", "bid", "ask",
    "last_quantity", "total_buy", "total_sell", "average", "oi", "low", "high",
    "year_high", "year_low", "lower_circuit", "upper_circuit", "open", "previous_close",
)  # fmt: skip
_INDEX_FIELDS = ("ltp", "previous_close", "sent_at", "high", "low", "open")

_SEGMENTS = {"1010": "nse_cm", "1011": "nse_fo", "1210": "bse_cm", "1211": "bse_fo"}


class ProtocolError(Exception):
    """The feed sent something we do not understand, so its prices cannot be trusted."""


class FeedRefused(Exception):
    """The feed rejected our login or a subscription."""


def topic_for(symbol: str, token: str, index_names: dict[str, str]) -> str | None:
    """Return the feed's name for a Fyers symbol, or None if it is not on this feed."""
    segment = _SEGMENTS.get(token[:4])
    if segment is None:
        return None
    if symbol.endswith("-INDEX"):
        name = index_names.get(symbol)
        return f"if|{segment}|{name}" if name else None
    return f"sf|{segment}|{token[10:]}"


def _field(number: int, value: bytes) -> bytes:
    return struct.pack("!BH", number, len(value)) + value


def login_message(authorization: str) -> bytes:
    fields = (
        _field(1, authorization.encode())
        + _field(2, b"P")
        + _field(3, b"\x01")
        + _field(4, SOURCE.encode())
    )
    return struct.pack("!HBB", len(fields) + 2, _AUTH, 4) + fields


def full_mode_message() -> bytes:
    # The reference implementation sends a length of zero here.
    return (
        struct.pack("!HBB", 0, _MODE, 2)
        + _field(1, struct.pack("!Q", 1 << _CHANNEL))
        + (_field(2, b"F"))
    )


def _symbols_message(kind: int, topics: Sequence[str], authorization: str) -> bytes:
    names = struct.pack("!H", len(topics))
    for topic in topics:
        encoded = topic.encode("ascii")
        names += bytes([len(encoded)]) + encoded
    # Fyers' own client counts the login in this length although it is not sent.
    length = 18 + len(names) + len(authorization) + len(SOURCE)
    return struct.pack("!HBB", length, kind, 2) + _field(1, names) + _field(2, bytes([_CHANNEL]))


def subscribe_message(topics: Sequence[str], authorization: str) -> bytes:
    return _symbols_message(_SUBSCRIBE, topics, authorization)


def unsubscribe_message(topics: Sequence[str], authorization: str) -> bytes:
    return _symbols_message(_UNSUBSCRIBE, topics, authorization)


def _ack_message(number: int) -> bytes:
    return struct.pack("!HBB", 9, _ACK, 1) + _field(1, struct.pack("!I", number))


@dataclass(frozen=True, slots=True)
class Quote:
    """The latest state of one symbol. Times are epoch seconds from the exchange."""

    topic: str
    price: Decimal
    high: Decimal | None
    low: Decimal | None
    volume: int | None  # total for the day; None for an index
    traded_at: int
    bid: Decimal | None = None  # zero if nobody offers; None for an index
    ask: Decimal | None = None


@dataclass(slots=True)
class _Topic:
    name: str
    fields: tuple[str, ...]
    divisor: Decimal
    values: dict[str, int] = field(default_factory=dict)

    def quote(self) -> Quote | None:
        values = self.values
        price = values.get("ltp")
        moment = values.get("traded_at", values.get("sent_at"))
        if price is None or moment is None or price <= 0 or moment <= 0:
            return None
        high, low = values.get("high"), values.get("low")
        is_stock = self.fields is _STOCK_FIELDS
        return Quote(
            topic=self.name,
            price=price / self.divisor,
            high=high / self.divisor if high else None,
            low=low / self.divisor if low else None,
            volume=values.get("volume", 0) if is_stock else None,
            traded_at=moment,
            bid=values.get("bid", 0) / self.divisor if is_stock else None,
            ask=values.get("ask", 0) / self.divisor if is_stock else None,
        )


class _Reader:
    def __init__(self, data: bytes, offset: int = 0) -> None:
        self._data, self._at = data, offset

    def bytes(self, count: int) -> bytes:
        end = self._at + count
        if end > len(self._data):
            raise ProtocolError("message ends too early")
        chunk = self._data[self._at : end]
        self._at = end
        return chunk

    def number(self, layout: str) -> int:
        value: int = struct.unpack(layout, self.bytes(struct.calcsize(layout)))[0]
        return value

    def text(self) -> str:
        return self.bytes(self.number("!B")).decode("utf-8", "replace")


class Decoder:
    """Decodes one connection. Updates only make sense after that connection's snapshot."""

    def __init__(self) -> None:
        self._topics: dict[int, _Topic] = {}
        self._ack_every = 0
        self._since_ack = 0
        self.logged_in = False

    def decode(self, data: bytes) -> tuple[list[Quote], bytes | None]:
        """Return the quotes in a message, and an acknowledgement to send back if one is due."""
        if len(data) < 3:
            raise ProtocolError("message is too short")
        kind = data[2]
        if kind == _DATA:
            return self._decode_data(data)
        if kind == _AUTH:
            self._decode_login(data)
        elif kind in (_SUBSCRIBE, _UNSUBSCRIBE, _MODE):
            if data[7:8] != b"K":
                raise FeedRefused(f"Fyers refused request type {kind}")
        elif kind == _NOTICE:
            raise FeedRefused(_decode_notice(data))
        return [], None

    def _decode_login(self, data: bytes) -> None:
        reader = _Reader(data, 5)
        if reader.bytes(reader.number("!H")) != b"K":
            raise FeedRefused("Fyers refused the login")
        reader.bytes(1)
        reader.bytes(2)
        self._ack_every = reader.number("!I")
        self.logged_in = True

    def _decode_data(self, data: bytes) -> tuple[list[Quote], bytes | None]:
        reader = _Reader(data, 3)
        number = reader.number("!I")
        ack = None
        if self._ack_every > 0:
            self._since_ack += 1
            if self._since_ack >= self._ack_every:
                ack, self._since_ack = _ack_message(number), 0
        quotes = []
        for _ in range(reader.number("!H")):
            kind, topic_id = reader.number("!B"), reader.number("<H")
            if kind == _SNAPSHOT:
                topic = self._read_snapshot(reader, topic_id)
            elif kind == _UPDATE:
                known = self._topics.get(topic_id)
                if known is None:
                    raise ProtocolError("update for a symbol that was never described")
                topic = known
                _read_values(reader, topic)
            else:
                raise ProtocolError(f"unknown data type {kind}")
            quote = topic.quote()
            if quote is not None:
                quotes.append(quote)
        return quotes, ack

    def _read_snapshot(self, reader: _Reader, topic_id: int) -> _Topic:
        name = reader.text()
        if name[:3] not in ("sf|", "if|"):
            raise ProtocolError(f"unexpected topic {name!r}")
        topic = _Topic(name, _STOCK_FIELDS if name[:2] == "sf" else _INDEX_FIELDS, Decimal(1))
        _read_values(reader, topic)
        reader.bytes(2)
        multiplier, precision = reader.number("!H"), reader.number("!B")
        if multiplier == 0:
            raise ProtocolError(f"no price scale for {name}")
        topic.divisor = Decimal(multiplier).scaleb(precision)
        for _ in range(3):  # exchange, exchange token and symbol, all known already
            reader.text()
        self._topics[topic_id] = topic
        return topic


def _read_values(reader: _Reader, topic: _Topic) -> None:
    count = reader.number("!B")
    if count > len(topic.fields):
        raise ProtocolError(f"{count} fields for {topic.name}, expected {len(topic.fields)}")
    for name in topic.fields[:count]:
        value = reader.number("!i")
        if value != _MISSING:
            topic.values[name] = value


def _decode_notice(data: bytes) -> str:
    reader = _Reader(data, 3)
    code, message = 0, ""
    for _ in range(reader.number("!B")):
        number = reader.number("!B")
        value = reader.bytes(reader.number("!H"))
        if number == 1 and len(value) == 4:
            code = struct.unpack("!i", value)[0]
        elif number == 2:
            message = value.decode("utf-8", "replace")
    return f"{message or 'Refused'} ({code})"
