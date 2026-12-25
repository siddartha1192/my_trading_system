from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from trading.api.deps import CurrentUser, Db
from trading.core.audit import record
from trading.core.config import IST
from trading.indicators.catalog import INDICATORS, TIMEFRAMES
from trading.instruments.models import Instrument, Kind
from trading.market_data.daily import first_day_wanted
from trading.market_data.models import DailyCoverage, MarketSnapshot
from trading.scanner.models import Scan, ScanMatch, ScanRun
from trading.scanner.rules import Definition
from trading.scanner.templates import TEMPLATES

router = APIRouter(prefix="/scanner", tags=["scanner"])


class ParamOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    key: str
    label: str
    default: float
    least: float
    most: float
    whole: bool


class IndicatorOut(BaseModel):
    key: str
    label: str
    group: str
    unit: str
    needs_company: bool
    params: list[ParamOut]
    timeframes: list[str]


class TemplateOut(BaseModel):
    name: str
    about: str
    needs_company: bool
    definition: Definition


class Catalog(BaseModel):
    timeframes: dict[str, str]
    indicators: list[IndicatorOut]
    templates: list[TemplateOut]


class Readiness(BaseModel):
    shares: int
    with_history: int  # at least the most recent year
    complete: int
    last_prices_at: datetime | None


class ScanIn(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    definition: Definition
    is_active: bool = True
    alerts: bool = False


class ScanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    definition: dict[str, Any]
    is_active: bool
    alerts: bool
    run_at: datetime | None
    prices_at: datetime | None
    checked: int | None
    no_data: int | None
    error: str | None
    matches: int


class MatchOut(BaseModel):
    instrument_id: int
    symbol: str
    name: str
    since: datetime
    price: Decimal
    change: float | None
    values: list[dict[str, Any]]
    score: float | None


class RunIn(BaseModel):
    kind: Literal["try", "history"]
    definition: Definition


class RunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    status: str
    result: dict[str, Any] | None
    error: str | None


@router.get("/catalog")
def catalog() -> Catalog:
    return Catalog(
        timeframes=dict(TIMEFRAMES),
        indicators=[
            IndicatorOut(
                key=item.key,
                label=item.label,
                group=item.group,
                unit=item.unit,
                needs_company=item.needs_company,
                params=[ParamOut.model_validate(param) for param in item.params],
                timeframes=[name for name in TIMEFRAMES if name in item.timeframes],
            )
            for item in INDICATORS.values()
        ],
        templates=[
            TemplateOut(
                name=name,
                about=about,
                needs_company=definition.needs_company,
                definition=definition,
            )
            for name, about, definition in TEMPLATES
        ],
    )


@router.get("/readiness")
def readiness(db: Db) -> Readiness:
    target = first_day_wanted(datetime.now(IST).date())
    shares, with_history, complete = db.execute(
        select(
            func.count(),
            func.count(DailyCoverage.to_day),
            func.count().filter(DailyCoverage.from_day <= target),
        )
        .select_from(Instrument)
        .outerjoin(DailyCoverage, DailyCoverage.instrument_id == Instrument.id)
        .where(Instrument.is_active, Instrument.exchange == "NSE", Instrument.kind == Kind.EQUITY)
    ).one()
    return Readiness(
        shares=shares,
        with_history=with_history,
        complete=complete,
        last_prices_at=db.scalar(select(func.max(MarketSnapshot.finished_at))),
    )


@router.get("/scans")
def list_scans(db: Db) -> list[ScanOut]:
    matches = (
        select(func.count())
        .select_from(ScanMatch)
        .where(ScanMatch.scan_id == Scan.id, ScanMatch.is_current)
        .scalar_subquery()
    )
    rows = db.execute(select(Scan, matches).order_by(Scan.name))
    return [ScanOut.model_validate({**_columns(scan), "matches": count}) for scan, count in rows]


def _columns(scan: Scan) -> dict[str, Any]:
    return {name: getattr(scan, name) for name in ScanOut.model_fields if name != "matches"}


def _find(db: Db, scan_id: int) -> Scan:
    scan = db.get(Scan, scan_id, with_for_update=True)
    if scan is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such scan")
    return scan


def _save(db: Db, body: ScanIn) -> None:
    try:
        db.commit()
    except IntegrityError:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"There is already a scan called {body.name!r}"
        ) from None


@router.post("/scans", status_code=status.HTTP_201_CREATED)
def create_scan(db: Db, user: CurrentUser, body: ScanIn) -> dict[str, int]:
    scan = Scan(
        name=body.name,
        definition=body.definition.model_dump(mode="json"),
        is_active=body.is_active,
        alerts=body.alerts,
    )
    db.add(scan)
    record(db, user.email, "scan.created", name=body.name)
    _save(db, body)
    return {"id": scan.id}


@router.put("/scans/{scan_id}", status_code=status.HTTP_204_NO_CONTENT)
def change_scan(db: Db, user: CurrentUser, scan_id: int, body: ScanIn) -> None:
    scan = _find(db, scan_id)
    definition = body.definition.model_dump(mode="json")
    if definition != scan.definition:
        # Old matches belong to the old rules. The first run of new rules sends no alerts.
        db.execute(delete(ScanMatch).where(ScanMatch.scan_id == scan_id))
        scan.run_at = scan.prices_at = scan.checked = scan.no_data = scan.error = None
    scan.name, scan.definition = body.name, definition
    scan.is_active, scan.alerts = body.is_active, body.alerts
    scan.version += 1
    record(db, user.email, "scan.changed", id=scan_id, name=body.name)
    _save(db, body)


@router.delete("/scans/{scan_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_scan(db: Db, user: CurrentUser, scan_id: int) -> None:
    scan = _find(db, scan_id)
    record(db, user.email, "scan.deleted", id=scan_id, name=scan.name)
    db.delete(scan)
    db.commit()


@router.get("/scans/{scan_id}/matches")
def matches(db: Db, scan_id: int) -> list[MatchOut]:
    rows = db.execute(
        select(ScanMatch, Instrument.underlying, Instrument.name)
        .join(Instrument, Instrument.id == ScanMatch.instrument_id)
        .where(ScanMatch.scan_id == scan_id, ScanMatch.is_current)
        .order_by(
            ScanMatch.score.desc().nulls_last(), ScanMatch.since.desc(), Instrument.underlying
        )
        .limit(500)
    )
    return [
        MatchOut(
            instrument_id=match.instrument_id,
            symbol=symbol,
            name=name,
            since=match.since,
            price=match.price,
            change=match.change,
            values=match.values,
            score=match.score,
        )
        for match, symbol, name in rows
    ]


@router.post("/runs", status_code=status.HTTP_202_ACCEPTED)
def start_run(db: Db, body: RunIn) -> RunOut:
    run = ScanRun(kind=body.kind, definition=body.definition.model_dump(mode="json"))
    db.add(run)
    db.commit()
    return RunOut.model_validate(run)


@router.get("/runs/{run_id}")
def show_run(db: Db, run_id: int) -> RunOut:
    run = db.get(ScanRun, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such request")
    return RunOut.model_validate(run)
