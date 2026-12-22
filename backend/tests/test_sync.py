from datetime import UTC, date, datetime, time, timedelta

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from tests.conftest import fixture_for
from trading.core.config import IST
from trading.instruments import sync
from trading.instruments.models import (
    BrokerSymbol,
    ContractSpec,
    Instrument,
    InstrumentSync,
    Market,
)
from trading.instruments.service import MAX_LINK_AGE, blocked_reason
from trading.instruments.sync import SyncAlreadyRunning, sync_market
from trading.scheduler import is_due

NIFTY_CALL = "NFO:NIFTY:2026-12-29:24000:CE"
BEFORE_EXPIRY = datetime(2026, 12, 29, 9, 59, tzinfo=UTC)  # 15:29 IST


def instrument(db: Session, key: str) -> Instrument:
    return db.scalars(select(Instrument).where(Instrument.key == key)).one()


def links(db: Session, key: str) -> dict[str, BrokerSymbol]:
    rows = db.scalars(select(BrokerSymbol).join(Instrument).where(Instrument.key == key))
    return {row.broker: row for row in rows}


def specs(db: Session, key: str) -> list[ContractSpec]:
    query = select(ContractSpec).join(Instrument).where(Instrument.key == key)
    return list(db.scalars(query.order_by(ContractSpec.valid_from)))


def without(url_part: str, row_part: bytes) -> sync.Fetch:
    def fetch(url: str) -> bytes:
        content = fixture_for(url)
        if url_part not in url:
            return content
        return b"".join(x for x in content.splitlines(keepends=True) if row_part not in x)

    return fetch


def replacing(url_part: str, old: bytes, new: bytes) -> sync.Fetch:
    def fetch(url: str) -> bytes:
        content = fixture_for(url)
        if url_part in url:
            assert old in content
            content = content.replace(old, new)
        return content

    return fetch


def test_first_sync_links_all_brokers(engine: Engine, db: Session) -> None:
    run = sync_market(engine, Market.INDIA, fixture_for)
    assert (run.status, run.error) == ("ok", None)
    assert {b: x.status for b, x in links(db, NIFTY_CALL).items()} == {
        "fyers": "ok",
        "zerodha": "ok",
        "kotak": "ok",
    }


def test_repeating_a_sync_changes_nothing(engine: Engine, db: Session) -> None:
    sync_market(engine, Market.INDIA, fixture_for)
    before = db.execute(text("SELECT id, key FROM instruments ORDER BY id")).all()
    assert sync_market(engine, Market.INDIA, fixture_for).status == "ok"
    db.rollback()
    assert db.execute(text("SELECT id, key FROM instruments ORDER BY id")).all() == before
    assert len(specs(db, NIFTY_CALL)) == 1


def test_lot_size_change_keeps_history(engine: Engine, db: Session) -> None:
    sync_market(engine, Market.CRYPTO, fixture_for)
    db.execute(text("UPDATE contract_specs SET valid_from = valid_from - 30"))
    db.commit()
    changed = replacing("delta", b'"contract_value": "0.001"', b'"contract_value": "0.002"')
    sync_market(engine, Market.CRYPTO, changed)

    old, new = specs(db, "DELTA:BTCUSD")
    assert (str(old.contract_value.normalize()), str(new.contract_value.normalize())) == (
        "0.001",
        "0.002",
    )
    assert old.valid_to == new.valid_from == datetime.now(IST).date()
    assert new.valid_to is None


def test_second_change_on_one_day_corrects_that_day(engine: Engine, db: Session) -> None:
    sync_market(engine, Market.CRYPTO, fixture_for)
    changed = replacing("delta", b'"contract_value": "0.001"', b'"contract_value": "0.002"')
    assert sync_market(engine, Market.CRYPTO, changed).status == "ok"
    assert [str(x.contract_value.normalize()) for x in specs(db, "DELTA:BTCUSD")] == ["0.002"]


def test_disagreement_blocks_only_that_broker(engine: Engine, db: Session) -> None:
    row = b"24000,0.05,65,CE,NFO-OPT,NFO"
    run = sync_market(engine, Market.INDIA, replacing("kite", row, row.replace(b"65", b"75")))
    assert run.stats["zerodha"]["conflicts"] == 1
    call, by_broker = instrument(db, NIFTY_CALL), links(db, NIFTY_CALL)
    reason = blocked_reason(call, by_broker["zerodha"], BEFORE_EXPIRY)
    assert reason is not None
    assert "lot_size: fyers 65, zerodha 75" in reason
    by_broker["kotak"].verified_at = BEFORE_EXPIRY  # so the test outlives this contract
    assert blocked_reason(call, by_broker["kotak"], BEFORE_EXPIRY) is None


