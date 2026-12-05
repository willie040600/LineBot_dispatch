"""華碩 Excel 建單（F1）與派車人轉貼（F3）測試（Excel 全在測試裡用 openpyxl 產生，經銷商與地名都是虛構的）。"""
from __future__ import annotations

import io
import logging
import zipfile
from datetime import date, datetime

import pytest
from openpyxl import Workbook

from app import asus_excel, bot_router, db, line_ingest, service
from conftest import GROUP, USER, file_event, set_role, set_setting

ASUS_GROUP = "Casus-group"
CAR_GROUP = "Csmall-car"
BIG_GROUP = "Cbig-car"
BOSS = "Uboss-1"
DRIVER = "Udriver-1"

HEADER = ["經銷商", "出車日", "送貨地點", "材積"]
COLS = {"customer": "經銷商", "date": "出車日", "place": "送貨地點", "volume": "材積"}
FRIDAY = date(2026, 12, 4)
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def xlsx(rows, header=HEADER, title_rows: int = 1) -> bytes:
    """產生虛構的華碩日報：表頭上面先放幾列標題，確認會自己找表頭那一列。"""
    wb = Workbook()
    ws = wb.active
    for i in range(title_rows):
        ws.append([f"虛構日報表 第 {i + 1} 列"])
    ws.append(header)
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def day_one(**kw) -> bytes:
    """兩家經銷商：北辰電腦 2 列（地點不同）、南港資訊 1 列，出車日都是 2026-12-10。"""
    return xlsx([
        ["北辰電腦", date(2026, 12, 10), "台北內湖", 1.5],
        ["北辰電腦", date(2026, 12, 10), "新北三重", 3],
        ["南港資訊", date(2026, 12, 10), "桃園中壢", 2],
        ["合計", None, None, 6.5],
    ], **kw)


def patched_xlsx(number: str) -> bytes:
    """openpyxl 寫不出超大整數，所以先寫一個 12345，再直接改工作表 XML（手改過的檔案才會有這種儲存格）。"""
    source = zipfile.ZipFile(io.BytesIO(xlsx([
        ["北辰電腦", date(2026, 12, 10), "台北內湖", 12345],
        ["北辰電腦", date(2026, 12, 10), "新北三重", 2],
    ])))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for item in source.infolist():
            body = source.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                assert b"<v>12345</v>" in body
                body = body.replace(b"<v>12345</v>", b"<v>" + number.encode() + b"</v>")
            target.writestr(item, body)
    return out.getvalue()


def configure(**changes) -> None:
    values = {"華碩客戶欄": "經銷商", "華碩日期欄": "出車日", "華碩地點欄": "送貨地點", "華碩材積欄": "材積"}
    for key, value in {**values, **changes}.items():
        set_setting(key, value)


def serve(monkeypatch, files: dict) -> None:
    """把 `_download_media` 換成依訊息編號回傳假檔案（bytes 或整包 dict），不連 LINE。"""
    def fake(n):
        item = files[n["message_id"]]
        if isinstance(item, dict):
            return item
        return {"data": item, "mime": XLSX_MIME, "filename": n["file_name"]}

    monkeypatch.setattr(line_ingest, "_download_media", fake)


def ingest(*events: dict) -> dict:
    return line_ingest.ingest_line_events(list(events))


def post_excel(monkeypatch, eid: str, data, *, name: str = "日報.xlsx", group: str = ASUS_GROUP, user: str = USER):
    serve(monkeypatch, {f"m-{eid}": data})
    result = ingest(file_event(eid, name, group=group, user=user))
    assert result["failed_ids"] == []
    return result


def event_row(eid: str) -> dict:
    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM line_events WHERE event_id = ?", (eid,))
    assert row, eid
    return row


def orders() -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM orders ORDER BY id")


def outbox() -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM line_outbox ORDER BY id")


def audit(order_id: int) -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM audit_logs WHERE order_id = ? ORDER BY id", (order_id,))


@pytest.fixture()
def asus_db(isolated_db):
    set_role(ASUS_GROUP, "華碩")
    set_role(CAR_GROUP, "小車")
    set_role(BIG_GROUP, "大車")
    set_setting("派車人ID", BOSS)
    configure()
    yield


