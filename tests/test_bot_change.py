"""LINE 回覆原訊息【異動】【取消】（F7）測試（全為虛構資料）。"""
from __future__ import annotations

import io
import json
from datetime import datetime

import pytest

from app import ai_draft, ai_jobs, ai_stats, bot_apply, bot_router, clock, db, dispatch, line_ingest, service
from conftest import GROUP, USER, fake_ai, set_role, set_setting, text_event

ORIGINAL_MSG = "客戶：測試光電\n提貨：12/10 09:00 測試甲倉\n交貨：測試乙倉\n貨量：4 件／9,495 KG"
CHANGE_TEXT = "【異動】交貨時間改 15:00前"
CHANGE_TEXT_TWO = "【異動】測試光電 A 交貨時間改 15:00前，測試光電 B 改 16:00前"  # 好幾張原單：依客戶對單
BOSS = "Uboss-1"


def ai_order(**changes) -> dict:
    order = {
        "customer": "", "pickup_date": "", "pickup_time": "", "pickup_place": "",
        "delivery_date": "", "delivery_time": "", "delivery_place": "",
        "quantity": "", "notes": "", "urgent": False, "missing": [],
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


def reply(eid: str, text: str, quoted: str = "m-orig", **kwargs) -> dict:
    return ingest(text_event(eid, text, quoted=quoted, **kwargs))


def make_orders(count: int = 2, *, msg_id: str = "m-orig", role: str = "專車", **changes) -> list[dict]:
    """模擬「一則訊息建了好幾張單」：每張單都記同一個 source_message_id。"""
    created = []
    for i in range(count):
        data = {
            "customer": f"測試光電 {'ABC'[i]}", "origin": "測試甲倉", "destination": "測試乙倉",
            "ship_date": "2026-12-10", "pickup_time": "09:00", "quantity_text": "4 件／9,495 KG",
            "stated_pieces": 4, "stated_weight": 9495, "source": "line_text", "source_text": ORIGINAL_MSG,
            "source_group_role": role, "source_message_id": msg_id, "source_user_id": USER, "created_by": "ai",
        }
        created.append(service.create_order({**data, **changes}))
    return created


def get_order(order_id: int) -> dict:
    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
    assert row
    return row


def trips_of(order_id: int) -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM trips WHERE order_id = ? ORDER BY seq", (order_id,))


def audits(order_id: int) -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM audit_logs WHERE order_id = ? ORDER BY id", (order_id,))


def event_row(eid: str) -> dict:
    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM line_events WHERE event_id = ?", (eid,))
    assert row, eid
    return row


def jobs() -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM ai_jobs ORDER BY id")


def outbox() -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM line_outbox ORDER BY id")


def line_ms(taipei: str) -> int:
    """台北時間 → LINE 事件的 timestamp（epoch 毫秒）：訊息日（相對日期、寫「12/11」的年份）以它為準。"""
    return int(datetime.fromisoformat(taipei).replace(tzinfo=clock.TAIPEI).timestamp() * 1000)


def dispatch_to(order_id: int, driver: str, message_id: str = "m-d") -> None:
    with db.transaction() as conn:
        dispatch.record_dispatch(conn, order_id, driver, "大車", message_id)


@pytest.fixture()
def bot_db(isolated_db):
    set_role(GROUP, "專車")
    set_setting("提醒對象ID", BOSS)
    yield


# ---------------------------------------------------------------- 【取消】
def test_cancel_reply_saying_all_cancels_every_order_from_message(bot_db, monkeypatch):
    # 完整走一遍：原訊息 → AI 建兩張單 → 回覆原訊息寫【取消】「全部」
    fake_ai(monkeypatch, [ai_result(
        ai_order(customer="測試光電 A", pickup_date="2026/12/10", pickup_place="測試甲倉", delivery_place="測試乙倉"),
        ai_order(customer="測試光電 B", pickup_date="2026/12/10", pickup_place="測試甲倉", delivery_place="測試丙倉"),
    )])
    ingest(text_event("e-orig", ORIGINAL_MSG, msg_id="m-orig"))
    run_jobs()
    with db.reading() as conn:
        first, second = db.rows(conn, "SELECT * FROM orders ORDER BY id")

    result = reply("e-cancel", "【取消】客戶不要了，全部取消")
    assert result["auto"] == 1 and result["reply_noted"] == 0
    after = [get_order(first["id"]), get_order(second["id"])]
    assert [o["status"] for o in after] == ["cancelled", "cancelled"]
    assert [o["version"] for o in after] == [first["version"] + 1, second["version"] + 1]
    for order in after:
        [log] = [a for a in audits(order["id"]) if a["action"] == "line_cancel"]
        assert log["actor"] == "LINE 機器人"

    [msg] = [m for m in outbox() if m["kind"] == "reply"]
    assert msg["text"] == f"已取消 {first['order_no']}、{second['order_no']}"
    row = event_row("e-cancel")
    assert row["status"] == "auto" and first["order_no"] in row["note"] and second["order_no"] in row["note"]
    assert jobs()[-1]["type"] == "order"  # 取消不排 AI 工作


def test_cancel_dispatched_notifies(bot_db):
    [order] = make_orders(1)
    dispatch_to(order["id"], "測試阿明")

    reply("e-cancel", "【取消】")

    assert get_order(order["id"])["status"] == "cancelled"
    [push] = [m for m in outbox() if m["kind"] == "push"]
    assert push["target"] == BOSS
    assert push["text"] == f"{order['order_no']} 已取消，原本派給 測試阿明，記得通知司機"
    # 車次狀態沒有「取消」可用（schema 不動），車次留在原狀態；母單已取消，看板與配對都以母單為準
    assert [t["status"] for t in trips_of(order["id"])] == ["dispatched"]


def test_cancel_notify_lists_only_open_trip_drivers(bot_db):
    [order] = make_orders(1)
    dispatch_to(order["id"], "測試甲司機", "m-d1")
    with db.transaction() as conn:
        conn.execute("UPDATE trips SET status = 'completed' WHERE order_id = ?", (order["id"],))
    dispatch_to(order["id"], "測試乙司機", "m-d2")
    dispatch_to(order["id"], "測試丙司機", "m-d2")

    reply("e-cancel", "【取消】")

    [push] = [m for m in outbox() if m["kind"] == "push"]
    assert push["text"] == f"{order['order_no']} 已取消，原本派給 測試乙司機、測試丙司機，記得通知司機"


def test_cancel_without_driver_still_tells_the_reminder_target_in_one_message(bot_db):
    first, second = make_orders(2)
    reply("e-cancel", "【取消】全部")
    assert [get_order(o["id"])["status"] for o in (first, second)] == ["cancelled", "cancelled"]
    assert sorted(m["kind"] for m in outbox()) == ["push", "reply"]
    [push] = [m for m in outbox() if m["kind"] == "push"]
    assert push["target"] == BOSS
    assert push["text"] == (f"LINE【取消】已取消 {first['order_no']} 測試光電 A、{second['order_no']} 測試光電 B"
                            "（還沒派司機）")


# P0-1：原訊息建了好幾張單，【取消】只取消有點名的；沒點名就一張都不動，進收件匣
def test_cancel_names_one_customer_and_only_that_order_is_cancelled(bot_db):
    first, second, third = make_orders(3)

    reply("e-cancel", "【取消】測試光電 B 不用來了")

    assert [get_order(o["id"])["status"] == "cancelled" for o in (first, second, third)] == [False, True, False]
    row = event_row("e-cancel")
    assert row["status"] == "auto"
    assert row["note"] == f"取消 {second['order_no']}；沒點名、沒動：{first['order_no']}、{third['order_no']}"
    [msg] = [m for m in outbox() if m["kind"] == "reply"]
    assert msg["text"] == f"已取消 {second['order_no']}"


def test_cancel_by_a_unique_name_fragment(bot_db):
    first = make_orders(1, customer="晨光鏡業股份有限公司")[0]
    second = make_orders(1, customer="測試精密")[0]

    reply("e-cancel", "【取消】晨光那趟取消")

    assert get_order(first["id"])["status"] == "cancelled"
    assert get_order(second["id"])["status"] != "cancelled"


def test_cancel_filtered_by_the_written_date(bot_db):
    first, second = make_orders(2)
    with db.transaction() as conn:
        conn.execute("UPDATE orders SET ship_date = '2026-12-11' WHERE id = ?", (second["id"],))

    reply("e-cancel", "【取消】12/11 那趟不用了", ts_ms=line_ms("2026-12-04T09:00:00"))

    assert get_order(first["id"])["status"] != "cancelled"
    assert get_order(second["id"])["status"] == "cancelled"


def test_cancel_that_names_nothing_cancels_nothing_and_goes_to_the_inbox(bot_db):
    first, second = make_orders(2)

    result = reply("e-cancel", "【取消】客戶不要了")

    assert result["pending"] == 1
    assert [get_order(o["id"])["status"] == "cancelled" for o in (first, second)] == [False, False]
    row = event_row("e-cancel")
    assert row["status"] == "pending" and "沒寫是哪一張，一張都沒取消" in row["note"]
    [push] = [m for m in outbox() if m["kind"] == "push"]
    assert push["target"] == BOSS
    assert first["order_no"] in push["text"] and second["order_no"] in push["text"]
    assert "「【取消】客戶不要了」" in push["text"]
    [msg] = [m for m in outbox() if m["kind"] == "reply"]
    assert msg["text"] == bot_apply.CANCEL_WHICH_HINT


def test_cancel_skips_completed_and_already_cancelled(bot_db):
    done, open_one = make_orders(2)
    with db.transaction() as conn:
        conn.execute("UPDATE orders SET status = 'completed' WHERE id = ?", (done["id"],))

    reply("e-cancel", "【取消】")
    assert get_order(done["id"])["status"] == "completed"
    assert get_order(done["id"])["version"] == done["version"]
    assert get_order(open_one["id"])["status"] == "cancelled"
    [msg] = [m for m in outbox() if m["kind"] == "reply"]
    assert msg["text"] == f"已取消 {open_one['order_no']}"  # 結案的單沒動，不列進回覆
    assert done["order_no"] in event_row("e-cancel")["note"]  # 但 note 有記下略過了誰

    # 再取消一次：取消過的單不算原單了，剩下已結案的那張照樣不動，也沒有第二句「已取消」
    reply("e-cancel-2", "【取消】")
    assert event_row("e-cancel-2")["note"] == f"取消：原單都已結案，沒動（{done['order_no']}）"
    assert get_order(done["id"])["status"] == "completed"
    assert len([m for m in outbox() if m["kind"] == "reply"]) == 1

    # 回覆的訊息根本沒建過單：不是 F7，交回看板原本的規則（專車群的文字 → 收件匣）
    assert reply("e-cancel-3", "【取消】", quoted="m-nothing")["pending"] == 1


def test_cancel_only_completed_orders_changes_nothing(bot_db):
    [done] = make_orders(1)
    with db.transaction() as conn:
        conn.execute("UPDATE orders SET status = 'completed' WHERE id = ?", (done["id"],))
    reply("e-cancel", "【取消】")
    assert get_order(done["id"])["status"] == "completed"
    assert outbox() == []  # 什麼都沒取消 → 不回「已取消」
    assert done["order_no"] in event_row("e-cancel")["note"]


def test_asus_change_that_moves_the_date_is_applied(isolated_db, monkeypatch):
    """華碩原單的標題是 12/4；【異動】改成 12/8 出車，結果就是 12/8（標題規則不能把它改回 12/4）。"""
    set_role(GROUP, "華碩")
    set_setting("華碩日期順延", "否")
    fake_ai(monkeypatch, [ai_result(ai_order(pickup_date="2026/12/08"))])
    [order] = make_orders(1, role="華碩", ship_date="2026-12-04", source_text="12/4 材積\n測試經銷甲 12才 3張")
    with clock.at("2026-12-03T09:00:00"):
        reply("e-change", "【異動】改 12/8 出車")
        run_jobs()
    assert get_order(order["id"])["ship_date"] == "2026-12-08"


def test_asus_group_change_no_reply(isolated_db, monkeypatch):
    """華碩群的【取消】與【異動】都不回覆（華碩群只有機器人和調度，不吵）。"""
    set_role(GROUP, "華碩")
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試光電 A", delivery_place="測試丁倉"))])
    [first, second] = make_orders(2, role="華碩")

    reply("e-change", "【異動】測試光電 A 交貨改測試丁倉")
    run_jobs()
    assert get_order(first["id"])["destination"] == "測試丁倉"

    reply("e-cancel", "【取消】全部")
    assert [get_order(o["id"])["status"] for o in (first, second)] == ["cancelled", "cancelled"]
    assert [m for m in outbox() if m["kind"] == "reply"] == []


def test_cancel_wins_when_both_words_present(bot_db):
    [order] = make_orders(1)
    reply("e-both", "【異動】【取消】這張不用了")
    assert get_order(order["id"])["status"] == "cancelled"
    assert jobs() == []


# ---------------------------------------------------------------- 原訊息還在 AI 排隊（單還沒建好）
# 試跑時真的發生過：同一批裡原訊息和 6 秒後的【取消】一起拉進來，回覆處理時讀單工作還沒做完，找不到單，
# 掉進收件匣，單後來才建出來、沒有被取消。【異動】一樣；本機 AI 沒開、工作排隊時一定會這樣。
ORIGINAL_READ = {"customer": "測試光電", "pickup_date": "2026/12/10", "pickup_time": "09:00", "pickup_place": "測試甲倉",
                 "delivery_place": "測試乙倉", "quantity": "4 件／9,495 KG"}


def all_orders() -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM orders ORDER BY id")


def test_cancel_waits_for_pending_order_job(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(**ORIGINAL_READ))])
    ingest(text_event("e-orig", ORIGINAL_MSG, msg_id="m-orig"))  # 讀單工作排著，單還沒建
    assert all_orders() == []

    result = reply("e-cancel", "【取消】客戶不要了")
    assert result["auto"] == 1 and result["pending"] == 0  # 不掉進收件匣
    row = event_row("e-cancel")
    assert row["status"] == "auto" and "原訊息還在 AI 排隊，讀完後取消" in row["note"]
    assert [j["type"] for j in jobs()] == ["order", "change"]  # 排在讀單工作後面（佇列依編號先進先出）
    [msg] = [m for m in outbox() if m["kind"] == "reply"]
    assert msg["text"] == "收到，原訊息還在 AI 排隊，讀完後取消"

    run_jobs()
    [order] = all_orders()
    assert order["status"] == "cancelled"
    [log] = [a for a in audits(order["id"]) if a["action"] == "line_cancel"]
    assert log["actor"] == "LINE 機器人"
    row = event_row("e-cancel")
    assert row["status"] == "auto" and order["order_no"] in row["note"]
    assert [j["status"] for j in jobs()] == ["done", "done"]


