"""華碩 Excel（F1、F3）：不用 AI，照「設定」寫的欄位名稱直接讀 .xlsx（取代舊機器人的 asusTrips_／toDate_／upsertAsusOrder_）。

- F1（華碩群貼 Excel）：`read_trips` 讀出每家經銷商每天一趟 → `upsert_orders` 建單；同一家同一天已經有單就更新不重建（華碩常重貼修正版）。
- F3（派車人把 Excel 轉貼到大／小車群）：`read_trips` 讀出同樣的趟次 → `apply_forwarded` 把對得到的華碩單設成那個車隊。

Excel 是別人傳來的檔案，一律當作不可信：`read_only` 模式串流讀取、只掃前 `MAX_ROWS` 列、`data_only` 不算公式；
壞檔、舊版 .xls（openpyxl 讀不了，專案也不加新套件）、不是 Excel 的檔案都回 None，不會丟例外，由呼叫端通知提醒對象。
"""
from __future__ import annotations

import io
import logging
import math
import re
import sqlite3
from datetime import date, datetime
from typing import Any

from openpyxl import load_workbook

from . import bot_apply, clock, db, dispatch, service, settings, unassigned

logger = logging.getLogger(__name__)

MAX_ROWS = 5000  # 最多掃幾列（含表頭上面的標題列），免得超大的工作表拖住收件
MAX_COLS = 100
COL_SETTINGS = {"customer": "華碩客戶欄", "date": "華碩日期欄", "place": "華碩地點欄", "volume": "華碩材積欄"}

_TOTAL_RE = re.compile(r"合計|總計|小計")
# 日期可能是「2026/12/10」「12/10」「12-10 (週四)」「12.10」；沒寫年份就用今年（同 toDate_）
_DATE_RE = re.compile(r"(?:(\d{4})[/\-.])?(\d{1,2})[/\-.](\d{1,2})")
_NOT_NUMBER_RE = re.compile(r"[^\d.]")


def settings_cols(conn: sqlite3.Connection) -> dict[str, str]:
    """「設定」裡的四個欄位名稱：key 是 customer／date／place／volume，沒填就是空字串。"""
    return {key: settings.get(name, conn) for key, name in COL_SETTINGS.items()}


def fail_notice(file_name: str) -> str:
    """讀不到欄位（或檔案打不開）時通知提醒對象的話（同舊機器人 excelFail_）；.xls 另外教他怎麼辦。"""
    text = f"Excel「{file_name}」讀不到「設定」寫的欄位名稱，請檢查表頭"
    if file_name.lower().endswith(".xls"):
        text += "；.xls 是舊格式，機器人讀不了，請另存成 .xlsx 再貼一次"
    return text


class Trips(list):
    """`read_trips` 的結果（就是一般的 list）；工作表超過 MAX_ROWS 列、後面的列沒讀時 `truncated` 是 True。"""

    truncated = False


# ---------------------------------------------------------------- 讀 Excel
def _load_rows(data: bytes) -> tuple[list[tuple[Any, ...]], bool] | None:
    """第一個工作表的前 MAX_ROWS 列（每列最多 MAX_COLS 格）和「後面還有列沒讀」；打不開回 None。"""
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # 壞檔、.xls、不是 Excel：openpyxl 會丟各種例外，一律當成讀不到
        logger.warning("華碩 Excel 打不開（%s）", exc.__class__.__name__)
        return None
    try:
        # 多讀一列才知道有沒有被截掉；剛好 MAX_ROWS 列的工作表不算超過
        rows = list(workbook.worksheets[0].iter_rows(max_row=MAX_ROWS + 1, max_col=MAX_COLS, values_only=True))
        if len(rows) > MAX_ROWS:
            logger.warning("華碩 Excel 超過 %d 列，只讀前 %d 列，後面的列沒有讀", MAX_ROWS, MAX_ROWS)
            return rows[:MAX_ROWS], True
        return rows, False
    except Exception as exc:  # 檔頭正常但內容壞掉，要等到讀列才發現
        logger.warning("華碩 Excel 讀取失敗（%s）", exc.__class__.__name__)
        return None
    finally:
        workbook.close()


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _cell(row: tuple[Any, ...], index: int) -> Any:
    return row[index] if 0 <= index < len(row) else None


def _to_date(value: Any, today: date) -> str:
    """儲存格的日期（日期格式或文字）→ YYYY-MM-DD；看不懂或不是真的日期回空字串。"""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    match = _DATE_RE.search(value) if isinstance(value, str) else None
    if not match:
        return ""
    month, day = int(match.group(2)), int(match.group(3))
    if not match.group(1):  # 沒寫年份：跟其他地方同一套規則（12 月底看到 1/2 是明年）
        resolved = unassigned.resolve_month_day(month, day, today)
        return resolved.isoformat() if resolved else ""
    try:
        return date(int(match.group(1)), month, day).isoformat()
    except ValueError:
        return ""


def _volume(value: Any) -> float:
    """材積儲存格 → 數字；文字（例如「2.25才」）只留數字和小數點，讀不出來算 0（同舊機器人）。"""
    if isinstance(value, bool):
        return 0.0
    try:
        if isinstance(value, (int, float)):
            number = float(value)
        else:
            number = float(_NOT_NUMBER_RE.sub("", _text(value)) or 0)
    except (ValueError, OverflowError):  # 例如「1.2.3」，或整數大到轉不成浮點數（手改過的 XML 才寫得出來）
        return 0.0
    return number if math.isfinite(number) else 0.0


