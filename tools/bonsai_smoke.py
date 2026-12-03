"""Bonsai 27B 冒煙測試：對「已啟動」的本機 llama-server 送一則虛構叫車文字和一張虛構叫車單圖片。

用法（先另開視窗執行 start_bonsai.bat）：
    .venv\\Scripts\\python tools\\bonsai_smoke.py
    .venv\\Scripts\\python tools\\bonsai_smoke.py --url http://127.0.0.1:8088 --image 某張.png

印出：每種 response_format 能不能用、回傳能不能解析成 JSON、耗時、顯示記憶體用量。
本腳本不會啟動或關閉伺服器。位址預設讀環境變數 BONSAI_API_URL（和看板一致）。
每個案例都要至少讀出一筆有客戶名稱的訂單才算通過；全部通過結束碼為 0，否則為 1。
"""
from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_IMAGE = ROOT / "tests" / "fixtures" / "bonsai_order_sample.png"

# 內容同機器人 worker.py 的 ORDER_SCHEMA（FIELDS + urgent + missing）。
FIELDS = ["customer", "pickup_date", "pickup_time", "pickup_place", "delivery_date",
          "delivery_time", "delivery_place", "quantity", "notes"]
ORDER_ITEM = {"type": "object",
              "properties": {**{f: {"type": "string"} for f in FIELDS},
                             "urgent": {"type": "boolean"},
                             "missing": {"type": "array", "items": {"type": "string"}}},
              "required": FIELDS + ["urgent", "missing"]}
ORDER_SCHEMA = {"type": "object", "properties": {"orders": {"type": "array", "items": ORDER_ITEM}},
                "required": ["orders"]}

SYSTEM_PROMPT = (
    "你是物流公司的叫車訊息整理助理。把使用者提供的文字或圖片整理成 JSON，只輸出 JSON。"
    "日期一律寫成 YYYY/MM/DD；客戶、地點照原文抄；貨量照原文抄；不知道的欄位留空字串，不要猜；"
    "原文沒寫「急」就把 urgent 設為 false；缺取貨日期、取貨地點、交貨地點任一項，把缺的欄位名寫進 missing。"
)

# 虛構叫車文字（不是真實客戶）。
SAMPLE_TEXT = (
    "範例貿易股份有限公司\n"
    "取貨：2026/12/05 09:00 桃園市蘆竹區範例路100號\n"
    "交貨：2026/12/05 14:00 新竹縣竹北市虛構路8號\n"
    "貨量：3板 / 1200 KG\n"
    "需磅空車重及載貨重"
)

# 依序嘗試；第一個能解析成 JSON 的就是這台機器可用的寫法。
RESPONSE_FORMATS: list[tuple[str, dict[str, Any]]] = [
    ("json_schema", {"type": "json_schema", "json_schema": {"name": "orders", "schema": ORDER_SCHEMA}}),
    ("json_object+schema", {"type": "json_object", "schema": ORDER_SCHEMA}),
]


def vram_mib() -> tuple[int, int] | None:
    """用 nvidia-smi 讀整張顯卡目前使用 / 總共的 MiB；讀不到回傳 None。"""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.run(
            [exe, "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout.strip().splitlines()[0]
        used, total = (int(x.strip()) for x in out.split(","))
        return used, total
    except Exception:
        return None


def vram_text() -> str:
    v = vram_mib()
    return f"{v[0]} / {v[1]} MiB" if v else "（讀不到 nvidia-smi）"


def has_named_order(orders: list[Any]) -> bool:
    """至少有一筆訂單的 customer 不是空的。空 orders 或欄位全空的 JSON 形狀雖然對，但等於什麼都沒讀到，不算通過。"""
    return any(isinstance(o, dict) and str(o.get("customer") or "").strip() for o in orders)


def image_part(path: Path) -> dict[str, Any]:
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}


def try_format(client: httpx.Client, base: str, label: str, response_format: dict[str, Any],
               user_content: Any, no_think: bool = False) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "bonsai-27b",
        "temperature": 0,
        "max_tokens": 768,
        "cache_prompt": False,  # 不重用上一次的 prompt 快取，量到的才是每次都是新訊息的真實耗時
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        "response_format": response_format,
    }
    if no_think:
        # 伺服器沒帶 --reasoning off 時，改成每次請求關閉思考
        # （不然 768 個 token 全被思考吃光，content 會是空的）
        body["chat_template_kwargs"] = {"enable_thinking": False}
    result: dict[str, Any] = {"format": label, "ok": False, "seconds": 0.0}
    started = time.perf_counter()
    try:
        resp = client.post(f"{base}/v1/chat/completions", json=body)
        result["seconds"] = time.perf_counter() - started
        result["http"] = resp.status_code
        if resp.status_code != 200:
            result["error"] = resp.text[:300]
            return result
        payload = resp.json()
        content = payload["choices"][0]["message"]["content"]
        result["content"] = content
        result["timings"] = payload.get("timings") or {}
        result["usage"] = payload.get("usage") or {}
        parsed = json.loads(content)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("orders"), list):
            result["error"] = "JSON 可解析，但不是 {\"orders\": [...]} 的形狀"
            return result
        if not has_named_order(parsed["orders"]):
            result["error"] = "JSON 形狀對，但沒有任何一筆訂單有客戶名稱（orders 是空的，或 customer 都是空字串）"
            return result
        result["parsed"] = parsed
        result["ok"] = True
    except json.JSONDecodeError as exc:
        result["seconds"] = time.perf_counter() - started
        result["error"] = f"回傳不是合法 JSON：{exc}"
    except Exception as exc:  # 連線中斷、逾時等
        result["seconds"] = time.perf_counter() - started
        result["error"] = f"{exc.__class__.__name__}: {exc}"
    return result


