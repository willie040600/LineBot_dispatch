"""看板密碼（TAISONG_WEB_PASSWORD）：設了才擋，擋寫入和敏感的讀取，只看看板不用密碼（全為虛構資料）。"""
from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient

from app import db
from app import main as app_main

PASSWORD = "測試密碼-123"


def basic(password: str, user: str = "office") -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


@pytest.fixture()
def client(isolated_db, monkeypatch):
    monkeypatch.setenv("BONSAI_API_URL", "http://127.0.0.1:19999")
    with TestClient(app_main.app) as c:
        yield c


@pytest.fixture()
def locked(monkeypatch):
    monkeypatch.setenv("TAISONG_WEB_PASSWORD", PASSWORD)


def test_without_a_password_everything_stays_open(client):
    assert client.get("/api/settings").status_code == 200
    assert client.post("/api/orders", json={"customer": "虛構客戶"}).status_code == 201


def test_writes_need_the_password(client, locked):
    response = client.post("/api/orders", json={"customer": "虛構客戶"})

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"].startswith("Basic ")
    with db.reading() as conn:
        assert db.one(conn, "SELECT COUNT(*) AS n FROM orders")["n"] == 0  # 擋在路由前面，單沒有建


def test_the_right_password_lets_writes_through_with_any_user_name(client, locked):
    assert client.post("/api/orders", json={"customer": "虛構客戶"}, headers=basic(PASSWORD)).status_code == 201
    assert client.post("/api/orders", json={"customer": "虛構客戶"}, headers=basic(PASSWORD, user="")).status_code == 201


@pytest.mark.parametrize("headers", [
    basic("wrong"),
    basic(PASSWORD + " "),
    {"Authorization": "Bearer abc"},
    {"Authorization": "Basic !!!not-base64!!!"},
    {"Authorization": "Basic"},
])
def test_wrong_or_malformed_credentials_are_refused(client, locked, headers):
    assert client.post("/api/orders", json={"customer": "虛構客戶"}, headers=headers).status_code == 401


@pytest.mark.parametrize("method, path", [
    ("PATCH", "/api/orders/1"),
    ("PUT", "/api/settings"),
    ("DELETE", "/api/orders/1"),
])
def test_every_non_get_method_is_checked_before_the_route(client, locked, method, path):
    assert client.request(method, path, json={}).status_code == 401


@pytest.mark.parametrize("path", [
    "/api/line/inbox", "/api/line/outbox", "/api/settings", "/api/attachments/1", "/api/export/csv",
])
def test_sensitive_reads_need_the_password(client, locked, path):
    assert client.get(path).status_code == 401
    assert client.get(path, headers=basic(PASSWORD)).status_code != 401


@pytest.mark.parametrize("path", ["/", "/api/health", "/api/orders", "/api/unassigned"])
def test_looking_at_the_board_needs_no_password(client, locked, path):
    assert client.get(path).status_code == 200
