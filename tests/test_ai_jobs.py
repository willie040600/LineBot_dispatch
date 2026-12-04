"""AI 工作佇列與背景執行緒的測試（全為虛構資料）。"""
from __future__ import annotations

import threading
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import ai_draft, ai_jobs, clock, db, line_send, main, scheduler
from app.line_send import Outgoing


@pytest.fixture(autouse=True)
def _clean_handlers(monkeypatch):
    """每個測試用空的 HANDLERS（不受之後任務註冊的處理程式影響），結束時確定沒有執行緒留下。"""
    monkeypatch.setattr(ai_jobs, "HANDLERS", {})
    monkeypatch.setattr(ai_draft, "bonsai_health", lambda *a, **k: {"online": False})  # 不要真的去連本機 AI
    yield
    ai_jobs.stop()


def _enqueue(event_id: str = "evt-1", type: str = "order", text: str = "測試訊息", **extra) -> int:
    with db.transaction() as conn:
        job_id = ai_jobs.enqueue(
            conn, event_id=event_id, type=type, group_role="專車", message_id=f"m-{event_id}",
            user_id="Utest-user", text=text, **extra,
        )
    assert job_id is not None
    return job_id


def _row(job_id: int) -> dict:
    with db.reading() as conn:
        row = db.one(conn, "SELECT * FROM ai_jobs WHERE id = ?", (job_id,))
    assert row is not None
    return row


def _force(job_id: int, **values) -> None:
    """直接把工作改成指定狀態（測試用，省得每次都真的跑一輪）。"""
    with db.transaction() as conn:
        db.update(conn, "ai_jobs", job_id, values)


def _finishing_handler(note: str = "已處理"):
    """合乎規範的處理程式：在自己的交易裡 finish_in，回傳要發的訊息。"""
    seen: list[dict] = []

    def handler(job: dict) -> list[Outgoing]:
        seen.append(job)
        with db.transaction() as conn:
            if not ai_jobs.finish_in(conn, job["id"], note):
                return []
        return [Outgoing("push", f"收到：{job['text']}", to="Utest-user")]

    handler.seen = seen  # type: ignore[attr-defined]
    return handler


def _raising_handler(exc: Exception):
    calls: list[int] = []

    def handler(job: dict) -> list[Outgoing]:
        calls.append(job["id"])
        raise exc

    handler.calls = calls  # type: ignore[attr-defined]
    return handler


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _runner_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "ai-job-runner" and t.is_alive()]


# ---------------------------------------------------------------- 佇列操作
def test_enqueue_is_idempotent(isolated_db):
    with db.transaction() as conn:
        first = ai_jobs.enqueue(conn, event_id="evt-1", type="order", group_role="專車",
                                message_id="m-1", user_id="U1", text="測試訊息")
        second = ai_jobs.enqueue(conn, event_id="evt-1", type="order", group_role="專車",
                                 message_id="m-1", user_id="U1", text="測試訊息")
        other_type = ai_jobs.enqueue(conn, event_id="evt-1", type="dispatch", group_role="專車",
                                     message_id="m-1", user_id="U1", text="測試訊息", order_ids="3,4")

    assert isinstance(first, int) and second is None and isinstance(other_type, int)
    with db.reading() as conn:
        rows = db.rows(conn, "SELECT type, status, attempts, order_ids, created_at FROM ai_jobs ORDER BY id")
    assert [(r["type"], r["status"], r["attempts"], r["order_ids"]) for r in rows] == [
        ("order", "pending", 0, ""), ("dispatch", "pending", 0, "3,4")]
    assert rows[0]["created_at"].endswith("+08:00")


def test_enqueue_rejects_unknown_type(isolated_db):
    # INSERT OR IGNORE 連 CHECK 不成立也會悄悄略過，所以必須先自己擋下，不能讓它看起來像「重複」。
    with pytest.raises(ValueError):
        with db.transaction() as conn:
            ai_jobs.enqueue(conn, event_id="evt-1", type="bogus", group_role="", message_id="",
                            user_id="", text="x")


def test_claim_next_takes_oldest_pending_and_marks_running(isolated_db):
    first = _enqueue("evt-1")
    second = _enqueue("evt-2")

    claimed = ai_jobs.claim_next()
    assert claimed is not None and claimed["id"] == first
    assert claimed["status"] == "running" and claimed["started_at"]
    assert _row(first)["status"] == "running"
    assert _row(second)["status"] == "pending"

    assert ai_jobs.claim_next()["id"] == second  # type: ignore[index]
    assert ai_jobs.claim_next() is None  # running 的不會被再領一次


