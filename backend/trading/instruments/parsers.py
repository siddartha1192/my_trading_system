"""Turn each broker's published contract file into one common shape.

Only tradable equity, index, futures and options rows are kept. The encodings below
were checked against live files from all four brokers on 22 December 2026.
"""

import csv
import io
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

from trading.core.config import IST
from trading.instruments.models import Broker, Kind

# NSE equity series, including trade-to-trade and SME. Bonds and T-bills are left out.
_EQUITY_SERIES = frozenset({"EQ", "BE", "BZ", "SM", "ST"})
_OPTION_TYPES = frozenset({"CE", "PE"})

# Zerodha's index names, translated to the underlying name used on contracts.
_ZERODHA_INDICES = {
    ("NSE", "NIFTY 50"): "NIFTY",
    ("NSE", "NIFTY BANK"): "BANKNIFTY",
    ("NSE", "NIFTY FIN SERVICE"): "FINNIFTY",
    ("NSE", "NIFTY MID SELECT"): "MIDCPNIFTY",
    ("NSE", "NIFTY NEXT 50"): "NIFTYNXT50",
    ("NSE", "NIFTY FPI 150"): "NIFTYFPI",
    ("NSE", "INDIA VIX"): "INDIAVIX",
    ("BSE", "SENSEX"): "SENSEX",
    ("BSE", "BANKEX"): "BANKEX",
}

# Kotak counts NSE derivative expiries from 1980 rather than 1970.
_KOTAK_NSE_FO_EPOCH_OFFSET = 315_511_200
_PAISE = Decimal(100)


@dataclass(frozen=True, slots=True)
class Listing:
    """One contract as described by one broker."""

    broker: Broker
    exchange: str
    kind: Kind
    exchange_token: str  # assigned by the exchange, so identical at every Indian broker
    symbol: str
    token: str
    underlying: str
    name: str
    lot_size: Decimal
    tick_size: Decimal
    contract_value: Decimal = Decimal(1)
    expiry: date | None = None
    expires_at: datetime | None = None
    strike: Decimal | None = None
    option_type: str | None = None
    isin: str | None = None
    trading_session: str | None = None
    max_order: Decimal | None = None


class BadFile(Exception):
    """The file is not in the expected format, so nothing in it can be trusted."""


def _derivative_kind(option_type: str) -> Kind:
    return Kind.OPTION if option_type in _OPTION_TYPES else Kind.FUTURE


def parse_fyers(content: bytes, exchange: str) -> Iterator[Listing]:
    """Parse a Fyers symbol file. It has no header row."""
    for row in csv.reader(io.StringIO(content.decode("utf-8"))):
        if len(row) != 21:
            raise BadFile(f"Fyers {exchange}: expected 21 columns, found {len(row)}")
        symbol = row[9]
        if exchange in ("NFO", "BFO"):
            # Futures have "XX" as option type on NSE and an empty value on BSE.
            kind = _derivative_kind(row[16])
            expires_at = datetime.fromtimestamp(int(row[8]), IST)
        else:
            series = symbol.rpartition("-")[2]
            if series == "INDEX":
                kind = Kind.INDEX
            elif exchange == "NSE" and series in _EQUITY_SERIES:
                kind = Kind.EQUITY
            else:
                continue
            expires_at = None
        yield Listing(
            broker=Broker.FYERS,
            exchange=exchange,
            kind=kind,
            exchange_token=row[12],
            symbol=symbol,
            token=row[0],
            underlying=row[13],
            name=row[1].strip(),
            # Indices are not traded, and the file gives their lot size as 0.
            lot_size=Decimal(row[3]) if kind is not Kind.INDEX else Decimal(1),
            tick_size=Decimal(row[4]),
            expiry=expires_at.date() if expires_at else None,
            expires_at=expires_at,
            strike=Decimal(row[15]) if kind is Kind.OPTION else None,
            option_type=row[16] if kind is Kind.OPTION else None,
            isin=row[5] or None,
            trading_session=row[6].rstrip(":") or None,
        )


