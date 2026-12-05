"""司機在大／小車群回「收到」「XX 結束」（F6）與司機面板資料測試（全為虛構資料）。"""
from __future__ import annotations

import sqlite3
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import ai_jobs, bot_router, clock, db, dispatch, drivers, line_ingest, line_send, main, service
from conftest import GROUP, fake_ai, set_role, set_setting, text_event

DISPATCHER = "Udispatcher-1"
DRIVER = "Udriver-1"


def ingest(*events: dict) -> dict:
    return line_ingest.ingest_line_events(list(events), fetch_media=False)


def run_jobs() -> None:
    runner = ai_jobs.AiJobRunner()
    while runner.run_once():
        pass


def send(eid: str, text: str, *, msg_id: str = "") -> None:
    """派車人在群組貼一則訊息，並讓 AI 工作佇列把它做完。"""
    ingest(text_event(eid, text, user=DISPATCHER, msg_id=msg_id or f"m-{eid}"))
    run_jobs()


def say(eid: str, text: str, *, user: str = DRIVER) -> dict:
    """司機（或任何非派車人）在群組說一句話。"""
    return ingest(text_event(eid, text, user=user))


def add_driver(name: str, user_id: str = "", **extra) -> dict:
    return drivers.create_driver({"name": name, "line_user_id": user_id, **extra})


def make_order(**changes) -> dict:
    data = {
        "customer": "測試客戶甲", "origin": "測試甲倉", "destination": "測試乙倉",
        "ship_date": clock.today().isoformat(), "stated_weight": 100, "stated_pieces": 2,
    }
    return service.create_order({**data, **changes})


def verified_order(**changes) -> dict:
    order = make_order(**changes)
    return service.verify_order(order["id"], order["version"])


def three_orders() -> tuple[dict, dict, dict]:
    """名稱彼此完全不重疊的三張單：派車訊息只寫客戶名就能直接配到（不會去問 AI）。"""
    return (
        make_order(customer="星河貿易", origin="星河一倉", destination="雲端港"),
        make_order(customer="山嵐物流社", origin="山嵐二倉", destination="湖畔站"),
        make_order(customer="海藍食品行", origin="海藍三倉", destination="岩岸站"),
    )


def dispatch_to(order_id: int, driver: str, message_id: str = "m-direct") -> None:
    with db.transaction() as conn:
        dispatch.record_dispatch(conn, order_id, driver, "大車", message_id)


def get_order(order_id: int) -> dict:
    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
    assert row
    return row


def set_order_status(order_id: int, status: str) -> None:
    with db.transaction() as conn:
        db.update(conn, "orders", order_id, {"status": status})


def trips_of(order_id: int) -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM trips WHERE order_id = ? ORDER BY seq", (order_id,))


def outbox() -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM line_outbox ORDER BY id")


def jobs() -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM ai_jobs ORDER BY id")


def audits(order_id: int, action: str) -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM audit_logs WHERE order_id = ? AND action = ? ORDER BY id",
                       (order_id, action))


def event_row(eid: str) -> dict:
    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM line_events WHERE event_id = ?", (eid,))
    assert row
    return row


def panel() -> dict[str, dict]:
    return {d["name"]: d for d in drivers.board_view(clock.today())}


def pin(hhmm: str, *, days: int = 0):
    """把「處理這則訊息的時間」固定在今天（或前幾天）的某個時刻。"""
    day = clock.today() + timedelta(days=days)
    return clock.at(f"{day.isoformat()}T{hhmm}:00")


@pytest.fixture()
def big_group(isolated_db, monkeypatch):
    """大車群、派車人已設定；AI 預設不應該被呼叫（被呼叫就會 AssertionError）。"""
    set_role(GROUP, "大車")
    set_setting("派車人ID", DISPATCHER)
    fake_ai(monkeypatch, [])
    yield


def two_trips(driver: str = "測試阿明") -> tuple[dict, dict]:
    """同一位司機兩趟：甲倉出發、乙倉出發（兩趟的客戶和地點都不同）。"""
    first = make_order(customer="測試客戶甲", origin="測試甲倉", destination="測試丙倉")
    second = make_order(customer="測試客戶乙", origin="測試乙倉", destination="測試丁倉")
    dispatch_to(first["id"], driver)
    dispatch_to(second["id"], driver)
    return first, second