def test_two_claimers_never_take_the_same_job(isolated_db):
    ids = {_enqueue(f"evt-{n}") for n in range(12)}
    claimed: list[int] = []
    lock = threading.Lock()

    def worker() -> None:
        while (job := ai_jobs.claim_next()) is not None:
            with lock:
                claimed.append(job["id"])

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)

    assert sorted(claimed) == sorted(ids)  # 每一筆剛好被領走一次


def test_finish_in_only_once(isolated_db):
    job_id = _enqueue()
    ai_jobs.claim_next()

    with db.transaction() as conn:
        first = ai_jobs.finish_in(conn, job_id, "建了 2 張單")
    with db.transaction() as conn:
        second = ai_jobs.finish_in(conn, job_id, "不該覆蓋")

    assert (first, second) == (True, False)
    row = _row(job_id)
    assert row["status"] == "done" and row["result_note"] == "建了 2 張單" and row["finished_at"]


def test_finish_in_refuses_a_job_that_is_not_running(isolated_db):
    job_id = _enqueue()  # 還在 pending，沒被領走
    with db.transaction() as conn:
        assert ai_jobs.finish_in(conn, job_id, "x") is False
    assert _row(job_id)["status"] == "pending"


def test_mark_failed_counts_attempts_and_errors_after_three(isolated_db):
    job_id = _enqueue()
    for expected_attempts in (1, 2):
        ai_jobs.claim_next()
        ai_jobs.mark_failed(job_id, f"第 {expected_attempts} 次失敗")
        row = _row(job_id)
        assert (row["status"], row["attempts"]) == ("pending", expected_attempts)
    ai_jobs.claim_next()
    ai_jobs.mark_failed(job_id, "第 3 次失敗")

    row = _row(job_id)
    assert (row["status"], row["attempts"], row["error"]) == ("error", 3, "第 3 次失敗")
    assert row["finished_at"]
    assert ai_jobs.claim_next() is None  # error 不會再被領


def test_mark_failed_and_release_ignore_jobs_that_are_not_running(isolated_db):
    done = _enqueue("evt-done")
    ai_jobs.claim_next()
    with db.transaction() as conn:
        ai_jobs.finish_in(conn, done, "好了")

    ai_jobs.mark_failed(done, "晚到的錯誤")
    ai_jobs.release(done)

    row = _row(done)
    assert (row["status"], row["attempts"], row["error"]) == ("done", 0, "")


def test_error_text_is_truncated(isolated_db):
    job_id = _enqueue()
    ai_jobs.claim_next()
    ai_jobs.mark_failed(job_id, "錯" * 2000)
    assert len(_row(job_id)["error"]) == ai_jobs.ERROR_MAX_LENGTH


def test_release_puts_job_back_without_counting(isolated_db):
    job_id = _enqueue()
    ai_jobs.claim_next()
    ai_jobs.release(job_id)

    row = _row(job_id)
    assert (row["status"], row["attempts"], row["started_at"]) == ("pending", 0, None)
    assert ai_jobs.claim_next()["id"] == job_id  # type: ignore[index]


def test_retry_resets_an_error_job(isolated_db):
    job_id = _enqueue()
    for _ in range(3):
        ai_jobs.claim_next()
        ai_jobs.mark_failed(job_id, "壞輸出")

    job = ai_jobs.retry(job_id)

    assert (job["status"], job["attempts"], job["error"], job["finished_at"]) == ("pending", 0, "", None)
    assert _row(job_id)["status"] == "pending"


def test_retry_rejects_unknown_and_non_error_jobs(isolated_db):
    job_id = _enqueue()
    with pytest.raises(db.NotFoundError):
        ai_jobs.retry(9999)
    with pytest.raises(db.ConflictError):
        ai_jobs.retry(job_id)  # pending
    ai_jobs.claim_next()
    with pytest.raises(db.ConflictError):
        ai_jobs.retry(job_id)  # running