def test_cancel_waits_for_running_order_job(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(**ORIGINAL_READ))])
    ingest(text_event("e-orig", ORIGINAL_MSG, msg_id="m-orig"))
    running = ai_jobs.claim_next()  # 執行緒已經領走，AI 還在讀
    assert running and running["type"] == "order"

    assert reply("e-cancel", "【取消】")["auto"] == 1
    assert bot_apply.handle_order_job(running) == []  # 讀完、建單
    run_jobs()
    [order] = all_orders()
    assert order["status"] == "cancelled"


def test_waiting_cancel_stays_behind_order_job_while_ai_is_offline(bot_db, monkeypatch):
    # 本機 AI 沒開：讀單工作放回佇列，排在它後面的【取消】不會搶先被做掉（佇列依編號先進先出）
    fake_ai(monkeypatch, [ai_draft.AiUnavailable("沒開"), ai_result(ai_order(**ORIGINAL_READ))])
    ingest(text_event("e-orig", ORIGINAL_MSG, msg_id="m-orig"))
    reply("e-cancel", "【取消】")

    runner = ai_jobs.AiJobRunner()
    assert runner.run_once() is False and runner.ai_offline
    assert [j["status"] for j in jobs()] == ["pending", "pending"] and all_orders() == []
    assert runner.run_once() is True and len(all_orders()) == 1  # AI 回來：先讀單
    assert runner.run_once() is True  # 再處理取消
    assert [o["status"] for o in all_orders()] == ["cancelled"]


def test_change_waits_for_pending_order_job(bot_db, monkeypatch):
    calls = fake_ai(monkeypatch, [ai_result(ai_order(**ORIGINAL_READ)), ai_result(ai_order(delivery_time="15:00前"))])
    ingest(text_event("e-orig", ORIGINAL_MSG, msg_id="m-orig"))

    result = reply("e-change", CHANGE_TEXT)
    assert result["auto"] == 1 and result["pending"] == 0
    assert "原訊息還在 AI 排隊，讀完後更新" in event_row("e-change")["note"]

    run_jobs()
    [order] = all_orders()
    assert order["delivery_time"] == "15:00前" and order["version"] == 2
    assert order["order_no"] in event_row("e-change")["note"]
    assert [j["status"] for j in jobs()] == ["done", "done"]
    # 第二次問 AI 的是「原文＋異動內容」，原文是讀單工作的那一則
    asked = calls[1][1]
    assert ORIGINAL_MSG in asked and CHANGE_TEXT in asked and "【異動內容，以這裡為準】" in asked


@pytest.mark.parametrize(("text", "label"), [("【取消】客戶不要了", "取消"), (CHANGE_TEXT, "異動")])
def test_waiting_change_goes_to_inbox_when_order_job_fails(bot_db, monkeypatch, text, label):
    # 讀單連續失敗（變 error）：排在後面的【取消】【異動】不能悄悄消失，要進收件匣並寫明原因
    fake_ai(monkeypatch, [ai_draft.AiBadOutput("壞輸出")] * 3)
    ingest(text_event("e-orig", ORIGINAL_MSG, msg_id="m-orig"))
    reply("e-wait", text)
    run_jobs()

    assert all_orders() == []
    assert [j["status"] for j in jobs()] == ["error", "done"]
    row = event_row("e-wait")
    assert row["status"] == "pending"
    assert f"{label}：原訊息的 AI 讀單失敗" in row["note"] and "壞輸出" in row["note"] and "收件匣" in row["note"]
    assert "e-wait" in [e["event_id"] for e in line_ingest.list_inbox()["events"]]
    assert jobs()[1]["result_note"] == row["note"]
    # 另外通知提醒對象，免得沒人看收件匣：原訊息讀單失敗（P0-4）一則、這則【取消】【異動】一則
    order_push, change_push = [m for m in outbox() if m["kind"] == "push"]
    assert order_push["text"].startswith("AI 讀單失敗（") and "壞輸出" in order_push["text"]
    assert ORIGINAL_MSG.split("\n")[0] in order_push["text"]  # 附原文，提醒對象不用開看板就知道是哪則
    assert label in change_push["text"] and "原訊息的 AI 讀單失敗" in change_push["text"]
    assert event_row("e-orig")["status"] == "pending"  # 原訊息本身也進收件匣，可以人工轉單


def test_waiting_change_whose_own_read_fails_goes_to_inbox(bot_db, monkeypatch):
    # 原訊息讀成功，但【異動】自己的 AI 讀取連續失敗（變 error）：備註不能一直停在「讀完後更新」，要進收件匣並寫明原因
    fake_ai(monkeypatch, [ai_result(ai_order(**ORIGINAL_READ)), *[ai_draft.AiBadOutput("壞輸出")] * 3])
    ingest(text_event("e-orig", ORIGINAL_MSG, msg_id="m-orig"))
    reply("e-change", CHANGE_TEXT)
    assert "讀完後更新" in event_row("e-change")["note"]
    run_jobs()

    [order] = all_orders()
    assert order["version"] == 1 and order["delivery_time"] == ""  # 異動沒套用
    assert [j["status"] for j in jobs()] == ["done", "error"]
    row = event_row("e-change")
    assert row["status"] == "pending"
    assert "讀完後更新" not in row["note"]
    assert "異動：AI 讀取失敗" in row["note"] and "壞輸出" in row["note"] and "收件匣" in row["note"]
    assert "e-change" in [e["event_id"] for e in line_ingest.list_inbox()["events"]]
    [push] = [m for m in outbox() if m["kind"] == "push"]  # 另外通知提醒對象，免得沒人看收件匣
    assert "異動" in push["text"] and "AI 讀取失敗" in push["text"]

    # 內勤按重試、這次讀成功：異動套用，事件回到 auto（不再佔著收件匣），備註寫結果
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_time="15:00前"))])
    ai_jobs.retry(jobs()[1]["id"])
    run_jobs()
    assert get_order(order["id"])["delivery_time"] == "15:00前"
    row = event_row("e-change")
    assert row["status"] == "auto" and order["order_no"] in row["note"]
    assert "e-change" not in [e["event_id"] for e in line_ingest.list_inbox()["events"]]


def test_waiting_change_failure_does_not_notify_when_the_event_was_already_handled(bot_db, monkeypatch):
    # 失敗時事件已經被人處理掉（不在 auto 了）：事件不動，也不能發「請到收件匣處理」的通知（收件匣裡根本沒有它）
    fake_ai(monkeypatch, [ai_result(ai_order(**ORIGINAL_READ)), *[ai_draft.AiBadOutput("壞輸出")] * 3])
    ingest(text_event("e-orig", ORIGINAL_MSG, msg_id="m-orig"))
    reply("e-change", CHANGE_TEXT)
    note_before = event_row("e-change")["note"]
    with db.transaction() as conn:
        conn.execute("UPDATE line_events SET status = 'ignored' WHERE event_id = 'e-change'")
    run_jobs()

    assert [j["status"] for j in jobs()] == ["done", "error"]
    row = event_row("e-change")
    assert row["status"] == "ignored" and row["note"] == note_before
    assert [m["kind"] for m in outbox()] == ["reply"]  # 只有收到時那句，沒有通知


