"""對外 HTTPS 一律用作業系統的憑證清單驗證（防毒軟體攔截 HTTPS 時，certifi 會驗證失敗）。全為虛構資料，不連網。"""
from __future__ import annotations

import ssl

from app import http_tls


def test_system_ssl_context_verifies_certificates():
    ctx = http_tls.system_ssl_context()
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED  # 絕不能關閉憑證驗證
    assert ctx.check_hostname is True


def test_system_ssl_context_is_built_once():
    assert http_tls.system_ssl_context() is http_tls.system_ssl_context()


# ---------------------------------------------------------------- 每個對外 HTTPS 用戶端都要帶系統憑證
# 做法：把模組裡的 httpx.Client 換成「記下參數、再轉給真的 Client（接上假傳輸層）」的記錄器，
# 然後走一遍呼叫路徑，檢查 verify= 收到的就是系統 context（不是 False、也不是沒帶）。
import ast
from pathlib import Path

import httpx
import pytest

from app import line_format, line_ingest, line_relay, line_send

_REAL_CLIENT = httpx.Client


def _record_clients(monkeypatch, module, handler) -> list[dict]:
    calls: list[dict] = []

    def recorder(**kwargs):
        calls.append(kwargs)
        return _REAL_CLIENT(**{**kwargs, "transport": httpx.MockTransport(handler)})

    monkeypatch.setattr(module.httpx, "Client", recorder)
    return calls


def _assert_system_verify(calls: list[dict]) -> None:
    assert calls, "沒有建立任何 httpx.Client，呼叫路徑沒走到"
    for kwargs in calls:
        assert "verify" in kwargs, "httpx.Client 沒帶 verify=，會退回 certifi"
        assert kwargs["verify"] is not False
        assert kwargs["verify"] is http_tls.system_ssl_context()


def test_relay_pull_uses_system_ssl_context(isolated_db, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"events": [], "count": 0})

    calls = _record_clients(monkeypatch, line_relay, handler)
    puller = line_relay.RelayPuller("https://relay.example.test", "k", 10)

    assert puller.poll_once()["ok"] is True
    _assert_system_verify(calls)


def test_relay_pull_keeps_injected_transport_working_with_verify(isolated_db):
    """測試用的 transport 與 verify= 可以並存：不記錄器，直接用真的 httpx.Client。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"events": [], "count": 0})

    puller = line_relay.RelayPuller("https://relay.example.test", "k", 10, transport=httpx.MockTransport(handler))
    assert puller.poll_once()["ok"] is True


def test_line_send_post_uses_system_ssl_context(isolated_db, monkeypatch):
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "test-token")
    calls = _record_clients(monkeypatch, line_send, lambda request: httpx.Response(200, json={"ok": True}))

    status, _body = line_send._post("/v2/bot/message/push", {"to": "U1", "messages": []})

    assert status == 200
    _assert_system_verify(calls)


def test_line_media_download_uses_system_ssl_context(isolated_db, monkeypatch):
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "test-token")
    png = httpx.Response(200, content=b"\x89PNG fake", headers={"content-type": "image/png"})
    calls = _record_clients(monkeypatch, line_ingest, lambda request: png)

    media = line_ingest._download_media({"message_id": "m-1", "file_name": ""})

    assert media["mime"] == "image/png"
    _assert_system_verify(calls)


def test_line_format_one_way_push_uses_system_ssl_context(monkeypatch):
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "test-token")
    monkeypatch.setenv("LINE_DEFAULT_TO", "Cgroup-test")
    calls = _record_clients(monkeypatch, line_format, lambda request: httpx.Response(200, json={}))

    assert line_format.dispatch_one_way_push("測試提醒", dry_run=False)[0] == "sent"
    _assert_system_verify(calls)


def test_app_never_disables_certificate_verification():
    """守門：app/ 底下任何呼叫都不能帶 verify=False（或 verify=0）；用語法樹找，不會被註解或說明文字誤判。"""
    app_dir = Path(__file__).resolve().parent.parent / "app"
    offenders = []
    for path in sorted(app_dir.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "verify" and isinstance(kw.value, ast.Constant) and not kw.value.value:
                        offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == []
