"""排程、定時提醒、每日總表、自動結案與清理（F4、F5、F9、spec 5.6.1、5.11；全為虛構資料）。

日期固定在 2026-12-03（週四）前後，不管哪天跑測試結果都一樣；`tick(now)` 直接給假的時間，不用等。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import ai_jobs, clock, db, dispatch, line_send, main, reminders, scheduler, service, settings
from conftest import set_setting

WED = date(2026, 12, 2)
THU = date(2026, 12, 3)  # 「今天」
FRI = date(2026, 12, 4)
SAT = date(2026, 12, 5)
SUN = date(2026, 12, 6)
MON = date(2026, 12, 7)
AUTO_CLOSE_ACTOR = "自動結案（日期已過）"
CATCH_UP_JOBS = frozenset(scheduler.CATCH_UP_JOBS)


@pytest.fixture(autouse=True)
def _no_catch_up(monkeypatch):
    """大部分 tick 測試只看某一個工作在它的時間跑不跑：關掉「錯過補跑」，免得 03:00 的自動結案在之後的時間點補跑混進結果。
    測補跑的測試用 `catch_up` fixture 打開。"""
    monkeypatch.setattr(scheduler, "CATCH_UP_JOBS", set())


@pytest.fixture()
def catch_up(monkeypatch):
    monkeypatch.setattr(scheduler, "CATCH_UP_JOBS", set(CATCH_UP_JOBS))


def at(day: date, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=clock.TAIPEI)


def iso(day: date) -> str:
    return day.isoformat()


def make_order(**changes) -> dict:
    data = {
        "customer": "測試客戶甲", "origin": "測試甲倉", "destination": "測試乙倉", "ship_date": iso(THU),
        "stated_weight": 100, "stated_pieces": 2,
    }
    return service.create_order({**data, **changes})


def verified_order(**changes) -> dict:
    order = make_order(**changes)
    return service.verify_order(order["id"], order["version"])


def set_status(order_id: int, status: str) -> None:
    with db.transaction() as conn:
        db.update(conn, "orders", order_id, {"status": status})


def dispatch_to(order_id: int, driver: str = "測試阿明", fleet: str = "大車") -> None:
    with db.transaction() as conn:
        dispatch.record_dispatch(conn, order_id, driver, fleet, "m-direct")


def add_trip(order_id: int, *, trip_date: str | None, status: str = "dispatched", driver: str = "測試阿明",
             leg_type: str = "outbound") -> int:
    """直接寫一趟車次（測試各種狀態、日期、司機的組合）。"""
    now = clock.now_iso()
    with db.transaction() as conn:
        seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM trips WHERE order_id = ?", (order_id,)).fetchone()[0]
        return db.insert(conn, "trips", {
            "order_id": order_id, "seq": seq, "leg_type": leg_type, "trip_date": trip_date, "driver": driver,
            "status": status, "created_at": now, "updated_at": now,
        })


def get_order(order_id: int) -> dict:
    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,))
    assert row
    return row


def trips_of(order_id: int) -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM trips WHERE order_id = ? ORDER BY seq, id", (order_id,))


def audits(order_id: int, action: str = "") -> list[dict]:
    sql, args = "SELECT * FROM audit_logs WHERE order_id = ?", [order_id]
    if action:
        sql, args = sql + " AND action = ?", [*args, action]
    with db.reading() as conn:
        return db.rows(conn, sql + " ORDER BY id", args)


def runs() -> dict[str, str]:
    with db.reading() as conn:
        return {row["name"]: row["last_run_date"] for row in db.rows(conn, "SELECT * FROM scheduler_runs")}


def outbox() -> list[dict]:
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM line_outbox ORDER BY id")


def snapshot_count() -> int:
    with db.reading() as conn:
        return db.one(conn, "SELECT COUNT(*) AS n FROM snapshots")["n"]


# ================================================================ 排程：tick
def test_tick_runs_once_in_window(isolated_db):
    assert scheduler.tick(at(THU, 7, 31)) == ["remind_today"]
    assert runs()["remind_today"] == iso(THU)

    assert scheduler.tick(at(THU, 7, 35)) == []  # 今天跑過了，不重跑


def test_job_runs_again_the_next_day(isolated_db):
    assert scheduler.tick(at(WED, 7, 31)) == ["remind_today"]
    assert scheduler.tick(at(THU, 7, 31)) == ["remind_today"]  # 昨天跑過，不影響今天

    assert runs()["remind_today"] == iso(THU)


def test_missed_job_not_backfilled(isolated_db, catch_up):
    make_order(ship_date=iso(WED))  # 有一張昨天沒派的單：如果跑了就會發出提醒

    assert "remind_today" not in scheduler.tick(at(THU, 9, 0))  # 7:30 的提醒已經錯過 90 分鐘

    assert runs()["remind_today"] == iso(THU)  # 只記錄，不執行
    assert outbox() == []
    assert scheduler.tick(at(THU, 9, 5)) == []


def test_auto_close_catches_up_after_the_computer_was_asleep_at_0300(isolated_db, catch_up):
    """final review Important 5：筆電夜裡睡眠，03:00 的自動結案錯過了；開機後第一次檢查就補跑（它不發訊息，可以晚做）。"""
    order = make_order(ship_date=iso(WED))
    dispatch_to(order["id"])

    assert scheduler.tick(at(THU, 9, 0)) == ["auto_close", "backup"]

    assert get_order(order["id"])["status"] == "completed"
    assert runs()["auto_close"] == iso(THU)
    assert scheduler.tick(at(THU, 9, 5)) == []  # 今天補跑過了，不重跑


def test_cleanup_catches_up_later_on_sunday(isolated_db, catch_up):
    add_old_outbox_row()
    with db.transaction() as conn:  # 自動結案、備份今天已經跑過，只看清理
        conn.executemany("INSERT INTO scheduler_runs (name, last_run_date) VALUES (?, ?)",
                         [("auto_close", iso(SUN)), ("backup", iso(SUN))])

    assert scheduler.tick(at(SUN, 14, 0)) == ["cleanup"]  # 週日 03:10 電腦沒開，下午開機才補跑

    assert outbox() == []
    assert scheduler.tick(at(SUN, 14, 1)) == []


def test_catch_up_never_applies_to_reminders(isolated_db, catch_up):
    make_order(ship_date=iso(WED))  # 有沒派的單：提醒要是跑了就會發出去
    ran = scheduler.tick(at(THU, 23, 0))  # 一整天都沒開機，晚上 11 點才開

    assert set(ran) == {"auto_close", "backup"}  # 只有自動結案、備份補跑；清理週四不跑
    assert outbox() == []
    assert {"remind_today", "snapshot", "check_asus", "remind_upcoming", "daily_summary"} <= set(runs())


@pytest.mark.parametrize("hour, minute, second, expected", [
    (7, 29, 59, False),  # 還沒到
    (7, 30, 0, True),  # 時間 ≤ now
    (7, 39, 59, True),
    (7, 40, 0, False),  # now < 時間 + 10 分鐘
])
def test_window_is_ten_minutes_from_the_scheduled_time(isolated_db, hour, minute, second, expected):
    assert ("remind_today" in scheduler.tick(at(THU, hour, minute, second))) is expected
    if hour == 7 and minute == 29:
        assert "remind_today" not in runs()  # 還沒到的不記錄，等時間到了還能跑
    else:
        assert "remind_today" in runs()


def test_reminder_time_setting_respected(isolated_db):
    set_setting("時間_今日未派", "08:00")

    assert scheduler.tick(at(THU, 7, 31)) == []  # 設定改到 08:00，07:31 不跑
    assert "remind_today" not in runs()
    assert scheduler.tick(at(THU, 8, 1)) == ["remind_today"]


def test_bad_time_setting_falls_back_to_the_default(isolated_db):
    set_setting("時間_今日未派", "早上")  # 直接寫進資料庫的壞值（設定頁擋得住，這裡是保險）

    assert scheduler.tick(at(THU, 7, 31)) == ["remind_today"]  # 退回預設 07:30


@pytest.mark.parametrize("value, expected", [
    ("07:30", (7, 30)), ("00:00", (0, 0)), ("23:59", (23, 59)),
    ("24:00", None), ("07:60", None), ("7:30", None), ("早上", None), ("", None), ("07:30 ", None),
])
def test_parse_hhmm_is_shared_by_the_settings_page_and_the_scheduler(value, expected):
    assert settings.parse_hhmm(value) == expected


def test_each_job_runs_at_its_own_time(isolated_db):
    names = {
        (3, 2): "auto_close", (3, 21): "backup", (7, 31): "remind_today", (16, 31): "snapshot", (16, 46): "check_asus",
        (17, 31): "remind_upcoming", (22, 1): "daily_summary",
    }
    for (hour, minute), name in names.items():
        assert scheduler.tick(at(THU, hour, minute)) == [name]
    assert set(runs()) == {*names.values(), "cleanup"}  # cleanup 週四不跑，但記成這天處理過了


def test_snapshot_job_creates_snapshot(isolated_db):
    make_order()
    assert snapshot_count() == 0

    assert scheduler.tick(at(THU, 16, 31)) == ["snapshot"]

    assert snapshot_count() == 1
    with db.reading() as conn:
        snap = db.one(conn, "SELECT * FROM snapshots")
    assert (snap["captured_by"], snap["order_count"]) == ("排程", 1)


def test_check_asus_weekend_silent(isolated_db):
    with clock.at("2026-12-05T10:00:00"):  # 週六建的華碩單，還沒轉
        make_order(customer="華碩經銷甲", ship_date=iso(MON), source_group_role="華碩")

    assert reminders.check_asus(SAT) == []
    assert reminders.check_asus(SUN) == []
    assert scheduler.tick(at(SAT, 16, 46)) == []  # 排程在週末也不跑，但記成處理過了
    assert runs()["check_asus"] == iso(SAT)
    assert outbox() == []
    assert scheduler.tick(at(FRI, 16, 46)) == ["check_asus"]  # 平日照常


def add_old_outbox_row() -> None:
    with db.transaction() as conn:
        db.insert(conn, "line_outbox", {
            "kind": "push", "target": "U1", "text": "舊的推播", "status": "muted",
            "created_at": at(THU - timedelta(days=100), 9, 0).isoformat(),
        })


def test_cleanup_runs_on_sunday(isolated_db):
    add_old_outbox_row()

    assert scheduler.tick(at(SUN, 3, 11)) == ["cleanup"]

    assert outbox() == []


def test_cleanup_is_skipped_on_other_days_but_recorded(isolated_db):
    add_old_outbox_row()

    assert scheduler.tick(at(MON, 3, 11)) == []  # 週一 03:10 的清理不跑，只記錄

    assert runs()["cleanup"] == iso(MON)
    assert len(outbox()) == 1


def test_auto_close_job_runs_at_0300(isolated_db):
    order = make_order(ship_date=iso(WED))
    dispatch_to(order["id"])

    assert scheduler.tick(at(THU, 3, 2)) == ["auto_close"]

    assert get_order(order["id"])["status"] == "completed"


def test_job_exception_is_logged_and_still_recorded(isolated_db, monkeypatch, caplog):
    seen = []

    def boom(today):
        seen.append("boom")
        raise RuntimeError("壞掉了")

    def fine(today):
        seen.append("fine")
        return []

    monkeypatch.setattr(scheduler, "JOBS", [("boom", "07:30", False, boom), ("fine", "07:30", False, fine)])
    with caplog.at_level(logging.ERROR, logger="app.scheduler"):
        assert scheduler.tick(at(THU, 7, 31)) == ["boom", "fine"]  # 一個壞了，另一個照跑

    assert seen == ["boom", "fine"]
    assert "boom" in caplog.text and "壞掉了" in caplog.text
    assert runs() == {"boom": iso(THU), "fine": iso(THU)}
    assert scheduler.tick(at(THU, 7, 32)) == []  # 壞掉的也記成已跑，不會每 30 秒重試一次


def test_tick_delivers_reminder_after_the_job(isolated_db):
    set_setting("提醒對象ID", "Uboss-1")
    order = make_order(ship_date=iso(WED))

    scheduler.tick(at(THU, 7, 31))

    [row] = outbox()
    assert (row["kind"], row["target"], row["status"]) == ("push", "Uboss-1", "muted")  # LINE發話預設關閉：只記錄
    assert "今天和之前還有 1 趟沒派" in row["text"] and order["order_no"] in row["text"]


def test_tick_without_recipients_leaves_a_not_configured_row(isolated_db):
    make_order(ship_date=iso(WED))

    scheduler.tick(at(THU, 7, 31))

    [row] = outbox()
    assert (row["kind"], row["status"]) == ("notify", "not_configured")


def test_tick_delivers_outside_any_transaction(isolated_db, monkeypatch):
    make_order(ship_date=iso(WED))
    delivered: list[list[line_send.Outgoing]] = []

    def fake_deliver(msgs):
        with db.transaction() as conn:  # tick 若還握著寫入交易，這裡會被鎖住
            conn.execute("SELECT 1")
        delivered.append(msgs)

    monkeypatch.setattr(line_send, "deliver", fake_deliver)

    scheduler.tick(at(THU, 7, 31))

    [[msg]] = delivered
    assert msg.kind == "notify"


def test_delivery_failure_does_not_break_tick(isolated_db, monkeypatch, caplog):
    make_order(ship_date=iso(WED))

    def broken(msgs):
        raise RuntimeError("LINE 當機")

    monkeypatch.setattr(line_send, "deliver", broken)
    with caplog.at_level(logging.ERROR, logger="app.scheduler"):
        assert scheduler.tick(at(THU, 7, 31)) == ["remind_today"]

    assert "LINE 當機" in caplog.text
    assert runs()["remind_today"] == iso(THU)


def test_only_auto_close_cleanup_and_backup_catch_up():
    assert CATCH_UP_JOBS == {"auto_close", "cleanup", "backup"}  # 提醒類的工作錯過不補發（spec 5.11）


def test_daily_backup_runs_at_0320_and_catches_up(isolated_db, catch_up):
    with db.transaction() as conn:  # 只看備份
        conn.executemany("INSERT INTO scheduler_runs (name, last_run_date) VALUES (?, ?)",
                         [("auto_close", iso(THU)), ("cleanup", iso(THU))])

    assert scheduler.tick(at(THU, 3, 19)) == []
    assert scheduler.tick(at(THU, 9, 0)) == ["backup"]  # 03:20 電腦睡著，開機後補做

    assert (db.backups_dir() / f"daily_{THU:%Y%m%d}.db").exists()
    assert scheduler.tick(at(THU, 9, 5)) == []


def test_daily_backup_is_a_readable_copy_without_a_leftover_partial(isolated_db):
    make_order()

    target = db.daily_backup(THU)

    assert target.name == f"daily_{THU:%Y%m%d}.db"
    assert not list(db.backups_dir().glob("*.partial"))
    copy = sqlite3.connect(target)
    try:
        assert copy.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
    finally:
        copy.close()


def test_daily_backup_keeps_only_the_newest_30(isolated_db):
    folder = db.backups_dir()
    folder.mkdir(parents=True, exist_ok=True)
    for n in range(1, 32):  # 舊的 31 份：12/01～12/31（上一年）
        (folder / f"daily_202512{n:02d}.db").write_bytes(b"")
    keep = folder / "before_reset_20251201_000000_000000.db"
    keep.write_bytes(b"")

    db.daily_backup(THU)

    names = sorted(p.name for p in folder.glob("daily_*.db"))
    assert len(names) == db.DAILY_BACKUP_KEEP
    assert names[-1] == f"daily_{THU:%Y%m%d}.db"
    assert "daily_20251201.db" not in names and "daily_20251202.db" not in names
    assert keep.exists()  # 重設前的備份不算在每日備份裡


def test_backup_failure_leaves_no_finished_looking_file(isolated_db, monkeypatch):
    real_connect = db.connect

    class Broken:
        def backup(self, destination):
            raise sqlite3.OperationalError("disk I/O error")

        def close(self):
            pass

    monkeypatch.setattr(db, "connect", lambda *a, **k: Broken())
    with pytest.raises(sqlite3.OperationalError):
        db.daily_backup(THU)
    monkeypatch.setattr(db, "connect", real_connect)

    assert not (db.backups_dir() / f"daily_{THU:%Y%m%d}.db").exists()
    assert not list(db.backups_dir().glob("*.partial"))


def test_jobs_table_matches_the_spec(isolated_db):
    table = {name: (when, weekdays_only) for name, when, weekdays_only, _fn in scheduler.JOBS}
    assert table == {
        "remind_today": ("時間_今日未派", False),
        "snapshot": ("時間_收單快照", False),
        "check_asus": ("時間_華碩核對", True),
        "remind_upcoming": ("時間_未來未派", False),
        "daily_summary": ("時間_每日總表", False),
        "auto_close": ("03:00", False),
        "cleanup": ("03:10", False),
        "backup": ("03:20", False),
    }


# ================================================================ 排程：執行緒
def scheduler_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "scheduler" and t.is_alive()]


def wait_for(condition, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def test_runner_ticks_with_the_clock_and_stops_promptly(isolated_db, monkeypatch):
    ticks: list[datetime] = []
    monkeypatch.setattr(scheduler, "tick", lambda now: ticks.append(now) or [])
    runner = scheduler.SchedulerRunner(interval_seconds=0.02)
    runner.start()
    runner.start()  # 重複啟動只會有一條執行緒
    try:
        assert len(scheduler_threads()) == 1
        assert wait_for(lambda: len(ticks) >= 3)
    finally:
        started = time.monotonic()
        runner.stop()
    assert time.monotonic() - started < 3.0
    assert scheduler_threads() == []
    assert all(t.tzinfo is not None for t in ticks)  # 用 clock.now()（台北時間），不是裸的 datetime.now()
    runner.stop()  # 沒在跑時再停也不出錯


def test_stop_wakes_a_long_wait_immediately(isolated_db, monkeypatch):
    monkeypatch.setattr(scheduler, "tick", lambda now: [])
    runner = scheduler.SchedulerRunner(interval_seconds=60.0)
    runner.start()
    assert wait_for(lambda: len(scheduler_threads()) == 1)
    started = time.monotonic()
    runner.stop()
    assert time.monotonic() - started < 3.0  # 等待用 Event.wait，不必等滿 60 秒
    assert scheduler_threads() == []


def test_runner_survives_an_error_in_tick(isolated_db, monkeypatch, caplog):
    calls: list[int] = []

    def flaky(now):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("資料庫暫時鎖住")
        return []

    monkeypatch.setattr(scheduler, "tick", flaky)
    runner = scheduler.SchedulerRunner(interval_seconds=0.02)
    with caplog.at_level(logging.ERROR, logger="app.scheduler"):
        runner.start()
        try:
            assert wait_for(lambda: len(calls) >= 3)  # 第一次丟例外之後還繼續跑
        finally:
            runner.stop()
    assert "資料庫暫時鎖住" in caplog.text


def test_module_start_and_stop_manage_one_thread(isolated_db, monkeypatch):
    monkeypatch.setattr(scheduler, "tick", lambda now: [])
    scheduler.start()
    scheduler.start()
    try:
        assert len(scheduler_threads()) == 1
    finally:
        scheduler.stop()
    assert scheduler_threads() == []
    scheduler.stop()


def test_lifespan_starts_scheduler_after_ai_jobs_and_stops_it_first(isolated_db, monkeypatch):
    calls: list[str] = []
    monkeypatch.setenv("TAISONG_BACKGROUND", "1")
    for module, name in ((ai_jobs, "ai_jobs"), (scheduler, "scheduler")):
        for action in ("start", "stop"):
            monkeypatch.setattr(module, action, lambda label=f"{name}.{action}": calls.append(label))

    with TestClient(main.app):
        assert calls == ["ai_jobs.start", "scheduler.start"]

    assert calls == ["ai_jobs.start", "scheduler.start", "scheduler.stop", "ai_jobs.stop"]


def test_lifespan_runs_the_scheduler_thread_and_joins_it_on_shutdown(isolated_db, monkeypatch):
    monkeypatch.setenv("TAISONG_BACKGROUND", "1")
    monkeypatch.setattr(scheduler, "tick", lambda now: [])

    with TestClient(main.app):
        assert len(scheduler_threads()) == 1

    assert scheduler_threads() == []


def test_lifespan_does_not_start_scheduler_when_background_is_off(isolated_db, monkeypatch):
    calls: list[str] = []  # isolated_db 已經設了 TAISONG_BACKGROUND=0
    monkeypatch.setattr(scheduler, "start", lambda: calls.append("scheduler.start"))
    monkeypatch.setattr(scheduler, "stop", lambda: calls.append("scheduler.stop"))

    with TestClient(main.app):
        pass

    assert calls == ["scheduler.stop"]  # 沒啟動也可以呼叫 stop


# ================================================================ 提醒：今天和之前、未來 3 天
def test_remind_today_lists_overdue_and_no_date(isolated_db):
    overdue = make_order(customer="昨日客戶", ship_date=iso(WED), pickup_time="09:00")
    today = make_order(customer="今日客戶", missing_fields="重量")
    no_date = make_order(customer="無日期客戶", ship_date=None, origin="", destination="")
    tomorrow = make_order(customer="明日客戶", ship_date=iso(FRI))
    dispatched = make_order(customer="已派客戶")
    dispatch_to(dispatched["id"])
    cancelled = make_order(customer="取消客戶")
    set_status(cancelled["id"], "cancelled")

    [msg] = reminders.remind_today(THU)

    assert msg.kind == "notify"
    assert msg.text == (
        "今天和之前還有 2 趟沒派：\n"
        f"・12/02 {overdue['order_no']} 昨日客戶 09:00 測試甲倉 → 測試乙倉\n"
        f"・12/03 {today['order_no']} 今日客戶 測試甲倉 → 測試乙倉（缺重量）\n"
        "\n"
        "日期不明 1 趟，請確認：\n"
        f"・{no_date['order_no']} 無日期客戶"
    )
    assert tomorrow["order_no"] not in msg.text


def test_remind_today_with_only_undated_orders_skips_the_empty_section(isolated_db):
    no_date = make_order(customer="無日期客戶", ship_date=None)
    broken = make_order(customer="寫壞日期客戶", ship_date="12月底前")  # 日期寫壞的一樣歸「日期不明」，不把壞日期印出來

    [msg] = reminders.remind_today(THU)

    assert msg.text == (
        "日期不明 2 趟，請確認：\n"
        f"・{no_date['order_no']} 無日期客戶 測試甲倉 → 測試乙倉\n"
        f"・{broken['order_no']} 寫壞日期客戶 測試甲倉 → 測試乙倉"
    )


def test_remind_today_nothing_to_report_is_empty(isolated_db):
    assert reminders.remind_today(THU) == []
    make_order(ship_date=iso(FRI))  # 明天的不算「今天和之前」
    dispatched = make_order(ship_date=iso(WED))
    dispatch_to(dispatched["id"])
    closed = make_order(ship_date=iso(WED))
    set_status(closed["id"], "completed")
    assert reminders.remind_today(THU) == []


def test_remind_today_is_cut_when_too_long(isolated_db):
    for index in range(100):
        make_order(customer=f"客戶{index:03d}" + "長" * 20, ship_date=iso(WED))

    [msg] = reminders.remind_today(THU)

    assert msg.text.endswith("…太長了，其餘請看看板")
    assert len(msg.text) < 4800


@pytest.mark.parametrize("today, included, excluded", [
    (THU, [FRI, SUN], [THU, MON, WED]),  # 明天到第 3 天
    (FRI, [SAT, MON], [FRI, date(2026, 12, 8)]),  # 週五的未來 3 天包含週末和週一
])
def test_remind_upcoming_window_is_tomorrow_to_day_three(isolated_db, today, included, excluded):
    keep = [make_order(customer=f"留{day.day}", ship_date=iso(day)) for day in included]
    drop = [make_order(customer=f"丟{day.day}", ship_date=iso(day)) for day in excluded]
    make_order(customer="無日期", ship_date=None)  # 日期不明已經在「今天和之前」提醒過，這裡不再列

    [msg] = reminders.remind_upcoming(today)

    assert msg.kind == "notify"
    assert msg.text.startswith(f"未來 3 天還有 {len(keep)} 趟沒派：\n")
    assert all(order["order_no"] in msg.text for order in keep)
    assert not any(order["order_no"] in msg.text for order in drop)
    assert "日期不明" not in msg.text


def test_remind_upcoming_nothing_to_report_is_empty(isolated_db):
    make_order(customer="今日客戶")  # 今天的、日期不明的、太遠的都不算
    make_order(ship_date=None)
    make_order(ship_date=iso(MON))
    assert reminders.remind_upcoming(THU) == []
    dispatched = make_order(ship_date=iso(FRI))  # 明天但已經派了
    dispatch_to(dispatched["id"])
    assert reminders.remind_upcoming(THU) == []


# ================================================================ 提醒：華碩核對
def test_check_asus_reports_next_workday_and_asus_orders_not_forwarded(isolated_db):
    with clock.at("2026-12-02T10:00:00"):
        yesterday_asus = make_order(customer="昨日華碩", ship_date=iso(FRI), source_group_role="華碩")
    with clock.at("2026-12-03T10:00:00"):
        waiting = make_order(customer="華碩經銷甲", ship_date=iso(FRI), source_group_role="華碩", quantity_text="3 板")
        waiting_blank = make_order(customer="華碩經銷乙", ship_date=iso(FRI), source_group_role="華碩")
        forwarded = make_order(customer="華碩已轉", ship_date=iso(FRI), source_group_role="華碩", fleet_type="大車")
        assigned = make_order(customer="華碩已派", ship_date=iso(FRI), source_group_role="華碩")
        dispatch_to(assigned["id"])
        closed = make_order(customer="華碩已結案", ship_date=iso(FRI), source_group_role="華碩")
        set_status(closed["id"], "completed")
        cancelled = make_order(customer="華碩取消", ship_date=iso(FRI), source_group_role="華碩")
        set_status(cancelled["id"], "cancelled")
        make_order(customer="一般客戶", ship_date=iso(FRI))
        make_order(customer="後天客戶", ship_date=iso(SAT))

    [msg] = reminders.check_asus(THU)

    assert msg.kind == "notify"
    # 下個工作日（週五）：不含取消的單，共 7 張，其中華碩 6 張
    assert msg.text == (
        "下個工作日目前共 7 趟（華碩 6 趟）\n"
        "華碩今天的單還沒轉到大、小車群：\n"
        f"・{waiting['order_no']} 華碩經銷甲 3 板\n"
        f"・{waiting_blank['order_no']} 華碩經銷乙"
    )
    assert yesterday_asus["order_no"] not in msg.text and forwarded["order_no"] not in msg.text


def test_check_asus_on_friday_counts_monday(isolated_db):
    make_order(customer="週一客戶", ship_date=iso(MON), source_group_role="華碩")
    make_order(customer="週六客戶", ship_date=iso(SAT))

    [msg] = reminders.check_asus(FRI)

    assert msg.text.splitlines()[0] == "下個工作日目前共 1 趟（華碩 1 趟）"


def test_check_asus_with_nothing_to_report_is_empty(isolated_db):
    assert reminders.check_asus(THU) == []  # 沒有華碩的單、也沒有漏轉的單：沒內容就不發（spec 5.11）


def test_check_asus_ignores_orders_that_are_not_asus_when_deciding_whether_to_send(isolated_db):
    make_order(customer="一般客戶", ship_date=iso(FRI))  # 下個工作日有單，但都不是華碩的

    assert reminders.check_asus(THU) == []


def test_check_asus_sends_when_only_the_unforwarded_list_has_content(isolated_db):
    with clock.at("2026-12-03T10:00:00"):  # 今天建的華碩單還沒轉，出車日卻不是下個工作日
        waiting = make_order(customer="華碩經銷甲", ship_date=iso(MON), source_group_role="華碩")

    [msg] = reminders.check_asus(THU)

    assert msg.text == (
        "下個工作日目前共 0 趟（華碩 0 趟）\n"
        "華碩今天的單還沒轉到大、小車群：\n"
        f"・{waiting['order_no']} 華碩經銷甲"
    )


def test_check_asus_sends_when_only_the_next_workday_has_asus_orders(isolated_db):
    with clock.at("2026-12-03T10:00:00"):
        make_order(customer="華碩已轉", ship_date=iso(FRI), source_group_role="華碩", fleet_type="大車")

    [msg] = reminders.check_asus(THU)

    assert msg.text == "下個工作日目前共 1 趟（華碩 1 趟）"


# ================================================================ 每日總表
def test_daily_summary_writes_one_row_and_sends_nothing(isolated_db):
    big = make_order(customer="大車客戶", fleet_type="大車")
    dispatch_to(big["id"], "測試阿明")
    add_trip(big["id"], trip_date=iso(THU), driver="測試阿明")  # 同一位司機第二趟
    small = make_order(customer="小車客戶", fleet_type="小車")
    dispatch_to(small["id"], "測試阿華", "小車")
    make_order(customer="未指定客戶")  # 沒派、沒分車隊
    make_order(customer="大車未派", fleet_type="大車")
    done = make_order(customer="已結案客戶", fleet_type="小車")
    dispatch_to(done["id"], "測試阿華", "小車")
    set_status(done["id"], "completed")
    cancelled = make_order(customer="取消客戶", fleet_type="大車")
    set_status(cancelled["id"], "cancelled")
    make_order(customer="明天客戶", ship_date=iso(FRI), fleet_type="大車")
    make_order(customer="無日期客戶", ship_date=None)

    assert reminders.daily_summary(THU) is None

    with db.reading() as conn:
        [row] = db.rows(conn, "SELECT * FROM daily_summaries")
    assert row["date"] == iso(THU) and row["created_at"]
    assert (row["total"], row["big"], row["small"], row["unassigned"]) == (5, 2, 2, 2)
    assert json.loads(row["by_driver"]) == {"測試阿明": 2, "測試阿華": 2}
    assert outbox() == []  # 舊機器人的 dailySummary 只寫一列，不發 LINE


def test_daily_summary_overwrites_the_same_day(isolated_db):
    first = make_order(customer="第一張")
    reminders.daily_summary(THU)
    make_order(customer="第二張", fleet_type="小車")
    dispatch_to(first["id"], "測試阿明")

    reminders.daily_summary(THU)

    with db.reading() as conn:
        [row] = db.rows(conn, "SELECT * FROM daily_summaries")
    assert (row["total"], row["small"], row["unassigned"]) == (2, 1, 1)
    assert json.loads(row["by_driver"]) == {"測試阿明": 1}


def test_daily_summary_counts_only_todays_trips_per_driver(isolated_db):
    order = make_order()
    dispatch_to(order["id"], "測試阿明")
    add_trip(order["id"], trip_date=iso(FRI), driver="測試阿明", leg_type="return")  # 回程在明天，不算今天

    reminders.daily_summary(THU)

    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM daily_summaries")
    assert json.loads(row["by_driver"]) == {"測試阿明": 1}


def test_daily_summary_with_no_orders_writes_zeros(isolated_db):
    reminders.daily_summary(THU)

    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM daily_summaries")
    assert (row["total"], row["big"], row["small"], row["unassigned"], row["by_driver"]) == (0, 0, 0, 0, "{}")


def test_daily_summary_job_writes_at_2200_and_sends_nothing(isolated_db):
    make_order()

    assert scheduler.tick(at(THU, 22, 1)) == ["daily_summary"]

    with db.reading() as conn:
        assert db.one(conn, "SELECT total FROM daily_summaries WHERE date = ?", (iso(THU),))["total"] == 1
    assert outbox() == []


# ================================================================ 自動結案
def test_auto_close_only_dispatched_past_trips(isolated_db):
    closed = make_order(ship_date=iso(WED))  # 昨天已派 → 結案
    dispatch_to(closed["id"])
    unassigned = make_order(ship_date=iso(WED))  # 昨天沒派 → 不動（那正是漏派）
    add_trip(unassigned["id"], trip_date=iso(WED), status="pending", driver="")
    future = make_order(ship_date=iso(FRI))  # 明天的 → 不動
    dispatch_to(future["id"])
    round_trip = make_order(ship_date=iso(WED))  # 去程昨天、回程明天：只結去程
    dispatch_to(round_trip["id"])
    add_trip(round_trip["id"], trip_date=iso(FRI), status="pending", driver="", leg_type="return")

    assert dispatch.auto_close_past(THU) == 2

    assert [t["status"] for t in trips_of(closed["id"])] == ["completed"]
    assert get_order(closed["id"])["status"] == "completed"
    assert [t["status"] for t in trips_of(unassigned["id"])] == ["pending"]
    assert get_order(unassigned["id"])["status"] != "completed"
    assert [t["status"] for t in trips_of(future["id"])] == ["dispatched"]
    assert get_order(future["id"])["status"] == "dispatched_unacked"
    assert [t["status"] for t in trips_of(round_trip["id"])] == ["completed", "pending"]
    assert get_order(round_trip["id"])["status"] not in service.CLOSED_STATUSES  # 回程還沒跑，母單不結案


def test_auto_close_stamps_trip_order_and_audit(isolated_db):
    order = verified_order(ship_date=iso(WED))
    dispatch_to(order["id"])
    before_trip, before_order = trips_of(order["id"])[0], get_order(order["id"])

    assert dispatch.auto_close_past(THU) == 1

    trip, after = trips_of(order["id"])[0], get_order(order["id"])
    assert trip["status"] == "completed" and trip["completed_at"]
    assert trip["version"] == before_trip["version"] + 1
    assert after["status"] == "completed" and after["version"] == before_order["version"] + 1
    [trip_log] = audits(order["id"], "auto_close")
    assert trip_log["actor"] == AUTO_CLOSE_ACTOR and trip_log["trip_id"] == trip["id"]
    assert "未核對即結案" not in trip_log["detail"]
    [order_log] = audits(order["id"], "order_completed")
    assert order_log["actor"] == AUTO_CLOSE_ACTOR and "未核對即結案" not in order_log["detail"]


def test_auto_close_does_not_need_verification_but_notes_it(isolated_db):
    order = make_order(ship_date=iso(WED))  # 沒核對就派了
    dispatch_to(order["id"])
    assert get_order(order["id"])["verified"] == 0

    assert dispatch.auto_close_past(THU) == 1

    assert get_order(order["id"])["status"] == "completed"
    [trip_log] = audits(order["id"], "auto_close")
    [order_log] = audits(order["id"], "order_completed")
    assert "未核對即結案" in trip_log["detail"] and "未核對即結案" in order_log["detail"]
    assert trip_log["actor"] == order_log["actor"] == AUTO_CLOSE_ACTOR


@pytest.mark.parametrize("status, driver, closed, order_closed", [
    ("dispatched", "測試阿明", True, True),
    ("acked", "測試阿明", True, True),
    ("in_transit", "測試阿明", True, True),
    ("pending", "測試阿明", False, False),  # 還沒派出的不算
    ("completed", "測試阿明", False, True),  # 已經完成的車次不重複處理，但母單照樣結案（Important 4）
    ("dispatched", "", False, False),  # 沒有司機
    ("dispatched", "   ", False, False),
])
def test_auto_close_trip_status_and_driver_rules(isolated_db, status, driver, closed, order_closed):
    order = make_order(ship_date=iso(WED))
    add_trip(order["id"], trip_date=iso(WED), status=status, driver=driver)

    assert dispatch.auto_close_past(THU) == (1 if closed else 0)

    assert (get_order(order["id"])["status"] == "completed") is order_closed
    assert bool(audits(order["id"], "auto_close")) is closed


def finish_by_driver(order_id: int, driver: str = "測試阿明") -> None:
    """司機在 LINE 回「測試客戶甲 結束」：車次 completed，母單停在 in_progress（看板規則：要人按結案）。"""
    with db.transaction() as conn:
        result = dispatch.driver_done(conn, driver, "測試客戶甲 結束", clock.now_iso(), WED)
    assert result["completed"]


def test_auto_close_closes_an_order_whose_trips_the_driver_already_finished(isolated_db):
    """final review Important 4（探測重現）：司機回報結束後母單是 in_progress，以前 03:00 永遠輪不到它。"""
    order = make_order(ship_date=iso(WED))  # 沒核對
    dispatch_to(order["id"])
    finish_by_driver(order["id"])
    assert get_order(order["id"])["status"] == "in_progress"

    assert dispatch.auto_close_past(THU) == 0  # 沒有車次要結（都完成了）

    after = get_order(order["id"])
    assert after["status"] == "completed"
    [log] = audits(order["id"], "order_completed")
    assert log["actor"] == AUTO_CLOSE_ACTOR and "未核對即結案" in log["detail"]
    assert audits(order["id"], "auto_close") == []
    version = after["version"]
    dispatch.auto_close_past(THU)  # 再跑一次不會重複結案
    assert get_order(order["id"])["version"] == version


def test_auto_close_finished_order_waits_for_notify_handoff_and_future_trips(isolated_db):
    notify = make_order(ship_date=iso(WED))  # 異動還沒標記通知
    dispatch_to(notify["id"])
    finish_by_driver(notify["id"])
    with db.transaction() as conn:
        db.update(conn, "orders", notify["id"], {"notify_pending": 1})
    handoff = make_order(ship_date=iso(WED))  # 換車交接還沒完成
    add_trip(handoff["id"], trip_date=iso(WED), status="completed")
    with db.transaction() as conn:
        conn.execute("UPDATE trips SET handoff_status = 'handoff_pending_cancel_ack' WHERE order_id = ?",
                     (handoff["id"],))
    later = make_order(ship_date=iso(WED))  # 回程的日期還沒到（雖然已經標完成）
    add_trip(later["id"], trip_date=iso(WED), status="completed")
    add_trip(later["id"], trip_date=iso(THU), status="completed", leg_type="return")
    undated = make_order(ship_date=iso(WED))  # 車次沒有日期
    add_trip(undated["id"], trip_date=None, status="completed")
    befores = {o["id"]: get_order(o["id"]) for o in (notify, handoff, later, undated)}

    dispatch.auto_close_past(THU)

    for order_id, before in befores.items():
        assert get_order(order_id) == before


@pytest.mark.parametrize("trip_date", [iso(THU), iso(FRI), None, "", "12/02", "昨天"])
def test_auto_close_needs_a_real_date_before_today(isolated_db, trip_date):
    order = make_order(ship_date=iso(WED))
    add_trip(order["id"], trip_date=trip_date)

    assert dispatch.auto_close_past(THU) == 0

    assert [t["status"] for t in trips_of(order["id"])] == ["dispatched"]


@pytest.mark.parametrize("parent_status", ["cancelled", "completed", "archived"])
def test_auto_close_skips_trips_of_closed_or_cancelled_orders(isolated_db, parent_status):
    order = make_order(ship_date=iso(WED))
    dispatch_to(order["id"])  # 取消的單，車次狀態會停在 dispatched（車次沒有取消狀態）
    set_status(order["id"], parent_status)
    before = get_order(order["id"])

    assert dispatch.auto_close_past(THU) == 0

    assert [t["status"] for t in trips_of(order["id"])] == ["dispatched"]
    assert get_order(order["id"]) == before
    assert audits(order["id"], "auto_close") == []


def test_auto_close_is_idempotent(isolated_db):
    order = make_order(ship_date=iso(WED))
    dispatch_to(order["id"])

    assert dispatch.auto_close_past(THU) == 1
    version = get_order(order["id"])["version"]
    assert dispatch.auto_close_past(THU) == 0
    assert get_order(order["id"])["version"] == version


def test_auto_close_order_with_an_unfinished_older_trip_stays_open(isolated_db):
    order = make_order(ship_date=iso(WED))
    dispatch_to(order["id"], "測試阿明")
    add_trip(order["id"], trip_date=iso(WED), status="pending", driver="")  # 另一台車還沒派

    assert dispatch.auto_close_past(THU) == 1

    after = get_order(order["id"])
    assert after["status"] == "ready_dispatch"  # 照車次狀態同步：還有待派的車次
    assert [t["status"] for t in trips_of(order["id"])] == ["completed", "pending"]


def start_handoff(trip_id: int, standby: str = "測試阿華") -> None:
    """用看板自己的流程發起兩階段換車（原司機還沒確認取消）。"""
    service.initiate_handoff(trip_id, standby)


def test_auto_close_skips_a_trip_whose_handoff_is_not_finished(isolated_db):
    order = make_order(ship_date=iso(WED))
    dispatch_to(order["id"])
    [trip] = trips_of(order["id"])
    start_handoff(trip["id"])
    before_trip, before_order = trips_of(order["id"])[0], get_order(order["id"])
    assert before_trip["handoff_status"] == "handoff_pending_cancel_ack"

    assert dispatch.auto_close_past(THU) == 0

    assert trips_of(order["id"])[0] == before_trip  # 交接中的車次原封不動，等人處理
    assert get_order(order["id"]) == before_order
    assert audits(order["id"], "auto_close") == [] and audits(order["id"], "order_completed") == []
    # 人還是能把交接做完（如果被自動結案了，母單已結案，這一步會被擋）
    after = service.confirm_cancel_ack(trip["id"])
    assert [t["handoff_status"] for t in after["trips"]] == ["released"]
    assert after["status"] not in service.CLOSED_STATUSES


def test_auto_close_skips_the_handoff_trip_but_closes_the_other_leg(isolated_db):
    order = make_order(ship_date=iso(WED))
    dispatch_to(order["id"], "測試阿明")
    add_trip(order["id"], trip_date=iso(WED), driver="測試阿華")
    first, second = trips_of(order["id"])
    start_handoff(first["id"], "測試阿財")

    assert dispatch.auto_close_past(THU) == 1

    first_after, second_after = trips_of(order["id"])
    assert (first_after["status"], first_after["handoff_status"]) == ("dispatched", "handoff_pending_cancel_ack")
    assert second_after["status"] == "completed"
    assert get_order(order["id"])["status"] not in service.CLOSED_STATUSES
    [log] = audits(order["id"], "auto_close")
    assert log["trip_id"] == second["id"]
    # 交接做完不會把已完成的那一趟翻回去
    service.confirm_cancel_ack(first["id"])
    assert trips_of(order["id"])[1]["status"] == "completed"


def test_auto_close_skips_orders_with_changes_not_yet_notified(isolated_db):
    order = make_order(ship_date=iso(WED))
    dispatch_to(order["id"])
    with db.transaction() as conn:
        db.update(conn, "orders", order["id"], {"notify_pending": 1})
    before = get_order(order["id"])

    assert dispatch.auto_close_past(THU) == 0

    assert [t["status"] for t in trips_of(order["id"])] == ["dispatched"]
    assert get_order(order["id"]) == before
    assert audits(order["id"], "auto_close") == []
    with db.transaction() as conn:  # 人標了「已通知」之後，下一輪就會結案
        db.update(conn, "orders", order["id"], {"notify_pending": 0})
    assert dispatch.auto_close_past(THU) == 1
    assert get_order(order["id"])["status"] == "completed"


def test_auto_close_is_one_transaction(isolated_db, monkeypatch):
    orders = [make_order(ship_date=iso(WED)) for _ in range(2)]
    for order in orders:
        dispatch_to(order["id"])
    real_audit, calls = db.audit, []

    def flaky(conn, action, *args, **kwargs):
        if action == "auto_close":
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("第二筆寫入失敗")
        return real_audit(conn, action, *args, **kwargs)

    monkeypatch.setattr(db, "audit", flaky)
    with pytest.raises(RuntimeError):
        dispatch.auto_close_past(THU)

    for order in orders:  # 全部復原，沒有半套
        assert [t["status"] for t in trips_of(order["id"])] == ["dispatched"]
        assert get_order(order["id"])["status"] == "dispatched_unacked"


# ================================================================ 清理
def old_stamp(days: int) -> str:
    return at(THU - timedelta(days=days), 10, 0).isoformat()


def add_event(event_id: str, days: int, message_id: str = "") -> None:
    with db.transaction() as conn:
        db.insert(conn, "line_events", {
            "event_id": event_id, "message_id": message_id, "status": "ignored",
            "received_at": old_stamp(days), "created_at": old_stamp(days),
        })


def event_ids() -> set[str]:
    with db.reading() as conn:
        return {row["event_id"] for row in db.rows(conn, "SELECT event_id FROM line_events")}


def add_outbox(days: int, text: str) -> None:
    with db.transaction() as conn:
        db.insert(conn, "line_outbox", {
            "kind": "push", "target": "U1", "text": text, "status": "muted", "created_at": old_stamp(days),
        })


def add_job(event_id: str, status: str, days_since_finished: int | None) -> int:
    with db.transaction() as conn:
        job_id = ai_jobs.enqueue(conn, event_id=event_id, type="order", group_role="專車",
                                 message_id="", user_id="", text="虛構訊息")
        assert job_id
        finished = old_stamp(days_since_finished) if days_since_finished is not None else None
        db.update(conn, "ai_jobs", job_id, {"status": status, "finished_at": finished, "created_at": old_stamp(200)})
    return job_id


def job_ids() -> set[int]:
    with db.reading() as conn:
        return {row["id"] for row in db.rows(conn, "SELECT id FROM ai_jobs")}


def test_cleanup_keeps_line_events_and_outbox_for_90_days(isolated_db):
    for event_id, days in (("e-new", 1), ("e-89", 89), ("e-90", 90), ("e-91", 91), ("e-old", 400)):
        add_event(event_id, days)
        add_outbox(days, event_id)

    assert reminders.cleanup(THU) is None

    assert event_ids() == {"e-new", "e-89", "e-90"}
    assert {row["text"] for row in outbox()} == {"e-new", "e-89", "e-90"}


def test_cleanup_logs_how_many_rows_it_removed(isolated_db, caplog):
    add_event("e-old", 200)
    add_event("e-old-2", 200)
    add_outbox(200, "舊推播")
    add_job("j-done-old", "done", 30)

    with caplog.at_level(logging.INFO, logger="app.reminders"):
        reminders.cleanup(THU)

    assert "訊息紀錄 2 筆、LINE 發話紀錄 1 筆、完成的 AI 工作 1 筆" in caplog.text


def test_cleanup_keeps_events_that_back_change_and_cancel_lookups(isolated_db):
    make_order(source_message_id="m-source")
    bound = make_order(customer="照片轉的單")
    make_order(customer="不相干的單")
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO order_line_messages (message_id, order_id, bound_reason, created_at) VALUES (?, ?, ?, ?)",
            ("m-bound", bound["id"], "converted", clock.now_iso()),
        )
    add_event("e-source", 200, "m-source")  # 單的 source_message_id 指到它
    add_event("e-bound", 200, "m-bound")  # order_line_messages 指到它
    add_event("e-unrelated", 200, "m-unrelated")
    add_event("e-no-message-id", 200, "")  # 空的 message_id 不能被「別張單的 source_message_id 也是空的」保護
    add_event("e-source-new", 1, "m-source")

    reminders.cleanup(THU)

    assert event_ids() == {"e-source", "e-bound", "e-source-new"}


def test_cleanup_keeps_ai_jobs_that_are_not_done_or_recently_done(isolated_db):
    done_old = add_job("j-done-old", "done", 8)
    done_recent = add_job("j-done-recent", "done", 6)
    error_old = add_job("j-error-old", "error", 30)
    pending_old = add_job("j-pending-old", "pending", None)
    running_old = add_job("j-running-old", "running", None)

    reminders.cleanup(THU)

    assert job_ids() == {done_recent, error_old, pending_old, running_old}
    assert done_old not in job_ids()


def test_cleanup_ai_job_without_finished_time_falls_back_to_created_time(isolated_db):
    stuck = add_job("j-done-unstamped", "done", None)  # created_at 在 200 天前

    reminders.cleanup(THU)

    assert stuck not in job_ids()


# ================================================================ 16:30 快照不含取消的單
def test_snapshot_excludes_cancelled_orders(isolated_db):
    keep = make_order(customer="留下的單")
    gone = make_order(customer="取消的單")
    set_status(gone["id"], "cancelled")

    snap = service.capture_1630_snapshot()

    assert snap["order_count"] == 1
    assert [o["id"] for o in snap["orders"]] == [keep["id"]]
    # 快照前就取消的單，不能因為「不在快照裡」被當成 16:30 後新增的單
    assert snap["diff"]["added_after_1630"] == [] and snap["diff"]["total_post_1630_changes"] == 0


def test_cancel_after_the_snapshot_still_shows_as_a_post_1630_change(isolated_db):
    order = make_order()
    snap_id = service.capture_1630_snapshot()["id"]
    with db.transaction() as conn:
        db.update(conn, "orders", order["id"], {"status": "cancelled", "version": 2})

    snap = next(s for s in service.list_snapshots() if s["id"] == snap_id)

    assert [m["id"] for m in snap["diff"]["modified_after_1630"]] == [order["id"]]
    assert snap["diff"]["modified_after_1630"][0]["status"] == "cancelled"


def test_order_created_and_cancelled_after_the_snapshot_is_not_an_addition(isolated_db):
    snap_id = service.capture_1630_snapshot()["id"]
    late = make_order(customer="快照後新增又取消")
    set_status(late["id"], "cancelled")
    live = make_order(customer="快照後新增")

    snap = next(s for s in service.list_snapshots() if s["id"] == snap_id)

    assert [o["id"] for o in snap["diff"]["added_after_1630"]] == [live["id"]]
