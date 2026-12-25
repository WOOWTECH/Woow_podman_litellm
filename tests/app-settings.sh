#!/usr/bin/env bash
# tests/app-settings.sh: the app settings contract of this package (protocol v2; Woow_cockpit app-settings/README.md),
# run the way the Cockpit page runs it (python3 -I scripts/settings.py <verb>, as the app's owner) against a
# throw-away home directory. systemctl, systemd-run and podman are PATH shims: nothing here touches the real systemd,
# Podman, the installed app or the owner's home directory. Needs bash, python3 (3.8+) and sha256sum only.
#
#   - scripts/lib/woow_app_settings.py is the pinned engine 2.0.5 byte for byte, scripts/settings.py the unchanged
#     stub (Woow_cockpit app-settings/VERSIONS);
#   - config/settings.json passes the engine's validation: get on a fresh home whose env file is the example, every
#     field reads back its fresh-install value without a "problem", secrets only as {"set": false};
#   - apply checks values, stores them (env file stays 0600, other lines kept) and hands the run to exactly one
#     transient unit (systemd-run argv); a runtime field try-restarts only its declared, running units;
#   - secrets never reach stdout, argv, the status files or the log;
#   - maintenance actions need their confirmation and start the same transient unit;
#   - doc guide/changelog serve the package's documents.
set -euo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
cd "$REPO"

# Woow_cockpit app-settings/VERSIONS, engine 2.0.5. Upgrading the engine = copy both files again and change both lines.
ENGINE_SHA256=ee7946dc840730c6807f2173b640c0084dd43b2e8fa00deec69771d0e6ef33d2
STUB_SHA256=5c7bd0a37490c10aa7caccb4b031130f44470ad69c2fc964aa977aef7e020ee7
printf '%s  %s\n' "$ENGINE_SHA256" scripts/lib/woow_app_settings.py "$STUB_SHA256" scripts/settings.py |
  sha256sum -c --quiet -
grep -qx "ENGINE_VERSION = '2.0.5'" scripts/lib/woow_app_settings.py
echo 'app-settings: ok: engine 2.0.5 and scripts/settings.py match the pinned engine and stub'

python3 -I - "$REPO" <<'PY'
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

REPO = Path(sys.argv[1])
MANIFEST = json.loads((REPO / 'config/settings.json').read_text(encoding='utf-8'))
APP = MANIFEST['app']
QUADLET_APP = MANIFEST.get('quadlet_app', APP)
ENV_REL = MANIFEST['env_file']

# ---- this package ---------------------------------------------------------------------------------------------
ENV_EXAMPLE = REPO / 'config/litellm.env.example'
EXTRA_ENV = '.config/litellm/litellm-extra.env'
EXTRA_FILES = {EXTRA_ENV: ''}             # files install.sh creates next to the env file
FIELDS = ['ui_username', 'ui_session_duration', 'log_level', 'spend_logs_retention', 'password_breach_check',
          'api_docs', 'env_vars']         # in manifest order
ACTIONS = []
# One change per apply mode the package uses: (set, confirm, env lines expected afterwards in <file>).
INSTALL_CHANGE = ({'spend_logs_retention': '90d', 'api_docs': True}, [],
                  {ENV_REL: ['LITELLM_SPEND_LOGS_RETENTION=90d', 'LITELLM_API_DOCS=true']})
RUNTIME_CHANGE = ({'env_vars': [{'name': 'HTTPS_PROXY', 'value': 'http://proxy.lan:3128'}]}, [],
                  {EXTRA_ENV: ['HTTPS_PROXY=http://proxy.lan:3128']})
SECRET_FIELD = None                       # a password field stored in an env file, e.g. 'minimax_api_key'
RESERVED_ENV = 'LITELLM_MASTER_KEY'       # a name the env_list must refuse (None: no env_list)
BAD_SELECT = ('log_level', 'TRACE')       # (select field, value not among its options)
ACTION = None
# ----------------------------------------------------------------------------------------------------------------

