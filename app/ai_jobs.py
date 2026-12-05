"""AI 工作佇列：需要 AI 的 LINE 訊息排進 `ai_jobs`，由一條背景執行緒依序交給處理程式。

工作的狀態：pending（等著）→ running（執行緒領走了）→ done（做完）或 error（失敗滿 3 次，等人按重試）。
同一個 LINE 事件、同一種工作只會排一次（`UNIQUE(event_id, type)`）。看板必須以單一程序執行
（uvicorn --workers 1）；`claim_next` 在一個寫入交易裡領工作，所以多條執行緒也不會領到同一筆。

處理程式（`HANDLERS[type]`，由 `bot_apply` 等模組在 import 時註冊）的約定：

    handler(job: dict) -> list[line_send.Outgoing]

* `job` 是 `ai_jobs` 的一整列（已經是 running）。
* 處理程式自己呼叫 AI，然後在**自己的寫入交易**裡套用結果，並在**同一個交易**裡呼叫
  `finish_in(conn, job["id"], note)`。`finish_in` 回 False 代表工作已被別條路徑結案，這時什麼都不要套用，直接回 `[]`。
* 要發的 LINE 訊息用回傳值交給 runner，**不要自己呼叫 `line_send.deliver`**：runner 會在處理程式回來、
  交易也已經提交之後才送（`deliver` 自己會開寫入交易，放在交易裡面會鎖死 10 秒）。
* AI 暫時用不了丟 `ai_draft.AiUnavailable`（工作放回 pending、不算失敗、等 30 秒再試）。
  例外：同一筆工作上次丟過 AiUnavailable，這次呼叫前先看 `/health`；`/health` 正常、呼叫後卻又連不上或 5xx
  （這一則讓 llama-server 回 500 或崩潰），累計 `CRASH_LIMIT` 次就改算一次失敗，免得它永遠卡在佇列最前面；
  AI 的輸出不能用丟 `ai_draft.AiBadOutput`；其他例外也都算一次失敗。失敗滿 3 次變 error。
  處理程式在交易提交之前丟出的例外會連同交易一起復原，所以重試是安全的。
* 處理程式正常回來、但工作還是 running（忘了 `finish_in`，或這筆沒有事要做），runner 會用空備註把它標成 done，
  所以工作不會一直卡在 running。
* running 超過 `STALE_RUNNING_AFTER`（`release`／`mark_failed` 自己寫入失敗時會這樣）：佇列沒有 pending 時
  `claim_next` 把它放回 pending，不必等重開程式。
* 工作的 `type` 沒有註冊處理程式，算一次失敗（「沒有對應的處理程式：<type>」）。
* 失敗滿 3 次變 error 時，若這種工作登記了 `ON_ERROR[type]`，在標成 error 的同一個交易裡呼叫它做善後
  （例如把等著這筆工作的 LINE 事件放進收件匣），它回傳的訊息一樣由 runner 在提交後送。

`run_once()` 不會睡眠（測試直接呼叫它）；AI 不能用時的 30 秒退避與佇列空了的輪詢間隔都在執行緒迴圈裡，
用 `threading.Event.wait` 等，所以 `stop()` 能立刻叫醒它。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import date, timedelta
from typing import Callable

from . import ai_draft, clock, db, line_send

logger = logging.getLogger(__name__)

JOB_TYPES = ("order", "dispatch", "change")
JOB_STATUSES = ("pending", "running", "done", "error")
MAX_ATTEMPTS = 3
ERROR_MAX_LENGTH = 500
IDLE_POLL_SECONDS = 2.0
UNAVAILABLE_BACKOFF_SECONDS = 30.0
STOP_JOIN_SECONDS = 5.0
CRASH_LIMIT = 5  # /health 正常、呼叫後卻 AiUnavailable 累計幾次算一次失敗
STALE_RUNNING_AFTER = timedelta(minutes=15)

Handler = Callable[[dict], list[line_send.Outgoing]]
HANDLERS: dict[str, Handler] = {}
# 失敗滿 3 次變 error 時的善後（可選）：`hook(conn, job) -> 要發的 LINE 訊息`，在 `mark_failed` 的交易裡跑，不要自己送訊息
ErrorHook = Callable[[sqlite3.Connection, dict], list[line_send.Outgoing]]
ON_ERROR: dict[str, ErrorHook] = {}


# ---------------------------------------------------------------- 佇列操作
def enqueue(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    type: str,
    group_role: str,
    message_id: str,
    user_id: str,
    text: str,
    order_ids: str = "",
) -> int | None:
    """排一筆工作，跟呼叫端寫 `line_events` 用同一個交易；同一個 `(event_id, type)` 已經排過就回 None。"""
    if type not in JOB_TYPES:
        # INSERT OR IGNORE 連 CHECK 不成立也會悄悄略過，不先擋下來會被當成「重複」而默默丟掉。
        raise ValueError(f"不認識的 AI 工作種類：{type!r}")
    cursor = conn.execute(
        "INSERT OR IGNORE INTO ai_jobs "
        "(event_id, type, group_role, message_id, user_id, text, order_ids, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (event_id, type, group_role, message_id, user_id, text, order_ids, clock.now_iso()),
    )
    return int(cursor.lastrowid) if cursor.rowcount == 1 else None


def message_day(conn: sqlite3.Connection, event_id: str) -> date:
    """這筆工作的 LINE 訊息是哪一天送出的（`line_events.received_at`，台北時間）；找不到事件就用今天（`clock.day_of`）。"""
    row = db.one(conn, "SELECT received_at FROM line_events WHERE event_id = ?", (event_id,))
    return clock.day_of(row["received_at"] if row else None)


def job_day(job: dict) -> date:
    """處理程式用：工作的訊息日（相對日期「明天」以這天為準，不是 AI 真正讀到的那天）。"""
    with db.reading() as conn:
        return message_day(conn, job["event_id"])


def claim_next() -> dict | None:
    """把最舊的 pending 改成 running 並回傳；沒有就回 None。挑選與改狀態在同一個寫入交易裡，不會被兩邊同時領走。

    沒有 pending 時，順便把 running 超過 `STALE_RUNNING_AFTER` 的工作放回 pending（不算失敗）再挑一次。"""
    pick = "SELECT id FROM ai_jobs WHERE status = 'pending' ORDER BY id LIMIT 1"
    with db.transaction() as conn:
        job = db.one(conn, pick)
        if job is None:
            stale = (clock.now() - STALE_RUNNING_AFTER).isoformat(timespec="seconds")
            cursor = conn.execute(
                "UPDATE ai_jobs SET status = 'pending', started_at = NULL "
                "WHERE status = 'running' AND started_at IS NOT NULL AND started_at < ?",
                (stale,),
            )
            if cursor.rowcount:
                logger.warning("%s 筆 AI 工作卡在 running 超過 %s，放回佇列", cursor.rowcount, STALE_RUNNING_AFTER)
            job = db.one(conn, pick)
        if job is None:
            return None
        db.update(conn, "ai_jobs", job["id"], {"status": "running", "started_at": clock.now_iso()})
        return db.one(conn, "SELECT * FROM ai_jobs WHERE id = ?", (job["id"],))


def finish_in(conn: sqlite3.Connection, job_id: int, note: str) -> bool:
    """在呼叫端的交易裡把工作標成 done。只有目前是 running 才會改並回 True；回 False 代表別人已經結案，不要再套用結果。"""
    cursor = conn.execute(
        "UPDATE ai_jobs SET status = 'done', result_note = ?, error = '', finished_at = ? "
        "WHERE id = ? AND status = 'running'",
        (note, clock.now_iso(), job_id),
    )
    return cursor.rowcount == 1


def mark_failed(job_id: int, error: str) -> list[line_send.Outgoing]:
    """記一次失敗：attempts +1，滿 3 次變 error，否則放回 pending 等下一輪。只動還沒結案的工作（不會把 done 又翻回來重跑）。

    變成 error 的那一刻，在同一個交易裡呼叫這種工作登記的 `ON_ERROR` 處理（例如把等著這筆工作的事件放進收件匣），
    它回傳要發的 LINE 訊息，由呼叫端（runner）在交易提交之後送。沒有要發的、或還沒到 error 回空 list。
    """
    now = clock.now_iso()
    with db.transaction() as conn:
        cursor = conn.execute(
            "UPDATE ai_jobs SET attempts = attempts + 1, error = ?, "
            "status = CASE WHEN attempts + 1 >= ? THEN 'error' ELSE 'pending' END, "
            "finished_at = CASE WHEN attempts + 1 >= ? THEN ? ELSE finished_at END "
            "WHERE id = ? AND status IN ('pending', 'running')",
            (error[:ERROR_MAX_LENGTH], MAX_ATTEMPTS, MAX_ATTEMPTS, now, job_id),
        )
        job = db.one(conn, "SELECT * FROM ai_jobs WHERE id = ?", (job_id,)) if cursor.rowcount == 1 else None
        hook = ON_ERROR.get(job["type"]) if job and job["status"] == "error" else None
        if hook is None or job is None:
            return []
        try:
            return hook(conn, job) or []
        except Exception:  # 善後出問題不能讓「標成 error」這件事也失敗
            logger.exception("工作 #%s（%s）的失敗善後出錯", job_id, job["type"])
            return []


def release(job_id: int) -> None:
    """AI 暫時用不了：把領走的工作放回 pending，不加 attempts。"""
    with db.transaction() as conn:
        conn.execute(
            "UPDATE ai_jobs SET status = 'pending', started_at = NULL WHERE id = ? AND status = 'running'",
            (job_id,),
        )


def reset_running() -> int:
    """程式啟動時把上次沒做完（還是 running）的工作放回 pending；不算失敗。回傳放回幾筆。"""
    with db.transaction() as conn:
        cursor = conn.execute(
            "UPDATE ai_jobs SET status = 'pending', started_at = NULL WHERE status = 'running'"
        )
        return cursor.rowcount


def retry(job_id: int) -> dict:
    """內勤按重試：error → pending，attempts 歸零。找不到 404；不是 error 的工作 409。"""
    with db.transaction() as conn:
        job = db.one(conn, "SELECT * FROM ai_jobs WHERE id = ?", (job_id,))
        if job is None:
            raise db.NotFoundError("找不到這筆 AI 工作", code="AI_JOB_NOT_FOUND")
        if job["status"] != "error":
            raise db.ConflictError("只有失敗（error）的 AI 工作可以重試", code="AI_JOB_NOT_ERROR")
        db.update(conn, "ai_jobs", job_id, {
            "status": "pending", "attempts": 0, "error": "", "started_at": None, "finished_at": None,
        })
        return db.one(conn, "SELECT * FROM ai_jobs WHERE id = ?", (job_id,)) or job


def counts() -> dict[str, int]:
    """給 /api/health 看的佇列概況：等著、處理中、失敗各幾筆。"""
    result = {"pending": 0, "running": 0, "error": 0}
    with db.reading() as conn:
        for row in conn.execute("SELECT status, COUNT(*) AS n FROM ai_jobs GROUP BY status"):
            if row["status"] in result:
                result[row["status"]] = row["n"]
    return result


def list_jobs(status: str = "", limit: int = 50) -> list[dict]:
    """最近的工作，新的在前；`status` 空字串代表全部。"""
    sql, args = "SELECT * FROM ai_jobs", []
    if status:
        sql += " WHERE status = ?"
        args.append(status)
    with db.reading() as conn:
        return db.rows(conn, sql + " ORDER BY id DESC LIMIT ?", (*args, max(1, limit)))


# ---------------------------------------------------------------- 執行
def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:ERROR_MAX_LENGTH]


class AiJobRunner:
    def __init__(
        self,
        *,
        idle_seconds: float = IDLE_POLL_SECONDS,
        backoff_seconds: float = UNAVAILABLE_BACKOFF_SECONDS,
    ) -> None:
        self.idle_seconds = idle_seconds
        self.backoff_seconds = backoff_seconds
        self.ai_offline = False  # 最近一次 run_once 是否因為 AI 暫時不能用而放棄；執行緒迴圈靠它決定要退避
        # 上次丟過 AiUnavailable 的工作 → 「呼叫前 /health 正常、呼叫後又 AiUnavailable」累計幾次（只在這條執行緒用）
        self._suspect: dict[int, int] = {}
        self._thread: threading.Thread | None = None
        self._stop: threading.Event | None = None
        self._lock = threading.Lock()

    def run_once(self) -> bool:
        """領一筆工作並做完。這次完成（或判定失敗）了一筆就回 True；
        佇列是空的、或 AI 暫時不能用（工作已放回 pending，`ai_offline` 變 True）回 False。不會睡眠。"""
        self.ai_offline = False
        job = claim_next()
        if job is None:
            return False
        handler = HANDLERS.get(job["type"])
        if handler is None:
            self._deliver(job["id"], mark_failed(job["id"], f"沒有對應的處理程式：{job['type']}"))
            return True
        # 上次丟過 AiUnavailable：先看 /health。不正常（AI 真的沒開、模型載入中）這次的 AiUnavailable 就不累計。
        healthy_before = job["id"] in self._suspect and bool(ai_draft.bonsai_health().get("online"))
        try:
            outgoing = handler(job)
        except ai_draft.AiUnavailable as exc:
            crashes = self._suspect.get(job["id"], 0) + (1 if healthy_before else 0)
            if crashes >= CRASH_LIMIT:
                self._suspect.pop(job["id"], None)
                logger.warning("工作 #%s：/health 正常但呼叫後連續 %s 次 AI 不能用，算一次失敗", job["id"], crashes)
                self._deliver(job["id"], mark_failed(
                    job["id"], f"本機 AI 連續 {crashes} 次處理這則就出錯（/health 正常）：{_describe(exc)}"))
                return True
            self._suspect[job["id"]] = crashes
            logger.info("本機 AI 暫時不能用，工作 #%s 放回佇列：%s", job["id"], exc)
            release(job["id"])
            self.ai_offline = True
            return False
        except ai_draft.AiBadOutput as exc:
            self._suspect.pop(job["id"], None)
            logger.warning("工作 #%s（%s）的 AI 輸出不能用：%s", job["id"], job["type"], exc)
            self._deliver(job["id"], mark_failed(job["id"], _describe(exc)))
            return True
        except Exception as exc:  # 處理程式的任何問題都不能讓執行緒死掉
            self._suspect.pop(job["id"], None)
            logger.exception("工作 #%s（%s）處理失敗", job["id"], job["type"])
            self._deliver(job["id"], mark_failed(job["id"], _describe(exc)))
            return True
        self._suspect.pop(job["id"], None)
        self._finish_if_still_running(job["id"])
        self._deliver(job["id"], outgoing)
        return True

    @staticmethod
    def _finish_if_still_running(job_id: int) -> None:
        """處理程式正常回來卻沒結案（忘了 finish_in，或沒事可做）：用空備註標成 done，工作不會卡在 running。"""
        with db.transaction() as conn:
            finish_in(conn, job_id, "")

    @staticmethod
    def _deliver(job_id: int, outgoing: list[line_send.Outgoing] | None) -> None:
        """結果已經提交，這裡才送 LINE；送不出去只記 log，不能把已套用的工作翻回去重跑。"""
        if not outgoing:
            return
        try:
            line_send.deliver(outgoing)
        except Exception:
            logger.exception("工作 #%s 的 LINE 訊息送出失敗", job_id)

    # ------------------------------------------------------------ 背景執行緒
    def _loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                worked = self.run_once()
            except Exception:  # 例如資料庫暫時鎖住；記下來，下一輪再試
                logger.exception("AI 工作佇列迴圈發生未預期的錯誤")
                worked = False
            if self.ai_offline:
                stop.wait(self.backoff_seconds)
            elif not worked:
                stop.wait(self.idle_seconds)

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            # 每次啟動用新的 Event：上一條若還卡在長時間的 AI 呼叫沒收掉，它看的是自己那個已觸發的 Event，不會被復活。
            self._stop = threading.Event()
            self._thread = threading.Thread(
                target=self._loop, args=(self._stop,), name="ai-job-runner", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = STOP_JOIN_SECONDS) -> None:
        with self._lock:
            thread, stop = self._thread, self._stop
            self._thread = self._stop = None
        if stop is not None:
            stop.set()
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():  # 正卡在長時間的 AI 呼叫；它是 daemon，程式結束會一起收掉，工作下次啟動由 reset_running 放回
                logger.warning("AI 工作佇列執行緒 %.0f 秒內沒有停下來（可能還在等 AI 回應）", timeout)


# ---------------------------------------------------------------- 全程式唯一的執行緒
_runner: AiJobRunner | None = None
_runner_lock = threading.Lock()


def start() -> None:
    global _runner
    with _runner_lock:
        if _runner is None:
            _runner = AiJobRunner()
        _runner.start()
    logger.info("AI 工作佇列已啟動")


def stop() -> None:
    global _runner
    with _runner_lock:
        runner, _runner = _runner, None
    if runner is not None:
        runner.stop()
