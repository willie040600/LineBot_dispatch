# 派車機器人 × 派車看板 合併 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 以派車看板（FastAPI＋SQLite）為底，把 LINE 派車機器人的自動功能搬進去，拿掉 Google 試算表／Apps Script／Ollama，AI 改用本機 llama.cpp 跑 Bonsai 27B。

**Architecture:** LINE → 看板版中繼站（Cloudflare＋D1）→ 看板每 10 秒拉取。拉進來的事件先用固定規則分類（`bot_router`），需要 AI 的寫進 `ai_jobs` 表，由背景執行緒呼叫本機 `llama-server` 後套用結果；LINE 回覆／推播統一經 `line_send.deliver()`，有總開關與紀錄；定時提醒由程式內的排程執行緒負責。

**Tech Stack:** Python 3.12、FastAPI、SQLite（WAL）、httpx、openpyxl、pytest；llama.cpp `llama-server`（Windows，CUDA 或 Vulkan）；原生 HTML/JS 前端。

**Spec:** `docs/superpowers/specs/2026-12-03-line-bot-board-merge-design.md`（實作前先讀完；本計畫的章節編號如「spec 5.6」都指這份）

**來源程式（唯讀參考，不要修改）：**
- 看板：`C:\Users\willi\OneDrive\Desktop\taisong-dispatch-mvp-main`
- 機器人：`C:\Users\willi\OneDrive\Desktop\line-dispatch-bot-main`（`apps-script/程式碼.js`、`worker.py`）

## Global Constraints

- 新專案目錄：`C:\Users\willi\OneDrive\Desktop\LineBot_dispatch`，所有路徑相對於它。
- 平台 Windows 11；指令在 PowerShell 跑；`.ps1` 一律用 `powershell -ExecutionPolicy Bypass -File` 或包成 `.bat`。
- 單一程序執行（`uvicorn --workers 1`）。
- 訂單內容**不可**送到任何外部 AI 服務；AI 只呼叫 `BONSAI_API_URL`（預設 `http://127.0.0.1:8088`）。
- 測試、示範、種子資料一律**虛構**（不可出現真實客戶名、人名、電話、地址；`派車流程.mp4` 裡的內容不可抄）。
- 介面文字、提示、LINE 訊息用繁體中文；程式識別字用英文，註解沿用看板風格（中文）。
- LINE 訊息文字上限 `4900` 字；回覆時效門檻 `REPLY_MAX_AGE_SECONDS = 50`。
- 單號沿用看板格式 `#MMDD-NNN`。
- LINE 上已發生的事（建單、轉貼、@司機、異動、取消、司機回報）一律記錄，**不被看板的核對／紅燈檢查擋下**；看板檢查只擋人在看板上的操作（spec 5.6）。
- 所有機器人造成的資料變動寫 `audit_logs`，actor 為 `LINE 機器人`（自動結案為 `自動結案（日期已過）`，自動放行為 `自動放行`）。
- 測試指令：`.venv\Scripts\python -m pytest -q -p no:cacheprovider`（以下簡寫為 `pytest`）。
- 下載任何檔案（llama.cpp、模型、Python 套件以外）前，先跟使用者確認檔名、來源、大小。

## Review Focus

1. **同一則 LINE 訊息被處理兩次**（中繼站重送、AI 工作跑到一半程式重啟）→ 只能建一次單。測試放在 Task 7、Task 8。
2. **@司機 的名字不在司機名單、或用別名** → 用別名對回本名；對不到就照原文記，不可丟掉。測試放在 Task 9。
3. **Bonsai 沒開、逾時、回傳壞 JSON** → 工作留在佇列（沒開不算失敗次數；壞 JSON 3 次後標錯誤），LINE 收件與看板操作完全不受影響。測試放在 Task 7。
4. **【異動】回覆的原訊息建了兩張單，AI 只讀出一筆** → 只改讀到的那張，另一張不動、不報錯。測試放在 Task 10。
5. **行政正在看板上改一張單，機器人同時套用【異動】** → 機器人一定寫得進去（用交易內讀到的最新版本），行政按儲存時拿到既有的 409 衝突畫面。測試放在 Task 10。

---

## File Structure

新增（`app/`）：

| 檔案 | 責任 |
| --- | --- |
| `settings.py` | 設定值讀寫（取代試算表「設定」分頁） |
| `drivers.py` | 司機名單、別名對照、回報紀錄、司機面板資料 |
| `line_send.py` | LINE 回覆／推播／群組與成員名稱查詢、發話總開關、`line_outbox` 紀錄 |
| `bot_ai.py` | 從 `worker.py` 搬來的提示詞、JSON schema、`clean_orders`、`split_blocks`、`candidates` 等純函式＋呼叫 Bonsai |
| `ai_jobs.py` | AI 工作佇列表操作＋背景執行緒 |
| `bot_router.py` | 群組訊息分類（純判斷）與執行（寫資料庫、產生待發訊息） |
| `bot_apply.py` | AI 讀單結果建單、【異動】套用、【取消】 |
| `dispatch.py` | 派車配對套用、司機收到／結束、自動結案 |
| `asus_excel.py` | 華碩 Excel 解析與建單／轉貼 |
| `unassigned.py` | 未派查詢（私訊、提醒、看板共用） |
| `bot_direct.py` | 私訊查詢 |
| `reminders.py` | 07:30／16:45／17:30／22:00 工作、每週清理 |
| `scheduler.py` | 排程執行緒 |
| `ai_stats.py` | AI 讀單／配對正確率 |

修改：`app/db.py`（schema）、`app/service.py`（交易內版本的建單／改單、狀態規則、核對時記正確率）、`app/line_ingest.py`（接上 router、正規化多帶欄位）、`app/ai_draft.py`（Windows 路徑、`chat_json`）、`app/main.py`（新 API、啟動背景執行緒）、`static/*`（畫面）。

新增根目錄：`launcher.py`、`start_board.bat`、`start_bonsai.bat`、`tools/bonsai_smoke.py`、`tools/eval_orders.py`、`tests/conftest.py`、`tests/fixtures/order_messages.json`。

共用測試輔助（Task 3 建立，之後的任務都用）：`tests/conftest.py` 提供 fixture `isolated_db`（暫存資料庫、`TAISONG_DEMO_MODE=0`、`TAISONG_BACKGROUND=0`、清掉 LINE 環境變數）、`text_event(eid, text, *, group, user, msg_id, quoted, ts_ms)`、`file_event(...)`、`direct_event(eid, text, user)`、`set_role(group, role)`、`set_setting(key, value)`、`fake_ai(monkeypatch, responses: list[dict|Exception])`（替換 `ai_draft.chat_json`，依序回傳）、`sent(monkeypatch) -> list[dict]`（替換 `line_send._post`，收集所有送出的請求）。

---

### Task 1: 建立合併專案並確認看板測試全過

**Files:**
- Create: 整個專案（從看板複製）、`.gitignore`、`README.md`（先保留看板的，Task 21 再改寫）

- [ ] **Step 1:** 把 `taisong-dispatch-mvp-main` 的 `app/ static/ relay/ tests/ field_pack/ requirements.txt SPEC.md README.md .gitignore` 複製到 `LineBot_dispatch/`（保留已有的 `docs/`）。不要複製 `data/`、`*.db`、`__pycache__`。
- [ ] **Step 2:** `git init`；`.gitignore` 加上 `.venv/ data/ *.db *.db-* local_settings.env models/ engines/ *.log __pycache__/`。
- [ ] **Step 3:** 建 venv 並安裝：`py -3.12 -m venv .venv`，`.venv\Scripts\pip install -r requirements.txt`。
- [ ] **Step 4:** 跑 `pytest`。Expected：全部 PASS（若有因 Windows 路徑或 bash 腳本失敗的測試，記下名稱，修到通過或在該測試加 `skipif(sys.platform == "win32")` 並在 commit 訊息說明）。
- [ ] **Step 5:** Commit：`chore: 以派車看板為底建立合併專案`

### Task 2: 驗證 Bonsai 27B 能用 llama.cpp 在這台電腦跑（關卡）

這是 spec 第 9 節第 1 步。**跑不起來就停下來回報使用者，不要做後面的任務。**

**Files:**
- Create: `tools/bonsai_smoke.py`、`start_bonsai.bat`、`docs/bonsai.md`
- Modify: `app/ai_draft.py:39-56`（路徑改讀環境變數）

**Interfaces:**
- Produces: 環境變數 `BONSAI_SERVER_EXE`、`BONSAI_MODEL`、`BONSAI_MMPROJ`、`BONSAI_PORT`（預設 8088）；`start_bonsai.bat` 用它們啟動 `llama-server`；`ai_draft.start_local_bonsai()` 在 Windows 改呼叫 `start_bonsai.bat`。

