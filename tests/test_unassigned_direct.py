"""未派查詢與私訊（F11）：未派清單、問句解析、報告文字、私訊處理與 /api/unassigned（全為虛構資料）。"""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import ai_draft, ai_jobs, bot_direct, clock, db, dispatch, line_ingest, line_relay, main, service, unassigned
from conftest import direct_event, set_setting

BOSS = "Uboss-1"
STRANGER = "Ustranger-1"
TODAY = date(2026, 12, 3)  # parse_query 的測試固定用這一天（問 1/5 會是明年）
NO_DATE_TITLE = "日期不明，請確認"


def day(offset: int = 0) -> str:
    return (clock.today() + timedelta(days=offset)).isoformat()


def make_order(**changes) -> dict:
    data = {"customer": "測試客戶甲", "origin": "測試甲倉", "destination": "測試乙倉", "ship_date": day()}
    return service.create_order({**data, **changes})


def set_status(order_id: int, status: str) -> None:
    with db.transaction() as conn:
        db.update(conn, "orders", order_id, {"status": status})


def dispatch_to(order_id: int, driver: str = "測試阿明") -> None:
    with db.transaction() as conn:
        dispatch.record_dispatch(conn, order_id, driver, "大車", "m-direct")


def ingest(*events: dict) -> dict:
    return line_ingest.ingest_line_events(list(events), fetch_media=False)


def outbox() -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM line_outbox ORDER BY id")


def event_row(event_id: str) -> dict:
    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM line_events WHERE event_id = ?", (event_id,))
    assert row
    return row


def listing(date_from: date | None, date_to: date) -> dict:
    with db.reading() as conn:
        return unassigned.list_unassigned(conn, date_from, date_to)


def enqueue_job(event_id: str, job_type: str = "order") -> int:
    with db.transaction() as conn:
        job_id = ai_jobs.enqueue(conn, event_id=event_id, type=job_type, group_role="專車",
                                 message_id="", user_id="", text="虛構的叫車訊息")
    assert job_id
    return job_id


def set_job(job_id: int, **values) -> None:
    with db.transaction() as conn:
        db.update(conn, "ai_jobs", job_id, values)


def ask(text: str, user: str = BOSS, eid: str = "d-ask") -> str:
    """派車人私訊一句話，回傳機器人這次回覆的文字（剛好多一則 reply，否則讓測試失敗）。"""
    before = len(outbox())
    ingest(direct_event(eid, text, user))
    sent_now = outbox()[before:]
    assert [m["kind"] for m in sent_now] == ["reply"]
    return sent_now[0]["text"]


@pytest.fixture()
def boss(isolated_db):
    """派車人已設定；AI 沒開（狀態查詢不會真的連本機）。"""
    set_setting("派車人ID", BOSS)
    return BOSS


@pytest.fixture()
def offline_bonsai(monkeypatch):
    monkeypatch.setattr(ai_draft, "bonsai_health", lambda timeout=1.2: {"online": False})


# ---------------------------------------------------------------- 問句解析
@pytest.mark.parametrize("text, expected", [
    ("未派", (None, date(2026, 12, 6), "今天到未來 3 天（含之前漏派的）")),
    ("", (None, date(2026, 12, 6), "今天到未來 3 天（含之前漏派的）")),
    ("還有哪些車", (None, date(2026, 12, 6), "今天到未來 3 天（含之前漏派的）")),
    ("今天未派", (None, TODAY, "今天（含之前漏派的）")),
    ("今日還有哪些", (None, TODAY, "今天（含之前漏派的）")),
    ("明天未派", (date(2026, 12, 4), date(2026, 12, 4), "明天")),
    ("明日沒派的", (date(2026, 12, 4), date(2026, 12, 4), "明天")),
    ("後天", (date(2026, 12, 5), date(2026, 12, 5), "後天")),
    ("12/9 未派", (date(2026, 12, 9), date(2026, 12, 9), "12/09 ")),
    ("12月9日還有哪些", (date(2026, 12, 9), date(2026, 12, 9), "12/09 ")),
    ("12 / 9 未派", (date(2026, 12, 9), date(2026, 12, 9), "12/09 ")),
    ("１２／９未派", (date(2026, 12, 9), date(2026, 12, 9), "12/09 ")),  # 全形數字與斜線
    ("1/5 未派", (date(2027, 1, 5), date(2027, 1, 5), "01/05 ")),  # 12 月問 1/5 = 明年
    ("今天 12/9", (None, TODAY, "今天（含之前漏派的）")),  # 今天／明天／後天的字優先於日期
    ("明天 後天", (date(2026, 12, 4), date(2026, 12, 4), "明天")),
])
def test_parse_query_variants(text, expected):
    assert unassigned.parse_query(text, TODAY) == expected


