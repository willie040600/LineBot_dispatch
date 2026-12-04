"""未派查詢（F11）：哪些單還沒派司機、怎麼問、怎麼回。

「未派」以趟計算：母單狀態不是 cancelled／completed／archived，而且
* 母單還沒有任何車次 → 算一趟（日期用母單的出車日）；
* 或某一趟車次沒填司機、狀態是 pending → 那一趟算一趟（日期用車次日期，沒填才用母單的出車日）。
所以拆車（26T 已出車、17T 待派）或跨日回程的單，有一趟派了司機，其他沒司機的趟照樣列出來。
同一份清單給這些地方用：看板 `GET /api/unassigned` 與頂部的趟數、司機回報結束後的回覆（`dispatch.unassigned_reply`）、
私訊查詢（`bot_direct`）、定時提醒與每日總表（`reminders`）。一張單有好幾趟時，文字在單後面標「第 N 趟」（`trip_label`）。

問句與報告文字照舊機器人 `unassignedReport_`（`程式碼.js:517-548`），只有兩處不同：
* 看板的訂單沒有「已轉發，車型不明」這一種，所以那一組拿掉，`fleet_type` 沒指定的單歸在第一組；
* 「其餘請看試算表」改成「其餘請看看板」。
"""
from __future__ import annotations

import re
import sqlite3
from datetime import date, timedelta
from typing import Any

from . import db
from . import textutil as tu

GROUP_UNSET = "還沒轉到大、小車群"
GROUP_BIG = "大車群，還沒指定司機"
GROUP_SMALL = "小車群，還沒指定司機"
GROUP_NO_DATE = "日期不明，請確認"
GROUP_TITLES = (GROUP_UNSET, GROUP_BIG, GROUP_SMALL, GROUP_NO_DATE)
_FLEET_GROUPS = {"大車": GROUP_BIG, "小車": GROUP_SMALL}  # 其他（含「未指定」）都是還沒轉到大、小車群

DEFAULT_DAYS_AHEAD = 3  # 不指定日期時，看到今天起第 3 天為止
ALL_DAYS_AHEAD = 365  # 看板的「全部」
YEAR_ROLLOVER_DAYS = 180  # 問的月日比今天早超過這麼多天，就當作明年（12 月問 1/5 = 明年）
REPORT_MAX_CHARS = 4700  # LINE 一則文字上限約 5000（送出時另有 4900 的保險），留空間給結尾與 AI 提示
LABEL_DEFAULT = "今天到未來 3 天（含之前漏派的）"
LABEL_TODAY = "今天（含之前漏派的）"
LABEL_ALL = "全部未派（含之前漏派的）"

_TODAY_RE = re.compile(r"今天|今日")
_TOMORROW_RE = re.compile(r"明天|明日")
_DAY_AFTER_RE = re.compile(r"後天")
_DATE_RE = re.compile(r"(\d{1,2})\s*[/月]\s*(\d{1,2})")
# ship_date 要是 YYYY-MM-DD 才算有日期；寫壞的日期（護欄會亮紅燈）一律當「日期不明」，單才不會在報告裡消失。
_ISO_DATE_GLOB = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"


# ---------------------------------------------------------------- 查詢
# 車次「還沒派」：沒填司機、狀態是 pending（t 是 trips 的別名）
_OPEN_TRIP = "TRIM(t.driver) = '' AND t.status = 'pending'"


def has_unassigned_trip_sql(order: str = "o") -> str:
    """SQL 條件：這張單（`order` 是 orders 的別名或表名）還有沒派的趟：沒有任何車次，或有一趟沒司機、狀態 pending。
    給只看單、不看日期的地方用（16:45 華碩還沒轉的單）。"""
    return (f"(NOT EXISTS (SELECT 1 FROM trips t WHERE t.order_id = {order}.id) "
            f"OR EXISTS (SELECT 1 FROM trips t WHERE t.order_id = {order}.id AND {_OPEN_TRIP}))")