# ---------------------------------------------------------------- read_trips
def test_read_trips_groups_and_skips_totals():
    data = xlsx([
        ["北辰電腦", date(2026, 12, 10), "台北內湖", 1.5],
        ["北辰電腦", "2026/12/10", "台北內湖", "2.25才"],  # 地點重複只留一個、材積字串去掉單位
        ["北辰電腦", datetime(2026, 12, 10, 0, 0), "新北三重", 3],
        [None, None, None, None],  # 空白列
        ["合計", None, None, 6.75],
        ["總計", None, None, 6.75],
        ["北辰電腦 小計", date(2026, 12, 10), None, 6.75],
        ["南港資訊", date(2026, 12, 11), "桃園中壢", 1],
    ])
    assert asus_excel.read_trips(data, COLS, date(2026, 12, 3), False) == [
        {"customer": "北辰電腦", "date": "2026-12-10", "places": ["台北內湖", "新北三重"], "volume": 6.75, "count": 3},
        {"customer": "南港資訊", "date": "2026-12-11", "places": ["桃園中壢"], "volume": 1.0, "count": 1},
    ]


def test_read_trips_same_dealer_different_days_are_separate_trips():
    data = xlsx([["北辰電腦", "12/10", "台北", 1], ["北辰電腦", "12/11", "台北", 2]])
    trips = asus_excel.read_trips(data, COLS, date(2026, 12, 3), False)
    assert [(t["date"], t["count"], t["volume"]) for t in trips] == [("2026-12-10", 1, 1.0), ("2026-12-11", 1, 2.0)]


def test_read_trips_missing_header_returns_none():
    data = xlsx([["北辰電腦", date(2026, 12, 10), "台北", 1]], header=["客戶名稱", "出車日", "送貨地點", "材積"])
    assert asus_excel.read_trips(data, COLS, date(2026, 12, 3), False) is None
    # 設定沒填客戶欄也讀不了（就算表頭剛好有一格是空字串）
    good = xlsx([["北辰電腦", date(2026, 12, 10), "台北", 1]], header=["經銷商", "", "", ""])
    assert asus_excel.read_trips(good, {**COLS, "customer": ""}, date(2026, 12, 3), False) is None


def test_defer_to_next_workday():
    data = xlsx([["北辰電腦", "台北", 1]], header=["經銷商", "送貨地點", "材積"])
    cols = {**COLS, "date": ""}  # 沒有日期欄
    [now] = asus_excel.read_trips(data, cols, FRIDAY, False)
    assert now["date"] == "2026-12-04"
    [deferred] = asus_excel.read_trips(data, cols, FRIDAY, True)
    assert deferred["date"] == "2026-12-07"  # 週五順延到下週一
    [mid_week] = asus_excel.read_trips(data, cols, date(2026, 12, 2), True)
    assert mid_week["date"] == "2026-12-03"


def test_unreadable_date_cell_falls_back_like_no_date_column():
    data = xlsx([["北辰電腦", "週四", "台北", 1], ["南港資訊", None, "桃園", 1]])
    trips = asus_excel.read_trips(data, COLS, FRIDAY, True)
    assert [t["date"] for t in trips] == ["2026-12-07", "2026-12-07"]


@pytest.mark.parametrize("cell, expected", [
    (date(2026, 12, 10), "2026-12-10"),
    (datetime(2026, 12, 10, 8, 30), "2026-12-10"),
    ("2026/12/10", "2026-12-10"),
    ("2026-12-9", "2026-12-09"),
    ("2026.1.2", "2026-01-02"),
    ("12/10", "2026-12-10"),  # 沒寫年份用 today 的年
    ("12-10 (週四)", "2026-12-10"),
    ("12.10", "2026-12-10"),
    ("12/32", "2026-12-03"),  # 不是真的日期 → 當作沒有日期
    (5, "2026-12-03"),
])
def test_date_cell_formats(cell, expected):
    data = xlsx([["北辰電腦", cell, "台北", 1]])
    [trip] = asus_excel.read_trips(data, COLS, date(2026, 12, 3), False)
    assert trip["date"] == expected


