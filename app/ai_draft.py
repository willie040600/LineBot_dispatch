"""本機 1-bit Bonsai 27B 草稿解析連接器（永遠只填草稿，離線時自動優雅降級）。"""
from __future__ import annotations

import base64
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from . import db, guardrails, parsers

DEFAULT_BONSAI_URL = "http://127.0.0.1:8088"
# 啟動器（launcher.py）啟動看板時會設這個環境變數，表示本機 AI 由啟動器管：看板不自己開 AI。
BONSAI_OWNER_ENV = "TAISONG_BONSAI_OWNER"
BONSAI_OWNER_LAUNCHER = "launcher"
BONSAI_MODEL_LABEL = "1-bit Bonsai 27B (本機)"
_PROJECT_ROOT = Path(__file__).resolve().parent.parent

_proc_lock = threading.Lock()
_managed_proc: subprocess.Popen[bytes] | None = None
_managed_log: Any = None

_SYSTEM_PROMPT = (
    "你是台灣物流內勤草稿擷取助手。請將提供的文字或貨單圖片整理成單一 JSON 物件，不要輸出其他說明。"
    "JSON 欄位：customer(字串), origin(字串), destination(字串), ship_date(YYYY-MM-DD或null), "
    "return_date(YYYY-MM-DD或null), date_text(原文日期字串), fleet_type(大車/小車/跨隊支援/未指定), "
    "stated_weight(數字公斤或null), stated_pieces(數字或null), pallet_text(板箱描述字串), note(字串), "
    "items(陣列，每筆含 name, quantity, unit, weight_kg, pallet_text, note)。"
    "若原文重量加總有矛盾，請照實保留原文 stated_weight 與各筆 items.weight_kg，絕不可自行猜測或偷改數字。"
)


# chat_json 輸出的 token 上限。llama-server 的 --ctx-size 是 8192（start_bonsai.bat；提示詞加輸出共用），
# 讀單提示詞約一千 token，輸出上限抓一半，足夠一則二十幾趟的華碩彙總；可用環境變數 BONSAI_MAX_TOKENS 覆蓋。
DEFAULT_CHAT_MAX_TOKENS = 4096


class AiUnavailable(Exception):
    """本機 AI 暫時用不了：連不上、逾時、伺服器 5xx（例如模型還在載入）。呼叫端應稍後重試，不算失敗。"""


class AiBadOutput(Exception):
    """AI 有回應但內容不能用：空的、不是合法 JSON、不是 JSON 物件、被截斷，或請求被拒（4xx）。呼叫端應算一次失敗。"""


def bonsai_base_url() -> str:
    return (os.environ.get("BONSAI_API_URL") or DEFAULT_BONSAI_URL).rstrip("/")


def chat_max_tokens() -> int:
    """BONSAI_MAX_TOKENS 有設成正整數就用它，沒設或設錯（不是正整數）就用預設值。"""
    try:
        value = int(os.environ.get("BONSAI_MAX_TOKENS", ""))
    except ValueError:
        return DEFAULT_CHAT_MAX_TOKENS
    return value if value > 0 else DEFAULT_CHAT_MAX_TOKENS


def _bonsai_asset_paths() -> tuple[Path, Path, Path, Path]:
    """(啟動腳本, llama-server, 主模型, mmproj)。

    三個檔案的路徑可用環境變數 BONSAI_SERVER_EXE / BONSAI_MODEL / BONSAI_MMPROJ 覆蓋，
    沒設就用專案資料夾底下的預設位置（與 start_bonsai.bat 的預設一致）。
    """
    on_windows = sys.platform == "win32"
    script = _PROJECT_ROOT / ("start_bonsai.bat" if on_windows else "start_bonsai.sh")
    binary = Path(
        os.environ.get("BONSAI_SERVER_EXE")
        or _PROJECT_ROOT / "engines" / "llama.cpp" / ("llama-server.exe" if on_windows else "llama-server")
    )
    model = Path(
        os.environ.get("BONSAI_MODEL") or _PROJECT_ROOT / "models" / "bonsai-27b" / "Bonsai-27B-Q1_0.gguf"
    )
    mmproj = Path(
        os.environ.get("BONSAI_MMPROJ")
        or _PROJECT_ROOT / "models" / "bonsai-27b" / "Bonsai-27B-mmproj-Q8_0.gguf"
    )
    return script, binary, model, mmproj


