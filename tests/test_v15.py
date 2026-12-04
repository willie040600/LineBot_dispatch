"""v1.5 收單、總表、照片、同步與換車安全回歸測試（全為虛構資料）。"""
from __future__ import annotations

import asyncio
import base64
import sqlite3
import threading
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import ai_draft, clock, db, line_format, main, parsers, seed, service

DAY = "2026-12-09"
CLEAN = {"customer": "測試貨主甲", "origin": "測試甲倉", "destination": "測試乙倉",
         "ship_date": DAY, "fleet_type": "大車", "stated_weight": 100, "stated_pieces": 2}


@pytest.fixture()
def empty_db(tmp_path, monkeypatch):
    monkeypatch.setenv("TAISONG_DB_PATH", str(tmp_path / "v15.db"))
    monkeypatch.setenv("TAISONG_DEMO_MODE", "0")
    monkeypatch.setenv("TAISONG_BACKGROUND", "0")  # 不啟動 AI 工作佇列執行緒
    monkeypatch.setattr(ai_draft, "bonsai_health", lambda: {"online": False})
    db.init_db()


@pytest.fixture()
def client(empty_db):
    with TestClient(main.app) as c:
        yield c


def create(**changes):
    return service.create_order({**CLEAN, **changes})


def verified(**changes):
    order = create(**changes)
    return service.verify_order(order["id"], order["version"])


def roster(client, fleet="大車", day=DAY):
    response = client.get("/api/rosters/preview", params={"ship_date": day, "fleet": fleet})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("changes", [
    {}, {"verified": True, "unresolved_red_count": 1, "status": "changed_notify"},
    {"verified": True, "status": "pending_verify"},
])
def test_line_intake_never_releases_candidates(changes):
    order = {**CLEAN, "order_no": "#1209-001", "version": 2, "verified": False,
             "status": "ready_dispatch", "unresolved_red_count": 0,
             "trips": [{"driver": "候選甲", "standby_driver": "候選乙", "status": "dispatched"}],
             **changes}
    text = line_format.format_line_message(order)
    assert text.startswith("【已收單・待核對・尚未派車】")
    assert "候選甲" not in text and "候選乙" not in text and "+1" not in text
    assert text.endswith("※ 本訊息僅確認收單，尚未安排車輛，請勿據此出車。")
    reminder = line_format.build_reminder_message(order, "測試補充")
    assert reminder.startswith("【已收單・待核對・尚未派車】")
    assert reminder.endswith("請勿據此出車。")


def test_line_lists_reds_and_verified_intake(client):
    red = create(stated_weight=-1)
    assert "總重不合理" in red["line_text"]
    assert "待核對事項" in red["line_text"]
    order = verified()
    order = service.add_trip(order["id"], {"driver": "候選甲", "status": "pending"})
    assert order["line_text"].startswith("【已收單・已核對・尚未派車】")
    assert "候選甲" not in order["line_text"] and "+1" not in order["line_text"]


@pytest.mark.parametrize("status", ["dispatched", "acked", "in_transit", "completed"])
def test_official_line_requires_dispatched_trip(client, status):
    order = verified()
    order = service.add_trip(order["id"], {"driver": "測試甲司機", "status": status})
    order = service.add_trip(order["id"], {"driver": "候選乙", "status": "pending"})
    assert order["line_text"].startswith("【台崧派單】")
    assert "測試甲司機" in order["line_text"] and "候選乙" not in order["line_text"]
    assert "+1 / 收到" in order["line_text"]
    assert line_format.build_reminder_message(order).startswith("【台崧派單】")
    assert line_format.build_reminder_message({**order, "status": "changed_notify"}).startswith("【台崧異動通知】")