@pytest.mark.parametrize("cell, today, expected", [
    ("1/2", date(2026, 12, 28), "2027-01-02"),  # 12 月底收到隔年 1 月的單：不能變成去年（final review Minor 2）
    ("12/10", date(2026, 12, 3), "2026-12-10"),
    ("2026/1/2", date(2026, 12, 28), "2026-01-02"),  # 寫了年份就照寫的
])
def test_date_cell_without_year_uses_the_shared_year_rule(cell, today, expected):
    data = xlsx([["北辰電腦", cell, "台北", 1]])
    [trip] = asus_excel.read_trips(data, COLS, today, False)
    assert trip["date"] == expected


def test_optional_columns_may_be_missing():
    data = xlsx([["北辰電腦", date(2026, 12, 10), "台北", 4]])
    cols = {"customer": "經銷商", "date": "", "place": "", "volume": ""}  # 只填客戶欄
    [trip] = asus_excel.read_trips(data, cols, date(2026, 12, 3), False)
    assert trip == {"customer": "北辰電腦", "date": "2026-12-03", "places": [], "volume": 0, "count": 1}
    # 設定寫了、但表頭沒有的欄位也當作沒這一欄
    [trip] = asus_excel.read_trips(data, {**COLS, "volume": "不存在的欄"}, date(2026, 12, 3), False)
    assert trip["volume"] == 0 and trip["places"] == ["台北"]


def test_read_trips_unreadable_files_return_none():
    assert asus_excel.read_trips(b"", COLS, date(2026, 12, 3), False) is None
    assert asus_excel.read_trips(b"not a workbook", COLS, date(2026, 12, 3), False) is None
    assert asus_excel.read_trips(b"PK\x03\x04broken", COLS, date(2026, 12, 3), False) is None
    old_xls = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600  # 舊版 .xls 的檔頭（OLE2）
    assert asus_excel.read_trips(old_xls, COLS, date(2026, 12, 3), False) is None


def test_read_trips_only_scans_the_first_rows(monkeypatch):
    monkeypatch.setattr(asus_excel, "MAX_ROWS", 6)
    rows = [["北辰電腦", date(2026, 12, 10), "台北", 1] for _ in range(20)]
    trips = asus_excel.read_trips(xlsx(rows, title_rows=1), COLS, date(2026, 12, 3), False)
    [trip] = trips
    assert trip["count"] == 4  # 第 1 列標題、第 2 列表頭，只掃到第 6 列 → 4 列資料
    assert trips.truncated is True


def test_truncated_flag_only_when_rows_were_really_cut(monkeypatch, caplog):
    monkeypatch.setattr(asus_excel, "MAX_ROWS", 6)
    caplog.set_level(logging.WARNING)
    exact = [["北辰電腦", date(2026, 12, 10), "台北", 1] for _ in range(4)]  # 標題＋表頭＋4 列 = 剛好 6 列
    trips = asus_excel.read_trips(xlsx(exact), COLS, date(2026, 12, 3), False)
    assert trips.truncated is False and trips[0]["count"] == 4
    assert not [r for r in caplog.records if "超過" in r.getMessage()]

    trips = asus_excel.read_trips(xlsx(exact + [["北辰電腦", date(2026, 12, 10), "台北", 1]]), COLS,
                                  date(2026, 12, 3), False)
    assert trips.truncated is True and trips[0]["count"] == 4
    assert [r for r in caplog.records if r.levelno == logging.WARNING and "超過 6 列" in r.getMessage()]


def test_huge_numeric_cell_does_not_raise():
    """整數大到轉不成浮點數（只有手改 XML 才寫得出來）不能讓 read_trips 丟例外：這格材積算 0。"""
    trips = asus_excel.read_trips(patched_xlsx("9" * 400), COLS, date(2026, 12, 3), False)
    assert trips == [{"customer": "北辰電腦", "date": "2026-12-10", "places": ["台北內湖", "新北三重"],
                      "volume": 2.0, "count": 2}]


def test_absurdly_long_number_is_just_unreadable():
    # 超過 Python 的整數位數上限（4300 位）時 openpyxl 自己就讀不下去：照壞檔處理，回 None
    assert asus_excel.read_trips(patched_xlsx("9" * 5000), COLS, date(2026, 12, 3), False) is None


