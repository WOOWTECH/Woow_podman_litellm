# WOOW LiteLLM for rootless Podman

[繁體中文](README_zh-TW.md)

This package runs LiteLLM **1.104.0** and PostgreSQL **17.11** as two rootless Quadlet services. The proxy image is built from the [pinned upstream image](image/Dockerfile), the reviewed HA compatibility patches, and the Woow plugin copied from PaaS chart **0.3.22**. See [alignment and provenance](docs/alignment.md).

The Admin UI at `/ui` owns models, providers, virtual keys, budgets and teams. The shipped `config.yaml` has an empty model list. ChatGPT subscription sign-in at `/woow/chatgpt` supports multiple accounts and stores their tokens in PostgreSQL; runtime token files live on tmpfs. No provider credential is required to install.

## Fresh install

Prerequisites: Podman 4.9 or newer, rootless user systemd, linger, approximately 4 GiB RAM and outbound access to GHCR and Docker Hub.

```bash
git clone https://github.com/WOOWTECH/Woow_podman_litellm.git
cd Woow_podman_litellm
scripts/install.sh --dry-run
scripts/install.sh
tests/smoke.sh
```

The installer builds `localhost/woow-litellm:1.104.0-0.3.22-r1` locally, pulls the digest-pinned PostgreSQL image, creates the secrets, and starts the services. On the first boot it prepares the Woow database tables and salt copy, runs Prisma migrations, revokes old dashboard sessions when credentials changed, restores ChatGPT account files from the database, then opens port 4000. A failed preparation or migration keeps the proxy unavailable.

Default binding is `127.0.0.1:4000`. Change it through `~/.config/litellm/litellm.env` or `scripts/install.sh --bind <IP> --port <PORT>`. The local URL is `http://127.0.0.1:4000/ui`; its bootstrap user defaults to `admin` and its independent password is stored in the Podman secret `litellm-ui-password`. The API master key is a separate secret. Do not post credentials in tickets or chats. A public endpoint needs a separate TLS reverse proxy and access policy.

## Features

| Area | Podman implementation |
| --- | --- |
| LiteLLM and patches | 1.104.0 digest-pinned base plus the HA 0.1.16 reviewed compatibility and security patch chain |
| Woow plugin | PaaS 0.3.22 shared eleven files, byte-checked against the lock; extra session revocation module |
| ChatGPT subscriptions | Browser and device login, multi-account routing, DB-backed account tokens and tmpfs runtime files |
| API and UI | `/v1`, `/ui`, `/woow/chatgpt`, `/docs` (can be turned off); admin authentication and HttpOnly UI cookie hardening |
| Usage and error handling | 90-day spend log retention (a setting), no prompt/response spend logging, SSE keepalive, bounded request size, timeout and retry hints, budget and usage limit handling; health checks do not change LiteLLM's shared prices |
| Database | PostgreSQL 17.11, one named volume for data; a systemd timer runs `scripts/backup.sh --daily` at 19:00 UTC and keeps seven daily dumps |

The PaaS operator, tenant plans, Kubernetes NetworkPolicy, Cloudflare ingress, and its separate management MCP service are platform components. This single-host package exposes no ingress or MCP service automatically. The LiteLLM Admin UI can configure model providers and MCP connections supported by LiteLLM.

## Settings

Host settings live in `~/.config/litellm/litellm.env` (0600). Edit it and re-run `scripts/install.sh`, or use the Cockpit page Tools > Applications > LiteLLM > Settings: it runs this package's `scripts/settings.py` (app settings protocol v2) with the fields declared in `config/settings.json`.

