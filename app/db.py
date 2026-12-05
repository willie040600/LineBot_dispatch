"""SQLite 存取：WAL 模式、完整交易、版本衝突錯誤與操作紀錄。"""
from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any

from . import clock

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "taisong.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS attachments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    filename    TEXT NOT NULL,
    mime        TEXT NOT NULL,
    data        BLOB NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no        TEXT NOT NULL,
    business_date   TEXT NOT NULL,
    seq             INTEGER NOT NULL,
    version         INTEGER NOT NULL DEFAULT 1,
    status          TEXT NOT NULL DEFAULT 'pending_verify' CHECK (status IN (
                        'pending_verify', 'ready_dispatch', 'dispatched_unacked',
                        'changed_notify', 'in_progress', 'completed', 'archived', 'cancelled')),
    customer        TEXT NOT NULL DEFAULT '',
    origin          TEXT NOT NULL DEFAULT '',
    destination     TEXT NOT NULL DEFAULT '',
    ship_date       TEXT,
    return_date     TEXT,
    date_text       TEXT NOT NULL DEFAULT '',
    fleet_type      TEXT NOT NULL DEFAULT '未指定',
    stated_weight   REAL,
    stated_pieces   REAL,
    pallet_text     TEXT NOT NULL DEFAULT '',
    note            TEXT NOT NULL DEFAULT '',
    internal_note   TEXT NOT NULL DEFAULT '',
    source          TEXT NOT NULL DEFAULT 'manual',
    source_text     TEXT NOT NULL DEFAULT '',
    attachment_id   INTEGER REFERENCES attachments(id),
    guardrails_json TEXT NOT NULL DEFAULT '[]',
    verified        INTEGER NOT NULL DEFAULT 0,
    verified_by     TEXT NOT NULL DEFAULT '',
    verified_at     TEXT,
    post_1630       INTEGER NOT NULL DEFAULT 0,
    post_1630_at    TEXT,
    -- 1 代表已派出的司機還沒被告知最新內容；只有「標記已通知」能清除。
    notify_pending  INTEGER NOT NULL DEFAULT 0,
    -- LINE 群組有人回覆這張單的訊息：只亮提示，不動狀態與版本（不會造成改單衝突）。
    line_reply_unread   INTEGER NOT NULL DEFAULT 0,
    last_line_reply_at  TEXT,
    -- 以下是併入 LINE 機器人後的欄位：取貨／送達時間、貨量原文、急單、缺漏欄位與訊息來源。
    pickup_time     TEXT NOT NULL DEFAULT '',
    delivery_date   TEXT,
    delivery_time   TEXT NOT NULL DEFAULT '',
    quantity_text   TEXT NOT NULL DEFAULT '',
    urgent          INTEGER NOT NULL DEFAULT 0,
    missing_fields  TEXT NOT NULL DEFAULT '',
    source_group_role   TEXT NOT NULL DEFAULT '',
    source_message_id   TEXT NOT NULL DEFAULT '',
    source_user_id      TEXT NOT NULL DEFAULT '',
    -- 這張單是誰建的：ai（機器人讀訊息）／excel（匯入）／manual（內勤手建）。
    created_by      TEXT NOT NULL DEFAULT 'manual',
    -- AI 第一次讀出來的內容；內勤改過之後拿來算 AI 讀單正確率。
    ai_original_json    TEXT NOT NULL DEFAULT '',
    -- 【異動】的比較基準 ai_last_read_json：AI 讀「原訊息」建單時的結果（跟 ai_original_json 一開始一樣），
    -- 之後的【異動】不更新它（ai_original_json 會跟著異動改，給正確率用，不能當基準）。空白代表沒有基準。
    ai_last_read_json   TEXT NOT NULL DEFAULT '',
    -- dispatched_unverified：派車時這張單還沒核對（黃燈警示）；red_dispatch_notified：紅燈單被派車的提醒已推播過一次。
    dispatched_unverified   INTEGER NOT NULL DEFAULT 0,
    red_dispatch_notified   INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    -- 單號每年會重複（#1201-001），所以唯一性以「日期＋流水號」為準。
    UNIQUE (business_date, seq)
);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS idx_orders_updated ON orders(updated_at);
CREATE INDEX IF NOT EXISTS idx_orders_source_msg ON orders(source_message_id);

CREATE TABLE IF NOT EXISTS order_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    line_no     INTEGER NOT NULL,
    name        TEXT NOT NULL DEFAULT '',
    quantity    REAL,
    unit        TEXT NOT NULL DEFAULT '',
    weight_kg   REAL,
    pallet_text TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_items_order ON order_items(order_id);

