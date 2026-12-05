"""各測試檔共用的輔助：暫存資料庫、LINE 事件產生器、設定值與假的 AI／LINE 送出（全為虛構資料）。

fixture 只有 `isolated_db`（不是 autouse，既有測試檔仍用自己的 fixture）；
其餘都是一般函式，測試檔用 `from conftest import text_event, set_role, ...` 取用。
"""
from __future__ import annotations

import os
from typing import Any

import pytest

# 測試不能讀到這台電腦真正的 local_settings.env（裡面可能有 LINE 金鑰）：app.main 一 import 就會讀它，
# 所以在任何測試 import app 之前，先把路徑指到一個不存在的檔案。
os.environ["TAISONG_LOCAL_SETTINGS"] = os.path.join(os.path.dirname(__file__), "no_such_local_settings.env")
os.environ.pop("TAISONG_WEB_PASSWORD", None)  # 看板密碼只在 test_web_auth.py 裡自己設

from app import ai_draft, clock, db, line_send

GROUP = "Cgroup-test"
USER = "Utest-user"

_LINE_ENV = ("LINE_RELAY_URL", "LINE_RELAY_KEY", "LINE_POLL_SECONDS", "LINE_CHANNEL_ACCESS_TOKEN")
_next_ts = [0]  # 同一個測試裡事件時間的遞增量（毫秒），每個測試歸零


@pytest.fixture(autouse=True)
def _fresh_event_failures():
    """收件流程記在記憶體的「事件失敗次數」不能跨測試累積（各測試的事件編號會重複）。"""
    from app import line_ingest

    line_ingest._event_failures.clear()
    yield
    line_ingest._event_failures.clear()


@pytest.fixture(autouse=True)
def _fresh_event_clock():
    _next_ts[0] = 0
    yield


@pytest.fixture(autouse=True)
def _no_line_retry_wait(monkeypatch):
    """連不上 LINE 時 `line_send` 會等 1、3 秒再重試；測試一律不真的等（要看等了多久的測試自己再換掉 `_sleep`）。"""
    monkeypatch.setattr(line_send, "_sleep", lambda seconds: None)


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    """每個測試一個全新的暫存資料庫，關掉示範資料與背景執行緒，並清掉 LINE 相關環境變數。"""
    monkeypatch.setenv("TAISONG_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("TAISONG_DEMO_MODE", "0")
    monkeypatch.setenv("TAISONG_BACKGROUND", "0")
    for name in _LINE_ENV:
        monkeypatch.delenv(name, raising=False)
    db.init_db()
    yield


def _timestamp(ts_ms: int | None) -> int:
    """事件的 LINE 時間：沒指定就跟著 `clock`（`clock.at` 設的時間或真的現在），同一個測試裡每則再往後 1 秒。
    訊息日（「明天」這類相對日期的基準，`clock.day_of`）因此就是測試設的那天。"""
    if ts_ms is not None:
        return ts_ms
    _next_ts[0] += 1000
    return int(clock.now().timestamp() * 1000) + _next_ts[0]


def _message_event(eid: str, message: dict, source: dict, ts_ms: int | None) -> dict:
    return {
        "type": "message", "mode": "active", "timestamp": _timestamp(ts_ms), "webhookEventId": eid,
        "replyToken": f"rt-{eid}", "source": source, "message": message,
    }


def text_event(eid: str, text: str, *, group: str = GROUP, user: str = USER, msg_id: str = "",
               quoted: str = "", ts_ms: int | None = None) -> dict:
    """群組文字訊息；`quoted` 有值時帶 quotedMessageId（LINE 的「回覆」）。"""
    message: dict[str, Any] = {"id": msg_id or f"m-{eid}", "type": "text", "text": text}
    if quoted:
        message["quotedMessageId"] = quoted
    source = {"type": "group", "groupId": group, "userId": user}
    return _message_event(eid, message, source, ts_ms)


def file_event(eid: str, file_name: str, *, group: str = GROUP, user: str = USER, msg_id: str = "",
               ts_ms: int | None = None) -> dict:
    """群組檔案訊息（LINE 的 file message，內容要另外向 LINE 取）。"""
    message = {"id": msg_id or f"m-{eid}", "type": "file", "fileName": file_name, "fileSize": 1234}
    source = {"type": "group", "groupId": group, "userId": user}
    return _message_event(eid, message, source, ts_ms)


def direct_event(eid: str, text: str, user: str = USER) -> dict:
    """一對一私訊（source 是 user、沒有 groupId）。"""
    message = {"id": f"m-{eid}", "type": "text", "text": text}
    return _message_event(eid, message, {"type": "user", "userId": user}, None)


def set_role(group: str = GROUP, role: str = "專車") -> None:
    """把 LINE 群組設成某個角色（已存在就只改角色）。"""
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO line_groups (group_id, name, role, updated_at) VALUES (?, '測試群', ?, ?) "
            "ON CONFLICT(group_id) DO UPDATE SET role = excluded.role, updated_at = excluded.updated_at",
            (group, role, clock.now_iso()),
        )


def set_setting(key: str, value: str) -> None:
    """直接寫 settings 表（不經過 settings 模組，所以不受它的白名單或快取影響）。"""
    with db.transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
            (key, value, clock.now_iso()),
        )


def fake_ai(monkeypatch, responses: list[dict | Exception]) -> list[tuple]:
    """把 `ai_draft.chat_json` 換成依序回傳（或丟出）`responses` 的假函式。

    回傳的 list 會逐次記下每個呼叫的 `(system, user, schema)`；呼叫次數超過 `responses` 長度會 AssertionError。
    `chat_json` 要到 Task 6 才存在，所以用 raising=False。
    """
    queue = list(responses)
    calls: list[tuple] = []

    def _chat_json(system: str, user: str, schema: dict | None = None, timeout: float = 300.0) -> dict:
        calls.append((system, user, schema))
        assert queue, f"chat_json 被呼叫了第 {len(calls)} 次，但只準備了 {len(responses)} 個回應"
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(ai_draft, "chat_json", _chat_json, raising=False)
    return calls


def sent(monkeypatch) -> list[dict]:
    """把 `line_send._post` 換成只記錄、回傳 `(200, {})` 的假函式；list 內容是 `{"path", "payload", "method"}`。"""
    requests: list[dict] = []

    def _post(path: str, payload: dict | None = None, method: str = "POST") -> tuple[int, dict]:
        requests.append({"path": path, "payload": payload, "method": method})
        return 200, {}

    monkeypatch.setattr(line_send, "_post", _post)
    return requests