def list_unassigned(conn: sqlite3.Connection, date_from: date | None, date_to: date) -> dict[str, list[dict[str, Any]]]:
    """還沒派司機的趟次（定義見模組說明），分成四組（key 依序是 GROUP_TITLES，沒有的組是空串列），
    組內依日期、取貨時間、單、第幾趟排序。分組看母單的車隊。

    每一列是一趟：`ship_date` 是這一趟的日期（車次日期，沒填用母單出車日）；`trip_seq` 是第幾趟
    （母單還沒有車次是 None）、`trip_count` 是母單共有幾趟車次。
    有日期的趟：`date_from <= 日期 <= date_to`；`date_from` 是 None 代表不設下限（含之前漏派的），
    而且只有這時候才會列出「日期不明」那一組（日期是空的或寫壞的）。
    """
    from . import service  # 避免循環匯入（service → line_ingest → bot_direct → unassigned）

    closed = ", ".join("?" for _ in service.CLOSED_STATUSES)
    has_date = f"u.ship_date GLOB '{_ISO_DATE_GLOB}'"
    dated = f"({has_date} AND u.ship_date <= ?" + (" AND u.ship_date >= ?)" if date_from else ")")
    args: list[Any] = [*service.CLOSED_STATUSES, *service.CLOSED_STATUSES, date_to.isoformat()]
    if date_from:
        args.append(date_from.isoformat())
    window = dated if date_from else f"({dated} OR u.ship_date IS NULL OR NOT {has_date})"
    columns = "o.id AS order_id, o.order_no, o.pickup_time, o.customer, o.quantity_text, o.urgent, o.missing_fields, o.fleet_type"
    rows = db.rows(
        conn,
        f"SELECT u.*, {has_date} AS dated FROM ("
        f"SELECT {columns}, o.ship_date, o.origin, o.destination, NULL AS trip_seq, 0 AS trip_count "
        f"FROM orders o WHERE o.status NOT IN ({closed}) "
        "AND NOT EXISTS (SELECT 1 FROM trips t WHERE t.order_id = o.id) "
        "UNION ALL "
        f"SELECT {columns}, COALESCE(NULLIF(TRIM(t.trip_date), ''), o.ship_date) AS ship_date, "
        "COALESCE(NULLIF(t.origin, ''), o.origin) AS origin, COALESCE(NULLIF(t.destination, ''), o.destination) AS destination, "
        "t.seq AS trip_seq, (SELECT COUNT(*) FROM trips c WHERE c.order_id = o.id) AS trip_count "
        f"FROM trips t JOIN orders o ON o.id = t.order_id WHERE o.status NOT IN ({closed}) AND {_OPEN_TRIP}"
        f") u WHERE {window} ORDER BY COALESCE(u.ship_date, ''), u.pickup_time, u.order_id, COALESCE(u.trip_seq, 0)",
        args,
    )
    groups: dict[str, list[dict[str, Any]]] = {title: [] for title in GROUP_TITLES}
    for row in rows:
        fleet, dated_row = row.pop("fleet_type"), row.pop("dated")
        row["urgent"] = bool(row["urgent"])
        title = _FLEET_GROUPS.get(fleet, GROUP_UNSET) if dated_row else GROUP_NO_DATE
        groups[title].append(row)
    return groups


def trip_label(row: dict[str, Any]) -> str:
    """一張單有好幾趟車次時，這一趟是「第 N 趟」；只有一趟（或還沒有車次）回空字串。"""
    return f"第 {row['trip_seq']} 趟" if row.get("trip_seq") and (row.get("trip_count") or 0) > 1 else ""


def ai_pending(conn: sqlite3.Connection) -> int:
    """AI 還沒讀完的訊息數（等著＋處理中）：這些訊息建的單還不在清單裡，報告要先講清楚，免得以為沒有單。"""
    row = db.one(conn, "SELECT COUNT(*) AS n FROM ai_jobs WHERE status IN ('pending', 'running')")
    return int(row["n"]) if row else 0