Cockpit finds the checkout through `~/.config/litellm/package-dir`. A normal install updates this path only after the health checks and smoke test pass. With `--no-start`, the path updates after a successful daemon reload. A dry run leaves it alone. [Keep the previous checkout](DEPLOYMENT.md#61-upgrading) so Cockpit can still use it if an upgrade fails.

| Setting | Env key | Default | Takes effect |
| --- | --- | --- | --- |
| Admin UI user | `LITELLM_UI_USERNAME` | `admin` | installer re-run; signs out every Admin UI session |
| Admin UI session length | `LITELLM_UI_SESSION_DURATION` | `4h` (1h-24h) | installer re-run; later sign-ins |
| Log level | `LITELLM_LOG` | `WARNING` (`ERROR` or `WARNING` only) | installer re-run |
| Spend log retention | `LITELLM_SPEND_LOGS_RETENTION` | `30d` | installer re-run (rendered into `config.yaml`) |
| Breached-password check | `LITELLM_PASSWORD_BREACH_CHECK` | `true` | installer re-run; only `false` is written into `config.yaml`, on leaves LiteLLM's own setting |
| API docs (`/docs`) | `LITELLM_API_DOCS` | `false` | installer re-run; off = `/docs`, `/redoc`, `/openapi.json` answer 404 |
| Custom environment variables | `~/.config/litellm/litellm-extra.env` | empty | LiteLLM restart |

These defaults apply to new installations and are also the defaults in `config/settings.json`, which the settings page shows. Upgrades preserve explicit values. Older environment files without session, retention or API docs settings get 24 hours, 90 days and enabled docs written in by the installer, so they keep their previous behavior. A log level of an older package moves to the nearest offered one: `INFO` and `DEBUG` become `WARNING`, `CRITICAL` becomes `ERROR`. Back up any usage records you need before shortening retention.

The page applies with `scripts/install.sh --no-pull` (no image build or pull), which restarts LiteLLM, or starts it when it was stopped, like any installer run; it is unavailable for about a minute. A change of the custom variables alone only restarts a running LiteLLM: a stopped one reads them at its next start. Custom variables cannot override what the package manages (database, keys, Admin UI user, API docs, `WOOW_*`, `PRISMA_*` and more); keep keys out of them. Port, bind address and CPU/memory limits are not on the page; rotate the master key and the UI password with `scripts/rotate-secrets.sh` (the salt key is never rotated); models, provider keys and ChatGPT subscriptions stay in the LiteLLM UI (`/ui`, `/woow/chatgpt`). See [CHANGELOG.md](CHANGELOG.md).

## Update only the Cockpit settings source

Cockpit can read the new settings program, guide and changelog without reinstalling LiteLLM. The switch changes `~/.config/litellm/package-dir`. It leaves the running services, images, database and backup schedule alone. Applying settings from the page later can still restart LiteLLM.

Use the service owner's account. Confirm that the service is healthy, a recovery backup is available and no installation, backup or settings job is in progress. Keep the current checkout in place. The daily backup service can still refer to its absolute path. Use the update that matches the exact installed revision.

For the hourly sign-in menu, start from `12de2a3622daae78a39f78872a89df9efed9e3ab` (`package-2026-12-15.2`). Use a reviewed successor whose first parent is `c8c2cb2653a774c3d9551e54689fdeb5dda91e33` (`package-2026-12-17`). That base release has the menu but its tool cannot make this switch. Only this command, its test, both READMEs and the changelog may differ from the base. Use the successor's full commit ID as `TARGET`.

The check and switch stop if the saved sign-in duration, log level or retention period is outside the menu. Review the named field before proceeding. The tool never converts settings or fills in missing keys. For absent settings, Cockpit continues to display 24h, INFO, 90d and API docs enabled. The new installation defaults apply only to new installs. Rollback uses the original receipt and leaves the environment untouched.

The release that offers only `ERROR` and `WARNING` as log levels is not a switch target: update to it with `scripts/upgrade.sh`, which also moves a stored `INFO`, `DEBUG` or `CRITICAL`.

For the retention label update, the installed checkout must be `12782f8a65fb59482cd08bba0f7f6e8a6da85b8a` (package-2026-12-14). Use a reviewed release that includes the updated switch tool. The earlier `package-2026-12-15` contains the new label but its switch tool cannot perform this transition. The tool verifies the exact settings file from that package. All seven fields, the five retention choices and the 90-day default stay in place.

For the earlier switch to package-2026-12-14, use that release's command from one of these installed revisions.

- `3afb50133930e3daafffb0b4686a28c527538387` (settings engine 2.0.5)
- `22d2846e212c7390cf5465b425b3a45532547515` (upgrade rollback fix)

Use a separate, clean Git checkout of the approved update under the same home directory. Get the full 40-character commit ID from the reviewed release record and set `TARGET` to that value. Verify the new checkout against it before running any code. From the new directory, run the read-only check first.

```bash
python3 -I -B scripts/cockpit-source.py --target-commit "$TARGET"
```

If the check passes, run the same command with `--apply` and save the returned receipt ID. Reopen **Tools → Applications → LiteLLM → Settings**. Check the seven fields and the updated guide and changelog without applying settings. The image version stays the same.

To undo that switch, set `ID` to its committed receipt ID and run the following command from the same new checkout.

```bash
python3 -I -B scripts/cockpit-source.py --rollback "$ID"
```

Verify the previous path and guide. This restores the pointer only. A receipt is valid for the exact pointer it published. Rolling back one update does not reactivate an older receipt. Keep both directories and the receipts under `~/.local/state/litellm/cockpit-source/`. If any command fails, check the pointer, receipt and active jobs before proceeding. Never overwrite a conflicting change or remove a lock to force a retry.

## Upgrade and data

To move from `1.104.0-0.3.22` (or `1.104.0-0.3.16`) to `1.104.0-0.3.22-r1`, run `scripts/upgrade.sh` from a separate checkout of the new version. It builds the new local image and restarts LiteLLM with it. The previous image (`localhost/woow-litellm:1.104.0-0.3.22` or `1.104.0-0.3.16`) is kept for rollback; remove it with `podman rmi` once the new version is accepted. `scripts/cockpit-source.py` cannot switch to this version.

`scripts/upgrade.sh` creates a `pg_dump` before changing the proxy. A pre-existing PostgreSQL **16** volume is deliberately rejected by `scripts/install.sh`: PostgreSQL 17 cannot read a PostgreSQL 16 data directory. Export that database with the old package and restore it into a new PostgreSQL 17 volume, preserving the original `LITELLM_SALT_KEY`. Do not remove the original volume until an independently stored dump has been checked. See [migration instructions](docs/alignment.md#postgresql-16-to-17).

```bash
scripts/backup.sh
scripts/restore.sh <backup-dir> --with-secrets
scripts/rotate-secrets.sh --master
scripts/rotate-secrets.sh --ui
systemctl --user status litellm litellm-postgres
```

`scripts/backup.sh` stores a database dump and the salt key under a private host directory; copy that backup off the host. `scripts/restore.sh` drops and recreates the target database, so use it only for an intended restore. The salt key must stay with the database or encrypted provider credentials become unreadable.

## Verification status

The Dockerfile patch chain and Quadlet rendering have been checked locally. The release should only be called deployed after `scripts/install.sh` and `tests/smoke.sh` pass on its intended host. No paid model request is made by the smoke test.
