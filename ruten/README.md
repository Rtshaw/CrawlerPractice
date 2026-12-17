# Ruten fee payment automation

本專案執行 `fee.py` 進入露天計費中心並填寫信用卡資料；銀行要求 3-D Secure（3DS）時，由 [pppscn/SmsForwarder](https://github.com/pppscn/SmsForwarder) 把手機 SMS 轉送至 relay，Selenium 取得一次性 OTP 後填碼並確認付款結果。`scheduled_run.py` 提供不重疊執行與每日日誌。

> 這會進行真實信用卡交易。第一次請在有人監看時執行，確認露天及發卡銀行頁面仍相符，再啟用排程。不要用正式卡號進行測試交易。

## 架構

1. 排程啟動 `scheduled_run.py` → `fee.py`。
2. `fee.py` 在點擊付款前向 relay 取得伺服器時間作為 `not_before`；relay 不可用時不會送出付款。
3. 手機收到銀行 SMS，SmsForwarder 規則把它送至 `/api/v1/smsforwarder`。
4. relay 依 SmsForwarder 官方規格驗證 `timestamp + "\n" + secret` 的 HMAC-SHA256/Base64 `sign`、時間窗與原始 SMS body；`OTP_ALLOWED_SENDER_PATTERN` 可作為額外 sender 限制，再擷取 4–8 位 OTP。
5. `fee.py` 用獨立 consumer token 長輪詢 `/api/v1/otp/next`；OTP 只可讀取一次且會逾時刪除。
6. Selenium 跨新視窗及巢狀 iframe 找到 3DS 欄位，填碼送出並辨識成功、失敗或導回付款網站。

Runtime 與紀錄位置分離如下：

- **Linux SMS runtime**：執行 `ruten/docker` 的 relay，接收 SmsForwarder webhook，並將歷史 audit log 寫入 Linux 主機的 `ruten/docker/runtime/logs/audit.jsonl*`。
- **Windows 11 fee runtime**：執行 `fee.py`、`scheduled_run.py` 與 Selenium；付款執行紀錄寫入 Win11 主機的 `ruten/logs/YYYYMMDD/*.log`。
- Win11 端只透過 `OTP_SERVER_URL` 呼叫 Linux relay 的 HTTPS API；Linux audit log 不會出現在 Win11 的 `ruten/logs`。

relay 使用記憶體佇列；服務重啟會清除尚未使用的 OTP，這是刻意的安全設計。

## 1. Python 與付款設定

建議 Python 3.9+：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item config.example.ini config.ini  # 僅在尚無 config.ini 時
```

在 `config.ini` 填入帳務與卡片欄位。relay URL/token 建議只放環境變數：

```powershell
$env:OTP_SERVER_URL = "https://otp.example.com"
$env:OTP_CONSUMER_TOKEN = "<consumer-token>"
```

`cookies.json` 必須是有效的露天登入 cookies。`config.ini` 與 `cookies.json` 含完整身分/付款資訊，禁止提交、分享或寫入日誌；若曾外洩請輪替卡片與登入狀態。

## 2. 在日本 VPS 部署 OTP relay（Docker + 既有 Traefik）

日本 VPS **只執行 relay**，不放 `fee.py`、`config.ini`、`cookies.json` 或任何卡片資料。露天 Selenium 仍在台灣 IP 的電腦執行，因此露天不會看到日本 IP。

部署前確認：

1. `otp.example.com` 的 DNS A/AAAA 已指向 VPS。
2. VPS 防火牆允許 Traefik 使用的 `80/tcp`、`443/tcp`。
3. Traefik 已有 Docker provider、HTTP/HTTPS entrypoint 與 ACME resolver。
4. 找出 Traefik external network 與 resolver 名稱：`docker network ls` 及 Traefik static config。

在 VPS 的 `ruten/docker` 目錄執行（上層需保留 `main.py`）：

```sh
cd /path/to/ruten/docker
cp .env.example .env
python3 -c "import secrets; print(secrets.token_urlsafe(32)); print(secrets.token_urlsafe(32))"
chmod 600 .env
# 編輯 .env：填入兩個不同 secrets、玉山 message regex、可選 sender regex，並核對 Traefik 名稱
mkdir -p runtime/logs
chown 10001:10001 runtime/logs
chmod 750 runtime/logs

docker network inspect traefik       # 若名稱不同，修改 TRAEFIK_NETWORK
docker compose config                # 部署前檢查展開後設定
docker compose up -d --build
docker compose ps
docker compose logs --tail=100 relay
```

Relay 的歷史 audit log 會持久化在 `docker/runtime/logs/audit.jsonl*`；Docker stdout
只保留近期輪替內容。詳細事件欄位與查詢方式請見 [`docker/README.md`](docker/README.md)。

`compose.yml` 不發布 host port；relay 只透過 external Traefik network 的內部 `8000` 提供服務。容器使用 UID 10001、唯讀 root filesystem、移除全部 capabilities，且 image build context 不包含付款相關檔案。

驗證 HTTP 強制轉址與 HTTPS 健康檢查：

```sh
curl -I http://otp.example.com/health
curl -fsS https://otp.example.com/health
```

第一個請求應 redirect 至 HTTPS；第二個應回傳 `status: ok`，且 `smsforwarder_configured`、`message_filter_configured`、`consumer_configured` 都是 `true`。`sender_filter_configured` 只有在保留 sender regex 時才是 `true`。若既有 Traefik network、entrypoint 或 certificate resolver 不是預設的 `traefik`、`web`、`websecure`、`letsencrypt`，請修改 `.env` 中對應的 `TRAEFIK_*` 值。

更新服務：

```sh
docker compose build --pull
docker compose up -d
docker image prune -f
```

官方 SmsForwarder `sign` 只簽 timestamp，並未涵蓋 SMS 內容，因此 HTTPS、300 秒時間窗及 message allowlist 都不可省略；sender regex 是可選的 secondary hardening。`.env` 含 secrets，不可提交或傳送給第三方。

### 2.1 從 sender-only 設定遷移

VPS 原本若只有 `OTP_ALLOWED_SENDER_PATTERN`，請在 `ruten/docker/.env` 改為 message-primary 設定；sender regex 可清空：

```dotenv
OTP_ALLOWED_MESSAGE_PATTERN=(?s)(?=.*?玉山卡網路消費)(?=.*網頁識別碼)(?=.*交易驗證碼\s*[:：]?\s*\d{6})
OTP_ALLOWED_SENDER_PATTERN=
```

`OTP_ALLOWED_MESSAGE_PATTERN` 與 `OTP_ALLOWED_SENDER_PATTERN` 都空白時，relay 會在 startup fail-fast。修改 `.env` 後執行 `docker compose config` 檢查展開值，再用 `docker compose up -d --build --force-recreate` 載入新設定。

## 3. 設定 pppscn/SmsForwarder

依官方 [Releases](https://github.com/pppscn/SmsForwarder/releases) 安裝，授予 SMS 權限並依官方保活說明允許背景執行。

### 3.1 Webhook 發送通道

在「發送通道」新增 Webhook：

- **WebServer**：`https://otp.example.com/api/v1/smsforwarder`
- **請求方式**：`POST`
- **Secret**：與伺服器 `SMSFORWARDER_SECRET` 完全相同
- **webParams**（建議）：

```json
{"from":"[from]","org_content":"[org_content]","timestamp":"[timestamp]","sign":"[sign]"}
```

此 JSON 使用官方附錄1提供的 `[from]`、`[org_content]`、`[timestamp]`、`[sign]`，讓 relay 收到原始 SMS，而不是被訊息模板加工後的內容。若將 webParams 留空，官方預設會用 `application/x-www-form-urlencoded` 傳送 `from/content/timestamp/sign`，relay 也相容；此時請確保自訂訊息模板保留完整 `{{SMS}}`。

### 3.2 SMS 轉發規則

建立「短信轉發」規則並指定上述 Webhook 通道。Android 端 primary rule 應使用 SMS content regex：

```regex
(?s)(?=.*?玉山卡網路消費)(?=.*網頁識別碼)(?=.*交易驗證碼\s*[:：]?\s*\d{6})
```

- relay 的 `OTP_ALLOWED_MESSAGE_PATTERN` 必須匹配原始 SMS body；銀行 sender/短碼變更不會影響此 primary filter。
- 若 sender 穩定，可再設定 `OTP_ALLOWED_SENDER_PATTERN`，並先從 SmsForwarder 轉發日誌確認實際 `from`。
- 不要建立「轉發所有 SMS」的規則，以免把私人簡訊送到伺服器。

Webhook 測試若使用不符合 message allowlist 的內容，relay 會回 `422 SMS content is not allowed`；若內容符合 allowlist 但沒有唯一 OTP，才會回 `422 No unambiguous ... OTP`。請以 `python -m unittest discover -s tests -v` 驗證完整官方 payload，不要為了讓測試按鈕成功而關閉簽章或 message 檢查。

官方格式參考：

- [附錄1：Webhook POST/GET/PUT/PATCH 與 sign 規則](https://github.com/pppscn/SmsForwarder/wiki/%E9%99%84%E5%BD%951%EF%BC%9A%E5%90%91webhook%E5%8F%91%E9%80%81post-get-put-patch%E8%AF%B7%E6%B1%82)
- [附錄3：自訂模板變數](https://github.com/pppscn/SmsForwarder/wiki/%E9%99%84%E5%BD%953%EF%BC%9A%E8%87%AA%E5%AE%9A%E4%B9%89%E6%A8%A1%E6%9D%BF%E5%8F%AF%E7%94%A8%E5%8F%98%E9%87%8F)

## 4. 執行與排程

第一次先在有人監看時執行：

```powershell
python fee.py
```

Windows 每天 02:00（只在使用者登入時執行，適合可見 Chrome）：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_schedule.ps1 -DailyAt "02:00"
Get-ScheduledTask -TaskName RutenFeePayment
Start-ScheduledTask -TaskName RutenFeePayment
```

Windows 常駐 loop（取代 Task Scheduler 觸發；`scheduled_run.py --loop` 每 30 秒檢查是否到 01:35、02:00、02:14、02:31、02:40 時段，每個時段只呼叫一次 `run_guarded`，claim、lock 與 `RUTEN_OUTCOME` 規則不變）。`scripts\run_fee_loop.ps1` 是 supervisor：啟動前檢查舊工作已停用、每個登入 session 只允許一個 supervisor、worker 結束後以 30 秒起倍增（上限 600 秒）退避重啟；只注入 `.env` 中的 `OTP_SERVER_URL` 與 `OTP_CONSUMER_TOKEN`，不記錄其值。`--loop` 不可與 `--manual`、`--dry-run` 併用。電腦必須保持喚醒（睡眠會讓 loop 停止）並維持登入（鎖定螢幕可以）。手動繳費 `python scheduled_run.py --manual` 仍可使用，並與 loop 共用 `payment.lock`，不會重複扣款。worker 一律使用 `runtime\state`（claim 與 `payment.lock` 位置），`run_fee_loop.ps1` 不接受單獨的 `-RuntimePath`（僅測試 stub 可搭配 `-WorkerScript`）。worker.lock 忙碌時，loop 會在該時段仍有效時下一輪（30 秒）重查；一旦取得或已存在 claim 即不再輪詢該時段，付款永不重試。付款失敗／恢復告警於所有鎖釋放後送出，狀態在 `runtime\state\alert_state.json`。

```powershell
# 1. 先停用舊排程
Disable-ScheduledTask -TaskName RutenFeeHostWorker
# 2a. 手動前景執行
powershell -ExecutionPolicy Bypass -File .\scripts\run_fee_loop.ps1 -PythonPath "C:\path\to\python.exe"
# 2b. 或安裝登入後自動啟動的 Startup 捷徑（移除加 -Remove）
powershell -ExecutionPolicy Bypass -File .\scripts\install_loop_startup.ps1 -PythonPath "C:\path\to\python.exe"
```

supervisor 日誌位於 `runtime\logs\loop-supervisor\`。

Linux cron：

```sh
sh scripts/install_schedule.sh "0 2 * * *"
crontab -l
```

日誌位於 `logs/YYYYMMDD/HHMMSS.log`，不包含 OTP 或完整 cookies/card number；`.fee.lock` 防止兩次付款重疊。移除 Windows 工作：`Unregister-ScheduledTask -TaskName RutenFeePayment`。

## 5. 測試

測試不連線露天，也不會進行真實扣款：

```powershell
python -m unittest discover -s tests -v
powershell -ExecutionPolicy Bypass -File .\tests\test_run_fee_loop.ps1
python -m py_compile fee.py main.py otp_client.py scheduled_run.py sms.py
```

真實交易屬不可逆外部動作，不包含在自動化測試。銀行改版 challenge DOM 時，仍需以受控的小額/應繳款流程人工確認 selectors。

## 故障排除

- `/api/v1/smsforwarder` 回 `401 Invalid signature`：SmsForwarder Secret 不一致，或 sign/template 被改動。
- 回 `401 Webhook timestamp expired`：同步手機與伺服器時間；預設只接受 300 秒內請求。
- 回 `422 SMS content is not allowed`：`OTP_ALLOWED_MESSAGE_PATTERN` 與原始 `org_content`/`content`/`msg` 不符；確認 SmsForwarder webParams 保留原始 SMS。
- 回 `422 Sender is not allowed`：`OTP_ALLOWED_SENDER_PATTERN` 與實際 `from` 不符。
- 回 `422 No unambiguous...`：內容沒有唯一 4–8 位 OTP，或模板沒有保留原始 SMS。
- `fee.py` 回 consumer `401`：`OTP_CONSUMER_TOKEN` 不一致；它與 SmsForwarder Secret 必須不同。
- 找不到 3DS 欄位：銀行可能改版；可暫設 `keep_browser_on_error=true` 人工檢查，排程環境建議保持 false。
- cookies 失效：重新匯出 `cookies.json`，不要在程式內保存露天帳號密碼。