def test_waiting_change_event_handled_by_staff_is_not_reopened_by_retry(bot_db, monkeypatch):
    # 失敗進了收件匣、人已經處理掉（略過）：之後重試成功也不能把事件又翻回 auto
    fake_ai(monkeypatch, [ai_result(ai_order(**ORIGINAL_READ)), *[ai_draft.AiBadOutput("壞輸出")] * 3])
    ingest(text_event("e-orig", ORIGINAL_MSG, msg_id="m-orig"))
    reply("e-change", CHANGE_TEXT)
    run_jobs()
    with db.transaction() as conn:
        conn.execute("UPDATE line_events SET status = 'ignored' WHERE event_id = 'e-change'")

    fake_ai(monkeypatch, [ai_result(ai_order(delivery_time="15:00前"))])
    ai_jobs.retry(jobs()[1]["id"])
    run_jobs()
    assert event_row("e-change")["status"] == "ignored"


def test_waiting_cancel_goes_to_inbox_when_no_order_was_read(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result()])  # AI 判斷這則不是叫車
    ingest(text_event("e-orig", ORIGINAL_MSG, msg_id="m-orig"))
    reply("e-cancel", "【取消】")
    run_jobs()
    row = event_row("e-cancel")
    assert row["status"] == "pending" and "原訊息沒有讀出可取消的單" in row["note"]


def test_cancel_after_order_job_finished_without_orders_goes_straight_to_inbox(bot_db, monkeypatch):
    # 讀單早就做完（沒讀到單）：已經沒有什麼好等的，照舊交回看板原本的規則
    fake_ai(monkeypatch, [ai_result()])
    ingest(text_event("e-orig", ORIGINAL_MSG, msg_id="m-orig"))
    run_jobs()
    result = reply("e-cancel", "【取消】")
    assert result["pending"] == 1 and result["auto"] == 0
    assert [j["type"] for j in jobs()] == ["order"]


# ---------------------------------------------------------------- 找不到原單 → 交回看板原本的規則
def test_change_without_original_logged_only(bot_db):
    """被回覆的訊息沒建過單：不排工作、不回覆、不取消任何單，訊息照看板原本的規則進收件匣（不會被吞掉）。"""
    [order] = make_orders(1)  # 有單，但不是被回覆的那則訊息建的
    result = reply("e-change", CHANGE_TEXT, quoted="m-unrelated")
    assert result["pending"] == 1 and result["auto"] == 0
    assert event_row("e-change")["status"] == "pending"
    assert jobs() == [] and outbox() == []

    reply("e-cancel", "【取消】", quoted="m-unrelated")
    assert event_row("e-cancel")["status"] == "pending"
    assert jobs() == [] and outbox() == []
    assert get_order(order["id"])["status"] != "cancelled"

    # 還沒設定角色的群組：照看板原本的規則只留紀錄
    set_role(GROUP, "ignored")
    reply("e-cancel-2", "【取消】", quoted="m-unrelated")
    assert event_row("e-cancel-2")["status"] == "ignored"


def test_change_rule_runs_before_reply_noted(bot_db):
    """原訊息建了單時，F7 先於看板的「回覆提示」：照辦（取消），不是只亮 line_reply_unread。"""
    [order] = make_orders(1)
    with db.transaction() as conn:  # 這則訊息同時也綁在這張單上（看板的回覆提示會認得它）
        conn.execute(
            "INSERT INTO order_line_messages (message_id, order_id, bound_reason, created_at) "
            "VALUES ('m-orig', ?, 'reply', '2026-12-03T10:00:00')", (order["id"],))
    result = reply("e-cancel", "【取消】")
    assert result["auto"] == 1 and result["reply_noted"] == 0
    after = get_order(order["id"])
    assert after["status"] == "cancelled" and after["line_reply_unread"] == 0


def test_change_without_original_falls_back_to_reply_noted(bot_db):
    """回覆看板貼出去（綁定）的訊息寫【取消】：不是任何單的來源訊息 → 看板原本的回覆提示照常亮燈。"""
    [order] = make_orders(1, msg_id="")  # 不是 LINE 訊息建的單
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO order_line_messages (message_id, order_id, bound_reason, created_at) "
            "VALUES ('m-board', ?, 'echo', '2026-12-03T10:00:00')", (order["id"],))
    result = reply("e-cancel", "【取消】", quoted="m-board")
    assert result["reply_noted"] == 1 and result["auto"] == 0
    after = get_order(order["id"])
    assert after["status"] != "cancelled" and after["line_reply_unread"] == 1
    assert event_row("e-cancel")["status"] == "reply_noted"
    assert jobs() == [] and outbox() == []


def test_plain_reply_without_keyword_is_still_reply_noted(bot_db):
    [order] = make_orders(1, msg_id="")
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO order_line_messages (message_id, order_id, bound_reason, created_at) "
            "VALUES ('m-board', ?, 'echo', '2026-12-03T10:00:00')", (order["id"],))
    result = reply("e-plain", "好的", quoted="m-board")
    assert result["reply_noted"] == 1


def inbox_image_converted_to_order(eid: str = "e-img", msg_id: str = "m-img") -> dict:
    """客戶在專車群貼一張照片 → 進收件匣 → 內勤轉成一張單（單上沒有 source_message_id，靠轉單綁定認得原訊息）。"""
    image = text_event(eid, "", msg_id=msg_id)
    image["message"] = {"id": msg_id, "type": "image", "contentProvider": {"type": "line"}}
    assert ingest(image)["pending"] == 1
    [order] = make_orders(1, msg_id="")
    line_ingest.mark_event_converted(eid, order["id"])
    return order


def test_cancel_reply_to_inbox_image_cancels_converted_order(bot_db):
    order = inbox_image_converted_to_order()

    result = reply("e-cancel", "【取消】", quoted="m-img")

    assert result["auto"] == 1 and result["reply_noted"] == 0
    after = get_order(order["id"])
    assert after["status"] == "cancelled" and after["version"] == order["version"] + 1
    [msg] = [m for m in outbox() if m["kind"] == "reply"]
    assert msg["text"] == f"已取消 {order['order_no']}"
    assert order["order_no"] in event_row("e-cancel")["note"]


def test_change_reply_to_inbox_image_enqueues_job_for_converted_order(bot_db, monkeypatch):
    order = inbox_image_converted_to_order()
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_time="15:00前"))])

    reply("e-change", CHANGE_TEXT, quoted="m-img")
    [job] = jobs()
    assert (job["type"], job["order_ids"]) == ("change", str(order["id"]))
    run_jobs()
    assert get_order(order["id"])["delivery_time"] == "15:00前"


# ---------------------------------------------------------------- 【異動】只寫這次真正改的欄位（final review Important 2）
# 【異動】讓 AI 重讀「原文＋這次的異動」，原文裡沒被這次異動提到的欄位仍是舊值。以 AI 讀原文建單時的結果
# （`ai_last_read_json`）為基準：這次讀到的跟基準不同才寫；跟基準一樣、但跟單上不同，只有值寫在異動內容裡才寫（改回原值）
def bot_order(monkeypatch, *later: dict, text: str = ORIGINAL_MSG, read: dict | None = None) -> dict:
    """機器人讀原訊息建一張單（AI 讀到 `read`），之後的 AI 回應依序是 `later`。"""
    fake_ai(monkeypatch, [ai_result(ai_order(**(read or ORIGINAL_READ))), *later])
    ingest(text_event("e-orig", text, msg_id="m-orig"))
    run_jobs()
    [order] = all_orders()
    return order


def test_second_change_keeps_what_the_first_change_set(bot_db, monkeypatch):
    order = bot_order(monkeypatch,
                      ai_result(ai_order(**{**ORIGINAL_READ, "delivery_place": "測試丁倉"})),
                      ai_result(ai_order(**{**ORIGINAL_READ, "pickup_time": "10:00"})))  # 重讀原文：交貨又是乙倉
    reply("e-change-1", "【異動】交貨改測試丁倉")
    run_jobs()
    assert get_order(order["id"])["destination"] == "測試丁倉"

    reply("e-change-2", "【異動】取貨時間改 10:00")
    run_jobs()

    after = get_order(order["id"])
    assert after["pickup_time"] == "10:00" and after["destination"] == "測試丁倉"


def test_board_correction_survives_an_unrelated_change(bot_db, monkeypatch):
    order = bot_order(monkeypatch, ai_result(ai_order(**ORIGINAL_READ, delivery_time="15:00前")))
    corrected = service.update_order(order["id"], {"version": order["version"], "destination": "測試丙倉"})

    reply("e-change", CHANGE_TEXT)
    run_jobs()

    after = get_order(order["id"])
    assert after["delivery_time"] == "15:00前" and after["destination"] == "測試丙倉"
    assert after["version"] == corrected["version"] + 1


def test_change_back_to_the_original_value_is_applied(bot_db, monkeypatch):
    order = bot_order(monkeypatch,
                      ai_result(ai_order(**{**ORIGINAL_READ, "delivery_place": "測試丁倉"})),
                      ai_result(ai_order(**ORIGINAL_READ)))  # 改回原文的值：跟基準一樣
    reply("e-change-1", "【異動】交貨改測試丁倉")
    run_jobs()

    reply("e-change-2", "【異動】交貨改回 測試 乙倉")  # 空白不影響比對
    run_jobs()

    assert get_order(order["id"])["destination"] == "測試乙倉"


def test_value_equal_to_the_original_read_but_not_in_the_change_text_is_not_written(bot_db, monkeypatch):
    order = bot_order(monkeypatch,
                      ai_result(ai_order(**{**ORIGINAL_READ, "delivery_place": "測試丁倉"})),
                      ai_result(ai_order(**ORIGINAL_READ, notes="需磅空車重")))
    reply("e-change-1", "【異動】交貨改測試丁倉")
    run_jobs()
    reply("e-change-2", "【異動】注意事項：需磅空車重")
    run_jobs()

    after = get_order(order["id"])
    assert after["destination"] == "測試丁倉" and after["note"] == "需磅空車重"


def test_explicit_change_date_back_to_the_original_is_applied(bot_db, monkeypatch):
    # 日期在異動內容裡寫成「12/10」，跟單上的「2026-12-10」字面不同：異動寫明的日期（Minor 12）照樣算這次改的
    order = bot_order(monkeypatch,
                      ai_result(ai_order(**{**ORIGINAL_READ, "pickup_date": "2026/12/11"})),
                      ai_result(ai_order(**ORIGINAL_READ)))
    with clock.at("2026-12-03T09:00:00"):
        reply("e-change-1", "【異動】提貨改 12/11")
        run_jobs()
        assert get_order(order["id"])["ship_date"] == "2026-12-11"
        reply("e-change-2", "【異動】提貨改回 12/10")
        run_jobs()
    assert get_order(order["id"])["ship_date"] == "2026-12-10"


