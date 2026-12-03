"""對外 HTTPS 的憑證驗證：改用作業系統的憑證清單，不用 httpx 預設的 certifi。

為什麼：防毒軟體（例如 Avast Web Shield）會攔截 HTTPS 並用自己的根憑證重新簽發，
那張根憑證只裝在 Windows 憑證清單裡；certifi 不認得它，所有對外 HTTPS 都會報
`CERTIFICATE_VERIFY_FAILED`。`ssl.create_default_context()` 在 Windows 會載入 ROOT／CA 憑證庫，
所以同一條連線就能驗證通過。

這裡仍然完整驗證憑證與主機名稱，絕不用 `verify=False`。
"""
from __future__ import annotations

import ssl
from functools import lru_cache


@lru_cache(maxsize=1)
def system_ssl_context() -> ssl.SSLContext:
    """回傳使用系統憑證清單的 SSL 設定，給 `httpx.Client(verify=...)` 用。

    建立時要載入整個憑證庫、有點慢，所以只建一次並快取（連線端重複共用同一個 context 是安全的）。
    """
    return ssl.create_default_context()
