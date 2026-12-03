"""Windows 啟動器：雙擊 start_board.bat 或登入時由排程工作 TaisongBoard 執行，負責顧著兩個程序：

  1. 本機 AI（start_bonsai.bat → llama-server，只聽 127.0.0.1）
  2. 派車看板（uvicorn app.main:app --workers 1）

啟動順序：先啟動 AI，等 /health 回應（最多 120 秒；逾時仍繼續，看板會顯示 AI 離線），再啟動看板。
任一個程序結束就等 10 秒後重開（只重開結束的那一個）；1 分鐘內連續當掉 5 次就改等 10 分鐘。
所有輸出（含兩個程序的）寫到 logs/launcher.log，超過 5 MB 換新檔（舊的留成 launcher.log.1）。

AI 由誰管：啟動器在跑的時候，AI 由啟動器管。
- 啟動器給看板的環境變數有 TAISONG_BONSAI_OWNER=launcher，看板的「啟動 AI」按鈕因此完全不會自己開 AI。
- 啟動前、重開前都先探測 /health：只要有任何 HTTP 回應（200，或模型載入中的 503），就代表已經有人
  （例如手動執行 start_bonsai.bat）把它開起來了，沿用它，絕不再開第二個 llama-server。

設定從 local_settings.env 讀（見 local_settings.env.example），已經存在的環境變數優先。
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from app import local_config

ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / "logs"

RESTART_DELAY = 10.0  # 秒：程序結束後等多久重開
CRASH_WINDOW = 60.0  # 秒：算「連續當掉」的時間範圍
CRASH_LIMIT = 5  # 範圍內當掉幾次就改成長等待
COOL_DOWN = 600.0  # 秒：連續當掉後等多久再試
BONSAI_WAIT = 120.0  # 秒：啟動看板前最多等 AI 多久
STOP_GRACE = 10.0  # 秒：停看板時，等它自己收尾多久才強制結束
LOG_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_BONSAI_URL = "http://127.0.0.1:8088"

STOP = threading.Event()  # 收到 Ctrl+C／關機訊號時設起來
_logger = logging.getLogger("launcher")


def next_delay(crash_times: list[float], now: float) -> float:
    """程序結束後要等幾秒再重開。

    crash_times 是這個程序每次結束的時間（已包含這一次）；1 分鐘內到第 5 次就等 10 分鐘，否則等 10 秒。
    不會改動傳進來的 list。
    """
    recent = [t for t in crash_times if now - t <= CRASH_WINDOW]
    return COOL_DOWN if len(recent) >= CRASH_LIMIT else RESTART_DELAY


def bonsai_url() -> str:
    """AI 的位址：BONSAI_API_URL；沒設就用 BONSAI_PORT（預設 8088）。看板（app/ai_draft.py）也是讀 BONSAI_API_URL。"""
    url = os.environ.get("BONSAI_API_URL") or f"http://127.0.0.1:{os.environ.get('BONSAI_PORT') or 8088}"
    return url.rstrip("/")


# 不走系統代理：探測的是本機位址。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def bonsai_online(timeout: float = 1.5) -> bool:
    """AI 的 /health 是不是回 200（模型載入中是 503，算還沒好）。永不丟例外。"""
    try:
        with _OPENER.open(f"{bonsai_url()}/health", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def bonsai_responding(timeout: float = 1.5) -> bool:
    """AI 的位址有沒有任何 HTTP 回應（含載入模型中的 503）；連不上才是 False。永不丟例外。

    決定「要不要再開一個」用這個，不用 bonsai_online：載入中（503）也已經有 llama-server 佔著埠，再開會變兩個。
    """
    try:
        with _OPENER.open(f"{bonsai_url()}/health", timeout=timeout):
            return True
    except urllib.error.HTTPError:
        return True  # 有回應，只是不是 2xx（例如 503 載入中）
    except Exception:
        return False


def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        LOG_DIR / "launcher.log", maxBytes=LOG_MAX_BYTES, backupCount=1, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(tag)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
    _logger.setLevel(logging.INFO)
    _logger.addHandler(handler)
    _logger.propagate = False


def log(message: str, tag: str = "launcher") -> None:
    """寫進 logs/launcher.log；啟動器自己的訊息同時印在視窗上（子程序的輸出只進檔案）。"""
    _logger.info(message, extra={"tag": tag})
    if tag == "launcher":
        try:
            print(f"{time.strftime('%H:%M:%S')} {message}", flush=True)
        except Exception:  # 沒有主控台（例如排程工作在背景跑）或編碼不支援時，印不出來也不要緊
            pass


def _pump(stream, tag: str) -> None:
    """把子程序的輸出一行一行搬進啟動器的 log（由啟動器統一輪替，不讓子程序自己開著 log 檔）。"""
    try:
        for raw in iter(stream.readline, b""):
            log(raw.decode("utf-8", errors="replace").rstrip("\r\n"), tag)
    except (OSError, ValueError):
        pass


def kill_tree(proc: subprocess.Popen) -> None:
    """連同底下的子程序一起結束（cmd 底下還有 llama-server，只殺 cmd 的話顯存不會釋放）。"""
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False, timeout=15
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


class Service:
    """一個要顧著的程序：結束了就排程重開，連續當掉就拉長等待。時間都由呼叫端傳進來，方便測試。"""

    def __init__(
        self,
        name: str,
        command: list[str],
        env: dict[str, str],
        skip_if: Callable[[], bool] | None = None,
    ) -> None:
        self.name = name
        self.command = command
        self.env = env
        # 已經有人把它開起來就不再開第二個（見檔案開頭說明）。
        self.skip_if = skip_if
        self.proc: subprocess.Popen | None = None
        self.crash_times: list[float] = []
        self.restart_at = 0.0
        self._skipping = False

    def start(self) -> None:
        # CREATE_NEW_PROCESS_GROUP：這個視窗按 Ctrl+C 時只有啟動器收到，由它統一收尾；
        # 不加 CREATE_NO_WINDOW：子程序和啟動器同一個主控台，關掉視窗就會一起結束，不會留下佔顯存的 llama-server。
        self.proc = subprocess.Popen(
            self.command,
            cwd=str(ROOT),
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        threading.Thread(target=_pump, args=(self.proc.stdout, self.name), daemon=True).start()
        log(f"已啟動 {self.name}（PID {self.proc.pid}）")

    def _schedule_restart(self, now: float, why: str) -> None:
        self.crash_times = [t for t in self.crash_times if now - t <= CRASH_WINDOW] + [now]
        delay = next_delay(self.crash_times, now)
        self.restart_at = now + delay
        if delay >= COOL_DOWN:
            log(f"{self.name} {why}；1 分鐘內連續當掉 {CRASH_LIMIT} 次，等 {int(delay // 60)} 分鐘再試")
        else:
            log(f"{self.name} {why}，{int(delay)} 秒後重開")

    def tick(self, now: float) -> None:
        """每半秒呼叫一次：偵測結束並排程重開；時間到而且沒在跑就啟動。"""
        if self.proc is not None:
            code = self.proc.poll()
            if code is None:
                return
            self.proc = None
            self._schedule_restart(now, f"結束（代碼 {code}）")
            return
        if now < self.restart_at:
            return
        if self.skip_if is not None and self.skip_if():
            if not self._skipping:
                log(f"{self.name} 已經有人開著（在線上或載入中，不是啟動器開的），沿用它，不再開第二個")
                self._skipping = True
            self.restart_at = now + RESTART_DELAY  # 之後每 10 秒再看一次它還在不在
            return
        self._skipping = False
        try:
            self.start()
        except OSError as exc:
            self._schedule_restart(now, f"啟動失敗（{exc}）")

    def stop(self, graceful: bool = False) -> None:
        """結束這個程序。graceful 時先送 Ctrl+Break 讓它自己收尾（uvicorn 會跑完 shutdown），逾時才強制結束。"""
        proc, self.proc = self.proc, None
        if proc is None or proc.poll() is not None:
            return
        if graceful and sys.platform == "win32":
            try:
                proc.send_signal(signal.CTRL_BREAK_EVENT)
                proc.wait(timeout=STOP_GRACE)
                log(f"已停止 {self.name}")
                return
            except (OSError, subprocess.TimeoutExpired):
                log(f"{self.name} 沒能正常結束（{int(STOP_GRACE)} 秒內），強制結束")
        kill_tree(proc)
        log(f"已停止 {self.name}")


def wait_for_bonsai(bonsai: Service, timeout: float = BONSAI_WAIT) -> bool:
    """啟動看板前等 AI 的 /health；逾時、或 AI 程序已經結束都不再等（看板照常啟動，AI 燈號顯示離線）。"""
    log(f"等本機 AI 準備好（最多 {int(timeout)} 秒）…")
    deadline = time.monotonic() + timeout
    while not STOP.is_set() and time.monotonic() < deadline:
        if bonsai_online():
            log("本機 AI 已就緒")
            return True
        # 沿用別人開的（沒有自己的程序、但埠有回應）：它還在載入就繼續等。
        adopted = bonsai.proc is None and bonsai_responding()
        if not adopted and (bonsai.proc is None or bonsai.proc.poll() is not None):
            log("本機 AI 程序已經結束，先不等它，看板會顯示 AI 離線")
            return False
        STOP.wait(1.0)
    if not STOP.is_set():
        log(f"等了 {int(timeout)} 秒本機 AI 還沒好，先啟動看板（看板會顯示 AI 離線，AI 好了會自動變線上）")
    return False


def acquire_single_instance_lock(path: Path):
    """同一時間只讓一個啟動器在跑（登入自動啟動後又雙擊 start_board.bat 時，第二個直接離開）。

    回傳要握到結束的檔案物件；已經有別的啟動器在跑就回傳 None。程序結束時系統會自動放掉鎖。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    if sys.platform == "win32":
        import msvcrt

        try:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            handle.close()
            return None
    return handle


