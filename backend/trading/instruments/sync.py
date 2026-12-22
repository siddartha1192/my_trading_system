"""Refresh the instrument master from the brokers' published files.

Each market is refreshed in one transaction: either every table moves to today's
contracts, or yesterday's data stays exactly as it was.
"""

import logging
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from typing import Any

import httpx
from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.orm import Session

from trading.core.config import IST
from trading.instruments.matching import Link, Reference, build_reference, link
from trading.instruments.models import Broker, BrokerSymbol, Instrument, InstrumentSync, Market
from trading.instruments.parsers import (
    BadFile,
    Listing,
    parse_delta,
    parse_fyers,
    parse_kotak,
    parse_zerodha,
)

log = logging.getLogger(__name__)

type Fetch = Callable[[str], bytes]

_FYERS = "https://public.fyers.in/sym_details"
_KOTAK = "https://lapi.kotaksecurities.com/wso2-scripmaster/v1/prod"
_DELTA = "https://api.india.delta.exchange/v2/products"

# A file that shrinks below this share of what we already have is treated as damaged.
_MIN_SIZE_RATIO = 0.5
_LOCK_ID = 7_201_001


class SyncAlreadyRunning(Exception):
    pass


def download(url: str) -> bytes:
    return httpx.get(url, timeout=60, follow_redirects=True).raise_for_status().content


def _load_fyers(fetch: Fetch, _today: date) -> list[Listing]:
    files = {"NFO": "NSE_FO", "BFO": "BSE_FO", "NSE": "NSE_CM", "BSE": "BSE_CM"}
    return [
        listing
        for exchange, name in files.items()
        for listing in parse_fyers(fetch(f"{_FYERS}/{name}.csv"), exchange)
    ]


def _load_zerodha(fetch: Fetch, _today: date) -> list[Listing]:
    return list(parse_zerodha(fetch("https://api.kite.trade/instruments")))


def _load_kotak(fetch: Fetch, today: date) -> list[Listing]:
    files = {
        "NFO": "transformed/nse_fo.csv",
        "BFO": "transformed/bse_fo.csv",
        "NSE": "transformed-v1/nse_cm-v1.csv",
    }
    return [
        listing
        for exchange, path in files.items()
        for listing in parse_kotak(fetch(f"{_KOTAK}/{today}/{path}"), exchange)
    ]


def _load_delta(fetch: Fetch, _today: date) -> list[Listing]:
    types = "perpetual_futures,futures,call_options,put_options"
    return list(parse_delta(fetch(f"{_DELTA}?contract_types={types}&states=live&page_size=10000")))


type Loader = Callable[[Fetch, date], list[Listing]]

# The first broker defines which contracts exist; the others are checked against it.
# Fyers leads in India because its file is the only one with trading hours and expiry times.
_LOADERS: dict[Market, dict[Broker, Loader]] = {
    Market.INDIA: {
        Broker.FYERS: _load_fyers,
        Broker.ZERODHA: _load_zerodha,
        Broker.KOTAK: _load_kotak,
    },
    Market.CRYPTO: {Broker.DELTA: _load_delta},
}


def sync_market(engine: Engine, market: Market, fetch: Fetch = download) -> InstrumentSync:
    """Refresh one market and return the recorded outcome. Failures are recorded, not raised."""
    with engine.connect() as guard:
        # Held on its own connection for the whole run, and released if the process dies.
        if not guard.scalar(text("SELECT pg_try_advisory_lock(:id)"), {"id": _LOCK_ID}):
            raise SyncAlreadyRunning
        guard.commit()  # the lock belongs to the connection, so no transaction stays open
        try:
            return _run(engine, market, fetch)
        finally:
            guard.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": _LOCK_ID})


def _run(engine: Engine, market: Market, fetch: Fetch) -> InstrumentSync:
    with Session(engine, expire_on_commit=False) as session:
        # We hold the lock, so any run still marked as running died before finishing.
        session.execute(
            update(InstrumentSync)
            .where(InstrumentSync.status == "running")
            .values(status="failed", error="Interrupted", finished_at=func.now())
        )
        run = InstrumentSync(market=market, status="running", stats={})
        session.add(run)
        session.commit()
        try:
            stats, errors = _refresh(session, market, fetch)
            run.stats = stats
            run.status = "partial" if errors else "ok"
            run.error = "; ".join(errors) or None
        except Exception as exc:
            session.rollback()
            log.exception("instrument sync failed for %s", market)
            run.status, run.error = "failed", _describe(exc)
        run.finished_at = datetime.now(UTC)
        session.commit()
        log.info("instrument sync %s: %s %s", market, run.status, run.stats)
        return run


