"""LINE 機器人的訊息分類（取代舊 Apps Script 的 `handleMessage_`）：固定規則，不跑 AI。

`route()` 只做判斷、不寫資料；`execute()` 在收件的同一個交易裡套用判斷（例如排 AI 工作），
回傳要寫進 `line_events.note` 的文字和要發的 LINE 訊息（由收件流程在交易提交後才送）。

規則順序照 `程式碼.js:226-257`（spec 5.3 的表格）。`route()` 回 None 代表「機器人不處理」，
交回看板原本的收件規則（回覆提示、提到單號、進收件匣或只留紀錄）。

asus_excel／forwarded_excel（F1／F3）：華碩群貼的 Excel（設定「華碩建單來源」是 Excel 時；是「文字」就照一般檔案進收件匣），
和派車人貼在大／小車群的 Excel。都先在交易外下載檔案（`needs_media`），`execute` 再照「設定」的欄位名稱直接讀、直接寫看板
（`asus_excel`，不跑 AI，所以同一個交易做完）。舊機器人讀完不回覆，讀不到欄位才通知提醒對象，這裡一樣。

driver_done／driver_ack（F6）：大／小車群裡不是派車人的人說「完成／結束／空車」或整句「收到／OK」。
發話人要有 userId 才分得出是誰（沒有就不算司機回報）；不在司機名單裡的人，收件流程會先在交易外查 LINE 暱稱，
`execute` 再用暱稱自動建檔（同舊機器人 driverName_）。這兩種都只寫看板，不跑 AI；司機不回也不會擋任何事。

change／cancel（F7，回覆原訊息寫【異動】或【取消】）排在最前面，任何群組、任何角色都先看這條，
也早於看板原本的「回覆提示」（reply_noted）：找得到原訊息建的單就一定照辦。
找不到原單（例如回覆的是還沒轉單的照片、或看板貼出去的訊息）就不算 F7，`route` 回 None，
交回看板原本的規則（回覆提示亮燈、進收件匣），訊息不會被悄悄吞掉。
例外是 change_wait：原訊息的讀單工作還沒做完、單還沒建好（同一批一起拉進來，或本機 AI 沒開、工作排隊中），
這時排一筆工作在讀單後面，讀完才找原單來取消或異動（見 `_execute_change_wait`）。
change_unquoted：寫了【異動】【取消】卻沒按「回覆」，不知道是哪一張：不排 AI，進收件匣並通知提醒對象（附原文前 60 字），
大／小車群另外回一句教怎麼回覆（`QUOTE_HINT`；華碩群不回話）。
"""
from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import date
from typing import Any

from . import ai_jobs, bot_ai, clock, db, drivers, settings
from .line_send import Outgoing

logger = logging.getLogger(__name__)

KINDS = (
    "order_ai", "dispatch_ai", "change", "cancel", "change_wait", "change_unquoted", "asus_excel", "forwarded_excel",
    "asus_summary_skip", "driver_done", "driver_ack", "media_inbox", "dispatch_no_user",
)
_ACTIVE_ROLES = ("華碩", "專車", "客戶", "大車", "小車")  # 同 line_ingest.ACTIVE_ROLES（那邊 import 這裡，不能反過來）
QUOTE_HINT = "要改或取消哪一張單，請在原本的叫車訊息上長按 →「回覆」，再寫【異動】或【取消】，機器人才知道是哪一張"

_CHANGE_RE = re.compile(r"【異動】|【取消】")
_EXCEL_RE = re.compile(r"\.xlsx?$", re.I)
_ASUS_SUMMARY_RE = re.compile(r"材積|簽單張數")

ORDER_REPLY = "✅ 收到叫車訊息，建單中"
_DRIVER_LINE_RE = re.compile(r"^\s*@", re.M)  # 只算行首的 @（行中間的「盤貨給 @杰宏」不算司機）
# 決定的種類 → 要排的 AI 工作種類（ai_jobs.JOB_TYPES）
_JOB_TYPES = {"order_ai": "order", "dispatch_ai": "dispatch"}


@dataclass
class Decision:
    """kind 是 KINDS 其中之一；note 寫進 line_events.note；reply 有值就用事件的回覆權杖回覆。
    needs_media／needs_member_name：收件流程要先在交易外下載附件／查發話人名稱，再交給 execute。
    inbox：`execute` 處理完仍要人看（例如【取消】沒寫是哪一張、Excel 讀不到），收件流程把事件存成 pending 進收件匣；
    有附件的連原檔一起存（同收件匣原本的規則）。"""

    kind: str
    note: str
    reply: str = ""
    needs_media: bool = False
    needs_member_name: bool = False
    inbox: bool = False