def test_volume_sum_overflow_is_zero_not_inf():
    data = xlsx([["北辰電腦", date(2026, 12, 10), "台北", 1e308], ["北辰電腦", date(2026, 12, 10), "台北", 1e308]])
    [trip] = asus_excel.read_trips(data, COLS, date(2026, 12, 3), False)
    assert trip["volume"] == 0.0 and trip["count"] == 2


# ---------------------------------------------------------------- 華碩群貼 Excel → 建單
def test_excel_ingest_end_to_end(asus_db, monkeypatch):
    result = post_excel(monkeypatch, "e1", day_one(), name="1210日報.xlsx")
    assert result["auto"] == 1 and result["pending"] == 0
    row = event_row("e1")
    assert row["status"] == "auto" and row["attachment_id"] is None

    a, b = orders()
    assert row["note"] == f"華碩 Excel：{a['order_no']}、{b['order_no']}"
    assert (a["customer"], a["ship_date"], a["destination"], a["quantity_text"]) == (
        "北辰電腦", "2026-12-10", "台北內湖、新北三重", "4.5才／2張")
    assert (b["customer"], b["destination"], b["quantity_text"]) == ("南港資訊", "桃園中壢", "2才／1張")
    for order in (a, b):
        assert order["status"] == "pending_verify" and order["verified"] == 0
        assert order["created_by"] == "excel" and order["source"] == "excel"
        assert order["source_group_role"] == "華碩" and order["source_message_id"] == "m-e1"
        assert order["source_text"] == "1210日報.xlsx" and order["fleet_type"] == "未指定"
        assert [x["actor"] for x in audit(order["id"])] == ["LINE 機器人"]
    assert outbox() == []  # 舊機器人建單後不回覆，也不發通知


def test_quantity_text_without_volume_omits_the_cubic_part(asus_db, monkeypatch):
    configure(華碩材積欄="")
    post_excel(monkeypatch, "e1", day_one())
    assert [o["quantity_text"] for o in orders()] == ["2張", "1張"]


def test_reupload_updates_not_duplicates(asus_db, monkeypatch):
    post_excel(monkeypatch, "e1", day_one())
    first = orders()
    assert len(first) == 2

    post_excel(monkeypatch, "e2", day_one())
    after = orders()
    assert [o["id"] for o in after] == [o["id"] for o in first]  # 單數不變
    assert event_row("e2")["note"] == f"華碩 Excel：{first[0]['order_no']}（更新）、{first[1]['order_no']}（更新）"
    assert [o["version"] for o in after] == [1, 1]  # 內容一樣 → 不動版本，不吵正在改單的同事


def test_reupload_with_changes_updates_the_order(asus_db, monkeypatch):
    post_excel(monkeypatch, "e1", day_one())
    fixed = xlsx([
        ["北辰電腦", date(2026, 12, 10), "台北內湖", 1.5],
        ["北辰電腦", date(2026, 12, 10), "新北三重", 3],
        ["北辰電腦", date(2026, 12, 10), "基隆", 1],
        ["南港資訊", date(2026, 12, 10), "桃園中壢", 2],
    ])
    post_excel(monkeypatch, "e2", fixed, name="1210日報(更正).xlsx")
    a, b = orders()
    assert len(orders()) == 2
    assert (a["destination"], a["quantity_text"], a["version"]) == ("台北內湖、新北三重、基隆", "5.5才／3張", 2)
    assert b["version"] == 1  # 南港沒變
    assert a["source_message_id"] == "m-e1"  # 原單仍記最早那則訊息
    updated = [x for x in audit(a["id"]) if x["action"] == "order_updated"]
    assert [x["actor"] for x in updated] == ["LINE 機器人"]


def test_reupload_does_not_blank_what_staff_filled_in(asus_db, monkeypatch):
    post_excel(monkeypatch, "e1", day_one())
    a, _ = orders()
    assert a["destination"] == "台北內湖、新北三重"
    # 這次的 Excel 沒讀到地點（設定的地點欄清掉了），材積變了：貨量照更新，地點不能被清成空白
    configure(華碩地點欄="")
    changed = xlsx([
        ["北辰電腦", date(2026, 12, 10), "台北內湖", 1.5],
        ["北辰電腦", date(2026, 12, 10), "新北三重", 4],
        ["南港資訊", date(2026, 12, 10), "桃園中壢", 2],
    ])
    post_excel(monkeypatch, "e2", changed)
    a2, b2 = orders()
    assert (a2["destination"], a2["quantity_text"], a2["version"]) == ("台北內湖、新北三重", "5.5才／2張", 2)
    assert (b2["destination"], b2["version"]) == ("桃園中壢", 1)  # 南港只有地點被略過、貨量沒變 → 完全沒動
    # 沒有任何非空的新值要寫時，連版本都不動
    post_excel(monkeypatch, "e3", changed)
    assert [o["version"] for o in orders()] == [2, 1]