SHIM = r'''#!/usr/bin/python3 -I
"""systemctl, systemd-run, podman and git (symlinked under each name): appends each call to $SHIM_LOG (argv only,
never stdin) and answers from $SHIM_STATE. systemd-run runs the unit's command at once when state systemd_run is
"exec", else it only records it."""
import json, os, subprocess, sys
tool, args = os.path.basename(sys.argv[0]), sys.argv[1:]
with open(os.environ['SHIM_STATE'], encoding='utf-8') as handle:
    state = json.load(handle)


def record(**extra):
    with open(os.environ['SHIM_LOG'], 'a', encoding='utf-8') as handle:
        handle.write(json.dumps({'tool': tool, 'argv': args, **extra}) + '\n')


def save():
    with open(os.environ['SHIM_STATE'], 'w', encoding='utf-8') as handle:
        json.dump(state, handle)


if tool == 'systemctl':
    words = [word for word in args if word != '--user']
    record()
    if words[0] == 'is-active':
        sys.exit(0 if words[-1] in state.get('active', []) else 3)
    if words[0] == 'show':
        if '--property=LoadState' in words and '--property=ActiveState' in words:
            if state.get('show_exit'):
                sys.exit(state['show_exit'])
            unit = words[1]
            active = unit in state.get('active', [])
            print('LoadState=' + ('loaded' if active else 'not-found'))
            print('ActiveState=' + ('active' if active else 'inactive'))
            sys.exit(0)
        prop = next(word.split('=', 1)[1] for word in words if word.startswith('--property='))
        if prop == 'LoadState':
            print('loaded' if words[-1] in state.get('loaded', []) else 'not-found')
        else:
            print('active' if words[-1] in state.get('running', []) else 'inactive')
    sys.exit(0)
if tool == 'systemd-run':
    record()
    if state.get('systemd_run') == 'exec':
        with open(os.environ['SHIM_RUN_OUT'], 'a', encoding='utf-8') as out:
            subprocess.run(args[args.index('--') + 1:], stdin=subprocess.DEVNULL, stdout=out, stderr=out)
    sys.exit(0)
if tool == 'podman':
    secrets = state.setdefault('secrets', {})
    if args[:2] == ['secret', 'create']:
        record(stdin_bytes=len(sys.stdin.read()))
        secrets[args[-2]] = dict(args[i + 1].split('=', 1) for i, word in enumerate(args) if word == '--label')
        save()
        sys.exit(0)
    record()
    if args[:2] == ['secret', 'inspect']:
        if args[-1] not in secrets:
            print('Error: no secret with name or id: no such secret', file=sys.stderr)
            sys.exit(125)
        print(json.dumps([{'Spec': {'Name': args[-1], 'Labels': secrets[args[-1]]}}]))
    sys.exit(0)
record()
sys.exit(1)
'''


def fail(message):
    sys.exit(f'app-settings: FAIL: {message}')


def check(condition, message):
    if not condition:
        fail(message)


work = Path(tempfile.mkdtemp(prefix='app-settings.'))
home, shims = work / 'home', work / 'bin'
state_file, shim_log, run_out = work / 'shim-state.json', work / 'shim.log', work / 'run.out'


def set_state(**state):
    state_file.write_text(json.dumps(state), encoding='utf-8')


def calls(tool):
    if not shim_log.exists():
        return []
    entries = [json.loads(line) for line in shim_log.read_text(encoding='utf-8').splitlines()]
    return [entry['argv'] for entry in entries if entry['tool'] == tool]


def settings(*argv, request=None):
    """(exit code, the JSON answer on the last stdout line, the whole stdout) of scripts/settings.py."""
    env = {'HOME': str(home), 'PATH': f'{shims}:/usr/bin:/bin', 'LANG': 'C.UTF-8', 'SHIM_STATE': str(state_file),
           'SHIM_LOG': str(shim_log), 'SHIM_RUN_OUT': str(run_out)}
    data = None if request is None else json.dumps(request).encode('utf-8')
    done = subprocess.run(['python3', '-I', str(REPO / 'scripts/settings.py'), *argv], input=data,
                          stdin=subprocess.DEVNULL if data is None else None, capture_output=True, env=env,
                          cwd=str(work), timeout=120)
    out = done.stdout.decode('utf-8')
    lines = out.splitlines()
    check(lines, f'{" ".join(argv)}: no output (stderr: {done.stderr.decode("utf-8", "replace")[-500:]})')
    return done.returncode, json.loads(lines[-1]), out