def read_trips(data: bytes, cols: dict[str, str], today: date, defer: bool) -> Trips | None:
    """找到表頭那一列，同一家經銷商同一天合成一趟：材積加總、張數 = 列數（同 asusTrips_）。

    `cols` 的 key 是 customer／date／place／volume，值是 Excel 表頭裡的欄位名稱（沒填就是沒有這一欄）。
    沒有日期欄、或日期儲存格看不懂時，出車日用 today；`defer` 是真就順延到下一個工作日。
    回傳每趟 `{customer, date: 'YYYY-MM-DD', places, volume, count}`（照第一次出現的順序）。
    客戶欄沒填、找不到表頭那一列、或檔案打不開都回 None。超過 MAX_ROWS 列只讀前面的，結果的 `truncated` 是 True。
    """
    name = {key: _text(cols.get(key)) for key in COL_SETTINGS}
    if not name["customer"]:
        return None
    loaded = _load_rows(data)
    if loaded is None:
        return None
    rows, truncated = loaded
    header_at = next((i for i, row in enumerate(rows) if any(_text(c) == name["customer"] for c in row)), None)
    if header_at is None:
        return None

    head = [_text(c) for c in rows[header_at]]
    index = {key: head.index(label) if label and label in head else -1 for key, label in name.items()}
    default_day = (clock.next_workday(today) if defer else today).isoformat()

    trips: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows[header_at + 1:]:
        customer = _text(_cell(row, index["customer"]))
        if not customer or _TOTAL_RE.search(customer):  # 空白列、合計列跳過
            continue
        day = _to_date(_cell(row, index["date"]), today) or default_day
        trip = trips.setdefault(
            (customer, day), {"customer": customer, "date": day, "places": [], "volume": 0.0, "count": 0})
        trip["count"] += 1
        trip["volume"] += _volume(_cell(row, index["volume"]))
        if (place := _text(_cell(row, index["place"]))) and place not in trip["places"]:
            trip["places"].append(place)
    for trip in trips.values():
        total = round(trip["volume"], 2)
        trip["volume"] = total if math.isfinite(total) else 0.0  # 很大的數字加起來也可能溢位成 inf
    result = Trips(trips.values())
    result.truncated = truncated
    return result


# ---------------------------------------------------------------- 寫進看板
def _number_text(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _quantity_text(trip: dict[str, Any]) -> str:
    """貨量文字：有材積寫「4.5才／3張」，沒有材積只寫「3張」（同舊機器人）。"""
    cubic = f"{_number_text(trip['volume'])}才／" if trip["volume"] else ""
    return f"{cubic}{trip['count']}張"


def upsert_orders(conn: sqlite3.Connection, trips: list[dict[str, Any]], message_id: str, file_name: str) -> list[str]:
    """每一趟建一張單；同一家、同一天已經有華碩單（沒取消）就更新，不重複建單（同 upsertAsusOrder_）。

    在呼叫端的交易裡做。回傳單號，更新的後面加「（更新）」。更新走 `update_order_in`，內容一樣就不動
    （不白白加版本號，免得正在看板上改這張單的同事存檔時吃到版本衝突）；新的值是空的（例如這次的 Excel 沒讀到地點）
    不拿去蓋掉單上已有的內容，免得清掉內勤補的字。
    """
    verify = bot_apply.verify_options(conn)
    labels: list[str] = []
    for trip in trips:
        fields = {"destination": "、".join(trip["places"]), "quantity_text": _quantity_text(trip)}
        old = db.one(
            conn,
            "SELECT * FROM orders WHERE source_group_role = '華碩' AND customer = ? AND ship_date = ? "
            "AND status != 'cancelled' ORDER BY id LIMIT 1",
            (trip["customer"], trip["date"]),
        )
        if old:
            changes = {key: value for key, value in fields.items() if value and str(old[key] or "") != value}
            if changes:
                service.update_order_in(conn, old["id"], changes, bot_apply.BOT_ACTOR)
            labels.append(f"{old['order_no']}（更新）")
            continue
        order_id = service.create_order_in(conn, {
            "customer": trip["customer"],
            "ship_date": trip["date"],
            **fields,
            "source": "excel",
            "source_text": file_name,
            "source_group_role": "華碩",
            "source_message_id": message_id,
            "created_by": "excel",
            **verify,
        }, bot_apply.BOT_ACTOR)
        row = db.one(conn, "SELECT order_no FROM orders WHERE id = ?", (order_id,))
        labels.append(row["order_no"] if row else f"#{order_id}")
    return labels


def apply_forwarded(
    conn: sqlite3.Connection, trips: list[dict[str, Any]], fleet: str, missed: list[dict[str, Any]] | None = None
) -> list[str]:
    """派車人把 Excel 轉貼到大／小車群：對得到的華碩單（同客戶、同出車日、還沒結案）設成這個車隊（同 handleForwardedExcel_）。

    設車隊的寫法跟純轉貼派車訊息一樣（`dispatch.record_dispatch`：版本 +1、audit 記「LINE 機器人」，已經是這個車隊就不動）。
    回傳對到的單號；對不到單的趟次放進 `missed`（有傳的話），由呼叫端寫進事件紀錄。
    """
    closed = ", ".join("?" for _ in service.CLOSED_STATUSES)
    matched: list[str] = []
    for trip in trips:
        found = db.rows(
            conn,
            "SELECT id, order_no FROM orders WHERE source_group_role = '華碩' AND customer = ? AND ship_date = ? "
            f"AND status NOT IN ({closed}) ORDER BY id",
            (trip["customer"], trip["date"], *service.CLOSED_STATUSES),
        )
        if not found and missed is not None:
            missed.append(trip)
        for order in found:
            dispatch.record_dispatch(conn, order["id"], "", fleet, "")
            matched.append(order["order_no"])
    return matched