CREATE TABLE IF NOT EXISTS trips (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id            INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    seq                 INTEGER NOT NULL,
    version             INTEGER NOT NULL DEFAULT 1,
    leg_type            TEXT NOT NULL DEFAULT 'outbound'
                            CHECK (leg_type IN ('outbound', 'return')),
    truck_type          TEXT NOT NULL DEFAULT '',
    fleet_type          TEXT NOT NULL DEFAULT '未指定',
    executing_fleet     TEXT NOT NULL DEFAULT '',
    trip_date           TEXT,
    origin              TEXT NOT NULL DEFAULT '',
    destination         TEXT NOT NULL DEFAULT '',
    load_note           TEXT NOT NULL DEFAULT '',
    driver              TEXT NOT NULL DEFAULT '',
    standby_driver      TEXT NOT NULL DEFAULT '',
    previous_driver     TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
                            'pending', 'dispatched', 'acked', 'in_transit', 'completed')),
    dispatched_at       TEXT,
    acked_at            TEXT,
    handoff_status      TEXT NOT NULL DEFAULT 'none' CHECK (handoff_status IN (
                            'none', 'handoff_pending_cancel_ack', 'released')),
    handoff_reason      TEXT NOT NULL DEFAULT '',
    handoff_started_at  TEXT,
    cancel_ack_at       TEXT,
    cancel_ack_by       TEXT NOT NULL DEFAULT '',
    -- 派車來源：line（司機在群組回報接單）／board（內勤在看板派）。
    assigned_by         TEXT NOT NULL DEFAULT 'board',
    dispatch_message_id TEXT NOT NULL DEFAULT '',
    reassigned_via_line INTEGER NOT NULL DEFAULT 0,
    completed_at        TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE (order_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_trips_order ON trips(order_id);

CREATE TABLE IF NOT EXISTS snapshots (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    business_date   TEXT NOT NULL,
    seq             INTEGER NOT NULL,
    captured_at     TEXT NOT NULL,
    captured_by     TEXT NOT NULL,
    order_count     INTEGER NOT NULL,
    trip_count      INTEGER NOT NULL,
    payload_json    TEXT NOT NULL,
    UNIQUE (business_date, seq)
);

CREATE TABLE IF NOT EXISTS push_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER REFERENCES orders(id) ON DELETE SET NULL,
    order_no    TEXT NOT NULL,
    version     INTEGER NOT NULL,
    message     TEXT NOT NULL,
    dry_run     INTEGER NOT NULL,
    status      TEXT NOT NULL CHECK (status IN (
                    'preview', 'not_configured', 'sent', 'failed')),
    detail      TEXT NOT NULL DEFAULT '',
    actor       TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER,
    trip_id     INTEGER,
    action      TEXT NOT NULL,
    actor       TEXT NOT NULL,
    detail      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_order ON audit_logs(order_id);

-- LINE 群組：新群組一律先「忽略（僅紀錄）」，內勤設定角色後才會進收件匣。
CREATE TABLE IF NOT EXISTS line_groups (
    group_id    TEXT PRIMARY KEY,
    name        TEXT NOT NULL DEFAULT '',
    role        TEXT NOT NULL DEFAULT 'ignored'
                    CHECK (role IN ('ignored', '專車', '客戶', '大車', '小車', '華碩')),
    updated_at  TEXT NOT NULL
);

-- event_id 用 LINE 的 webhookEventId，重送的同一事件自然只會存一次。
CREATE TABLE IF NOT EXISTS line_events (
    event_id            TEXT PRIMARY KEY,
    group_id            TEXT NOT NULL DEFAULT '',
    user_id             TEXT NOT NULL DEFAULT '',
    message_id          TEXT NOT NULL DEFAULT '',
    quoted_message_id   TEXT NOT NULL DEFAULT '',
    msg_type            TEXT NOT NULL DEFAULT 'text',
    raw_text            TEXT NOT NULL DEFAULT '',
    attachment_id       INTEGER REFERENCES attachments(id),
    status              TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
                            'pending', 'converted', 'bound_order', 'reply_noted', 'ignored', 'auto')),
    linked_order_id     INTEGER REFERENCES orders(id) ON DELETE SET NULL,
    note                TEXT NOT NULL DEFAULT '',
    received_at         TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    -- 文字訊息裡 @ 到的人（LINE 的 mention）：JSON [{"user_id", "text"}]，沒有就是空字串。派車配對用 userId 對司機名單
    mentions_json       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_line_events_status ON line_events(status, received_at);
CREATE INDEX IF NOT EXISTS idx_line_events_order ON line_events(linked_order_id);

