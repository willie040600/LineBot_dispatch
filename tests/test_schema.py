"""合併所需的新資料表與欄位，以及 conftest 共用輔助的基本行為（全為虛構資料）。"""
from __future__ import annotations

import sqlite3

import pytest

from app import ai_draft, db

NEW_TABLE_COLUMNS = {
    "settings": {"key", "value", "updated_at"},
    "drivers": {
        "id", "name", "aliases", "line_user_id", "fleet", "area", "last_empty_at",
        "last_report_text", "active", "created_at", "updated_at",
    },
    "ai_jobs": {
        "id", "event_id", "type", "group_role", "message_id", "user_id", "text", "order_ids",
        "status", "attempts", "result_note", "error", "created_at", "started_at", "finished_at",
    },
    "line_outbox": {"id", "kind", "target", "text", "status", "detail", "created_at"},
    "ai_reviews": {
        "id", "kind", "order_id", "trip_id", "changed_fields", "after_dispatch", "actor", "created_at",
    },
    "daily_summaries": {"date", "total", "big", "small", "unassigned", "by_driver", "created_at"},
    "scheduler_runs": {"name", "last_run_date"},
}

NEW_ORDER_COLUMNS = {
    "pickup_time", "delivery_date", "delivery_time", "quantity_text", "urgent", "missing_fields",
    "source_group_role", "source_message_id", "source_user_id", "created_by", "ai_original_json", "ai_last_read_json",
    "dispatched_unverified", "red_dispatch_notified",
}

NEW_TRIP_COLUMNS = {"assigned_by", "dispatch_message_id", "reassigned_via_line", "completed_at"}


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _order_values(seq: int, **changes) -> dict:
    return {
        "order_no": f"#1203-{seq:03d}", "business_date": "2026-12-03", "seq": seq,
        "created_at": "2026-12-03T09:00:00+08:00", "updated_at": "2026-12-03T09:00:00+08:00",
        **changes,
    }


def test_new_tables_and_columns_exist(isolated_db):
    with db.reading() as conn:
        tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert set(NEW_TABLE_COLUMNS) <= tables
        for table, expected in NEW_TABLE_COLUMNS.items():
            assert _columns(conn, table) == expected, table
        assert NEW_ORDER_COLUMNS <= _columns(conn, "orders")
        assert NEW_TRIP_COLUMNS <= _columns(conn, "trips")
        indexes = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        assert {"idx_orders_source_msg", "idx_ai_jobs_status"} <= indexes

    with db.transaction() as conn:
        order_id = db.insert(conn, "orders", _order_values(1, status="cancelled"))
        db.insert(conn, "line_groups", {
            "group_id": "Cgroup-asus", "name": "測試華碩群", "role": "華碩",
            "updated_at": "2026-12-03T09:00:00+08:00",
        })
        db.insert(conn, "line_events", {
            "event_id": "evt-auto", "status": "auto",
            "received_at": "2026-12-03T09:00:00+08:00", "created_at": "2026-12-03T09:00:00+08:00",
        })
    with db.reading() as conn:
        order = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
    assert order["status"] == "cancelled"
    assert order["pickup_time"] == ""
    assert order["delivery_date"] is None
    assert order["urgent"] == 0
    assert order["created_by"] == "manual"
    assert order["ai_original_json"] == ""
    assert order["dispatched_unverified"] == 0


def test_existing_database_gets_the_change_baseline_from_the_ai_original(isolated_db):
    """final review Important 2：舊資料庫補 `ai_last_read_json`，AI 建的單從 `ai_original_json` 帶過來，其他單留空。"""
    path = db.db_path()
    path.unlink()
    with sqlite3.connect(path) as conn:
        conn.executescript("\n".join(line for line in db.SCHEMA.splitlines() if "ai_last_read_json" not in line))
        conn.execute("INSERT INTO orders (order_no, business_date, seq, created_at, updated_at, created_by, ai_original_json) "
                     "VALUES ('#1203-001', '2026-12-03', 1, '', '', 'ai', '{\"destination\": \"測試乙倉\"}')")
        conn.execute("INSERT INTO orders (order_no, business_date, seq, created_at, updated_at) "
                     "VALUES ('#1203-002', '2026-12-03', 2, '', '')")
    db.init_db()
    db.init_db()  # 重跑不會出錯
    with db.reading() as conn:
        rows = [r["ai_last_read_json"] for r in conn.execute("SELECT ai_last_read_json FROM orders ORDER BY seq")]
    assert rows == ['{"destination": "測試乙倉"}', ""]


def test_trip_defaults_for_line_dispatch(isolated_db):
    with db.transaction() as conn:
        order_id = db.insert(conn, "orders", _order_values(2))
        trip_id = db.insert(conn, "trips", {
            "order_id": order_id, "seq": 1,
            "created_at": "2026-12-03T09:00:00+08:00", "updated_at": "2026-12-03T09:00:00+08:00",
        })
    with db.reading() as conn:
        trip = db.one(conn, "SELECT * FROM trips WHERE id = ?", (trip_id,))
    assert trip["assigned_by"] == "board"
    assert trip["dispatch_message_id"] == ""
    assert trip["reassigned_via_line"] == 0
    assert trip["completed_at"] is None


