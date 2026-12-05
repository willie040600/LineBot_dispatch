"""LINE 機器人的 AI 邏輯：讀叫車訊息（read_orders）與派車配對（match_dispatch）。

從舊機器人 worker.py 原樣搬過來（提示詞、schema、修正規則都沒改），差別只有兩點：
  1. AI 改成呼叫本機 Bonsai 27B（`ai_draft.chat_json`，不再用 Ollama）。
  2. `match_dispatch` 回傳每張單的司機是 list（舊版用「、」連成一個字串）。
搬過來之後，`clean_orders` 另外加了幾條固定規則（原則同舊版：值要出自原文，AI 不能自己編）：
華碩彙總用標題上的日期、取貨日與交貨日出自原文寫的月/日（所有群組）、時間欄不收日期、
客戶與地點換回原文的寫法（原文找不到像的就標「請核對」）。
本模組不碰資料庫、不送 LINE；AI 連不上丟 `ai_draft.AiUnavailable`、輸出不能用丟 `ai_draft.AiBadOutput`，
由呼叫端（AI 佇列）決定重試或記失敗。
"""
from __future__ import annotations

import difflib
import json
import re
from datetime import date, timedelta
from typing import Any

from . import ai_draft, unassigned

# 訊息要有這些字才會交給 AI 讀單（原 Apps Script 程式碼.js 的 ORDER_WORDS，忽略大小寫）
ORDER_WORDS = re.compile("客戶|取貨|提貨|交貨|到貨|配送|車種|車型|材積|簽單|板數|件數|KG|今日臨時趟", re.I)
# 司機在大／小車群回報結束（原 Apps Script 程式碼.js 的 /完成|結束|空車/，文字裡出現就算）
DONE_WORDS = re.compile("完成|結束|空車")
# 司機回「收到」：整句都是確認的字才算（「收到，明天幾點？」是在問問題，不是確認）
ACK_WORDS = re.compile(r"^\s*(收到|OK|ok|好的?|了解|👌)\s*[!！。.]*\s*$")

ORDER_PROMPT = """你是物流公司的派車助理。下面是 LINE 群組裡的一則訊息，請找出裡面所有「叫車趟次」，每一趟整理成 orders 裡的一筆。
規則：
1. 今天是 {TODAY}。訊息只寫月日時，年份用今年；如果那個月日已經過了很久，用明年。
2. 日期一律寫成 YYYY/MM/DD。時間照原文抄，時間後面接的「前」「後」要一起保留，不要自己加字；原文沒寫時間就留空。
3. 客戶、地點保留原文，不要改寫或縮寫；客戶名稱有底線分段的，底線後面的地區也要完整抄。
4. 貨量照原文抄，不要自己合併或改寫，例如「送竹科4件，回貨8件」「2板」「4 件／9495 KG」。
5. 只有原文真的寫了「急」「今日臨時趟」「今天要」這幾個字，urgent 才設為 true；沒寫就一律 false，不要從客戶名稱、貨量或其他字自己推測。
6. 【群組】是華碩、而且訊息是「材積／簽單張數」彙總時：每一行經銷商（例如聯強、群聯、精技）就是一趟，customer 填經銷商名稱，quantity 填那一行的才數和張數，pickup_date 填彙總標題上的日期，地點留空。
7. 一則訊息有好幾趟（不同日期、不同客戶，或分開寫的好幾組提貨、交貨），就拆成好幾筆。
8. 閒聊、確認、回覆、照片說明不是叫車，orders 回傳空陣列。
9. 缺「取貨日期、取貨地點、交貨地點」任一項，把缺的寫進 missing；華碩彙總不用列地點。
10. 不知道的欄位留空字串，不要猜。訊息沒寫交貨日期或交貨時間，delivery_date、delivery_time 就留空，不要拿取貨日期或其他時間來填。
11. 分清楚取貨和交貨：「提貨」「取貨」開頭的日期、時間、地點是 pickup；「到貨」「交貨」「送貨」「配送時間」「送達」開頭的是 delivery。
12. 原文寫「貨已在碼頭」「貨已取」這類，代表不用再約取貨：配送時間要填在 delivery_date、delivery_time；pickup_time 照抄「貨已在碼頭」，pickup_date 填跟 delivery_date 同一天。
13. notes 只抄原文裡的提醒（例如「來回趟」「需磅空車重及載貨重」「有1張簽單需簽回」），一字不改；原文沒有就留空，不可以自己加字（例如不可以自己寫「急」）。"""

FIELDS = ["customer", "pickup_date", "pickup_time", "pickup_place", "delivery_date",
          "delivery_time", "delivery_place", "quantity", "notes"]
ORDER_ITEM = {"type": "object",
              "properties": {**{f: {"type": "string"} for f in FIELDS},
                             "urgent": {"type": "boolean"},
                             "missing": {"type": "array", "items": {"type": "string"}}},
              "required": FIELDS + ["urgent", "missing"]}
ORDER_SCHEMA = {"type": "object", "properties": {"orders": {"type": "array", "items": ORDER_ITEM}},
                "required": ["orders"]}

# 派車配對：程式先把訊息切成「一位司機一段」、用關鍵字挑出候選單，AI 只負責從候選單裡選
# （整則訊息加上所有單一起丟給 AI，小模型會亂配、還會把別張單的司機抄過來）
BLOCK_PROMPT = """你是物流公司的派車助理。下面是調度派給一位司機的【工作內容】，以及幾張【候選訂單】（每行一張，JSON）。
請判斷【工作內容】指的是哪幾張候選訂單：
1. 只能從候選訂單的 id 裡選，可以選 0 張、1 張或好幾張。
2. 工作內容常寫簡稱：客戶名稱、地點只寫前兩三個字，或寫醫院、地區的簡稱。客戶或地點明確對得上才選。
3. 只有時間一樣、客戶和地點都對不上，不要選。
4. 不確定就不要選，寧可漏選也不要選錯。"""
BLOCK_SCHEMA = {"type": "object", "properties": {"order_ids": {"type": "array", "items": {"type": "string"}}},
                "required": ["order_ids"]}
