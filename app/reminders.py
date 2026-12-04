"""定時工作的內容（F4、F5、F9、清理）：排程（`scheduler`）只管「幾點叫誰」，這裡是各工作實際做的事。

提醒類的工作回傳要發的 `Outgoing`（都是 notify，發給「提醒對象ID」），沒有內容就回 `[]`；
發送由排程在工作的交易全部結束之後才做。文字照舊機器人 `程式碼.js:476-501`，「試算表」改成「看板」、
單號用看板的 `#MMDD-NNN`。「沒派」的定義和私訊「未派」同一份（`unassigned.list_unassigned`）。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import date, timedelta
from typing import Any

from . import clock, db, service, unassigned
from .line_send import Outgoing

logger = logging.getLogger(__name__)

UPCOMING_FIRST_DAY = 1  # 未來 3 天 = 明天到第 3 天（週五會包含週末和週一）
UPCOMING_LAST_DAY = 3
LABEL_TODAY = "今天和之前"
LABEL_UPCOMING = "未來 3 天"
EVENT_KEEP_DAYS = 90  # 訊息紀錄（line_events）與 LINE 發話紀錄（line_outbox）
AI_JOB_KEEP_DAYS = 7  # 完成（done）的 AI 工作；失敗、等著、處理中的不清


# ---------------------------------------------------------------- F5：今天和之前、未來 3 天沒派
def remind_today(today: date) -> list[Outgoing]:
    """07:30：今天和之前沒派的單，加上日期不明的（同私訊問「今天」）。"""
    date_from, date_to, _label = unassigned.parse_query("今天", today)
    return _remind(LABEL_TODAY, date_from, date_to)


def remind_upcoming(today: date) -> list[Outgoing]:
    """17:30：明天到第 3 天沒派的單。日期不明的已經在早上的提醒列過，這裡不再重複催。"""
    first, last = today + timedelta(days=UPCOMING_FIRST_DAY), today + timedelta(days=UPCOMING_LAST_DAY)
    return _remind(LABEL_UPCOMING, first, last)


def _remind(label: str, date_from: date | None, date_to: date) -> list[Outgoing]:
    with db.reading() as conn:
        groups = unassigned.list_unassigned(conn, date_from, date_to)
    undated = groups[unassigned.GROUP_NO_DATE]
    dated = sorted(
        (row for title, rows in groups.items() if title != unassigned.GROUP_NO_DATE for row in rows),
        key=lambda row: (row["ship_date"], row["pickup_time"], row["order_id"]),
    )
    if not dated and not undated:
        return []  # 沒有就不發
    sections = []
    if dated:
        sections.append(f"{label}還有 {len(dated)} 趟沒派：\n" + "\n".join(_line(row, True) for row in dated))
    if undated:
        sections.append(f"日期不明 {len(undated)} 趟，請確認：\n" + "\n".join(_line(row, False) for row in undated))
    text = "\n\n".join(sections)
    if len(text) > unassigned.REPORT_MAX_CHARS:
        text = text[: unassigned.REPORT_MAX_CHARS] + "\n…太長了，其餘請看看板"
    return [Outgoing("notify", text)]


def _line(row: dict[str, Any], dated: bool) -> str:
    """一趟一行：`・12/04 #1204-001 客戶 09:30 取貨地 → 交貨地（缺…）`，沒填的欄位直接略過。
    日期不明的單（出車日是空的或寫壞的）不顯示日期。"""
    day = row["ship_date"][5:].replace("-", "/") if dated else ""
    place = f"{row['origin']} → {row['destination']}" if row["origin"] or row["destination"] else ""
    parts = (day, row["order_no"], unassigned.trip_label(row), row["customer"], row["pickup_time"], place)
    text = "・" + " ".join(part for part in parts if part)
    return text + (f"（缺{row['missing_fields']}）" if row["missing_fields"] else "")


# ---------------------------------------------------------------- F4：華碩核對
def check_asus(today: date) -> list[Outgoing]:
    """平日 16:45：下個工作日目前有幾趟（其中華碩幾趟），加上華碩今天的單還沒轉到大、小車群的。週末不發。

    舊機器人拿試算表的狀態「待轉發」判斷還沒轉；看板沒有這個狀態，最接近的是：還沒結案、車隊還沒指定大／小車、
    而且還有沒派的趟（沒有車次，或有一趟沒司機；跟「未派」同一個定義，`unassigned.has_unassigned_trip_sql`）。「今天的單」看建單時間是不是今天（同舊機器人）。
    沒內容就不發（spec 5.11）：下個工作日沒有華碩的單、而且也沒有漏轉的單 → `[]`。（舊機器人這一則一定會發，
    spec 改成沒內容不發，省推播則數。）
    """
    if today.weekday() >= 5:
        return []
    next_day = clock.next_workday(today).isoformat()
    closed = ", ".join("?" for _ in service.CLOSED_STATUSES)
    with db.reading() as conn:
        counts = db.one(
            conn,
            "SELECT COUNT(*) AS total, COALESCE(SUM(source_group_role = '華碩'), 0) AS asus "
            "FROM orders WHERE status != 'cancelled' AND ship_date = ?",
            (next_day,),
        ) or {"total": 0, "asus": 0}
        waiting = db.rows(
            conn,
            "SELECT order_no, customer, quantity_text FROM orders "
            f"WHERE source_group_role = '華碩' AND status NOT IN ({closed}) AND substr(created_at, 1, 10) = ? "
            "AND fleet_type NOT IN ('大車', '小車') "
            f"AND {unassigned.has_unassigned_trip_sql('orders')} "
            "ORDER BY id",
            (*service.CLOSED_STATUSES, today.isoformat()),
        )
    if not counts["asus"] and not waiting:
        return []
    text = f"下個工作日目前共 {counts['total']} 趟（華碩 {counts['asus']} 趟）"
    if waiting:
        text += "\n華碩今天的單還沒轉到大、小車群：\n" + "\n".join(
            "・" + " ".join(part for part in (row["order_no"], row["customer"], row["quantity_text"]) if part)
            for row in waiting
        )
    return [Outgoing("notify", text)]  # 合成一則，省則數


# ---------------------------------------------------------------- F9：每日總表
def daily_summary(today: date) -> None:
    """22:00：寫（或覆蓋）一列今天的每日總表。只寫資料表，不發 LINE（同舊機器人 dailySummary）。

    趟數都以「出車日是今天、沒取消的單」為準（舊機器人一列訂單就是一趟）；各司機趟數數的是這些單的車次
    （車次日期是今天或沒填的；回程在別天的不算今天）。
    """
    day = today.isoformat()
    with db.transaction() as conn:
        orders = db.rows(conn, "SELECT fleet_type FROM orders WHERE ship_date = ? AND status != 'cancelled'", (day,))
        waiting = unassigned.list_unassigned(conn, today, today)  # 「未派」跟私訊、提醒同一個定義
        by_driver = {
            row["driver"]: row["trips"]
            for row in db.rows(
                conn,
                "SELECT TRIM(t.driver) AS driver, COUNT(*) AS trips FROM trips t JOIN orders o ON o.id = t.order_id "
                "WHERE o.ship_date = ? AND o.status != 'cancelled' AND TRIM(t.driver) != '' "
                "AND (t.trip_date IS NULL OR t.trip_date = '' OR t.trip_date = ?) GROUP BY TRIM(t.driver) "
                "ORDER BY TRIM(t.driver)",
                (day, day),
            )
        }
        conn.execute(
            "INSERT OR REPLACE INTO daily_summaries (date, total, big, small, unassigned, by_driver, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                day, len(orders),
                sum(1 for o in orders if o["fleet_type"] == "大車"),
                sum(1 for o in orders if o["fleet_type"] == "小車"),
                sum(len(rows) for rows in waiting.values()),
                json.dumps(by_driver, ensure_ascii=False), clock.now_iso(),
            ),
        )


# ---------------------------------------------------------------- 清理
def cleanup(today: date) -> None:
    """每週日凌晨：訊息紀錄（`line_events`）和 LINE 發話紀錄（`line_outbox`）留 90 天，完成的 AI 工作留 7 天。

    【異動】【取消】靠「單的來源訊息」找原單：`orders.source_message_id` 或 `order_line_messages` 指到的訊息
    （兩者都是用 `message_id` 連），那些事件不論多舊都不刪。`message_id` 是空字串的事件（加好友、貼圖等）
    沒有連到任何單，不能被「別張單的 source_message_id 也是空字串」誤保護。
    日期用字串比（都是同一種 ISO 格式）：「前一天以前」的才刪，剛好滿 90 天（或 7 天）那天的還留著。
    """
    events_before = (today - timedelta(days=EVENT_KEEP_DAYS)).isoformat()
    jobs_before = (today - timedelta(days=AI_JOB_KEEP_DAYS)).isoformat()
    with db.transaction() as conn:
        events = _delete_old_events(conn, events_before)
        outbox = conn.execute("DELETE FROM line_outbox WHERE created_at < ?", (events_before,)).rowcount
        jobs = conn.execute(
            "DELETE FROM ai_jobs WHERE status = 'done' AND COALESCE(finished_at, created_at) < ?", (jobs_before,)
        ).rowcount
    logger.info("清理：訊息紀錄 %s 筆、LINE 發話紀錄 %s 筆、完成的 AI 工作 %s 筆", events, outbox, jobs)


def _delete_old_events(conn: sqlite3.Connection, before: str) -> int:
    return conn.execute(
        "DELETE FROM line_events WHERE received_at < ? AND (message_id = '' OR ("
        "NOT EXISTS (SELECT 1 FROM orders o WHERE o.source_message_id = line_events.message_id) "
        "AND NOT EXISTS (SELECT 1 FROM order_line_messages m WHERE m.message_id = line_events.message_id)))",
        (before,),
    ).rowcount
