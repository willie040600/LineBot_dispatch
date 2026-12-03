"""設定：取代試算表「設定」分頁。key 一律從 DEFAULTS 來，沒存過的 key 回傳預設值。"""
from __future__ import annotations

import re
import sqlite3
from typing import Any

from . import clock, db

# key -> (預設值, 說明)。順序就是設定頁的顯示順序。
DEFAULTS: dict[str, tuple[str, str]] = {
    "派車人ID": ("", "老闆和調度的 LINE 使用者ID，用逗號隔開"),
    "提醒對象ID": ("", "收私訊提醒的人；多一個人，每則推播就多算一則"),
    "華碩建單來源": ("Excel", "填 Excel：只用華碩的 Excel 建單；華碩只貼文字時改填「文字」"),
    "華碩客戶欄": ("", "Excel 表頭裡經銷商那一欄的名稱（必填，拿到 Excel 再填）"),
    "華碩日期欄": ("", "出車日那一欄的名稱；沒有就空著"),
    "華碩地點欄": ("", "送貨地點那一欄的名稱；沒有就空著"),
    "華碩材積欄": ("", "才數那一欄的名稱；沒有就空著"),
    "華碩日期順延": (
        "否",
        "華碩彙總上的日期就是出車日（例：11/19 貼「11/20 材積」）→ 填「否」；"
        "只有日期是結單日時才填「是」，出車日順延到下一個工作日",
    ),
    "核對模式": ("人工核對", "人工核對：AI 建的單要人按確認；自動放行：沒紅燈的單直接進待派車（紅燈照樣擋）"),
    "LINE發話": ("關閉", "關閉時機器人的回覆和推播只寫紀錄、不送出；試跑期間請關閉"),
    "時間_今日未派": ("07:30", "每天這個時間（24 小時制 HH:MM）私訊今天和之前沒派的單"),
    "時間_收單快照": ("16:30", "每天這個時間（24 小時制 HH:MM）自動拍收單快照"),
    "時間_華碩核對": ("16:45", "平日這個時間（24 小時制 HH:MM）私訊下個工作日趟數和華碩還沒轉的單"),
    "時間_未來未派": ("17:30", "每天這個時間（24 小時制 HH:MM）私訊未來 3 天沒派的單"),
    "時間_每日總表": ("22:00", "每天這個時間（24 小時制 HH:MM）寫每日總表"),
}

_CHOICES: dict[str, tuple[str, ...]] = {
    "核對模式": ("人工核對", "自動放行"),
    "LINE發話": ("開啟", "關閉"),
    "華碩建單來源": ("Excel", "文字"),
    "華碩日期順延": ("是", "否"),
}
_TIME_RE = re.compile(r"^(\d{2}):(\d{2})$")
_ID_SPLIT = re.compile(r"[,，\s]+")


def _check_key(key: str) -> None:
    if key not in DEFAULTS:
        raise db.AppError(f"不認識的設定項目：{key}", code="UNKNOWN_SETTING")


def _validate(key: str, value: Any) -> str:
    _check_key(key)
    if not isinstance(value, str):
        raise db.AppError(f"設定「{key}」的值必須是文字。", code="INVALID_SETTING")
    value = value.strip()
    choices = _CHOICES.get(key)
    if choices is not None and value not in choices:
        raise db.AppError(f"設定「{key}」只能填：{'、'.join(choices)}。", code="INVALID_SETTING")
    if key.startswith("時間_") and parse_hhmm(value) is None:
        raise db.AppError(f"設定「{key}」要填 24 小時制的 HH:MM，例如 07:30。", code="INVALID_SETTING")
    return value


def parse_hhmm(value: str) -> tuple[int, int] | None:
    """24 小時制的 HH:MM → (時, 分)；格式不對（或 25:00、07:60）回 None。設定頁的驗證和排程讀設定共用。"""
    match = _TIME_RE.match(value)
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        return None
    return int(match.group(1)), int(match.group(2))


def get(key: str, conn: sqlite3.Connection | None = None) -> str:
    """讀設定值；沒存過就回預設值，未知的 key 丟 AppError。"""
    _check_key(key)
    if conn is not None:
        return _read(conn, key)
    with db.reading() as reader:
        return _read(reader, key)


def _read(conn: sqlite3.Connection, key: str) -> str:
    row = db.one(conn, "SELECT value FROM settings WHERE key = ?", (key,))
    return row["value"] if row else DEFAULTS[key][0]


def ids(key: str, conn: sqlite3.Connection | None = None) -> list[str]:
    """把「U1, U2，U3」這類設定值切成 ID 清單（逗號、全形逗號、空白都可以）。"""
    return [part for part in _ID_SPLIT.split(get(key, conn)) if part]


def list_all() -> list[dict[str, str]]:
    with db.reading() as conn:
        stored = {row["key"]: row["value"] for row in db.rows(conn, "SELECT key, value FROM settings")}
    return [
        {"key": key, "value": stored.get(key, default), "description": description}
        for key, (default, description) in DEFAULTS.items()
    ]


def set_many(values: dict[str, str], actor: str) -> list[dict[str, str]]:
    """一次寫入多個設定：全部驗證通過才寫，任何一個不合格就整批不動。"""
    cleaned = {key: _validate(key, value) for key, value in values.items()}
    with db.transaction() as conn:
        changed = []
        now = clock.now_iso()
        for key, value in cleaned.items():
            if _read(conn, key) != value:
                changed.append(key)
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, value, now),
            )
        if changed:
            db.audit(conn, "settings_updated", actor, "、".join(changed))
    return list_all()
