"""司機名單：取代試算表「司機」分頁。姓名、別名、LINE userId 對照，以及最近一次空車回報。"""
from __future__ import annotations

import re
import sqlite3
from datetime import date
from typing import Any

from . import clock, db

_ALIAS_SPLIT = re.compile(r"[,，、]")
_TEXT_FIELDS = ("aliases", "line_user_id", "fleet", "area")


def _aliases(text: str) -> list[str]:
    return [part.strip() for part in _ALIAS_SPLIT.split(text or "") if part.strip()]


def canonical_name(conn: sqlite3.Connection, name: str) -> str:
    """把 LINE 上的稱呼（可帶開頭的 @）用姓名或別名對回司機本名；對不到就照原文。"""
    name = (name or "").strip()
    if name.startswith("@"):
        name = name[1:].strip()
    if not name:
        return ""
    for row in db.rows(conn, "SELECT name, aliases FROM drivers ORDER BY id"):
        if row["name"] == name or name in _aliases(row["aliases"]):
            return row["name"]
    return name


def by_user_id(conn: sqlite3.Connection, user_id: str) -> dict[str, Any] | None:
    if not user_id:
        return None
    return db.one(conn, "SELECT * FROM drivers WHERE line_user_id = ? ORDER BY id LIMIT 1", (user_id,))


def ensure(conn: sqlite3.Connection, name: str, user_id: str = "") -> dict[str, Any]:
    """依 userId、再依姓名找司機；都沒有就建檔（第一次在群組出現的人）。"""
    name = (name or "").strip()
    found = by_user_id(conn, user_id)
    if found:
        return found
    found = db.one(conn, "SELECT * FROM drivers WHERE name = ?", (name,)) if name else None
    if found:
        if user_id and not found["line_user_id"]:
            db.update(conn, "drivers", found["id"], {"line_user_id": user_id, "updated_at": clock.now_iso()})
            found = db.one(conn, "SELECT * FROM drivers WHERE id = ?", (found["id"],))
        return found  # type: ignore[return-value]
    if not name:
        raise db.AppError("司機姓名不可空白。", code="DRIVER_NAME_REQUIRED")
    now = clock.now_iso()
    driver_id = db.insert(conn, "drivers", {
        "name": name, "line_user_id": user_id, "active": 1, "created_at": now, "updated_at": now,
    })
    return db.one(conn, "SELECT * FROM drivers WHERE id = ?", (driver_id,))  # type: ignore[return-value]


def record_report(conn: sqlite3.Connection, name: str, text: str, at: str) -> None:
    """司機回報空車：記下時間與原文。名單裡沒有這個人就不動。"""
    conn.execute(
        "UPDATE drivers SET last_empty_at = ?, last_report_text = ?, updated_at = ? WHERE name = ?",
        (at, text, clock.now_iso(), name),
    )


def live_trips(conn: sqlite3.Connection, due_by: date | None = None) -> list[dict[str, Any]]:
    """司機手上還沒跑完的車次（有司機、狀態 dispatched／acked／in_transit），附母單的單號、客戶、取貨時間、貨量。

    母單已結案、封存或取消的不算：取消的單，車次狀態會停在 dispatched／acked（車次沒有取消狀態），不能再去動它。
    `due_by` 有值時只留「車次日期是空的、或不晚於這一天」的：未來的車次還輪不到司機回報結束。
    """
    from . import service  # 避免循環匯入（service → line_ingest → bot_router → drivers）

    live, closed = service.LIVE_TRIP_STATUSES, service.CLOSED_STATUSES
    sql = f"""
        SELECT t.*, o.order_no, o.customer, o.pickup_time, o.quantity_text,
               o.origin AS order_origin, o.destination AS order_destination
        FROM trips t JOIN orders o ON o.id = t.order_id
        WHERE TRIM(t.driver) != '' AND t.status IN ({_marks(live)}) AND o.status NOT IN ({_marks(closed)})"""
    args: list[Any] = [*live, *closed]
    if due_by is not None:
        sql += " AND (t.trip_date IS NULL OR t.trip_date = '' OR t.trip_date <= ?)"
        args.append(due_by.isoformat())
    return db.rows(conn, sql + " ORDER BY t.id", args)


def _marks(values: tuple[str, ...]) -> str:
    return ", ".join("?" for _ in values)


