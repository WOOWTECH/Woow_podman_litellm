# 變更紀錄

本套件的版本就是 LiteLLM 映像標籤 `localhost/woow-litellm:<LiteLLM 版本>-<PaaS chart 版本>`（`quadlet/litellm.container` 的 `Image=`）。PaaS chart 版本指外掛檔的來源 chart（`image/plugin.lock.json` 的 `chart_version`）。只改套件、不換映像的更新以日期區分。映像內容變了、但 LiteLLM 版本和外掛來源 chart 都沒變時（例如只改映像修補），在後面加修訂號 `-r<N>`（從 `-r1` 起），不借用還沒發行的 chart 版號。

## 1.104.0-0.3.22-r1（2026-12-27，候選：錯誤訊息遮罩修正，映像改變）

> 外掛檔仍是 PaaS chart 0.3.22 的那一份，只有映像修補變了，所以用修訂號 `-r1`。PaaS 換上同一份修補要另外出 chart，版號由 PaaS 決定，跟這裡無關。

### 修正（映像修補，與 HA add-on 修補鏈同一份檔案）

- 用戶端看到的錯誤訊息裡，任何 `scheme://` 網址（`postgresql://`、`redis://`、`mysql://`、`amqp://`、`mongodb://`…）的內部主機名都換成 `[redacted-host]`，前面的帳號密碼一起拿掉；連接埠保留，公開網址不變。之前只遮 http／ws／grpc 網址，`postgresql://…@litellm-postgres.svc:5432` 這種網址的帳密有遮、主機名沒遮（1.104.0-0.3.16 起就這樣）。
- `image/patches/woow_client_guard.py`、`image/patches/apply_m4_batch1.py` 與 `WOOWTECH/Woow_ha_litellm` PR #36（`4817444`）逐位元組相同；新的 SHA-256 `537bcb23…`。
- 外掛檔（`image/plugin/`、`image/plugin.lock.json`）、上游映像 digest、設定都沒變。

### 更新方式

- 在另一個目錄取出新版，執行 `scripts/upgrade.sh`。它會先備份資料庫、建置 `localhost/woow-litellm:1.104.0-0.3.22-r1`、重新啟動 LiteLLM；失敗時回復原本的單元與 `1.104.0-0.3.22`（或 `1.104.0-0.3.16`）映像。這一版不能用 `scripts/cockpit-source.py` 切換。
- 舊映像不會自動刪除。新版驗收後可執行 `podman rmi localhost/woow-litellm:1.104.0-0.3.22`。

## 1.104.0-0.3.22（2026-12-27，對齊檢查 PaaS chart 0.3.23，映像不變）

- 對照 PaaS chart 0.3.23（Gitea `woow-paas-charts` #393，合併提交 `f5ff8402`）：本套件附的 12 個外掛檔（`image/plugin/`：lock 裡的 11 個加 `woow_revoke_ui_sessions.py`）與 0.3.23 逐位元組相同，`image/plugin.lock.json` 不用改，映像、版號、設定都不變，已安裝的主機不用更新。
- 0.3.23 只改會員回覆遮罩（`woow_member_mask.py`、`sitecustomize_member_mask.py`：會員回應再拿掉 `llm_provider-*`／`x-ratelimit-*` 標頭、`provider_specific_fields` 與上游回應 id）。這是 PaaS 專用、預設關閉的功能，本套件從 0.3.22 起就不附（見上一版「未納入」），這次也不加。HA add-on 同樣不附。
- 紀錄在 `docs/alignment.md`「Chart 0.3.23 check」。

## 1.104.0-0.3.22（2026-12-27，套件更新：設定引擎 2.0.8，映像不變）