def test_parse_query_year_rollover_uses_the_180_day_rule():
    # 2026-12-03 往前 180 天是 2026-06-06：比它早的月日算明年，當天和之後算今年。
    assert unassigned.parse_query("6/5 未派", TODAY)[0] == date(2027, 6, 5)
    assert unassigned.parse_query("6/6 未派", TODAY)[0] == date(2026, 6, 6)
    assert unassigned.parse_query("11/20 未派", TODAY)[0] == date(2026, 11, 20)  # 剛過去的日子仍是今年
    assert unassigned.parse_query("1/5 未派", date(2027, 1, 2))[0] == date(2027, 1, 5)


@pytest.mark.parametrize("text", ["13/45 未派", "2/30 未派", "0/0"])
def test_parse_query_ignores_impossible_dates(text):
    assert unassigned.parse_query(text, TODAY) == (None, date(2026, 12, 6), "今天到未來 3 天（含之前漏派的）")


@pytest.mark.parametrize("name, expected", [
    ("today", (None, TODAY, "今天（含之前漏派的）")),
    ("tomorrow", (date(2026, 12, 4), date(2026, 12, 4), "明天")),
    ("upcoming", (None, date(2026, 12, 6), "今天到未來 3 天（含之前漏派的）")),
    ("all", (None, date(2027, 12, 3), "全部未派（含之前漏派的）")),
])
def test_for_range(name, expected):
    assert unassigned.for_range(name, TODAY) == expected


# ---------------------------------------------------------------- 未派清單
def test_unassigned_groups(isolated_db):
    unset = make_order(customer="未指定車隊", pickup_time="09:00", quantity_text="4 件", urgent=True,
                       missing_fields="重量")
    big = make_order(customer="大車沒司機", fleet_type="大車", ship_date=day(1))
    small = make_order(customer="小車沒司機", fleet_type="小車", ship_date=day(2))
    undated = make_order(customer="沒有日期", ship_date="")
    assigned = make_order(customer="已派的單", fleet_type="大車")
    dispatch_to(assigned["id"])

    groups = listing(None, clock.today() + timedelta(days=3))

    assert list(groups) == ["還沒轉到大、小車群", "大車群，還沒指定司機", "小車群，還沒指定司機", NO_DATE_TITLE]
    assert [[o["order_id"] for o in rows] for rows in groups.values()] == [
        [unset["id"]], [big["id"]], [small["id"]], [undated["id"]]]
    assert groups["還沒轉到大、小車群"][0] == {
        "order_id": unset["id"], "order_no": unset["order_no"], "ship_date": day(), "pickup_time": "09:00",
        "customer": "未指定車隊", "origin": "測試甲倉", "destination": "測試乙倉", "quantity_text": "4 件",
        "urgent": True, "missing_fields": "重量", "trip_seq": None, "trip_count": 0,  # 還沒有車次：整張單算一趟
    }
    assert assigned["id"] not in [o["order_id"] for rows in groups.values() for o in rows]


def test_unassigned_excludes_closed_and_driver_assigned_orders(isolated_db):
    plain = make_order(customer="未派單")
    empty_trip = make_order(customer="有空車次的單")
    service.add_trip(empty_trip["id"], {"version": empty_trip["version"]})  # 看板建了車次但還沒填司機
    dispatch_to(make_order(customer="已派單")["id"])
    for status in ("completed", "archived", "cancelled"):
        set_status(make_order(customer=f"{status}單")["id"], status)

    found = [o["order_id"] for rows in listing(None, clock.today()).values() for o in rows]

    assert found == [plain["id"], empty_trip["id"]]


