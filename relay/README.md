# LINE 收件中繼站（Cloudflare Workers + D1）

LINE 只能把群組訊息送到「公開網址」，但派車看板放在辦公室內網。
這個中繼站放在 Cloudflare 上，只做三件事：

1. **收**：驗證 LINE 簽章後，先把事件寫進 D1 資料庫，成功才回 200 給 LINE（寫入失敗回 500，LINE 會重送）。
2. **給**：看板每 10 秒帶金鑰來拉取（`GET /inbox/pull`）。
3. **刪**：看板處理完才確認刪除（`POST /inbox/ack`）。沒有自動過期，辦公室電腦關機幾天也不會漏訊息。

中繼站不跑 AI、不回覆 LINE、不存任何金鑰在程式碼裡。

## 部署步驟

以下指令都在 `relay/` 資料夾內執行（需先安裝 Node.js，並登入 Cloudflare：`npx wrangler login`）。

```bash
# 1. 建立 D1 資料庫，把輸出的 database_id 貼進 wrangler.toml
npx wrangler d1 create taisong-line-inbox

# 2. 建立資料表
npx wrangler d1 execute taisong-line-inbox --remote --file=schema.sql

# 3. 設定機密值（每行執行後會提示貼上數值）
npx wrangler secret put CHANNEL_SECRET     # LINE Developers → Messaging API 的 Channel secret
npx wrangler secret put RELAY_PULL_KEY     # 自己產生的長亂數，看板端要填同一組
npx wrangler secret put SHADOW_GAS_URL     # 選填：舊 Google Apps Script 網址，並行轉送；不用就不要設

# 4. 部署
npx wrangler deploy
```

部署完成後會得到網址，例如 `https://taisong-line-relay.你的帳號.workers.dev`。

- 到 LINE Developers 把 **Webhook URL** 設成 `https://…workers.dev/line`，開啟「Use webhook」與「Webhook redelivery」。
- 產生 `RELAY_PULL_KEY` 的簡單方法：`openssl rand -hex 32`。

## 看板端設定

在專案根目錄的 `local_settings.env` 填兩個值（從 `local_settings.env.example` 複製；這個檔不進 git），再重開啟動器（雙擊 `start_board.bat`；看板單一程序執行，見專案 README）：

```
LINE_RELAY_URL=https://taisong-line-relay.你的帳號.workers.dev
LINE_RELAY_KEY=與RELAY_PULL_KEY相同的值
```

若要讓看板下載群組內的圖片／檔案，另外設定 `LINE_CHANNEL_ACCESS_TOKEN`。

## 測試

```bash
node relay/test_relay.mjs
```

不需安裝任何套件；以記憶體模擬 D1 與舊系統轉送。