- [ ] **Step 1:** 找模型檔：在 Hugging Face 找 PrismML 發布的 Bonsai 27B GGUF，需要 `Bonsai-27B-Q1_0.gguf` 和 `Bonsai-27B-mmproj-Q8_0.gguf`（看板的 `start_bonsai.sh` 用這兩個檔名）。找不到就問使用者原本的 `line_bench` 檔案從哪來。跟使用者確認後下載到 `models/bonsai-27b/`，記下網址和 SHA-256。
- [ ] **Step 2:** 下載 llama.cpp 官方 Windows 版（GitHub releases）。這台是 RTX 5070 Ti（Blackwell），先用支援 CUDA 12.8 以上的 CUDA 版本，需要的話一併下載 cudart 壓縮檔。沒有合適的 CUDA 版本就改用 `bin-win-vulkan-x64`（看板原本就是用 Vulkan）。解壓縮到 `engines/llama.cpp/`。
- [ ] **Step 3:** 寫 `start_bonsai.bat`，參數照 `start_bonsai.sh`：`--model --mmproj --host 127.0.0.1 --port %BONSAI_PORT% --alias bonsai-27b --ctx-size 4096 --parallel 1 --n-gpu-layers all --flash-attn on --cache-type-k q8_0 --cache-type-v q8_0 --image-max-tokens 1024`。`--device` 不寫死，CUDA 版本用不到。執行後要能看到 `server is listening`。
- [ ] **Step 4:** 如果載入時出現不認得 `Q1_0` 之類的錯誤：改用 PrismML 的 llama.cpp 分支，從原始碼用 CMake 編 Windows 版（這台已裝 CMake；缺 Visual Studio Build Tools 就先問使用者）。這也不行就**停下來回報**。
- [ ] **Step 5:** 寫 `tools/bonsai_smoke.py`：對 `/v1/chat/completions` 送一則虛構叫車文字，用 `response_format={"type":"json_schema","json_schema":{"name":"orders","schema":ORDER_SCHEMA}}`（`ORDER_SCHEMA` 先在腳本裡定義一份，內容同 `worker.py:68-78`），再送一張 `tests/` 裡現成的虛構圖片。印出：能不能解析成 JSON、耗時、`nvidia-smi` 顯示的顯示記憶體用量。如果 `json_schema` 不被接受，改試 `{"type":"json_object","schema":...}`，把可用的格式記下來。
- [ ] **Step 6:** `docs/bonsai.md` 記下：模型網址與 SHA-256、llama.cpp 版本與壓縮檔名、可用的 `response_format` 寫法、讀一則文字的秒數、讀一張圖的秒數、顯示記憶體用量。
- [ ] **Step 7:** 修改 `ai_draft._bonsai_asset_paths()` 改讀上面的環境變數，預設是 `engines/llama.cpp/llama-server.exe` 和 `models/bonsai-27b/...`。`start_local_bonsai()` 在 `sys.platform == "win32"` 時用 `subprocess.Popen(["cmd", "/c", "start_bonsai.bat"], creationflags=CREATE_NEW_PROCESS_GROUP)`，停止時用 `taskkill /T /F /PID`。跑 `pytest` 確認全部 PASS。
- [ ] **Step 8:** 把結果（成功或卡在哪裡）回報使用者。Commit：`chore: 驗證 Bonsai 27B 於 Windows llama.cpp 執行`（模型和執行檔不要進 git）

### Task 3: 資料表與共用測試輔助

**Files:**
- Modify: `app/db.py`（`SCHEMA`）
- Create: `tests/conftest.py`、`tests/test_schema.py`

**Interfaces:**
- Produces（全部寫進 `SCHEMA`；新專案用全新資料庫，不寫舊資料庫的搬移程式，`_migrate()` 維持原樣）：
  - `orders.status` CHECK 加 `'cancelled'`；新欄位：`pickup_time TEXT NOT NULL DEFAULT ''`、`delivery_date TEXT`、`delivery_time TEXT NOT NULL DEFAULT ''`、`quantity_text TEXT NOT NULL DEFAULT ''`、`urgent INTEGER NOT NULL DEFAULT 0`、`missing_fields TEXT NOT NULL DEFAULT ''`、`source_group_role TEXT NOT NULL DEFAULT ''`、`source_message_id TEXT NOT NULL DEFAULT ''`、`source_user_id TEXT NOT NULL DEFAULT ''`、`created_by TEXT NOT NULL DEFAULT 'manual'`（`ai`/`excel`/`manual`）、`ai_original_json TEXT NOT NULL DEFAULT ''`、`dispatched_unverified INTEGER NOT NULL DEFAULT 0`、`red_dispatch_notified INTEGER NOT NULL DEFAULT 0`；索引 `idx_orders_source_msg(source_message_id)`。
  - `trips` 新欄位：`assigned_by TEXT NOT NULL DEFAULT 'board'`（`line`/`board`）、`dispatch_message_id TEXT NOT NULL DEFAULT ''`、`reassigned_via_line INTEGER NOT NULL DEFAULT 0`、`completed_at TEXT`。
  - `line_groups.role` CHECK 加 `'華碩'`；`line_events.status` CHECK 加 `'auto'`。
  - 新表 `settings(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)`。
  - 新表 `drivers(id INTEGER PK, name TEXT NOT NULL UNIQUE, aliases TEXT NOT NULL DEFAULT '', line_user_id TEXT NOT NULL DEFAULT '', fleet TEXT NOT NULL DEFAULT '', area TEXT NOT NULL DEFAULT '', last_empty_at TEXT, last_report_text TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)`。
  - 新表 `ai_jobs`：欄位見 Task 7 Interfaces，`UNIQUE(event_id, type)`。
  - 新表 `line_outbox(id INTEGER PK, kind TEXT NOT NULL, target TEXT NOT NULL DEFAULT '', text TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('muted','sent','failed','stale_skipped','not_configured')), detail TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)`。
  - 新表 `ai_reviews(id INTEGER PK, kind TEXT NOT NULL CHECK (kind IN ('order','dispatch')), order_id INTEGER, trip_id INTEGER, changed_fields TEXT NOT NULL DEFAULT '', after_dispatch INTEGER NOT NULL DEFAULT 0, actor TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)`。
  - 新表 `daily_summaries(date TEXT PRIMARY KEY, total INTEGER, big INTEGER, small INTEGER, unassigned INTEGER, by_driver TEXT, created_at TEXT)`。
  - 新表 `scheduler_runs(name TEXT PRIMARY KEY, last_run_date TEXT NOT NULL)`。
  - `tests/conftest.py` 的輔助函式（見上方 File Structure）。

- [ ] **Step 1:** 寫 `tests/test_schema.py::test_new_tables_and_columns_exist`：`db.init_db()` 後，用 `PRAGMA table_info` 檢查上面每張新表都存在，`orders` 有 `pickup_time`、`ai_original_json`、`dispatched_unverified`，`trips` 有 `assigned_by`、`dispatch_message_id`；可以插入 `status='cancelled'` 的訂單、`role='華碩'` 的群組、`status='auto'` 的事件。
- [ ] **Step 2:** 跑 `pytest tests/test_schema.py -v`。Expected：FAIL。
- [ ] **Step 3:** 改 `SCHEMA`，寫 `tests/conftest.py`。`sent()` 換掉的 `line_send._post` 要等 Task 5 才有，所以先寫成 `monkeypatch.setattr("app.line_send._post", ..., raising=False)`。
- [ ] **Step 4:** 跑 `pytest`。Expected：全部 PASS。
- [ ] **Step 5:** Commit：`feat: 合併所需的資料表與測試輔助`

### Task 4: 設定與司機名單

**Files:**
- Create: `app/settings.py`、`app/drivers.py`、`tests/test_settings_drivers.py`
- Modify: `app/main.py`（API）

**Interfaces:**
- Produces:
  - `settings.DEFAULTS: dict[str, tuple[str, str]]`，key → (預設值, 說明)：`派車人ID ''`、`提醒對象ID ''`、`華碩建單來源 'Excel'`、`華碩客戶欄 ''`、`華碩日期欄 ''`、`華碩地點欄 ''`、`華碩材積欄 ''`、`華碩日期順延 '否'`、`核對模式 '人工核對'`、`LINE發話 '關閉'`、`時間_今日未派 '07:30'`、`時間_收單快照 '16:30'`、`時間_華碩核對 '16:45'`、`時間_未來未派 '17:30'`、`時間_每日總表 '22:00'`。說明文字取自 `程式碼.js:138-152`，以及 spec 5.7、5.10。
  - `settings.get(key: str, conn=None) -> str`；`settings.ids(key: str, conn=None) -> list[str]`（用 `[,，\s]+` 切開）；`settings.set_many(values: dict[str, str], actor: str) -> list[dict]`；`settings.list_all() -> list[dict]`（含 key、value、description）。
  - 驗證規則：未知 key → `db.AppError`；`核對模式 ∈ {人工核對, 自動放行}`；`LINE發話 ∈ {開啟, 關閉}`；`華碩建單來源 ∈ {Excel, 文字}`；`華碩日期順延 ∈ {是, 否}`；`時間_* ` 要符合 `^\d{2}:\d{2}$`。
  - `drivers.canonical_name(conn, name: str) -> str`；`drivers.by_user_id(conn, user_id: str) -> dict | None`；`drivers.ensure(conn, name: str, user_id: str = "") -> dict`；`drivers.record_report(conn, name: str, text: str, at: str) -> None`（更新 `last_empty_at` 和 `last_report_text`）；`drivers.list_drivers() -> list[dict]`；`drivers.create_driver(data: dict) -> dict`；`drivers.update_driver(driver_id: int, data: dict) -> dict`。
  - API：`GET /api/settings`、`PUT /api/settings`（body `{"values": {...}, "actor": str}`）、`GET /api/drivers`、`POST /api/drivers`、`PATCH /api/drivers/{id}`。