def test_unassigned_date_window_and_undated_group(isolated_db):
    past = make_order(customer="漏派的舊單", ship_date=day(-5))
    today = make_order(customer="今天", ship_date=day())
    later = make_order(customer="三天後", ship_date=day(3))
    far = make_order(customer="四天後", ship_date=day(4))
    undated = make_order(customer="沒日期", ship_date="")
    garbled = make_order(customer="日期寫壞了", ship_date="下週一")  # 護欄會亮紅燈，但這張單不能在報告裡消失

    def ids(date_from, date_to):
        return {title: [o["order_id"] for o in rows] for title, rows in listing(date_from, date_to).items()}

    upcoming = ids(None, clock.today() + timedelta(days=3))
    assert upcoming["還沒轉到大、小車群"] == [past["id"], today["id"], later["id"]]  # 依日期排；漏派的在最前面
    assert upcoming[NO_DATE_TITLE] == [undated["id"], garbled["id"]]
    assert far["id"] not in sum(upcoming.values(), [])

    only_today = ids(clock.today(), clock.today())  # 指定日期：不含漏派的，也不列日期不明
    assert only_today["還沒轉到大、小車群"] == [today["id"]]
    assert only_today[NO_DATE_TITLE] == []


def test_unassigned_sorted_by_date_then_time(isolated_db):
    late = make_order(customer="晚的", ship_date=day(1), pickup_time="15:00")
    early = make_order(customer="早的", ship_date=day(1), pickup_time="08:30")
    no_time = make_order(customer="沒時間", ship_date=day(1))
    first = make_order(customer="更早的一天", ship_date=day(0), pickup_time="23:00")

    [(_, rows)] = [(t, r) for t, r in listing(None, clock.today() + timedelta(days=3)).items() if r]

    assert [o["order_id"] for o in rows] == [first["id"], no_time["id"], early["id"], late["id"]]


def test_today_unassigned_shares_the_query(isolated_db):
    """司機回報結束的回覆（Task 11）和未派報告用同一支查詢。"""
    plain = make_order(customer="未派單")
    big = make_order(customer="大車單", fleet_type="大車")
    make_order(customer="明天的單", ship_date=day(1))
    make_order(customer="沒日期的單", ship_date="")
    with db.reading() as conn:
        found = dispatch._today_unassigned(conn, clock.today())
    assert [o["id"] for o in found] == [plain["id"], big["id"]]  # 不分車隊，依單的先後


# ---------------------------------------------------------------- 以趟計算（final review Important 6）
def add_empty_trip(order: dict, **data) -> None:
    """看板加一趟還沒填司機的車次（拆車或跨日回程）。"""
    current = service.get_order_by_id(order["id"], include_audit=False)
    service.add_trip(order["id"], {"version": current["version"], **data})


def all_rows(groups: dict) -> list[dict]:
    return [o for rows in groups.values() for o in rows]


def test_partially_dispatched_order_still_lists_the_trip_without_a_driver(isolated_db):
    """探測重現：兩趟的單、一趟有司機 → 以前整張單都不算未派（list 回 0 筆）。"""
    order = make_order(customer="拆車的單", fleet_type="大車")
    dispatch_to(order["id"])
    add_empty_trip(order)

    rows = all_rows(listing(None, clock.today()))

    assert [(o["order_id"], o["trip_seq"], o["trip_count"]) for o in rows] == [(order["id"], 2, 2)]


def test_each_trip_without_a_driver_is_counted_and_uses_its_own_date(isolated_db):
    order = make_order(customer="來回的單", ship_date=day())
    add_empty_trip(order)  # 去程：今天
    add_empty_trip(order, leg_type="return", trip_date=day(2))  # 回程：後天
    plain = make_order(customer="還沒建車次的單", ship_date=day())

    today_rows = all_rows(listing(clock.today(), clock.today()))
    upcoming_rows = all_rows(listing(None, clock.today() + timedelta(days=3)))

    assert [(o["order_id"], o["trip_seq"]) for o in today_rows] == [(order["id"], 1), (plain["id"], None)]
    assert [(o["order_id"], o["trip_seq"], o["ship_date"]) for o in upcoming_rows] == [
        (order["id"], 1, day()), (plain["id"], None, day()), (order["id"], 2, day(2))]