def bonsai_assets_available() -> bool:
    return all(p.is_file() for p in _bonsai_asset_paths())


def _is_managed_alive() -> bool:
    return _managed_proc is not None and _managed_proc.poll() is None


def bonsai_health(timeout: float = 1.2) -> dict[str, Any]:
    """快速探測本機 PrismML llama-server 是否在線；永不丟出未處理例外。"""
    url = bonsai_base_url()
    managed = _is_managed_alive()
    can_start = bonsai_assets_available()
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(f"{url}/health")
            if resp.status_code == 200:
                return {
                    "online": True,
                    "managed": managed,
                    "can_start": can_start,
                    "url": url,
                    "model": BONSAI_MODEL_LABEL,
                    "detail": "本機 1-bit Bonsai 27B 連線正常（僅作草稿輔助，仍須人工核對）",
                }
            return {
                "online": False,
                "managed": managed,
                "can_start": can_start,
                "url": url,
                "model": BONSAI_MODEL_LABEL,
                "detail": f"本機 AI 回應 HTTP {resp.status_code}，已切換為離線規則／手動模式",
            }
    except Exception:
        return {
            "online": False,
            "managed": managed,
            "can_start": can_start,
            "url": url,
            "model": BONSAI_MODEL_LABEL,
            "detail": "本機 AI 未啟動（離線），系統自動切換為規則解析與手動建單，不影響作業",
        }


def bonsai_http_responds(timeout: float = 1.2) -> bool:
    """AI 的位址有沒有任何 HTTP 回應（含載入模型中的 503）；連不上才是 False。永不丟出例外。

    只用來決定「能不能再開一個」：503 代表已經有 llama-server 佔著這個埠、正在載入，不能再開第二個。
    看板的 AI 燈號仍然只認 200（bonsai_health）。
    """
    try:
        with httpx.Client(timeout=timeout) as client:
            client.get(f"{bonsai_base_url()}/health")
        return True
    except Exception:
        return False