def test_cancelled_order_is_not_matched_and_other_days_are_new(asus_db, monkeypatch):
    post_excel(monkeypatch, "e1", day_one())
    first = orders()
    with db.transaction() as conn:
        conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = ?", (first[0]["id"],))

    post_excel(monkeypatch, "e2", day_one())
    after = orders()
    assert len(after) == 3  # 北辰那張被取消了 → 重新建一張；南港照舊更新
    assert after[2]["customer"] == "北辰電腦" and after[2]["status"] == "pending_verify"
    assert event_row("e2")["note"] == f"華碩 Excel：{after[2]['order_no']}、{after[1]['order_no']}（更新）"

    next_day = xlsx([["北辰電腦", date(2026, 12, 11), "台北內湖", 1]])
    post_excel(monkeypatch, "e3", next_day)
    assert len(orders()) == 4  # 日期不同 = 另一趟


def test_only_asus_orders_are_matched(asus_db, monkeypatch):
    service.create_order({"customer": "北辰電腦", "origin": "甲倉", "destination": "乙倉", "ship_date": "2026-12-10"})
    post_excel(monkeypatch, "e1", day_one())
    assert [o["source_group_role"] for o in orders()] == ["", "華碩", "華碩"]  # 人工建的單不是華碩的單


def test_two_files_in_one_batch_create_once_each(asus_db, monkeypatch):
    serve(monkeypatch, {"m-a": day_one(), "m-b": day_one()})
    result = ingest(file_event("ea", "日報.xlsx", group=ASUS_GROUP, msg_id="m-a"),
                    file_event("eb", "日報.xlsx", group=ASUS_GROUP, msg_id="m-b"))
    assert result["auto"] == 2 and len(orders()) == 2
    # 同一事件重送不會再建
    assert ingest(file_event("ea", "日報.xlsx", group=ASUS_GROUP, msg_id="m-a"))["duplicates"] == 1
    assert len(orders()) == 2


def test_auto_release_option_is_passed_like_ai_orders(asus_db, monkeypatch):
    seen = []
    real = service.create_order_in

    def spy(conn, data, actor):
        seen.append((data["auto_verify_if_clean"], data["auto_verify_actor"], actor))
        return real(conn, data, actor)

    monkeypatch.setattr(service, "create_order_in", spy)
    post_excel(monkeypatch, "e1", day_one())
    assert seen == [(False, "自動放行", "LINE 機器人")] * 2

    set_setting("核對模式", "自動放行")
    post_excel(monkeypatch, "e2", xlsx([["東區物流", date(2026, 12, 12), "宜蘭", 1]]))
    assert seen[-1] == (True, "自動放行", "LINE 機器人")
    # Excel 沒有起點，護欄一定亮紅燈（缺少起點）→ 自動放行也照樣停在待核對
    assert orders()[-1]["status"] == "pending_verify"


# ---------------------------------------------------------------- 讀不到／下載失敗 → 通知
FAIL_TEXT = "Excel「日報.xlsx」讀不到「設定」寫的欄位名稱，請檢查表頭"


def test_missing_columns_notifies_and_creates_nothing(asus_db, monkeypatch):
    configure(華碩客戶欄="找不到的欄")
    result = post_excel(monkeypatch, "e1", day_one())
    assert result["pending"] == 1 and orders() == []  # P0-4：讀不到的 Excel 進收件匣，原檔存成附件
    row = event_row("e1")
    assert row["note"].startswith("Excel：找不到欄位") and row["attachment_id"] is not None
    assert [(o["kind"], o["text"]) for o in outbox()] == [("notify", FAIL_TEXT)]


