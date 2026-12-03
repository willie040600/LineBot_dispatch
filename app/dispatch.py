"""LINE 派車配對（F3）：派車人在大／小車群貼「@司機 …」或轉貼叫車原文，機器人把它對到看板上還沒結案的單，記錄司機。

原則（spec 5.6）：LINE 上已經發生的事一律記錄，不被看板的核對／紅燈檢查擋下；那些檢查只擋「人在看板上的操作」。
所以這裡一律用交易裡讀到的最新資料直接寫，不比對版本號、不丟 ConflictError；沒核對、有紅燈、沒有出車日都照樣記，
只是標上 `dispatched_unverified`（黃燈），紅燈再推播提醒對象一次（`red_dispatch_notified`）。
注意：`dispatched_unverified` 的條件是「沒核對，**或有未解紅燈**」，所以一張已核對、但派車時有紅燈的單也會被標上；
這是為了讓它在 `_sync_order_status_from_trips` 的新規則下留在「已派」欄。看板卡片的標籤（Task 16）不能假設
旗標 = 尚未核對，要另外看 `verified`。

import 時把處理程式註冊到 `ai_jobs.HANDLERS['dispatch']`；處理程式的約定見 `ai_jobs` 模組說明
（AI 配對在交易外，結果與 `finish_in` 在同一個寫入交易裡套用，要發的 LINE 訊息用回傳值交給 runner）。
"""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from typing import Any

from . import ai_jobs, bot_ai, bot_apply, clock, db, drivers, guardrails, service
from .line_send import Outgoing

MATCH_LOOKBACK_DAYS = 2  # 出車日在前天以後的單才拿來配（同舊機器人 openOrdersForAi_）
_FLEET_UNSET = ("未指定", "")


def open_orders_for_matching(conn: sqlite3.Connection, today: date) -> list[dict[str, Any]]:
    """派車配對時給 AI 看的「還沒結案的單」：沒取消、沒結案，出車日是空的或在前天以後。"""
    marks = ", ".join("?" for _ in service.CLOSED_STATUSES)
    rows = db.rows(
        conn,
        f"SELECT * FROM orders WHERE status NOT IN ({marks}) "
        "AND (ship_date IS NULL OR ship_date = '' OR ship_date >= ?) ORDER BY id",
        (*service.CLOSED_STATUSES, (today - timedelta(days=MATCH_LOOKBACK_DAYS)).isoformat()),
    )
    return [
        {
            "id": str(o["id"]), "date": o["ship_date"] or "", "time": o["pickup_time"], "customer": o["customer"],
            "from": o["origin"], "to": o["destination"], "qty": o["quantity_text"],
        }
        for o in rows
    ]


def record_dispatch(
    conn: sqlite3.Connection, order_id: int, driver: str, fleet: str, message_id: str
) -> tuple[str, list[Outgoing]]:
    """把一位司機（`driver` 空字串＝只是轉貼）記到一張單；回傳 (給工作結果用的一小段說明, 要發的 LINE 訊息)。

    呼叫端的交易負責提交；同一個交易裡可以連續呼叫好幾次（每次都讀目前的資料）。
    找不到這張單（例如 AI 編出不存在的單號）就靜靜略過：回 ("", [])，呼叫端不要把空說明列進結果（同舊機器人）。
    """
    order = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
    if order is None:
        return "", []
    label = order["order_no"]
    if order["status"] == "cancelled":
        return f"{label}（已取消，沒動）", []
    if order["status"] in service.CLOSED_STATUSES:
        return f"{label}（已結案，沒動）", []
    now = clock.now_iso()
    if not driver:
        return _record_forward(conn, order, fleet, now)
    return _record_driver(conn, order, driver, fleet, message_id, now)


def _record_forward(conn: sqlite3.Connection, order: dict[str, Any], fleet: str, now: str) -> tuple[str, list[Outgoing]]:
    """純轉貼（沒有 @司機）：只設車隊，不碰車次。"""
    label = order["order_no"]
    if order["fleet_type"] == fleet:
        return f"{label}（本來就是{fleet}）", []
    _write_order(conn, order, {"fleet_type": fleet}, now)
    db.audit(conn, "line_forward", bot_apply.BOT_ACTOR,
             f"LINE 轉貼到{fleet}群：車隊由「{order['fleet_type']}」改為「{fleet}」", order_id=order["id"])
    service._sync_order_status_from_trips(conn, order["id"])
    return f"{label}（設為{fleet}）", []


