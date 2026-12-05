"""排程（spec 5.11）：看板程式內的一條執行緒，每 30 秒看一次有沒有工作該跑，取代 Apps Script 的觸發。

看板必須以單一程序執行（uvicorn --workers 1），所以只有這一條排程執行緒。時間都是台北時間（`clock`）。

`JOBS` 的每一列是 `(名稱, 設定項目或固定時間, 只在平日, 工作)`：第二欄是 `時間_…` 設定項目（讀設定頁的 HH:MM）
或固定的 `HH:MM`；工作是 `fn(today) -> list[Outgoing] | None`，要發的 LINE 訊息用回傳值交出來。

`tick(now)` 的規則：
* 今天還沒跑過（看 `scheduler_runs`），而且 `時間 ≤ now < 時間 + 10 分鐘` → 執行並記錄。
* 時間已經過了 10 分鐘還沒跑 → 只記錄、不執行：錯過的**不補發**（電腦關機的時候，不能開機才收到昨晚的提醒）。
  例外是 `CATCH_UP_JOBS`（自動結案、清理、每日備份）：它們不發任何訊息、重跑也安全，今天還沒跑而且時間已過，
  就在開機後第一次檢查時補跑（不套 10 分鐘的視窗）。筆電夜裡睡眠，03:00 的工作才不會永遠不跑。
* 工作丟例外 → 寫 log，仍然記成今天已跑（壞掉的工作不會每 30 秒重試一次）。
* 只在平日的工作（`weekdays_only`）和只在週日的清理，遇到不該跑的日子也記成「處理過了」，不會晚一點又跑起來。
工作各自在自己的 try 裡；要發的訊息等這一輪的工作都做完（交易都結束了）才一起交給 `line_send.deliver`。
"""
from __future__ import annotations

import logging
import threading
from datetime import date, datetime, time, timedelta
from typing import Callable

from . import clock, db, dispatch, line_send, reminders, service, settings
from .line_send import Outgoing

logger = logging.getLogger(__name__)

TICK_SECONDS = 30.0
WINDOW = timedelta(minutes=10)
STOP_JOIN_SECONDS = 5.0
SCHEDULER_ACTOR = "排程"
SUNDAY = 6

Job = Callable[[date], "list[Outgoing] | None"]


def _capture_snapshot(today: date) -> None:
    service.capture_1630_snapshot(SCHEDULER_ACTOR)


def _auto_close(today: date) -> None:
    closed = dispatch.auto_close_past(today)
    if closed:
        logger.info("自動結案：%s 趟車次（日期已過）", closed)


def _backup(today: date) -> None:
    target = db.daily_backup(today)
    logger.info("每日備份：%s", target.name)


JOBS: list[tuple[str, str, bool, Job]] = [
    ("remind_today", "時間_今日未派", False, reminders.remind_today),
    ("snapshot", "時間_收單快照", False, _capture_snapshot),
    ("check_asus", "時間_華碩核對", True, reminders.check_asus),
    ("remind_upcoming", "時間_未來未派", False, reminders.remind_upcoming),
    ("daily_summary", "時間_每日總表", False, reminders.daily_summary),
    ("auto_close", "03:00", False, _auto_close),
    ("cleanup", "03:10", False, reminders.cleanup),
    ("backup", "03:20", False, _backup),
]
# 只在某一天跑的工作：名稱 → weekday()（週日 = 6）。其他日子照樣記成處理過了。
WEEKLY_JOBS = {"cleanup": SUNDAY}
# 錯過了也要補跑的工作（同一天之內）：不發訊息、重跑也安全。提醒類的工作一律不補發（spec 5.11）。
CATCH_UP_JOBS = {"auto_close", "cleanup", "backup"}


