"""LINE 收件匣、防迴圈綁單、回覆提示與中繼站拉取測試（全為虛構資料）。"""
from __future__ import annotations

import json
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import ai_draft, db, line_ingest, line_relay, main, service

GROUP = "Cgroup-test-truck"
ORDER_TEXT = (
    "客戶：測試精密科技 Z\n"
    "測試甲倉 → 測試乙倉\n"
    "出車日：12/10 (週四) 26T大車\n"
    "1. 機台框架 6板 1,500kg\n"
    "2. 控制箱 4板 1,200kg\n"
    "總重：2,100kg"
)
# 不含 ORDER_WORDS 的一般訊息：專車群的叫車文字現在由機器人排 AI 讀單（狀態 auto），這種訊息才照舊進收件匣。
CHAT_TEXT = "明天上午有一趟測試甲倉到測試乙倉，麻煩安排"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("TAISONG_DB_PATH", str(tmp_path / "line.db"))
    monkeypatch.setenv("TAISONG_DEMO_MODE", "0")
    monkeypatch.setenv("TAISONG_BACKGROUND", "0")  # 不啟動 AI 工作佇列執行緒（這個檔案只測中繼站拉取）
    for name in ("LINE_RELAY_URL", "LINE_RELAY_KEY", "LINE_POLL_SECONDS", "LINE_CHANNEL_ACCESS_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ai_draft, "bonsai_health", lambda *a, **k: {"online": False})
    db.init_db()
    yield
    line_relay.stop()


@pytest.fixture()
def client():
    with TestClient(main.app) as c:
        yield c


@pytest.fixture()
def demo_client(monkeypatch):
    monkeypatch.setenv("TAISONG_DEMO_MODE", "1")
    with TestClient(main.app) as c:
        yield c


_ts = [1765000000000]


def text_event(eid: str, text: str, *, group: str = GROUP, msg_id: str = "", quoted: str = "",
               user: str = "Utest-user") -> dict:
    _ts[0] += 1000
    message = {"id": msg_id or f"m-{eid}", "type": "text", "text": text}
    if quoted:
        message["quotedMessageId"] = quoted
    return {
        "type": "message", "mode": "active", "timestamp": _ts[0], "webhookEventId": eid,
        "source": {"type": "group", "groupId": group, "userId": user}, "message": message,
    }


def set_role(group: str = GROUP, role: str = "專車") -> None:
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO line_groups (group_id, name, role, updated_at) VALUES (?, '測試群', ?, '2026-12-01T09:00:00+08:00') "
            "ON CONFLICT(group_id) DO UPDATE SET role = excluded.role",
            (group, role),
        )


def event_row(eid: str) -> dict:
    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM line_events WHERE event_id = ?", (eid,))
    assert row, eid
    return row


def make_order(**changes) -> dict:
    return service.create_order({
        "customer": "測試貨主甲", "origin": "測試甲倉", "destination": "測試乙倉",
        "ship_date": "2026-12-09", "fleet_type": "大車", "stated_weight": 100, "stated_pieces": 2,
        "business_date": "2026-12-01", **changes,
    })


def pending_ids() -> list[str]:
    return [e["event_id"] for e in line_ingest.list_inbox("pending")["events"]]


# ---------------------------------------------------------------- 群組角色與去重
def test_unknown_group_defaults_to_ignored_and_never_pollutes_inbox():
    result = line_ingest.ingest_line_events([text_event("e-unknown", ORDER_TEXT, group="Cnew-group")])
    assert result["inserted"] == 1 and result["ignored"] == 1 and result["pending"] == 0
    row = event_row("e-unknown")
    assert row["status"] == "ignored" and "未設定群組" in row["note"]
    inbox = line_ingest.list_inbox("pending")
    assert inbox["events"] == [] and inbox["pending_count"] == 0
    assert [(g["group_id"], g["role"]) for g in inbox["groups"]] == [("Cnew-group", "ignored")]