def _describe(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"[:500]


def _refresh(session: Session, market: Market, fetch: Fetch) -> tuple[dict[str, Any], list[str]]:
    today = datetime.now(IST).date()
    loaders = _LOADERS[market]
    with ThreadPoolExecutor(len(loaders)) as pool:
        pending = {name: pool.submit(load, fetch, today) for name, load in loaders.items()}

    reference_broker = next(iter(loaders))
    reference = build_reference(pending[reference_broker].result())
    links, _ = link(reference, reference.instruments.values())
    _check_size(session, reference_broker, len(links))

    linked: dict[Broker, list[Link]] = {reference_broker: links}
    stats: dict[str, Any] = {reference_broker: _summary(links, 0)}
    errors: list[str] = []
    for broker, listings in pending.items():
        if broker == reference_broker:
            continue
        try:
            links, unmatched = link(reference, listings.result())
            _check_size(session, broker, len(links))
        except Exception as exc:
            # One broker's bad file must not stop trading at the others. Its existing
            # links are left alone and stop being tradable once they are out of date.
            log.exception("skipping %s instruments", broker)
            errors.append(f"{broker}: {_describe(exc)}")
            continue
        linked[broker] = links
        stats[broker] = _summary(links, unmatched)

    _store(session, market, reference, linked, today)
    return stats, errors


def _summary(links: Sequence[Link], unmatched: int) -> dict[str, int]:
    conflicts = sum(item.conflict is not None for item in links)
    return {"ok": len(links) - conflicts, "conflicts": conflicts, "unmatched": unmatched}


def _check_size(session: Session, broker: Broker, found: int) -> None:
    current = session.scalar(
        select(func.count())
        .select_from(BrokerSymbol)
        .where(BrokerSymbol.broker == broker, BrokerSymbol.status != "inactive")
    )
    if found == 0 or found < (current or 0) * _MIN_SIZE_RATIO:
        raise BadFile(f"{broker} file has {found} known contracts, previously {current}")


def _search_text(listing: Listing) -> str:
    parts = [listing.exchange, listing.underlying, listing.name, listing.symbol, listing.kind]
    if listing.strike is not None:
        parts += [f"{listing.strike.normalize():f}", str(listing.option_type)]
    return " ".join(parts).upper()


def _copy(session: Session, table: str, columns: str, rows: Iterable[tuple[Any, ...]]) -> None:
    driver = session.connection().connection.driver_connection
    if driver is None:
        raise RuntimeError("no database connection")
    # `table` and `columns` are constants from this module, never user input.
    with driver.cursor() as cur, cur.copy(f"COPY {table} ({columns}) FROM STDIN") as copy:
        for row in rows:
            copy.write_row(row)


def _store(
    session: Session,
    market: Market,
    reference: Reference,
    linked: dict[Broker, list[Link]],
    today: date,
) -> None:
    session.execute(
        text("""
        CREATE TEMP TABLE stage_instruments (
            key text PRIMARY KEY, exchange text, kind text, underlying text, name text,
            expiry date, expires_at timestamptz, strike numeric, option_type text, isin text,
            trading_session text, search_text text,
            lot_size numeric, tick_size numeric, contract_value numeric, max_order numeric
        ) ON COMMIT DROP""")
    )
    session.execute(
        text("""
        CREATE TEMP TABLE stage_symbols (
            key text, broker text, exchange text, symbol text, token text, conflict text,
            PRIMARY KEY (broker, key)
        ) ON COMMIT DROP""")
    )
    # Only Kotak's file has the exchanges' largest order.
    largest = {
        item.key: item.listing.max_order
        for item in linked.get(Broker.KOTAK, [])
        if not item.conflict
    }
    _copy(
        session,
        "stage_instruments",
        "key, exchange, kind, underlying, name, expiry, expires_at, strike, option_type, isin,"
        " trading_session, search_text, lot_size, tick_size, contract_value, max_order",
        (
            (
                key,
                item.exchange,
                item.kind.value,
                item.underlying,
                item.name,
                item.expiry,
                item.expires_at,
                item.strike,
                item.option_type,
                item.isin,
                item.trading_session,
                _search_text(item),
                item.lot_size,
                item.tick_size,
                item.contract_value,
                largest.get(key),
            )
            for key, item in reference.instruments.items()
        ),
    )
    _copy(
        session,
        "stage_symbols",
        "key, broker, exchange, symbol, token, conflict",
        (
            (
                item.key,
                broker.value,
                item.listing.exchange,
                item.listing.symbol,
                item.listing.token,
                item.conflict[:300] if item.conflict else None,
            )
            for broker, links in linked.items()
            for item in links
        ),
    )
    session.execute(text("ANALYZE stage_instruments"))
    session.execute(text("ANALYZE stage_symbols"))

    session.execute(
        update(Instrument)
        .where(
            Instrument.market == market,
            Instrument.is_active,
            ~select(text("1"))
            .select_from(text("stage_instruments s"))
            .where(text("s.key = instruments.key"))
            .exists(),
        )
        .values(is_active=False)
        .execution_options(synchronize_session=False)
    )
    session.execute(
        text("""
        INSERT INTO instruments (key, market, exchange, kind, underlying, name, expiry, expires_at,
            strike, option_type, isin, trading_session, search_text, is_active)
        SELECT key, :market, exchange, kind, underlying, name, expiry, expires_at,
            strike, option_type, isin, trading_session, search_text, true
        FROM stage_instruments
        ON CONFLICT (key) DO UPDATE SET
            name = excluded.name, expires_at = excluded.expires_at, isin = excluded.isin,
            trading_session = excluded.trading_session, search_text = excluded.search_text,
            is_active = true
        WHERE (instruments.name, instruments.expires_at, instruments.isin,
               instruments.trading_session, instruments.search_text, instruments.is_active)
            IS DISTINCT FROM (excluded.name, excluded.expires_at, excluded.isin,
               excluded.trading_session, excluded.search_text, true)"""),
        {"market": market},
    )

    changed = """
        FROM instruments i JOIN stage_instruments s USING (key)
        WHERE c.instrument_id = i.id AND c.valid_to IS NULL
          AND (c.lot_size, c.tick_size, c.contract_value)
              IS DISTINCT FROM (s.lot_size, s.tick_size, s.contract_value)"""
    # A second change on the same day corrects today's row instead of adding another.
    session.execute(
        text(f"""
        UPDATE contract_specs c SET lot_size = s.lot_size, tick_size = s.tick_size,
            contract_value = s.contract_value {changed} AND c.valid_from = :today"""),  # noqa: S608
        {"today": today},
    )
    session.execute(
        text(f"UPDATE contract_specs c SET valid_to = :today {changed}"),  # noqa: S608
        {"today": today},
    )
    session.execute(
        text("""
        INSERT INTO contract_specs
            (instrument_id, valid_from, lot_size, tick_size, contract_value, max_order)
        SELECT i.id, :today, s.lot_size, s.tick_size, s.contract_value, s.max_order
        FROM stage_instruments s JOIN instruments i USING (key)
        WHERE NOT EXISTS (SELECT 1 FROM contract_specs c
                          WHERE c.instrument_id = i.id AND c.valid_to IS NULL)"""),
        {"today": today},
    )

    # Not part of a contract's terms, so a change does not start a new row.
    session.execute(
        text("""
        UPDATE contract_specs c SET max_order = s.max_order
        FROM instruments i JOIN stage_instruments s USING (key)
        WHERE c.instrument_id = i.id AND c.valid_to IS NULL AND s.max_order IS NOT NULL
          AND c.max_order IS DISTINCT FROM s.max_order""")
    )

    # Retire old links first, so a symbol the broker reused is free for its new contract.
    session.execute(
        text("""
        UPDATE broker_symbols b SET status = 'inactive', conflict = NULL
        WHERE b.broker = ANY(:brokers) AND b.status <> 'inactive'
          AND NOT EXISTS (SELECT 1 FROM stage_symbols s JOIN instruments i USING (key)
                          WHERE i.id = b.instrument_id AND s.broker = b.broker)"""),
        {"brokers": [broker.value for broker in linked]},
    )
    session.execute(
        text("""
        INSERT INTO broker_symbols
            (instrument_id, broker, exchange, symbol, token, status, conflict, verified_at)
        SELECT i.id, s.broker, s.exchange, s.symbol, s.token,
            CASE WHEN s.conflict IS NULL THEN 'ok' ELSE 'conflict' END, s.conflict, now()
        FROM stage_symbols s JOIN instruments i USING (key)
        ON CONFLICT (instrument_id, broker) DO UPDATE SET
            exchange = excluded.exchange, symbol = excluded.symbol, token = excluded.token,
            status = excluded.status, conflict = excluded.conflict,
            verified_at = excluded.verified_at""")
    )