def test_production_lifespan_keeps_every_table_empty(client):
    assert client.get("/api/health").json()["demo_mode"] is False
    assert client.get("/api/orders").json()["count"] == 0
    assert seed.ensure_seeded() is False
    assert client.post("/api/demo/reset").status_code == 403
    assert client.get("/api/demo/sample-xlsx").status_code == 403
    with db.reading() as conn:
        for table in ("orders", "trips", "order_items", "attachments", "audit_logs", "push_logs", "snapshots"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_default_demo_mode_still_seeds(empty_db, monkeypatch):
    monkeypatch.delenv("TAISONG_DEMO_MODE")
    with TestClient(main.app) as client:
        assert client.get("/api/health").json()["demo_mode"] is True
        assert client.get("/api/orders").json()["count"] == 5


def test_existing_database_migrates_executing_fleet_once(empty_db):
    # 用舊 schema 建立含真實車次的資料庫，確認重跑初始化不會改掉已指定的執行車隊。
    path = db.db_path()
    path.unlink()
    with sqlite3.connect(path) as conn:
        conn.executescript("\n".join(line for line in db.SCHEMA.splitlines() if "executing_fleet" not in line))
        conn.execute("INSERT INTO orders (id, order_no, business_date, seq, created_at, updated_at) VALUES (1, '#1209-001', ?, 1, '', '')", (DAY,))
        for seq, fleet in enumerate(("大車", "小車", "跨隊支援"), 1):
            conn.execute("INSERT INTO trips (order_id, seq, fleet_type, created_at, updated_at) VALUES (1, ?, ?, '', '')", (seq, fleet))
    db.init_db()
    with db.transaction() as conn:
        assert [r[0] for r in conn.execute("SELECT executing_fleet FROM trips ORDER BY seq")] == ["大車", "小車", ""]
        conn.execute("UPDATE trips SET executing_fleet = '小車' WHERE seq = 1")
    db.init_db()
    with db.reading() as conn:
        assert conn.execute("SELECT executing_fleet FROM trips WHERE seq = 1").fetchone()[0] == "小車"
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_roster_cross_fleet_counts_same_driver_multiple_trips_and_returns(client):
    order = verified()
    order = service.add_trip(order["id"], {"driver": "測試甲司機", "fleet_type": "大車", "executing_fleet": "小車", "load_note": "第一批 1板／50公斤"})
    first_id = order["trips"][0]["id"]
    order = service.add_trip(order["id"], {"driver": "測試甲司機", "fleet_type": "小車", "executing_fleet": "小車", "load_note": "第二批 1板／50公斤"})
    order = service.add_trip(order["id"], {"leg_type": "return", "trip_date": "2026-12-10", "executing_fleet": "大車"})
    large, small = roster(client), roster(client, "小車")
    assert large["counts"] == {"execution_trips": 0, "drivers": 0, "support_references": 2, "pending": 0, "future_returns": 1}
    assert small["counts"] == {"execution_trips": 2, "drivers": 1, "support_references": 0, "pending": 0, "future_returns": 1}
    group = small["execution_groups"][0]
    assert group["driver"] == "測試甲司機" and len(group["trips"]) == 2
    assert group["trips"][0]["trip_id"] == first_id
    assert all(t["support_other_fleet"] for t in group["trips"])
    assert "由小車執行，勿重複派車" in large["roster_text"]
    assert "[支援他隊]" in small["roster_text"]
    for text in (large["roster_text"], small["roster_text"]):
        assert "本隊執行車次" in text and "他隊支援參照列" in text
        assert "尚未可出車" in text and "2026-12-10" in text
        assert f"{order['order_no']} v{order['version']}" in text
        assert "測試甲倉 → 測試乙倉" in text and "第一批 1板／50公斤" in text
    # 回程當天只列該趟，不能再把前一天的去程算入。
    tomorrow = roster(client, day="2026-12-10")
    assert tomorrow["counts"]["execution_trips"] == 0
    assert [r["trip_id"] for r in tomorrow["pending"]] == [order["trips"][-1]["id"]]


def test_roster_pending_red_locked_and_unassigned(client):
    unverified = create()
    red = create(stated_weight=-1)
    pending = verified()
    service.add_trip(pending["id"], {})
    locked = verified()
    locked = service.add_trip(locked["id"], {"driver": "測試甲司機"})
    service.initiate_handoff(locked["trips"][0]["id"], "測試乙司機")
    result = roster(client)
    assert result["counts"]["execution_trips"] == 0
    assert result["counts"]["pending"] == 4
    assert {r["order_id"] for r in result["pending"]} == {unverified["id"], red["id"], pending["id"], locked["id"]}
    assert "總重不合理" in result["roster_text"]
    assert "換車待原司機確認取消" in result["roster_text"]
    assert "測試乙司機" not in result["roster_text"]


def test_trip_executing_fleet_api_and_validation(client):
    order = verified(fleet_type="小車")
    response = client.post(f"/api/orders/{order['id']}/trips", json={"fleet_type": "小車"})
    assert response.status_code == 201
    trip = response.json()["trips"][0]
    assert trip["executing_fleet"] == "小車"
    response = client.patch(f"/api/trips/{trip['id']}", json={"executing_fleet": "大車"})
    assert response.json()["trips"][0]["executing_fleet"] == "大車"
    assert client.patch(f"/api/trips/{trip['id']}", json={"executing_fleet": "未知"}).status_code == 422
    for params in ({"ship_date": "2026-02-30", "fleet": "大車"}, {"ship_date": DAY, "fleet": "全部"}):
        assert client.get("/api/rosters/preview", params=params).status_code == 422


def test_attachment_upload_fetch_and_missing(client):
    raw = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl6WQAAAABJRU5ErkJggg==")
    uploaded = client.post("/api/intake/parse-image", files={"file": ("測試貨照.png", raw, "image/png")}, data={"use_ai": "false"})
    assert uploaded.status_code == 200
    attachment_id = uploaded.json()["draft"]["attachment_id"]
    order = create(attachment_id=attachment_id)
    assert order["attachment_id"] == attachment_id
    response = client.get(f"/api/attachments/{attachment_id}")
    assert response.content == raw and response.headers["content-type"] == "image/png"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert client.get(f"/api/attachments/{attachment_id}?download=true").headers["content-disposition"].startswith("attachment;")
    assert client.get("/api/attachments/999999").status_code == 404


def test_items_and_total_pieces_can_resolve_import_reds(client):
    order = create(items=[{"name": "測試貨物", "quantity": 3, "unit": "板", "weight_kg": 200, "pallet_text": "4板"}])
    assert order["unresolved_red_count"] == 3
    response = client.patch(f"/api/orders/{order['id']}", json={"version": order["version"], "stated_pieces": 3,
        "items": [{"name": "修正貨物", "quantity": 3, "unit": "板", "weight_kg": 100, "pallet_text": "3板"}]})
    assert response.status_code == 200
    corrected = response.json()
    assert corrected["unresolved_red_count"] == 0
    assert corrected["items"][0]["name"] == "修正貨物"
    assert corrected["stated_pieces"] == 3
    assert client.post(f"/api/orders/{order['id']}/verify", json={"version": corrected["version"]}).status_code == 200


def test_sync_token_stable_reads_and_changes_with_same_second_writes(client):
    first = client.get("/api/sync/token").json()
    assert first["token"] == "0:" and first["now"]
    assert client.get("/api/sync/token").json()["token"] == first["token"]
    with clock.at("2026-12-09T12:00:00"):
        order = create()
        a = client.get("/api/sync/token").json()["token"]
        service.update_order(order["id"], {"version": order["version"], "note": "測試異動"})
        b = client.get("/api/sync/token").json()["token"]
    assert a != b and a.split(":", 1)[1] == b.split(":", 1)[1]
    assert client.get("/api/sync/token").json()["token"] == b


def test_manual_push_respects_the_line_talk_switch(client, monkeypatch):
    """final review Minor 15：看板手動推播也看「LINE發話」總開關（spec 5.10「所有回覆和推播」）：關閉時只留預覽紀錄、不送出。"""
    order = verified()
    called, real = [], line_format.dispatch_one_way_push

    def spy(message, dry_run):
        called.append(dry_run)
        return real(message, dry_run)

    monkeypatch.setattr(line_format, "dispatch_one_way_push", spy)
    response = client.post("/api/push/remind", json={"order_id": order["id"], "dry_run": False})
    assert response.status_code == 201
    log = response.json()
    assert called == [True] and log["status"] == "preview" and log["dry_run"] == 1
    assert "LINE發話" in log["detail"]


def _talk_on() -> None:
    with db.transaction() as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('LINE發話', '開啟', '2026-12-01')")


def test_push_releases_database_before_outbound_call(client, monkeypatch):
    _talk_on()
    order = verified()
    def push(message, dry_run):
        assert order["order_no"] in message and dry_run is False
        # 模擬網路等待期間另一名內勤以另一條連線寫入；若仍持寫鎖會立即失敗。
        with sqlite3.connect(db.db_path(), timeout=0.1) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE orders SET note = '等待發送時仍可改單', version = version + 1 WHERE id = ?", (order["id"],))
        return "sent", "測試發送完成"
    monkeypatch.setattr(line_format, "dispatch_one_way_push", push)
    response = client.post("/api/push/remind", json={"order_id": order["id"], "dry_run": False})
    assert response.status_code == 201
    assert response.json()["version"] == order["version"]  # 留存實際發送版本
    latest = service.get_order_by_id(order["id"])
    assert latest["version"] == order["version"] + 1
    assert latest["audit_logs"][0]["action"] == "line_push_logged"


@pytest.mark.parametrize("kind", ["text", "excel", "image"])
def test_slow_parsers_leave_event_loop_responsive(empty_db, monkeypatch, kind):
    started, release = threading.Event(), threading.Event()
    parser_thread = []
    def slow_parser(*args, **kwargs):
        parser_thread.append(threading.get_ident())
        started.set()
        assert release.wait(3), "測試未能釋放解析工作"
        return {"items": []} if kind == "excel" else {"draft": {"items": []}, "ai_status": "offline"}
    target, name = {"text": (ai_draft, "parse_text_with_optional_ai"),
                    "image": (ai_draft, "parse_image_with_optional_ai"),
                    "excel": (parsers, "parse_excel_bytes")}[kind]
    monkeypatch.setattr(target, name, slow_parser)
    async def exercise():
        loop_thread = threading.get_ident()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as c:
            kwargs = {"json": {"text": "測試文字"}} if kind == "text" else {"files": {"file": ("test.xlsx" if kind == "excel" else "test.png", b"test")}}
            task = asyncio.create_task(c.post(f"/api/intake/parse-{kind}", **kwargs))
            try:
                async def wait_started():
                    while not started.is_set():
                        await asyncio.sleep(0.01)
                await asyncio.wait_for(wait_started(), 1)
                assert parser_thread == [parser_thread[0]] and parser_thread[0] != loop_thread
                assert (await asyncio.wait_for(c.get("/api/sync/token"), 1)).status_code == 200
                assert not task.done()
            finally:
                release.set()
                result = await task
            assert result.status_code == 200
    asyncio.run(exercise())


def test_red_cancel_ack_records_release_but_never_dispatches_standby(client):
    order = verified()
    order = service.add_trip(order["id"], {"driver": "測試甲司機"})
    trip_id = order["trips"][0]["id"]
    order = service.initiate_handoff(trip_id, "測試乙司機")
    order = service.update_order(order["id"], {"version": order["version"], "stated_weight": -1})
    response = client.post(f"/api/trips/{trip_id}/handoff/confirm-cancel-ack", json={"version": order["version"],
        "expected_previous_driver": "測試甲司機", "expected_standby_driver": "測試乙司機"})
    assert response.status_code == 200
    released = response.json()
    trip = released["trips"][0]
    assert (trip["previous_driver"], trip["driver"], trip["standby_driver"]) == ("測試甲司機", "", "測試乙司機")
    assert trip["status"] == "pending" and trip["handoff_status"] == "released"
    assert trip["cancel_ack_at"] and trip["dispatched_at"] is None and trip["acked_at"] is None
    assert released["status"] == "pending_verify"
    assert roster(client)["counts"]["execution_trips"] == 0
    assert client.patch(f"/api/trips/{trip_id}", json={"driver": "測試乙司機"}).status_code == 409
    assert client.post(f"/api/orders/{order['id']}/trips", json={"driver": "測試乙司機"}).status_code == 409
    # 修正、核對都不會自行派出待命司機；內勤必須另行按派車。
    fixed = service.update_order(order["id"], {"version": released["version"], "stated_weight": 100})
    ready = service.verify_order(order["id"], fixed["version"])
    assert ready["trips"][0]["driver"] == ""
    assigned = client.patch(f"/api/trips/{trip_id}", json={"driver": "測試乙司機", "version": ready["version"]}).json()["trips"][0]
    assert assigned["driver"] == "測試乙司機" and assigned["status"] == "dispatched"
    assert assigned["standby_driver"] == ""


def test_v15_local_ai_toggle_endpoints_handle_missing_assets_cleanly(client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    # 這台電腦可能真的裝了 Bonsai：把三個路徑都指到不存在的位置，測試才不受本機環境影響
    missing = tmp_path / "missing_assets"
    monkeypatch.setenv("BONSAI_SERVER_EXE", str(missing / "llama-server.exe"))
    monkeypatch.setenv("BONSAI_MODEL", str(missing / "Bonsai-27B-Q1_0.gguf"))
    monkeypatch.setenv("BONSAI_MMPROJ", str(missing / "Bonsai-27B-mmproj-Q8_0.gguf"))
    assert ai_draft.bonsai_assets_available() is False

    r_start = client.post("/api/ai/start")
    assert r_start.status_code == 400
    assert "未安裝本機 AI 模型檔" in r_start.json()["detail"]

    r_stop = client.post("/api/ai/stop")
    assert r_stop.status_code == 200
    assert r_stop.json()["stopped"] is False


def test_bonsai_asset_paths_follow_env_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    exe, model, mmproj = tmp_path / "srv.exe", tmp_path / "m.gguf", tmp_path / "p.gguf"
    monkeypatch.setenv("BONSAI_SERVER_EXE", str(exe))
    monkeypatch.setenv("BONSAI_MODEL", str(model))
    monkeypatch.setenv("BONSAI_MMPROJ", str(mmproj))
    script, binary, model_path, mmproj_path = ai_draft._bonsai_asset_paths()
    assert (binary, model_path, mmproj_path) == (exe, model, mmproj)
    assert script.name in ("start_bonsai.bat", "start_bonsai.sh")

    # 沒設環境變數就用專案資料夾底下的預設位置
    for name in ("BONSAI_SERVER_EXE", "BONSAI_MODEL", "BONSAI_MMPROJ"):
        monkeypatch.delenv(name)
    _, binary, model_path, mmproj_path = ai_draft._bonsai_asset_paths()
    assert binary.parent == ai_draft._PROJECT_ROOT / "engines" / "llama.cpp"
    assert model_path == ai_draft._PROJECT_ROOT / "models" / "bonsai-27b" / "Bonsai-27B-Q1_0.gguf"
    assert mmproj_path == ai_draft._PROJECT_ROOT / "models" / "bonsai-27b" / "Bonsai-27B-mmproj-Q8_0.gguf"