- [ ] **Step 1:** 寫測試：
  - `test_settings_defaults_and_set`：`get('核對模式') == '人工核對'`；`set_many({'核對模式':'自動放行'}, '測試')` 之後讀回來是新值；`set_many({'核對模式':'亂填'})` 丟 `AppError`；`set_many({'不存在':'x'})` 丟 `AppError`。
  - `test_ids_split`：`派車人ID = 'U1, U2，U3'` → `['U1','U2','U3']`。
  - `test_canonical_name_by_alias`：司機「測試阿明」設別名「阿明,明哥」→ `canonical_name(conn,'@明哥') == '測試阿明'`；`canonical_name(conn,'不認識') == '不認識'`。
  - `test_settings_and_drivers_api`：`PUT /api/settings` 之後 `GET` 會反映新值；`POST /api/drivers` 名字重複時回 409。
- [ ] **Step 2:** 跑測試，Expected：FAIL。
- [ ] **Step 3:** 實作。`canonical_name` 先拿掉開頭的 `@` 再比對，規則同 `driverByName_`（`程式碼.js:414-420`）。
- [ ] **Step 4:** 跑 `pytest`，Expected：全部 PASS。
- [ ] **Step 5:** Commit：`feat: 設定與司機名單`

### Task 5: LINE 發話（回覆、推播、總開關、紀錄）

**Files:**
- Create: `app/line_send.py`、`tests/test_line_send.py`
- Modify: `app/main.py`（`GET /api/line/outbox?limit=50`）

**Interfaces:**
- Produces:
  - `@dataclass Outgoing(kind: Literal['reply','push','notify'], text: str, to: str = '', reply_token: str = '', event_ms: int | None = None)`
  - `deliver(msgs: list[Outgoing]) -> None`：每則寫一列 `line_outbox`。`notify` 展開成發給 `settings.ids('提醒對象ID')` 每個人的 push；同一批裡發給同一對象的 push 合成一則，用 `\n\n` 連接。
  - `group_name(group_id: str) -> str`、`member_name(group_id: str, user_id: str) -> str`：失敗或沒有 token 時回 `''`。
  - `_post(path: str, payload: dict | None, method: str = "POST") -> tuple[int, dict]`：唯一真正連 LINE 的地方，token 讀 `LINE_CHANNEL_ACCESS_TOKEN`。
  - `list_outbox(limit: int = 50) -> list[dict]`
- 規則：`LINE發話 != '開啟'` → 狀態 `muted`，不送。沒有 token → `not_configured`。reply 的 `event_ms` 距今超過 `REPLY_MAX_AGE_SECONDS` → `stale_skipped`，不送也不改成推播。文字截在 `4900` 字。HTTP ≥ 400 → `failed`，`detail` 記狀態碼和前 200 字。

- [ ] **Step 1:** 寫測試（用 `sent()`、`set_setting()`）：
  - `test_muted_by_default_logs_only`：預設 `LINE發話='關閉'`，`deliver([Outgoing('push','hi',to='U1')])` → `sent()` 是空的，outbox 一列，狀態 `muted`。
  - `test_notify_expands_and_merges`：`提醒對象ID='U1,U2'`、`LINE發話='開啟'`、有 token；deliver 兩則 notify → 送出 2 個 push（U1、U2 各一個），每個的文字都包含兩則內容。
  - `test_stale_reply_skipped`：`event_ms` 設成 60 秒前 → 不送，狀態 `stale_skipped`。
  - `test_reply_truncated_and_failure_logged`：5000 字 → 送出 4900 字；`_post` 回 400 → 狀態 `failed`。
- [ ] **Step 2:** 跑測試，Expected：FAIL。
- [ ] **Step 3:** 實作。看板原本的 `line_format.dispatch_one_way_push` 保留不動（給手動提醒按鈕用）。
- [ ] **Step 4:** 跑 `pytest`，Expected：全部 PASS。
- [ ] **Step 5:** Commit：`feat: LINE 回覆與推播統一出口`

### Task 6: 搬移讀單與配對的 AI 邏輯

**Files:**
- Create: `app/bot_ai.py`、`tests/test_bot_ai.py`、`tests/fixtures/order_messages.json`、`tools/eval_orders.py`
- Modify: `app/ai_draft.py`（新增 `chat_json`）

**Interfaces:**
- Produces:
  - `ai_draft.chat_json(system: str, user: str, schema: dict, timeout: float = 300.0) -> dict`：POST `{BONSAI_API_URL}/v1/chat/completions`，`temperature 0`，`response_format` 用 Task 2 驗證可用的寫法。連不上或逾時丟 `ai_draft.AiUnavailable`；回傳不是合法 JSON 丟 `ai_draft.AiBadOutput`。
  - `bot_ai.ORDER_PROMPT`、`ORDER_SCHEMA`、`BLOCK_PROMPT`、`BLOCK_SCHEMA`、`FIELDS`：從 `worker.py:52-87` **原樣搬過來**。
  - `bot_ai.ORDER_WORDS`：`程式碼.js:223` 的正規式。
  - `bot_ai.clean_orders(result: dict, text: str, role: str) -> dict`、`fix_time(value: str, text: str) -> str`、`split_blocks(text: str) -> list[dict]`（`{"driver": str, "lines": list[str]}`）、`candidates(block_text: str, orders: list[dict], limit: int = 8) -> tuple[list[dict], set[str]]`：從 `worker.py:125-247` 原樣搬過來（含 `order_tokens`、`wrong_region`、`in_text`、`BLANKS`、`ALREADY_PICKED`、`URGENT_WORDS`、`CITY`、`REGION`）。
  - `bot_ai.read_orders(text: str, role: str, today: date) -> dict`：`clean_orders(chat_json(ORDER_PROMPT 把 {TODAY} 換成 today 的 YYYY/MM/DD, "【群組】"+role+"\n【訊息】\n"+text, ORDER_SCHEMA), text, role)`。
  - `bot_ai.match_dispatch(text: str, open_orders: list[dict]) -> dict`：流程同 `run_dispatch`（`worker.py:250-272`），但回傳 `{"matches": [{"order_id": str, "drivers": list[str]}], "unmatched": list[str]}`。`drivers` 用 list，不要用「、」連起來。候選單的 dict 欄位是 `id, date, time, customer, from, to, qty`。

- [ ] **Step 1:** 寫 `tests/test_bot_ai.py`（全部用虛構資料，`chat_json` 用 `fake_ai` 換掉）：
  - `test_fix_time_rejects_invented_time`：`fix_time('09:00', '提貨：下午到')` → `''`；`fix_time('12:00 AM', '12:00前到貨')` → `'12:00前'`。
  - `test_clean_orders_urgent_only_from_text`：AI 回 `urgent: True`、原文沒有「急」→ False；原文有「今日臨時趟」→ True。
  - `test_clean_orders_already_picked_swaps`：原文含「貨已在碼頭」→ `pickup_time == '貨已在碼頭'`，`pickup_date == delivery_date`。
  - `test_split_blocks_ignores_mid_line_at`：`"@甲 10:00 測試A\n盤貨給 @乙\n@丙 測試B"` → 兩段，driver 是 `甲`、`丙`。
  - `test_candidates_unique_three_char_name_is_sure`：兩張單，只有一張的客戶含「測試依路」→ 這張在 sure 裡。
  - `test_match_dispatch_only_accepts_candidate_ids`：`fake_ai` 回 `{"order_ids": ["999", "<候選單 id>"]}` → matches 只有那張候選單，不含 `999`。
  - `test_read_orders_replaces_today`：檢查送給 `chat_json` 的 system prompt 含 `今天是 2026/12/03`。
- [ ] **Step 2:** 跑測試，Expected：FAIL。
- [ ] **Step 3:** 實作 `chat_json` 和 `bot_ai.py`。
- [ ] **Step 4:** 建 `tests/fixtures/order_messages.json`：至少 12 則**虛構**叫車訊息，涵蓋固定格式、KWE 表情格式、一則多趟、貨已在碼頭、今日臨時趟、華碩材積彙總、閒聊（要回空陣列），每則附正確的欄位答案。寫 `tools/eval_orders.py`：連到真的 Bonsai 跑過每一則，印出各欄位正確率和總耗時，不寫資料庫。
- [ ] **Step 5:** 跑 `pytest`，Expected：全部 PASS。Bonsai 有開的話跑 `.venv\Scripts\python tools\eval_orders.py`，把結果貼進 `docs/bonsai.md`。
- [ ] **Step 6:** Commit：`feat: 搬移讀單與派車配對邏輯並改用 Bonsai`

### Task 7: AI 工作佇列與背景執行緒

**Files:**
- Create: `app/ai_jobs.py`、`tests/test_ai_jobs.py`
- Modify: `app/main.py`（lifespan 啟動與停止；`GET /api/ai/jobs?status=`、`POST /api/ai/jobs/{id}/retry`；`/api/health` 加上 `ai_queue`）

