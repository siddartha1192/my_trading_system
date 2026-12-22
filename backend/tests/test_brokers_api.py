"""The login cards of Zerodha and Kotak Neo."""

from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.test_api import sign_in
from trading.brokers import logins
from trading.core.audit import AuditLog


def test_logins(client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    assert client.get("/api/brokers").status_code == 401
    sign_in(client, db)
    assert [(row["broker"], row["app_id"]) for row in client.get("/api/brokers").json()] == [
        ("zerodha", None), ("kotak", None),
    ]  # fmt: skip
    assert client.post("/api/brokers/zerodha/login", json={}).status_code == 409

    app = {"api_key": "abcd1234abcd1234", "secret": "very-secret"}
    assert client.put("/api/brokers/zerodha/app", json=app).status_code == 204
    url = client.post("/api/brokers/zerodha/login", json={}).json()["url"]
    query = parse_qs(urlsplit(url).query)
    state = parse_qs(query["redirect_params"][0])["state"][0]
    # Another state than the one that was given out is refused, and uses the attempt up.
    reply = {"request_token": "token1234", "state": "x" * 32}
    assert client.post("/api/brokers/zerodha/login/complete", json=reply).status_code == 400
    reply["state"] = state
    assert client.post("/api/brokers/zerodha/login/complete", json=reply).status_code == 400

    app = {"client_code": "ABC12", "mobile": "+919876543210", "access_token": "very-secret"}
    assert client.put("/api/brokers/kotak/app", json=app | {"mobile": "12"}).status_code == 422
    assert client.put("/api/brokers/kotak/app", json=app).status_code == 204

    def refuse(*_: object) -> None:
        raise logins.LoginRejected("Kotak refused the login: Invalid TOTP")

    monkeypatch.setattr(logins, "login_kotak", refuse)
    said = client.post("/api/brokers/kotak/login", json={"code": "123456", "mpin": "654321"})
    assert (said.status_code, said.json()["detail"]) == (
        400, "Kotak refused the login: Invalid TOTP",
    )  # fmt: skip
    shown = client.get("/api/brokers").text
    assert "ABC12" in shown
    assert "secret" not in shown
    log = str([row.detail for row in db.scalars(select(AuditLog))])
    assert not any(word in log for word in ("very-secret", "654321", "123456"))
