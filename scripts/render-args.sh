# shellcheck shell=bash
# scripts/render-args.sh: values computed from ~/.config/litellm/litellm.env. Sourced by
# scripts/install.sh and tests/dryrun.sh (and tests/app-settings.sh), so CI renders exactly what
# a host gets. Each value is checked here: a bad one stops the install before anything is written.
#
#   litellm_setting_defaults        KEY=VALUE of the settings added after the first release, at the
#                                   value that keeps the earlier behaviour; an env file written
#                                   before them renders these, and install.sh adds them to it
#   render_args <envfile>           QL_ENV is loaded; sets RENDER_ARGS=(KEY=VALUE...) for quadlet/*
#                                   and config/config.yaml
#   render_config <envfile> <dir>   config/config.yaml rendered with those values -> <dir>, 0644

# litellm_log_level <stored value>: the level an env file keeps. The settings page, the HA add-on and PaaS offer
# ERROR and WARNING only (more verbose levels write request data into the log). A value of an older package moves
# to the nearest offered level: CRITICAL -> ERROR; INFO, DEBUG or a missing key -> WARNING. Anything else is
# printed unchanged, and render_args refuses it.
litellm_log_level() {
  case $1 in
    CRITICAL) printf 'ERROR' ;;
    INFO | DEBUG | '') printf 'WARNING' ;;
    *) printf '%s' "$1" ;;
  esac
}

litellm_setting_defaults() {
  printf '%s\n' LITELLM_UI_SESSION_DURATION=24h LITELLM_SPEND_LOGS_RETENTION=90d \
    LITELLM_API_DOCS=true LITELLM_PASSWORD_BREACH_CHECK=true
}

render_args() {
  local kv session retention docs breach
  local -A value=()
  ql_assert_match LITELLM_LOG "$(ql_env_get LITELLM_LOG '')" 'ERROR|WARNING'
  while IFS= read -r kv; do
    value[${kv%%=*}]=$(ql_env_get "${kv%%=*}" "${kv#*=}")
  done < <(litellm_setting_defaults)
  # How long an Admin UI sign-in lasts (LiteLLM's own default is 24h); the HA add-on allows 1h-24h.
  session=${value[LITELLM_UI_SESSION_DURATION]}
  ql_assert_match LITELLM_UI_SESSION_DURATION "$session" '([1-9]|1[0-9]|2[0-4])h'
  # general_settings.maximum_spend_logs_retention_period: <n>d or <n>h, like the HA add-on.
  retention=${value[LITELLM_SPEND_LOGS_RETENTION]}
  ql_assert_match LITELLM_SPEND_LOGS_RETENTION "$retention" '[1-9][0-9]{0,3}[dh]'
  # general_settings.password_policy_check_breached_passwords, written only to turn the check off,
  # like the HA add-on: since LiteLLM 1.103 a key in config.yaml beats the value saved in the Admin
  # UI, so "on" leaves the key out and LiteLLM's own setting applies (default: on).
  breach=${value[LITELLM_PASSWORD_BREACH_CHECK]}
  ql_assert_match LITELLM_PASSWORD_BREACH_CHECK "$breach" 'true|false'
  if [[ $breach == false ]]; then
    breach='password_policy_check_breached_passwords: false'
  else
    breach="# password_policy_check_breached_passwords is not set: LiteLLM's own setting applies (on by default)"
  fi
  docs=${value[LITELLM_API_DOCS]}
  # The API docs switch of the PaaS chart (litellm.apiDocs) and the HA add-on (api_docs): either
  # DOCS_URL=/docs (Swagger UI; ReDoc and /openapi.json stay at their defaults) or all three off.
  # shellcheck disable=SC2034 # RENDER_ARGS is read by the caller
  case $docs in
    true) RENDER_ARGS=('LITELLM_DOCS_ENV=Environment=DOCS_URL=/docs') ;;
    false) RENDER_ARGS=("LITELLM_DOCS_ENV=Environment=NO_DOCS=True"$'\n'"Environment=NO_REDOC=True"$'\n'"Environment=NO_OPENAPI=True") ;;
    *) ql_die "LITELLM_API_DOCS must be true or false (got '$docs')" ;;
  esac
  RENDER_ARGS+=("LITELLM_UI_SESSION_DURATION=$session" "LITELLM_SPEND_LOGS_RETENTION=$retention"
    "LITELLM_BREACH_CHECK_YAML=$breach")
}

render_config() {
  local -a RENDER_ARGS=()
  render_args "$1"
  # shellcheck disable=SC2154 # REPO is set by the script that sources this file
  ql_render "$REPO/config/config.yaml" "$1" "$REPO/quadlet/render-vars" "$2" "${RENDER_ARGS[@]}"
  chmod 644 "$2/config.yaml"
}