def test_trip_that_is_not_pending_or_has_a_driver_is_not_unassigned(isolated_db):
    order = make_order(customer="都派了")
    dispatch_to(order["id"])
    dispatch_to(order["id"], "測試阿華")  # 第二台車
    assert all_rows(listing(None, clock.today())) == []


def test_report_and_reminder_and_driver_reply_mark_the_trip_number(isolated_db):
    from app import reminders

    order = make_order(customer="拆車的單", fleet_type="大車", pickup_time="09:00")
    dispatch_to(order["id"])
    add_empty_trip(order)
    single = make_order(customer="一趟的單", fleet_type="大車", pickup_time="10:00")

    groups = listing(None, clock.today())
    report = unassigned.format_report("今天", groups, 0)
    assert "拆車的單 第 2 趟 " in report and "一趟的單 測試甲倉" in report and "第 1 趟" not in report

    [notice] = reminders.remind_today(clock.today())
    assert f"{order['order_no']} 第 2 趟 拆車的單" in notice.text and "第 1 趟" not in notice.text

    with db.reading() as conn:
        reply_text = dispatch.unassigned_reply(conn, "測試阿明", clock.today())
    assert reply_text.startswith("測試阿明 已空車，今天還有 2 趟沒派")
    assert f"・{order['order_no']} 第 2 趟 拆車的單" in reply_text and f"・{single['order_no']} 一趟的單" in reply_text


def test_daily_summary_counts_unassigned_trips(isolated_db):
    from app import reminders

    order = make_order(customer="拆車的單", fleet_type="大車")
    dispatch_to(order["id"])
    add_empty_trip(order)
    reminders.daily_summary(clock.today())
    with db.reading() as conn:
        assert db.one(conn, "SELECT unassigned FROM daily_summaries")["unassigned"] == 1


def test_check_asus_lists_an_unforwarded_order_with_a_trip_still_without_a_driver(isolated_db):
    from app import reminders

    today = clock.today()
    while today.weekday() >= 5:  # 16:45 的華碩核對只在平日
        today += timedelta(days=1)
    with clock.at(f"{today.isoformat()}T10:00:00"):
        order = make_order(customer="華碩經銷丙", source_group_role="華碩", ship_date=today.isoformat())
        add_empty_trip(order, fleet_type="未指定")
        add_empty_trip(order, fleet_type="未指定")
        with db.transaction() as conn:  # 第一趟在看板上派了司機，第二趟還沒；車隊仍是未指定
            conn.execute("UPDATE trips SET driver = '測試阿明', status = 'dispatched' WHERE order_id = ? AND seq = 1",
                         (order["id"],))
        [notice] = reminders.check_asus(today)
    assert order["order_no"] in notice.text


# ---------------------------------------------------------------- 報告文字
def row(**changes) -> dict:
    base = {"order_id": 1, "order_no": "#1203-001", "ship_date": "2026-12-04", "pickup_time": "09:30",
            "customer": "測試客戶甲", "origin": "測試甲倉", "destination": "測試乙倉", "quantity_text": "",
            "urgent": False, "missing_fields": ""}
    return {**base, **changes}


def groups_of(**by_title: list[dict]) -> dict:
    empty = {"還沒轉到大、小車群": [], "大車群，還沒指定司機": [], "小車群，還沒指定司機": [], NO_DATE_TITLE: []}
    return {**empty, **by_title}