**Interfaces:**
- Produces:
  - 表 `ai_jobs(id INTEGER PK, event_id TEXT NOT NULL, type TEXT NOT NULL CHECK (type IN ('order','dispatch','change')), group_role TEXT NOT NULL DEFAULT '', message_id TEXT NOT NULL DEFAULT '', user_id TEXT NOT NULL DEFAULT '', text TEXT NOT NULL, order_ids TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','running','done','error')), attempts INTEGER NOT NULL DEFAULT 0, result_note TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, UNIQUE(event_id, type))`（Task 3 已建好）。
  - `enqueue(conn, *, event_id, type, group_role, message_id, user_id, text, order_ids='') -> int | None`：重複時回 `None`（用 `INSERT OR IGNORE`）。
  - `claim_next() -> dict | None`（最舊的 pending → running）；`finish_in(conn, job_id: int, note: str) -> bool`：只有目前狀態是 running 才改成 done 並回 True，否則回 False，呼叫端看到 False 就不要再套用結果；`mark_failed(job_id, error: str) -> None`（attempts +1，滿 3 次 → error，否則 → pending）；`release(job_id) -> None`（AI 沒開時：改回 pending，不加 attempts）；`reset_running() -> int`；`retry(job_id) -> dict`（error → pending，attempts 歸零）；`counts() -> dict`（pending、running、error）；`list_jobs(status: str = '', limit: int = 50) -> list[dict]`。
  - `HANDLERS: dict[str, Callable[[dict], list[line_send.Outgoing]]]`，由 Task 8、9、10 註冊。
  - `class AiJobRunner`：`run_once() -> bool`（有處理到工作回 True）、`start()`、`stop()`；模組函式 `start()`、`stop()`。執行順序：claim → 呼叫 handler → 拿到 Outgoing 後 `line_send.deliver`。遇到 `AiUnavailable` → `release`，然後等 30 秒；遇到其他例外 → `mark_failed`。

- [ ] **Step 1:** 寫測試：
  - `test_enqueue_is_idempotent`：同一個 `(event_id, type)` enqueue 兩次 → 第二次回 None，表裡只有一列。
  - `test_ai_offline_does_not_burn_attempts`：註冊會丟 `AiUnavailable` 的 handler → `run_once()` 之後工作仍是 pending、attempts 0。
  - `test_bad_output_errors_after_three`：handler 丟 `AiBadOutput` 3 次 → 狀態 `error`，`retry` 之後回到 pending。
  - `test_finish_in_only_once`：同一個工作 `finish_in` 兩次 → 第二次回 False。
  - `test_reset_running_on_start`：在表裡放一筆 running 的工作，啟動 `TestClient(main.app)` → 變回 pending。
  - `test_health_reports_queue`：`/api/health` 回傳裡有 `ai_queue.pending`。
- [ ] **Step 2:** 跑測試，Expected：FAIL。
- [ ] **Step 3:** 實作。lifespan 順序：`init_db` → `ai_jobs.reset_running()` → 啟動 relay puller → 啟動 `ai_jobs` → 啟動排程（Task 14）。關閉時反過來停。設 `TAISONG_BACKGROUND=0` 時不啟動 ai_jobs 和排程（給測試用，`conftest.isolated_db` 預設設成 0）。
- [ ] **Step 4:** 跑 `pytest`，Expected：全部 PASS。
- [ ] **Step 5:** Commit：`feat: AI 工作佇列與背景執行緒`

### Task 8: 訊息分類接上收件流程＋自動建單（F1、F2、F8）＋核對模式

**Files:**
- Create: `app/bot_router.py`、`app/bot_apply.py`、`tests/test_bot_orders.py`
- Modify: `app/line_ingest.py`（`_normalize`、`_classify`、`_store_event`、`ingest_line_events`、`ACTIVE_ROLES`）、`app/service.py`（拆出 `create_order_in`、新欄位）、`app/main.py`（`OrderCreatePayload`／`OrderUpdatePayload` 加新欄位）

**Interfaces:**
- Consumes: `ai_jobs.enqueue`、`ai_jobs.finish_in`、`bot_ai.read_orders`、`bot_ai.ORDER_WORDS`、`settings.get/ids`、`line_send.Outgoing/deliver`。
- Produces:
  - `_normalize` 多回傳 `source_type`（`user`/`group`/`room`）、`reply_token`、`file_name`（已有）。
  - `ACTIVE_ROLES = ("華碩", "專車", "客戶", "大車", "小車")`。
  - `service.create_order_in(conn, data: dict, actor: str) -> int`（回傳 order_id）。原本的 `create_order` 改成開交易後呼叫它。`data` 可以帶新欄位：`pickup_time, delivery_date, delivery_time, quantity_text, urgent, missing_fields, source_group_role, source_message_id, source_user_id, created_by, ai_original_json, auto_verify_if_clean`。`update_order` 的 `editable` 加上 `pickup_time, delivery_date, delivery_time, quantity_text, urgent`。
  - `@dataclass Decision(kind: str, note: str, reply: str = '', needs_media: bool = False, needs_member_name: bool = False)`；kind 是 `order_ai`、`dispatch_ai`、`change`、`cancel`、`asus_excel`、`forwarded_excel`、`asus_summary_skip`、`driver_done`、`driver_ack`、`media_inbox` 其中之一。
  - `bot_router.route(conn, n: dict, role: str) -> Decision | None`：純判斷、不寫資料。規則照 spec 5.3 的表格，順序照 `handleMessage_`（`程式碼.js:226-257`）。這個任務先實作 `order_ai`、`asus_summary_skip`、`media_inbox` 三種，其他 kind 在後面的任務補上。
  - `bot_router.execute(conn, n: dict, decision: Decision, media: dict | None, member_name: str) -> tuple[str, list[Outgoing]]`：寫資料（例如 enqueue），回傳 (要寫進 `line_events.note` 的文字, 待發訊息)。
  - `join` 事件：在交易外先呼叫 `line_send.group_name(group_id)`，把結果寫進 `line_groups.name`（角色維持 `ignored`，等人設定）。
  - `line_ingest._store_event` 改成回傳 `(status, outgoing)`：`_classify` 先處理防迴圈 echo，接著呼叫 `bot_router.route`，有 Decision 就 `status='auto'`（`media_inbox` 例外，照舊走 `pending`）。`ingest_line_events` 在每個事件的交易 commit 之後呼叫 `line_send.deliver(outgoing)`。
  - `bot_apply.order_fields(x: dict, job: dict) -> dict`：AI 的一筆結果對到看板欄位（spec 5.5）。`quantity_text = x['quantity']`；從文字裡抓 `(\d[\d,]*)\s*(件|板|箱)` 當 `stated_pieces`、`(\d[\d,.]*)\s*(kg|KG|公斤)` 當 `stated_weight`；大／小車群建的單，`fleet_type` 填該群角色。
  - `bot_apply.handle_order_job(job: dict) -> list[Outgoing]`：呼叫 `bot_ai.read_orders`，再在**同一個交易**裡做 `finish_in`（回 False 就直接 return []）＋逐筆 `create_order_in`。`auto_verify_if_clean = settings.get('核對模式') == '自動放行'`，自動放行時 actor 用 `自動放行`。`ai_original_json` 存 `order_fields` 的結果。待發訊息：急單 → notify `【急單】#單號 客戶 日期 時間 取貨地 → 交貨地`；專車群有缺資料而且有 user_id → push 給貼單的人（文字同 `程式碼.js:377`，把「單號」換成看板單號）。註冊到 `ai_jobs.HANDLERS['order']`。

- [ ] **Step 1:** 寫測試（`fake_ai` 回固定的 orders）：
  - `test_order_text_in_special_group_creates_pending_verify_order`：專車群貼含「客戶：」「提貨」的文字 → line_events 狀態 `auto`，ai_jobs 多一筆 order；`run_once()` 之後多一張單，`status == 'pending_verify'`、`created_by == 'ai'`、`source_message_id` 是原訊息 ID、`ai_original_json` 有值。
  - `test_auto_release_mode_skips_verify_when_clean`：`核對模式='自動放行'` → `ready_dispatch`、`verified_by == '自動放行'`；同一則訊息但讓護欄亮紅燈（例如明細重量加總對不上）→ 仍停在 `pending_verify`。
  - `test_same_event_twice_creates_one_order`（Review Focus 1）：同一個事件 ingest 兩次＋handler 對同一個 job 呼叫兩次 → 只有 1 張單。
  - `test_big_group_non_dispatcher_order_sets_fleet_and_replies`：大車群裡非派車人貼叫車 → 建出的單 `fleet_type == '大車'`；outbox 有一則 reply「✅ 收到叫車訊息，建單中」。
  - `test_missing_fields_push_to_poster`：專車群、AI 回 `missing: ['交貨地點']` → outbox 有一則發給該 user_id 的 push，內容含「缺：交貨地點」。
  - `test_asus_summary_text_skipped_in_excel_mode`：華碩群貼「11/20 材積／簽單張數…」→ `auto`，不排 AI 工作。
  - `test_images_still_go_to_inbox`：專車群的圖片 → `pending`（收件匣），不排 AI 工作。
  - `test_unrelated_chat_ignored`：專車群貼「好的謝謝」→ 不排 AI 工作。
  - `test_join_records_group_name`：把 `line_send.group_name` 換成回傳「測試-專車」→ `join` 事件之後 `line_groups.name == '測試-專車'`，`role == 'ignored'`。
