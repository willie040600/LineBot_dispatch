"""看板畫面用的 API 輸出：卡片標籤、已取消的單、同步指紋（全為虛構資料）。"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import ai_jobs, clock, db, dispatch, drivers, line_format, service
from app import main as app_main


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAISONG_DB_PATH", str(tmp_path / "ui.db"))
    monkeypatch.setenv("TAISONG_DEMO_MODE", "0")
    monkeypatch.setenv("TAISONG_BACKGROUND", "0")
    with TestClient(app_main.app) as c:
        yield c


def make_order(**changes) -> dict:
    data = {
        "customer": "測試客戶甲", "origin": "測試甲倉", "destination": "測試乙倉",
        "ship_date": clock.today().isoformat(), "stated_weight": 100, "stated_pieces": 2,
    }
    return service.create_order({**data, **changes})


def line_dispatch(order_id: int, driver: str) -> None:
    """模擬機器人在 LINE 上把單派給司機（沒核對也照樣記錄）。"""
    with db.transaction() as conn:
        dispatch.record_dispatch(conn, order_id, driver, "大車", f"m-{driver}")


def set_order(order_id: int, **values) -> None:
    with db.transaction() as conn:
        db.update(conn, "orders", order_id, values)


def tags_of(client: TestClient, order_id: int) -> list[str]:
    return client.get(f"/api/orders/{order_id}").json()["tags"]


# ---------------------------------------------------------------- 卡片標籤
def test_hydrated_order_tags(client):
    order = make_order(urgent=True, missing_fields="取貨地點、貨量", created_by="ai")
    line_dispatch(order["id"], "測試阿明")
    line_dispatch(order["id"], "測試小華")  # 另一則訊息派另一位司機（另派）

    expected = ["急單", "缺資料：取貨地點、貨量", "尚未核對", service.REASSIGNED_TAG, "AI 建單"]
    assert tags_of(client, order["id"]) == expected
    listed = {o["id"]: o for o in client.get("/api/orders").json()["orders"]}
    assert listed[order["id"]]["tags"] == expected
    assert listed[order["id"]]["status"] == "dispatched_unacked"


def test_plain_order_has_no_tags(client):
    order = make_order()
    assert order["tags"] == []
    assert tags_of(client, order["id"]) == []


def test_unverified_tag_means_dispatched_unverified_and_not_verified(client):
    """已核對、卻因為紅燈而被標 dispatched_unverified 的單，不是「尚未核對」。"""
    order = make_order()
    set_order(order["id"], dispatched_unverified=1, verified=0)
    assert tags_of(client, order["id"]) == ["尚未核對"]
    set_order(order["id"], dispatched_unverified=1, verified=1)
    assert tags_of(client, order["id"]) == []
    set_order(order["id"], dispatched_unverified=0, verified=0)
    assert tags_of(client, order["id"]) == []


@pytest.mark.parametrize("status", ["completed", "archived", "cancelled"])
def test_reassigned_tag_is_not_shown_on_a_finished_order(client, status):
    order = make_order()
    line_dispatch(order["id"], "測試阿明")
    line_dispatch(order["id"], "測試小華")
    assert service.REASSIGNED_TAG in tags_of(client, order["id"])
    set_order(order["id"], status=status)
    assert service.REASSIGNED_TAG not in tags_of(client, order["id"])


def test_reassigned_tag_needs_a_reassigned_trip(client):
    order = make_order()
    line_dispatch(order["id"], "測試阿明")
    assert service.REASSIGNED_TAG not in tags_of(client, order["id"])
    line_dispatch(order["id"], "測試小華")
    assert service.REASSIGNED_TAG in tags_of(client, order["id"])


# ---------------------------------------------------------------- LINE 另派司機：內勤確認改派或加車
def reassigned_order() -> tuple[dict, list[dict]]:
    order = make_order()
    line_dispatch(order["id"], "測試阿明")
    line_dispatch(order["id"], "測試小華")  # 另一則訊息：新增一趟、原司機保留
    detail = service.get_order_by_id(order["id"])
    return detail, detail["trips"]


def test_confirming_a_reassign_puts_the_new_driver_on_the_original_trip(client):
    order, (old, new) = reassigned_order()
    assert (old["driver"], new["driver"], new["reassigned_via_line"]) == ("測試阿明", "測試小華", 1)

    res = client.post(f"/api/trips/{new['id']}/line-reassign", json={"version": order["version"], "choice": "reassign"})

    assert res.status_code == 200, res.text
    body = res.json()
    [trip] = body["trips"]  # 多出來的那一趟刪掉了
    assert (trip["id"], trip["seq"], trip["driver"], trip["previous_driver"]) == (old["id"], 1, "測試小華", "測試阿明")
    assert trip["dispatch_message_id"] == new["dispatch_message_id"] and trip["reassigned_via_line"] == 0
    assert body["version"] == order["version"] + 1
    assert service.REASSIGNED_TAG not in body["tags"]
    assert any(a["action"] == "line_reassign_resolved" and "改派" in a["detail"] for a in body["audit_logs"])


def test_confirming_an_added_truck_keeps_both_trips(client):
    order, (old, new) = reassigned_order()

    res = client.post(f"/api/trips/{new['id']}/line-reassign", json={"version": order["version"], "choice": "add_truck"})

    assert res.status_code == 200, res.text
    body = res.json()
    assert [(t["driver"], t["reassigned_via_line"]) for t in body["trips"]] == [("測試阿明", 0), ("測試小華", 0)]
    assert service.REASSIGNED_TAG not in body["tags"]


def test_line_reassign_checks_the_version_and_the_flag(client):
    order, (old, new) = reassigned_order()
    stale = client.post(f"/api/trips/{new['id']}/line-reassign", json={"version": order["version"] - 1, "choice": "reassign"})
    assert stale.status_code == 409
    not_flagged = client.post(f"/api/trips/{old['id']}/line-reassign", json={"version": order["version"], "choice": "add_truck"})
    assert not_flagged.status_code == 409 and not_flagged.json()["code"] == "NO_LINE_REASSIGN"
    bad = client.post(f"/api/trips/{new['id']}/line-reassign", json={"version": order["version"], "choice": "delete"})
    assert bad.status_code == 422


def test_reassign_is_refused_when_it_is_unclear_which_trip_to_replace(client):
    order = make_order()
    with db.transaction() as conn:
        dispatch.record_dispatch(conn, order["id"], "測試阿明", "大車", "m-1")
        dispatch.record_dispatch(conn, order["id"], "測試大雄", "大車", "m-1")  # 同一則訊息：兩台車
    line_dispatch(order["id"], "測試小華")  # 兩趟都在跑，不會被當成另派（新增一般車次）
    detail = service.get_order_by_id(order["id"])
    assert all(t["reassigned_via_line"] == 0 for t in detail["trips"])
    with db.transaction() as conn:  # 硬造一趟被標記、卻有兩趟原車次的情況
        conn.execute("UPDATE trips SET reassigned_via_line = 1 WHERE order_id = ? AND seq = 3", (order["id"],))
    flagged = [t for t in service.get_order_by_id(order["id"])["trips"] if t["seq"] == 3][0]

    res = client.post(f"/api/trips/{flagged['id']}/line-reassign", json={"version": detail["version"], "choice": "reassign"})

    assert res.status_code == 409 and res.json()["code"] == "REASSIGN_TARGET_UNCLEAR"
    assert len(service.get_order_by_id(order["id"])["trips"]) == 3  # 什麼都沒動


# ---------------------------------------------------------------- 已取消
def test_cancelled_label():
    assert line_format.STATUS_LABELS["cancelled"] == "已取消"


def test_cancelled_not_on_board_default_list(client):
    keep, gone = make_order(), make_order(customer="測試客戶乙")
    set_order(gone["id"], status="cancelled")

    default = client.get("/api/orders").json()
    assert [o["id"] for o in default["orders"]] == [keep["id"]] and default["count"] == 1

    cancelled = client.get("/api/orders?status=cancelled").json()
    assert [o["id"] for o in cancelled["orders"]] == [gone["id"]]
    assert cancelled["orders"][0]["status_label"] == "已取消"
    # 其他狀態的篩選也不會把已取消的單帶出來
    assert client.get("/api/orders?status=pending_verify").json()["count"] == 1
    # 單張查詢照舊可以開（抽屜要看得到）
    assert client.get(f"/api/orders/{gone['id']}").json()["status"] == "cancelled"


# ---------------------------------------------------------------- 同步指紋
def token(client: TestClient) -> str:
    return client.get("/api/sync/token").json()["token"]


def enqueue(event_id: str) -> None:
    with db.transaction() as conn:
        ai_jobs.enqueue(conn, event_id=event_id, type="order", group_role="專車",
                        message_id=f"m-{event_id}", user_id="Utest", text="測試訊息")


def test_sync_token_changes_with_ai_jobs(client):
    empty = token(client)
    assert empty == "0:"  # 沒有任何資料時維持原樣
    enqueue("e-1")
    queued = token(client)
    assert queued != empty and token(client) == queued  # 同樣的資料，連讀幾次指紋不變

    job = ai_jobs.claim_next()
    assert job is not None
    running = token(client)
    assert running != queued

    for _ in range(ai_jobs.MAX_ATTEMPTS):
        ai_jobs.mark_failed(job["id"], "測試失敗")
    failed = token(client)
    assert failed not in (queued, running)

    ai_jobs.retry(job["id"])  # error → pending：頂部的錯誤數要跟著變
    retried = token(client)
    assert retried != failed


def test_sync_token_changes_with_drivers_even_within_the_same_second(client):
    with clock.at("2026-12-09T12:00:00"):
        before = token(client)
        created = drivers.create_driver({"name": "測試阿明"})
        after_create = token(client)
        drivers.update_driver(created["id"], {"area": "桃園"})
        after_update = token(client)
        with db.transaction() as conn:
            drivers.record_report(conn, "測試阿明", "測試阿明 完成", "2026-12-09T12:00:00")
        after_report = token(client)
        assert token(client) == after_report
    assert len({before, after_create, after_update, after_report}) == 4


# ---------------------------------------------------------------- 完成車次不被核對／紅燈擋下
def trip_of(order_id: int) -> dict:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM trips WHERE order_id = ? ORDER BY seq", (order_id,))[0]


def patch_trip(client: TestClient, trip_id: int, **body):
    return client.patch(f"/api/trips/{trip_id}", json=body)


def test_completing_a_trip_of_an_unverified_dispatched_order_is_allowed(client):
    order = make_order()
    line_dispatch(order["id"], "測試阿明")
    trip = trip_of(order["id"])
    assert not service.get_order_by_id(order["id"])["verified"]

    res = patch_trip(client, trip["id"], status="completed")
    assert res.status_code == 200, res.text
    assert trip_of(order["id"])["status"] == "completed"
    assert res.json()["tags"] == ["尚未核對"]  # 沒核對的事實不會被這一步洗掉，行政之後還是要核對


def test_completing_a_trip_of_an_order_with_a_red_light_is_allowed(client):
    order = make_order(stated_weight=100, items=[{"name": "測試貨甲", "weight_kg": 50}, {"name": "測試貨乙", "weight_kg": 30}])
    assert service.get_order_by_id(order["id"])["unresolved_red_count"] > 0
    line_dispatch(order["id"], "測試阿明")
    trip = trip_of(order["id"])

    res = patch_trip(client, trip["id"], status="completed")
    assert res.status_code == 200, res.text
    assert trip_of(order["id"])["status"] == "completed"
    assert res.json()["unresolved_red_count"] > 0  # 紅燈照舊還在


def test_other_status_changes_of_an_unverified_order_are_still_blocked(client):
    order = make_order()
    line_dispatch(order["id"], "測試阿明")
    trip = trip_of(order["id"])

    res = patch_trip(client, trip["id"], status="in_transit")
    assert res.status_code == 409 and res.json()["code"] == "ORDER_NOT_VERIFIED"
    assert trip_of(order["id"])["status"] == "dispatched"


def test_completing_while_the_same_request_changes_details_is_still_gated(client):
    order = make_order()
    line_dispatch(order["id"], "測試阿明")
    trip = trip_of(order["id"])

    res = patch_trip(client, trip["id"], status="completed", load_note="多帶一箱")
    assert res.status_code == 409 and res.json()["code"] == "ORDER_NOT_VERIFIED"
    assert trip_of(order["id"])["status"] == "dispatched"


def test_completing_a_trip_in_a_pending_handoff_is_still_refused(client):
    order = make_order()
    line_dispatch(order["id"], "測試阿明")
    trip = trip_of(order["id"])
    service.initiate_handoff(trip["id"], standby_driver="測試小華", reason="測試換車")

    res = patch_trip(client, trip["id"], status="completed")
    assert res.status_code == 409 and res.json()["code"] == "CANCEL_ACK_REQUIRED"
    assert trip_of(order["id"])["status"] == "dispatched"


# ---------------------------------------------------------------- 設定、司機管理、正確率頁與「我是誰」（前端寫法的底線）
def test_frontend_admin_screens_source_contracts(client):
    """沒有瀏覽器測試環境：只防止「照brief逐字要求的文字」與安全相關的寫法被改掉，實際操作要靠瀏覽器驗證。"""
    js = client.get("/static/app.js").text
    html = client.get("/").text

    # 操作員：存在 localStorage['taisong_actor']，所有 API 的 actor 都走 actor()，不再讀舊的文字框
    assert "const ACTOR_KEY = \"taisong_actor\"" in js
    assert "actorInput" not in js and "actorInput" not in html
    assert set(re.findall(r"\bactor: ([^\s,}]+)", js)) == {"actor()", "null"}  # 送出去的都是 actor()；null 是 state 的初始值
    assert "try { return (localStorage.getItem(ACTOR_KEY)" in js and "try { localStorage.setItem(ACTOR_KEY" in js

    # LINE發話切到開啟前的確認文字（逐字）、取消時退回原值
    assert "打開後機器人會真的在 LINE 群組回話和推播，確定？" in js
    assert "select.value = select.dataset.prev" in js

    # 正確率頁的提醒文字（逐字）
    assert "自動放行模式下，沒有紅燈的單不經人工核對，這裡只算到有人核對過的單，數字會偏樂觀。" in html