def env_lines(rel):
    path = home / rel
    check(stat.S_IMODE(path.stat().st_mode) == 0o600, f'~/{rel} is not mode 0600')
    return path.read_text(encoding='utf-8').splitlines()


def expect_lines(expected):
    for rel, wanted in expected.items():
        lines = env_lines(rel)
        for line in wanted:
            check(line in lines, f'~/{rel} lacks {line!r}')


def expect_background(answer, *, install, restart):
    check(answer.get('ok') is True and answer.get('started') is True, f'apply did not start: {answer}')
    check(answer['install'] is install and answer['restart'] == restart, f'unexpected plan: {answer}')
    runs = calls('systemd-run')
    check(runs, 'no systemd-run call')
    argv = runs[-1]
    expected = ['--user', '--quiet', '--collect', f'--unit={APP}-settings-apply.service',
                f'--property=RuntimeMaxSec={MANIFEST.get("apply_timeout", 1800)}',
                f'--description=Apply {APP} settings ({answer["id"]})', '--']
    check(argv[:len(expected)] == expected, f'systemd-run argv: {argv}')
    tail = argv[len(expected):]
    check(tail[1:] == ['-I', str(REPO / 'scripts/lib/woow_app_settings.py'), 'run'], f'background command: {tail}')


try:
    shims.mkdir(parents=True)
    (shims / 'shim').write_text(SHIM, encoding='utf-8')
    (shims / 'shim').chmod(0o755)
    for tool in ('systemctl', 'systemd-run', 'podman', 'git'):
        (shims / tool).symlink_to('shim')
    env_path = home / ENV_REL
    env_path.parent.mkdir(parents=True)
    shutil.copyfile(ENV_EXAMPLE, env_path)
    env_path.chmod(0o600)
    for rel, text in EXTRA_FILES.items():
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_text(text, encoding='utf-8')
        (home / rel).chmod(0o600)
    quadlet = home / '.local/state/woow-quadlet' / QUADLET_APP
    quadlet.mkdir(parents=True)
    (quadlet / 'manifest').write_text('installed by tests/app-settings.sh\n', encoding='utf-8')
    set_state(systemd_run='record')

    # get on a fresh home: the manifest passes the engine's checks and every field reads its default.
    code, answer, _ = settings('get')
    check(code == 0 and answer.get('ok') is True, f'get failed: {answer}')
    check(answer['schema'] == 2 and answer['engine'] == '2.0.5' and answer['app'] == APP, f'get header: {answer}')
    check(answer['installed'] is True, 'get: not installed although the quadlet-lib manifest exists')
    check([field['key'] for field in answer['fields']] == FIELDS, f'fields: {[f["key"] for f in answer["fields"]]}')
    check([action['id'] for action in answer['actions']] == ACTIONS, f'actions: {answer["actions"]}')
    check('problems' not in answer, f'the example env file reads with problems: {answer.get("problems")}')
    check(set(answer['docs']) == {'guide', 'changelog', 'homepage'}, f'docs: {answer["docs"]}')
    check(answer['docs']['homepage'].startswith('https://github.com/WOOWTECH/'), f'homepage: {answer["docs"]}')
    check(answer['package_version'], 'get: no package_version')
    for field in answer['fields']:
        value = answer['values'][field['key']]
        if field['type'] == 'password':
            check(value == {'set': False}, f'{field["key"]}: a fresh secret reads {value}')
        elif field['type'] == 'env_list':
            check(value == [], f'{field["key"]}: {value}')
        elif 'default' in field:
            check(value == field['default'], f'{field["key"]}: example {value!r} differs from default {field["default"]!r}')
    print(f'app-settings: ok: get ({len(FIELDS)} fields, {len(ACTIONS)} actions, version {answer["package_version"]})')

    for key, expected in (('ui_session_duration', '4h'), ('spend_logs_retention', '30d'),
                          ('api_docs', False), ('log_level', 'WARNING')):
        check(answer['values'][key] == expected, f'{key}: unexpected fresh install value')
    duration = next(f for f in answer['fields'] if f['key'] == 'ui_session_duration')
    check(duration['type'] == 'select' and [o['value'] for o in duration['options']] ==
          [f'{h}h' for h in range(1, 25)], 'must offer all whole-hour session lengths')
    # config/settings.json defaults are the fresh-install values of the example (Cockpit parity freshTarget).
    log_level = next(f for f in answer['fields'] if f['key'] == 'log_level')
    check([o['value'] for o in log_level['options']] == ['ERROR', 'WARNING'],
          'the log level must offer ERROR and WARNING only, like PaaS and the HA add-on')
    # A stored level of an older package reads as a problem until install.sh moves it (never silently relabelled).
    fresh = env_path.read_bytes()
    for old_level in (b'CRITICAL', b'INFO', b'DEBUG'):
        payload = b''.join(line for line in fresh.splitlines(keepends=True) if not line.startswith(b'LITELLM_LOG='))
        env_path.write_bytes(payload + b'LITELLM_LOG=' + old_level + b'\n')
        code, old, _ = settings('get')
        check(code == 0 and old['values']['log_level'] == old_level.decode()
              and old.get('problems', {}).get('log_level') == 'not-an-option',
              f'LITELLM_LOG={old_level.decode()}: expected a not-an-option problem, got {old.get("problems")}')
        check(env_path.read_bytes() == payload + b'LITELLM_LOG=' + old_level + b'\n', 'get rewrote the env file')
    env_path.write_bytes(fresh)
    # Refusals: exit 1, one JSON line, nothing stored, nothing started.
    before = env_path.read_bytes()
    for request, code_wanted in (({'set': {'no_such_field': 'x'}}, 'unknown-field'),
                                 ({'set': {BAD_SELECT[0]: BAD_SELECT[1]}}, 'not-an-option'),
                                 ({'set': {}, 'extra': 1}, 'input')):
        code, answer, _ = settings('apply', request=request)
        check(code == 1 and answer.get('code') == code_wanted, f'{request}: {answer}')
    check(env_path.read_bytes() == before and not calls('systemd-run'), 'a refused apply changed something')
    print('app-settings: ok: refusals')

    if INSTALL_CHANGE:
        wanted, confirm, lines = INSTALL_CHANGE
        names = [name for field in MANIFEST['fields'] if field['key'] in wanted
                 for name in ([field['env']] if isinstance(field.get('env'), str) else field.get('env', []))]
        kept = [line for line in env_path.read_text(encoding='utf-8').splitlines()
                if not any(line.startswith(f'{name}=') for name in names)]
        code, answer, _ = settings('apply', request={'set': wanted, 'confirm': confirm})
        check(code == 0, f'install apply: {answer}')
        expect_background(answer, install=True, restart=[])
        expect_lines(lines)
        check(all(line in env_lines(ENV_REL) for line in kept), 'apply lost a line of the env file')
        status = json.loads((home / '.local/state' / APP / 'settings-apply.json').read_text(encoding='utf-8'))
        check(status['state'] == 'queued' and status['changes'] == list(wanted), f'status: {status}')
        print(f'app-settings: ok: install apply of {", ".join(wanted)}')

    if RUNTIME_CHANGE:
        wanted, confirm, lines = RUNTIME_CHANGE
        units = MANIFEST['units']
        set_state(systemd_run='exec', loaded=units, running=units)
        code, answer, _ = settings('apply', request={'set': wanted, 'confirm': confirm})
        check(code == 0, f'runtime apply: {answer}')
        restart = sorted({unit for field in MANIFEST['fields'] if field['key'] in wanted
                          for unit in field.get('restart', [])}, key=units.index)
        expect_background(answer, install=False, restart=restart)
        expect_lines(lines)
        check(['--user', 'try-restart', *restart] in calls('systemctl'), f'try-restart: {calls("systemctl")}')
        check(not any(argv[1:2] in (['start'], ['restart']) for argv in calls('systemctl')), 'systemctl start/restart')
        status = json.loads((home / '.local/state' / APP / 'settings-apply.json').read_text(encoding='utf-8'))
        check(status['state'] == 'succeeded', f'background run: {status} {run_out.read_text(encoding="utf-8")}')
        print(f'app-settings: ok: runtime apply of {", ".join(wanted)} (try-restart {" ".join(restart)})')
        set_state(systemd_run='record')

    if RESERVED_ENV:
        env_list = next(field['key'] for field in MANIFEST['fields'] if field['type'] == 'env_list')
        code, answer, _ = settings('apply', request={'set': {env_list: [{'name': RESERVED_ENV, 'value': 'x'}]}})
        check(code == 1 and answer['code'] == 'env-reserved', f'{RESERVED_ENV} in {env_list}: {answer}')
        print(f'app-settings: ok: {env_list} refuses {RESERVED_ENV}')

    if SECRET_FIELD:
        secret = 'sk-test-' + os.urandom(12).hex()
        field = next(field for field in MANIFEST['fields'] if field['key'] == SECRET_FIELD)
        code, answer, out = settings('apply', request={'set': {SECRET_FIELD: secret}, 'confirm': []})
        check(code == 0 and answer.get('ok') is True, f'secret apply: {answer}')
        check(f'{field["env"] if isinstance(field["env"], str) else field["env"][0]}={secret}' in env_lines(
            field.get('storage', {}).get('file', ENV_REL)), 'the secret is not in the env file')
        code, answer, get_out = settings('get')
        check(answer['values'][SECRET_FIELD] == {'set': True}, f'{SECRET_FIELD} after apply: {answer["values"]}')
        leaks = [out, get_out, shim_log.read_text(encoding='utf-8')]
        leaks += [path.read_text(encoding='utf-8', errors='replace')
                  for path in (home / '.local/state' / APP).iterdir() if path.is_file()]
        check(not any(secret in text for text in leaks), 'a secret leaked into stdout, argv or the state files')
        print(f'app-settings: ok: {SECRET_FIELD} is stored 0600 and never printed')

    if ACTION:
        code, answer, _ = settings('action', ACTION, request={})
        action = next(entry for entry in MANIFEST['actions'] if entry['id'] == ACTION)
        if 'confirm' in action:
            check(code == 1 and answer['code'] == 'confirm-required', f'action without confirm: {answer}')
            code, answer, _ = settings('action', ACTION, request={'confirm': True})
        check(code == 0 and answer.get('started') is True and answer['action'] == ACTION, f'action: {answer}')
        argv = calls('systemd-run')[-1]
        check(argv[3] == f'--unit={APP}-settings-apply.service' and argv[-1] == 'run', f'action argv: {argv}')
        print(f'app-settings: ok: action {ACTION}')

    for name in ('guide', 'changelog'):
        code, answer, _ = settings('doc', name)
        check(code == 0 and answer['ok'] and answer['markdown'].strip(), f'doc {name}: {answer.get("error")}')
    print('app-settings: ok: doc guide and changelog')

    # ---- LiteLLM: what install.sh renders from the values the page stored ---------------------------------
    # The settings page re-runs the installer without building or pulling images.
    check(MANIFEST['install'] == {'argv': ['scripts/install.sh', '--no-pull']}, f'install: {MANIFEST["install"]}')
    for request, code_wanted in (({'set': {'ui_session_duration': '25h'}}, 'not-an-option'),
                                 ({'set': {'ui_session_duration': '90m'}}, 'not-an-option'),
                                 ({'set': {'ui_username': 'admin@example.com'}}, 'pattern'),
                                 ({'set': {'ui_username': ''}}, 'required'),
                                 ({'set': {'spend_logs_retention': '14d'}}, 'not-an-option')):
        code, answer, _ = settings('apply', request=request)
        check(code == 1 and answer.get('code') == code_wanted, f'{request}: {answer}')
    # The same functions install.sh and tests/dryrun.sh use (scripts/render-args.sh), on the env files the
    # engine wrote: quadlet/litellm.container and config/config.yaml as a host gets them.
    (work / 'render.sh').write_text('''set -euo pipefail
REPO=$1
. "$REPO/scripts/lib/quadlet-lib.sh"
. "$REPO/scripts/render-args.sh"
export QL_ENV_MODE_CHECK=0 QL_LOG_PREFIX=app-settings
ql_env_load "$2"
RENDER_ARGS=()
render_args "$2"
mkdir -p "$3"
ql_render "$REPO/quadlet/litellm.container" "$2" "$REPO/quadlet/render-vars" "$3" "${RENDER_ARGS[@]}"
render_config "$2" "$3"
''', encoding='utf-8')

    def render(env_file, name):
        out = work / 'rendered' / name
        done = subprocess.run(['bash', str(work / 'render.sh'), str(REPO), str(env_file), str(out)],
                              capture_output=True, encoding='utf-8', timeout=120)
        if done.returncode:
            return None, done.stderr
        unit = (out / 'litellm.container').read_text(encoding='utf-8').splitlines()
        config = (out / 'config.yaml').read_text(encoding='utf-8').splitlines()
        check(stat.S_IMODE((out / 'config.yaml').stat().st_mode) == 0o644, 'config.yaml is not rendered 0644')
        check(not any('@@' in line for line in unit + config), f'{name}: an unrendered token is left')
        return (unit, config), ''

    def breach_keys(config):
        # Lines that set the breached-password check; the HA add-on (and this package) writes the key only
        # to turn the check off, since a key in config.yaml beats the value saved in the Admin UI.
        return [line for line in config if line.strip().startswith('password_policy_check_breached_passwords')]

    (unit, config), _ = render(ENV_EXAMPLE, 'example')
    for line in ('Environment=NO_DOCS=True', 'Environment=NO_REDOC=True', 'Environment=NO_OPENAPI=True',
                 'Environment=LITELLM_UI_SESSION_DURATION=4h',
                 'Environment=LITELLM_LOG=WARNING', 'Environment=UI_USERNAME=admin',
                 'EnvironmentFile=%h/.config/litellm/litellm-extra.env'):
        check(line in unit, f'the example renders without {line!r}')
    check(not any(line.startswith('Environment=DOCS_URL=') for line in unit), 'the example unexpectedly exposes API docs')
    for line in ('  maximum_spend_logs_retention_period: "30d"', 'model_list: []'):
        check(line in config, f'the example config.yaml lacks {line!r}')
    check(not breach_keys(config), f'the check is on, yet config.yaml sets it: {breach_keys(config)}')
    # Explicit values must win over new defaults, including the old defaults.
    (existing_unit, existing_config), _ = render(env_path, 'explicit')
    check('Environment=DOCS_URL=/docs' in existing_unit and
          '  maximum_spend_logs_retention_period: "90d"' in existing_config, 'lost explicit old settings')
    code, answer, _ = settings('apply', request={'set': {'ui_username': 'gw-admin', 'ui_session_duration': '24h',
                                                         'api_docs': False, 'spend_logs_retention': '30d',
                                                         'log_level': 'ERROR', 'password_breach_check': False}})
    check(code == 0 and answer['install'] is True, f'apply: {answer}')
    (unit, config), _ = render(env_path, 'page')
    for line in ('Environment=NO_DOCS=True', 'Environment=NO_REDOC=True', 'Environment=NO_OPENAPI=True',
                 'Environment=LITELLM_UI_SESSION_DURATION=24h', 'Environment=LITELLM_LOG=ERROR',
                 'Environment=UI_USERNAME=gw-admin'):
        check(line in unit, f'the stored settings render without {line!r}')
    check(not any(line.startswith('Environment=DOCS_URL=') for line in unit), 'DOCS_URL is set with the docs off')
    check('  maximum_spend_logs_retention_period: "30d"' in config, 'the stored retention is not rendered')
    check(breach_keys(config) == ['  password_policy_check_breached_passwords: false'],
          f'the check is off, yet config.yaml has {breach_keys(config)}')
    # An env file from before these settings renders today's behaviour; a bad hand-edited value stops the render.
    older = work / 'older.env'
    older.write_text(''.join(('LITELLM_LOG=ERROR' if line.startswith('LITELLM_LOG=') else line) + '\n' for line in ENV_EXAMPLE.read_text(encoding='utf-8').splitlines()
                             if not line.startswith(('LITELLM_UI_SESSION_DURATION=', 'LITELLM_SPEND_LOGS_RETENTION=',
                                                     'LITELLM_API_DOCS=', 'LITELLM_PASSWORD_BREACH_CHECK='))),
                     encoding='utf-8')
    (unit, config), _ = render(older, 'older')
    check('Environment=DOCS_URL=/docs' in unit and 'Environment=LITELLM_UI_SESSION_DURATION=24h' in unit
          and 'Environment=LITELLM_LOG=ERROR' in unit,
          'an older env file does not render the earlier defaults')
    check('  maximum_spend_logs_retention_period: "90d"' in config and not breach_keys(config),
          'an older env file changes the retention or sets the breached-password check')
    for bad in ('LITELLM_API_DOCS=maybe', 'LITELLM_UI_SESSION_DURATION=48h', 'LITELLM_SPEND_LOGS_RETENTION=forever',
                'LITELLM_PASSWORD_BREACH_CHECK=yes', 'LITELLM_LOG=INFO', 'LITELLM_LOG=DEBUG', 'LITELLM_LOG=CRITICAL'):
        broken = work / 'broken.env'
        broken.write_text(older.read_text(encoding='utf-8') + bad + '\n', encoding='utf-8')
        rendered, error = render(broken, 'broken')
        check(rendered is None and bad.split('=')[0] in error, f'{bad} was rendered: {error[-300:]}')
    mapping = subprocess.run(['bash', '-c', '. "$1/scripts/lib/quadlet-lib.sh"; . "$1/scripts/render-args.sh"; '
                              'for v in CRITICAL ERROR WARNING INFO DEBUG ""; do printf "%s=%s\\n" "$v" "$(litellm_log_level "$v")"; done',
                              'map', str(REPO)], capture_output=True, encoding='utf-8', timeout=60)
    check(mapping.returncode == 0 and mapping.stdout.splitlines() ==
          ['CRITICAL=ERROR', 'ERROR=ERROR', 'WARNING=WARNING', 'INFO=WARNING', 'DEBUG=WARNING', '=WARNING'],
          f'litellm_log_level: {mapping.stdout!r} {mapping.stderr[-300:]!r}')
    print('app-settings: ok: install.sh renders the stored settings (unit and config.yaml)')

    # Every variable the unit sets (either API docs value) and every secret it injects is refused by env_vars.
    names = set()
    for name in ('example', 'page'):
        for line in (work / 'rendered' / name / 'litellm.container').read_text(encoding='utf-8').splitlines():
            if line.startswith('Environment='):
                names.add(line.split('=', 2)[1])
            elif line.startswith('Secret=') and ',target=' in line:
                names.add(line.split(',target=', 1)[1].split(',', 1)[0])
    check(len(names) > 30, f'parsed only {len(names)} names from the unit')
    for name in sorted(names):
        code, answer, _ = settings('apply', request={'set': {'env_vars': [{'name': name, 'value': 'x'}]}})
        check(code == 1 and answer.get('code') == 'env-reserved', f'env_vars accepts {name}, which the unit sets')
    print(f'app-settings: ok: env_vars refuses all {len(names)} variables the unit sets')
    # Engine 2.0.5: another spelling of such a name (other case, extra "__" around it) is refused as the same setting.
    others = sorted({spelling for name in names for spelling in (name.lower(), f'__{name}__')} - names)
    for name in others:
        code, answer, _ = settings('apply', request={'set': {'env_vars': [{'name': name, 'value': 'x'}]}})
        check(code == 1 and answer.get('code') == 'env-reserved',
              f'env_vars accepts {name}, another spelling of a variable the unit sets')
    print(f'app-settings: ok: env_vars also refuses {len(others)} other spellings of them (case, extra "__")')
finally:
    shutil.rmtree(work, ignore_errors=True)
print('app-settings: all checks passed')
PY
