# 桃園台崧物流｜「先登錄取號、再貼回 LINE」內網派車看板 MVP

專為區域物流車隊日常調度打造的**單機內網派車看板**，免申請固定 IP、免公開伺服器與 LINE Webhook，單台辦公室電腦開機即用。

## 30 秒快速啟動（給組員測試用）

### 1. 下載並安裝套件
```bash
git clone https://github.com/hsieh666/taisong-dispatch-mvp.git
cd taisong-dispatch-mvp
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. 啟動網站
- **Linux / macOS**：
  ```bash
  ./start_mvp.sh
  ```
- **Windows (PowerShell)**：
  ```powershell
  .venv\Scripts\uvicorn app.main:app --host 127.0.0.1 --port 8090
  ```

打開瀏覽器前往 `http://127.0.0.1:8090` 即可試用（若要讓同辦公室其他電腦或手機透過 Wi-Fi 連線，改執行 `HOST=0.0.0.0 ./start_mvp.sh`）。

> **正式環境模式**：啟動時加上 `TAISONG_DEMO_MODE=0`（例如 `TAISONG_DEMO_MODE=0 ./start_mvp.sh`），空資料庫將保持空白（不自動建立示範單），並隱藏全部示範與測試按鈕。

---

## 核心功能與內建 5 筆虛構示範單
> 系統內建的 5 筆示範資料皆為 **100% 虛構匿名範例**，不含任何真實客戶或司機個資。

1. **先登錄取號、再貼回 LINE**：點「＋ 新增派單取號」，可貼上 LINE 文字、上傳客戶 `.xlsx`（支援直接下載內建範例檔測試）、或上傳貨單圖片；建單自動編唯一單號（`#MMDD-NNN v1`），並依核對狀態區分 `【已收單・待核對・尚未派車】`、`【已收單・已核對・尚未派車】` 與 `【台崧派單】`。
2. **派車前自動核對（紅黃燈擋錯）**：
   - `#1201-001`（北區電子廠 A）：明細三筆加總 `4,029 kg`，表頭寫 `3,119 kg` ➔ 紅燈阻擋派車，可在抽屜直接編輯貨物明細修正。
   - `#1201-005`（平鎮物流中心 E）：文字寫 `1板`、明細寫 `1板+1箱`，且 `12/04 (週三)` 實為週五 ➔ 雙紅燈攔截。
3. **多車拆分不早關**：`#1201-002`（中壢工業區倉 B）拆為 `26T 大車`＋`17T 中車`，全數車次完工前母單禁止結案。
4. **兩階段換車防撞單**：`#1201-003`（桃園倉 C）在原司機確認取消前鎖定待命新司機，防止兩台車同時空跑。
5. **16:30 收單快照 ＋ 一鍵產生 17:12 大車／17:30 小車總表**：支援跨車隊支援參照（不重複計算）與事後異動追蹤。
6. **多人改單防覆蓋 ＋ 8 秒自動同步 ＋ 離線備援**：內建版本鎖衝突比對、每 8 秒輕量同步（不覆蓋未存草稿），以及一鍵匯出 `.xlsx` / `.csv`。
7. **可選本機 AI 讀圖輔助**：若有本機 `1-bit Bonsai 27B` 模型檔（`LINE_BENCH_ASSETS`，預設 `~/line_bench`），可在網頁頂部一鍵啟動／關閉本機 AI；無顯卡或未安裝模型時自動隱藏按鈕並 100% 以規則解析＋手動建單運作。

---

## 📡 LINE 收件匣（選用）

不設定也能照常使用。要讓 LINE 群組訊息自動出現在看板上：

1. 依 [`relay/README.md`](relay/README.md) 把中繼站部署到 Cloudflare（免固定 IP、辦公室不用開對外連線）。
2. 啟動看板時帶入中繼站網址與金鑰：
   ```bash
   LINE_RELAY_URL=https://taisong-line-relay.你的帳號.workers.dev LINE_RELAY_KEY=你的金鑰 ./start_mvp.sh
   ```
   選填：`LINE_POLL_SECONDS`（拉取間隔，預設 10 秒）、`LINE_CHANNEL_ACCESS_TOKEN`（下載群組圖片與檔案）。
3. 打開「📡 LINE 收件匣 → 群組角色設定」，把要收單的群組設為 專車／客戶／大車／小車（新群組預設「忽略、僅留紀錄」）。

運作規則：
- 收件匣的訊息按「一鍵轉成訂單」會帶入草稿，仍走一般建單、自動核對與人工核對流程。
- 看板產生的 `#單號 v版本` 訊息貼回群組時會自動過濾（防迴圈），只綁定到該單，不進收件匣。
- 有人回覆已綁定的訊息（或提到單號），訂單卡片會亮「💬 新 LINE 回覆」，**不會自動改單**，也不會跟正在改單的同事衝突。

> **必須單一程序執行**：`start_mvp.sh` 已固定 `--workers 1`。自行啟動 uvicorn 時請勿加多個 worker，否則會重複拉取。
>
> 示範模式下可在收件匣的「示範模擬」頁籤，不連網體驗叫車進件、防迴圈綁單與客戶回覆改期三種情境。

---

## 12 月現場試記包（`field_pack/`）
- `field_pack/來源批次表.xlsx`、`field_pack/事件例外表.xlsx`：現場兩週試記用 Excel（含下拉選單與自動統計摘要頁）。
- `field_pack/analyze_field.py`：讀取兩張試記表產出統計檢討報告。
- `field_pack/蕭老闆初次拜訪行動單.md`：1 頁現場互動展示腳本。

## 執行自動化測試
```bash
PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  .venv/bin/python -m pytest -q -p no:cacheprovider
```