def _record_driver(
    conn: sqlite3.Connection, order: dict[str, Any], driver: str, fleet: str, message_id: str, now: str
) -> tuple[str, list[Outgoing]]:
    order_id, label = order["id"], order["order_no"]
    trips = db.rows(conn, "SELECT * FROM trips WHERE order_id = ? ORDER BY seq, id", (order_id,))
    live = _live_trips(trips)
    key = service._driver_key(driver)
    if same := next((t for t in live if service._driver_key(t["driver"]) == key), None):
        _reconfirm_trip(conn, same, message_id, now)  # 內容都不動，只記「這則訊息又點名了他」
        return f"{label}→{driver}（已是這位司機，沒動）", []

    stamp = {
        "driver": driver, "status": "dispatched", "assigned_by": "line", "dispatch_message_id": message_id,
        "dispatched_at": now, "acked_at": None,  # 新的派車訊息：先前的「收到」不算數
    }
    empty = next((t for t in trips if t["status"] == "pending" and not t["driver"]), None)
    # 這則訊息派（或再確認）的司機不是改派的對象：同一則訊息先後派了兩位司機給同一張單，是兩台車，不是第二位把第一位改派掉
    sole = live[0] if len(live) == 1 and not (message_id and live[0]["dispatch_message_id"] == message_id) else None
    previous = ""
    if empty is not None:
        trip_id, seq, how = empty["id"], empty["seq"], "填入待派車次"
        _write_trip(conn, empty, {**stamp, **_fleet_fill(empty, fleet)}, now)
    elif sole is not None:
        previous = sole["driver"]
        trip_id, seq, how = sole["id"], sole["seq"], f"改派，原司機「{previous}」"
        _write_trip(conn, sole, {**stamp, **_fleet_fill(sole, fleet), "previous_driver": previous,
                                 "reassigned_via_line": 1}, now)
    else:
        seq = max((t["seq"] for t in trips), default=0) + 1
        trip_id, how = _insert_trip(conn, order, seq, stamp, fleet, now), "新增車次"

    findings = service._recompute_guardrails(conn, order_id, preserve_resolved=True)
    reds = guardrails.unresolved_reds(findings)
    changes: dict[str, Any] = {}
    if order["fleet_type"] in _FLEET_UNSET:
        changes["fleet_type"] = fleet  # 派車代表已經轉到這個車隊的群組
    unverified = not order["verified"] or bool(reds)
    if unverified:
        changes["dispatched_unverified"] = 1
    outgoing: list[Outgoing] = []
    if reds and not order["red_dispatch_notified"]:
        changes["red_dispatch_notified"] = 1
        outgoing.append(Outgoing("notify", f"{label} 有紅燈但已在 LINE 派給 {driver}，請盡快核對"))
    _write_order(conn, order, changes, now)
    service._sync_order_status_from_trips(conn, order_id)
    db.audit(conn, "line_dispatch", bot_apply.BOT_ACTOR,
             f"LINE 派車：車次 #{seq} 派給「{driver}」（{how}）" + ("｜派車時尚未核對" if unverified else ""),
             order_id=order_id, trip_id=trip_id)
    return f"{label}→{driver}" + (f"（改派，原司機 {previous}）" if previous else ""), outgoing


