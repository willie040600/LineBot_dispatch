"""bot_ai（讀單與派車配對的 AI 邏輯）與 ai_draft.chat_json 的測試。全為虛構資料，AI 一律用 fake_ai 或假的 HTTP 取代。"""
from __future__ import annotations

import json
from datetime import date

import httpx
import pytest
from conftest import fake_ai

from app import ai_draft, bot_ai


def order(**kw) -> dict:
    """一筆 AI 回傳的訂單（所有欄位都有，預設空字串）。"""
    base = {f: "" for f in bot_ai.FIELDS}
    base.update(urgent=False, missing=[])
    base.update(kw)
    return base


def open_order(oid: str, customer: str, **kw) -> dict:
    """一張未完成的單（候選單用的欄位：id、date、time、customer、from、to、qty）。"""
    base = {"id": oid, "date": "2026/12/05", "time": "", "customer": customer, "from": "", "to": "", "qty": ""}
    base.update(kw)
    return base


# ---------- fix_time / clean_orders ----------

def test_fix_time_rejects_invented_time():
    assert bot_ai.fix_time("09:00", "提貨：下午到") == ""
    assert bot_ai.fix_time("12:00 AM", "12:00前到貨") == "12:00前"


def test_fix_time_keeps_time_in_text_and_period_phrase():
    assert bot_ai.fix_time("14:00", "交貨 14:00 到") == "14:00"
    assert bot_ai.fix_time("上午", "盡量上午到貨") == "盡量上午到貨"
    assert bot_ai.fix_time("", "任何文字") == ""


def test_fix_time_keeps_period_with_hour():
    # 「下午 3 點前」：時段字後面有「幾點」，原文有就照抄，不能只剩「下午」（【異動】改成「下午 4 點」才看得出來有變）
    text = "交貨：新北市五股區五工路 50 號，下午 3 點前"
    assert bot_ai.fix_time("下午 3 點前", text) == "下午 3 點前"
    change = text + bot_ai.CHANGE_HEADER + "【異動】交貨時間改下午 4 點"
    assert bot_ai.fix_time("下午 4 點", change) == "下午 4 點"
    # 原文沒有這個「幾點」：照舊回原文的時段字
    assert bot_ai.fix_time("下午 5 點", text) == "下午"


def test_clean_orders_urgent_only_from_text():
    result = bot_ai.clean_orders({"orders": [order(urgent=True)]}, "提貨 12/05 範例路100號", "專車")
    assert result["orders"][0]["urgent"] is False
    result = bot_ai.clean_orders({"orders": [order(urgent=False)]}, "今日臨時趟\n提貨 12/05", "專車")
    assert result["orders"][0]["urgent"] is True


def test_clean_orders_already_picked_swaps():
    text = "客戶：測試依路\n貨已在碼頭\n配送時間 12/06 10:00 新竹縣竹北市虛構路8號"
    # AI 常見的錯：把配送時間填進取貨欄，交貨日期留空
    ai = order(customer="測試依路", pickup_date="2026/12/06", pickup_time="10:00",
               delivery_place="新竹縣竹北市虛構路8號", missing=["取貨日期", "取貨地點"])
    o = bot_ai.clean_orders({"orders": [ai]}, text, "專車")["orders"][0]
    assert o["pickup_time"] == "貨已在碼頭"
    assert o["pickup_date"] == o["delivery_date"] == "2026/12/06"
    assert o["delivery_time"] == "10:00"
    assert o["missing"] == ["取貨地點"]  # 取貨日期已補上，不再算缺


def test_clean_orders_blank_words_and_asus_summary():
    ai = order(customer="某經銷商", pickup_date="2026/12/04", pickup_place="未提供",
               delivery_date="2026/12/05", delivery_time="10:00")
    o = bot_ai.clean_orders({"orders": [ai]}, "12/04 材積彙總\n某經銷商 5.2才 3張", "華碩")["orders"][0]
    assert o["pickup_place"] == ""  # 「未提供」這類字變空字串
    assert o["delivery_date"] == o["delivery_time"] == ""  # 華碩彙總沒有交貨地點 → 不會有交貨日


def test_clean_orders_restores_customer_from_first_line():
    text = "KWE_範例貿易_北市\n提貨 12/05 10:00"
    o = bot_ai.clean_orders({"orders": [order(customer="KWE_範例貿易")]}, text, "專車")["orders"][0]
    assert o["customer"] == "KWE_範例貿易_北市"


# ---------- 華碩標題日期 ----------

ASUS_TEXT = "12/4 材積\n光華資訊 25才 3張\n宏遠電腦 18才 2張"


def test_asus_heading_date_overrides_ai_date():
    # 小模型常把每一趟的日期都填成今天；華碩彙總的取貨日以標題上的日期為準
    ai = {"orders": [order(customer="光華資訊", pickup_date="2026/12/03", quantity="25才 3張"),
                     order(customer="宏遠電腦", pickup_date="2026/12/03", quantity="18才 2張")]}
    result = bot_ai.clean_orders(ai, ASUS_TEXT, "華碩", today=date(2026, 12, 3))
    assert [o["pickup_date"] for o in result["orders"]] == ["2026/12/04", "2026/12/04"]
    # 12 月看到 1/5：已經過了很久，算明年（沿用未派查詢的規則）
    ai = {"orders": [order(customer="光華資訊", pickup_date="2026/12/20")]}
    result = bot_ai.clean_orders(ai, "1/5 材積\n光華資訊 25才 3張", "華碩", today=date(2026, 12, 20))
    assert result["orders"][0]["pickup_date"] == "2027/01/05"


def test_asus_heading_date_only_when_asus_with_date_first_line():
    today = date(2026, 12, 3)

    def pickup(ai_date: str, text: str, role: str, **kw) -> str:
        ai = {"orders": [order(pickup_date=ai_date)]}
        return bot_ai.clean_orders(ai, text, role, **kw)["orders"][0]["pickup_date"]

    # 標題規則只管華碩：AI 沒填取貨日，華碩補標題上的日期；別的群組不補（缺的資料不猜）
    assert pickup("", ASUS_TEXT, "華碩", today=today) == "2026/12/04"
    assert pickup("", ASUS_TEXT, "專車", today=today) == ""
    # 沒傳 today：日期規則都跳過
    assert pickup("2026/12/03", ASUS_TEXT, "華碩") == "2026/12/03"
    # 第一行不是月/日，就不是標題：AI 沒填的維持空；填了不對的日期，由一般的「日期出自原文」規則換成原文的日期
    text = "光華資訊 25才 3張\n12/4 材積"
    assert pickup("", text, "華碩", today=today) == ""
    assert pickup("2026/12/03", text, "華碩", today=today) == "2026/12/04"
    # 月日不是真的日期（13/45）：不動
    assert pickup("2026/12/03", "13/45 材積", "華碩", today=today) == "2026/12/03"


@pytest.mark.parametrize("text", ["12/4", "\n  12/4 材積／簽單張數\n光華資訊 25才 3張", "12／4 材積", "12.4 材積"])
def test_asus_heading_date_accepts_heading_variants(text):
    ai = {"orders": [order(pickup_date="2026/12/03")]}
    assert bot_ai.clean_orders(ai, text, "華碩", today=date(2026, 12, 3))["orders"][0]["pickup_date"] == "2026/12/04"


# ---------- 日期從原文取（每個群組都一樣） ----------

SEA_TEXT = "12/5 客戶：海風貿易 取貨：台北市內湖區瑞光路 200 號 10:00 交貨：基隆港東岸碼頭 13:00 貨量：5 板"
TODAY = date(2026, 12, 3)


def sea_order(**kw) -> dict:
    return order(customer="海風貿易", pickup_time="10:00", pickup_place="台北市內湖區瑞光路 200 號",
                 delivery_time="13:00", delivery_place="基隆港東岸碼頭", quantity="5 板", **kw)


