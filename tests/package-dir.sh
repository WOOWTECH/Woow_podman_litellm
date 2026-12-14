#!/usr/bin/env bash
# Real install/upgrade, manifest writes, locks and rollback. No host manager, secrets or network.
set -euo pipefail
umask 077
src=$(cd "$(dirname "$0")/.." && pwd -P)
work=$(mktemp -d "${TMPDIR:-/tmp}/litellm-pointer.XXXXXX")
trap 'rm -rf -- "$work"' EXIT
pkg="$work/new checkout"
mkdir -p "$pkg"/{config,scripts/lib,tests} "$work/bin"
cp "$src"/scripts/{install,upgrade,render-args}.sh "$pkg/scripts/"
cp "$src"/config/{litellm.env.example,config.yaml} "$pkg/config/"
cp -r "$src/quadlet" "$pkg/"
cp "$src/scripts/lib/quadlet-lib.sh" "$pkg/scripts/lib/"
# Replace only host interactions in the fixture's copy. Keep file operations real.
cat >>"$pkg/scripts/lib/quadlet-lib.sh" <<'LIB'

ql_require_rootless() { :; }
ql_require_user_systemd() { :; }
ql_preflight() { :; }
ql_enable_linger() { :; }
ql_check_container_collision() { :; }
ql_check_unit_shadow() { :; }
ql_dryrun() { :; }
ql_pull_images() { :; }
ql_secret_ensure() { :; }
ql_apply_units() { : >"$HOME/applied"; }
ql_wait_container_healthy() {
  : >"$HOME/health"
  [[ $FAIL != health || -f $HOME/restarted ]]
}
ql_wait_http() { : >"$HOME/readiness"; [[ $FAIL != readiness ]]; }
LIB

