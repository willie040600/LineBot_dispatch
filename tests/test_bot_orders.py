"""LINE 叫車訊息自動建單（F1、F2、F8）、訊息分類與核對模式測試（全為虛構資料）。"""
from __future__ import annotations

import json

import pytest

from app import ai_draft, ai_jobs, bot_ai, bot_apply, clock, db, line_ingest, line_send, service
from conftest import GROUP, USER, fake_ai, set_role, set_setting, text_event

ORDER_MSG = "客戶：測試光電 A\n提貨：12/10 09:00 測試甲倉\n交貨：測試乙倉\n貨量：4 件／9,495 KG"
# 12/10 是週四，寫成週一 → 護欄「日期與星期不符」亮紅燈
RED_MSG = "客戶：測試光電 B\n提貨：12/10 (週一) 09:00 測試甲倉\n交貨：測試乙倉\n貨量：2 件／800 KG"


def ai_order(**changes) -> dict:
    order = {
        "customer": "測試光電 A", "pickup_date": "2026/12/10", "pickup_time": "09:00", "pickup_place": "測試甲倉",
        "delivery_date": "", "delivery_time": "", "delivery_place": "測試乙倉",
        "quantity": "4 件／9,495 KG", "notes": "", "urgent": False, "missing": [],
    }
    order.update(changes)
    return order


def ai_result(*orders: dict) -> dict:
    return {"orders": [dict(o) for o in orders]}


def ingest(*events: dict) -> dict:
    return line_ingest.ingest_line_events(list(events), fetch_media=False)


def run_jobs() -> None:
    runner = ai_jobs.AiJobRunner()
    while runner.run_once():
        pass


def event_row(eid: str) -> dict:
    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM line_events WHERE event_id = ?", (eid,))
    assert row, eid
    return row


def jobs() -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM ai_jobs ORDER BY id")


def orders() -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM orders ORDER BY id")


def outbox() -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM line_outbox ORDER BY id")


def audit_actors(order_id: int) -> list[str]:
    with db.reading() as conn:
        return [r["actor"] for r in db.rows(conn, "SELECT actor FROM audit_logs WHERE order_id = ?", (order_id,))]


@pytest.fixture()
def bot_db(isolated_db):
    set_role(GROUP, "專車")
    yield


# ---------------------------------------------------------------- 專車／華碩群建單
def test_order_text_in_special_group_creates_pending_verify_order(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order())])
    result = ingest(text_event("e-order", ORDER_MSG, msg_id="m-order"))
    assert result["auto"] == 1 and result["pending"] == 0
    assert event_row("e-order")["status"] == "auto"
    queued = jobs()
    assert [(j["type"], j["group_role"], j["message_id"], j["user_id"]) for j in queued] == [
        ("order", "專車", "m-order", USER)]

    run_jobs()
    [order] = orders()
    assert order["status"] == "pending_verify" and order["verified"] == 0
    assert order["created_by"] == "ai" and order["source_message_id"] == "m-order"
    assert order["source_group_role"] == "專車" and order["source_user_id"] == USER
    assert (order["customer"], order["origin"], order["destination"]) == ("測試光電 A", "測試甲倉", "測試乙倉")
    assert order["ship_date"] == "2026-12-10" and order["pickup_time"] == "09:00"
    assert order["quantity_text"] == "4 件／9,495 KG"
    assert (order["stated_pieces"], order["stated_weight"]) == (4, 9495)
    assert order["fleet_type"] == "未指定" and order["source_text"] == ORDER_MSG
    assert json.loads(order["ai_original_json"])["customer"] == "測試光電 A"
    assert audit_actors(order["id"]) == ["LINE 機器人"]
    assert jobs()[0]["status"] == "done"
    assert outbox() == []  # 專車群不回覆，沒有缺資料也不私訊


@pytest.mark.parametrize("quantity, weight", [
    ("4 件／120 Kg", 120), ("300kgs", 300), ("2 板 1,500 KG", 1500), ("80 公斤", 80), ("4 件", None),
])
def test_weight_unit_is_case_insensitive(quantity, weight):
    """final review Minor 8：「Kg」「kgs」也要讀得到重量，不然會亮缺重量紅燈、自動放行也不放行。"""
    job = {"group_role": "專車", "text": "", "message_id": "", "user_id": ""}
    assert bot_apply.order_fields({"quantity": quantity}, job)["stated_weight"] == weight


