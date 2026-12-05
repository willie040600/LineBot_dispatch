"""LINE 派車配對（F3）：派車人在大／小車群貼「@司機 …」或轉貼叫車原文，機器人把它對到看板上還沒結案的單，記錄司機。

原則（spec 5.6）：LINE 上已經發生的事一律記錄，不被看板的核對／紅燈檢查擋下；那些檢查只擋「人在看板上的操作」。
所以這裡一律用交易裡讀到的最新資料直接寫，不比對版本號、不丟 ConflictError；沒核對、有紅燈、沒有出車日都照樣記，
只是標上 `dispatched_unverified`（黃燈），紅燈再推播提醒對象一次（`red_dispatch_notified`）。
注意：`dispatched_unverified` 的條件是「沒核對，**或有未解紅燈**」，所以一張已核對、但派車時有紅燈的單也會被標上；
這是為了讓它在 `_sync_order_status_from_trips` 的新規則下留在「已派」欄。看板卡片的標籤（Task 16）不能假設
旗標 = 尚未核對，要另外看 `verified`。

import 時把處理程式註冊到 `ai_jobs.HANDLERS['dispatch']`；處理程式的約定見 `ai_jobs` 模組說明
（AI 配對在交易外，結果與 `finish_in` 在同一個寫入交易裡套用，要發的 LINE 訊息用回傳值交給 runner）。

司機在群組的回報（F6）也寫在這裡：`driver_ack`（回「收到」→ 他最近一則派車訊息點名的車次變 acked）、
`driver_done`（回「XX 結束」→ 對得到的那一趟變 completed）；都不跑 AI、不擋任何事，司機不回也沒關係。
取消的單的車次狀態會停在 dispatched／acked（車次沒有取消狀態），所以所有查車次的地方都要排除母單已結案或取消的。

自動結案（`auto_close_past`，spec 5.6.1）：司機多半不回「結束」，每天 03:00 由排程把日期已過、已派司機的車次標成完成。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from typing import Any

from . import ai_jobs, bot_ai, bot_apply, clock, db, drivers, guardrails, service, unassigned
from .line_send import Outgoing

# 派車配對的候選單：出車日在訊息日的前 1 天到後 3 天（P0-5；舊機器人是前天以後、不設上限，
# 同一家客戶下週的單也會被拿來配，小模型常配錯天）。出車日空白的照樣算
MATCH_LOOKBACK_DAYS = 1
MATCH_LOOKAHEAD_DAYS = 3
_FLEET_UNSET = ("未指定", "")
AUTO_CLOSE_ACTOR = "自動結案（日期已過）"
UNVERIFIED_NOTE = "未核對即結案"


def open_orders_for_matching(conn: sqlite3.Connection, today: date) -> list[dict[str, Any]]:
    """派車配對時給 AI 看的「還沒結案的單」：沒取消、沒結案，出車日是空的或在 `today`（訊息日）前 1 天到後 3 天。

    `assigned`：這張單已經有派出去、還沒跑完的司機（AI 看得到哪張已派，同一家客戶好幾張時優先配還沒派的）。"""
    marks = ", ".join("?" for _ in service.CLOSED_STATUSES)
    lives = ", ".join("?" for _ in service.LIVE_TRIP_STATUSES)
    rows = db.rows(
        conn,
        f"SELECT o.*, EXISTS (SELECT 1 FROM trips t WHERE t.order_id = o.id AND t.driver != '' "
        f"AND t.status IN ({lives})) AS assigned FROM orders o WHERE o.status NOT IN ({marks}) "
        "AND (o.ship_date IS NULL OR o.ship_date = '' OR o.ship_date BETWEEN ? AND ?) ORDER BY o.id",
        (*service.LIVE_TRIP_STATUSES, *service.CLOSED_STATUSES,
         (today - timedelta(days=MATCH_LOOKBACK_DAYS)).isoformat(),
         (today + timedelta(days=MATCH_LOOKAHEAD_DAYS)).isoformat()),
    )
    return [
        {
            "id": str(o["id"]), "date": o["ship_date"] or "", "time": o["pickup_time"], "customer": o["customer"],
            "from": o["origin"], "to": o["destination"], "qty": o["quantity_text"], "assigned": bool(o["assigned"]),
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
    outgoing: list[Outgoing] = []
    if empty is not None:
        trip_id, seq, how = empty["id"], empty["seq"], "填入待派車次"
        _write_trip(conn, empty, {**stamp, **_fleet_fill(empty, fleet)}, now)
    elif sole is not None:
        # P0-5：另一則訊息派了另一位司機，看不出是改派還是加一台車：不蓋掉原司機，新增一趟並標
        # reassigned_via_line（卡片亮「另派司機」），通知提醒對象確認
        previous = sole["driver"]
        seq = max((t["seq"] for t in trips), default=0) + 1
        trip_id = _insert_trip(conn, order, seq, {**stamp, "reassigned_via_line": 1}, fleet, now)
        how = f"新增車次，原司機「{previous}」那趟保留"
        outgoing.append(Outgoing("notify", f"{label} 原本派給 {previous}，LINE 又派給 {driver}：已新增一趟、"
                                           f"{previous} 那趟保留。請確認是改派還是加車，改派記得通知 {previous}"))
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
    if reds and not order["red_dispatch_notified"]:
        changes["red_dispatch_notified"] = 1
        outgoing.append(Outgoing("notify", f"{label} 有紅燈但已在 LINE 派給 {driver}，請盡快核對"))
    _write_order(conn, order, changes, now)
    service._sync_order_status_from_trips(conn, order_id)
    db.audit(conn, "line_dispatch", bot_apply.BOT_ACTOR,
             f"LINE 派車：車次 #{seq} 派給「{driver}」（{how}）" + ("｜派車時尚未核對" if unverified else ""),
             order_id=order_id, trip_id=trip_id)
    return f"{label}→{driver}" + (f"（另派，原司機 {previous} 那趟保留，請確認）" if previous else ""), outgoing


def _live_trips(trips: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """已經派出去、還沒跑完的車次（有司機，狀態是 dispatched／acked／in_transit）。"""
    return [t for t in trips if t["driver"] and t["status"] in service.LIVE_TRIP_STATUSES]


def _reconfirm_trip(conn: sqlite3.Connection, trip: dict[str, Any], message_id: str, now: str) -> None:
    """這則派車訊息又點名了已經派在這趟的司機（例如重貼訊息、再加一位司機）：只把 `dispatch_message_id` 改成這則訊息，
    其他欄位和母單都不動。這樣同一則訊息裡另一位司機不會把這趟當成「唯一一趟、可以改派」，
    司機回「收到」時（`driver_ack`）也找得到他最近一則派車訊息。"""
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


# ---------------------------------------------------------------- 司機回報：收到（F6 之前的確認）與結束（F6）
# 時間：`at` 是機器人處理這則訊息的當下（`clock.now_iso()`，同舊機器人的 now_()），不是 LINE 事件時間。
# 派車時間（dispatched_at）、回報時間（last_empty_at）、完成時間（completed_at）都在同一支時鐘上，面板才能直接比較先後；
# 電腦關機後補收訊息時，事件時間會比處理時間早很多，混著比會判錯。
UNASSIGNED_LIST_LIMIT = 5  # 同舊機器人 left.slice(0, 5)


def driver_ack(conn: sqlite3.Connection, driver: str, at: str) -> int:
    """司機回「收到」：把他「最近一則派車訊息」點名的那批車次、還在 `dispatched` 的改成 `acked`；回傳確認了幾趟。

    不回覆、不擋任何事（司機不回也沒關係）。呼叫端的交易負責提交；`driver` 要是名單上的本名。
    「最近一則」看派車訊息本身的先後，不看 `dispatched_at`：重貼訊息會把 `dispatch_message_id` 改成新那則，
    但 `dispatched_at` 維持第一次派車的時間（見 `_reconfirm_trip`）。排序用該則訊息在 `line_events` 的收到時間
    （同時間再比事件的寫入順序）；查不到那則訊息（直接記錄的派車）就用該批車次的最後更新時間。
    有 `dispatch_message_id` 的才算 LINE 派車；看板派的車沒有派車訊息，不在這裡確認。
    只在司機還沒跑完的車次（dispatched／acked／in_transit）裡排名：最新那批若已經確認過，就回 0，不往回確認更早的。
    取消、結案的單的車次完全不碰（取消的單，車次狀態還停在 dispatched）。
    """
    key = service._driver_key(driver)
    mine = [t for t in drivers.live_trips(conn)
            if t["dispatch_message_id"] and service._driver_key(t["driver"]) == key]
    batches: dict[str, list[dict[str, Any]]] = {}
    for trip in mine:
        batches.setdefault(trip["dispatch_message_id"], []).append(trip)
    if not batches:
        return 0
    stamps = {mid: (*_message_stamp(conn, mid, trips), max(t["id"] for t in trips)) for mid, trips in batches.items()}
    newest = max(stamps, key=stamps.__getitem__)
    now = clock.now_iso()
    touched: set[int] = set()
    count = 0
    for trip in batches[newest]:
        if trip["status"] != "dispatched":
            continue
        _write_trip(conn, trip, {"status": "acked", "acked_at": at}, now)
        db.audit(conn, "line_ack", bot_apply.BOT_ACTOR,
                 f"司機「{driver}」在 LINE 回覆收到：車次 #{trip['seq']} 已確認",
                 order_id=trip["order_id"], trip_id=trip["id"])
        touched.add(trip["order_id"])
        count += 1
    for order_id in sorted(touched):
        _bump_order(conn, order_id, now)
    return count


def _message_stamp(conn: sqlite3.Connection, message_id: str, trips: list[dict[str, Any]]) -> tuple[str, int]:
    """一則派車訊息的先後：(在 line_events 的收到時間, 事件寫入順序)；沒有那則訊息就用車次最後更新時間。"""
    row = db.one(
        conn,
        "SELECT received_at, rowid AS seq FROM line_events WHERE message_id = ? "
        "ORDER BY received_at DESC, rowid DESC LIMIT 1",
        (message_id,),
    )
    if row:
        return row["received_at"], int(row["seq"])
    return max(t["updated_at"] for t in trips), 0


def _bump_order(conn: sqlite3.Connection, order_id: int, now: str) -> None:
    """車次被機器人改了之後：母單版本 +1（看板用母單版本當樂觀鎖），再依車次狀態同步母單狀態。"""
    order = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
    if order is None:
        return
    _write_order(conn, order, {}, now)
    service._sync_order_status_from_trips(conn, order_id)


def driver_done(conn: sqlite3.Connection, driver: str, text: str, at: str, today: date) -> dict[str, Any]:
    """司機回報結束／完成／空車（F6）：先記最後空車時間，再在他今天該結的車次裡找「XX」是哪一趟。

    候選 = 這位司機、車次日期是空的或不晚於 `today`、還沒完成、母單沒結案也沒取消的車次；
    用 `bot_ai.candidates(text, …)`（不用 AI）比對客戶和地點：獨有的名稱（sure）剛好一筆、或候選只有一筆 → 那一趟
    標 `completed`（`completed_at` 寫 `at`）、母單版本 +1 並同步狀態。其他情況（對不到、對到好幾趟、只寫「空車」）
    一趟都不動，`needs_pick=True`，由看板提醒內勤點選。回傳 `{"completed": [單號], "needs_pick": bool}`。
    司機手上沒有任何可結的車次時沒東西可點，`needs_pick=False`（看板也不提醒）。
    `driver` 要是名單上的本名（`drivers.record_report` 用姓名完全比對）。
    """
    drivers.record_report(conn, driver, text, at)
    key = service._driver_key(driver)
    pool = [t for t in drivers.live_trips(conn, today) if service._driver_key(t["driver"]) == key]
    picked = _pick_trip(text, pool)
    if picked is None:
        return {"completed": [], "needs_pick": bool(pool)}
    now = clock.now_iso()
    _write_trip(conn, picked, {"status": "completed", "completed_at": at, "acked_at": picked["acked_at"] or at}, now)
    db.audit(conn, "line_driver_done", bot_apply.BOT_ACTOR,
             f"司機「{driver}」在 LINE 回報結束：車次 #{picked['seq']} 完成｜原文：{text.strip()[:60]}",
             order_id=picked["order_id"], trip_id=picked["id"])
    _bump_order(conn, picked["order_id"], now)
    return {"completed": [picked["order_no"]], "needs_pick": False}


def _pick_trip(text: str, pool: list[dict[str, Any]]) -> dict[str, Any] | None:
    """從司機的車次裡挑出 `text` 指的那一趟；不確定（沒對到、好幾趟都對得上）回 None。"""
    if not pool:
        return None
    candidates = [
        {
            "id": str(t["id"]), "date": t["trip_date"] or "", "time": t["pickup_time"], "customer": t["customer"],
            "from": t["origin"] or t["order_origin"], "to": t["destination"] or t["order_destination"],
            "qty": t["quantity_text"],
        }
        for t in pool
    ]
    found, sure = bot_ai.candidates(text, candidates, limit=len(candidates))
    chosen = next(iter(sure)) if len(sure) == 1 else (found[0]["id"] if len(found) == 1 else None)
    return next((t for t in pool if str(t["id"]) == chosen), None) if chosen is not None else None


def _today_unassigned(conn: sqlite3.Connection, today: date) -> list[dict[str, Any]]:
    """今天還沒派的趟次（還沒結案、沒取消；有一趟派了司機的單，其他沒司機的趟照樣算），不分車隊，
    依單的先後、第幾趟排（`id` 是單的編號）。查詢本身是私訊「未派」共用的 `unassigned.list_unassigned`
    （指定日期，所以不含漏派的與日期不明的）。"""
    groups = unassigned.list_unassigned(conn, today, today)
    found = [{**row, "id": row["order_id"]} for rows in groups.values() for row in rows]
    return sorted(found, key=lambda row: (row["id"], row["trip_seq"] or 0))


def unassigned_reply(conn: sqlite3.Connection, driver: str, today: date) -> str:
    """司機回報結束後，今天還有沒派的單就回這段話（同 程式碼.js:430-431，單號用看板的 #MMDD-NNN）；沒有就回空字串。"""
    left = _today_unassigned(conn, today)
    if not left:
        return ""
    lines = [
        "・" + " ".join(part for part in (o["order_no"], unassigned.trip_label(o)) if part)
        + f" {o['customer']} {o['pickup_time']} {o['origin']}"
        for o in left[:UNASSIGNED_LIST_LIMIT]
    ]
    return f"{driver} 已空車，今天還有 {len(left)} 趟沒派：\n" + "\n".join(lines)


