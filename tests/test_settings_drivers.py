"""設定（取代試算表「設定」分頁）與司機名單（取代「司機」分頁）的測試（全為虛構資料）。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import db, drivers, main, settings
from conftest import set_setting


def test_settings_defaults_and_set(isolated_db):
    assert settings.get("核對模式") == "人工核對"
    assert settings.get("LINE發話") == "關閉"
    assert settings.get("時間_今日未派") == "07:30"

    result = settings.set_many({"核對模式": "自動放行"}, "測試")
    assert settings.get("核對模式") == "自動放行"
    assert {row["key"]: row["value"] for row in result}["核對模式"] == "自動放行"

    with pytest.raises(db.AppError):
        settings.set_many({"核對模式": "亂填"}, "測試")
    with pytest.raises(db.AppError):
        settings.set_many({"不存在": "x"}, "測試")
    with pytest.raises(db.AppError):
        settings.get("不存在")
    assert settings.get("核對模式") == "自動放行"


def test_set_many_is_atomic_and_audited(isolated_db):
    with pytest.raises(db.AppError):
        settings.set_many({"LINE發話": "開啟", "時間_每日總表": "晚上十點"}, "測試")
    assert settings.get("LINE發話") == "關閉"

    settings.set_many({"LINE發話": "開啟", "時間_每日總表": "21:00"}, "測試員")
    assert settings.get("LINE發話") == "開啟"
    assert settings.get("時間_每日總表") == "21:00"
    with db.reading() as conn:
        logs = db.rows(conn, "SELECT * FROM audit_logs WHERE action = 'settings_updated'")
    assert len(logs) == 1
    assert logs[0]["actor"] == "測試員"
    assert "LINE發話" in logs[0]["detail"] and "時間_每日總表" in logs[0]["detail"]


def test_settings_validation_rules(isolated_db):
    for key, bad in [("LINE發話", "是"), ("華碩建單來源", "圖片"), ("華碩日期順延", "開啟"),
                     ("時間_收單快照", "4:30"), ("時間_未來未派", "17:30:00")]:
        with pytest.raises(db.AppError):
            settings.set_many({key: bad}, "測試")
    settings.set_many({"華碩建單來源": "文字", "華碩日期順延": "是", "華碩客戶欄": "經銷商"}, "測試")
    assert settings.get("華碩建單來源") == "文字"
    assert settings.get("華碩日期順延") == "是"
    assert settings.get("華碩客戶欄") == "經銷商"


def test_list_all_has_description(isolated_db):
    items = settings.list_all()
    assert [item["key"] for item in items] == list(settings.DEFAULTS)
    by_key = {item["key"]: item for item in items}
    assert by_key["核對模式"]["value"] == "人工核對"
    assert "自動放行" in by_key["核對模式"]["description"]
    assert all(item["description"] for item in items)


def test_get_accepts_conn(isolated_db):
    set_setting("核對模式", "自動放行")
    with db.reading() as conn:
        assert settings.get("核對模式", conn) == "自動放行"
        assert settings.get("LINE發話", conn) == "關閉"


def test_ids_split(isolated_db):
    set_setting("派車人ID", "U1, U2，U3")
    assert settings.ids("派車人ID") == ["U1", "U2", "U3"]
    assert settings.ids("提醒對象ID") == []
    with db.reading() as conn:
        assert settings.ids("派車人ID", conn) == ["U1", "U2", "U3"]


def test_canonical_name_by_alias(isolated_db):
    drivers.create_driver({"name": "測試阿明", "aliases": "阿明,明哥"})
    with db.reading() as conn:
        assert drivers.canonical_name(conn, "@明哥") == "測試阿明"
        assert drivers.canonical_name(conn, "阿明") == "測試阿明"
        assert drivers.canonical_name(conn, " 測試阿明 ") == "測試阿明"
        assert drivers.canonical_name(conn, "不認識") == "不認識"
        assert drivers.canonical_name(conn, "") == ""
        assert drivers.canonical_name(conn, "@") == ""


def test_canonical_name_alias_separators(isolated_db):
    drivers.create_driver({"name": "測試小華", "aliases": "華仔，小華哥、華華"})
    with db.reading() as conn:
        for alias in ("華仔", "小華哥", "華華"):
            assert drivers.canonical_name(conn, alias) == "測試小華"


def test_ensure_and_by_user_id(isolated_db):
    with db.transaction() as conn:
        first = drivers.ensure(conn, "測試大雄", "Uaaa")
        again = drivers.ensure(conn, "別的名字", "Uaaa")
        assert again["id"] == first["id"] and again["name"] == "測試大雄"
        no_user = drivers.ensure(conn, "測試靜香")
        assert no_user["line_user_id"] == ""
        filled = drivers.ensure(conn, "測試靜香", "Ubbb")
        assert filled["id"] == no_user["id"] and filled["line_user_id"] == "Ubbb"
        kept = drivers.ensure(conn, "測試靜香", "Uccc")
        assert kept["line_user_id"] == "Ubbb"
    with db.reading() as conn:
        assert drivers.by_user_id(conn, "Uaaa")["name"] == "測試大雄"
        assert drivers.by_user_id(conn, "Ubbb")["name"] == "測試靜香"
        assert drivers.by_user_id(conn, "Unone") is None
        assert drivers.by_user_id(conn, "") is None
        assert len(db.rows(conn, "SELECT id FROM drivers")) == 2


def test_record_report(isolated_db):
    drivers.create_driver({"name": "測試阿明"})
    with db.transaction() as conn:
        drivers.record_report(conn, "測試阿明", "空車回桃園", "2026-12-03T15:20:00+08:00")
    listed = {row["name"]: row for row in drivers.list_drivers()}
    assert listed["測試阿明"]["last_empty_at"] == "2026-12-03T15:20:00+08:00"
    assert listed["測試阿明"]["last_report_text"] == "空車回桃園"


def test_settings_and_drivers_api(isolated_db):
    with TestClient(main.app) as client:
        body = client.get("/api/settings").json()
        by_key = {item["key"]: item for item in body["settings"]}
        assert by_key["核對模式"]["value"] == "人工核對"

        response = client.put("/api/settings", json={"values": {"核對模式": "自動放行"}, "actor": "測試"})
        assert response.status_code == 200
        body = client.get("/api/settings").json()
        assert {item["key"]: item["value"] for item in body["settings"]}["核對模式"] == "自動放行"

        assert client.put("/api/settings", json={"values": {"核對模式": "亂填"}, "actor": "測試"}).status_code == 400
        assert client.put("/api/settings", json={"values": {"不存在": "x"}, "actor": "測試"}).status_code == 400

        created = client.post("/api/drivers", json={"name": "測試阿明", "aliases": "阿明", "fleet": "大車"})
        assert created.status_code == 201
        driver = created.json()
        assert driver["name"] == "測試阿明" and driver["fleet"] == "大車" and driver["active"] == 1
        assert client.post("/api/drivers", json={"name": "測試阿明"}).status_code == 409

        patched = client.patch(f"/api/drivers/{driver['id']}", json={"area": "桃園", "active": False})
        assert patched.status_code == 200
        assert patched.json()["area"] == "桃園" and patched.json()["active"] == 0
        assert patched.json()["name"] == "測試阿明"
        assert client.patch("/api/drivers/9999", json={"area": "x"}).status_code == 404

        other = client.post("/api/drivers", json={"name": "測試阿華"}).json()
        assert client.patch(f"/api/drivers/{other['id']}", json={"name": "測試阿明"}).status_code == 409

        listing = client.get("/api/drivers").json()
        assert [row["name"] for row in listing["drivers"]] == ["測試阿明", "測試阿華"]


def test_create_driver_requires_name(isolated_db):
    with pytest.raises(db.AppError):
        drivers.create_driver({"name": "  "})
