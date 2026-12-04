"""台崧內網派車看板 MVP 完整自動化測試套件。"""
from __future__ import annotations

import csv
import io
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app import ai_draft, clock, db, guardrails, line_format, parsers, service
from app import main as app_main


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_taisong.db"
    monkeypatch.setenv("TAISONG_DB_PATH", str(db_file))
    monkeypatch.setenv("TAISONG_BACKGROUND", "0")  # 不啟動 AI 工作佇列執行緒
    # 指向不可能啟動的本機連接埠，確保測試中驗證 AI 離線優雅降級
    monkeypatch.setenv("BONSAI_API_URL", "http://127.0.0.1:19999")
    with TestClient(app_main.app) as c:
        yield c


def test_health_and_seeded_five_scenarios(client: TestClient):
    res = client.get("/api/health")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["bonsai"]["online"] is False
    assert body["stats"]["total_active"] == 5
    assert body["stats"]["red_alert_orders"] == 2  # #1201-001 與 #1201-005
    assert body["stats"]["pending_handoff_count"] == 1  # #1201-003
    assert body["stats"]["post_1630_count"] == 1  # #1201-004

    orders = client.get("/api/orders").json()["orders"]
    order_nos = {o["order_no"] for o in orders}
    assert order_nos == {"#1201-001", "#1201-002", "#1201-003", "#1201-004", "#1201-005"}


