# shellcheck shell=bash
# tests/dryrun.local.sh: repo-specific checks, sourced at the end of tests/dryrun.sh (which
# defines REPO, WORK, APP, failures and run_variant). CI runs it through tests/dryrun.sh.
# shellcheck disable=SC2154 # REPO and failures come from tests/dryrun.sh

local_fail() { echo "FAIL $*"; failures=$((failures + 1)); }
local_ok() { echo "ok   $*"; }

# podman 4.9.3 silently ignores Notify=healthy; the gate is litellm-postgres' ExecStartPost=.
if grep -rn '^[[:space:]]*Notify=' "$REPO/quadlet"; then
  local_fail "Notify= in quadlet/ (ignored by podman 4.9.3; use the ExecStartPost= gate)"
else
  local_ok "no Notify= in quadlet/"
fi
# The user manager has no multi-user.target.
if grep -rn 'multi-user\.target' "$REPO/quadlet"; then local_fail "multi-user.target in quadlet/"; else local_ok "no multi-user.target in quadlet/"; fi
if grep -q '^ExecStartPost=.*pg_isready -h 127\.0\.0\.1' "$REPO/quadlet/litellm-postgres.container" \
  && grep -qx 'Requires=litellm-postgres.service' "$REPO/quadlet/litellm.container"; then
  local_ok "litellm Requires= a postgres unit gated by ExecStartPost= pg_isready over TCP"
else
  local_fail "the readiness gate (ExecStartPost= pg_isready -h 127.0.0.1 + Requires=) is missing"
fi

# The PaaS model contract has no hard-coded provider keys or model slugs.
if grep -qx 'model_list: \[\]' "$REPO/config/config.yaml"; then
  local_ok "models are managed in the database"
else
  local_fail "config/config.yaml must not ship fixed models"
fi

# Pinned images only (STANDARD section 3): an exact version, no floating tag. Up to two suffixes, so the
# package revision tag <LiteLLM>-<chart>-r<N> (CHANGELOG) is accepted.
while IFS= read -r img; do
  if [[ $img =~ :[0-9]+\.[0-9]+(\.[0-9]+)?(-[A-Za-z0-9.]+){0,2}(@sha256:[a-f0-9]{64})?$ ]]; then local_ok "pinned $img"; else local_fail "not pinned: $img"; fi