CITIES = "台北|臺北|新北|桃園|新竹|苗栗|台中|臺中|彰化|南投|雲林|嘉義|台南|臺南|高雄|屏東|宜蘭|花蓮|台東|臺東|基隆"
CITY = re.compile(r"^(" + CITIES + r")[市縣]?")
REGION = re.compile(r"^(" + CITIES + r"|北市|中市|南市)")

BLANKS = {"未提供", "未知", "不明", "無", "沒有", "n/a", "none", "null", "-", "—"}
ALREADY_PICKED = ("貨已在碼頭", "貨已取")


URGENT_WORDS = re.compile("急|今日臨時趟|今天要")
PERIOD = "上午|下午|中午|早上|晚上|傍晚"
# 時間欄不收日期：像「12/4」「12.4」「明天」「週五」這種日期、日子的字，後面又沒有時間部分（HH:MM、時段字、「9點」），就不是時間
# 減號不算：「14-16」「9-12」是時段，不是日期。小數點後面接「前」「點」這類時間字（「10.30前」）也不是日期，見 looks_like_date
DATE_LIKE = re.compile(r"\d{1,2}\s*[/／.]\s*\d{1,2}|今天|今日|明天|明日|後天|(?:週|周|星期|禮拜)[一二三四五六日天]")
TIME_PART = re.compile(r"\d{1,2}\s*[:：點]")
# 【異動】內容裡寫明的時刻：「16:00」「9:30前」「下午 4 點」「下午 4 點半前」（時段字、前後可有可無）
CHANGE_TIME = re.compile(rf"(?:(?:{PERIOD})\s*)?\d{{1,2}}\s*(?:[:：]\s*\d{{2}}|點(?:半|\s*\d{{1,2}}\s*分)?)(?:\s*(?:之前|以前|前|後))?")
# 整個值只是欄位標籤（「提貨」「交貨時間」）：小模型把標題字抄進時間欄，它在原文裡，所以也要另外擋
LABEL_ONLY = re.compile(r"(?:提貨|取貨|交貨|到貨|送貨|送達|配送)(?:日期|時間|時段)?\s*[:：]?")
# 華碩材積彙總的標題：第一個非空白行開頭是「月/日」，例如「12/4 材積」
ASUS_HEADING = re.compile(r"^\s*(\d{1,2})[/／.](\d{1,2})")
# 客戶、地點要從原文取：AI 寫的值不在原文裡時，換成原文裡最像的一段（相似度至少 0.75），找不到就保留並請人核對
FROM_TEXT_FIELDS = (("customer", "客戶名稱"), ("pickup_place", "取貨地點"), ("delivery_place", "交貨地點"))
MATCH_MIN_RATIO = 0.75
MATCH_LEN_SLACK = 2  # 候選子字串的長度：AI 那一段的長度 ±2
MATCH_MIN_MARGIN = 0.05  # 最像的要比「另一個地方」的次像者高出這麼多，否則算分不出來，不亂換
MATCH_LABEL = "取貨|提貨|交貨|到貨|送貨|送達|配送|客戶"
MATCH_LABEL_END = re.compile(r"(?:" + MATCH_LABEL + r")(?:地點|地址|名稱|日期|時間)?$")  # 欄位標籤剛好在這裡結束
MATCH_LABEL_START = re.compile(MATCH_LABEL)  # 欄位標籤從這裡開始
CHECK_SUFFIX = "請核對"  # missing 裡「取貨地點請核對」這類提醒的結尾；有這種提醒的單不自動放行（bot_apply.needs_check）
# 日期從原文取（每個群組都一樣）：原文寫明的「月/日」；前後不能黏著數字或另一個斜線（年份、小數、分數）。
# 用小數點寫的（12.5）後面接貨量單位或「前、後、點、時」的是貨量或時間（5.2 才、10.30 前），不是日期
EXPLICIT_DATE = re.compile(r"(?<![\d./／])(\d{1,2})([/／.])(\d{1,2})(?![\d/／])")
QUANTITY_UNIT = re.compile(r"\s*(?:才|板|件|張|箱|噸|公斤|公噸|kg|立方|cbm|%|％|桶|袋|前|後|點|時)", re.I)
# 【異動】位移判斷「有沒有寫明確日期」時，斜線數字後面緊跟（只隔空白）貨量單位的（「1/2 板」）不算日期。
# 比 QUANTITY_UNIT 窄：沒有時間字（「12/5前」是日期）；「板橋」（地名）、「件數」不算單位；「張」是姓，整個不收。
# 日期從原文取的規則（fix_dates_from_text）不用這個：斜線寫的月/日在那裡一律是日期
SLASH_QUANTITY_UNIT = re.compile(r"\s*(?:才|板(?!橋)|件(?!數)|箱|噸|公斤|公噸|kg|立方|cbm|%|％|桶|袋)", re.I)
PICKUP_WORDS = "提貨|取貨"
DELIVERY_WORDS = "交貨|到貨|送貨|送達|配送時間|配送"
WEEKDAY_WORD = re.compile(r"(?:週|周|星期|禮拜)([一二三四五六日天])")
WEEKDAY_WINDOW_DAYS = 14  # 「週五」這類的日子，算在今天起兩週內
AI_DATE = re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})$")
# 【異動】工作的文字 = 第一張原單的原文 + 這個標題 + 異動訊息（同舊機器人 程式碼.js:455）；bot_router、bot_apply 組文字時用
CHANGE_HEADER = "\n\n【異動內容，以這裡為準】\n"