# ---------------------------------------------------------------- 自動結案（spec 5.6.1）
def auto_close_past(today: date) -> int:
    """車次日期已過（`trip_date < today`）、狀態是 dispatched／acked／in_transit、而且有司機的車次 → `completed`；
    母單的車次全部完成就跟著 `completed`（不用先核對，沒核對的在稽核紀錄加註「未核對即結案」）。回傳結案了幾趟車次。

    日期已過但沒有司機的車次不動：那正是漏派，要留在未派清單。沒有日期、日期寫壞的車次不算「已過」；
    母單已結案或取消的車次也不碰（取消的單，車次狀態還停在 dispatched，車次沒有取消狀態）。
    spec 只免了「先核對」，看板結案的其他規矩（`service.complete_order`）照樣算：換車交接還沒完成
    （`handoff_pending_cancel_ack`）的車次、母單還有異動沒標記通知（`notify_pending`）的，都不結，
    留在看板上等人處理（不寫稽核紀錄，下次排程還會再看一次）；否則已結案的單之後再也清不掉交接標記。
    母單還有別的車次沒完成（例如回程是未來的日期）時，只結這幾趟，母單照車次狀態同步。
    車次早就全部完成（司機回報結束、看板標完成）、母單卻停在進行中的，日期都過了也一併結案（`_finished_past_orders`），
    回傳值不算它們（沒有車次被改）。
    一個交易做完：中途失敗全部復原。操作者記「自動結案（日期已過）」；跟機器人一樣不比對版本號，母單版本 +1。
    """
    live = ", ".join("?" for _ in service.LIVE_TRIP_STATUSES)
    closed = ", ".join("?" for _ in service.CLOSED_STATUSES)
    now = clock.now_iso()
    with db.transaction() as conn:
        trips = db.rows(
            conn,
            "SELECT t.*, o.verified AS order_verified FROM trips t JOIN orders o ON o.id = t.order_id "
            f"WHERE t.trip_date GLOB '{unassigned._ISO_DATE_GLOB}' AND t.trip_date < ? AND TRIM(t.driver) != '' "
            f"AND t.status IN ({live}) AND o.status NOT IN ({closed}) "
            "AND t.handoff_status != 'handoff_pending_cancel_ack' AND o.notify_pending = 0 "
            "ORDER BY t.order_id, t.seq, t.id",
            (today.isoformat(), *service.LIVE_TRIP_STATUSES, *service.CLOSED_STATUSES),
        )
        unverified: dict[int, bool] = {}  # 母單 id → 沒核對就結案（trips 已依母單排好，所以母單照順序處理）
        for trip in trips:
            unverified[trip["order_id"]] = not trip["order_verified"]
            _write_trip(conn, trip, {"status": "completed", "completed_at": now}, now)
            db.audit(conn, "auto_close", AUTO_CLOSE_ACTOR,
                     f"車次 #{trip['seq']}（{trip['trip_date']}，司機「{trip['driver']}」）日期已過，自動標為完成"
                     + (f"｜{UNVERIFIED_NOTE}" if unverified[trip["order_id"]] else ""),
                     order_id=trip["order_id"], trip_id=trip["id"])
        for order_id, no_check in unverified.items():
            _close_order_if_done(conn, order_id, no_check, now)
        # 車次早就完成（司機回報結束、看板標完成），母單卻停在進行中的：上面只挑還沒完成的車次，輪不到它們
        for order in _finished_past_orders(conn, today):
            _close_order_if_done(conn, order["id"], not order["verified"], now)
    return len(trips)