def clean_one(ai: dict, text: str, role: str = "專車") -> dict:
    return bot_ai.clean_orders({"orders": [ai]}, text, role, today=TODAY)["orders"][0]


def test_dates_come_from_text_when_ai_wrote_today():
    # 原文寫 12/5，小模型卻把取貨日、交貨日都填成今天
    o = clean_one(sea_order(pickup_date="2026/12/03", delivery_date="2026/12/03"), SEA_TEXT)
    assert (o["pickup_date"], o["delivery_date"]) == ("2026/12/05", "2026/12/05")


def test_dates_ai_date_justified_by_text_is_unchanged():
    text = "明天 12/4 客戶：海風貿易 取貨：台北市內湖區瑞光路 200 號 10:00 交貨：基隆港東岸碼頭 13:00"
    o = clean_one(sea_order(pickup_date="2026/12/04", delivery_date="2026/12/04"), text)
    assert (o["pickup_date"], o["delivery_date"]) == ("2026/12/04", "2026/12/04")
    # 只有相對的字沒有寫月日：這條規則不動它（今天、明天、後天、大後天都算有出處）
    text = "明天 客戶：海風貿易 取貨：台北市內湖區瑞光路 200 號 備註：12/1 的單已結"
    assert clean_one(sea_order(pickup_date="2026/12/04"), text)["pickup_date"] == "2026/12/04"
    text = "大後天 客戶：海風貿易 取貨：台北市內湖區瑞光路 200 號 備註：12/1 的單已結"
    assert clean_one(sea_order(pickup_date="2026/12/06"), text)["pickup_date"] == "2026/12/06"
    # 「週五」這類：AI 算出來的日子剛好是那個星期幾（兩週內）就有出處
    text = "週五 客戶：海風貿易 取貨：台北市內湖區瑞光路 200 號 備註：12/1 的單已結"
    assert clean_one(sea_order(pickup_date="2026/12/04"), text)["pickup_date"] == "2026/12/04"


def test_dates_text_without_date_is_left_to_the_prompt_default():
    # 原文沒寫日期：提示詞的預設規則（今天）照舊，這裡不動；AI 沒填的也不補
    text = "客戶：海風貿易 取貨：台北市內湖區瑞光路 200 號 10:00 交貨：基隆港東岸碼頭 13:00 貨量：5.2 才"
    o = clean_one(sea_order(pickup_date="2026/12/03", delivery_date="2026/12/03"), text)
    assert (o["pickup_date"], o["delivery_date"]) == ("2026/12/03", "2026/12/03")
    o = clean_one(sea_order(pickup_date="", delivery_date=""), SEA_TEXT)
    assert (o["pickup_date"], o["delivery_date"]) == ("", "")
    # 沒傳 today：這條規則跳過
    ai = {"orders": [sea_order(pickup_date="2026/12/03")]}
    assert bot_ai.clean_orders(ai, SEA_TEXT, "專車")["orders"][0]["pickup_date"] == "2026/12/03"


def test_dates_pickup_and_delivery_use_their_own_dates():
    text = "12/5 取貨 台北市內湖區瑞光路 200 號 10:00 12/6 交貨 基隆港東岸碼頭 13:00"
    o = clean_one(sea_order(pickup_date="2026/12/03", delivery_date="2026/12/03"), text)
    assert (o["pickup_date"], o["delivery_date"]) == ("2026/12/05", "2026/12/06")
    # 日期寫在關鍵字後面也一樣
    text = "客戶：海風貿易 取貨：12/5 台北市內湖區瑞光路 200 號 10:00 交貨：12/6 基隆港東岸碼頭 13:00"
    o = clean_one(sea_order(pickup_date="2026/12/03", delivery_date="2026/12/03"), text)
    assert (o["pickup_date"], o["delivery_date"]) == ("2026/12/05", "2026/12/06")


def test_dates_ambiguous_delivery_is_left_alone():
    # 兩個日期、又看不出哪個是交貨日：取貨日用第一個，交貨日不猜
    text = "12/5 12/6 客戶：海風貿易 取貨：台北市內湖區瑞光路 200 號 10:00 交貨：基隆港東岸碼頭 13:00"
    o = clean_one(sea_order(pickup_date="2026/12/03", delivery_date="2026/12/03"), text)
    assert (o["pickup_date"], o["delivery_date"]) == ("2026/12/05", "2026/12/03")


def test_dates_quantity_decimals_are_not_dates():
    # 「5.2 才」「3.5 板」是貨量，不是 5/2、3/5
    text = "客戶：海風貿易 取貨：台北市內湖區瑞光路 200 號 貨量：5.2 才、3.5 板"
    assert clean_one(sea_order(pickup_date="2026/12/03"), text)["pickup_date"] == "2026/12/03"
    # 時間（10:00）當然也不是日期
    assert bot_ai.explicit_dates("取貨 10:00 交貨 13:00 貨量 5.2才", TODAY) == []


def test_dates_year_follows_the_rollover_rule():
    # 12 月看到 1/5 是明年；AI 寫成今年（過去的日期）就改成原文那一天
    text = "客戶：範例貿易 提貨：1/5 10:00 桃園市蘆竹區範例路 100 號 交貨：1/5 15:00 新竹縣竹北市虛構路 8 號"
    o = clean_one(order(customer="範例貿易", pickup_date="2026/01/05", delivery_date="2026/01/05"), text)
    assert (o["pickup_date"], o["delivery_date"]) == ("2027/01/05", "2027/01/05")


def test_dates_already_picked_still_swaps():
    # 貨已在碼頭：AI 把取貨日寫成今天；原文的配送日是 12/06，取貨日 = 配送日
    text = "客戶：測試依路\n貨已在碼頭\n配送時間 12/06 10:00 新竹縣竹北市虛構路8號"
    ai = order(customer="測試依路", pickup_date="2026/12/03", pickup_time="10:00", delivery_place="新竹縣竹北市虛構路8號")
    o = clean_one(ai, text)
    assert o["pickup_time"] == "貨已在碼頭" and o["pickup_date"] == o["delivery_date"] == "2026/12/06"
    assert o["delivery_time"] == "10:00"


# ---------- 【異動】工作的日期：文字是「原文 + 標題 + 異動內容」 ----------

def change_text(original: str, change: str) -> str:
    return original + bot_ai.CHANGE_HEADER + change


def test_asus_change_job_does_not_revert_the_changed_date():
    # 華碩原文的標題是 12/4，【異動】改成 12/8 出車：標題規則只管讀原單，不能把異動改回去
    text = change_text("12/4 材積\n光華資訊 25才 3張", "【異動】改 12/8 出車")
    o = clean_one(order(customer="光華資訊", pickup_date="2026/12/08"), text, "華碩")
    assert o["pickup_date"] == "2026/12/08"
    # 同一則原文當成新單來讀，標題規則照舊
    o = clean_one(order(customer="光華資訊", pickup_date="2026/12/03"), "12/4 材積\n光華資訊 25才 3張", "華碩")
    assert o["pickup_date"] == "2026/12/04"


def test_change_job_relative_phrase_is_not_reverted():
    # 「延後一天」沒有寫月/日，AI 算出 12/11：不改回原文的 12/10（會把異動吃掉），也不寫 AI 算的，
    # 清掉由 relative_date_shift 用規則算（AI 算的日期沒出處，跟它亂填今天分不出來）
    text = change_text("客戶：海風貿易 提貨：12/10 09:00 台北市內湖區瑞光路 200 號", "【異動】提貨延後一天")
    o = clean_one(order(customer="海風貿易", pickup_date="2026/12/11"), text)
    assert o["pickup_date"] == ""
    assert bot_ai.relative_date_shift(text, TODAY) == [("pickup", 1)]