def test_ai_jobs_are_unique_per_event_and_type(isolated_db):
    job = {"event_id": "evt-1", "type": "order", "text": "測試訊息", "created_at": "2026-12-03T09:00:00+08:00"}
    with db.transaction() as conn:
        db.insert(conn, "ai_jobs", job)
        db.insert(conn, "ai_jobs", {**job, "type": "dispatch"})
    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction() as conn:
            db.insert(conn, "ai_jobs", job)
    with db.reading() as conn:
        rows = db.rows(conn, "SELECT type, status, attempts, order_ids FROM ai_jobs ORDER BY id")
    assert rows == [
        {"type": "order", "status": "pending", "attempts": 0, "order_ids": ""},
        {"type": "dispatch", "status": "pending", "attempts": 0, "order_ids": ""},
    ]


def test_new_table_checks_reject_unknown_values(isolated_db):
    bad_rows = [
        ("ai_jobs", {"event_id": "e", "type": "bogus", "text": "t", "created_at": "x"}),
        ("line_outbox", {"kind": "k", "text": "t", "status": "bogus", "created_at": "x"}),
        ("ai_reviews", {"kind": "bogus", "created_at": "x"}),
    ]
    for table, values in bad_rows:
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            with db.transaction() as conn:
                db.insert(conn, table, values)


def test_conftest_event_helpers_build_line_payloads():
    from conftest import direct_event, file_event, text_event

    text = text_event("e1", "你好", quoted="m-quoted")
    assert text["webhookEventId"] == "e1"
    assert text["source"] == {"type": "group", "groupId": "Cgroup-test", "userId": "Utest-user"}
    assert text["message"] == {
        "id": "m-e1", "type": "text", "text": "你好", "quotedMessageId": "m-quoted",
    }
    assert text["replyToken"] == "rt-e1"

    later = text_event("e2", "再一則", group="Cgroup-other", user="Uother", msg_id="m-custom", ts_ms=1765000000000)
    assert later["timestamp"] == 1765000000000
    assert later["source"]["groupId"] == "Cgroup-other" and later["source"]["userId"] == "Uother"
    assert later["message"]["id"] == "m-custom" and "quotedMessageId" not in later["message"]
    assert text_event("e3", "x")["timestamp"] < text_event("e4", "x")["timestamp"]

    attachment = file_event("e5", "測試訂單.xlsx")
    assert attachment["message"] == {"id": "m-e5", "type": "file", "fileName": "測試訂單.xlsx", "fileSize": 1234}
    assert attachment["source"]["groupId"] == "Cgroup-test"
    assert attachment["replyToken"] == "rt-e5"

    direct = direct_event("e6", "私訊", "Udriver-1")
    assert direct["source"] == {"type": "user", "userId": "Udriver-1"}
    assert direct["message"]["text"] == "私訊"
    assert direct["replyToken"] == "rt-e6"


def test_conftest_set_role_and_set_setting_write_tables(isolated_db):
    from conftest import set_role, set_setting

    set_role("Cgroup-test", "專車")
    set_role("Cgroup-test", "華碩")
    set_setting("line_muted", "1")
    set_setting("line_muted", "0")
    with db.reading() as conn:
        groups = db.rows(conn, "SELECT group_id, role FROM line_groups")
        settings = db.rows(conn, "SELECT key, value, updated_at FROM settings")
    assert groups == [{"group_id": "Cgroup-test", "role": "華碩"}]
    assert len(settings) == 1 and settings[0]["key"] == "line_muted" and settings[0]["value"] == "0"
    assert settings[0]["updated_at"]


def test_conftest_fake_ai_replays_in_order_and_records_calls(monkeypatch):
    from conftest import fake_ai

    calls = fake_ai(monkeypatch, [{"orders": []}, RuntimeError("模型壞了")])
    assert ai_draft.chat_json("系統", "使用者", {"type": "object"}) == {"orders": []}
    with pytest.raises(RuntimeError, match="模型壞了"):
        ai_draft.chat_json("系統2", "使用者2", {"type": "array"})
    with pytest.raises(AssertionError):
        ai_draft.chat_json("多的一次", "x", {})
    assert calls == [("系統", "使用者", {"type": "object"}), ("系統2", "使用者2", {"type": "array"}), ("多的一次", "x", {})]


def test_conftest_sent_records_line_posts(monkeypatch):
    from app import line_send
    from conftest import sent

    # 先換成「一呼叫就失敗」的版本，確認 sent() 真的把 line_send._post 換掉了。
    monkeypatch.setattr(line_send, "_post", lambda *a, **k: pytest.fail("真的送出了 LINE 請求"))
    requests = sent(monkeypatch)
    assert requests == []
    assert line_send._post("/v2/bot/message/push", {"to": "Cgroup-test"}) == (200, {})
    assert line_send._post("/v2/bot/message/reply", {"replyToken": "rt-1"}, method="PUT") == (200, {})
    assert requests == [
        {"path": "/v2/bot/message/push", "payload": {"to": "Cgroup-test"}, "method": "POST"},
        {"path": "/v2/bot/message/reply", "payload": {"replyToken": "rt-1"}, "method": "PUT"},
    ]
