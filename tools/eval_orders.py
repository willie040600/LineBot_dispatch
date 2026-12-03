"""讀單準確度評估：把 tests/fixtures/order_messages.json 的每一則虛構叫車訊息丟給「已啟動」的 Bonsai，
經 bot_ai.read_orders（含 clean_orders 修正）讀出來，和標準答案逐欄比對。

用法（先另開視窗執行 start_bonsai.bat，或用 app.ai_draft.start_local_bonsai()）：
    .venv\\Scripts\\python tools\\eval_orders.py
    .venv\\Scripts\\python tools\\eval_orders.py --verbose            列出每個答錯的欄位
    .venv\\Scripts\\python tools\\eval_orders.py --only 固定格式      只跑名稱含這段字的訊息
    .venv\\Scripts\\python tools\\eval_orders.py --url http://127.0.0.1:8088

印出各欄位正確率、筆數正確率、整則完全正確的比例和總耗時。
本腳本只讀取 fixture 與呼叫本機 AI：不啟動或關閉伺服器、不碰資料庫、不送 LINE。
AI 連不上結束碼 2；其他情況（不管準確度多少）結束碼 0。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FIXTURES = ROOT / "tests" / "fixtures" / "order_messages.json"
sys.path.insert(0, str(ROOT))

from app import ai_draft, bot_ai  # noqa: E402（要先把專案根目錄放進 sys.path）

# 逐欄比對的欄位；missing 是名單，用集合比對（順序不重要）
COMPARED = ["customer", "pickup_date", "pickup_time", "pickup_place", "delivery_date",
            "delivery_time", "delivery_place", "quantity", "notes", "urgent", "missing"]


def norm(value: Any) -> Any:
    """比對前的正規化：字串去掉所有空白（半形、全形），missing 轉成集合。"""
    if isinstance(value, str):
        return re.sub(r"[\s　]+", "", value)
    if isinstance(value, list):
        return {norm(v) for v in value}
    return value


def mismatches(expected: list[dict], actual: list[dict]) -> tuple[list[tuple[int, str, Any, Any]], int]:
    """依順序一筆對一筆比欄位。回傳 (答錯清單 [(第幾筆, 欄位, 答案, AI 的值)], 比對的欄位總數)。

    AI 少回的筆，該筆所有欄位算錯；AI 多回的筆不在這裡算（由筆數正確率反映）。
    """
    wrong: list[tuple[int, str, Any, Any]] = []
    total = 0
    for i, exp in enumerate(expected):
        act = actual[i] if i < len(actual) else None
        for field in COMPARED:
            total += 1
            got = act.get(field) if act is not None else None
            if act is None or norm(got) != norm(exp.get(field)):
                wrong.append((i, field, exp.get(field), got))
    return wrong, total


def show(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="用真的 Bonsai 評估讀單準確度（不寫資料庫）")
    parser.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURES)
    parser.add_argument("--url", help="Bonsai 網址，預設讀 BONSAI_API_URL 或 http://127.0.0.1:8088")
    parser.add_argument("--only", help="只跑訊息名稱含這段字的")
    parser.add_argument("--verbose", action="store_true", help="列出每個答錯的欄位")
    args = parser.parse_args()
    if args.url:
        os.environ["BONSAI_API_URL"] = args.url  # ai_draft 每次呼叫才讀這個環境變數

    health = ai_draft.bonsai_health()
    if not health["online"]:
        print(f"連不上 Bonsai（{health['url']}）：{health['detail']}")
        print("請先執行 start_bonsai.bat 並等到出現 listening on。")
        return 2

    cases = json.loads(args.fixtures.read_text(encoding="utf-8"))
    if args.only:
        cases = [c for c in cases if args.only in c["name"]]
    if not cases:
        print("沒有符合的訊息")
        return 0

    field_ok = {f: 0 for f in COMPARED}
    field_total = {f: 0 for f in COMPARED}
    count_ok = perfect = errors = 0
    details: list[str] = []
    started = time.perf_counter()
    print(f"Bonsai {health['url']}，共 {len(cases)} 則訊息\n")
    for case in cases:
        y, m, d = (int(x) for x in case["today"].split("/"))
        t0 = time.perf_counter()
        try:
            result = bot_ai.read_orders(case["text"], case["role"], date(y, m, d))
        except (ai_draft.AiUnavailable, ai_draft.AiBadOutput) as exc:
            errors += 1
            elapsed = time.perf_counter() - t0
            print(f"  [錯誤] {case['name']}（{elapsed:.1f} 秒）{exc.__class__.__name__}：{exc}")
            # 出錯的這則：標準答案的每個欄位都算錯
            for exp in case["expected"]:
                for f in COMPARED:
                    field_total[f] += 1
            continue
        elapsed = time.perf_counter() - t0
        actual = result["orders"]
        wrong, _ = mismatches(case["expected"], actual)
        wrong_fields = {(i, f) for i, f, _, _ in wrong}
        for i, _exp in enumerate(case["expected"]):
            for f in COMPARED:
                field_total[f] += 1
                if (i, f) not in wrong_fields:
                    field_ok[f] += 1
        same_count = len(actual) == len(case["expected"])
        count_ok += same_count
        is_perfect = same_count and not wrong
        perfect += is_perfect
        print(f"  [{'全對' if is_perfect else '有誤'}] {case['name']}（{elapsed:.1f} 秒）"
              f"答案 {len(case['expected'])} 筆，AI {len(actual)} 筆")
        for i, f, exp_v, got_v in wrong:
            details.append(f"    {case['name']} 第 {i + 1} 筆 {f}：答案 {show(exp_v)}，AI {show(got_v)}")
        if not same_count and not case["expected"]:
            details.append(f"    {case['name']}：不是叫車卻讀出 {len(actual)} 筆 {show([o.get('customer') for o in actual])}")
    total_seconds = time.perf_counter() - started

    if args.verbose and details:
        print("\n答錯的欄位：")
        print("\n".join(details))

    print("\n各欄位正確率（只算標準答案有的那些筆）：")
    for f in COMPARED:
        if field_total[f]:
            print(f"  {f:<16}{field_ok[f]:>3}/{field_total[f]:<3} {field_ok[f] / field_total[f]:>6.1%}")
    total_ok, total_all = sum(field_ok.values()), sum(field_total.values())
    if total_all:
        print(f"  {'全部欄位':<14}{total_ok:>3}/{total_all:<3} {total_ok / total_all:>6.1%}")
    n = len(cases)
    print(f"\n筆數正確（該回幾筆就回幾筆，閒聊要回 0 筆）：{count_ok}/{n}")
    print(f"整則完全正確：{perfect}/{n}")
    print(f"AI 錯誤（連不上或輸出壞掉）：{errors}/{n}")
    print(f"總耗時 {total_seconds:.1f} 秒，平均每則 {total_seconds / n:.1f} 秒")
    return 0


if __name__ == "__main__":
    sys.exit(main())