- 設定引擎 2.0.8（與 Woow_cockpit `app-settings/` 逐位元組相同，測試釘選 SHA-256）：設定變更的 `try-restart` 回報成功後，再觀察服務 15 秒；服務在這段時間停止、失敗，或被 systemd 反覆重新啟動（例如新設定讓應用一啟動就結束），也算套用失敗並自動回退（2.0.7 看不到這種情況）。有服務重新啟動的套用因此多花約 15 秒。設定頁「等待重新啟動」的提示不再列出主機上沒有的服務，也不列計時器執行的一次性工作。從 2.0.5 升上來，一併帶入 2.0.6–2.0.7：首次安裝欄位的保護（2.0.6）、secret 還不存在時 `podman secret create` 不加 `--replace`（podman 4.9.3 會拒絕），以及背景套用失敗時把這次改過的 env 鍵改回原值並重新套用、頁面顯示「已回退」（2.0.7）。需要認得引擎 2.0.8 的 Cockpit（`BOUND_REPLAY_ENGINES` 含 2.0.8），請先更新 Cockpit 再更新這個套件。
- `scripts/install.sh` 把 `litellm-backup.service` 從等待重新啟動清單移除：它是 `litellm-backup.timer` 每天執行的一次性工作，改了服務檔只需要 daemon-reload。原本全新安裝後設定頁一直顯示「litellm-backup.service 等待重新啟動」，`scripts/cockpit-source.py` 也會停在 pending restart 檢查。先前安裝留下的項目也會移除；不重新啟動、也不執行備份。

## 1.104.0-0.3.22（2026-12-25）

對齊 PaaS chart 0.3.22（`d6932b8`）。LiteLLM 仍是 1.104.0，上游映像 digest 和 11 個映像修補不變（含 ChatGPT system 指令修補，先前的版本已內含）。

### 修正（外掛，與 PaaS chart 同一份檔案）

- 0.3.22：`tool_choice` 不是 OpenAI function 寫法的請求（例如 Claude 的 `{"type": "auto"}`、`any`、`tool`，或 `allowed_tools`、`custom`），預算預估不再把模型的整個輸入上限當成用量，有預算的金鑰不會因此被誤回 `429 budget_exceeded`。開關 `WOOW_BUDGET_TOOL_CHOICE_COUNT`，預設開啟。
- 0.3.18：健康檢查（`/health`、背景檢查、後台「測試連線」）不再把某個部署自己設定的價格寫進共用價目，避免同一後端模型的其他部署用量金額被算錯。開關 `WOOW_HEALTH_PRICE_GUARD`，預設開啟。升級前已寫入的用量紀錄不會回頭更正。

### 未納入

- 0.3.19～0.3.22 的 PaaS 專用功能（指定名稱才能呼叫的模型、Google Workload Identity、會員回覆遮罩、斷線取消上游）。PaaS 上預設關閉，本套件不附這些檔案。
- 0.3.17 的後台登入有效時間與密碼外洩檢查是 chart 設定，本套件原本就有這兩項。

### 更新方式

- 在另一個目錄取出新版，執行 `scripts/upgrade.sh`。它會先備份資料庫、建置 `localhost/woow-litellm:1.104.0-0.3.22`、重新啟動 LiteLLM；失敗時回復原本的單元與 `1.104.0-0.3.16` 映像。這一版不能用 `scripts/cockpit-source.py` 切換。
- 舊映像不會自動刪除。新版驗收後可執行 `podman rmi localhost/woow-litellm:1.104.0-0.3.16`。

### 套件變更（前一版映像之後累積，隨本版列出）