def test_unset_customer_column_notifies(asus_db, monkeypatch):
    configure(華碩客戶欄="")  # 拿到 Excel 之前的預設值
    post_excel(monkeypatch, "e1", day_one())
    assert orders() == [] and [o["text"] for o in outbox()] == [FAIL_TEXT]


def test_old_xls_notifies_to_save_as_xlsx(asus_db, monkeypatch):
    old_xls = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600
    post_excel(monkeypatch, "e1", old_xls, name="日報.xls")
    assert orders() == []
    [msg] = outbox()
    assert msg["kind"] == "notify"
    assert msg["text"].startswith("Excel「日報.xls」") and "另存" in msg["text"] and ".xlsx" in msg["text"]
    assert ".xls" in event_row("e1")["note"]


def test_corrupt_xlsx_notifies_without_raising(asus_db, monkeypatch):
    post_excel(monkeypatch, "e1", b"PK\x03\x04 this is not really a workbook")
    assert orders() == [] and [o["text"] for o in outbox()] == [FAIL_TEXT]
    assert event_row("e1")["status"] == "pending" and event_row("e1")["attachment_id"] is not None


def test_download_failure_notifies(asus_db, monkeypatch):
    post_excel(monkeypatch, "e1", {"error": "LINE 附件下載失敗（HTTP 500），請到群組查看原檔"})
    assert orders() == []
    [msg] = outbox()
    assert msg["kind"] == "notify" and "日報.xlsx" in msg["text"] and "HTTP 500" in msg["text"]
    row = event_row("e1")
    assert row["status"] == "pending" and row["attachment_id"] is None
    assert row["note"] == "Excel：沒有下載到檔案；LINE 附件下載失敗（HTTP 500），請到群組查看原檔"


def test_no_media_fetched_notifies(asus_db):
    result = line_ingest.ingest_line_events([file_event("e1", "日報.xlsx", group=ASUS_GROUP)], fetch_media=False)
    assert result["pending"] == 1 and orders() == []
    [msg] = outbox()
    assert msg["kind"] == "notify" and "日報.xlsx" in msg["text"] and "未下載" in msg["text"]


def test_huge_numeric_cell_does_not_block_ingest(asus_db, monkeypatch):
    """回歸：超大整數儲存格曾讓 read_trips 丟 OverflowError，事件被當成寫入失敗、每次拉取都重試，卡住整條佇列。"""
    result = post_excel(monkeypatch, "e1", patched_xlsx("9" * 400))  # post_excel 會檢查 failed_ids 是空的
    assert result["processed_ids"] == ["e1"]
    [order] = orders()
    assert (order["customer"], order["quantity_text"]) == ("北辰電腦", "2才／2張")
    assert outbox() == []


@pytest.mark.parametrize("group, user", [(ASUS_GROUP, USER), (CAR_GROUP, BOSS)])
def test_unexpected_error_while_reading_notifies_and_is_not_retried(asus_db, monkeypatch, caplog, group, user):
    def boom(*args, **kwargs):
        raise RuntimeError("secret cell text")

    monkeypatch.setattr(asus_excel, "read_trips", boom)
    caplog.set_level(logging.WARNING)
    result = post_excel(monkeypatch, "e1", day_one(), group=group, user=user)
    assert result["processed_ids"] == ["e1"] and result["failed_ids"] == [] and result["pending"] == 1
    assert orders() == []
    row = event_row("e1")
    assert row["status"] == "pending" and "RuntimeError" in row["note"] and "secret" not in row["note"]
    assert [(o["kind"], o["text"]) for o in outbox()] == [("notify", FAIL_TEXT)]
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "RuntimeError" in logged and "secret" not in logged  # 只記例外類別，不記內容
    assert not [r for r in caplog.records if r.exc_info]
    # 同一則事件重送 = 已處理過，不會再讀一次
    assert ingest(file_event("e1", "日報.xlsx", group=group, user=user))["duplicates"] == 1


