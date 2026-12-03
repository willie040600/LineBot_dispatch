# 本機 AI：Bonsai 27B（llama.cpp）驗證紀錄

驗證日期：2026-12-03。結論：**Bonsai 27B 1-bit 模型可以在這台電腦（Windows 11、RTX 5070 Ti Laptop 12 GB、驅動 595.97）用 PrismML 分支的 llama.cpp `llama-server` 跑起來**，文字與圖片都能依 JSON schema 回傳可解析的 JSON。

## 1. 檔案與來源

| 項目 | 內容 |
|---|---|
| 模型來源頁 | https://huggingface.co/prism-ml/Bonsai-27B-gguf（模型卡說明需要 PrismML 的 llama.cpp 分支才認得 `Q1_0_g128` 與混合注意力） |
| 主模型 | `models/bonsai-27b/Bonsai-27B-Q1_0.gguf`，3,803,452,480 bytes<br>SHA-256 `17ef842e47450caeb8eaa3ebfbbab5d2f2278b62b79be107985fb69a2f819aa0` |
| 影像投影模型 | `models/bonsai-27b/Bonsai-27B-mmproj-Q8_0.gguf`，629,246,880 bytes<br>SHA-256 `eb561d41a7bbeb0fcf04883c8af11078ef6cae0a66862a0b68443cfca495269d` |
| llama.cpp 來源 | PrismML 分支發行版 `prism-b12232-f702476`：https://github.com/PrismML-Eng/llama.cpp/releases/tag/prism-b12232-f702476（和原看板 Linux 版 `start_bonsai.sh` 同一個版本） |
| llama.cpp 壓縮檔 | `llama-prism-b12232-f702476-bin-win-cuda-13.3-x64.zip`（218,615,991 bytes）<br>SHA-256 `20601cbf586ca4383b6c0cd9fc8020d24a45b5240da37b445bd01cf4676c5a6c` |
| CUDA 執行階段 | `cudart-llama-bin-win-cuda-13.3-x64.zip`（390,970,417 bytes）<br>SHA-256 `1462a050eb4c684921ba51dcc4cc488a036674c3e73e9945ee705b854808d03e` |
| 解壓位置 | 兩個壓縮檔都解到 `engines/llama.cpp/`（cudart 的 DLL 要和 `llama-server.exe` 放同一層） |
| 版本輸出 | `llama-server.exe --version` → `version: 0.7.0-dev (build 12232, commit f70247610)`，MSVC 19.44 / Windows AMD64 |

`models/` 和 `engines/` 都在 `.gitignore`，不進 git。換電腦時照上表重新下載、解壓、核對 SHA-256 即可。

沒有另外測試官方（非 PrismML）llama.cpp 能不能讀 `Q1_0`；模型卡已說明需要 PrismML 分支，所以直接用它。

## 2. 啟動

```bat
start_bonsai.bat
```

- 預設路徑以 `start_bonsai.bat` 所在資料夾為準；可用環境變數覆蓋：`BONSAI_SERVER_EXE`、`BONSAI_MODEL`、`BONSAI_MMPROJ`、`BONSAI_PORT`（預設 8088）。
- 實際執行的指令（路徑會被展開成完整路徑）：

```text
engines\llama.cpp\llama-server.exe --model models\bonsai-27b\Bonsai-27B-Q1_0.gguf --mmproj models\bonsai-27b\Bonsai-27B-mmproj-Q8_0.gguf --host 127.0.0.1 --port 8088 --alias bonsai-27b --ctx-size 8192 --parallel 1 --n-gpu-layers all --no-context-shift --flash-attn on --cache-type-k q8_0 --cache-type-v q8_0 --image-max-tokens 1024 --ubatch-size 512 --jinja --reasoning off --no-webui
```

- `--ctx-size` 是 **8192**（提示詞加輸出共用）。原本是 4096，但一則 20 趟的華碩材積彙總光輸出就要約 2060 個 token（提示詞約 930 個），4096 時輸出上限只能抓 2048，會被截斷；所以調到 8192，`ai_draft.chat_json` 的 `max_tokens` 預設 4096。要調整輸出上限可設環境變數 `BONSAI_MAX_TOKENS`（正整數，設錯就用預設值）；改 `--ctx-size` 時記得一起檢查。
- 和舊 `start_bonsai.sh` 的差別：拿掉 `--device Vulkan0`（CUDA 版不需要）、拿掉 `--no-mmproj-offload`（舊機器只有 6 GB 顯存才需要，這台 12 GB 不需要），並**新增 `--reasoning off`**（見下）。
- 啟動成功時 log 會出現 `server_on_li: listening on http://127.0.0.1:8088`（這個版本不是寫 `server is listening`），`GET /health` 回 `{"status":"ok"}`。
- `.bat` 是純 ASCII：繁體中文 Windows 的 cmd 會把 UTF-8 中文字拆壞，導致指令被切錯。要加訊息請用英文。
- 用程式啟動時必須用 `.bat` 的完整路徑呼叫（`cmd /c C:\...\start_bonsai.bat`）：這台電腦設了環境變數 `NoDefaultCurrentDirectoryInExePath=1`，`cmd /c start_bonsai.bat` 不會在目前資料夾找檔案，會直接報「不是內部或外部命令」。`app/ai_draft.py` 已照這個寫法。

