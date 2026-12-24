"""The builder's screen: a live chain, planned legs, and what they could become.

It is drawn by the simulator, from a day that has a single moment: now. So both show the same
figures in the same way.
"""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from trading.backtest.definition import Underlying
from trading.backtest.history import DayPrices, day_of, midnight, to_minute
from trading.builder.market import Board, Key, LiveMarket
from trading.instruments.models import Market
from trading.simulator import view
from trading.simulator.tape import Chain, Contract, Scene, near

_NEAREST = 6  # expiries, and then the last of each month
_MONTHS = 3


@dataclass(frozen=True, slots=True)
class PlannedLeg:
    id: str
    contract: Contract
    bought: bool
    lots: int
    entry: float | None  # None: what an order would pay or get now
    counts: bool


def draw(
    market: LiveMarket,
    underlying: Underlying,
    expiry: date | None,
    legs: Sequence[PlannedLeg],
    *,
    around: int,
    vol_shift: float = 0,
    target: datetime | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """None if there are no contracts. Raises NoPrices."""
    minute = to_minute(now or datetime.now(UTC))
    listed = market.expiries(underlying)
    if not listed:
        return None
    if expiry not in listed:
        expiry = next((day for day in listed if expiry is None or day > expiry), listed[-1])
    held: dict[date, set[Key]] = defaultdict(set)
    for leg in legs:
        if leg.contract.expiry in listed:
            held[leg.contract.expiry].add((leg.contract.strike, leg.contract.kind))
    boards = {}
    for each in sorted({expiry, *held}):
        board = market.board(underlying, each, held[each])
        if board is not None:
            boards[each] = board
    if (shown := boards.get(expiry)) is None:
        return None

    day = day_of(minute)
    since = minute - midnight(day)
    if since < 1:  # the first minute of a day has nothing before it
        minute, since = minute + 1, 1

    def only(price: float) -> DayPrices:
        """A price that has just been made."""
        return DayPrices([since - 1], *([price] for _ in range(4)))

    def chain(board: Board, around: int) -> Chain | None:
        options = [board.listed[key].option for key in board.quotes]
        chosen, more = near(options, only(board.spot), around)
        if not chosen:
            return None
        return Chain(
            expiry=board.expiry,
            options=chosen,
            prices={key: only(board.quotes[key].price) for key in chosen},
            interest={
                key: only(interest)
                for key in chosen
                if (interest := board.quotes[key].interest) is not None
            },
            more=more,
        )

    known: dict[Contract, tuple[Board, Key]] = {}
    for leg in legs:
        key = (leg.contract.strike, leg.contract.kind)
        board = boards.get(leg.contract.expiry)
        if board is not None and key in board.quotes:
            known[leg.contract] = (board, key)
    spot = shown.spot
    scene = Scene(
        day=day,
        recorded=False,
        spots={day: only(spot)},
        expiries=_offered(listed, underlying, set(held)),
        chain=chain(shown, around),
        held={
            contract: (board.listed[key].option, {day: only(board.quotes[key].price)})
            for contract, (board, key) in known.items()
        },
        middles={
            each: middle for each in held if each in boards and (middle := chain(boards[each], 0))
        },
    )
    positions = [
        view.Position(
            id=leg.id,
            contract=leg.contract,
            bought=leg.bought,
            lots=leg.lots,
            opened_at=minute,
            closed_at=None,
            counts=leg.counts,
            entry=leg.entry or _quote(known[leg.contract]).entry(leg.bought),
        )
        for leg in legs
        if leg.contract in known
    ]
    out = view.build(
        scene,
        underlying,
        minute,
        positions,
        vol_shift=vol_shift,
        target=to_minute(target) if target else None,
    )
    _add_offers(out, shown)
    found = {item["id"]: item for item in out["positions"]}
    out["positions"] = [
        found[leg.id] | _offer(*known[leg.contract])
        if leg.contract in known
        else {
            "id": leg.id,
            "lot": 0,
            "state": "no price" if leg.contract.expiry in listed else "expired",
        }
        for leg in legs
    ]
    out["change_pct"] = shown.change_pct
    out["is_open"] = market.is_open(underlying)
    out["refresh_seconds"] = market.refresh_seconds(underlying)
    return out


def _quote(found: tuple[Board, Key]) -> Any:
    board, key = found
    return board.quotes[key]


def _offer(board: Board, key: Key) -> dict[str, Any]:
    quote = board.quotes[key]
    return {"instrument_id": board.listed[key].id, "bid": quote.bid, "ask": quote.ask}


def _add_offers(out: dict[str, Any], board: Board) -> None:
    if out["chain"] is None:
        return
    for row in out["chain"]["rows"]:
        for side, kind in (("call", "CE"), ("put", "PE")):
            if row[side] is not None:
                key = (row["strike"], kind)
                row[side] |= _offer(board, key)
                row[side]["oi_change"] = board.quotes[key].interest_change


def _offered(listed: list[date], underlying: Underlying, held: set[date]) -> list[date]:
    if underlying.market == Market.CRYPTO:
        return listed
    monthly = sorted({(day.year, day.month): day for day in listed}.values())[:_MONTHS]
    return sorted({*listed[:_NEAREST], *monthly, *(held & set(listed))})