# ---------------------------------------------------------------- 路由
@pytest.mark.parametrize("text, kind", [
    ("空車", "driver_done"), ("完成", "driver_done"), ("測試乙倉結束", "driver_done"),
    ("收到，已完成", "driver_done"),  # 先看結束／完成：同舊機器人的規則順序
    ("收到", "driver_ack"), ("OK", "driver_ack"), ("ok!", "driver_ack"), ("好", "driver_ack"),
    ("好的。", "driver_ack"), ("了解 ！", "driver_ack"), ("👌", "driver_ack"),
    ("收到，明天幾點？", None),  # 整句才算「收到」：後面接問題就不是確認
    ("好像不行", None), ("Ok", None), ("謝謝", None),
])
def test_route_kinds_for_a_driver(big_group, text, kind):
    n = line_ingest._normalize(text_event("e-route", text, user=DRIVER))
    with db.reading() as conn:
        decision = bot_router.route(conn, n, "大車")
    assert (decision.kind if decision else None) == kind


def test_route_asks_for_member_name_only_for_unknown_senders(big_group):
    n = line_ingest._normalize(text_event("e-route", "空車", user=DRIVER))
    with db.reading() as conn:
        assert bot_router.route(conn, n, "大車").needs_member_name is True
    add_driver("測試阿明", DRIVER)
    with db.reading() as conn:
        assert bot_router.route(conn, n, "大車").needs_member_name is False
    ack = line_ingest._normalize(text_event("e-route2", "收到", user="Uother"))
    with db.reading() as conn:
        assert bot_router.route(conn, ack, "大車").needs_member_name is True


def test_message_without_user_id_is_not_a_driver_report(big_group):
    say("e-noid", "空車", user="")
    assert drivers.list_drivers() == []
    assert event_row("e-noid")["status"] != "auto"  # 沒有 userId 分不出是誰：交回看板原本的收件規則
    # 電腦版 LINE 沒帶 userId、有 @ 的訊息（就算裡面有「完成」兩個字）：分不出是不是派車人，進收件匣（P0-5），不算司機回報
    say("e-noid2", "@測試阿明 測試客戶甲 完成", user="")
    assert jobs() == [] and event_row("e-noid2")["status"] == "pending"
    assert drivers.list_drivers() == []


# ---------------------------------------------------------------- F6：結束／空車
def test_done_with_place_completes_that_trip(big_group):
    add_driver("測試阿明", DRIVER)
    first, second = two_trips()
    version = get_order(second["id"])["version"]

    result = say("e-done", "測試乙倉結束")

    assert result["auto"] == 1
    [trip_a] = trips_of(first["id"])
    [trip_b] = trips_of(second["id"])
    assert (trip_a["status"], trip_a["completed_at"]) == ("dispatched", None)  # 甲倉那趟沒動
    assert trip_b["status"] == "completed" and trip_b["completed_at"]
    assert trip_b["acked_at"] == trip_b["completed_at"]  # 沒回過「收到」就結束：補上確認時間（同看板）
    after = get_order(second["id"])
    assert after["version"] == version + 1
    assert after["status"] == "in_progress"  # 全部車次完成仍待內勤結案（_sync 的規則）
    assert get_order(first["id"])["status"] == "dispatched_unacked"
    [log] = audits(second["id"], "line_driver_done")
    assert log["actor"] == "LINE 機器人" and log["trip_id"] == trip_b["id"] and "測試阿明" in log["detail"]

    [driver] = drivers.list_drivers()
    assert driver["last_empty_at"] == trip_b["completed_at"] and driver["last_report_text"] == "測試乙倉結束"
    row = panel()["測試阿明"]
    assert row["needs_pick"] is False
    assert [t["order_no"] for t in row["open_trips"]] == [first["order_no"]]
    assert outbox() == []  # 今天沒有未派的單：不回覆
    note = event_row("e-done")["note"]
    assert second["order_no"] in note and event_row("e-done")["status"] == "auto"


def test_plain_empty_needs_pick(big_group):
    add_driver("測試阿明", DRIVER)
    first, second = two_trips()

    say("e-empty", "空車")

    assert [trips_of(o["id"])[0]["status"] for o in (first, second)] == ["dispatched", "dispatched"]
    row = panel()["測試阿明"]
    assert row["needs_pick"] is True
    assert row["last_empty_at"] and row["last_report_text"] == "空車"
    assert len(row["open_trips"]) == 2
    assert "請" in event_row("e-empty")["note"]  # 事件紀錄寫明還要人點選