def _finished_past_orders(conn: sqlite3.Connection, today: date) -> list[dict[str, Any]]:
    """沒結案、沒取消，車次全部完成、每一趟都有日期而且都在今天以前的母單（換車交接還沒完成、異動還沒標記通知的不算，
    規矩同上面挑車次）。日期以車次的 `trip_date` 為準：回程還沒到的不結。"""
    closed = ", ".join("?" for _ in service.CLOSED_STATUSES)
    return db.rows(
        conn,
        f"SELECT o.id, o.verified FROM orders o WHERE o.status NOT IN ({closed}) AND o.notify_pending = 0 "
        "AND EXISTS (SELECT 1 FROM trips t WHERE t.order_id = o.id) "
        "AND NOT EXISTS (SELECT 1 FROM trips t WHERE t.order_id = o.id AND (t.status != 'completed' "
        f"OR t.handoff_status = 'handoff_pending_cancel_ack' OR t.trip_date IS NULL "
        f"OR NOT t.trip_date GLOB '{unassigned._ISO_DATE_GLOB}' OR t.trip_date >= ?)) "
        "ORDER BY o.id",
        (*service.CLOSED_STATUSES, today.isoformat()),
    )


def _close_order_if_done(conn: sqlite3.Connection, order_id: int, unverified: bool, now: str) -> None:
    """母單的車次都完成了就結案；還有沒完成的，只加版本號並照車次狀態同步（跟司機回報結束一樣）。"""
    order = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
    count = db.one(
        conn,
        "SELECT COUNT(*) AS total, COALESCE(SUM(status != 'completed'), 0) AS unfinished FROM trips WHERE order_id = ?",
        (order_id,),
    )
    if order is None or count is None:
        return
    if count["unfinished"]:
        _bump_order(conn, order_id, now)
        return
    _write_order(conn, order, {"status": "completed"}, now)
    db.audit(conn, "order_completed", AUTO_CLOSE_ACTOR,
             f"全部 {count['total']} 趟車次完成，母單結案（日期已過，自動結案）"
             + (f"｜{UNVERIFIED_NOTE}" if unverified else ""),
             order_id=order_id)