def test_change_job_without_a_date_drops_the_date_the_ai_made_up():
    # 異動只改時間，小模型卻把日期填成今天（原文是 12/6）：沒有出處的日期清掉，單上的日期才不會被改成今天
    original = "銀河電子 叫車\n12/6 上午 10:00 取貨：桃園市龜山區文化一路 100 號\n交貨：新北市五股區五工路 50 號，下午 3 點前"
    text = change_text(original, "【異動】交貨時間改下午 4 點")
    o = clean_one(order(customer="銀河電子", pickup_date="2026/12/03", delivery_date="2026/12/03"), text)
    assert (o["pickup_date"], o["delivery_date"]) == ("", "")
    # 照抄原文的日期、或有相對的字撐腰（改明天）的照留
    o = clean_one(order(customer="銀河電子", pickup_date="2026/12/06"), text)
    assert o["pickup_date"] == "2026/12/06"
    o = clean_one(order(customer="銀河電子", pickup_date="2026/12/04"), change_text(original, "【異動】改明天提貨"))
    assert o["pickup_date"] == "2026/12/04"


def test_change_job_date_fallback_comes_from_the_change_part():
    original = "客戶：海風貿易 提貨：12/10 09:00 台北市內湖區瑞光路 200 號"
    # AI 寫成今天（不在原文也不在異動內容裡）：換成異動內容寫的 12/12，不是原文的 12/10
    o = clean_one(order(customer="海風貿易", pickup_date="2026/12/03"), change_text(original, "【異動】提貨改 12/12"))
    assert o["pickup_date"] == "2026/12/12"
    # 沒被異動的欄位，AI 照原文回原來的日期：不動
    o = clean_one(order(customer="海風貿易", pickup_date="2026/12/10", delivery_date="2026/12/10"),
                  change_text(original, "【異動】交貨改 12/12"))
    assert o["pickup_date"] == "2026/12/10"


def test_explicit_change_date_override_can_be_turned_off_for_several_orders():
    """final re-review N1：好幾張原單時由 bot_apply 決定哪一張套異動寫明的日期，讀單這一步不替每一筆都蓋掉。"""
    original = "客戶：海風貿易 提貨：12/4 09:00 台北市內湖區瑞光路 200 號 交貨：12/5 基隆港東岸碼頭"
    text = change_text(original, "【異動】交貨改 12/8")
    ai = order(customer="海風貿易", pickup_date="2026/12/04", delivery_date="2026/12/05")
    o = bot_ai.clean_orders({"orders": [ai]}, text, "專車", today=TODAY, change_dates=False)["orders"][0]
    assert o["delivery_date"] == "2026/12/05"


def test_explicit_change_date_next_to_a_field_word_wins_over_the_ai_date():
    """final review Minor 12：異動寫了「交貨改 12/8」，AI 卻照抄原文的 12/5（在原文裡，以前算有出處）：
    異動內容同一句裡有欄位關鍵字的明確日期，那個欄位以它為準。"""
    original = "客戶：海風貿易 提貨：12/4 09:00 台北市內湖區瑞光路 200 號 交貨：12/5 基隆港東岸碼頭"
    o = clean_one(order(customer="海風貿易", pickup_date="2026/12/04", delivery_date="2026/12/05"),
                  change_text(original, "【異動】交貨改 12/8"))
    assert (o["pickup_date"], o["delivery_date"]) == ("2026/12/04", "2026/12/08")
    # 提貨也一樣；日期在關鍵字前面也算；同一個欄位寫了兩次取最後一個
    o = clean_one(order(customer="海風貿易", pickup_date="2026/12/04", delivery_date="2026/12/05"),
                  change_text(original, "【異動】12/6 提貨，交貨改 12/7，交貨再改 12/9"))
    assert (o["pickup_date"], o["delivery_date"]) == ("2026/12/06", "2026/12/09")
    # AI 沒讀出日期，異動寫明了：照樣填上
    o = clean_one(order(customer="海風貿易", pickup_date="2026/12/04"), change_text(original, "【異動】交貨改 12/8"))
    assert o["delivery_date"] == "2026/12/08"
    # 明確日期那一句沒有欄位關鍵字：不知道是哪一個，不替 AI 決定
    o = clean_one(order(customer="海風貿易", pickup_date="2026/12/04", delivery_date="2026/12/05"),
                  change_text(original, "【異動】改 12/8"))
    assert (o["pickup_date"], o["delivery_date"]) == ("2026/12/04", "2026/12/05")


def test_explicit_change_time_next_to_a_field_word_wins_over_the_ai_time():
    """異動寫了「交貨時間改 16:00」，小模型卻照抄原文的「下午 3 點前」：跟日期一樣，同一句裡有欄位關鍵字的時間以它為準。"""
    original = "銀河電子 叫車\n12/5 上午 10:00 取貨：桃園市龜山區文化一路 100 號\n交貨：新北市五股區五工路 50 號，下午 3 點前"
    ai = dict(customer="銀河電子", pickup_time="上午 10:00", delivery_time="下午 3 點前")
    o = clean_one(order(**ai), change_text(original, "【異動】交貨時間改 16:00"))
    assert (o["pickup_time"], o["delivery_time"]) == ("上午 10:00", "16:00")
    # 時段＋幾點、「前」也照抄；提貨也一樣；AI 沒讀出時間也填上
    o = clean_one(order(**ai), change_text(original, "【異動】交貨改下午 4 點前，提貨改 9:30"))
    assert (o["pickup_time"], o["delivery_time"]) == ("9:30", "下午 4 點前")
    o = clean_one(order(customer="銀河電子"), change_text(original, "【異動】16:00 交貨"))
    assert o["delivery_time"] == "16:00"
    # 那一句沒有欄位關鍵字：不知道是哪一個，不替 AI 決定
    o = clean_one(order(**ai), change_text(original, "【異動】改 16:00"))
    assert (o["pickup_time"], o["delivery_time"]) == ("上午 10:00", "下午 3 點前")
    # 好幾張原單（change_dates=False）：讀單這一步不蓋
    o = bot_ai.clean_orders({"orders": [order(**ai)]}, change_text(original, "【異動】交貨時間改 16:00"), "專車",
                            today=TODAY, change_dates=False)["orders"][0]
    assert o["delivery_time"] == "下午 3 點前"


# ---------- 【異動】的相對日期位移（AI 不會算日期，改用規則） ----------

def test_relative_date_shift_is_read_from_the_change_part():
    shift = bot_ai.relative_date_shift
    original = "明天 12/4 客戶：銀河電子 取貨：桃園市龜山區文化一路 100 號 9:00"

    def change(text):
        return change_text(original, text)

    # 關鍵字決定位移哪個日期；延後、往後、順延、延到後 = 加；提前、提早、往前 = 減
    assert shift(change("【異動】提貨延後一天"), TODAY) == [("pickup", 1)]
    assert shift(change("【異動】取貨日期往後 2 天"), TODAY) == [("pickup", 2)]
    assert shift(change("【異動】出車順延兩天"), TODAY) == [("pickup", 2)]
    assert shift(change("【異動】裝貨提前三日"), TODAY) == [("pickup", -3)]
    assert shift(change("【異動】交貨提早 1 天"), TODAY) == [("delivery", -1)]
    assert shift(change("【異動】送貨往前一天"), TODAY) == [("delivery", -1)]
    assert shift(change("【異動】到貨延後 2 天"), TODAY) == [("delivery", 2)]
    assert shift(change("【異動】配送延到後五天"), TODAY) == [("delivery", 5)]
    # 關鍵字後面可以接「時間」或「日期」，仍然只動那一個日期（不會被當成沒寫關鍵字而兩個都動）
    assert shift(change("【異動】提貨時間延後一天"), TODAY) == [("pickup", 1)]
    assert shift(change("【異動】交貨時間提前一天"), TODAY) == [("delivery", -1)]
    assert shift(change("【異動】出車日期延後 2 天"), TODAY) == [("pickup", 2)]
    # 沒有關鍵字：兩個日期都要動（交給呼叫端看單上有哪些日期）
    assert shift(change("【異動】延後一天"), TODAY) == [("both", 1)]
    # 一句話兩個位移
    assert shift(change("【異動】提貨延後一天，交貨延後兩天"), TODAY) == [("pickup", 1), ("delivery", 2)]
    # 沒有位移的字、或位移的不是「天」：不動
    assert shift(change("【異動】交貨時間改 15:00前"), TODAY) == []
    assert shift(change("【異動】提貨延後 30 分鐘"), TODAY) == []
    # 異動內容寫了明確的月/日：那個日期（和它同一句的關鍵字）以明確日期為準，不再套相對位移；沒有關鍵字的日期全部不套
    assert shift(change("【異動】改 12/8，延後一天"), TODAY) == []
    assert shift(change("【異動】提貨改 12/8，提貨延後一天"), TODAY) == []
    # 只看異動內容：原文裡的「延後一天」不算；不是異動工作（沒有標題）也不算
    assert shift(change_text("備註：取貨延後一天", "【異動】交貨時間改 15:00前"), TODAY) == []
    assert shift("【異動】提貨延後一天", TODAY) == []