def message_day(n: dict[str, Any]) -> date:
    """這則訊息是哪一天送出的（台北時間）：「明天」這類相對日期以這天為準（`clock.day_of`）。"""
    return clock.day_of(n["received_at"])


def route(conn: sqlite3.Connection, n: dict[str, Any], role: str) -> Decision | None:
    """判斷一則 LINE 事件要由機器人怎麼處理；不寫資料。`n` 是 line_ingest._normalize 的結果。"""
    if n["event_type"] != "message":
        return None
    text = n["raw_text"] if n["msg_type"] == "text" else ""
    is_media = n["msg_type"] in ("image", "file")
    is_excel = n["msg_type"] == "file" and bool(_EXCEL_RE.search(n["file_name"]))

    if _CHANGE_RE.search(text) and n["quoted_message_id"]:
        # F7：兩個詞都寫了就當取消（同舊機器人，先看【取消】）。查不到原單就不是 F7，交回看板原本的規則；
        # 例外：原訊息的讀單工作還沒做完（單還沒建好），不能當查不到，要排在讀單後面等它做完再處理。
        cancel = "【取消】" in text
        if _orders_by_source(conn, n["quoted_message_id"]):
            return Decision("cancel", "取消：回覆原訊息") if cancel else Decision("change", "異動：回覆原訊息")
        if _order_job_unfinished(conn, n["quoted_message_id"]):
            label, then = ("取消", "取消") if cancel else ("異動", "更新")
            return Decision("change_wait", f"{label}：原訊息還在 AI 排隊，讀完後{then}",
                            reply="" if role == "華碩" else f"收到，原訊息還在 AI 排隊，讀完後{then}")  # 華碩群不回覆（同 F7）
        return None
    if _CHANGE_RE.search(text) and role in _ACTIVE_ROLES:
        # P0-2：沒按「回覆」直接寫【取消】【異動】，不知道是哪一張：不排 AI、不猜，進收件匣並通知提醒對象
        return Decision("change_unquoted", "寫了【異動】/【取消】但沒有回覆原訊息，不知道是哪一張，請人工處理",
                        reply=QUOTE_HINT if role in ("大車", "小車") else "", inbox=True)

    if role in ("華碩", "專車"):
        if role == "華碩" and is_excel and settings.get("華碩建單來源", conn) == "Excel":
            return Decision("asus_excel", f"華碩 Excel「{n['file_name']}」，照設定的欄位名稱建單", needs_media=True)  # F1
        if is_media:
            return Decision("media_inbox", "圖片或檔案，請人工轉單", needs_media=True)
        if role == "華碩" and _ASUS_SUMMARY_RE.search(text) and settings.get("華碩建單來源", conn) != "文字":
            return Decision("asus_summary_skip", "華碩彙總文字，以 Excel 為準，只留紀錄")
        if bot_ai.ORDER_WORDS.search(text):
            return Decision("order_ai", "叫車訊息，已排進 AI 讀單")  # F1、F8
        return None

    if role == "客戶":
        if is_media:
            return Decision("media_inbox", "圖片或檔案，請人工轉單", needs_media=True)
        return None

    if role in ("大車", "小車"):
        is_dispatcher = bool(n["user_id"]) and n["user_id"] in settings.ids("派車人ID", conn)
        if is_dispatcher and is_excel:
            return Decision("forwarded_excel", f"轉貼華碩 Excel「{n['file_name']}」", needs_media=True)  # F3
        if not text:
            return None
        if n["user_id"] and not is_dispatcher:  # 沒有 userId 分不出是哪位司機，不算司機回報
            unknown = drivers.by_user_id(conn, n["user_id"]) is None  # 不在名單：先在交易外查 LINE 暱稱
            if bot_ai.DONE_WORDS.search(text):  # F6：先看結束／完成（同舊機器人的順序），再看「收到」
                return Decision("driver_done", "司機回報結束／空車", needs_member_name=unknown)
            if bot_ai.ACK_WORDS.match(text):
                return Decision("driver_ack", "司機回「收到」", needs_member_name=unknown)
        if is_dispatcher:
            return Decision("dispatch_ai", "派車訊息，已排進 AI 配對", reply=_dispatch_reply(text))  # F3
        if not n["user_id"] and "@" in text:
            # P0-5：電腦版 LINE 可能沒帶使用者 ID，分不出是不是派車人：不自動記司機，進收件匣請人看
            return Decision("dispatch_no_user", "有 @ 的訊息但沒有發話人 ID，分不出是不是派車人，請人工確認派車", inbox=True)
        if bot_ai.ORDER_WORDS.search(text):
            return Decision("order_ai", "叫車訊息，已排進 AI 讀單", reply=ORDER_REPLY)  # F2
    return None


