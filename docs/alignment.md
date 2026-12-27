# LiteLLM source alignment (2026-12-25)

This Podman package was compared with:

- Gitea `woow-paas/woow-paas-charts` commit `d6932b8d60b9717beee0f075ff45e11cf71715a7`, `charts/litellm` Chart 0.3.22, appVersion 1.104.0. Merged main `0837ac05` has the same chart files apart from one test.
- GitHub `WOOWTECH/Woow_ha_litellm` main `7ca42756e993209ef498a956c21857557e59703b`, add-on 0.1.16, for the image patch chain. Its plugin copy is still at chart 0.3.16; the HA sync to 0.3.22 was not merged when this was written.
- `image/plugin.lock.json` lists the eleven plugin files shared with the HA add-on, all byte-identical to the PaaS commit above. `woow_revoke_ui_sessions.py` is a twelfth PaaS-only file included here; it did not change since 0.3.16.

| Area | Podman implementation | Source |
| --- | --- | --- |
| Proxy version | 1.104.0 non-root upstream image by digest, with locally built overlay | HA `litellm/Dockerfile`, PaaS `Chart.yaml` |
| Compatibility/security patches | Eleven hash-guarded patch installers in the same order as HA | HA `litellm/patches/`, `litellm/Dockerfile` |
| Python dependency repair | Hash-locked `multidict` 6.9.1 wheel overlay | PaaS `paas-odoo-ci/litellm/overlay/` at `5c41784675314062fee49bc1f47ad61249b725df` |
| Woow plugin | Exact eleven locked files plus session revocation | PaaS `charts/litellm/files/`, HA `woow-plugin.lock.json` |
| Health-check prices and budget estimate | `WOOW_HEALTH_PRICE_GUARD=on` and `WOOW_BUDGET_TOOL_CHOICE_COUNT=on` in the Quadlet unit | PaaS `sitecustomize.py` defaults (the chart sets neither variable) |
| Models and keys | Empty `model_list`; Admin UI and PostgreSQL own tenant models and provider credentials | PaaS `templates/configmap.yaml` |
| ChatGPT accounts | Multi-account login and routing; DB copy restored into tmpfs before HTTP starts; root-owned deployment flag baked into the Podman image and gated by `WOOW_CHATGPT_ENABLED` | PaaS `woow_chatgpt.py`, `woow_chatgpt_plugin.py`; HA subscription policy adapted for Podman |
| Admin authentication | Independent master key and UI password, default username `admin`; session revocation and HttpOnly cookie hardening | PaaS `woow_revoke_ui_sessions.py`, `woow_ui_cookie_hardening.py` |
| Spend and API behaviour | 90-day retention, no prompts/responses in spend logs, SSE pings, no server retries, 90-second upstream timeout, 32 MiB request cap | PaaS `values.yaml`, `templates/configmap.yaml` |
| Database | PostgreSQL 17.11 with one persistent volume; salt key copied into DB and checked on startup | PaaS `templates/scripts-configmap.yaml`, `postgresql.image` |
| Backups | Daily host dump at 19:00 UTC, keep 7; upgrade takes a pre-migration dump | PaaS `backup` defaults, adapted for systemd |

The PaaS image tag recorded at the previous alignment, `20261024.0943`, includes a separate `paas-odoo-ci` vendor bundle. This package uses the reviewed HA patch chain plus the PaaS hash-locked multidict repair on the same pinned upstream base. The eleven shared plugin files are identical; this does **not** establish binary equivalence to that PaaS vendor image. The PaaS PostgreSQL image also contains pgvector, whereas this package uses the digest-pinned official PostgreSQL 17.11 image. No pgvector-dependent LiteLLM feature is configured here.

Chart 0.3.19 to 0.3.22 also added PaaS-only options that are off by default and are not shipped here: explicit-only model names (`woow_explicit_models.py`), Google Workload Identity, the member response mask (`woow_member_mask.py`) and upstream cancel on disconnect (`woow_stream_cancel.py`), with their `sitecustomize.py` fragments. The 0.3.17 session duration and breached-password check are chart settings; this package already has both.