def test_explicit_dates_keeps_every_slash_date_unless_asked_to_skip_cargo_quantities():
    # 預設（日期從原文取的規則用的）：斜線寫的月/日一律是日期，後面接什麼字都一樣
    for text in ("提貨 12/5 張經理收", "交貨 12/6 板橋倉", "提貨 12/5 件數 10", "貨量改 1/2 板"):
        assert len(bot_ai.explicit_dates(text, TODAY)) == 1, text
    # 小數點寫法後面接貨量單位、時間字的不是日期（原本就有的例外）
    assert bot_ai.explicit_dates("貨量 5.2 才，10.30前", TODAY) == []


def test_explicit_dates_can_skip_a_cargo_quantity_that_follows_the_slash_number():
    def dates(text):
        return [d for d, _, _ in bot_ai.explicit_dates(text, TODAY, skip_slash_quantity=True)]

    # 貨量單位緊跟著斜線數字（只隔空白）：「1/2 板」不是日期
    assert dates("貨量改 1/2 板") == [] and dates("貨量 3/4 噸") == [] and dates("貨量 1/2板") == []
    assert dates("貨量 1/2 箱") == [] and dates("貨量 1/2 件") == []
    # 「板橋」（地名）、「件數」、「張」（姓）不是貨量單位：照舊是日期
    assert dates("提貨 12/5 張經理收") == [date(2026, 12, 5)]
    assert dates("交貨 12/6 板橋倉") == [date(2026, 12, 6)]
    assert dates("提貨 12/5 件數 10") == [date(2026, 12, 5)]
    # 單位沒有緊跟著數字，或後面接的是時間字：還是日期
    assert dates("12/5 的板") == [date(2026, 12, 5)]
    assert dates("12/5前交貨") == [date(2026, 12, 5)] and dates("12/5 取貨") == [date(2026, 12, 5)]


def test_slash_cargo_text_does_not_move_the_date_from_text_rule():
    # 以前把「12/5 張經理收」這種日期丟掉，第一個日期就變成交貨日，AI 讀對的取貨日被悄悄改成 12/6
    text = "提貨 12/5 張經理收\n交貨 12/6 新竹"
    o = clean_one(order(pickup_date="2026/12/05", delivery_date="2026/12/06"), text)
    assert o["pickup_date"] == "2026/12/05" and o["delivery_date"] == "2026/12/06"
    text = "提貨 12/5 件數 10\n交貨 12/6 板橋倉"
    o = clean_one(order(pickup_date="2026/12/05", delivery_date="2026/12/06"), text)
    assert o["pickup_date"] == "2026/12/05" and o["delivery_date"] == "2026/12/06"


def test_keywordless_shift_needs_the_clause_to_end_after_the_days():
    shift = bot_ai.relative_date_shift

    def change(text):
        return change_text("明天 12/4 客戶：銀河電子 取貨：桃園市龜山區文化一路 100 號 9:00", text)

    # 全部延後（沒有關鍵字）：「N 天」後面只剩空白、了喔哦吧啦、!！~ 才算位移
    assert shift(change("【異動】延後一天"), TODAY) == [("both", 1)]
    assert shift(change("【異動】全部延後一天了"), TODAY) == [("both", 1)]
    assert shift(change("【異動】延後一天喔"), TODAY) == [("both", 1)]
    assert shift(change("【異動】延後兩天吧！"), TODAY) == [("both", 2)]
    assert shift(change("【異動】延後一天啦~"), TODAY) == [("both", 1)]
    assert shift(change("【異動】延後一天 ，其他不變"), TODAY) == [("both", 1)]
    # 後面還接了別的事：是「請提前一天通知」「提前一天出發」，不是日期位移
    assert shift(change("【異動】請提前一天通知司機"), TODAY) == []
    assert shift(change("【異動】提前一天出發"), TODAY) == []
    assert shift(change("【異動】請延後一天回覆"), TODAY) == []
    # 這一句的後面是別句：照舊
    assert shift(change("【異動】請提前一天，通知司機"), TODAY) == [("both", -1)]
    # 有關鍵字的句子照舊（不看後面）
    assert shift(change("【異動】提貨提前一天出發"), TODAY) == [("pickup", -1)]
    assert shift(change("【異動】交貨延後一天通知客戶"), TODAY) == [("delivery", 1)]


def test_shipping_word_and_a_keyword_right_after_the_days_are_shift_targets():
    """final review Minor 9：「延後一天出貨」以前完全不套（出貨不是關鍵字，動詞後面又接了字）。"""
    shift = bot_ai.relative_date_shift

    def change(text):
        return change_text("明天 12/4 客戶：銀河電子 取貨：桃園市龜山區文化一路 100 號 9:00", text)

    assert shift(change("【異動】出貨延後一天"), TODAY) == [("pickup", 1)]
    assert shift(change("【異動】延後一天出貨"), TODAY) == [("pickup", 1)]
    assert shift(change("【異動】提前兩天交貨"), TODAY) == [("delivery", -2)]
    assert shift(change("【異動】延後一天 到貨"), TODAY) == [("delivery", 1)]
    # 後面接的不是欄位關鍵字：照舊不算
    assert shift(change("【異動】請提前一天通知司機"), TODAY) == []
    # 有沒有位移的字（不管套不套得上），給呼叫端判斷要不要提醒核對
    assert bot_ai.has_shift_verb(change("【異動】請提前一天通知司機")) is True
    assert bot_ai.has_shift_verb(change("【異動】交貨時間改 15:00前")) is False
    assert bot_ai.has_shift_verb(change_text("備註：提貨延後一天", "【異動】交貨時間改 15:00前")) is False
    assert bot_ai.has_shift_verb("提貨延後一天") is False  # 不是異動工作


