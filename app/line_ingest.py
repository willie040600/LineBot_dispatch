"""LINE 群組事件收件：去重、群組角色、防迴圈綁單、回覆提示與一鍵轉單草稿。

所有判斷都是固定規則（不跑 AI），同一批事件不論處理幾次結果都相同：
1. 同一個事件編號只處理一次（LINE 重送不會變兩筆）。
2. 看板產生的「#單號 v版本」訊息被貼回群組 → 防迴圈，不進收件匣，只綁定到該單。
3. 有人「回覆」已綁定的訊息，或訊息裡提到某張單號 → 該單亮「新 LINE 回覆」，
   但絕不改訂單狀態與版本，所以不會跟正在改單的同事衝突。
4. LINE 機器人的規則（`bot_router.route`，例如叫車文字排 AI 讀單）→ 狀態 `auto`，不進收件匣。
   一對一的私訊與加好友（`bot_direct`，F11 未派查詢）也是 `auto`：回覆在交易外先算好，提交後才發。
5. 已設定角色的群組（華碩／專車／客戶／大車／小車）其他的文字、圖片、檔案 → 進收件匣待轉單。
6. 其他（未設定群組、貼圖、加入群組等事件）→ 只留紀錄；機器人被加入群組時記下群組名稱。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any

import httpx

from . import ai_draft, bot_direct, bot_router, clock, db, guardrails, http_tls, line_send, parsers
from . import textutil as tu

logger = logging.getLogger(__name__)

ACTIVE_ROLES = ("華碩", "專車", "客戶", "大車", "小車")
GROUP_ROLES = ("ignored", *ACTIVE_ROLES)
INTAKE_TYPES = ("text", "image", "file")
MAX_MEDIA_BYTES = 10 * 1024 * 1024
# 同一則事件處理失敗幾次就不再重試、改放進收件匣（`_park_poison_event`）；拉取每 10 秒一次，5 次約一分鐘，
# 足夠吸收暫時性的資料庫鎖住。次數只記在記憶體（event_id → 次數）。
POISON_FAILURES = 5
_event_failures: dict[str, int] = {}
_failures_lock = threading.Lock()
LINE_CONTENT_URL = "https://api-data.line.me/v2/bot/message/{message_id}/content"

# 看板產生的標準訊息一定是「#1201-001 v3」這種「單號＋版本」格式。
_ECHO_RE = re.compile(r"#(\d{4}-\d{3})\s*[vV]\d+")
_ORDER_NO_RE = re.compile(r"#(\d{4}-\d{3})\b")

_EVENT_LABELS = {
    "join": "機器人被加入群組",
    "leave": "機器人被移出群組",
    "memberJoined": "有成員加入群組",
    "memberLeft": "有成員離開群組",
    "follow": "有人加機器人好友",
    "unfollow": "有人封鎖機器人",
    "unsend": "有人收回訊息",
    "postback": "按鈕回傳",
}
_MESSAGE_LABELS = {"image": "[圖片]", "sticker": "[貼圖]", "video": "[影片]", "audio": "[語音]", "location": "[位置]"}

DEMO_GROUP_ID = "C-demo-taisong-truck"
# 示範群用「客戶」角色：專車群的叫車文字現在會直接交給 AI 讀單，客戶群的文字才會進收件匣示範一鍵轉單。
DEMO_GROUP_NAME = "示範｜客戶叫車群"
DEMO_ORDER_NO = "#1201-001"


# ---------------------------------------------------------------- 事件整理
def _snippet(text: str, limit: int = 60) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _iso_from_ms(value: Any) -> str | None:
    try:
        return datetime.fromtimestamp(int(value) / 1000, clock.TAIPEI).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _iso_from_relay(value: Any) -> str | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=clock.TAIPEI)
    return parsed.astimezone(clock.TAIPEI).isoformat(timespec="seconds")


def _mentionees(message: dict[str, Any], text: str) -> list[dict[str, str]]:
    """文字訊息裡 @ 到、LINE 有給 userId 的人：[{"user_id", "text"}]，text 是訊息裡那一段「@暱稱」。
    派車配對用 userId 對司機名單（`dispatch._mention_names`），比對暱稱準。"""
    mention = message.get("mention") if isinstance(message.get("mention"), dict) else {}
    found: list[dict[str, str]] = []
    for item in mention.get("mentionees") or []:
        if not isinstance(item, dict) or not item.get("userId"):
            continue
        try:
            start, length = int(item.get("index")), int(item.get("length"))
        except (TypeError, ValueError):
            continue
        found.append({"user_id": str(item["userId"]), "text": text[start:start + length]})
    return found


def _normalize(item: Any) -> dict[str, Any] | None:
    """接受中繼站格式 {event_id, received_at, event} 或 LINE 原始事件；無法辨識時回傳 None。"""
    if not isinstance(item, dict):
        return None
    if "event" in item:
        event = item.get("event")
        relay_id = str(item.get("event_id") or "")
        relay_received = item.get("received_at")
    else:
        event, relay_id, relay_received = item, "", None
    if not isinstance(event, dict):
        return {"invalid": True, "event_id": relay_id}

    event_id = relay_id or str(event.get("webhookEventId") or "")
    if not event_id:
        canonical = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        event_id = "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    source = event.get("source") if isinstance(event.get("source"), dict) else {}
    event_type = str(event.get("type") or "")
    message = event.get("message") if event_type == "message" and isinstance(event.get("message"), dict) else {}
    line_type = str(message.get("type") or "")
    msg_type = line_type if line_type in ("text", "image", "file", "sticker") else "other"

    if event_type != "message":
        raw_text = f"[{_EVENT_LABELS.get(event_type, event_type or '未知事件')}]"
    elif msg_type == "text":
        raw_text = str(message.get("text") or "")
    elif msg_type == "file":
        raw_text = f"[檔案] {message.get('fileName') or '未命名檔案'}"
    else:
        raw_text = _MESSAGE_LABELS.get(line_type, "[其他訊息]")

    timestamp = event.get("timestamp")
    return {
        "invalid": False,
        "event_id": event_id[:200],
        "event_type": event_type,
        "source_type": str(source.get("type") or ""),
        "group_id": str(source.get("groupId") or source.get("roomId") or ""),
        "user_id": str(source.get("userId") or ""),
        "reply_token": str(event.get("replyToken") or ""),
        "message_id": str(message.get("id") or ""),
        "quoted_message_id": str(message.get("quotedMessageId") or ""),
        "msg_type": msg_type,
        "raw_text": raw_text,
        "file_name": str(message.get("fileName") or ""),
        "mentions": _mentionees(message, raw_text) if msg_type == "text" else [],
        "timestamp": timestamp if isinstance(timestamp, (int, float)) else None,
        "received_at": _iso_from_ms(timestamp) or _iso_from_relay(relay_received) or clock.now_iso(),
    }


# ---------------------------------------------------------------- 判斷規則
def _find_order(conn: sqlite3.Connection, order_no: str) -> dict[str, Any] | None:
    # 單號每年會重複，取最新一張未封存的。
    return db.one(
        conn,
        "SELECT id, order_no FROM orders WHERE order_no = ? AND status != 'archived' ORDER BY id DESC LIMIT 1",
        (order_no,),
    )


def _orders_in(conn: sqlite3.Connection, pattern: re.Pattern[str], text: str) -> list[dict[str, Any]]:
    found: dict[int, dict[str, Any]] = {}
    for number in dict.fromkeys(pattern.findall(tu.norm(text))):
        if order := _find_order(conn, f"#{number}"):
            found[order["id"]] = order
    return list(found.values())


def _group_role(conn: sqlite3.Connection, group_id: str) -> str:
    row = db.one(conn, "SELECT role FROM line_groups WHERE group_id = ?", (group_id,)) if group_id else None
    return row["role"] if row else "ignored"


def _classify(conn: sqlite3.Connection, n: dict[str, Any]) -> dict[str, Any]:
    """回傳 {status, order, note, bind, decision}；order 為要綁定或亮提示的訂單，decision 是機器人的判斷。
    私訊與加好友多一個 `direct: True`（沒有 decision，回覆由 `bot_direct.handle_direct` 在交易外先算好）。"""
    if bot_direct.is_direct(n):
        allowed = bot_direct.is_allowed(conn, n["user_id"])
        return {"status": "auto", "order": None, "bind": "", "decision": None, "direct": True,
                "note": bot_direct.note_for(n, allowed)}
    if n["event_type"] != "message":
        return {"status": "ignored", "order": None, "note": "非訊息事件，僅留紀錄", "bind": "", "decision": None}

    text = n["raw_text"] if n["msg_type"] == "text" else ""
    echoed = _orders_in(conn, _ECHO_RE, text) if text else []
    if len(echoed) == 1:
        order = echoed[0]
        return {"status": "bound_order", "order": order, "bind": "echo", "decision": None,
                "note": f"防迴圈：看板產生的 {order['order_no']} 訊息貼回群組，已自動綁定該單，不進收件匣"}
    if len(echoed) > 1:
        return {"status": "bound_order", "order": None, "bind": "", "decision": None,
                "note": f"防迴圈：訊息含 {len(echoed)} 張單號（例如總表），只過濾、不綁定單一訂單"}

    role = _group_role(conn, n["group_id"])
    decision = bot_router.route(conn, n, role)
    if decision and decision.kind != "media_inbox":
        return {"status": "auto", "order": None, "bind": "", "note": decision.note, "decision": decision}
    # media_inbox 照看板原本的規則走：回覆已綁單的訊息只亮提示，其他進收件匣。

    if n["quoted_message_id"]:
        row = db.one(
            conn,
            "SELECT o.id, o.order_no FROM order_line_messages m JOIN orders o ON o.id = m.order_id "
            "WHERE m.message_id = ?",
            (n["quoted_message_id"],),
        )
        if row:
            return {"status": "reply_noted", "order": row, "bind": "reply", "decision": None,
                    "note": f"回覆了 {row['order_no']} 的訊息"}

    mentioned = _orders_in(conn, _ORDER_NO_RE, text) if text else []
    if len(mentioned) == 1:
        order = mentioned[0]
        return {"status": "reply_noted", "order": order, "bind": "mention", "decision": None,
                "note": f"訊息提到 {order['order_no']}"}

    if role in ACTIVE_ROLES and n["msg_type"] in INTAKE_TYPES:
        note = f"訊息提到多張單號（{len(mentioned)} 張），請人工判斷" if len(mentioned) > 1 else ""
        return {"status": "pending", "order": None, "bind": "", "note": note, "decision": decision}
    if role not in ACTIVE_ROLES:
        note = "未設定群組預設忽略、僅留紀錄" if n["group_id"] else "非群組訊息，僅留紀錄"
    else:
        note = "貼圖或其他訊息類型不進收件匣"
    return {"status": "ignored", "order": None, "bind": "", "note": note, "decision": None}


def _event_exists(conn: sqlite3.Connection, event_id: str) -> bool:
    return db.one(conn, "SELECT 1 AS hit FROM line_events WHERE event_id = ?", (event_id,)) is not None


def _bind_message(conn: sqlite3.Connection, message_id: str, order_id: int, reason: str) -> None:
    if message_id:
        conn.execute(
            "INSERT OR IGNORE INTO order_line_messages (message_id, order_id, bound_reason, created_at) "
            "VALUES (?, ?, ?, ?)",
            (message_id, order_id, reason, clock.now_iso()),
        )


# ---------------------------------------------------------------- 附件下載（在資料庫鎖外面做）
def _download_media(n: dict[str, Any]) -> dict[str, Any]:
    token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    if not token:
        return {"error": "尚未設定 LINE 讀取權杖，附件未下載，請到 LINE 群組查看原檔"}
    url = LINE_CONTENT_URL.format(message_id=n["message_id"])
    try:
        # verify 用系統憑證清單（防毒攔截 HTTPS 時才連得上），仍然完整驗證憑證。
        with httpx.Client(timeout=20.0, verify=http_tls.system_ssl_context()) as client:
            with client.stream("GET", url, headers={"Authorization": f"Bearer {token}"}) as resp:
                if resp.status_code != 200:
                    return {"error": f"LINE 附件下載失敗（HTTP {resp.status_code}），請到群組查看原檔"}
                declared = int(resp.headers.get("content-length") or 0)
                if declared > MAX_MEDIA_BYTES:
                    return {"error": "附件超過 10 MB，未下載，請到群組查看原檔"}
                chunks, size = [], 0
                for chunk in resp.iter_bytes():
                    size += len(chunk)
                    if size > MAX_MEDIA_BYTES:
                        return {"error": "附件超過 10 MB，未下載，請到群組查看原檔"}
                    chunks.append(chunk)
                mime = (resp.headers.get("content-type") or "application/octet-stream").split(";")[0].strip()
    except httpx.HTTPError as exc:
        return {"error": f"暫時無法連線 LINE 下載附件（{exc.__class__.__name__}），請到群組查看原檔"}
    if n["file_name"]:
        filename = n["file_name"]
    else:
        ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}.get(mime, "")
        filename = f"line_{n['message_id']}{ext}"
    return {"data": b"".join(chunks), "mime": mime, "filename": filename[:200]}


# ---------------------------------------------------------------- 收件主流程
def _store_event(n: dict[str, Any], media: dict[str, Any] | None, *,
                 member_name: str = "", group_name: str = "",
                 direct: list[line_send.Outgoing] | None = None) -> tuple[str | None, list[line_send.Outgoing]]:
    """單一事件一個交易；回傳 (狀態, 交易提交後要發的 LINE 訊息)，已處理過回傳 (None, [])。

    media／member_name／group_name／direct（私訊的回覆）都是呼叫端在交易外先查好的（連 LINE 或本機 AI 不能放在資料庫鎖裡）。
    """
    now_str = clock.now_iso()
    outgoing: list[line_send.Outgoing] = []
    with db.transaction() as conn:
        if _event_exists(conn, n["event_id"]):
            return None, []
        if n["group_id"]:
            # 群組名稱只在還沒取名時填入（機器人被加入群組時查到的名稱），不蓋掉內勤自己改的名字；角色維持原樣。
            conn.execute(
                "INSERT INTO line_groups (group_id, name, role, updated_at) VALUES (?, ?, 'ignored', ?) "
                "ON CONFLICT(group_id) DO UPDATE SET name = excluded.name, updated_at = excluded.updated_at "
                "WHERE line_groups.name = '' AND excluded.name != ''",
                (n["group_id"], group_name[:60], now_str),
            )
        decision = _classify(conn, n)
        status, order, note = decision["status"], decision["order"], decision["note"]
        if status == "auto" and decision.get("direct"):
            outgoing = direct or []  # 重複的事件在上面就回去了，所以同一則私訊只會回覆一次
        elif status == "auto":
            note, outgoing = bot_router.execute(conn, n, decision["decision"], media, member_name)
            if decision["decision"].inbox:  # 機器人處理完仍要人看：進收件匣（有附件的連原檔一起存）
                status = "pending"

        attachment_id = None
        if status == "pending" and n["msg_type"] in ("image", "file"):
            if media and "data" in media:
                attachment_id = db.insert(conn, "attachments", {
                    "filename": media["filename"], "mime": media["mime"],
                    "data": media["data"], "created_at": now_str,
                })
            elif media and media.get("error"):
                note = "；".join(x for x in (note, media["error"]) if x)
            else:
                note = "；".join(x for x in (note, "附件未下載，請到群組查看原檔") if x)

        db.insert(conn, "line_events", {
            "event_id": n["event_id"],
            "group_id": n["group_id"],
            "user_id": n["user_id"],
            "message_id": n["message_id"],
            "quoted_message_id": n["quoted_message_id"],
            "msg_type": n["msg_type"],
            "raw_text": n["raw_text"],
            "attachment_id": attachment_id,
            "status": status,
            "linked_order_id": order["id"] if order else None,
            "note": note,
            "received_at": n["received_at"],
            "created_at": now_str,
            "mentions_json": json.dumps(n["mentions"], ensure_ascii=False) if n.get("mentions") else "",
        })

        if order and decision["bind"]:
            _bind_message(conn, n["message_id"], order["id"], decision["bind"])
        if status == "bound_order" and order:
            db.audit(conn, "line_echo_bound", "LINE 群組",
                     f"防迴圈：{order['order_no']} 的訊息已貼回 LINE 群組，已綁定此單（不進收件匣）",
                     order_id=order["id"])
        elif status == "reply_noted" and order:
            # 只加提示計數，不碰 status／version／updated_at：同事正在改這張單也不會 409。
            conn.execute(
                "UPDATE orders SET line_reply_unread = line_reply_unread + 1, last_line_reply_at = ? WHERE id = ?",
                (n["received_at"], order["id"]),
            )
            db.audit(conn, "line_reply_received", "LINE 群組",
                     f"收到新的 LINE 回覆：{_snippet(n['raw_text'])}", order_id=order["id"])
    return status, outgoing


def _direct_reply(n: dict[str, Any]) -> list[line_send.Outgoing]:
    """私訊（F11）的回覆。算不出來就只記 log、不回覆：事件照樣存下並確認，不然這一則會每次拉取都卡住整條佇列。"""
    try:
        return bot_direct.handle_direct(n)
    except Exception:
        logger.exception("私訊 %s 的回覆算不出來，只留紀錄", n["event_id"])
        return []


def _prefetch(n: dict[str, Any], fetch_media: bool) -> dict[str, Any]:
    """在資料庫鎖外面先做要連 LINE 的事：下載附件、查發話人名稱、機器人被加入時查群組名稱、算私訊的回覆。"""
    with db.reading() as conn:
        if _event_exists(conn, n["event_id"]):
            return {"media": None}
        decided = _classify(conn, n)
    bot = decided["decision"]
    extra: dict[str, Any] = {"media": None}
    if decided.get("direct"):
        extra["direct"] = _direct_reply(n)  # 狀態查詢要連本機 AI，所以在交易外先算好
        return extra
    wants_media = decided["status"] == "pending" or (bot is not None and bot.needs_media)
    if fetch_media and wants_media and n["msg_type"] in ("image", "file") and n["message_id"]:
        extra["media"] = _download_media(n)
    if bot is not None and bot.needs_member_name:
        extra["member_name"] = line_send.member_name(n["group_id"], n["user_id"])
    if n["event_type"] == "join" and n["source_type"] == "group":
        extra["group_name"] = line_send.group_name(n["group_id"])
    return extra


def _count_failure(event_id: str) -> int:
    """這則事件又處理失敗一次，回傳累計幾次（只記在記憶體：程式重開就重算，最多多試幾輪）。"""
    with _failures_lock:
        _event_failures[event_id] = _event_failures.get(event_id, 0) + 1
        return _event_failures[event_id]


def _clear_failures(event_id: str) -> None:
    with _failures_lock:
        _event_failures.pop(event_id, None)


def _park_poison_event(n: dict[str, Any], exc: Exception) -> tuple[str | None, list[line_send.Outgoing]] | None:
    """同一則事件失敗滿 POISON_FAILURES 次（跨好幾輪拉取，暫時性的資料庫鎖住已經吸收掉了）：不再跑機器人規則，
    只記一列 pending 事件（放進收件匣請人工處理），讓呼叫端確認刪除、後面的事件照常處理，並通知提醒對象一次
    （之後中繼站重送也只會被當成重複的事件）。連這一列都寫不進去就回 None，照舊停下、下次再試。
    只記例外的類別，不記訊息（可能夾帶訊息內容）。"""
    note = f"處理失敗（{exc.__class__.__name__}），請人工處理"
    try:
        with db.transaction() as conn:
            if _event_exists(conn, n["event_id"]):
                return None, []
            db.insert(conn, "line_events", {
                "event_id": n["event_id"], "group_id": n["group_id"], "user_id": n["user_id"],
                "message_id": n["message_id"], "quoted_message_id": n["quoted_message_id"],
                "msg_type": n["msg_type"], "raw_text": n["raw_text"], "status": "pending", "note": note,
                "received_at": n["received_at"], "created_at": clock.now_iso(),
            })
    except Exception:
        logger.exception("LINE 事件 %s 失敗太多次，連放進收件匣都寫不進去，稍後重試", n["event_id"])
        return None
    _clear_failures(n["event_id"])
    logger.warning("LINE 事件 %s 處理失敗 %s 次，已放進收件匣請人工處理", n["event_id"], POISON_FAILURES)
    return "pending", [line_send.Outgoing(
        "notify", f"有一則 LINE 訊息處理失敗 {POISON_FAILURES} 次（{exc.__class__.__name__}），"
                  f"已放進收件匣請人工處理：{_snippet(n['raw_text'])}")]


def ingest_line_events(events: list[dict[str, Any]], *, fetch_media: bool = True) -> dict[str, Any]:
    """處理一批事件；回傳統計與 processed_ids（可以向中繼站確認刪除的事件編號）。

    任一事件寫入失敗就停下，後面的事件不確認，下次拉取會依原順序重試。
    同一則事件累計失敗 POISON_FAILURES 次（一直丟例外的「毒事件」）就不再重試：記成 pending 事件請人工處理、
    確認刪除並通知提醒對象一次（`_park_poison_event`），不然它會永遠卡在中繼站佇列最前面，所有群組的訊息都進不來。
    """
    result: dict[str, Any] = {
        "received": len(events or []), "inserted": 0, "duplicates": 0, "invalid": 0,
        "pending": 0, "converted": 0, "bound_order": 0, "reply_noted": 0, "ignored": 0, "auto": 0,
        "processed_ids": [], "failed_ids": [],
    }
    normalized = []
    for item in events or []:
        n = _normalize(item)
        if n is None or n["invalid"]:
            result["invalid"] += 1
            if n and n["event_id"]:
                # 內容壞掉的事件無法處理，確認刪除以免永遠卡在中繼站佇列最前面。
                logger.warning("略過無法解析的 LINE 事件 %s", n["event_id"])
                result["processed_ids"].append(n["event_id"])
            continue
        normalized.append(n)
    # 同一批先依 LINE 發送時間排序：先處理被回覆的原訊息，再處理回覆。
    normalized.sort(key=lambda n: n["timestamp"] or 0)

    for n in normalized:
        try:
            extra = _prefetch(n, fetch_media)
            status, outgoing = _store_event(n, extra.pop("media"), **extra)
        except Exception as exc:
            logger.exception("LINE 事件 %s 寫入失敗，稍後重試", n["event_id"])
            parked = _park_poison_event(n, exc) if _count_failure(n["event_id"]) >= POISON_FAILURES else None
            if parked is None:
                result["failed_ids"].append(n["event_id"])
                break
            status, outgoing = parked
        else:
            _clear_failures(n["event_id"])
        # 事件已經提交才發話；deliver 自己會開寫入交易。送不出去只記 log，事件照樣確認，不會重收重建。
        try:
            line_send.deliver(outgoing)
        except Exception:
            logger.exception("LINE 事件 %s 的回覆送出失敗", n["event_id"])
        if status is None:
            result["duplicates"] += 1
        else:
            result["inserted"] += 1
            result[status] += 1
        result["processed_ids"].append(n["event_id"])
    return result


# ---------------------------------------------------------------- 收件匣查詢與操作
def _event_summary(conn: sqlite3.Connection, where: str, args: tuple[Any, ...], limit: int) -> list[dict[str, Any]]:
    return db.rows(conn, f"""
        SELECT e.*, COALESCE(g.name, '') AS group_name, COALESCE(g.role, 'ignored') AS group_role,
               o.order_no AS linked_order_no, a.filename AS attachment_filename, a.mime AS attachment_mime
        FROM line_events e
        LEFT JOIN line_groups g ON g.group_id = e.group_id
        LEFT JOIN orders o ON o.id = e.linked_order_id
        LEFT JOIN attachments a ON a.id = e.attachment_id
        WHERE {where}
        ORDER BY e.received_at DESC, e.rowid DESC
        LIMIT ?""", (*args, limit))


def pending_count(conn: sqlite3.Connection) -> int:
    row = db.one(conn, "SELECT COUNT(*) AS n FROM line_events WHERE status = 'pending'")
    return int(row["n"]) if row else 0


def list_inbox(status: str = "pending", limit: int = 100) -> dict[str, Any]:
    with db.reading() as conn:
        if status == "all":
            events = _event_summary(conn, "1 = 1", (), limit)
        else:
            events = _event_summary(conn, "e.status = 'pending'", (), limit)
        groups = db.rows(conn, """
            SELECT g.*, (SELECT COUNT(*) FROM line_events e WHERE e.group_id = g.group_id) AS event_count,
                   (SELECT MAX(received_at) FROM line_events e WHERE e.group_id = g.group_id) AS last_event_at
            FROM line_groups g ORDER BY g.updated_at DESC, g.group_id""")
        count = pending_count(conn)
    return {"events": events, "groups": groups, "pending_count": count}


def get_event(event_id: str) -> dict[str, Any]:
    with db.reading() as conn:
        rows = _event_summary(conn, "e.event_id = ?", (event_id,), 1)
    if not rows:
        raise db.NotFoundError("找不到這則 LINE 訊息")
    return rows[0]


def update_group(group_id: str, *, name: str | None = None, role: str | None = None,
                 actor: str = "內勤調度員") -> dict[str, Any]:
    if role is not None and role not in GROUP_ROLES:
        raise db.AppError("群組角色請選擇：忽略、華碩、專車、客戶、大車或小車。")
    with db.transaction() as conn:
        row = db.one(conn, "SELECT * FROM line_groups WHERE group_id = ?", (group_id,))
        if not row:
            raise db.NotFoundError("找不到這個 LINE 群組")
        new_name = row["name"] if name is None else name.strip()[:60]
        new_role = row["role"] if role is None else role
        conn.execute(
            "UPDATE line_groups SET name = ?, role = ?, updated_at = ? WHERE group_id = ?",
            (new_name, new_role, clock.now_iso(), group_id),
        )
        label = "忽略（僅紀錄）" if new_role == "ignored" else new_role
        db.audit(conn, "line_group_updated", actor, f"LINE 群組「{new_name or '未命名'}」設定為：{label}")
        return db.one(conn, "SELECT * FROM line_groups WHERE group_id = ?", (group_id,)) or {}


def ignore_event(event_id: str, actor: str = "內勤調度員") -> dict[str, Any]:
    with db.transaction() as conn:
        row = db.one(conn, "SELECT * FROM line_events WHERE event_id = ?", (event_id,))
        if not row:
            raise db.NotFoundError("找不到這則 LINE 訊息")
        if row["status"] == "converted":
            raise db.ConflictError("這則訊息已轉成訂單，不能改成忽略。", code="LINE_EVENT_CONVERTED")
        if row["status"] == "pending":
            note = "；".join(x for x in (row["note"], f"{actor} 標記忽略") if x)
            conn.execute("UPDATE line_events SET status = 'ignored', note = ? WHERE event_id = ?", (note, event_id))
    return get_event(event_id)


def build_draft_from_event(event_id: str) -> dict[str, Any]:
    """把收件匣訊息整理成建單草稿；之後仍走一般建單流程（護欄、核對、版本鎖）。"""
    with db.reading() as conn:
        event = db.one(conn, "SELECT * FROM line_events WHERE event_id = ?", (event_id,))
        if not event:
            raise db.NotFoundError("找不到這則 LINE 訊息")
        attachment = db.one(conn, "SELECT * FROM attachments WHERE id = ?", (event["attachment_id"],)) \
            if event["attachment_id"] else None
        role = _group_role(conn, event["group_id"])
        linked = db.one(conn, "SELECT order_no FROM orders WHERE id = ?", (event["linked_order_id"],)) \
            if event["linked_order_id"] else None
    if event["status"] == "converted":
        target = f"訂單 {linked['order_no']}" if linked else "訂單"
        raise db.ConflictError(f"這則訊息已轉成{target}，請勿重複建單。", code="LINE_EVENT_CONVERTED")

    filename = attachment["filename"] if attachment else ""
    if event["msg_type"] == "text":
        draft = parsers.parse_line_text(event["raw_text"])
        status, note = "deterministic_line", "已讀取 LINE 文字並完成派車前自動核對，請確認下方欄位"
    elif attachment and filename.lower().endswith(".xlsx"):
        try:
            draft = parsers.parse_excel_bytes(attachment["data"], filename=filename)
            status, note = "deterministic_excel", "已讀取群組內的客戶 Excel，完成明細加總與自動核對"
        except Exception as exc:  # 檔案壞掉仍可手動建單
            draft = ai_draft._offline_image_draft(filename, "")["draft"]
            status, note = "offline", f"Excel 無法讀取（{exc.__class__.__name__}），已保留原檔，請手動填寫"
    else:
        reason = "已保留群組內的附件，請對照原圖手動填寫關鍵欄位" if attachment \
            else "附件未下載，請到 LINE 群組查看原檔後手動填寫"
        draft = ai_draft._offline_image_draft(filename or event["raw_text"], reason)["draft"]
        draft["note"] = f"LINE 群組附件：{filename or event['raw_text']}"
        draft["source_text"] = event["raw_text"]
        status, note = "offline", reason

    if attachment:
        draft["attachment_id"] = attachment["id"]
    if draft.get("fleet_type") in (None, "", "未指定") and role in ("大車", "小車"):
        draft["fleet_type"] = role
        draft["guardrails"] = guardrails.run(draft)
    if event["msg_type"] == "text":
        draft["source"] = "line_text"
    return {"ai_status": status, "ai_note": note, "draft": draft, "line_event_id": event_id}


def mark_converted_in(conn: sqlite3.Connection, event_id: str, order_id: int, actor: str) -> None:
    """在呼叫端的交易內標記已轉單；與建單同一個交易，失敗就一起復原。"""
    row = db.one(conn, "SELECT * FROM line_events WHERE event_id = ?", (event_id,))
    if not row:
        raise db.NotFoundError("找不到要轉單的 LINE 訊息")
    if row["status"] == "converted" and row["linked_order_id"] != order_id:
        raise db.ConflictError("這則 LINE 訊息已經轉成其他訂單，請勿重複建單。", code="LINE_EVENT_CONVERTED")
    conn.execute(
        "UPDATE line_events SET status = 'converted', linked_order_id = ? WHERE event_id = ?",
        (order_id, event_id),
    )
    _bind_message(conn, row["message_id"], order_id, "converted")
    db.audit(conn, "line_event_converted", actor, f"由 LINE 收件匣轉單：{_snippet(row['raw_text'])}",
             order_id=order_id)


def mark_event_converted(event_id: str, order_id: int, actor: str = "內勤調度員") -> dict[str, Any]:
    with db.transaction() as conn:
        if not db.one(conn, "SELECT id FROM orders WHERE id = ?", (order_id,)):
            raise db.NotFoundError(f"找不到訂單 #{order_id}")
        mark_converted_in(conn, event_id, order_id, actor)
    return get_event(event_id)


def clear_order_line_replies(order_id: int, actor: str = "內勤調度員") -> dict[str, Any]:
    """已讀 LINE 回覆：只清提示計數，不改版本。"""
    from . import service  # 避免循環匯入

    with db.transaction() as conn:
        row = db.one(conn, "SELECT id, line_reply_unread FROM orders WHERE id = ?", (order_id,))
        if not row:
            raise db.NotFoundError(f"找不到訂單 #{order_id}")
        if row["line_reply_unread"]:
            conn.execute("UPDATE orders SET line_reply_unread = 0 WHERE id = ?", (order_id,))
            db.audit(conn, "line_replies_read", actor, f"已讀 {row['line_reply_unread']} 則 LINE 回覆",
                     order_id=order_id)
    return service.get_order_by_id(order_id, include_audit=True)


# ---------------------------------------------------------------- 示範模擬（不連網）
_WEEKDAYS = "一二三四五六日"


def _demo_event(text: str, *, user_id: str, quoted: str = "") -> dict[str, Any]:
    token = uuid.uuid4().hex[:16]
    message: dict[str, Any] = {"id": f"demo-msg-{token}", "type": "text", "text": text}
    if quoted:
        message["quotedMessageId"] = quoted
    return {
        "type": "message",
        "mode": "active",
        "timestamp": int(clock.now().timestamp() * 1000),
        "webhookEventId": f"demo-{token}",
        "deliveryContext": {"isRedelivery": False},
        "source": {"type": "group", "groupId": DEMO_GROUP_ID, "userId": user_id},
        "message": message,
    }


def _ensure_demo_group() -> None:
    now_str = clock.now_iso()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO line_groups (group_id, name, role, updated_at) VALUES (?, ?, '客戶', ?) "
            "ON CONFLICT(group_id) DO UPDATE SET name = excluded.name, role = '客戶', updated_at = excluded.updated_at",
            (DEMO_GROUP_ID, DEMO_GROUP_NAME, now_str),
        )


def _demo_order_id() -> int:
    with db.reading() as conn:
        order = _find_order(conn, DEMO_ORDER_NO)
    if not order:
        raise db.ConflictError(f"找不到示範單 {DEMO_ORDER_NO}，請先按「重設示範」。", code="DEMO_ORDER_MISSING")
    return int(order["id"])


def _latest_echo_message(order_id: int) -> str:
    with db.reading() as conn:
        row = db.one(conn, "SELECT message_id FROM order_line_messages WHERE order_id = ? AND bound_reason = 'echo' "
                           "ORDER BY created_at DESC, rowid DESC LIMIT 1", (order_id,))
    return row["message_id"] if row else ""


def simulate_scenario(scenario: str) -> dict[str, Any]:
    from . import service  # 避免循環匯入

    _ensure_demo_group()
    if scenario == "new_order":
        day = clock.today() + timedelta(days=1)
        text = (
            "客戶：示範精密科技 G\n"
            "龜山工業區 G 倉 → 台北港物流園區\n"
            f"出車日：{day.month:02d}/{day.day:02d} (週{_WEEKDAYS[day.weekday()]}) 26T大車\n"
            "1. 機台零件 4板 1,200kg\n"
            "2. 包材 2板 600kg\n"
            "總重：1,500kg\n"
            "備註：上午 9 點前到倉"
        )
        result = ingest_line_events([_demo_event(text, user_id="U-demo-customer")], fetch_media=False)
        message = "已模擬客戶群收到叫車訊息（明細 1,800 kg 與總重 1,500 kg 不符），請到「待處理訊息」一鍵轉單。"
    elif scenario == "echo_loop":
        order_id = _demo_order_id()
        text = service.get_order_by_id(order_id, include_audit=False)["line_text"]
        result = ingest_line_events([_demo_event(text, user_id="U-demo-dispatcher")], fetch_media=False)
        message = f"內勤把 {DEMO_ORDER_NO} 貼回群組：已自動防迴圈，不進收件匣，並綁定到該單。"
    elif scenario == "reply_change":
        order_id = _demo_order_id()
        quoted = _latest_echo_message(order_id)
        prefix = ""
        if not quoted:
            ingest_line_events([_demo_event(
                service.get_order_by_id(order_id, include_audit=False)["line_text"],
                user_id="U-demo-dispatcher")], fetch_media=False)
            quoted = _latest_echo_message(order_id)
            prefix = f"（已先自動模擬貼回 {DEMO_ORDER_NO}）"
        result = ingest_line_events(
            [_demo_event("這張改明天 10:00 裝貨，麻煩調整，謝謝！", user_id="U-demo-customer", quoted=quoted)],
            fetch_media=False,
        )
        message = f"{prefix}客戶回覆 {DEMO_ORDER_NO} 要求改期：訂單卡片已亮「新 LINE 回覆」，訂單內容與版本都沒有被改動。"
    else:
        raise db.AppError("未知的示範情境")
    return {"scenario": scenario, "message": message, "result": result}