def test_format_report_lines():
    groups = groups_of(**{
        "還沒轉到大、小車群": [row(urgent=True, missing_fields="重量、取貨時間")],
        "大車群，還沒指定司機": [row(origin="台北市內湖區瑞光路一段二十三號一樓倉庫, 備註", destination="新竹",
                                     pickup_time="")],
        "小車群，還沒指定司機": [row(origin="", destination="", quantity_text="9495 KG", customer="只有貨量")],
        NO_DATE_TITLE: [row(ship_date="", pickup_time="", customer="只有客戶", origin="", destination="")],
    })

    assert unassigned.format_report("今天", groups, 0) == (
        "今天還有 4 趟沒派\n\n"
        "【還沒轉到大、小車群】1 趟\n"
        "・12/04 09:30 測試客戶甲 測試甲倉→測試乙倉 【急】（缺重量、取貨時間）\n\n"
        "【大車群，還沒指定司機】1 趟\n"
        "・12/04 測試客戶甲 台北市內湖區瑞光路一段二十三→新竹\n\n"  # 地點只取逗號前面、最多 14 個字
        "【小車群，還沒指定司機】1 趟\n"
        "・12/04 09:30 只有貨量 9495 KG\n\n"  # 沒有地點才顯示貨量
        "【日期不明，請確認】1 趟\n"
        "・只有客戶")


def test_format_report_skips_empty_groups_and_counts_every_group():
    groups = groups_of(**{"大車群，還沒指定司機": [row(), row(order_id=2)], NO_DATE_TITLE: [row(ship_date="")]})
    text = unassigned.format_report("明天", groups, 0)
    assert text.startswith("明天還有 3 趟沒派\n\n【大車群，還沒指定司機】2 趟\n")
    assert "還沒轉到大、小車群" not in text and "小車群" not in text
    assert text.endswith("【日期不明，請確認】1 趟\n・09:30 測試客戶甲 測試甲倉→測試乙倉")


def test_format_report_nothing_unassigned():
    assert unassigned.format_report("明天", groups_of(), 0) == "明天沒有未派的車 👍"


def test_format_report_ai_tail():
    tail = "\n\n（還有 2 則訊息 AI 正在讀，1～2 分鐘後再問一次會比較準）"
    assert unassigned.format_report("明天", groups_of(), 2) == "明天沒有未派的車 👍" + tail
    assert unassigned.format_report("明天", groups_of(**{"大車群，還沒指定司機": [row()]}), 2).endswith(tail)


def test_format_report_truncates_long_lists_but_keeps_the_tail():
    many = [row(order_id=i, customer=f"虛構客戶{i:03d}", origin="測試甲倉", destination="測試乙倉") for i in range(200)]
    text = unassigned.format_report("今天", groups_of(**{"大車群，還沒指定司機": many}), 1)
    cut = "\n…太長了，其餘請看看板"
    assert text.startswith("今天還有 200 趟沒派")  # 標題的總數是真的，不是截斷後的
    assert cut + "\n\n（還有 1 則訊息 AI 正在讀" in text
    assert len(text.split(cut)[0]) == 4700
    assert len(text) < 4900  # 加上結尾還是放得進一則 LINE 訊息


# ---------------------------------------------------------------- 私訊
def test_direct_unassigned_reply(boss):
    make_order(customer="未指定車隊")
    make_order(customer="大車沒司機", fleet_type="大車", ship_date=day(1))
    make_order(customer="小車沒司機", fleet_type="小車", ship_date=day(2))
    make_order(customer="沒有日期", ship_date="")
    dispatch_to(make_order(customer="已派的單", fleet_type="大車")["id"])

    text = ask("未派")

    assert "還有 4 趟沒派" in text
    assert text.startswith("今天到未來 3 天（含之前漏派的）還有 4 趟沒派")
    for title in ("還沒轉到大、小車群", "大車群，還沒指定司機", "小車群，還沒指定司機", NO_DATE_TITLE):
        assert f"【{title}】1 趟" in text
    assert "已派的單" not in text
    assert len(outbox()) == 1


@pytest.mark.parametrize("word", ["未派", "沒派", "待派", "還有", "哪些", "請問今天還有哪些車？"])
def test_direct_unassigned_trigger_words(boss, word):
    make_order()
    assert "還有 1 趟沒派" in ask(word)


def test_direct_unassigned_for_a_day(boss):
    make_order(customer="今天的單")
    make_order(customer="明天的單", ship_date=day(1))
    tomorrow = clock.today() + timedelta(days=1)
    text = ask("明天未派", eid="d-1")
    assert text.startswith("明天還有 1 趟沒派")
    assert "明天的單" in text and "今天的單" not in text
    label = f"{tomorrow.month:02d}/{tomorrow.day:02d} "
    assert ask(f"{tomorrow.month}/{tomorrow.day} 未派", eid="d-2").startswith(f"{label}還有 1 趟沒派")