def test_relative_date_shift_finds_the_keyword_in_the_same_clause():
    shift = bot_ai.relative_date_shift

    def change(text):
        return change_text("明天 12/4 客戶：銀河電子 取貨：桃園市龜山區文化一路 100 號 9:00", text)

    # 關鍵字不一定緊貼在動詞前面：同一句（不跨 ，。；、 換行）、動詞前 8 個字內找
    assert shift(change("【異動】交貨日延後一天"), TODAY) == [("delivery", 1)]
    assert shift(change("【異動】交貨要延後一天"), TODAY) == [("delivery", 1)]
    assert shift(change("【異動】交貨再延後兩天"), TODAY) == [("delivery", 2)]
    assert shift(change("【異動】交貨的時間延後一天"), TODAY) == [("delivery", 1)]
    assert shift(change("【異動】提貨改延後一天"), TODAY) == [("pickup", 1)]
    # 8 個字是關鍵字起算：剛好在範圍內找得到，再多一個字就找不到（當作沒寫關鍵字）
    assert shift(change("【異動】交貨甲乙丙丁戊己延後一天"), TODAY) == [("delivery", 1)]
    assert shift(change("【異動】交貨甲乙丙丁戊己庚延後一天"), TODAY) == [("both", 1)]
    # 不跨標點、換行：關鍵字在上一句，這一句就沒有關鍵字
    for separator in ("，", ",", "。", "；", ";", "、", "\n"):
        assert shift(change(f"【異動】交貨{separator}延後一天"), TODAY) == [("both", 1)], repr(separator)
    # 一句裡有提貨也有交貨：取離動詞最近的
    assert shift(change("【異動】提貨交貨延後一天"), TODAY) == [("delivery", 1)]
    assert shift(change("【異動】交貨提貨延後一天"), TODAY) == [("pickup", 1)]
    # 中文數字到十，「延」單獨也是往後
    assert shift(change("【異動】提貨延後六天"), TODAY) == [("pickup", 6)]
    assert shift(change("【異動】提貨延後十天"), TODAY) == [("pickup", 10)]
    assert shift(change("【異動】交貨提前九日"), TODAY) == [("delivery", -9)]
    assert shift(change("【異動】提貨延一天"), TODAY) == [("pickup", 1)]
    assert shift(change("【異動】延兩天"), TODAY) == [("both", 2)]


def test_explicit_date_blocks_the_shift_only_for_the_field_it_belongs_to():
    shift = bot_ai.relative_date_shift

    def change(text):
        return change_text("明天 12/4 客戶：銀河電子 取貨：桃園市龜山區文化一路 100 號 9:00", text)

    # 同一句裡的關鍵字決定明確日期屬於哪一個：交貨改 12/8 → 交貨不位移，提貨照位移
    assert shift(change("【異動】提貨延後一天，交貨改 12/8"), TODAY) == [("pickup", 1)]
    assert shift(change("【異動】交貨改 12/8，提貨延後一天"), TODAY) == [("pickup", 1)]
    assert shift(change("【異動】提貨改 12/8，交貨延後一天"), TODAY) == [("delivery", 1)]
    # 日期在關鍵字前面也算（同一句裡離日期最近的關鍵字）
    assert shift(change("【異動】12/8 交貨，提貨延後一天"), TODAY) == [("pickup", 1)]
    # 沒寫關鍵字的位移，只避開被明確日期管住的那一個
    assert shift(change("【異動】提貨改 12/8，延後一天"), TODAY) == [("delivery", 1)]
    # 明確日期的那一句沒有關鍵字：所有位移都不套（同以前）
    assert shift(change("【異動】改 12/8，提貨延後一天"), TODAY) == []
    assert shift(change("【異動】提貨延後一天，改 12/8"), TODAY) == []
    # 「板橋」（地名）、「件數」、「張」（姓）後面的 12/6 是日期：照舊管住那個欄位
    assert shift(change("【異動】延後一天，交貨 12/6 板橋倉"), TODAY) == [("pickup", 1)]
    assert shift(change("【異動】延後一天，交貨 12/6 張經理收"), TODAY) == [("pickup", 1)]
    assert shift(change("【異動】延後一天，提貨 12/5 件數 10"), TODAY) == [("delivery", 1)]
    # 貨量的「1/2 板」不是日期（只在這裡判斷「有沒有寫明確日期」時排除）
    assert shift(change("【異動】貨量改 1/2 板，提貨延後一天"), TODAY) == [("pickup", 1)]
    assert shift(change("【異動】提貨延後一天 貨量 1/2 板"), TODAY) == [("pickup", 1)]
    assert shift(change("【異動】提貨延後一天，貨量改 1.5 箱"), TODAY) == [("pickup", 1)]
    # 但「12/5前」這種日期照舊是日期
    assert shift(change("【異動】提貨延後一天，交貨 12/5前"), TODAY) == [("pickup", 1)]
    assert shift(change("【異動】改 12/5前，提貨延後一天"), TODAY) == []


# ---------- 時間欄只收時間 ----------

def test_time_field_rejects_dates():
    text = "12/4 材積\n光華資訊 新竹市東區光復路 50 號 25 才"
    assert bot_ai.fix_time("12/4", text) == ""  # 日期出現在原文，但它不是時間
    assert bot_ai.fix_time("明天", "明天 9:00 提貨") == ""
    ai = {"orders": [order(customer="光華資訊", pickup_time="12/4", pickup_place="新竹市東區光復路 50 號")]}
    assert bot_ai.clean_orders(ai, text, "華碩")["orders"][0]["pickup_time"] == ""
    # 真的時間照舊保留
    assert bot_ai.fix_time("9:00", "提貨 9:00 桃園") == "9:00"
    assert bot_ai.fix_time("14:00前", "交貨 14:00前 新竹") == "14:00前"
    assert bot_ai.fix_time("上午", "盡量上午到貨") == "盡量上午到貨"
    # 「貨已在碼頭」是提示詞規定要抄進取貨時間的字，不是日期
    assert bot_ai.fix_time("貨已在碼頭", "貨已在碼頭\n配送 12/06 10:00") == "貨已在碼頭"


def test_time_field_keeps_wording_that_is_in_text():
    # 只擋「像日期」的值；「下班前」「盡快」這類不是時刻、但原文真的有寫的話，帶有意思，照舊保留
    assert bot_ai.fix_time("下班前", "交貨：12/05 下班前 新竹") == "下班前"
    assert bot_ai.fix_time("盡快", "提貨：盡快 桃園") == "盡快"
    assert bot_ai.fix_time("10點前", "交貨 10點前") == "10點前"
    # 原文沒寫的字還是 AI 編的
    assert bot_ai.fix_time("盡快", "提貨 12/05 桃園") == ""
    # 像日期的值：各種寫法、日子的字，都不是時間
    for value in ("12/4", "12／4", "12.4", "今天", "明天", "後天", "大後天", "週五", "星期三"):
        assert bot_ai.fix_time(value, f"提貨 {value} 桃園 10:00") == "", value
    # 用小數點、減號寫的真時間（10.30前、14-16 這種時段）不是日期，原文有寫就保留
    for value in ("10.30前", "9.30點", "14-16", "9-12", "14-16點"):
        assert bot_ai.fix_time(value, f"提貨 {value} 桃園") == value, value
    ai = {"orders": [order(customer="光華資訊", pickup_time="14-16", pickup_place="新竹市東區光復路 50 號")]}
    text = "12/4 提貨 14-16\n光華資訊 新竹市東區光復路 50 號 25 才"
    assert bot_ai.clean_orders(ai, text, "專車")["orders"][0]["pickup_time"] == "14-16"
    # 欄位標籤不是時間：小模型常把「提貨」「交貨」這個標題字抄進時間欄（它們在原文裡，所以不能只靠「原文有寫」）
    for value in ("提貨", "交貨", "取貨時間", "到貨：", "配送時間"):
        assert bot_ai.fix_time(value, f"{value} 12/05 桃園") == "", value
    # 日期後面接了時間：有時間部分，照舊（原文有寫就保留）
    assert bot_ai.fix_time("明天 9:00", "明天 9:00 提貨") == "明天 9:00"
    assert bot_ai.fix_time("12/4 9:00", "12/4 9:00 提貨") == "12/4 9:00"


# ---------- 地點與客戶名稱從原文取 ----------

PLACE_TEXT = "12/4 材積\n光華資訊 新竹市東區光復路 50 號 25 才\n宏遠電腦 台中市西屯區工業區一路 3 號 18 才"
CAR_TEXT = ("明天 12/4 客戶：星辰科技 取貨：桃園市龜山區文化一路 100 號 9:00 "
            "交貨：新竹科學園區力行路 8 號 14:00 貨量：12 件 約 300 公斤")


