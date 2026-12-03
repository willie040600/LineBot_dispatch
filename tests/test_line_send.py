"""LINE 發話統一出口（回覆、推播、總開關、紀錄）的測試（全為虛構資料）。"""
from __future__ import annotations

import httpx
from fastapi.testclient import TestClient

from app import clock, db, line_send, main
from app.line_send import Outgoing
from conftest import sent, set_setting


def _now_ms() -> int:
    return int(clock.now().timestamp() * 1000)


def _enable(monkeypatch, recipients: str = "") -> None:
    """打開發話總開關、給一個假 token；`recipients` 有值時一併設定提醒對象。"""
    set_setting("LINE發話", "開啟")
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "test-token")
    if recipients:
        set_setting("提醒對象ID", recipients)


def _outbox() -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM line_outbox ORDER BY id")


def _stub_post(monkeypatch, status: int, body: dict) -> list[dict]:
    """把 `_post` 換成固定回傳 `(status, body)` 的假函式，回傳收到的請求。"""
    requests: list[dict] = []

    def _post(path, payload=None, method="POST"):
        requests.append({"path": path, "payload": payload, "method": method})
        return status, body

    monkeypatch.setattr(line_send, "_post", _post)
    return requests


def test_muted_by_default_logs_only(isolated_db, monkeypatch):
    requests = sent(monkeypatch)
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "test-token")

    line_send.deliver([Outgoing("push", "hi", to="U1")])

    assert requests == []
    rows = _outbox()
    assert len(rows) == 1
    assert (rows[0]["kind"], rows[0]["target"], rows[0]["text"], rows[0]["status"]) == ("push", "U1", "hi", "muted")


def test_notify_expands_and_merges(isolated_db, monkeypatch):
    _enable(monkeypatch, recipients="U1,U2")
    requests = sent(monkeypatch)

    line_send.deliver([Outgoing("notify", "第一則"), Outgoing("notify", "第二則")])

    assert [(r["path"], r["payload"]["to"]) for r in requests] == [
        ("/v2/bot/message/push", "U1"),
        ("/v2/bot/message/push", "U2"),
    ]
    for request in requests:
        assert request["method"] == "POST"
        assert request["payload"]["messages"] == [{"type": "text", "text": "第一則\n\n第二則"}]
    rows = _outbox()
    assert [(r["kind"], r["target"], r["status"]) for r in rows] == [("push", "U1", "sent"), ("push", "U2", "sent")]


def test_push_to_same_target_merged_others_kept_apart(isolated_db, monkeypatch):
    _enable(monkeypatch, recipients="U1")
    requests = sent(monkeypatch)

    line_send.deliver([
        Outgoing("push", "給 U1 的", to="U1"),
        Outgoing("push", "給 U3 的", to="U3"),
        Outgoing("notify", "提醒"),
        Outgoing("reply", "回覆一", reply_token="rt-1"),
        Outgoing("reply", "回覆二", reply_token="rt-2"),
    ])

    by_path = [(r["path"], r["payload"].get("to") or r["payload"]["replyToken"], r["payload"]["messages"][0]["text"])
               for r in requests]
    # push 依第一次出現的順序；notify 展開後發給 U1 的和原本發給 U1 的合成一則；reply 一則一則送，不合併。
    assert by_path == [
        ("/v2/bot/message/push", "U1", "給 U1 的\n\n提醒"),
        ("/v2/bot/message/push", "U3", "給 U3 的"),
        ("/v2/bot/message/reply", "rt-1", "回覆一"),
        ("/v2/bot/message/reply", "rt-2", "回覆二"),
    ]
    assert [r["status"] for r in _outbox()] == ["sent"] * 4