def test_done_result_for_the_caller(big_group):
    add_driver("測試阿明")
    _, second = two_trips()
    at = clock.now_iso()
    with db.transaction() as conn:
        assert dispatch.driver_done(conn, "測試阿明", "空車", at, clock.today()) == {
            "completed": [], "needs_pick": True}
        assert dispatch.driver_done(conn, "測試阿明", "測試乙倉結束", at, clock.today()) == {
            "completed": [second["order_no"]], "needs_pick": False}
        # 沒有任何車次可以點選：不用提醒
        assert dispatch.driver_done(conn, "沒有車次的人", "空車", at, clock.today()) == {
            "completed": [], "needs_pick": False}


def test_ambiguous_place_does_not_guess(big_group):
    add_driver("測試阿明", DRIVER)
    first, second = two_trips()
    say("e-amb", "測試結束")  # 兩趟都有「測試」：候選兩筆、沒有獨有的名稱 → 不猜
    assert all(trips_of(o["id"])[0]["status"] == "dispatched" for o in (first, second))
    assert panel()["測試阿明"]["needs_pick"] is True


def test_single_candidate_completes_even_without_a_unique_name(big_group):
    add_driver("測試阿明", DRIVER)
    order = make_order()
    dispatch_to(order["id"], "測試阿明")
    # 「測試」只有兩個字（不算獨有的名稱），但這位司機的車次裡只有這一趟對得上
    say("e-one", "測試 完成")
    assert trips_of(order["id"])[0]["status"] == "completed"


def test_only_this_drivers_due_open_trips_are_candidates(big_group):
    add_driver("測試阿明", DRIVER)
    tomorrow = (clock.today() + timedelta(days=1)).isoformat()
    others = make_order(customer="山嵐物流社", origin="山嵐二倉", destination="湖畔站")
    dispatch_to(others["id"], "測試小華")  # 別人的車次不能被我結束
    future = make_order(customer="星河貿易", origin="星河一倉", destination="雲端港", ship_date=tomorrow)
    dispatch_to(future["id"], "測試阿明")  # 還沒到出車日
    cancelled = make_order(customer="海藍食品行", origin="海藍三倉", destination="岩岸站")
    dispatch_to(cancelled["id"], "測試阿明")
    set_order_status(cancelled["id"], "cancelled")  # 取消的單：車次狀態還停在 dispatched
    undated = make_order(customer="松濤物流", origin="松濤四倉", destination="礁石站", ship_date="")
    dispatch_to(undated["id"], "測試阿明")  # 沒有出車日照樣算（日期可能還沒補）

    say("e-1", "山嵐二倉結束")
    say("e-2", "星河一倉結束")
    say("e-3", "海藍三倉結束")

    assert trips_of(others["id"])[0]["status"] == "dispatched"
    assert trips_of(future["id"])[0]["status"] == "dispatched"
    assert trips_of(cancelled["id"])[0]["status"] == "dispatched"
    assert get_order(cancelled["id"])["status"] == "cancelled"
    assert panel()["測試阿明"]["needs_pick"] is True
    assert [t["order_no"] for t in panel()["測試阿明"]["open_trips"]] == [undated["order_no"]]

    say("e-4", "松濤四倉結束")
    assert trips_of(undated["id"])[0]["status"] == "completed"
    assert trips_of(future["id"])[0]["status"] == "dispatched"


def test_done_replies_unassigned_today(big_group):
    add_driver("測試阿明", DRIVER)
    first = make_order(customer="測試客戶甲", pickup_time="09:00")
    second = make_order(customer="虛構客戶乙", origin="虛構丙倉", pickup_time="10:30")
    make_order(customer="明天的單", ship_date=(clock.today() + timedelta(days=1)).isoformat())
    cancelled = make_order(customer="取消的單")
    set_order_status(cancelled["id"], "cancelled")
    assigned = make_order(customer="已派的單")
    dispatch_to(assigned["id"], "測試小華")

    say("e-left", "空車")

    [message] = outbox()
    assert message["kind"] == "reply"
    assert message["text"] == (
        "測試阿明 已空車，今天還有 2 趟沒派：\n"
        f"・{first['order_no']} 測試客戶甲 09:00 測試甲倉\n"
        f"・{second['order_no']} 虛構客戶乙 10:30 虛構丙倉")