def test_auto_release_mode_skips_verify_when_clean(bot_db, monkeypatch):
    set_setting("核對模式", "自動放行")
    fake_ai(monkeypatch, [
        ai_result(ai_order()),
        ai_result(ai_order(customer="測試光電 B", quantity="2 件／800 KG")),
    ])
    ingest(text_event("e-clean", ORDER_MSG), text_event("e-red", RED_MSG))
    run_jobs()

    clean, red = orders()
    assert clean["status"] == "ready_dispatch" and clean["verified"] == 1
    assert clean["verified_by"] == "自動放行"
    # 建單紀錄仍是 LINE 機器人建的，另外一列核對紀錄記「自動放行」（final review Minor 1）
    assert audit_actors(clean["id"]) == ["LINE 機器人", "自動放行"]
    with db.reading() as conn:
        actions = [r["action"] for r in db.rows(conn, "SELECT action FROM audit_logs WHERE order_id = ? ORDER BY id",
                                                (clean["id"],))]
    assert actions == ["order_created", "order_verified"]

    # 有紅燈（日期與星期不符）→ 照樣停在待核對
    assert red["status"] == "pending_verify" and red["verified"] == 0 and red["verified_by"] == ""
    assert any(f["level"] == "red" for f in json.loads(red["guardrails_json"]))
    assert audit_actors(red["id"]) == ["LINE 機器人"]


def test_same_event_twice_creates_one_order(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order()), ai_result(ai_order())])
    event = text_event("e-dup", ORDER_MSG)
    ingest(event)
    again = ingest(event)
    assert again["duplicates"] == 1 and len(jobs()) == 1

    job = ai_jobs.claim_next()
    assert bot_apply.handle_order_job(job) == []
    assert bot_apply.handle_order_job(job) == []  # 工作已結案 → finish_in 回 False，什麼都不做
    assert len(orders()) == 1


def test_one_message_with_two_trips_creates_two_orders(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(), ai_order(customer="測試光電 C", pickup_place="測試丙倉"))])
    # 訊息要真的寫了第二趟的客戶和地點：AI 讀出來的客戶、地點不在原文裡，會被換成原文最像的那一段
    ingest(text_event("e-two", ORDER_MSG + "\n客戶：測試光電 C\n提貨：12/10 10:00 測試丙倉", msg_id="m-two"))
    run_jobs()
    created = orders()
    assert [o["customer"] for o in created] == ["測試光電 A", "測試光電 C"]
    assert {o["source_message_id"] for o in created} == {"m-two"}
    assert "#" in jobs()[0]["result_note"]


def test_no_orders_read_still_finishes_job(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result()])
    ingest(text_event("e-none", "客戶說謝謝，明天再聯絡"))
    run_jobs()
    assert orders() == []
    [job] = jobs()
    assert job["status"] == "done" and "沒有讀到訂單" in job["result_note"]


def test_zero_orders_from_a_message_that_looks_like_an_order_goes_to_the_inbox(bot_db, monkeypatch):
    """P0-4：AI 讀出 0 筆，原文卻寫了月/日和地點、貨量：不能只記「沒有讀到」就結案，進收件匣並通知提醒對象。"""
    set_setting("提醒對象ID", "Uboss-1")
    fake_ai(monkeypatch, [ai_result()])
    ingest(text_event("e-zero", ORDER_MSG))
    run_jobs()
    assert orders() == []
    row = event_row("e-zero")
    assert row["status"] == "pending" and "AI 讀出 0 筆" in row["note"]
    [job] = jobs()
    assert job["status"] == "done" and "已放進收件匣" in job["result_note"]
    [push] = [m for m in outbox() if m["kind"] == "push"]
    assert push["target"] == "Uboss-1" and "客戶：測試光電 A" in push["text"]


@pytest.mark.parametrize("text, strong", [
    ("提貨：12/10 測試甲倉", True),
    ("12/10 4 件", True),
    ("12/10 再聯絡", False),  # 只有日期
    ("提貨地點：測試甲倉 4 板", False),  # 沒有月/日
])
def test_strong_order_signal_needs_a_date_and_a_place_or_quantity(text, strong):
    from datetime import date

    assert bot_ai.strong_order_signal(text, date(2026, 12, 3)) is strong


def test_order_job_that_keeps_failing_goes_to_the_inbox(bot_db, monkeypatch):
    """P0-4：讀單失敗滿 3 次變 error，叫車訊息進收件匣並通知，不能停在「已排進 AI 讀單」。"""
    set_setting("提醒對象ID", "Uboss-1")
    fake_ai(monkeypatch, [ai_draft.AiBadOutput("壞輸出")] * 3)
    ingest(text_event("e-fail", ORDER_MSG))
    run_jobs()
    [job] = jobs()
    assert job["status"] == "error"
    row = event_row("e-fail")
    assert row["status"] == "pending" and "AI 讀單失敗" in row["note"]
    [push] = [m for m in outbox() if m["kind"] == "push"]
    assert "AI 讀單失敗" in push["text"] and "客戶：測試光電 A" in push["text"]