### 一定要關閉思考模式（`--reasoning off`）

Bonsai 的聊天模板預設開啟「思考」。實測沒關的時候，`max_tokens=768` 全部被 `reasoning_content` 吃光（約 12 秒），`content` 是空字串，JSON 解析必然失敗（`json_schema` 也一樣，沒有擋住）。解法有兩個：

1. 伺服器加 `--reasoning off`（`start_bonsai.bat` 已加）。
2. 或每次請求帶 `"chat_template_kwargs": {"enable_thinking": false}`（`tools/bonsai_smoke.py --no-think` 就是用這個）。

之後任何呼叫這個伺服器的程式，只要是用 `start_bonsai.bat` 啟動的，不必另外處理；若用別的方式啟動伺服器，要用第 2 種。
正式程式用的 `ai_draft.chat_json()` 兩種都做：每次請求都帶 `chat_template_kwargs.enable_thinking=false`，所以不管伺服器怎麼啟動都不會被思考吃光 token。

## 3. `response_format` 寫法（兩種都可用）

文字與圖片都測過，兩種寫法都回傳通過 schema 的合法 JSON：

```python
# 建議用這個（OpenAI 標準寫法）
{"type": "json_schema", "json_schema": {"name": "orders", "schema": ORDER_SCHEMA}}

# 也可用（llama.cpp 擴充寫法）
{"type": "json_object", "schema": ORDER_SCHEMA}
```

`ORDER_SCHEMA` 內容和機器人 `worker.py` 的一樣（`orders` 陣列，每筆有 `customer`、`pickup_date`、`pickup_time`、`pickup_place`、`delivery_date`、`delivery_time`、`delivery_place`、`quantity`、`notes`、`urgent`、`missing`），正式版在 `app/bot_ai.py`，冒煙測試腳本 `tools/bonsai_smoke.py` 另有一份相同的副本。不帶 `response_format` 時，模型會自己發明欄位名稱（例如 `company`、`pickup.date`），所以正式呼叫一律要帶 schema。

## 4. 實測數字

測試方式：`tools/bonsai_smoke.py`，`temperature=0`、`max_tokens=768`、`cache_prompt=false`（不重用 prompt 快取，量的是「每次都是新訊息」的耗時），連跑多次。

| 項目 | 結果 |
|---|---|
| 讀一則文字 | **約 3.5 ~ 3.9 秒**（prompt 209 tokens 約 0.3 ~ 0.45 秒 + 生成 176 tokens 約 3.0 ~ 3.4 秒，約 51 ~ 58 tok/s） |
| 讀一張圖 | **約 3.9 ~ 4.1 秒**（prompt 488 tokens 約 0.7 ~ 0.9 秒 + 生成 176 tokens 約 3.0 ~ 3.1 秒；第一次冷啟動那次 4.7 秒） |
| 顯示記憶體 | 沒開 llama-server 時整張卡 2.27 ~ 2.31 GB（桌面程式占用）；載入後約 7.0 ~ 7.3 GB。**llama-server 約占 4.9 ~ 5.0 GB**，12 GB 卡還剩約 4.9 GB。`--ctx-size 8192` 實測（2026-12-03）：沒開 2195 MiB → 載入後 **7110 MiB** → 跑完 20 趟長訊息後 7118 MiB（整張卡 12227 MiB，用量遠低於 10 GB；伺服器 log 確認 `n_ctx_slot = 8192`），和 4096 時沒有明顯差別 |
| 伺服器啟動 | 檔案已在系統快取時約 3 秒就可連線；經 `ai_draft.start_local_bonsai()` 含健康檢查約 5 秒。第一次（磁碟冷）會久一點，預設等待上限 60 秒 |
| 關閉 | `ai_draft.stop_local_bonsai()`（`taskkill /T /F`）約 1.6 秒，顯存回到 2.3 GB，沒有殘留 `llama-server.exe` |

注意：Windows 的 `nvidia-smi` 看不到單一程式的顯存（顯示 `N/A`），所以上面的顯存是「整張卡」的使用量，llama-server 的占用是前後相減。

## 5. 準確度提醒

測試圖（`tests/fixtures/bonsai_order_sample.png`，自己畫的虛構叫車單）讀出的結果，欄位全部抓對，但把「新竹縣**竹北市**虛構路8號」讀成「新竹縣**新竹北市**虛構路8號」。同一張圖用文字送則完全正確。1-bit 模型讀圖偶爾會有字級錯誤，所以維持原設計：**AI 只填草稿，一定要人工核對**。

## 6. 重新驗證

1. 另開視窗執行 `start_bonsai.bat`，等到出現 `listening on`。
2. 執行 `.venv\Scripts\python tools\bonsai_smoke.py`（加 `--all-formats` 兩種 `response_format` 都試；加 `--no-think` 用於沒帶 `--reasoning off` 的伺服器；`--image 某張.png` 換圖）。全部通過結束碼為 0。
3. 腳本不會啟動或關閉伺服器；用完在 `start_bonsai.bat` 視窗按 Ctrl+C。