# 【異動】的相對日期位移：「提貨延後一天」「交貨要延後兩天」「出車日期提前 3 日」「延一天」。
# 動詞（延後、往後、順延、延到後、提前、提早、往前、單獨一個「延」）加數字（阿拉伯或中文一到十、兩）加「天／日」；
# 對象（提貨…）不一定緊貼在動詞前面：同一句（不跨 ，,。；;、 換行）裡，動詞前 SHIFT_KEYWORD_REACH 個字內找，
# 找得到幾個取離動詞最近的；一個都沒有就是兩個日期都動。
SHIFT_VERB = re.compile(r"(延後|往後|順延|延到後|提前|提早|往前|延)\s*(\d+|[一二兩三四五六七八九十])\s*(?:天|日)")
SHIFT_TARGETS = {"提貨": "pickup", "取貨": "pickup", "出車": "pickup", "裝貨": "pickup", "出貨": "pickup",
                 "交貨": "delivery", "送貨": "delivery", "到貨": "delivery", "配送": "delivery"}
SHIFT_KEYWORD = re.compile("|".join(SHIFT_TARGETS))
SHIFT_KEYWORD_REACH = 8
# 動詞前面沒有關鍵字時，「N 天」後面（只隔空白）緊接著關鍵字也算：「延後一天出貨」「提前兩天交貨」
SHIFT_KEYWORD_AFTER = re.compile(rf"\s*({SHIFT_KEYWORD.pattern})")
SHIFT_CLAUSE_BREAK = re.compile(r"[，,。；;、\n]")
# 沒有關鍵字的位移（「延後一天」）：「N 天」後面到這一句結束只能是空白、語氣字（了喔哦吧啦）、!！~，才算「全部延後」；
# 後面還接了別的事（「請提前一天通知司機」「提前一天出發」）是別的意思。有關鍵字的句子不看後面
SHIFT_CLOSING = re.compile(r"[\s了喔哦吧啦!！~]*")
SHIFT_EARLIER = ("提前", "提早", "往前")
SHIFT_NUMBERS = {"一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def split_change(text):
    """【異動】工作的文字是「原文 + 標題 + 異動內容」：回傳 (原文, 異動內容)；一般的單回傳 (text, None)。"""
    original, found, change = text.partition(CHANGE_HEADER)
    return (original, change) if found else (text, None)


def in_text(value, text):
    flat = text.replace(" ", "").replace("　", "")
    v = value.replace(" ", "").replace("　", "")
    return v in flat or v.lstrip("0") in flat


def _kind(ch):
    """字的種類：中文、英數；其他（空白、標點、符號）算沒有種類，隨處可以切。"""
    if "一" <= ch <= "鿿":
        return "c"
    return "a" if ch.isascii() and ch.isalnum() else ""


def _cut_ok(line, p, *, start):
    """原行第 p 個字前面這個切點，能不能當候選的起點（start=True）或終點：
    不能把連續的中文（或連續的英數）從中間切開，除非剛好切在欄位標籤旁邊（取貨、交貨、客戶…）。"""
    if p <= 0 or p >= len(line):
        return True
    if not start and line[p - 1] == "之":  # 地址的「3 號之1」：不能停在「之」，後面的號碼會不見
        return False
    before, after = _kind(line[p - 1]), _kind(line[p])
    if not before or before != after:
        return True
    if before == "a":
        return False
    return bool(MATCH_LABEL_END.search(line[max(0, p - 8):p])) if start else bool(MATCH_LABEL_START.match(line, p))


def _match_in_text(v, text):
    """在一段文字裡找最像 v（已去掉空白）的一段：回傳 ("found", 原文寫法)、("ambiguous", None) 或 ("none", None)。

    候選是原文每一行裡長度在 len(v)±2 的子字串，用 difflib 算相似度，至少 MATCH_MIN_RATIO 才算；
    切點只能在標點、空白、欄位標籤旁邊（不會切出「北市汐止區…」「測試光」這種被砍掉一截的）。
    最像的那個要比「另一個地方、內容不同」的次像者高出 MATCH_MIN_MARGIN，否則算分不出來（ambiguous）。
    同一個地方重疊的候選、內容一樣（或只差幾個字，一個包含另一個）的重複（兩趟同一個地點）都不算次像者。
    """
    matcher = difflib.SequenceMatcher(None)
    matcher.set_seq2(v)  # seq2 的索引會快取：只設一次，下面逐個換 seq1
    sizes = range(max(1, len(v) - MATCH_LEN_SLACK), len(v) + MATCH_LEN_SLACK + 1)
    found = []  # (相似度, 長度, 第幾行, 原行起, 原行迄, 去空白的內容)
    for line_no, line in enumerate(text.splitlines()):
        # 拿掉空白後的每個字，記下它在原行的位置；比對完才能換回原文的寫法（含空白）
        positions = [i for i, ch in enumerate(line) if ch not in " 　"]
        flat = "".join(line[i] for i in positions)
        for size in sizes:
            for start in range(len(flat) - size + 1):
                first, last = positions[start], positions[start + size - 1] + 1
                if not (_cut_ok(line, first, start=True) and _cut_ok(line, last, start=False)):
                    continue
                piece = flat[start:start + size]
                matcher.set_seq1(piece)
                if matcher.real_quick_ratio() < MATCH_MIN_RATIO or matcher.quick_ratio() < MATCH_MIN_RATIO:
                    continue  # 連相似度的上限都不到，不用算精確值
                ratio = matcher.ratio()
                if ratio >= MATCH_MIN_RATIO:
                    found.append((ratio, size, line_no, first, last, piece))
    if not found:
        return "none", None
    best = max(found, key=lambda c: (c[0], c[1]))  # 分數高的優先，同分取長的
    rivals = [
        c for c in found
        if c[5] not in best[5] and best[5] not in c[5]  # 內容一樣、或只是多帶/少帶幾個字的，是同一個地點
        and not (c[2] == best[2] and c[3] < best[4] and best[3] < c[4])  # 和最像的那段重疊的，也是同一個地方
    ]
    if rivals and best[0] - max(c[0] for c in rivals) < MATCH_MIN_MARGIN - 1e-9:
        return "ambiguous", None
    line = text.splitlines()[best[2]]
    return "found", line[best[3]:best[4]].strip()


def closest_in_text(value, text):
    """原文裡最像 value 的一段（保留原文的空白和寫法，前後空白去掉）；沒有夠像的、或分不出是哪一個就回 None。

    比對時空白（半形、全形）都拿掉，規則見 `_match_in_text`。
    例如 AI 把「桃園市龜山區文化一路 100 號」寫成「桃園市龜區文化一路100號」，就找回原文那一段。
    【異動】工作的文字是「原文 + 標題 + 異動內容」，原文和異動內容的候選放在一起比，不偏向哪一邊：
    哪一邊的最像者比另一邊內容不同的最像者高出 MATCH_MIN_MARGIN 就取那一邊，否則算分不出（None）。
    這樣異動只改交貨地點時，AI 讀歪的、其實沒變的取貨地點，會回原文找，不會被異動的新地址換掉；
    兩邊真的一樣像就請人核對（同樣的地點在兩邊各寫一次不算兩個地點）。
    """
    v = value.replace(" ", "").replace("　", "")
    if not v:
        return None
    return _match_in_text(v, text)[1]


# AI 讀出 0 筆、原文卻很像叫車（P0-4）：寫明月/日，又有地點的字或貨量。這種不能只記「沒有讀到訂單」就結案
STRONG_PLACE = re.compile(f"{PICKUP_WORDS}|{DELIVERY_WORDS}|地點|地址")
STRONG_QUANTITY = re.compile(r"\d+(?:\.\d+)?\s*(?:才|板(?!橋)|件(?!數)|箱|噸|公斤|公噸|kg|立方|cbm|桶|袋)", re.I)


def strong_order_signal(text, today):
    """原文有明確的叫車訊號：寫明的「月/日」（`explicit_dates`）＋地點的字或貨量。AI 讀出 0 筆時用來決定要不要進收件匣。"""
    return bool(explicit_dates(text, today)) and bool(STRONG_PLACE.search(text) or STRONG_QUANTITY.search(text))


def asus_heading_date(text, today):
    """華碩材積彙總標題上的日期 → YYYY/MM/DD；第一個非空白行不是月/日、或不是真的日期回空字串。

    年份的規則跟未派查詢一樣（`unassigned.resolve_month_day`）：今年，比今天早超過 180 天就當作明年。
    """
    first = next((line for line in text.splitlines() if line.strip()), "")
    m = ASUS_HEADING.match(first)
    day = unassigned.resolve_month_day(int(m.group(1)), int(m.group(2)), today) if m else None
    return f"{day:%Y/%m/%d}" if day else ""


def explicit_dates(text, today, *, skip_slash_quantity=False):
    """原文裡寫明的「月/日」，依出現順序回傳 [(日期, 起, 迄)]；年份規則同未派查詢（`unassigned.resolve_month_day`）。

    時間（10:00）、貨量（5.2 才）、不是真的日期（13/45）都不算。斜線寫的月/日一律是日期；
    只有 `skip_slash_quantity=True`（【異動】位移判斷用）才把「1/2 板」這種貨量排除（`SLASH_QUANTITY_UNIT`）。
    """
    found = []
    for m in EXPLICIT_DATE.finditer(text):
        unit = QUANTITY_UNIT if m.group(2) == "." else SLASH_QUANTITY_UNIT if skip_slash_quantity else None
        if unit and unit.match(text, m.end()):
            continue
        day = unassigned.resolve_month_day(int(m.group(1)), int(m.group(3)), today)
        if day:
            found.append((day, m.start(), m.end()))
    return found


def _shift_clauses(change):
    """異動內容切成一句一句（不跨 ，,。；;、 換行）→ [句子]。"""
    return [clause for clause in SHIFT_CLAUSE_BREAK.split(change) if clause.strip()]


def _nearest_keyword(clause, start, end, *, before_only):
    """一句裡離 [start, end) 最近的欄位關鍵字對應的 "pickup" / "delivery"；沒有回 None。

    動詞（before_only=True）只在它前面 SHIFT_KEYWORD_REACH 個字內找；明確日期在整句裡找（關鍵字在日期前或後都算）。
    """
    best, best_distance = None, None
    scope = clause[max(0, start - SHIFT_KEYWORD_REACH):start] if before_only else clause
    offset = max(0, start - SHIFT_KEYWORD_REACH) if before_only else 0
    for m in SHIFT_KEYWORD.finditer(scope):
        kw_start, kw_end = offset + m.start(), offset + m.end()
        distance = 0 if (kw_start < end and kw_end > start) else min(abs(start - kw_end), abs(kw_start - end))
        if best_distance is None or distance < best_distance:
            best, best_distance = SHIFT_TARGETS[m.group(0)], distance
    return best


def change_explicit_dates(change, today):
    """異動內容裡寫明的「月/日」各屬於哪個欄位 → ({"pickup"／"delivery": 日期}, 有沒有不知道屬於哪個欄位的日期)。

    一句一句看（`_shift_clauses`），日期屬於同一句裡離它最近的欄位關鍵字（`_nearest_keyword`，前後都算）；
    同一個欄位寫了好幾次取最後一個。貨量的「1/2 板」不算日期。位移（`relative_date_shift`）和
    【異動】的日期以異動內容為準（`fix_dates_from_text`）共用這一套判斷。
    """
    written, unknown = {}, False
    for clause in _shift_clauses(change):
        for day, start, end in explicit_dates(clause, today, skip_slash_quantity=True):
            field = _nearest_keyword(clause, start, end, before_only=False)
            if field is None:
                unknown = True
            else:
                written[field] = day
    return written, unknown


def change_explicit_times(change):
    """異動內容裡寫明的時刻各屬於哪個欄位 → {"pickup"／"delivery": 原文寫法}；規則同 `change_explicit_dates`：
    一句一句看，時刻屬於同一句裡離它最近的欄位關鍵字，同一個欄位寫了好幾次取最後一個，那一句沒有關鍵字就不算。
    小模型讀「交貨時間改 16:00」常照抄原文的舊時間，所以用規則補。"""
    written = {}
    for clause in _shift_clauses(change):
        for m in CHANGE_TIME.finditer(clause):
            field = _nearest_keyword(clause, m.start(), m.end(), before_only=False)
            if field:
                written[field] = m.group(0).strip()
    return written


def has_shift_verb(text):
    """【異動】內容裡有沒有「延後／提前 N 天」這類位移的字（不管套不套得上）；不是異動工作回 False。"""
    _, change = split_change(text)
    return change is not None and SHIFT_VERB.search(change) is not None


def relative_date_shift(text, today):
    """【異動】內容裡的相對日期位移（「提貨延後一天」「交貨要延後兩天」「延一天」）→ [(對象, 天數)]，沒有就回空 list。

    小模型不會算日期（「提貨延後一天」它照樣把日期寫成原來的），所以位移用規則算，不問 AI。這裡只認出位移的字：
    * 天數：延後、往後、順延、延到後、延（單獨）是正的，提前、提早、往前是負的；數字可以是阿拉伯數字或中文一到十、兩。
    * 對象："pickup"（提貨、取貨、出車、裝貨）、"delivery"（交貨、送貨、到貨、配送）。關鍵字在同一句裡、動詞前 8 個字內找，
      中間可以夾別的字（交貨日、交貨要、交貨的時間）；一句裡有兩種關鍵字取離動詞最近的。同一句沒有關鍵字，對象是 "both"
      （兩個日期都要動，單上沒填的那個由呼叫端略過），但「N 天」後面到這一句結束只能是空白、了喔哦吧啦、!！~
      （`SHIFT_CLOSING`）：「延後一天」「全部延後一天了」算位移，「請提前一天通知司機」「提前一天出發」不算。
    * 只看異動內容（原文裡的字不算）。異動內容有寫明確的「月/日」，以那個日期為準：這個日期同一句裡最近的關鍵字
      是哪個欄位，那個欄位就不套位移，另一個欄位照位移；那一句沒有關鍵字就所有位移都不套（回空 list）。
      貨量的「1/2 板」不算日期（`SLASH_QUANTITY_UNIT`，只在這裡判斷用；「板橋」「件數」「張」不算貨量單位）。
    位移的底是呼叫端那張單「目前」的日期，不是 AI 讀出的日期（見 `bot_apply._shift_dates`）。
    """
    _, change = split_change(text)
    if change is None:
        return []
    clauses = _shift_clauses(change)
    written, unknown = change_explicit_dates(change, today)
    if unknown:
        return []  # 明確日期不知道屬於哪個欄位：保守起見所有位移都不套
    blocked = set(written)  # 有明確日期的欄位
    shifts = []
    for clause in clauses:
        for m in SHIFT_VERB.finditer(clause):
            days = int(SHIFT_NUMBERS.get(m.group(2)) or m.group(2))
            if not days:
                continue
            target = _nearest_keyword(clause, m.start(), m.start(), before_only=True)
            if target is None and (after := SHIFT_KEYWORD_AFTER.match(clause, m.end())):
                target = SHIFT_TARGETS[after.group(1)]
            if target is None and not SHIFT_CLOSING.fullmatch(clause[m.end():]):
                continue  # 沒有關鍵字、後面又接了別的事（請提前一天通知司機、提前一天出發）：不是日期位移
            fields = [target] if target else ["pickup", "delivery"]
            fields = [f for f in fields if f not in blocked]
            if fields:
                signed = -days if m.group(1) in SHIFT_EARLIER else days
                shifts.append(("both" if len(fields) == 2 else fields[0], signed))
    return shifts


def justified_by_words(day, text, today):
    """AI 的日期有沒有「相對的字」撐腰：今天、明天、後天、大後天（從今天算），或剛好是原文寫的「週X」（今天起兩週內）。"""
    for pattern, offset in (("今天|今日", 0), ("明天|明日", 1), ("(?<!大)後天", 2), ("大後天", 3)):
        if re.search(pattern, text) and day == today + timedelta(days=offset):
            return True
    return any(day.weekday() == "一二三四五六日".index("日" if w == "天" else w)
               and 0 <= (day - today).days <= WEEKDAY_WINDOW_DAYS for w in WEEKDAY_WORD.findall(text))


def date_near_keyword(words, dates, text):
    """緊接在關鍵字後面（「交貨：12/6」）、或緊接在關鍵字前面（「12/6 交貨」）的日期；沒有回 None。後面的優先。"""
    for day, start, _ in dates:
        if re.search(rf"(?:{words})[^\d\n]{{0,8}}$", text[max(0, start - 16):start]):
            return day
    for day, _, end in dates:
        if re.match(rf"\s*日?\s*(?:{words})", text[end:end + 8]):
            return day
    return None


def fix_dates_from_text(o, text, today, change_dates=True):
    """日期要出自原文：原文有寫月/日、AI 填的取貨日或交貨日卻不是其中任何一個、又沒有相對的字撐腰
    （小模型常把日期填成今天），就換成原文的日期。AI 沒填的欄位不補；原文完全沒有月/日就不動（走提示詞的預設規則）。

    取貨日：關鍵字（提貨、取貨）旁邊的日期，沒有就用原文第一個日期。
    交貨日：關鍵字（交貨、到貨、送貨、送達、配送）旁邊的日期，沒有的話原文只有一個日期才用它，否則不猜。
    """
    # 【異動】工作的文字是「原文 + 標題 + 異動內容」：AI 的日期寫了原文或異動內容裡任何一個日期都算有出處，
    # 但要換掉它時只能拿異動內容的日期（原文的日期是改之前的）；異動內容沒寫月/日（「交貨時間改 16:00」
    # 「延後一天」）時，沒有出處的日期清掉不寫：小模型常填今天，寫回去單上的日期就變今天了；
    # 「延後一天」這類位移由 relative_date_shift 用規則算，不靠 AI 算的日期
    _, change = split_change(text)
    source = text if change is None else change
    dates = explicit_dates(source, today)
    if not dates and change is None:
        return
    written = {day for day, _, _ in explicit_dates(text, today)}
    source_days = {day for day, _, _ in dates}
    for key, words in (("pickup_date", PICKUP_WORDS), ("delivery_date", DELIVERY_WORDS)):
        value = o[key]
        if not isinstance(value, str) or not value.strip():
            continue
        m = AI_DATE.match(value.strip())
        try:
            ai_day = date(*map(int, m.groups())) if m else None
        except ValueError:
            ai_day = None
        if ai_day and (ai_day in written or justified_by_words(ai_day, text, today)):
            continue
        if not dates:  # 異動內容沒寫月/日：沒有出處的日期不寫（見上）
            o[key] = ""
            continue
        day = date_near_keyword(words, dates, source)
        if day is None and (key == "pickup_date" or len(source_days) == 1):
            day = dates[0][0]
        if day:
            o[key] = f"{day:%Y/%m/%d}"
    if change is not None and change_dates:
        # 異動內容同一句裡有欄位關鍵字的明確日期（「交貨改 12/8」），那個欄位以它為準：AI 照抄原文的舊日期
        # 也「有出處」，上面擋不下來；AI 沒填也補上。不知道屬於哪個欄位的日期不替 AI 決定。
        # `change_dates=False`：原單有好幾張，不知道是哪一張的日期，由 bot_apply 只套給異動裡點名的客戶
        written, _ = change_explicit_dates(change, today)
        for field, key in (("pickup", "pickup_date"), ("delivery", "delivery_date")):
            if field in written:
                o[key] = f"{written[field]:%Y/%m/%d}"


def looks_like_date(value):
    """值裡有沒有像日期的寫法（12/4、12.4、明天、週五）。用小數點寫的，後面接「前」「點」這類字
    （「10.30前」，跟 explicit_dates 排除貨量用同一份 QUANTITY_UNIT）是時間或貨量，不算日期。"""
    for m in DATE_LIKE.finditer(value):
        if "." in m.group(0) and QUANTITY_UNIT.match(value, m.end()):
            continue
        return True
    return False


def fix_time(value, text):
    # 時間要真的出現在原文裡；AI 改了寫法（例如把「12:00前」寫成「12:00 AM」）就回原文抄同一個時刻
    if not value:
        return value
    m = re.search(r"\d{1,2}:\d{2}", value)
    w = re.search(PERIOD, value)
    # 時間欄不收日期：「12/4」「明天」就算原文有這幾個字也不是時間。只擋像日期的值；
    # 「下班前」「盡快」這類不是時刻、但原文有寫的話帶有意思，照舊往下走（原文有就保留）
    if not (m or w or TIME_PART.search(value)) and (looks_like_date(value) or LABEL_ONLY.fullmatch(value.strip())):
        return ""
    if w and not m:  # 「上午」這類：一律回原文抄整句，例如「盡量上午到貨」
        if TIME_PART.search(value) and in_text(value, text):
            return value  # 「下午 3 點前」：時段後面有「幾點」，原文有就照抄，不能只剩「下午」
        found = re.search(r"(盡量)?" + w.group(0) + r"(到貨|送達|送到|前)?", text)
        return found.group(0) if found else ""
    if in_text(value, text):
        return value
    if m:
        for hhmm in (m.group(0), m.group(0).lstrip("0")):
            found = re.search(re.escape(hhmm) + r"(之前|以前|前|後)?(\s?[AP]M)?", text)
            if found:
                return found.group(0)
    return ""  # 原文根本沒有這個時間，是 AI 編的


def clean_orders(result, text, role, today=None, change_dates=True):
    # 小模型就算提示詞寫了還是會犯的錯，在這裡用固定規則修掉
    # today 只有華碩標題日期用得到；沒傳（None）就跳過那一條。這裡改的是 AI 讀出的日期，
    # 之後 bot_apply.fix_asus_date 才會依「華碩日期順延」設定往後挪，順序不能反
    # 【異動】工作（文字帶 CHANGE_HEADER）只在異動內容沒寫任何月/日時才套標題規則：異動改了日期不能被改回去；
    # 沒提到日期的異動照樣套，AI 填的今天才不會被當成「這次改的」寫回單上（bot_apply 以建單時的讀取結果為基準）
    change = split_change(text)[1]
    use_heading = bool(today) and (change is None or not explicit_dates(change, today, skip_slash_quantity=True))
    heading_date = asus_heading_date(text, today) if role == "華碩" and use_heading else ""
    for o in result.get("orders", []):
        if role == "華碩" and not o["delivery_place"]:  # 華碩材積彙總只有出車日，沒有交貨日
            o["delivery_date"] = o["delivery_time"] = ""
        if heading_date:  # 小模型常把每一趟都填成今天，不理標題上的日期
            o["pickup_date"] = heading_date
            o["missing"] = [m for m in o["missing"] if "取貨日期" not in m]
        for k, v in o.items():
            if isinstance(v, str) and v.strip().lower() in BLANKS:
                o[k] = ""
        if today:  # 日期也要出自原文：AI 常把取貨日、交貨日填成今天，原文明明寫了別天
            fix_dates_from_text(o, text, today, change_dates)
        for k in ("pickup_time", "delivery_time"):
            o[k] = fix_time(o[k], text)
        if change is not None and change_dates:  # 異動寫明的時刻以它為準；好幾張原單時不替每一筆蓋（同日期）
            for field, time_text in change_explicit_times(change).items():
                o[f"{field}_time"] = time_text
        # 客戶、地點要從原文取：AI 改寫的（例如「龜山」少了「山」）換回原文的寫法；原文找不到像的就留著，請人核對。
        # 這一步放在下面「第一行展開客戶名稱」之前：AI 把名稱寫錯字時，先修成原文的樣子，展開才認得出來
        for k, label in FROM_TEXT_FIELDS:
            if isinstance(o[k], str) and o[k].strip() and not in_text(o[k], text):
                found = closest_in_text(o[k], text)
                if found:
                    o[k] = found
                elif f"{label}{CHECK_SUFFIX}" not in o["missing"]:
                    o["missing"].append(f"{label}{CHECK_SUFFIX}")
        o["urgent"] = bool(URGENT_WORDS.search(text))  # 急單只看原文有沒有這些字，不讓 AI 猜
        first = next((l.strip() for l in text.splitlines() if l.strip()), "")
        if o["customer"] and first.startswith(o["customer"]) and "：" not in first and ":" not in first:
            o["customer"] = first  # 例如「KWE_範例貿易_北市」被 AI 省略成「KWE_範例貿易」
        picked = next((w for w in ALREADY_PICKED if w in text), None)
        if picked:  # 貨已在碼頭：AI 常把配送時間填進取貨，搬回交貨；取貨日 = 配送日，提醒才排得到
            if not o["delivery_date"]:
                o["delivery_date"] = o["pickup_date"]
            if not o["delivery_time"] and o["pickup_time"] not in ALREADY_PICKED:
                o["delivery_time"] = o["pickup_time"]
            o["pickup_date"], o["pickup_time"] = o["delivery_date"], picked
            o["missing"] = [m for m in o["missing"] if "取貨日期" not in m]
    return result


def split_blocks(text):
    # 「@司機」開頭的那一行到下一個「@司機」行之前，算同一位司機的工作；行中間的 @（例如「盤貨給 @杰宏」）不算新的一段
    blocks, cur = [], None
    for line in text.splitlines():
        m = re.match(r"\s*@(\S+)", line)
        if m:
            cur = {"driver": m.group(1), "lines": [line.strip()]}
            blocks.append(cur)
        elif cur and line.strip():
            cur["lines"].append(line.strip())
    return blocks


def order_tokens(o):
    # 一張單可以拿來比對的字：客戶名稱的每一段（和前兩個字）、地點去掉縣市後的前兩三個字；時間另外放
    strong, times = set(), set()
    parts = [re.sub(r"(股份)?有限公司$|科技$|公司$", "", p) for p in re.split(r"[_\s()（）\-—/,，、]+", o.get("customer", ""))]
    parts = [p for p in parts if len(p) >= 2 and CITY.sub("", p) and p not in ("北市", "南市", "中市")]  # 地區字不算客戶線索
    for part in parts:
        strong.update({part, part[:2]})
    for place in (o.get("from", ""), o.get("to", "")):
        for seg in re.split(r"[,，、\s()（）_]+", place):
            seg = CITY.sub("", seg)
            if len(seg) >= 2 and not seg[0].isdigit():
                strong.update({seg[:2], seg[:3]})
    t = re.search(r"\d{1,2}:\d{2}", o.get("time", ""))
    if t:
        times.update({t.group(0), t.group(0).lstrip("0")})
    return strong, times


def wrong_region(o, block_text):
    # 客戶是「名稱_地區」（例如 KWE_範例貿易_北市），訊息卻寫「範例貿易彰化」：地區不同，不是這張單
    parts = o.get("customer", "").split("_")
    if len(parts) < 2 or not REGION.match(parts[-1]):
        return False
    for base in parts[:-1]:
        for m in re.finditer(re.escape(base), block_text) if len(base) >= 2 else []:
            r = REGION.match(block_text[m.end():])
            if r and r.group(0) != parts[-1]:
                return True
    return False


def candidates(block_text, orders, limit=8):
    # 客戶或地點有對上才算候選；只有時間一樣不算（10:00 這種時間太多單都有），時間只拿來排順序
    # 回傳（候選單, 確定的單號）：訊息裡出現某張單「獨有」的三個字以上名稱（例如「晨光鏡業」），直接算配到
    tokens = {o["id"]: order_tokens(o) for o in orders}
    owners = {}
    for oid, (strong, _) in tokens.items():
        for x in strong:
            owners.setdefault(x, set()).add(oid)
    scored, sure = [], set()
    for o in orders:
        if wrong_region(o, block_text):
            continue
        strong, times = tokens[o["id"]]
        hit = [x for x in strong if x in block_text]
        if not hit:
            continue
        if any(len(x) >= 3 and owners[x] == {o["id"]} for x in hit):
            sure.add(o["id"])
        scored.append((len(hit), sum(1 for x in times if x in block_text), o))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    return [o for _, _, o in scored[:limit]], sure


def block_prompt(day: date | None) -> str:
    """派車配對的提示詞：帶上派車訊息送出那天（P0-5），AI 才知道「明天」是哪天、同一家客戶好幾天時要挑哪一張。"""
    if day is None:
        return BLOCK_PROMPT
    return BLOCK_PROMPT + (f"\n5. 這則派車訊息是 {day:%Y/%m/%d} 送出的；工作內容沒寫日期時，同一家客戶有好幾天的單，"
                           "選日期離這天最近的。assigned 是 true 的單已經派過司機，沒有把握就不要選。")


def prefer_nearest_day(cands: list[dict], day: date | None) -> list[dict]:
    """同一家客戶在候選單裡有好幾天（P0-5）：只留出車日離 `day`（訊息日）最近的那一天，一樣近時取之後的那天；
    同一天的都留，沒有日期（或日期認不得）的照留。工作內容寫明日期時呼叫端不用這個（照寫的日期配）。"""
    if day is None:
        return cands

    def rank(o: dict) -> tuple[int, bool] | None:
        try:
            d = date.fromisoformat(str(o.get("date") or ""))
        except ValueError:
            return None
        return abs((d - day).days), d < day

    def key(o: dict) -> str:
        return "".join(str(o.get("customer") or "").split())

    best: dict[str, tuple[int, bool]] = {}
    for o in cands:
        if (r := rank(o)) is not None:
            best[key(o)] = min(best.get(key(o), r), r)
    return [o for o in cands if (r := rank(o)) is None or r == best[key(o)]]


def _check_orders_shape(result: dict[str, Any]) -> None:
    """AI 的輸出照 schema 應該每筆都有全部欄位；萬一缺欄位，clean_orders 會 KeyError，先擋下來當作 AI 輸出壞掉。"""
    orders = result.get("orders")
    required = ORDER_ITEM["required"]
    if not isinstance(orders, list) or any(not isinstance(o, dict) or not all(k in o for k in required) for o in orders):
        raise ai_draft.AiBadOutput("AI 回傳的 orders 格式不對或缺欄位")


def read_orders(text: str, role: str, today: date, *, change_dates: bool = True) -> dict[str, Any]:
    """讀一則 LINE 訊息，回傳 `{"orders": [...]}`（已用 clean_orders 修掉小模型常犯的錯）。

    `change_dates=False`：【異動】的明確日期不蓋到每一筆結果上（原單有好幾張時，見 `bot_apply._apply_change`）。"""
    system = ORDER_PROMPT.replace("{TODAY}", f"{today:%Y/%m/%d}")
    result = ai_draft.chat_json(system, "【群組】" + role + "\n【訊息】\n" + text, ORDER_SCHEMA)
    _check_orders_shape(result)
    return clean_orders(result, text, role, today, change_dates)


def match_dispatch(text: str, open_orders: list[dict], day: date | None = None) -> dict[str, Any]:
    """把調度的派車訊息對到未完成的單。`day` 是派車訊息送出那天（帶進提示詞；同一家客戶好幾天時挑最近的）。

    回傳 `{"matches": [{"order_id": str, "drivers": [str]}], "unmatched": [str]}`；
    unmatched 是沒對到任何單的那一段的第一行。
    """
    orders = open_orders
    blocks = split_blocks(text) or [{"driver": "", "lines": [l.strip() for l in text.splitlines() if l.strip()]}]
    if not any(b["lines"] for b in blocks):  # 空白訊息：沒有任何內容可配，不問 AI（舊版這裡會 IndexError）
        return {"matches": [], "unmatched": []}
    drivers: dict[str, list[str]] = {}
    unmatched: list[str] = []
    for b in blocks:
        body = "\n".join(b["lines"])
        cands, sure = candidates(body, orders)
        if day is not None and not explicit_dates(body, day):  # 寫明日期就照日期配，不替它挑
            cands = prefer_nearest_day(cands, day)
        ids = [o["id"] for o in cands if o["id"] in sure]
        rest = [o for o in cands if o["id"] not in sure]
        if rest:
            keys = ("id", "date", "time", "customer", "from", "to", "qty")
            shown = "\n".join(json.dumps({k: o.get(k, "") for k in keys}
                                         | ({"assigned": o["assigned"]} if "assigned" in o else {}),
                                         ensure_ascii=False) for o in rest)
            picked = ai_draft.chat_json(block_prompt(day),"【工作內容】\n" + body + "\n\n【候選訂單】\n" + shown, BLOCK_SCHEMA)
            picked_ids = picked.get("order_ids", [])
            if not isinstance(picked_ids, list) or not all(isinstance(i, str) for i in picked_ids):
                raise ai_draft.AiBadOutput("AI 回傳的 order_ids 格式不對")
            allowed = {o["id"] for o in rest}
            ids += [i for i in dict.fromkeys(picked_ids) if i in allowed]  # 只收候選單裡的 id
        if not ids:
            unmatched.append(b["lines"][0])
        for i in ids:
            drivers.setdefault(i, [])
            if b["driver"] and b["driver"] not in drivers[i]:
                drivers[i].append(b["driver"])
    matches = [{"order_id": i, "drivers": d} for i, d in drivers.items()]
    return {"matches": matches, "unmatched": unmatched}