def test_retry_after_the_message_was_converted_by_hand_does_not_create_a_second_order(bot_db, monkeypatch):
    """讀單失敗進收件匣 → 人轉單 → 又有人在 AI 工作清單按重試：不能再建一張。"""
    calls = fake_ai(monkeypatch, [ai_draft.AiBadOutput("壞輸出")] * 3)
    ingest(text_event("e-fail", ORDER_MSG))
    run_jobs()
    [job] = jobs()
    manual = service.create_order({"customer": "測試光電 A", "line_event_id": "e-fail"})
    assert event_row("e-fail")["status"] == "converted"

    ai_jobs.retry(job["id"])
    run_jobs()

    assert [o["id"] for o in orders()] == [manual["id"]]
    [job] = jobs()
    assert job["status"] == "done" and job["result_note"] == f"這則訊息已經轉成單（{manual['order_no']}），不重複建單"
    assert len(calls) == 3  # 重試時沒有再問 AI


def test_message_converted_while_the_ai_was_reading_is_not_built_twice(bot_db, monkeypatch):
    def read_and_meanwhile_convert(text, role, today, **kwargs):
        service.create_order({"customer": "測試光電 A", "line_event_id": "e-race"})
        return ai_result(ai_order())

    monkeypatch.setattr(bot_ai, "read_orders", read_and_meanwhile_convert)
    ingest(text_event("e-race", ORDER_MSG))
    run_jobs()
    assert len(orders()) == 1
    assert "不重複建單" in jobs()[0]["result_note"]


def test_relative_date_is_read_against_the_day_the_message_was_sent(bot_db, monkeypatch):
    """P0-3：晚上傳的叫車、AI 隔天早上才讀：「明天」是訊息隔天，不是讀的隔天。"""
    calls = fake_ai(monkeypatch, [ai_result(ai_order(pickup_date="2026/12/04"))])
    with clock.at("2026-12-03T22:00:00"):
        ingest(text_event("e-late", "客戶：測試光電 A\n提貨：明天 09:00 測試甲倉\n交貨：測試乙倉"))
    with clock.at("2026-12-04T08:00:00"):
        run_jobs()
    system, _user, _schema = calls[0]
    assert "2026/12/03" in system  # 提示詞的「今天」是訊息日
    [order] = orders()
    assert order["ship_date"] == "2026-12-04"


def test_missing_fields_push_to_poster(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_place="", missing=["交貨地點"]))])
    ingest(text_event("e-miss", ORDER_MSG))
    run_jobs()
    [order] = orders()
    assert order["missing_fields"] == "交貨地點"
    [push] = [m for m in outbox() if m["kind"] == "push"]
    assert push["target"] == USER
    assert push["text"].startswith(order["order_no"]) and "缺：交貨地點" in push["text"]
    assert "【異動】" in push["text"]


def test_urgent_order_notifies(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order())])
    ingest(text_event("e-urgent", "今日臨時趟\n" + ORDER_MSG))
    run_jobs()
    [order] = orders()
    assert order["urgent"] == 1
    notices = [m for m in outbox() if m["kind"] == "notify"]
    assert len(notices) == 1
    assert notices[0]["text"] == f"【急單】{order['order_no']} 測試光電 A 2026/12/10 09:00 測試甲倉 → 測試乙倉"


def test_asus_summary_text_skipped_in_excel_mode(isolated_db):
    set_role(GROUP, "華碩")
    summary = "11/20 材積／簽單張數\n測試經銷甲 12才 3張\n測試經銷乙 8才 2張"
    ingest(text_event("e-asus", summary))
    row = event_row("e-asus")
    assert row["status"] == "auto" and "Excel" in row["note"]
    assert jobs() == []

    # 華碩建單來源改成「文字」→ 同樣的彙總交給 AI 讀單
    set_setting("華碩建單來源", "文字")
    ingest(text_event("e-asus-text", summary))
    assert event_row("e-asus-text")["status"] == "auto"
    assert [(j["type"], j["group_role"]) for j in jobs()] == [("order", "華碩")]