def test_direct_nothing_unassigned(boss):
    assert ask("今天未派") == "今天（含之前漏派的）沒有未派的車 👍"


def test_direct_mentions_ai_pending(boss):
    make_order()
    enqueue_job("e-1")
    running = enqueue_job("e-2", "dispatch")
    set_job(running, status="running")
    done = enqueue_job("e-3", "change")
    set_job(done, status="done")
    failed = enqueue_job("e-4")
    set_job(failed, status="error")

    text = ask("未派")

    assert text.endswith("（還有 2 則訊息 AI 正在讀，1～2 分鐘後再問一次會比較準）")  # 等著＋處理中，不含完成和失敗


def test_direct_ai_pending_is_also_said_when_nothing_is_unassigned(boss):
    enqueue_job("e-1")
    assert ask("未派") == (
        "今天到未來 3 天（含之前漏派的）沒有未派的車 👍\n\n（還有 1 則訊息 AI 正在讀，1～2 分鐘後再問一次會比較準）")


def test_direct_not_allowed(boss):
    make_order()
    text = ask("未派", user=STRANGER)
    assert text == "這個帳號只提供公司內部查詢，需要開通請聯絡管理員。"
    assert "只提供公司內部查詢" in text


def test_direct_not_allowed_for_every_kind_of_message(boss):
    """陌生人問狀態、貼圖、沒有 userId 的私訊，都只會看到同一句話。"""
    make_order()
    for eid, text, user in (("d-1", "狀態", STRANGER), ("d-2", "未派", ""), ("d-3", "還有哪些", "U-another")):
        ingest(direct_event(eid, text, user))
    assert {m["text"] for m in outbox()} == {"這個帳號只提供公司內部查詢，需要開通請聯絡管理員。"}
    assert len(outbox()) == 3


def test_direct_reminder_recipients_are_allowed_too(isolated_db):
    set_setting("提醒對象ID", "Ureminder-1, Ureminder-2")
    make_order()
    assert "還有 1 趟沒派" in ask("未派", user="Ureminder-2")


def test_direct_help_for_anything_else(boss):
    text = ask("你好")
    assert text == (
        "可以私訊問我：\n・未派（今天到未來 3 天，含之前漏派的）\n・今天未派\n・明天未派\n・12/9 未派\n"
        "・狀態（AI 有沒有在跑）")
    assert "AI 電腦" not in text


def test_direct_non_text_message_gets_the_help(boss):
    event = direct_event("d-sticker", "", BOSS)
    event["message"] = {"id": "m-sticker", "type": "sticker", "packageId": "1", "stickerId": "1"}
    ingest(event)
    [message] = outbox()
    assert message["text"].startswith("可以私訊問我：")


def test_direct_status_report(boss, monkeypatch):
    monkeypatch.setattr(ai_draft, "bonsai_health", lambda timeout=1.2: {"online": True})
    monkeypatch.setattr(line_relay, "status", lambda: {"last_pull_at": "2026-12-03T11:58:12+08:00"})
    with clock.at("2026-12-03T09:15:00"):
        enqueue_job("e-wait")
    with clock.at("2026-12-03T10:00:00"):
        running = enqueue_job("e-run", "dispatch")
    set_job(running, status="running")
    recent = enqueue_job("e-fail-1")
    set_job(recent, status="error", finished_at="2026-12-03T08:00:00+08:00")
    old = enqueue_job("e-fail-2")
    set_job(old, status="error", finished_at="2026-12-01T08:00:00+08:00")  # 超過一天了

    with clock.at("2026-12-03T12:00:00"):
        [message] = bot_direct.handle_direct(line_ingest._normalize(direct_event("d-status", "狀態", BOSS)))

    assert message.kind == "reply" and message.reply_token == "rt-d-status"
    assert message.text == (
        "Bonsai（本機 AI）：已開啟\n"
        "AI 排隊 2 則（最早 09:15）\n"
        "最近一天失敗 1 則（請到看板查看並重試）\n"
        "中繼站最後拉取：11:58")


