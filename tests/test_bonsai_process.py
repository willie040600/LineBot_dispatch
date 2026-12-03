"""本機 AI 程序的啟動與關閉（app/ai_draft.py 的 start_local_bonsai／stop_local_bonsai）。

全部用假的 subprocess.Popen／subprocess.run，不會真的啟動任何程序、也不會碰顯卡。
"""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from app import ai_draft


class FakeProc:
    """假的 Popen 結果：活著時 poll() 回 None，被結束（kill 或 taskkill）後回傳結束代碼。"""

    def __init__(self, pid: int = 4321):
        self.pid = pid
        self.code: int | None = None
        self.kill_calls = 0

    def poll(self):
        return self.code

    def wait(self, timeout=None):
        if self.code is None:
            raise subprocess.TimeoutExpired("fake", timeout)
        return self.code

    def kill(self):
        self.kill_calls += 1
        self.code = -9


@pytest.fixture()
def bonsai(isolated_db, monkeypatch, tmp_path):
    """把 ai_draft 換成「假平台 win32＋假檔案＋假程序」：回傳記錄 Popen／taskkill 呼叫的物件。"""
    state = SimpleNamespace(
        popen_calls=[], run_calls=[], procs=[], online=False, taskkill=None, taskkill_returncode=0,
    )
    script = tmp_path / "start_bonsai.bat"
    paths = (script, tmp_path / "llama-server.exe", tmp_path / "model.gguf", tmp_path / "mmproj.gguf")
    monkeypatch.setattr(ai_draft, "_bonsai_asset_paths", lambda: paths)
    monkeypatch.setattr(ai_draft, "bonsai_assets_available", lambda: True)
    monkeypatch.setattr(ai_draft, "sys", SimpleNamespace(platform="win32"))  # 在哪個作業系統跑都走 Windows 這條路
    # 非 Windows 沒有這兩個常數；raising=False 讓它們在測試結束後被移除。
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(ai_draft, "_managed_proc", None)
    monkeypatch.setattr(ai_draft, "_managed_log", None)

    def _health(timeout: float = 1.2):
        return {"online": state.online, "managed": ai_draft._is_managed_alive(), "can_start": True, "url": "x"}

    def _popen(command, **kwargs):
        proc = FakeProc()
        state.popen_calls.append((command, kwargs))
        state.procs.append(proc)
        state.online = True  # 程序開起來後 /health 就回 200
        return proc

    def _run(command, **kwargs):
        state.run_calls.append((command, kwargs))
        if state.taskkill is not None:
            raise state.taskkill
        if state.taskkill_returncode == 0:
            state.procs[-1].code = 1  # taskkill 成功：程序和它的子程序都結束了
        return SimpleNamespace(returncode=state.taskkill_returncode, stdout=b"", stderr=b"")

    monkeypatch.setattr(ai_draft, "bonsai_health", _health)
    monkeypatch.setattr(subprocess, "Popen", _popen)
    monkeypatch.setattr(subprocess, "run", _run)
    state.script = script
    yield state
    # 保險：就算測試中途失敗，也不要把檔案 handle 留著。
    if ai_draft._managed_log is not None:
        ai_draft._managed_log.close()


def test_start_runs_the_bat_with_full_path_and_stop_kills_the_tree(bonsai):
    result = ai_draft.start_local_bonsai(timeout=5)

    assert result["started"] is True
    (command, kwargs), = bonsai.popen_calls
    assert command == ["cmd", "/c", str(bonsai.script)]  # 完整路徑，不靠目前資料夾
    assert kwargs["env"]["BONSAI_PORT"] == "8088"
    log_handle = ai_draft._managed_log
    assert log_handle is not None and not log_handle.closed

    stopped = ai_draft.stop_local_bonsai()

    assert stopped["stopped"] is True
    (taskkill_argv, _), = bonsai.run_calls
    assert taskkill_argv == ["taskkill", "/T", "/F", "/PID", "4321"]  # /T 連 llama-server 一起結束
    assert bonsai.procs[0].kill_calls == 0  # taskkill 成功就不必再 kill
    assert log_handle.closed and ai_draft._managed_log is None
    assert ai_draft._managed_proc is None


def test_start_is_a_noop_when_bonsai_already_answers(bonsai):
    """啟動器（或別人）已經把 AI 開起來：網頁的啟動按鈕不能再開第二個 llama-server。"""
    bonsai.online = True

    result = ai_draft.start_local_bonsai(timeout=5)

    assert result["started"] is False
    assert bonsai.popen_calls == []
    assert ai_draft._managed_proc is None
    # 不是網頁開的，網頁的關閉按鈕也不會動它。
    assert ai_draft.stop_local_bonsai()["stopped"] is False
    assert bonsai.run_calls == []


@pytest.mark.parametrize(
    ("returncode", "error"),
    [
        (128, None),  # taskkill 說找不到那個程序等等：回傳碼不是 0
        (0, subprocess.TimeoutExpired("taskkill", 15)),  # taskkill 卡住逾時
        (0, FileNotFoundError("taskkill")),  # 找不到 taskkill
    ],
    ids=["nonzero-returncode", "timeout", "missing-taskkill"],
)
def test_stop_falls_back_to_kill_when_taskkill_fails(bonsai, returncode, error):
    ai_draft.start_local_bonsai(timeout=5)
    log_handle = ai_draft._managed_log
    bonsai.taskkill_returncode = returncode
    bonsai.taskkill = error

    stopped = ai_draft.stop_local_bonsai()  # 不能丟出例外

    assert stopped["stopped"] is True
    assert [argv for argv, _ in bonsai.run_calls] == [["taskkill", "/T", "/F", "/PID", "4321"]]
    assert bonsai.procs[0].kill_calls == 1  # 退而求其次直接 kill
    assert log_handle.closed and ai_draft._managed_log is None  # 記錄檔的 handle 一定要關
    assert ai_draft._managed_proc is None


def test_stop_does_nothing_to_a_process_that_already_exited(bonsai):
    ai_draft.start_local_bonsai(timeout=5)
    log_handle = ai_draft._managed_log
    bonsai.procs[0].code = 1  # 自己先結束了

    stopped = ai_draft.stop_local_bonsai()

    assert stopped["stopped"] is False
    assert bonsai.run_calls == [] and bonsai.procs[0].kill_calls == 0
    assert log_handle.closed and ai_draft._managed_log is None
