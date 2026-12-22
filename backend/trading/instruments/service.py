from datetime import datetime, timedelta

from sqlalchemy import Select, select

from trading.instruments.models import BrokerSymbol, Instrument, Kind, LinkStatus

# Files are refreshed every day, weekends included. Beyond this age a link may describe
# a contract whose lot size or token has since changed.
MAX_LINK_AGE = timedelta(hours=36)


def blocked_reason(instrument: Instrument, link: BrokerSymbol | None, now: datetime) -> str | None:
    """Return why this instrument cannot be traded at this broker, or None if it can.

    All order code must call this. If there is any doubt about what a broker's symbol
    refers to, the answer is that it cannot be traded.
    """
    if instrument.kind == Kind.INDEX:
        return "An index cannot be traded directly"
    if not instrument.is_active:
        return "No longer listed"
    if instrument.expires_at is not None and instrument.expires_at <= now:
        return "Expired"
    if link is None or link.status == LinkStatus.INACTIVE:
        return "Not available at this broker"
    if link.status == LinkStatus.CONFLICT:
        return f"Contract details disagree ({link.conflict})"
    if now - link.verified_at > MAX_LINK_AGE:
        return "Contract details are out of date"
    return None


def search_query(terms: str, kind: Kind | None, exchange: str | None) -> Select[Instrument]:
    """Find active instruments containing every word typed.

    Exact underlying names come first, so "nifty" lists NIFTY ahead of BANKNIFTY.
    """
    words = terms.upper().split()
    query = select(Instrument).where(Instrument.is_active)
    for word in words:
        query = query.where(Instrument.search_text.contains(word, autoescape=True))
    if kind is not None:
        query = query.where(Instrument.kind == kind)
    if exchange is not None:
        query = query.where(Instrument.exchange == exchange)
    return query.order_by(
        Instrument.underlying.in_(words).desc(),
        Instrument.expiry.asc().nulls_first(),
        Instrument.underlying,
        Instrument.strike,
        Instrument.option_type,
        Instrument.id,
    )