def test_place_restored_from_text():
    # AI 把「台中市」寫成「台北市」：換回原文的寫法（含原文的空白）
    ai = {"orders": [order(customer="宏遠電腦", pickup_place="台北市西屯區工業區一路 3 號")]}
    o = bot_ai.clean_orders(ai, PLACE_TEXT, "華碩")["orders"][0]
    assert o["pickup_place"] == "台中市西屯區工業區一路 3 號"
    assert o["missing"] == []
    # AI 把「龜山」寫成「龜」
    ai = {"orders": [order(customer="星辰科技", pickup_place="桃園市龜區文化一路 100 號",
                           delivery_place="新竹科學園區力行路 8 號")]}
    o = bot_ai.clean_orders(ai, CAR_TEXT, "專車")["orders"][0]
    assert o["pickup_place"] == "桃園市龜山區文化一路 100 號"
    assert o["delivery_place"] == "新竹科學園區力行路 8 號"  # 本來就在原文：不動
    # 比對函式本身：空白不影響比對，回傳原文的寫法
    assert bot_ai.closest_in_text("桃園市龜區文化一路100號", CAR_TEXT) == "桃園市龜山區文化一路 100 號"
    assert bot_ai.closest_in_text("桃園市龜區文化一路100號", "完全無關的內容") is None


def test_place_in_text_is_left_alone():
    # AI 去掉空白但內容跟原文一樣：不算改寫，保留 AI 的寫法
    ai = {"orders": [order(pickup_place="新竹市東區光復路50號", delivery_place="")]}
    o = bot_ai.clean_orders(ai, PLACE_TEXT, "華碩")["orders"][0]
    assert o["pickup_place"] == "新竹市東區光復路50號" and o["delivery_place"] == "" and o["missing"] == []


def test_place_unmatched_is_flagged():
    # 原文裡找不到夠像的地點（AI 編的）：保留 AI 的值，並在 missing 標示請人核對
    ai = {"orders": [order(pickup_place="高雄市鳳山區某某路 9 號", delivery_place="屏東縣潮州鎮虛構街 7 號",
                           missing=["交貨日期"])]}
    o = bot_ai.clean_orders(ai, CAR_TEXT, "專車")["orders"][0]
    assert o["pickup_place"] == "高雄市鳳山區某某路 9 號"
    assert o["delivery_place"] == "屏東縣潮州鎮虛構街 7 號"
    assert o["missing"] == ["交貨日期", "取貨地點請核對", "交貨地點請核對"]


def test_match_never_cuts_a_word_in_the_middle():
    # AI 把「台北市」寫成「新北市」：第一個字錯。以前較短的「北市汐止區…」分數更高，會丟掉縣市
    text = "客戶：測試光電\n取貨：台北市汐止區大同路二段 10 號"
    ai = {"orders": [order(customer="測試光學", pickup_place="新北市汐止區大同路二段 10 號")]}
    o = bot_ai.clean_orders(ai, text, "專車")["orders"][0]
    assert o["pickup_place"] == "台北市汐止區大同路二段 10 號"
    assert o["customer"] == "測試光電"  # 「測試光學」不會變成被切掉一半的「測試光」
    assert o["missing"] == []
    # 切點要在標點、空白、欄位標籤旁邊：沒有分隔的「取貨台北市…」也找得到完整的地點
    assert bot_ai.closest_in_text("新北市汐止區大同路二段10號", "取貨台北市汐止區大同路二段10號") == "台北市汐止區大同路二段10號"


def test_match_never_ends_right_after_zhi_in_an_address():
    """final review Minor 10：「3 號之1」不能被切成「3 號之」（台灣地址常見的「之 N」，司機會拿到少一截的地址）。"""
    text = "客戶：測試光電\n取貨：桃園市龜山區文化一路3號之1\n交貨：新竹市測試路8號"
    assert bot_ai.closest_in_text("桃園市龜山區文化一路3號之一", text) == "桃園市龜山區文化一路3號之1"
    # 長度差太多、整段找不到：寧可標「請核對」，也不要回少一截的「3號之」
    assert bot_ai.closest_in_text("龜山區文化一路3號之一", text) is None
    ai = {"orders": [order(customer="測試光電", pickup_place="龜山區文化一路3號之一")]}
    o = bot_ai.clean_orders(ai, text, "專車")["orders"][0]
    assert o["pickup_place"] == "龜山區文化一路3號之一" and "取貨地點" + bot_ai.CHECK_SUFFIX in o["missing"]
    spaced = "取貨：桃園市龜山區文化一路 3 號之 1，張先生"
    assert bot_ai.closest_in_text("桃園市龜山區文化一路3號之一", spaced) == "桃園市龜山區文化一路 3 號之 1"
    assert bot_ai._cut_ok("3號之1", 3, start=False) is False
    assert bot_ai._cut_ok("3號之", 3, start=False) is True  # 行尾照舊可以


def test_match_tie_between_different_places_is_flagged_not_guessed():
    # 兩個地點一樣像（差在「一路」「二路」），AI 寫「三路」：猜不出是哪個，保留 AI 的值並請人核對
    text = "12/5 取貨：桃園市工業區一路 3 號\n12/6 取貨：桃園市工業區二路 3 號"
    ai = {"orders": [order(pickup_place="桃園市工業區三路3號")]}
    o = bot_ai.clean_orders(ai, text, "專車")["orders"][0]
    assert o["pickup_place"] == "桃園市工業區三路3號" and o["missing"] == ["取貨地點請核對"]
    assert bot_ai.closest_in_text("桃園市工業區三路3號", text) is None
    # 分數有明顯差距（差 0.05 以上）就取最像的那個
    assert bot_ai.closest_in_text("桃園市工業區二路3號", text) == "桃園市工業區二路 3 號"
    # 同樣的地點寫了兩次（兩趟同一個取貨地點）不算猜：內容一樣，取哪個都一樣
    text = "12/5 取貨：蘆竹區範例路100號 交貨：竹北市虛構路8號\n12/6 取貨：蘆竹區範例路100號 交貨：竹南鎮樣板街7號"
    assert bot_ai.closest_in_text("蘆竹區範例街100號", text) == "蘆竹區範例路100號"


def test_match_in_change_job_compares_original_and_change_part():
    original = "客戶：測試光電 提貨：桃園市文化一路 3 號"
    # 原文的 3 號和異動的 5 號對 AI 的「4 號」一樣像：真的平手，分不出（None），不偏向哪一邊
    text = original + bot_ai.CHANGE_HEADER + "【異動】提貨改到 桃園市文化一路 5 號"
    assert bot_ai.closest_in_text("桃園市文化一路4號", text) is None
    # 有一邊明顯比較像（差 0.05 以上）就取那一邊：AI 寫「5 號」→ 異動的；寫「3 號」→ 原文的
    assert bot_ai.closest_in_text("桃園市文化一路5號", text) == "桃園市文化一路 5 號"
    assert bot_ai.closest_in_text("桃園市文化一路3號", text) == "桃園市文化一路 3 號"
    # 異動內容裡沒有夠像的，只有原文有
    text = original + bot_ai.CHANGE_HEADER + "【異動】交貨時間改 15:00前"
    assert bot_ai.closest_in_text("桃園市文化一路4號", text) == "桃園市文化一路 3 號"
    # 異動內容裡有夠像的、但分不出是哪個：算分不出（None）
    text = original + bot_ai.CHANGE_HEADER + "【異動】提貨 桃園市文化一路 5 號 或 桃園市文化二路 5 號"
    assert bot_ai.closest_in_text("桃園市文化三路4號", text) is None
    # 異動內容把同一個地點又寫了一次：內容一樣不算兩個地點，取得到
    text = original + bot_ai.CHANGE_HEADER + "【異動】提貨維持 桃園市文化一路 3 號，時間改 15:00前"
    assert bot_ai.closest_in_text("桃園市文化一路 3 號", text) == "桃園市文化一路 3 號"