PaaS-specific tenant provisioning, Kubernetes NetworkPolicy, public Cloudflare ingress, HA Supervisor integration, and the separate `mcp-litellm` management template are outside the single-host Podman package. MCP connections can be set up through LiteLLM, but this package does not deploy an MCP server.

## Chart 0.3.23 check (2026-12-27)

Compared again with Gitea `woow-paas/woow-paas-charts` merge commit `f5ff840222cffc11f2318aa20b5a078bea082151` (PR #393, `charts/litellm` Chart 0.3.23).

- All twelve files in `image/plugin/` (the eleven locked files and `woow_revoke_ui_sessions.py`) have the same SHA-256 and size as `charts/litellm/files/` at that commit. `image/plugin.lock.json` (source `d6932b8`, Chart 0.3.22) still matches them, and the image is unchanged.
- Between `d6932b8` and `f5ff8402` the only LiteLLM chart changes are the member response mask (`woow_member_mask.py`, `sitecustomize_member_mask.py`), its tests and CI step, the Chart version, and one `values.yaml` comment. No new values keys.
- The member response mask is PaaS-only and off by default; this package does not ship it (see the PaaS-only paragraph above), so nothing is copied. `WOOWTECH/Woow_ha_litellm` 0.1.17 (`78fce233`, plugin source `d6932b8`) does not ship it either.
- The package version stays `1.104.0-0.3.22`: the image tag changes only when the image content changes.

## PostgreSQL 16 to 17

An existing PG16 data directory cannot be opened by PG17. `scripts/install.sh` checks `PG_VERSION` and stops before changing units or secrets. For a migration:

1. On the old installation, run `scripts/backup.sh`. Verify the dump's `.sha256` and securely copy the whole backup directory, especially `secrets.env`, off the host.
2. On a fresh host or a separate Podman user with no `litellm-pgdata` volume, install this version. This creates a PG17 database and new temporary secrets.
3. Run `scripts/restore.sh <copied-backup-directory> --with-secrets --yes`. It replaces the temporary database and master/salt secrets with the old backup values, then starts the proxy and runs `tests/smoke.sh`.
4. Check `/health/readiness`, `/v1/models`, `/ui`, `/woow/chatgpt`, and the timer. Update the client endpoint only after acceptance. Keep the original PG16 volume until the new instance is verified.

Restoring a dump from PG16 to PG17 can expose SQL extension or schema incompatibilities. The restore script exits on errors and leaves a failed target for inspection; do not discard the original volume or backup. No in-place destructive migration is automated.

## Client error mask: internal hosts of any scheme (2026-12-27, candidate)

`image/patches/woow_client_guard.py` and `image/patches/apply_m4_batch1.py` are copied byte for byte from `WOOWTECH/Woow_ha_litellm` branch `fix/client-guard-any-scheme-20261227` (`4817444`, PR #36), the owner of the patch chain. The client-facing error mask now hides an internal host in any `scheme://` URL (postgresql, redis, mysql, amqp, mongodb, ...), not only http/ws/grpc; public URLs are unchanged. Found by the runtime test of PR #19 (run 52118228076): `postgresql://…@litellm-postgres.svc:5432` kept its host name.

- `woow_client_guard.py` SHA-256 `537bcb23ae42b54a542f890c770ded178099d969724da188a08250786d0b09b5` (was `6acec556…`); `apply_m4_batch1.py` pins it.
- The image content changes, so the local image tag moves to `1.104.0-0.3.24`. `0.3.24` is the planned PaaS chart version: the PaaS image gets the same file through `paas-odoo-ci/litellm/vendor/`, and the chart that switches to that image is expected to be 0.3.24. If PaaS ships it under another chart version, rename this version before merging.
- The plugin files and `image/plugin.lock.json` (source `d6932b8`, Chart 0.3.22) are unchanged.