- [ ] **Step 2:** 跑測試，Expected：FAIL。
- [ ] **Step 3:** 實作。看板原本 `test_line_relay.py` 測的是「專車群文字進收件匣」，現在符合 `ORDER_WORDS` 的文字改成自動處理：更新那些測試的預期（改用不含 `ORDER_WORDS` 的文字，或改成檢查 `auto`），並在 commit 訊息說明。
- [ ] **Step 4:** 跑 `pytest`，Expected：全部 PASS。
- [ ] **Step 5:** Commit：`feat: LINE 叫車訊息自動建單與核對模式`

### Task 9: 派車配對（F3）與「已派但未核對」狀態規則

**Files:**
- Create: `app/dispatch.py`、`tests/test_dispatch.py`
- Modify: `app/bot_router.py`（`dispatch_ai`）、`app/service.py`（`_sync_order_status_from_trips`、`CLOSED_STATUSES`、`verify_order`）

**Interfaces:**
- Consumes: `bot_ai.match_dispatch`、`drivers.canonical_name`、`ai_jobs.finish_in`。
- Produces:
  - `CLOSED_STATUSES = ("completed", "archived", "cancelled")`。
  - `_sync_order_status_from_trips` 規則改為：`(有未解紅燈 or 未核對) and not dispatched_unverified` → `pending_verify`（維持原本行為）；否則照車次狀態決定。`verify_order` 成功時把 `dispatched_unverified` 設回 0。
  - `dispatch.open_orders_for_matching(conn, today: date) -> list[dict]`：未取消、未結案，`ship_date` 是空的或 ≥ today−2；轉成 `bot_ai.candidates` 要的 dict，`id = str(order.id)`、`date = ship_date`、`time = pickup_time`、`from = origin`、`to = destination`、`qty = quantity_text`。
  - `dispatch.record_dispatch(conn, order_id: int, driver: str, fleet: str, message_id: str) -> tuple[str, list[Outgoing]]`：
    - 取消或結案的單 → 不動，note 寫原因。
    - `driver == ''`（純轉貼）→ 只設 `fleet_type`。
    - 已有同一位司機的進行中車次 → 不動。
    - 有 pending、沒填司機的車次 → 填上司機。
    - 沒有車次 → 新增一趟：`trip_date = ship_date`、起訖地取訂單的、`truck_type = ''`、`fleet_type = executing_fleet = fleet`。
    - 只有一趟進行中、但司機不同 → 改派：`previous_driver` 填舊司機，`reassigned_via_line = 1`。
    - 有兩趟以上進行中、司機都不同 → 新增一趟。
    - 有寫司機的車次都設 `status='dispatched'`、`assigned_by='line'`、`dispatch_message_id=message_id`、`dispatched_at=now`。
    - 未核對 → `dispatched_unverified=1`。有未解紅燈且 `red_dispatch_notified=0` → notify「#單號 有紅燈但已在 LINE 派給 X，請盡快核對」，並把 `red_dispatch_notified` 設成 1。
    - 寫 audit，訂單 `version + 1`，最後呼叫 `_sync_order_status_from_trips`。
  - `dispatch.handle_dispatch_job(job) -> list[Outgoing]`：在交易裡讀 `open_orders_for_matching` → 呼叫 `match_dispatch`（在交易外）→ 新交易裡 `finish_in` → 每個 match 的每位司機（`canonical_name`；沒有司機就傳 `''`）呼叫 `record_dispatch`，`fleet` 用 job 的 `group_role`。`result_note` 照 `applyDispatch_` 的格式（`對到 #單號→司機、…；沒對到的行：…`）。註冊到 `HANDLERS['dispatch']`。
  - router：大／小車群裡，派車人（`settings.ids('派車人ID')`）的文字，或沒有 userId 但含 `@` 的文字 → `dispatch_ai`。reply「✅ 收到派車訊息（N 位司機），配對中」，N 是行首 `@` 的數量，N=0 時省略括號（同 `程式碼.js:249-250`）。

- [ ] **Step 1:** 寫測試：
  - `test_dispatch_unverified_order_goes_to_dispatched_column`：一張 `pending_verify` 的單，大車群派車人貼「@測試阿明 測試客戶甲」→ 單變 `dispatched_unacked`，有一趟 `dispatched`、司機是「測試阿明」，`dispatched_unverified == 1`；之後行政 `verify_order` → `dispatched_unverified == 0`，狀態仍是 `dispatched_unacked`。
  - `test_dispatch_alias_and_unknown_driver`（Review Focus 2）：別名「明哥」→ 記成本名；「@路人乙」不在名單 → 記成「路人乙」。
  - `test_forward_without_driver_sets_fleet_only`：小車群派車人轉貼原文、AI 有配到但沒有 @ → `fleet_type == '小車'`，沒有新增車次。
  - `test_reassign_records_previous_driver`：同一張單先派甲、後派乙 → 一趟，`driver == 乙`、`previous_driver == 甲`、`reassigned_via_line == 1`。
  - `test_red_light_dispatch_notifies_once`：有紅燈的單派兩次 → 只有一則 notify。
  - `test_cancelled_order_not_redispatched`：已取消的單 → 不動，note 有寫原因。
  - `test_board_edit_of_verified_order_still_reverts`：已核對、`dispatched_unverified=0` 的單被看板改到亮紅燈 → 照舊回到 `pending_verify`（舊行為不變）。
  - `test_dispatcher_reply_counts_drivers`：三行 `@` 開頭 → reply 文字含「（3 位司機）」。
- [ ] **Step 2:** 跑測試，Expected：FAIL。
- [ ] **Step 3:** 實作。
- [ ] **Step 4:** 跑 `pytest`，Expected：全部 PASS（看板原本的交接、核對測試也要過）。
- [ ] **Step 5:** Commit：`feat: LINE 派車配對寫入看板`

### Task 10: 【異動】【取消】（F7）

**Files:**
- Modify: `app/bot_router.py`（`change`、`cancel`）、`app/bot_apply.py`、`app/service.py`（拆出 `update_order_in`）
- Create: `tests/test_bot_change.py`

**Interfaces:**
- Produces:
  - `service.update_order_in(conn, order_id: int, data: dict, actor: str) -> None`：不檢查 version，直接用交易內讀到的最新版本（給機器人用）；原本的 `update_order` 照舊檢查 version 後呼叫它。
  - `bot_apply.orders_by_source(conn, message_id: str) -> list[dict]`：`source_message_id = ?` 而且狀態不是 cancelled，依 id 排序。
  - router：文字含 `【異動】` 或 `【取消】`、而且有 `quoted_message_id` → `change` / `cancel`。這條規則要排在 `bot_router.route` 的最前面，也要比看板既有的 `reply_noted` 先判斷。找不到原單 → note「異動：找不到原單」，不建工作、不回覆。
  - `cancel`：每張原單改成 `status='cancelled'`、version +1、寫 audit；有司機的 → notify「#單號 已取消，原本派給 X，記得通知司機」。不是華碩群就 reply「已取消 #單號、…」。
  - `change`：enqueue `change` 工作，`text = 第一張原單的 source_text + "\n\n【異動內容，以這裡為準】\n" + 訊息文字`，`order_ids` 用逗號串起來。不是華碩群就 reply「收到，#單號 更新中」。
  - `bot_apply.handle_change_job(job) -> list[Outgoing]`：`read_orders` → 交易裡 `finish_in` → 第 i 筆結果對到第 i 張原單，只覆蓋**有值**的欄位（同 `applyChange_`），`missing_fields` 照新的結果更新，呼叫 `update_order_in`。有司機的 → notify「#單號 有異動，已派給 X，記得通知司機」。結果比原單少 → 多出來的原單不動。註冊到 `HANDLERS['change']`。

- [ ] **Step 1:** 寫測試：
  - `test_cancel_reply_cancels_all_orders_from_message`：一則訊息建了兩張單，回覆它寫【取消】→ 兩張都 `cancelled`，outbox 有 reply「已取消 #…、#…」。
  - `test_cancel_dispatched_notifies`：已派司機的單被取消 → 有 notify。
  - `test_change_updates_only_read_fields`（Review Focus 4）：兩張原單，AI 只回一筆、而且只有 `delivery_time` 有值 → 第一張只改 `delivery_time`，第二張完全不動。
  - `test_change_wins_over_stale_board_edit`（Review Focus 5）：行政讀到 v1 → 機器人套用異動（變成 v2）→ 行政用 v1 呼叫 `PATCH /api/orders/{id}` → 409，而且 v2 的異動內容還在。
  - `test_change_without_original_logged_only`：回覆一則跟訂單無關的訊息寫【異動】→ 不排工作，note「異動：找不到原單」。
  - `test_asus_group_change_no_reply`：華碩群的【取消】→ 不回覆。