測試圖是用 Windows 內建字型畫的虛構內容（「範例貿易股份有限公司」、「範例路100號」等），沒有任何真實客戶資料。

## 7. 讀單準確度（`tools/eval_orders.py`）

評估日期：2026-12-03。方式：`tests/fixtures/order_messages.json` 的 14 則**虛構**叫車訊息（固定格式、KWE 表情格式、一則多趟、貨已在碼頭、今日臨時趟、華碩材積彙總、跨年日期、缺資料、3 則閒聊），每則都走正式的 `bot_ai.read_orders`（`ORDER_PROMPT` 原樣、`temperature 0`、json_schema、思考模式關閉，再經 `clean_orders` 修正），和標準答案逐欄比對（字串去掉空白後完全相同；`missing` 用集合比對）。

```powershell
start_bonsai.bat                                   # 另開視窗，等到出現 listening on
.venv\Scripts\python tools\eval_orders.py --verbose
```

結果（RTX 5070 Ti Laptop 12 GB；以 `--ctx-size 4096` 測得，改成 8192 後在新啟動的伺服器重跑兩次，結果完全相同）：

| 欄位 | 正確 | 正確率 |
|---|---|---|
| customer | 14/14 | 100% |
| pickup_date | 13/14 | 92.9% |
| pickup_time | 11/14 | 78.6% |
| pickup_place | 13/14 | 92.9% |
| delivery_date | 10/14 | 71.4% |
| delivery_time | 12/14 | 85.7% |
| delivery_place | 14/14 | 100% |
| quantity | 14/14 | 100% |
| notes | 14/14 | 100% |
| urgent | 14/14 | 100% |
| missing | 12/14 | 85.7% |
| **全部欄位** | **141/154** | **91.6%** |

- 筆數正確（該回幾筆就回幾筆，閒聊回 0 筆）：14/14；整則完全正確：7/14；AI 錯誤（連不上、輸出壞掉）：0/14。
- 總耗時 37.8 秒，平均每則 2.7 秒（閒聊約 0.6 秒，單趟約 2.2 ~ 3.8 秒，2 趟的一則多趟 4.8 秒，3 趟的華碩彙總 5.2 秒）。
- 答錯的 13 個欄位，依原因分：
  - 原文沒寫交貨日期卻填了取貨日期（違反提示詞第 10 條）：3 個（KWE 表情格式 1、一則多趟 2）。
  - 時間欄填進不是時間的字：5 個（「12/07」1 個、標籤字「提貨」「交貨」4 個）。`fix_time` 只擋「原文裡找不到的時間」，日期字串與標籤字都真的出現在原文，所以擋不住。
  - 年份：2 個。今天 2026/12/03、原文「1/5」，模型寫 2026/01/05，沒有照第 1 條改成明年（取貨日期、交貨日期各 1）。
  - `missing`：2 個，模型沒列出缺的「取貨地點」「交貨地點」。
  - 字級錯誤：1 個，「龜山區」被讀成「龜區」。
- 結論：客戶、貨量、交貨地點、急單、備註、筆數都很穩（取貨地點僅 1 個字級錯誤）；錯誤集中在「原文沒寫時該留空」與日期年份。這些是模型本身的限制，提示詞依指示原樣搬移沒有調整；之後要提升準確度，可以優先在 `clean_orders` 加規則（例如時間欄只留符合 `\d{1,2}:\d{2}` 或時段用語的值、交貨日期在原文找不到就清空、取貨日期早於今天很久就加一年），而不是改提示詞。
- 同一個伺服器若剛處理過別則訊息，提示詞快取（`cache_prompt`）的狀態會讓個別邊界案例偶爾翻轉：有一次在長訊息測試之後立刻重跑，華碩材積彙總的取貨日期變成「2026/12/03」（今天）而不是標題的 12/04，整體掉到 138/154；新啟動的伺服器重跑則每次都是 141/154。所以評估要比較前後差異時，請在新啟動的伺服器上跑。
- 這個評估只有 14 則、全是虛構資料，數字用來看大方向，不代表真實訊息的準確度；上線試跑時要用真實訊息再評估。

### 長訊息測試（`--ctx-size 8192`）

一則 20 趟的虛構華碩材積彙總（標題「12/04 材積／簽單張數」加 20 行虛構經銷商，每行「名稱 才數 張數」）走 `bot_ai.read_orders`：

- 回傳合法 JSON，`orders` 共 20 筆，20 個客戶名稱全部抄對、順序一致；耗時 32.5 秒。
- 直接送同一個請求取得 token 數：prompt 931、completion **2063**、`finish_reason: stop`（原本 4096 context 下 2048 的輸出上限會在這裡被截斷）。
- 弱點：20 筆的 `pickup_date` 全都填成「2026/12/03」（今天），沒有用標題的 12/04；同樣的格式只有 3 行時是對的。這是模型的限制，要靠 `clean_orders` 加規則處理（例如華碩彙總的取貨日期以標題上的日期為準），提示詞沒有調整。