def test_fresh_reply_is_sent_with_reply_token(isolated_db, monkeypatch):
    _enable(monkeypatch)
    requests = sent(monkeypatch)

    line_send.deliver([
        Outgoing("reply", "✅ 收到", reply_token="rt-9", event_ms=_now_ms() - 5_000),
        Outgoing("reply", "沒有事件時間也照送", reply_token="rt-10"),
    ])

    assert [r["payload"] for r in requests] == [
        {"replyToken": "rt-9", "messages": [{"type": "text", "text": "✅ 收到"}]},
        {"replyToken": "rt-10", "messages": [{"type": "text", "text": "沒有事件時間也照送"}]},
    ]
    rows = _outbox()
    assert [(r["kind"], r["status"]) for r in rows] == [("reply", "sent"), ("reply", "sent")]


def test_stale_reply_skipped(isolated_db, monkeypatch):
    _enable(monkeypatch)
    requests = sent(monkeypatch)

    stale_ms = _now_ms() - (line_send.REPLY_MAX_AGE_SECONDS + 10) * 1000
    line_send.deliver([Outgoing("reply", "太晚了", reply_token="rt-old", event_ms=stale_ms)])

    # 不送，也不會改成推播。
    assert requests == []
    rows = _outbox()
    assert len(rows) == 1
    assert (rows[0]["kind"], rows[0]["status"], rows[0]["text"]) == ("reply", "stale_skipped", "太晚了")


def test_reply_truncated_and_failure_logged(isolated_db, monkeypatch):
    _enable(monkeypatch)
    requests = sent(monkeypatch)

    line_send.deliver([Outgoing("reply", "長" * 5000, reply_token="rt-1", event_ms=_now_ms())])

    assert len(requests[0]["payload"]["messages"][0]["text"]) == 4900
    first = _outbox()[0]
    assert (first["status"], len(first["text"])) == ("sent", 4900)

    # LINE 回 400：狀態 failed，detail 記狀態碼和前 200 字。
    _stub_post(monkeypatch, 400, {"message": "壞" * 500})
    line_send.deliver([Outgoing("push", "再試一次", to="U1")])
    failed = _outbox()[-1]
    assert failed["status"] == "failed"
    assert failed["detail"].startswith("400 ")
    assert "壞" * 150 in failed["detail"]
    assert len(failed["detail"]) <= len("400 ") + 200


def test_no_token_is_not_configured(isolated_db, monkeypatch):
    set_setting("LINE發話", "開啟")
    requests = sent(monkeypatch)

    line_send.deliver([Outgoing("push", "hi", to="U1")])

    assert requests == []
    rows = _outbox()
    assert [r["status"] for r in rows] == ["not_configured"]
    assert "LINE_CHANNEL_ACCESS_TOKEN" in rows[0]["detail"]


def test_notify_without_recipients_is_logged_not_dropped(isolated_db, monkeypatch):
    _enable(monkeypatch)
    requests = sent(monkeypatch)

    line_send.deliver([Outgoing("notify", "沒人收"), Outgoing("notify", "也沒人收")])

    assert requests == []
    rows = _outbox()
    assert len(rows) == 1
    assert (rows[0]["kind"], rows[0]["target"], rows[0]["status"]) == ("notify", "", "not_configured")
    assert "提醒對象ID" in rows[0]["detail"]
    assert rows[0]["text"] == "沒人收\n\n也沒人收"


def test_malformed_messages_fail_without_sending(isolated_db, monkeypatch):
    _enable(monkeypatch)
    requests = sent(monkeypatch)

    line_send.deliver([Outgoing("push", "沒有對象"), Outgoing("reply", "沒有權杖"), Outgoing("shout", "亂填")])  # type: ignore[arg-type]

    assert requests == []
    assert [r["status"] for r in _outbox()] == ["failed", "failed", "failed"]


def test_post_exception_is_recorded_not_raised(isolated_db, monkeypatch):
    _enable(monkeypatch)

    def _boom(path, payload=None, method="POST"):
        raise RuntimeError("連不上")

    monkeypatch.setattr(line_send, "_post", _boom)

    line_send.deliver([Outgoing("push", "hi", to="U1"), Outgoing("push", "hi", to="U2")])

    rows = _outbox()
    assert [r["status"] for r in rows] == ["failed", "failed"]
    assert "連不上" in rows[0]["detail"]