def test_reset_running_puts_stuck_jobs_back(isolated_db):
    stuck, finished, failed = _enqueue("evt-stuck"), _enqueue("evt-finished"), _enqueue("evt-failed")
    _force(stuck, status="running", started_at=clock.now_iso(), attempts=1)
    _force(finished, status="done")
    _force(failed, status="error")

    assert ai_jobs.reset_running() == 1

    row = _row(stuck)
    assert (row["status"], row["attempts"], row["started_at"]) == ("pending", 1, None)  # 當機不算一次失敗
    assert _row(finished)["status"] == "done" and _row(failed)["status"] == "error"
    assert ai_jobs.reset_running() == 0


def test_counts_and_list_jobs(isolated_db):
    assert ai_jobs.counts() == {"pending": 0, "running": 0, "error": 0}
    ids = [_enqueue(f"evt-{n}") for n in range(5)]
    for job_id, status in zip(ids[1:], ("running", "done", "error", "error")):
        _force(job_id, status=status)

    assert ai_jobs.counts() == {"pending": 1, "running": 1, "error": 2}  # done 不算在待處理裡
    assert [j["id"] for j in ai_jobs.list_jobs()] == ids[::-1]  # 新的在前
    assert [j["id"] for j in ai_jobs.list_jobs("error")] == [ids[4], ids[3]]
    assert [j["id"] for j in ai_jobs.list_jobs("done")] == [ids[2]]
    assert len(ai_jobs.list_jobs(limit=2)) == 2


# ---------------------------------------------------------------- run_once
def test_run_once_returns_false_when_queue_is_empty(isolated_db):
    assert ai_jobs.AiJobRunner().run_once() is False


def test_run_once_delivers_after_the_handler_committed(isolated_db):
    handler = _finishing_handler("建了 1 張單")
    ai_jobs.HANDLERS["order"] = handler
    job_id = _enqueue()

    assert ai_jobs.AiJobRunner().run_once() is True

    row = _row(job_id)
    assert (row["status"], row["result_note"], row["attempts"]) == ("done", "建了 1 張單", 0)
    assert handler.seen[0]["id"] == job_id and handler.seen[0]["status"] == "running"
    # 真的 deliver 會自己開寫入交易；若 runner 還握著交易，這裡會卡 10 秒然後失敗。
    outbox = line_send.list_outbox()
    assert [(o["kind"], o["target"], o["text"]) for o in outbox] == [("push", "Utest-user", "收到：測試訊息")]


def test_deliver_failure_does_not_requeue_a_finished_job(isolated_db, monkeypatch):
    ai_jobs.HANDLERS["order"] = _finishing_handler()

    def boom(_msgs):
        raise RuntimeError("發送出口壞了")

    monkeypatch.setattr(line_send, "deliver", boom)
    job_id = _enqueue()

    assert ai_jobs.AiJobRunner().run_once() is True
    row = _row(job_id)
    assert (row["status"], row["attempts"]) == ("done", 0)  # 已套用的結果不能因為送訊息失敗又重跑


def test_handler_that_forgets_to_finish_is_marked_done(isolated_db):
    calls = []
    ai_jobs.HANDLERS["order"] = lambda job: calls.append(job["id"]) or []
    job_id = _enqueue()

    assert ai_jobs.AiJobRunner().run_once() is True

    row = _row(job_id)
    assert (row["status"], row["result_note"], row["attempts"]) == ("done", "", 0)
    assert calls == [job_id]


def test_handler_error_after_finish_does_not_requeue(isolated_db):
    def handler(job: dict) -> list[Outgoing]:
        with db.transaction() as conn:
            ai_jobs.finish_in(conn, job["id"], "已套用")
        raise RuntimeError("套用後才出錯")

    ai_jobs.HANDLERS["order"] = handler
    job_id = _enqueue()

    ai_jobs.AiJobRunner().run_once()

    row = _row(job_id)
    assert (row["status"], row["result_note"], row["attempts"]) == ("done", "已套用", 0)


def test_missing_handler_marks_the_job_failed(isolated_db):
    job_id = _enqueue(type="change")

    assert ai_jobs.AiJobRunner().run_once() is True

    row = _row(job_id)
    assert (row["status"], row["attempts"], row["error"]) == ("pending", 1, "沒有對應的處理程式：change")


