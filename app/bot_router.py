"""LINE 機器人的訊息分類（取代舊 Apps Script 的 `handleMessage_`）：固定規則，不跑 AI。

`route()` 只做判斷、不寫資料；`execute()` 在收件的同一個交易裡套用判斷（例如排 AI 工作），
回傳要寫進 `line_events.note` 的文字和要發的 LINE 訊息（由收件流程在交易提交後才送）。

規則順序照 `程式碼.js:226-257`（spec 5.3 的表格）。`route()` 回 None 代表「機器人不處理」，
交回看板原本的收件規則（回覆提示、提到單號、進收件匣或只留紀錄）。
還沒實作的種類先留位置並回 None，維持現在的看板行為：
  change／cancel（Task 10）、driver_done／driver_ack（Task 11）、asus_excel／forwarded_excel（Task 12）。
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from . import ai_jobs, bot_ai, db, settings
from .line_send import Outgoing

KINDS = (
    "order_ai", "dispatch_ai", "change", "cancel", "asus_excel", "forwarded_excel",
    "asus_summary_skip", "driver_done", "driver_ack", "media_inbox",
)

_CHANGE_RE = re.compile(r"【異動】|【取消】")
_EXCEL_RE = re.compile(r"\.xlsx?$", re.I)
_ASUS_SUMMARY_RE = re.compile(r"材積|簽單張數")
_DRIVER_DONE_RE = re.compile(r"完成|結束|空車")

ORDER_REPLY = "✅ 收到叫車訊息，建單中"
_DRIVER_LINE_RE = re.compile(r"^\s*@", re.M)  # 只算行首的 @（行中間的「盤貨給 @杰宏」不算司機）
# 決定的種類 → 要排的 AI 工作種類（ai_jobs.JOB_TYPES）
_JOB_TYPES = {"order_ai": "order", "dispatch_ai": "dispatch"}


@dataclass
class Decision:
    """kind 是 KINDS 其中之一；note 寫進 line_events.note；reply 有值就用事件的回覆權杖回覆。
    needs_media／needs_member_name：收件流程要先在交易外下載附件／查發話人名稱，再交給 execute。"""

    kind: str
    note: str
    reply: str = ""
    needs_media: bool = False
    needs_member_name: bool = False


def route(conn: sqlite3.Connection, n: dict[str, Any], role: str) -> Decision | None:
    """判斷一則 LINE 事件要由機器人怎麼處理；不寫資料。`n` 是 line_ingest._normalize 的結果。"""
    if n["event_type"] != "message":
        return None
    text = n["raw_text"] if n["msg_type"] == "text" else ""
    is_media = n["msg_type"] in ("image", "file")
    is_excel = n["msg_type"] == "file" and bool(_EXCEL_RE.search(n["file_name"]))

    if _CHANGE_RE.search(text) and n["quoted_message_id"]:
        return None  # F7 【異動】／【取消】：Task 10 接在這裡（change／cancel）

    if role in ("華碩", "專車"):
        if role == "華碩" and is_excel:
            return None  # F1 華碩 Excel：Task 12 接在這裡（asus_excel）
        if is_media:
            return Decision("media_inbox", "圖片或檔案，請人工轉單", needs_media=True)
        if role == "華碩" and _ASUS_SUMMARY_RE.search(text) and settings.get("華碩建單來源", conn) != "文字":
            return Decision("asus_summary_skip", "華碩彙總文字，以 Excel 為準，只留紀錄")
        if bot_ai.ORDER_WORDS.search(text):
            return Decision("order_ai", "叫車訊息，已排進 AI 讀單")  # F1、F8
        return None

    if role == "客戶":
        if is_media:
            return Decision("media_inbox", "圖片或檔案，請人工轉單", needs_media=True)
        return None

    if role in ("大車", "小車"):
        is_dispatcher = bool(n["user_id"]) and n["user_id"] in settings.ids("派車人ID", conn)
        if is_dispatcher and is_excel:
            return None  # F3 轉貼華碩 Excel：Task 12 接在這裡（forwarded_excel）
        if not text:
            return None
        if not is_dispatcher and _DRIVER_DONE_RE.search(text):
            return None  # F6 司機回報完成／空車：Task 11 接在這裡（driver_done）
        # 司機回「收到／OK」：Task 11 接在這裡（driver_ack）
        no_user_id = not n["user_id"] and "@" in text  # 電腦版 LINE 可能沒帶使用者 ID
        if is_dispatcher or no_user_id:
            return Decision("dispatch_ai", "派車訊息，已排進 AI 配對", reply=_dispatch_reply(text))  # F3
        if bot_ai.ORDER_WORDS.search(text):
            return Decision("order_ai", "叫車訊息，已排進 AI 讀單", reply=ORDER_REPLY)  # F2
    return None


def execute(
    conn: sqlite3.Connection,
    n: dict[str, Any],
    decision: Decision,
    media: dict[str, Any] | None,
    member_name: str,
) -> tuple[str, list[Outgoing]]:
    """在收件的交易裡套用判斷；回傳 (line_events.note, 待發訊息)。不可在這裡連 LINE。"""
    note = decision.note
    if decision.kind in _JOB_TYPES:
        role = _group_role(conn, n["group_id"])
        job_id = ai_jobs.enqueue(
            conn, event_id=n["event_id"], type=_JOB_TYPES[decision.kind], group_role=role,
            message_id=n["message_id"], user_id=n["user_id"], text=n["raw_text"],
        )
        if job_id is None:
            return f"{note}（這則訊息的 AI 工作已經排過）", []
    # asus_summary_skip 只留紀錄；media_inbox 由收件流程照舊存附件、進收件匣。
    return note, _reply(n, decision)


def _dispatch_reply(text: str) -> str:
    """同舊機器人（程式碼.js:249-250）：沒看到這句 = 訊息沒送到，請重貼。N 是行首 @ 的數量，N=0 就省略括號。"""
    count = len(_DRIVER_LINE_RE.findall(text))
    return "✅ 收到派車訊息" + (f"（{count} 位司機）" if count else "") + "，配對中"


def _reply(n: dict[str, Any], decision: Decision) -> list[Outgoing]:
    if not decision.reply:
        return []
    event_ms = int(n["timestamp"]) if n["timestamp"] is not None else None
    return [Outgoing("reply", decision.reply, reply_token=n["reply_token"], event_ms=event_ms)]


def _group_role(conn: sqlite3.Connection, group_id: str) -> str:
    row = db.one(conn, "SELECT role FROM line_groups WHERE group_id = ?", (group_id,)) if group_id else None
    return row["role"] if row else "ignored"
