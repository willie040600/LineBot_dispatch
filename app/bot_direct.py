"""私訊查詢（F11）：派車人和提醒對象一對一私訊機器人，問「還有哪些車沒派」或系統狀態。

權限是設定「派車人ID」加「提醒對象ID」；其他人一律只回一句「只提供公司內部查詢」。
用回覆（reply）不用推播，所以不算推播則數。加好友（follow）事件也回一則：有權限的人看到說明，其他人看到不開放。

`handle_direct` 在收件流程的交易**外面**先把回覆算好（`line_ingest._prefetch`）：「狀態」要連本機 AI，
連線等待不能放在資料庫鎖裡。這裡只用 `db.reading()` 讀資料；事件寫入與發話仍由收件流程負責（交易提交後才發）。
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from . import ai_draft, clock, db, settings, unassigned
from .line_send import Outgoing

NOT_ALLOWED = "這個帳號只提供公司內部查詢，需要開通請聯絡管理員。"
HELP = (
    "可以私訊問我：\n・未派（今天到未來 3 天，含之前漏派的）\n・今天未派\n・明天未派\n・12/9 未派\n"
    "・狀態（AI 有沒有在跑）"
)
FAILED_WINDOW_HOURS = 24

_STATUS_RE = re.compile(r"狀態")
_UNASSIGNED_RE = re.compile(r"未派|沒派|待派|還有|哪些")


# ---------------------------------------------------------------- 收件流程用的判斷
def is_direct(n: dict[str, Any]) -> bool:
    """一對一的訊息或加好友事件才由這裡處理（收回、封鎖等其他私訊事件只留紀錄）。"""
    return n["source_type"] == "user" and n["event_type"] in ("message", "follow")


def is_allowed(conn: sqlite3.Connection, user_id: str) -> bool:
    return bool(user_id) and user_id in {*settings.ids("派車人ID", conn), *settings.ids("提醒對象ID", conn)}


def note_for(n: dict[str, Any], allowed: bool) -> str:
    """寫進 `line_events.note` 的說明（同舊機器人 log_ 的字樣）。"""
    if n["event_type"] == "follow":
        return "加好友" if allowed else "加好友（未開通）"
    return "私訊查詢" if allowed else "私訊（未開通）"


# ---------------------------------------------------------------- 回覆
def handle_direct(n: dict[str, Any]) -> list[Outgoing]:
    """一則私訊（或加好友）事件的回覆。`n` 是 `line_ingest._normalize` 的結果；一定回一則 reply。

    「狀態」→ 系統狀態；含「未派／沒派／待派／還有／哪些」→ 未派報告；其他（含貼圖、加好友）→ 說明。
    """
    with db.reading() as conn:
        allowed = is_allowed(conn, n["user_id"])
    if not allowed:
        return _reply(n, NOT_ALLOWED)
    text = n["raw_text"].strip() if n["event_type"] == "message" and n["msg_type"] == "text" else ""
    if _STATUS_RE.search(text):
        return _reply(n, status_report())
    if _UNASSIGNED_RE.search(text):
        return _reply(n, unassigned_report(text))
    return _reply(n, HELP)


def unassigned_report(text: str) -> str:
    date_from, date_to, label = unassigned.parse_query(text, clock.today())
    with db.reading() as conn:
        groups = unassigned.list_unassigned(conn, date_from, date_to)
        pending = unassigned.ai_pending(conn)
    return unassigned.format_report(label, groups, pending)


def status_report() -> str:
    """Bonsai 有沒有開、AI 排隊幾則（最早幾點）、最近一天失敗幾則、中繼站最後一次拉取。"""
    from . import line_relay  # 避免循環匯入（line_ingest → bot_direct → line_relay → line_ingest）

    now = clock.now()
    cutoff = (now - timedelta(hours=FAILED_WINDOW_HOURS)).isoformat(timespec="seconds")
    with db.reading() as conn:
        waiting = unassigned.ai_pending(conn)
        oldest = db.one(conn, "SELECT MIN(created_at) AS at FROM ai_jobs WHERE status IN ('pending', 'running')")
        failed = db.one(
            conn,
            "SELECT COUNT(*) AS n FROM ai_jobs WHERE status = 'error' AND COALESCE(finished_at, created_at) >= ?",
            (cutoff,),
        )
    bonsai = ai_draft.bonsai_health()  # 連本機 AI 要等網路：一定在資料庫交易外面
    last_pull = line_relay.status().get("last_pull_at")

    queue = f"AI 排隊 {waiting} 則" + (f"（最早 {_clock_text(oldest['at'], now)}）" if waiting and oldest else "")
    failures = f"最近一天失敗 {failed['n'] if failed else 0} 則" + (
        "（請到看板查看並重試）" if failed and failed["n"] else "")
    return "\n".join((
        "Bonsai（本機 AI）：" + ("已開啟" if bonsai.get("online") else "沒有開（訊息會先排隊，不會丟）"),
        queue,
        failures,
        "中繼站最後拉取：" + (_clock_text(last_pull, now) if last_pull else "尚未連線"),
    ))


def _clock_text(iso: str, now: datetime) -> str:
    """今天的時間只寫 HH:MM，其他天寫 MM/DD HH:MM；認不得的格式照原樣。"""
    try:
        moment = datetime.fromisoformat(str(iso))
    except ValueError:
        return str(iso)
    moment = (moment if moment.tzinfo else moment.replace(tzinfo=clock.TAIPEI)).astimezone(clock.TAIPEI)
    return moment.strftime("%H:%M") if moment.date() == now.date() else moment.strftime("%m/%d %H:%M")


def _reply(n: dict[str, Any], text: str) -> list[Outgoing]:
    event_ms = int(n["timestamp"]) if n["timestamp"] is not None else None
    return [Outgoing("reply", text, reply_token=n["reply_token"], event_ms=event_ms)]
