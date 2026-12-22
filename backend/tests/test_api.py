import pyotp
import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from tests.conftest import ALEMBIC, fixture_for
from trading.api.main import app
from trading.auth.service import create_user
from trading.instruments.models import Market
from trading.instruments.sync import sync_market

PUBLIC = {"/api/health", "/api/auth/login", "/api/auth/logout"}


@pytest.fixture
def signed_in(client: TestClient, engine: Engine, db: Session) -> TestClient:
    for market in Market:
        sync_market(engine, market, fixture_for)
    totp = pyotp.parse_uri(create_user(db, "trader@example.com", "correct horse battery"))
    assert isinstance(totp, pyotp.TOTP)
    body = {
        "email": "trader@example.com",
        "password": "correct horse battery",
        "code": totp.now(),
    }
    assert client.post("/api/auth/login", json=body).status_code == 200
    return client


def test_everything_else_needs_a_signed_in_user(client: TestClient) -> None:
    paths = [path for path in app.openapi()["paths"] if path not in PUBLIC]
    assert len(paths) >= 4
    for path in paths:
        response = client.get(path.replace("{instrument_id}", "1"), params={"q": "nifty"})
        assert response.status_code == 401, path


def test_health(client: TestClient) -> None:
    assert client.get("/api/health").json() == {"status": "ok"}


def test_search_matches_every_word_in_any_order(signed_in: TestClient) -> None:
    rows = signed_in.get("/api/instruments", params={"q": "24000 nifty ce"}).json()
    assert [row["key"] for row in rows] == ["NFO:NIFTY:2026-12-29:24000:CE"]
    assert signed_in.get("/api/instruments", params={"q": "100%"}).json() == []


def test_search_puts_the_exact_name_first(signed_in: TestClient) -> None:
    rows = signed_in.get("/api/instruments", params={"q": "nifty", "kind": "FUT"}).json()
    assert [row["underlying"] for row in rows] == ["NIFTY", "BANKNIFTY"]


def test_search_filters(signed_in: TestClient) -> None:
    rows = signed_in.get("/api/instruments", params={"q": "nifty", "kind": "INDEX"}).json()
    assert [row["key"] for row in rows] == ["NSE:NIFTY:INDEX"]


def test_detail_shows_each_broker(signed_in: TestClient) -> None:
    [row] = signed_in.get("/api/instruments", params={"q": "INFY", "kind": "EQ"}).json()
    detail = signed_in.get(f"/api/instruments/{row['id']}").json()
    assert {b["broker"]: (b["symbol"], b["tradable"]) for b in detail["brokers"]} == {
        "fyers": ("NSE:INFY-EQ", True),
        "zerodha": ("INFY", True),
        "kotak": ("INFY-EQ", True),
    }
    assert signed_in.get("/api/instruments/999999").status_code == 404


def test_system_status(signed_in: TestClient) -> None:
    status = signed_in.get("/api/system/status").json()
    assert status["active_instruments"]["crypto"] == 3
    assert {run["market"]: run["status"] for run in status["syncs"]} == {
        "india": "ok",
        "crypto": "ok",
    }
    assert all(broker["linked"] > 0 for broker in status["brokers"])


def test_migrations_match_the_models(engine: Engine) -> None:
    command.check(ALEMBIC)
