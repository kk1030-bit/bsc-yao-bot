# BSC 妖幣雷達（541 抓妖法則 + 525 金鐘罩）

每 5 分鐘在雲端掃描一次，發現異動就推送到你的 Telegram 頻道。電腦關機或休眠都不影響，手機開 Telegram 就能看。

## 推送內容

| 訊息 | 觸發條件 |
|---|---|
| 🎯 541 異動：創 30 日新高 | 觀察池裡的幣在底部調整後，突然拉升並創下 30 日新高 |
| 🔥 541 信號：突破後回調 | 創新高之後，從高點回調 10%–45%（主要進場關注點） |
| 🚨 市場急跌模式 | BTC 從 24h 高點回撤 ≥5% 且山寨普跌，或山寨 24h 中位數 ≤ -8% |
| 🛡️ 525 坚挺系 | 急跌期間逆勢上漲，或跌幅不超過 -5%（從 BTC 高點起算） |
| 🚀 525 反弹系 | 暴跌 ≥20% 後，4 小時內把跌幅收復到 25% 以內（例：-40% 回到 -10%） |
| 📋 觀察池日報 | 每天台灣時間 09:00 發一次，列出所有符合 5 個基本項的幣，並依加分項排序 |

### 541 法則怎麼判斷

**5 個基本項（全部要滿足才會進觀察池）**
1. alpha 幣：在幣安 Alpha 列表中
2. 幣安合約幣：有幣安 USDT 永續合約
3. 不是幣安現貨幣：沒在幣安現貨上架
4. BSC 鏈部署：chainId = 56
5. FDV 介於 2500 萬到 2 億美元

**4 個加分項（⭐ 數量）**
1. 沒上韓國交易所：Upbit、Bithumb 都沒有這個代碼
2. 底部調整很久：距歷史高點跌超過 60%，而且突破前 30 天的振幅在 1.8 倍以內
3. 去年發的幣：幣安 Alpha 上線年份 = 去年
4. FDV 歷史最高點 ≤ 10 億：用 Alpha 日線的最高收盤價推算

**1 個暴漲信號**：底部調整 → 突然拉升創 30 日新高 → 回調

所有門檻都在 `config.json`，改完 push 上去就會生效。

---

## 部署（約 10 分鐘，全程免費）

### 1. 建立 Telegram 機器人和頻道
1. 在 Telegram 搜尋 **@BotFather**，輸入 `/newbot`，照指示取名，最後會拿到一串 **Bot Token**（像 `123456:ABC-...`）
2. 建立一個頻道（公開、私人都可以）
3. 頻道設定 → 管理員 → 把你的機器人加為管理員（要有「發佈訊息」權限）
4. 取得頻道 ID：
   - **公開頻道**：直接用 `@你的頻道名`
   - **私人頻道**：在頻道發一則訊息，然後用瀏覽器打開 `https://api.telegram.org/bot<你的Token>/getUpdates`，找到 `"chat":{"id":-100xxxxxxxxxx` 這個數字

### 2. 放到 GitHub
1. 在 GitHub 建立一個新的 repo，把這個資料夾的檔案全部上傳
2. repo → **Settings → Secrets and variables → Actions → New repository secret**，新增：
   - `TG_BOT_TOKEN` = 你的 Bot Token
   - `TG_CHAT_ID` = 頻道 ID（**可以不填**：沒填時 bot 會自動找機器人當管理員的那個頻道。找不到的話，到頻道隨便發一則訊息就行）
3. repo → **Actions** 分頁 → 啟用 workflow → 選「BSC 妖幣雷達」→ **Run workflow**，勾選「立即發送觀察池日報」
4. 頻道收到日報就代表部署完成，之後會每 5 分鐘自動掃描

> **公開 repo 還是私人 repo？**
> - **公開 repo**：GitHub Actions 完全免費、不限分鐘數。Token 存在 Secrets 裡不會外洩，但程式碼和門檻參數別人看得到。
> - **私人 repo**：每月只有 2000 分鐘免費額度，每 5 分鐘跑一次大約 8600 分鐘/月，會超額。用私人 repo 的話，把 `scan.yml` 的 cron 改成 `*/30 * * * *`（每 30 分鐘），或改用下面的 VPS 方案。

> **GitHub 自己的排程不可靠**（實測新 repo 超過一個半小時都沒跑過），所以改用 cron-job.org 每 5 分鐘呼叫 GitHub 觸發掃描，GitHub 排程只留每小時一次當備援。
>
> cron-job.org 設定：
> - URL：`https://api.github.com/repos/<你的帳號>/bsc-yao-bot/actions/workflows/scan.yml/dispatches`
> - 每 5 分鐘、方法 POST、Body：`{"ref":"main"}`
> - Headers：`Authorization: Bearer <GitHub fine-grained token>`、`Accept: application/vnd.github+json`、`Content-Type: application/json`
> - Token 只開這個 repo 的 **Actions: Read and write** 權限
> - 成功時回應碼是 204

### 3.（選用）VPS 方案：更即時
如果有一台非美國地區的 VPS（新加坡、東京等），可以每 2 分鐘掃一次：
```bash
TG_BOT_TOKEN=xxx TG_CHAT_ID=@yourchannel nohup python3 bot.py --loop 120 > bot.log 2>&1 &
```

## 本機測試
```bash
python3 bot.py --once --dry-run --digest-now
```
```bash
TG_BOT_TOKEN=xxx TG_CHAT_ID=@yourchannel python3 bot.py --test-telegram
```

## 資料來源
- 幣安 Alpha 代幣列表與日線（價格、FDV、上線時間）
- 幣安 U 本位合約 K 線與 24h 行情：走 `www.binance.com/fapi`，因為 `fapi.binance.com` 會擋美國 IP，GitHub 的伺服器在美國
- 幣安現貨交易對、Upbit、Bithumb 上架清單

## 已知限制
- 韓所比對只看代碼。如果韓所有另一個同代碼的幣，可能被誤判成「上過韓所」
- 合約和 Alpha 的價格差超過 15% 會被視為同名不同幣，直接排除
- 「去年發的幣」用 Alpha 上線時間推算，不一定等於 TGE 時間
- 這只是自動化篩選工具，不構成投資建議
