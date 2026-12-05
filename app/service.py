"""台崧內網派車看板核心業務邏輯（樂觀鎖、多車拆分、兩階段換車、16:30 快照、匯出）。"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from . import ai_stats, clock, db, guardrails, line_format, line_ingest, settings
from . import textutil as tu


class VersionConflictError(db.ConflictError):
    """HTTP 409 樂觀鎖版本衝突：附帶資料庫最新完整資料供前端比對保留輸入。"""

    def __init__(self, message: str, latest: dict[str, Any] | None = None, **kwargs: Any) -> None:
        super().__init__(message, code="VERSION_CONFLICT", **kwargs)
        self.latest = latest


# cancelled：LINE 上取消的單（看板原本沒有取消狀態）；跟結案一樣，看板不能再改它。
CLOSED_STATUSES = ("completed", "archived", "cancelled")
TRIP_STATUS_ORDER = ("pending", "dispatched", "acked", "in_transit", "completed")
# 司機手上已有派車指示、但尚未跑完的車次：內容一改就必須重新通知。
LIVE_TRIP_STATUSES = ("dispatched", "acked", "in_transit")
FLEETS = ("大車", "小車")


# ---------------------------------------------------------------- 讀取與組裝
def sync_token() -> dict[str, Any]:
    with db.reading() as conn:
        row = conn.execute("""SELECT
            (SELECT COALESCE(MAX(id), 0) FROM audit_logs) AS audit_id,
            (SELECT COALESCE(MAX(updated_at), '') FROM orders) AS order_updated,
            (SELECT COALESCE(MAX(rowid), 0) FROM line_events) AS line_max,
            (SELECT COUNT(*) FROM line_events WHERE status = 'pending') AS line_pending,
            (SELECT COALESCE(MAX(id), 0) FROM ai_jobs) AS job_max,
            (SELECT COALESCE(MAX(COALESCE(finished_at, started_at, created_at)), '') FROM ai_jobs) AS job_updated,
            (SELECT COUNT(*) FROM ai_jobs WHERE status = 'pending') AS job_pending,
            (SELECT COUNT(*) FROM ai_jobs WHERE status = 'running') AS job_running,
            (SELECT COUNT(*) FROM ai_jobs WHERE status = 'error') AS job_error""").fetchone()
        driver_rows = conn.execute(
            "SELECT id, name, aliases, line_user_id, fleet, area, active, last_empty_at, last_report_text, updated_at "
            "FROM drivers ORDER BY id").fetchall()
    token = f"{row['audit_id']}:{row['order_updated']}"
    if row["line_max"]:
        # 新 LINE 訊息進來或收件匣有變動時，看板 8 秒內就會重新整理。
        token += f":L{row['line_max']}-{row['line_pending']}"
    if row["job_max"]:
        # AI 工作排進來、開始、做完、失敗或按了重試（頂部的排隊數與錯誤數會變）。
        token += f":J{row['job_max']}-{row['job_pending']}.{row['job_running']}.{row['job_error']}-{row['job_updated']}"
    if driver_rows:
        # 司機名單或最後回報有變動（司機面板）。司機沒有版本號，同一秒內連改兩次時間戳不會變，所以整列內容一起算。
        digest = hashlib.sha1(repr([tuple(r) for r in driver_rows]).encode("utf-8"), usedforsecurity=False).hexdigest()[:10]
        token += f":D{digest}"
    return {"token": token, "now": clock.now_iso(), "pending_line_events": row["line_pending"]}


def get_attachment(attachment_id: int) -> dict[str, Any]:
    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM attachments WHERE id = ?", (attachment_id,))
    if not row:
        raise db.NotFoundError("找不到這張貨物照片")
    return row


def save_attachment(filename: str, mime: str, data: bytes) -> int:
    with db.transaction() as conn:
        return db.insert(conn, "attachments", {
            "filename": filename, "mime": mime, "data": data, "created_at": clock.now_iso(),
        })


def roster_preview(ship_date: str, fleet: str) -> dict[str, Any]:
    """每趟只計入實際執行車隊；未核對、換車中與未派車另列待辦。"""
    if not tu.parse_iso_date(ship_date) or fleet not in FLEETS:
        raise db.AppError("請選擇有效出車日與大車或小車車隊。")
    with db.reading() as conn:
        # 取消的單不進車隊名單（它的車次沒有「取消」狀態，只能靠母單狀態擋掉）
        rows = db.rows(conn, """SELECT * FROM orders o WHERE status NOT IN ('archived', 'cancelled')
            AND (ship_date = ? OR EXISTS (
                SELECT 1 FROM trips t WHERE t.order_id = o.id AND t.trip_date = ?))
            ORDER BY order_no, id""", (ship_date, ship_date))
        orders = [_hydrate_order(conn, row) for row in rows]

    execution, references, pending, returns = [], [], [], []
    for order in orders:
        related = False
        day_trips = [t for t in order["trips"] if t["trip_date"] == ship_date
                     or (not t["trip_date"] and order["ship_date"] == ship_date)]
        if not day_trips and not order["trips"] and order["fleet_type"] in (fleet, "未指定", "跨隊支援", ""):
            day_trips = [None]
        for trip in day_trips:
            t = trip or {}
            requested = order["fleet_type"] if order["fleet_type"] in FLEETS else t.get("fleet_type", "未指定")
            executing = t.get("executing_fleet", "")
            if fleet not in (requested, executing) and requested in FLEETS:
                continue
            if fleet not in (requested, executing) and executing in FLEETS:
                continue
            related = True
            reasons = []
            if not order["verified"] or order["status"] == "pending_verify" or order["unresolved_red_count"]:
                reasons.append("待核對")
                reasons.extend(g["title"] for g in guardrails.unresolved_reds(order["guardrails"]))
            if t.get("handoff_status") == "handoff_pending_cancel_ack":
                reasons.append("換車待原司機確認取消")
            if not trip or t.get("status") == "pending" or not t.get("driver"):
                reasons.append("待派車")
            if executing not in FLEETS:
                reasons.append("執行車隊待確認")
            if trip and not t.get("trip_date"):
                reasons.append("車次日期待確認")
            row = {
                "order_id": order["id"], "order_no": order["order_no"], "version": order["version"],
                "trip_id": t.get("id"), "seq": t.get("seq"), "driver": t.get("driver", ""),
                "trip_date": t.get("trip_date"), "leg_type": t.get("leg_type", "outbound"),
                "origin": t.get("origin") or order["origin"],
                "destination": t.get("destination") or order["destination"],
                "load_note": t.get("load_note", ""), "order_weight": line_format._weight_text(order),
                "cargo": order["pallet_text"] or (f"{tu.fmt_number(order['stated_pieces'])}件" if order["stated_pieces"] is not None else ""),
                "truck_type": t.get("truck_type") or "車型待定", "status": t.get("status", "pending"),
                "status_label": line_format.TRIP_STATUS_LABELS.get(t.get("status"), "待派車"),
                "requested_fleet": requested, "executing_fleet": executing,
                "support_other_fleet": requested in FLEETS and requested != executing,
                "reasons": reasons,
            }
            if reasons:
                pending.append(row)
            elif executing == fleet:
                execution.append(row)
            else:
                row["reference_label"] = f"由{executing}執行，勿重複派車"
                references.append(row)
        if related:
            future = [t for t in order["trips"] if t["leg_type"] == "return"
                      and tu.parse_iso_date(t["trip_date"]) and t["trip_date"] > ship_date]
            for t in future:
                returns.append({"order_no": order["order_no"], "version": order["version"],
                                "trip_id": t["id"], "trip_date": t["trip_date"],
                                "origin": t["origin"], "destination": t["destination"],
                                "executing_fleet": t["executing_fleet"],
                                "status_label": line_format.TRIP_STATUS_LABELS[t["status"]]})
            if not future and tu.parse_iso_date(order["return_date"]) and order["return_date"] > ship_date:
                returns.append({"order_no": order["order_no"], "version": order["version"],
                                "trip_id": None, "trip_date": order["return_date"],
                                "origin": order["destination"], "destination": order["origin"],
                                "executing_fleet": "", "status_label": "待安排回程"})
    drivers: dict[str, dict[str, Any]] = {}
    for row in execution:
        group = drivers.setdefault(_driver_key(row["driver"]), {"driver": row["driver"], "trips": []})
        group["trips"].append(row)
    result = {
        "ship_date": ship_date, "fleet": fleet, "roster_time": "17:12" if fleet == "大車" else "17:30",
        "execution_groups": list(drivers.values()), "support_references": references,
        "pending": pending, "future_returns": sorted(returns, key=lambda r: r["trip_date"]),
        "counts": {"execution_trips": len(execution), "drivers": len(drivers),
                   "support_references": len(references), "pending": len(pending), "future_returns": len(returns)},
    }
    result["roster_text"] = line_format.format_roster(result)
    return result


def _hydrate_order(conn: sqlite3.Connection, row: dict[str, Any], include_audit: bool = False) -> dict[str, Any]:
    order = dict(row)
    items = db.rows(
        conn, "SELECT * FROM order_items WHERE order_id = ? ORDER BY line_no, id", (order["id"],)
    )
    trips = db.rows(
        conn, "SELECT * FROM trips WHERE order_id = ? ORDER BY seq, id", (order["id"],)
    )
    try:
        findings = json.loads(order.get("guardrails_json") or "[]")
    except json.JSONDecodeError:
        findings = []

    order["items"] = items
    order["trips"] = trips
    order["guardrails"] = findings
    order["post_1630"] = bool(order.get("post_1630"))
    order["verified"] = bool(order.get("verified"))
    order["notify_pending"] = bool(order.get("notify_pending"))
    order["line_reply_unread"] = int(order.get("line_reply_unread") or 0)
    order["last_line_reply_at"] = order.get("last_line_reply_at")
    order["computed_weight"] = guardrails.computed_weight(items)
    order["unresolved_red_count"] = len(guardrails.unresolved_reds(findings))
    order["yellow_count"] = sum(1 for f in findings if f.get("level") == "yellow")
    order["has_return"] = bool(order.get("return_date")) or any(
        t.get("leg_type") == "return" for t in trips
    )
    order["has_pending_handoff"] = any(
        t.get("handoff_status") == "handoff_pending_cancel_ack" for t in trips
    )
    order["all_trips_completed"] = bool(trips) and all(t.get("status") == "completed" for t in trips)
    order["status_label"] = line_format.STATUS_LABELS.get(order["status"], order["status"])
    order["tags"] = _order_tags(order, trips)
    order["line_text"] = line_format.format_line_message(order)
    if include_audit:
        order["audit_logs"] = db.rows(
            conn,
            "SELECT * FROM audit_logs WHERE order_id = ? ORDER BY id DESC LIMIT 60",
            (order["id"],),
        )
        order["line_replies"] = db.rows(
            conn,
            "SELECT event_id, msg_type, raw_text, status, note, received_at FROM line_events "
            "WHERE linked_order_id = ? ORDER BY received_at DESC, rowid DESC LIMIT 20",
            (order["id"],),
        )
    return order


REASSIGNED_TAG = "另派司機，請確認改派還是加車"


def _order_tags(order: dict[str, Any], trips: list[dict[str, Any]]) -> list[str]:
    """卡片上的提示標籤（順序固定）。「尚未核對」只看 dispatched_unverified 且沒核對：
    已核對、卻因為紅燈而被標上 dispatched_unverified 的單，不是尚未核對。"""
    tags = []
    if order.get("urgent"):
        tags.append("急單")
    if str(order.get("missing_fields") or "").strip():
        tags.append(f"缺資料：{order['missing_fields'].strip()}")
    if order.get("dispatched_unverified") and not order["verified"]:
        tags.append("尚未核對")
    # LINE 另一則訊息又派了另一位司機（`dispatch._record_driver` 新增一趟、原司機保留）：要人確認是改派還是加車。
    # 單已經結案（完成、封存或取消），就沒有要確認的事了
    if order["status"] not in CLOSED_STATUSES and any(t.get("reassigned_via_line") for t in trips):
        tags.append(REASSIGNED_TAG)
    if order.get("created_by") == "ai":
        tags.append("AI 建單")
    return tags


def get_order_by_id(order_id: int, include_audit: bool = True) -> dict[str, Any]:
    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        if not row:
            raise db.NotFoundError(f"找不到訂單 #{order_id}")
        return _hydrate_order(conn, row, include_audit=include_audit)


def list_orders(
    *,
    q: str = "",
    status: str = "",
    fleet_type: str = "",
    post_1630: bool | None = None,
    has_return: bool | None = None,
    include_archived: bool = False,
    include_cancelled: bool = True,
) -> list[dict[str, Any]]:
    """`include_cancelled` 預設 True；看板清單（GET /api/orders）預設不列已取消的單，只有 `status=cancelled` 才列，
    匯出與健康檢查的計數也明確傳 False。"""
    with db.reading() as conn:
        rows = db.rows(conn, "SELECT * FROM orders ORDER BY id DESC")
        orders = [_hydrate_order(conn, r, include_audit=False) for r in rows]

    result = []
    q_low = q.strip().lower()
    for o in orders:
        if not include_archived and o["status"] == "archived":
            continue
        if not include_cancelled and o["status"] == "cancelled":
            continue
        if status and o["status"] != status:
            continue
        if fleet_type and fleet_type != "全部":
            trip_fleets = {t.get("fleet_type") for t in o["trips"]}
            if o.get("fleet_type") != fleet_type and fleet_type not in trip_fleets:
                continue
        if post_1630 is True and not o["post_1630"]:
            continue
        if has_return is True and not o["has_return"]:
            continue
        if q_low:
            haystack = " ".join([
                o.get("order_no", ""),
                o.get("customer", ""),
                o.get("origin", ""),
                o.get("destination", ""),
                o.get("note", ""),
                " ".join(t.get("driver", "") for t in o["trips"]),
                " ".join(t.get("standby_driver", "") for t in o["trips"]),
            ]).lower()
            if q_low not in haystack:
                continue
        result.append(o)
    return result


# ---------------------------------------------------------------- 輔助函式
def _clean_date(value: Any) -> str | None:
    """空白視為未填；有填但格式錯誤的值照實保留，交給護欄亮紅燈。"""
    return str(value or "").strip() or None


def _driver_key(name: Any) -> str:
    """比對司機姓名用：忽略全形半形、空白與大小寫，避免多打一個空格就繞過換車鎖定。"""
    return "".join(tu.norm(name).split()).casefold()


def _post_1630_fields(conn: sqlite3.Connection, now_str: str) -> dict[str, Any]:
    """「今天」已拍過收單快照時，回傳 16:30 後異動標記（與訂單是哪天建立的無關）。"""
    today = clock.today().isoformat()
    if db.one(conn, "SELECT id FROM snapshots WHERE business_date = ? LIMIT 1", (today,)):
        return {"post_1630": 1, "post_1630_at": now_str}
    return {}


def _check_version(
    conn: sqlite3.Connection,
    order: dict[str, Any],
    expected_version: Any,
    actor: str,
    trip_id: int | None = None,
) -> None:
    """樂觀鎖一律比對母單版本：任何改單或車次操作都會讓它加一。"""
    if expected_version is None or int(expected_version) == int(order["version"]):
        return
    raise VersionConflictError(
        f"版本衝突：其他人已先更新為 v{order['version']}（您操作的是 v{expected_version}）。"
        "系統已保留您的輸入，請先檢視最新版再決定。",
        latest=_hydrate_order(conn, order, include_audit=True),
        order_id=order["id"],
        trip_id=trip_id,
        actor=actor,
        action="optimistic_lock_conflict",
        audit_detail=f"嘗試以舊版 v{expected_version} 操作新版 v{order['version']}，已遭系統攔截",
    )


def _assert_open(order: dict[str, Any], actor: str, trip_id: int | None = None) -> None:
    if order["status"] in CLOSED_STATUSES:
        raise db.ConflictError(
            f"母單 {order['order_no']} 已結案、封存或取消，不可再新增或變更內容與車次。",
            code="ORDER_CLOSED",
            order_id=order["id"],
            trip_id=trip_id,
            actor=actor,
            action="closed_order_blocked",
        )


def _load_trip_for_change(
    conn: sqlite3.Connection, trip_id: int, expected_version: Any, actor: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """所有車次異動的共同入口：讀取車次與母單，並檢查版本與是否已結案。"""
    trip = db.one(conn, "SELECT * FROM trips WHERE id = ?", (trip_id,))
    if not trip:
        raise db.NotFoundError(f"找不到車次 #{trip_id}")
    order = db.one(conn, "SELECT * FROM orders WHERE id = ?", (trip["order_id"],))
    assert order is not None
    _check_version(conn, order, expected_version, actor, trip_id)
    _assert_open(order, actor, trip_id)
    return trip, order


def _validate_trip_transition(
    old_status: str, new_status: str, driver: str, order_id: int, trip_id: int | None = None
) -> None:
    """車次狀態只能往前推進，而且離開「待派車」前一定要有司機。"""
    if new_status not in TRIP_STATUS_ORDER:
        raise db.AppError(f"不合法的車次狀態：{new_status}")
    if new_status != "pending" and not driver:
        raise db.ConflictError(
            "請先指派司機才能變更出車狀態。",
            code="DRIVER_REQUIRED", order_id=order_id, trip_id=trip_id,
        )
    if TRIP_STATUS_ORDER.index(new_status) < TRIP_STATUS_ORDER.index(old_status):
        raise db.ConflictError(
            f"車次狀態不可由「{line_format.TRIP_STATUS_LABELS[old_status]}」"
            f"退回「{line_format.TRIP_STATUS_LABELS[new_status]}」。",
            code="INVALID_TRANSITION", order_id=order_id, trip_id=trip_id,
        )


def _assert_order_verified(
    order: dict[str, Any],
    findings: list[dict[str, Any]],
    actor: str,
    trip_id: int | None = None,
) -> None:
    reds = guardrails.unresolved_reds(findings)
    if not reds and order["verified"]:
        return
    reason = (
        f"母單仍有未解除紅燈（{'、'.join(f['title'] for f in reds)}）" if reds else "母單尚未人工核對"
    )
    raise db.ConflictError(
        f"{reason}，請先修正並完成人工核對。",
        code="ORDER_NOT_VERIFIED",
        order_id=order["id"],
        trip_id=trip_id,
        actor=actor,
        action="dispatch_blocked",
    )


def _assert_dispatch_ready(
    conn: sqlite3.Connection, order_id: int, trip_id: int, actor: str
) -> None:
    """指派司機或推進車次前的唯一放行檢查。

    在同一個交易內「寫入後」呼叫，檢查的是即將存檔的內容；不合格就整筆復原。
    """
    findings = _recompute_guardrails(conn, order_id, preserve_resolved=True)
    order = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
    trip = db.one(conn, "SELECT * FROM trips WHERE id = ?", (trip_id,))
    assert order is not None and trip is not None
    _assert_order_verified(order, findings, actor, trip_id)
    if not trip["trip_date"]:
        raise db.ConflictError(
            "此車次尚未填寫日期，不可派車。",
            code="TRIP_DATE_REQUIRED",
            order_id=order_id,
            trip_id=trip_id,
            actor=actor,
            action="dispatch_blocked",
        )


def _assert_not_locked_standby(
    conn: sqlite3.Connection,
    order_id: int,
    driver: str,
    actor: str,
    trip_id: int | None = None,
) -> None:
    """司機若是同一母單其他車次的待命接手者，原司機確認取消前不可派到任何車次。"""
    if not driver:
        return
    pending = db.rows(
        conn,
        "SELECT * FROM trips WHERE order_id = ? AND handoff_status = 'handoff_pending_cancel_ack'",
        (order_id,),
    )
    for other in pending:
        if other["id"] != trip_id and _driver_key(other["standby_driver"]) == _driver_key(driver):
            raise db.ConflictError(
                f"禁止放行！「{driver}」是車次 #{other['seq']} 的待命司機，"
                f"原司機「{other['driver']}」尚未確認取消前，不可派到同一母單的其他車次。",
                code="CANCEL_ACK_REQUIRED",
                order_id=order_id,
                trip_id=trip_id,
                actor=actor,
                action="handoff_release_blocked",
            )


def _reack_fields(trip: dict[str, Any]) -> dict[str, Any]:
    """派車內容變更後，司機先前的「收到」不再算數；運送中的車維持原狀態。"""
    if trip["status"] not in LIVE_TRIP_STATUSES:
        return {}
    fields: dict[str, Any] = {"acked_at": None}
    if trip["status"] == "acked":
        fields["status"] = "dispatched"
    return fields


def _reconcile_trips(
    conn: sqlite3.Connection,
    old_order: dict[str, Any],
    changes: dict[str, Any],
    now_str: str,
) -> list[int]:
    """母單改期或改路線時，同步仍沿用舊值（或空白）的未完成車次；個別指定的值不動。"""
    field_maps = {
        "outbound": {"trip_date": "ship_date", "origin": "origin", "destination": "destination"},
        "return": {"trip_date": "return_date", "origin": "destination", "destination": "origin"},
    }
    changed_seqs = []
    trips = db.rows(
        conn,
        "SELECT * FROM trips WHERE order_id = ? AND status != 'completed' ORDER BY seq",
        (old_order["id"],),
    )
    for trip in trips:
        updates = {
            trip_field: changes[order_field]
            for trip_field, order_field in field_maps[trip["leg_type"]].items()
            if order_field in changes
            and (not trip[trip_field] or trip[trip_field] == old_order[order_field])
        }
        if updates:
            db.update(conn, "trips", trip["id"], {
                **updates,
                **_reack_fields(trip),
                "version": int(trip["version"]) + 1,
                "updated_at": now_str,
            })
            changed_seqs.append(trip["seq"])
    return changed_seqs


def _next_order_seq(conn: sqlite3.Connection, business_date: str) -> tuple[int, str]:
    row = db.one(
        conn, "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM orders WHERE business_date = ?", (business_date,)
    )
    seq = int(row["max_seq"]) + 1 if row else 1
    mmdd = business_date[5:7] + business_date[8:10]
    return seq, f"#{mmdd}-{seq:03d}"


def _replace_items(conn: sqlite3.Connection, order_id: int, items: list[dict[str, Any]]) -> None:
    conn.execute("DELETE FROM order_items WHERE order_id = ?", (order_id,))
    for idx, item in enumerate(items, 1):
        db.insert(conn, "order_items", {
            "order_id": order_id,
            "line_no": idx,
            "name": str(item.get("name") or f"明細 {idx}").strip(),
            "quantity": tu.to_number(item.get("quantity")),
            "unit": str(item.get("unit") or "").strip(),
            "weight_kg": tu.to_number(item.get("weight_kg")),
            "pallet_text": str(item.get("pallet_text") or "").strip(),
            "note": str(item.get("note") or "").strip(),
        })


def _recompute_guardrails(
    conn: sqlite3.Connection,
    order_id: int,
    preserve_resolved: bool = False,
) -> list[dict[str, Any]]:
    row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
    assert row is not None
    items = db.rows(conn, "SELECT * FROM order_items WHERE order_id = ? ORDER BY line_no, id", (order_id,))
    trips = db.rows(conn, "SELECT * FROM trips WHERE order_id = ? ORDER BY seq, id", (order_id,))
    # 覆核只對「當時看到的那一則」有效；同代碼但內容不同的新紅燈必須重新核對。
    prior_resolved: dict[tuple[str, str], str] = {}
    if preserve_resolved:
        for f in json.loads(row.get("guardrails_json") or "[]"):
            if f.get("resolved"):
                prior_resolved[(f["code"], f["message"])] = f.get("resolution_note", "")

    payload = {**row, "items": items, "trips": trips}
    findings = guardrails.run(payload)
    for f in findings:
        key = (f["code"], f["message"])
        if key in prior_resolved and f.get("overridable", True):
            f["resolved"] = True
            f["resolution_note"] = prior_resolved[key]

    db.update(conn, "orders", order_id, {"guardrails_json": json.dumps(findings, ensure_ascii=False)})
    return findings


def _sync_order_status_from_trips(conn: sqlite3.Connection, order_id: int) -> None:
    row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
    if not row or row["status"] in CLOSED_STATUSES:
        return
    findings = json.loads(row.get("guardrails_json") or "[]")
    trips = db.rows(conn, "SELECT * FROM trips WHERE order_id = ? ORDER BY seq, id", (order_id,))
    statuses = [t["status"] for t in trips]
    # LINE 上已經派出去的單（dispatched_unverified）不能因為還沒核對就被退回待核對：
    # 司機已經拿到派車訊息，單要留在「已派」欄，行政之後再補核對。沒有任何車次派出去時旗標不算數。
    dispatched_before_verify = bool(row["dispatched_unverified"]) and any(s != "pending" for s in statuses)
    if (guardrails.unresolved_reds(findings) or not row["verified"]) and not dispatched_before_verify:
        db.update(conn, "orders", order_id, {"status": "pending_verify", "verified": 0})
        return

    pending_handoff = any(t["handoff_status"] == "handoff_pending_cancel_ack" for t in trips)
    if pending_handoff or row["notify_pending"]:
        # notify_pending 只有「標記已通知」能清除，車次狀態再怎麼變都不會蓋掉。
        new_status = "changed_notify"
    elif "dispatched" in statuses:
        new_status = "dispatched_unacked"
    elif not statuses or "pending" in statuses:
        # 尚有車次未派車（例如 26T 已出車但 17T 待派車）→ 母單維持待派車，絕不提前結案！
        new_status = "ready_dispatch"
    else:
        # 全部車次已完成仍保持 in_progress，待內勤點擊結案（或依需求顯式完成）
        new_status = "in_progress"
    db.update(conn, "orders", order_id, {"status": new_status})


# ---------------------------------------------------------------- 訂單 CRUD
def create_order(data: dict[str, Any], actor: str = "內勤調度員") -> dict[str, Any]:
    with db.transaction() as conn:
        order_id = create_order_in(conn, data, actor)
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert row is not None
        return _hydrate_order(conn, row, include_audit=True)


def create_order_in(conn: sqlite3.Connection, data: dict[str, Any], actor: str) -> int:
    """在呼叫端的交易裡建一張單，回傳 order_id（LINE 機器人一則訊息建好幾張單時共用同一個交易）。

    `auto_verify_if_clean`：沒有紅燈就直接核對放行到「待派車」；有紅燈照樣停在待核對。
    `auto_verify_actor`：真的自動放行時，核對人與建單紀錄改記這個名字（例如「自動放行」）。
    """
    now_str = clock.now_iso()
    bdate = str(data.get("business_date") or clock.today().isoformat())
    seq, order_no = _next_order_seq(conn, bdate)
    post_1630 = _post_1630_fields(conn, now_str)
    order_id = db.insert(conn, "orders", {
        "order_no": order_no,
        "business_date": bdate,
        "seq": seq,
        "version": 1,
        "status": "pending_verify",
        "customer": str(data.get("customer") or "").strip(),
        "origin": str(data.get("origin") or "").strip(),
        "destination": str(data.get("destination") or "").strip(),
        "ship_date": _clean_date(data.get("ship_date")),
        "return_date": _clean_date(data.get("return_date")),
        "date_text": str(data.get("date_text") or "").strip(),
        "fleet_type": str(data.get("fleet_type") or "未指定").strip() or "未指定",
        "stated_weight": tu.to_number(data.get("stated_weight")),
        "stated_pieces": tu.to_number(data.get("stated_pieces")),
        "pallet_text": str(data.get("pallet_text") or "").strip(),
        "note": str(data.get("note") or "").strip(),
        "internal_note": str(data.get("internal_note") or "").strip(),
        "source": str(data.get("source") or "manual").strip(),
        "source_text": str(data.get("source_text") or ""),
        "attachment_id": data.get("attachment_id"),
        # 併入 LINE 機器人後的欄位（手動建單沒帶就是空白）
        "pickup_time": str(data.get("pickup_time") or "").strip(),
        "delivery_date": _clean_date(data.get("delivery_date")),
        "delivery_time": str(data.get("delivery_time") or "").strip(),
        "quantity_text": str(data.get("quantity_text") or "").strip(),
        "urgent": 1 if data.get("urgent") else 0,
        "missing_fields": str(data.get("missing_fields") or "").strip(),
        "source_group_role": str(data.get("source_group_role") or "").strip(),
        "source_message_id": str(data.get("source_message_id") or "").strip(),
        "source_user_id": str(data.get("source_user_id") or "").strip(),
        "created_by": str(data.get("created_by") or "manual").strip() or "manual",
        "ai_original_json": str(data.get("ai_original_json") or ""),
        "ai_last_read_json": str(data.get("ai_original_json") or ""),  # 【異動】的比較基準，異動不更新
        "guardrails_json": "[]",
        "verified": 0,
        "verified_by": "",
        "verified_at": None,
        **post_1630,
        "created_at": now_str,
        "updated_at": now_str,
    })
    if items := data.get("items"):
        _replace_items(conn, order_id, items)

    findings = _recompute_guardrails(conn, order_id)
    detail = f"建立訂單 {order_no} v1（來源：{data.get('source') or 'manual'}）"
    if post_1630:
        detail += "［16:30 快照後新增］"
    db.audit(conn, "order_created", actor, detail, order_id=order_id)  # 建單的人照實記（例如 LINE 機器人）
    if data.get("auto_verify_if_clean") and not guardrails.unresolved_reds(findings):
        verifier = str(data.get("auto_verify_actor") or actor)
        db.update(conn, "orders", order_id, {
            "status": "ready_dispatch",
            "verified": 1,
            "verified_by": verifier,
            "verified_at": now_str,
        })
        db.audit(conn, "order_verified", verifier, "沒有紅燈，自動放行到待派車（核對模式：自動放行）", order_id=order_id)
    if line_event_id := str(data.get("line_event_id") or "").strip():
        # 與建單同一個交易：訊息已被別人轉過單就整筆復原，不會重複建單。
        line_ingest.mark_converted_in(conn, line_event_id, order_id, actor)
    return order_id


def update_order(order_id: int, data: dict[str, Any], actor: str = "內勤調度員") -> dict[str, Any]:
    expected_version = data.get("version")
    if expected_version is None:
        raise db.AppError("更新訂單必須帶入目前版本號 (version)")

    with db.transaction() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        if not row:
            raise db.NotFoundError(f"找不到訂單 #{order_id}")

        _check_version(conn, row, expected_version, actor)
        _assert_open(row, actor)
        update_order_in(conn, order_id, data, actor)
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


# missing_fields 只有機器人寫（看板的 PATCH 不收這個欄位）；跟內部備註一樣，單改它不算實質異動、不用通知司機。
_EDITABLE_FIELDS = (
    "customer", "origin", "destination", "ship_date", "return_date",
    "date_text", "fleet_type", "stated_weight", "stated_pieces",
    "pallet_text", "note", "internal_note",
    "pickup_time", "delivery_date", "delivery_time", "quantity_text", "urgent",
    "missing_fields",
)


def _field_updates(row: dict[str, Any], data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """`data` 裡真的跟 `row` 不一樣的欄位（已清理成存進資料庫的樣子）→ (要更新的欄位, 是不是實質異動)。"""
    updates: dict[str, Any] = {}
    material_changed = False
    for field in _EDITABLE_FIELDS:
        if field in data:
            val = data[field]
            if field in ("stated_weight", "stated_pieces"):
                val = tu.to_number(val)
            elif field in ("ship_date", "return_date", "delivery_date"):
                val = _clean_date(val)
            elif field == "urgent":
                val = 1 if val else 0
            else:
                val = str(val or "").strip()
            if val != row.get(field):
                updates[field] = val
                if field not in ("internal_note", "missing_fields"):
                    material_changed = True
    return updates, material_changed


def order_field_changes(row: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """`update_order_in(data)` 會真的改到的欄位（沒有就是空 dict）。呼叫端用它判斷「這次異動其實沒有變動」，
    沒變動就不要呼叫 `update_order_in`（它不管有沒有變動都會升版、記一筆「更新為 vN」）。"""
    return _field_updates(row, data)[0]


def update_order_in(conn: sqlite3.Connection, order_id: int, data: dict[str, Any], actor: str) -> None:
    """在呼叫端的交易裡改一張單：欄位清理、車次同步、護欄重算、狀態同步、audit、版本 +1。

    **不檢查版本、也不檢查是否已結案**：那兩道檢查是擋「人在看板上的操作」，由 `update_order` 在呼叫這裡之前做。
    LINE 機器人（【異動】）用這裡直接寫：LINE 上已經發生的事一律記錄，一律以交易裡讀到的最新資料為準
    （`data` 的 `version` 不看）。找不到這張單丟 NotFoundError。
    """
    now_str = clock.now_iso()
    row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
    if not row:
        raise db.NotFoundError(f"找不到訂單 #{order_id}")

    updates, material_changed = _field_updates(row, data)

    if "items" in data and data["items"] is not None:
        _replace_items(conn, order_id, data["items"])
        material_changed = True

    new_version = int(row["version"]) + 1
    note_parts = [f"更新為 v{new_version}"]
    if material_changed:
        # 以車次實際狀態判斷要不要通知，不看母單狀態：
        # 拆車時只要還有一台待派，母單就會停在「待派車」，但另一台司機可能早已出車。
        live_trip = db.one(
            conn,
            "SELECT id FROM trips WHERE order_id = ? "
            "AND status IN ('dispatched', 'acked', 'in_transit') LIMIT 1",
            (order_id,),
        )
        if reconciled := _reconcile_trips(conn, row, updates, now_str):
            note_parts.append(f"（同步車次 {'、'.join(f'#{seq}' for seq in reconciled)}）")
        if live_trip:
            updates["notify_pending"] = 1
        if post_1630 := _post_1630_fields(conn, now_str):
            updates.update(post_1630)
            note_parts.append("［16:30 後異動］")
    updates["version"] = new_version
    updates["updated_at"] = now_str

    db.update(conn, "orders", order_id, updates)
    _recompute_guardrails(conn, order_id, preserve_resolved=False)
    _sync_order_status_from_trips(conn, order_id)

    db.audit(conn, "order_updated", actor, " ".join(note_parts), order_id=order_id)


def withdraw_auto_release_in(conn: sqlite3.Connection, order_id: int, auto_actor: str, actor: str, reason: str) -> bool:
    """自動放行（核對人是 `auto_actor`）、還沒有真人核對過的單，被機器人改出需要人看的內容：撤回放行，回待核對。

    人工核對過的單（核對人是真人）、已結案或已取消的單不動，回 False。
    已經有車次派出去的單不能被退回待核對（司機已經拿到派車訊息）：改標 `dispatched_unverified`，
    留在已派欄、卡片顯示「尚未核對」，規則同 `_sync_order_status_from_trips`。在呼叫端的交易裡做。
    """
    row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
    if not row or row["status"] in CLOSED_STATUSES or not row["verified"] or row["verified_by"] != auto_actor:
        return False
    changes: dict[str, Any] = {"verified": 0, "verified_by": "", "verified_at": None}
    if db.one(conn, "SELECT id FROM trips WHERE order_id = ? AND status != 'pending' LIMIT 1", (order_id,)):
        changes["dispatched_unverified"] = 1
    db.update(conn, "orders", order_id, changes)
    _sync_order_status_from_trips(conn, order_id)
    db.audit(conn, "order_unverified", actor, reason, order_id=order_id)
    return True


def verify_order(
    order_id: int,
    expected_version: int,
    resolution_note: str = "",
    actor: str = "內勤調度員",
) -> dict[str, Any]:
    now_str = clock.now_iso()
    with db.transaction() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        if not row:
            raise db.NotFoundError(f"找不到訂單 #{order_id}")
        _check_version(conn, row, expected_version, actor)
        _assert_open(row, actor)

        findings = _recompute_guardrails(conn, order_id, preserve_resolved=False)
        reds = guardrails.unresolved_reds(findings)
        non_overridable = [f for f in reds if not f.get("overridable", True)]
        if non_overridable:
            titles = "、".join(f["title"] for f in non_overridable)
            raise db.ConflictError(
                f"尚有不可跳過的必要項目未修正（{titles}），請先編輯訂單補齊再核對。",
                code="NON_OVERRIDABLE_RED",
                order_id=order_id,
                actor=actor,
            )
        if reds and not resolution_note.strip():
            raise db.ConflictError(
                "此單仍有紅燈警示，若確認照現況放行請填寫「人工覆核說明」（例如：已電聯客戶確認以明細 4,029 kg 為準）。",
                code="RESOLUTION_NOTE_REQUIRED",
                order_id=order_id,
                actor=actor,
            )

        for f in findings:
            if f["level"] == "red":
                f["resolved"] = True
                f["resolution_note"] = resolution_note.strip()

        # AI 建的單第一次人工核對：比對 AI 原值記正確率。要用核對前的 row（dispatched_unverified 下面就清掉了）。
        ai_stats.record_order_review(conn, row, actor)
        new_version = int(row["version"]) + 1
        db.update(conn, "orders", order_id, {
            "version": new_version,
            "guardrails_json": json.dumps(findings, ensure_ascii=False),
            "verified": 1,
            "verified_by": actor,
            "verified_at": now_str,
            "dispatched_unverified": 0,  # 派車時沒核對的黃燈，核對完就清掉
            "status": "ready_dispatch",
            "updated_at": now_str,
        })
        _sync_order_status_from_trips(conn, order_id)
        detail = f"完成人工核對（v{new_version}）" + (f"｜覆核說明：{resolution_note.strip()}" if resolution_note.strip() else "")
        db.audit(conn, "order_verified", actor, detail, order_id=order_id)
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


def mark_change_notified(
    order_id: int, actor: str = "內勤調度員", version: int | None = None
) -> dict[str, Any]:
    """內勤確認已將最新版 LINE 通知客戶／司機，將異動待通知回到對應派車狀態。"""
    now_str = clock.now_iso()
    with db.transaction() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        if not row:
            raise db.NotFoundError(f"找不到訂單 #{order_id}")
        _check_version(conn, row, version, actor)
        _assert_open(row, actor)
        findings = _recompute_guardrails(conn, order_id, preserve_resolved=True)
        _assert_order_verified(row, findings, actor)
        trips = db.rows(conn, "SELECT * FROM trips WHERE order_id = ?", (order_id,))
        if any(t["handoff_status"] == "handoff_pending_cancel_ack" for t in trips):
            raise db.ConflictError(
                "尚有車次在等待原司機確認取消，完成兩階段換車交接後才能解除異動待通知。",
                code="PENDING_HANDOFF",
                order_id=order_id,
                actor=actor,
            )
        db.update(conn, "orders", order_id, {
            "version": int(row["version"]) + 1,
            "notify_pending": 0,
            "updated_at": now_str,
        })
        _sync_order_status_from_trips(conn, order_id)
        db.audit(
            conn, "change_notified", actor,
            f"已確認通知 v{row['version']} 異動資訊", order_id=order_id,
        )
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


def complete_order(order_id: int, expected_version: int, actor: str = "內勤調度員") -> dict[str, Any]:
    """結案母單：嚴格檢查「無未解紅燈」「至少一趟車且全部完成」「無待取消換車」。"""
    now_str = clock.now_iso()
    with db.transaction() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        if not row:
            raise db.NotFoundError(f"找不到訂單 #{order_id}")
        _check_version(conn, row, expected_version, actor)
        _assert_open(row, actor)
        # 不信任先前存下的檢核結果，結案前以目前資料重新檢核。
        findings = _recompute_guardrails(conn, order_id, preserve_resolved=True)
        if reds := guardrails.unresolved_reds(findings):
            titles = "、".join(f["title"] for f in reds)
            raise db.ConflictError(
                f"仍有未解除的紅燈警示（{titles}），不可結案。", code="UNRESOLVED_RED", order_id=order_id
            )
        _assert_order_verified(row, findings, actor)
        trips = db.rows(conn, "SELECT * FROM trips WHERE order_id = ?", (order_id,))
        if not trips:
            raise db.ConflictError("尚未安排任何車次，不可結案。", code="NO_TRIPS", order_id=order_id)
        if any(t["handoff_status"] == "handoff_pending_cancel_ack" for t in trips):
            raise db.ConflictError("尚有換車交接未完成，不可結案。", code="PENDING_HANDOFF", order_id=order_id)
        incomplete = [t for t in trips if t["status"] != "completed"]
        if incomplete:
            raise db.ConflictError(
                f"母單不早關：仍有 {len(incomplete)} 趟車次尚未完成（全數車次皆完成後才可結案）。",
                code="INCOMPLETE_TRIPS",
                order_id=order_id,
                actor=actor,
            )
        if any(not t["driver"] for t in trips):
            raise db.ConflictError("有車次沒有司機紀錄，不可結案。", code="DRIVER_REQUIRED", order_id=order_id)
        if row["notify_pending"]:
            raise db.ConflictError(
                "尚有異動未標記通知，請先完成通知再結案。", code="PENDING_NOTIFICATION", order_id=order_id
            )
        new_version = int(row["version"]) + 1
        db.update(conn, "orders", order_id, {
            "version": new_version,
            "status": "completed",
            "updated_at": now_str,
        })
        db.audit(conn, "order_completed", actor, f"全部 {len(trips)} 趟車次完成，母單結案", order_id=order_id)
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


# ---------------------------------------------------------------- 多車拆分與兩階段換車
def add_trip(order_id: int, data: dict[str, Any], actor: str = "內勤調度員") -> dict[str, Any]:
    now_str = clock.now_iso()
    with db.transaction() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        if not row:
            raise db.NotFoundError(f"找不到訂單 #{order_id}")
        _check_version(conn, row, data.get("version"), actor)
        _assert_open(row, actor)
        seq_row = db.one(conn, "SELECT COALESCE(MAX(seq), 0) AS m FROM trips WHERE order_id = ?", (order_id,))
        seq = int(seq_row["m"]) + 1 if seq_row else 1

        leg_type = "return" if data.get("leg_type") == "return" else "outbound"
        driver = str(data.get("driver") or "").strip()
        status = str(data.get("status") or ("dispatched" if driver else "pending")).strip()
        _validate_trip_transition("pending", status, driver, order_id)
        _assert_not_locked_standby(conn, order_id, driver, actor)
        default_date = row["return_date"] if leg_type == "return" else row["ship_date"]
        trip_date = _clean_date(data.get("trip_date")) or default_date
        fleet_type = str(data.get("fleet_type") or row.get("fleet_type") or "大車").strip()
        executing_fleet = str(data.get("executing_fleet") if data.get("executing_fleet") is not None
                              else fleet_type if fleet_type in FLEETS else "").strip()
        if executing_fleet not in (*FLEETS, ""):
            raise db.AppError("執行車隊請選擇大車或小車。")

        trip_id = db.insert(conn, "trips", {
            "order_id": order_id,
            "seq": seq,
            "version": 1,
            "leg_type": leg_type,
            "truck_type": str(data.get("truck_type") or "26T 大車").strip(),
            "fleet_type": fleet_type,
            "executing_fleet": executing_fleet,
            "trip_date": trip_date,
            "origin": str(data.get("origin") or (row["destination"] if leg_type == "return" else row["origin"])).strip(),
            "destination": str(data.get("destination") or (row["origin"] if leg_type == "return" else row["destination"])).strip(),
            "load_note": str(data.get("load_note") or "").strip(),
            "driver": driver,
            "standby_driver": "",
            "previous_driver": "",
            "status": status,
            "dispatched_at": now_str if status != "pending" else None,
            "acked_at": now_str if status in ("acked", "in_transit", "completed") else None,
            "handoff_status": "none",
            "handoff_reason": "",
            "handoff_started_at": None,
            "cancel_ack_at": None,
            "cancel_ack_by": "",
            "created_at": now_str,
            "updated_at": now_str,
        })

        order_updates: dict[str, Any] = {
            "version": int(row["version"]) + 1,
            "updated_at": now_str,
            **_post_1630_fields(conn, now_str),
        }
        if leg_type == "return" and trip_date and not row.get("return_date"):
            order_updates["return_date"] = trip_date
        db.update(conn, "orders", order_id, order_updates)

        if driver:
            _assert_dispatch_ready(conn, order_id, trip_id, actor)
        else:
            _recompute_guardrails(conn, order_id, preserve_resolved=True)
        _sync_order_status_from_trips(conn, order_id)
        leg_label = "跨日回程" if leg_type == "return" else "去程拆分"
        db.audit(
            conn,
            "trip_added",
            actor,
            f"新增車次 #{seq}（{leg_label}｜{data.get('truck_type') or '26T 大車'}｜司機：{driver or '待指派'}）",
            order_id=order_id,
            trip_id=trip_id,
        )
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


def update_trip(trip_id: int, data: dict[str, Any], actor: str = "內勤調度員") -> dict[str, Any]:
    now_str = clock.now_iso()
    with db.transaction() as conn:
        trip, order = _load_trip_for_change(conn, trip_id, data.get("version"), actor)
        order_id = trip["order_id"]
        requested_driver = None if data.get("driver") is None else str(data["driver"]).strip()
        requested_status = str(data.get("status") or "").strip()

        # 連「清空司機」也要擋，否則清空後再指派就能繞過原司機的取消確認。
        if trip["handoff_status"] == "handoff_pending_cancel_ack" and (
            requested_driver is not None or requested_status
        ):
            raise db.ConflictError(
                "此車次正處於「兩階段換車待確認」：原司機尚未確認取消前，禁止直接改派或放行出車！",
                code="CANCEL_ACK_REQUIRED",
                order_id=order_id,
                trip_id=trip_id,
                actor=actor,
                action="handoff_release_blocked",
            )

        updates: dict[str, Any] = {}
        for field in ("truck_type", "fleet_type", "executing_fleet", "trip_date", "origin", "destination", "load_note"):
            if data.get(field) is not None:
                value = _clean_date(data[field]) if field == "trip_date" else str(data[field]).strip()
                if field == "executing_fleet" and value not in (*FLEETS, ""):
                    raise db.AppError("執行車隊請選擇大車或小車。")
                if value != trip[field]:
                    updates[field] = value
        details_changed = bool(updates)

        old_status = trip["status"]
        new_status = old_status
        driver = trip["driver"]
        driver_changed = False
        if requested_driver is not None:
            if _driver_key(requested_driver) != _driver_key(driver):
                if driver:
                    raise db.ConflictError(
                        f"此車次已指派「{driver}」，更換或移除司機必須走兩階段換車，"
                        "待原司機確認取消後才能改派。",
                        code="HANDOFF_REQUIRED",
                        order_id=order_id,
                        trip_id=trip_id,
                        actor=actor,
                        action="driver_swap_blocked",
                    )
                driver = requested_driver
                driver_changed = True
                updates["driver"] = driver
            if driver and old_status == "pending":
                new_status = "dispatched"
        if requested_status:
            new_status = requested_status

        _validate_trip_transition(old_status, new_status, driver, order_id, trip_id)
        status_changed = new_status != old_status
        newly_dispatched = old_status == "pending" and status_changed
        if driver_changed or newly_dispatched:
            _assert_not_locked_standby(conn, order_id, driver, actor, trip_id)
            if trip["handoff_status"] == "released":
                updates["standby_driver"] = ""

        if details_changed:
            updates.update(_reack_fields(trip))
        if status_changed:
            updates["status"] = new_status
            if newly_dispatched:
                updates["dispatched_at"] = now_str
            if new_status in ("acked", "in_transit", "completed") and (
                details_changed or not trip["acked_at"]
            ):
                updates["acked_at"] = now_str

        db.update(conn, "trips", trip_id, {
            **updates,
            "version": int(trip["version"]) + 1,
            "updated_at": now_str,
        })
        order_updates: dict[str, Any] = {"version": int(order["version"]) + 1, "updated_at": now_str}
        if details_changed and old_status in LIVE_TRIP_STATUSES:
            order_updates["notify_pending"] = 1
        # 司機回報收到／出車／完成是正常進度，不算 16:30 後異動。
        if details_changed or driver_changed or newly_dispatched:
            order_updates.update(_post_1630_fields(conn, now_str))
        db.update(conn, "orders", order_id, order_updates)

        # 只是把已派司機的車次標成完成：車已經跑完了（多半是 LINE 上先派的、還沒核對），事實不能被核對／紅燈擋下
        # （spec 5.6、5.6.1）。其他狀態或司機的變動，以及同一次請求還改了內容的，照舊要過放行檢查。
        only_completing = (
            new_status == "completed" and status_changed and not newly_dispatched
            and not driver_changed and not details_changed and bool(driver)
        )
        if (driver_changed or status_changed) and not only_completing:
            _assert_dispatch_ready(conn, order_id, trip_id, actor)
        else:
            _recompute_guardrails(conn, order_id, preserve_resolved=True)
        _sync_order_status_from_trips(conn, order_id)
        db.audit(
            conn,
            "trip_updated",
            actor,
            f"更新車次 #{trip['seq']}（司機：{updates.get('driver', trip['driver']) or '未派'}｜狀態：{line_format.TRIP_STATUS_LABELS.get(updates.get('status', trip['status']), '')}）",
            order_id=order_id,
            trip_id=trip_id,
        )
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


def initiate_handoff(
    trip_id: int,
    standby_driver: str,
    reason: str = "",
    actor: str = "內勤調度員",
    version: int | None = None,
) -> dict[str, Any]:
    """兩階段換車階段一：標記原司機 A 待確認取消，鎖住待命新司機 B 禁止出車。"""
    standby = standby_driver.strip()
    if not standby:
        raise db.AppError("請填寫接手待命的新司機姓名")

    now_str = clock.now_iso()
    with db.transaction() as conn:
        trip, order = _load_trip_for_change(conn, trip_id, version, actor)
        order_id = trip["order_id"]
        if not trip["driver"]:
            raise db.ConflictError("此車次尚未指派原司機，直接派車即可，無需走兩階段換車。", code="NO_ORIGINAL_DRIVER", order_id=order_id)
        if _driver_key(trip["driver"]) == _driver_key(standby):
            raise db.ConflictError("待命新司機與原司機相同，請輸入不同司機。", code="SAME_DRIVER", order_id=order_id)
        if trip["handoff_status"] == "handoff_pending_cancel_ack":
            raise db.ConflictError("此車次已在等待原司機確認取消中。", code="HANDOFF_ALREADY_PENDING", order_id=order_id)
        if trip["status"] == "completed":
            raise db.ConflictError("已完成車次不可發起換車。", code="TRIP_COMPLETED", order_id=order_id)
        _assert_not_locked_standby(conn, order_id, standby, actor, trip_id)

        db.update(conn, "trips", trip_id, {
            "standby_driver": standby,
            "handoff_status": "handoff_pending_cancel_ack",
            "handoff_reason": reason.strip() or "調度臨時換車",
            "handoff_started_at": now_str,
            "version": int(trip["version"]) + 1,
            "updated_at": now_str,
        })
        db.update(conn, "orders", order_id, {
            "version": int(order["version"]) + 1,
            "updated_at": now_str,
            **_post_1630_fields(conn, now_str),
        })
        # 發起換車只會鎖住司機、不會放行，所以紅燈母單也可以做；母單仍留在待核對。
        _sync_order_status_from_trips(conn, order_id)
        db.audit(
            conn,
            "handoff_initiated",
            actor,
            f"車次 #{trip['seq']} 發起兩階段換車：等待原司機「{trip['driver']}」確認取消，新司機「{standby}」先待命鎖定（理由：{reason.strip() or '調度臨時換車'}）",
            order_id=order_id,
            trip_id=trip_id,
        )
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


def release_standby_driver(
    trip_id: int, actor: str = "內勤調度員", version: int | None = None
) -> dict[str, Any]:
    """嘗試放行待命新司機：若原司機尚未確認取消，後端強制回傳 HTTP 409 攔截！"""
    with db.transaction() as conn:
        trip, order = _load_trip_for_change(conn, trip_id, version, actor)
        order_id = trip["order_id"]
        if trip["handoff_status"] == "handoff_pending_cancel_ack":
            raise db.ConflictError(
                f"禁止放行！原司機「{trip['driver']}」尚未確認取消，系統鎖定新司機「{trip['standby_driver']}」待命以避免兩台車同時空跑撞單。請先登錄「原司機已確認取消」。",
                code="CANCEL_ACK_REQUIRED",
                order_id=order_id,
                trip_id=trip_id,
                actor=actor,
                action="handoff_release_blocked",
                audit_detail=(
                    f"攔截非法放行：原司機「{trip['driver']}」尚未回報確認取消，"
                    f"禁止放行待命司機「{trip['standby_driver']}」出車（防雙車撞單）"
                ),
            )
        _assert_not_locked_standby(conn, order_id, trip["driver"], actor, trip_id)
        return _hydrate_order(conn, order, include_audit=True)


def confirm_cancel_ack(
    trip_id: int,
    actor: str = "內勤調度員",
    note: str = "",
    version: int | None = None,
    expected_previous_driver: str | None = None,
    expected_standby_driver: str | None = None,
) -> dict[str, Any]:
    """原司機取消確認必須能登錄；未核對或紅燈時，新司機保持待命。"""
    now_str = clock.now_iso()
    with db.transaction() as conn:
        trip, order = _load_trip_for_change(conn, trip_id, version, actor)
        order_id = trip["order_id"]
        if trip["handoff_status"] != "handoff_pending_cancel_ack":
            raise db.ConflictError("此車次目前沒有待確認取消的換車交接。", code="NO_PENDING_HANDOFF", order_id=order_id)

        old_driver = trip["driver"]
        new_driver = trip["standby_driver"]
        # 確認的必須是畫面上看到的那一組交接，避免把 A 的取消確認套用到另一次換車。
        for expected, actual in (
            (expected_previous_driver, old_driver),
            (expected_standby_driver, new_driver),
        ):
            if expected is not None and _driver_key(expected) != _driver_key(actual):
                raise VersionConflictError(
                    f"換車交接已變更：目前是「{old_driver}」→「{new_driver}」，請重新確認後再登錄。",
                    latest=_hydrate_order(conn, order, include_audit=True),
                    order_id=order_id,
                    trip_id=trip_id,
                    actor=actor,
                    action="optimistic_lock_conflict",
                )
        findings = _recompute_guardrails(conn, order_id, preserve_resolved=True)
        can_dispatch = bool(order["verified"] and not guardrails.unresolved_reds(findings) and trip["trip_date"])
        # 看板上換掉機器人在 LINE 派的司機（`update_trip` 擋下直接換司機，這是唯一換得掉的路）：記進 AI 派車正確率。
        ai_stats.record_dispatch_correction(conn, trip, new_driver, actor)
        db.update(conn, "trips", trip_id, {
            "previous_driver": old_driver,
            "driver": new_driver if can_dispatch else "",
            "standby_driver": "" if can_dispatch else new_driver,
            "handoff_status": "released",
            "status": "dispatched" if can_dispatch else "pending",
            "dispatched_at": now_str if can_dispatch else None,
            "acked_at": None,
            "cancel_ack_at": now_str,
            "cancel_ack_by": actor,
            "version": int(trip["version"]) + 1,
            "updated_at": now_str,
        })
        db.update(conn, "orders", order_id, {
            "version": int(order["version"]) + 1,
            "updated_at": now_str,
            **_post_1630_fields(conn, now_str),
        })
        if can_dispatch:
            _assert_dispatch_ready(conn, order_id, trip_id, actor)
        _sync_order_status_from_trips(conn, order_id)
        db.audit(
            conn,
            "handoff_released",
            actor,
            f"原司機「{old_driver}」已確認取消 ➔ "
            + (f"正式解鎖放行新司機「{new_driver}」（待新司機確認收單）" if can_dispatch else
               f"新司機「{new_driver}」保持待命，訂單核對完成後才可另行派車")
            + (f"｜備註：{note.strip()}" if note.strip() else ""),
            order_id=order_id,
            trip_id=trip_id,
        )
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


LINE_REASSIGN_CHOICES = ("reassign", "add_truck")


def resolve_line_reassign(
    trip_id: int, choice: str, actor: str = "內勤調度員", version: int | None = None
) -> dict[str, Any]:
    """內勤確認 LINE 的「另派司機」（`dispatch._record_driver` 新增一趟、標 reassigned_via_line、原司機那趟保留）。

    * add_truck（是加車）：兩趟都留，只清掉這一趟的標記。
    * reassign（是改派）：新司機寫回原司機那一趟（原司機記進 previous_driver，跟看板換車一樣顯示「前司機…已取消」），
      多出來的這一趟刪掉，車次編號不會跳號。原司機那一趟 = 同一張單上這一趟以外、還沒跑完而且有司機的車次，
      必須剛好一趟、也不能正在兩階段換車；不是就擋下來，請改用換車流程。
    """
    if choice not in LINE_REASSIGN_CHOICES:
        raise db.AppError(f"不認識的選項：{choice}")
    now_str = clock.now_iso()
    with db.transaction() as conn:
        trip, order = _load_trip_for_change(conn, trip_id, version, actor)
        order_id = order["id"]
        if not trip["reassigned_via_line"]:
            raise db.ConflictError("這一趟沒有待確認的 LINE 另派。", code="NO_LINE_REASSIGN",
                                   order_id=order_id, trip_id=trip_id)
        order_changes: dict[str, Any] = {"version": int(order["version"]) + 1, "updated_at": now_str}
        if choice == "add_truck":
            db.update(conn, "trips", trip_id, {
                "reassigned_via_line": 0, "version": int(trip["version"]) + 1, "updated_at": now_str})
            detail = f"確認 LINE 另派是加車：車次 #{trip['seq']}「{trip['driver']}」和原本的車次都保留"
            audit_trip = trip_id
        else:
            others = [
                t for t in db.rows(conn, "SELECT * FROM trips WHERE order_id = ? AND id != ? ORDER BY seq, id",
                                   (order_id, trip_id))
                if t["driver"] and t["status"] in LIVE_TRIP_STATUSES
            ]
            if len(others) != 1 or others[0]["handoff_status"] != "none":
                raise db.ConflictError(
                    "看不出要換掉哪一趟（這張單另外還有 "
                    f"{len(others)} 趟在跑，或正在兩階段換車），請用「發起兩階段換車」處理。",
                    code="REASSIGN_TARGET_UNCLEAR", order_id=order_id, trip_id=trip_id)
            old = others[0]
            db.update(conn, "trips", old["id"], {
                "driver": trip["driver"], "previous_driver": old["driver"], "status": trip["status"],
                "assigned_by": trip["assigned_by"], "dispatch_message_id": trip["dispatch_message_id"],
                "dispatched_at": trip["dispatched_at"], "acked_at": trip["acked_at"],
                "executing_fleet": trip["executing_fleet"] or old["executing_fleet"],
                "reassigned_via_line": 0, "version": int(old["version"]) + 1, "updated_at": now_str,
            })
            conn.execute("DELETE FROM trips WHERE id = ?", (trip_id,))
            order_changes.update(_post_1630_fields(conn, now_str))
            detail = (f"確認 LINE 另派是改派：車次 #{old['seq']} 由「{old['driver']}」改為「{trip['driver']}」，"
                      f"多出來的車次 #{trip['seq']} 已刪除")
            audit_trip = old["id"]
        db.update(conn, "orders", order_id, order_changes)
        _sync_order_status_from_trips(conn, order_id)
        db.audit(conn, "line_reassign_resolved", actor, detail, order_id=order_id, trip_id=audit_trip)
        updated = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        assert updated is not None
        return _hydrate_order(conn, updated, include_audit=True)


# ---------------------------------------------------------------- 16:30 快照與異動比對
def capture_1630_snapshot(actor: str = "內勤調度員") -> dict[str, Any]:
    now_str = clock.now_iso()
    bdate = clock.today().isoformat()
    with db.transaction() as conn:
        # 取消的單不是收進來的單（LINE 上取消的單狀態是 cancelled），不算進快照。
        rows = db.rows(conn, "SELECT * FROM orders WHERE status NOT IN ('archived', 'cancelled') ORDER BY id")
        orders = [_hydrate_order(conn, r, include_audit=False) for r in rows]
        trip_count = sum(len(o["trips"]) for o in orders)
        seq_row = db.one(conn, "SELECT COALESCE(MAX(seq), 0) AS m FROM snapshots WHERE business_date = ?", (bdate,))
        seq = int(seq_row["m"]) + 1 if seq_row else 1

        snapshot_items = [
            {
                "id": o["id"],
                "order_no": o["order_no"],
                "version": o["version"],
                "status": o["status"],
                "customer": o["customer"],
                "ship_date": o["ship_date"],
                "trip_count": len(o["trips"]),
            }
            for o in orders
        ]
        snap_id = db.insert(conn, "snapshots", {
            "business_date": bdate,
            "seq": seq,
            "captured_at": now_str,
            "captured_by": actor,
            "order_count": len(orders),
            "trip_count": trip_count,
            "payload_json": json.dumps(snapshot_items, ensure_ascii=False),
        })
        db.audit(
            conn,
            "snapshot_1630_captured",
            actor,
            f"拍攝 {bdate} 第 {seq} 次 16:30 收單快照（封存 {len(orders)} 單 / {trip_count} 車次）",
        )
        return _format_snapshot(conn, db.one(conn, "SELECT * FROM snapshots WHERE id = ?", (snap_id,)))


def _format_snapshot(conn: sqlite3.Connection, snap: dict[str, Any] | None) -> dict[str, Any]:
    assert snap is not None
    base_orders = json.loads(snap["payload_json"])
    base_map = {o["id"]: o for o in base_orders}
    current_rows = db.rows(conn, "SELECT * FROM orders WHERE status != 'archived' ORDER BY id")

    added_after = []
    modified_after = []
    for r in current_rows:
        if r["id"] not in base_map:
            # 隔天的新單不屬於這一天的收單異動；快照前（或快照後新增又）取消的單也不是「16:30 後新增」。
            # 快照裡有、之後才取消的單照舊算「16:30 後異動」（版本號有變）。
            if r["business_date"] != snap["business_date"] or r["status"] == "cancelled":
                continue
            added_after.append({
                "id": r["id"],
                "order_no": r["order_no"],
                "customer": r["customer"],
                "version": r["version"],
                "post_1630_at": r["post_1630_at"],
            })
        elif int(r["version"]) > int(base_map[r["id"]]["version"]):
            modified_after.append({
                "id": r["id"],
                "order_no": r["order_no"],
                "customer": r["customer"],
                "snapshot_version": base_map[r["id"]]["version"],
                "current_version": r["version"],
                "status": r["status"],
                "post_1630_at": r["post_1630_at"],
            })

    return {
        "id": snap["id"],
        "business_date": snap["business_date"],
        "seq": snap["seq"],
        "captured_at": snap["captured_at"],
        "captured_by": snap["captured_by"],
        "order_count": snap["order_count"],
        "trip_count": snap["trip_count"],
        "orders": base_orders,
        "diff": {
            "added_after_1630": added_after,
            "modified_after_1630": modified_after,
            "total_post_1630_changes": len(added_after) + len(modified_after),
        },
    }


def list_snapshots() -> list[dict[str, Any]]:
    with db.reading() as conn:
        snaps = db.rows(conn, "SELECT * FROM snapshots ORDER BY id DESC LIMIT 15")
        return [_format_snapshot(conn, s) for s in snaps]


# ---------------------------------------------------------------- 單向 LINE Push 紀錄
def create_push_reminder(
    order_id: int,
    *,
    custom_note: str = "",
    dry_run: bool = True,
    actor: str = "內勤調度員",
) -> dict[str, Any]:
    now_str = clock.now_iso()
    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
        if not row:
            raise db.NotFoundError(f"找不到訂單 #{order_id}")
        order = _hydrate_order(conn, row, include_audit=False)
        # 「LINE發話」總開關關閉時，人按的手動推播也只留預覽紀錄、不送出（spec 5.10：所有回覆和推播）
        muted = not dry_run and settings.get("LINE發話", conn) != "開啟"
    message = line_format.build_reminder_message(order, custom_note)
    if muted:
        dry_run = True
    status, detail = line_format.dispatch_one_way_push(message, dry_run=dry_run)
    if muted:
        detail = "「LINE發話」是關閉的，只留紀錄、沒有送出"
    with db.transaction() as conn:
        log_id = db.insert(conn, "push_logs", {
            "order_id": order_id,
            "order_no": order["order_no"],
            "version": order["version"],
            "message": message,
            "dry_run": 1 if dry_run else 0,
            "status": status,
            "detail": detail,
            "actor": actor,
            "created_at": now_str,
        })
        db.audit(
            conn,
            "line_push_logged",
            actor,
            f"LINE 提醒（{'預覽' if dry_run else '發送'}）：{detail}",
            order_id=order_id,
        )
        return db.one(conn, "SELECT * FROM push_logs WHERE id = ?", (log_id,)) or {}


def list_push_logs(limit: int = 30) -> list[dict[str, Any]]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM push_logs ORDER BY id DESC LIMIT ?", (limit,))


# ---------------------------------------------------------------- 緊急備援匯出 (CSV / XLSX)
def _looks_like_formula(value: Any) -> bool:
    """試算表可能當成公式的文字；前導空白會先略過，全形符號在中文版 Excel 也可能生效。"""
    return isinstance(value, str) and (
        value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(tuple("=+-@＝＋－＠"))
    )


def _csv_row(values: list[Any]) -> list[Any]:
    """CSV 沒有儲存格型別，只能在前面加單引號讓試算表當成文字；數字欄位不受影響。"""
    return [f"'{v}" if _looks_like_formula(v) else v for v in values]


def _write_xlsx_row(ws: Any, row_idx: int, values: list[Any]) -> None:
    """文字一律存成字串型別：openpyxl 預設會把「=」開頭的文字存成公式。"""
    for col_idx, value in enumerate(values, 1):
        cell = ws.cell(row_idx, col_idx, value)
        if isinstance(value, str):
            cell.data_type = "s"
            if _looks_like_formula(value):
                # 等同 Excel 的文字前置單引號，日後在 Excel 內編輯也不會變回公式。
                cell.quotePrefix = True


def export_csv_bytes() -> bytes:
    orders = list_orders(include_archived=False, include_cancelled=False)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "單號", "版本", "狀態", "16:30後異動", "客戶", "起點", "迄點",
        "出車日", "回程日", "車隊別", "表頭總重(kg)", "明細加總(kg)",
        "板/箱", "紅燈數", "車次與司機摘要", "備註",
    ])
    for o in orders:
        trip_summary = " / ".join(
            f"{'回程' if t['leg_type']=='return' else '去程'}:{t['truck_type']}:{t['driver'] or '待派'}({line_format.TRIP_STATUS_LABELS.get(t['status'], t['status'])})"
            for t in o["trips"]
        )
        writer.writerow(_csv_row([
            o["order_no"],
            f"v{o['version']}",
            o["status_label"],
            "是" if o["post_1630"] else "否",
            o["customer"],
            o["origin"],
            o["destination"],
            o["ship_date"] or "",
            o["return_date"] or "",
            o["fleet_type"],
            o["stated_weight"] if o["stated_weight"] is not None else "",
            o["computed_weight"] if o["computed_weight"] is not None else "",
            o["pallet_text"],
            o["unresolved_red_count"],
            trip_summary,
            o["note"],
        ]))
    return buf.getvalue().encode("utf-8-sig")


def export_xlsx_bytes() -> bytes:
    orders = list_orders(include_archived=False, include_cancelled=False)
    wb = Workbook()
    ws = wb.active
    ws.title = "當日派車總表"

    headers = [
        "單號", "版本", "看板狀態", "16:30後異動", "客戶", "起點", "迄點",
        "出車日", "回程日", "車隊別", "表頭總重(kg)", "明細加總(kg)",
        "板/箱", "未解紅燈", "車次摘要", "備註",
    ]
    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    for idx, h in enumerate(headers, 1):
        c = ws.cell(1, idx, h)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center")

    for r_idx, o in enumerate(orders, 2):
        trip_summary = " / ".join(
            f"{'回程' if t['leg_type']=='return' else '去程'}:{t['truck_type']}:{t['driver'] or '待派'}"
            for t in o["trips"]
        )
        vals = [
            o["order_no"], f"v{o['version']}", o["status_label"],
            "是" if o["post_1630"] else "否",
            o["customer"], o["origin"], o["destination"],
            o["ship_date"] or "", o["return_date"] or "", o["fleet_type"],
            o["stated_weight"], o["computed_weight"],
            o["pallet_text"], o["unresolved_red_count"], trip_summary, o["note"],
        ]
        _write_xlsx_row(ws, r_idx, vals)

    ws2 = wb.create_sheet("車次明細表")
    t_headers = ["單號", "車次序", "去/回程", "車型", "車隊別", "日期", "司機", "待命司機", "車次狀態", "換車交接狀態", "備註"]
    for idx, h in enumerate(t_headers, 1):
        c = ws2.cell(1, idx, h)
        c.fill = header_fill
        c.font = header_font
    r_pos = 2
    for o in orders:
        for t in o["trips"]:
            vals = [
                o["order_no"], t["seq"], "回程" if t["leg_type"] == "return" else "去程",
                t["truck_type"], t["fleet_type"], t["trip_date"] or "",
                t["driver"] or "待指派", t["standby_driver"],
                line_format.TRIP_STATUS_LABELS.get(t["status"], t["status"]),
                t["handoff_status"], t["load_note"],
            ]
            _write_xlsx_row(ws2, r_pos, vals)
            r_pos += 1

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
