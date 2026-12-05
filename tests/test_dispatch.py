"""LINE 派車配對（F3）與「已派但未核對」狀態規則測試（全為虛構資料）。"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from app import ai_jobs, bot_ai, clock, db, dispatch, drivers, line_ingest, line_send, service
from conftest import GROUP, fake_ai, set_role, set_setting, text_event

DISPATCHER = "Udispatcher-1"
BOSS = "Uboss-1"


def ingest(*events: dict) -> dict:
    return line_ingest.ingest_line_events(list(events), fetch_media=False)


def run_jobs() -> None:
    runner = ai_jobs.AiJobRunner()
    while runner.run_once():
        pass


def send(eid: str, text: str, *, group: str = GROUP, user: str = DISPATCHER, msg_id: str = "") -> None:
    """派車人在群組貼一則訊息，並讓 AI 工作佇列把它做完。"""
    ingest(text_event(eid, text, group=group, user=user, msg_id=msg_id or f"m-{eid}"))
    run_jobs()


def make_order(**changes) -> dict:
    data = {
        "customer": "測試客戶甲", "origin": "測試甲倉", "destination": "測試乙倉",
        "ship_date": clock.today().isoformat(), "stated_weight": 100, "stated_pieces": 2,
    }
    return service.create_order({**data, **changes})


def get_order(order_id: int) -> dict:
    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
    assert row
    return row


def trips_of(order_id: int) -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM trips WHERE order_id = ? ORDER BY seq", (order_id,))


def jobs() -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM ai_jobs ORDER BY id")


def outbox() -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM line_outbox ORDER BY id")


def audits(order_id: int) -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM audit_logs WHERE order_id = ? ORDER BY id", (order_id,))


def record(order_id: int, driver: str, fleet: str = "大車", message_id: str = "m-direct"):
    with db.transaction() as conn:
        return dispatch.record_dispatch(conn, order_id, driver, fleet, message_id)


@pytest.fixture()
def big_group(isolated_db, monkeypatch):
    """大車群、派車人已設定；AI 預設不應該被呼叫（被呼叫就會 AssertionError，工作會失敗）。"""
    set_role(GROUP, "大車")
    set_setting("派車人ID", DISPATCHER)
    fake_ai(monkeypatch, [])
    yield


# ---------------------------------------------------------------- 已派但未核對 → 「已派」欄
def test_dispatch_unverified_order_goes_to_dispatched_column(big_group):
    order = make_order()
    assert order["status"] == "pending_verify" and order["verified"] is False

    send("e-d1", "@測試阿明 測試客戶甲", msg_id="m-d1")

    after = get_order(order["id"])
    assert after["status"] == "dispatched_unacked"
    assert after["dispatched_unverified"] == 1 and after["verified"] == 0
    assert after["version"] == order["version"] + 1
    assert after["fleet_type"] == "大車"  # 原本「未指定」；派車代表已經轉到大車群
    [trip] = trips_of(order["id"])
    assert (trip["driver"], trip["status"], trip["assigned_by"]) == ("測試阿明", "dispatched", "line")
    assert trip["dispatch_message_id"] == "m-d1" and trip["dispatched_at"]
    assert (trip["trip_date"], trip["origin"], trip["destination"]) == (
        order["ship_date"], "測試甲倉", "測試乙倉")
    assert (trip["truck_type"], trip["fleet_type"], trip["executing_fleet"]) == ("", "大車", "大車")
    assert trip["reassigned_via_line"] == 0 and trip["previous_driver"] == ""
    assert jobs()[0]["result_note"] == f"對到 {order['order_no']}→測試阿明"
    [log] = [a for a in audits(order["id"]) if a["action"] == "line_dispatch"]
    assert log["actor"] == "LINE 機器人" and log["trip_id"] == trip["id"] and "測試阿明" in log["detail"]

    # 行政之後照樣核對：黃燈旗標清掉，狀態仍在「已派」欄
    verified = service.verify_order(order["id"], after["version"])
    assert verified["dispatched_unverified"] == 0 and verified["verified"] is True
    assert verified["status"] == "dispatched_unacked"


def test_dispatch_on_verified_clean_order_is_not_flagged(big_group):
    order = make_order()
    order = service.verify_order(order["id"], order["version"])
    send("e-ok", "@測試阿明 測試客戶甲")
    after = get_order(order["id"])
    assert after["status"] == "dispatched_unacked" and after["dispatched_unverified"] == 0
    assert after["verified"] == 1


def test_dispatch_alias_and_unknown_driver(big_group):
    drivers.create_driver({"name": "測試阿明", "aliases": "明哥"})
    first = make_order()
    second = make_order(customer="虛構食品乙", origin="虛構丙倉", destination="虛構丁倉")

    send("e-alias", "@明哥 測試客戶甲\n@路人乙 虛構食品乙")

    [trip1] = trips_of(first["id"])
    [trip2] = trips_of(second["id"])
    assert trip1["driver"] == "測試阿明"  # 別名對回本名
    assert trip2["driver"] == "路人乙"  # 不在名單：照原文記，不丟掉
    assert [d["name"] for d in drivers.list_drivers()] == ["測試阿明"]  # 不會自動加進名單
    assert jobs()[0]["result_note"] == (
        f"對到 {first['order_no']}→測試阿明、{second['order_no']}→路人乙")


def test_forward_without_driver_sets_fleet_only(isolated_db, monkeypatch):
    set_role(GROUP, "小車")
    set_setting("派車人ID", DISPATCHER)
    first = make_order()
    second = make_order(customer="測試客戶乙")
    # 兩張單都含「測試」，程式分不出來 → 交給 AI 選
    calls = fake_ai(monkeypatch, [{"order_ids": [str(first["id"])]}])

    send("e-fwd", "測試 12/10 09:00 提貨")

    assert len(calls) == 1
    after = get_order(first["id"])
    assert after["fleet_type"] == "小車"
    assert trips_of(first["id"]) == []  # 沒有 @ 司機：不新增車次
    assert after["dispatched_unverified"] == 0 and after["status"] == "pending_verify"
    assert after["version"] == first["version"] + 1
    assert get_order(second["id"])["fleet_type"] == "未指定"
    assert jobs()[0]["result_note"] == f"對到 {first['order_no']}（設為小車）"

    # 同一個車隊再轉貼一次：沒有任何變動
    fake_ai(monkeypatch, [{"order_ids": [str(first["id"])]}])
    send("e-fwd2", "測試 12/10 09:00 提貨再貼一次")
    assert get_order(first["id"])["version"] == after["version"]


# ---------------------------------------------------------------- 改派、補司機、多趟
def test_another_message_with_another_driver_adds_a_trip_and_keeps_the_first(big_group):
    """P0-5：另一則訊息派另一位司機，看不出是改派還是加車：原司機那趟保留，新增一趟標 reassigned_via_line，通知確認。"""
    set_setting("提醒對象ID", BOSS)
    order = make_order()
    send("e-r1", "@測試阿明 測試客戶甲", msg_id="m-r1")
    send("e-r2", "@測試小華 測試客戶甲", msg_id="m-r2")

    first, second = trips_of(order["id"])
    assert (first["driver"], first["dispatch_message_id"], first["reassigned_via_line"]) == ("測試阿明", "m-r1", 0)
    assert (second["driver"], second["seq"], second["status"]) == ("測試小華", 2, "dispatched")
    assert second["reassigned_via_line"] == 1 and second["previous_driver"] == ""  # 原司機沒有被取消
    assert second["dispatch_message_id"] == "m-r2" and second["acked_at"] is None
    assert jobs()[1]["result_note"] == f"對到 {order['order_no']}→測試小華（另派，原司機 測試阿明 那趟保留，請確認）"
    assert get_order(order["id"])["status"] == "dispatched_unacked"
    [push] = [m for m in outbox() if m["kind"] == "push"]
    assert push["target"] == BOSS and push["text"] == (
        f"{order['order_no']} 原本派給 測試阿明，LINE 又派給 測試小華：已新增一趟、測試阿明 那趟保留。"
        "請確認是改派還是加車，改派記得通知 測試阿明")


def test_same_driver_again_changes_nothing(big_group):
    order = make_order()
    send("e-s1", "@測試阿明 測試客戶甲")
    before = get_order(order["id"])
    send("e-s2", "@測試阿明 測試客戶甲")
    assert get_order(order["id"])["version"] == before["version"]
    assert len(trips_of(order["id"])) == 1
    assert "沒動" in jobs()[1]["result_note"]


def test_two_drivers_for_one_order_in_one_message_get_two_trips(big_group):
    order = make_order()
    send("e-two", "@測試阿明 測試客戶甲\n@測試小華 測試客戶甲", msg_id="m-two")
    first, second = trips_of(order["id"])
    # 同一則訊息派兩位司機是兩台車，不是「小華改派掉阿明」
    assert (first["driver"], second["driver"]) == ("測試阿明", "測試小華")
    assert (first["reassigned_via_line"], second["reassigned_via_line"]) == (0, 0)
    assert (first["previous_driver"], second["previous_driver"]) == ("", "")
    assert get_order(order["id"])["version"] == order["version"] + 2


@pytest.mark.parametrize("repost", [
    "@測試阿明 測試客戶甲\n@測試小華 測試客戶甲",  # 已派的司機在前
    "@測試小華 測試客戶甲\n@測試阿明 測試客戶甲",  # 新司機在前：結果不能因為順序不同而變成改派
])
def test_repost_adding_a_second_driver_is_not_a_reassign(big_group, repost):
    order = make_order()
    send("e-rp1", "@測試阿明 測試客戶甲", msg_id="m-rp1")
    [first] = trips_of(order["id"])
    version = get_order(order["id"])["version"]

    send("e-rp2", repost, msg_id="m-rp2")

    old_trip, new_trip = trips_of(order["id"])
    assert (old_trip["id"], old_trip["driver"]) == (first["id"], "測試阿明")  # 阿明那一趟還在
    assert new_trip["driver"] == "測試小華"
    assert (old_trip["reassigned_via_line"], new_trip["reassigned_via_line"]) == (0, 0)
    assert (old_trip["previous_driver"], new_trip["previous_driver"]) == ("", "")
    assert old_trip["status"] == new_trip["status"] == "dispatched"
    assert old_trip["dispatched_at"] == first["dispatched_at"]  # 阿明那一趟沒有被重新派
    # 兩趟都記成由這則訊息派／再確認：之後司機回「收到」找得到最近一則派車訊息（Task 11）
    assert old_trip["dispatch_message_id"] == new_trip["dispatch_message_id"] == "m-rp2"
    assert get_order(order["id"])["version"] == version + 1  # 只有新增小華那一趟改了母單
    assert "改派" not in jobs()[1]["result_note"]
    assert [a["action"] for a in audits(order["id"])].count("line_dispatch") == 2


def test_same_driver_again_only_records_the_new_message(big_group):
    order = make_order()
    record(order["id"], "測試阿明", message_id="m-1")
    before = get_order(order["id"])
    note, out = record(order["id"], "測試阿明", message_id="m-2")
    assert note.endswith("（已是這位司機，沒動）") and out == []
    [trip] = trips_of(order["id"])
    assert trip["dispatch_message_id"] == "m-2" and trip["driver"] == "測試阿明"
    assert trip["reassigned_via_line"] == 0 and trip["status"] == "dispatched"
    after = get_order(order["id"])
    assert after["version"] == before["version"] and after["status"] == before["status"]
    assert [a["action"] for a in audits(order["id"])].count("line_dispatch") == 1  # 沒有多寫派車紀錄


def test_pending_trip_without_driver_gets_the_driver(big_group):
    order = make_order()
    order = service.add_trip(order["id"], {"version": order["version"], "truck_type": "17T"})
    [empty] = order["trips"]
    assert empty["status"] == "pending" and empty["driver"] == ""

    send("e-fill", "@測試阿明 測試客戶甲", msg_id="m-fill")

    [trip] = trips_of(order["id"])
    assert trip["id"] == empty["id"]  # 填在原本那一趟，不另開
    assert (trip["driver"], trip["status"], trip["assigned_by"]) == ("測試阿明", "dispatched", "line")
    assert trip["truck_type"] == "17T" and trip["reassigned_via_line"] == 0
    assert trip["executing_fleet"] == "大車"  # 原本空白，補上實際執行的車隊
    assert trip["version"] == empty["version"] + 1


def test_new_driver_with_two_or_more_live_trips_adds_a_trip(big_group):
    order = make_order()
    assert record(order["id"], "測試阿明", message_id="m-1")[0].endswith("→測試阿明")
    record(order["id"], "測試小華", message_id="m-1")  # 同一則訊息 → 第二台車
    note, _ = record(order["id"], "測試大雄", message_id="m-2")
    assert note == f"{order['order_no']}→測試大雄"
    trips = trips_of(order["id"])
    assert [t["driver"] for t in trips] == ["測試阿明", "測試小華", "測試大雄"]
    assert [t["seq"] for t in trips] == [1, 2, 3]
    assert all(t["reassigned_via_line"] == 0 for t in trips)


# ---------------------------------------------------------------- 紅燈：照樣記錄，推播一次
def test_red_light_dispatch_notifies_once(big_group):
    set_setting("提醒對象ID", BOSS)
    order = make_order(stated_weight=-1)  # 總重不合理 → 紅燈
    assert order["unresolved_red_count"] == 1

    send("e-red1", "@測試阿明 測試客戶甲")
    send("e-red2", "@測試小華 測試客戶甲")

    after = get_order(order["id"])
    assert [t["driver"] for t in trips_of(order["id"])] == ["測試阿明", "測試小華"]  # 兩次都照樣記錄
    assert after["dispatched_unverified"] == 1 and after["red_dispatch_notified"] == 1
    assert after["status"] == "dispatched_unacked" and after["verified"] == 0
    pushes = [m["text"] for m in outbox() if m["kind"] == "push"]
    assert [t for t in pushes if "紅燈" in t] == [f"{order['order_no']} 有紅燈但已在 LINE 派給 測試阿明，請盡快核對"]
    assert len(pushes) == 2 and "LINE 又派給 測試小華" in pushes[1]  # 另派的確認通知（P0-5），不是第二次紅燈通知


def test_verified_order_with_a_red_light_is_flagged_and_stays_in_dispatched_column(big_group):
    """旗標的條件是「沒核對或有未解紅燈」：已核對、但派車時有紅燈的單也會標，才不會被 _sync 退回待核對。"""
    set_setting("提醒對象ID", BOSS)
    order = make_order()
    order = service.verify_order(order["id"], order["version"])
    with db.transaction() as conn:  # 核對之後資料被改壞（繞過看板的重算），派車時重算才發現紅燈
        db.update(conn, "orders", order["id"], {"stated_weight": -1})
    send("e-vred", "@測試阿明 測試客戶甲")
    after = get_order(order["id"])
    assert after["verified"] == 1 and after["dispatched_unverified"] == 1
    assert after["status"] == "dispatched_unacked" and after["red_dispatch_notified"] == 1
    assert [m["kind"] for m in outbox() if m["kind"] == "push"] == ["push"]


def test_dispatch_record_returns_notify_only_for_first_red_dispatch(big_group):
    order = make_order(stated_weight=-1)
    note, out = record(order["id"], "測試阿明", message_id="m-1")
    assert [(o.kind, o.text) for o in out] == [
        ("notify", f"{order['order_no']} 有紅燈但已在 LINE 派給 測試阿明，請盡快核對")]
    assert ["紅燈" in o.text for o in record(order["id"], "測試小華", message_id="m-2")[1]] == [False]  # 只剩另派確認


# ---------------------------------------------------------------- 取消／結案的單不動
def test_cancelled_order_not_redispatched(big_group):
    order = make_order()
    with db.transaction() as conn:
        db.update(conn, "orders", order["id"], {"status": "cancelled"})

    # 下筆時才發現已經取消（AI 配對的那幾秒裡被取消）：不動，note 寫原因
    note, out = record(order["id"], "測試阿明")
    assert "已取消" in note and order["order_no"] in note and out == []
    assert trips_of(order["id"]) == []
    cancelled = get_order(order["id"])
    assert cancelled["status"] == "cancelled" and cancelled["version"] == order["version"]
    assert [a["action"] for a in audits(order["id"])] == ["order_created"]

    # 取消的單本來就不會交給 AI 當候選；整則訊息沒對到單，工作照樣結案、什麼都沒改
    with db.reading() as conn:
        assert dispatch.open_orders_for_matching(conn, clock.today()) == []
    send("e-cancel", "@測試阿明 測試客戶甲")
    assert trips_of(order["id"]) == []
    [job] = jobs()
    assert job["status"] == "done" and job["result_note"] == "沒對到單；沒對到的行：@測試阿明 測試客戶甲"


@pytest.mark.parametrize("status", ["completed", "archived"])
def test_closed_order_not_redispatched(big_group, status):
    order = make_order()
    with db.transaction() as conn:
        db.update(conn, "orders", order["id"], {"status": status})
    note, out = record(order["id"], "測試阿明")
    assert "已結案" in note and out == []
    assert trips_of(order["id"]) == [] and get_order(order["id"])["version"] == order["version"]


def test_cancelled_is_closed_for_the_board(isolated_db):
    order = make_order()
    with db.transaction() as conn:
        db.update(conn, "orders", order["id"], {"status": "cancelled"})
    assert "cancelled" in service.CLOSED_STATUSES
    with pytest.raises(db.ConflictError) as err:
        service.update_order(order["id"], {"version": order["version"], "note": "事後修改"})
    assert err.value.code == "ORDER_CLOSED"
    with db.transaction() as conn:
        service._sync_order_status_from_trips(conn, order["id"])
    assert get_order(order["id"])["status"] == "cancelled"  # 狀態同步不會把已取消的單救回來


# ---------------------------------------------------------------- 看板自己的規則不變
def test_board_edit_of_verified_order_still_reverts(isolated_db):
    order = make_order()
    order = service.verify_order(order["id"], order["version"])
    order = service.add_trip(order["id"], {"version": order["version"], "driver": "測試阿明"})
    assert order["status"] == "dispatched_unacked" and order["dispatched_unverified"] == 0

    edited = service.update_order(order["id"], {"version": order["version"], "stated_weight": -1})
    assert edited["unresolved_red_count"] == 1
    assert edited["status"] == "pending_verify" and edited["verified"] is False  # 舊行為不變


def test_board_edit_of_line_dispatched_order_is_not_sent_back_to_pending_verify(big_group):
    order = make_order()
    send("e-edit", "@測試阿明 測試客戶甲")
    current = get_order(order["id"])
    edited = service.update_order(order["id"], {"version": current["version"], "stated_weight": -1})
    assert edited["unresolved_red_count"] == 1
    # 司機已經拿到派車訊息：看板改單後走既有的「異動待通知」，不會把單退回待核對
    assert edited["status"] == "changed_notify" and edited["dispatched_unverified"] == 1
    assert edited["verified"] is False


def test_unverified_flag_does_not_hide_an_order_without_dispatched_trip(isolated_db):
    """旗標只在「真的有車次派出去了」時才讓未核對的單留在已派欄。"""
    order = make_order()
    with db.transaction() as conn:
        db.update(conn, "orders", order["id"], {"dispatched_unverified": 1, "status": "ready_dispatch"})
        service._sync_order_status_from_trips(conn, order["id"])
    assert get_order(order["id"])["status"] == "pending_verify"


# ---------------------------------------------------------------- 候選單
def days_ago(days: int) -> str:
    return (clock.today() - timedelta(days=days)).isoformat()


def test_open_orders_for_matching_filters_and_shape(isolated_db):
    today = clock.today()
    keep = make_order(pickup_time="09:00", quantity_text="4 件／9,495 KG")
    undated = make_order(customer="無日期單", ship_date="")
    edge = make_order(customer="昨天的單", ship_date=days_ago(1))
    old = make_order(customer="太舊的單", ship_date=days_ago(2))
    ahead = make_order(customer="三天後單", ship_date=days_ago(-3))
    far = make_order(customer="太遠的單", ship_date=days_ago(-4))
    cancelled = make_order(customer="取消單")
    closed = make_order(customer="結案單")
    for order, status in ((cancelled, "cancelled"), (closed, "completed")):
        with db.transaction() as conn:
            db.update(conn, "orders", order["id"], {"status": status})

    with db.reading() as conn:
        found = dispatch.open_orders_for_matching(conn, today)
    assert [o["id"] for o in found] == [str(keep["id"]), str(undated["id"]), str(edge["id"]), str(ahead["id"])]
    assert str(old["id"]) not in [o["id"] for o in found] and str(far["id"]) not in [o["id"] for o in found]
    assert found[0] == {
        "id": str(keep["id"]), "date": today.isoformat(), "time": "09:00", "customer": "測試客戶甲",
        "from": "測試甲倉", "to": "測試乙倉", "qty": "4 件／9,495 KG", "assigned": False,
    }
    record(keep["id"], "測試阿明")
    with db.reading() as conn:
        assert dispatch.open_orders_for_matching(conn, today)[0]["assigned"] is True  # 已派過司機
    assert found[1]["date"] == ""  # 沒有日期的單也要能配（日期可能還沒補）


# ---------------------------------------------------------------- 工作處理程式
def test_empty_match_finishes_job_without_touching_the_board(big_group):
    order = make_order()
    send("e-none", "@阿明 完全無關的字")
    [job] = jobs()
    assert job["status"] == "done"
    assert job["result_note"] == "沒對到單；沒對到的行：@阿明 完全無關的字"
    assert get_order(order["id"])["version"] == order["version"]
    assert trips_of(order["id"]) == [] and audits(order["id"])[-1]["action"] == "order_created"


def test_unmatched_lines_are_listed_after_matches(isolated_db, monkeypatch):
    set_role(GROUP, "大車")
    set_setting("派車人ID", DISPATCHER)
    order = make_order()
    # 第二段的司機名「測試小華」含「測試」，會被當成候選線索 → AI 判斷都不是
    calls = fake_ai(monkeypatch, [{"order_ids": []}])
    send("e-mix", "@測試阿明 測試客戶甲\n@測試小華 沒有人認識的客戶")
    assert len(calls) == 1
    assert jobs()[0]["result_note"] == f"對到 {order['order_no']}→測試阿明；沒對到的行：@測試小華 沒有人認識的客戶"


def test_nonexistent_order_id_from_ai_is_skipped_silently(big_group, monkeypatch):
    order = make_order()
    with db.transaction() as conn:
        assert dispatch.record_dispatch(conn, 99999, "測試阿明", "大車", "m-x") == ("", [])
    monkeypatch.setattr(bot_ai, "match_dispatch", lambda text, open_orders, day=None: {
        "matches": [{"order_id": "99999", "drivers": ["測試阿明"]},
                    {"order_id": str(order["id"]), "drivers": ["測試阿明"]}],
        "unmatched": []})
    send("e-ghost", "@測試阿明 測試客戶甲")
    [job] = jobs()
    assert job["status"] == "done" and job["result_note"] == f"對到 {order['order_no']}→測試阿明"

    monkeypatch.setattr(bot_ai, "match_dispatch", lambda text, open_orders, day=None: {
        "matches": [{"order_id": "99999", "drivers": ["測試阿明"]}], "unmatched": []})
    send("e-ghost2", "@測試阿明 測試客戶甲")
    assert jobs()[1]["result_note"] == "沒對到單"


def test_handler_applies_once_even_if_called_twice(big_group):
    order = make_order()
    ingest(text_event("e-twice", "@測試阿明 測試客戶甲", user=DISPATCHER))
    job = ai_jobs.claim_next()
    assert dispatch.handle_dispatch_job(job) == []
    version = get_order(order["id"])["version"]
    assert dispatch.handle_dispatch_job(job) == []  # 工作已結案 → finish_in 回 False，什麼都不做
    assert get_order(order["id"])["version"] == version and len(trips_of(order["id"])) == 1


def test_handler_applies_everything_in_one_transaction(big_group, monkeypatch):
    first = make_order()
    second = make_order(customer="虛構食品乙", origin="虛構丙倉", destination="虛構丁倉")
    real = dispatch.record_dispatch
    seen = []

    def failing(conn, order_id, *args, **kwargs):
        seen.append(order_id)
        if len(seen) == 2:
            raise RuntimeError("寫第二張單時出錯")
        return real(conn, order_id, *args, **kwargs)

    monkeypatch.setattr(dispatch, "record_dispatch", failing)
    ingest(text_event("e-atomic", "@測試阿明 測試客戶甲\n@測試小華 虛構食品乙", user=DISPATCHER))
    runner = ai_jobs.AiJobRunner()
    runner.run_once()
    # 整個交易復原：第一張單也沒被寫入，工作放回佇列等重試
    assert trips_of(first["id"]) == [] and trips_of(second["id"]) == []
    assert get_order(first["id"])["version"] == first["version"]
    assert jobs()[0]["status"] == "pending" and jobs()[0]["attempts"] == 1


def test_app_main_registers_dispatch_handler(isolated_db):
    from app import main  # noqa: F401  匯入 main 就會註冊 dispatch 的處理程式

    assert ai_jobs.HANDLERS["dispatch"] is dispatch.handle_dispatch_job


# ---------------------------------------------------------------- 訊息分類與回覆
def test_dispatcher_reply_counts_drivers(big_group):
    ingest(text_event("e-three", "@測試阿明 測試客戶甲\n@測試小華 虛構食品乙\n@測試大雄 另一張單", user=DISPATCHER))
    [reply] = [m for m in outbox() if m["kind"] == "reply"]
    assert reply["text"] == "✅ 收到派車訊息（3 位司機），配對中"
    assert [(j["type"], j["group_role"], j["user_id"]) for j in jobs()] == [("dispatch", "大車", DISPATCHER)]

    ingest(text_event("e-none", "轉貼的叫車原文，沒有 at", user=DISPATCHER))
    ingest(text_event("e-mid", "盤貨給 @杰宏 一下", user=DISPATCHER))  # 行中間的 @ 不算司機
    texts = [m["text"] for m in outbox() if m["kind"] == "reply"]
    assert texts[1:] == ["✅ 收到派車訊息，配對中", "✅ 收到派車訊息，配對中"]


def test_dispatcher_reply_uses_reply_token_and_event_time(isolated_db, monkeypatch):
    set_role(GROUP, "小車")
    set_setting("派車人ID", DISPATCHER)
    seen: list[list[line_send.Outgoing]] = []
    monkeypatch.setattr(line_send, "deliver", lambda msgs: seen.append(list(msgs)))
    ingest(text_event("e-small", "@測試阿明 測試客戶甲", user=DISPATCHER, ts_ms=1765000123000))
    [[reply]] = seen
    assert (reply.kind, reply.reply_token, reply.event_ms) == ("reply", "rt-e-small", 1765000123000)
    assert [(j["type"], j["group_role"]) for j in jobs()] == [("dispatch", "小車")]


def test_message_without_user_id_but_with_at_goes_to_the_inbox(big_group):
    """P0-5：電腦版 LINE 沒帶 userId，分不出是不是派車人：不排 AI、不自動記司機，進收件匣並通知提醒對象。"""
    set_setting("提醒對象ID", BOSS)
    with_at = text_event("e-noid", "@測試阿明 測試客戶甲")
    with_at["source"].pop("userId")
    without_at = text_event("e-noid2", "好的，一般聊天")
    without_at["source"].pop("userId")
    ingest(with_at, without_at)
    assert jobs() == []
    row = line_ingest.get_event("e-noid")
    assert row["status"] == "pending" and "沒有發話人 ID" in row["note"]
    [push] = outbox()
    assert push["kind"] == "push" and push["text"] == (
        "大車群有 @ 司機的訊息但 LINE 沒給發話人 ID，沒有自動記派車，請到收件匣確認：「@測試阿明 測試客戶甲」")


def test_non_dispatcher_text_is_not_a_dispatch(big_group):
    ingest(text_event("e-other", "@測試阿明 好的收到", user="Uother-1"))
    assert jobs() == []
    # 非派車人的叫車文字是 F2 建單，不是派車
    ingest(text_event("e-other2", "客戶：測試客戶甲\n提貨：12/10 09:00 測試甲倉", user="Uother-1"))
    assert [j["type"] for j in jobs()] == ["order"]


def test_duplicate_event_enqueues_one_dispatch_job(big_group):
    event = text_event("e-dup", "@測試阿明 測試客戶甲", user=DISPATCHER)
    ingest(event)
    assert ingest(event)["duplicates"] == 1
    assert len(jobs()) == 1


# ---------------------------------------------------------------- P0-5：訊息日、同客戶多天、@ 的 userId、配對失敗
def test_prefer_nearest_day_keeps_only_the_closest_day_per_customer():
    day = clock.today()
    iso = lambda n: (day + timedelta(days=n)).isoformat()  # noqa: E731
    cands = [
        {"id": "1", "customer": "測試客戶甲", "date": iso(-1)},
        {"id": "2", "customer": "測試客戶甲", "date": iso(1)},  # 一樣近（差一天）：取之後的那天
        {"id": "3", "customer": "測試客戶甲", "date": iso(3)},
        {"id": "4", "customer": "測試客戶乙", "date": iso(2)},  # 別家客戶不受影響
        {"id": "5", "customer": "測試客戶甲", "date": ""},  # 沒日期的照留
    ]
    assert [o["id"] for o in bot_ai.prefer_nearest_day(cands, day)] == ["2", "4", "5"]
    assert bot_ai.prefer_nearest_day(cands, None) == cands


def test_dispatch_prompt_carries_the_message_day_and_the_assigned_flag(isolated_db, monkeypatch):
    set_role(GROUP, "大車")
    set_setting("派車人ID", DISPATCHER)
    make_order(customer="測試光電 一廠")
    make_order(customer="測試光電 二廠")
    calls = fake_ai(monkeypatch, [{"order_ids": []}])
    with clock.at("2026-12-03T18:00:00"):
        ingest(text_event("e-day", "@測試阿明 測試光電", user=DISPATCHER))
    with clock.at("2026-12-04T08:00:00"):
        run_jobs()
    system, user, _schema = calls[0]
    assert "這則派車訊息是 2026/12/03 送出的" in system
    assert '"assigned": false' in user


def test_same_customer_on_two_days_only_the_nearest_day_is_shown_to_the_ai(big_group, monkeypatch):
    today = clock.today()
    near = make_order(customer="測試晨光鏡業", ship_date=today.isoformat())
    later = make_order(customer="測試晨光鏡業", ship_date=(today + timedelta(days=2)).isoformat())
    calls = fake_ai(monkeypatch, [{"order_ids": [str(near["id"]), str(later["id"])]}])
    send("e-near", "@測試阿明 測試晨光鏡業")
    _system, user, _schema = calls[0]
    assert f'"id": "{near["id"]}"' in user and f'"id": "{later["id"]}"' not in user
    assert [t["driver"] for t in trips_of(near["id"])] == ["測試阿明"]
    assert trips_of(later["id"]) == []  # AI 選了不在候選裡的單也不收


def test_a_written_date_is_matched_as_written_not_to_the_nearest_day(big_group, monkeypatch):
    today = clock.today()
    near = make_order(customer="測試晨光鏡業", ship_date=today.isoformat())
    later_day = today + timedelta(days=2)
    later = make_order(customer="測試晨光鏡業", ship_date=later_day.isoformat())
    calls = fake_ai(monkeypatch, [{"order_ids": [str(later["id"])]}])
    send("e-dated", f"@測試阿明 {later_day.month}/{later_day.day} 測試晨光鏡業")
    _system, user, _schema = calls[0]
    assert f'"id": "{near["id"]}"' in user and f'"id": "{later["id"]}"' in user  # 寫明日期：兩天都給 AI 看
    assert [t["driver"] for t in trips_of(later["id"])] == ["測試阿明"]


def test_mention_user_id_maps_to_the_roster_name(big_group):
    with db.transaction() as conn:
        drivers.ensure(conn, "王大明", "Udriver-wang")
    order = make_order()
    event = text_event("e-mention", "@阿明哥 測試客戶甲", user=DISPATCHER)
    event["message"]["mention"] = {"mentionees": [{"index": 0, "length": 4, "userId": "Udriver-wang", "type": "user"}]}
    ingest(event)
    with db.reading() as conn:
        stored = db.one(conn, "SELECT mentions_json FROM line_events WHERE event_id = 'e-mention'")["mentions_json"]
    assert json.loads(stored) == [{"user_id": "Udriver-wang", "text": "@阿明哥"}]
    run_jobs()
    [trip] = trips_of(order["id"])
    assert trip["driver"] == "王大明"  # LINE 暱稱「阿明哥」不在名單上，用 userId 對回本名


def test_dispatch_job_that_keeps_failing_goes_to_the_inbox(isolated_db, monkeypatch):
    set_role(GROUP, "大車")
    set_setting("派車人ID", DISPATCHER)
    set_setting("提醒對象ID", BOSS)
    make_order()
    make_order(customer="測試客戶甲 二廠")
    fake_ai(monkeypatch, [ValueError("壞輸出")] * 3)
    ingest(text_event("e-dfail", "@測試阿明 測試客戶", user=DISPATCHER))
    run_jobs()
    [job] = jobs()
    assert job["status"] == "error"
    row = line_ingest.get_event("e-dfail")
    assert row["status"] == "pending" and "派車訊息 AI 配對失敗" in row["note"]
    [push] = [m for m in outbox() if m["kind"] == "push"]
    assert "派車訊息 AI 配對失敗" in push["text"] and "「@測試阿明 測試客戶」" in push["text"]