def test_active_group_text_enters_pending_and_duplicates_are_skipped(client):
    line_ingest.ingest_line_events([text_event("e-first", "hello", group=GROUP)])  # 先自動登記群組
    res = client.patch(f"/api/line/groups/{GROUP}", json={"name": "專車叫車群", "role": "專車"})
    assert res.status_code == 200 and res.json()["role"] == "專車"
    assert client.patch(f"/api/line/groups/{GROUP}", json={"role": "老闆"}).status_code == 422
    assert client.patch("/api/line/groups/Cmissing", json={"role": "專車"}).status_code == 404

    ev = text_event("e-order", CHAT_TEXT)
    first = line_ingest.ingest_line_events([ev])
    assert first["pending"] == 1 and first["processed_ids"] == ["e-order"]
    again = line_ingest.ingest_line_events([ev, {"event_id": "e-order", "received_at": "2026-12-01T01:00:00Z", "event": ev}])
    assert again["inserted"] == 0 and again["duplicates"] == 2
    assert again["processed_ids"] == ["e-order", "e-order"]  # 重複的也要確認，中繼站才會刪掉
    assert pending_ids() == ["e-order"]

    inbox = client.get("/api/line/inbox").json()
    assert inbox["pending_count"] == 1 and inbox["events"][0]["group_name"] == "專車叫車群"
    assert inbox["relay_status"]["configured"] is False
    assert client.get("/api/health").json()["pending_line_events"] == 1


def test_sticker_and_join_events_are_logged_but_not_pending():
    set_role()
    sticker = text_event("e-sticker", "")
    sticker["message"] = {"id": "m-sticker", "type": "sticker", "packageId": "1", "stickerId": "1"}
    join = {"type": "join", "timestamp": 1765000000500, "webhookEventId": "e-join",
            "source": {"type": "group", "groupId": "Cjoined"}}
    result = line_ingest.ingest_line_events([sticker, join])
    assert result["ignored"] == 2 and pending_ids() == []
    assert event_row("e-join")["msg_type"] == "other"
    assert "Cjoined" in {g["group_id"] for g in line_ingest.list_inbox()["groups"]}


def test_ignore_endpoint_removes_from_pending(client):
    set_role()
    line_ingest.ingest_line_events([text_event("e-ign", "明天有車嗎")])
    res = client.post("/api/line/events/e-ign/ignore", json={})
    assert res.status_code == 200 and res.json()["status"] == "ignored"
    assert pending_ids() == []
    assert client.post("/api/line/events/nope/ignore", json={}).status_code == 404


# ---------------------------------------------------------------- 防迴圈與回覆提示
def test_echo_of_board_message_is_filtered_and_bound():
    set_role()
    order = make_order()
    echo = text_event("e-echo", order["line_text"], msg_id="m-echo")
    result = line_ingest.ingest_line_events([echo])
    assert result["bound_order"] == 1 and result["pending"] == 0
    row = event_row("e-echo")
    assert row["status"] == "bound_order" and row["linked_order_id"] == order["id"]
    assert pending_ids() == []
    with db.reading() as conn:
        bound = db.one(conn, "SELECT * FROM order_line_messages WHERE message_id = 'm-echo'")
    assert bound["order_id"] == order["id"] and bound["bound_reason"] == "echo"
    latest = service.get_order_by_id(order["id"])
    assert latest["version"] == order["version"] and latest["status"] == order["status"]
    assert any(a["action"] == "line_echo_bound" for a in latest["audit_logs"])


def test_roster_with_many_order_numbers_is_filtered_without_binding():
    set_role()
    a, b = make_order(), make_order(customer="測試貨主乙")
    text = f"【17:12 大車總表】\n{a['order_no']} v1 車次1\n{b['order_no']} v1 車次1"
    line_ingest.ingest_line_events([text_event("e-roster", text)])
    row = event_row("e-roster")
    assert row["status"] == "bound_order" and row["linked_order_id"] is None
    assert pending_ids() == []