def test_change_to_one_field_never_overwrites_an_unchanged_place_with_the_new_address():
    # 原文的取貨地點沒變；異動只改交貨地點（新地址和取貨地點只差一個數字）。
    # AI 把沒變的取貨地點讀得有點不對：要找回原文的 100 號，不能被異動的新地址 200 號換掉
    original = "客戶：星辰科技\n取貨：桃園市龜山區文化一路 100 號\n交貨：新竹市東區光復路 8 號"
    text = original + bot_ai.CHANGE_HEADER + "【異動】交貨改到 桃園市龜山區文化一路 200 號"
    assert bot_ai.closest_in_text("桃園市龜區文化一路100號", text) == "桃園市龜山區文化一路 100 號"
    ai = {"orders": [order(customer="星辰科技", pickup_place="桃園市龜區文化一路100號",
                           delivery_place="桃園市龜山區文化一路200號")]}
    o = bot_ai.clean_orders(ai, text, "專車")["orders"][0]
    assert o["pickup_place"] == "桃園市龜山區文化一路 100 號"
    assert o["delivery_place"] == "桃園市龜山區文化一路200號"  # 本來就在原文（異動內容）裡：不動
    assert o["missing"] == []
    # 兩邊真的一樣像、分不出（300 號對 100 號、200 號一樣像）：保留 AI 的值並請人核對，絕不是悄悄換成另一個地址
    ai = {"orders": [order(customer="星辰科技", pickup_place="桃園市龜山區文化一路300號")]}
    o = bot_ai.clean_orders(ai, text, "專車")["orders"][0]
    assert o["pickup_place"] == "桃園市龜山區文化一路300號" and o["missing"] == ["取貨地點請核對"]


def test_customer_restored_from_text():
    text = "客戶：星辰光電科技股份有限公司\n提貨：12/05 09:00 桃園市龜山區文化一路 100 號"
    ai = {"orders": [order(customer="星辰先電科技股份有限公司")]}  # 「光」寫成「先」
    assert bot_ai.clean_orders(ai, text, "專車")["orders"][0]["customer"] == "星辰光電科技股份有限公司"
    # 原文沒有像樣的客戶名稱：保留 AI 的值，標示請核對
    ai = {"orders": [order(customer="完全不同的公司名")]}
    o = bot_ai.clean_orders(ai, text, "專車")["orders"][0]
    assert o["customer"] == "完全不同的公司名" and o["missing"] == ["客戶名稱請核對"]


def test_customer_typo_still_expands_to_first_line():
    # 先從原文修正客戶名稱，再套「第一行底線分段」的展開
    text = "KWE_範例貿易_北市\n提貨 12/05 10:00"
    o = bot_ai.clean_orders({"orders": [order(customer="KWE_範列貿易")]}, text, "專車")["orders"][0]
    assert o["customer"] == "KWE_範例貿易_北市" and o["missing"] == []


# ---------- ORDER_WORDS ----------

def test_order_words_matches_order_messages_only():
    assert bot_ai.ORDER_WORDS.search("提貨：12/05 範例路")
    assert bot_ai.ORDER_WORDS.search("共 2 板 800kg")  # 忽略大小寫
    assert bot_ai.ORDER_WORDS.search("今日臨時趟")
    assert not bot_ai.ORDER_WORDS.search("好的，收到，謝謝")


# ---------- split_blocks ----------

def test_split_blocks_ignores_mid_line_at():
    blocks = bot_ai.split_blocks("@甲 10:00 測試A\n盤貨給 @乙\n@丙 測試B")
    assert [b["driver"] for b in blocks] == ["甲", "丙"]
    assert blocks[0]["lines"] == ["@甲 10:00 測試A", "盤貨給 @乙"]
    assert blocks[1]["lines"] == ["@丙 測試B"]


def test_split_blocks_without_at_gives_nothing():
    assert bot_ai.split_blocks("今天沒有人被指派") == []


# ---------- candidates ----------

def test_candidates_unique_three_char_name_is_sure():
    a = open_order("A1", "測試依路", **{"from": "桃園市蘆竹區範例路100號"})
    b = open_order("B1", "範例貿易", **{"from": "新北市新莊區虛構街5號"})
    cands, sure = bot_ai.candidates("@甲 10:00 測試依路", [a, b])
    assert [o["id"] for o in cands] == ["A1"]
    assert sure == {"A1"}


def test_candidates_shared_name_is_not_sure():
    a = open_order("A1", "範例貿易_新竹")
    b = open_order("B1", "範例貿易_台中")
    cands, sure = bot_ai.candidates("@甲 範例貿易", [a, b])
    assert {o["id"] for o in cands} == {"A1", "B1"}
    assert sure == set()


def test_candidates_time_alone_is_not_a_hit():
    a = open_order("A1", "測試依路", time="10:00")
    cands, sure = bot_ai.candidates("@甲 10:00 完全無關的內容", [a])
    assert cands == [] and sure == set()


def test_candidates_wrong_region_is_excluded():
    a = open_order("A1", "KWE_範例貿易_北市")
    cands, _ = bot_ai.candidates("@甲 範例貿易彰化 10:00", [a])
    assert cands == []


# ---------- match_dispatch ----------

def test_match_dispatch_only_accepts_candidate_ids(monkeypatch):
    calls = fake_ai(monkeypatch, [{"order_ids": ["999", "B1"]}])
    orders = [open_order("A1", "範例貿易_新竹"), open_order("B1", "範例貿易_台中"), open_order("C1", "完全無關")]
    result = bot_ai.match_dispatch("@甲 範例貿易", orders)
    assert result == {"matches": [{"order_id": "B1", "drivers": ["甲"]}], "unmatched": []}
    system, user, schema = calls[0]
    assert system == bot_ai.BLOCK_PROMPT and schema == bot_ai.BLOCK_SCHEMA
    # 送給 AI 的只有候選單（C1 沒對上，不會出現），欄位是 id、date、time、customer、from、to、qty
    shown = [json.loads(line) for line in user.split("【候選訂單】\n", 1)[1].splitlines()]
    assert {o["id"] for o in shown} == {"A1", "B1"}
    assert list(shown[0]) == ["id", "date", "time", "customer", "from", "to", "qty"]


def test_match_dispatch_sure_match_skips_ai(monkeypatch):
    calls = fake_ai(monkeypatch, [])  # 一旦呼叫 AI 就會 AssertionError
    result = bot_ai.match_dispatch("@甲 測試依路 10:00", [open_order("A1", "測試依路"), open_order("B1", "範例貿易")])
    assert result == {"matches": [{"order_id": "A1", "drivers": ["甲"]}], "unmatched": []}
    assert calls == []


def test_match_dispatch_collects_drivers_in_a_list(monkeypatch):
    fake_ai(monkeypatch, [])
    text = "@甲 測試依路\n@乙 測試依路\n@甲 測試依路 再一趟"
    result = bot_ai.match_dispatch(text, [open_order("A1", "測試依路")])
    assert result["matches"] == [{"order_id": "A1", "drivers": ["甲", "乙"]}]  # 重複的司機只留一次


def test_match_dispatch_reports_unmatched_block_first_line(monkeypatch):
    fake_ai(monkeypatch, [])
    result = bot_ai.match_dispatch("@甲 查無此單\n補充說明\n@乙 測試依路", [open_order("A1", "測試依路")])
    assert result == {"matches": [{"order_id": "A1", "drivers": ["乙"]}], "unmatched": ["@甲 查無此單"]}


def test_match_dispatch_without_at_uses_whole_text(monkeypatch):
    fake_ai(monkeypatch, [])
    result = bot_ai.match_dispatch("測試依路 已安排", [open_order("A1", "測試依路")])
    assert result == {"matches": [{"order_id": "A1", "drivers": []}], "unmatched": []}