def test_explicit_change_time_is_applied_when_the_ai_copied_the_old_time(bot_db, monkeypatch):
    # 小模型讀「交貨時間改 16:00」照抄原文的「15:00前」：異動寫明的時刻照樣套上
    read = {**ORIGINAL_READ, "delivery_time": "15:00前"}
    order = bot_order(monkeypatch, ai_result(ai_order(**read)),
                      text=ORIGINAL_MSG.replace("交貨：測試乙倉", "交貨：測試乙倉 15:00前"), read=read)
    reply("e-change", "【異動】交貨時間改 16:00")
    run_jobs()
    assert get_order(order["id"])["delivery_time"] == "16:00"


def test_time_only_change_keeps_the_dates_when_the_ai_wrote_today(bot_db, monkeypatch):
    # 異動只改時間，小模型把取貨日、交貨日填成今天：單上的日期不能跟著變成今天
    order = bot_order(monkeypatch, ai_result(ai_order(**{**ORIGINAL_READ, "pickup_date": "2026/12/03",
                                                          "delivery_date": "2026/12/03", "delivery_time": "16:00"})))
    with clock.at("2026-12-03T09:00:00"):
        reply("e-change", "【異動】交貨時間改 16:00")
        run_jobs()
    after = get_order(order["id"])
    assert (after["ship_date"], after["delivery_time"]) == ("2026-12-10", "16:00")
    assert after["delivery_date"] == order["delivery_date"]


def test_relative_shift_still_applies_on_top_of_the_original_read(bot_db, monkeypatch):
    order = bot_order(monkeypatch, ai_result(ai_order(**ORIGINAL_READ)))
    reply("e-change", "【異動】提貨延後一天")
    run_jobs()
    assert get_order(order["id"])["ship_date"] == "2026-12-11"


@pytest.mark.parametrize("postpone", ["否", "是"])
def test_unrelated_change_on_an_asus_summary_keeps_the_heading_date(isolated_db, monkeypatch, postpone):
    """華碩材積彙總：建單時取貨日用標題的 12/4（AI 填今天）；之後無關日期的【異動】AI 又填今天，不能把標題日期改掉。"""
    set_role(GROUP, "華碩")
    set_setting("華碩日期順延", postpone)
    set_setting("華碩建單來源", "文字")  # 華碩群的彙總文字直接讀單
    read = {"customer": "測試經銷甲", "pickup_date": "2026/12/03", "quantity": "12才 3張"}
    with clock.at("2026-12-03T09:00:00"):
        order = bot_order(monkeypatch, ai_result(ai_order(**{**read, "quantity": "12才 4張"})),
                          text="12/4 材積\n測試經銷甲 12才 3張", read=read)
        heading = "2026-12-07" if postpone == "是" else "2026-12-04"  # 12/4 是週五，順延到下個工作日
        assert order["ship_date"] == heading
        reply("e-change", "【異動】測試經銷甲 改 12才 4張")
        run_jobs()
    after = get_order(order["id"])
    assert after["quantity_text"] == "12才 4張" and after["ship_date"] == heading


def test_change_on_a_manual_order_without_source_text_still_applies_what_the_ai_read(bot_db, monkeypatch):
    """不是 AI 建的單（看板手建、收件匣轉單，原文空白）沒有基準：照舊寫 AI 讀到的欄位，【異動】才不會失效。"""
    image = text_event("e-img", "", msg_id="m-img")
    image["message"] = {"id": "m-img", "type": "image", "contentProvider": {"type": "line"}}
    ingest(image)
    order = service.create_order({"customer": "測試光電", "origin": "測試甲倉", "destination": "測試乙倉",
                                  "ship_date": "2026-12-10"})
    line_ingest.mark_event_converted("e-img", order["id"])
    assert order["source_text"] == "" and order["created_by"] == "manual"
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試光電", delivery_place="測試丁倉", delivery_time="15:00前"))])

    reply("e-change", "【異動】交貨改測試丁倉 15:00前", quoted="m-img")
    run_jobs()

    after = get_order(order["id"])
    assert after["destination"] == "測試丁倉" and after["delivery_time"] == "15:00前"


def test_bot_order_keeps_the_original_read_as_the_change_baseline(bot_db, monkeypatch):
    order = bot_order(monkeypatch, ai_result(ai_order(**{**ORIGINAL_READ, "delivery_place": "測試丁倉"})))
    base = json.loads(order["ai_last_read_json"])
    assert base == json.loads(order["ai_original_json"]) and base["destination"] == "測試乙倉"
    reply("e-change", "【異動】交貨改測試丁倉")
    run_jobs()
    assert json.loads(get_order(order["id"])["ai_last_read_json"]) == base  # 異動不更新基準


# ---------------------------------------------------------------- 【異動】
def test_change_enqueues_job_and_replies(bot_db, monkeypatch):
    calls = fake_ai(monkeypatch, [ai_result(ai_order(delivery_time="15:00前"), ai_order())])
    first, second = make_orders(2)

    reply("e-change", CHANGE_TEXT, msg_id="m-change")

    [job] = jobs()
    assert (job["type"], job["group_role"], job["message_id"], job["user_id"]) == ("change", "專車", "m-change", USER)
    assert job["text"] == ORIGINAL_MSG + "\n\n【異動內容，以這裡為準】\n" + CHANGE_TEXT
    assert job["order_ids"] == f"{first['id']},{second['id']}"
    [msg] = outbox()
    assert msg["kind"] == "reply" and msg["text"] == f"收到，{first['order_no']}、{second['order_no']} 更新中"
    assert event_row("e-change")["status"] == "auto"
    assert calls == []  # 收件時不跑 AI，要等背景工作

    run_jobs()
    assert "【異動內容，以這裡為準】" in calls[0][1] and CHANGE_TEXT in calls[0][1]
    assert jobs()[0]["status"] == "done"


def test_change_updates_only_read_fields(bot_db, monkeypatch):
    """Review Focus 4：AI 只回一筆（第二張的客戶）、而且只有交貨時間是新的 → 第二張只改這個欄位，第一張完全不動、不報錯。

    以前按位置套用，這一筆會蓋到第一張（final review Important 1）；現在依客戶對到第二張。"""
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試光電 B", delivery_time="15:00前"))])
    first, second = make_orders(2)
    first_before = get_order(first["id"])
    first_audits = len(audits(first["id"]))

    reply("e-change", "【異動】測試光電 B 交貨時間改 15:00前")
    run_jobs()

    changed = get_order(second["id"])
    expected = {**second, "version": second["version"] + 1, "delivery_time": "15:00前"}
    for field in ("customer", "origin", "destination", "ship_date", "pickup_time", "delivery_date",
                  "quantity_text", "stated_pieces", "stated_weight", "note", "urgent", "fleet_type"):
        assert changed[field] == expected[field], field
    assert changed["delivery_time"] == "15:00前" and changed["version"] == second["version"] + 1

    assert get_order(first["id"]) == first_before  # 整列都一樣，連 updated_at、version 也沒動
    assert len(audits(first["id"])) == first_audits
    [job] = jobs()
    assert job["status"] == "done" and event_row("e-change")["status"] == "auto"  # 不報錯、不進收件匣
    assert job["result_note"].startswith(f"已更新 {second['order_no']}")
    log = [a for a in audits(second["id"]) if a["actor"] == "LINE 機器人" and a["action"] == "line_change"]
    assert len(log) == 1 and "交貨時間" in log[0]["detail"] and "15:00前" in log[0]["detail"]


def test_change_overwrites_each_field_that_has_a_value(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(
        customer="測試光電新客戶", pickup_date="2026/12/11", pickup_time="10:30", pickup_place="測試新倉",
        delivery_date="2026/12/12", delivery_time="14:00前", delivery_place="測試新倉乙",
        quantity="6 件／5,000 KG", notes="需磅空車重", missing=[],
    ))])
    [order] = make_orders(1, missing_fields="交貨日期")

    # 客戶、地點要寫在訊息裡：AI 讀出來的客戶、地點不在原文時，會被換成原文最像的那一段（找不到就標「請核對」）
    reply("e-change", "【異動】客戶改測試光電新客戶，提貨 12/11 10:30 測試新倉，交貨 12/12 14:00前 測試新倉乙，貨量 6 件／5,000 KG，需磅空車重")
    run_jobs()

    after = get_order(order["id"])
    assert (after["customer"], after["origin"], after["destination"]) == ("測試光電新客戶", "測試新倉", "測試新倉乙")
    assert (after["ship_date"], after["pickup_time"]) == ("2026-12-11", "10:30")
    assert (after["delivery_date"], after["delivery_time"]) == ("2026-12-12", "14:00前")
    assert (after["quantity_text"], after["stated_pieces"], after["stated_weight"]) == ("6 件／5,000 KG", 6, 5000)
    assert after["note"] == "需磅空車重"
    assert after["missing_fields"] == ""  # 缺的資料照新的結果更新（新的沒缺就清掉）
    # 來源欄位不變：之後再回覆同一則原訊息，仍然找得到這張單
    assert (after["source_message_id"], after["source_text"]) == ("m-orig", ORIGINAL_MSG)
    assert after["version"] == order["version"] + 1


def ai_original(order_id: int) -> dict:
    return json.loads(get_order(order_id)["ai_original_json"])


def test_change_refreshes_ai_original_so_it_is_not_counted_as_misread(bot_db, monkeypatch):
    """【異動】是客戶改的，不是 AI 讀錯：套用後 ai_original_json 跟著新值，行政沒動就核對 → 沒改。"""
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_time="15:00前", pickup_place="測試新倉", pickup_date="2026/12/11"))])
    fields = {"customer": "測試光電 A", "origin": "測試甲倉", "destination": "測試乙倉", "ship_date": "2026-12-10",
              "pickup_time": "09:00", "delivery_time": "", "quantity_text": "4 件／9,495 KG", "note": "", "urgent": False}
    [order] = make_orders(1, ai_original_json=json.dumps(fields, ensure_ascii=False))

    reply("e-change", "【異動】交貨時間改 15:00前，12/11 改到測試新倉提貨")  # 新取貨地點要寫在訊息裡，AI 的值才算有出處
    run_jobs()

    after = get_order(order["id"])
    assert after["delivery_time"] == "15:00前" and after["origin"] == "測試新倉" and after["ship_date"] == "2026-12-11"
    original = ai_original(order["id"])
    assert (original["delivery_time"], original["origin"], original["ship_date"]) == ("15:00前", "測試新倉", "2026-12-11")
    assert original["customer"] == "測試光電 A" and original["pickup_time"] == "09:00"  # 沒被異動的欄位不動

    service.verify_order(order["id"], after["version"], actor="測試行政")  # 行政沒改任何欄位
    assert ai_stats.accuracy(7)["orders"] == {"reviewed": 1, "unchanged": 1, "unchanged_pct": 100, "by_field": []}