def test_reply_to_bound_message_raises_badge_without_touching_version(client):
    set_role("Ccustomer", "客戶")
    order = make_order()
    line_ingest.ingest_line_events([text_event("e-echo2", order["line_text"], group="Ccustomer", msg_id="m-echo2")])
    before = service.get_order_by_id(order["id"])

    reply = text_event("e-reply", "改明天 10:00 裝貨", group="Ccustomer", msg_id="m-reply", quoted="m-echo2")
    result = line_ingest.ingest_line_events([reply])
    assert result["reply_noted"] == 1 and pending_ids() == []
    after = service.get_order_by_id(order["id"])
    assert after["line_reply_unread"] == 1 and after["last_line_reply_at"]
    assert (after["version"], after["status"], after["updated_at"]) == (before["version"], before["status"], before["updated_at"])
    assert after["line_replies"][0]["raw_text"] == "改明天 10:00 裝貨"
    assert any("收到新的 LINE 回覆" in a["detail"] for a in after["audit_logs"])

    # 同事拿著回覆前讀到的版本改單，仍然成功（不會 409）。
    res = client.patch(f"/api/orders/{order['id']}", json={"version": before["version"], "note": "已電聯確認"})
    assert res.status_code == 200, res.text

    # 回覆的回覆也能追到同一張單。
    line_ingest.ingest_line_events([text_event("e-reply2", "好的", group="Ccustomer", quoted="m-reply")])
    assert service.get_order_by_id(order["id"])["line_reply_unread"] == 2

    cleared = client.post(f"/api/orders/{order['id']}/clear-line-replies", json={})
    assert cleared.status_code == 200
    assert cleared.json()["line_reply_unread"] == 0
    assert cleared.json()["version"] == res.json()["version"]
    assert client.post("/api/orders/99999/clear-line-replies", json={}).status_code == 404


def test_mentioning_order_number_without_version_is_treated_as_reply():
    set_role()
    order = make_order()
    line_ingest.ingest_line_events([text_event("e-mention", f"{order['order_no']} 可以改下午嗎？")])
    assert event_row("e-mention")["status"] == "reply_noted"
    assert service.get_order_by_id(order["id"])["line_reply_unread"] == 1


def test_board_refreshes_when_line_message_arrives(client):
    before = client.get("/api/sync/token").json()["token"]
    set_role()
    line_ingest.ingest_line_events([text_event("e-sync", "叫車")])
    after = client.get("/api/sync/token").json()
    assert after["token"] != before and after["pending_line_events"] == 1


# ---------------------------------------------------------------- 一鍵轉單
def test_one_click_convert_goes_through_guardrails_and_marks_event(client):
    set_role(role="客戶")  # 大車群非派車人的叫車文字改由機器人自動建單；客戶群的文字仍進收件匣一鍵轉單
    line_ingest.ingest_line_events([text_event("e-conv", ORDER_TEXT, msg_id="m-conv")])

    res = client.post("/api/line/events/e-conv/draft")
    assert res.status_code == 200, res.text
    body = res.json()
    draft = body["draft"]
    assert body["line_event_id"] == "e-conv"
    assert draft["source"] == "line_text" and draft["fleet_type"] == "大車"
    assert any(g["level"] == "red" for g in draft["guardrails"])  # 2,700 kg ≠ 2,100 kg

    fields = ("customer", "origin", "destination", "ship_date", "return_date", "date_text", "fleet_type",
              "stated_weight", "stated_pieces", "pallet_text", "note", "source", "source_text")
    payload = {k: draft.get(k) for k in fields}
    payload["items"] = draft["items"]
    payload["line_event_id"] = "e-conv"
    created = client.post("/api/orders", json=payload)
    assert created.status_code == 201, created.text
    order = created.json()
    assert order["status"] == "pending_verify" and order["unresolved_red_count"] >= 1

    row = event_row("e-conv")
    assert row["status"] == "converted" and row["linked_order_id"] == order["id"]
    assert pending_ids() == []
    with db.reading() as conn:
        assert db.one(conn, "SELECT order_id FROM order_line_messages WHERE message_id = 'm-conv'")["order_id"] == order["id"]

    # 同一則訊息不可再轉第二張單；失敗時整筆建單復原。
    count = len(service.list_orders())
    again = client.post("/api/orders", json=payload)
    assert again.status_code == 409 and again.json()["code"] == "LINE_EVENT_CONVERTED"
    assert len(service.list_orders()) == count
    assert client.post("/api/line/events/e-conv/draft").status_code == 409
    assert client.post("/api/line/events/e-conv/ignore", json={}).status_code == 409

    # 客戶之後回覆自己原本的叫車訊息 → 轉成的那張單亮提示。
    line_ingest.ingest_line_events([text_event("e-conv-reply", "數量改 8 板", quoted="m-conv")])
    assert service.get_order_by_id(order["id"])["line_reply_unread"] == 1


def test_mark_converted_endpoint_and_unknown_event(client):
    set_role()
    line_ingest.ingest_line_events([text_event("e-manual", "手動建單的叫車")])
    order = make_order()
    res = client.post("/api/line/events/e-manual/mark-converted", json={"order_id": order["id"]})
    assert res.status_code == 200 and res.json()["status"] == "converted"
    assert client.post("/api/line/events/e-missing/draft").status_code == 404
    bad = client.post("/api/orders", json={"customer": "x", "line_event_id": "e-missing"})
    assert bad.status_code == 404


