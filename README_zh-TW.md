# WOOW LiteLLM Podman 版

[English](README.md)

本套件以 rootless Podman Quadlet 執行 LiteLLM **1.104.0** 與 PostgreSQL **17.11**。代理映像由固定 digest 的上游 non-root 版本、HA add-on 0.1.16 的相容性及安全修補、PaaS Chart 0.3.22 的 Woow plugin 建置。來源與功能差異見[對齊紀錄](docs/alignment.md)。

模型、供應商憑證、虛擬金鑰與預算在 `/ui` 管理，設定檔不預載任何模型。`/woow/chatgpt` 支援 ChatGPT 多帳號瀏覽器或裝置登入；帳號資料存 PostgreSQL，運作中的 token 檔位於 tmpfs。安裝時不需先提供 OpenRouter 金鑰。

## 全新安裝

需要 Podman 4.9 以上、rootless user systemd、linger、約 4 GiB RAM，以及連到 GHCR 與 Docker Hub 的網路。

```bash
git clone https://github.com/WOOWTECH/Woow_podman_litellm.git
cd Woow_podman_litellm
scripts/install.sh --dry-run
scripts/install.sh
tests/smoke.sh
```

安裝程式在本機建置 `localhost/woow-litellm:1.104.0-0.3.22-r1`，拉取固定 digest 的 PostgreSQL 映像，建立 Podman secrets，然後啟動服務。首次啟動依序建立 Woow 資料表與 salt 複本、執行 Prisma migration、處理舊管理員 session、從資料庫還原 ChatGPT token，再開放 4000 埠。前置步驟失敗時代理不會開放服務。

預設網址：`http://127.0.0.1:4000/ui`，帳號預設 `admin`，獨立的 UI 密碼存於 Podman secret `litellm-ui-password`；API master key 是另一個 secret。請勿把憑證貼到對話或工單。對外開放須另外配置 TLS 反向代理與存取控制。API 為 `/v1`，ChatGPT 帳號管理為 `/woow/chatgpt`。

每日備份計時器在 UTC 19:00 執行 `scripts/backup.sh --daily`，保留七份每日備份；手動備份與升級前備份不會被這個保留規則刪除。備份包含 salt key，請另存於主機之外。

## 設定

主機設定存在 `~/.config/litellm/litellm.env`（0600）。可以直接編輯後重跑 `scripts/install.sh`，或在 Cockpit「工具 → 應用軟體 → LiteLLM → 設定」修改：頁面執行本套件的 `scripts/settings.py`（應用設定協定 v2），項目定義在 `config/settings.json`。

