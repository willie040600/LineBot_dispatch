"""Windows 啟動器：local_settings.env 載入與重開（退避）邏輯。全為虛構資料，不會真的啟動任何程序。"""
from __future__ import annotations

import io
import os

import pytest

import launcher
from app import local_config


def _fresh_env(monkeypatch, *names: str) -> None:
    """讓這些環境變數在測試結束後一定被還原（load() 會直接寫 os.environ）。"""
    for name in names:
        monkeypatch.setenv(name, "placeholder")
        monkeypatch.delenv(name)


def test_local_config_does_not_override_env(tmp_path, monkeypatch):
    env_file = tmp_path / "local_settings.env"
    env_file.write_text("TEST_LC_KEEP=from_file\nTEST_LC_NEW=from_file\n", encoding="utf-8")
    monkeypatch.setenv("TEST_LC_KEEP", "from_env")
    _fresh_env(monkeypatch, "TEST_LC_NEW")

    values = local_config.load(env_file)

    assert os.environ["TEST_LC_KEEP"] == "from_env"  # 已經存在的環境變數不被檔案蓋掉
    assert os.environ["TEST_LC_NEW"] == "from_file"  # 沒設的才由檔案補上
    assert values == {"TEST_LC_KEEP": "from_file", "TEST_LC_NEW": "from_file"}  # 回傳的是檔案內容


def test_local_config_skips_comments(tmp_path, monkeypatch):
    env_file = tmp_path / "local_settings.env"
    env_file.write_text(
        "# 這是註解\n"
        "\n"
        "   # 前面有空白的註解\n"
        "TEST_LC_A=1\n"
        "沒有等號的行\n"
        "TEST_LC_B = two words \n",
        encoding="utf-8",
    )
    _fresh_env(monkeypatch, "TEST_LC_A", "TEST_LC_B")

    values = local_config.load(env_file)

    assert values == {"TEST_LC_A": "1", "TEST_LC_B": "two words"}
    assert os.environ["TEST_LC_A"] == "1"
    assert os.environ["TEST_LC_B"] == "two words"


def test_local_config_edge_cases(tmp_path, monkeypatch):
    # 檔案不存在：安靜地回傳空的。
    assert local_config.load(tmp_path / "nope.env") == {}

    # 記事本存的 UTF-8 BOM、CRLF 換行、值的引號、值裡面的 = 都要能處理；空值視為「沒設」，不寫進環境變數。
    env_file = tmp_path / "local_settings.env"
    env_file.write_bytes(
        "﻿TEST_LC_Q=\"quoted\"\r\nTEST_LC_URL=http://x/?a=b\r\nTEST_LC_EMPTY=\r\n".encode("utf-8")
    )
    _fresh_env(monkeypatch, "TEST_LC_Q", "TEST_LC_URL", "TEST_LC_EMPTY")

    values = local_config.load(env_file)

    assert values == {"TEST_LC_Q": "quoted", "TEST_LC_URL": "http://x/?a=b", "TEST_LC_EMPTY": ""}
    assert os.environ["TEST_LC_Q"] == "quoted"
    assert os.environ["TEST_LC_URL"] == "http://x/?a=b"
    assert "TEST_LC_EMPTY" not in os.environ


def test_local_config_default_path_can_be_redirected(monkeypatch, tmp_path):
    """預設是專案資料夾底下的 local_settings.env；TAISONG_LOCAL_SETTINGS 可以指到別處（測試靠這個不讀真的設定檔）。"""
    monkeypatch.delenv("TAISONG_LOCAL_SETTINGS", raising=False)
    assert local_config.default_path() == local_config.PROJECT_ROOT / "local_settings.env"
    monkeypatch.setenv("TAISONG_LOCAL_SETTINGS", str(tmp_path / "x.env"))
    assert local_config.default_path() == tmp_path / "x.env"


def test_restart_backoff():
    # 前 4 次當掉：等 10 秒（crash_times 已包含這一次）。
    assert launcher.next_delay([100.0], 100.0) == 10
    assert launcher.next_delay([100.0, 110.0, 120.0, 130.0], 130.0) == 10
    # 1 分鐘內第 5 次：等 10 分鐘。
    assert launcher.next_delay([100.0, 110.0, 120.0, 130.0, 140.0], 140.0) == 600
    assert launcher.next_delay([100.0, 110.0, 120.0, 130.0, 140.0, 150.0], 150.0) == 600


def test_restart_backoff_only_counts_the_last_minute():
    # 當掉的間隔拉開（不在 1 分鐘內），不算連續當掉。
    spaced = [0.0, 100.0, 200.0, 300.0, 400.0]
    assert launcher.next_delay(spaced, 400.0) == 10
    # 5 次裡面有一次是 1 分鐘以前的，只剩 4 次。
    assert launcher.next_delay([0.0, 70.0, 80.0, 90.0, 100.0], 100.0) == 10
    # 剛好 1 分鐘內的 5 次算連續。
    assert launcher.next_delay([40.0, 50.0, 60.0, 90.0, 100.0], 100.0) == 600


