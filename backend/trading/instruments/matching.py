"""Decide which broker listings describe the same contract, and prove it.

A wrong match sends an order for the wrong contract, so matching on the exchange's
token is not enough. Every other term must agree too, or the link becomes a conflict
and cannot be traded.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from trading.instruments.models import Kind
from trading.instruments.parsers import BadFile, Listing

type MatchOn = tuple[str, Kind | None, str]


@dataclass(frozen=True, slots=True)
class Link:
    key: str
    listing: Listing
    conflict: str | None = None


@dataclass(frozen=True, slots=True)
class Reference:
    """The contracts that exist, as defined by the market's reference broker."""

    instruments: dict[str, Listing]
    _keys: dict[MatchOn, str]

    def key_for(self, listing: Listing) -> str | None:
        return self._keys.get(_match_on(listing))


def instrument_key(listing: Listing) -> str:
    """Build the permanent identity of a contract from its own terms."""
    if listing.exchange == "DELTA":
        return f"DELTA:{listing.symbol}"
    parts = [listing.exchange, listing.underlying]
    if listing.kind is Kind.INDEX:
        parts.append("INDEX")
    if listing.expiry is not None:
        parts.append(listing.expiry.isoformat())
    if listing.kind is Kind.FUTURE:
        parts.append("FUT")
    if listing.strike is not None and listing.option_type is not None:
        parts += [f"{listing.strike.normalize():f}", listing.option_type]
    return ":".join(parts)


def _match_on(listing: Listing) -> MatchOn:
    # Zerodha numbers indices its own way, so those are matched by name instead.
    if listing.kind is Kind.INDEX:
        return listing.exchange, Kind.INDEX, listing.underlying
    return listing.exchange, None, listing.exchange_token


def find_conflict(reference: Listing, other: Listing) -> str | None:
    """Describe every term on which two listings of one contract disagree."""
    fields = ["kind", "expiry", "strike", "option_type"]
    if reference.kind is not Kind.INDEX:
        fields += ["lot_size", "tick_size"]
    if reference.isin and other.isin:
        fields.append("isin")
    differences = [
        f"{name}: {reference.broker} {getattr(reference, name)}, "
        f"{other.broker} {getattr(other, name)}"
        for name in fields
        if getattr(reference, name) != getattr(other, name)
    ]
    return "; ".join(differences) or None


def build_reference(listings: Iterable[Listing]) -> Reference:
    instruments: dict[str, Listing] = {}
    keys: dict[MatchOn, str] = {}
    for listing in listings:
        key, match_on = instrument_key(listing), _match_on(listing)
        if key in instruments or match_on in keys:
            # Two rows claim one identity. There is no safe way to choose between them.
            raise BadFile(f"{listing.broker} lists {key} more than once")
        instruments[key] = listing
        keys[match_on] = key
    return Reference(instruments, keys)


def link(reference: Reference, listings: Iterable[Listing]) -> tuple[list[Link], int]:
    """Link one broker's listings to contracts. Also returns how many had no contract."""
    links: dict[str, Link] = {}
    unmatched = 0
    for listing in listings:
        key = reference.key_for(listing)
        if key is None:
            unmatched += 1
            continue
        if key in links:
            raise BadFile(f"{listing.broker} lists {key} more than once")
        links[key] = Link(key, listing, find_conflict(reference.instruments[key], listing))
    return list(links.values()), unmatched