def test_write_errors_roll_back_the_whole_event(asus_db, monkeypatch):
    """讀檔的防護只包讀檔；讀完之後寫入出錯照樣丟出去，整個事件的交易復原（不會留下做到一半的單），稍後重試。"""
    real = asus_excel.upsert_orders

    def write_then_fail(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("disk full")

    monkeypatch.setattr(asus_excel, "upsert_orders", write_then_fail)
    serve(monkeypatch, {"m-e1": day_one()})
    result = ingest(file_event("e1", "日報.xlsx", group=ASUS_GROUP))
    assert result["failed_ids"] == ["e1"] and result["processed_ids"] == []
    assert orders() == [] and outbox() == []
    with db.reading() as conn:
        assert db.one(conn, "SELECT 1 AS hit FROM line_events WHERE event_id = 'e1'") is None


def test_truncated_sheet_is_mentioned_in_the_event_note(asus_db, monkeypatch, caplog):
    monkeypatch.setattr(asus_excel, "MAX_ROWS", 6)
    caplog.set_level(logging.WARNING)
    rows = [["北辰電腦", date(2026, 12, 10), "台北內湖", 1] for _ in range(20)]
    post_excel(monkeypatch, "e1", xlsx(rows))
    [order] = orders()
    assert order["quantity_text"] == "4才／4張"
    assert event_row("e1")["note"] == f"華碩 Excel：{order['order_no']}；只讀了前 6 列，後面的列沒有讀"
    assert [r for r in caplog.records if "超過 6 列" in r.getMessage()]
    # 轉貼也一樣
    post_excel(monkeypatch, "e2", xlsx(rows), group=CAR_GROUP, user=BOSS)
    assert event_row("e2")["note"] == f"華碩 Excel 轉到小車：{order['order_no']}；只讀了前 6 列，後面的列沒有讀"


def test_header_only_sheet_creates_nothing_quietly(asus_db, monkeypatch):
    post_excel(monkeypatch, "e1", xlsx([]))
    assert orders() == [] and outbox() == []
    assert event_row("e1")["note"] == "華碩 Excel：沒有讀到任何趟次"


# ---------------------------------------------------------------- 路由
def route_of(group: str, user: str, name: str):
    n = line_ingest._normalize(file_event("e-route", name, group=group, user=user))
    with db.reading() as conn:
        role = line_ingest._group_role(conn, group)
        return bot_router.route(conn, n, role)


def test_route_excel_kinds(asus_db):
    decision = route_of(ASUS_GROUP, USER, "日報.XLSX")
    assert (decision.kind, decision.needs_media) == ("asus_excel", True)
    assert route_of(ASUS_GROUP, USER, "日報.xls").kind == "asus_excel"
    decision = route_of(CAR_GROUP, BOSS, "日報.xlsx")
    assert (decision.kind, decision.needs_media) == ("forwarded_excel", True)
    assert route_of(BIG_GROUP, BOSS, "日報.xls").kind == "forwarded_excel"

    assert route_of(CAR_GROUP, DRIVER, "日報.xlsx") is None  # 不是派車人 → 看板原本的規則（進收件匣）
    assert route_of(ASUS_GROUP, USER, "報價.pdf").kind == "media_inbox"
    assert route_of(CAR_GROUP, BOSS, "報價.pdf") is None


def test_text_mode_excel_follows_the_inbox_path(asus_db, monkeypatch):
    set_setting("華碩建單來源", "文字")
    decision = route_of(ASUS_GROUP, USER, "日報.xlsx")
    assert decision.kind == "media_inbox"
    post_excel(monkeypatch, "e1", day_one())
    row = event_row("e1")
    assert row["status"] == "pending" and row["attachment_id"] is not None
    assert orders() == []


def test_excel_in_special_group_goes_to_inbox(asus_db, monkeypatch):
    set_role(GROUP, "專車")
    post_excel(monkeypatch, "e1", day_one(), group=GROUP)
    assert event_row("e1")["status"] == "pending" and orders() == []


# ---------------------------------------------------------------- 派車人轉貼到大／小車群
def test_forwarded_excel_sets_fleet(asus_db, monkeypatch):
    post_excel(monkeypatch, "e1", day_one())
    a, b = orders()
    assert (a["fleet_type"], a["version"]) == ("未指定", 1)

    forwarded = xlsx([
        ["北辰電腦", date(2026, 12, 10), "台北內湖", 1.5],
        ["南港資訊", date(2026, 12, 10), "桃園中壢", 2],
        ["西門貿易", date(2026, 12, 10), "花蓮", 1],  # 看板上沒有這一趟
    ])
    result = post_excel(monkeypatch, "e2", forwarded, group=CAR_GROUP, user=BOSS)
    assert result["auto"] == 1
    a2, b2 = orders()
    assert len(orders()) == 2  # 只設車隊，不建單
    assert (a2["fleet_type"], b2["fleet_type"]) == ("小車", "小車")
    assert (a2["version"], b2["version"]) == (2, 2)
    assert a2["status"] == "pending_verify"
    forwarded_audit = [x for x in audit(a2["id"]) if x["action"] == "line_forward"]
    assert len(forwarded_audit) == 1 and forwarded_audit[0]["actor"] == "LINE 機器人"
    assert "小車" in forwarded_audit[0]["detail"]

    note = event_row("e2")["note"]
    assert note == f"華碩 Excel 轉到小車：{a['order_no']}、{b['order_no']}；沒對到：西門貿易（2026-12-10）"
    assert outbox() == []

    # 再轉貼到大車群 → 以最後一次為準
    post_excel(monkeypatch, "e3", forwarded, group=BIG_GROUP, user=BOSS)
    assert [o["fleet_type"] for o in orders()] == ["大車", "大車"]


def test_forwarded_excel_same_fleet_is_not_rewritten(asus_db, monkeypatch):
    post_excel(monkeypatch, "e1", day_one())
    post_excel(monkeypatch, "e2", day_one(), group=CAR_GROUP, user=BOSS)
    assert [o["version"] for o in orders()] == [2, 2]
    post_excel(monkeypatch, "e3", day_one(), group=CAR_GROUP, user=BOSS)
    assert [o["version"] for o in orders()] == [2, 2]  # 已經是小車，不重複改版本
    a, b = orders()
    assert event_row("e3")["note"] == f"華碩 Excel 轉到小車：{a['order_no']}、{b['order_no']}"


def test_forwarded_excel_skips_closed_and_cancelled_and_non_asus_orders(asus_db, monkeypatch):
    post_excel(monkeypatch, "e1", day_one())
    a, b = orders()
    manual = service.create_order({
        "customer": "北辰電腦", "origin": "甲倉", "destination": "乙倉", "ship_date": "2026-12-10"})
    with db.transaction() as conn:
        conn.execute("UPDATE orders SET status = 'completed' WHERE id = ?", (a["id"],))
        conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = ?", (b["id"],))
    post_excel(monkeypatch, "e2", day_one(), group=CAR_GROUP, user=BOSS)
    assert [o["fleet_type"] for o in orders()] == ["未指定", "未指定", "未指定"]
    assert orders()[2]["id"] == manual["id"]
    assert event_row("e2")["note"].startswith("華碩 Excel：沒對到單")
    assert "北辰電腦（2026-12-10）" in event_row("e2")["note"]


def test_forwarded_excel_from_non_dispatcher_goes_to_inbox(asus_db, monkeypatch):
    post_excel(monkeypatch, "e1", day_one())
    post_excel(monkeypatch, "e2", day_one(), group=CAR_GROUP, user=DRIVER)
    assert event_row("e2")["status"] == "pending"
    assert [o["fleet_type"] for o in orders()] == ["未指定", "未指定"]


def test_forwarded_excel_with_unreadable_columns_notifies(asus_db, monkeypatch):
    configure(華碩客戶欄="找不到的欄")
    post_excel(monkeypatch, "e1", day_one(), group=CAR_GROUP, user=BOSS)
    assert [o["text"] for o in outbox()] == [FAIL_TEXT]
    assert event_row("e1")["note"].startswith("Excel：找不到欄位")


def test_forwarded_excel_uses_the_same_date_deferral(asus_db, monkeypatch):
    """沒有日期欄時，轉貼也要用同一套日期（今天或順延到下一個工作日）才對得到單。"""
    set_setting("華碩日期順延", "是")
    configure(華碩日期欄="")
    no_date = xlsx([["北辰電腦", "台北", 1]], header=["經銷商", "送貨地點", "材積"])
    post_excel(monkeypatch, "e1", no_date)
    [order] = orders()
    post_excel(monkeypatch, "e2", no_date, group=CAR_GROUP, user=BOSS)
    assert orders()[0]["fleet_type"] == "小車" and orders()[0]["id"] == order["id"]
