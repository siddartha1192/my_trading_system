import struct
from decimal import Decimal

import pytest

from tests import fyers_wire as wire
from trading.fyers import protocol
from trading.fyers.protocol import Decoder, FeedRefused, ProtocolError

SBIN = "sf|nse_cm|3045"


def test_login_message_bytes() -> None:
    # The same bytes Fyers' own package produces, apart from the client name.
    assert protocol.login_message("A-1:tok") == (
        b"\x00\x25\x01\x04\x01\x00\x07A-1:tok\x02\x00\x01P\x03\x00\x01\x01\x04\x00\x0etrading-system"
    )


def test_topics() -> None:
    names = {"NSE:NIFTY50-INDEX": "Nifty 50"}
    assert protocol.topic_for("NSE:SBIN-EQ", "10100000003045", names) == SBIN
    assert protocol.topic_for("NSE:X", "101126122958872", names) == "sf|nse_fo|58872"
    assert protocol.topic_for("NSE:NIFTY50-INDEX", "101000000026000", names) == "if|nse_cm|Nifty 50"
    assert protocol.topic_for("NSE:OTHER-INDEX", "101000000026999", names) is None
    assert protocol.topic_for("MCX:GOLD", "112000000001", names) is None


def test_snapshot_then_partial_update() -> None:
    decoder = Decoder()
    values = wire.stock(81250, 1000, 1_798_000_000, high=81500, low=80000)
    quotes, _ = decoder.decode(wire.data(1, wire.snapshot(7, SBIN, values)))
    assert (quotes[0].topic, quotes[0].price, quotes[0].volume) == (SBIN, Decimal("812.5"), 1000)
    assert (quotes[0].high, quotes[0].low) == (Decimal("815"), Decimal("800"))

    quotes, _ = decoder.decode(wire.data(2, wire.update(7, [81300, wire.MISSING, 1_798_000_005])))
    assert (quotes[0].price, quotes[0].volume) == (Decimal("813"), 1000)
    assert quotes[0].traded_at == 1_798_000_005


def test_price_scale() -> None:
    message = wire.snapshot(1, SBIN, wire.stock(123456, 1, 1_798_000_000), precision=2)
    assert Decoder().decode(wire.data(1, message))[0][0].price == Decimal("12.3456")


def test_index_has_no_volume() -> None:
    values = [2_400_050, 2_390_000, 1_798_000_000, 2_410_000, 2_380_000, 2_395_000]
    quote = Decoder().decode(wire.data(1, wire.snapshot(2, "if|nse_cm|Nifty 50", values)))[0][0]
    assert (quote.price, quote.volume, quote.traded_at) == (
        Decimal("24000.5"),
        None,
        1_798_000_000,
    )


def test_acknowledges_when_asked_to() -> None:
    decoder = Decoder()
    decoder.decode(wire.login_ok(ack_every=2))
    assert decoder.logged_in
    assert decoder.decode(wire.data(41))[1] is None
    assert decoder.decode(wire.data(42))[1] == b"\x00\x09\x03\x01\x01\x00\x04" + struct.pack(
        ">I", 42
    )
    assert decoder.decode(wire.data(43))[1] is None


@pytest.mark.parametrize(
    "message",
    [
        wire.data(1, wire.update(9, [1])),
        wire.data(1, wire.snapshot(1, SBIN, wire.stock(1, 1, 1)))[:-9],
        wire.data(1, wire.snapshot(1, SBIN, wire.stock(1, 1, 1), multiplier=0)),
        wire.data(1, wire.snapshot(1, SBIN, [1] * 22)),
        wire.data(1, b"\x63\x00\x00"),
        b"\x00",
    ],
    ids=["update first", "cut short", "no scale", "extra field", "unknown type", "too short"],
)
def test_rejects_what_it_does_not_understand(message: bytes) -> None:
    with pytest.raises(ProtocolError):
        Decoder().decode(message)


def test_refusals() -> None:
    with pytest.raises(FeedRefused):
        Decoder().decode(wire.login_refused())
    notice = b"\x00\x00\x33\x02\x01\x00\x04" + struct.pack("!i", -99) + b"\x02\x00\x04Full"
    with pytest.raises(FeedRefused, match=r"Full \(-99\)"):
        Decoder().decode(notice)