Cockpit 依 `~/.config/litellm/package-dir` 找到套件目錄。一般安裝會在健康檢查與煙霧測試通過後才更新路徑。`--no-start` 會等 systemd 成功重新載入單元後更新路徑。`--dry-run` 保留原狀。升級時請[保留舊目錄](DEPLOYMENT_zh-TW.md#61-升級)，失敗時設定頁仍可使用舊版。

| 設定 | env 鍵 | 預設 | 生效方式 |
|---|---|---|---|
| 後台帳號 | `LITELLM_UI_USERNAME` | `admin` | 重跑安裝程式；所有後台登入會被登出 |
| 後台登入有效時間 | `LITELLM_UI_SESSION_DURATION` | `4h`（1h–24h） | 重跑安裝程式；之後的登入才適用 |
| 記錄等級 | `LITELLM_LOG` | `WARNING`（只提供 `ERROR`、`WARNING`） | 重跑安裝程式 |
| 用量紀錄保留期間 | `LITELLM_SPEND_LOGS_RETENTION` | `30d` | 重跑安裝程式（寫進 `config.yaml`） |
| 檢查密碼是否外洩 | `LITELLM_PASSWORD_BREACH_CHECK` | `true` | 重跑安裝程式；只有關閉時寫進 `config.yaml`，開啟時以 LiteLLM 自己的設定為準 |
| API 說明頁（/docs） | `LITELLM_API_DOCS` | `false` | 重跑安裝程式；關閉時 /docs、/redoc、/openapi.json 回 404 |
| 自訂環境變數 | `~/.config/litellm/litellm-extra.env` | 空 | 重新啟動 LiteLLM |

這些預設值適用於全新安裝，也是設定頁 `config/settings.json` 的預設值。升級保留原有值。舊環境檔若缺少登入時效、用量紀錄保留期間或 API 說明頁設定，安裝程式會補入 24 小時、90 天和開啟，維持原本的行為。舊版允許的記錄等級 `INFO`、`DEBUG` 會改成 `WARNING`，`CRITICAL` 改成 `ERROR`。縮短保留期間前請先備份需要的用量紀錄。

設定頁以 `scripts/install.sh --no-pull` 套用（不建置、不拉取映像），和平常執行安裝程式一樣會重新啟動 LiteLLM（停止中的會被啟動），約一分鐘無法使用。只改自訂環境變數時只重新啟動正在執行的 LiteLLM，停止中的下次啟動才套用。自訂環境變數不能覆寫套件管理的變數（資料庫、金鑰、後台帳號、API 說明頁、`WOOW_`、`PRISMA_` 等），也請勿放金鑰。連接埠、綁定位址與 CPU／記憶體上限不在設定頁；master key 與後台密碼用 `scripts/rotate-secrets.sh` 更換（salt key 永不更換）；模型、供應商金鑰與 ChatGPT 訂閱在 LiteLLM 後台（`/ui`、`/woow/chatgpt`）設定。變更紀錄見 [CHANGELOG.md](CHANGELOG.md)。

## 只更新 Cockpit 設定頁來源

Cockpit 可以改讀新版設定程式、說明及變更紀錄，無須重新安裝 LiteLLM。切換只更新 `~/.config/litellm/package-dir`，執行中的服務、映像、資料庫及備份排程均維持原狀。之後在設定頁按「套用」仍可能重新啟動 LiteLLM。

請使用原服務擁有者帳號，先確認服務健康、備份可供回復，且沒有安裝、備份或設定作業正在執行。每日備份服務可能仍引用原套件的絕對路徑，請保留原目錄。請按目前安裝的確切版本選擇更新工具。

若要將後台登入有效時間改為逐小時選單，原目錄須為 `12de2a3622daae78a39f78872a89df9efed9e3ab`（`package-2026-12-15.2`）。請使用第一父提交為 `c8c2cb2653a774c3d9551e54689fdeb5dda91e33`（`package-2026-12-17`）的已核准後續版本。該基底已有選單，但隨附的工具仍無法執行這次切換。後續版本只允許變更切換工具、對應測試、兩份 README 及變更紀錄。`TARGET` 請填入後續版本的完整提交 ID。

如果現有的登入有效時間、記錄等級或用量紀錄保留期間不在選單內，檢查與切換都會停止。請先核對提示的欄位。工具不會轉換設定或補入缺鍵。原安裝缺鍵時，Cockpit 仍顯示 24h、INFO、90 天及開啟 API 說明頁。新安裝的預設值只適用於全新安裝。回退依原收據還原目錄指標，保留當時的環境檔內容。

記錄等級只提供 `ERROR`、`WARNING` 的版本不能用這個工具切換，請用 `scripts/upgrade.sh` 更新；它也會把存著的 `INFO`、`DEBUG`、`CRITICAL` 換成可選的等級。

更新「用量紀錄保留期間」欄名時，原目錄須為 `12782f8a65fb59482cd08bba0f7f6e8a6da85b8a`（package-2026-12-14）。請使用包含新版切換工具的已核准發行版。先前的 `package-2026-12-15` 已有新欄名，但隨附的工具尚不支援這次切換。新版會核對該版整份設定檔。原有七個欄位、五個天數選項及 90 天預設值都不變。

若要先切換到 package-2026-12-14，請使用該版工具，原目錄須對應以下任一提交。

- `3afb50133930e3daafffb0b4686a28c527538387`（設定引擎 2.0.5）
- `22d2846e212c7390cf5465b425b3a45532547515`（升級回退修正）

在同一使用者家目錄下，將核定的新版另行取出到乾淨的 Git 目錄。請從核准的發行紀錄取得完整 40 碼提交 ID，填入 `TARGET`。執行程式前先核對新版目錄與這筆提交相符。進入新版目錄，先執行唯讀檢查。

```bash
python3 -I -B scripts/cockpit-source.py --target-commit "$TARGET"
```

檢查通過後，在同一條命令末尾加上 `--apply` 執行，保存回傳的收據 ID。重新開啟「工具 → 應用軟體 → LiteLLM → 設定」，核對七個欄位、新版說明與變更紀錄。確認時不必按「套用」。映像版本維持原值。

若需回退，將成功切換的收據 ID 填入 `ID`，在同一新版目錄執行下列命令。

```bash
python3 -I -B scripts/cockpit-source.py --rollback "$ID"
```

核對原路徑與原說明。回退僅還原目錄指標。收據只適用於該次建立的指標，退回一版後更早的收據不會重新生效。請保留新舊目錄及 `~/.local/state/litellm/cockpit-source/` 下的收據。若命令失敗，先查明指標、收據及在途作業。不要覆寫其他人的變更或刪鎖重試。

## 升級與資料保護

從 `1.104.0-0.3.22`（或 `1.104.0-0.3.16`）升到 `1.104.0-0.3.22-r1`，請把新版另外取出到一個目錄，從那裡執行 `scripts/upgrade.sh`。它會建置新的本機映像並用新映像重新啟動 LiteLLM。原本的映像（`localhost/woow-litellm:1.104.0-0.3.22` 或 `1.104.0-0.3.16`）保留供回退，新版驗收後再用 `podman rmi` 移除。這一版不能用 `scripts/cockpit-source.py` 切換。

```bash
scripts/backup.sh
scripts/upgrade.sh
scripts/restore.sh <備份目錄> --with-secrets
systemctl --user status litellm litellm-postgres litellm-backup.timer
```

舊的 PostgreSQL **16** 資料卷不能直接由 PostgreSQL **17** 開啟，安裝程式會拒絕。請先用舊版本匯出、檢查備份，再於另一台主機或獨立 Podman 使用者建立 PG17，帶原有 `LITELLM_SALT_KEY` 還原後切換流量；詳見[遷移說明](docs/alignment.md#postgresql-16-to-17)。

PaaS 的租戶方案、Kubernetes NetworkPolicy、Cloudflare 入口及獨立管理 MCP 服務是平台功能，本套件不會自動建立。此 Podman 版保留 LiteLLM 本身支援的供應商與 MCP 設定能力。

本機映像建置、plugin 雜湊及 Quadlet 已驗證；是否正式部署成功，以目標主機的 `scripts/install.sh` 與 `tests/smoke.sh` 結果為準。Smoke test 不呼叫付費模型。
