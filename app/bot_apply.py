"""把 AI 讀出來的結果套用到看板：AI 讀單建單（F1、F2、F8）、回覆原訊息的【異動】【取消】（F7）。

import 時把處理程式註冊到 `ai_jobs.HANDLERS`；處理程式的約定見 `ai_jobs` 模組說明
（同一個寫入交易裡先 `finish_in` 再套用結果，要發的 LINE 訊息用回傳值交給 runner）。
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from datetime import date, timedelta
from typing import Any

from . import ai_jobs, ai_stats, bot_ai, clock, db, line_format, service, settings
from .line_send import Outgoing

BOT_ACTOR = "LINE 機器人"
AUTO_RELEASE_ACTOR = "自動放行"
# 【異動】有「延後／提前 N 天」的字，卻沒有任何日期被位移（寫法認不出來、單上沒日期、或其實是「請提前一天通知」）
SHIFT_UNAPPLIED = "有『延後/提前』但沒套用，請核對日期"
FLEET_ROLES = ("大車", "小車")

# 【異動】只覆蓋 AI 這次「有讀到值」的欄位（同舊機器人 applyChange_ 的 toRow_）；沒讀到的、來源欄位、急單都不動。
# missing_fields 例外：一律照新的結果更新。值是 audit 時間軸上顯示的中文名稱。
_CHANGE_FIELDS = {
    "customer": "客戶", "origin": "取貨地點", "destination": "交貨地點", "ship_date": "取貨日期",
    "pickup_time": "取貨時間", "delivery_date": "交貨日期", "delivery_time": "交貨時間",
    "quantity_text": "貨量", "stated_pieces": "件數", "stated_weight": "重量", "note": "注意事項",
}
_MISSING_LABEL = "缺資料"
# 件數／重量是從貨量原文解析出來的，只跟著 quantity_text 一起換（沒換貨量就不碰）
_QUANTITY_NUMBERS = ("stated_pieces", "stated_weight")

_PIECES_RE = re.compile(r"(\d[\d,]*)\s*(件|板|箱)")
_WEIGHT_RE = re.compile(r"(\d[\d,.]*)\s*(kg|公斤)", re.I)  # Kg、kgs 也算
_AI_DATE_RE = re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})$")


def _iso_date(value: str) -> str:
    """AI 的日期是 YYYY/MM/DD，看板存 YYYY-MM-DD；認不得的格式照抄，交給護欄亮紅燈。"""
    value = str(value or "").strip()
    if match := _AI_DATE_RE.match(value):
        year, month, day = match.groups()
        return f"{year}-{int(month):02d}-{int(day):02d}"
    return value


def _number(pattern: re.Pattern[str], text: str) -> float | None:
    match = pattern.search(text)
    if not match:
        return None
    try:
        return float(match.group(1).replace(",", ""))
    except ValueError:  # 例如「1.2.3 kg」
        return None


def fix_asus_date(conn: sqlite3.Connection, x: dict[str, Any], job: dict[str, Any]) -> None:
    """華碩文字模式：彙總上的日期是結單日時（設定「華碩日期順延」＝是），取貨日改成下一個工作日。

    同舊機器人 fixAsusDate_（程式碼.js:381-383），直接改 AI 那一筆的 pickup_date（仍是 YYYY/MM/DD）。
    【異動】（`handle_change_job`）套用 AI 結果前也會呼叫，跟建單一樣。
    """
    if job["group_role"] != "華碩" or settings.get("華碩日期順延", conn) != "是":
        return
    match = _AI_DATE_RE.match(str(x.get("pickup_date") or "").strip())
    if not match:
        return  # 沒有日期或格式認不得：不動，交給護欄
    try:
        day = date(*map(int, match.groups()))
    except ValueError:
        return
    x["pickup_date"] = f"{clock.next_workday(day):%Y/%m/%d}"


def order_fields(x: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    """AI 讀出的一趟 → 看板的訂單欄位（spec 5.5）。"""
    quantity = str(x.get("quantity") or "").strip()
    role = job["group_role"]
    return {
        "customer": x.get("customer", ""),
        "origin": x.get("pickup_place", ""),
        "destination": x.get("delivery_place", ""),
        "ship_date": _iso_date(x.get("pickup_date", "")),
        "pickup_time": x.get("pickup_time", ""),
        "delivery_date": _iso_date(x.get("delivery_date", "")),
        "delivery_time": x.get("delivery_time", ""),
        "quantity_text": quantity,
        "stated_pieces": _number(_PIECES_RE, quantity),
        "stated_weight": _number(_WEIGHT_RE, quantity),
        "note": x.get("notes", ""),
        "urgent": bool(x.get("urgent")),
        "missing_fields": "、".join(x.get("missing") or []),
        "fleet_type": role if role in FLEET_ROLES else "未指定",  # F2：大／小車群建的單直接標該車隊
        "source": "line_text",
        "source_text": job["text"],
        "source_group_role": role,
        "source_message_id": job["message_id"],
        "source_user_id": job["user_id"],
        "created_by": "ai",
    }


def verify_options(conn: sqlite3.Connection) -> dict[str, Any]:
    """核對模式（spec 5.7）→ 建單用的兩個選項：自動放行時，沒有紅燈的單直接進待派車，核對人記「自動放行」。

    AI 讀單（`handle_order_job`）和華碩 Excel 建單（`asus_excel.upsert_orders`）共用，規則只在這裡一份。
    """
    return {
        "auto_verify_if_clean": settings.get("核對模式", conn) == "自動放行",
        "auto_verify_actor": AUTO_RELEASE_ACTOR,
    }


def needs_check(missing: list[str] | None) -> bool:
    """AI 讀出的 `missing` 裡有「…請核對」（客戶或地點在原文找不到出處，`bot_ai.clean_orders` 加的提醒）。

    這種單不能自動放行：跟紅燈一樣停在待核對，由人看過才進待派車。一般的缺資料（缺交貨日期等）不算。
    """
    return any(bot_ai.CHECK_SUFFIX in str(item) for item in missing or [])


def handle_order_job(job: dict[str, Any]) -> list[Outgoing]:
    """AI 讀單 → 一則訊息有幾趟就建幾張單（共用同一個 source_message_id），全部在同一個交易裡。

    「今天」是訊息送出那天（`ai_jobs.job_day`）：本機 AI 晚上沒開、隔天才讀，「明天」仍是訊息隔天，不是讀的隔天。

    這則訊息已經有單（讀單失敗進收件匣後，人已經轉單，又有人按了重試）就不讀、不建，工作直接結案（`_already_converted`）。"""
    with db.reading() as conn:
        converted = _already_converted(conn, job)
    if converted:  # 不用等 AI
        with db.transaction() as conn:
            ai_jobs.finish_in(conn, job["id"], converted)
        return []
    day = ai_jobs.job_day(job)
    result = bot_ai.read_orders(job["text"], job["group_role"], day)
    trips = result.get("orders") or []
    outgoing: list[Outgoing] = []
    with db.transaction() as conn:
        converted = _already_converted(conn, job)  # AI 讀的那幾秒裡，人可能剛好轉了單
        if not ai_jobs.finish_in(conn, job["id"], converted or ("沒有讀到訂單" if not trips else "建單中")):
            return []  # 工作已被別條路徑結案，不重複建單
        if converted:
            return []
        if not trips and bot_ai.strong_order_signal(job["text"], day):
            # P0-4：AI 讀出 0 筆，原文卻有月/日＋地點或貨量：不能只記「沒有讀到」就結案，進收件匣請人看
            note = "AI 讀出 0 筆，但原文有日期和地點／貨量，已放進收件匣請人工轉單"
            conn.execute("UPDATE ai_jobs SET result_note = ? WHERE id = ?", (note, job["id"]))
            return park_event(conn, job, note, "AI 讀單讀出 0 筆，但訊息看起來是叫車")
        verify = verify_options(conn)
        order_nos = []
        for x in trips:
            # 先順延再存 ai_original_json：順延是設定決定的固定規則，不是 AI 讀錯；
            # 原值也用順延後的日期，內勤核對時比的才是「機器人實際給的單」，正確率不會把順延算成 AI 的錯。
            fix_asus_date(conn, x, job)
            fields = order_fields(x, job)
            data = {
                **fields,
                "ai_original_json": json.dumps(fields, ensure_ascii=False),
                **verify,
            }
            if needs_check(x.get("missing")):
                data["auto_verify_if_clean"] = False  # 有「請核對」的單不自動放行，停在待核對
            order_id = service.create_order_in(conn, data, BOT_ACTOR)
            row = db.one(conn, "SELECT order_no FROM orders WHERE id = ?", (order_id,))
            order_no = row["order_no"] if row else f"#{order_id}"
            order_nos.append(order_no)
            outgoing += _notices(order_no, x, fields, job)
        if order_nos:
            conn.execute("UPDATE ai_jobs SET result_note = ? WHERE id = ?",
                         ("建單 " + "、".join(order_nos), job["id"]))
    return outgoing


def _already_converted(conn: sqlite3.Connection, job: dict[str, Any]) -> str:
    """這則 LINE 訊息已經有單（人從收件匣轉單，或這則訊息建的單還在）→ 讀單工作的結果備註；沒有回空字串。"""
    orders = orders_by_source(conn, job["message_id"])
    event = db.one(conn, "SELECT status FROM line_events WHERE event_id = ?", (job["event_id"],))
    if not orders and not (event and event["status"] == "converted"):
        return ""
    nos = "、".join(o["order_no"] for o in orders)
    return "這則訊息已經轉成單" + (f"（{nos}）" if nos else "") + "，不重複建單"


def park_event(conn: sqlite3.Connection, job: dict[str, Any], note: str, why: str) -> list[Outgoing]:
    """機器人處理不了的訊息放進收件匣：事件從 auto 改成 pending、備註寫明原因，並通知提醒對象（附原文前 60 字）。

    只動還在 auto 的事件：人已經處理過（轉單、忽略…）的不翻回收件匣，也不通知「請到收件匣處理」。"""
    cursor = conn.execute("UPDATE line_events SET status = 'pending', note = ? WHERE event_id = ? AND status = 'auto'",
                          (note, job["event_id"]))
    if cursor.rowcount == 0:
        return []
    quoted = " ".join(str(job["text"] or "").split())[:60]
    return [Outgoing("notify", f"{why}，已放進收件匣請人工處理：「{quoted}」")]


def _order_job_failed(conn: sqlite3.Connection, job: dict[str, Any]) -> list[Outgoing]:
    """`ai_jobs.ON_ERROR['order']`：讀單失敗滿 3 次變 error。叫車訊息不能停在「已排進 AI 讀單」讓人以為還在處理：
    放進收件匣並通知提醒對象（`park_event`）。人到收件匣轉單後又按重試，不會重複建單（`_already_converted`）。"""
    reason = f"AI 讀單失敗（{str(job['error'])[:80]}）"
    return park_event(conn, job, f"{reason}，已放進收件匣請人工轉單", reason)


# ---------------------------------------------------------------- 【異動】【取消】（F7）
def orders_by_source(conn: sqlite3.Connection, message_id: str) -> list[dict[str, Any]]:
    """某則 LINE 訊息建出來、還沒取消的單，依 id 排序（一張單只出現一次）；`message_id` 空字串一律回空。

    兩種都算「這則訊息建的單」：機器人讀單時記的 `source_message_id`，以及人從收件匣把這則訊息
    （例如客戶貼的照片）轉成單時綁定的 `order_line_messages`（`bound_reason = 'converted'`）。
    """
    if not message_id:
        return []
    return db.rows(
        conn,
        "SELECT * FROM orders WHERE status != 'cancelled' AND (source_message_id = ? OR id IN ("
        "SELECT order_id FROM order_line_messages WHERE message_id = ? AND bound_reason = 'converted')) ORDER BY id",
        (message_id, message_id),
    )


def open_trip_drivers(conn: sqlite3.Connection, order_id: int) -> list[str]:
    """這張單還沒跑完（不是 completed）的車次上有填的司機，依車次順序，同一位只算一次。"""
    names: list[str] = []
    seen: set[str] = set()
    for trip in db.rows(
        conn, "SELECT driver FROM trips WHERE order_id = ? AND status != 'completed' AND driver != '' ORDER BY seq, id",
        (order_id,),
    ):
        if (key := service._driver_key(trip["driver"])) not in seen:
            seen.add(key)
            names.append(trip["driver"])
    return names


def cancel_orders(conn: sqlite3.Connection, orders: list[dict[str, Any]]) -> tuple[list[str], list[str], list[Outgoing]]:
    """【取消】：把這幾張單改成 cancelled（版本 +1、寫 audit），有司機的通知提醒對象。

    在呼叫端的交易裡做，不檢查版本、不管有沒有核對或紅燈（LINE 上已經發生的事一律記錄）。已結案的單不動。
    回傳 (取消的單號, 略過的單號, 要發的通知)。車次沒有「取消」狀態可用，原樣留著，看板與派車配對都看母單的狀態。
    16:30 收單快照之後才取消的，跟【異動】一樣標上「16:30 後異動」（`update_order_in` 同一套規則）。
    """
    cancelled: list[str] = []
    skipped: list[str] = []
    outgoing: list[Outgoing] = []
    undriven: list[str] = []  # 還沒派司機就取消的：合併成一則通知，提醒對象才知道看板上少了哪幾張
    for order in orders:
        label = order["order_no"]
        if order["status"] in service.CLOSED_STATUSES:
            skipped.append(label)
            continue
        now = clock.now_iso()
        post_1630 = service._post_1630_fields(conn, now)
        db.update(conn, "orders", order["id"], {
            "status": "cancelled", "version": int(order["version"]) + 1, "updated_at": now, **post_1630})
        was = line_format.STATUS_LABELS.get(order["status"], order["status"])
        db.audit(conn, "line_cancel", BOT_ACTOR,
                 f"LINE 取消：有人回覆原訊息寫【取消】（取消前：{was} v{order['version']}）" + ("［16:30 後異動］" if post_1630 else ""),
                 order_id=order["id"])
        cancelled.append(label)
        if names := open_trip_drivers(conn, order["id"]):
            outgoing.append(Outgoing("notify", f"{label} 已取消，原本派給 {'、'.join(names)}，記得通知司機"))
        else:
            undriven.append(f"{label} {order['customer']}".strip())
    if undriven:
        outgoing.append(Outgoing("notify", f"LINE【取消】已取消 {'、'.join(undriven)}（還沒派司機）"))
    return cancelled, skipped, outgoing


# 【取消】寫了這些字才算整批取消（原訊息有好幾張單、又沒點名哪一張時）
_CANCEL_ALL_RE = re.compile("全部|整批|全數")
CANCEL_WHICH_HINT = "原訊息有好幾張單，請在原訊息按「回覆」寫【取消】＋客戶名稱或日期（全部都取消請寫「全部取消」）"


def pick_cancel_targets(orders: list[dict[str, Any]], text: str, today: date) -> list[dict[str, Any]] | None:
    """回覆原訊息的【取消】要取消哪幾張（原訊息建了好幾張單時，只取消有點名的）；全對不到回 None，一張都不要動。

    原單只有一張（只算還沒結案的；結案的照樣交給 `cancel_orders` 記成略過）就是它。好幾張時依序找：
    1. 客戶全名（去掉空白）寫在【取消】裡；
    2. 派車配對的「確定」規則（`bot_ai.candidates` 的 sure：某張單獨有的三個字以上名稱）；
    3. 客戶名稱的片段（`bot_ai.order_tokens`，含前兩個字）只對到一張；
    再用寫明的月/日篩：有寫日期，就只留取貨或交貨日期是那天的（沒點名客戶時，從全部原單裡篩）。
    篩完還有同一家客戶好幾張沒結案的（同客戶多趟、又沒用日期分開），分不出是哪一趟，也回 None。
    寫了「全部／整批／全數」就全部取消。
    """
    if sum(o["status"] not in service.CLOSED_STATUSES for o in orders) <= 1:
        return list(orders)
    flat = _norm_customer(text)
    if _CANCEL_ALL_RE.search(flat):
        return list(orders)
    named = [o for o in orders if (name := _norm_customer(o["customer"])) and name in flat]
    if not named:
        shown = [{"id": str(o["id"]), "customer": o["customer"]} for o in orders]
        _, sure = bot_ai.candidates(text, shown, limit=len(shown))
        named = [o for o in orders if str(o["id"]) in sure]
    if not named:
        hits = [o for o in orders if any(part in flat for part in bot_ai.order_tokens({"customer": o["customer"]})[0])]
        named = hits if len(hits) == 1 else []
    days = {day.isoformat() for day, _, _ in bot_ai.explicit_dates(text, today, skip_slash_quantity=True)}
    if days:
        named = [o for o in (named or orders) if o["ship_date"] in days or o["delivery_date"] in days]
    still_open = [_norm_customer(o["customer"]) for o in named if o["status"] not in service.CLOSED_STATUSES]
    if len(set(still_open)) < len(still_open):
        return None  # 同一家客戶還有好幾趟對得上：寧可請人看，也不要多取消
    return named or None


def cancel_from_reply(
    conn: sqlite3.Connection, orders: list[dict[str, Any]], text: str, today: date
) -> tuple[str, list[Outgoing], list[str], bool]:
    """回覆原訊息的【取消】：只取消有點名的單（`pick_cancel_targets`）。

    回傳 (line_events.note, 要發的通知, 取消的單號, 沒寫是哪一張)。沒寫是哪一張時一張都不動，
    通知提醒對象（附【取消】原文前 60 字），呼叫端把事件放進收件匣。`today` 是訊息送出那天（寫「12/5」時算年份用）。
    """
    targets = pick_cancel_targets(orders, text, today)
    if targets is None:
        listed = "、".join(f"{o['order_no']} {o['customer']}".strip() for o in orders)
        quoted = " ".join(text.split())[:60]
        note = f"取消：原訊息有 {len(orders)} 張單（{listed}），沒寫是哪一張，一張都沒取消，已放進收件匣請人工處理"
        return note, [Outgoing("notify", f"回覆原訊息寫的【取消】沒寫是哪一張：原訊息有 {len(orders)} 張單（{listed}），"
                                         f"一張都沒取消。請到收件匣處理：「{quoted}」")], [], True
    cancelled, skipped, outgoing = cancel_orders(conn, targets)
    note = cancel_note(cancelled, skipped)
    picked = {o["id"] for o in targets}
    if kept := [o["order_no"] for o in orders if o["id"] not in picked]:
        note += "；沒點名、沒動：" + "、".join(kept)
    return note, outgoing, cancelled, False


def cancel_note(cancelled: list[str], skipped: list[str]) -> str:
    """【取消】的結果寫進 line_events.note：取消了哪幾張、略過（已結案）哪幾張。"""
    if cancelled:
        return "取消 " + "、".join(cancelled) + (f"；已結案沒動：{'、'.join(skipped)}" if skipped else "")
    return f"取消：原單都已結案，沒動（{'、'.join(skipped)}）"


def _job_order_ids(job: dict[str, Any]) -> list[int]:
    return [int(part) for part in str(job["order_ids"] or "").split(",") if part.strip().isdigit()]


def handle_change_job(job: dict[str, Any]) -> list[Outgoing]:
    """【異動】：AI 讀「原文＋異動內容」，把結果套到原單，只覆蓋有值、而且是這次異動改的欄位（`_changed_by_this_change`），版本號 +1。

    原單只有一張：第一筆結果就是它（多的忽略）。原單有好幾張：每筆結果依客戶對到原單（`match_results`），
    只套用對得到、而且只對到一張的；對不到或分不出來的那幾筆不套用，事件放進收件匣並通知提醒對象（`_park_unmatched`）。
    用 `update_order_in` 直接寫（不比對版本）：
    同事若正在看板上改同一張單，他用舊版本存檔時會吃到版本衝突（看板既有的處理），機器人這邊不會被擋。

    `order_ids` 空白代表排隊時原訊息還在讀單、單還沒建好（【取消】也是這樣排進來）：輪到時才找原單（`_handle_waiting_change_job`）。
    """
    ids = _job_order_ids(job)
    if not ids:
        return _handle_waiting_change_job(job)
    return _apply_change(job, ids, job["text"])


def _apply_change(job: dict[str, Any], ids: list[int], text: str, *, waiting: bool = False) -> list[Outgoing]:
    """AI 讀 `text`、把結果套到 `ids` 這幾張單。`waiting`：這是等原訊息讀完才處理的【異動】，結果也寫回事件的備註。"""
    single = len(ids) == 1
    today = ai_jobs.job_day(job)  # 【異動】送出那天：「延後一天」「12/5」的年份以它為準
    # 異動寫明的日期（Minor 12）：只有一張原單時，讀單那一步就蓋到結果上；好幾張時只給異動裡點名的客戶（下面）
    results = bot_ai.read_orders(text, job["group_role"], today, change_dates=single).get("orders") or []
    shifts = bot_ai.relative_date_shift(text, today)  # 「提貨延後一天」：AI 不會算日期，用規則算
    shift_words = bot_ai.has_shift_verb(text)
    change = bot_ai.split_change(text)[1] or ""
    written_dates, _ = bot_ai.change_explicit_dates(change, today)
    flat_change = _norm_customer(change)
    outgoing: list[Outgoing] = []
    with db.transaction() as conn:
        # 日期位移是規則，不靠 AI 讀到什麼：只有一張原單時，AI 沒讀出內容位移照樣套；
        # 好幾張原單時只套到對得到 AI 結果的那幾張（不知道是哪一張就不能亂動）
        if not ai_jobs.finish_in(conn, job["id"], "異動中" if results or shifts else "異動：AI 沒讀出內容"):
            return []  # 工作已被別條路徑結案，不重複套用
        if not results and not shifts:
            note = "異動：AI 沒讀出內容" + (f"；{SHIFT_UNAPPLIED}" if shift_words else "")
            conn.execute("UPDATE ai_jobs SET result_note = ? WHERE id = ?", (note, job["id"]))
            if waiting:
                _set_waiting_result(conn, job["event_id"], "異動（原訊息讀完後才套用）：AI 沒讀出內容"
                                    + (f"；{SHIFT_UNAPPLIED}" if shift_words else ""))
            if not shift_words:
                return []
            nos = [row["order_no"] for row in (db.one(conn, "SELECT order_no FROM orders WHERE id = ?", (i,)) for i in ids)
                   if row]
            return [_shift_unapplied_notice(nos, text)]
        rows = {order_id: db.one(conn, "SELECT * FROM orders WHERE id = ?", (order_id,)) for order_id in ids}
        skipped = [f"#{order_id}（找不到，沒動）" for order_id, row in rows.items() if row is None]  # 排隊期間單被刪掉了
        found = [row for row in rows.values() if row is not None]
        unmatched: list[dict[str, Any]] = []
        if len(ids) == 1:
            pairs = [(row, results[0] if results else None) for row in found]  # 多的結果忽略
        else:
            pairs, unmatched = match_results(found, results)
        done: list[str] = []
        unchanged: list[str] = []
        lacking: list[str] = []
        shifted = False  # 有沒有任何一張單的日期被位移
        for order, x in pairs:
            order_id = order["id"]
            if order["status"] == "cancelled":  # 排隊期間被取消了：不再改它
                skipped.append(f"{order['order_no']}（已取消，沒動）")
                continue
            data: dict[str, Any] = {}
            # 異動寫明的日期一定算這次改的；好幾張原單時只算給客戶名稱寫在異動內容裡的那幾張（N1）
            customer = _norm_customer(order["customer"])
            named = single or bool(customer and customer in flat_change)
            stated = {_CHANGE_DATE_KEYS[f][1] for f in written_dates} if named else set()
            if x is not None:
                if named and not single:  # 只有一張原單時 read_orders 已經蓋過了
                    x.update({_CHANGE_DATE_KEYS[f][0]: f"{day:%Y/%m/%d}" for f, day in written_dates.items()})
                fix_asus_date(conn, x, job)
                fields = order_fields(x, job)
                data = {k: fields[k] for k in _CHANGE_FIELDS
                        if k not in _QUANTITY_NUMBERS and fields[k] not in ("", None)}
                data = _changed_by_this_change(order, data, change, stated)
                if "quantity_text" in data:  # 貨量原文換了，件數／重量跟著重算（讀不出來就清空），護欄才不會拿舊數字比
                    data.update({k: fields[k] for k in _QUANTITY_NUMBERS})
                data["missing_fields"] = fields["missing_fields"]
            moved, no_base = _shift_dates(order, shifts)  # 相對位移以單上目前的日期為底，蓋掉 AI 讀的日期
            data.update(moved)
            shifted = shifted or bool(moved)
            lacking += [f"{order['order_no']}：單上沒有{label}，沒套用日期位移" for label in no_base]
            if x is None and not data:
                continue  # 位移沒有可以動的日期（單上沒填）：這張沒讀到內容的原單照舊不動
            if not service.order_field_changes(order, data):
                # 異動讀完沒有任何欄位不一樣：不呼叫 update_order_in（它不管有沒有變動都會升版、記「更新為 vN」），
                # 只留「沒有欄位變動」的紀錄，也不通知司機
                _audit_change(conn, order, data)
                unchanged.append(order["order_no"])
                continue
            service.update_order_in(conn, order_id, data, BOT_ACTOR)
            ai_stats.sync_original_after_change(conn, order, data)  # 異動是客戶改的，不算 AI 讀錯
            _audit_change(conn, order, data)
            if x is not None and needs_check(x.get("missing")):  # 異動加上了「請核對」：自動放行、還沒人核對的單退回待核對
                service.withdraw_auto_release_in(
                    conn, order_id, AUTO_RELEASE_ACTOR, BOT_ACTOR, "異動後有「請核對」的欄位，自動放行撤回，退回待核對")
            done.append(order["order_no"])
            if names := open_trip_drivers(conn, order_id):
                outgoing.append(Outgoing("notify", f"{order['order_no']} 有異動，已派給 {'、'.join(names)}，記得通知司機"))
        parts = ["已更新 " + "、".join(done)] if done else ["異動：沒有更新任何單"]
        if unchanged:
            parts.append("、".join(unchanged) + "（沒有欄位變動）")
        parts += skipped + lacking
        if len(ids) == 1:
            if len(results) > 1:
                parts.append(f"AI 多讀出 {len(results) - 1} 筆，已忽略")
            elif not results:
                parts.append("AI 只讀出 0 筆，其餘原單" + ("只套用日期位移" if shifts else "沒動"))
        else:
            matched_ids = {order["id"] for order, _ in pairs}
            if untouched := [row["order_no"] for row in found if row["id"] not in matched_ids]:
                parts.append("、".join(untouched) + " 沒有對到異動，沒動")
            if unmatched:
                parts.append("對不到原單、沒有套用：" + "、".join(f"「{_result_label(x)}」" for x in unmatched))
        if shift_words and not shifted:
            parts.append(SHIFT_UNAPPLIED)
            outgoing.append(_shift_unapplied_notice([row["order_no"] for row in found], text))
        note = "；".join(parts)
        conn.execute("UPDATE ai_jobs SET result_note = ? WHERE id = ?", (note, job["id"]))
        if waiting:
            _set_waiting_result(conn, job["event_id"], "異動（原訊息讀完後才套用）：" + note)
        if unmatched:  # 放在 _set_waiting_result 後面：它會把 pending 的事件改回 auto
            outgoing += _park_unmatched(conn, job, unmatched, note)
    return outgoing


# 異動寫明的日期屬於哪個欄位 → (AI 結果的鍵, 看板欄位)
_CHANGE_DATE_KEYS = {"pickup": ("pickup_date", "ship_date"), "delivery": ("delivery_date", "delivery_date")}


def _change_baseline(order: dict[str, Any]) -> dict[str, Any] | None:
    """這張單的【異動】比較基準（`ai_last_read_json`，AI 讀原訊息建單時的結果）；沒有、壞掉回 None。"""
    try:
        base = json.loads(order.get("ai_last_read_json") or "")
    except (TypeError, ValueError):
        return None
    return base if isinstance(base, dict) else None


def _changed_by_this_change(
    order: dict[str, Any], data: dict[str, Any], change: str, stated: set[str]
) -> dict[str, Any]:
    """AI 重讀「原訊息＋這次異動」讀到的欄位裡，留下這次異動真正改的（final review Important 2）。

    原訊息裡沒被這次異動提到的欄位，AI 讀到的仍是原訊息的舊值；全部寫回會吃掉前一次異動和看板上的人工更正。
    以建單時的讀取結果（`_change_baseline`）為準：
    * 跟基準不一樣 → 這次改的，寫。
    * 跟基準一樣、但跟單上現在的值不一樣：值寫在異動內容裡（去掉空白比，例如「交貨改回 測試甲倉」）才寫，
      否則是重讀原訊息的舊值，不寫。異動內容寫明的日期（`stated`，Minor 12）一律寫。
    * 沒有基準（看板手建、收件匣轉單、華碩 Excel，或這個欄位基準裡沒有）→ 照舊，AI 讀到的都寫。
    日期位移在呼叫端另外套，不經過這裡。
    """
    base = _change_baseline(order)
    if base is None:
        return data
    flat_change = _norm_customer(change)
    kept = {}
    for key, value in data.items():
        if key not in base or key in stated or _norm_customer(value) != _norm_customer(base[key]):
            kept[key] = value
        elif _norm_customer(value) != _norm_customer(order.get(key)) and _norm_customer(value) in flat_change:
            kept[key] = value
    return kept


def _shift_unapplied_notice(order_nos: list[str], text: str) -> Outgoing:
    """有「延後／提前 N 天」卻沒有日期被位移：通知提醒對象核對，附上異動內容（不能群組回了「更新中」、單卻悄悄沒動）。"""
    _, change = bot_ai.split_change(text)
    quoted = " ".join((change or "").split())[:60]
    who = "、".join(order_nos) or "回覆原訊息"
    return Outgoing("notify", f"{who} 的【異動】寫了「延後/提前」，但沒有套用到任何日期，請核對日期：「{quoted}」")


def _norm_customer(value: Any) -> str:
    """比對客戶用：去掉前後和中間所有的空白（半形、全形）。"""
    return "".join(str(value or "").split())


def _result_label(x: dict[str, Any]) -> str:
    return str(x.get("customer") or "").strip() or "沒寫客戶"


def match_results(
    orders: list[dict[str, Any]], results: list[dict[str, Any]]
) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], list[dict[str, Any]]]:
    """好幾張原單時，AI 讀出的每一筆依客戶對到原單 → (對到的 (原單, 結果)，依原單順序；對不到或分不出來的結果)。

    先比客戶名稱（去掉空白後完全一樣）；一張都沒有，再用派車配對的「確定」規則（`bot_ai.candidates` 的 sure：
    結果的客戶名稱裡有某張單獨有的三個字以上名稱），但不能搶走名稱完全一樣的那一筆已經對到的單。
    名稱一樣的有好幾張、確定規則對到不只一張、或兩筆結果對到同一張單，都算分不出來，不套用
    （寧可請人看，也不要改錯單：華碩 Excel 的單原文只有檔名，AI 多半只讀得出異動的那一趟，按位置套會改到第一張）。
    """
    shown = [{"id": str(o["id"]), "customer": o["customer"]} for o in orders]
    exact = [[o for o in orders if key and _norm_customer(o["customer"]) == key]
             for key in (_norm_customer(x.get("customer")) for x in results)]
    claimed = {same[0]["id"] for same in exact if len(same) == 1}
    picked: list[dict[str, Any] | None] = []
    for x, same in zip(results, exact):
        if not same and _norm_customer(x.get("customer")):
            _, sure = bot_ai.candidates(str(x.get("customer") or ""), shown, limit=len(shown))
            same = [o for o in orders if str(o["id"]) in sure]
            if len(same) == 1 and same[0]["id"] in claimed:
                same = []
        picked.append(same[0] if len(same) == 1 else None)
    hits = Counter(o["id"] for o in picked if o is not None)
    matched: list[tuple[dict[str, Any], dict[str, Any]]] = []
    unmatched: list[dict[str, Any]] = []
    for x, order in zip(results, picked):
        if order is not None and hits[order["id"]] == 1:
            matched.append((order, x))
        else:
            unmatched.append(x)
    position = {o["id"]: i for i, o in enumerate(orders)}
    matched.sort(key=lambda pair: position[pair[0]["id"]])
    return matched, unmatched


def _park_unmatched(
    conn: sqlite3.Connection, job: dict[str, Any], unmatched: list[dict[str, Any]], note: str
) -> list[Outgoing]:
    """AI 讀出的結果有幾筆對不到原單（或對到不只一張）：那幾筆沒套用，事件放進收件匣（pending）並通知提醒對象，
    跟找不到原單時一樣（`_park_in_inbox`）。人已經處理過（轉單、忽略…）的事件不再翻回收件匣。"""
    names = "、".join(f"「{_result_label(x)}」" for x in unmatched)
    conn.execute(
        "UPDATE line_events SET status = 'pending', note = ? WHERE event_id = ? AND status IN ('auto', 'pending')",
        (f"異動：{note}；已放進收件匣請人工處理", job["event_id"]))
    return [Outgoing("notify", f"回覆原訊息寫的【異動】有 {len(unmatched)} 筆沒有套用：AI 讀出的 {names} "
                               "對不到是哪一張原單（或對到不只一張）。請到收件匣處理")]


def _shift_dates(order: dict[str, Any], shifts: list[tuple[str, int]]) -> tuple[dict[str, str], list[str]]:
    """相對位移（`bot_ai.relative_date_shift`）套到這張單「目前」的取貨、交貨日期 → (要寫的 {欄位: YYYY-MM-DD}, 沒有日期可動的欄位名稱)。

    放在這裡（不在 bot_ai）是因為底要用單上現在的日期：AI 讀出來的日期不可信（它不會算，也可能照原文寫），
    而這裡拿得到單。對象是 "both"（沒寫是取貨還是交貨）就兩個都動，單上沒有填的那個日期自然略過；
    指名的日期（"pickup" 或 "delivery"）單上空白或格式認不得就不動、回報沒有日期可動（呼叫端寫進備註，不能悄悄沒做事）；
    "both" 則是兩個都沒有日期才回報。一律是日曆天，不跳週末（跟華碩順延到下個工作日是兩回事）。
    """
    labels = {"ship_date": "取貨日期", "delivery_date": "交貨日期"}
    fields_of = {"pickup": ("ship_date",), "delivery": ("delivery_date",), "both": ("ship_date", "delivery_date")}
    moved: dict[str, str] = {}
    no_base: list[str] = []
    for target, days in shifts:
        done_any = False
        for field in fields_of[target]:
            try:
                base = date.fromisoformat(str(order.get(field) or "").strip())
            except ValueError:
                if target != "both" and labels[field] not in no_base:
                    no_base.append(labels[field])
                continue
            moved[field] = (base + timedelta(days=days)).isoformat()
            done_any = True
        if target == "both" and not done_any and "日期" not in no_base:
            no_base.append("日期")
    return moved, no_base


# ---------------------------------------------------------------- 等原訊息讀完才處理的【取消】【異動】
def _set_event_note(conn: sqlite3.Connection, event_id: str, note: str, status: str = "") -> None:
    """改回收件事件的備註（有給 status 就連狀態一起改）：排隊時寫的是「還在排隊」，處理完要換成結果。"""
    if status:
        conn.execute("UPDATE line_events SET status = ?, note = ? WHERE event_id = ?", (status, note, event_id))
    else:
        conn.execute("UPDATE line_events SET note = ? WHERE event_id = ?", (note, event_id))


def _set_waiting_result(conn: sqlite3.Connection, event_id: str, note: str) -> None:
    """等原訊息讀完才套用的【異動】有結果了：備註換成結果。

    它若先前因為 AI 讀取失敗被放進收件匣（pending，見 `_waiting_job_failed`）、人還沒處理，現在重試成功，
    事件回到 auto，不再佔著收件匣；人已經處理過（converted、ignored…）的不動狀態。
    """
    conn.execute(
        "UPDATE line_events SET note = ?, status = CASE WHEN status = 'pending' THEN 'auto' ELSE status END "
        "WHERE event_id = ?", (note, event_id))


def _waiting_job_failed(conn: sqlite3.Connection, job: dict[str, Any]) -> list[Outgoing]:
    """`ai_jobs.ON_ERROR['change']`：排隊等原訊息讀完的【異動】，自己的 AI 讀取也失敗滿 3 次變 error。

    事件備註不能停在「讀完後更新」讓人以為還在處理：改成失敗原因、放進收件匣（pending），並通知提醒對象，
    跟找不到原單時一樣（`_park_in_inbox`）。一般的【異動】（單早就建好，`order_ids` 有值）維持原樣。
    只動還在 auto 的事件：人已經處理過的不再翻動。
    """
    if _job_order_ids(job):
        return []
    label = "取消" if "【取消】" in job["text"] else "異動"
    reason = f"{'AI 讀取' if label == '異動' else '處理'}失敗（{str(job['error'])[:80]}）"
    note = f"{label}：{reason}，已放進收件匣請人工處理"
    cursor = conn.execute("UPDATE line_events SET status = 'pending', note = ? WHERE event_id = ? AND status = 'auto'",
                          (note, job["event_id"]))
    if cursor.rowcount == 0:  # 事件已經不在 auto（人處理掉了）：沒有放進收件匣，就不能通知「請到收件匣處理」
        return []
    return [Outgoing("notify", f"回覆原訊息寫的【{label}】沒有套用：{reason}。請到收件匣處理")]


def _handle_waiting_change_job(job: dict[str, Any]) -> list[Outgoing]:
    """排隊時原訊息還在讀單、找不到原單的【取消】【異動】：讀單工作比這筆先排，輪到這筆時它已經結案，現在才找原單。

    【取消】沒有 AI 的事，找到單就取消；【異動】照一般的流程讀「原文＋異動內容」。找不到原單
    （讀單失敗變 error、沒讀到訂單、單都已取消）就放進收件匣（事件改成 pending，備註寫明原因）並通知提醒對象，不會悄悄消失。
    """
    cancel = "【取消】" in job["text"]  # 兩個詞都寫了就當取消，規則同 bot_router.route
    label = "取消" if cancel else "異動"
    with db.reading() as conn:
        event = db.one(conn, "SELECT quoted_message_id FROM line_events WHERE event_id = ?", (job["event_id"],))
        quoted = event["quoted_message_id"] if event else ""
        orders = orders_by_source(conn, quoted)
    if not cancel and orders:
        text = orders[0]["source_text"] + bot_ai.CHANGE_HEADER + job["text"]
        return _apply_change(job, [int(o["id"]) for o in orders], text, waiting=True)

    with db.transaction() as conn:
        if not ai_jobs.finish_in(conn, job["id"], "取消中" if cancel else "異動：找不到原單"):
            return []  # 工作已被別條路徑結案
        orders = orders_by_source(conn, quoted)  # 在寫入交易裡再找一次，取消的對象以這一刻為準
        if not orders:
            return _park_in_inbox(conn, job, quoted, label)
        note, outgoing, _, unclear = cancel_from_reply(conn, orders, job["text"], ai_jobs.message_day(conn, job["event_id"]))
        conn.execute("UPDATE ai_jobs SET result_note = ? WHERE id = ?", (note, job["id"]))
        _set_event_note(conn, job["event_id"], note, status="pending" if unclear else "")
    return outgoing


def _park_in_inbox(conn: sqlite3.Connection, job: dict[str, Any], quoted: str, label: str) -> list[Outgoing]:
    """原單找不到：事件放進收件匣（pending）並寫明原因，工作結案，另外通知提醒對象。"""
    reason = _why_no_orders(conn, quoted, label)
    note = f"{label}：{reason}，已放進收件匣請人工處理"
    _set_event_note(conn, job["event_id"], note, status="pending")
    conn.execute("UPDATE ai_jobs SET result_note = ? WHERE id = ?", (note, job["id"]))
    return [Outgoing("notify", f"回覆原訊息寫的【{label}】沒有套用：{reason}。請到收件匣處理")]


def _why_no_orders(conn: sqlite3.Connection, quoted: str, label: str) -> str:
    """看原訊息的讀單工作，說明為什麼沒有單可以取消或異動。"""
    read = db.one(
        conn, "SELECT status, error FROM ai_jobs WHERE type = 'order' AND message_id = ? ORDER BY id DESC LIMIT 1",
        (quoted,)) if quoted else None
    if read is None:
        return "找不到原訊息建的單"
    if read["status"] == "error":
        return f"原訊息的 AI 讀單失敗（{read['error'][:80]}），沒有單可{label}"
    if read["status"] == "done":
        return f"原訊息沒有讀出可{label}的單（AI 沒讀到訂單，或單都已取消）"
    return f"原訊息的 AI 讀單還沒做完，沒有單可{label}"


def _audit_change(conn: sqlite3.Connection, before: dict[str, Any], data: dict[str, Any]) -> None:
    """在時間軸記下這次異動改了哪些欄位（`update_order_in` 自己的紀錄只有「更新為 vN」）。"""
    after = db.one(conn, "SELECT * FROM orders WHERE id = ?", (before["id"],)) or before
    labels = {**_CHANGE_FIELDS, "missing_fields": _MISSING_LABEL}
    changes = [
        f"{labels[k]}「{before[k] if before[k] is not None else ''}」→「{after[k] if after[k] is not None else ''}」"
        for k in data if before[k] != after[k]
    ]
    db.audit(conn, "line_change", BOT_ACTOR, "LINE 異動：" + ("、".join(changes) or "沒有欄位變動"), order_id=before["id"])


def _notices(order_no: str, x: dict[str, Any], fields: dict[str, Any], job: dict[str, Any]) -> list[Outgoing]:
    """急單通知提醒對象；專車群缺資料私訊貼單的人（文字同舊機器人 程式碼.js:377）。"""
    notices = []
    if fields["urgent"]:
        notices.append(Outgoing("notify", f"【急單】{order_no} {x.get('customer', '')} {x.get('pickup_date', '')} "
                                          f"{x.get('pickup_time', '')} {x.get('pickup_place', '')} → "
                                          f"{x.get('delivery_place', '')}"))
    missing = x.get("missing") or []
    if job["group_role"] == "專車" and missing and job["user_id"]:
        notices.append(Outgoing("push", f"{order_no} {x.get('customer', '')} 已登記，但缺：{'、'.join(missing)}。"
                                        "麻煩在原訊息按「回覆」，寫【異動】補上", to=job["user_id"]))
    return notices


ai_jobs.HANDLERS["order"] = handle_order_job
ai_jobs.HANDLERS["change"] = handle_change_job
ai_jobs.ON_ERROR["change"] = _waiting_job_failed
ai_jobs.ON_ERROR["order"] = _order_job_failed
