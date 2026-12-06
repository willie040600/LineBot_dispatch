# 台崧派車看板（含 LINE 派車機器人）

台崧物流的派車系統：行政在 LINE 群組貼叫車訊息，系統自動建單；老闆在大／小車群 @司機 派車，系統自動把司機對到訂單，並在該派沒派的時候提醒。大家用網頁看板看和改，資料存在辦公室電腦的 SQLite。訂單內容只在公司自己的電腦上用本地 AI（Bonsai 27B）讀，不送到外部 AI 公司。

這個專案是兩套東西合併的結果：原本的內網派車看板（FastAPI + SQLite），加上原本的派車機器人（Google 試算表 + Apps Script + Ollama）。**Google 試算表、Apps Script、Ollama 都已經拿掉**，機器人的功能全部改在看板程式裡跑。設計理由與取捨看 [`docs/superpowers/specs/2026-12-03-line-bot-board-merge-design.md`](docs/superpowers/specs/2026-12-03-line-bot-board-merge-design.md)。

> 這份文件是給**維護和修改程式的人**看的。要把系統搬到台崧正式環境，看 [`docs/上正式環境.md`](docs/上正式環境.md)。

---

## 目錄

1. [第一天：6 步上手](#第一天6-步上手)
2. [整體架構](#整體架構)
3. [資料夾](#資料夾)
4. [安裝開發環境](#安裝開發環境)
5. [啟動、停止、自動啟動](#啟動停止自動啟動)
6. [日常修改流程](#日常修改流程)
7. [怎麼跑測試](#怎麼跑測試)
8. [功能一覽](#功能一覽)
9. [設定項說明](#設定項說明)
10. [金鑰放哪裡](#金鑰放哪裡)
11. [使用上要知道的行為](#使用上要知道的行為)
12. [踩過的坑](#踩過的坑)
13. [重要的網址](#重要的網址)

---

## 第一天：6 步上手

1. 照[安裝開發環境](#安裝開發環境)裝好 Python、套件、Node.js，並照 [`docs/bonsai.md`](docs/bonsai.md) 把 Bonsai 的執行檔和模型放好（沒有顯示卡也能開發，AI 相關功能會顯示離線）。
2. 跑一次測試，全部通過就代表環境好了：
   ```powershell
   .venv\Scripts\python -m pytest -q -p no:cacheprovider
   ```
   Bonsai 正在 8088 跑的時候，`test_v15_local_ai_toggle_endpoints_handle_missing_assets_cleanly` 這一個會失敗，是已知的環境問題，不是程式錯誤（見[怎麼跑測試](#怎麼跑測試)）。
3. 複製設定檔範本（`local_settings.env` 不進 git，金鑰只放在那裡）：
   ```powershell
   Copy-Item local_settings.env.example local_settings.env
   ```
4. 雙擊 `start_board.bat`（開 Bonsai 加看板），打開 http://127.0.0.1:8090 。
5. 在看板右上角按「⚙ 設定與管理」，看看「設定」「司機管理」「AI 正確率」三個分頁長什麼樣子。
6. 平常開發**不要**設 `LINE_RELAY_URL`／`LINE_RELAY_KEY`，只跑測試和示範資料就好。
   > ⚠ **同一個中繼站同一時間只能有一台看板在拉**：中繼站是「誰先拉到誰收下並刪掉」，兩台看板同時接同一個中繼站，LINE 訊息會被兩邊搶著拉、各收到一部分，兩邊的看板都會缺單。要測 LINE，先請負責人把正在用的看板關掉，或自己另外部署一個中繼站、接另一個 LINE channel（建議後者，步驟見 [`docs/組員測試指南.md`](docs/組員測試指南.md)）。

   要試 LINE 的部分（確定沒有別台看板在拉之後），向專案負責人私下拿 `LINE_RELAY_KEY` 和 `LINE_CHANNEL_ACCESS_TOKEN`（見[金鑰放哪裡](#金鑰放哪裡)；不要貼在群組或寫進程式），並請他邀你進 4 個測試群組（測試-專車、測試-大車、測試-小車、測試-華碩）、把你的 LINE 使用者 ID 加進設定的「派車人ID」。你的 ID 怎麼找：在測試群組說一句話，打開 http://127.0.0.1:8090/api/line/inbox?status=all ，找到你那則訊息的 `user_id`。

---

## 整體架構

```mermaid
flowchart LR
  L[LINE 群組／私訊] -->|webhook| R[中繼站<br/>Cloudflare Workers + D1]
  R -->|看板每 10 秒拉取<br/>處理完才確認刪除| B
  subgraph PC [辦公室 Windows 電腦，launcher.py 顧著]
    B[看板 FastAPI :8090] <--> D[(SQLite<br/>data/taisong.db)]
    B --> Q[AI 工作佇列]
    Q -->|JSON schema| A[Bonsai 27B<br/>llama-server :8088]
    S[排程執行緒] --> B
  end
  B -->|回覆、推播<br/>設定「LINE發話」開啟才真的送| L
  U[行政、調度的瀏覽器] --> B
```

| 元件 | 放在哪 | 做什麼 |
| --- | --- | --- |
| **中繼站** `relay/` | Cloudflare Workers + D1（免費方案） | 收 LINE webhook、驗簽章、事件寫進 D1 成功才回 200（寫入失敗回 500，LINE 會重送）。看板來拉（`GET /inbox/pull`），處理完才確認刪除（`POST /inbox/ack`）；沒有自動過期，電腦關機幾天也不會漏訊息。不跑 AI、不回覆 LINE。 |
| **看板** `app/`、`static/` | 辦公室 Windows 電腦（單一程序，`--workers 1`） | 網頁看板、資料庫、護欄，另外有三條背景執行緒：拉取中繼站（`line_relay`）、AI 工作佇列（`ai_jobs`）、排程（`scheduler`）。訊息分類全是固定規則，不跑 AI；需要 AI 的才排進佇列。 |
| **Bonsai** | 同一台電腦，`llama-server` 只聽 `127.0.0.1:8088` | 讀叫車訊息、派車配對、手動建單的 AI 草稿。一次只處理一件（`--parallel 1`）。沒開的時候工作排隊，不丟。 |
| **啟動器** `launcher.py` | 同一台電腦 | 顧著 Bonsai 和看板兩個程序，當掉 10 秒後重開（1 分鐘內連續當掉 5 次，改等 10 分鐘再開），寫 `logs/launcher.log`。 |

為什麼看板必須單一程序：多個程序會重複拉同一批 LINE 事件、重複排 AI 工作。為什麼 AI 不放雲端：客戶要求訂單內容不外流。

---

## 資料夾

| 路徑 | 內容 |
| --- | --- |
| `app/` | 看板後端與機器人邏輯，模組分工見下表 |
| `static/` | 前端：`index.html`、`app.js`、`styles.css`，沒有外部依賴（內網斷網也能用） |
| `relay/` | 中繼站：`src/index.js` 是全部程式，`schema.sql`（D1 資料表）、`wrangler.toml`、`test_relay.mjs`（測試）、`README.md`（部署步驟） |
| `launcher.py` | 啟動器 |
| `start_board.bat` | 雙擊啟動（啟動器 → Bonsai + 看板）。純 ASCII，原因見[踩過的坑](#踩過的坑) |
| `start_bonsai.bat` | 單獨啟動 Bonsai（`llama-server` 的參數都在這裡） |
| `tools/register_autostart.ps1`、`tools/unregister_autostart.ps1` | 登錄／移除「登入時自動啟動」的排程工作 `TaisongBoard` |
| `tools/eval_orders.py` | 讀單準確度評估（用真的 Bonsai，不碰資料庫、不送 LINE） |
| `tools/bonsai_smoke.py` | Bonsai 冒煙測試（文字、圖片各送一次，量時間和顯示記憶體） |
| `tests/` | pytest 測試；`tests/fixtures/order_messages.json` 是 14 則**虛構**叫車訊息加標準答案，`bonsai_order_sample.png` 是虛構的叫車單圖片 |
| `docs/bonsai.md` | Bonsai 的檔案來源、SHA-256、啟動參數、實測數字 |
| `docs/試跑紀錄.md` | 測試群組試跑紀錄與試跑中修掉的問題 |
| `docs/上正式環境.md` | 搬到台崧正式環境的清單 |
| `docs/組員測試指南.md` | 組員自己建 LINE 機器人與中繼站、從 LINE 群組完整測試的步驟 |
| `docs/superpowers/specs/` | 合併設計（設計理由與取捨） |
| `recordings/` | 操作教學影片（左 LINE、右看板並排）與字幕：`看板日常操作_…`（叫車 → 核對 → 派車 → 異動 → 取消）、`私訊機器人查未派_…` |
| `field_pack/` | 12 月現場試記包（兩張試記 Excel 與統計腳本），是合併前看板的東西，跟機器人無關 |
| `SPEC.md` | 合併前的看板規格書（5 筆示範情境等），合併後的規格看 `docs/superpowers/specs/` |
| `local_settings.env.example` | 這台電腦自己的設定範本 |

**不進版本庫**（`.gitignore`）：`local_settings.env`（有金鑰）、`data/`（資料庫）、`logs/`、`models/`、`engines/`、`.venv/`、`.superpowers/`、`relay/.wrangler/`。

`app/` 裡各模組：

| 模組 | 做什麼 |
| --- | --- |
| `main.py` | FastAPI 路由；啟動時依序開資料庫、拉取、AI 佇列、排程，關閉時反過來停 |
| `db.py` | SQLite 資料表、交易（WAL）、稽核紀錄、補欄位（`_migrate`） |
| `service.py` | 訂單、車次、核對、換車交接、16:30 快照等看板核心邏輯 |
| `guardrails.py` | 派車前紅黃燈檢核，純規則、不經過 AI |
| `settings.py` | 設定項（取代舊試算表的「設定」分頁） |
| `drivers.py` | 司機名單（取代舊試算表的「司機」分頁） |
| `line_relay.py` | 背景拉取中繼站：拉取 → 收件 → 確認刪除 |
| `line_ingest.py` | 收件：去重、群組角色、防迴圈綁單、進收件匣 |
| `bot_router.py` | 訊息分類（取代舊 `handleMessage_`），固定規則 |
| `ai_jobs.py` | AI 工作佇列（`ai_jobs` 資料表與背景執行緒） |
| `bot_ai.py` | 讀單與派車配對的提示詞、JSON schema、`clean_orders` 後處理（從舊 `worker.py` 搬來） |
| `bot_apply.py` | 把讀單結果建成訂單；【異動】【取消】 |
| `dispatch.py` | @司機 派車套用、司機回「收到」「完成」、每天 03:00 自動結案 |
| `asus_excel.py` | 華碩 Excel 直接讀，不用 AI |
| `bot_direct.py`、`unassigned.py` | 私訊查詢與「未派」清單 |
| `reminders.py`、`scheduler.py` | 定時提醒、每日總表、清理；排程只管「幾點叫誰」 |
| `line_send.py` | 機器人對 LINE 說話的唯一出口：回覆、推播、`LINE發話` 總開關、`line_outbox` 紀錄 |
| `ai_stats.py` | AI 讀單正確率統計 |
| `ai_draft.py` | 連 Bonsai（`chat_json`）、啟停 Bonsai、手動建單的 AI 草稿 |
| `line_format.py` | 看板原本的標準化 LINE 文字與手動單向推播（`LINE_DEFAULT_TO`） |
| `parsers.py`、`textutil.py`、`clock.py`、`seed.py` | 貼文字／Excel 規則解析、文字數字日期工具、台北時間、示範資料 |
| `http_tls.py`、`local_config.py` | 對外 HTTPS 用 Windows 憑證清單、讀 `local_settings.env` |

---

## 安裝開發環境

以 Windows 為例（專案的腳本都是 PowerShell 或 `.bat`）。

**1. 基本工具**

```powershell
winget install --id Python.Python.3.12 -e
```
```powershell
winget install --id OpenJS.NodeJS.LTS -e
```
```powershell
winget install --id Git.Git -e
```
開發時用的是 Python 3.12.10；Node.js 只有部署中繼站（wrangler）和跑 `relay/test_relay.mjs` 要用。

**2. 拿程式碼、建虛擬環境、裝套件**

```powershell
git clone <版本庫網址> LineBot_dispatch
```
```powershell
cd LineBot_dispatch
```
```powershell
python -m venv .venv
```
```powershell
.venv\Scripts\pip install -r requirements.txt
```
`requirements.txt` 沒有釘版本。

**3. 本機 AI（Bonsai 27B，用 llama.cpp 的 `llama-server` 跑）**

照 [`docs/bonsai.md`](docs/bonsai.md) 第 1 節：下載 PrismML 分支的 llama.cpp Windows CUDA 版（含 CUDA 執行階段）解壓到 `engines/llama.cpp/`，把兩個模型檔放到 `models/bonsai-27b/`，核對 SHA-256。一般版 llama.cpp 不一定認得 `Q1_0` 格式，所以用 PrismML 分支。兩個資料夾都不進 git，換電腦要重新下載。路徑不放預設位置的話，用 `local_settings.env` 的 `BONSAI_SERVER_EXE`、`BONSAI_MODEL`、`BONSAI_MMPROJ` 指過去。

裝好之後驗證：另開視窗執行 `start_bonsai.bat`，等到 log 出現 `listening on`，再執行：

```powershell
.venv\Scripts\python tools\bonsai_smoke.py
```

**4. 設定檔**

```powershell
Copy-Item local_settings.env.example local_settings.env
```
各項說明見[設定項說明](#設定項說明)。

**5. 中繼站（要改或重新部署中繼站才需要）**

```powershell
cd relay
```
```powershell
npx.cmd wrangler login
```
部署步驟看 [`relay/README.md`](relay/README.md)；看板端的 `LINE_RELAY_URL`、`LINE_RELAY_KEY` 放 `local_settings.env`。

> **PowerShell 小提醒**：很多公司電腦會擋 `.ps1`，所以指令打 `npx.cmd`，不要打 `npx`；專案的 `.ps1` 用 `powershell -NoProfile -ExecutionPolicy Bypass -File ...` 執行（只對這一次有效，不會改系統設定）。

> **防毒軟體攔截 HTTPS（Avast 等）**：wrangler 連 Cloudflare 時會報憑證錯誤，執行前先設 `$env:NODE_OPTIONS='--use-system-ca'`（只對這個視窗有效）。看板自己已經改用 Windows 憑證清單，不用設。詳見[踩過的坑](#踩過的坑)。

---

## 啟動、停止、自動啟動

**一般啟動**：雙擊 `start_board.bat`。它執行 `launcher.py`，啟動順序是先開 Bonsai，等 `/health` 回應（最多 120 秒，逾時仍繼續，看板會顯示 AI 離線，AI 好了會自動變線上），再開看板。看板預設聽 `0.0.0.0:8090`（同辦公室其他電腦用這台電腦的 IP 連），本機用 http://127.0.0.1:8090 。

**停止**：在啟動器的視窗按 Ctrl+C 或直接關視窗，看板和 Bonsai 會一起結束（Bonsai 的顯示記憶體會釋放）。

**只想開看板、不開 Bonsai**（例如沒有顯示卡）：

```powershell
.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8090 --workers 1
```
這樣啟動沒有啟動器，也不會自動重開；看板的「⚡ 啟動本機 AI」按鈕可以另外開 Bonsai。

**看狀態**：

```powershell
Invoke-RestMethod http://127.0.0.1:8090/api/health | ConvertTo-Json -Depth 5
```
回傳裡有 `bonsai`（AI 線上與否）、`line_relay`（最後拉取時間、錯誤）、`ai_queue`（排隊數與失敗數）、`demo_mode`。Windows PowerShell 5.1 顯示其中的中文會變亂碼（不影響判讀）；要看中文就用瀏覽器直接開同一個網址。

**看 log**：啟動器、看板和 Bonsai 的輸出都在 `logs\launcher.log`（超過 5 MB 換新檔，舊的留成 `launcher.log.1`）：

```powershell
Get-Content logs\launcher.log -Tail 50 -Encoding UTF8
```
log 裡只記設定檔的檔名和筆數，不記內容。

**登入 Windows 時自動啟動**（由使用者自己執行，不需要系統管理員權限，可重複執行）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools\register_autostart.ps1
```
這會登錄排程工作 `TaisongBoard`：這個使用者每次登入時執行 `start_board.bat`。排程開出來的視窗**不要關**，關掉等於看板和 Bonsai 都停了。要立刻啟動：

```powershell
Start-ScheduledTask -TaskName TaisongBoard
```
移除：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools\unregister_autostart.ps1
```
移除不會停掉正在跑的看板。看板或 Bonsai 當掉的自動重開全靠 `launcher.py`；排程工作只負責登入時啟動一次，不會重開任何東西。同一時間只會有一個啟動器：已經在跑時再雙擊 `start_board.bat`，第二個會直接離開。

**Bonsai 歸誰管**：啟動器在跑的時候，Bonsai 歸啟動器管。啟動器給看板的環境變數 `TAISONG_BONSAI_OWNER=launcher`，看板的「啟動本機 AI」按鈕因此完全不會自己開 AI。啟動前和重開前，啟動器都先探測 `/health`：只要有任何 HTTP 回應（200，或模型載入中的 503），就代表已經有人開著，沿用它，**絕不再開第二個 `llama-server`**。

---

## 日常修改流程

開始改之前先 `git pull`，改完、測完再 `git commit`。一次只改一件事，提交訊息用中文寫清楚改了什麼。

**改看板程式（`app/`）**：先寫會失敗的測試，再改，跑[完整測試](#怎麼跑測試)。看板沒有自動重新載入，改完要重開啟動器才會生效（程式重啟時，卡在「處理中」的 AI 工作會自動放回「等著」）。前端 `static/` 改完重新整理瀏覽器。

**改資料表**：欄位要同時寫進 `db.py` 的 `SCHEMA` 和 `_migrate()`（舊資料庫補欄位用）。注意：`SCHEMA` 裡引用新欄位的 `CREATE INDEX` 會在舊資料庫上先失敗，合併前的資料庫就是這樣打不開（見[踩過的坑](#踩過的坑)）。

**改讀單的規則**：優先在 `bot_ai.py` 的 `clean_orders` 加固定規則（值要出自原文，AI 不能自己編），不要先動提示詞。改完用 `tools/eval_orders.py` 跑讀單準確度，要比較前後差異請在**新啟動的** Bonsai 上跑（提示詞快取會讓個別邊界案例翻轉，見 `docs/bonsai.md` 第 7 節）。

**改中繼站**：

```powershell
node relay/test_relay.mjs
```
```powershell
cd relay
```
```powershell
npx.cmd wrangler deploy
```
部署後開即時紀錄，再到 LINE 測試群組貼一則訊息確認：

```powershell
npx.cmd wrangler tail
```

**改啟動器或 `.bat`／`.ps1`**：`launcher.py` 與兩個 `.bat` 要重開啟動器才生效。`.bat` 一律**純 ASCII、CRLF 換行**（`.gitattributes` 已設 CRLF）；要加訊息請用英文。

---

## 怎麼跑測試

| 指令 | 測什麼 | 需要 |
| --- | --- | --- |
| `.venv\Scripts\python -m pytest -q -p no:cacheprovider` | 看板與機器人全部測試（暫存資料庫、假的 AI 與假的 LINE，不連網） | Python 套件 |
| `node relay/test_relay.mjs` | 中繼站簽章驗證、拉取、確認刪除（用記憶體模擬 D1），不需安裝套件 | Node |
| `.venv\Scripts\python tools\bonsai_smoke.py` | Bonsai 冒煙測試：文字、圖片各一次，量時間與顯示記憶體 | Bonsai 已啟動 |
| `.venv\Scripts\python tools\eval_orders.py --url http://127.0.0.1:8088` | 讀單準確度：14 則虛構訊息逐欄比對標準答案 | Bonsai 已啟動 |

說明：

- pytest 目前約 870 個測試，在這台電腦約 3 分半鐘。測試不會讀到這台電腦真正的 `local_settings.env`（`tests/conftest.py` 把 `TAISONG_LOCAL_SETTINGS` 指到不存在的檔案），資料庫都是暫存的。
- **已知會因環境而失敗的測試**：Bonsai 正在 8088 跑的時候，`tests/test_v15.py::test_v15_local_ai_toggle_endpoints_handle_missing_assets_cleanly` 會失敗。原因是 `start_local_bonsai` 偵測到 AI 已經在線，直接回「已在線」，測試預期的是「未安裝模型檔」的錯誤。這不是程式錯誤；要看全部通過，先關掉 Bonsai，或讓測試連不到它（已實測：用下面的指令單跑那一個測試會通過）：
  ```powershell
  $env:BONSAI_API_URL='http://127.0.0.1:9'; .venv\Scripts\python -m pytest -q -p no:cacheprovider tests/test_v15.py::test_v15_local_ai_toggle_endpoints_handle_missing_assets_cleanly
  ```
  跑完在同一個視窗執行 `Remove-Item Env:BONSAI_API_URL`，不然這個視窗之後的指令都會連到錯的 AI 位址。
- 評估腳本在 Git Bash 底下跑要加 `PYTHONIOENCODING=utf-8`。最新結果（試跑最後修正之後）是 **149/154 欄位正確（96.8%）**，記在 `docs/試跑紀錄.md` 的結論；`docs/bonsai.md` 第 7 節的 141/154 是更早之前、讀單規則還沒補強時測的。14 則都是虛構資料，數字看大方向，不代表真實訊息的準確度；正式上線後要用真實訊息再評估。
- 測試資料一律是虛構的客戶、地點、貨量，**不要把真實客戶名稱、電話、地址寫進程式或測試**。

**LINE 實測**（測試群組都只有測試人員和機器人；「LINE發話」開著才會真的看到群組回覆，關著時回覆只出現在「LINE 收件匣 → 發話紀錄」）：

| 在哪 | 貼什麼 | 應該看到 |
| --- | --- | --- |
| 測試-專車 | 叫車訊息（有「客戶」「取貨」「件數」等字） | 群組不回話（專車、華碩群設計上不回話）；AI 讀完後看板多一張單，狀態「待核對」，來源「AI 建單」 |
| 測試-華碩 | 文字彙總（「12/4 材積」加每行一家經銷商的才數、張數） | 每家經銷商一張單，出車日是標題上的日期（設定「華碩建單來源」是「文字」時） |
| 測試-大車／小車（你是派車人） | 轉貼某張單的內容，不 @司機 | 回「✅ 收到派車訊息，配對中」；那張單的車隊設成大車／小車 |
| 測試-大車／小車（你是派車人） | `@司機 客戶名` | 回「✅ 收到派車訊息（N 位司機），配對中」；那張單到「已派」欄，帶「尚未核對」標籤 |
| 測試-專車 | 長按原訊息 → 回覆 →【異動】改交貨時間 | 那張單交貨時間更新、版本 +1；已派司機的話提醒對象收到「有異動，記得通知司機」 |
| 測試-專車 | 長按原訊息 → 回覆 →【取消】 | 那張單變「已取消」 |
| 私訊機器人 | `未派`、`明天未派`、`12/9 未派`、`狀態` | 回未派清單或系統狀態 |
| 測試-大車／小車（非派車人） | `完成` | 記空車時間、對到的車次標完成（試跑時沒有第二個 LINE 帳號扮演司機，這一項還沒實測過） |

測完記得用 LINE 回覆【取消】把測試建的單取消，或把資料庫搬進備份資料夾換新的（做法見[踩過的坑](#踩過的坑)第一列）。

---

## 功能一覽

舊機器人的功能用 F 編號標註，程式註解裡也有，可以直接搜尋（例如 `F7`）。

| 編號 | 功能 | 主要程式 |
| --- | --- | --- |
| F1 | 華碩群、專車群的叫車訊息 → AI 讀 → 建單。華碩可用 Excel（直接讀，不用 AI）或文字，看設定「華碩建單來源」 | `bot_router.route` 分類、`bot_apply` 建單、`asus_excel` |
| F2 | 大／小車群裡非派車人貼的叫車 → 建單，直接標該車隊 | `bot_router`、`bot_apply` |
| F3 | 派車人在大／小車群貼的訊息 → AI 配對：有 @司機 → 已派；只是轉貼 → 設車隊；轉貼華碩 Excel → 對到的華碩單設車隊 | `dispatch`、`bot_ai.match_dispatch`、`asus_excel.apply_forwarded` |
| F4 | 平日 16:45 私訊：下個工作日幾趟、華碩還有哪些沒轉 | `reminders.check_asus` |
| F5 | 07:30 今天和之前沒派的、17:30 未來 3 天沒派的提醒 | `reminders.remind_today`、`remind_upcoming` |
| F6 | 司機在群組說「空車／完成／結束」→ 記空車時間、結掉對得到的車次，回覆今天還沒派的；司機回「收到」→ 確認派車 | `bot_router`、`dispatch.driver_done`、`driver_ack` |
| F7 | 回覆原訊息寫【異動】／【取消】→ 改單或取消 | `bot_router`、`bot_apply` |
| F8 | 專車群的單缺資料 → 私訊貼單的人請他補 | `bot_apply` |
| F9 | 22:00 寫每日總表 | `reminders.daily_summary` |
| F11 | 私訊查詢未派（`未派`、`明天未派`、`12/9 未派`、`狀態`） | `bot_direct`、`unassigned` |
| 沒搬 | F10（AI 電腦離線通知）、F12（worker 心跳、自動更新）：新架構沒有 worker，AI 離線只在看板頂部燈號（含排隊數、錯誤數）和私訊「狀態」顯示，不會推播通知 | — |

**排程**（`scheduler.py`，台北時間；`時間_` 開頭的可以在設定頁改）：

| 時間 | 工作 |
| --- | --- |
| 07:30 | 今天和之前沒派的提醒（`時間_今日未派`） |
| 16:30 | 自動拍收單快照（`時間_收單快照`；網頁按鈕仍保留） |
| 16:45 平日 | 下個工作日趟數和華碩還沒轉的單（`時間_華碩核對`） |
| 17:30 | 未來 3 天沒派的提醒（`時間_未來未派`） |
| 22:00 | 寫每日總表（`時間_每日總表`） |
| 03:00 | 自動結案：車次日期已過、**而且已派司機**的車次標完成；日期已過但沒派司機的不結案，留在未派清單。車次早已全部完成（司機回報結束）、母單卻停在進行中、日期都過了的單也一併結案（換車交接、異動待通知中的不結） |
| 週日 03:10 | 清理：訊息紀錄和發話紀錄留 90 天、完成的 AI 工作留 7 天 |
| 03:20 | 每日備份：資料庫另存 `data\backups\daily_YYYYMMDD.db`，留最新 30 份（先寫 `.partial` 暫存檔，寫完才改名，備份到一半當機不會留下壞檔）。這份備份跟資料庫在同一顆硬碟，硬碟壞了一起不見，記得定期另外複製到隨身碟或雲端 |

錯過的提醒（電腦關機）**不補發**：超過排定時間 10 分鐘就只記錄、不執行，避免開機才收到昨晚的提醒。沒內容就不發。例外是自動結案、清理和每日備份：它們不發訊息，當天錯過了（筆電夜裡睡眠）就在開機後第一次檢查時補跑；週日整天沒開機，清理就等下個週日。「未派」以**趟**計算：一張單有一趟派了司機，其他沒司機的趟照樣列出（多趟的單標「第 N 趟」）。

**AI 的部分**：

- **讀單**：`bot_ai.ORDER_PROMPT` 叫 AI 回固定格式的 JSON（用 JSON schema 限制輸出），之後 `clean_orders` 用程式修正 AI 常犯的錯：亂補時間、把範例字抄進去、「貨已在碼頭」取交貨顛倒、急單判斷；另外加了：華碩彙總用標題上的日期、取貨日與交貨日出自原文寫的月／日、時間欄不收日期、客戶與地點換回原文的寫法（原文找不到像的就標「請核對」）。
- **派車配對**：不是整則丟給 AI。程式先依「@司機」把訊息切段，用客戶名、地點挑候選單，AI 只從候選單裡挑。司機名一律從原文取，不讓 AI 編。
- **AI 工作佇列**：一條背景執行緒依序處理，失敗重試，滿 3 次標 `error`，看板頂部「錯誤 N」可以看並按「重試」。同一個 LINE 事件、同一種工作只會排一次（`UNIQUE(event_id, type)`），重啟不會重排。
- **AI 正確率**：AI 建單時存下欄位原值，行政按「確認核對無誤」時比對改了哪些欄位，「設定與管理 → AI 正確率」看最近 7／14／30 天。這是之後決定要不要從「人工核對」切到「自動放行」的依據。

**看板原本的功能**（合併前就有，細節看 `SPEC.md`）：先登錄取號（`#MMDD-NNN vN`）、派車前紅黃燈檢核（重量加總、件數、日期星期、必填欄位）、四欄看板、多車拆分（母單不早關）、兩階段換車交接、16:30 收單快照與 16:30 後異動追蹤、版本鎖防多人覆蓋（HTTP 409）、單向 LINE 提醒、CSV／XLSX 匯出、稽核軌跡。**示範模式**：`TAISONG_DEMO_MODE` 沒設就是開啟，空資料庫會自動載入 5 筆虛構示範單並顯示「重設示範」按鈕；正式使用要設 `0`。

---

## 設定項說明

### 1. `local_settings.env`（這台電腦自己的設定，在專案根目錄，不進 git）

格式是 `KEY=VALUE`，`#` 開頭的行和空行略過；**已經存在的環境變數優先**（命令列或系統設的蓋過檔案）；值留空等於沒設；**值的後面不要加註解**，註解要單獨一行（值會照原樣讀，行尾的 `#` 會變成值的一部分）。啟動器和看板啟動時都會讀，**改了要重開啟動器才生效**。`TAISONG_LOCAL_SETTINGS` 環境變數可以指到別的路徑（測試用）。

| 項目 | 預設 | 說明 |
| --- | --- | --- |
| `LINE_RELAY_URL`、`LINE_RELAY_KEY` | 空 | 中繼站網址與拉取金鑰。**兩個都填了才會開始拉 LINE 訊息**，沒填看板照常運作 |
| `LINE_POLL_SECONDS` | `10` | 拉取間隔，最小 2 秒 |
| `LINE_CHANNEL_ACCESS_TOKEN` | 空 | 回覆、推播、下載群組圖片與檔案、查群組與成員名稱都要用 |
| `LINE_DEFAULT_TO` | 空 | 只給看板原本的手動「LINE 提醒」按鈕用的發送對象，機器人的發話不看這個 |
| `TAISONG_DEMO_MODE` | `1`（沒設時） | 設 `0` 關掉示範資料與「重設」按鈕。`local_settings.env.example` 裡已經寫 `0` |
| `BONSAI_API_URL` | `http://127.0.0.1:8088` | 看板連 Bonsai 的位址。**設了就以它為準**：啟動器從它取出埠號，蓋掉 `BONSAI_PORT`；沒設時才用 `BONSAI_PORT` 組出來 |
| `BONSAI_SERVER_EXE`、`BONSAI_MODEL`、`BONSAI_MMPROJ` | 空（用 `engines/`、`models/` 底下的預設位置） | `llama-server.exe`、主模型、影像投影模型的完整路徑 |
| `BONSAI_PORT` | `8088` | `start_bonsai.bat` 聽的埠號（有設 `BONSAI_API_URL` 時，啟動器改用那個位址的埠號） |
| `BONSAI_MAX_TOKENS` | 空（用 4096） | 讀單輸出 token 上限；要正整數，設錯就用預設值。改 `--ctx-size`（`start_bonsai.bat`，目前 8192）時一起檢查 |
| `HOST`、`PORT` | `0.0.0.0`、`8090` | 看板聽的位址與埠（啟動器讀） |
| `TAISONG_WEB_PASSWORD` | 空（不設密碼） | 看板密碼。`HOST` 是 `0.0.0.0` 時同一個網路的人都連得到，**正式使用請設**。設了之後，所有改資料的操作（GET/HEAD 以外）和 `/api/line/`、`/api/settings`、`/api/attachments`、`/api/export/` 都要先輸入密碼：瀏覽器跳出帳密視窗，帳號隨便填、密碼填這個。只看看板不用密碼 |

其他環境變數：`TAISONG_DB_PATH`（資料庫路徑，預設 `data\taisong.db`）、`TAISONG_BACKGROUND`（設 `0` 關掉 AI 佇列與排程執行緒，測試用）。`TAISONG_BONSAI_OWNER` 是啟動器自己設給看板的，不要手動設。

### 2. 看板的設定頁（「⚙ 設定與管理 → 設定」，存在資料庫，取代舊試算表的「設定」分頁）

| 項目 | 預設 | 說明 |
| --- | --- | --- |
| `派車人ID` | 空 | 老闆和調度的 LINE 使用者 ID，逗號隔開。他們在大／小車群說的話會被當成派車；也只有他們和提醒對象能私訊查詢 |
| `提醒對象ID` | 空 | 收私訊提醒的人。**每多一個人，每則推播就多算一則**（LINE 免費方案每月 200 則） |
| `華碩建單來源` | `Excel` | `Excel`：華碩只用 Excel 建單，彙總文字只留紀錄；華碩只貼文字時改填 `文字` |
| `華碩客戶欄`、`華碩日期欄`、`華碩地點欄`、`華碩材積欄` | 空 | 華碩 Excel 表頭的欄位名稱。客戶欄必填（拿到 Excel 再填），其他沒有就空著 |
| `華碩日期順延` | `否` | 華碩彙總上的日期就是出車日 → `否`；只有日期是結單日時才填 `是`，出車日順延到下一個工作日 |
| `核對模式` | `人工核對` | `人工核對`：AI 和 Excel 建的單一律進「待核對」，行政按「確認核對無誤」才到「待派車」。`自動放行`：沒有紅燈的單直接到「待派車」，核對人記「自動放行」；有紅燈的、有「請核對」標記的單照樣停在「待核對」 |
| `LINE發話` | `關閉` | 關閉時機器人的回覆和推播只寫進「LINE 收件匣 → 發話紀錄」，不真的送出。試跑與剛上線的前幾天請關閉 |
| `時間_今日未派`、`時間_收單快照`、`時間_華碩核對`、`時間_未來未派`、`時間_每日總表` | `07:30`、`16:30`、`16:45`、`17:30`、`22:00` | 排程時間，24 小時制 HH:MM |

另外兩個要在看板上填的東西：**群組角色**（「📡 LINE 收件匣 → 群組角色設定」，每個群組的名稱和角色：華碩／專車／客戶／大車／小車／忽略；新加入的群組預設「忽略、僅留紀錄」，**沒設角色機器人就不處理**）和**司機名單**（「設定與管理 → 司機管理」：姓名、別名、LINE 使用者 ID、車隊、常跑區域）。

---

## 金鑰放哪裡

| 金鑰 | 放哪裡 | 用途 |
| --- | --- | --- |
| `LINE_RELAY_KEY` | 這台電腦的 `local_settings.env` | 看板向中繼站拉取時帶的金鑰，要和中繼站的 `RELAY_PULL_KEY` **同一組值** |
| `LINE_CHANNEL_ACCESS_TOKEN` | 這台電腦的 `local_settings.env` | 回覆、推播、下載圖片檔案、查名稱 |
| `CHANNEL_SECRET` | Cloudflare Worker 祕密 | 驗證 LINE 簽章 |
| `RELAY_PULL_KEY` | Cloudflare Worker 祕密 | 驗證看板的拉取與確認請求 |

- `local_settings.env` 在 `.gitignore` 裡，由 `app/local_config.py` 讀進環境變數。Cloudflare 的祕密在 `relay/` 資料夾用 `npx.cmd wrangler secret put 名稱` 設定（會叫你貼上值，畫面不顯示）；`npx.cmd wrangler secret list` 可以看有哪些名稱（看不到值）。
- 產生 `RELAY_PULL_KEY`（同時填進 `LINE_RELAY_KEY`）：
  ```powershell
  .venv\Scripts\python -c "import secrets; print(secrets.token_hex(32))"
  ```
- **金鑰絕對不要寫進程式、提交到 git、貼到 LINE／Email／聊天室**。不小心外流就換掉：`CHANNEL_SECRET` 到 LINE Developers 重新發行，再 `wrangler secret put CHANNEL_SECRET`；`LINE_CHANNEL_ACCESS_TOKEN` 到 LINE Developers 重新發行，改 `local_settings.env`；`RELAY_PULL_KEY` 重新產生，中繼站和 `local_settings.env` 兩邊一起改。改完都要重開啟動器。
- **現況提醒**：測試期間用的 `CHANNEL_SECRET` 已經外流（貼在對話紀錄裡），正式上線前要重發，見 `docs/上正式環境.md`。
- 版本庫請維持**私人**。

---

## 使用上要知道的行為

- **「自動放行」不是全部自動**：紅燈一律擋。`MISSING_WEIGHT`（重量完全沒填）是紅燈，所以 AI 建的單沒寫公斤數，即使在自動放行模式也停在「待核對」，要人補重量。
- **華碩 Excel 建的單沒有起點**：Excel 只有經銷商、日期等欄位，沒有取貨地點，所以 `MISSING_ORIGIN`（缺少起點）是紅燈，這種單永遠不會被自動放行，要行政填了起點才能派。
- **LINE 上已經發生的事一律記錄，不被看板的檢查擋下**：老闆在 LINE @司機 派了一張還沒核對、甚至有紅燈的單，看板照樣記錄，單放在「已派」欄、帶黃色「尚未核對」標籤（有紅燈的還會推播提醒對象一次）。看板的檢查只擋「人在看板上的操作」。
- **司機名單會自動長**：非派車人在大／小車群說「完成」「結束」「空車」或整句「收到」「OK」，就會被當成司機自動加進名單（沿用舊機器人的做法）。所以內勤同事在車隊群說了「OK」也會變成「司機」；到「設定與管理 → 司機管理」取消勾選「啟用」，他就不會出現在司機面板。
- **「我是誰」的名單是寫死的**：看板第一次打開時選操作者，選項在 `static/app.js` 最上面的 `ACTOR_CHOICES`（目前是 內勤調度員、行政、調度主管，另有「其他（自己輸入）」）。要增減名字直接改那一行。操作者名字會記在稽核紀錄和核對人欄位。
- **`/api/health` 在 Bonsai 離線時約要 1.4 秒**（探測逾時 1.2 秒），看板每次載入畫面都會打它，所以 AI 沒開的時候看板載入會慢一點，這是正常的。
- **`LINE發話` 關閉時沒有任何東西送出**，包含私訊查詢的回覆；只看得到「發話紀錄」。回覆（reply）不算推播額度，推播（push）才算。
- **補拉的訊息不回覆**：事件收到時間距今超過 50 秒（電腦剛開機補拉）就只記錄，**不回覆也不改用推播**（reply token 已過期，改推播會浪費額度、也會很晚才冒出一句「收到」）。這種訊息仍然有被處理，不要重貼。
- **每日總表只寫進資料表 `daily_summaries`**，看板上目前沒有畫面可以看。

**已知限制（截至這次提交；修掉後請回來改這一段）**：

- 看板只在機器人被加入群組（`join` 事件）時才查群組名稱。機器人原本就在的群組沒有名稱，要到「群組角色設定」自己填名稱和角色。
- 查群組名稱遇到暫時性連線失敗時不會重試，名稱可能一直是空的，同樣手動填。
- 【取消】排在讀單之後時，讀單仍會先發「急單」通知、私訊客戶，下一筆才取消（客戶可能收到一則矛盾的私訊）。
- 從看板新增或修改司機、LINE 自動建司機，都沒有寫稽核紀錄；`PATCH /api/drivers` 送 `"active": null` 會停用司機。

---

## 踩過的坑

| 狀況 | 原因／做法 |
| --- | --- |
| 看板開不起來，錯誤是 `sqlite3.OperationalError: no such column: source_message_id` | `data\taisong.db` 是合併前的舊資料庫。合併後的資料表多了欄位，`init_db` 打不開舊的（索引引用了舊表沒有的欄位）。舊資料不需要搬進新資料庫，但**不要直接刪**：先關掉看板，再把資料庫檔搬進備份資料夾（要查舊單還找得回來）：`New-Item -ItemType Directory -Force data\backups\old_db; Move-Item data\taisong.db, data\taisong.db-wal, data\taisong.db-shm data\backups\old_db -ErrorAction SilentlyContinue`。**看板上的訂單會全部不見**，看板下次啟動會建新的空資料庫 |
| wrangler 報憑證錯誤；看板報 `CERTIFICATE_VERIFY_FAILED` | 防毒軟體（Avast 的網頁防護、郵件防護）會攔截 HTTPS，用自己的根憑證重新簽發，那張根憑證只裝在 Windows 憑證清單裡。wrangler（Node）要先設 `$env:NODE_OPTIONS='--use-system-ca'`。看板（httpx）已經改用 Windows 憑證清單（`app/http_tls.py`，仍完整驗證憑證與主機名稱，**絕不用 `verify=False`**），不用設。正式電腦很可能也有同樣的防毒軟體 |
| LINE 後台按 Verify 回 401 | `CHANNEL_SECRET` 設錯，或貼上時前後多了空白。中繼站比對前會先去掉前後空白，所以多半是值真的錯了：重發 secret 後再 `npx.cmd wrangler secret put CHANNEL_SECRET`，貼的時候小心不要多選到換行 |
| `launcher.log` 裡有「中繼站連線失敗」，或群組回覆沒送出，錯誤是 `getaddrinfo` 11001／11002 | 這台電腦的 DNS 每隔幾分鐘會短暫查不到（有時超過 4 秒）。拉取會自己恢復；回覆連不上 LINE 時會重試，間隔 1、3、6、10 秒（最多再試 4 次；事件收到超過 50 秒就不再回覆，所以等到那時候還連不上就放棄）。建議把這台電腦的 DNS 改成 1.1.1.1 或 8.8.8.8（要使用者自己改網路設定） |
| 機器人被加進群組但沒反應 | 新加入的群組預設角色是「忽略、僅留紀錄」，到「LINE 收件匣 → 群組角色設定」設角色 |
| 專車群貼單，機器人沒回覆 | 正常。專車、華碩群設計上不回話，只有大／小車群會回「✅ 收到」 |
| 大／小車群沒出現 ✅，但「LINE 收件匣 → 發話紀錄」裡那則回覆標「過期未送」（`stale_skipped`） | 事件太舊（電腦剛開機補拉），回覆權杖過期，所以沒送，但訊息有在處理。**不要重貼**，會變兩張單 |
| 叫車訊息沒被建單 | 訊息要有「客戶、取貨、提貨、交貨、到貨、配送、車種、車型、材積、簽單、板數、件數、KG、今日臨時趟」其中一個字（`bot_ai.ORDER_WORDS`）才會交給 AI |
| 【異動】沒反應 | 一定要「回覆」原訊息，而且要寫【異動】或【取消】（含全形括號）。沒按「回覆」直接寫的，機器人不知道是哪一張，不改任何單：訊息進收件匣、通知提醒對象（大／小車群另外回一句教怎麼回覆，華碩群不回話）。原訊息必須是已經建成單的訊息；回覆的是還沒轉單的圖片之類，找不到單，就交回看板原本的收件規則（多半進收件匣待處理） |
| 【取消】沒有取消，訊息進了收件匣 | 原訊息建了好幾張單時，【取消】只取消有點名的：寫客戶名稱（全名或認得出是哪一家的片段）或日期（例如「12/11 那趟」）；整批都不要了寫「全部取消」。一張都對不到、或點名的客戶有好幾趟又沒用日期分開，就一張都不動，進收件匣並通知提醒對象 |
| 派車後同一張單多了一趟車次，卡片亮「另派司機，請確認改派還是加車」 | 另一則派車訊息又派了另一位司機給同一張單：機器人分不出是改派還是加一台車，所以原司機那趟保留、另外新增一趟，並通知提醒對象。打開那張單，在新的那一趟按「是改派」（新司機換到原司機那一趟，多出來的那趟刪掉；記得通知原司機）或「是加車」（兩趟都留）。這張單另外還有好幾趟在跑時看不出要換哪一趟，「是改派」會被擋下，請用「發起兩階段換車」 |
| 派車訊息進了收件匣，備註「沒有發話人 ID」 | 電腦版 LINE 有時不帶發話人 ID，分不出是不是派車人，機器人不自動記司機。到收件匣看過，在看板上派車 |
| 【異動】有套用，但某個欄位沒變 | 機器人建的單，【異動】只寫「這次改的」欄位：AI 重讀時讀到的值跟建單時讀到的一樣、又沒有寫在異動內容裡，就當成原訊息的舊值，不寫（才不會吃掉前一次異動和看板上的更正）。要改回原來的值，把值寫出來，例如「交貨改回 XX倉」「提貨改回 12/10」 |
| 華碩傳的 Excel 讀不到 | 只能讀 `.xlsx`，舊的 `.xls` 讀不了，要另存成 `.xlsx`；設定的欄位名稱要和表頭一致。讀不到時提醒對象會收到通知 |
| Bonsai 回應是空的、JSON 解析失敗 | Bonsai 的聊天模板預設開「思考」，會把 `max_tokens` 全吃光。**思考模式必須維持關閉**：`start_bonsai.bat` 有 `--reasoning off`，`ai_draft.chat_json` 每次請求也帶 `chat_template_kwargs.enable_thinking=false`。自己用別的方式啟動 `llama-server` 時要加這個參數 |
| 顯示記憶體不夠、或 8088 埠被佔用 | 不要同時有兩個 `llama-server`（每個約 5 GB 顯示記憶體）。Bonsai 歸啟動器管：看板的按鈕不會開第二個，啟動器偵測到已經有人開著（含載入中）也會沿用。自己手動執行 `start_bonsai.bat` 之前，先確認啟動器沒有在跑 |
| Bonsai 載入中看板顯示離線 | 模型第一次載入（磁碟冷）要幾十秒，`/health` 這時回 503。啟動器最多等 120 秒，看板會自己變線上 |
| 長訊息讀單被截斷 | 一則 20 趟的華碩彙總光輸出就要約 2060 個 token，所以 `--ctx-size` 是 8192、輸出上限預設 4096（`BONSAI_MAX_TOKENS`） |
| 1-bit 模型讀圖或讀字偶爾有字級錯誤（例如「龜山區」讀成「龜區」） | 模型本身的限制。所以 AI 只填草稿、一定要人核對；`clean_orders` 會把地點與客戶名稱換回原文裡最像的那一段，找不到就標「請核對」，那種單不會自動放行 |
| `.bat` 執行後出現一堆「不是內部或外部命令」 | 繁體中文 Windows 的 cmd 會把 UTF-8 中文字拆壞。`.bat` 一律純 ASCII |
| `cmd /c start_bonsai.bat` 找不到檔案 | 這台電腦設了環境變數 `NoDefaultCurrentDirectoryInExePath=1`，cmd 不會在目前資料夾找檔案。程式裡一律用 `.bat` 的完整路徑呼叫 |
| 公司電腦「已停用指令碼執行」 | 指令打 `npx.cmd`；`.ps1` 用 `powershell -NoProfile -ExecutionPolicy Bypass -File ...` |
| 推播額度用完 | 回覆不算額度，推播才算。少加提醒對象、少排定時提醒，必要時關掉 `LINE發話` |
| 訊息被重複處理、或同一則建出兩張單 | 看板一定要單一程序（`--workers 1`）；LINE 重送、中繼站重送、程式重啟靠 `webhookEventId` 和 `ai_jobs` 的 `UNIQUE(event_id, type)` 去重，不需要人處理 |
| 收件匣出現備註「處理失敗（…），請人工處理」的訊息 | 那則 LINE 事件處理時一直出錯，連續 5 次後看板把它放進收件匣、通知提醒對象，後面的訊息照常處理（不會整條卡住）。看 `logs/` 的錯誤，再手動處理那則訊息 |
| AI 工作變「錯誤」，錯誤寫「本機 AI 連續 5 次處理這則就出錯（/health 正常）」 | 某一則訊息每次都讓 `llama-server` 出錯或崩潰。為了不卡住後面的工作，同一筆累計 5 次就算一次失敗（滿 3 次失敗變錯誤）。看那則原文，必要時手動建單 |
| Windows 排程「當掉自動重開」沒用 | 排程工作沒有設任何重開，只在登入時啟動一次；當掉的重開交給 `launcher.py` |
| 刪掉 `local_settings.env` 後看板全用預設值 | 沒有 LINE 金鑰就不拉訊息、不發話；`TAISONG_DEMO_MODE` 沒設會回到示範模式（空資料庫會自動塞 5 筆示範單） |

---

## 重要的網址

目前是**測試環境**。

| 項目 | 值 |
| --- | --- |
| 看板 | `http://127.0.0.1:8090`（本機）；同辦公室其他電腦用這台電腦的 IP |
| Bonsai | `http://127.0.0.1:8088`（只聽本機） |
| 中繼站 | `https://taisong-line-relay.line-dispatch-relay.workers.dev`（LINE Webhook URL 填 `/line`） |
| Cloudflare Worker／D1 | `taisong-line-relay`／`taisong-line-inbox` |
| 試跑用的 4 個測試群組 | 測試-專車、測試-大車、測試-小車、測試-華碩（角色依序是 專車、大車、小車、華碩） |

試跑的過程與結論看 [`docs/試跑紀錄.md`](docs/試跑紀錄.md)：舊機器人原本只在這 4 個測試群組跑過，沒有正式群組要保護，所以**沒有做新舊並行**，直接替換。舊系統已在 2026-12-06 拆除：Apps Script 觸發程序已刪、專案與試算表移到雲端硬碟垃圾桶，舊中繼站 `line-dispatch-relay` 和重試佇列 `line-events-retry` 已刪，經過見 `docs/上正式環境.md`。