def test_direct_status_when_nothing_is_running(boss, monkeypatch):
    monkeypatch.setattr(ai_draft, "bonsai_health", lambda timeout=1.2: {"online": False})
    monkeypatch.setattr(line_relay, "status", lambda: {"last_pull_at": None})
    assert ask("狀態") == (
        "Bonsai（本機 AI）：沒有開（訊息會先排隊，不會丟）\n"
        "AI 排隊 0 則\n"
        "最近一天失敗 0 則\n"
        "中繼站最後拉取：尚未連線")


def test_direct_status_shows_the_date_when_it_is_not_today(boss, monkeypatch):
    monkeypatch.setattr(ai_draft, "bonsai_health", lambda timeout=1.2: {"online": True})
    monkeypatch.setattr(line_relay, "status", lambda: {"last_pull_at": "2026-12-01T23:05:00+08:00"})
    with clock.at("2026-12-02T09:00:00"):
        enqueue_job("e-old")
    with clock.at("2026-12-03T12:00:00"):
        [message] = bot_direct.handle_direct(line_ingest._normalize(direct_event("d-status", "狀態", BOSS)))
    assert "AI 排隊 1 則（最早 12/02 09:00）" in message.text
    assert "中繼站最後拉取：12/01 23:05" in message.text


def test_status_wins_over_unassigned_words(boss, offline_bonsai):
    make_order()
    assert ask("狀態還有哪些").startswith("Bonsai")


def test_direct_follow_event(boss):
    follow = {"type": "follow", "mode": "active", "timestamp": 1765000000000, "webhookEventId": "f-1",
              "replyToken": "rt-f-1", "source": {"type": "user", "userId": BOSS}}
    stranger = {**follow, "webhookEventId": "f-2", "replyToken": "rt-f-2", "source": {"type": "user", "userId": STRANGER}}

    result = ingest(follow, stranger)

    assert result["auto"] == 2 and result["ignored"] == 0
    assert [m["text"][:7] for m in outbox()] == ["可以私訊問我：", "這個帳號只提供"]
    assert (event_row("f-1")["status"], event_row("f-1")["note"]) == ("auto", "加好友")
    assert (event_row("f-2")["status"], event_row("f-2")["note"]) == ("auto", "加好友（未開通）")


def test_direct_unfollow_is_only_logged(boss):
    unfollow = {"type": "unfollow", "mode": "active", "timestamp": 1765000000000, "webhookEventId": "u-1",
                "source": {"type": "user", "userId": BOSS}}
    result = ingest(unfollow)
    assert result["ignored"] == 1 and outbox() == []


def test_direct_event_is_stored_once_and_replied_after_the_commit(boss, monkeypatch):
    make_order()
    seen: list[str] = []

    def fake_deliver(msgs):
        if not msgs:
            return
        # 發話一定在事件寫入並提交之後：這時候從另一條連線已經看得到這則事件。
        with db.reading() as conn:
            seen.append((db.one(conn, "SELECT status, note FROM line_events WHERE event_id = 'd-1'") or {}).get("note", ""))
        seen.append(msgs[0].text[:5])

    monkeypatch.setattr(line_ingest.line_send, "deliver", fake_deliver)
    event = direct_event("d-1", "未派", BOSS)

    first = ingest(event)
    again = ingest(event)  # 中繼站重送同一則事件

    assert first["auto"] == 1 and first["duplicates"] == 0
    assert again["duplicates"] == 1 and again["inserted"] == 0
    assert seen == ["私訊查詢", "今天到未來"]  # 只回覆一次
    with db.reading() as conn:
        rows = db.rows(conn, "SELECT status, note, group_id, user_id FROM line_events WHERE event_id = 'd-1'")
        assert not db.rows(conn, "SELECT 1 FROM line_groups")  # 私訊不會建出群組列
    assert rows == [{"status": "auto", "note": "私訊查詢", "group_id": "", "user_id": BOSS}]


def test_direct_not_allowed_note(boss):
    ingest(direct_event("d-1", "未派", STRANGER))
    assert (event_row("d-1")["status"], event_row("d-1")["note"]) == ("auto", "私訊（未開通）")