def test_ai_offline_does_not_burn_attempts(isolated_db):
    handler = _raising_handler(ai_draft.AiUnavailable("連不上"))
    ai_jobs.HANDLERS["order"] = handler
    job_id = _enqueue()
    runner = ai_jobs.AiJobRunner()

    assert runner.run_once() is False  # 沒有完成任何工作，呼叫端（例如排空佇列的迴圈）不會空轉
    assert runner.ai_offline is True

    row = _row(job_id)
    assert (row["status"], row["attempts"], row["error"]) == ("pending", 0, "")
    assert handler.calls == [job_id]
    assert line_send.list_outbox() == []

    assert runner.run_once() is False  # 下一輪還是同一筆，仍不累積次數
    assert _row(job_id)["attempts"] == 0
    ai_jobs.HANDLERS["order"] = _finishing_handler()
    assert runner.run_once() is True and runner.ai_offline is False
    assert _row(job_id)["status"] == "done"


def test_job_that_keeps_crashing_a_healthy_ai_counts_as_a_failure(isolated_db, monkeypatch):
    """final review Minor 4：AI 呼叫前 /health 正常，呼叫後卻連不上或 5xx（這一則讓 llama-server 崩潰），
    連續 5 次就算一次失敗，不能永遠放回 pending、卡住整條佇列。"""
    monkeypatch.setattr(ai_draft, "bonsai_health", lambda *a, **k: {"online": True})
    handler = _raising_handler(ai_draft.AiUnavailable("本機 AI 暫時不能用（HTTP 500）"))
    ai_jobs.HANDLERS["order"] = handler
    job_id = _enqueue()
    runner = ai_jobs.AiJobRunner()

    for _ in range(ai_jobs.CRASH_LIMIT):  # 第一次還不知道呼叫前正常不正常；之後 4 次呼叫前都正常
        assert runner.run_once() is False and runner.ai_offline is True
        assert _row(job_id)["attempts"] == 0

    assert runner.run_once() is True  # 第 5 次「呼叫前正常、呼叫後出錯」：算一次失敗
    row = _row(job_id)
    assert (row["status"], row["attempts"]) == ("pending", 1) and "HTTP 500" in row["error"]
    assert runner.ai_offline is False


def test_ai_that_was_already_down_never_burns_attempts(isolated_db, monkeypatch):
    handler = _raising_handler(ai_draft.AiUnavailable("連不上"))
    ai_jobs.HANDLERS["order"] = handler
    job_id = _enqueue()
    runner = ai_jobs.AiJobRunner()
    for _ in range(ai_jobs.CRASH_LIMIT * 3):  # /health 一直是離線（autouse fixture）：AI 沒開，不算失敗
        assert runner.run_once() is False
    assert _row(job_id)["attempts"] == 0


def test_stale_running_job_is_put_back_when_the_queue_is_idle(isolated_db):
    """final review Minor 5：release／mark_failed 自己寫入失敗時工作會卡在 running；閒置時超過 15 分鐘的放回 pending。"""
    old = (clock.now() - ai_jobs.STALE_RUNNING_AFTER - timedelta(seconds=1)).isoformat(timespec="seconds")
    recent = clock.now_iso()
    stuck, busy = _enqueue("evt-stuck"), _enqueue("evt-busy")
    _force(stuck, status="running", started_at=old, attempts=1)
    _force(busy, status="running", started_at=recent)

    job = ai_jobs.claim_next()  # 佇列裡沒有 pending：順便把卡住的放回來，然後領走它

    assert job is not None and job["id"] == stuck and job["attempts"] == 1
    assert _row(busy)["status"] == "running"  # 剛開始跑的不動


def test_bad_output_errors_after_three(isolated_db):
    handler = _raising_handler(ai_draft.AiBadOutput("AI 回傳空內容"))
    ai_jobs.HANDLERS["order"] = handler
    job_id = _enqueue()
    runner = ai_jobs.AiJobRunner()

    for attempts in (1, 2):
        assert runner.run_once() is True
        assert (_row(job_id)["status"], _row(job_id)["attempts"]) == ("pending", attempts)
    assert runner.run_once() is True

    row = _row(job_id)
    assert (row["status"], row["attempts"]) == ("error", 3)
    assert "AiBadOutput" in row["error"] and "AI 回傳空內容" in row["error"]
    assert runner.run_once() is False  # error 不會再被領
    assert len(handler.calls) == 3

    assert ai_jobs.retry(job_id)["status"] == "pending"
    assert _row(job_id)["attempts"] == 0


