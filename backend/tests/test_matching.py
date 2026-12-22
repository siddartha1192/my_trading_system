from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from tests.conftest import FIXTURES
from trading.instruments.matching import build_reference, link
from trading.instruments.models import Kind
from trading.instruments.parsers import (
    BadFile,
    Listing,
    parse_delta,
    parse_fyers,
    parse_kotak,
    parse_zerodha,
)

NIFTY_CALL = "NFO:NIFTY:2026-12-29:24000:CE"


def read(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def fyers() -> dict[str, Listing]:
    files = {"NFO": "NSE_FO", "BFO": "BSE_FO", "NSE": "NSE_CM", "BSE": "BSE_CM"}
    rows = [x for ex, name in files.items() for x in parse_fyers(read(f"fyers_{name}.csv"), ex)]
    return build_reference(rows).instruments


def kotak() -> list[Listing]:
    files = {"NFO": "nse_fo.csv", "BFO": "bse_fo.csv", "NSE": "nse_cm-v1.csv"}
    return [x for ex, name in files.items() for x in parse_kotak(read(f"kotak_{name}"), ex)]


def test_one_contract_is_recognised_at_every_indian_broker() -> None:
    reference = build_reference(fyers().values())
    symbols = {"fyers": reference.instruments[NIFTY_CALL].symbol}
    for listings in (parse_zerodha(read("zerodha.csv")), kotak()):
        links, _ = link(reference, listings)
        assert [item for item in links if item.conflict] == []
        for item in links:
            if item.key == NIFTY_CALL:
                symbols[item.listing.broker] = item.listing.symbol
    assert symbols == {
        "fyers": "NSE:NIFTY26DEC24000CE",
        "zerodha": "NIFTY26DEC24000CE",
        "kotak": "NIFTY26DEC24000CE",
    }


def test_contract_terms_are_decoded() -> None:
    call = fyers()[NIFTY_CALL]
    assert (call.kind, call.lot_size, call.tick_size) == (Kind.OPTION, 65, Decimal("0.05"))
    assert call.expires_at is not None
    assert call.expires_at.isoformat() == "2026-12-29T15:30:00+05:30"


def test_futures_are_recognised_on_both_exchanges() -> None:
    # The two exchanges mark futures differently in the Fyers files.
    instruments = fyers()
    assert instruments["NFO:NIFTY:2026-12-29:FUT"].kind is Kind.FUTURE
    assert instruments["BFO:SENSEX:2026-12-31:FUT"].kind is Kind.FUTURE


def test_kotak_paise_and_shifted_epoch_are_converted() -> None:
    put = next(item for item in kotak() if item.symbol == "MAXHEALTH27JAN860PE")
    assert (put.strike, put.tick_size) == (Decimal(860), Decimal("0.05"))
    assert put.expiry == date(2027, 1, 25)


def test_bonds_are_left_out() -> None:
    assert {x.key for x in link(build_reference(fyers().values()), fyers().values())[0]} >= {
        "NSE:INFY",
        "NSE:21STCENMGM",
    }
    assert not any(item.symbol.endswith("-SG") for item in fyers().values())


def test_index_is_matched_by_name_because_tokens_differ() -> None:
    links, _ = link(build_reference(fyers().values()), parse_zerodha(read("zerodha.csv")))
    assert {"NSE:NIFTY:INDEX", "BSE:SENSEX:INDEX"} <= {item.key for item in links}


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ({"lot_size": Decimal(75)}, "lot_size"),
        ({"tick_size": Decimal(1)}, "tick_size"),
        ({"strike": Decimal(24100)}, "strike"),
        ({"option_type": "PE"}, "option_type"),
        ({"expiry": date(2027, 1, 5)}, "expiry"),
    ],
)
def test_any_disagreement_is_a_conflict(change: dict[str, object], named: str) -> None:
    reference = build_reference(fyers().values())
    listing = next(x for x in parse_zerodha(read("zerodha.csv")) if x.symbol == "NIFTY26DEC24000CE")
    links, _ = link(reference, [replace(listing, **change)])  # type: ignore[arg-type]
    assert links[0].conflict is not None
    assert links[0].conflict.startswith(f"{named}: fyers")


def test_duplicate_contracts_are_refused() -> None:
    rows = list(fyers().values())
    with pytest.raises(BadFile):
        build_reference([*rows, rows[0]])


def test_delta_contract_size_is_kept() -> None:
    perpetual = build_reference(parse_delta(read("delta.json"))).instruments["DELTA:BTCUSD"]
    assert (perpetual.kind, perpetual.contract_value) == (Kind.PERPETUAL, Decimal("0.001"))


def test_changed_file_formats_are_refused() -> None:
    with pytest.raises(BadFile):
        list(parse_fyers(b"a,b,c\n", "NFO"))
    with pytest.raises(BadFile):
        list(parse_zerodha(b"a,b,c\n1,2,3\n"))
    with pytest.raises(BadFile):
        list(parse_kotak(b"<html>error</html>", "NFO"))
    with pytest.raises(BadFile):
        list(parse_delta(b'{"success": true, "meta": {"after": "x"}, "result": []}'))