# ---------------------------------------------------------------- 問句
def parse_query(text: str, today: date) -> tuple[date | None, date, str]:
    """問句 → (date_from, date_to, 標題)；`date_from` 是 None 代表不設下限（含之前漏派的、日期不明的）。

    規則照 `unassignedReport_`：今天／今日、明天／明日、後天、`M/D` 或 `M月D`（先看到的規則優先），
    都沒有就是「今天到未來 3 天」。問的月日比今天早超過 180 天就當作明年；不可能的日期（13/45）當作沒問日期。
    """
    text = tu.norm(text)
    if _TODAY_RE.search(text):
        return None, today, LABEL_TODAY
    if _TOMORROW_RE.search(text):
        return _one_day(today + timedelta(days=1), "明天")
    if _DAY_AFTER_RE.search(text):
        return _one_day(today + timedelta(days=2), "後天")
    if match := _DATE_RE.search(text):
        month, day = int(match.group(1)), int(match.group(2))
        if (target := resolve_month_day(month, day, today)) is not None:
            return _one_day(target, f"{month:02d}/{day:02d} ")
    return None, today + timedelta(days=DEFAULT_DAYS_AHEAD), LABEL_DEFAULT


def for_range(name: str, today: date) -> tuple[date | None, date, str]:
    """看板的範圍選項（today／tomorrow／upcoming／all）→ (date_from, date_to, 標題)，做法同私訊問句。"""
    if name == "today":
        return parse_query("今天", today)
    if name == "tomorrow":
        return parse_query("明天", today)
    if name == "all":
        return None, today + timedelta(days=ALL_DAYS_AHEAD), LABEL_ALL
    return parse_query("", today)


def resolve_month_day(month: int, day: int, today: date) -> date | None:
    """只寫月日的日期 → 完整日期：年份取今年；比今天早超過 180 天就當作明年（12 月看到 1/5 = 明年）。

    不可能的日期（13/45、2/30）回 None。問句（`parse_query`）和機器人讀華碩標題日期（`bot_ai.clean_orders`）共用這一條規則。
    """
    target = _safe_date(today.year, month, day)
    if target is not None and target < today - timedelta(days=YEAR_ROLLOVER_DAYS):
        target = _safe_date(today.year + 1, month, day) or target
    return target


def _one_day(day: date, label: str) -> tuple[date | None, date, str]:
    return day, day, label


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


# ---------------------------------------------------------------- 報告文字
def format_report(label: str, groups: dict[str, list[dict[str, Any]]], ai_pending: int) -> str:
    """把 `list_unassigned` 的結果排成私訊報告（空的組不列）；`ai_pending` > 0 時結尾加 AI 還在讀的提示。"""
    tail = f"\n\n（還有 {ai_pending} 則訊息 AI 正在讀，1～2 分鐘後再問一次會比較準）" if ai_pending else ""
    total = sum(len(rows) for rows in groups.values())
    if not total:
        return f"{label}沒有未派的車 👍" + tail
    message = f"{label}還有 {total} 趟沒派" + "".join(_part(title, rows) for title, rows in groups.items())
    if len(message) > REPORT_MAX_CHARS:
        message = message[:REPORT_MAX_CHARS] + "\n…太長了，其餘請看看板"
    return message + tail


def _part(title: str, rows: list[dict[str, Any]]) -> str:
    if not rows:
        return ""
    return f"\n\n【{title}】{len(rows)} 趟\n" + "\n".join(_line(row) for row in rows)


def _line(row: dict[str, Any]) -> str:
    """一趟一行：`・12/04 09:30 客戶 取貨地→交貨地 【急】（缺…）`；沒有地點就改顯示貨量。"""
    text = "・"
    if row["ship_date"]:
        text += row["ship_date"][5:].replace("-", "/") + " "
    if row["pickup_time"]:
        text += row["pickup_time"] + " "
    text += row["customer"]
    if label := trip_label(row):
        text += " " + label
    if row["origin"] or row["destination"]:
        text += f" {_short(row['origin'])}→{_short(row['destination'])}"
    elif row["quantity_text"]:
        text += " " + row["quantity_text"]
    if row["urgent"]:
        text += " 【急】"
    if row["missing_fields"]:
        text += f"（缺{row['missing_fields']}）"
    return text


def _short(place: str) -> str:
    """地點只留第一段（逗號前）、最多 14 個字，一行才不會太長。"""
    return re.split(r"[,，]", str(place or ""))[0].strip()[:14]