# ---------------------------------------------------------------- 一次檢查
def tick(now: datetime) -> list[str]:
    """跑所有「現在該跑」的工作，回傳這次執行的工作名稱（丟例外的也算執行過）。要發的訊息在這裡一起送出。"""
    today = now.date()
    ran: list[str] = []
    outgoing: list[Outgoing] = []
    for name, when, weekdays_only, fn in list(JOBS):
        try:
            due = datetime.combine(today, _clock_time(when), tzinfo=now.tzinfo)
            if now < due or not _claim(name, today):
                continue
            if now >= due + WINDOW:
                if name not in CATCH_UP_JOBS:
                    logger.info("排程工作 %s 已經錯過（%s 的時間是 %s），不補發", name, today, due.strftime("%H:%M"))
                    continue
                logger.info("排程工作 %s 錯過了 %s 的時間，現在補跑", name, due.strftime("%H:%M"))
            if _skipped_today(name, weekdays_only, today):
                continue
            ran.append(name)
            outgoing += _run(name, fn, today)
        except Exception:  # 資料庫暫時鎖住等：沒記錄到的下一輪（還在 10 分鐘內）再試
            logger.exception("排程工作 %s 檢查時發生未預期的錯誤", name)
    _deliver(outgoing)
    return ran


def _clock_time(when: str) -> time:
    """`時間_…` 設定項目讀設定值，其他是固定的 HH:MM。設定值壞掉（只可能是直接改資料庫）就退回預設，不讓工作不見。"""
    value = settings.get(when) if when.startswith("時間_") else when
    parsed = settings.parse_hhmm(value)
    if parsed is None:
        value = settings.DEFAULTS[when][0]
        logger.warning("設定「%s」不是 HH:MM，改用預設 %s", when, value)
        parsed = settings.parse_hhmm(value)
    assert parsed is not None  # settings.DEFAULTS 裡的時間都是合法的 HH:MM
    return time(*parsed)


def _claim(name: str, today: date) -> bool:
    """今天還沒處理過這個工作就記下來並回 True（先記再做：做到一半程式關掉，也不會重跑出重複的提醒）。"""
    day = today.isoformat()
    with db.transaction() as conn:
        last = db.one(conn, "SELECT last_run_date FROM scheduler_runs WHERE name = ?", (name,))
        if last and last["last_run_date"] == day:
            return False
        conn.execute("INSERT OR REPLACE INTO scheduler_runs (name, last_run_date) VALUES (?, ?)", (name, day))
    return True


def _skipped_today(name: str, weekdays_only: bool, today: date) -> bool:
    if weekdays_only and today.weekday() >= 5:
        return True
    return name in WEEKLY_JOBS and today.weekday() != WEEKLY_JOBS[name]


def _run(name: str, fn: Job, today: date) -> list[Outgoing]:
    try:
        result = fn(today)
    except Exception:
        logger.exception("排程工作 %s 失敗（照樣記成今天已跑）", name)
        return []
    return [msg for msg in result if isinstance(msg, Outgoing)] if isinstance(result, list) else []


def _deliver(outgoing: list[Outgoing]) -> None:
    """工作的交易都結束了才送（`deliver` 自己會開寫入交易）；送不出去只記 log，已做的事不能翻回去。"""
    if not outgoing:
        return
    try:
        line_send.deliver(outgoing)
    except Exception:
        logger.exception("排程提醒的 LINE 訊息送出失敗")


# ---------------------------------------------------------------- 執行緒
class SchedulerRunner:
    def __init__(self, *, interval_seconds: float = TICK_SECONDS) -> None:
        self.interval_seconds = interval_seconds
        self._thread: threading.Thread | None = None
        self._stop: threading.Event | None = None
        self._lock = threading.Lock()

    def _loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                tick(clock.now())
            except Exception:  # 任何問題都不能讓排程執行緒死掉；下一輪再試
                logger.exception("排程執行緒發生未預期的錯誤")
            stop.wait(self.interval_seconds)

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._loop, args=(self._stop,), name="scheduler", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = STOP_JOIN_SECONDS) -> None:
        with self._lock:
            thread, stop = self._thread, self._stop
            self._thread = self._stop = None
        if stop is not None:
            stop.set()
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                logger.warning("排程執行緒 %.0f 秒內沒有停下來", timeout)


# ---------------------------------------------------------------- 全程式唯一的執行緒
_runner: SchedulerRunner | None = None
_runner_lock = threading.Lock()


def start() -> None:
    global _runner
    with _runner_lock:
        if _runner is None:
            _runner = SchedulerRunner()
        _runner.start()
    logger.info("排程已啟動")


def stop() -> None:
    global _runner
    with _runner_lock:
        runner, _runner = _runner, None
    if runner is not None:
        runner.stop()