def test_post_network_error_returns_status_zero_and_token_from_env(isolated_db, monkeypatch):
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "token-from-env")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/reply"):
            raise httpx.ConnectError("連不上")
        return httpx.Response(200, json={"groupName": "測試群"})

    real_client = httpx.Client
    monkeypatch.setattr(
        line_send.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )

    status, body = line_send._post("/v2/bot/message/reply", {"replyToken": "rt", "messages": []})
    assert status == 0
    assert "ConnectError" in body["error"]
    assert "token-from-env" not in str(body)

    status, body = line_send._post("/v2/bot/group/Cg/summary", None, "GET")
    assert (status, body) == (200, {"groupName": "測試群"})
    assert seen[-1].method == "GET"
    assert str(seen[-1].url) == "https://api.line.me/v2/bot/group/Cg/summary"
    assert seen[-1].headers["authorization"] == "Bearer token-from-env"

    # 網路錯誤走到 deliver 也不會丟出來，只記 failed。
    set_setting("LINE發話", "開啟")
    line_send.deliver([Outgoing("reply", "hi", reply_token="rt")])
    row = _outbox()[-1]
    assert row["status"] == "failed"
    assert "ConnectError" in row["detail"]


def test_group_and_member_name_lookup(isolated_db, monkeypatch):
    # 沒有 token：不打 API，直接回空字串。
    requests = sent(monkeypatch)
    assert line_send.group_name("Cg1") == ""
    assert line_send.member_name("Cg1", "U1") == ""
    assert requests == []

    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "test-token")
    requests = _stub_post(monkeypatch, 200, {"groupName": "測試-專車", "displayName": "測試阿明"})
    assert line_send.group_name("Cg1") == "測試-專車"
    assert line_send.member_name("Cg1", "U1") == "測試阿明"
    assert [(r["method"], r["path"]) for r in requests] == [
        ("GET", "/v2/bot/group/Cg1/summary"),
        ("GET", "/v2/bot/group/Cg1/member/U1"),
    ]

    # 發話總開關預設是關的，上面照樣查得到：查名稱只是讀取，不是發話。失敗或查無資料都回空字串。
    _stub_post(monkeypatch, 404, {"message": "not found"})
    assert line_send.group_name("Cg1") == ""
    assert line_send.member_name("Cg1", "U1") == ""
    _stub_post(monkeypatch, 200, {})
    assert line_send.group_name("Cg1") == ""


def test_name_lookup_failure_never_raises(isolated_db, monkeypatch):
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "test-token")

    def _boom(path, payload=None, method="POST"):
        raise RuntimeError("連不上")

    monkeypatch.setattr(line_send, "_post", _boom)
    assert line_send.group_name("Cg1") == ""
    assert line_send.member_name("Cg1", "U1") == ""


def test_list_outbox_newest_first_and_limited(isolated_db, monkeypatch):
    sent(monkeypatch)
    line_send.deliver([Outgoing("push", f"第{i}則", to=f"U{i}") for i in range(1, 6)])

    rows = line_send.list_outbox(3)
    assert [r["text"] for r in rows] == ["第5則", "第4則", "第3則"]
    assert set(rows[0]) >= {"id", "kind", "target", "text", "status", "detail", "created_at"}
    assert len(line_send.list_outbox()) == 5


def test_outbox_api(isolated_db, monkeypatch):
    sent(monkeypatch)
    line_send.deliver([Outgoing("push", "第一則", to="U1"), Outgoing("push", "第二則", to="U2")])

    with TestClient(main.app) as client:
        body = client.get("/api/line/outbox", params={"limit": 1}).json()
        assert [r["text"] for r in body["outbox"]] == ["第二則"]
        assert len(client.get("/api/line/outbox").json()["outbox"]) == 2
        assert client.get("/api/line/outbox", params={"limit": 0}).status_code == 422