def parse_zerodha(content: bytes) -> Iterator[Listing]:
    reader = csv.DictReader(io.StringIO(content.decode("utf-8")))
    required = {"instrument_token", "exchange_token", "tradingsymbol", "expiry", "strike"}
    if not required <= set(reader.fieldnames or ()):
        raise BadFile("Zerodha: missing columns")
    for row in reader:
        exchange, symbol = row["exchange"], row["tradingsymbol"]
        underlying, expiry, strike, option_type = row["name"], None, None, None
        if exchange in ("NFO", "BFO"):
            kind = _derivative_kind(row["instrument_type"])
            expiry = date.fromisoformat(row["expiry"])
            if kind is Kind.OPTION:
                strike, option_type = Decimal(row["strike"]), row["instrument_type"]
        elif row["segment"] == "INDICES":
            alias = _ZERODHA_INDICES.get((exchange, symbol))
            if alias is None:
                continue
            kind, underlying = Kind.INDEX, alias
        elif exchange == "NSE":
            kind = Kind.EQUITY
        else:
            continue
        yield Listing(
            broker=Broker.ZERODHA,
            exchange=exchange,
            kind=kind,
            exchange_token=row["exchange_token"],
            symbol=symbol,
            token=row["instrument_token"],
            underlying=underlying,
            name=row["name"],
            lot_size=Decimal(row["lot_size"]),
            tick_size=Decimal(row["tick_size"]),
            expiry=expiry,
            strike=strike,
            option_type=option_type,
        )


def parse_kotak(content: bytes, exchange: str) -> Iterator[Listing]:
    """Parse a Kotak scrip file. Prices are in paise and headers carry stray characters."""
    reader = csv.reader(io.StringIO(content.decode("utf-8-sig")))
    header = [name.strip().rstrip(";").strip() for name in next(reader, [])]
    required = {"pSymbol", "pTrdSymbol", "pGroup", "lExpiryDate", "dStrikePrice", "lLotSize"}
    if not required <= set(header):
        raise BadFile(f"Kotak {exchange}: missing columns")
    for values in reader:
        row = dict(zip(header, values, strict=False))
        expiry, strike, option_type = None, None, None
        if exchange in ("NFO", "BFO"):
            kind = _derivative_kind(row["pOptionType"])
            offset = _KOTAK_NSE_FO_EPOCH_OFFSET if exchange == "NFO" else 0
            expiry = datetime.fromtimestamp(int(row["lExpiryDate"]) + offset, IST).date()
            if kind is Kind.OPTION:
                strike, option_type = Decimal(row["dStrikePrice"]) / _PAISE, row["pOptionType"]
        elif exchange == "NSE" and row["pGroup"] in _EQUITY_SERIES:
            kind = Kind.EQUITY
        else:
            continue
        yield Listing(
            broker=Broker.KOTAK,
            exchange=exchange,
            kind=kind,
            exchange_token=row["pSymbol"],
            symbol=row["pTrdSymbol"],
            token=row["pSymbol"],
            underlying=row["pSymbolName"],
            name=row["pDesc"],
            lot_size=Decimal(row["lLotSize"]),
            tick_size=Decimal(row["dTickSize"]) / _PAISE,
            expiry=expiry,
            strike=strike,
            option_type=option_type,
            isin=row["pISIN"] or None,
            max_order=_largest_order(row) if kind is not Kind.EQUITY else None,
        )


def _largest_order(row: dict[str, str]) -> Decimal | None:
    """Whole lots below the exchange's freeze quantity.

    NSE's figure is the first size it refuses and BSE's the last it takes, so staying below
    it is right for both.
    """
    try:
        freeze, lot = Decimal(row["lFreezeQty"]), Decimal(row["lLotSize"])
    except (KeyError, ArithmeticError):
        return None
    return (freeze - 1) // lot * lot or None if freeze > 0 and lot > 0 else None


def parse_delta(content: bytes) -> Iterator[Listing]:
    payload = json.loads(content)
    if payload.get("success") is not True:
        raise BadFile("Delta: response is not marked successful")
    if payload["meta"].get("after"):
        raise BadFile("Delta: response has more pages, so the list is incomplete")
    kinds = {
        "perpetual_futures": Kind.PERPETUAL,
        "futures": Kind.FUTURE,
        "call_options": Kind.OPTION,
        "put_options": Kind.OPTION,
    }
    for product in payload["result"]:
        kind = kinds.get(product["contract_type"])
        if kind is None or product["state"] != "live":
            continue
        expires_at = None
        if kind is not Kind.PERPETUAL:
            settles = datetime.fromisoformat(product["settlement_time"])
            expires_at = settles.astimezone(UTC)
        option = kind is Kind.OPTION
        yield Listing(
            broker=Broker.DELTA,
            exchange="DELTA",
            kind=kind,
            exchange_token=str(product["id"]),
            symbol=product["symbol"],
            token=str(product["id"]),
            underlying=product["underlying_asset"]["symbol"],
            name=product["description"],
            lot_size=Decimal(1),
            tick_size=Decimal(product["tick_size"]),
            contract_value=Decimal(product["contract_value"]),
            expiry=expires_at.astimezone(IST).date() if expires_at else None,
            expires_at=expires_at,
            strike=Decimal(product["strike_price"]) if option else None,
            option_type=("CE" if product["contract_type"] == "call_options" else "PE")
            if option
            else None,
            trading_session="24x7",
        )
