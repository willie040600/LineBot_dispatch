"""讀 local_settings.env（這台電腦自己的設定與金鑰，不進 git）。只用標準函式庫，啟動器也會用。"""
from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def default_path() -> Path:
    """設定檔位置：專案資料夾底下的 local_settings.env；環境變數 TAISONG_LOCAL_SETTINGS 可指到別處（測試用）。"""
    return Path(os.environ.get("TAISONG_LOCAL_SETTINGS") or PROJECT_ROOT / "local_settings.env")


def parse(text: str) -> dict[str, str]:
    """把 KEY=VALUE 的文字讀成 dict：空行、# 開頭的行、沒有 = 的行略過；值頭尾的空白與成對的引號去掉。

    值照原樣保留，不處理行尾註解（金鑰裡可能有 #）：`KEY=0  # 說明` 的值是 `0  # 說明`，註解要單獨一行。
    """
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def load(path: str | Path | None = None) -> dict[str, str]:
    """讀設定檔並補進 os.environ；回傳檔案裡讀到的全部內容。

    已經存在的環境變數不會被蓋掉（命令列或系統設的優先）；值是空的當成「沒設」，不寫進環境變數
    （例如範例檔裡空白的 LINE_CHANNEL_ACCESS_TOKEN=）。檔案不存在就回傳空的 dict。
    """
    target = Path(path) if path is not None else default_path()
    try:
        # utf-8-sig：記事本存檔可能帶 BOM。
        text = target.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    values = parse(text)
    for key, value in values.items():
        if value and key not in os.environ:
            os.environ[key] = value
    return values