done < <(sed -n 's/^Image=//p' "$REPO"/quadlet/*.container)

# The settings page (config/settings.json) stores values that scripts/render-args.sh renders. The
# variants above went through it exactly like install.sh: check the unit got them, and render
# config/config.yaml (which tests/dryrun.sh does not render) for every env file as well.
rendered_has() { # rendered_has <variant> <line>...: its rendered litellm.container has every line
  local variant=$1 line
  shift
  for line in "$@"; do
    if grep -qxF -- "$line" "$WORK/$variant/out/litellm.container" 2>/dev/null; then
      local_ok "$variant renders $line"
    else
      local_fail "$variant does not render $line"
    fi
  done
}
rendered_has example 'Environment=NO_DOCS=True' 'Environment=NO_REDOC=True' 'Environment=NO_OPENAPI=True' \
  'Environment=LITELLM_LOG=WARNING' 'Environment=LITELLM_UI_SESSION_DURATION=4h' \
  'EnvironmentFile=%h/.config/litellm/litellm-extra.env' \
  'Environment=WOOW_HEALTH_PRICE_GUARD=on' 'Environment=WOOW_BUDGET_TOOL_CHOICE_COUNT=on'
rendered_has fixture-lan 'Environment=DOCS_URL=/docs' 'Environment=LITELLM_UI_SESSION_DURATION=24h'
rendered_has fixture-locked-down 'Environment=NO_DOCS=True' 'Environment=NO_REDOC=True' \
  'Environment=NO_OPENAPI=True' 'Environment=LITELLM_UI_SESSION_DURATION=4h' 'Environment=UI_USERNAME=gw-admin'
if grep -q '^Environment=DOCS_URL=' "$WORK/fixture-locked-down/out/litellm.container" 2>/dev/null; then
  local_fail "fixture-locked-down still sets DOCS_URL with the API docs off"
else
  local_ok "fixture-locked-down sets no DOCS_URL"
fi
for env in "$REPO/config/litellm.env.example" "$REPO"/tests/fixtures/*.env; do
  name=$(basename "$env")
  out=$WORK/config-${name%%.*}
  if (ql_env_load "$env" && render_config "$env" "$out") >"$WORK/config-render.log" 2>&1 \
    && grep -qx 'model_list: \[\]' "$out/config.yaml" && ! grep -q '@@' "$out/config.yaml"; then
    local_ok "config/config.yaml renders with $name"
  else
    local_fail "config/config.yaml does not render with $name: $(tr '\n' ' ' <"$WORK/config-render.log")"
  fi
done
if grep -qx '  maximum_spend_logs_retention_period: "30d"' "$WORK/config-litellm/config.yaml" \
  && grep -qx '  maximum_spend_logs_retention_period: "30d"' "$WORK/config-locked-down/config.yaml"; then
  local_ok "config.yaml: the spend log retention follows the env file"
else
  local_fail "config.yaml: the spend log retention does not follow the env file"
fi
# Like the HA add-on, the breached-password key is written only to turn the check off: since
# LiteLLM 1.103 a key in config.yaml beats the value saved in the Admin UI.
breach_key='^[[:space:]]*password_policy_check_breached_passwords[[:space:]]*:'
if ! grep -qE "$breach_key" "$WORK/config-litellm/config.yaml" \
  && ! grep -qE "$breach_key" "$WORK/config-lan/config.yaml" \
  && [[ $(grep -cE "$breach_key" "$WORK/config-locked-down/config.yaml") == 1 ]] \
  && grep -qx '  password_policy_check_breached_passwords: false' "$WORK/config-locked-down/config.yaml"; then
  local_ok "config.yaml: breached-password check absent when on, false when off"
else
  local_fail "config.yaml: the breached-password key must be absent when on and false when off"
fi

# Loopback by default; no cloudflared anywhere (the k3s tunnel token must never be reused).
if grep -qx 'LITELLM_BIND=127.0.0.1' "$REPO/config/litellm.env.example"; then local_ok "example binds 127.0.0.1"; else local_fail "config/litellm.env.example must default to LITELLM_BIND=127.0.0.1"; fi
if grep -rniE '^Image=.*cloudflared' "$REPO/quadlet"; then local_fail "a cloudflared container is defined"; else local_ok "no cloudflared container"; fi

# ------------------------------------------------------------------------------------------
# Regression: --purge-images must never touch an image this package did not build.
#
# It used to collect the Image= lines of the installed and repo units, which for LiteLLM are
# both PINNED UPSTREAM images (ghcr.io/berriai/litellm, docker.io/library/postgres), and
# `podman rmi` them. On a test host that only untagged them, because production pins the
# sibling tag postgres:16.15-alpine with the same image ID; on a host that pins this exact
# tag it would delete a base image a live stack depends on. The omnigent and code-server
# packages only ever remove their own localhost/* images; this now matches them.
#
# The test runs the real scripts/uninstall.sh --purge-images against a stub podman that
# reports both upstream images as present, and fails if either is named for removal.
purge_stub=$WORK/purge-images-stub
mkdir -p "$purge_stub/bin" "$purge_stub/qdir" "$purge_stub/state"
cat >"$purge_stub/bin/podman" <<'STUB'
#!/usr/bin/env bash
# Just enough podman for uninstall.sh --purge-images --dry-run. `images` reports the two
# pinned upstream images as present on the host; `rmi` is a hard failure, because a dry run
# must not reach it and a real run must never be asked to remove one of these.
case ${1:-} in
  --version) echo "podman version 4.9.3" ;;
  images)
    printf 'ghcr.io/berriai/litellm:v1.83.14-stable\n'
    printf 'docker.io/library/postgres:16.15-alpine3.24\n'
    printf 'docker.io/library/postgres:16.15-alpine\n'
    ;;
  image) [[ ${2:-} == exists ]] && exit 0 ;;
  volume | secret | network) [[ ${2:-} == exists ]] && exit 1 ;;
  rmi) echo "STUB-RMI ${*:2}" >&2; exit 0 ;;
  ps) : ;;
  *) : ;;
esac
exit 0
STUB
cat >"$purge_stub/bin/systemctl" <<'STUB'
#!/usr/bin/env bash
exit 0
STUB
chmod 755 "$purge_stub/bin/podman" "$purge_stub/bin/systemctl"

purge_out=$WORK/purge-images.out
purge_rc=0
PATH=$purge_stub/bin:$PATH \
  QL_QUADLET_DIR=$purge_stub/qdir QL_STATE_ROOT=$purge_stub/state QL_CONFIG_ROOT=$purge_stub \
  bash "$REPO/scripts/uninstall.sh" --purge-images --dry-run >"$purge_out" 2>&1 || purge_rc=$?
if ((purge_rc != 0)); then
  local_fail "uninstall.sh --purge-images --dry-run exited $purge_rc: $(tr '\n' ' ' <"$purge_out")"
elif grep -qE 'would remove image (ghcr\.io|docker\.io|registry\.|quay\.)' "$purge_out" \
  || grep -q 'STUB-RMI' "$purge_out"; then
  local_fail "--purge-images names an upstream image for removal: $(grep -E 'image|STUB-RMI' "$purge_out" | tr '\n' ' ')"
else
  local_ok "--purge-images leaves the pinned upstream images alone"
fi