def test_direct_reply_is_prepared_outside_any_write_transaction(boss, monkeypatch):
    """狀態查詢要連本機 AI：那一步不能在寫入交易裡（否則 AI 沒開時會鎖住資料庫）。"""
    wrote: list[bool] = []

    def health(timeout: float = 1.2) -> dict:
        with db.transaction() as conn:  # 拿得到寫入鎖，代表外面沒有別的寫入交易
            conn.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('probe', '1', 'x')")
        wrote.append(True)
        return {"online": False}

    monkeypatch.setattr(ai_draft, "bonsai_health", health)
    monkeypatch.setattr(db, "connect", _fail_fast_connect(db.connect))

    ingest(direct_event("d-1", "狀態", BOSS))

    assert wrote == [True] and outbox()[0]["text"].startswith("Bonsai")


def _fail_fast_connect(real_connect):
    """寫入鎖被占住時馬上失敗，不要乾等 10 秒。"""

    def connect():
        conn = real_connect()
        conn.execute("PRAGMA busy_timeout = 200")
        return conn

    return connect


def test_a_broken_reply_does_not_block_the_queue(boss, monkeypatch):
    """查詢本身出錯：事件照樣記下並確認，後面的事件不會被擋住（不然每次拉取都卡在這一則）。"""

    def broken(n):
        raise RuntimeError("boom")

    monkeypatch.setattr(bot_direct, "handle_direct", broken)
    result = ingest(direct_event("d-1", "未派", BOSS), direct_event("d-2", "未派", BOSS))

    assert result["failed_ids"] == [] and result["processed_ids"] == ["d-1", "d-2"]
    assert event_row("d-1")["status"] == "auto" and outbox() == []


def test_group_messages_are_not_treated_as_direct(boss):
    from conftest import text_event

    result = ingest(text_event("g-1", "未派", user=BOSS))
    assert result["auto"] == 0 and outbox() == []  # 未設定角色的群組：照舊只留紀錄


# ---------------------------------------------------------------- 看板 API
def test_unassigned_api(isolated_db):
    make_order(customer="未指定車隊")
    make_order(customer="大車沒司機", fleet_type="大車")
    make_order(customer="小車沒司機", fleet_type="小車", ship_date=day(-2))
    make_order(customer="沒有日期", ship_date="")
    make_order(customer="明天的單", ship_date=day(1))
    dispatch_to(make_order(customer="已派的單")["id"])

    with TestClient(main.app) as client:
        today = client.get("/api/unassigned", params={"range": "today"})
        tomorrow = client.get("/api/unassigned", params={"range": "tomorrow"})
        upcoming = client.get("/api/unassigned", params={"range": "upcoming"})
        everything = client.get("/api/unassigned", params={"range": "all"})
        default = client.get("/api/unassigned")
        bad = client.get("/api/unassigned", params={"range": "yesterday"})

    assert today.status_code == 200
    body = today.json()
    assert body["range"] == "today" and body["label"] == "今天（含之前漏派的）"
    assert list(body["groups"]) == ["還沒轉到大、小車群", "大車群，還沒指定司機", "小車群，還沒指定司機", NO_DATE_TITLE]
    assert {t: [o["customer"] for o in rows] for t, rows in body["groups"].items()} == {
        "還沒轉到大、小車群": ["未指定車隊"], "大車群，還沒指定司機": ["大車沒司機"],
        "小車群，還沒指定司機": ["小車沒司機"], NO_DATE_TITLE: ["沒有日期"]}

    body = tomorrow.json()
    assert body["label"] == "明天"
    assert [o["customer"] for rows in body["groups"].values() for o in rows] == ["明天的單"]

    body = upcoming.json()
    assert body["range"] == "upcoming" and body["label"] == "今天到未來 3 天（含之前漏派的）"
    assert sum(len(rows) for rows in body["groups"].values()) == 5
    assert default.json() == body  # 沒帶 range 就是 upcoming

    assert everything.json()["range"] == "all"
    assert sum(len(rows) for rows in everything.json()["groups"].values()) == 5
    assert bad.status_code == 422