# ---------------------------------------------------------------- 大車／小車群
def test_big_group_non_dispatcher_order_sets_fleet_and_replies(isolated_db, monkeypatch):
    set_role(GROUP, "大車")
    set_setting("派車人ID", "Udispatcher-1, Udispatcher-2")
    fake_ai(monkeypatch, [ai_result(ai_order())])
    ingest(text_event("e-big", ORDER_MSG))
    assert event_row("e-big")["status"] == "auto"
    [reply] = outbox()
    assert reply["kind"] == "reply" and reply["text"] == "✅ 收到叫車訊息，建單中"

    run_jobs()
    [order] = orders()
    assert order["fleet_type"] == "大車" and order["source_group_role"] == "大車"


def test_big_group_reply_uses_reply_token_and_event_time(isolated_db, monkeypatch):
    set_role(GROUP, "小車")
    seen: list[list[line_send.Outgoing]] = []
    monkeypatch.setattr(line_send, "deliver", lambda msgs: seen.append(list(msgs)))
    ingest(text_event("e-small", ORDER_MSG, ts_ms=1765000123000))
    [[reply]] = seen
    assert (reply.kind, reply.reply_token, reply.event_ms) == ("reply", "rt-e-small", 1765000123000)


def test_dispatcher_text_in_big_group_is_a_dispatch_not_an_order(isolated_db):
    set_role(GROUP, "大車")
    set_setting("派車人ID", "Udispatcher-1")
    ingest(text_event("e-disp", "@測試司機甲\n客戶：測試光電 A 10:00", user="Udispatcher-1"))
    # 含「客戶」也不是叫車：派車人的文字走 F3 派車配對（Task 9）
    assert [j["type"] for j in jobs()] == ["dispatch"] and event_row("e-disp")["status"] == "auto"
    # 司機回報完成（非派車人，含「完成」）也不是叫車
    ingest(text_event("e-done", "測試光電 A 客戶 完成", user="Udriver-1"))
    assert [j["type"] for j in jobs()] == ["dispatch"]  # 沒有多排任何工作


# ---------------------------------------------------------------- 其他訊息維持看板原本的行為
def test_images_still_go_to_inbox(bot_db):
    image = text_event("e-img", "")
    image["message"] = {"id": "m-img", "type": "image", "contentProvider": {"type": "line"}}
    result = ingest(image)
    assert result["pending"] == 1
    assert event_row("e-img")["status"] == "pending"
    assert jobs() == []


def test_unrelated_chat_ignored(bot_db):
    ingest(text_event("e-chat", "好的謝謝"))
    assert jobs() == []
    assert event_row("e-chat")["status"] != "auto"


def test_join_records_group_name(isolated_db, monkeypatch):
    monkeypatch.setattr(line_send, "group_name", lambda group_id: "測試-專車" if group_id == "Cjoined-1" else "")
    join = {"type": "join", "timestamp": 1765000000500, "webhookEventId": "e-join", "replyToken": "rt-join",
            "source": {"type": "group", "groupId": "Cjoined-1"}}
    ingest(join)
    with db.reading() as conn:
        group = db.one(conn, "SELECT * FROM line_groups WHERE group_id = 'Cjoined-1'")
    assert group["name"] == "測試-專車" and group["role"] == "ignored"
    assert event_row("e-join")["status"] == "ignored"


# ---------------------------------------------------------------- 看板 API：新欄位與華碩角色
def test_api_accepts_new_order_fields_and_asus_role(isolated_db):
    from fastapi.testclient import TestClient

    from app import main

    assert ai_jobs.HANDLERS["order"] is bot_apply.handle_order_job  # main 匯入 bot_apply 就註冊好
    with TestClient(main.app) as client:
        created = client.post("/api/orders", json={
            "customer": "測試貨主丙", "origin": "測試甲倉", "destination": "測試乙倉", "ship_date": "2026-12-10",
            "pickup_time": "09:00", "delivery_date": "2026-12-11", "quantity_text": "3 板", "urgent": True,
        })
        assert created.status_code == 201, created.text
        order = created.json()
        assert (order["pickup_time"], order["delivery_date"], order["quantity_text"], order["urgent"]) == (
            "09:00", "2026-12-11", "3 板", 1)
        assert order["created_by"] == "manual"

        patched = client.patch(f"/api/orders/{order['id']}", json={
            "version": order["version"], "delivery_time": "14:00前", "urgent": False})
        assert patched.status_code == 200, patched.text
        assert (patched.json()["delivery_time"], patched.json()["urgent"]) == ("14:00前", 0)

        ingest(text_event("e-asus-group", "你好", group="Casus-group"))
        res = client.patch("/api/line/groups/Casus-group", json={"role": "華碩"})
        assert res.status_code == 200 and res.json()["role"] == "華碩"


