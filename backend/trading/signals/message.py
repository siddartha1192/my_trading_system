"""Reads what an alert says.

Two kinds of alert are understood, as JSON or as plain text:

- the side the chart is on: {"position": "long"}, or an instruction such as "buy" or "exit"
- orders that name their contracts: {"orders": [{"symbol": "SBIN", "side": "buy", "lots": 1}]},
  or "SBIN buy 1, NIFTY261229C24000 sell 2" as text
"""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from trading.signals.models import FLAT, LONG, ORDERS, SHORT

_SIDES = {
    "long": LONG,
    "buy": LONG,
    "short": SHORT,
    "sell": SHORT,
    "flat": FLAT,
    "exit": FLAT,
    "close": FLAT,
    "0": FLAT,
}
_ORDER_SIDES = {
    "buy": "buy",
    "long": "buy",
    "sell": "sell",
    "short": "sell",
    "close": "close",
    "exit": "close",
    "flat": "close",
}
_MOST_ORDERS = 8


class Unreadable(ValueError):
    """Safe to show to the user."""


@dataclass(frozen=True, slots=True)
class SymbolOrder:
    symbol: str  # "*" means everything the signal holds
    side: str  # buy, sell, close
    lots: int | None


@dataclass(frozen=True, slots=True)
class Message:
    side: str | None  # for a signal that follows a chart
    # The chart's position, rather than an instruction: saying it twice changes nothing.
    is_position: bool
    before: str | None
    orders: tuple[SymbolOrder, ...]
    sent: datetime | None

    @property
    def words(self) -> str:
        if self.side is not None:
            return f"The chart is {self.side}" if self.is_position else f"Go {self.side}"
        return ", ".join(
            "Close everything"
            if order.symbol == "*"
            else f"{order.side.capitalize()} {order.lots or ''} {order.symbol}".replace("  ", " ")
            for order in self.orders
        )


def read(body: str, mode: str) -> Message:
    body = body.strip()
    if not body:
        raise Unreadable("The alert is empty. Paste the message shown on this page into it")
    if unfilled := re.search(r"\{\{[^}]*\}\}", body):
        raise Unreadable(
            f"TradingView did not fill in {unfilled[0]}. Strategy placeholders only work in"
            " the alert of a strategy script"
        )
    try:
        content = json.loads(body)
    except ValueError:
        if body[0] in "{[":
            raise Unreadable("The alert looks like JSON but has a mistake in it") from None
        content = body
    if mode == ORDERS:
        return _orders(content)
    return _position(content)


def _position(content: Any) -> Message:
    fields = content if isinstance(content, dict) else {"action": content}
    is_position = "position" in fields
    said = fields.get("position") if is_position else fields.get("action")
    side = _SIDES.get(str(said).strip().lower())
    if side is None:
        raise Unreadable(
            "It has to say long, short, flat, buy, sell or exit"
            if said is None or said == ""
            else f"“{str(said)[:40]}” is not one of long, short, flat, buy, sell or exit"
        )
    before = _SIDES.get(str(fields.get("before") or "").strip().lower())
    return Message(side, is_position, before, (), _sent(fields))


def _orders(content: Any) -> Message:
    fields = content if isinstance(content, dict) else {}
    rows: Iterable[Any]
    if isinstance(content, str):
        rows = [part for part in re.split(r"[,;\n]+", content) if part.strip()]
    elif isinstance(content, list):
        rows = content
    else:
        rows = fields["orders"] if isinstance(fields.get("orders"), list) else [fields]
    orders = tuple(_order(row) for row in rows)
    if not 1 <= len(orders) <= _MOST_ORDERS:
        raise Unreadable(f"An alert needs 1 to {_MOST_ORDERS} orders")
    symbols = [order.symbol for order in orders]
    if len(set(symbols)) != len(symbols):
        raise Unreadable("Each symbol can only appear once")
    return Message(None, False, None, orders, _sent(fields))


def _order(row: Any) -> SymbolOrder:
    if isinstance(row, str):
        words = row.split()
        if len(words) == 2 and [word.lower() for word in words] == ["close", "all"]:
            return SymbolOrder("*", "close", None)
        if len(words) not in (2, 3):
            raise Unreadable(f"“{row.strip()[:60]}” should be a symbol, buy or sell, and lots")
        row = dict(zip(("symbol", "side", "lots"), words, strict=False))
    if not isinstance(row, dict):
        raise Unreadable("Each order needs a symbol and a side")
    side = _ORDER_SIDES.get(str(row.get("side") or row.get("action") or "").strip().lower())
    symbol = str(row.get("symbol") or row.get("ticker") or "").strip().upper()
    if side is None:
        raise Unreadable(f"The order for {symbol or 'a symbol'} needs a side: buy, sell or close")
    if symbol in ("", "ALL", "*"):
        if side != "close":
            raise Unreadable("Each order needs a symbol")
        symbol = "*"
    return SymbolOrder(symbol, side, None if side == "close" else _lots(row.get("lots")))


def _lots(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value))
        lots = int(number)
    except (InvalidOperation, ValueError, OverflowError):
        lots = 0
        number = Decimal(1)
    if lots != number or not 1 <= lots <= 1_000_000:
        raise Unreadable(f"{str(value)[:20]} is not a whole number of lots")
    return lots


def _sent(fields: dict[str, Any]) -> datetime | None:
    value = fields.get("sent")
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        raise Unreadable("“sent” must be the time that TradingView puts in {{timenow}}") from None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)