def test_bot_order_then_change_then_verify_is_fully_correct(bot_db, monkeypatch):
    """端到端：機器人讀單建單 → 客戶【異動】交貨時間 → 行政沒改就核對 → 正確率 100%。"""
    read = ai_order(customer="測試光電 A", pickup_date="2026/12/10", pickup_time="09:00", pickup_place="測試甲倉",
                    delivery_place="測試乙倉", quantity="4 件／9,495 KG")
    fake_ai(monkeypatch, [ai_result(read), ai_result(ai_order(delivery_time="15:00前"))])
    ingest(text_event("e-orig", ORIGINAL_MSG, msg_id="m-orig"))
    run_jobs()
    with db.reading() as conn:
        [order] = db.rows(conn, "SELECT * FROM orders")
    assert order["created_by"] == "ai" and order["delivery_time"] == ""

    reply("e-change", CHANGE_TEXT)
    run_jobs()
    after = get_order(order["id"])
    assert after["delivery_time"] == "15:00前"
    service.verify_order(order["id"], after["version"], actor="測試行政")

    orders = ai_stats.accuracy(7)["orders"]
    assert orders["reviewed"] == 1 and orders["unchanged_pct"] == 100 and orders["by_field"] == []


def test_change_then_human_edit_still_counts_the_human_edit(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_time="15:00前"))])
    fields = {"customer": "測試光電 A", "delivery_time": "", "note": ""}
    [order] = make_orders(1, ai_original_json=json.dumps(fields, ensure_ascii=False))

    reply("e-change", CHANGE_TEXT)
    run_jobs()
    after = get_order(order["id"])
    edited = service.update_order(order["id"], {"version": after["version"], "note": "行政補的"})
    service.verify_order(order["id"], edited["version"], actor="測試行政")

    assert ai_stats.accuracy(7)["orders"]["by_field"] == [{"field": "note", "label": "注意事項", "count": 1}]


def test_change_after_review_leaves_ai_original_alone(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_time="15:00前"))])
    fields = {"customer": "測試光電 A", "delivery_time": "10:00"}
    [order] = make_orders(1, ai_original_json=json.dumps(fields, ensure_ascii=False))
    service.verify_order(order["id"], order["version"], actor="測試行政")  # 已經核對過、記過正確率

    reply("e-change", CHANGE_TEXT)
    run_jobs()

    assert ai_original(order["id"])["delivery_time"] == "10:00"


def test_change_on_non_ai_order_does_not_touch_ai_original(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_time="15:00前"))])
    [order] = make_orders(1, created_by="manual")

    reply("e-change", CHANGE_TEXT)
    run_jobs()

    assert get_order(order["id"])["delivery_time"] == "15:00前"
    assert get_order(order["id"])["ai_original_json"] == ""


def test_change_with_unusable_ai_original_still_applies(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_time="15:00前"))])
    [order] = make_orders(1, ai_original_json="不是 JSON")

    reply("e-change", CHANGE_TEXT)
    run_jobs()

    assert get_order(order["id"])["delivery_time"] == "15:00前"
    assert get_order(order["id"])["ai_original_json"] == "不是 JSON"


def test_change_updates_missing_fields_from_new_result(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_place="測試乙倉", missing=["取貨日期"]))])
    [order] = make_orders(1, destination="", missing_fields="交貨地點")

    reply("e-change", "【異動】交貨地點是測試乙倉")
    run_jobs()

    after = get_order(order["id"])
    assert after["destination"] == "測試乙倉" and after["missing_fields"] == "取貨日期"


# ---------------------------------------------------------------- 相對日期位移（Fix G）、沒有欄位變動不升版（Fix H）
LIVE_ORIGINAL = ("明天 12/4 客戶：銀河電子 取貨：桃園市龜山區文化一路 100 號 9:00 "
                 "交貨：新竹科學園區力行路 8 號 下班前 貨量：8 件")


def live_order(**changes) -> dict:
    """試跑時的那張單：取貨 12/4、沒有交貨日期。"""
    [order] = make_orders(
        1, customer="銀河電子", origin="桃園市龜山區文化一路 100 號", destination="新竹科學園區力行路 8 號",
        ship_date="2026-12-04", pickup_time="9:00", delivery_time="下班前", quantity_text="8 件", stated_pieces=8,
        stated_weight=None, source_text=LIVE_ORIGINAL, **changes)
    return order


def live_read(**changes) -> dict:
    """AI 讀「原文＋異動」的結果：原訊息寫什麼就讀什麼，不會算日期（取貨日期照舊 12/4）。"""
    read = {
        "customer": "銀河電子", "pickup_date": "2026/12/04", "pickup_time": "9:00",
        "pickup_place": "桃園市龜山區文化一路 100 號", "delivery_place": "新竹科學園區力行路 8 號",
        "delivery_time": "下班前", "quantity": "8 件",
    }
    return ai_result(ai_order(**{**read, **changes}))


def test_relative_shift_moves_pickup_date_from_the_orders_current_date(bot_db, monkeypatch):
    fake_ai(monkeypatch, [live_read()])  # AI 讀完日期沒動（試跑時的實況）
    order = live_order()

    reply("e-change", "【異動】提貨延後一天")
    run_jobs()

    after = get_order(order["id"])
    assert after["ship_date"] == "2026-12-05" and after["version"] == order["version"] + 1
    assert after["delivery_date"] in (None, "")  # 單上沒有交貨日期：不憑空加
    [log] = [a for a in audits(order["id"]) if a["action"] == "line_change"]
    assert "取貨日期「2026-12-04」→「2026-12-05」" in log["detail"]


def test_relative_shift_ignores_what_the_ai_wrote_for_the_date(bot_db, monkeypatch):
    # AI 自己算錯（寫成 12/9）也不採用：位移要以單上目前的日期為底
    fake_ai(monkeypatch, [ai_result(ai_order(
        customer="銀河電子", pickup_date="2026/12/09", pickup_place="桃園市龜山區文化一路 100 號"))])
    order = live_order()

    reply("e-change", "【異動】取貨往後 2 天")
    run_jobs()
    assert get_order(order["id"])["ship_date"] == "2026-12-06"


def test_relative_shift_delivery_only_and_backwards(bot_db, monkeypatch):
    fake_ai(monkeypatch, [live_read(delivery_date="2026/12/08")])
    order = live_order(delivery_date="2026-12-08")

    reply("e-change", "【異動】交貨提前 2 天")
    run_jobs()

    after = get_order(order["id"])
    assert after["delivery_date"] == "2026-12-06" and after["ship_date"] == "2026-12-04"  # 只動交貨


def test_relative_shift_without_keyword_moves_both_dates_when_both_are_set(bot_db, monkeypatch):
    fake_ai(monkeypatch, [live_read(delivery_date="2026/12/08")])
    order = live_order(delivery_date="2026-12-08")

    reply("e-change", "【異動】延後一天")
    run_jobs()

    after = get_order(order["id"])
    assert after["ship_date"] == "2026-12-05" and after["delivery_date"] == "2026-12-09"


def test_relative_shift_without_keyword_moves_only_pickup_when_delivery_is_not_set(bot_db, monkeypatch):
    fake_ai(monkeypatch, [live_read()])
    order = live_order()

    reply("e-change", "【異動】延後一天")
    run_jobs()

    after = get_order(order["id"])
    assert after["ship_date"] == "2026-12-05" and after["delivery_date"] in (None, "")


def test_relative_shift_with_time_or_date_after_the_keyword_moves_only_that_date(bot_db, monkeypatch):
    # 「提貨時間延後一天」有寫是提貨：單上有交貨日期也不能跟著動
    fake_ai(monkeypatch, [live_read(delivery_date="2026/12/08")])
    order = live_order(delivery_date="2026-12-08")

    reply("e-change", "【異動】提貨時間延後一天")
    run_jobs()

    after = get_order(order["id"])
    assert after["ship_date"] == "2026-12-05" and after["delivery_date"] == "2026-12-08"


def test_relative_shift_with_a_word_between_keyword_and_verb_never_moves_the_other_date(bot_db, monkeypatch):
    # 「交貨要延後一天」：動的是交貨。單上沒有交貨日期時什麼都不能動（以前會悄悄把取貨日期延後），並在備註說明
    fake_ai(monkeypatch, [live_read()])
    order = live_order()

    reply("e-change", "【異動】交貨要延後一天")
    run_jobs()

    after = get_order(order["id"])
    assert after["ship_date"] == "2026-12-04" and after["version"] == order["version"]
    assert "單上沒有交貨日期" in jobs()[0]["result_note"]

    # 單上有交貨日期：只動交貨
    fake_ai(monkeypatch, [live_read(delivery_date="2026/12/08")])
    [other] = make_orders(1, msg_id="m-other", customer="銀河電子", ship_date="2026-12-04", delivery_date="2026-12-08",
                          origin="桃園市龜山區文化一路 100 號", destination="新竹科學園區力行路 8 號",
                          pickup_time="9:00", delivery_time="下班前", quantity_text="8 件", stated_pieces=8,
                          source_text=LIVE_ORIGINAL)
    reply("e-change-2", "【異動】交貨再延後一天", quoted="m-other")
    run_jobs()
    after = get_order(other["id"])
    assert after["delivery_date"] == "2026-12-09" and after["ship_date"] == "2026-12-04"


def test_explicit_date_for_one_field_still_lets_the_other_field_shift(bot_db, monkeypatch):
    fake_ai(monkeypatch, [live_read(delivery_date="2026/12/08")])
    order = live_order(delivery_date="2026-12-06")

    with clock.at("2026-12-03T10:00:00"):
        reply("e-change", "【異動】提貨延後一天，交貨改 12/8")
        run_jobs()

    after = get_order(order["id"])
    assert after["ship_date"] == "2026-12-05"  # 提貨照位移（底是單上的 12/4）
    assert after["delivery_date"] == "2026-12-08"  # 交貨用明確的日期，不再位移


def test_relative_shift_is_applied_even_when_the_ai_reads_nothing(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result()])  # AI 什麼都沒讀出來：位移是規則，不靠 AI
    order = live_order()

    reply("e-change", "【異動】提貨延後一天")
    run_jobs()

    after = get_order(order["id"])
    assert after["ship_date"] == "2026-12-05" and after["version"] == order["version"] + 1
    [job] = jobs()
    assert job["status"] == "done" and "已更新" in job["result_note"] and order["order_no"] in job["result_note"]
    assert "AI 只讀出 0 筆" in job["result_note"]
    assert any(a["action"] == "line_change" for a in audits(order["id"]))


def test_relative_shift_without_ai_result_for_the_extra_order_is_skipped_without_a_shift(bot_db, monkeypatch):
    # 沒有位移要套：AI 沒讀到的那張照舊不動（不升版、不留紀錄）
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試光電 A", delivery_time="15:00前"))])
    first, second = make_orders(2, ship_date="2026-12-04", source_text=LIVE_ORIGINAL)
    before_second = get_order(second["id"])

    reply("e-change", CHANGE_TEXT)
    run_jobs()

    assert get_order(first["id"])["delivery_time"] == "15:00前"
    assert get_order(second["id"]) == before_second
    assert f"{second['order_no']} 沒有對到異動，沒動" in jobs()[0]["result_note"]