def test_unassigned_reply_lists_at_most_five_and_counts_all(big_group):
    add_driver("測試阿明", DRIVER)
    orders = [make_order(customer=f"虛構客戶{i}") for i in range(7)]
    say("e-many", "空車")
    [message] = outbox()
    lines = message["text"].splitlines()
    assert lines[0] == "測試阿明 已空車，今天還有 7 趟沒派："
    assert [line.split()[0] for line in lines[1:]] == [f"・{o['order_no']}" for o in orders[:5]]


def test_today_unassigned_filters(isolated_db):
    today = clock.today()
    plain = make_order(customer="未派單")
    dispatched = make_order(customer="已派單")
    dispatch_to(dispatched["id"], "測試阿明")
    empty_trip = make_order(customer="有空車次的單")
    service.add_trip(empty_trip["id"], {"version": empty_trip["version"]})  # 看板建了車次但還沒填司機
    for status in ("completed", "archived", "cancelled"):
        set_order_status(make_order(customer=f"{status}單")["id"], status)
    make_order(customer="明天的單", ship_date=(today + timedelta(days=1)).isoformat())
    make_order(customer="昨天的單", ship_date=(today - timedelta(days=1)).isoformat())
    make_order(customer="沒日期的單", ship_date="")

    with db.reading() as conn:
        found = dispatch._today_unassigned(conn, today)
    assert [o["id"] for o in found] == [plain["id"], empty_trip["id"]]
    with db.reading() as conn:
        assert dispatch.unassigned_reply(conn, "測試阿明", today - timedelta(days=30)) == ""  # 沒有未派的單：不回覆


def test_dispatcher_saying_done_is_not_driver_report(big_group):
    add_driver("測試派車員", DISPATCHER)  # 就算派車人也在司機名單裡
    order = make_order()
    dispatch_to(order["id"], "測試阿明")
    before = get_order(order["id"])

    result = say("e-boss1", "完成", user=DISPATCHER)
    say("e-boss2", "收到", user=DISPATCHER)

    assert result["auto"] == 1
    assert [j["type"] for j in jobs()] == ["dispatch", "dispatch"]  # 派車人的話照舊進派車配對
    boss = drivers.list_drivers()[0]
    assert boss["last_empty_at"] is None and boss["last_report_text"] == ""
    assert trips_of(order["id"])[0]["status"] == "dispatched"
    assert get_order(order["id"])["version"] == before["version"]
    assert panel()["測試派車員"]["needs_pick"] is False
    assert [d["name"] for d in drivers.list_drivers()] == ["測試派車員"]  # 沒有因此多建司機


# ---------------------------------------------------------------- 司機身分
def test_unknown_driver_auto_created(big_group, monkeypatch):
    calls: list[tuple[str, str]] = []

    def fake_member_name(group_id: str, user_id: str) -> str:
        calls.append((group_id, user_id))
        # 連 LINE 不能握著資料庫的寫入鎖：另開連線搶鎖，搶不到就會丟 OperationalError
        probe = sqlite3.connect(db.db_path(), timeout=0.2, isolation_level=None)
        try:
            probe.execute("BEGIN IMMEDIATE")
            probe.execute("ROLLBACK")
        finally:
            probe.close()
        return "測試新司機"

    monkeypatch.setattr(line_send, "member_name", fake_member_name)

    say("e-new", "空車", user="Unew-1")

    [driver] = drivers.list_drivers()
    assert (driver["name"], driver["line_user_id"]) == ("測試新司機", "Unew-1")
    assert driver["last_empty_at"] and driver["last_report_text"] == "空車" and driver["active"] == 1
    assert calls == [(GROUP, "Unew-1")]

    say("e-new2", "完成", user="Unew-1")  # 已在名單裡：不再查名稱、不重複建檔
    assert calls == [(GROUP, "Unew-1")]
    assert [d["name"] for d in drivers.list_drivers()] == ["測試新司機"]


def test_unknown_driver_without_a_name_lookup_uses_the_user_id(big_group):
    say("e-noname", "收到", user="Uanon-9")  # 沒有 LINE token：查不到暱稱，同舊機器人 `|| userId`
    [driver] = drivers.list_drivers()
    assert (driver["name"], driver["line_user_id"]) == ("Uanon-9", "Uanon-9")


