"""背景拉取 LINE 中繼站：拉取 → 收件 → 確認刪除。

只有同時設定 LINE_RELAY_URL 與 LINE_RELAY_KEY 才會啟動一條背景執行緒；沒設定時完全不影響看板。
這條執行緒只做固定規則的收件，不跑 AI，也不回覆 LINE（回覆權杖早已過期）。
看板必須以單一程序執行（uvicorn --workers 1），否則會有多條執行緒搶同一批事件。
"""
from __future__ import annotations

import logging
import os
import threading
from typing import Any

import httpx

from . import clock, http_tls, line_ingest

logger = logging.getLogger(__name__)

PULL_LIMIT = 20
DEFAULT_POLL_SECONDS = 10.0
MAX_BACKOFF_SECONDS = 120.0


def _poll_seconds() -> float:
    try:
        return max(2.0, float(os.environ.get("LINE_POLL_SECONDS", DEFAULT_POLL_SECONDS)))
    except ValueError:
        return DEFAULT_POLL_SECONDS


class RelayPuller:
    def __init__(
        self,
        url: str,
        key: str,
        poll_seconds: float = DEFAULT_POLL_SECONDS,
        *,
        transport: httpx.BaseTransport | None = None,
        fetch_media: bool = True,
    ) -> None:
        self.url = url.rstrip("/")
        self._key = key
        self.poll_seconds = poll_seconds
        self._transport = transport
        self._fetch_media = fetch_media
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._failures = 0
        self._status: dict[str, Any] = {
            "configured": True, "online": False, "last_pull_at": None,
            "last_error": "", "total_pulled": 0, "poll_seconds": poll_seconds,
        }

    # ------------------------------------------------------------ 狀態
    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def _set(self, **values: Any) -> None:
        with self._lock:
            self._status.update(values)

    # ------------------------------------------------------------ 單次循環
    def poll_once(self) -> dict[str, Any]:
        """拉一批、收件、確認；任何錯誤都只記在狀態裡，不往外拋。"""
        headers = {"Authorization": f"Bearer {self._key}"}
        try:
            # verify 用系統憑證清單（防毒攔截 HTTPS 時才連得上）；測試注入的 transport 照常並存。
            with httpx.Client(transport=self._transport, timeout=15.0, verify=http_tls.system_ssl_context()) as client:
                resp = client.get(f"{self.url}/inbox/pull", params={"limit": PULL_LIMIT}, headers=headers)
                resp.raise_for_status()
                items = resp.json().get("events") or []
                ingest = line_ingest.ingest_line_events(items, fetch_media=self._fetch_media) if items else None
                acked = 0
                ids = ingest["processed_ids"] if ingest else []
                if ids:
                    ack = client.post(f"{self.url}/inbox/ack", json={"event_ids": ids}, headers=headers)
                    ack.raise_for_status()
                    acked = int(ack.json().get("acked", 0))
        except Exception as exc:  # 網路、中繼站或資料庫問題都不能讓執行緒死掉
            self._failures += 1
            message = _describe(exc)
            logger.warning("LINE 中繼站拉取失敗：%s", message)
            self._set(online=False, last_error=message)
            return {"ok": False, "error": message, "pulled": 0, "acked": 0}

        self._failures = 0
        with self._lock:
            self._status.update(online=True, last_pull_at=clock.now_iso(), last_error="")
            self._status["total_pulled"] += len(items)
        if ingest and ingest["failed_ids"]:
            self._set(last_error="部分訊息寫入失敗，下次自動重試")
        return {"ok": True, "pulled": len(items), "acked": acked, "ingest": ingest}

    # ------------------------------------------------------------ 背景執行緒
    def _run(self) -> None:
        while not self._stop.is_set():
            result = self.poll_once()
            if result["ok"] and result["pulled"] >= PULL_LIMIT and not (result.get("ingest") or {}).get("failed_ids"):
                continue  # 還有積壓，馬上拉下一批
            delay = self.poll_seconds if result["ok"] else min(
                MAX_BACKOFF_SECONDS, self.poll_seconds * (2 ** min(self._failures - 1, 5)))
            self._stop.wait(delay)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="line-relay-puller", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)
        self._thread = None
        self._set(online=False)


def _describe(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 401:
            return "中繼站拒絕連線（金鑰不符，請檢查 LINE_RELAY_KEY）"
        return f"中繼站回應錯誤（HTTP {code}）"
    if isinstance(exc, httpx.HTTPError):
        return f"無法連線中繼站（{exc.__class__.__name__}）"
    return f"處理失敗（{exc.__class__.__name__}）"


# ---------------------------------------------------------------- 全程式唯一的拉取器
_puller: RelayPuller | None = None
_puller_lock = threading.Lock()


def configured() -> bool:
    return bool(os.environ.get("LINE_RELAY_URL", "").strip() and os.environ.get("LINE_RELAY_KEY", "").strip())


def start_from_env() -> bool:
    """有設定才啟動；回傳是否啟動。"""
    global _puller
    if not configured():
        return False
    with _puller_lock:
        if _puller is None:
            _puller = RelayPuller(
                os.environ["LINE_RELAY_URL"].strip(), os.environ["LINE_RELAY_KEY"].strip(), _poll_seconds()
            )
        _puller.start()
    logger.info("LINE 中繼站拉取已啟動（每 %.0f 秒）", _puller.poll_seconds)
    return True


def stop() -> None:
    global _puller
    with _puller_lock:
        if _puller is not None:
            _puller.stop()
            _puller = None


def status() -> dict[str, Any]:
    with _puller_lock:
        if _puller is not None:
            return _puller.status()
    return {
        "configured": configured(), "online": False, "last_pull_at": None,
        "last_error": "", "total_pulled": 0, "poll_seconds": _poll_seconds(),
    }