-- 哪一則 LINE 訊息屬於哪一張單：有人「回覆」這則訊息時，就知道是在講哪張單。
CREATE TABLE IF NOT EXISTS order_line_messages (
    message_id      TEXT PRIMARY KEY,
    order_id        INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    bound_reason    TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_order_line_messages_order ON order_line_messages(order_id);

CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- 司機名單：LINE 群組裡的人名、別名與 userId 對照，以及最近一次「空車」回報。
CREATE TABLE IF NOT EXISTS drivers (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL UNIQUE,
    aliases           TEXT NOT NULL DEFAULT '',
    line_user_id      TEXT NOT NULL DEFAULT '',
    fleet             TEXT NOT NULL DEFAULT '',
    area              TEXT NOT NULL DEFAULT '',
    last_empty_at     TEXT,
    last_report_text  TEXT NOT NULL DEFAULT '',
    active            INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

-- AI 工作佇列：同一個 LINE 事件、同一種工作只會排一次。
CREATE TABLE IF NOT EXISTS ai_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    type TEXT NOT NULL CHECK (type IN ('order','dispatch','change')),
    group_role TEXT NOT NULL DEFAULT '',
    message_id TEXT NOT NULL DEFAULT '',
    user_id TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    order_ids TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','running','done','error')),
    attempts INTEGER NOT NULL DEFAULT 0,
    result_note TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    UNIQUE(event_id, type)
);
CREATE INDEX IF NOT EXISTS idx_ai_jobs_status ON ai_jobs(status, id);

-- 機器人要發出的 LINE 訊息一律先記一筆（靜音、沒設定、過期略過也都留下紀錄）。
CREATE TABLE IF NOT EXISTS line_outbox (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    target      TEXT NOT NULL DEFAULT '',
    text        TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN (
                    'muted', 'sent', 'failed', 'stale_skipped', 'not_configured')),
    detail      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);

-- 內勤核對 AI 讀出的單或派車時，記下改了哪些欄位，用來算正確率。
CREATE TABLE IF NOT EXISTS ai_reviews (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL CHECK (kind IN ('order', 'dispatch')),
    order_id        INTEGER,
    trip_id         INTEGER,
    changed_fields  TEXT NOT NULL DEFAULT '',
    after_dispatch  INTEGER NOT NULL DEFAULT 0,
    actor           TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_summaries (
    date        TEXT PRIMARY KEY,
    total       INTEGER,
    big         INTEGER,
    small       INTEGER,
    unassigned  INTEGER,
    by_driver   TEXT,
    created_at  TEXT
);

-- 排程工作每天只跑一次：記下各工作最後一次執行的日期。
CREATE TABLE IF NOT EXISTS scheduler_runs (
    name           TEXT PRIMARY KEY,
    last_run_date  TEXT NOT NULL
);
"""


class AppError(Exception):
    """可預期的業務錯誤；main.py 會轉成 JSON，有 action 時由 transaction() 在復原後另外寫入操作紀錄。"""

    status_code = 400
    default_code = "bad_request"

    def __init__(
        self,
        message: str,
        *,
        code: str = "",
        order_id: int | None = None,
        trip_id: int | None = None,
        actor: str = "",
        action: str = "",
        audit_detail: str = "",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code or self.default_code
        self.order_id = order_id
        self.trip_id = trip_id
        self.actor = actor
        self.action = action
        self.audit_detail = audit_detail or message


class NotFoundError(AppError):
    status_code = 404
    default_code = "not_found"


class ForbiddenError(AppError):
    status_code = 403
    default_code = "forbidden"


class ConflictError(AppError):
    """HTTP 409：版本衝突，或目前狀態不允許這個動作。"""

    status_code = 409
    default_code = "conflict"


class BackupFailedError(AppError):
    status_code = 500
    default_code = "BACKUP_FAILED"


def db_path() -> Path:
    return Path(os.environ.get("TAISONG_DB_PATH") or DEFAULT_DB_PATH)


def connect() -> sqlite3.Connection:
    # isolation_level=None：交易起訖全部由 transaction() 明確控制。
    conn = sqlite3.connect(db_path(), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = FULL")
    return conn


def init_db() -> None:
    db_path().parent.mkdir(parents=True, exist_ok=True)
    conn = connect()
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
    finally:
        conn.close()
    _migrate()


def _migrate() -> None:
    """CREATE TABLE IF NOT EXISTS 不會替舊資料庫加欄位，需在此補上。"""
    with transaction() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(orders)")}
        if "notify_pending" not in columns:
            conn.execute("ALTER TABLE orders ADD COLUMN notify_pending INTEGER NOT NULL DEFAULT 0")
            conn.execute("UPDATE orders SET notify_pending = 1 WHERE status = 'changed_notify'")
        if "line_reply_unread" not in columns:
            conn.execute("ALTER TABLE orders ADD COLUMN line_reply_unread INTEGER NOT NULL DEFAULT 0")
        if "last_line_reply_at" not in columns:
            conn.execute("ALTER TABLE orders ADD COLUMN last_line_reply_at TEXT")
        if "ai_last_read_json" not in columns:  # 舊的單沒有更早的讀取結果，拿 AI 原值當基準（最接近的）
            conn.execute("ALTER TABLE orders ADD COLUMN ai_last_read_json TEXT NOT NULL DEFAULT ''")
            conn.execute("UPDATE orders SET ai_last_read_json = ai_original_json WHERE created_by = 'ai'")
        event_columns = {row["name"] for row in conn.execute("PRAGMA table_info(line_events)")}
        if "mentions_json" not in event_columns:
            conn.execute("ALTER TABLE line_events ADD COLUMN mentions_json TEXT NOT NULL DEFAULT ''")
        trip_columns = {row["name"] for row in conn.execute("PRAGMA table_info(trips)")}
        if "executing_fleet" not in trip_columns:
            conn.execute("ALTER TABLE trips ADD COLUMN executing_fleet TEXT NOT NULL DEFAULT ''")
            conn.execute("UPDATE trips SET executing_fleet = fleet_type WHERE fleet_type IN ('大車', '小車')")


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """一開始就取得寫入鎖，讀版本與寫入之間不會被別人插隊。"""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException as exc:
            conn.execute("ROLLBACK")
            if isinstance(exc, AppError) and exc.action:
                _audit_rejection(conn, exc)
            raise
        conn.execute("COMMIT")
    finally:
        conn.close()


def _audit_rejection(conn: sqlite3.Connection, exc: AppError) -> None:
    """業務資料已復原後，用獨立的短交易留下「拒絕操作」紀錄；寫入失敗不可蓋掉原本的錯誤。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        audit(conn, exc.action, exc.actor, exc.audit_detail, exc.order_id, exc.trip_id)
        conn.execute("COMMIT")
    except sqlite3.Error:
        logger.exception("無法寫入拒絕操作紀錄：%s", exc.action)
        if conn.in_transaction:
            conn.execute("ROLLBACK")


@contextmanager
def reading() -> Iterator[sqlite3.Connection]:
    """讀取用；同一個交易內看到的是同一份資料。"""
    conn = connect()
    try:
        conn.execute("BEGIN")
        yield conn
    finally:
        conn.close()


def rows(conn: sqlite3.Connection, sql: str, args: Any = ()) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql, args).fetchall()]