def test_one_broker_failing_does_not_stop_the_others(engine: Engine, db: Session) -> None:
    def fetch(url: str) -> bytes:
        if "kotak" in url:
            raise ConnectionError("down")
        return fixture_for(url)

    run = sync_market(engine, Market.INDIA, fetch)
    assert run.status == "partial"
    assert run.error == "kotak: ConnectionError: down"
    assert links(db, NIFTY_CALL).keys() == {"fyers", "zerodha"}


@pytest.mark.parametrize("content", [b"", b"<html>maintenance</html>"])
def test_damaged_reference_file_leaves_data_untouched(
    engine: Engine, db: Session, content: bytes
) -> None:
    sync_market(engine, Market.INDIA, fixture_for)
    run = sync_market(engine, Market.INDIA, lambda _: content)
    assert run.status == "failed"
    assert instrument(db, NIFTY_CALL).is_active
    assert links(db, NIFTY_CALL)["fyers"].status == "ok"


def test_delisted_contract_is_retired_and_can_return(engine: Engine, db: Session) -> None:
    sync_market(engine, Market.INDIA, fixture_for)
    sync_market(engine, Market.INDIA, without("NSE_FO", b"NIFTY26DEC24000CE"))
    call = instrument(db, NIFTY_CALL)
    assert not call.is_active
    assert {x.status for x in links(db, NIFTY_CALL).values()} == {"inactive"}
    assert blocked_reason(call, None, BEFORE_EXPIRY) == "No longer listed"

    sync_market(engine, Market.INDIA, fixture_for)
    db.expire_all()
    assert instrument(db, NIFTY_CALL).is_active
    assert {x.status for x in links(db, NIFTY_CALL).values()} == {"ok"}


def test_markets_are_independent(engine: Engine, db: Session) -> None:
    sync_market(engine, Market.INDIA, fixture_for)
    sync_market(engine, Market.CRYPTO, fixture_for)
    assert instrument(db, NIFTY_CALL).is_active
    assert instrument(db, "DELTA:BTCUSD").is_active


def test_stale_expired_and_missing_links_are_blocked(engine: Engine, db: Session) -> None:
    sync_market(engine, Market.INDIA, fixture_for)
    call, fyers = instrument(db, NIFTY_CALL), links(db, NIFTY_CALL)["fyers"]
    assert call.expires_at is not None
    assert blocked_reason(call, fyers, call.expires_at) == "Expired"
    infy = instrument(db, "NSE:INFY")
    link = links(db, "NSE:INFY")["fyers"]
    assert blocked_reason(infy, link, link.verified_at + MAX_LINK_AGE) is None
    late = link.verified_at + MAX_LINK_AGE + timedelta(seconds=1)
    assert blocked_reason(infy, link, late) == "Contract details are out of date"
    assert blocked_reason(infy, None, late) == "Not available at this broker"


def test_only_one_sync_runs_at_a_time(engine: Engine, db: Session) -> None:
    def fetch(url: str) -> bytes:
        with pytest.raises(SyncAlreadyRunning):
            sync_market(engine, Market.CRYPTO, fixture_for)
        return fixture_for(url)

    assert sync_market(engine, Market.CRYPTO, fetch).status == "ok"
    assert sync_market(engine, Market.CRYPTO, fixture_for).status == "ok"  # lock was released


def test_interrupted_run_is_closed_by_the_next(engine: Engine, db: Session) -> None:
    db.add(InstrumentSync(market="crypto", status="running", stats={}))
    db.commit()
    sync_market(engine, Market.CRYPTO, fixture_for)
    query = select(InstrumentSync.status).order_by(InstrumentSync.id)
    assert db.scalars(query).all() == ["failed", "ok"]


def ist(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(date(2026, 12, day), time(hour, minute), IST)


@pytest.mark.parametrize(
    ("now", "last_ok", "last_attempt", "due"),
    [
        (ist(22, 9), None, None, True),
        (ist(22, 9), ist(21, 8, 15), ist(21, 8, 15), True),
        (ist(22, 8), ist(21, 8, 15), ist(21, 8, 15), False),  # not yet 08:15
        (ist(22, 9), ist(22, 8, 15), ist(22, 8, 15), False),
        (ist(22, 8, 20), ist(21, 8, 15), ist(22, 8, 15), False),  # just failed
        (ist(22, 8, 25), ist(21, 8, 15), ist(22, 8, 15), True),
        (ist(22, 3), ist(20, 9), ist(20, 9), True),  # was off all of yesterday
    ],
)
def test_daily_schedule(
    now: datetime, last_ok: datetime | None, last_attempt: datetime | None, due: bool
) -> None:
    assert is_due(now.astimezone(UTC), time(8, 15), last_ok, last_attempt) is due
