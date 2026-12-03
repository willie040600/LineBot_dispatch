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