def start_local_bonsai(timeout: float = 60.0) -> dict[str, Any]:
    """由網頁一鍵啟動本機 1-bit Bonsai 27B 推論服務（純本機 127.0.0.1）。

    永遠不會開出第二個 llama-server：
    - 由啟動器管理時（TAISONG_BONSAI_OWNER=launcher）看板完全不開 AI，離線時啟動器 10 秒後自己重開；
    - /health 回 200（已在線）或任何其他 HTTP 回應（例如載入中的 503）都代表已經有人開著，直接返回。
    """
    global _managed_proc, _managed_log
    with _proc_lock:
        current = bonsai_health()
        if os.environ.get(BONSAI_OWNER_ENV) == BONSAI_OWNER_LAUNCHER and not current["online"]:
            return {
                **current,
                "started": False,
                "message": "本機 AI 由啟動器管理，離線時會自動重開（約 10 秒後開始載入模型），不需要手動啟動。"
                "若一直沒有恢復，請看 logs 資料夾裡的 launcher.log。",
            }
        if current["online"]:
            return {**current, "started": False, "message": "本機 AI 已在線運作中"}
        if not _is_managed_alive() and bonsai_http_responds():
            return {
                **current,
                "started": False,
                "message": "本機 AI 正在啟動（載入模型中），請稍候幾十秒，不需要再按一次。",
            }

        if not bonsai_assets_available():
            raise db.AppError("這台電腦未安裝本機 AI 模型檔，可繼續使用文字／Excel 規則解析與手動建單。")

        script, binary, model, mmproj = _bonsai_asset_paths()
        parsed = urlparse(bonsai_base_url())
        port = str(parsed.port or 8088)
        log_path = db.db_path().parent / "bonsai_server.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)

        if not _is_managed_alive():
            if _managed_log is not None:
                try:
                    _managed_log.close()
                except Exception:
                    pass
            _managed_log = log_path.open("ab")
            # 把解析好的路徑一併交給腳本，確保「檢查檔案在不在」和「實際啟動」用的是同一組路徑。
            env = {
                **os.environ,
                "BONSAI_PORT": port,
                "BONSAI_SERVER_EXE": str(binary),
                "BONSAI_MODEL": str(model),
                "BONSAI_MMPROJ": str(mmproj),
            }
            if sys.platform == "win32":
                # 用完整路徑呼叫 .bat：若環境設了 NoDefaultCurrentDirectoryInExePath，cmd 不會在目前資料夾找檔案。
                command = ["cmd", "/c", str(script)]
                launch: dict[str, Any] = {
                    "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
                }
            else:
                command = ["bash", str(script)]
                launch = {"start_new_session": True}
            _managed_proc = subprocess.Popen(
                command,
                cwd=str(_PROJECT_ROOT),
                env=env,
                stdout=_managed_log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                **launch,
            )

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if _managed_proc is not None and _managed_proc.poll() is not None:
                raise db.AppError("本機 AI 啟動失敗（請確認顯卡沒有被其他程式佔用，詳見 data/bonsai_server.log）。")
            status = bonsai_health()
            if status["online"]:
                return {**status, "started": True, "message": "本機 1-bit Bonsai 27B 已啟動完成！"}
            time.sleep(0.5)

        stop_local_bonsai_unlocked()
        raise db.AppError("本機 AI 啟動逾時，已自動中止並釋放資源。")


def _kill_windows_tree(proc: subprocess.Popen[bytes]) -> None:
    """Windows：用 taskkill 結束 proc 和它底下的子程序。

    /T 連 cmd 底下的 llama-server 一起結束，/F 強制結束，才會立即釋放顯存。
    taskkill 失敗（回傳碼不是 0、逾時、找不到指令）就退而求其次直接 kill 這個程序，至少不留著管理用的 cmd；
    這時 llama-server 可能沒跟著結束，要到工作管理員手動結束。
    """
    killed = False
    try:
        result = subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
            timeout=15,
        )
        killed = result.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        killed = False
    if not killed:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def stop_local_bonsai_unlocked() -> dict[str, Any]:
    global _managed_proc, _managed_log
    proc = _managed_proc
    _managed_proc = None
    stopped = False
    try:
        if proc is not None and proc.poll() is None:
            stopped = True
            if sys.platform == "win32":
                _kill_windows_tree(proc)
            else:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait(timeout=5)
                    except ProcessLookupError:
                        pass
    finally:
        # 上面不管怎麼結束（含丟出例外），記錄檔的 handle 一定要關。
        if _managed_log is not None:
            try:
                _managed_log.close()
            except Exception:
                pass
            _managed_log = None
    status = bonsai_health()
    return {
        **status,
        "stopped": stopped,
        "message": "已關閉本機 AI 並釋放顯卡記憶體。" if stopped else "本機 AI 目前未由網頁啟動。",
    }


def stop_local_bonsai() -> dict[str, Any]:
    """關閉由網頁啟動的本機 AI 並釋放顯存。"""
    with _proc_lock:
        return stop_local_bonsai_unlocked()


def _extract_json_obj(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if m := re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S):
        text = m.group(1)
    elif "{" in text and "}" in text:
        text = text[text.find("{") : text.rfind("}") + 1]
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("AI 回傳非 JSON 物件")
    return data