cat >"$work/bin/double" <<'MOCK'
#!/usr/bin/env bash
set -eu
case ${0##*/} in
  podman)
    case "$1 $2" in
      'volume exists') exit 1 ;;
      'image inspect'|'secret inspect') echo synthetic ;;
    esac ;;
  systemctl)
    case $2 in
      daemon-reload) : >"$HOME/reloaded"; [[ $FAIL != reload ]] ;;
      restart) : >"$HOME/restarted" ;;
    esac ;;
  cat)
    if (($# == 0)) && [[ -e $HOME/smoked && ! -e $HOME/restarted ]]; then
      : >"$HOME/summary"
      [[ $FAIL != summary ]] || exit 1
    fi
    exec /bin/cat "$@" ;;
  mktemp)
    if [[ $FAIL == stage && ${!#} == "$HOME/.config/litellm/package-dir."* ]]; then
      : >"$HOME/stage-failed"
      exit 1
    fi
    exec /usr/bin/mktemp "$@" ;;
  mv)
    if [[ ${!#} == "$HOME/.config/litellm/package-dir" ]]; then
      [[ -e $HOME/summary || -e $HOME/reloaded ]] || touch "$HOME/early"
      : >"$HOME/publish"
      [[ $FAIL != rename ]] || exit 1
    fi
    exec /bin/mv "$@" ;;
  smoke.sh)
    if [[ -e $HOME/restarted ]]; then
      [[ ! -v SMOKE_FORCE_FAIL && $(<"$UNIT") == previous ]]
      : >"$HOME/restored"
    else
      [[ -f $HOME/applied && $(<"$UNIT") != previous ]]
      : >"$HOME/smoked"
      [[ $SMOKE_FORCE_FAIL == 0 ]]
    fi ;;
  ss) exit 0 ;;
  *) exit 97 ;;
esac
MOCK
chmod +x "$work/bin/double"
for cmd in podman systemctl loginctl systemd-run curl ss cat mv mktemp; do ln -s double "$work/bin/$cmd"; done
ln -s "$work/bin/double" "$pkg/tests/smoke.sh"

check() (
  set -e
  local action=$1 initial=$2 fault=$3 rc=0 smoke=0
  local home=$work/$1-$2-$3
  local ptr=$home/.config/litellm/package-dir state=$home/.local/state/woow-quadlet/litellm
  local unit=$home/.config/containers/systemd/litellm.container
  mkdir -p "${ptr%/*}" "${unit%/*}" "$state"
  printf '/old checkout' >"$home/old" # Preserve the bytes even without a trailing newline.
  case $initial in
    previous) cp "$home/old" "$ptr" ;;
    directory) mkdir "$ptr" ;;
  esac
  echo previous >"$unit"
  sha256sum "$unit" >"$state/manifest"
  cp "$state/manifest" "$home/before"
  local -a args=()
  case $action in
    upgrade) args=(upgrade.sh --no-backup) ;;
    install) args=(install.sh --no-pull) ;;
    files) args=(install.sh --no-start --no-pull) ;;
    dry) args=(install.sh --dry-run) ;;
  esac
  [[ $fault != smoke ]] || smoke=1
  env -i HOME="$home" PATH="$work/bin:/usr/bin:/bin" TMPDIR="$home" UNIT="$unit" \
    FAIL="$fault" SMOKE_FORCE_FAIL="$smoke" "$pkg/scripts/${args[0]}" "${args[@]:1}" \
    >"$home/output" 2>&1 || rc=$?
  if [[ -e $home/early ]]; then echo "  published too early ($action, $initial, $fault)"; fi
  if [[ $action == upgrade && -e $home/restored ]] && cmp -s "$ptr" - <<<"$pkg"; then
    echo "  restored old unit but kept new checkout ($initial, $fault)"
  fi
  [[ ! -e $state/lock.d ]]
  if [[ $fault == none ]]; then
    [[ $rc == 0 ]]
  else
    [[ $rc != 0 ]]
    case $fault in
      health) [[ -f $home/health && ! -f $home/smoked ]] ;;
      readiness) [[ -f $home/readiness && ! -f $home/smoked ]] ;;
      smoke) [[ -f $home/smoked ]] ;;
      summary) [[ -f $home/summary ]] ;;
      reload) [[ -f $home/reloaded ]] ;;
      stage) [[ -f $home/stage-failed ]] ;;
      rename) [[ -f $home/publish ]] ;;
    esac
    if [[ $action == upgrade ]]; then
      [[ $rc == 1 && -f $home/restored ]]
      cmp -s "$state/manifest" "$home/before"
      sha256sum -c --status "$state/manifest"
    fi
  fi
  if [[ $fault == none && $action != dry ]]; then
    [[ -f $ptr && $(stat -c %a "$ptr") == 600 && ! -f $home/early ]]
    cmp -s "$ptr" - <<<"$pkg"
    if [[ $action == files ]]; then
      [[ -f $home/reloaded && ! -e $home/applied ]]
    else
      [[ -f $home/smoked && ! -e $home/restarted ]]
    fi
  else
    case $initial in
      previous) cmp -s "$ptr" "$home/old" ;;
      absent) [[ ! -e $ptr && ! -L $ptr ]] ;;
      directory) [[ -d $ptr && -z $(ls -A "$ptr") ]] ;;
    esac
  fi
  [[ ! -e $home/early ]]
  if compgen -G "$ptr.*" >/dev/null; then exit 1; fi
)

failed=0
run() {
  local status
  set +e
  check "$@"
  status=$?
  set -e
  if ((status)); then
    echo "FAIL $*"
    failed=$((failed+1))
  else
    echo "PASS $*"
  fi
}
for start in previous absent; do
  run dry "$start" none
  run files "$start" reload
  run files "$start" none
  run install "$start" smoke
  run install "$start" none
  for fault in health readiness smoke summary stage rename none; do run upgrade "$start" "$fault"; done
done
run install directory invalid
echo "package-dir: $failed failed"
((failed == 0))