def test_other_exceptions_also_count_and_are_truncated(isolated_db):
    ai_jobs.HANDLERS["order"] = _raising_handler(RuntimeError("炸" * 2000))
    job_id = _enqueue()
    runner = ai_jobs.AiJobRunner()

    for _ in range(3):
        runner.run_once()

    row = _row(job_id)
    assert (row["status"], row["attempts"]) == ("error", 3)
    assert row["error"].startswith("RuntimeError") and len(row["error"]) == ai_jobs.ERROR_MAX_LENGTH


def test_on_error_hook_runs_only_when_the_job_reaches_error(isolated_db, monkeypatch):
    # 失敗滿 3 次變 error 的那一刻才做善後（同一個交易裡），它回傳的訊息由 runner 在提交後送
    monkeypatch.setattr(ai_jobs, "ON_ERROR", {})
    ai_jobs.HANDLERS["order"] = _raising_handler(ai_draft.AiBadOutput("壞輸出"))
    seen: list[tuple[str, str]] = []

    def hook(conn, job):
        seen.append((job["status"], job["error"]))
        conn.execute("UPDATE ai_jobs SET result_note = '善後過了' WHERE id = ?", (job["id"],))
        return [Outgoing("push", "AI 讀取失敗", to="Utest-user")]

    ai_jobs.ON_ERROR["order"] = hook
    job_id = _enqueue()
    runner = ai_jobs.AiJobRunner()

    runner.run_once()
    runner.run_once()
    assert seen == [] and line_send.list_outbox() == []  # 第 1、2 次失敗還會重試，不善後
    runner.run_once()

    assert seen == [("error", "AiBadOutput: 壞輸出")]
    assert _row(job_id)["result_note"] == "善後過了"
    assert [(o["kind"], o["text"]) for o in line_send.list_outbox()] == [("push", "AI 讀取失敗")]


def test_on_error_hook_failure_does_not_block_marking_error(isolated_db, monkeypatch):
    monkeypatch.setattr(ai_jobs, "ON_ERROR", {})
    ai_jobs.HANDLERS["order"] = _raising_handler(ai_draft.AiBadOutput("壞輸出"))

    def hook(conn, job):
        raise RuntimeError("善後壞了")

    ai_jobs.ON_ERROR["order"] = hook
    job_id = _enqueue()
    runner = ai_jobs.AiJobRunner()
    for _ in range(3):
        assert runner.run_once() is True

    assert (_row(job_id)["status"], _row(job_id)["attempts"]) == ("error", 3)


# ---------------------------------------------------------------- 背景執行緒
def test_start_is_idempotent_and_stop_returns_promptly(isolated_db):
    runner = ai_jobs.AiJobRunner(idle_seconds=60.0, backoff_seconds=60.0)
    runner.start()
    runner.start()
    assert len(_runner_threads()) == 1

    started = time.monotonic()
    runner.stop()
    assert time.monotonic() - started < 3.0  # 閒置等待用 Event，stop 不必等滿 60 秒
    assert _runner_threads() == []
    runner.stop()  # 沒在跑時再停也不出錯


def test_thread_processes_jobs_and_wakes_for_the_next_one(isolated_db):
    handler = _finishing_handler()
    ai_jobs.HANDLERS["order"] = handler
    first, second = _enqueue("evt-1"), _enqueue("evt-2")
    runner = ai_jobs.AiJobRunner(idle_seconds=0.05)
    runner.start()
    try:
        assert _wait_until(lambda: _row(first)["status"] == "done" and _row(second)["status"] == "done")
        third = _enqueue("evt-3")  # 佇列空了之後新進來的，下一輪閒置輪詢要撿得到
        assert _wait_until(lambda: _row(third)["status"] == "done")
    finally:
        runner.stop()
    assert [j["id"] for j in handler.seen][:2] == [first, second]


def test_thread_backs_off_after_ai_unavailable_and_still_stops_fast(isolated_db):
    handler = _raising_handler(ai_draft.AiUnavailable("連不上"))
    ai_jobs.HANDLERS["order"] = handler
    job_id = _enqueue()
    runner = ai_jobs.AiJobRunner(idle_seconds=0.05, backoff_seconds=60.0)
    runner.start()
    try:
        assert _wait_until(lambda: len(handler.calls) == 1)
        time.sleep(0.5)  # 閒置間隔只有 0.05 秒；若沒有進入 60 秒退避，這段時間內會一直重打
        assert handler.calls == [job_id]
        assert _row(job_id)["attempts"] == 0
        started = time.monotonic()
    finally:
        runner.stop()
    assert time.monotonic() - started < 3.0