def test_display_name_matching_a_listed_driver_binds_instead_of_duplicating(big_group, monkeypatch):
    add_driver("測試阿明", aliases="明哥")  # 名單上有名字、還沒有 LINE userId
    monkeypatch.setattr(line_send, "member_name", lambda group_id, user_id: "明哥")
    say("e-alias", "空車", user="Ualias-1")
    [driver] = drivers.list_drivers()
    assert (driver["name"], driver["line_user_id"]) == ("測試阿明", "Ualias-1")
    assert driver["last_report_text"] == "空車"


def test_known_user_id_is_used_even_if_the_display_name_changed(big_group, monkeypatch):
    add_driver("測試阿明", DRIVER)
    monkeypatch.setattr(line_send, "member_name", lambda *args: pytest.fail("名單上的人不用查暱稱"))
    say("e-known", "空車")
    assert drivers.list_drivers()[0]["last_report_text"] == "空車"


# ---------------------------------------------------------------- 司機回「收到」
def test_ack_marks_latest_dispatch_batch(big_group):
    add_driver("阿明", DRIVER)
    order = make_order()
    send("e-d1", "@阿明 測試客戶甲", msg_id="m-d1")
    [trip] = trips_of(order["id"])
    assert trip["status"] == "dispatched" and trip["acked_at"] is None
    version = get_order(order["id"])["version"]
    sent_before = outbox()

    result = say("e-ack", "收到")

    assert result["auto"] == 1
    [trip] = trips_of(order["id"])
    assert trip["status"] == "acked" and trip["acked_at"]
    after = get_order(order["id"])
    assert after["status"] == "in_progress"  # 唯一一趟已確認：沒有 dispatched、也沒有 pending
    assert after["version"] == version + 1
    [log] = audits(order["id"], "line_ack")
    assert log["actor"] == "LINE 機器人" and log["trip_id"] == trip["id"]
    assert [m["text"] for m in sent_before] == ["✅ 收到派車訊息（1 位司機），配對中"]  # 派車人那則的回覆
    assert outbox() == sent_before  # 司機說「收到」不回覆
    assert "1 趟" in event_row("e-ack")["note"]


def test_ack_only_touches_the_newest_batch_ranked_by_message_not_by_dispatched_at(big_group):
    add_driver("阿明", DRIVER)
    first, second, _ = three_orders()
    with pin("08:00"):
        send("e-m1", "@阿明 星河貿易", msg_id="m-1")
    with pin("09:00"):
        send("e-m2", "@阿明 山嵐物流社", msg_id="m-2")
    with pin("10:00"):
        send("e-m3", "@阿明 星河貿易", msg_id="m-3")  # 重貼第一張：dispatch_message_id 改成 m-3，dispatched_at 不變
    [trip_a] = trips_of(first["id"])
    [trip_b] = trips_of(second["id"])
    assert trip_a["dispatch_message_id"] == "m-3" and trip_b["dispatch_message_id"] == "m-2"
    assert trip_b["dispatched_at"] > trip_a["dispatched_at"]  # 照 dispatched_at 排，最新的會是第二張

    say("e-ack", "OK")

    assert trips_of(first["id"])[0]["status"] == "acked"  # 最近一則派車訊息（m-3）點名的是第一張
    assert trips_of(second["id"])[0]["status"] == "dispatched"
    say("e-ack2", "收到")  # 最新那批已經確認過：不會往回去確認更早的
    assert trips_of(second["id"])[0]["status"] == "dispatched"
    assert "沒有" in event_row("e-ack2")["note"]


def test_ack_acks_every_trip_of_the_newest_message(big_group):
    add_driver("阿明", DRIVER)
    first, second, third = three_orders()
    send("e-old", "@阿明 海藍食品行", msg_id="m-old")
    send("e-two", "@阿明 星河貿易\n@阿明 山嵐物流社", msg_id="m-two")
    say("e-ack", "了解")
    assert [trips_of(o["id"])[0]["status"] for o in (first, second, third)] == ["acked", "acked", "dispatched"]


