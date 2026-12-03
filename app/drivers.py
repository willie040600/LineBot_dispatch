"""司機名單：取代試算表「司機」分頁。姓名、別名、LINE userId 對照，以及最近一次空車回報。"""
from __future__ import annotations

import re
import sqlite3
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