# ---------------------------------------------------------------- 華碩日期順延
@pytest.mark.parametrize(("defer", "expected"), [("是", "2026-12-14"), ("否", "2026-12-11")])
def test_asus_text_order_defers_to_next_workday(isolated_db, monkeypatch, defer, expected):
    set_role(GROUP, "華碩")
    set_setting("華碩建單來源", "文字")
    set_setting("華碩日期順延", defer)
    # 2026/12/11 是週五 → 順延到下週一 12/14
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試經銷甲", pickup_date="2026/12/11", pickup_time="",
                                             pickup_place="", delivery_place="", quantity="12才 3張"))])
    with clock.at("2026-12-03T09:00:00"):  # 標題只有月日：年份取自「今天」，固定今天才不會過了年底就對不上
        ingest(text_event("e-asus-defer", "12/11 材積／簽單張數\n測試經銷甲 12才 3張"))
        run_jobs()
    [order] = orders()
    assert order["ship_date"] == expected
    assert json.loads(order["ai_original_json"])["ship_date"] == expected


def test_asus_heading_date_applied_before_workday_shift(isolated_db, monkeypatch):
    # AI 把日期填成今天（2026/12/03）：先用標題的 12/11 取代，再順延到下一個工作日（週五 → 週一）
    set_role(GROUP, "華碩")
    set_setting("華碩建單來源", "文字")
    set_setting("華碩日期順延", "是")
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試經銷甲", pickup_date="2026/12/03", pickup_time="",
                                             pickup_place="", delivery_place="", quantity="12才 3張"))])
    with clock.at("2026-12-03T09:00:00"):
        ingest(text_event("e-asus-heading", "12/11 材積／簽單張數\n測試經銷甲 12才 3張"))
        run_jobs()
    [order] = orders()
    assert order["ship_date"] == "2026-12-14"
    assert json.loads(order["ai_original_json"])["ship_date"] == "2026-12-14"


def test_place_not_in_text_shows_check_flag_on_order(bot_db, monkeypatch):
    # AI 讀出的取貨地點在原文裡找不到：單照建，「缺資料」欄出現「取貨地點請核對」
    fake_ai(monkeypatch, [ai_result(ai_order(pickup_place="高雄市鳳山區某某路 9 號"))])
    ingest(text_event("e-place-flag", ORDER_MSG))
    run_jobs()
    [order] = orders()
    assert order["origin"] == "高雄市鳳山區某某路 9 號"
    assert order["missing_fields"] == "取貨地點請核對"


@pytest.mark.parametrize(("field", "value", "flag"), [
    ("pickup_place", "高雄市鳳山區某某路 9 號", "取貨地點請核對"),
    ("delivery_place", "屏東縣潮州鎮虛構街 7 號", "交貨地點請核對"),
    ("customer", "完全不同的公司名", "客戶名稱請核對"),
])
def test_check_flag_blocks_auto_release(bot_db, monkeypatch, field, value, flag):
    # 核對模式 = 自動放行：沒有紅燈的單直接進待派車；但原文對不上的客戶、地點（「…請核對」）要停在待核對，由人看過
    set_setting("核對模式", "自動放行")
    fake_ai(monkeypatch, [ai_result(ai_order(**{field: value})), ai_result(ai_order(missing=["交貨日期"]))])
    ingest(text_event("e-flagged", ORDER_MSG), text_event("e-plain", ORDER_MSG))
    run_jobs()

    flagged, plain = orders()
    assert flagged["missing_fields"] == flag
    assert flagged["status"] == "pending_verify" and flagged["verified"] == 0 and flagged["verified_by"] == ""
    assert audit_actors(flagged["id"]) == ["LINE 機器人"]
    # 一般的缺資料（沒有「請核對」）照舊：沒有紅燈就自動放行
    assert plain["missing_fields"] == "交貨日期"
    assert plain["status"] == "ready_dispatch" and plain["verified"] == 1 and plain["verified_by"] == "自動放行"


def test_next_workday_skips_weekend():
    from datetime import date

    from app import clock

    assert clock.next_workday(date(2026, 12, 10)) == date(2026, 12, 11)  # 週四 → 週五
    assert clock.next_workday(date(2026, 12, 11)) == date(2026, 12, 14)  # 週五 → 週一
    assert clock.next_workday(date(2026, 12, 12)) == date(2026, 12, 14)  # 週六 → 週一