# ---------------------------------------------------------------- 附件
def _image_event(eid: str) -> dict:
    ev = text_event(eid, "")
    ev["message"] = {"id": f"m-{eid}", "type": "image", "contentProvider": {"type": "line"}}
    return ev


def test_image_without_token_still_enters_inbox_with_note():
    set_role()
    line_ingest.ingest_line_events([_image_event("e-img")])
    row = event_row("e-img")
    assert row["status"] == "pending" and row["attachment_id"] is None and "未下載" in row["note"]
    draft = line_ingest.build_draft_from_event("e-img")
    assert draft["ai_status"] == "offline" and "attachment_id" not in draft["draft"]


def test_image_is_downloaded_outside_lock_and_size_limited(monkeypatch):
    set_role()
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "test-token")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.headers["authorization"] == "Bearer test-token"
        if request.url.path.endswith("/m-e-big/content"):
            return httpx.Response(200, content=b"x" * (line_ingest.MAX_MEDIA_BYTES + 1), headers={"content-type": "image/png"})
        return httpx.Response(200, content=b"\x89PNG fake", headers={"content-type": "image/png"})

    real_client = httpx.Client
    monkeypatch.setattr(line_ingest.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    line_ingest.ingest_line_events([_image_event("e-png"), _image_event("e-big")])
    assert [r.url.host for r in seen] == ["api-data.line.me", "api-data.line.me"]

    ok = event_row("e-png")
    assert ok["status"] == "pending" and ok["attachment_id"]
    assert service.get_attachment(ok["attachment_id"])["data"] == b"\x89PNG fake"
    draft = line_ingest.build_draft_from_event("e-png")["draft"]
    assert draft["attachment_id"] == ok["attachment_id"]

    big = event_row("e-big")
    assert big["status"] == "pending" and big["attachment_id"] is None and "10 MB" in big["note"]

    # 已綁單的回覆圖片不需要下載。
    seen.clear()
    order = make_order()
    line_ingest.ingest_line_events([text_event("e-echo-img", order["line_text"], msg_id="m-echo-img")])
    reply_img = _image_event("e-reply-img")
    reply_img["message"]["quotedMessageId"] = "m-echo-img"
    line_ingest.ingest_line_events([reply_img])
    assert seen == [] and event_row("e-reply-img")["status"] == "reply_noted"


# ---------------------------------------------------------------- 中繼站拉取
def _relay_transport(batches: list[list[dict]], acked: list[list[str]], *, key: str = "k"):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") != f"Bearer {key}":
            return httpx.Response(401, json={"error": "unauthorized"})
        if request.url.path == "/inbox/pull":
            assert request.url.params["limit"] == "20"
            items = batches.pop(0) if batches else []
            return httpx.Response(200, json={"events": items, "count": len(items)})
        if request.url.path == "/inbox/ack":
            ids = json.loads(request.content)["event_ids"]
            acked.append(ids)
            return httpx.Response(200, json={"acked": len(ids)})
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def test_puller_cycle_ingests_and_acks_exact_ids():
    set_role()
    e1, e2 = text_event("r-1", CHAT_TEXT), text_event("r-2", "第二則")
    wrap = lambda e: {"event_id": e["webhookEventId"], "received_at": "2026-12-01T01:00:00.000Z", "event": e}
    batches = [[wrap(e1), wrap(e2), {"event_id": "r-broken", "received_at": "x", "event": None}], [wrap(e1)]]
    acked: list[list[str]] = []
    puller = line_relay.RelayPuller("https://relay.example.test/", "k", 10, transport=_relay_transport(batches, acked))

    first = puller.poll_once()
    assert first["ok"] and first["pulled"] == 3 and first["acked"] == 3
    assert sorted(acked[0]) == ["r-1", "r-2", "r-broken"]
    assert sorted(pending_ids()) == ["r-1", "r-2"]

    # 上次確認沒送到、中繼站又給了一次 → 不重複建立，但仍確認刪除。
    second = puller.poll_once()
    assert second["ok"] and second["ingest"]["duplicates"] == 1 and acked[1] == ["r-1"]

    empty = puller.poll_once()
    assert empty["ok"] and empty["pulled"] == 0 and len(acked) == 2  # 沒東西就不送確認

    status = puller.status()
    assert status["online"] is True and status["total_pulled"] == 4 and status["last_pull_at"] and status["last_error"] == ""


def test_puller_degrades_gracefully_when_relay_unreachable_or_key_wrong():
    def boom(request):
        raise httpx.ConnectError("unreachable", request=request)

    down = line_relay.RelayPuller("https://relay.example.test", "k", 10, transport=httpx.MockTransport(boom))
    result = down.poll_once()
    assert result["ok"] is False and down.status()["online"] is False
    assert "無法連線中繼站" in down.status()["last_error"]

    wrong = line_relay.RelayPuller("https://relay.example.test", "bad", 10, transport=_relay_transport([], []))
    assert wrong.poll_once()["ok"] is False
    assert "金鑰不符" in wrong.status()["last_error"]


def test_puller_does_not_ack_when_ingest_fails(monkeypatch):
    acked: list[list[str]] = []
    batches = [[{"event_id": "f-1", "received_at": "2026-12-01T01:00:00Z", "event": text_event("f-1", "x")}]]
    puller = line_relay.RelayPuller("https://relay.example.test", "k", 10, transport=_relay_transport(batches, acked))

    def broken(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(line_ingest, "_store_event", broken)
    result = puller.poll_once()
    assert result["ok"] and result["ingest"]["failed_ids"] == ["f-1"] and acked == []


def _poison(monkeypatch, bad_id: str) -> None:
    """機器人規則處理 `bad_id` 這則事件時每次都丟 ValueError（模擬某條路徑有固定會出錯的 bug）。"""
    from app import bot_router

    real = bot_router.execute

    def execute(conn, n, decision, media, member_name):
        if n["event_id"] == bad_id:
            raise ValueError("固定會出錯的 bug")
        return real(conn, n, decision, media, member_name)

    monkeypatch.setattr(bot_router, "execute", execute)


def _outbox() -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM line_outbox ORDER BY id")


def test_poison_event_is_parked_after_five_failures_and_the_queue_moves_on(monkeypatch):
    """final review Important 3：一則事件每次處理都丟例外，失敗 5 次後不再跑機器人規則，
    改成記一列 pending 事件（請人工處理）、確認刪除、通知提醒對象一次，後面的事件照常處理。"""
    set_role(GROUP, "專車")
    with db.transaction() as conn:
        conn.execute("INSERT INTO settings (key, value, updated_at) VALUES ('提醒對象ID', 'Uboss-1', '2026-12-01')")
    _poison(monkeypatch, "p-1")
    batch = [text_event("p-1", "客戶：測試精密 提貨：測試甲倉"), text_event("ok-2", CHAT_TEXT)]

    for _ in range(4):
        result = line_ingest.ingest_line_events(batch, fetch_media=False)
        assert result["failed_ids"] == ["p-1"] and result["processed_ids"] == []

    result = line_ingest.ingest_line_events(batch, fetch_media=False)
    assert result["failed_ids"] == [] and result["processed_ids"] == ["p-1", "ok-2"]
    bad = event_row("p-1")
    assert bad["status"] == "pending" and bad["note"] == "處理失敗（ValueError），請人工處理"
    assert event_row("ok-2")["status"] == "pending"  # 後面那則照常進收件匣
    [push] = [m for m in _outbox() if m["kind"] == "push"]
    assert push["target"] == "Uboss-1" and "ValueError" in push["text"] and "收件匣" in push["text"]

    again = line_ingest.ingest_line_events(batch, fetch_media=False)  # 中繼站重送：已記錄，不再通知
    assert again["duplicates"] == 2 and len([m for m in _outbox() if m["kind"] == "push"]) == 1


def test_event_that_recovers_before_five_failures_is_processed_normally(monkeypatch):
    set_role(GROUP, "專車")
    calls = {"n": 0}
    real = line_ingest._store_event

    def flaky(n, media, **extra):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise RuntimeError("database is locked")
        return real(n, media, **extra)

    monkeypatch.setattr(line_ingest, "_store_event", flaky)
    batch = [text_event("f-1", CHAT_TEXT)]
    assert line_ingest.ingest_line_events(batch, fetch_media=False)["failed_ids"] == ["f-1"]
    assert line_ingest.ingest_line_events(batch, fetch_media=False)["failed_ids"] == ["f-1"]
    result = line_ingest.ingest_line_events(batch, fetch_media=False)
    assert result["processed_ids"] == ["f-1"] and event_row("f-1")["note"] != "處理失敗（RuntimeError），請人工處理"


def test_background_thread_starts_and_stops_cleanly():
    set_role()
    acked: list[list[str]] = []
    batches = [[{"event_id": "t-1", "received_at": "2026-12-01T01:00:00Z", "event": text_event("t-1", "背景收件")}]]
    puller = line_relay.RelayPuller("https://relay.example.test", "k", 60, transport=_relay_transport(batches, acked))
    puller.start()
    deadline = time.monotonic() + 5
    while not acked and time.monotonic() < deadline:
        time.sleep(0.02)
    puller.stop()
    assert acked == [["t-1"]] and pending_ids() == ["t-1"]
    assert not any(t.name == "line-relay-puller" and t.is_alive() for t in threading.enumerate())


def test_unconfigured_relay_starts_nothing(client):
    assert line_relay.start_from_env() is False
    health = client.get("/api/health").json()
    assert health["line_relay"]["configured"] is False and health["line_relay"]["online"] is False
    assert not any(t.name == "line-relay-puller" for t in threading.enumerate())


def test_configured_relay_runs_in_lifespan_and_reports_offline(monkeypatch):
    monkeypatch.setenv("LINE_RELAY_URL", "http://127.0.0.1:9")  # 不會有服務的連接埠
    monkeypatch.setenv("LINE_RELAY_KEY", "secret-key")
    with TestClient(main.app) as c:
        deadline = time.monotonic() + 5
        status = c.get("/api/health").json()["line_relay"]
        while not status["last_error"] and time.monotonic() < deadline:
            time.sleep(0.05)
            status = c.get("/api/health").json()["line_relay"]
        assert status["configured"] is True and status["online"] is False and status["last_error"]
        assert "secret-key" not in json.dumps(status)
    assert not any(t.name == "line-relay-puller" and t.is_alive() for t in threading.enumerate())


# ---------------------------------------------------------------- 示範模擬
def test_simulate_three_scenarios_in_demo_mode(demo_client):
    o1 = demo_client.get("/api/orders", params={"q": "1201-001"}).json()["orders"][0]

    r1 = demo_client.post("/api/line/simulate", json={"scenario": "new_order"})
    assert r1.status_code == 200, r1.text
    inbox = demo_client.get("/api/line/inbox").json()
    assert inbox["pending_count"] == 1
    draft = demo_client.post(f"/api/line/events/{inbox['events'][0]['event_id']}/draft").json()["draft"]
    assert any(g["level"] == "red" for g in draft["guardrails"])

    r2 = demo_client.post("/api/line/simulate", json={"scenario": "echo_loop"})
    assert r2.status_code == 200 and r2.json()["result"]["bound_order"] == 1
    assert demo_client.get("/api/line/inbox").json()["pending_count"] == 1

    r3 = demo_client.post("/api/line/simulate", json={"scenario": "reply_change"})
    assert r3.status_code == 200 and r3.json()["result"]["reply_noted"] == 1
    latest = demo_client.get(f"/api/orders/{o1['id']}").json()
    assert latest["line_reply_unread"] == 1
    assert (latest["version"], latest["status"]) == (o1["version"], o1["status"])
    assert demo_client.post("/api/line/simulate", json={"scenario": "nope"}).status_code == 422

    # 重設示範會一併清掉 LINE 收件紀錄。
    assert demo_client.post("/api/demo/reset").status_code == 200
    assert demo_client.get("/api/line/inbox?status=all").json()["events"] == []


def test_reply_scenario_alone_auto_posts_echo_first(demo_client):
    res = demo_client.post("/api/line/simulate", json={"scenario": "reply_change"})
    assert res.status_code == 200 and res.json()["result"]["reply_noted"] == 1
    statuses = {e["status"] for e in demo_client.get("/api/line/inbox?status=all").json()["events"]}
    assert statuses == {"bound_order", "reply_noted"}


def test_simulate_forbidden_when_demo_mode_off(client):
    res = client.post("/api/line/simulate", json={"scenario": "new_order"})
    assert res.status_code == 403 and res.json()["code"] == "DEMO_MODE_DISABLED"
    assert client.get("/api/line/inbox?status=all").json()["events"] == []