def test_ack_ranks_by_trip_update_time_when_the_message_was_never_logged(big_group):
    """沒有 line_events（例如直接記錄的派車）時，用車次最後更新時間排。"""
    add_driver("測試阿明", DRIVER)
    first = make_order(customer="測試客戶甲")
    second = make_order(customer="測試客戶乙")
    with pin("08:00"):
        dispatch_to(first["id"], "測試阿明", "m-never-1")
    with pin("09:00"):
        dispatch_to(second["id"], "測試阿明", "m-never-2")
    say("e-ack", "好的")
    assert trips_of(first["id"])[0]["status"] == "dispatched"
    assert trips_of(second["id"])[0]["status"] == "acked"


def test_ack_ignores_cancelled_orders_and_other_drivers(big_group):
    add_driver("測試阿明", DRIVER)
    kept, cancelled, other = (make_order(customer=f"測試客戶{name}") for name in "甲乙丙")
    with pin("07:00"):
        dispatch_to(kept["id"], "測試阿明", "m-1")
    with pin("08:00"):
        dispatch_to(cancelled["id"], "測試阿明", "m-2")  # 比較新的派車訊息，但這張單後來被取消
        dispatch_to(other["id"], "測試小華", "m-3")
    set_order_status(cancelled["id"], "cancelled")
    cancelled_version = get_order(cancelled["id"])["version"]

    say("e-ack", "收到")

    assert trips_of(cancelled["id"])[0]["status"] == "dispatched"  # 取消的單不動
    assert get_order(cancelled["id"])["version"] == cancelled_version
    assert get_order(cancelled["id"])["status"] == "cancelled"
    assert trips_of(other["id"])[0]["status"] == "dispatched"  # 別人的車次不動
    # 被取消那張不算「最近一批」，所以確認的是還開著的那張
    assert trips_of(kept["id"])[0]["status"] == "acked"


def test_ack_with_nothing_to_confirm_only_logs(big_group):
    add_driver("測試阿明", DRIVER)
    result = say("e-ack", "收到")
    assert result["auto"] == 1 and outbox() == []
    assert event_row("e-ack")["status"] == "auto" and "測試阿明" in event_row("e-ack")["note"]


def test_ack_needs_the_whole_message(big_group):
    add_driver("測試阿明", DRIVER)
    order = make_order()
    dispatch_to(order["id"], "測試阿明")
    say("e-q", "收到，明天幾點？")
    assert trips_of(order["id"])[0]["status"] == "dispatched"
    assert event_row("e-q")["status"] != "auto"  # 不是確認：交回看板原本的規則


# ---------------------------------------------------------------- 司機面板
def test_board_view_shape_and_order(big_group):
    add_driver("測試阿明", fleet="大車", area="桃園")
    add_driver("測試小華", "Uhua-1", fleet="小車")
    add_driver("測試大雄", "Uxiong-1")
    add_driver("停用的人", active=False)
    first, second = two_trips("測試阿明")
    done = make_order(customer="測試客戶丙", origin="測試丙倉", destination="測試己倉")
    dispatch_to(done["id"], "測試小華")
    future = make_order(customer="未來客戶", ship_date=(clock.today() + timedelta(days=1)).isoformat())
    dispatch_to(future["id"], "測試阿明")
    with pin("09:00"):
        say("e-hua", "測試丙倉結束", user="Uhua-1")
    with pin("11:00"):
        say("e-xiong", "空車", user="Uxiong-1")

    rows = drivers.board_view(clock.today())

    assert [r["name"] for r in rows] == ["測試大雄", "測試小華", "測試阿明"]  # 最後回報時間新的在前，沒回報的在後
    assert "停用的人" not in [r["name"] for r in rows]
    ming = rows[2]
    assert set(ming) == {"name", "fleet", "area", "trips_today", "last_empty_at", "last_report_text",
                         "needs_pick", "open_trips"}
    assert (ming["fleet"], ming["area"], ming["trips_today"]) == ("大車", "桃園", 2)  # 明天那趟不算今天
    assert (ming["last_empty_at"], ming["last_report_text"], ming["needs_pick"]) == (None, "", False)
    assert ming["open_trips"] == [
        {"trip_id": trips_of(first["id"])[0]["id"], "order_id": first["id"], "order_no": first["order_no"],
         "customer": "測試客戶甲", "destination": "測試丙倉"},
        {"trip_id": trips_of(second["id"])[0]["id"], "order_id": second["id"], "order_no": second["order_no"],
         "customer": "測試客戶乙", "destination": "測試丁倉"},
    ]  # 明天的車次還輪不到結束，不列
    hua = rows[1]
    assert hua["trips_today"] == 1 and hua["open_trips"] == [] and hua["needs_pick"] is False
    assert rows[0]["needs_pick"] is False  # 空車回報時沒有任何車次可點選
    assert rows[0]["last_empty_at"] > hua["last_empty_at"]