def test_thread_survives_an_unexpected_error_in_the_loop(isolated_db, monkeypatch):
    real_claim = ai_jobs.claim_next
    failures = [1]

    def flaky_claim():
        if failures:
            failures.pop()
            raise RuntimeError("資料庫暫時鎖住")
        return real_claim()

    monkeypatch.setattr(ai_jobs, "claim_next", flaky_claim)
    ai_jobs.HANDLERS["order"] = _finishing_handler()
    job_id = _enqueue()
    runner = ai_jobs.AiJobRunner(idle_seconds=0.05)
    runner.start()
    try:
        assert _wait_until(lambda: _row(job_id)["status"] == "done")
    finally:
        runner.stop()


def test_module_start_and_stop_manage_one_runner(isolated_db):
    ai_jobs.start()
    ai_jobs.start()
    assert len(_runner_threads()) == 1
    ai_jobs.stop()
    assert _runner_threads() == []
    ai_jobs.start()  # 停了之後可以再啟動
    assert len(_runner_threads()) == 1
    ai_jobs.stop()


# ---------------------------------------------------------------- lifespan 與 API
def test_reset_running_on_start(isolated_db):
    with db.transaction() as conn:
        job_id = db.insert(conn, "ai_jobs", {
            "event_id": "evt-stuck", "type": "order", "text": "測試訊息", "status": "running",
            "attempts": 1, "created_at": clock.now_iso(), "started_at": clock.now_iso(),
        })

    with TestClient(main.app):  # isolated_db 設了 TAISONG_BACKGROUND=0，仍然要把卡住的工作放回去
        row = _row(job_id)
        assert (row["status"], row["attempts"], row["started_at"]) == ("pending", 1, None)
        assert _runner_threads() == []


def test_lifespan_starts_and_stops_the_runner_when_background_is_on(isolated_db, monkeypatch):
    monkeypatch.setenv("TAISONG_BACKGROUND", "1")
    monkeypatch.setattr(scheduler, "tick", lambda now: [])  # lifespan 也會啟動排程；別讓它依真實時間跑起真的工作
    ai_jobs.HANDLERS["order"] = _finishing_handler()
    job_id = _enqueue()

    with TestClient(main.app):
        assert len(_runner_threads()) == 1
        assert _wait_until(lambda: _row(job_id)["status"] == "done")

    assert _runner_threads() == []


@pytest.mark.parametrize("value", ["0", "off"])
def test_background_switch_off_starts_no_thread(isolated_db, monkeypatch, value):
    monkeypatch.setenv("TAISONG_BACKGROUND", value)
    with TestClient(main.app):
        assert _runner_threads() == []


def test_health_reports_queue(isolated_db):
    _enqueue("evt-1")
    _enqueue("evt-2")
    ai_jobs.claim_next()

    with TestClient(main.app) as client:  # 啟動時 reset_running 會把 running 放回 pending
        queue = client.get("/api/health").json()["ai_queue"]
    assert queue["pending"] == 2 and queue["running"] == 0 and queue["error"] == 0


def test_jobs_api_lists_filters_and_retries(isolated_db):
    pending, failed = _enqueue("evt-1"), _enqueue("evt-2")
    _force(failed, status="error", attempts=3, error="壞輸出")

    with TestClient(main.app) as client:
        assert [j["id"] for j in client.get("/api/ai/jobs").json()["jobs"]] == [failed, pending]
        errors = client.get("/api/ai/jobs", params={"status": "error"}).json()["jobs"]
        assert [(j["id"], j["status"], j["attempts"]) for j in errors] == [(failed, "error", 3)]
        assert [j["id"] for j in client.get("/api/ai/jobs", params={"limit": 1}).json()["jobs"]] == [failed]
        assert client.get("/api/ai/jobs", params={"status": "bogus"}).status_code == 422

        assert client.post(f"/api/ai/jobs/{pending}/retry").status_code == 409
        assert client.post("/api/ai/jobs/9999/retry").status_code == 404
        retried = client.post(f"/api/ai/jobs/{failed}/retry")
        assert retried.status_code == 200
        assert (retried.json()["status"], retried.json()["attempts"]) == ("pending", 0)
        assert client.get("/api/ai/jobs", params={"status": "error"}).json()["jobs"] == []