def execute(
    conn: sqlite3.Connection,
    n: dict[str, Any],
    decision: Decision,
    media: dict[str, Any] | None,
    member_name: str,
) -> tuple[str, list[Outgoing]]:
    """在收件的交易裡套用判斷；回傳 (line_events.note, 待發訊息)。不可在這裡連 LINE。"""
    note = decision.note
    if decision.kind in ("change", "cancel"):
        return _execute_change(conn, n, decision)
    if decision.kind == "change_wait":
        return _execute_change_wait(conn, n, decision)
    if decision.kind == "dispatch_no_user":
        quoted = " ".join(n["raw_text"].split())[:60]
        return note, [Outgoing("notify", f"{_group_role(conn, n['group_id'])}群有 @ 司機的訊息但 LINE 沒給發話人 ID，沒有自動記派車，"
                                         f"請到收件匣確認：「{quoted}」")]
    if decision.kind == "change_unquoted":
        quoted = " ".join(n["raw_text"].split())[:60]
        return note, [Outgoing("notify", f"有人寫了【異動】/【取消】但沒有回覆原訊息，看不出是哪一張單，請到收件匣處理：「{quoted}」"),
                      *_reply(n, decision.reply)]
    if decision.kind in ("driver_done", "driver_ack"):
        return _execute_driver_report(conn, n, decision.kind, member_name)
    if decision.kind in ("asus_excel", "forwarded_excel"):
        return _execute_excel(conn, n, decision, media)
    if decision.kind in _JOB_TYPES:
        role = _group_role(conn, n["group_id"])
        job_id = ai_jobs.enqueue(
            conn, event_id=n["event_id"], type=_JOB_TYPES[decision.kind], group_role=role,
            message_id=n["message_id"], user_id=n["user_id"], text=n["raw_text"],
        )
        if job_id is None:
            return f"{note}（這則訊息的 AI 工作已經排過）", []
    # asus_summary_skip 只留紀錄；media_inbox 由收件流程照舊存附件、進收件匣。
    return note, _reply(n, decision.reply)


def _execute_change(conn: sqlite3.Connection, n: dict[str, Any], decision: Decision) -> tuple[str, list[Outgoing]]:
    """F7：找出被回覆的那則訊息建的單，【取消】取消有點名的單（`bot_apply.cancel_from_reply`）、【異動】排 AI 工作。

    LINE 上已經發生的事一律記錄，所以這裡不看核對、紅燈、版本；那些只擋人在看板上的操作。
    華碩群不回覆（舊機器人如此）；找不到原單只留紀錄。原訊息有好幾張單、【取消】卻沒寫是哪一張：
    一張都不動，事件進收件匣（`decision.inbox`）並通知提醒對象。
    """
    from . import bot_apply  # 放在函式裡：service → line_ingest → bot_router，頂端 import bot_apply 會繞成圈

    kind = decision.kind
    label = "取消" if kind == "cancel" else "異動"
    orders = bot_apply.orders_by_source(conn, n["quoted_message_id"])
    if not orders:  # route 判斷時找得到、同一個交易裡不會變；萬一沒有就只留紀錄
        return f"{label}：找不到原單", []
    role = _group_role(conn, n["group_id"])
    quiet = role == "華碩"

    if kind == "cancel":
        note, outgoing, cancelled, unclear = bot_apply.cancel_from_reply(conn, orders, n["raw_text"], message_day(n))
        if unclear:
            decision.inbox = True
            if not quiet:
                outgoing += _reply(n, bot_apply.CANCEL_WHICH_HINT)
        elif cancelled and not quiet:
            outgoing += _reply(n, "已取消 " + "、".join(cancelled))
        return note, outgoing

    order_nos = "、".join(o["order_no"] for o in orders)
    job_id = ai_jobs.enqueue(
        conn, event_id=n["event_id"], type="change", group_role=role,
        message_id=n["message_id"], user_id=n["user_id"],
        text=orders[0]["source_text"] + bot_ai.CHANGE_HEADER + n["raw_text"],  # 原文 + 標題 + 異動內容
        order_ids=",".join(str(o["id"]) for o in orders),
    )
    if job_id is None:
        return f"異動 {order_nos}（這則訊息的 AI 工作已經排過）", []
    return f"異動 {order_nos}，已排進 AI 讀取", ([] if quiet else _reply(n, f"收到，{order_nos} 更新中"))