def board_view(today: date) -> list[dict[str, Any]]:
    """司機面板：每位（啟用中的）司機今天幾趟、最後一次回報空車、還沒結案的車次，依最後回報時間排（新的在前）。

    `needs_pick`＝畫面要提醒「司機 X 回報結束，請點選完成哪一趟」。它不另存，每次由資料推出來
    （看板、LINE 或自動結案完成車次都會自然清掉，不用到處補程式）：今天回報過、回報當時手上有還沒結案的車次、
    而且回報之後這位司機沒有任何一趟完成。所有時間都是機器人處理訊息當下的時間（同一支時鐘，可以直接比較）。
    - 回報當時就沒有車次：沒東西可點，不提醒；之後才派的車次也不算「他結束的那一趟」（派車時間晚於回報）。
    - 回報之後完成的車次：看 `completed_at`（機器人或自動結案寫的），沒有就看 `updated_at`（看板標完成時不寫 completed_at）；
      已結案（completed／archived）的單的完成車次也算，只有取消的單不算。
    """
    from . import service  # 避免循環匯入

    day, closed = today.isoformat(), service.CLOSED_STATUSES
    with db.reading() as conn:
        people = db.rows(conn, "SELECT * FROM drivers WHERE active = 1 ORDER BY id")
        live = live_trips(conn, today)
        dated = db.rows(
            conn,
            "SELECT t.driver FROM trips t JOIN orders o ON o.id = t.order_id "
            f"WHERE t.trip_date = ? AND TRIM(t.driver) != '' AND o.status NOT IN ({_marks(closed)})",
            (day, *closed),
        )
        finished = db.rows(
            conn,
            "SELECT t.driver, COALESCE(t.completed_at, t.updated_at) AS done_at FROM trips t "
            "JOIN orders o ON o.id = t.order_id "
            "WHERE t.status = 'completed' AND TRIM(t.driver) != '' AND o.status != 'cancelled'",
        )

    open_by: dict[str, list[dict[str, Any]]] = {}
    for trip in live:
        open_by.setdefault(service._driver_key(trip["driver"]), []).append(trip)
    count_today: dict[str, int] = {}
    for trip in dated:
        key = service._driver_key(trip["driver"])
        count_today[key] = count_today.get(key, 0) + 1
    last_done: dict[str, str] = {}
    for trip in finished:
        key = service._driver_key(trip["driver"])
        last_done[key] = max(last_done.get(key, ""), trip["done_at"])

    view = []
    for person in people:
        key = service._driver_key(person["name"])
        open_trips = open_by.get(key, [])
        reported = person["last_empty_at"]
        existing = [t for t in open_trips if not t["dispatched_at"] or t["dispatched_at"] <= (reported or "")]
        needs_pick = bool(
            reported and reported[:10] == day and existing and last_done.get(key, "") < reported
        )
        view.append({
            "name": person["name"], "fleet": person["fleet"], "area": person["area"],
            "trips_today": count_today.get(key, 0),
            "last_empty_at": reported, "last_report_text": person["last_report_text"],
            "needs_pick": needs_pick,
            "open_trips": [
                {"trip_id": t["id"], "order_id": t["order_id"], "order_no": t["order_no"],
                 "customer": t["customer"], "destination": t["destination"] or t["order_destination"]}
                for t in open_trips
            ],
        })
    view.sort(key=lambda row: row["last_empty_at"] or "", reverse=True)  # 沒回報過的排最後；同時間維持名單順序
    return view


def list_drivers() -> list[dict[str, Any]]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM drivers ORDER BY id")


def _clean(data: dict[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    if "name" in data:
        name = (data["name"] or "").strip()
        if not name:
            raise db.AppError("司機姓名不可空白。", code="DRIVER_NAME_REQUIRED")
        values["name"] = name
    for field in _TEXT_FIELDS:
        if field in data:
            values[field] = (data[field] or "").strip()
    if "active" in data:
        values["active"] = 1 if data["active"] else 0
    return values


def _check_name_free(conn: sqlite3.Connection, name: str, own_id: int | None = None) -> None:
    clash = db.one(conn, "SELECT id FROM drivers WHERE name = ?", (name,))
    if clash and clash["id"] != own_id:
        raise db.ConflictError(f"司機「{name}」已經在名單裡。", code="DRIVER_EXISTS")


def create_driver(data: dict[str, Any]) -> dict[str, Any]:
    values = _clean(data)
    if "name" not in values:
        raise db.AppError("司機姓名不可空白。", code="DRIVER_NAME_REQUIRED")
    with db.transaction() as conn:
        _check_name_free(conn, values["name"])
        now = clock.now_iso()
        driver_id = db.insert(conn, "drivers", {
            "aliases": "", "line_user_id": "", "fleet": "", "area": "", "active": 1,
            **values, "created_at": now, "updated_at": now,
        })
        return db.one(conn, "SELECT * FROM drivers WHERE id = ?", (driver_id,))  # type: ignore[return-value]


def update_driver(driver_id: int, data: dict[str, Any]) -> dict[str, Any]:
    values = _clean(data)
    with db.transaction() as conn:
        current = db.one(conn, "SELECT * FROM drivers WHERE id = ?", (driver_id,))
        if not current:
            raise db.NotFoundError("找不到這位司機。", code="DRIVER_NOT_FOUND")
        if "name" in values:
            _check_name_free(conn, values["name"], driver_id)
        if values:
            db.update(conn, "drivers", driver_id, {**values, "updated_at": clock.now_iso()})
        return db.one(conn, "SELECT * FROM drivers WHERE id = ?", (driver_id,))  # type: ignore[return-value]
