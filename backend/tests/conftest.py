import base64
import os
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

os.environ.setdefault(
    "TRADING_DATABASE_URL", "postgresql+psycopg://postgres:test@127.0.0.1:55432/trading_test"
)
os.environ["TRADING_MASTER_KEY"] = base64.b64encode(bytes(32)).decode()

from trading.api.main import app
from trading.core.db import get_engine
from trading.sandbox import server

FIXTURES = Path(__file__).parent / "fixtures"
ALEMBIC = Config(str(Path(__file__).parent.parent / "alembic.ini"))

type Fetch = Callable[[str], bytes]


@pytest.fixture(scope="session")
def migrated() -> Engine:
    engine = get_engine()
    if not (engine.url.database or "").endswith("_test"):
        pytest.exit("Refusing to run: tests erase the database, so its name must end in _test")
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    command.upgrade(ALEMBIC, "head")
    return engine


@pytest.fixture
def engine(migrated: Engine) -> Engine:
    with migrated.begin() as connection:
        # A failed test can leave a transaction open. Then this should fail, not wait forever.
        connection.execute(text("SET LOCAL lock_timeout = '10s'"))
        connection.execute(text("ALTER TABLE audit_log DISABLE TRIGGER USER"))
        connection.execute(text("ALTER TABLE order_events DISABLE TRIGGER USER"))
        connection.execute(
            text(
                "TRUNCATE oi_watches, audit_log, users, user_sessions, instruments, contract_specs,"
                " broker_symbols, instrument_syncs, broker_connections, api_pace, candles_1m,"
                " option_snapshots, watched_instruments, history_jobs, candle_checks, feed_status,"
                " candles_daily, daily_coverage, market_snapshots, scans, scan_matches, scan_runs,"
                " alerts, telegram_link, broker_accounts, account_problems, risk_limits, trades,"
                " order_groups, order_legs, orders, order_events, fills, positions, halts,"
                " risk_snapshots, paper_orders, past_prices, past_lists, strategies,"
                " backtest_runs, backtest_trades, auto_runs, auto_days, auto_legs,"
                " signals, signal_accounts, webhook_events, signal_trades, signal_results,"
                " ai_settings, lab_strategies, lab_versions, lab_messages, lab_runs, lab_candles,"
                " lab_live, exposure_snapshots, underlying_closes, copilot_settings,"
                " copilot_chats, copilot_questions, copilot_drafts, simulator_loads, simulations,"
                " live_quotes, company_facts, company_checks, company_link"
                " RESTART IDENTITY"
            )
        )
        connection.execute(text("ALTER TABLE audit_log ENABLE TRIGGER USER"))
        connection.execute(text("ALTER TABLE order_events ENABLE TRIGGER USER"))
    return migrated


@pytest.fixture
def db(engine: Engine) -> Iterator[Session]:
    with Session(engine) as session:
        yield session


@pytest.fixture
def client(engine: Engine) -> Iterator[TestClient]:
    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client


def fixture_for(url: str) -> bytes:
    """Serve small samples of real broker files, taken on 22 December 2026."""
    name = url.partition("?")[0].rpartition("/")[2]
    if "fyers" in url:
        name = f"fyers_{name}"
    elif "kotak" in url:
        name = f"kotak_{name}"
    elif "kite" in url:
        name = "zerodha.csv"
    else:
        name = "delta.json"
    return (FIXTURES / name).read_bytes()


@pytest.fixture(scope="session")
def socket_path(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    path = tmp_path_factory.mktemp("box") / "jobs"
    stop = threading.Event()
    thread = threading.Thread(target=server.listen, args=(path, stop), daemon=True)
    thread.start()
    while not path.exists():
        time.sleep(0.01)
    yield str(path)
    stop.set()
    thread.join(5)
