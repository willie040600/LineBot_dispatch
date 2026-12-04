"""LINE 發話的唯一出口：回覆、推播、發話總開關、`line_outbox` 紀錄。

機器人所有對 LINE 說的話都交給 `deliver()`；除了這裡的 `_post`，沒有第二個地方會連 LINE API
（看板原本的手動提醒按鈕 `line_format.dispatch_one_way_push` 另走自己的路，保留不動）。

每則訊息一定寫一列 `line_outbox`，狀態是下列其中之一：
  sent           已送出
  muted          設定「LINE發話」不是「開啟」，只留紀錄（試跑期間預設如此）
  not_configured 沒有 token，或 notify 沒有設定「提醒對象ID」，沒送
  stale_skipped  回覆的事件太舊，權杖多半已失效；不送，也不改成推播
  failed         缺收件對象／回覆權杖、LINE 回 4xx/5xx 或連不上
`deliver` 不會因為網路或 LINE 的問題丟出例外，錯誤只記在 `detail`。

連不上 LINE（DNS 查不到、連線失敗、連線逾時）會再試最多 4 次，各等 1、3、6、10 秒（`RETRY_WAITS`，最多等 20 秒）；
一則訊息只留一列紀錄，是最後的結果，重試過幾次寫在 `detail`。只重試「請求根本沒送到 LINE」的錯：
LINE 回了任何 HTTP 狀態、或送出後等回應逾時，都不重試（可能已經發出去，重試會發兩次）。
回覆的權杖約 50 秒內有效，重試等完會超過就不再試（推播、查名稱用完整的時程）。查名稱（GET，沒有副作用）連 ReadTimeout 也會再試。
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote

import httpx

from . import clock, db, http_tls, settings

API_BASE = "https://api.line.me"
REPLY_MAX_AGE_SECONDS = 50  # 事件收到超過這麼久（例：電腦剛開機補拉）就不回覆
MAX_TEXT_LENGTH = 4900  # LINE 單則文字上限 5000，留點餘裕（同看板 dispatch_one_way_push）
_TIMEOUT_SECONDS = 10.0
RETRY_WAITS = (1.0, 3.0, 6.0, 10.0)  # 連不上 LINE 時最多再試 4 次，各等 1、3、6、10 秒（這台電腦的 DNS 斷線有時超過 4 秒）
_sleep = time.sleep  # 測試換成不睡的假函式，不然每次都真的等
_RETRY_KEY = "retry"  # `_post` 失敗時的 body 標記：這個錯可以安全重試（見 `_safe_to_retry`）
_TOKEN_EXPIRED_KEY = "token_expired"  # `_send` 標記：回覆權杖快失效了，沒有試滿
_DETAIL_BODY_LENGTH = 200
_MERGE_SEPARATOR = "\n\n"


@dataclass
class Outgoing:
    """一則要發出去的話。

    reply：用 `reply_token` 回覆；`event_ms` 是事件的 LINE 時間（epoch 毫秒），用來判斷是否過期。
    push：發給 `to`（使用者或群組 ID）。
    notify：發給「提醒對象ID」設定裡的每個人。
    """

    kind: Literal["reply", "push", "notify"]
    text: str
    to: str = ""
    reply_token: str = ""
    event_ms: int | None = None


def deliver(msgs: list[Outgoing]) -> None:
    """把一批訊息送出（或依總開關只記錄）。

    notify 先展開成發給每位提醒對象的 push；同一批裡發給同一對象的 push 合成一則（用空行隔開），
    省 LINE 推播額度。reply 一則一則送，不合併。
    """
    if not msgs:
        return
    with db.reading() as conn:
        enabled = settings.get("LINE發話", conn) == "開啟"
        recipients = settings.ids("提醒對象ID", conn) if any(m.kind == "notify" for m in msgs) else []
    for item in _expand(msgs, recipients):
        _deliver_one(item, enabled)


def group_name(group_id: str) -> str:
    """查群組名稱；沒有 token、查不到或出錯都回空字串。（只是讀取，不受發話總開關影響）"""
    if not group_id:
        return ""
    return _lookup(f"/v2/bot/group/{quote(group_id, safe='')}/summary", "groupName")


def member_name(group_id: str, user_id: str) -> str:
    """查群組成員的顯示名稱；沒有 token、查不到或出錯都回空字串。"""
    if not group_id or not user_id:
        return ""
    return _lookup(f"/v2/bot/group/{quote(group_id, safe='')}/member/{quote(user_id, safe='')}", "displayName")


def list_outbox(limit: int = 50) -> list[dict]:
    """最近的發話紀錄，新的在前。"""
    with db.reading() as conn:
        return db.rows(conn, "SELECT * FROM line_outbox ORDER BY id DESC LIMIT ?", (max(1, limit),))


def _post(path: str, payload: dict | None = None, method: str = "POST") -> tuple[int, dict]:
    """全系統唯一真正連 LINE 的地方。回傳 (HTTP 狀態碼, JSON 內容)；連線失敗回 (0, {"error": ...})，不丟例外。"""
    headers = {"Authorization": f"Bearer {_token()}"}
    try:
        # verify 用系統憑證清單（防毒攔截 HTTPS 時才連得上），仍然完整驗證憑證。
        with httpx.Client(timeout=_TIMEOUT_SECONDS, verify=http_tls.system_ssl_context()) as client:
            response = client.request(method, API_BASE + path, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        return 0, {"error": f"{type(exc).__name__}: {exc}", _RETRY_KEY: _safe_to_retry(exc, method)}
    try:
        body = response.json()
    except ValueError:
        body = {"raw": response.text[:_DETAIL_BODY_LENGTH]}
    return response.status_code, body if isinstance(body, dict) else {"data": body}


def _safe_to_retry(exc: httpx.HTTPError, method: str) -> bool:
    """這個連線錯誤能不能安全地再試一次：只有「請求根本沒送到 LINE」的錯。

    連線失敗（含 DNS 查不到，例如 getaddrinfo failed）、連線逾時：LINE 沒收到，再試不會重複。
    送出後等回應逾時（ReadTimeout）、寫出逾時（WriteTimeout）：LINE 可能已經處理了，POST 再送會變成同一句話發兩次，不試；
    GET（查名稱）只是讀取，重複送出沒有副作用，ReadTimeout 也可以再試。
    """
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return True
    return method == "GET" and isinstance(exc, httpx.ReadTimeout)


def _send(path: str, payload: dict | None = None, method: str = "POST", *, retry_until_ms: int | None = None
          ) -> tuple[int, dict, int]:
    """`_post` 加上「連不上 LINE 就再試」：回傳 (HTTP 狀態碼, 內容, 重試了幾次)。

    只有 `_post` 標明可以安全重試的連線錯誤才重試，最多再試 `len(RETRY_WAITS)` 次，每次先等 RETRY_WAITS 的秒數；
    LINE 回了任何 HTTP 狀態（200、4xx、5xx）都不重試。
    `retry_until_ms`：回覆權杖在這個時間（epoch 毫秒）之後多半失效；等完這次會超過就不再試，直接當作失敗。
    呼叫端不能握著資料庫交易（會等最多幾秒）；目前的呼叫端都在交易外（收件流程的 `_prefetch`、各處在提交後才 `deliver`）。
    """
    retries = 0
    while True:
        status, body = _post(path, payload, method)
        if status != 0 or not body.get(_RETRY_KEY) or retries >= len(RETRY_WAITS):
            return status, body, retries
        wait = RETRY_WAITS[retries]
        if retry_until_ms is not None and clock.now().timestamp() * 1000 + wait * 1000 > retry_until_ms:
            return status, {**body, _TOKEN_EXPIRED_KEY: True}, retries
        _sleep(wait)
        retries += 1


def _token() -> str:
    """每次呼叫才讀環境變數，改了不用重開程式。"""
    return os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "").strip()


def _expand(msgs: list[Outgoing], recipients: list[str]) -> list[Outgoing]:
    """notify 展開成每位提醒對象一則 push，再把同一對象的 push 合成一則；順序依第一次出現。"""
    result: list[Outgoing] = []
    merged: dict[tuple[str, str], Outgoing] = {}

    def add(kind: Literal["push", "notify"], to: str, text: str) -> None:
        item = merged.get((kind, to))
        if item is None:
            item = merged[(kind, to)] = Outgoing(kind, text, to=to)
            result.append(item)
        else:
            item.text += _MERGE_SEPARATOR + text

    for msg in msgs:
        if msg.kind == "notify":
            for to in dict.fromkeys(recipients):  # 設定裡重複填的 ID 只算一位，不然同一段文字會併兩次
                add("push", to, msg.text)
            if not recipients:
                add("notify", "", msg.text)  # 沒設定提醒對象：留一列紀錄，不要悄悄丟掉
        elif msg.kind == "push":
            add("push", msg.to.strip(), msg.text)
        else:
            result.append(msg)
    return result


def _deliver_one(item: Outgoing, enabled: bool) -> None:
    text = item.text[:MAX_TEXT_LENGTH]
    target = item.to if item.kind == "push" else ""  # 回覆權杖用過即失效，不寫進紀錄
    if item.kind not in ("reply", "push", "notify"):
        return _log(item.kind, target, text, "failed", "不認識的發送種類")
    if item.kind == "notify":
        return _log(item.kind, target, text, "not_configured", "「提醒對象ID」沒有設定，沒有人可以收")
    if item.kind == "push" and not item.to:
        return _log(item.kind, target, text, "failed", "缺少收件對象")
    if item.kind == "reply" and not item.reply_token:
        return _log(item.kind, target, text, "failed", "缺少回覆權杖")
    if item.kind == "reply" and item.event_ms is not None:
        age_seconds = (clock.now().timestamp() * 1000 - item.event_ms) / 1000
        if age_seconds > REPLY_MAX_AGE_SECONDS:
            return _log(item.kind, target, text, "stale_skipped",
                        f"事件已過 {int(age_seconds)} 秒（上限 {REPLY_MAX_AGE_SECONDS}），不回覆也不改推播")
    if not enabled:
        return _log(item.kind, target, text, "muted", "「LINE發話」是關閉的，只記錄不送出")
    if not _token():
        return _log(item.kind, target, text, "not_configured", "沒有設定 LINE_CHANNEL_ACCESS_TOKEN")

    message = {"type": "text", "text": text}
    if item.kind == "reply":
        path, payload = "/v2/bot/message/reply", {"replyToken": item.reply_token, "messages": [message]}
    else:
        path, payload = "/v2/bot/message/push", {"to": item.to, "messages": [message]}
    # 回覆的權杖過了 REPLY_MAX_AGE_SECONDS 多半就失效：重試等完會超過這個時間就不再試
    retry_until_ms = None
    if item.kind == "reply" and item.event_ms is not None:
        retry_until_ms = item.event_ms + REPLY_MAX_AGE_SECONDS * 1000
    try:
        status, body, retries = _send(path, payload, retry_until_ms=retry_until_ms)
    except Exception as exc:  # 發話出口不能把錯誤丟回呼叫端（可能是收件迴圈或排程）
        return _log(item.kind, target, text, "failed", f"{type(exc).__name__}: {exc}"[:_DETAIL_BODY_LENGTH])
    if 200 <= status < 300:  # 一則訊息只留一列紀錄：最後的結果；重試過的在 detail 註明
        return _log(item.kind, target, text, "sent", f"連不上 LINE，重試 {retries} 次後送出" if retries else "")
    _log(item.kind, target, text, "failed", _describe_failure(status, body) + _retry_note(retries, body))


def _retry_note(retries: int, body: dict) -> str:
    notes = []
    if retries:
        notes.append(f"已重試 {retries} 次")
    if body.get(_TOKEN_EXPIRED_KEY):
        notes.append("再等下去回覆權杖就失效了，不再重試")
    return f"（{'；'.join(notes)}）" if notes else ""


def _describe_failure(status: int, body: dict) -> str:
    if status == 0:
        return f"連線失敗：{body.get('error', '')}"[:_DETAIL_BODY_LENGTH]
    return f"{status} {json.dumps(body, ensure_ascii=False)[:_DETAIL_BODY_LENGTH]}"


def _log(kind: str, target: str, text: str, status: str, detail: str = "") -> None:
    with db.transaction() as conn:
        db.insert(conn, "line_outbox", {
            "kind": kind, "target": target, "text": text, "status": status,
            "detail": detail, "created_at": clock.now_iso(),
        })


def _lookup(path: str, field: str) -> str:
    if not _token():
        return ""
    try:
        status, body, _ = _send(path, None, "GET")  # 連不上也再試（讀取沒有副作用，ReadTimeout 也試）
    except Exception:
        return ""
    value = body.get(field, "") if 200 <= status < 300 else ""
    return value.strip() if isinstance(value, str) else ""