- [ ] **Step 2:** 跑測試，Expected：FAIL。
- [ ] **Step 3:** 實作。
- [ ] **Step 4:** 跑 `pytest`，Expected：全部 PASS。
- [ ] **Step 5:** Commit：`feat: 回覆原訊息異動與取消`

### Task 11: 司機收到／結束（F6）與司機面板資料

**Files:**
- Modify: `app/bot_router.py`（`driver_done`、`driver_ack`）、`app/dispatch.py`、`app/drivers.py`、`app/line_ingest.py`（需要成員名稱時，在交易外先呼叫 `line_send.member_name`）、`app/main.py`（`GET /api/drivers/board`）
- Create: `tests/test_driver_reports.py`

**Interfaces:**
- Consumes: `bot_ai.candidates`、`unassigned.list_unassigned`（Task 13；這個任務先在 `dispatch.py` 用一個內部函式 `_today_unassigned(conn, today)` 查，Task 13 再改成呼叫共用函式）。
- Produces:
  - `bot_ai.DONE_WORDS = re.compile("完成|結束|空車")`；`bot_ai.ACK_WORDS = re.compile(r"^\s*(收到|OK|ok|好的?|了解|👌)\s*[!！。.]*\s*$")`。
  - router：大／小車群裡**不是派車人**的文字，符合 `DONE_WORDS` → `driver_done`；整句符合 `ACK_WORDS` → `driver_ack`。發訊人不在司機名單 → `needs_member_name=True`，用 LINE 暱稱自動建檔（同 `driverName_`）。
  - `dispatch.driver_ack(conn, driver: str, at: str) -> int`：找該司機 `dispatch_message_id` 最新的那一批、狀態還是 `dispatched` 的車次 → `acked`，回傳筆數。不回覆。
  - `dispatch.driver_done(conn, driver: str, text: str, at: str, today: date) -> dict`：先 `drivers.record_report`。在該司機 `trip_date <= today`、還沒完成的車次裡，用 `bot_ai.candidates(text, ...)` 比對：sure 只有一筆，或候選只有一筆 → 那一趟 `completed`（寫 `completed_at`），呼叫 `_sync_order_status_from_trips`。回傳 `{"completed": [order_no], "needs_pick": bool}`；沒對到、或文字只有「空車」時 `needs_pick=True`。不用 AI。
  - 若今天還有未派的單 → reply `程式碼.js:430-431` 的文字（司機名＋最多 5 筆）。
  - `drivers.board_view(today: date) -> list[dict]`：`name, fleet, area, trips_today, last_empty_at, last_report_text, needs_pick, open_trips[{trip_id, order_id, order_no, customer, destination}]`，依最後回報時間排序（新的在前）。

- [ ] **Step 1:** 寫測試：
  - `test_done_with_place_completes_that_trip`：司機有兩趟（測試甲倉、測試乙倉），回「測試乙倉結束」→ 只有乙倉那趟 `completed`，`last_empty_at` 有值。
  - `test_plain_empty_needs_pick`：回「空車」→ 沒有車次被完成，`board_view` 裡 `needs_pick == True`。
  - `test_done_replies_unassigned_today`：今天有 2 張未派的單 → outbox 有一則 reply，含兩張單號。
  - `test_ack_marks_latest_dispatch_batch`：派車後司機回「收到」→ 那一批車次變 `acked`，單變 `in_progress` 或照 `_sync` 的規則變動；不回覆。
  - `test_unknown_driver_auto_created`：把 `line_send.member_name` 換成回傳「測試新司機」→ drivers 表多一列，`line_user_id` 有值。
  - `test_dispatcher_saying_done_is_not_driver_report`：派車人說「完成」→ 不算司機回報。
- [ ] **Step 2:** 跑測試，Expected：FAIL。
- [ ] **Step 3:** 實作。
- [ ] **Step 4:** 跑 `pytest`，Expected：全部 PASS。
- [ ] **Step 5:** Commit：`feat: 司機回報收到與結束`

### Task 12: 華碩 Excel（F1、F3）

**Files:**
- Create: `app/asus_excel.py`、`tests/test_asus_excel.py`
- Modify: `app/bot_router.py`（`asus_excel`、`forwarded_excel`；`needs_media=True`）、`app/line_ingest.py`（這兩種 Decision 也要在交易外先下載附件）

**Interfaces:**
- Produces:
  - `asus_excel.read_trips(data: bytes, cols: dict[str, str], today: date, defer: bool) -> list[dict] | None`：`cols` 的 key 是 `customer/date/place/volume`，值取自設定 `華碩客戶欄/日期欄/地點欄/材積欄`。邏輯照 `asusTrips_` 和 `toDate_`（`程式碼.js:316-344`）：找到表頭列；跳過空白列和含「合計／總計／小計」的列；同一經銷商同一天合成一趟。日期用 `YYYY-MM-DD`；沒有日期欄時用 today，`defer=True` 就順延到下一個工作日（跳過週六日）。回傳每趟 `{customer, date, places: list[str], volume: float, count: int}`。`華碩客戶欄` 沒填或找不到表頭時回 `None`。
  - `asus_excel.upsert_orders(conn, trips, message_id: str, file_name: str) -> list[str]`：用 `source_group_role='華碩' and customer and ship_date and status != 'cancelled'` 找有沒有舊單；有就用 `update_order_in` 更新，沒有就用 `create_order_in` 建一張（`created_by='excel'`、`quantity_text='{volume}才／{count}張'`、`destination` 用 `、` 串起 places、`source_text=file_name`、核對模式規則同 Task 8）。回傳單號，更新的後面加「（更新）」。
  - `asus_excel.apply_forwarded(conn, trips, fleet: str) -> list[str]`：對到的華碩單設定 `fleet_type`。
  - 讀不到欄位 → notify「Excel「檔名」讀不到「設定」寫的欄位名稱，請檢查表頭」（同 `excelFail_`）。

- [ ] **Step 1:** 寫測試（在測試裡用 openpyxl 產生虛構的 xlsx）：
  - `test_read_trips_groups_and_skips_totals`：3 列同一經銷商、1 列「合計」→ 1 趟，`count == 3`，材積加總正確。
  - `test_read_trips_missing_header_returns_none`。
  - `test_defer_to_next_workday`：沒有日期欄、today 是週五、`defer=True` → 日期是下週一。
  - `test_reupload_updates_not_duplicates`：同一份 Excel 貼兩次 → 單數不變，第二次的單號後面有「（更新）」。
  - `test_forwarded_excel_sets_fleet`：派車人把 Excel 轉貼到小車群 → 對到的單 `fleet_type == '小車'`。
  - `test_excel_ingest_end_to_end`：`file_event` 帶 `.xlsx`，把 `_download_media` 換成回傳 bytes → 建出單。
- [ ] **Step 2:** 跑測試，Expected：FAIL。
- [ ] **Step 3:** 實作。
- [ ] **Step 4:** 跑 `pytest`，Expected：全部 PASS。
- [ ] **Step 5:** Commit：`feat: 華碩 Excel 建單與轉貼`

### Task 13: 未派查詢與私訊（F11）

**Files:**
- Create: `app/unassigned.py`、`app/bot_direct.py`、`tests/test_unassigned_direct.py`
- Modify: `app/line_ingest.py`（`source_type == 'user'` 的訊息事件和 follow 事件 → `bot_direct.handle_direct`，`line_events` 狀態 `auto`）、`app/dispatch.py`（`_today_unassigned` 改成呼叫共用函式）、`app/main.py`（`GET /api/unassigned?range=today|tomorrow|upcoming|all`）

**Interfaces:**
- Produces:
  - 「未派」的定義：狀態不是 cancelled／completed／archived，而且沒有任何一趟車次有司機。
  - `unassigned.list_unassigned(conn, date_from: date | None, date_to: date) -> dict`：key 依序是 `還沒轉到大、小車群`（`fleet_type` 未指定）、`大車群，還沒指定司機`、`小車群，還沒指定司機`、`日期不明，請確認`（`ship_date` 是空的；只有 `date_from is None` 時才列）。值是 `list[dict(order_id, order_no, ship_date, pickup_time, customer, origin, destination, quantity_text, urgent, missing_fields)]`，依日期和時間排序。
  - `unassigned.parse_query(text: str, today: date) -> tuple[date | None, date, str]`：規則照 `unassignedReport_`（`程式碼.js:517-526`），包含「12 月問 1/5 → 明年」。
  - `unassigned.format_report(label: str, groups: dict, ai_pending: int) -> str`：文字格式照 `程式碼.js:534-548`，「請看試算表」改成「請看看板」。
  - `bot_direct.handle_direct(n: dict) -> list[Outgoing]`：權限是 `派車人ID` ∪ `提醒對象ID`。`狀態` → 回覆「Bonsai 有沒有開、AI 排隊 N 則（最早 HH:MM）、最近一天失敗 N 則、中繼站最後拉取時間」；`未派|沒派|待派|還有|哪些` → 回覆未派報告；其他 → 回覆說明（`程式碼.js:512`，把「AI 電腦」改成「AI」）；沒有權限 → 回覆「只提供公司內部查詢」。