# ---------------------------------------------------------------- AI 工作處理程式
def handle_dispatch_job(job: dict[str, Any]) -> list[Outgoing]:
    """AI 把派車訊息對到單，再一次寫進看板（同一個交易：結案工作＋每張單的每位司機）。

    候選單的日期範圍以派車訊息送出那天為準（`ai_jobs.message_day`），AI 晚一點才配對也不會漏掉訊息當天的單。"""
    with db.reading() as conn:
        day = ai_jobs.message_day(conn, job["event_id"])
        candidates = open_orders_for_matching(conn, day)
    result = bot_ai.match_dispatch(job["text"], candidates, day)  # 要好幾秒，必須在任何寫入交易之外
    missed = [line for line in (result.get("unmatched") or []) if line.strip()]
    items: list[str] = []
    outgoing: list[Outgoing] = []
    with db.transaction() as conn:
        if not ai_jobs.finish_in(conn, job["id"], "配對中"):
            return []  # 工作已被別條路徑結案，不重複記錄
        mentioned = _mention_names(conn, job["event_id"])
        for match in result.get("matches") or []:
            try:
                order_id = int(match["order_id"])
            except (KeyError, TypeError, ValueError):
                continue  # AI 編出不存在的單號就略過（同舊機器人）
            names = _driver_names(conn, match.get("drivers") or [], mentioned)
            reconfirm_drivers(conn, order_id, names, job["message_id"])
            for name in names or [""]:
                note, messages = record_dispatch(conn, order_id, name, job["group_role"], job["message_id"])
                if note:  # 空說明＝找不到這張單，略過
                    items.append(note)
                outgoing += messages
        conn.execute("UPDATE ai_jobs SET result_note = ? WHERE id = ?", (_result_note(items, missed), job["id"]))
    return outgoing