def test_a_request_to_notify_a_day_earlier_does_not_move_the_dates(bot_db, monkeypatch):
    # 「請提前一天通知司機」是叫人提早通知，不是把日期往前移
    fake_ai(monkeypatch, [live_read()])
    order = live_order(delivery_date="2026-12-08")

    reply("e-change", "【異動】請提前一天通知司機")
    run_jobs()

    after = get_order(order["id"])
    assert after["ship_date"] == "2026-12-04" and after["delivery_date"] == "2026-12-08"


def test_shift_written_as_delay_one_day_shipping_moves_the_pickup_date(bot_db, monkeypatch):
    """final review Minor 9：「延後一天出貨」以前完全不套位移，群組卻收到「更新中」。"""
    fake_ai(monkeypatch, [live_read()])
    order = live_order()

    reply("e-change", "【異動】延後一天出貨")
    run_jobs()

    assert get_order(order["id"])["ship_date"] == "2026-12-05"
    assert bot_apply.SHIFT_UNAPPLIED not in jobs()[0]["result_note"]


def test_shift_word_that_moved_no_date_is_noted_and_notified(bot_db, monkeypatch):
    """有「延後／提前 N 天」的字卻沒有套到任何日期：結果備註寫明，並通知提醒對象核對（不能悄悄沒做事）。"""
    fake_ai(monkeypatch, [live_read()])
    order = live_order(delivery_date="2026-12-08")

    reply("e-change", "【異動】請提前一天通知司機")
    run_jobs()

    after = get_order(order["id"])
    assert after["ship_date"] == "2026-12-04" and after["delivery_date"] == "2026-12-08"
    assert bot_apply.SHIFT_UNAPPLIED in jobs()[0]["result_note"]
    [push] = [m for m in outbox() if m["kind"] == "push"]
    assert "延後/提前" in push["text"] and order["order_no"] in push["text"]


def test_shift_word_with_nothing_read_and_nothing_moved_is_still_notified(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result()])  # AI 什麼都沒讀出來、位移也套不上（後面接了別的事）
    order = live_order()

    reply("e-change", "【異動】提前一天出發")
    run_jobs()

    assert get_order(order["id"])["ship_date"] == "2026-12-04"
    assert bot_apply.SHIFT_UNAPPLIED in jobs()[0]["result_note"]
    assert [m for m in outbox() if m["kind"] == "push" and "延後/提前" in m["text"]]


def test_relative_shift_is_plain_calendar_days_not_workdays(bot_db, monkeypatch):
    # 12/4 是週五：延後一天是週六 12/5，不是下個工作日
    fake_ai(monkeypatch, [live_read()])
    order = live_order()
    reply("e-change", "【異動】提貨順延一日")
    run_jobs()
    assert get_order(order["id"])["ship_date"] == "2026-12-05"


def test_relative_shift_is_ignored_when_the_change_has_an_explicit_date(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(
        customer="銀河電子", pickup_date="2026/12/08", pickup_place="桃園市龜山區文化一路 100 號"))])
    order = live_order()

    with clock.at("2026-12-03T10:00:00"):  # 「12/8」的年份從今天算，固定住才不會跨年變成別的日期
        reply("e-change", "【異動】提貨改 12/8（先前說延後一天，作廢）")
        run_jobs()
    assert get_order(order["id"])["ship_date"] == "2026-12-08"


def test_relative_shift_applies_to_a_change_that_waited_for_the_order_job(bot_db, monkeypatch):
    fake_ai(monkeypatch, [
        ai_result(ai_order(customer="銀河電子", pickup_date="2026/12/04", pickup_place="桃園市龜山區文化一路 100 號",
                           delivery_place="新竹科學園區力行路 8 號")),
        ai_result(ai_order(customer="銀河電子", pickup_date="2026/12/04", pickup_place="桃園市龜山區文化一路 100 號")),
    ])
    with clock.at("2026-12-03T10:00:00"):  # 原文的「12/4」年份從今天算，固定住
        ingest(text_event("e-orig", LIVE_ORIGINAL, msg_id="m-orig"))
        reply("e-change", "【異動】提貨延後一天")  # 原訊息還在排隊，單還沒建
        run_jobs()
    [order] = all_orders()
    assert order["ship_date"] == "2026-12-05"


def test_change_without_any_field_difference_does_not_bump_the_version(bot_db, monkeypatch):
    # 試跑：AI 讀出來和單上完全一樣，卻寫了「更新為 v2」。沒有欄位變動就不升版、不動單，只留「沒有欄位變動」的紀錄
    fake_ai(monkeypatch, [live_read()])
    order = live_order()
    dispatch_to(order["id"], "測試阿明")  # 派出去的單：沒變動也不能叫人「記得通知司機」
    before = get_order(order["id"])

    reply("e-change", "【異動】客戶沒有新的要求")
    run_jobs()

    after = get_order(order["id"])
    assert after["version"] == before["version"] and after["updated_at"] == before["updated_at"]
    assert after["status"] == before["status"] and after["notify_pending"] == before["notify_pending"]
    logs = audits(order["id"])
    assert [a["detail"] for a in logs if a["action"] == "line_change"] == ["LINE 異動：沒有欄位變動"]
    assert not [a for a in logs if a["action"] == "order_updated" and "v2" in a["detail"]]
    assert [m["kind"] for m in outbox() if m["kind"] == "push"] == []  # 沒有「有異動，記得通知司機」
    [job] = jobs()
    assert job["status"] == "done" and "沒有欄位變動" in job["result_note"] and order["order_no"] in job["result_note"]
    assert "已更新" not in job["result_note"]


def test_change_with_a_real_difference_still_bumps_the_version(bot_db, monkeypatch):
    fake_ai(monkeypatch, [live_read(delivery_time="15:00前")])
    order = live_order()
    reply("e-change", CHANGE_TEXT)
    run_jobs()
    after = get_order(order["id"])
    assert after["version"] == order["version"] + 1 and after["delivery_time"] == "15:00前"
    assert "已更新" in jobs()[0]["result_note"]


CHECK_CHANGE = "【異動】交貨地點改了，之後再通知"  # AI 讀出的新地點不在原文裡 → clean_orders 標「交貨地點請核對」
CHECK_PLACE = "屏東縣潮州鎮虛構街 7 號"


def test_change_that_adds_a_check_flag_pulls_auto_released_order_back(bot_db, monkeypatch):
    # 自動放行、還沒人核對的單，被【異動】加上「…請核對」：跟新建的單一樣退回待核對，由人看過
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_place=CHECK_PLACE))])
    [auto] = make_orders(1, auto_verify_if_clean=True, auto_verify_actor="自動放行")
    assert get_order(auto["id"])["status"] == "ready_dispatch" and get_order(auto["id"])["verified_by"] == "自動放行"

    reply("e-change", CHECK_CHANGE)
    run_jobs()

    after = get_order(auto["id"])
    assert after["destination"] == CHECK_PLACE and after["missing_fields"] == "交貨地點請核對"
    assert after["status"] == "pending_verify" and after["verified"] == 0 and after["verified_by"] == ""
    assert any("退回待核對" in a["detail"] for a in audits(auto["id"]))


def test_change_with_check_flag_keeps_status_of_human_verified_order(bot_db, monkeypatch):
    # 人已經核對過的單：狀態不動（卡片的「缺資料」標籤會顯示「請核對」）
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_place=CHECK_PLACE))])
    [order] = make_orders(1)
    service.verify_order(order["id"], get_order(order["id"])["version"], actor="測試內勤")

    reply("e-change", CHECK_CHANGE)
    run_jobs()

    after = get_order(order["id"])
    assert after["missing_fields"] == "交貨地點請核對"
    assert after["status"] == "ready_dispatch" and after["verified"] == 1 and after["verified_by"] == "測試內勤"


def test_change_with_check_flag_on_dispatched_auto_released_order_stays_dispatched(bot_db, monkeypatch):
    # 已經派給司機的單不能被退回待核對（司機已經拿到派車訊息）：留在已派欄，標成尚未核對
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_place=CHECK_PLACE))])
    [order] = make_orders(1, auto_verify_if_clean=True, auto_verify_actor="自動放行")
    dispatch_to(order["id"], "測試阿明")

    reply("e-change", CHECK_CHANGE)
    run_jobs()

    after = get_order(order["id"])
    assert after["status"] == "changed_notify"
    assert after["verified"] == 0 and after["dispatched_unverified"] == 1


def test_change_without_check_flag_leaves_auto_released_order_alone(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_time="15:00前"))])
    [order] = make_orders(1, auto_verify_if_clean=True, auto_verify_actor="自動放行")

    reply("e-change", CHANGE_TEXT)
    run_jobs()

    after = get_order(order["id"])
    assert after["status"] == "ready_dispatch" and after["verified"] == 1 and after["verified_by"] == "自動放行"


def test_change_notifies_when_driver_assigned(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_time="15:00前"))])
    [order] = make_orders(1)
    dispatch_to(order["id"], "測試阿明")

    reply("e-change", CHANGE_TEXT)
    run_jobs()

    [push] = [m for m in outbox() if m["kind"] == "push"]
    assert push["target"] == BOSS
    assert push["text"] == f"{order['order_no']} 有異動，已派給 測試阿明，記得通知司機"
    after = get_order(order["id"])
    assert after["delivery_time"] == "15:00前"
    assert after["status"] == "changed_notify" and after["notify_pending"] == 1  # 看板既有的「異動待通知」


def test_change_records_even_when_board_would_block(bot_db, monkeypatch):
    """LINE 上發生的事一律記錄：沒核對、有紅燈、已結案的單，異動照樣寫進去，不丟 ORDER_CLOSED／版本錯誤。"""
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_time="15:00前"))])
    [order] = make_orders(1)
    with db.transaction() as conn:
        conn.execute("UPDATE orders SET status = 'completed' WHERE id = ?", (order["id"],))

    reply("e-change", CHANGE_TEXT)
    run_jobs()

    after = get_order(order["id"])
    assert after["delivery_time"] == "15:00前" and after["status"] == "completed"
    assert jobs()[0]["status"] == "done"


def test_change_zero_orders_read_changes_nothing(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result()])
    [order] = make_orders(1)
    before = get_order(order["id"])

    reply("e-change", "【異動】再說")
    run_jobs()

    assert get_order(order["id"]) == before
    [job] = jobs()
    assert job["status"] == "done" and "沒讀出" in job["result_note"]
    assert [m["kind"] for m in outbox()] == ["reply"]  # 只有收到時那句，沒有通知


def test_change_extra_results_are_ignored(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_time="15:00前"), ai_order(delivery_time="16:00前"))])
    [order] = make_orders(1)

    reply("e-change", CHANGE_TEXT)
    run_jobs()

    assert get_order(order["id"])["delivery_time"] == "15:00前"
    with db.reading() as conn:
        assert len(db.rows(conn, "SELECT id FROM orders")) == 1  # 多出來的結果不建新單
    assert "忽略" in jobs()[0]["result_note"]