def _execute_change_wait(conn: sqlite3.Connection, n: dict[str, Any], decision: Decision) -> tuple[str, list[Outgoing]]:
    """原訊息的讀單工作還沒做完（單還不存在）：把【取消】【異動】排成一筆工作，放在讀單工作後面。

    佇列依編號先進先出、同一條執行緒一次做一筆，所以輪到這筆時讀單一定做完了（成功、沒讀到單、或失敗滿 3 次變 error）；
    到時候 `bot_apply.handle_change_job` 才找原單（`order_ids` 留空就是這個意思），找不到就放進收件匣並寫明原因，不會悄悄消失。
    工作種類沿用 `change`（【取消】由內文有沒有【取消】判斷，規則同 `route`），不用改資料表。
    """
    job_id = ai_jobs.enqueue(
        conn, event_id=n["event_id"], type="change", group_role=_group_role(conn, n["group_id"]),
        message_id=n["message_id"], user_id=n["user_id"], text=n["raw_text"], order_ids="",
    )
    if job_id is None:
        return f"{decision.note}（這則訊息的 AI 工作已經排過）", []
    return decision.note, _reply(n, decision.reply)


def _order_job_unfinished(conn: sqlite3.Connection, message_id: str) -> bool:
    """這則 LINE 訊息的讀單工作還沒做完（等著或處理中）。"""
    row = db.one(
        conn, "SELECT 1 AS hit FROM ai_jobs WHERE type = 'order' AND message_id = ? AND status IN ('pending', 'running')",
        (message_id,))
    return row is not None


def _execute_driver_report(
    conn: sqlite3.Connection, n: dict[str, Any], kind: str, member_name: str
) -> tuple[str, list[Outgoing]]:
    """F6：司機回「收到」→ 確認他最近一批派車；回報結束／空車 → 記空車時間、結掉對得到的那一趟，今天還有沒派的單就回清單。"""
    from . import dispatch  # 放在函式裡：頂端 import 會繞成圈（dispatch → service → line_ingest → bot_router）

    driver = _driver_name(conn, n["user_id"], member_name)
    at, today = clock.now_iso(), message_day(n)
    if kind == "driver_ack":
        count = dispatch.driver_ack(conn, driver, at)
        return (f"{driver} 回「收到」，確認 {count} 趟" if count else f"{driver} 回「收到」，沒有待確認的車次"), []
    result = dispatch.driver_done(conn, driver, n["raw_text"], at, today)
    if result["completed"]:
        note = f"{driver} 回報結束，完成 " + "、".join(result["completed"])
    elif result["needs_pick"]:
        note = f"{driver} 回報結束，沒對到是哪一趟，請內勤點選完成哪一趟"
    else:
        note = f"{driver} 回報空車（手上沒有待結的車次）"
    return note, _reply(n, dispatch.unassigned_reply(conn, driver, today))