def chat_json(system: str, user: str, schema: dict[str, Any] | None = None, timeout: float = 300.0) -> dict[str, Any]:
    """對本機 Bonsai 問一次，回傳一個 JSON 物件（機器人讀單、派車配對共用）。

    `schema` 有給就用 json_schema 限制輸出格式（Task 2 實測可用的寫法），沒給就只要求是 JSON 物件。
    連不上、逾時、HTTP 5xx（模型載入中會回 503）丟 AiUnavailable；
    HTTP 200 但內容是空的、不是 JSON 物件、被截斷，或 HTTP 4xx（請求本身有問題，重送也一樣）丟 AiBadOutput。
    """
    max_tokens = chat_max_tokens()
    if schema is None:
        response_format: dict[str, Any] = {"type": "json_object"}
    else:
        response_format = {"type": "json_schema", "json_schema": {"name": "result", "schema": schema}}
    body = {
        "model": "bonsai-27b",
        "temperature": 0,
        "max_tokens": max_tokens,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "response_format": response_format,
        # 思考模式一定要關：開著的話 token 全被思考吃光，content 是空字串（見 docs/bonsai.md）。
        # start_bonsai.bat 已帶 --reasoning off，這裡每次請求再帶一次，換別的方式啟動伺服器也不怕。
        "chat_template_kwargs": {"enable_thinking": False},
    }
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(f"{bonsai_base_url()}/v1/chat/completions", json=body)
    except httpx.TransportError as exc:  # 連線被拒、逾時、中途斷線等都歸這裡
        raise AiUnavailable(f"本機 AI 連不上或逾時：{exc.__class__.__name__} {exc}") from exc
    if resp.status_code >= 500:
        raise AiUnavailable(f"本機 AI 暫時不能用（HTTP {resp.status_code}）：{resp.text[:200]}")
    if resp.status_code != 200:
        raise AiBadOutput(f"本機 AI 拒絕這個請求（HTTP {resp.status_code}）：{resp.text[:200]}")
    try:
        choice = resp.json()["choices"][0]
        content = choice["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise AiBadOutput(f"本機 AI 回應格式不對：{resp.text[:200]}") from exc
    if choice.get("finish_reason") == "length":
        raise AiBadOutput(f"本機 AI 輸出到達上限（{max_tokens} tokens）被截斷")
    if not isinstance(content, str) or not content.strip():
        raise AiBadOutput("本機 AI 回傳空內容")
    try:
        return _extract_json_obj(content)
    except ValueError as exc:  # json.JSONDecodeError 是 ValueError 的子類別
        raise AiBadOutput(f"本機 AI 回傳的不是合法 JSON 物件：{content[:200]}") from exc


def _normalize_ai_draft(data: dict[str, Any], source_text: str, source_tag: str) -> dict[str, Any]:
    items = []
    for raw_item in data.get("items") or []:
        if not isinstance(raw_item, dict):
            continue
        items.append({
            "name": str(raw_item.get("name") or "貨物明細").strip()[:80],
            "quantity": raw_item.get("quantity"),
            "unit": str(raw_item.get("unit") or "").strip(),
            "weight_kg": raw_item.get("weight_kg"),
            "pallet_text": str(raw_item.get("pallet_text") or "").strip(),
            "note": str(raw_item.get("note") or "").strip(),
        })
    draft = {
        "customer": str(data.get("customer") or "").strip(),
        "origin": str(data.get("origin") or "").strip(),
        "destination": str(data.get("destination") or "").strip(),
        "ship_date": data.get("ship_date") or None,
        "return_date": data.get("return_date") or None,
        "date_text": str(data.get("date_text") or "").strip(),
        "fleet_type": str(data.get("fleet_type") or "未指定").strip() or "未指定",
        "stated_weight": data.get("stated_weight"),
        "stated_pieces": data.get("stated_pieces"),
        "pallet_text": str(data.get("pallet_text") or "").strip(),
        "note": str(data.get("note") or "").strip(),
        "source": source_tag,
        "source_text": source_text,
        "items": items,
    }
    draft["guardrails"] = guardrails.run(draft)
    draft["computed_weight"] = guardrails.computed_weight(items)
    return draft


def parse_text_with_optional_ai(text: str, use_ai: bool = True) -> dict[str, Any]:
    """解析貼上文字：若啟用 AI 且本機 Bonsai 在線就由 AI 填草稿；否則無縫降級為決定性規則解析。"""
    if use_ai:
        health = bonsai_health()
        if health["online"]:
            try:
                body = {
                    "model": "bonsai-27b",
                    "temperature": 0,
                    "max_tokens": 512,
                    "messages": [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user", "content": f"請解析以下叫車訊息：\n{text}"},
                    ],
                }
                with httpx.Client(timeout=25.0) as client:
                    resp = client.post(f"{bonsai_base_url()}/v1/chat/completions", json=body)
                    resp.raise_for_status()
                    content = resp.json()["choices"][0]["message"]["content"]
                draft = _normalize_ai_draft(_extract_json_obj(content), text, "bonsai_27b_draft")
                return {
                    "ai_status": "online",
                    "ai_note": "已由本機 1-bit Bonsai 27B 產生草稿，並完成 Python 護欄檢核（請人工核對後送出）",
                    "draft": draft,
                }
            except Exception as exc:
                fallback = parsers.parse_line_text(text)
                return {
                    "ai_status": "fallback",
                    "ai_note": f"本機 AI 解析失敗（{exc.__class__.__name__}），已自動切換為離線規則解析",
                    "draft": fallback,
                }

    fallback = parsers.parse_line_text(text)
    return {
        "ai_status": "offline",
        "ai_note": "本機 AI 未啟動或未勾選，已以決定性規則完成即時草稿解析＋護欄檢核",
        "draft": fallback,
    }


def parse_image_with_optional_ai(
    image_bytes: bytes,
    filename: str,
    mime: str = "image/png",
    use_ai: bool = True,
) -> dict[str, Any]:
    """解析貨單／派車表截圖：若本機 Bonsai 在線則進行視覺讀表，離線則保留附件供手動填單。"""
    if use_ai:
        health = bonsai_health()
        if health["online"]:
            try:
                b64 = base64.b64encode(image_bytes).decode("ascii")
                body = {
                    "model": "bonsai-27b",
                    "temperature": 0,
                    "max_tokens": 512,
                    "messages": [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "請讀取這張派車表／貨單圖片欄位並輸出 JSON 草稿。"},
                                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                            ],
                        },
                    ],
                }
                with httpx.Client(timeout=45.0) as client:
                    resp = client.post(f"{bonsai_base_url()}/v1/chat/completions", json=body)
                    resp.raise_for_status()
                    content = resp.json()["choices"][0]["message"]["content"]
                draft = _normalize_ai_draft(
                    _extract_json_obj(content), f"[圖片讀表: {filename}]", "bonsai_27b_draft"
                )
                return {
                    "ai_status": "online",
                    "ai_note": "已由本機 1-bit Bonsai 27B 讀取圖片草稿並執行護欄檢核（請人工核對數字）",
                    "draft": draft,
                }
            except Exception as exc:
                return _offline_image_draft(
                    filename, f"本機 AI 讀圖失敗（{exc.__class__.__name__}），已保留附件並切換手動建單"
                )

    return _offline_image_draft(
        filename, "本機 1-bit Bonsai 27B 目前離線，已安全保留貨單圖片，可直接手動填寫關鍵欄位並取號"
    )


def _offline_image_draft(filename: str, note: str) -> dict[str, Any]:
    draft = {
        "customer": "",
        "origin": "",
        "destination": "",
        "ship_date": None,
        "return_date": None,
        "date_text": "",
        "fleet_type": "未指定",
        "stated_weight": None,
        "stated_pieces": None,
        "pallet_text": "",
        "note": f"已附貨單圖片：{filename}",
        "source": "image_manual",
        "source_text": f"[貨單圖片附件: {filename}]",
        "items": [],
    }
    draft["guardrails"] = guardrails.run(draft)
    draft["computed_weight"] = None
    return {"ai_status": "offline", "ai_note": note, "draft": draft}
