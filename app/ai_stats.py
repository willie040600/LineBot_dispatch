"""AI 正確率統計（spec 5.8）：行政核對 AI 讀出的單時，改了哪些欄位；機器人派的司機，後來有沒有被看板換掉。

這個統計是「人工核對」換成「自動放行」（spec 5.7）的依據：改動越少，越可以放心。
記錄寫進 `ai_reviews`（schema 見 `db.py`），統計時再彙總。

兩個 `record_*` 都在**呼叫端的交易**裡寫（同一條連線），而且不論資料多壞都不丟例外：
統計壞了不能擋住行政核對或看板改車次，頂多少記一筆。
LINE 【異動】是客戶改的、不是 AI 讀錯，所以套用異動時 `sync_original_after_change` 會把新值也寫進 `ai_original_json`。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from collections import Counter
from datetime import timedelta
from typing import Any

from . import clock, db

logger = logging.getLogger(__name__)

# 核對時拿來跟 AI 原值比的欄位（看板欄位名，順序也是排行榜同次數時的排序）。
COMPARED_FIELDS = (
    "customer", "origin", "destination", "ship_date", "pickup_time",
    "delivery_date", "delivery_time", "quantity_text", "note", "urgent",
)
FIELD_LABELS = {
    "customer": "客戶",
    "origin": "取貨地點",
    "destination": "交貨地點",
    "ship_date": "取貨日期",
    "pickup_time": "取貨時間",
    "delivery_date": "交貨日期",
    "delivery_time": "交貨時間",
    "quantity_text": "貨量",
    "note": "注意事項",
    "urgent": "急單",
}
_FALSE_TEXTS = ("", "0", "false")


# ---------------------------------------------------------------- 記錄
def record_order_review(conn: sqlite3.Connection, order_row: dict[str, Any], actor: str) -> None:
    """行政第一次核對一張 AI 建的單時，記下改了哪些欄位（沒改就是空字串）。

    `order_row` 是**核對前**的訂單列：目前的欄位值拿來跟 `ai_original_json` 比，
    `dispatched_unverified` 也要核對前的（核對會把它清掉）。
    只算 `created_by='ai'` 的單，而且一張單只算第一次核對；手動、Excel 建的單，以及自動放行（不是人核對的）都不算。
    原值缺漏或壞掉就略過不記。
    """
    try:
        if order_row.get("created_by") != "ai":
            return
        order_id = order_row["id"]
        if db.one(conn, "SELECT id FROM ai_reviews WHERE kind = 'order' AND order_id = ? LIMIT 1", (order_id,)):
            return
        changed = _changed_fields(order_row)
        if changed is None:
            logger.debug("訂單 #%s 的 ai_original_json 不能用，略過正確率記錄", order_id)
            return
        db.insert(conn, "ai_reviews", {
            "kind": "order",
            "order_id": order_id,
            "trip_id": None,
            "changed_fields": ",".join(changed),
            "after_dispatch": 1 if order_row.get("dispatched_unverified") else 0,
            "actor": actor,
            "created_at": clock.now_iso(),
        })
    except Exception:  # noqa: BLE001  統計不能擋住核對
        logger.warning("記錄 AI 讀單正確率失敗，略過", exc_info=True)


def record_dispatch_correction(conn: sqlite3.Connection, trip: dict[str, Any], new_driver: str, actor: str) -> None:
    """機器人在 LINE 上派的司機被看板換掉時，記一列（每次換一列）。

    `trip` 是**換司機前**的車次列。只算 `assigned_by='line'`、原本有司機、而且新司機（去掉前後空白）跟原本不同的。
    """
    try:
        if trip.get("assigned_by") != "line":
            return
        old = str(trip.get("driver") or "").strip()
        if not old or old == str(new_driver or "").strip():
            return
        db.insert(conn, "ai_reviews", {
            "kind": "dispatch",
            "order_id": trip.get("order_id"),
            "trip_id": trip["id"],
            "changed_fields": "driver",
            "after_dispatch": 0,
            "actor": actor,
            "created_at": clock.now_iso(),
        })
    except Exception:  # noqa: BLE001  統計不能擋住看板改車次
        logger.warning("記錄 AI 派車更正失敗，略過", exc_info=True)


def sync_original_after_change(conn: sqlite3.Connection, order_row: dict[str, Any], new_values: dict[str, Any]) -> None:
    """LINE 【異動】是客戶改的，不是 AI 讀錯：把這次覆蓋的欄位新值也寫進 `ai_original_json`，核對時才不會被算成被改。

    只處理 AI 建的單，而且還沒有人工核對紀錄的（核對過就已經記了，之後的異動不回頭改原值）。
    `new_values` 是這次寫進訂單的欄位（看板欄位名，跟 `ai_original_json` 同一套格式）；
    原值壞掉或缺漏就不動，也不丟例外。
    """
    try:
        if order_row.get("created_by") != "ai":
            return
        order_id = order_row["id"]
        if db.one(conn, "SELECT id FROM ai_reviews WHERE kind = 'order' AND order_id = ? LIMIT 1", (order_id,)):
            return
        original = _load_original(order_row)
        if original is None:
            return
        original.update(new_values)
        db.update(conn, "orders", order_id, {"ai_original_json": json.dumps(original, ensure_ascii=False)})
    except Exception:  # noqa: BLE001  統計不能擋住【異動】
        logger.warning("更新 ai_original_json 失敗，略過", exc_info=True)


def _load_original(order_row: dict[str, Any]) -> dict[str, Any] | None:
    """`ai_original_json` 解成 dict；空的、不是 JSON、不是物件都回 None。"""
    try:
        original = json.loads(order_row.get("ai_original_json") or "")
    except (TypeError, ValueError):
        return None
    return original if isinstance(original, dict) else None


def _changed_fields(order_row: dict[str, Any]) -> list[str] | None:
    """目前的欄位跟 AI 原值不一樣的欄位名（依 COMPARED_FIELDS 順序）；原值不能用回 None。"""
    original = _load_original(order_row)
    if original is None:
        return None
    return [
        field for field in COMPARED_FIELDS
        if field in original and not _same(field, original[field], order_row.get(field))
    ]


def _same(field: str, original: Any, current: Any) -> bool:
    if field == "urgent":
        return _truthy(original) == _truthy(current)
    return _text(original) == _text(current)


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _truthy(value: Any) -> bool:
    """急單旗標：看板存 0／1，AI 原值是 True／False；空字串、None、"0"、"false" 都是不急。"""
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE_TEXTS
    return bool(value)


# ---------------------------------------------------------------- 統計
def accuracy(days: int) -> dict[str, Any]:
    """最近 `days` 天的正確率：AI 建單被核對的情形，以及機器人派車被看板換掉的情形。

    期間是「記錄寫入時間」在 `現在 - days 天` 之後（時間字串都是 +08:00，直接比字串）；
    派車的 `matched` 是 `assigned_by='line'` 的車次裡，期間內派出（`dispatched_at`）或期間內被更正過的，各算一趟。
    沒有分母時百分比是 None，不是除以零。
    """
    since = (clock.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with db.reading() as conn:
        reviews = db.rows(
            conn, "SELECT changed_fields FROM ai_reviews WHERE kind = 'order' AND created_at >= ?", (since,))
        # 「機器人派的車次」= LINE 派出的車次，期間內派出，或期間內被看板更正過（更正會把 dispatched_at 清掉，不能因此從分母消失）。
        # 更正數只算對得到 LINE 派車次的紀錄，每趟一次，所以 corrected 一定不超過 matched。
        corrected = conn.execute(
            "SELECT COUNT(DISTINCT r.trip_id) FROM ai_reviews r JOIN trips t ON t.id = r.trip_id "
            "WHERE r.kind = 'dispatch' AND r.created_at >= ? AND t.assigned_by = 'line'", (since,)).fetchone()[0]
        matched = conn.execute(
            "SELECT COUNT(*) FROM trips t WHERE t.assigned_by = 'line' AND (t.dispatched_at >= ? OR EXISTS ("
            "SELECT 1 FROM ai_reviews r WHERE r.trip_id = t.id AND r.kind = 'dispatch' AND r.created_at >= ?))",
            (since, since)).fetchone()[0]

    counts = Counter(f for r in reviews for f in r["changed_fields"].split(",") if f in FIELD_LABELS)
    by_field = [
        {"field": field, "label": FIELD_LABELS[field], "count": counts[field]}
        for field in sorted((f for f in COMPARED_FIELDS if counts[f]), key=lambda f: -counts[f])  # 穩定排序：同次數照欄位順序
    ]
    unchanged = sum(1 for r in reviews if not r["changed_fields"])
    return {
        "orders": {
            "reviewed": len(reviews),
            "unchanged": unchanged,
            "unchanged_pct": _pct(unchanged, len(reviews)),
            "by_field": by_field,
        },
        "dispatch": {"matched": matched, "corrected": corrected, "corrected_pct": _pct(corrected, matched)},
    }


def _pct(part: int, whole: int) -> float | None:
    return round(part * 100 / whole, 1) if whole else None