def run_case(client: httpx.Client, base: str, name: str, user_content: Any,
             no_think: bool = False, all_formats: bool = False) -> dict[str, Any]:
    print(f"\n=== {name} ===")
    first_ok: dict[str, Any] | None = None
    for label, fmt in RESPONSE_FORMATS:
        r = try_format(client, base, label, fmt, user_content, no_think)
        status = "可用" if r["ok"] else "失敗"
        print(f"- response_format={label}: {status}，耗時 {r['seconds']:.2f} 秒"
              + (f"，HTTP {r['http']}" if "http" in r else ""))
        t = r.get("timings") or {}
        if t:
            print(f"    prompt {t.get('prompt_n', '?')} tokens / {t.get('prompt_ms', 0):.0f} ms；"
                  f"生成 {t.get('predicted_n', '?')} tokens / {t.get('predicted_ms', 0):.0f} ms"
                  f"（{t.get('predicted_per_second', 0):.1f} tok/s）")
        if r.get("error"):
            print(f"    錯誤：{r['error']}")
        if r["ok"]:
            print("    解析結果：" + json.dumps(r["parsed"], ensure_ascii=False))
            first_ok = first_ok or r
            if not all_formats:
                break  # 找到可用寫法就不必再試下一種
    print(f"顯示記憶體（整張卡）：{vram_text()}")
    return {"case": name, "ok": first_ok is not None, "result": first_ok}


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=os.environ.get("BONSAI_API_URL")
                    or f"http://127.0.0.1:{os.environ.get('BONSAI_PORT') or 8088}",
                    help="llama-server 位址（預設讀環境變數 BONSAI_API_URL；沒設就是 "
                         "http://127.0.0.1:%%BONSAI_PORT%%，再沒設就是 8088）")
    ap.add_argument("--image", type=Path, default=DEFAULT_IMAGE, help="要送的虛構叫車單圖片")
    ap.add_argument("--timeout", type=float, default=180.0, help="單次請求逾時秒數")
    ap.add_argument("--all-formats", action="store_true",
                    help="每種 response_format 都試，不是找到第一個可用的就停")
    ap.add_argument("--no-think", action="store_true",
                    help="每次請求都帶 chat_template_kwargs.enable_thinking=false"
                         "（伺服器沒用 --reasoning off 啟動時才需要）")
    args = ap.parse_args()
    base = args.url.rstrip("/")

    print(f"伺服器：{base}")
    print(f"測試前顯示記憶體（整張卡）：{vram_text()}")
    with httpx.Client(timeout=args.timeout) as client:
        try:
            health = client.get(f"{base}/health", timeout=5.0)
        except Exception as exc:
            print(f"連不上 {base}/health（{exc.__class__.__name__}）。請先執行 start_bonsai.bat。")
            return 1
        print(f"/health -> HTTP {health.status_code} {health.text.strip()[:80]}")
        if health.status_code != 200:
            return 1

        cases = [run_case(client, base, "文字", f"請解析以下叫車訊息：\n{SAMPLE_TEXT}",
                          args.no_think, args.all_formats)]
        if args.image.is_file():
            cases.append(run_case(client, base, f"圖片（{args.image.name}）", [
                {"type": "text", "text": "請讀取這張叫車單圖片，輸出 JSON。"},
                image_part(args.image),
            ], args.no_think, args.all_formats))
        else:
            print(f"\n找不到圖片：{args.image}")
            cases.append({"case": "圖片", "ok": False, "result": None})

    print("\n=== 總結 ===")
    for c in cases:
        r = c["result"]
        detail = f"format={r['format']}，{r['seconds']:.2f} 秒" if r else "沒有任何 response_format 可用"
        print(f"- {c['case']}: {'通過' if c['ok'] else '未通過'}（{detail}）")
    print(f"測試後顯示記憶體（整張卡）：{vram_text()}")
    return 0 if all(c["ok"] for c in cases) else 1


if __name__ == "__main__":
    sys.exit(main())