def test_static_index_serves_cleanly(client: TestClient):
    r = client.get("/")
    assert r.status_code == 200
    assert "桃園台崧物流" in r.text
    assert client.get("/static/styles.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200


def test_guardrail_weight_mismatch_and_human_verify(client: TestClient):
    orders = client.get("/api/orders?q=1201-001").json()["orders"]
    o1 = orders[0]
    codes = {g["code"] for g in o1["guardrails"]}
    assert "WEIGHT_SUM_MISMATCH" in codes
    assert o1["status"] == "pending_verify"

    # 不填覆核說明直接放行應被 HTTP 409 攔截
    bad = client.post(f"/api/orders/{o1['id']}/verify", json={"version": o1["version"], "resolution_note": ""})
    assert bad.status_code == 409
    assert bad.json()["code"] == "RESOLUTION_NOTE_REQUIRED"

    # 填寫覆核說明後順利進入 ready_dispatch
    ok = client.post(
        f"/api/orders/{o1['id']}/verify",
        json={"version": o1["version"], "resolution_note": "已電聯客戶確認以明細 4,029 kg 為準", "actor": "小美"},
    )
    assert ok.status_code == 200
    verified = ok.json()
    assert verified["status"] == "ready_dispatch"
    assert verified["unresolved_red_count"] == 0


def test_guardrail_qty_contradiction_and_date_weekday(client: TestClient):
    o5 = client.get("/api/orders?q=1201-005").json()["orders"][0]
    codes = {g["code"] for g in o5["guardrails"]}
    assert "QTY_TEXT_CONTRADICTION" in codes
    assert "DATE_WEEKDAY_MISMATCH" in codes
    assert o5["unresolved_red_count"] >= 2


def test_multi_truck_split_cannot_close_early(client: TestClient):
    o2 = client.get("/api/orders?q=1201-002").json()["orders"][0]
    assert len(o2["trips"]) == 2
    t1, t2 = o2["trips"]

    # 完成第一趟車但第二趟仍 pending -> 母單不可結案
    r1 = client.patch(f"/api/trips/{t1['id']}", json={"status": "completed", "actor": "小美"})
    assert r1.status_code == 200
    updated = r1.json()
    assert updated["status"] != "completed"

    early = client.post(f"/api/orders/{o2['id']}/complete", json={"version": updated["version"]})
    assert early.status_code == 409
    assert early.json()["code"] == "INCOMPLETE_TRIPS"

    # 第二趟派車並完成後，母單才能正式結案
    r2 = client.patch(f"/api/trips/{t2['id']}", json={"driver": "劉建宏", "status": "completed"})
    assert r2.status_code == 200
    done = client.post(f"/api/orders/{o2['id']}/complete", json={"version": r2.json()["version"]})
    assert done.status_code == 200
    assert done.json()["status"] == "completed"


def test_two_phase_handoff_blocks_early_release_then_unlocks_on_cancel_ack(client: TestClient):
    o3 = client.get("/api/orders?q=1201-003").json()["orders"][0]
    trip = o3["trips"][0]
    assert trip["handoff_status"] == "handoff_pending_cancel_ack"
    assert trip["driver"] == "王大勇"
    assert trip["standby_driver"] == "林志強"

    # 未收到原司機取消確認就嘗試放行 -> HTTP 409 CANCEL_ACK_REQUIRED
    blocked = client.post(f"/api/trips/{trip['id']}/handoff/release", json={"actor": "阿傑"})
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "CANCEL_ACK_REQUIRED"

    # 嘗試直接 PATCH 強行改派司機 -> 一樣 HTTP 409
    blocked_patch = client.patch(f"/api/trips/{trip['id']}", json={"driver": "林志強"})
    assert blocked_patch.status_code == 409

    # 登錄原司機確認取消 -> 原子切換成林志強並進入待新司機確認
    released = client.post(
        f"/api/trips/{trip['id']}/handoff/confirm-cancel-ack",
        json={"note": "王大勇已確認取消", "actor": "阿傑"},
    )
    assert released.status_code == 200
    after = released.json()
    t_after = after["trips"][0]
    assert t_after["previous_driver"] == "王大勇"
    assert t_after["driver"] == "林志強"
    assert t_after["standby_driver"] == ""
    assert t_after["handoff_status"] == "released"
    assert after["status"] == "dispatched_unacked"


def test_optimistic_locking_returns_409_with_latest(client: TestClient):
    o1 = client.get("/api/orders?q=1201-001").json()["orders"][0]
    v1 = o1["version"]

    # 第一位內勤成功修改成 v2
    ok = client.patch(f"/api/orders/{o1['id']}", json={"version": v1, "note": "內勤A先改", "actor": "內勤A"})
    assert ok.status_code == 200
    assert ok.json()["version"] == v1 + 1

    # 第二位內勤仍帶 v1 送出 -> 409 並附帶 latest 完整物件
    conflict = client.patch(f"/api/orders/{o1['id']}", json={"version": v1, "note": "內勤B衝突寫入", "actor": "內勤B"})
    assert conflict.status_code == 409
    body = conflict.json()
    assert body["code"] == "VERSION_CONFLICT"
    assert body["latest"]["version"] == v1 + 1
    assert body["latest"]["note"] == "內勤A先改"


def test_1630_snapshot_and_post_1630_tracking(client: TestClient):
    snaps = client.get("/api/snapshots").json()["snapshots"]
    assert len(snaps) >= 1
    assert snaps[0]["diff"]["total_post_1630_changes"] >= 1

    # 在當日拍下快照後再新建一單 -> 應自動打上 post_1630=True
    snap_now = client.post("/api/snapshots/1630", json={"actor": "蕭老闆"})
    assert snap_now.status_code == 201

    created = client.post(
        "/api/orders",
        json={
            "customer": "觀音新客戶 Z",
            "origin": "觀音倉",
            "destination": "桃園轉運站",
            "ship_date": "2026-12-02",
            "stated_weight": 1200,
            "pallet_text": "3板",
            "actor": "小美",
        },
    )
    assert created.status_code == 201
    o_new = created.json()
    assert o_new["post_1630"] is True
    assert o_new["order_no"].startswith("#")
    assert o_new["order_no"] in o_new["line_text"]


def test_intake_text_excel_image_offline_fallback(client: TestClient):
    # 1. 文字離線解析 + 護欄檢查
    r_txt = client.post(
        "/api/intake/parse-text",
        json={
            "text": "客戶：測試電子廠\n龜山倉 → 台北港 12/04 (週三)\n1. A貨 3板 1,500kg\n2. B貨 2板 1,200kg\n總重：2,000kg",
            "use_ai": True,
        },
    )
    assert r_txt.status_code == 200
    d_txt = r_txt.json()
    assert d_txt["ai_status"] == "offline"
    codes = {g["code"] for g in d_txt["draft"]["guardrails"]}
    assert "WEIGHT_SUM_MISMATCH" in codes
    assert "DATE_WEEKDAY_MISMATCH" in codes

    # 2. 下載內建虛構範例 Excel 並直接回傳給 parse-excel
    sample = client.get("/api/demo/sample-xlsx")
    assert sample.status_code == 200
    r_xls = client.post(
        "/api/intake/parse-excel",
        files={"file": ("sample.xlsx", io.BytesIO(sample.content), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert r_xls.status_code == 200
    d_xls = r_xls.json()["draft"]
    assert d_xls["computed_weight"] == 4029.0
    assert d_xls["stated_weight"] == 3119.0
    assert any(g["code"] == "WEIGHT_SUM_MISMATCH" for g in d_xls["guardrails"])

    # 3. 上傳圖片在 AI 離線時優雅降級且保留附件
    r_img = client.post(
        "/api/intake/parse-image",
        files={"file": ("cargo.png", io.BytesIO(b"\x89PNG\r\n\x1a\nfake"), "image/png")},
        data={"use_ai": "true"},
    )
    assert r_img.status_code == 200
    assert r_img.json()["ai_status"] == "offline"
    assert r_img.json()["draft"]["attachment_id"] is not None


def test_one_way_push_preview_exports_and_demo_reset(client: TestClient):
    o4 = client.get("/api/orders?q=1201-004").json()["orders"][0]
    p = client.post("/api/push/remind", json={"order_id": o4["id"], "dry_run": True, "actor": "小美"})
    assert p.status_code == 201
    assert p.json()["status"] == "preview"
    assert len(client.get("/api/push/logs").json()["logs"]) >= 1

    csv_r = client.get("/api/export/csv")
    assert csv_r.status_code == 200
    assert csv_r.content.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for Excel
    assert "#1201-001" in csv_r.content.decode("utf-8-sig")

    xlsx_r = client.get("/api/export/xlsx")
    assert xlsx_r.status_code == 200
    assert len(xlsx_r.content) > 2000

    rst = client.post("/api/demo/reset")
    assert rst.status_code == 200
    assert rst.json()["order_count"] == 5


# ================================================================ 獨立稽核 R1 回歸測試
CLEAN_ORDER = {
    "customer": "回歸測試客戶",
    "origin": "甲倉",
    "destination": "乙倉",
    "ship_date": "2026-12-10",
    "stated_weight": 1000,
    "pallet_text": "2板",
}


def _create(client: TestClient, **overrides) -> dict:
    res = client.post("/api/orders", json={**CLEAN_ORDER, **overrides})
    assert res.status_code == 201, res.text
    return res.json()


def _verify(client: TestClient, order: dict, note: str = "") -> dict:
    res = client.post(
        f"/api/orders/{order['id']}/verify",
        json={"version": order["version"], "resolution_note": note},
    )
    assert res.status_code == 200, res.text
    return res.json()


def _add_trip(client: TestClient, order: dict, **data) -> dict:
    res = client.post(f"/api/orders/{order['id']}/trips", json=data)
    assert res.status_code == 201, res.text
    return res.json()


def _get(client: TestClient, order: dict) -> dict:
    return client.get(f"/api/orders/{order['id']}").json()


def _codes(order: dict) -> set[str]:
    return {g["code"] for g in order["guardrails"]}


def _assert_conflict(res, code: str) -> dict:
    assert res.status_code == 409, res.text
    assert res.json()["code"] == code
    return res.json()


def _completed_order(client: TestClient) -> dict:
    order = _verify(client, _create(client))
    order = _add_trip(client, order, driver="甲司機", status="completed")
    res = client.post(f"/api/orders/{order['id']}/complete", json={"version": order["version"]})
    assert res.status_code == 200, res.text
    return res.json()


# ---------------------------------------------------------------- P1 #1 派車放行檢查
@pytest.mark.parametrize("red", [False, True])
def test_p1_01_unverified_or_red_order_cannot_dispatch(client: TestClient, red: bool):
    order = _create(client, **({"stated_weight": -5} if red else {}))
    trips_url = f"/api/orders/{order['id']}/trips"

    for status in (None, "pending", "dispatched", "acked", "in_transit", "completed"):
        res = client.post(trips_url, json={"driver": "甲司機", "status": status})
        _assert_conflict(res, "ORDER_NOT_VERIFIED")
    assert _get(client, order)["trips"] == []

    # 可先規劃待派車次，但母單不會因此跳過核對
    planned = _add_trip(client, order)
    assert planned["status"] == "pending_verify"
    trip_url = f"/api/trips/{planned['trips'][0]['id']}"
    for body in ({"driver": "甲司機"}, {"driver": "甲司機", "status": "completed"}):
        _assert_conflict(client.patch(trip_url, json=body), "ORDER_NOT_VERIFIED")
    assert _get(client, order)["trips"][0]["driver"] == ""


def test_p1_01_trip_state_transitions_are_validated(client: TestClient):
    order = _verify(client, _create(client))
    trips_url = f"/api/orders/{order['id']}/trips"
    _assert_conflict(client.post(trips_url, json={"status": "completed"}), "DRIVER_REQUIRED")
    assert client.post(trips_url, json={"driver": "甲", "status": "bogus"}).status_code == 400

    order = _add_trip(client, order, driver="甲司機", status="acked")
    res = client.patch(f"/api/trips/{order['trips'][0]['id']}", json={"status": "pending"})
    _assert_conflict(res, "INVALID_TRANSITION")


def test_p1_01_order_turning_red_blocks_further_trip_progress(client: TestClient):
    order = _verify(client, _create(client))
    order = _add_trip(client, order, driver="甲司機")
    res = client.patch(
        f"/api/orders/{order['id']}", json={"version": order["version"], "stated_weight": -1}
    )
    assert res.json()["status"] == "pending_verify"
    trip_url = f"/api/trips/{order['trips'][0]['id']}"
    for status in ("acked", "in_transit"):
        _assert_conflict(client.patch(trip_url, json={"status": status}), "ORDER_NOT_VERIFIED")
    # 標成完成是記錄已經發生的事（spec 5.6／5.6.1），不被核對／紅燈擋下；母單仍留在待核對
    done = client.patch(trip_url, json={"status": "completed"})
    assert done.status_code == 200
    assert done.json()["trips"][0]["status"] == "completed" and done.json()["status"] == "pending_verify"


def test_p1_01_return_trip_without_date_cannot_dispatch(client: TestClient):
    order = _verify(client, _create(client))
    res = client.post(
        f"/api/orders/{order['id']}/trips", json={"leg_type": "return", "driver": "甲司機"}
    )
    _assert_conflict(res, "TRIP_DATE_REQUIRED")


# ---------------------------------------------------------------- P1 #2 重新檢核
def test_p1_02_trip_date_edit_recomputes_guardrails(client: TestClient):
    order = _verify(client, _create(client))
    order = _add_trip(client, order, leg_type="return", trip_date="2026-12-12")
    trip_url = f"/api/trips/{order['trips'][0]['id']}"

    updated = client.patch(trip_url, json={"trip_date": "2026-12-01"}).json()
    assert "RETURN_BEFORE_OUTBOUND" in _codes(updated)
    assert updated["status"] == "pending_verify"
    assert updated["verified"] is False

    fixed = client.patch(trip_url, json={"trip_date": "2026-12-12"}).json()
    assert "RETURN_BEFORE_OUTBOUND" not in _codes(fixed)

    # 同一個請求不能一邊改成壞日期、一邊派車
    _verify(client, fixed)
    res = client.patch(trip_url, json={"trip_date": "2026-12-01", "driver": "甲司機"})
    _assert_conflict(res, "ORDER_NOT_VERIFIED")
    assert _get(client, order)["trips"][0]["trip_date"] == "2026-12-12"


def test_p1_02_trip_edit_preserves_existing_human_override(client: TestClient):
    order = client.get("/api/orders?q=1201-001").json()["orders"][0]
    order = _verify(client, order, "已電聯客戶確認")
    order = _add_trip(client, order)
    updated = client.patch(
        f"/api/trips/{order['trips'][0]['id']}", json={"load_note": "分兩批上貨"}
    ).json()
    assert updated["status"] == "ready_dispatch"
    assert updated["unresolved_red_count"] == 0


def test_p1_02_complete_revalidates_instead_of_trusting_stored_result(client: TestClient):
    order = _verify(client, _create(client))
    order = _add_trip(client, order, driver="甲司機", status="completed")
    with db.transaction() as conn:
        db.update(conn, "trips", order["trips"][0]["id"], {"trip_date": "2026-02-31"})
    res = client.post(f"/api/orders/{order['id']}/complete", json={"version": order["version"]})
    _assert_conflict(res, "UNRESOLVED_RED")


# ---------------------------------------------------------------- P1 #3 已結案母單
@pytest.mark.parametrize("closed_status", ["completed", "archived"])
def test_p1_03_closed_mother_rejects_all_changes(client: TestClient, closed_status: str):
    order = _completed_order(client)
    with db.transaction() as conn:
        db.update(conn, "orders", order["id"], {"status": closed_status})
    trip_url = f"/api/trips/{order['trips'][0]['id']}"
    order_url = f"/api/orders/{order['id']}"
    version = order["version"]

    for res in (
        client.post(f"{order_url}/trips", json={}),
        client.patch(trip_url, json={"load_note": "事後修改"}),
        client.post(f"{trip_url}/handoff/initiate", json={"standby_driver": "乙司機"}),
        client.post(f"{trip_url}/handoff/release", json={}),
        client.post(f"{trip_url}/handoff/confirm-cancel-ack", json={}),
        client.patch(order_url, json={"version": version, "note": "事後修改"}),
        client.post(f"{order_url}/verify", json={"version": version}),
        client.post(f"{order_url}/notified", json={}),
        client.post(f"{order_url}/complete", json={"version": version}),
    ):
        _assert_conflict(res, "ORDER_CLOSED")
    after = _get(client, order)
    assert (after["status"], after["version"], len(after["trips"])) == (closed_status, version, 1)


# ---------------------------------------------------------------- P1 #4 換車保護
def test_p1_04_assigned_driver_can_only_change_through_handoff(client: TestClient):
    order = _verify(client, _create(client))
    order = _add_trip(client, order, driver="甲司機")
    trip_url = f"/api/trips/{order['trips'][0]['id']}"
    for body in ({"driver": "乙司機"}, {"driver": ""}, {"driver": "乙司機", "status": "acked"}):
        _assert_conflict(client.patch(trip_url, json=body), "HANDOFF_REQUIRED")
    # 同一位司機只是多了空白，不算換人
    assert client.patch(trip_url, json={"driver": " 甲 司機 "}).status_code == 200
    assert _get(client, order)["trips"][0]["driver"] == "甲司機"


def test_p1_04_standby_driver_is_locked_across_whole_order(client: TestClient):
    order = _verify(client, _create(client))
    for driver in ("甲司機", "丙司機", ""):
        order = _add_trip(client, order, driver=driver)
    first, second, third = (f"/api/trips/{t['id']}" for t in order["trips"])

    handoff = client.post(f"{first}/handoff/initiate", json={"standby_driver": "乙司機"})
    assert handoff.status_code == 200

    for res in (
        client.patch(third, json={"driver": "乙司機"}),
        client.patch(third, json={"driver": "乙　司機"}),
        client.post(f"/api/orders/{order['id']}/trips", json={"driver": "乙司機"}),
        client.post(f"{second}/handoff/initiate", json={"standby_driver": "乙司機"}),
        client.post(f"{first}/handoff/release", json={}),
        client.patch(first, json={"driver": ""}),
        client.patch(first, json={"status": "acked"}),
    ):
        _assert_conflict(res, "CANCEL_ACK_REQUIRED")

    # 原司機確認取消後，乙司機才可以再接其他車次
    assert client.post(f"{first}/handoff/confirm-cancel-ack", json={}).status_code == 200
    assert client.patch(third, json={"driver": "乙司機"}).status_code == 200


def test_p1_04_preassigned_standby_cannot_start_other_trip(client: TestClient):
    order = _verify(client, _create(client))
    order = _add_trip(client, order, driver="甲司機")
    order = _add_trip(client, order, driver="乙司機", status="pending")
    first, second = (f"/api/trips/{t['id']}" for t in order["trips"])
    client.post(f"{first}/handoff/initiate", json={"standby_driver": "乙司機"})
    _assert_conflict(client.patch(second, json={"status": "dispatched"}), "CANCEL_ACK_REQUIRED")
    _assert_conflict(client.post(f"{second}/handoff/release", json={}), "CANCEL_ACK_REQUIRED")


def test_p1_04_cancel_ack_cannot_dispatch_on_red_order(client: TestClient):
    order = client.get("/api/orders?q=1201-003").json()["orders"][0]
    red = client.patch(
        f"/api/orders/{order['id']}", json={"version": order["version"], "stated_weight": 1}
    ).json()
    assert red["status"] == "pending_verify"
    confirm_url = f"/api/trips/{order['trips'][0]['id']}/handoff/confirm-cancel-ack"
    released = client.post(confirm_url, json={})
    assert released.status_code == 200
    after = released.json()
    trip = after["trips"][0]
    assert (trip["previous_driver"], trip["driver"], trip["status"]) == ("王大勇", "", "pending")
    assert trip["handoff_status"] == "released"
    assert trip["standby_driver"] == order["trips"][0]["standby_driver"]
    _assert_conflict(client.patch(f"/api/trips/{trip['id']}", json={"driver": trip["standby_driver"]}), "ORDER_NOT_VERIFIED")
    verified = _verify(client, after, "已確認重量")
    assert verified["trips"][0]["driver"] == ""
    assert client.patch(f"/api/trips/{trip['id']}", json={"driver": trip["standby_driver"]}).status_code == 200


# ---------------------------------------------------------------- P1 #5 樂觀鎖
def test_p1_05_every_trip_operation_checks_order_version(client: TestClient):
    order = client.get("/api/orders?q=1201-003").json()["orders"][0]
    trip_url = f"/api/trips/{order['trips'][0]['id']}"
    order_url = f"/api/orders/{order['id']}"
    stale = order["version"] - 1

    for res in (
        client.post(f"{order_url}/trips", json={"version": stale}),
        client.patch(trip_url, json={"version": stale, "load_note": "舊畫面"}),
        client.post(
            f"{trip_url}/handoff/initiate", json={"version": stale, "standby_driver": "乙司機"}
        ),
        client.post(f"{trip_url}/handoff/release", json={"version": stale}),
        client.post(f"{trip_url}/handoff/confirm-cancel-ack", json={"version": stale}),
        client.post(f"{order_url}/notified", json={"version": stale}),
    ):
        body = _assert_conflict(res, "VERSION_CONFLICT")
        assert body["latest"]["version"] == order["version"]
    assert _get(client, order)["version"] == order["version"]


def test_p1_05_version_zero_is_checked_and_current_version_succeeds(client: TestClient):
    order = _verify(client, _create(client))
    order = _add_trip(client, order, version=order["version"])
    trip_url = f"/api/trips/{order['trips'][0]['id']}"
    _assert_conflict(client.patch(trip_url, json={"version": 0}), "VERSION_CONFLICT")
    res = client.patch(trip_url, json={"version": order["version"], "driver": "甲司機"})
    assert res.status_code == 200
    assert res.json()["version"] == order["version"] + 1


@pytest.mark.parametrize("field", ["expected_previous_driver", "expected_standby_driver"])
def test_p1_05_cancel_ack_must_match_the_handoff_on_screen(client: TestClient, field: str):
    order = client.get("/api/orders?q=1201-003").json()["orders"][0]
    url = f"/api/trips/{order['trips'][0]['id']}/handoff/confirm-cancel-ack"
    body = {
        "version": order["version"],
        "expected_previous_driver": "王大勇",
        "expected_standby_driver": "林志強",
    }
    conflict = _assert_conflict(client.post(url, json={**body, field: "別人"}), "VERSION_CONFLICT")
    assert conflict["latest"]["trips"][0]["driver"] == "王大勇"
    assert client.post(url, json=body).status_code == 200


def test_p1_05_notified_bumps_version(client: TestClient):
    order = client.get("/api/orders?q=1201-004").json()["orders"][0]
    body = {"version": order["version"]}
    first = client.post(f"/api/orders/{order['id']}/notified", json=body)
    assert first.status_code == 200
    assert first.json()["version"] == order["version"] + 1
    second = client.post(f"/api/orders/{order['id']}/notified", json=body)
    _assert_conflict(second, "VERSION_CONFLICT")


# ---------------------------------------------------------------- P1 #6 改期同步車次
def test_p1_06_seeded_reschedule_updates_outbound_trip(client: TestClient):
    order = client.get("/api/orders?q=1201-004").json()["orders"][0]
    dates = {t["leg_type"]: t["trip_date"] for t in order["trips"]}
    assert dates == {"outbound": "2026-12-03", "return": "2026-12-07"}
    assert order["status"] == "changed_notify"


def test_p1_06_reschedule_reconciles_only_matching_open_trips(client: TestClient):
    order = _verify(client, _create(client, return_date="2026-12-12"))
    _add_trip(client, order, driver="已完成", status="completed")
    _add_trip(client, order, driver="已確認", status="acked")
    _add_trip(client, order, driver="運送中", status="in_transit")
    _add_trip(client, order, trip_date="2026-12-11", origin="自訂倉")
    order = _add_trip(client, order, leg_type="return")

    res = client.patch(f"/api/orders/{order['id']}", json={
        "version": order["version"],
        "ship_date": "2026-12-11",
        "return_date": "2026-12-15",
        "origin": "新甲倉",
        "destination": "新乙倉",
    })
    assert res.status_code == 200
    updated = res.json()
    done, acked, moving, custom, back = updated["trips"]

    assert (done["trip_date"], done["origin"]) == ("2026-12-10", "甲倉")
    for trip in (acked, moving):
        assert (trip["trip_date"], trip["origin"], trip["destination"]) == (
            "2026-12-11", "新甲倉", "新乙倉",
        )
        assert trip["acked_at"] is None
    assert acked["status"] == "dispatched"
    assert moving["status"] == "in_transit"
    assert (custom["origin"], custom["destination"]) == ("自訂倉", "新乙倉")
    assert (back["trip_date"], back["origin"], back["destination"]) == (
        "2026-12-15", "新乙倉", "新甲倉",
    )
    assert updated["status"] == "changed_notify"


def test_p1_06_clearing_then_refilling_date_still_reaches_trip(client: TestClient):
    order = _verify(client, _create(client))
    order = _add_trip(client, order, driver="甲司機")
    url = f"/api/orders/{order['id']}"
    cleared = client.patch(url, json={"version": order["version"], "ship_date": None}).json()
    assert "MISSING_SHIP_DATE" in _codes(cleared)
    refilled = client.patch(
        url, json={"version": cleared["version"], "ship_date": "2026-12-11"}
    ).json()
    assert refilled["trips"][0]["trip_date"] == "2026-12-11"


# ---------------------------------------------------------------- P1 #7 異動待通知
def test_p1_07_split_order_keeps_pending_notice_until_marked(client: TestClient):
    order = client.get("/api/orders?q=1201-002").json()["orders"][0]
    assert order["status"] == "ready_dispatch"  # 一台運送中、一台待派

    changed = client.patch(
        f"/api/orders/{order['id']}", json={"version": order["version"], "note": "改由後門卸貨"}
    ).json()
    assert changed["status"] == "changed_notify"

    # 後續派車、確認、完成都不可默默清掉通知
    moving, pending = (f"/api/trips/{t['id']}" for t in order["trips"])
    for url, body in (
        (pending, {"driver": "劉建宏"}),
        (pending, {"status": "acked"}),
        (pending, {"status": "completed"}),
        (moving, {"status": "completed"}),
    ):
        res = client.patch(url, json=body)
        assert res.status_code == 200, res.text
        assert res.json()["status"] == "changed_notify"

    complete_url = f"/api/orders/{order['id']}/complete"
    version = res.json()["version"]
    _assert_conflict(client.post(complete_url, json={"version": version}), "PENDING_NOTIFICATION")

    notified = client.post(f"/api/orders/{order['id']}/notified", json={}).json()
    assert notified["status"] == "in_progress"
    done = client.post(complete_url, json={"version": notified["version"]})
    assert done.status_code == 200


def test_p1_07_pending_notice_survives_red_and_reverify(client: TestClient):
    order = _verify(client, _create(client))
    order = _add_trip(client, order, driver="甲司機", status="acked")
    red = client.patch(
        f"/api/orders/{order['id']}", json={"version": order["version"], "stated_weight": -1}
    ).json()
    assert red["status"] == "pending_verify"
    res = client.post(f"/api/orders/{order['id']}/notified", json={})
    _assert_conflict(res, "ORDER_NOT_VERIFIED")
    assert _verify(client, red, "已確認")["status"] == "changed_notify"


def test_p1_07_editing_live_trip_requires_notice_and_new_ack(client: TestClient):
    order = _verify(client, _create(client))
    order = _add_trip(client, order, driver="甲司機", status="acked")
    updated = client.patch(
        f"/api/trips/{order['trips'][0]['id']}", json={"destination": "丙倉"}
    ).json()
    assert updated["status"] == "changed_notify"
    assert updated["trips"][0]["status"] == "dispatched"
    assert updated["trips"][0]["acked_at"] is None


def test_p1_07_old_database_gains_notify_pending_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    path = tmp_path / "old.db"
    monkeypatch.setenv("TAISONG_DB_PATH", str(path))
    old_schema = "\n".join(
        line for line in db.SCHEMA.splitlines() if not line.strip().startswith("notify_pending")
    )
    conn = sqlite3.connect(path)
    conn.executescript(old_schema)
    conn.execute(
        "INSERT INTO orders (order_no, business_date, seq, status, created_at, updated_at) "
        "VALUES ('#1201-001', '2026-12-01', 1, 'changed_notify', 'x', 'x')"
    )
    conn.commit()
    conn.close()

    db.init_db()
    db.init_db()  # 重複啟動不可出錯
    with db.reading() as reader:
        row = db.one(reader, "SELECT notify_pending FROM orders")
    assert row == {"notify_pending": 1}


# ---------------------------------------------------------------- P1 #8 日期
def test_p1_08_missing_ship_date_is_never_defaulted(client: TestClient):
    order = _create(client, ship_date=None)
    assert order["ship_date"] is None
    assert "MISSING_SHIP_DATE" in _codes(order)
    res = client.post(
        f"/api/orders/{order['id']}/verify",
        json={"version": order["version"], "resolution_note": "照樣放行"},
    )
    _assert_conflict(res, "NON_OVERRIDABLE_RED")

    # 解析器也不可替客戶猜今天，否則紅燈永遠不會出現
    draft = parsers.parse_line_text("客戶：測試\n甲倉 → 乙倉\n總重：500kg")
    ai = ai_draft._normalize_ai_draft({"customer": "測試"}, "", "bonsai_27b_draft")
    image = ai_draft._offline_image_draft("cargo.png", "")["draft"]
    for parsed in (draft, ai, image):
        assert parsed["ship_date"] is None
        assert "MISSING_SHIP_DATE" in _codes(parsed)


@pytest.mark.parametrize("field", ["ship_date", "return_date"])
@pytest.mark.parametrize("value", ["2026-02-31", "nonsense", "20261210", "2026-W50-4"])
def test_p1_08_invalid_order_dates_cannot_be_overridden(
    client: TestClient, field: str, value: str
):
    order = _create(client, **{field: value})
    invalid = [g for g in order["guardrails"] if g["code"] == "INVALID_DATE"]
    assert invalid and all(not g["overridable"] for g in invalid)
    res = client.post(
        f"/api/orders/{order['id']}/verify",
        json={"version": order["version"], "resolution_note": "照樣放行"},
    )
    _assert_conflict(res, "NON_OVERRIDABLE_RED")


def test_p1_08_invalid_trip_date_blocks_dispatch(client: TestClient):
    order = _verify(client, _create(client))
    res = client.post(
        f"/api/orders/{order['id']}/trips",
        json={"driver": "甲司機", "trip_date": "2026-02-31"},
    )
    _assert_conflict(res, "ORDER_NOT_VERIFIED")
    planned = _add_trip(client, order, trip_date="nonsense")
    assert "INVALID_DATE" in _codes(planned)
    assert planned["status"] == "pending_verify"


# ---------------------------------------------------------------- P1 #9 明細數量
@pytest.mark.parametrize(
    ("quantity", "unit", "pallet_text", "conflict"),
    [
        (1, "板", "2板", True),
        (1, "棧板", "2板", True),
        (2, "板", "2板", False),
        (1, "板", "1板+1箱", False),
        (40, "箱", "2板，每板20箱", False),
        (100, "件", "2板", False),
    ],
)
def test_p1_09_item_quantity_must_match_its_pallet_text(quantity, unit, pallet_text, conflict):
    item = {"name": "貨", "quantity": quantity, "unit": unit, "weight_kg": 10, "pallet_text": pallet_text}
    codes = {f["code"] for f in guardrails.run({**CLEAN_ORDER, "pallet_text": "", "items": [item]})}
    assert ("QTY_TEXT_CONTRADICTION" in codes) is conflict


@pytest.mark.parametrize(
    "ship_date,delivery_date,flagged",
    [
        ("2026-12-05", "2026-12-04", True),
        ("2026-12-05", "2026-12-05", False),
        ("2026-12-05", "2026-12-06", False),
        ("2026-12-05", "", False),
        ("", "2026-12-04", False),
        ("2026-12-05", "12/4", False),  # 格式壞掉的由 _check_date_fields 管
    ],
)
def test_delivery_date_before_pickup_date_is_a_yellow_warning(ship_date, delivery_date, flagged):
    """final review Minor 11：交貨日早於取貨日（例如「提貨延後一天」之後）要有黃燈；只提醒，不自動改日期。"""
    findings = guardrails.run({**CLEAN_ORDER, "ship_date": ship_date, "delivery_date": delivery_date})
    found = [f for f in findings if f["code"] == "DELIVERY_BEFORE_PICKUP"]
    assert bool(found) is flagged
    if flagged:
        assert found[0]["level"] == "yellow" and found[0]["field"] == "delivery_date"


def test_delivery_date_before_pickup_date_shows_on_the_saved_order(client: TestClient):
    order = _create(client, ship_date="2026-12-05", delivery_date="2026-12-04")
    assert "DELIVERY_BEFORE_PICKUP" in _codes(order)
    assert order["ship_date"] == "2026-12-05" and order["delivery_date"] == "2026-12-04"  # 不自動改
    fixed = client.patch(f"/api/orders/{order['id']}",
                         json={"delivery_date": "2026-12-06", "version": order["version"]}).json()
    assert "DELIVERY_BEFORE_PICKUP" not in _codes(fixed)


# ---------------------------------------------------------------- P1 #10 LINE 重量
def test_p1_10_line_text_never_presents_partial_weight_as_total(client: TestClient):
    partial = [{"name": "A", "weight_kg": 300}, {"name": "B"}]
    stated = _create(client, stated_weight=1000, items=partial)
    assert "1,000 kg" in stated["line_text"]
    assert "300 kg" not in stated["line_text"]

    unstated = _create(client, stated_weight=None, items=partial)
    assert "明細部分小計 300 kg" in unstated["line_text"]

    complete = {"items": [{"weight_kg": 300}, {"weight_kg": 200}], "computed_weight": 500}
    assert line_format._weight_text({**complete, "stated_weight": 1000}) == "500 kg"


# ---------------------------------------------------------------- P1 #11、P2 #17 快照
def test_p1_11_changes_after_todays_snapshot_mark_older_orders(client: TestClient):
    def clear_flag() -> None:
        with db.transaction() as conn:
            db.update(conn, "orders", order["id"], {"post_1630": 0, "post_1630_at": None})

    with clock.at("2026-12-08T10:00:00"):
        order = service.create_order({**CLEAN_ORDER, "auto_verify_if_clean": True})
        order = service.add_trip(order["id"], {"driver": "甲司機"})
        trip_id = order["trips"][0]["id"]
    with clock.at("2026-12-09T16:00:00"):
        assert service.update_trip(trip_id, {"load_note": "快照前"})["post_1630"] is False
    with clock.at("2026-12-09T16:30:00"):
        service.capture_1630_snapshot()

    with clock.at("2026-12-09T17:00:00"):
        assert service.update_trip(trip_id, {"status": "acked"})["post_1630"] is False
        assert service.update_trip(trip_id, {"load_note": "快照後"})["post_1630"] is True
        clear_flag()
        assert service.initiate_handoff(trip_id, "乙司機")["post_1630"] is True
        clear_flag()
        assert service.confirm_cancel_ack(trip_id)["post_1630"] is True
        clear_flag()
        latest = service.get_order_by_id(order["id"])
        updated = service.update_order(order["id"], {"version": latest["version"], "note": "改單"})
        assert updated["post_1630"] is True
        clear_flag()
        assert service.add_trip(order["id"], {})["post_1630"] is True


def test_p2_17_next_day_order_is_not_in_previous_snapshot_diff(client: TestClient):
    with clock.at("2026-12-09T16:30:00"):
        snap_id = service.capture_1630_snapshot()["id"]
    with clock.at("2026-12-09T17:00:00"):
        same_day = service.create_order(CLEAN_ORDER)
    with clock.at("2026-12-10T09:00:00"):
        service.create_order(CLEAN_ORDER)
    snap = next(s for s in service.list_snapshots() if s["id"] == snap_id)
    assert [o["id"] for o in snap["diff"]["added_after_1630"]] == [same_day["id"]]


# ---------------------------------------------------------------- P1 #12 公式注入
def test_p1_12_exports_neutralize_spreadsheet_formulas(client: TestClient):
    dangerous = ["=1+1", "+1+1", "-1+1", "@SUM(A1)"]
    for text in dangerous:
        order = _verify(client, _create(client, customer=text))
        _add_trip(client, order, driver=text)

    csv_text = client.get("/api/export/csv").content.decode("utf-8-sig")
    cells = {cell for row in csv.reader(io.StringIO(csv_text)) for cell in row}
    for text in dangerous:
        assert f"'{text}" in cells
        assert text not in cells
    assert service._csv_row(["\t=1", "\r=1", " =1", -5, "一般"]) == [
        "'\t=1", "'\r=1", "' =1", -5, "一般",
    ]

    workbook = load_workbook(io.BytesIO(client.get("/api/export/xlsx").content))
    for sheet in workbook.worksheets:
        found = [c for row in sheet.iter_rows() for c in row if c.value in dangerous]
        assert {c.value for c in found} == set(dangerous)
        assert all(c.data_type == "s" and c.quotePrefix for c in found)


# ---------------------------------------------------------------- P1 #13 示範重設
def test_p1_13_reset_aborts_when_backup_fails(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    order = _create(client)

    def broken_backup() -> Path:
        raise OSError("磁碟已滿")

    monkeypatch.setattr(db, "backup", broken_backup)
    res = client.post("/api/demo/reset")
    assert res.status_code == 500
    assert res.json()["code"] == "BACKUP_FAILED"
    assert _get(client, order)["customer"] == CLEAN_ORDER["customer"]


def test_p1_13_reset_is_disabled_outside_demo_mode(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    order = _create(client)
    assert client.get("/api/health").json()["demo_mode"] is True
    monkeypatch.setenv("TAISONG_DEMO_MODE", "0")
    assert client.get("/api/health").json()["demo_mode"] is False
    assert client.post("/api/demo/reset").status_code == 403
    assert _get(client, order)["id"] == order["id"]


# ---------------------------------------------------------------- P1 #14、#15、P2 #18、#19（前端）
def test_frontend_source_contracts(client: TestClient):
    """專案沒有瀏覽器測試環境，這裡只防止關鍵寫法被改回去，不能取代實際操作驗證。"""
    js = client.get("/static/app.js").text

    # P1 #14：動作失敗要保留輸入；再次 409 走同一個衝突處理
    assert "refreshAfterAction(o.id, { keep: DRAWER_INPUTS })" in js
    retry = js.split('$("btnRetryWithLatest").addEventListener', 1)[1]
    assert "handleEditError(orderId, draft, e)" in retry

    # P1 #15：新單預設日期使用台灣日期
    assert "toISOString().slice(0, 10)" not in js
    assert 'timeZone: "Asia/Taipei"' in js
    assert '$("fShipDate").value = taipeiToday()' in js
    assert client.get("/api/health").json()["today"] == clock.today().isoformat()

    # P2 #18、#19
    assert '$("intakeRawText").value = "";' in js
    assert '$("intakeRawText").value = d.source_text || "";' in js
    assert "x.name || x.pallet_text" in js


def test_p2_18_saved_excel_preview_does_not_create_false_quantity_alert(client: TestClient):
    draft = parsers.parse_excel_bytes(parsers.build_sample_xlsx_bytes())
    assert draft["source_text"]
    assert "QTY_TEXT_CONTRADICTION" not in _codes(draft)


# ---------------------------------------------------------------- P2 #20、#24、#25
def test_p2_20_rejected_operations_are_still_audited(client: TestClient):
    order = client.get("/api/orders?q=1201-003").json()["orders"][0]
    trip_id = order["trips"][0]["id"]
    _assert_conflict(
        client.post(f"/api/trips/{trip_id}/handoff/release", json={"actor": "阿傑"}),
        "CANCEL_ACK_REQUIRED",
    )
    _assert_conflict(
        client.patch(f"/api/orders/{order['id']}", json={"version": 0, "note": "x", "actor": "小美"}),
        "VERSION_CONFLICT",
    )
    after = _get(client, order)
    logged = {(a["action"], a["actor"]) for a in after["audit_logs"]}
    assert ("handoff_release_blocked", "阿傑") in logged
    assert ("optimistic_lock_conflict", "小美") in logged
    assert (after["version"], after["note"]) == (order["version"], order["note"])


def test_p2_24_field_pack_links_are_portable():
    folder = Path(__file__).resolve().parent.parent / "field_pack"
    text = (folder / "蕭老闆初次拜訪行動單.md").read_text(encoding="utf-8")
    assert "file://" not in text
    for name in ("來源批次表.xlsx", "事件例外表.xlsx"):
        assert f"]({name})" in text
        assert (folder / name).exists()


def test_p2_25_head_root(client: TestClient):
    res = client.head("/")
    assert res.status_code == 200
    assert res.content == b""