- [ ] **Step 1:** 寫測試：
  - `test_parse_query_variants`：`今天未派`、`明天未派`、`後天`、`12/9 未派`；today=2026-12-03 時「1/5 未派」→ 2027-01-05。
  - `test_unassigned_groups`：未指定車隊、大車沒司機、小車沒司機、沒有日期各一張，再加一張已派的 → 四組各一筆，已派的不在裡面。
  - `test_direct_unassigned_reply`：派車人私訊「未派」→ 一則 reply，含「還有 4 趟沒派」。
  - `test_direct_not_allowed`：陌生人私訊 → reply「只提供公司內部查詢」。
  - `test_direct_mentions_ai_pending`：佇列有 2 則 pending → 報告結尾含「還有 2 則訊息 AI 正在讀」。
  - `test_unassigned_api`：`GET /api/unassigned?range=today` 回傳四組。
- [ ] **Step 2:** 跑測試，Expected：FAIL。
- [ ] **Step 3:** 實作。
- [ ] **Step 4:** 跑 `pytest`，Expected：全部 PASS。
- [ ] **Step 5:** Commit：`feat: 未派查詢與私訊`

### Task 14: 排程、提醒、每日總表、自動結案、清理（F4、F5、F9、spec 5.6.1、5.11）

**Files:**
- Create: `app/scheduler.py`、`app/reminders.py`、`tests/test_scheduler_reminders.py`
- Modify: `app/dispatch.py`（`auto_close_past`）、`app/main.py`（lifespan 啟動排程）

**Interfaces:**
- Produces:
  - `reminders.remind_today(today) -> list[Outgoing]`、`remind_upcoming(today)`、`check_asus(today)`（週末回 []）、`daily_summary(today) -> None`（寫 `daily_summaries`）、`cleanup(today) -> None`（`line_events` 和 `line_outbox` 保留 90 天、`ai_jobs` 的 done 保留 7 天）。訊息文字照 `程式碼.js:476-501`；沒有內容就回 []。提醒都用 notify。
  - `dispatch.auto_close_past(today: date) -> int`：`trip_date < today`、狀態是 dispatched／acked／in_transit、有司機的車次 → completed（actor `自動結案（日期已過）`）。母單的車次全部完成 → `status='completed'`，不用先核對；沒核對的在 audit 加註「未核對即結案」。日期已過但沒有司機的不動。
  - `scheduler.JOBS`：`(name, setting_key 或固定時間, weekdays_only: bool, fn)`：`remind_today`←`時間_今日未派`、`snapshot`←`時間_收單快照`（呼叫 `service.capture_1630_snapshot('排程')`）、`check_asus`←`時間_華碩核對`（只在平日）、`remind_upcoming`←`時間_未來未派`、`daily_summary`←`時間_每日總表`、`auto_close`←固定 `03:00`、`cleanup`←固定 `03:10`（只在週日）。
  - `scheduler.tick(now: datetime) -> list[str]`：回傳這次執行的工作名稱。規則：今天還沒跑過（看 `scheduler_runs`），而且 `時間 ≤ now < 時間 + 10 分鐘` → 執行並記錄；已經超過 10 分鐘還沒跑 → 只記錄、不執行（錯過不補發）。工作丟例外 → 寫 log，仍然記成已跑。
  - `scheduler.start()`、`stop()`：每 30 秒呼叫一次 `tick(clock.now())`，有產生 Outgoing 就 `line_send.deliver`。
- [ ] **Step 1:** 寫測試：
  - `test_tick_runs_once_in_window`：07:31 tick → 跑 `remind_today`；07:35 再 tick → 不再跑。
  - `test_missed_job_not_backfilled`：09:00 第一次 tick → `remind_today` 沒跑，但 `scheduler_runs` 有記錄。
  - `test_check_asus_weekend_silent`。
  - `test_remind_today_lists_overdue_and_no_date`：昨天沒派的單＋沒日期的單都在文字裡；沒有任何未派 → []。
  - `test_auto_close_only_dispatched_past_trips`：昨天已派 → completed、母單 completed；昨天沒派 → 不動；明天的回程 → 不動。
  - `test_snapshot_job_creates_snapshot`：16:30 tick → `snapshots` 多一列。
  - `test_reminder_time_setting_respected`：`時間_今日未派='08:00'` → 07:31 不跑、08:01 跑。
- [ ] **Step 2:** 跑測試，Expected：FAIL。
- [ ] **Step 3:** 實作。
- [ ] **Step 4:** 跑 `pytest`，Expected：全部 PASS。
- [ ] **Step 5:** Commit：`feat: 定時提醒、快照、每日總表與自動結案`

### Task 15: AI 正確率統計（spec 5.8）

**Files:**
- Create: `app/ai_stats.py`、`tests/test_ai_stats.py`
- Modify: `app/service.py`（`verify_order` 呼叫 `record_order_review`；`update_trip` 改掉 `assigned_by='line'` 車次的司機時呼叫 `record_dispatch_correction`）、`app/main.py`（`GET /api/stats/ai-accuracy?days=7`）

**Interfaces:**
- Produces:
  - `COMPARED_FIELDS = ("customer", "origin", "destination", "ship_date", "pickup_time", "delivery_date", "delivery_time", "quantity_text", "note", "urgent")`。
  - `record_order_review(conn, order_row: dict, actor: str) -> None`：只處理 `created_by='ai'`、而且這張單還沒有 `kind='order'` 的紀錄（只算第一次核對）。比對 `ai_original_json` 和目前的值（字串去掉前後空白再比），寫 `ai_reviews`：`changed_fields` 是逗號分隔的欄位名，`after_dispatch = dispatched_unverified`。
  - `record_dispatch_correction(conn, trip: dict, new_driver: str, actor: str) -> None`：寫一列 `kind='dispatch'`。
  - `accuracy(days: int) -> dict`：`{"orders": {"reviewed", "unchanged", "unchanged_pct", "by_field": [{"field","label","count"}]（依次數由多到少）}, "dispatch": {"matched", "corrected", "corrected_pct"}}`。`matched` 是期間內 `assigned_by='line'` 的車次數。欄位的中文名稱：客戶、取貨地點、交貨地點、取貨日期、取貨時間、交貨日期、交貨時間、貨量、注意事項、急單。
- [ ] **Step 1:** 寫測試：
  - `test_unchanged_verify_counts_as_correct`：AI 建單後直接核對 → `unchanged_pct == 100`。
  - `test_edited_fields_counted`：改了 `delivery_time` 再核對 → `by_field[0].field == 'delivery_time'`。
  - `test_only_first_verify_counted`：同一張單核對兩次 → `reviewed == 1`。
  - `test_manual_orders_ignored`：看板手動建的單核對 → 不算。
  - `test_dispatch_correction`：機器人派甲，看板 `update_trip` 改成乙 → `corrected == 1`。
- [ ] **Step 2:** 跑測試，Expected：FAIL。
- [ ] **Step 3:** 實作。
- [ ] **Step 4:** 跑 `pytest`，Expected：全部 PASS。
- [ ] **Step 5:** Commit：`feat: AI 讀單與配對正確率統計`

### Task 16: 看板畫面：未派清單、司機面板、AI 狀態、卡片新欄位

**Files:**
- Modify: `static/index.html`、`static/app.js`、`static/styles.css`、`app/line_format.py`（`STATUS_LABELS` 加 `cancelled: '已取消'`）、`app/service.py`（`_hydrate_order` 帶出新欄位與標籤）
- Test: `tests/test_ui_payloads.py`（API 輸出）＋瀏覽器手動檢查

**Interfaces:**
- Consumes: `GET /api/unassigned`、`GET /api/drivers/board`、`GET /api/health`（`ai_queue`）、`GET /api/ai/jobs?status=error`、`POST /api/ai/jobs/{id}/retry`、`PATCH /api/trips/{id}`（完成車次，已有）。
- Produces: `_hydrate_order` 多回傳 `tags: list[str]`，可能的值：`急單`、`缺資料：…`、`尚未核對`（`dispatched_unverified=1 and verified=0`）、`換司機，請確認原司機已知道`（任一車次 `reassigned_via_line=1`）、`AI 建單`。

- [ ] **Step 1:** 寫 `tests/test_ui_payloads.py`：
  - `test_hydrated_order_tags`：一張已派但沒核對、急單、改派過的單 → `tags` 包含這三種。
  - `test_cancelled_not_on_board_default_list`：`GET /api/orders` 預設不列已取消的單；`?status=cancelled` 才列。
- [ ] **Step 2:** 跑測試，Expected：FAIL。實作後端部分，再跑一次，Expected：PASS。
- [ ] **Step 3:** 前端：
  - KPI 列旁邊加「未派」區塊，顯示「今天和之前 N／明天 N／未來 3 天 N」，點下去開抽屜，內容分四組（同 `unassigned` 的 key）。
  - 「司機面板」按鈕：列表顯示 `board_view` 的欄位；`needs_pick` 的司機顯示「回報結束，請點選完成哪一趟」，每趟一個「完成」按鈕（呼叫 `PATCH /api/trips/{id}`、`status: completed`）。
  - 頂部 AI 燈號改成「AI 在線／離線，排隊 N，錯誤 N」；點錯誤數開清單，每筆有「重試」按鈕。
  - 卡片顯示 `pickup_time`、`delivery_date`、`delivery_time`、`quantity_text`、`tags`。新增「已取消」頁籤。
  - 每 8 秒的同步沿用 `/api/sync/token`；`sync_token` 要把 `ai_jobs` 和 `drivers` 的最後更新時間也算進去。