def one(conn: sqlite3.Connection, sql: str, args: Any = ()) -> dict[str, Any] | None:
    row = conn.execute(sql, args).fetchone()
    return dict(row) if row else None


def insert(conn: sqlite3.Connection, table: str, values: dict[str, Any]) -> int:
    # table 與欄位名稱一律來自程式內的固定字串，不接受使用者輸入。
    columns = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    cursor = conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(values.values())
    )
    return int(cursor.lastrowid or 0)


def update(conn: sqlite3.Connection, table: str, row_id: int, values: dict[str, Any]) -> None:
    assignments = ", ".join(f"{column} = ?" for column in values)
    conn.execute(f"UPDATE {table} SET {assignments} WHERE id = ?", (*values.values(), row_id))


def audit(
    conn: sqlite3.Connection,
    action: str,
    actor: str,
    detail: str = "",
    order_id: int | None = None,
    trip_id: int | None = None,
) -> None:
    insert(conn, "audit_logs", {
        "order_id": order_id,
        "trip_id": trip_id,
        "action": action,
        "actor": actor or "系統",
        "detail": detail,
        "created_at": clock.now_iso(),
    })


DAILY_BACKUP_KEEP = 30  # 每日備份只留最新幾份


def backups_dir() -> Path:
    return db_path().parent / "backups"


def _backup_to(target: Path) -> Path:
    """用 SQLite 備份功能另存一份（WAL 模式下直接複製檔案可能不完整）。
    先寫到 `.partial` 暫存檔、寫完才改名：備份到一半當機，不會留下一個看起來完整、其實是壞的 .db。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    partial.unlink(missing_ok=True)
    source, destination = connect(), sqlite3.connect(partial)
    try:
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()
    except BaseException:
        partial.unlink(missing_ok=True)  # 寫到一半的不留（關閉之後才刪得掉）
        raise
    os.replace(partial, target)
    return target


def backup() -> Path:
    """重設資料前的備份（`before_reset_….db`）。"""
    return _backup_to(backups_dir() / f"before_reset_{clock._system_now():%Y%m%d_%H%M%S_%f}.db")


def daily_backup(day: date) -> Path:
    """每日備份 `daily_YYYYMMDD.db`（同一天再跑就蓋掉），只留最新 `DAILY_BACKUP_KEEP` 份；`before_reset_` 的不動。"""
    target = _backup_to(backups_dir() / f"daily_{day:%Y%m%d}.db")
    for old in sorted(backups_dir().glob("daily_*.db"), reverse=True)[DAILY_BACKUP_KEEP:]:
        old.unlink(missing_ok=True)
    return target
