# 變更紀錄

本套件的版本就是 LiteLLM 映像標籤 `localhost/woow-litellm:<LiteLLM 版本>-<PaaS chart 版本>`（`quadlet/litellm.container` 的 `Image=`）。只改套件、不換映像的更新以日期區分。

## 1.104.0-0.3.16（2026-12-09，套件更新：應用設定頁，映像不變）

- 支援 Cockpit「工具 → 應用軟體 → LiteLLM → 設定」（應用設定協定 v2，引擎 2.0.1，三平台設定對齊）：新增 `scripts/settings.py`、`scripts/lib/woow_app_settings.py`（與 Woow_cockpit `app-settings/` 逐位元相同）與 `config/settings.json`。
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