def build_env() -> dict[str, str]:
    """給兩個子程序的環境變數：目前的環境（含 local_settings.env）加上編碼設定，並讓 AI 的位址、埠號一致。"""
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"  # 子程序輸出一律 UTF-8，才不會在繁中 Windows 的 log 裡變亂碼
    env["PYTHONUNBUFFERED"] = "1"
    env["TAISONG_BONSAI_OWNER"] = "launcher"  # 告訴看板：AI 由啟動器管，看板的「啟動 AI」按鈕不要自己開
    url = bonsai_url()
    env["BONSAI_API_URL"] = url  # 看板連的位址
    env["BONSAI_PORT"] = str(urlparse(url).port or 8088)  # start_bonsai.bat 聽的埠號
    return env


def build_services(env: dict[str, str], host: str, port: str) -> tuple[Service, Service]:
    """(本機 AI, 看板)。AI 用 bonsai_responding 判斷有沒有人已經開著（含載入中），有就沿用、不開第二個。"""
    bonsai = Service("bonsai", ["cmd", "/c", str(ROOT / "start_bonsai.bat")], env, skip_if=bonsai_responding)
    board = Service(
        "board",
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", host, "--port", port, "--workers", "1"],
        env,
    )
    return bonsai, board


def _request_stop(_signum, _frame) -> None:
    STOP.set()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    lock = acquire_single_instance_lock(LOG_DIR / "launcher.lock")  # 這個檔案要握到程序結束，不能提早關
    if lock is None:
        print("看板啟動器已經在執行了，不需要再開一次。")
        return 1
    setup_logging()
    config_file = local_config.default_path()
    loaded = local_config.load(config_file)
    # 只記檔名和筆數，不記內容（裡面有金鑰）。
    log(f"讀取設定檔 {config_file.name}（{len(loaded)} 項）" if loaded else f"沒有 {config_file.name}，全部用預設值")

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):  # Ctrl+C、結束工作、Ctrl+Break 都走正常收尾
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _request_stop)

    host = os.environ.get("HOST") or "0.0.0.0"
    port = os.environ.get("PORT") or "8090"
    bonsai, board = build_services(build_env(), host, port)
    log(f"啟動器開始執行：看板 http://{'127.0.0.1' if host == '0.0.0.0' else host}:{port}，AI {bonsai_url()}")
    try:
        bonsai.tick(time.monotonic())
        wait_for_bonsai(bonsai)
        while not STOP.is_set():
            now = time.monotonic()
            bonsai.tick(now)
            board.tick(now)
            STOP.wait(0.5)
    finally:
        log("啟動器要結束了（收到停止訊號或發生錯誤），正在關閉看板與本機 AI …")
        board.stop(graceful=True)
        bonsai.stop()
        log("啟動器已結束")
    return 0


if __name__ == "__main__":
    sys.exit(main())