@pytest.mark.parametrize("text", ["", "   ", "\n\n  \n", "\u3000\n"])
def test_match_dispatch_blank_text_returns_empty_without_ai(monkeypatch, text):
    calls = fake_ai(monkeypatch, [])
    assert bot_ai.match_dispatch(text, [open_order("A1", "測試依路")]) == {"matches": [], "unmatched": []}
    assert calls == []


def test_match_dispatch_rejects_malformed_ai_ids(monkeypatch):
    fake_ai(monkeypatch, [{"order_ids": "A1"}])
    with pytest.raises(ai_draft.AiBadOutput):
        bot_ai.match_dispatch("@甲 範例貿易", [open_order("A1", "範例貿易_新竹"), open_order("B1", "範例貿易_台中")])


def test_match_dispatch_propagates_unavailable(monkeypatch):
    fake_ai(monkeypatch, [ai_draft.AiUnavailable("連不上")])
    with pytest.raises(ai_draft.AiUnavailable):
        bot_ai.match_dispatch("@甲 範例貿易", [open_order("A1", "範例貿易_新竹"), open_order("B1", "範例貿易_台中")])


# ---------- read_orders ----------

def test_read_orders_replaces_today(monkeypatch):
    calls = fake_ai(monkeypatch, [{"orders": []}])
    result = bot_ai.read_orders("好的收到", "專車", date(2026, 12, 3))
    assert result == {"orders": []}
    system, user, schema = calls[0]
    assert "今天是 2026/12/03" in system and "{TODAY}" not in system
    assert user == "【群組】專車\n【訊息】\n好的收到"
    assert schema == bot_ai.ORDER_SCHEMA


def test_read_orders_cleans_result(monkeypatch):
    fake_ai(monkeypatch, [{"orders": [order(customer="測試依路", urgent=True, pickup_time="09:00")]}])
    o = bot_ai.read_orders("客戶：測試依路\n提貨：下午到", "專車", date(2026, 12, 3))["orders"][0]
    assert o["urgent"] is False and o["pickup_time"] == ""  # 原文沒有「急」、沒有 09:00


def test_read_orders_rejects_incomplete_order(monkeypatch):
    fake_ai(monkeypatch, [{"orders": [{"customer": "測試依路"}]}])
    with pytest.raises(ai_draft.AiBadOutput):
        bot_ai.read_orders("客戶：測試依路", "專車", date(2026, 12, 3))
    fake_ai(monkeypatch, [{"result": []}])
    with pytest.raises(ai_draft.AiBadOutput):
        bot_ai.read_orders("客戶：測試依路", "專車", date(2026, 12, 3))


def test_read_orders_propagates_unavailable(monkeypatch):
    fake_ai(monkeypatch, [ai_draft.AiUnavailable("連不上")])
    with pytest.raises(ai_draft.AiUnavailable):
        bot_ai.read_orders("客戶：測試依路", "專車", date(2026, 12, 3))


# ---------- ai_draft.chat_json（假的 HTTP 伺服器） ----------

REAL_CLIENT = httpx.Client  # 在任何測試換掉 httpx.Client 之前先留住真的


def mock_server(monkeypatch, handler) -> None:
    """讓 ai_draft 裡的 httpx.Client 走假的傳輸層（handler 收 Request、回 Response 或丟 httpx 例外）。"""
    monkeypatch.setattr(httpx, "Client", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))


def completion(content, finish_reason: str = "stop") -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]})


def test_chat_json_request_shape_with_schema(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return completion('{"orders": []}')

    mock_server(monkeypatch, handler)
    monkeypatch.setenv("BONSAI_API_URL", "http://127.0.0.1:9999/")
    assert ai_draft.chat_json("系統", "使用者", bot_ai.ORDER_SCHEMA) == {"orders": []}
    body = seen["body"]
    assert seen["url"] == "http://127.0.0.1:9999/v1/chat/completions"
    assert body["temperature"] == 0
    assert body["chat_template_kwargs"] == {"enable_thinking": False}  # 思考模式一定要關，否則 content 是空的
    assert body["response_format"] == {
        "type": "json_schema", "json_schema": {"name": "result", "schema": bot_ai.ORDER_SCHEMA}}
    assert body["messages"] == [{"role": "system", "content": "系統"}, {"role": "user", "content": "使用者"}]


def test_chat_json_without_schema_uses_json_object(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return completion('{"ok": true}')

    mock_server(monkeypatch, handler)
    assert ai_draft.chat_json("系統", "使用者") == {"ok": True}
    assert seen["body"]["response_format"] == {"type": "json_object"}
    assert seen["body"]["chat_template_kwargs"] == {"enable_thinking": False}


def test_chat_json_max_tokens_default_and_env_override(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["max_tokens"])
        return completion('{"ok": true}')

    mock_server(monkeypatch, handler)
    monkeypatch.delenv("BONSAI_MAX_TOKENS", raising=False)
    ai_draft.chat_json("s", "u", {})
    monkeypatch.setenv("BONSAI_MAX_TOKENS", "1500")
    ai_draft.chat_json("s", "u", {})
    for bad in ("", "abc", "0", "-5"):  # 設錯就退回預設值，不要讓請求壞掉
        monkeypatch.setenv("BONSAI_MAX_TOKENS", bad)
        ai_draft.chat_json("s", "u", {})
    assert seen == [4096, 1500, 4096, 4096, 4096, 4096]


def test_chat_json_connection_refused_is_unavailable(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    mock_server(monkeypatch, handler)
    with pytest.raises(ai_draft.AiUnavailable):
        ai_draft.chat_json("s", "u", {})


def test_chat_json_timeout_is_unavailable(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    mock_server(monkeypatch, handler)
    with pytest.raises(ai_draft.AiUnavailable):
        ai_draft.chat_json("s", "u", {})


@pytest.mark.parametrize("status", [500, 503])
def test_chat_json_server_error_is_unavailable(monkeypatch, status):
    mock_server(monkeypatch, lambda request: httpx.Response(status, json={"error": {"message": "Loading model"}}))
    with pytest.raises(ai_draft.AiUnavailable):
        ai_draft.chat_json("s", "u", {})


@pytest.mark.parametrize("content", ["", "   ", None, "不是 JSON", "[1, 2]", '{"orders": [}'])
def test_chat_json_bad_content_is_bad_output(monkeypatch, content):
    mock_server(monkeypatch, lambda request: completion(content))
    with pytest.raises(ai_draft.AiBadOutput):
        ai_draft.chat_json("s", "u", {})


def test_chat_json_truncated_output_is_bad_output(monkeypatch):
    mock_server(monkeypatch, lambda request: completion('{"orders": []}', finish_reason="length"))
    with pytest.raises(ai_draft.AiBadOutput):
        ai_draft.chat_json("s", "u", {})


def test_chat_json_client_error_or_odd_envelope_is_bad_output(monkeypatch):
    mock_server(monkeypatch, lambda request: httpx.Response(400, json={"error": {"message": "too long"}}))
    with pytest.raises(ai_draft.AiBadOutput):
        ai_draft.chat_json("s", "u", {})
    mock_server(monkeypatch, lambda request: httpx.Response(200, json={"choices": []}))
    with pytest.raises(ai_draft.AiBadOutput):
        ai_draft.chat_json("s", "u", {})
    mock_server(monkeypatch, lambda request: httpx.Response(200, content=b"<html>proxy</html>"))
    with pytest.raises(ai_draft.AiBadOutput):
        ai_draft.chat_json("s", "u", {})


def test_ai_errors_are_distinct():
    assert not issubclass(ai_draft.AiUnavailable, ai_draft.AiBadOutput)
    assert not issubclass(ai_draft.AiBadOutput, ai_draft.AiUnavailable)
