"""AI 正確率統計（spec 5.8）：核對時比對 AI 原值、機器人派車被看板改掉司機、`GET /api/stats/ai-accuracy`（全為虛構資料）。"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import ai_stats, clock, db, dispatch, main, service

pytestmark = pytest.mark.usefixtures("isolated_db")


def ai_fields(**changes) -> dict:
    """機器人建單當下的欄位（同 `bot_apply.order_fields` 的看板欄位名，含不在比對範圍的欄位）。"""
    fields = {
        "customer": "測試客戶甲", "origin": "測試甲倉", "destination": "測試乙倉",
        "ship_date": clock.today().isoformat(), "pickup_time": "08:00",
        "delivery_date": clock.today().isoformat(), "delivery_time": "14:00",
        "quantity_text": "2 件／100 KG", "stated_pieces": 2, "stated_weight": 100,
        "note": "", "urgent": False, "missing_fields": "", "fleet_type": "未指定",
        "source": "line_text", "source_text": "虛構原文", "source_group_role": "專車",
        "source_message_id": "m-1", "source_user_id": "Utest", "created_by": "ai",
    }
    return {**fields, **changes}


def ai_order(**changes) -> dict:
    """模擬機器人建單：`ai_original_json` 存建單當下的欄位。"""
    fields = ai_fields(**changes)
    return service.create_order({**fields, "ai_original_json": json.dumps(fields, ensure_ascii=False)}, actor="LINE 機器人")


def manual_order(**changes) -> dict:
    fields = ai_fields(**changes)
    fields.update(created_by="manual", source="manual")
    return service.create_order(fields)


def verify(order: dict, actor: str = "測試行政") -> dict:
    return service.verify_order(order["id"], order["version"], actor=actor)


def reviews(kind: str = "") -> list[dict]:
    with db.reading() as conn:
        sql = "SELECT * FROM ai_reviews" + (" WHERE kind = ?" if kind else "") + " ORDER BY id"
        return db.rows(conn, sql, (kind,) if kind else ())


def bot_dispatch(order_id: int, driver: str) -> int:
    """機器人在 LINE 上把單派給司機，回傳車次 id。"""
    with db.transaction() as conn:
        dispatch.record_dispatch(conn, order_id, driver, "大車", "m-dispatch")
    with db.reading() as conn:
        return db.one(conn, "SELECT id FROM trips WHERE order_id = ?", (order_id,))["id"]


# ---------------------------------------------------------------- 讀單正確率
def test_unchanged_verify_counts_as_correct():
    verify(ai_order())

    orders = ai_stats.accuracy(7)["orders"]
    assert orders["reviewed"] == 1 and orders["unchanged"] == 1
    assert orders["unchanged_pct"] == 100
    assert orders["by_field"] == []
    [row] = reviews("order")
    assert (row["changed_fields"], row["after_dispatch"], row["actor"]) == ("", 0, "測試行政")
    assert row["order_id"] and row["trip_id"] is None


def test_edited_fields_counted():
    order = ai_order()
    order = service.update_order(order["id"], {"version": order["version"], "delivery_time": "16:30"})
    verify(order)

    orders = ai_stats.accuracy(7)["orders"]
    assert orders["reviewed"] == 1 and orders["unchanged"] == 0 and orders["unchanged_pct"] == 0
    assert orders["by_field"][0] == {"field": "delivery_time", "label": "交貨時間", "count": 1}
    assert reviews("order")[0]["changed_fields"] == "delivery_time"


def test_by_field_sorted_by_count_then_field_order():
    first = ai_order()
    first = service.update_order(first["id"], {
        "version": first["version"], "delivery_time": "16:30", "customer": "虛構客戶乙", "urgent": True})
    verify(first)
    second = ai_order()
    second = service.update_order(second["id"], {
        "version": second["version"], "delivery_time": "09:00", "note": "改過"})
    verify(second)
    verify(ai_order())  # 沒改的一張

    orders = ai_stats.accuracy(7)["orders"]
    assert orders["reviewed"] == 3 and orders["unchanged"] == 1 and orders["unchanged_pct"] == 33.3
    # 交貨時間 2 次最多；其餘各 1 次，依 COMPARED_FIELDS 的順序（客戶、注意事項、急單）
    assert orders["by_field"] == [
        {"field": "delivery_time", "label": "交貨時間", "count": 2},
        {"field": "customer", "label": "客戶", "count": 1},
        {"field": "note", "label": "注意事項", "count": 1},
        {"field": "urgent", "label": "急單", "count": 1},
    ]


def test_field_labels_match_spec():
    assert ai_stats.COMPARED_FIELDS == (
        "customer", "origin", "destination", "ship_date", "pickup_time",
        "delivery_date", "delivery_time", "quantity_text", "note", "urgent")
    assert [ai_stats.FIELD_LABELS[f] for f in ai_stats.COMPARED_FIELDS] == [
        "客戶", "取貨地點", "交貨地點", "取貨日期", "取貨時間", "交貨日期", "交貨時間", "貨量", "注意事項", "急單"]


def test_only_first_verify_counted():
    order = verify(ai_order())
    verify(order, actor="另一位行政")

    assert ai_stats.accuracy(7)["orders"]["reviewed"] == 1
    assert [r["actor"] for r in reviews("order")] == ["測試行政"]


def test_edit_after_first_verify_is_not_counted():
    order = verify(ai_order())
    order = service.update_order(order["id"], {"version": order["version"], "customer": "虛構客戶乙"})
    verify(order)

    orders = ai_stats.accuracy(7)["orders"]
    assert orders["reviewed"] == 1 and orders["unchanged"] == 1  # 第一次核對時沒改，之後的修改不回頭算


def test_manual_orders_ignored():
    verify(manual_order())
    verify(service.create_order(ai_fields(created_by="excel", source="asus_excel")))

    assert reviews() == []
    orders = ai_stats.accuracy(7)["orders"]
    assert orders["reviewed"] == 0 and orders["unchanged_pct"] is None and orders["by_field"] == []


def test_auto_release_is_not_a_review():
    fields = ai_fields()
    data = {**fields, "ai_original_json": json.dumps(fields, ensure_ascii=False),
            "auto_verify_if_clean": True, "auto_verify_actor": "自動放行"}
    order = service.create_order(data, actor="LINE 機器人")
    assert order["verified"] is True and order["verified_by"] == "自動放行"  # 沒有紅燈，直接放行

    assert reviews() == []
    assert ai_stats.accuracy(7)["orders"]["reviewed"] == 0


def test_urgent_compares_as_boolean():
    plain = ai_order(urgent=0)
    verify(plain)  # 原值 0、目前 0
    flagged = ai_order(urgent="")
    flagged = service.update_order(flagged["id"], {"version": flagged["version"], "urgent": True})
    verify(flagged)  # 原值 ''（不急）、改成急單

    assert [r["changed_fields"] for r in reviews("order")] == ["", "urgent"]


def test_only_fields_present_in_original_are_compared():
    fields = {"customer": "測試客戶甲", "origin": "測試甲倉", "destination": "測試乙倉",
              "ship_date": clock.today().isoformat(), "stated_weight": 100, "stated_pieces": 2,
              "created_by": "ai", "delivery_time": "14:00"}
    order = service.create_order({**fields, "ai_original_json": json.dumps({"customer": "測試客戶甲"})})
    order = service.update_order(order["id"], {"version": order["version"], "delivery_time": "18:00"})
    verify(order)

    assert reviews("order")[0]["changed_fields"] == ""  # 原值裡沒有 delivery_time，不比


def test_values_compared_after_stripping_whitespace():
    original = ai_fields(customer="　測試客戶甲 ", note=None)
    order = service.create_order({**original, "ai_original_json": json.dumps(original, ensure_ascii=False)})
    verify(order)

    assert reviews("order")[0]["changed_fields"] == ""


@pytest.mark.parametrize("bad_json", ["", "not json", "[1, 2]", "null", '"text"'])
def test_bad_original_json_skips_recording_and_verify_still_works(bad_json):
    fields = ai_fields()
    order = service.create_order({**fields, "ai_original_json": bad_json})
    verified = verify(order)

    assert verified["verified"] is True
    assert reviews() == []


def test_recording_failure_never_breaks_verify(monkeypatch):
    order = ai_order()

    def boom(*_args, **_kwargs):
        raise RuntimeError("壞掉了")

    monkeypatch.setattr(ai_stats, "_changed_fields", boom)
    verified = verify(order)

    assert verified["verified"] is True and verified["status"] == "ready_dispatch"
    assert reviews() == []


def test_after_dispatch_flag_when_dispatched_before_verify():
    order = ai_order()
    bot_dispatch(order["id"], "測試阿明")  # LINE 上先派了，單還沒核對 → dispatched_unverified
    with db.reading() as conn:
        current = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order["id"],))
    assert current["dispatched_unverified"] == 1
    verify(current)

    [row] = reviews("order")
    assert row["after_dispatch"] == 1  # 核對時旗標已經清掉了，記的是核對前的狀態
    with db.reading() as conn:
        assert db.one(conn, "SELECT dispatched_unverified FROM orders WHERE id = ?", (order["id"],))[
            "dispatched_unverified"] == 0


def test_period_filter():
    with clock.at("2026-11-20T10:00:00"):
        old = ai_order()
        verify(old)
    with clock.at("2026-12-02T08:00:00"):  # 距離「現在」25 小時
        recent = ai_order()
        verify(recent)

    with clock.at("2026-12-03T09:00:00"):
        assert ai_stats.accuracy(7)["orders"]["reviewed"] == 1
        assert ai_stats.accuracy(14)["orders"]["reviewed"] == 2
        assert ai_stats.accuracy(30)["orders"]["reviewed"] == 2
        assert ai_stats.accuracy(1)["orders"]["reviewed"] == 0
        assert ai_stats.accuracy(2)["orders"]["reviewed"] == 1


# ---------------------------------------------------------------- 派車配對
def board_swap(trip_id: int, new_driver: str) -> dict:
    """看板上換司機的實際流程：兩階段換車（`update_trip` 不允許直接換掉已派的司機）。"""
    service.initiate_handoff(trip_id, new_driver)
    return service.confirm_cancel_ack(trip_id)


def test_dispatch_correction():
    order = verify(ai_order())
    trip_id = bot_dispatch(order["id"], "測試阿明")
    assert ai_stats.accuracy(7)["dispatch"] == {"matched": 1, "corrected": 0, "corrected_pct": 0}

    board_swap(trip_id, "測試阿華")

    result = ai_stats.accuracy(7)["dispatch"]
    assert result["matched"] == 1 and result["corrected"] == 1 and result["corrected_pct"] == 100
    [row] = reviews("dispatch")
    assert (row["order_id"], row["trip_id"], row["actor"]) == (order["id"], trip_id, "內勤調度員")


def test_update_trip_cannot_swap_a_dispatched_driver():
    order = verify(ai_order())
    trip_id = bot_dispatch(order["id"], "測試阿明")

    with pytest.raises(db.ConflictError) as exc:
        service.update_trip(trip_id, {"driver": "測試阿華"})  # 看板擋下直接換司機，所以更正是在兩階段換車記的

    assert exc.value.code == "HANDOFF_REQUIRED"
    assert reviews("dispatch") == []


def test_dispatch_correction_recorded_even_when_new_driver_stays_on_standby():
    order = ai_order()  # 還沒核對：新司機只能待命，司機欄先清空
    trip_id = bot_dispatch(order["id"], "測試阿明")

    board_swap(trip_id, "測試阿華")

    with db.reading() as conn:
        trip = db.one(conn, "SELECT * FROM trips WHERE id = ?", (trip_id,))
    assert trip["driver"] == "" and trip["dispatched_at"] is None and trip["assigned_by"] == "line"
    # dispatched_at 被清成 NULL 了，這一趟仍要留在 matched 裡（被更正的車次不能從分母消失）
    assert ai_stats.accuracy(7)["dispatch"] == {"matched": 1, "corrected": 1, "corrected_pct": 100}


def test_matched_includes_trip_dispatched_before_period_but_corrected_in_it():
    with clock.at("2026-11-20T10:00:00"):
        order = ai_order()
        trip_id = bot_dispatch(order["id"], "測試阿明")
    with clock.at("2026-12-02T10:00:00"):
        board_swap(trip_id, "測試阿華")  # 沒核對：新司機待命，dispatched_at 清成 NULL

    with clock.at("2026-12-03T09:00:00"):
        assert ai_stats.accuracy(7)["dispatch"] == {"matched": 1, "corrected": 1, "corrected_pct": 100}
        assert ai_stats.accuracy(30)["dispatch"] == {"matched": 1, "corrected": 1, "corrected_pct": 100}
    with clock.at("2026-12-20T09:00:00"):  # 派車和更正都在期間之外
        assert ai_stats.accuracy(7)["dispatch"] == {"matched": 0, "corrected": 0, "corrected_pct": None}


def test_trip_dispatched_and_corrected_in_period_counts_once_in_matched():
    order = verify(ai_order())  # 核對過：換司機後 dispatched_at 是新的時間，仍在期間內
    trip_id = bot_dispatch(order["id"], "測試阿明")
    board_swap(trip_id, "測試阿華")
    other = verify(ai_order())
    bot_dispatch(other["id"], "測試阿美")

    assert ai_stats.accuracy(7)["dispatch"] == {"matched": 2, "corrected": 1, "corrected_pct": 50}


def test_corrected_never_exceeds_matched():
    """更正紀錄對應的車次不是 LINE 派的（或已不存在）就不算：corrected 一定是 matched 的子集。"""
    order = verify(manual_order())
    board_trip = service.add_trip(order["id"], {"driver": "測試阿明", "truck_type": "26T 大車"})["trips"][0]["id"]
    with db.transaction() as conn:
        ai_stats.record_dispatch_correction(conn, {"id": board_trip, "order_id": order["id"], "assigned_by": "line",
                                                    "driver": "測試阿明"}, "測試阿華", "測試行政")
        ai_stats.record_dispatch_correction(conn, {"id": 9999, "order_id": 1, "assigned_by": "line",
                                                    "driver": "測試阿明"}, "測試阿華", "測試行政")

    assert ai_stats.accuracy(7)["dispatch"] == {"matched": 0, "corrected": 0, "corrected_pct": None}


def test_board_assigned_trip_swap_is_not_a_correction():
    order = verify(manual_order())
    detail = service.add_trip(order["id"], {"driver": "測試阿明", "truck_type": "26T 大車"})
    trip_id = detail["trips"][0]["id"]
    assert detail["trips"][0]["assigned_by"] == "board"

    board_swap(trip_id, "測試阿華")

    assert reviews("dispatch") == []
    assert ai_stats.accuracy(7)["dispatch"]["matched"] == 0


def test_record_dispatch_correction_rules():
    line_trip = {"id": 7, "order_id": 3, "assigned_by": "line", "driver": "測試阿明"}

    def count() -> int:
        return len(reviews("dispatch"))

    with db.transaction() as conn:
        ai_stats.record_dispatch_correction(conn, {**line_trip, "driver": ""}, "測試阿華", "甲")  # 原本沒司機
        ai_stats.record_dispatch_correction(conn, line_trip, "  測試阿明 ", "甲")  # 去掉空白後沒變
        ai_stats.record_dispatch_correction(conn, {**line_trip, "assigned_by": "board"}, "測試阿華", "甲")
        ai_stats.record_dispatch_correction(conn, None, "測試阿華", "甲")  # 壞資料不丟例外
    assert count() == 0

    with db.transaction() as conn:
        ai_stats.record_dispatch_correction(conn, line_trip, "測試阿華", "測試行政")
        ai_stats.record_dispatch_correction(conn, line_trip, "測試阿美", "測試行政")  # 每次改一列
    assert count() == 2


def test_corrected_counts_each_trip_once():
    order = verify(ai_order())
    trip_id = bot_dispatch(order["id"], "測試阿明")
    board_swap(trip_id, "測試阿華")
    board_swap(trip_id, "測試阿美")

    assert len(reviews("dispatch")) == 2  # 每次改都記一列
    assert ai_stats.accuracy(7)["dispatch"]["corrected"] == 1  # 但同一趟只算被改過一次


def test_no_dispatch_gives_none_pct():
    assert ai_stats.accuracy(7) == {
        "orders": {"reviewed": 0, "unchanged": 0, "unchanged_pct": None, "by_field": []},
        "dispatch": {"matched": 0, "corrected": 0, "corrected_pct": None},
    }


def test_matched_only_counts_line_trips_in_period():
    with clock.at("2026-11-20T10:00:00"):
        old = ai_order()
        bot_dispatch(old["id"], "測試阿明")
    with clock.at("2026-12-02T10:00:00"):
        recent = ai_order()
        bot_dispatch(recent["id"], "測試阿明")
        board = verify(manual_order())
        service.add_trip(board["id"], {"driver": "測試阿華", "truck_type": "26T 大車"})  # 看板派的不算

    with clock.at("2026-12-03T09:00:00"):
        assert ai_stats.accuracy(7)["dispatch"]["matched"] == 1
        assert ai_stats.accuracy(30)["dispatch"]["matched"] == 2


# ---------------------------------------------------------------- API
def test_ai_accuracy_endpoint():
    verify(ai_order())
    with TestClient(main.app) as client:
        body = client.get("/api/stats/ai-accuracy").json()
        assert client.get("/api/stats/ai-accuracy", params={"days": 30}).json() == ai_stats.accuracy(30)
        assert client.get("/api/stats/ai-accuracy", params={"days": 365}).status_code == 200
        assert client.get("/api/stats/ai-accuracy", params={"days": 0}).status_code == 422
        assert client.get("/api/stats/ai-accuracy", params={"days": 366}).status_code == 422
        assert client.get("/api/stats/ai-accuracy", params={"days": "abc"}).status_code == 422
    assert body == ai_stats.accuracy(7)  # 預設 7 天
    assert body["orders"]["reviewed"] == 1 and body["orders"]["unchanged_pct"] == 100