- 記錄等級只提供 `ERROR`、`WARNING`（與 PaaS、HA 外掛相同；更詳細的等級會把請求內容寫進記錄）。更新後第一次執行 `scripts/install.sh`（含 `scripts/upgrade.sh`、設定頁套用）時，原本的 `INFO`、`DEBUG` 或缺少 `LITELLM_LOG` 改成 `WARNING`，`CRITICAL` 改成 `ERROR`，並寫進 `~/.config/litellm/litellm.env`、在安裝紀錄留下一行警告；`--set LITELLM_LOG=` 只接受這兩個值。等級改變時 LiteLLM 會重新啟動一次。
- `config/settings.json` 的預設值改成和 `config/litellm.env.example`（全新安裝的實際值）相同：記錄等級 `WARNING`、用量紀錄保留期間 `30d`、API 說明頁關閉、後台登入有效時間 `4h`。舊環境檔缺鍵時，安裝程式仍補入 24 小時、90 天和開啟（`scripts/render-args.sh`），不會因此改變既有主機的行為。這一版只能用 `scripts/upgrade.sh` 更新，不支援 `scripts/cockpit-source.py` 單獨切換設定頁來源。

- 支援從 `package-2026-12-15.2` 單獨切換至含新版工具的後台登入時數選單。切換前核對 `package-2026-12-17` 的產品內容及現有選單值，保留舊設定與缺鍵行為，並可用收據退回原目錄。

- 支援從 package-2026-12-14 單獨更新 Cockpit 的「用量紀錄保留期間」欄名及說明。切換工具比對已發行的設定檔與原安裝來源，保留原選項、預設值、服務和備份排程。可用本次收據退回原目錄。

- Settings engine 2.0.5 (Woow_cockpit release 2026.12.12.2, commit `6cb2ca08b58e2d4d27f44c7518c0da51796421b4`; byte-identical, pinned by SHA-256): custom environment variables also refuse other spellings of a protected name, i.e. another case or extra `__` around it (`database_url`, `__LITELLM_MASTER_KEY__`, `pythonpath`); names refused before keep the same error, and `config/settings.json` is unchanged. Requires Cockpit 2026.12.12.2 or later for bound replay: older Cockpit binds replays only for engines 2.0.3 and 2.0.4.

- Settings engine 2.0.4 candidate: refuse settings, actions and retries when systemd state cannot be confirmed, before writing settings or starting a job; pinned by SHA-256.

- Settings engine 2.0.3 candidate (Woow_cockpit commit `07c1731e0087e78274d846d540e377fc8159e379`): bound replay checks the observed run ID under the settings lock; new run IDs include random entropy. Legacy unbound replay remains available to old clients.

## 1.104.0-0.3.16（2026-12-14，設定頁來源切換，映像不變）

