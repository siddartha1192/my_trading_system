"""Saves company figures and loads them for the scanner."""

from collections.abc import Sequence
from datetime import date, timedelta

import numpy as np
from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session

from trading.fundamentals.figures import FIGURES, KEYS, Facts
from trading.fundamentals.models import CompanyFacts
from trading.indicators.bars import Ints
from trading.indicators.company import KEEP_DAYS, CompanyHistory, SourceHistory

UPSTOX, FILE = "upstox", "file"
_EPOCH = date(1970, 1, 1)


def fresh_since(today: date) -> date:
    """Figures that were last confirmed before this day are no longer used."""
    return today - timedelta(days=KEEP_DAYS)


def save(
    session: Session,
    instrument_id: int,
    source: str,
    facts: Facts,
    sector: str | None,
    accounts: str | None,
    today: date,
) -> None:
    newest = session.scalar(
        select(CompanyFacts)
        .where(CompanyFacts.instrument_id == instrument_id, CompanyFacts.source == source)
        .order_by(CompanyFacts.seen_on.desc())
        .limit(1)
    )
    if newest is not None and newest.seen_on == today:
        # Several files on one day complete each other, as one file may lack a column.
        newest.facts = newest.facts | facts if source == FILE else facts
        newest.sector, newest.accounts = sector or newest.sector, accounts
    elif (
        newest is not None
        and (newest.facts, newest.sector) == (facts, sector)
        and newest.checked_on >= fresh_since(today)  # after a longer gap, nobody knew meanwhile
    ):
        newest.checked_on, newest.accounts = today, accounts
    else:
        session.add(
            CompanyFacts(
                instrument_id=instrument_id,
                source=source,
                seen_on=today,
                checked_on=today,
                sector=sector,
                accounts=accounts,
                facts=facts,
            )
        )


def version(engine: Engine) -> tuple[int, object]:
    """Return how many shares have figures, and something that differs after any change."""
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT count(DISTINCT instrument_id) AS shares, count(*) AS rows,"
                " max(checked_on) AS checked, max(xmin::text::bigint) AS changed"
                " FROM company_facts"
            )
        ).one()
    return row.shares, tuple(row)


def load(engine: Engine, ids: Ints) -> CompanyHistory:
    """Load everything that was ever known about the shares in these columns."""
    sources = []
    with engine.connect() as connection:
        for source in (UPSTOX, FILE):  # the first one that has a figure is used
            rows = connection.execute(
                select(
                    CompanyFacts.instrument_id,
                    CompanyFacts.seen_on,
                    CompanyFacts.checked_on,
                    CompanyFacts.facts,
                )
                .where(CompanyFacts.source == source)
                .order_by(CompanyFacts.instrument_id, CompanyFacts.seen_on)
            ).all()
            columns = _columns(ids, [row.instrument_id for row in rows])
            kept = [(at, row) for at, row in zip(columns, rows, strict=True) if at >= 0]
            sources.append(
                SourceHistory(
                    column=np.array([at for at, _ in kept], dtype=np.int64),
                    seen=np.array([(row.seen_on - _EPOCH).days for _, row in kept], np.int64),
                    checked=np.array([(row.checked_on - _EPOCH).days for _, row in kept], np.int64),
                    values={
                        key: np.array([row.facts.get(key, np.nan) for _, row in kept], np.float64)
                        for key in KEYS
                    },
                )
            )
    return CompanyHistory(sources)


def _columns(ids: Ints, wanted: Sequence[int]) -> Ints:
    """Find the column of each instrument, or -1."""
    given = np.array(wanted, dtype=np.int64)
    if not len(ids) or not len(given):
        return np.full(len(given), -1, dtype=np.int64)
    at = np.minimum(np.searchsorted(ids, given), len(ids) - 1)
    return np.where(ids[at] == given, at, -1)


def about(session: Session, instrument_id: int, today: date) -> dict[str, object] | None:
    """What is known about one company now, in words and numbers."""
    latest = (
        select(CompanyFacts.source, func.max(CompanyFacts.seen_on).label("seen_on"))
        .where(
            CompanyFacts.instrument_id == instrument_id,
            CompanyFacts.checked_on >= fresh_since(today),
        )
        .group_by(CompanyFacts.source)
        .subquery()
    )
    rows = {
        row.source: row
        for row in session.scalars(
            select(CompanyFacts)
            .join(
                latest,
                (CompanyFacts.source == latest.c.source)
                & (CompanyFacts.seen_on == latest.c.seen_on),
            )
            .where(CompanyFacts.instrument_id == instrument_id)
        )
    }
    if not rows:
        return None
    facts: Facts = {}
    for source in (FILE, UPSTOX):
        if source in rows:
            facts |= rows[source].facts
    first = rows.get(UPSTOX) or rows[FILE]
    return {
        "sector": first.sector,
        "newest_yearly_accounts": first.accounts,
        "last_checked": max(row.checked_on for row in rows.values()).isoformat(),
        "figures": {
            figure.label: bool(facts[figure.key]) if figure.unit == "yes/no" else facts[figure.key]
            for figure in FIGURES
            if figure.key in facts
        },
    }