- [ ] **Step 4:** 用 `preview_start` 開看板（`TAISONG_DEMO_MODE=1`），用 LINE 收件匣的示範模擬造幾筆資料，逐一點過上面的功能，console 不可以有錯誤。手機寬度（375px）下也要能用。
- [ ] **Step 5:** 跑 `pytest`，Expected：全部 PASS。Commit：`feat: 看板加入未派清單、司機面板與 AI 狀態`

### Task 17: 設定頁、司機管理、正確率頁、「我是誰」

**Files:**
- Modify: `static/index.html`、`static/app.js`、`static/styles.css`

**Interfaces:**
- Consumes: `/api/settings`、`/api/drivers`、`/api/stats/ai-accuracy`、`PATCH /api/line/groups/{group_id}`（已有）、`/api/line/outbox`。

- [ ] **Step 1:** 「我是誰」：第一次打開看板時跳出選單，選項是 `drivers` 以外的固定名單＋「其他（自己輸入）」。選擇存在 `localStorage['taisong_actor']`，所有 API 呼叫的 `actor` 都用它（現在預設寫死的是「內勤調度員」）；頂部顯示名字，可以點來切換。讀寫 localStorage 要包 try/catch，讀不到時退回「內勤調度員」。
- [ ] **Step 2:** 設定頁：列出 `GET /api/settings` 的每一項和說明。`核對模式`、`LINE發話`、`華碩建單來源`、`華碩日期順延` 用下拉選單，其他用文字框，存檔呼叫 `PUT`。`LINE發話` 切到「開啟」前要跳出確認框：「打開後機器人會真的在 LINE 群組回話和推播，確定？」。
- [ ] **Step 3:** 司機管理頁：表格可以新增和編輯（姓名、別名、LINE 使用者ID、車隊、常跑區域、啟用）。
- [ ] **Step 4:** 群組角色下拉選單加上「華碩」。LINE 收件匣加一個「發話紀錄」頁籤，顯示 `line_outbox`。
- [ ] **Step 5:** 正確率頁：7／14／30 天切換；顯示「AI 建單 N 張，沒改就確認 N 張（N%）」、欄位被改次數排行、派車配對被改正的比例。
- [ ] **Step 6:** 在瀏覽器逐一操作：改設定後重新整理還在、新增司機、切換「我是誰」之後核對一張單，詳情的時間軸顯示新名字、正確率頁數字正確。console 不可以有錯誤。
- [ ] **Step 7:** 跑 `pytest`，Expected：全部 PASS。Commit：`feat: 設定、司機管理、正確率頁與操作者選擇`

### Task 18: Windows 啟動器與開機自動啟動（spec 5.12）

這個任務只做「在這台電腦開機就能跑」的部分。spec 5.12 裡給台崧電腦用的一鍵安裝程式（下載免安裝版 Python、比對校驗碼、輸入金鑰等），**等決定好正式電腦再做**，因為要裝在哪台、模型怎麼送過去都還沒決定。這件事寫進 Task 20 的 `docs/上正式環境.md`，當作待辦。

**Files:**
- Create: `launcher.py`、`start_board.bat`、`local_settings.env.example`、`tools/register_autostart.ps1`、`tools/unregister_autostart.ps1`、`tests/test_launcher.py`
- Modify: `app/main.py`（啟動時載入 `local_settings.env`）

**Interfaces:**
- Produces:
  - `local_settings.env`（不進 git）：`LINE_RELAY_URL`、`LINE_RELAY_KEY`、`LINE_CHANNEL_ACCESS_TOKEN`、`TAISONG_DEMO_MODE=0`、`BONSAI_*`、`HOST`（預設 `0.0.0.0`）、`PORT`（預設 `8090`）。`app/local_config.py: load(path) -> dict`：讀 `KEY=VALUE` 格式，空行和 `#` 開頭的行略過，已經存在的環境變數不覆蓋。
  - `launcher.py`：參考機器人的 `launcher.py`。先啟動 `start_bonsai.bat`，等 `/health` 回應（最多 120 秒；逾時仍繼續，看板會顯示 AI 離線），再啟動 `uvicorn app.main:app --workers 1`。任一個程序結束就等 10 秒後重開；1 分鐘內連續當掉 5 次 → 等 10 分鐘。輸出寫到 `logs/launcher.log`，超過 5 MB 就換新檔。
  - `start_board.bat`：雙擊用 `.venv\Scripts\python launcher.py` 啟動。
  - `register_autostart.ps1`：建立使用者層級的排程工作 `TaisongBoard`，登入時執行 `start_board.bat`，不需要系統管理員權限。
- [ ] **Step 1:** 寫 `tests/test_launcher.py`：`test_local_config_does_not_override_env`、`test_local_config_skips_comments`、`test_restart_backoff`（把重開邏輯抽成 `next_delay(crash_times: list[float], now: float) -> float` 來測：前 4 次當掉回 10，1 分鐘內第 5 次回 600）。
- [ ] **Step 2:** 跑測試，Expected：FAIL。實作後再跑，Expected：PASS。
- [ ] **Step 3:** 手動驗證：雙擊 `start_board.bat` → 瀏覽器開 `http://127.0.0.1:8090` 能看到看板，AI 燈號是綠的；在工作管理員結束 llama-server → 10 秒內自動重開；執行 `register_autostart.ps1` → 工作排程器裡有 `TaisongBoard`。
- [ ] **Step 4:** 跑 `pytest`，Expected：全部 PASS。Commit：`feat: Windows 啟動器與開機自動啟動`

### Task 19: 測試群組並行試跑（spec 7「測試階段」）

這個任務需要使用者操作 Cloudflare 和 LINE Developers，依照下面步驟逐步帶使用者做。

**Files:**
- Modify: `relay/wrangler.toml`（`name`、D1 `database_id`）
- Create: `docs/試跑紀錄.md`

- [ ] **Step 1:** 帶使用者在 `relay/` 執行 `npx.cmd wrangler login`、`npx.cmd wrangler d1 create taisong-line-inbox`，把 database_id 填進 `wrangler.toml`，再跑 `npx.cmd wrangler d1 execute taisong-line-inbox --remote --file=schema.sql`。
- [ ] **Step 2:** 設定祕密：`CHANNEL_SECRET`（跟舊機器人用同一組，由使用者自己貼上）、`RELAY_PULL_KEY`（產生一組亂數，同時寫進 `local_settings.env` 的 `LINE_RELAY_KEY`）、`SHADOW_GAS_URL` = `https://line-dispatch-relay.line-dispatch-relay.workers.dev/line`。然後 `npx.cmd wrangler deploy`，跑 `node relay/test_relay.mjs` 確認通過。
- [ ] **Step 3:** 請使用者到 LINE Developers 把 Webhook URL 改成新中繼站的 `/line`，按 Verify。在測試群組貼一句話，確認：看板的 LINE 收件匣有出現、舊試算表的「訊息紀錄」也有出現（代表 shadow 轉送成功）。
- [ ] **Step 4:** 看板設定：4 個測試群組填好角色、`派車人ID`、`提醒對象ID`、司機名單；`LINE發話` 維持「關閉」。
- [ ] **Step 5:** 照機器人 README「LINE 實測」那張表，在測試群組貼各種虛構訊息，並排比對看板和試算表的結果，每一項都記在 `docs/試跑紀錄.md`（訊息類型、舊系統結果、新系統結果、是否一致）。
- [ ] **Step 6:** 不一致的地方，每一項開一個修正（先寫重現的測試，再修）。全部一致之後跟使用者確認，再打開 `LINE發話`、拿掉 `SHADOW_GAS_URL`（`npx.cmd wrangler secret delete SHADOW_GAS_URL`），請使用者停掉 Apps Script 的觸發。
- [ ] **Step 7:** Commit：`docs: 測試群組並行試跑紀錄`

### Task 20: 文件

**Files:**
- Modify: `README.md`
- Create: `docs/上正式環境.md`

- [ ] **Step 1:** 改寫 `README.md`，給維護的人看（風格同機器人的 README）：架構圖（LINE → 中繼站 → 看板／Bonsai）、資料夾說明、安裝開發環境（Python venv、llama.cpp、模型，引用 `docs/bonsai.md`）、怎麼跑測試、功能一覽（F 編號對到新的模組）、設定項說明、金鑰放哪裡、踩過的坑（沿用機器人 README 裡仍然適用的部分，加上 Task 2、Task 19 遇到的問題）。
- [ ] **Step 2:** `docs/上正式環境.md`：依 spec 7「上正式環境」的 4 個步驟，寫成可以照著做的清單；開頭列出待辦「給正式電腦用的一鍵安裝程式（spec 5.12）」。
- [ ] **Step 3:** 跑 `pytest`，Expected：全部 PASS。Commit：`docs: 合併後的維護說明與上線清單`