- 已使用設定引擎 2.0.5 或已安裝升級回退修正的兩個指定版本，可用 `scripts/cockpit-source.py` [單獨切換設定頁來源](README_zh-TW.md#只更新-cockpit-設定頁來源)。預設只檢查，指定 `--apply` 才更新目錄指標。
- 切換前後核對提交、目錄、鎖及設定作業。切換後讀回說明與變更紀錄，並保留收據供回退。請保留原目錄，讓原有備份排程繼續使用。

## 1.104.0-0.3.16（2026-12-14，套件回退修正，映像不變）

- 修正升級失敗後 Cockpit 可能仍讀取新版設定程式的問題。一般安裝通過健康檢查與煙霧測試後才更新 `package-dir`。`--no-start` 要等單元重新載入成功。`--dry-run` 保留原路徑。
- 請從不同目錄升級並保留舊目錄。單元回復無法還原在原目錄內直接修改的程式。

## 1.104.0-0.3.16（2026-12-09，套件更新：應用設定頁，映像不變）

- 支援 Cockpit「工具 → 應用軟體 → LiteLLM → 設定」（應用設定協定 v2，引擎 2.0.1，三平台設定對齊）：新增 `scripts/settings.py`、`scripts/lib/woow_app_settings.py`（與 Woow_cockpit `app-settings/` 逐位元相同）與 `config/settings.json`。
- 設定引擎更新為 2.0.2（與 Woow_cockpit `app-settings/` 逐位元相同，測試釘住新的 SHA-256）：超過 2^53 的數字直接拒絕，不會再讓設定頁讀取失敗；podman 出錯時密碼欄顯示「無法確認」（`secret-unknown`），不再當成未設定，清除時也會拒絕；套用前先檢查整個請求與每個要改寫的 env 檔，之後的步驟失敗時逐項說明哪些已保存（`partial`），已保存的部分按「重新套用」即可生效；「重新套用」會再問一次原本要確認的事（`{"confirm": true}`）。測試用的假 podman 對不存在的 secret 改用 podman 自己的「no such secret」訊息回答。
- 可在設定頁變更（標題與說明和 HA 外掛、PaaS 一致）：
  - 後台帳號（`LITELLM_UI_USERNAME`）、記錄等級（`LITELLM_LOG`）：原本就有，現在也能在設定頁改。
  - 後台登入有效時間（新，`LITELLM_UI_SESSION_DURATION`，1h–24h，預設 24h＝LiteLLM 原本的值）。
  - 用量明細保留天數（新，`LITELLM_SPEND_LOGS_RETENTION`，預設 90d＝原本寫死在 `config/config.yaml` 的值）。
  - 檢查密碼是否外洩（新，`LITELLM_PASSWORD_BREACH_CHECK`，預設開啟）：與 HA 外掛相同，只有關閉時才在 `config.yaml` 寫入 `password_policy_check_breached_passwords: false`；開啟時不寫，以 LiteLLM 自己的設定為準（未設定時預設開啟），和原本一樣。
  - API 說明頁 /docs（新，`LITELLM_API_DOCS`，預設開啟＝原本固定的 `DOCS_URL=/docs`；關閉時與 PaaS、HA 相同，設定 `NO_DOCS`、`NO_REDOC`、`NO_OPENAPI`）。
  - 自訂環境變數（新）：存在 `~/.config/litellm/litellm-extra.env`（0600），容器以 `EnvironmentFile=` 讀取；套件管理的變數一律拒絕。
- `config/config.yaml` 改成安裝時渲染的範本：保留天數與（關閉時的）密碼外洩檢查由 env 檔決定（`scripts/render-args.sh`，`tests/dryrun.sh` 也用它渲染）。
- `scripts/install.sh`：舊的 env 檔缺少上述新鍵時自動補上預設值（行為不變）；每次執行寫入 `~/.config/litellm/package-dir`，設定頁靠它找到套件；`litellm-extra.env` 不存在時建立空檔。設定頁以 `install.sh --no-pull` 套用，不會順便建置或拉取映像。
- `scripts/backup.sh` 一併備份 `litellm-extra.env`。
- 升級後第一次執行 `scripts/install.sh`／`scripts/upgrade.sh` 時，因單元與 `config.yaml` 多了上述設定，LiteLLM 會重新啟動一次；值都與先前相同。
- 測試：`tests/app-settings.sh`（repo-checks CI）；`tests/fixtures/locked-down.env` 讓 `tests/dryrun.sh` 也驗證關閉 API 說明頁的單元。

## 1.104.0-0.3.16（2026-11-16）

- N100 主機啟動與復原：啟動健康檢查不再限制次數，第一次 Prisma migration 不會被提早重新啟動；安裝程式的 900 秒期限與一般的存活檢查不變（[說明](docs/n100-deployment.md)）。

## 1.104.0-0.3.16（2026-11-08）

- 對齊 PaaS chart 0.3.16 與 HA 外掛 0.1.15：LiteLLM 1.104.0（固定 digest 的 non-root 映像加上審過的修補）、PostgreSQL 17.11、Woow plugin（ChatGPT 訂閱等）。來源與差異見 [對齊紀錄](docs/alignment.md)。
- 每日備份計時器（UTC 19:00 執行 `scripts/backup.sh --daily`，保留七份）。

## 2026-09

- 改用共用的 quadlet-lib 安裝流程（1.8.0）：升級失敗自動回復、安裝鎖定修正。

## 2026-08

- 第一版：以 rootless Podman（compose 與 Quadlet）部署 LiteLLM。