def test_restart_backoff_does_not_mutate_input():
    crashes = [1.0, 2.0, 3.0, 4.0, 5.0]
    launcher.next_delay(crashes, 5.0)
    assert crashes == [1.0, 2.0, 3.0, 4.0, 5.0]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("", "http://127.0.0.1:8088"), ("http://127.0.0.1:9099/", "http://127.0.0.1:9099")],
)
def test_bonsai_url_follows_env(monkeypatch, raw, expected):
    """啟動器探測的位址跟看板（app/ai_draft.py）一致：BONSAI_API_URL，沒設就是 8088。"""
    monkeypatch.delenv("BONSAI_PORT", raising=False)
    monkeypatch.setenv("BONSAI_API_URL", raw)
    assert launcher.bonsai_url() == expected


def test_build_env_keeps_bonsai_url_and_port_in_step(monkeypatch):
    """看板連的位址和 start_bonsai.bat 聽的埠號要是同一個，不然 AI 燈號永遠是離線。"""
    monkeypatch.delenv("BONSAI_API_URL", raising=False)
    monkeypatch.setenv("BONSAI_PORT", "9099")
    env = launcher.build_env()
    assert env["BONSAI_API_URL"] == "http://127.0.0.1:9099"
    assert env["BONSAI_PORT"] == "9099"
    assert env["PYTHONUTF8"] == "1"


class _FakeProc:
    """假的 subprocess.Popen：poll() 回傳 code（None = 還在跑）。"""

    def __init__(self, code=None):
        self.code = code
        self.pid = 4321
        self.stdout = io.BytesIO(b"")

    def poll(self):
        return self.code


@pytest.fixture()
def popen_calls(monkeypatch):
    """把 subprocess.Popen 換掉，記下每次啟動；回傳的 list 裡每筆是 (指令, 假程序)。"""
    calls: list[tuple[list[str], _FakeProc]] = []

    def _popen(command, **kwargs):
        proc = _FakeProc()
        calls.append((command, proc))
        return proc

    monkeypatch.setattr(launcher.subprocess, "Popen", _popen)
    return calls


def test_service_restarts_only_after_the_delay(popen_calls):
    svc = launcher.Service("board", ["fake"], {})
    svc.tick(0.0)
    assert len(popen_calls) == 1  # 第一次啟動
    svc.tick(1.0)
    assert len(popen_calls) == 1  # 還在跑，不重開

    popen_calls[0][1].code = 1  # 當掉
    svc.tick(5.0)
    assert svc.proc is None and svc.restart_at == 15.0  # 5 + 10 秒
    svc.tick(14.9)
    assert len(popen_calls) == 1  # 還沒到時間
    svc.tick(15.0)
    assert len(popen_calls) == 2  # 10 秒後重開


def test_service_backs_off_after_five_quick_crashes(popen_calls):
    svc = launcher.Service("board", ["fake"], {})
    now = 0.0
    for _ in range(4):
        svc.tick(now)
        popen_calls[-1][1].code = 1
        svc.tick(now)  # 偵測到結束
        assert svc.restart_at == now + 10
        now = svc.restart_at
    svc.tick(now)
    popen_calls[-1][1].code = 1
    svc.tick(now)  # 第 5 次
    assert svc.restart_at == now + 600


def test_service_does_not_start_a_second_one_when_already_online(popen_calls):
    """AI 已經有人開起來（網頁按鈕或手動執行）就沿用，啟動器不開第二個 llama-server。"""
    online = [True]
    svc = launcher.Service("bonsai", ["fake"], {}, skip_if=lambda: online[0])
    svc.tick(0.0)
    svc.tick(10.0)
    assert popen_calls == [] and svc.proc is None
    assert svc.crash_times == []  # 沿用不算當掉

    online[0] = False  # 那個 AI 後來不見了：下一次檢查就由啟動器接手
    svc.tick(20.0)
    assert len(popen_calls) == 1


def test_service_start_failure_counts_as_a_crash(monkeypatch):
    def _boom(command, **kwargs):
        raise FileNotFoundError("cmd")

    monkeypatch.setattr(launcher.subprocess, "Popen", _boom)
    svc = launcher.Service("board", ["fake"], {})
    svc.tick(3.0)
    assert svc.proc is None and svc.restart_at == 13.0


def test_log_rotates_at_the_size_limit(tmp_path, monkeypatch):
    """logs/launcher.log 超過上限就換新檔（舊的留成 launcher.log.1）。"""
    monkeypatch.setattr(launcher, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(launcher, "LOG_MAX_BYTES", 2000)
    monkeypatch.setattr(launcher, "print", lambda *a, **k: None, raising=False)
    launcher.setup_logging()
    handlers = list(launcher._logger.handlers)
    try:
        for i in range(60):
            launcher.log(f"第 {i} 行：" + "x" * 80, tag="bonsai")  # 子程序的輸出（只進檔案）
    finally:
        for handler in handlers:
            handler.close()
            launcher._logger.removeHandler(handler)

    logs = tmp_path / "logs"
    assert (logs / "launcher.log.1").is_file()
    assert (logs / "launcher.log").stat().st_size <= 2000
    assert not (logs / "launcher.log.2").exists()  # 只留一份舊的
