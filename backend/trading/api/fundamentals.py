from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, SecretStr, StringConstraints
from sqlalchemy import func, select, text

from trading.api.deps import CurrentUser, Db
from trading.core.audit import record
from trading.core.config import IST
from trading.fundamentals import files, service, store
from trading.fundamentals.figures import FIGURES
from trading.fundamentals.models import CompanyFacts, CompanyLink
from trading.instruments.models import Instrument, Kind

router = APIRouter(prefix="/fundamentals", tags=["fundamentals"])

_MOST_BYTES = 8_000_000


class FigureOut(BaseModel):
    label: str
    upstox: int  # how many companies have it from here
    file: int


class FundamentalsOut(BaseModel):
    connected: bool
    problem: str | None
    shares: int  # that Upstox can be asked about
    checked: int
    found: int  # shares with any figure that is still fresh
    first_day: date | None  # tests on the past can start here
    file_day: date | None
    figures: list[FigureOut]


class TokenIn(BaseModel):
    token: SecretStr


class FileIn(BaseModel):
    text: Annotated[str, StringConstraints(min_length=1, max_length=_MOST_BYTES)]


class FileOut(BaseModel):
    companies: int
    unknown: list[str]  # the first few codes that are not on NSE
    unknown_count: int
    used: list[str]
    ignored: list[str]


@router.get("")
def show(db: Db) -> FundamentalsOut:
    link = db.get(CompanyLink, 1)
    shares, checked = db.execute(
        text("""
        SELECT count(*), count(c.tried_at) FROM instruments i
        LEFT JOIN company_checks c ON c.instrument_id = i.id
        WHERE i.exchange = 'NSE' AND i.kind = 'EQ' AND i.is_active AND i.isin LIKE 'INE%'""")
    ).one()
    counts: dict[tuple[str, str], int] = {
        (source, key): count
        for source, key, count in db.execute(
            text("""
            SELECT source, key, count(*) AS count FROM (
                SELECT DISTINCT ON (instrument_id, source) source, facts FROM company_facts
                WHERE checked_on >= :fresh ORDER BY instrument_id, source, seen_on DESC
            ) newest, jsonb_object_keys(facts) AS key GROUP BY source, key"""),
            {"fresh": store.fresh_since(datetime.now(IST).date())},
        )
    }
    found, first_day = db.execute(
        select(
            func.count(CompanyFacts.instrument_id.distinct()).filter(
                CompanyFacts.checked_on >= store.fresh_since(datetime.now(IST).date())
            ),
            func.min(CompanyFacts.seen_on),
        )
    ).one()
    return FundamentalsOut(
        connected=link is not None,
        problem=link.problem if link is not None else None,
        shares=shares,
        checked=checked,
        found=found,
        first_day=first_day,
        file_day=db.scalar(
            select(func.max(CompanyFacts.checked_on)).where(CompanyFacts.source == store.FILE)
        ),
        figures=[
            FigureOut(
                label=figure.label,
                upstox=counts.get((store.UPSTOX, figure.key), 0),
                file=counts.get((store.FILE, figure.key), 0),
            )
            for figure in FIGURES
        ],
    )


@router.put("/upstox", status_code=status.HTTP_204_NO_CONTENT)
def save_token(db: Db, user: CurrentUser, body: TokenIn) -> None:
    token = body.token.get_secret_value().strip()
    # It becomes part of a request header, where other characters are not allowed.
    if not 20 <= len(token) <= 4000 or not token.isascii() or not token.isprintable():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This does not look like a token")
    service.save_token(db, token)
    record(db, user.email, "upstox.token_saved")
    db.commit()


@router.delete("/upstox", status_code=status.HTTP_204_NO_CONTENT)
def disconnect(db: Db, user: CurrentUser) -> None:
    link = db.get(CompanyLink, 1)
    if link is not None:
        db.delete(link)
        record(db, user.email, "upstox.disconnected")
        db.commit()


@router.post("/file")
def add_file(db: Db, user: CurrentUser, body: FileIn) -> FileOut:
    try:
        table = files.read(body.text)
    except files.FileProblem as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    listed = db.execute(
        select(Instrument.id, Instrument.underlying, Instrument.isin).where(
            Instrument.exchange == "NSE", Instrument.kind == Kind.EQUITY, Instrument.is_active
        )
    ).all()
    by_symbol = {row.underlying: row.id for row in listed}
    by_isin = {row.isin: row.id for row in listed if row.isin}
    today, unknown = datetime.now(IST).date(), []
    chosen: dict[int, files.Row] = {}
    for row in table.rows:
        # The ISIN is the surer of the two, as symbols change and are used again.
        instrument = by_isin.get(row.isin or "") or by_symbol.get(row.symbol or "")
        if instrument is None:
            unknown.append(row.symbol or row.isin or "")
        else:
            chosen[instrument] = row
    if not chosen:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "No company in the file is an NSE share")
    for instrument, row in chosen.items():
        store.save(db, instrument, store.FILE, row.facts, row.sector, None, today)
    record(db, user.email, "company_figures.file_added", companies=len(chosen))
    db.commit()
    return FileOut(
        companies=len(chosen),
        unknown=unknown[:10],
        unknown_count=len(unknown),
        used=table.used,
        ignored=table.ignored,
    )