def test_board_view_leaves_out_trips_of_closed_orders(isolated_db):
    add_driver("測試阿明")
    kept = make_order(customer="測試客戶甲")
    dropped = [make_order(customer=f"測試客戶{name}") for name in "乙丙丁"]
    for order in (kept, *dropped):
        dispatch_to(order["id"], "測試阿明")
    for order, status in zip(dropped, ("cancelled", "completed", "archived")):
        set_order_status(order["id"], status)
    row = panel()["測試阿明"]
    # 「今天 N 趟」只排除取消的單：司機跑完、單也結案（或封存）了，趟數不能反而變少（final review Minor 3）
    assert row["trips_today"] == 3
    assert [t["order_no"] for t in row["open_trips"]] == [kept["order_no"]]


def test_later_completion_on_the_board_clears_needs_pick(big_group):
    add_driver("測試阿明", DRIVER)
    first = verified_order(customer="測試客戶甲")
    second = verified_order(customer="測試客戶乙", origin="測試乙倉", destination="測試丁倉")
    with pin("09:00"):
        dispatch_to(first["id"], "測試阿明")
        dispatch_to(second["id"], "測試阿明")
    with pin("10:00"):
        say("e-empty", "空車")
    assert panel()["測試阿明"]["needs_pick"] is True

    with pin("11:00"):  # 內勤在看板上把其中一趟標為完成
        service.update_trip(trips_of(first["id"])[0]["id"],
                            {"version": get_order(first["id"])["version"], "status": "completed"})
    assert panel()["測試阿明"]["needs_pick"] is False
    assert [t["order_no"] for t in panel()["測試阿明"]["open_trips"]] == [second["order_no"]]


def test_a_report_only_counts_for_trips_that_existed_when_it_was_made(big_group):
    add_driver("測試阿明", DRIVER)
    add_driver("測試小華", "Uhua-1")
    early, late_ming, late_hua = (make_order(customer=f"測試客戶{name}") for name in "甲乙丙")
    with pin("09:00"):
        dispatch_to(early["id"], "測試阿明")
    with pin("10:00"):
        say("e-ming", "空車")
        say("e-hua", "空車", user="Uhua-1")  # 小華那時沒有任何車次
    with pin("11:00"):
        dispatch_to(late_ming["id"], "測試阿明")  # 阿明又派了一趟：之前那趟仍沒結案，提醒還在
        dispatch_to(late_hua["id"], "測試小華")  # 小華的新車次是報空車之後才派的：不是他「結束」的那一趟
    assert panel()["測試阿明"]["needs_pick"] is True
    assert panel()["測試小華"]["needs_pick"] is False
    assert panel()["測試小華"]["last_empty_at"]


def test_a_report_from_a_previous_day_is_not_shown_as_needing_a_pick(big_group):
    add_driver("測試阿明", DRIVER)
    order = make_order(ship_date=(clock.today() - timedelta(days=1)).isoformat())
    with pin("09:00", days=-1):
        dispatch_to(order["id"], "測試阿明")
        say("e-old", "空車")
    row = panel()["測試阿明"]
    assert row["last_empty_at"] and row["needs_pick"] is False
    assert len(row["open_trips"]) == 1  # 昨天的車次還沒結案，今天一樣列出來


def test_drivers_board_endpoint(big_group):
    add_driver("測試阿明", DRIVER)
    two_trips()
    say("e-empty", "空車")
    with TestClient(main.app) as client:
        body = client.get("/api/drivers/board").json()
        assert client.get("/api/drivers").status_code == 200  # 原本的名單 API 不受影響
    assert list(body) == ["drivers"]
    [row] = body["drivers"]
    assert row["name"] == "測試阿明" and row["needs_pick"] is True and len(row["open_trips"]) == 2
    assert body["drivers"] == drivers.board_view(clock.today())