def _execute_excel(
    conn: sqlite3.Connection, n: dict[str, Any], decision: Decision, media: dict[str, Any] | None
) -> tuple[str, list[Outgoing]]:
    """F1／F3：照「設定」的欄位名稱讀 Excel，asus_excel 建單或更新、forwarded_excel 把對到的單設成這一群的車隊。

    檔案是收件流程在交易外下載好的（`media`）；沒下載到、檔案打不開（含舊的 .xls）、找不到欄位都通知提醒對象，
    事件放進收件匣（`decision.inbox`，有下載到的連原檔一起存成附件，人可以直接開來轉單；這則訊息不會重收）。
    成功不回覆（舊機器人如此）。

    讀檔那一步任何沒料到的錯誤也走通知，不能丟出去：丟出去的話收件流程會把這則事件當成寫入失敗、每次拉取都重試，
    一個壞檔就卡住整條 LINE 佇列。這道防護只包「讀檔」，那時還沒寫任何資料，所以不會留下做到一半的單；
    讀完之後的寫入出錯是真的程式或資料庫問題，照樣丟出去讓整個交易復原、稍後重試。
    """
    from . import asus_excel  # 放在函式裡：頂端 import 會繞成圈（asus_excel → service → line_ingest → bot_router）

    kind, name = decision.kind, n["file_name"]
    data = media.get("data") if media else None
    if data is None:
        decision.inbox = True
        reason = (media or {}).get("error") or "附件未下載，請到群組查看原檔"
        # 原因由收件流程接在備註後面（進收件匣、沒有附件時它會寫明為什麼沒有檔案），這裡不重複
        return "Excel：沒有下載到檔案", [Outgoing("notify", f"Excel「{name}」沒有讀到：{reason}")]
    cols, defer = asus_excel.settings_cols(conn), settings.get("華碩日期順延", conn) == "是"
    try:
        trips = asus_excel.read_trips(data, cols, message_day(n), defer)
    except Exception as exc:  # 只記例外的類別，不記訊息（可能夾帶檔案內容）
        logger.warning("華碩 Excel 讀取時發生沒料到的錯誤（%s）", exc.__class__.__name__)
        decision.inbox = True
        return f"Excel：讀取時發生錯誤（{exc.__class__.__name__}）", [Outgoing("notify", asus_excel.fail_notice(name))]
    if trips is None:
        decision.inbox = True
        note = "Excel：找不到欄位" + ("（.xls 舊格式讀不了，要另存成 .xlsx）" if name.lower().endswith(".xls") else "")
        return note, [Outgoing("notify", asus_excel.fail_notice(name))]
    cut = f"；只讀了前 {asus_excel.MAX_ROWS} 列，後面的列沒有讀" if trips.truncated else ""

    if kind == "asus_excel":
        order_nos = asus_excel.upsert_orders(conn, trips, n["message_id"], name)
        return ("華碩 Excel：" + "、".join(order_nos) if order_nos else "華碩 Excel：沒有讀到任何趟次") + cut, []

    fleet = _group_role(conn, n["group_id"])
    missed: list[dict[str, Any]] = []
    order_nos = asus_excel.apply_forwarded(conn, trips, fleet, missed)
    missed_text = "、".join(f"{t['customer']}（{t['date']}）" for t in missed)
    if not order_nos:
        return "華碩 Excel：沒對到單" + (f"：{missed_text}" if missed else "") + cut, []
    return f"華碩 Excel 轉到{fleet}：" + "、".join(order_nos) + (f"；沒對到：{missed_text}" if missed else "") + cut, []


def _driver_name(conn: sqlite3.Connection, user_id: str, member_name: str) -> str:
    """發話人在司機名單裡就用名單上的本名；不在就用 LINE 暱稱（對得上別名就用本名）建檔，查不到暱稱用 userId（同 driverName_）。"""
    found = drivers.by_user_id(conn, user_id)
    if found:
        return found["name"]
    name = drivers.canonical_name(conn, member_name) or user_id
    return drivers.ensure(conn, name, user_id)["name"]


def _orders_by_source(conn: sqlite3.Connection, message_id: str) -> list[dict[str, Any]]:
    from . import bot_apply  # 理由同 _execute_change：頂端 import 會繞成圈

    return bot_apply.orders_by_source(conn, message_id)


def _dispatch_reply(text: str) -> str:
    """同舊機器人（程式碼.js:249-250）：沒看到這句 = 訊息沒送到，請重貼。N 是行首 @ 的數量，N=0 就省略括號。"""
    count = len(_DRIVER_LINE_RE.findall(text))
    return "✅ 收到派車訊息" + (f"（{count} 位司機）" if count else "") + "，配對中"


def _reply(n: dict[str, Any], text: str) -> list[Outgoing]:
    """用事件的回覆權杖回覆 `text`；text 空字串代表不回覆。"""
    if not text:
        return []
    event_ms = int(n["timestamp"]) if n["timestamp"] is not None else None
    return [Outgoing("reply", text, reply_token=n["reply_token"], event_ms=event_ms)]


def _group_role(conn: sqlite3.Connection, group_id: str) -> str:
    row = db.one(conn, "SELECT role FROM line_groups WHERE group_id = ?", (group_id,)) if group_id else None
    return row["role"] if row else "ignored"
