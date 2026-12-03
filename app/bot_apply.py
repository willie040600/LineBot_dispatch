"""把 AI 讀出來的結果套用到看板：目前是 AI 讀單建單（F1、F2、F8），之後的派車、異動也放這裡。

import 時把處理程式註冊到 `ai_jobs.HANDLERS`；處理程式的約定見 `ai_jobs` 模組說明
（同一個寫入交易裡先 `finish_in` 再套用結果，要發的 LINE 訊息用回傳值交給 runner）。
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date
from typing import Any

from . import ai_jobs, bot_ai, clock, db, service, settings
from .line_send import Outgoing

BOT_ACTOR = "LINE 機器人"
AUTO_RELEASE_ACTOR = "自動放行"
FLEET_ROLES = ("大車", "小車")

_PIECES_RE = re.compile(r"(\d[\d,]*)\s*(件|板|箱)")
_WEIGHT_RE = re.compile(r"(\d[\d,.]*)\s*(kg|KG|公斤)")
_AI_DATE_RE = re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})$")


def _iso_date(value: str) -> str:
    """AI 的日期是 YYYY/MM/DD，看板存 YYYY-MM-DD；認不得的格式照抄，交給護欄亮紅燈。"""
    value = str(value or "").strip()
    if match := _AI_DATE_RE.match(value):
        year, month, day = match.groups()
        return f"{year}-{int(month):02d}-{int(day):02d}"
    return value


def _number(pattern: re.Pattern[str], text: str) -> float | None:
    match = pattern.search(text)
    if not match:
        return None
    try:
        return float(match.group(1).replace(",", ""))
    except ValueError:  # 例如「1.2.3 kg」
        return None


def fix_asus_date(conn: sqlite3.Connection, x: dict[str, Any], job: dict[str, Any]) -> None:
    """華碩文字模式：彙總上的日期是結單日時（設定「華碩日期順延」＝是），取貨日改成下一個工作日。

    同舊機器人 fixAsusDate_（程式碼.js:381-383），直接改 AI 那一筆的 pickup_date（仍是 YYYY/MM/DD）。
    Task 10 的【異動】套用 AI 結果前也要呼叫。
    """
    if job["group_role"] != "華碩" or settings.get("華碩日期順延", conn) != "是":
        return
    match = _AI_DATE_RE.match(str(x.get("pickup_date") or "").strip())
    if not match:
        return  # 沒有日期或格式認不得：不動，交給護欄
    try:
        day = date(*map(int, match.groups()))
    except ValueError:
        return
    x["pickup_date"] = f"{clock.next_workday(day):%Y/%m/%d}"


def order_fields(x: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    """AI 讀出的一趟 → 看板的訂單欄位（spec 5.5）。"""
    quantity = str(x.get("quantity") or "").strip()
    role = job["group_role"]
    return {
        "customer": x.get("customer", ""),
        "origin": x.get("pickup_place", ""),
        "destination": x.get("delivery_place", ""),
        "ship_date": _iso_date(x.get("pickup_date", "")),
        "pickup_time": x.get("pickup_time", ""),
        "delivery_date": _iso_date(x.get("delivery_date", "")),
        "delivery_time": x.get("delivery_time", ""),
        "quantity_text": quantity,
        "stated_pieces": _number(_PIECES_RE, quantity),
        "stated_weight": _number(_WEIGHT_RE, quantity),
        "note": x.get("notes", ""),
        "urgent": bool(x.get("urgent")),
        "missing_fields": "、".join(x.get("missing") or []),
        "fleet_type": role if role in FLEET_ROLES else "未指定",  # F2：大／小車群建的單直接標該車隊
        "source": "line_text",
        "source_text": job["text"],
        "source_group_role": role,
        "source_message_id": job["message_id"],
        "source_user_id": job["user_id"],
        "created_by": "ai",
    }


def handle_order_job(job: dict[str, Any]) -> list[Outgoing]:
    """AI 讀單 → 一則訊息有幾趟就建幾張單（共用同一個 source_message_id），全部在同一個交易裡。"""
    result = bot_ai.read_orders(job["text"], job["group_role"], clock.today())
    trips = result.get("orders") or []
    outgoing: list[Outgoing] = []
    with db.transaction() as conn:
        if not ai_jobs.finish_in(conn, job["id"], "沒有讀到訂單" if not trips else "建單中"):
            return []  # 工作已被別條路徑結案，不重複建單
        auto_release = settings.get("核對模式", conn) == "自動放行"
        order_nos = []
        for x in trips:
            # 先順延再存 ai_original_json：順延是設定決定的固定規則，不是 AI 讀錯；
            # 原值也用順延後的日期，內勤核對時比的才是「機器人實際給的單」，正確率不會把順延算成 AI 的錯。
            fix_asus_date(conn, x, job)
            fields = order_fields(x, job)
            data = {
                **fields,
                "ai_original_json": json.dumps(fields, ensure_ascii=False),
                "auto_verify_if_clean": auto_release,
                "auto_verify_actor": AUTO_RELEASE_ACTOR,
            }
            order_id = service.create_order_in(conn, data, BOT_ACTOR)
            row = db.one(conn, "SELECT order_no FROM orders WHERE id = ?", (order_id,))
            order_no = row["order_no"] if row else f"#{order_id}"
            order_nos.append(order_no)
            outgoing += _notices(order_no, x, fields, job)
        if order_nos:
            conn.execute("UPDATE ai_jobs SET result_note = ? WHERE id = ?",
                         ("建單 " + "、".join(order_nos), job["id"]))
    return outgoing


def _notices(order_no: str, x: dict[str, Any], fields: dict[str, Any], job: dict[str, Any]) -> list[Outgoing]:
    """急單通知提醒對象；專車群缺資料私訊貼單的人（文字同舊機器人 程式碼.js:377）。"""
    notices = []
    if fields["urgent"]:
        notices.append(Outgoing("notify", f"【急單】{order_no} {x.get('customer', '')} {x.get('pickup_date', '')} "
                                          f"{x.get('pickup_time', '')} {x.get('pickup_place', '')} → "
                                          f"{x.get('delivery_place', '')}"))
    missing = x.get("missing") or []
    if job["group_role"] == "專車" and missing and job["user_id"]:
        notices.append(Outgoing("push", f"{order_no} {x.get('customer', '')} 已登記，但缺：{'、'.join(missing)}。"
                                        "麻煩在原訊息按「回覆」，寫【異動】補上", to=job["user_id"]))
    return notices


ai_jobs.HANDLERS["order"] = handle_order_job