def test_change_skips_order_cancelled_in_the_meantime(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試光電 A", delivery_time="15:00前"),
                                    ai_order(customer="測試光電 B", delivery_time="16:00前"))])
    first, second = make_orders(2)

    reply("e-change", CHANGE_TEXT_TWO)  # 先排好工作
    with db.transaction() as conn:  # AI 還沒讀完，第一張先被取消了
        conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = ?", (first["id"],))
    run_jobs()

    assert get_order(first["id"])["delivery_time"] == ""  # 取消的單不再被改
    assert get_order(second["id"])["delivery_time"] == "16:00前"  # 依客戶對到第二張


def test_change_applies_asus_date_shift(isolated_db, monkeypatch):
    set_role(GROUP, "華碩")
    set_setting("華碩日期順延", "是")
    # 2026/12/11 是週五 → 順延到下週一 12/14（同建單）
    fake_ai(monkeypatch, [ai_result(ai_order(pickup_date="2026/12/11"))])
    [order] = make_orders(1, role="華碩")

    reply("e-change", "【異動】12/11 材積／簽單張數")
    run_jobs()
    assert get_order(order["id"])["ship_date"] == "2026-12-14"


def test_change_job_twice_applies_once(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_time="15:00前")), ai_result(ai_order(delivery_time="16:00前"))])
    [order] = make_orders(1)
    reply("e-change", CHANGE_TEXT)
    job = ai_jobs.claim_next()
    assert bot_apply.handle_change_job(job) == []
    assert bot_apply.handle_change_job(job) == []  # 工作已結案 → finish_in 回 False，什麼都不做
    after = get_order(order["id"])
    assert after["delivery_time"] == "15:00前" and after["version"] == order["version"] + 1


def test_change_wins_over_stale_board_edit(bot_db, monkeypatch):
    """Review Focus 5：行政讀到 v1 → 機器人套用異動（變成 v2）→ 行政用 v1 存檔會 409，而且 v2 的異動內容還在。"""
    from fastapi.testclient import TestClient

    from app import main

    fake_ai(monkeypatch, [ai_result(ai_order(delivery_time="15:00前"))])
    [order] = make_orders(1)
    seen_by_admin = service.get_order_by_id(order["id"])
    assert seen_by_admin["version"] == 1

    reply("e-change", CHANGE_TEXT)
    run_jobs()
    assert get_order(order["id"])["version"] == 2

    with TestClient(main.app) as client:
        res = client.patch(f"/api/orders/{order['id']}", json={
            "version": seen_by_admin["version"], "delivery_time": "18:00", "note": "行政舊畫面改的"})
    assert res.status_code == 409 and res.json()["code"] == "VERSION_CONFLICT"
    final = get_order(order["id"])
    assert (final["delivery_time"], final["note"], final["version"]) == ("15:00前", "", 2)


def test_cancel_after_1630_snapshot_is_flagged(bot_db):
    [order] = make_orders(1)
    assert get_order(order["id"])["post_1630"] == 0
    service.capture_1630_snapshot()

    reply("e-cancel", "【取消】")

    after = get_order(order["id"])
    assert after["status"] == "cancelled" and after["post_1630"] == 1 and after["post_1630_at"]
    [log] = [a for a in audits(order["id"]) if a["action"] == "line_cancel"]
    assert "16:30 後異動" in log["detail"]


def test_cancel_before_1630_snapshot_is_not_flagged(bot_db):
    [order] = make_orders(1)
    reply("e-cancel", "【取消】")
    assert get_order(order["id"])["post_1630"] == 0


def test_change_quantity_rederives_pieces_and_weight(bot_db, monkeypatch):
    """貨量原文換了，件數／重量一起重算；新文字讀不出來的就清空，不留舊數字給護欄比。"""
    fake_ai(monkeypatch, [ai_result(ai_order(quantity="10 板"))])
    [order] = make_orders(1)  # 4 件／9,495 KG
    assert (order["stated_pieces"], order["stated_weight"]) == (4, 9495)

    reply("e-change", "【異動】貨量改 10 板")
    run_jobs()

    after = get_order(order["id"])
    assert after["quantity_text"] == "10 板"
    assert (after["stated_pieces"], after["stated_weight"]) == (10, None)  # 重量讀不出來 → 清空，不是留著 9495
    [log] = [a for a in audits(order["id"]) if a["action"] == "line_change"]
    assert "貨量" in log["detail"] and "件數" in log["detail"] and "重量" in log["detail"]


def test_change_without_quantity_keeps_pieces_and_weight(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(delivery_time="15:00前"))])
    [order] = make_orders(1)
    reply("e-change", CHANGE_TEXT)
    run_jobs()
    after = get_order(order["id"])
    assert (after["quantity_text"], after["stated_pieces"], after["stated_weight"]) == (
        "4 件／9,495 KG", 4, 9495)


def test_change_names_missing_order_in_result_note(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試光電 A", delivery_time="15:00前"),
                                    ai_order(customer="測試光電 B", delivery_time="16:00前"))])
    first, second = make_orders(2)
    reply("e-change", CHANGE_TEXT_TWO)  # 先排好工作
    with db.transaction() as conn:  # 排隊期間第二張單被刪掉了
        conn.execute("DELETE FROM orders WHERE id = ?", (second["id"],))

    run_jobs()

    assert get_order(first["id"])["delivery_time"] == "15:00前"
    note = jobs()[0]["result_note"]
    assert first["order_no"] in note and f"#{second['id']}（找不到，沒動）" in note


# ---------------------------------------------------------------- 一則訊息建了好幾張單：依客戶對單（final review Important 1）
def asus_excel_orders() -> tuple[dict, dict]:
    """華碩 Excel 建的兩張單（原文只有檔名，AI 只看得到異動那一句）。"""
    from app import asus_excel

    day = clock.today().isoformat()
    trips = [{"customer": "測試經銷甲", "date": day, "places": ["測試甲地"], "volume": 1.0, "count": 3},
             {"customer": "測試經銷乙", "date": day, "places": ["測試乙地"], "volume": 2.0, "count": 5}]
    with db.transaction() as conn:
        asus_excel.upsert_orders(conn, trips, "m-xlsx", "測試華碩出貨.xlsx")
    first, second = all_orders()
    return first, second


def test_change_on_excel_orders_goes_to_the_order_with_the_same_customer(isolated_db, monkeypatch):
    """探測重現：AI 只讀出異動的那一趟（乙），以前按位置套到第一張（甲被改成乙），現在依客戶對到第二張。"""
    set_role(GROUP, "華碩")
    set_setting("提醒對象ID", BOSS)
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試經銷乙", quantity="2 張"))])
    first, second = asus_excel_orders()

    reply("e-change", "【異動】測試經銷乙改 2 張", quoted="m-xlsx")
    run_jobs()

    assert get_order(first["id"]) == first  # 甲那一趟完全沒動
    after = get_order(second["id"])
    assert after["customer"] == "測試經銷乙" and after["quantity_text"] == "2 張"
    assert after["version"] == second["version"] + 1
    assert event_row("e-change")["status"] == "auto"
    assert [m for m in outbox() if m["kind"] == "push"] == []


def test_change_result_matched_by_customer_ignores_spaces(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試光電  B", delivery_time="15:00前"))])
    first, second = make_orders(2)  # 客戶是「測試光電 A」「測試光電 B」

    reply("e-change", "【異動】測試光電  B 交貨時間改 15:00前")
    run_jobs()

    assert get_order(first["id"])["delivery_time"] == ""
    assert get_order(second["id"])["delivery_time"] == "15:00前"


def test_change_result_matched_by_a_unique_customer_word(bot_db, monkeypatch):
    # 名稱不完全一樣，但「測試貿易」只出現在第二張單：照派車配對的「確定」規則對到它
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試貿易竹北廠", delivery_time="15:00前"))])
    first = make_orders(1, customer="測試光電")[0]  # 兩張單都記同一則原訊息（make_orders 預設 m-orig）
    second = make_orders(1, customer="測試貿易")[0]

    reply("e-change", "【異動】測試貿易竹北廠交貨時間改 15:00前")
    run_jobs()

    assert get_order(first["id"])["delivery_time"] == ""
    assert get_order(second["id"])["delivery_time"] == "15:00前"


def test_change_result_that_matches_no_order_is_parked_in_the_inbox(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試別家", delivery_time="15:00前"))])
    first, second = make_orders(2)
    before = [get_order(first["id"]), get_order(second["id"])]

    reply("e-change", "【異動】測試別家交貨時間改 15:00前")
    run_jobs()

    assert [get_order(first["id"]), get_order(second["id"])] == before  # 對不到就不套用
    row = event_row("e-change")
    assert row["status"] == "pending" and "測試別家" in row["note"] and "收件匣" in row["note"]
    [push] = [m for m in outbox() if m["kind"] == "push"]
    assert push["target"] == BOSS and "【異動】" in push["text"] and "收件匣" in push["text"]
    [job] = jobs()
    assert job["status"] == "done" and "測試別家" in job["result_note"]


def test_change_result_that_matches_two_orders_is_parked_in_the_inbox(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試光電", delivery_time="15:00前"))])
    first, second = make_orders(2, customer="測試光電")  # 同一家兩趟：分不出是哪一趟
    before = [get_order(first["id"]), get_order(second["id"])]

    reply("e-change", "【異動】測試光電交貨時間改 15:00前")
    run_jobs()

    assert [get_order(first["id"]), get_order(second["id"])] == before
    assert event_row("e-change")["status"] == "pending"
    assert len([m for m in outbox() if m["kind"] == "push"]) == 1


def test_change_applies_the_matched_result_and_parks_the_rest(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試光電 B", delivery_time="15:00前"),
                                    ai_order(customer="測試別家", delivery_time="16:00前"))])
    first, second = make_orders(2)

    reply("e-change", "【異動】測試光電 B 交貨時間改 15:00前，測試別家改 16:00前")
    run_jobs()

    assert get_order(first["id"])["delivery_time"] == ""
    assert get_order(second["id"])["delivery_time"] == "15:00前"
    assert event_row("e-change")["status"] == "pending"
    note = jobs()[0]["result_note"]
    assert second["order_no"] in note and "測試別家" in note


TWO_CUSTOMERS_MSG = ("客戶：測試光電\n提貨：12/10 09:00 測試甲倉\n交貨：測試乙倉\n\n"
                     "客戶：測試精密\n提貨：12/10 10:00 測試丙倉\n交貨：測試丁倉")


def two_customer_orders() -> list[dict]:
    """一則訊息建了兩張單：測試光電、測試精密，取貨日都是 12/10。"""
    base = {"origin": "測試甲倉", "destination": "測試乙倉", "ship_date": "2026-12-10", "source": "line_text",
            "source_text": TWO_CUSTOMERS_MSG, "source_group_role": "專車", "source_message_id": "m-orig",
            "source_user_id": USER, "created_by": "ai"}
    return [service.create_order({**base, "customer": name}) for name in ("測試光電", "測試精密")]


def test_explicit_change_date_moves_only_the_order_whose_customer_is_named(bot_db, monkeypatch):
    """final re-review N1：「測試精密 提貨改 12/12」不能把測試光電的取貨日也改成 12/12。"""
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試光電", pickup_date="2026/12/10"),
                                    ai_order(customer="測試精密", pickup_date="2026/12/12"))])
    first, second = two_customer_orders()

    with clock.at("2026-12-03T09:00:00"):
        reply("e-change", "【異動】測試精密 提貨改 12/12")
        run_jobs()

    assert get_order(first["id"])["ship_date"] == "2026-12-10"
    assert get_order(second["id"])["ship_date"] == "2026-12-12"