def _live_trips(trips: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """已經派出去、還沒跑完的車次（有司機，狀態是 dispatched／acked／in_transit）。"""
    return [t for t in trips if t["driver"] and t["status"] in service.LIVE_TRIP_STATUSES]


def _reconfirm_trip(conn: sqlite3.Connection, trip: dict[str, Any], message_id: str, now: str) -> None:
    """這則派車訊息又點名了已經派在這趟的司機（例如重貼訊息、再加一位司機）：只把 `dispatch_message_id` 改成這則訊息，
    其他欄位和母單都不動。這樣同一則訊息裡另一位司機不會把這趟當成「唯一一趟、可以改派」，
    司機回「收到」時（Task 11）也找得到他最近一則派車訊息。"""
    if message_id and trip["dispatch_message_id"] != message_id:
        _write_trip(conn, trip, {"dispatch_message_id": message_id}, now)


def reconfirm_drivers(conn: sqlite3.Connection, order_id: int, names: list[str], message_id: str) -> None:
    """同一則訊息對同一張單點名好幾位司機時，先把「已經派在這張單上的」那幾位標成由這則訊息再確認，
    再逐位套用派車規則。這樣結果和訊息裡司機的先後順序無關（`@甲 @乙` 與 `@乙 @甲` 一樣是兩台車，不是改派）。"""
    order = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
    if order is None or order["status"] in service.CLOSED_STATUSES:
        return
    keys = {service._driver_key(name) for name in names if name}
    now = clock.now_iso()
    trips = db.rows(conn, "SELECT * FROM trips WHERE order_id = ? ORDER BY seq, id", (order_id,))
    for trip in _live_trips(trips):
        if service._driver_key(trip["driver"]) in keys:
            _reconfirm_trip(conn, trip, message_id, now)


def _fleet_fill(trip: dict[str, Any], fleet: str) -> dict[str, Any]:
    """看板建的車次可能還沒填車隊；LINE 這則訊息就是在告訴我們是哪個車隊在跑。"""
    fill: dict[str, Any] = {}
    if not trip["executing_fleet"]:
        fill["executing_fleet"] = fleet
    if trip["fleet_type"] in _FLEET_UNSET:
        fill["fleet_type"] = fleet
    return fill


def _write_trip(conn: sqlite3.Connection, trip: dict[str, Any], changes: dict[str, Any], now: str) -> None:
    db.update(conn, "trips", trip["id"], {**changes, "version": int(trip["version"]) + 1, "updated_at": now})


def _write_order(conn: sqlite3.Connection, order: dict[str, Any], changes: dict[str, Any], now: str) -> None:
    db.update(conn, "orders", order["id"], {**changes, "version": int(order["version"]) + 1, "updated_at": now})


def _insert_trip(
    conn: sqlite3.Connection, order: dict[str, Any], seq: int, stamp: dict[str, Any], fleet: str, now: str
) -> int:
    return db.insert(conn, "trips", {
        "order_id": order["id"], "seq": seq, "version": 1, "leg_type": "outbound", "truck_type": "",
        "fleet_type": fleet, "executing_fleet": fleet, "trip_date": order["ship_date"],
        "origin": order["origin"], "destination": order["destination"],
        **stamp, "created_at": now, "updated_at": now,
    })


# ---------------------------------------------------------------- AI 工作處理程式
def handle_dispatch_job(job: dict[str, Any]) -> list[Outgoing]:
    """AI 把派車訊息對到單，再一次寫進看板（同一個交易：結案工作＋每張單的每位司機）。"""
    with db.reading() as conn:
        candidates = open_orders_for_matching(conn, clock.today())
    result = bot_ai.match_dispatch(job["text"], candidates)  # 要好幾秒，必須在任何寫入交易之外
    missed = [line for line in (result.get("unmatched") or []) if line.strip()]
    items: list[str] = []
    outgoing: list[Outgoing] = []
    with db.transaction() as conn:
        if not ai_jobs.finish_in(conn, job["id"], "配對中"):
            return []  # 工作已被別條路徑結案，不重複記錄
        for match in result.get("matches") or []:
            try:
                order_id = int(match["order_id"])
            except (KeyError, TypeError, ValueError):
                continue  # AI 編出不存在的單號就略過（同舊機器人）
            names = _driver_names(conn, match.get("drivers") or [])
            reconfirm_drivers(conn, order_id, names, job["message_id"])
            for name in names or [""]:
                note, messages = record_dispatch(conn, order_id, name, job["group_role"], job["message_id"])
                if note:  # 空說明＝找不到這張單，略過
                    items.append(note)
                outgoing += messages
        conn.execute("UPDATE ai_jobs SET result_note = ? WHERE id = ?", (_result_note(items, missed), job["id"]))
    return outgoing


def _driver_names(conn: sqlite3.Connection, raw: list[str]) -> list[str]:
    """用名單的姓名或別名對回本名；對不到就照原文記（不自動加進名單）。同一位只算一次。"""
    names: list[str] = []
    for name in raw:
        canonical = drivers.canonical_name(conn, name)
        if canonical and canonical not in names:
            names.append(canonical)
    return names


def _result_note(items: list[str], missed: list[str]) -> str:
    """同舊機器人 applyDispatch_：`對到 #單號→司機、…；沒對到的行：…`。"""
    note = ("對到 " + "、".join(items)) if items else "沒對到單"
    return note + ("；沒對到的行：" + "｜".join(missed) if missed else "")


ai_jobs.HANDLERS["dispatch"] = handle_dispatch_job
