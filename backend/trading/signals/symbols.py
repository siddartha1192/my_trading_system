"""Finds the contract a symbol means, as TradingView, Fyers or Delta writes it."""

import re
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Select, or_, select
from sqlalchemy.orm import Session

from trading.core.config import IST
from trading.instruments.models import Broker, BrokerSymbol, Instrument, Kind, Market

_MONTHS = "FGHJKMNQUVXZ"
_CONTINUOUS = re.compile(r"(.+?)([1-9])!")
_OPTION = re.compile(r"(.+?)(\d{2})(\d{2})(\d{2})([CP])(\d+(?:\.\d+)?)")
_FUTURE = re.compile(rf"(.+?)([{_MONTHS}])(20\d\d)")


class UnknownSymbol(ValueError):
    """Safe to show to the user."""


def nearest_future(session: Session, like: Instrument, now: datetime) -> int | None:
    """Return the future on the same underlying that expires next, but not today."""
    today = now.astimezone(IST).date()
    return session.scalar(
        select(Instrument.id)
        .where(
            Instrument.market == like.market,
            Instrument.exchange == like.exchange,
            Instrument.kind == Kind.FUTURE,
            Instrument.underlying == like.underlying,
            Instrument.is_active,
            Instrument.expiry > today,
        )
        .order_by(Instrument.expiry)
        .limit(1)
    )


def find(session: Session, market: str, symbol: str, now: datetime) -> int:
    """Return the contract's id, or raise UnknownSymbol."""
    exchange, _, name = symbol.upper().rpartition(":")
    for spelling in dict.fromkeys((name, name.replace("_", "&"), name.replace("_", "-"))):
        found = (
            _find_crypto(session, spelling, now)
            if market == Market.CRYPTO
            else _find_india(session, exchange, spelling, now)
        )
        if found is not None:
            return found
    index = session.scalar(
        select(Instrument.id).where(Instrument.kind == Kind.INDEX, Instrument.underlying == name)
    )
    if index is not None and market == Market.INDIA:
        raise UnknownSymbol(f"{name} is an index. Name a future, such as {name}1!, or an option")
    where = "Delta" if market == Market.CRYPTO else "NSE or BSE"
    raise UnknownSymbol(f"{symbol} was not found on {where}")


def _active(market: str) -> Select[int]:
    return select(Instrument.id).where(Instrument.market == market, Instrument.is_active)


def _by_broker(session: Session, broker: Broker, symbols: list[str]) -> int | None:
    rows = dict(
        session.execute(
            select(BrokerSymbol.symbol, BrokerSymbol.instrument_id)
            .join(Instrument, Instrument.id == BrokerSymbol.instrument_id)
            .where(
                BrokerSymbol.broker == broker,
                BrokerSymbol.symbol.in_(symbols),
                Instrument.is_active,
                Instrument.kind != Kind.INDEX,
            )
        )
        .tuples()
        .all()
    )
    return next((rows[symbol] for symbol in symbols if symbol in rows), None)


def _find_crypto(session: Session, name: str, now: datetime) -> int | None:
    name = name.removesuffix(".P").replace("USDT", "USD")
    if (found := _by_broker(session, Broker.DELTA, [name])) is not None:
        return found
    if match := _OPTION.fullmatch(name):
        root = match[1].removesuffix("USD")
        return _option(session, Market.CRYPTO, None, root, match, now)
    return None


def _find_india(session: Session, exchange: str, name: str, now: datetime) -> int | None:
    exchanges = [exchange] if exchange in ("NSE", "BSE") else ["NSE", "BSE"]
    written = [f"{place}:{name}" for place in exchanges]
    if (found := _by_broker(session, Broker.FYERS, written)) is not None:
        return found
    for place in exchanges:
        derivatives = "NFO" if place == "NSE" else "BFO"
        if match := _CONTINUOUS.fullmatch(name):
            found = _future(session, derivatives, match[1], None, int(match[2]) - 1, now)
        elif match := _OPTION.fullmatch(name):
            found = _option(session, Market.INDIA, derivatives, match[1], match, now)
        elif match := _FUTURE.fullmatch(name):
            month = date(int(match[3]), _MONTHS.index(match[2]) + 1, 1)
            found = _future(session, derivatives, match[1], month, 0, now)
        else:
            found = session.scalar(
                _active(Market.INDIA).where(
                    Instrument.exchange == place,
                    Instrument.kind == Kind.EQUITY,
                    Instrument.underlying == name,
                )
            )
        if found is not None:
            return found
    return None


def _future(
    session: Session, exchange: str, root: str, month: date | None, skip: int, now: datetime
) -> int | None:
    query = _active(Market.INDIA).where(
        Instrument.exchange == exchange,
        Instrument.kind == Kind.FUTURE,
        Instrument.underlying == root,
        Instrument.expires_at > now,
    )
    if month is not None:
        after = date(month.year + month.month // 12, month.month % 12 + 1, 1)
        query = query.where(Instrument.expiry >= month, Instrument.expiry < after)
    return session.scalar(query.order_by(Instrument.expiry).offset(skip).limit(1))


def _option(
    session: Session,
    market: Market,
    exchange: str | None,
    root: str,
    match: re.Match[str],
    now: datetime,
) -> int | None:
    try:
        expiry = date(2000 + int(match[2]), int(match[3]), int(match[4]))
    except ValueError:
        return None
    query = _active(market).where(
        Instrument.kind == Kind.OPTION,
        Instrument.underlying == root,
        Instrument.expiry == expiry,
        Instrument.option_type == f"{match[5]}E",
        Instrument.strike == Decimal(match[6]),
        or_(Instrument.expires_at.is_(None), Instrument.expires_at > now),
    )
    if exchange is not None:
        query = query.where(Instrument.exchange == exchange)
    return session.scalar(query.limit(1))