def test_explicit_change_date_still_wins_for_the_named_customer_when_the_ai_copied_the_old_date(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試光電", pickup_date="2026/12/10"),
                                    ai_order(customer="測試 精密", pickup_date="2026/12/10"))])  # AI 照抄原文的 12/10
    first, second = two_customer_orders()

    with clock.at("2026-12-03T09:00:00"):
        reply("e-change", "【異動】測試 精密 提貨改 12/12")  # 空白不影響（跟對單同一套去空白比對）
        run_jobs()

    assert get_order(first["id"])["ship_date"] == "2026-12-10"
    assert get_order(second["id"])["ship_date"] == "2026-12-12"


def test_explicit_change_date_without_a_customer_is_not_forced_onto_several_orders(bot_db, monkeypatch):
    """好幾張原單、異動沒寫是哪個客戶：明確日期不替任何一張決定，照 AI 各自讀到的（這裡兩張都照抄 12/10）。"""
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試光電", pickup_date="2026/12/10"),
                                    ai_order(customer="測試精密", pickup_date="2026/12/10"))])
    first, second = two_customer_orders()

    with clock.at("2026-12-03T09:00:00"):
        reply("e-change", "【異動】提貨改 12/12")
        run_jobs()

    assert get_order(first["id"])["ship_date"] == "2026-12-10"
    assert get_order(second["id"])["ship_date"] == "2026-12-10"


def test_relative_shift_in_a_multi_order_change_moves_only_the_matched_order(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result(ai_order(customer="測試光電 B", pickup_date="2026/12/10"))])
    first, second = make_orders(2)  # 取貨日都是 12/10

    reply("e-change", "【異動】測試光電 B 提貨延後一天")
    run_jobs()

    assert get_order(first["id"])["ship_date"] == "2026-12-10"
    assert get_order(second["id"])["ship_date"] == "2026-12-11"


def test_relative_shift_in_a_multi_order_change_without_a_match_moves_nothing(bot_db, monkeypatch):
    fake_ai(monkeypatch, [ai_result()])  # AI 什麼都沒讀出來：好幾張原單時不知道要動哪一張
    first, second = make_orders(2)
    before = [get_order(first["id"]), get_order(second["id"])]

    reply("e-change", "【異動】提貨延後一天")
    run_jobs()

    assert [get_order(first["id"]), get_order(second["id"])] == before


# ---------------------------------------------------------------- service.update_order_in
def test_update_order_in_ignores_version_and_skips_closed_check(isolated_db):
    [order] = make_orders(1)
    with db.transaction() as conn:
        service.update_order_in(conn, order["id"], {"delivery_time": "13:00", "version": 99}, "LINE 機器人")
    after = get_order(order["id"])
    assert (after["delivery_time"], after["version"]) == ("13:00", order["version"] + 1)
    assert audits(order["id"])[-1]["actor"] == "LINE 機器人"

    with pytest.raises(db.NotFoundError):
        with db.transaction() as conn:
            service.update_order_in(conn, 9999, {"note": "x"}, "LINE 機器人")


def test_board_update_still_checks_version_and_closed(isolated_db):
    [order] = make_orders(1)
    with pytest.raises(service.VersionConflictError):
        service.update_order(order["id"], {"version": 99, "note": "x"})
    with db.transaction() as conn:
        conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = ?", (order["id"],))
    with pytest.raises(db.ConflictError) as closed:
        service.update_order(order["id"], {"version": order["version"], "note": "x"})
    assert closed.value.code == "ORDER_CLOSED"


def test_orders_by_source(isolated_db):
    first, second = make_orders(2)
    make_orders(1, msg_id="m-other")
    with db.transaction() as conn:
        conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = ?", (second["id"],))
    with db.reading() as conn:
        assert [o["id"] for o in bot_apply.orders_by_source(conn, "m-orig")] == [first["id"]]
        assert bot_apply.orders_by_source(conn, "") == []  # 手動建的單 source_message_id 是空的，不能被空字串配到


def test_orders_by_source_includes_converted_orders_once_and_in_id_order(isolated_db):
    [from_source] = make_orders(1)  # source_message_id = m-orig
    [converted] = make_orders(1, msg_id="")  # 轉單綁定到 m-orig
    [both] = make_orders(1, msg_id="m-dup")  # 來源訊息與轉單綁定是同一則
    [echoed] = make_orders(1, msg_id="")  # 只是看板貼出去的訊息綁著
    [gone] = make_orders(1, msg_id="")  # 轉單綁定，但已經取消
    bindings = [("m-orig", converted, "converted"), ("m-dup", both, "converted"),
                ("m-echo", echoed, "echo"), ("m-gone", gone, "converted")]
    with db.transaction() as conn:
        for message_id, order, reason in bindings:
            conn.execute("INSERT INTO order_line_messages (message_id, order_id, bound_reason, created_at) "
                         "VALUES (?, ?, ?, '2026-12-03T10:00:00')", (message_id, order["id"], reason))
        conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = ?", (gone["id"],))
    with db.reading() as conn:
        found = lambda message_id: [o["id"] for o in bot_apply.orders_by_source(conn, message_id)]  # noqa: E731
        assert found("m-orig") == [from_source["id"], converted["id"]]
        assert found("m-dup") == [both["id"]]  # 同一張單只出現一次
        assert found("m-echo") == []  # 'echo' 不是它建的單
        assert found("m-gone") == []  # 取消過的不算


# ---------------------------------------------------------------- 取消的單不進報表（Task 9 帶過來的）
def test_cancelled_order_absent_from_roster_preview(isolated_db):
    [order] = make_orders(1, fleet_type="大車")
    before = service.roster_preview("2026-12-10", "大車")
    assert [row["order_no"] for row in before["pending"]] == [order["order_no"]]

    with db.transaction() as conn:
        conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = ?", (order["id"],))
    after = service.roster_preview("2026-12-10", "大車")
    assert after["counts"] == {"execution_trips": 0, "drivers": 0, "support_references": 0,
                               "pending": 0, "future_returns": 0}
    assert order["order_no"] not in after["roster_text"]


def test_cancelled_order_absent_from_health_and_exports(isolated_db):
    from fastapi.testclient import TestClient
    from openpyxl import load_workbook

    from app import main

    kept, dropped = make_orders(2)
    with db.transaction() as conn:
        conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = ?", (dropped["id"],))
    with TestClient(main.app) as client:
        stats = client.get("/api/health").json()["stats"]
        csv_text = client.get("/api/export/csv").content.decode("utf-8-sig")
        workbook = load_workbook(io.BytesIO(client.get("/api/export/xlsx").content))
    assert stats["total_active"] == 1 and stats["pending_verify"] == 1
    assert kept["order_no"] in csv_text and dropped["order_no"] not in csv_text
    summary_nos = [row[0].value for row in workbook["當日派車總表"].iter_rows(min_row=2)]
    assert summary_nos == [kept["order_no"]]


# ---------------------------------------------------------------- P0-2：沒按「回覆」直接寫【取消】【異動】
@pytest.mark.parametrize("text", ["【取消】測試光電 不用來了", "【異動】測試光電 交貨改 16:00"])
def test_unquoted_change_goes_to_the_inbox_without_ai(bot_db, text):
    [order] = make_orders(1)

    result = ingest(text_event("e-loose", text))

    assert result["pending"] == 1
    assert get_order(order["id"])["status"] != "cancelled"
    assert jobs() == []  # 不排 AI、不猜是哪一張
    row = event_row("e-loose")
    assert row["status"] == "pending" and "沒有回覆原訊息" in row["note"]
    [push] = [m for m in outbox() if m["kind"] == "push"]
    assert push["target"] == BOSS and f"「{text}」" in push["text"]
    assert [m for m in outbox() if m["kind"] == "reply"] == []  # 專車群不回話


@pytest.mark.parametrize(("role", "hint"), [("大車", True), ("小車", True), ("華碩", False)])
def test_unquoted_change_teaches_how_to_reply_only_in_the_fleet_groups(isolated_db, role, hint):
    set_role(GROUP, role)
    set_setting("提醒對象ID", BOSS)

    ingest(text_event("e-loose", "【取消】明天那趟不用了"))

    replies = [m["text"] for m in outbox() if m["kind"] == "reply"]
    assert replies == ([bot_router.QUOTE_HINT] if hint else [])
    assert event_row("e-loose")["status"] == "pending"


def test_unquoted_change_in_an_ignored_group_is_only_logged(isolated_db):
    ingest(text_event("e-loose", "【取消】明天那趟不用了", group="Cgroup-unset"))
    assert event_row("e-loose")["status"] == "ignored"
    assert outbox() == []


def test_unquoted_change_message_is_truncated_to_60_chars_in_the_notice(bot_db):
    text = "【異動】" + "測" * 100
    ingest(text_event("e-loose", text))
    [push] = [m for m in outbox() if m["kind"] == "push"]
    assert f"「{text[:60]}」" in push["text"]


@pytest.mark.parametrize("text", ["【取消】測試光電 A 不用了", "【取消】測試光電 A 12/10 不用了"])
def test_cancel_naming_a_customer_with_several_trips_cancels_nothing(bot_db, text):
    """同一家客戶好幾趟、沒用日期分開（或同一天好幾趟）：分不出是哪一趟，一張都不動，進收件匣。"""
    first, second = make_orders(2, customer="測試光電 A")
    third = make_orders(1, customer="測試光電 B")[0]

    with clock.at("2026-12-04T09:00:00"):
        result = reply("e-cancel", text)

    assert result["pending"] == 1
    assert [get_order(o["id"])["status"] == "cancelled" for o in (first, second, third)] == [False, False, False]
    assert "沒寫是哪一張" in event_row("e-cancel")["note"]


def test_cancel_with_a_date_picks_one_trip_of_the_same_customer(bot_db):
    first, second = make_orders(2, customer="測試光電 A")
    with db.transaction() as conn:
        conn.execute("UPDATE orders SET ship_date = '2026-12-11' WHERE id = ?", (second["id"],))

    with clock.at("2026-12-04T09:00:00"):
        reply("e-cancel", "【取消】測試光電 A 12/11 那趟不用了")

    assert get_order(first["id"])["status"] != "cancelled"
    assert get_order(second["id"])["status"] == "cancelled"