def _mention_names(conn: sqlite3.Connection, event_id: str) -> dict[str, str]:
    """派車訊息裡 @ 到、而且司機名單有這個 LINE userId 的人：{訊息裡的暱稱（去掉 @）: 名單上的本名}。"""
    row = db.one(conn, "SELECT mentions_json FROM line_events WHERE event_id = ?", (event_id,))
    try:
        mentions = json.loads(row["mentions_json"]) if row and row["mentions_json"] else []
    except ValueError:
        return {}
    found: dict[str, str] = {}
    for item in mentions if isinstance(mentions, list) else []:
        driver = drivers.by_user_id(conn, str(item.get("user_id") or "")) if isinstance(item, dict) else None
        label = str(item.get("text") or "").lstrip("@").strip() if driver else ""
        if label:
            found[label] = driver["name"]
    return found


def _driver_names(conn: sqlite3.Connection, raw: list[str], mentioned: dict[str, str] | None = None) -> list[str]:
    """把訊息裡寫的司機對回本名；對不到就照原文記（不自動加進名單）。同一位只算一次。

    先看 LINE 的 @（`mentioned`，用 userId 對名單，P0-5）：暱稱完全一樣，或暱稱有空白、訊息切段只拿到前半段；
    再用名單的姓名或別名比對（`drivers.canonical_name`）。"""
    mentioned = mentioned or {}
    names: list[str] = []
    for name in raw:
        key = name.lstrip("@").strip()
        canonical = (mentioned.get(key)
                     or next((v for k, v in mentioned.items() if key and k.startswith(key)), "")
                     or drivers.canonical_name(conn, name))
        if canonical and canonical not in names:
            names.append(canonical)
    return names


def _result_note(items: list[str], missed: list[str]) -> str:
    """同舊機器人 applyDispatch_：`對到 #單號→司機、…；沒對到的行：…`。"""
    note = ("對到 " + "、".join(items)) if items else "沒對到單"
    return note + ("；沒對到的行：" + "｜".join(missed) if missed else "")


def _dispatch_job_failed(conn: sqlite3.Connection, job: dict[str, Any]) -> list[Outgoing]:
    """`ai_jobs.ON_ERROR['dispatch']`：派車配對失敗滿 3 次變 error。派車訊息放進收件匣並通知提醒對象
    （`bot_apply.park_event`），不能停在「已排進 AI 配對」讓人以為司機已經記上了。"""
    reason = f"派車訊息 AI 配對失敗（{str(job['error'])[:80]}）"
    return bot_apply.park_event(conn, job, f"{reason}，已放進收件匣請人工派車", reason)


ai_jobs.HANDLERS["dispatch"] = handle_dispatch_job
ai_jobs.ON_ERROR["dispatch"] = _dispatch_job_failed
