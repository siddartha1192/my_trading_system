import re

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


def sign_in(client: TestClient, db: Session) -> None:
    totp = pyotp.parse_uri(create_user(db, "trader@example.com", "correct horse battery"))
    assert isinstance(totp, pyotp.TOTP)
    body = {
        "email": "trader@example.com",
        "password": "correct horse battery",
        "code": totp.now(),
    }
    assert client.post("/api/auth/login", json=body).status_code == 200


@pytest.fixture
def signed_in(client: TestClient, engine: Engine, db: Session) -> TestClient:
    for market in Market:
        sync_market(engine, market, fixture_for)
    sign_in(client, db)
    return client


def test_everything_else_needs_a_signed_in_user(client: TestClient) -> None:
    checked = 0
    for path, methods in app.openapi()["paths"].items():
        for method in methods if path not in PUBLIC else ():
            response = client.request(method, re.sub(r"\{\w+\}", "1", path))
            assert response.status_code == 401, (method, path)
            checked += 1
    assert checked >= 43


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


def test_fyers_setup_never_returns_the_secret(signed_in: TestClient) -> None:
    assert signed_in.get("/api/fyers").json()["app_id"] is None
    redirect = {"redirect_uri": "https://testserver/fyers"}
    assert signed_in.post("/api/fyers/login", json=redirect).status_code == 409
    details = {"app_id": "ABC123-100", "secret": "s3cret", "plan": "standard"}
    assert signed_in.put("/api/fyers/app", json=details).status_code == 204
    shown = signed_in.get("/api/fyers")
    assert shown.json() == {"app_id": "ABC123-100", "plan": "standard", "connected_until": None}
    url = signed_in.post("/api/fyers/login", json=redirect).json()["url"]
    assert url.startswith("https://api-t1.fyers.in/api/v3/generate-authcode?client_id=ABC123-100&")
    assert "s3cret" not in url
    forged = {"auth_code": "x", "state": "forged"}
    assert signed_in.post("/api/fyers/login/complete", json=forged).status_code == 400


def test_watchlist_and_import(signed_in: TestClient) -> None:
    index = signed_in.get("/api/instruments", params={"q": "nifty", "kind": "INDEX"}).json()[0]
    body = {"instrument_id": index["id"]}
    for _ in range(2):
        assert signed_in.post("/api/market-data/watchlist", json=body).status_code == 204
    (row,) = signed_in.get("/api/market-data/watchlist").json()
    assert (row["key"], row["price"]) == ("NSE:NIFTY:INDEX", None)

    days = {"from_day": "2026-01-01", "to_day": "2026-12-21"}
    assert signed_in.post("/api/market-data/import", json=body | days).status_code == 204
    backwards = {"from_day": "2026-12-21", "to_day": "2026-01-01"}
    assert signed_in.post("/api/market-data/import", json=body | backwards).status_code == 422
    status = signed_in.get("/api/market-data/status").json()
    assert status["downloads_waiting"] >= 4
    assert status["feed"]["state"] == "stopped"
    assert signed_in.get(f"/api/market-data/candles/{index['id']}").json() == []

    assert signed_in.delete(f"/api/market-data/watchlist/{index['id']}").status_code == 204
    assert signed_in.get("/api/market-data/watchlist").json() == []


def test_cannot_watch_what_fyers_does_not_offer(signed_in: TestClient) -> None:
    crypto = signed_in.get("/api/instruments", params={"q": "btc"}).json()[0]
    response = signed_in.post("/api/market-data/watchlist", json={"instrument_id": crypto["id"]})
    assert response.status_code == 409


def test_scans_can_be_saved_changed_and_deleted(signed_in: TestClient) -> None:
    catalog = signed_in.get("/api/scanner/catalog").json()
    assert {"rsi", "supertrend"} <= {item["key"] for item in catalog["indicators"]}
    body = {"name": "Breakout", "definition": catalog["templates"][0]["definition"]}
    scan_id = signed_in.post("/api/scanner/scans", json=body).json()["id"]
    again = signed_in.post("/api/scanner/scans", json=body)
    assert (again.status_code, "already" in again.json()["detail"]) == (409, True)

    url = f"/api/scanner/scans/{scan_id}"
    assert signed_in.put(url, json=body | {"alerts": True}).status_code == 204
    (scan,) = signed_in.get("/api/scanner/scans").json()
    assert (scan["name"], scan["alerts"], scan["matches"]) == ("Breakout", True, 0)
    assert scan["definition"] == body["definition"]
    assert signed_in.get(f"{url}/matches").json() == []

    broken = {"rules": {"type": "group", "match": "all", "items": []}}
    assert signed_in.put(url, json=body | {"definition": broken}).status_code == 422
    assert signed_in.delete(url).status_code == 204
    assert signed_in.delete(url).status_code == 404


def test_a_scan_can_be_requested(signed_in: TestClient) -> None:
    definition = signed_in.get("/api/scanner/catalog").json()["templates"][0]["definition"]
    body = {"kind": "try", "definition": definition}
    run = signed_in.post("/api/scanner/runs", json=body).json()
    shown = signed_in.get(f"/api/scanner/runs/{run['id']}").json()
    assert (shown["status"], shown["result"]) == ("waiting", None)
    ready = signed_in.get("/api/scanner/readiness").json()
    assert (ready["shares"] > 0, ready["with_history"]) == (True, 0)


def test_telegram_token_is_never_returned(signed_in: TestClient) -> None:
    empty = {"bot_name": None, "code": None, "connected": False}
    assert signed_in.get("/api/alerts/telegram").json() == empty
    response = signed_in.put("/api/alerts/telegram", json={"token": "nonsense"})
    assert response.status_code == 400
    assert signed_in.get("/api/alerts").json() == []
