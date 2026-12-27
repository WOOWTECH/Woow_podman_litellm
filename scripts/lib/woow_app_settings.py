#!/usr/bin/python3 -I
"""woow_app_settings.py: the app settings engine (protocol v2) shared by the WOOWTECH Podman packages.

Canonical copy: WOOWTECH/Woow_cockpit app-settings/woow_app_settings.py. Every package vendors it byte-identical
at scripts/lib/woow_app_settings.py, describes its settings in config/settings.json and ships scripts/settings.py,
a stub that only runs this file. The Cockpit page (Tools > Applications > <app> > Settings) calls the stub through
its service helper as the app's owner, never as root:

  settings.py get                    the fields, their values (a secret only as {"set": bool}), the actions, the
                                     documents and the state of the last background run
  settings.py apply                  stdin {"set": {key: value}, "clear": [key], "confirm": [key]}: check it, store
                                     the values (a podman secret, or the env file, mode 0600), then, in the transient
                                     user unit <app>-settings-apply.service, run the package installer for install
                                     fields and try-restart the units runtime fields declare (a stopped app stays
                                     stopped), then watch them for a moment; a failed run puts the env keys back;
                                     {} runs the last failed or interrupted run again, and asks its
                                     questions again: {"confirm": true} when the run changes a confirm_change field
                                     or is an action with confirm
  settings.py action <id>            stdin {"confirm": true}: run a declared maintenance action the same way
  settings.py doc guide|changelog    a Markdown document of the package (at most 256 KiB)
  settings.py run                    (internal) the background run started by systemd-run

Every command prints exactly one JSON object as its last stdout line: {"ok": true, ...} with exit 0, or
{"ok": false, "code", "field"?, "error"} with exit 1 (2 for a wrong command line). Secrets arrive on stdin only;
they are never printed, logged, passed in argv or written to the status files, which name fields only.
Python 3.8+ standard library only; run it with python3 -I.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import fnmatch
import json
import math
import os
from pathlib import Path
import pwd
import re
import secrets
import signal
import stat
import subprocess
import sys
import time
import unicodedata
from urllib.parse import urlsplit

ENGINE_VERSION = '2.0.8'
PROTOCOL = 2
MAX_INPUT = 64 * 1024
MAX_MANIFEST = 256 * 1024
MAX_ENV_FILE = 1024 * 1024
MAX_DOC = 256 * 1024
MAX_SMALL_FILE = 64 * 1024
# The largest number a number field holds, in size: the Cockpit page reads numbers as JavaScript doubles, which keep
# every integer up to 2^53 exact. A larger one (an apply request, a hand-edited env file) is refused, never converted.
MAX_NUMBER = 2 ** 53
MAX_NUMBER_TEXT = 64  # characters of a number in an env file; longer text is not a number
# podman exits 125 for every error; only its message tells a missing secret (define.ErrNoSuchSecret) from a failure.
NO_SUCH_SECRET = 'no such secret'
# podman 4.9 (Ubuntu 24.04) refuses `secret create --replace` for a secret that does not exist ("deleting secret : :
# no secret data with ID", exit 125) and a plain create of one that does ("secret name in use"). The engine asks first
# and passes --replace only for an existing secret, as quadlet-lib's ql_secret_ensure does; the two messages let it
# retry once with the other form when the secret appeared or went away in between.
NO_SECRET_DATA, SECRET_IN_USE = 'no secret data', 'secret name in use'
LOG_TAIL_RUNNING, LOG_TAIL_FINAL, LOG_LINE_CHARS = 12, 40, 400
DEFAULT_APPLY_TIMEOUT, DEFAULT_ACTION_TIMEOUT = 1800, 600

FIELD_TYPES = ('text', 'password', 'select', 'boolean', 'number', 'url', 'email', 'env_list')
APPLY_MODES = ('runtime', 'install', 'first')
GROUPS = ('app', 'advanced')
DOCS = ('guide', 'changelog')
STORAGE_KINDS = ('env', 'podman_secret', 'env_block')
VERSION_SOURCES = ('file', 'changelog', 'image_tag', 'git')
MANIFEST_KEYS = ('schema', 'app', 'title', 'env_file', 'quadlet_app', 'version', 'docs', 'units', 'install',
                 'apply_timeout', 'fields', 'actions')
FIELD_COMMON = ('key', 'label', 'description', 'type', 'group', 'apply', 'env', 'storage', 'restart', 'default',
                'required', 'confirm_change')
FIELD_BY_TYPE = {
    'text': ('minlength', 'maxlength', 'pattern', 'allow_chars', 'placeholder', 'companions'),
    'password': ('minlength', 'maxlength', 'pattern', 'allow_chars', 'placeholder', 'clearable'),
    'select': ('options', 'companions'),
    'boolean': ('true_value', 'false_value'),
    'number': ('min', 'max', 'step', 'integer', 'placeholder'),
    'url': ('maxlength', 'schemes', 'allow_chars', 'placeholder', 'companions'),
    'email': ('maxlength', 'placeholder', 'companions'),
    'env_list': ('max_items', 'maxlength', 'deny', 'allow_chars', 'hocon_prefix'),
}
FIELD_KEYS = FIELD_COMMON + tuple(sorted({key for keys in FIELD_BY_TYPE.values() for key in keys}))
ACTION_KEYS = ('id', 'label', 'description', 'confirm', 'group', 'argv', 'restart', 'timeout', 'available_when')
INSTALL_KEYS = ('argv', 'pass_set')
DOCS_KEYS = ('guide', 'changelog', 'homepage')
STORAGE_KEYS = ('kind', 'file', 'name')
COMPANION_KEYS = ('env', 'if_set', 'if_empty')
AVAILABLE_KEYS = ('env', 'in', 'default', 'note')
MAXLENGTH = {'text': 1024, 'password': 1024, 'url': 2048, 'email': 254, 'env_list': 4096}

APP_ID = re.compile(r'[a-z0-9][a-z0-9-]{0,47}\Z')
QUADLET_APP = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z')
FIELD_KEY = re.compile(r'[a-z][a-z0-9_]{0,63}\Z')
ACTION_ID = re.compile(r'[a-z0-9][a-z0-9-]{0,47}\Z')
# An env name: what systemd's EnvironmentFile= keeps (env_name_is_valid(): ASCII letters, digits and "_", not starting
# with a digit), at most 128 characters. podman --env-file and quadlet-lib read the same names. Anything else ("-", ".",
# "=", blanks inside, other letters) is refused, never passed on.
ENV_KEY = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,127}\Z')
ENV_LINE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)=(.*)\Z', re.S)
# A value the manifest itself writes into an env file (boolean words, companions): plain tokens only.
ENV_VALUE_TOKEN = re.compile(r'[A-Za-z0-9_.:/@+,=-]*\Z')
SECRET_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,62}\Z')
UNIT_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,190}\.service\Z')
PENDING_UNIT = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:@-]{0,200}\Z')
PATH_PART = re.compile(r'[A-Za-z0-9_][A-Za-z0-9._-]{0,127}\Z')
DENY_PATTERN = re.compile(r'[A-Za-z0-9_*?]{1,128}\Z')
# The env name prefix under which an app reads HOCON config overrides (hocon_prefix of an env_list: the prefix the app
# gives hocon as HOCON_ENV_OVERRIDE_PREFIX): upper case, single underscores, ending with one.
HOCON_PREFIX = re.compile(r'(?=.{2,32}\Z)[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_\Z')
WILDCARDS = frozenset('*?')
VERSION_TEXT = re.compile(r'[A-Za-z0-9][A-Za-z0-9.+_~:-]{0,63}\Z')
CHANGELOG_HEADING = re.compile(r'#{1,3}\s+\[?v?([0-9][A-Za-z0-9.+_~-]{0,62})')
EMAIL = re.compile(r"[A-Za-z0-9.!#&*+/=?^_{|}~-]{1,64}@(?=.{1,253}\Z)"
                   r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+\Z")
# Units the engine never restarts, whatever a manifest says: the user session, Podman's own units and the units of
# this engine. A manifest may only name the units of its own app; this list catches mistakes.
PROTECTED_UNIT_PREFIXES = ('dbus', 'systemd-', 'user@', 'user-runtime-dir@', 'cockpit', 'podman', 'pipewire',
                           'wireplumber', 'pulseaudio', 'gpg-agent', 'ssh-agent', 'xdg-', 'at-spi', 'gnome-',
                           'init.')
# Characters that break the env file or a rendered Quadlet/systemd Environment= line: Quadlet splits on blanks and
# reads quotes and backslashes, systemd expands "%x" specifiers, and shells or later tooling may expand "$" and "`".
# A field may allow some of them (allow_chars) when its value only reaches the app through podman --env-file.
UNSAFE_CHARS = ' "\'\\$`%'
NEVER_CHARS = ('Cc', 'Cf', 'Cs', 'Zl', 'Zp')  # control, format (bidi, zero width), surrogates, line separators
ENGINE_DENY = ('PATH', 'HOME', 'LD_*')
BLOCK_BEGIN, BLOCK_END = '# BEGIN woow-app-settings ', '# END woow-app-settings '
BLOCK_NOTE = '# Managed by the app settings page (scripts/settings.py); the whole block is rewritten on each change.'
EMPTY = {'text': '', 'password': '', 'select': '', 'url': '', 'email': '', 'number': None, 'boolean': False,
         'env_list': []}
STATUS_KEYS = ('id', 'kind', 'action', 'changes', 'install', 'restart', 'again', 'state', 'requested_at',
               'started_at', 'finished_at', 'exit_code', 'code', 'error', 'log_tail', 'rolled_back', 'kept')
PLAN_KEYS = ('kind', 'action', 'changes', 'install', 'restart')
RUN_STATES = ('idle', 'queued', 'running', 'succeeded', 'failed', 'interrupted')
# Units try-restart acts on; any other state (inactive, failed, ...) is left alone and reads the new settings when the
# owner starts the app again.
RUNNING_STATES = ('active', 'activating', 'reloading', 'refreshing')
# A podman secret a package created only because a Quadlet Secret= line must resolve and secrets cannot be empty:
# get reports it as not set, and clearing a secret replaces it with a new one instead of removing it.
PLACEHOLDER_LABEL = 'io.woowtech.placeholder'
STATUS_FILE, REQUEST_FILE, LOG_FILE, LOCK_FILE = ('settings-apply.json', 'settings-request.json',
                                                  'settings-apply.log', 'settings.lock')
# The env files as they were before a settings run, so that a failed run can put them back (mode 0600, like the env
# files themselves; removed when the run ends). Never a podman secret: the engine does not read secret values.
ROLLBACK_FILE = 'settings-rollback.json'
ROLLBACK_CODES = ('install-failed', 'restart-failed')  # a timeout leaves the state unknown: nothing is put back
ROLLBACK_MIN_SECONDS = 120  # of the run's apply_timeout left for putting the env keys back and applying them again
# After a try-restart systemctl reported done, the units are watched this long: a Podman Quadlet service is active as
# soon as its container starts, so an app that exits on its new settings a moment later (and Restart= starts it again
# and again) is only seen here. A unit that stops, fails, waits in auto-restart or whose NRestarts grows within the
# window failed its restart. WATCH_INTERVAL: seconds between two looks.
RESTART_SETTLE_SECONDS, WATCH_INTERVAL = 15, 1
WATCH_PROPERTIES = ('ActiveState', 'SubState', 'NRestarts')
# The states of a watched unit that still run; anything else after the try-restart (inactive, deactivating, failed)
# is a unit that stopped.
WATCH_RUNNING = ('active', 'activating', 'reloading', 'refreshing')
NRESTARTS = re.compile(r'[0-9]{1,9}\Z')
MISSING = object()


class Refusal(Exception):
    """An answer for the caller: {"ok": false, "code", "field"?, "error"} and exit 1."""

    def __init__(self, code, message, field=None):
        super().__init__(message)
        self.code, self.field = code, field


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def _reject_constant(name):
    raise ValueError(f'{name} is not allowed')


def _unique_keys(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError('duplicate key')
        data[key] = value
    return data


def strict_json(text):
    """json.loads without NaN/Infinity and without repeated keys."""
    return json.loads(text, object_pairs_hook=_unique_keys, parse_constant=_reject_constant)


def finite_number(value):
    """A JSON number a number field can hold: not a boolean, finite, at most MAX_NUMBER in size. Never raises:
    math.isfinite() of an integer too large for a float raises OverflowError, so integers are only compared."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return -MAX_NUMBER <= value <= MAX_NUMBER


def within(path, base):
    path, base = Path(path).resolve(), Path(base).resolve()
    return path == base or base in path.parents


def label(field):
    return f'「{field["label"]}」'


# ---- files ------------------------------------------------------------------------------------------------------
def _open_regular(path, what):
    """A read-only descriptor of a regular file opened without following a final symlink, or None when missing."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.EMLINK):
            raise Refusal('symlink', f'{what} 是符號連結，基於安全不會使用。') from None
        raise
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise Refusal('not-a-file', f'{what} 不是一般檔案。')
    return fd


def read_regular(path, limit, what, *, truncate=False):
    """(bytes, stat, truncated) of a regular file, or None when it is missing. Over `limit`: a refusal, or the first
    `limit` bytes with truncate=True."""
    fd = _open_regular(path, what)
    if fd is None:
        return None
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        data = handle.read(limit + 1)
    if len(data) <= limit:
        return data, info, False
    if not truncate:
        raise Refusal('too-large', f'{what} 超過 {limit // 1024} KiB。')
    return data[:limit], info, True


def log_tail(path, count):
    """The last `count` lines of a log, each cut to LOG_LINE_CHARS."""
    try:
        fd = _open_regular(path, str(path))
    except (Refusal, OSError):
        return []
    if fd is None:
        return []
    with os.fdopen(fd, 'rb') as handle:
        size = os.fstat(handle.fileno()).st_size
        handle.seek(max(0, size - 64 * 1024))
        data = handle.read()
    lines = data.decode('utf-8', errors='replace').splitlines()[-count:]
    return [line[:LOG_LINE_CHARS] for line in lines]


def write_atomic(path, data, mode=0o600):
    """Replace `path` with `data` (temporary file, fsync, rename, directory fsync); the file ends with `mode`."""
    path = Path(path)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise
    with contextlib.suppress(OSError):
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def read_json_file(path):
    try:
        got = read_regular(path, MAX_SMALL_FILE, str(path))
    except (Refusal, OSError):
        return None
    if got is None:
        return None
    try:
        data = strict_json(got[0].decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def write_json_file(path, data):
    write_atomic(path, (json.dumps(data, ensure_ascii=False, indent=1) + '\n').encode('utf-8'))


# ---- the manifest -----------------------------------------------------------------------------------------------
def _bad(where, problem):
    raise Refusal('manifest-invalid', f'套件的設定清單（config/settings.json）有誤：{where}：{problem}')


def _object(value, where, required=(), optional=()):
    if not isinstance(value, dict):
        _bad(where, '必須是物件')
    unknown = sorted(set(value) - set(required) - set(optional))
    if unknown:
        _bad(where, '不認得的鍵 ' + ', '.join(unknown))
    missing = [key for key in required if key not in value]
    if missing:
        _bad(where, '缺少 ' + ', '.join(missing))
    return value


def _text(value, where, max_len, pattern=None, min_len=1):
    if not isinstance(value, str) or not min_len <= len(value) <= max_len:
        _bad(where, f'必須是 {min_len}–{max_len} 個字元的字串')
    if any(unicodedata.category(ch) in NEVER_CHARS for ch in value):
        _bad(where, '不能有控制字元或換行')
    if pattern is not None and not pattern.fullmatch(value):
        _bad(where, '格式不正確')
    return value


def _integer(value, where, low, high):
    if type(value) is not int or not low <= value <= high:
        _bad(where, f'必須是 {low}–{high} 的整數')
    return value


def _bool(value, where):
    if not isinstance(value, bool):
        _bad(where, '必須是 true 或 false')
    return value


def _list(value, where, low, high):
    if not isinstance(value, list) or not low <= len(value) <= high:
        _bad(where, f'必須是 {low}–{high} 項的陣列')
    return value


def _package_path(value, where, suffix=None):
    """A path inside the package checkout: relative, no '..', no hidden parts."""
    _text(value, where, 300)
    parts = value.split('/')
    if len(parts) > 8 or not all(PATH_PART.fullmatch(part) for part in parts):
        _bad(where, '必須是套件內的相對路徑')
    if suffix and not value.lower().endswith(suffix):
        _bad(where, f'必須是 {suffix} 檔')
    return value


def _home_path(value, where):
    """An env file below ~/.config/<dir>/, relative to the home directory."""
    _text(value, where, 300)
    parts = value.split('/')
    if len(parts) < 3 or parts[0] != '.config' or not all(PATH_PART.fullmatch(part) for part in parts[1:]):
        _bad(where, '必須是家目錄 .config/<資料夾>/ 底下的相對路徑')
    return value


def _https(value, where):
    _text(value, where, 300)
    try:
        parts = urlsplit(value)
        parts.port
    except ValueError:
        _bad(where, '不是有效的網址')
    if parts.scheme != 'https' or not parts.hostname or '@' in parts.netloc or not value.isascii():
        _bad(where, '必須是 https:// 網址')
    return value


def _unit(value, where):
    _text(value, where, 200)
    if not UNIT_NAME.fullmatch(value) or value.startswith(PROTECTED_UNIT_PREFIXES) or \
            value.endswith('-settings-apply.service'):
        _bad(where, f'{value} 不是可以重新啟動的服務名稱')
    return value


def _restart_list(value, where, units):
    _list(value, where, 1, 32)
    for index, unit in enumerate(value):
        if unit not in units:
            _bad(f'{where}[{index}]', f'{unit} 不在 units 清單裡')
    if len(set(value)) != len(value):
        _bad(where, '有重複的服務')
    return list(value)


def _argv(value, where):
    _list(value, where, 1, 16)
    _package_path(value[0], f'{where}[0]')
    for index, item in enumerate(value[1:], 1):
        _text(item, f'{where}[{index}]', 256)
    return list(value)


def validate_manifest(data):
    """The normalized manifest; any problem is a manifest-invalid refusal naming the place."""
    _object(data, '(最外層)', ('schema', 'app', 'env_file', 'fields'), MANIFEST_KEYS)
    if type(data['schema']) is not int or data['schema'] != PROTOCOL:
        _bad('schema', f'必須是 {PROTOCOL}')
    manifest = {'schema': PROTOCOL, 'app': _text(data['app'], 'app', 48, APP_ID)}
    manifest['title'] = _text(data.get('title', manifest['app']), 'title', 60)
    manifest['env_file'] = _home_path(data['env_file'], 'env_file')
    manifest['quadlet_app'] = _text(data.get('quadlet_app', manifest['app']), 'quadlet_app', 64, QUADLET_APP)
    manifest['apply_timeout'] = _integer(data.get('apply_timeout', DEFAULT_APPLY_TIMEOUT), 'apply_timeout', 60, 7200)
    units = _list(data.get('units', []), 'units', 0, 32)
    for index, unit in enumerate(units):
        _unit(unit, f'units[{index}]')
    if len(set(units)) != len(units):
        _bad('units', '有重複的服務')
    manifest['units'] = list(units)

    versions = []
    for index, source in enumerate(_list(data.get('version', []), 'version', 0, 5)):
        where = f'version[{index}]'
        _object(source, where, (), VERSION_SOURCES)
        if len(source) != 1:
            _bad(where, '每一項只能有一個來源')
        (kind, value), = source.items()
        if kind == 'git':
            if value != 'describe':
                _bad(f'{where}.git', '只能是 "describe"')
        else:
            _package_path(value, f'{where}.{kind}')
        versions.append((kind, value))
    manifest['version'] = versions

    docs = _object(data.get('docs', {}), 'docs', (), DOCS_KEYS)
    manifest['docs'] = {name: _package_path(docs[name], f'docs.{name}', '.md') for name in DOCS if name in docs}
    if 'homepage' in docs:
        manifest['docs']['homepage'] = _https(docs['homepage'], 'docs.homepage')

    install = None
    if 'install' in data:
        raw = _object(data['install'], 'install', ('argv',), INSTALL_KEYS)
        install = {'argv': _argv(raw['argv'], 'install.argv'),
                   'pass_set': _bool(raw.get('pass_set', False), 'install.pass_set')}
    manifest['install'] = install

    fields, keys, env_owner = [], set(), {}
    for index, raw in enumerate(_list(data['fields'], 'fields', 0, 64)):
        field = _field(raw, f'fields[{index}]', manifest)
        if field['key'] in keys:
            _bad(f'fields[{index}].key', f'{field["key"]} 重複了')
        keys.add(field['key'])
        for env in field['env']:
            target = (field['storage']['file'], env)
            if target in env_owner:
                _bad(f'fields[{index}].env', f'{env} 已由 {env_owner[target]} 使用')
            env_owner[target] = field['key']
        fields.append(field)
    for index, field in enumerate(fields):
        for companion in field.get('companions', ()):
            if (field['storage']['file'], companion['env']) in env_owner:
                _bad(f'fields[{index}].companions', f'{companion["env"]} 已由設定項目使用')
    if any(field['apply'] == 'install' for field in fields) and install is None:
        _bad('install', '有 apply 為 install 的項目時必須提供')
    manifest['fields'] = fields

    actions, ids = [], set()
    for index, raw in enumerate(_list(data.get('actions', []), 'actions', 0, 16)):
        action = _action(raw, f'actions[{index}]', manifest)
        if action['id'] in ids:
            _bad(f'actions[{index}].id', f'{action["id"]} 重複了')
        ids.add(action['id'])
        actions.append(action)
    manifest['actions'] = actions
    # Names an env_list may not take: every env key a field or a companion writes, in any file.
    manifest['reserved'] = frozenset({env for _, env in env_owner} |
                                     {c['env'] for f in fields for c in f.get('companions', ())})
    return manifest


def _field(raw, where, manifest):
    _object(raw, where, ('key', 'label', 'type', 'apply'), FIELD_KEYS)
    kind = raw['type']
    if kind not in FIELD_TYPES:
        _bad(f'{where}.type', '只能是 ' + '、'.join(FIELD_TYPES))
    _object(raw, where, ('key', 'label', 'type', 'apply'), FIELD_COMMON + FIELD_BY_TYPE[kind])
    field = {'key': _text(raw['key'], f'{where}.key', 64, FIELD_KEY), 'type': kind,
             'label': _text(raw['label'], f'{where}.label', 80),
             'description': _text(raw.get('description', ''), f'{where}.description', 1000, min_len=0)}
    if raw['apply'] not in APPLY_MODES:
        _bad(f'{where}.apply', '只能是 ' + '、'.join(APPLY_MODES))
    field['apply'] = raw['apply']
    field['group'] = raw.get('group', 'advanced' if kind == 'env_list' else 'app')
    if field['group'] not in GROUPS:
        _bad(f'{where}.group', '只能是 app 或 advanced')
    if kind in ('boolean', 'env_list') and 'required' in raw:
        _bad(f'{where}.required', f'{kind} 不能設定 required')
    field['required'] = _bool(raw.get('required', False), f'{where}.required')
    if 'confirm_change' in raw:
        field['confirm_change'] = _text(raw['confirm_change'], f'{where}.confirm_change', 500)

    storage = _object(raw.get('storage', {}), f'{where}.storage', (), STORAGE_KEYS)
    storage_kind = storage.get('kind', 'env_block' if kind == 'env_list' else 'env')
    if storage_kind not in STORAGE_KINDS:
        _bad(f'{where}.storage.kind', '只能是 ' + '、'.join(STORAGE_KINDS))
    if (kind == 'env_list') != (storage_kind == 'env_block'):
        _bad(f'{where}.storage.kind', 'env_list 一定存成 env_block，其他類型不能用 env_block')
    if storage_kind == 'podman_secret':
        if kind != 'password':
            _bad(f'{where}.storage.kind', '只有 password 能存成 podman_secret')
        _object(storage, f'{where}.storage', ('kind', 'name'), ('kind', 'name'))
        name = _text(storage['name'], f'{where}.storage.name', 63, SECRET_NAME)
        field['storage'] = {'kind': storage_kind, 'name': name, 'file': manifest['env_file']}
        if 'env' in raw:
            _bad(f'{where}.env', '存成 podman_secret 時不能有 env')
        field['env'] = []
    else:
        if 'name' in storage:
            _bad(f'{where}.storage.name', '只有 podman_secret 用得到')
        file = _home_path(storage['file'], f'{where}.storage.file') if 'file' in storage else manifest['env_file']
        field['storage'] = {'kind': storage_kind, 'file': file}
        if storage_kind == 'env_block':
            if 'env' in raw:
                _bad(f'{where}.env', 'env_list 不能有 env')
            field['env'] = []
        else:
            env = raw.get('env', MISSING)
            env = [env] if isinstance(env, str) else env
            if env is MISSING or not isinstance(env, list) or not 1 <= len(env) <= 4:
                _bad(f'{where}.env', '必須是環境變數名稱或 1–4 個名稱的陣列')
            for index, name in enumerate(env):
                _text(name, f'{where}.env[{index}]', 128, ENV_KEY)
            if len(set(env)) != len(env):
                _bad(f'{where}.env', '有重複的名稱')
            field['env'] = list(env)

    if field['apply'] == 'runtime':
        if 'restart' not in raw:
            _bad(f'{where}.restart', 'apply 為 runtime 時必須列出要重新啟動的服務')
        field['restart'] = _restart_list(raw['restart'], f'{where}.restart', manifest['units'])
    elif 'restart' in raw:
        _bad(f'{where}.restart', '只有 apply 為 runtime 的項目能列出服務')
    else:
        field['restart'] = []

    allow = raw.get('allow_chars', '')
    if not isinstance(allow, str) or len(set(allow)) != len(allow) or not set(allow) <= set(UNSAFE_CHARS):
        _bad(f'{where}.allow_chars', '只能列出這些字元：空白 " \' \\ $ ` %')
    field['allow_chars'] = allow
    if kind in MAXLENGTH:
        field['maxlength'] = _integer(raw.get('maxlength', MAXLENGTH[kind]), f'{where}.maxlength', 1,
                                      16384 if kind == 'env_list' else 4096)
    if kind in ('text', 'password'):
        field['minlength'] = _integer(raw.get('minlength', 0), f'{where}.minlength', 0, field['maxlength'])
        if 'pattern' in raw:
            _text(raw['pattern'], f'{where}.pattern', 500)
            try:
                field['pattern'] = re.compile(raw['pattern'])
            except re.error:
                _bad(f'{where}.pattern', '不是有效的正規表示式')
    if 'placeholder' in raw:
        field['placeholder'] = _text(raw['placeholder'], f'{where}.placeholder', 200)
    if kind == 'password':
        field['clearable'] = _bool(raw.get('clearable', False), f'{where}.clearable')
        if 'default' in raw:
            _bad(f'{where}.default', 'password 不能有預設值')
    if kind == 'select':
        options = _list(raw.get('options'), f'{where}.options', 1, 100)
        field['options'] = []
        for index, option in enumerate(options):
            spot = f'{where}.options[{index}]'
            _object(option, spot, ('value', 'label'), ('value', 'label'))
            value = _text(option['value'], f'{spot}.value', 256, min_len=0)
            try:
                check_chars(field, value)
            except Refusal as refusal:
                _bad(f'{spot}.value', str(refusal))
            field['options'].append({'value': value, 'label': _text(option['label'], f'{spot}.label', 80)})
        values = [option['value'] for option in field['options']]
        if len(set(values)) != len(values):
            _bad(f'{where}.options', '有重複的值')
    if kind == 'boolean':
        field['true_value'] = _text(raw.get('true_value', 'true'), f'{where}.true_value', 32, ENV_VALUE_TOKEN)
        field['false_value'] = _text(raw.get('false_value', 'false'), f'{where}.false_value', 32, ENV_VALUE_TOKEN,
                                     min_len=0)
        if field['true_value'] == field['false_value']:
            _bad(f'{where}.false_value', '不能和 true_value 相同')
        if 'default' not in raw:
            _bad(f'{where}.default', 'boolean 必須有預設值')
    if kind == 'number':
        field['integer'] = _bool(raw.get('integer', True), f'{where}.integer')
        for name in ('min', 'max', 'step'):
            if name in raw:
                value = raw[name]
                if not finite_number(value):
                    _bad(f'{where}.{name}', f'必須是數字（絕對值最多 {MAX_NUMBER}）')
                field[name] = value
        if 'min' in field and 'max' in field and field['min'] > field['max']:
            _bad(f'{where}.max', '不能小於 min')
        if field.get('step', 1) <= 0:
            _bad(f'{where}.step', '必須大於 0')
    if kind == 'url':
        schemes = _list(raw.get('schemes', ['http', 'https']), f'{where}.schemes', 1, 2)
        if not set(schemes) <= {'http', 'https'} or len(set(schemes)) != len(schemes):
            _bad(f'{where}.schemes', '只能是 http、https')
        field['schemes'] = list(schemes)
    if kind == 'env_list':
        field['max_items'] = _integer(raw.get('max_items', 64), f'{where}.max_items', 1, 256)
        deny = _list(raw.get('deny', []), f'{where}.deny', 0, 128)
        for index, pattern in enumerate(deny):
            _text(pattern, f'{where}.deny[{index}]', 128, DENY_PATTERN)
        field['deny'] = list(deny)
        if 'hocon_prefix' in raw:  # optional; absent = names are not read as HOCON paths (engine 2.0.4 manifests)
            field['hocon_prefix'] = _text(raw['hocon_prefix'], f'{where}.hocon_prefix', 32, HOCON_PREFIX)
        if 'default' in raw and raw['default'] != []:
            _bad(f'{where}.default', 'env_list 的預設值只能是 []')
    if 'companions' in raw:
        field['companions'] = []
        for index, companion in enumerate(_list(raw['companions'], f'{where}.companions', 1, 4)):
            spot = f'{where}.companions[{index}]'
            _object(companion, spot, COMPANION_KEYS, COMPANION_KEYS)
            entry = {'env': _text(companion['env'], f'{spot}.env', 128, ENV_KEY)}
            if entry['env'] in field['env']:
                _bad(f'{spot}.env', '不能是項目本身的 env')
            for name in ('if_set', 'if_empty'):
                value = companion[name]
                entry[name] = None if value is None else \
                    _text(value, f'{spot}.{name}', 256, ENV_VALUE_TOKEN, min_len=0)
            field['companions'].append(entry)
    if 'default' in raw:
        try:
            field['default'] = normalize(field, raw['default'], reserved=frozenset(), outside=frozenset())
        except Refusal as refusal:
            _bad(f'{where}.default', str(refusal))
    if kind == 'select' and field['required'] and 'default' not in field:
        _bad(f'{where}.default', '必填的 select 必須有預設值')
    return field


def _action(raw, where, manifest):
    _object(raw, where, ('id', 'label', 'argv'), ACTION_KEYS)
    action = {'id': _text(raw['id'], f'{where}.id', 48, ACTION_ID), 'label': _text(raw['label'], f'{where}.label', 80),
              'description': _text(raw.get('description', ''), f'{where}.description', 1000, min_len=0),
              'argv': _argv(raw['argv'], f'{where}.argv'), 'group': raw.get('group', 'app')}
    if action['group'] not in GROUPS:
        _bad(f'{where}.group', '只能是 app 或 advanced')
    if 'confirm' in raw:
        action['confirm'] = _text(raw['confirm'], f'{where}.confirm', 500)
    action['restart'] = _restart_list(raw['restart'], f'{where}.restart', manifest['units']) \
        if 'restart' in raw else []
    action['timeout'] = _integer(raw.get('timeout', min(DEFAULT_ACTION_TIMEOUT, manifest['apply_timeout'] - 30)),
                                 f'{where}.timeout', 10, manifest['apply_timeout'] - 30)
    if 'available_when' in raw:
        spot = f'{where}.available_when'
        condition = _object(raw['available_when'], spot, ('env', 'in'), AVAILABLE_KEYS)
        values = _list(condition['in'], f'{spot}.in', 1, 20)
        action['available_when'] = {
            'env': _text(condition['env'], f'{spot}.env', 128, ENV_KEY),
            'in': [_text(value, f'{spot}.in[{index}]', 128, min_len=0) for index, value in enumerate(values)],
            'default': _text(condition.get('default', ''), f'{spot}.default', 128, min_len=0),
            'note': _text(condition.get('note', ''), f'{spot}.note', 200, min_len=0)}
    return action


# ---- values -----------------------------------------------------------------------------------------------------
def check_chars(field, value, *, literal=False, what=None):
    """Refuse what breaks the env file (always) and what breaks Quadlet/systemd rendering (unless allowed).
    literal=True (a podman secret): only control and format characters are refused."""
    name = what or label(field)
    for ch in value:
        if unicodedata.category(ch) in NEVER_CHARS:
            raise Refusal('control-chars', f'{name}不能包含換行、控制字元或不可見的格式字元。', field['key'])
    if literal:
        return value
    allow = field['allow_chars']
    for ch in value:
        blank = ch.isspace() or unicodedata.category(ch) == 'Zs'
        if (blank and ' ' not in allow) or (not blank and ch in UNSAFE_CHARS and ch not in allow):
            # A password's characters are never named, not even one of them.
            shown = '' if field['type'] == 'password' else f'「{"空白" if blank else ch}」'
            raise Refusal('unsafe-chars', f'{name}不能包含{shown or "空白、引號、反斜線、$、` 或 %"}'
                          '（會破壞設定檔或服務單元）。', field['key'])
    if value != value.strip():
        raise Refusal('unsafe-chars', f'{name}的前後不能有空白。', field['key'])
    if re.search(r'\s#', value):
        raise Refusal('unsafe-chars', f'{name}裡的空白後面不能緊接 #（會被當成註解）。', field['key'])
    if value[:1] in ('"', "'"):
        raise Refusal('unsafe-chars', f'{name}不能以引號開頭。', field['key'])
    if value.endswith('\\'):
        raise Refusal('unsafe-chars', f'{name}不能以反斜線結尾。', field['key'])
    return value


def check_url(field, value):
    schemes = ' 或 '.join(f'{scheme}://' for scheme in field['schemes'])
    message = f'{label(field)}必須是 {schemes} 開頭、含主機名稱的網址，不能含帳號密碼或 # 片段。'
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise Refusal('url-invalid', message, field['key']) from None
    if parts.scheme not in field['schemes'] or not parts.hostname or '@' in parts.netloc or parts.fragment \
            or '#' in value or not value.isascii() or port == 0:
        raise Refusal('url-invalid', message, field['key'])
    return value


def normalize(field, value, *, reserved, outside):
    """The checked value of an apply request in its JSON type (a string for the text-like types)."""
    key, kind = field['key'], field['type']
    wrong = Refusal('type', f'{label(field)}的值類型不正確。', key)
    if kind == 'boolean':
        if not isinstance(value, bool):
            raise wrong
        return value
    if kind == 'number':
        # An integer is never passed to math.isfinite() (OverflowError above 1.8e308): integers are finite.
        if isinstance(value, bool) or not isinstance(value, (int, float)) or \
                (isinstance(value, float) and not math.isfinite(value)):
            raise wrong
        if field['integer'] and isinstance(value, float):
            if not value.is_integer():
                raise Refusal('not-an-integer', f'{label(field)}必須是整數。', key)
            value = int(value)
        low, high = field.get('min'), field.get('max')
        if (low is not None and value < low) or (high is not None and value > high):
            span = f'介於 {low} 到 {high}' if low is not None and high is not None else \
                f'至少為 {low}' if low is not None else f'最多為 {high}'
            raise Refusal('out-of-range', f'{label(field)}必須{span}。', key)
        if not finite_number(value):
            raise Refusal('out-of-range', f'{label(field)}超出可以處理的範圍（絕對值最多 {MAX_NUMBER}）。', key)
        return value
    if kind == 'env_list':
        return normalize_env_list(field, value, reserved, outside)
    if not isinstance(value, str):
        raise wrong
    if kind != 'password':
        value = value.strip()
    if value == '':
        if field['required']:
            raise Refusal('required', f'{label(field)}不能空白。', key)
        return ''
    if kind == 'select':
        if value not in [option['value'] for option in field['options']]:
            raise Refusal('not-an-option', f'{label(field)}只能選擇清單中的項目。', key)
        return value
    if len(value) > field['maxlength']:
        raise Refusal('too-long', f'{label(field)}最多 {field["maxlength"]} 個字元。', key)
    if len(value) < field.get('minlength', 0):
        raise Refusal('too-short', f'{label(field)}至少需要 {field["minlength"]} 個字元。', key)
    check_chars(field, value, literal=field['storage']['kind'] == 'podman_secret')
    if kind == 'url':
        check_url(field, value)
    if kind == 'email' and not EMAIL.fullmatch(value):
        raise Refusal('email-invalid', f'{label(field)}不是有效的 Email。', key)
    if 'pattern' in field and not field['pattern'].fullmatch(value):
        raise Refusal('pattern', f'{label(field)}的格式不正確。', key)
    return value


def env_parts(name, prefix=''):
    """(head, parts) of an env name or a deny pattern as an app that maps env names to config paths reads it: upper
    case, split at "__", the empty parts dropped. With a prefix (an env_list's hocon_prefix) that the name starts with,
    head is that prefix and only the rest is split, as HOCON does; otherwise head is '' and the whole name is split.
    APP___log____level__ with prefix APP_ -> ('APP_', ('LOG', 'LEVEL')), the path log.level."""
    text = name.upper()
    head = prefix if prefix and text.startswith(prefix) else ''
    return head, tuple(part for part in text[len(head):].split('__') if part)


def env_canonical(name, prefix=''):
    """The canonical form of an env name or deny pattern: env_parts() joined again. Two names with the same canonical
    form are the same setting for an app that ignores case and reads "__" as a path separator."""
    head, parts = env_parts(name, prefix)
    return head + '__'.join(parts)


def _glob(pattern):
    return re.compile(fnmatch.translate(pattern)).match  # what fnmatch.fnmatchcase() compiles


class EnvNames:
    """The names one env_list field may not set in one apply: its deny patterns and ENGINE_DENY (fnmatch), the env keys
    of the manifest (reserved) and the keys outside the managed blocks of its env file (outside).

    Engine 2.0.4 compared a name only as typed. 2.0.5 also compares canonical forms (env_canonical): a name whose case
    or "__" runs differ from a protected name is the same setting for apps that read names that way. hocon 0.44.0, for
    one, reads every name with the app's override prefix as a config path (hocon_tconf:env_name_to_path/2: after the
    case-sensitive prefix the name is lower-cased, split at "__" and the empty parts are dropped), so APP_a____b__ and
    APP_A__B name one setting. With hocon_prefix (opt-in) a name with that prefix is compared as a HOCON path: the part
    right after the prefix may start with empty parts, X and X__ are the same path, and a name may not set a parent of
    a protected path either (a HOCON value can be a whole object). Comparisons only add refusals to those of 2.0.4.

    What a HOCON path protects (hocon_prefix only):
    - a taken name (a value the package writes): that path, every parent of it and every part of it (APP_LOG__LEVEL
      taken: APP_LOG and APP_LOG__LEVEL__X are refused too);
    - a deny pattern: what it matches, plus its parts before the first part with a wildcard and every parent of those.
      An exact pattern (no wildcard) protects that path and its parents only, not the paths below it: APP_A stops an
      object value for a as a whole but leaves APP_A__X settable. A pattern protects a subtree only through its
      wildcard: APP_A__B__* protects a.b, everything below it and its parents.
    A wildcard that stands for a "__" separator or for a whole part between two separators (APP_A__*__B, APP_?__B)
    matches as typed only: another spelling of the same path (APP_A__B) does not match it."""

    def __init__(self, field, reserved, outside):
        self.prefix = field.get('hocon_prefix', '')
        self.taken = frozenset(reserved) | frozenset(outside)
        patterns = tuple(field['deny']) + ENGINE_DENY
        self.listed = [_glob(pattern) for pattern in patterns]
        self.same = {env_canonical(name, self.prefix) for name in self.taken}
        self.forms = [(_glob(pattern.upper()), _glob(env_canonical(pattern, self.prefix))) for pattern in patterns]
        # HOCON paths (prefix only): the paths of the taken names (a name may set none of them, no parent and no part
        # of one), and the paths a deny pattern names before its first wildcard with their parents (a name may set
        # none of them; what lies below is the pattern's to match).
        self.values, self.parents = set(), set()
        for name in self.taken if self.prefix else ():
            parts = self.hocon(name)
            if parts is not None:
                self.values.add(parts)
        for pattern in patterns if self.prefix else ():
            parts = self.hocon(pattern)
            if parts is None:
                continue
            literal = []
            for part in parts:
                if WILDCARDS & set(part):
                    break
                literal.append(part)
            self.parents.update(tuple(literal[:size]) for size in range(1, len(literal) + 1))

    def hocon(self, name):
        """The HOCON path parts of a name with the prefix, or None."""
        head, parts = env_parts(name, self.prefix)
        return parts if head and parts else None

    def identity(self, name):
        """What two entries of one list may not share: the name, or its canonical form when it is a HOCON path."""
        return env_canonical(name, self.prefix) if self.hocon(name) else name

    def refusal(self, name):
        """None when the list may set `name`; else why not: 'listed' (as engine 2.0.4: the name as typed), 'same' (the
        same setting with another case or other underscores) or 'path' (a parent of a protected path, or a part of a
        taken one)."""
        if name in self.taken or any(match(name) for match in self.listed):
            return 'listed'
        upper, canonical, path = name.upper(), env_canonical(name, self.prefix), self.hocon(name)
        candidates = (canonical, canonical + '__') if path else (canonical,)  # HOCON: X__ is the path X
        if canonical in self.same or any(folded(upper) or any(map(fixed, candidates)) for folded, fixed in self.forms):
            return 'same'
        if path and (path in self.parents or
                     any(path[:len(other)] == other or other[:len(path)] == path for other in self.values)):
            return 'path'
        return None


ENV_REFUSALS = {
    'listed': '環境變數 {name} 由套件或其他設定項目管理，不能在這裡設定。',
    'same': '環境變數 {name} 和由套件或其他設定項目管理的變數是同一個設定（大小寫或連續底線的數量不同也算），不能在這裡設定。',
    'path': '環境變數 {name} 會改到由套件或其他設定項目管理的設定（它的上層或下層設定），不能在這裡設定。',
}


def normalize_env_list(field, value, reserved, outside):
    key = field['key']
    if not isinstance(value, list):
        raise Refusal('type', f'{label(field)}必須是 [{{"name", "value"}}…] 陣列。', key)
    if len(value) > field['max_items']:
        raise Refusal('env-too-many', f'{label(field)}最多 {field["max_items"]} 筆。', key)
    names = EnvNames(field, reserved, outside)
    entries, seen = [], {}
    for item in value:
        if not isinstance(item, dict) or set(item) != {'name', 'value'} or not isinstance(item['name'], str) \
                or not isinstance(item['value'], str):
            raise Refusal('type', f'{label(field)}的每一筆都必須是 {{"name", "value"}} 字串。', key)
        name, text = item['name'].strip(), item['value'].strip()
        if not ENV_KEY.fullmatch(name):
            raise Refusal('env-name', '環境變數名稱只能使用英文字母、數字與底線，不能以數字開頭（最多 128 字）。', key)
        identity = names.identity(name)
        if identity in seen:
            first = seen[identity]
            raise Refusal('env-duplicate', f'環境變數 {name} 重複了。' if first == name else
                          f'環境變數 {name} 和 {first} 是同一個設定，只能留一筆。', key)
        reason = names.refusal(name)
        if reason:
            raise Refusal('env-reserved', ENV_REFUSALS[reason].format(name=name), key)
        if len(text) > field['maxlength']:
            raise Refusal('too-long', f'環境變數 {name} 的值最多 {field["maxlength"]} 個字元。', key)
        check_chars(field, text, what=f'環境變數 {name} 的值')
        seen[identity] = name
        entries.append({'name': name, 'value': text})
    return entries


def encode(field, value):
    """The env file text of a checked value."""
    if field['type'] == 'boolean':
        return field['true_value'] if value else field['false_value']
    if field['type'] == 'number':
        return str(value) if isinstance(value, int) else repr(value)
    return value


def decode(field, raw):
    """(value for get, problem or None) of the text stored in the env file; None = the key is not set."""
    kind = field['type']
    if raw is None or (raw == '' and kind == 'number'):
        return field.get('default', EMPTY[kind]), None
    if kind == 'boolean':
        if raw in (field['true_value'], field['false_value']):
            return raw == field['true_value'], None
        return raw, 'not-a-boolean'
    if kind == 'number':
        # A number is short ASCII text. Anything else (hundreds of digits, full-width digits) is reported as it is
        # and never converted: get must show the field so that the value can be fixed, whatever the file holds.
        if len(raw) > MAX_NUMBER_TEXT or not raw.isascii():
            return raw, 'not-a-number'
        try:
            number = int(raw, 10) if field['integer'] else float(raw)
        except ValueError:
            return raw, 'not-a-number'
        if isinstance(number, float) and not math.isfinite(number):
            return raw, 'not-a-number'
        if not finite_number(number):
            return raw, 'invalid-value'
        try:
            normalize(field, number, reserved=frozenset(), outside=frozenset())
        except Refusal:
            return number, 'invalid-value'
        return number, None
    if kind == 'select' and raw not in [option['value'] for option in field['options']] \
            and (raw != '' or field['required']):
        return raw, 'not-an-option'
    try:
        if raw != raw.strip():
            raise Refusal('unsafe-chars', '')
        normalize(field, raw, reserved=frozenset(), outside=frozenset())
    except Refusal:
        return raw, 'invalid-value'
    return raw, None


# ---- env files --------------------------------------------------------------------------------------------------
def _signature(info):
    return None if info is None else (info.st_ino, info.st_size, info.st_mtime_ns)


class EnvFile:
    """A KEY=VALUE file as quadlet-lib and podman --env-file read it (the last KEY= line wins). Lines are kept as they
    are: only the lines of the keys that are set or removed change; the managed block of an env_list field is
    rewritten whole and stays at the end of the file."""

    def __init__(self, path, display, lines=None, info=None, original=None):
        self.path, self.display = Path(path), display
        self.lines = list(lines or [])
        self.exists, self.info, self.changed = info is not None, info, False
        self.original = original  # the bytes read (None: no file), for the copy a failed run puts back

    @classmethod
    def load(cls, path, display):
        got = read_regular(path, MAX_ENV_FILE, display)
        if got is None:
            return cls(path, display)
        data, info, _ = got
        if info.st_uid != os.getuid():
            raise Refusal('env-file-owner', f'{display} 不屬於這個帳號。')
        try:
            text = data.decode('utf-8')
        except UnicodeDecodeError:
            raise Refusal('env-file-invalid', f'{display} 不是 UTF-8 文字檔。') from None
        lines = text.split('\n')
        if lines[-1] == '':
            lines.pop()
        return cls(path, display, lines, info, data)

    def blocks(self):
        """{name: (begin, end)} line indexes of the managed blocks."""
        found, current, start = {}, None, 0
        for index, line in enumerate(self.lines):
            if line.startswith(BLOCK_BEGIN):
                name = line[len(BLOCK_BEGIN):].strip()
                if current is not None or name in found or not FIELD_KEY.fullmatch(name):
                    raise Refusal('env-file-invalid', f'{self.display} 第 {index + 1} 行的區塊標記不正確。')
                current, start = name, index
            elif line.startswith(BLOCK_END):
                if line[len(BLOCK_END):].strip() != current:
                    raise Refusal('env-file-invalid', f'{self.display} 第 {index + 1} 行的區塊標記不正確。')
                found[current], current = (start, index), None
        if current is not None:
            raise Refusal('env-file-invalid', f'{self.display} 的 {current} 區塊沒有結束標記。')
        return found

    @staticmethod
    def _inside(index, spans):
        return any(begin <= index <= end for begin, end in spans.values())

    @staticmethod
    def _key(line):
        match = ENV_LINE.fullmatch(line)
        return match.group(1) if match else None

    def get(self, key):
        value = None
        for line in self.lines:
            match = ENV_LINE.fullmatch(line)
            if match and match.group(1) == key:
                value = match.group(2)
        return value

    def keys_outside_blocks(self):
        spans = self.blocks()
        return {self._key(line) for index, line in enumerate(self.lines)
                if self._key(line) and not self._inside(index, spans)}

    def _replace(self, lines):
        if lines != self.lines:
            self.lines, self.changed = lines, True

    def set(self, key, value):
        """KEY=value on the line of the first KEY= outside the managed blocks (else before the first block, else
        at the end); every other KEY= line goes, those inside a block too, since they would override it."""
        spans = self.blocks()
        lines, placed = [], False
        for index, line in enumerate(self.lines):
            if self._key(line) == key:
                if not placed and not self._inside(index, spans):
                    lines.append(f'{key}={value}')
                    placed = True
                continue
            lines.append(line)
        if not placed:
            at = next((i for i, line in enumerate(lines) if line.startswith(BLOCK_BEGIN)), len(lines))
            lines.insert(at, f'{key}={value}')
        self._replace(lines)

    def remove(self, key):
        self.blocks()
        self._replace([line for line in self.lines if self._key(line) != key])

    def block(self, name):
        spans = self.blocks()
        if name not in spans:
            return []
        begin, end = spans[name]
        entries = []
        for line in self.lines[begin + 1:end]:
            match = ENV_LINE.fullmatch(line)
            if match:
                entries.append({'name': match.group(1), 'value': match.group(2)})
        return entries

    def set_block(self, name, entries):
        spans = self.blocks()
        body = [BLOCK_BEGIN + name, BLOCK_NOTE, *(f'{e["name"]}={e["value"]}' for e in entries), BLOCK_END + name]
        if name in spans:
            begin, end = spans[name]
            lines = self.lines[:begin] + (body if entries else []) + self.lines[end + 1:]
        elif entries:
            header = [] if self.exists or self.lines else \
                [f'# {self.display}: written by the app settings page (scripts/settings.py), mode 0600.']
            lines = header + self.lines + body
        else:
            return
        self._replace(lines)

    def check(self):
        """The refusals save() raises, without writing anything: apply runs it for every file it changes before its
        first side effect (a podman secret), so that a refusal leaves everything as it was."""
        if not self.changed:
            return
        try:
            parent = os.lstat(self.path.parent)
        except FileNotFoundError:
            raise Refusal('not-installed', f'找不到 {self.display} 所在的資料夾。') from None
        if stat.S_ISLNK(parent.st_mode) or not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid():
            raise Refusal('state-dir', f'{self.display} 所在的資料夾不是這個帳號的資料夾（或是符號連結）。')
        try:
            current = os.lstat(self.path)
        except FileNotFoundError:
            current = None
        if current is not None and stat.S_ISLNK(current.st_mode):
            raise Refusal('symlink', f'{self.display} 是符號連結，基於安全不會使用。')
        if _signature(current) != _signature(self.info):
            raise Refusal('env-file-changed', f'{self.display} 在套用時被其他程式修改了，這個檔案沒有被改寫；'
                          '請重新讀取設定後再試。')

    def save(self):
        """Atomic replacement (mode 0600), refused when the file is a symlink, or was changed or created by
        someone else since it was read."""
        if not self.changed:
            return
        self.check()
        write_atomic(self.path, ('\n'.join(self.lines) + '\n').encode('utf-8') if self.lines else b'')
        self.info, self.exists, self.changed = os.lstat(self.path), True, False


# ---- the context: one package checkout, one account -----------------------------------------------------------
class Context:
    def __init__(self, package, home, *, engine=None, python=None, stdin=None, stdout=None):
        self.package = Path(package).resolve()
        self.home = Path(home)
        self.engine = Path(engine).resolve() if engine else self.package / 'scripts/lib/woow_app_settings.py'
        self.python = python or sys.executable or '/usr/bin/python3'
        self.stdin = stdin if stdin is not None else sys.stdin.buffer
        self.stdout = stdout if stdout is not None else sys.stdout.buffer
        self._manifest = None

    @classmethod
    def from_environment(cls):
        engine = Path(__file__).resolve()
        if engine.parent.name != 'lib' or engine.parent.parent.name != 'scripts':
            raise Refusal('engine-misplaced', '設定引擎必須放在套件的 scripts/lib/woow_app_settings.py。')
        home = os.environ.get('HOME') or pwd.getpwuid(os.getuid()).pw_dir
        if not os.path.isabs(home):
            raise Refusal('failed', 'HOME 必須是絕對路徑。')
        return cls(engine.parents[2], home, engine=engine)

    def manifest(self):
        if self._manifest is None:
            got = read_regular(self.package / 'config/settings.json', MAX_MANIFEST, 'config/settings.json')
            if got is None:
                raise Refusal('manifest-invalid', '套件沒有設定清單（config/settings.json）。')
            try:
                data = strict_json(got[0].decode('utf-8'))
            except (UnicodeDecodeError, ValueError, RecursionError):
                raise Refusal('manifest-invalid', '套件的設定清單（config/settings.json）不是有效的 JSON。') from None
            self._manifest = validate_manifest(data)
        return self._manifest

    # ~/.local/state/<app>/ holds the status, the log, the request and the lock (0700, files 0600).
    def state_file(self, name):
        return self.home / '.local/state' / self.manifest()['app'] / name

    def state_dir(self):
        path = self.state_file('x').parent
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileExistsError):
            path.mkdir(mode=0o700)
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise Refusal('state-dir', f'~/.local/state/{self.manifest()["app"]} 不是這個帳號的資料夾（或是符號連結）。')
        return path

    def quadlet_dir(self):
        return self.home / '.local/state/woow-quadlet' / self.manifest()['quadlet_app']

    def unit(self):
        return f'{self.manifest()["app"]}-settings-apply.service'

    def call(self, argv, *, input_text=None, timeout=60):
        """(exit code, stdout, stderr) of a short command; 127 when it cannot start, 124 on a timeout."""
        try:
            result = subprocess.run(argv, input=input_text, capture_output=True, encoding='utf-8', errors='replace',
                                    stdin=None if input_text is not None else subprocess.DEVNULL, timeout=timeout,
                                    close_fds=True)
        except OSError as error:
            return 127, '', error.strerror or type(error).__name__
        except subprocess.TimeoutExpired:
            return 124, '', 'timeout'
        return result.returncode, result.stdout, result.stderr

    def unit_active(self, unit):
        """True for busy, False for confirmed idle or absent, None when state is unknown."""
        code, out, _ = self.call(['systemctl', '--user', 'show', unit,
                                  '--property=LoadState', '--property=ActiveState'], timeout=20)
        if code != 0 or len(out) > 1024:
            return None
        fields = {}
        for line in out.splitlines():
            key, sep, value = line.partition('=')
            if not sep or key not in ('LoadState', 'ActiveState') or key in fields:
                return None
            fields[key] = value
        load, active = fields.get('LoadState'), fields.get('ActiveState')
        if (load, active) == ('not-found', 'inactive') or (load == 'loaded' and active in ('inactive', 'failed')):
            return False
        if load == 'loaded' and active in ('active', 'reloading', 'activating', 'deactivating', 'refreshing'):
            return True
        return None

    def unit_property(self, unit, name):
        code, out, _ = self.call(['systemctl', '--user', 'show', f'--property={name}', '--value', unit], timeout=30)
        return out.strip() if code == 0 else ''

    def unit_properties(self, unit, names):
        """{name: value} of the properties systemd reports for the unit (systemd leaves out a property the unit type
        does not have: a timer has no Type); {} when systemctl fails or answers in any other shape."""
        code, out, _ = self.call(['systemctl', '--user', 'show', *(f'--property={name}' for name in names), unit],
                                 timeout=30)
        if code != 0 or len(out) > 4096:
            return {}
        fields = {}
        for line in out.splitlines():
            if not line:
                continue
            key, sep, value = line.partition('=')
            if not sep or key not in names or key in fields:
                return {}
            fields[key] = value
        return fields

    def installed_units(self):
        """The units the package's installed Quadlet and unit files make (quadlet-lib's manifest: "<sha256>  <path>"
        lines; x.container -> x.service, x.volume -> x-volume.service, x.pod -> x-pod.service, ...); None when the
        manifest cannot be read."""
        try:
            got = read_regular(self.quadlet_dir() / 'manifest', MAX_ENV_FILE, 'manifest')
        except (Refusal, OSError):
            return None
        if not got:
            return None
        units = set()
        for line in got[0].decode('utf-8', errors='replace').splitlines():
            name = line.partition('  ')[2].rpartition('/')[2]
            stem, dot, kind = name.rpartition('.')
            if not dot or not stem:
                continue
            if kind in ('container', 'kube'):
                units.add(f'{stem}.service')
            elif kind in ('volume', 'network', 'image', 'pod', 'build'):
                units.add(f'{stem}-{kind}.service')
            elif kind in ('service', 'timer', 'target', 'socket', 'path', 'slice'):
                units.add(name)
        return units

    def secret_state(self, name):
        """'set' when the podman secret holds a value someone set, 'placeholder' for a package placeholder (label
        io.woowtech.placeholder=true), 'missing' when podman answers that there is no such secret; None for any other
        answer: podman failed (a locked database, no runtime directory: exit 125 like a missing secret, so its message
        decides), did not start, timed out or printed something unexpected. Never asks for the value."""
        code, out, err = self.call(['podman', 'secret', 'inspect', name], timeout=30)
        if code == 0:
            try:
                labels = (json.loads(out)[0].get('Spec') or {}).get('Labels') or {}
                return 'placeholder' if labels.get(PLACEHOLDER_LABEL) == 'true' else 'set'
            except (ValueError, IndexError, AttributeError, TypeError, RecursionError):
                return None
        if code not in (124, 127) and NO_SUCH_SECRET in err.lower():
            return 'missing'
        return None

    def secret_set(self, name):
        """True when the podman secret holds a value someone set; False when there is no such secret or it is a
        placeholder; None when podman cannot say (see secret_state)."""
        state = self.secret_state(name)
        return None if state is None else state == 'set'

    def secret_write(self, name, value, labels, exists):
        """podman secret create of the value on stdin: --replace only for a secret that exists (podman 4.9 refuses
        it for a missing one). One retry with the other form when podman says the secret appeared or went away
        since it was inspected. The exit code."""
        for replace in (exists, not exists):
            code, _, err = self.call(['podman', 'secret', 'create', *(['--replace'] if replace else []), *labels,
                                      name, '-'], input_text=value, timeout=60)
            message = err.lower()
            gone = NO_SECRET_DATA in message or NO_SUCH_SECRET in message
            if code == 0 or not (gone if replace else SECRET_IN_USE in message):
                return code
        return code

    def env_files(self):
        """{relative path: EnvFile} of every env file the manifest uses; the main one must exist."""
        manifest = self.manifest()
        files = {}
        for rel in [manifest['env_file']] + [field['storage']['file'] for field in manifest['fields']]:
            if rel not in files:
                files[rel] = EnvFile.load(self.home / rel, f'~/{rel}')
        if not files[manifest['env_file']].exists:
            raise Refusal('not-installed', f'這個帳號還沒有安裝 {manifest["title"]}（找不到 ~/{manifest["env_file"]}）。')
        return files

    def installed(self):
        """The package's installer has completed once: quadlet-lib keeps a non-empty manifest of its files."""
        try:
            info = os.lstat(self.quadlet_dir() / 'manifest')
        except OSError:
            return False
        return stat.S_ISREG(info.st_mode) and info.st_size > 0

    def first_values_locked(self, installed):
        """An invalid receipt cannot prove this is a first install.

        Only a genuinely absent manifest *and* no published package pointer
        allow first-only edits. Never follow links or open a damaged receipt.
        This gate does not mark a partial installation as running.
        """
        if installed:
            return True
        pointer = (self.home / self.manifest()['env_file']).parent / 'package-dir'
        for path in (self.quadlet_dir() / 'manifest', pointer):
            try:
                os.lstat(path)
            except FileNotFoundError:
                continue
            except OSError:
                return True
            return True
        return False

    def installer_running(self):
        """quadlet-lib's lock (~/.local/state/woow-quadlet/<app>/lock.d) is held by a live install/upgrade."""
        lock = self.quadlet_dir() / 'lock.d'
        try:
            info = os.lstat(lock)
        except OSError:
            return False
        try:
            with open(lock / 'owner', encoding='utf-8', errors='replace') as handle:
                record = handle.readline().strip()
        except OSError:
            record = ''
        if not record:
            return time.time() - info.st_mtime < 30  # being taken right now (quadlet-lib's grace period)
        boot, _, rest = record.partition('|')
        pid, _, start = rest.partition('|')
        try:
            with open('/proc/sys/kernel/random/boot_id', encoding='ascii') as handle:
                if handle.read().strip() != boot:
                    return False
            with open(f'/proc/{int(pid)}/stat', encoding='ascii', errors='replace') as handle:
                fields = handle.read().rsplit(')', 1)[1].split()
        except (OSError, ValueError, IndexError):
            return False
        return len(fields) > 19 and fields[19] == start


# ---- reading --------------------------------------------------------------------------------------------------
def field_value(ctx, field, files):
    """(value for get, problem or None)."""
    storage = field['storage']
    if storage['kind'] == 'podman_secret':
        state = ctx.secret_set(storage['name'])
        return {'set': bool(state)}, (None if state is not None else 'secret-unknown')
    env = files[storage['file']]
    if storage['kind'] == 'env_block':
        try:
            return env.block(field['key']), None
        except Refusal:
            return [], 'env-block-invalid'
    raws = [env.get(name) for name in field['env']]
    if field['type'] == 'password':
        return {'set': bool(raws[0])}, None
    value, problem = decode(field, raws[0])
    if problem is None and len(set(raws)) > 1:
        problem = 'inconsistent'
    return value, problem


def describe(field, first_locked):
    out = {name: field[name] for name in ('key', 'label', 'description', 'type', 'group', 'apply', 'required')}
    out['readonly'] = field['apply'] == 'first' and first_locked
    for name in ('default', 'options', 'min', 'max', 'step', 'integer', 'minlength', 'maxlength', 'placeholder',
                 'confirm_change', 'clearable', 'schemes', 'max_items'):
        if name in field and not (name == 'minlength' and field[name] == 0):
            out[name] = field[name]
    if field['restart']:
        out['restart'] = list(field['restart'])
    if field['env']:
        out['env'] = field['env'][0]
    return out


def action_available(action, files, manifest):
    condition = action.get('available_when')
    if not condition:
        return True
    value = files[manifest['env_file']].get(condition['env'])
    return (condition['default'] if value is None else value) in condition['in']


def package_version(ctx, manifest):
    for kind, value in manifest['version']:
        found = None
        try:
            if kind == 'git':
                code, out, _ = ctx.call(['git', '-C', str(ctx.package), 'describe', '--tags', '--always'], timeout=10)
                found = out.strip() if code == 0 else None
            else:
                got = read_regular(ctx.package / value, MAX_SMALL_FILE, value, truncate=True)
                lines = got[0].decode('utf-8', errors='replace').splitlines() if got else []
                if kind == 'file':
                    found = next((line.strip() for line in lines if line.strip()), None)
                elif kind == 'changelog':
                    found = next((m.group(1) for m in map(CHANGELOG_HEADING.match, lines) if m), None)
                else:  # image_tag: the tag of the last Image= of a Quadlet file
                    images = [line[6:].strip() for line in lines if line.startswith('Image=')]
                    last = images[-1].rsplit('/', 1)[-1].split('@', 1)[0] if images else ''
                    found = last.rsplit(':', 1)[1] if ':' in last else None
        except (Refusal, OSError):
            found = None
        if found and VERSION_TEXT.fullmatch(found):
            return found
    return ''


def pending_restart(ctx):
    """Units quadlet-lib still has to restart (an install with --no-start, or units it held). Left out: a unit this host
    does not have and no installed file of the package makes (quadlet-lib keeps a unit it was told about even when the
    installer did not install it: n8n-worker-runners.service of an n8n in regular mode), and a oneshot service that does
    not stay active after it ran (Type=oneshot with RemainAfterExit=no: a job its timer starts, like a backup; it reads
    its changed unit file at its next run, there is nothing to restart). A oneshot that stays active (RemainAfterExit=
    yes: Quadlet's -volume/-network/-image services, a provisioning unit) is listed: quadlet-lib restarts it. A unit
    systemd cannot say anything about is listed. Only what get shows: quadlet-lib reads the file itself."""
    try:
        got = read_regular(ctx.quadlet_dir() / 'pending-restart', MAX_SMALL_FILE, 'pending-restart')
    except (Refusal, OSError):
        return []
    names = got[0].decode('utf-8', errors='replace').split() if got else []
    names = sorted({name for name in names if PENDING_UNIT.fullmatch(name)})[:50]
    installed = None
    pending = []
    for name in names:
        fields = ctx.unit_properties(name, ('LoadState', 'Type', 'RemainAfterExit'))
        if fields.get('LoadState') == 'not-found':
            if installed is None:
                installed = ctx.installed_units() or set()
            if name not in installed:
                continue
        elif fields.get('LoadState') == 'loaded' and fields.get('Type') == 'oneshot' \
                and fields.get('RemainAfterExit') == 'no':
            continue
        pending.append(name)
    return pending


def clean_status(status):
    """The keys of a status file the engine writes, each only with the type the engine writes; a damaged or
    hand-edited file cannot break get or a replay. An unknown state is idle."""
    clean = {}
    for key in STATUS_KEYS:
        value = status.get(key)
        if key in ('changes', 'restart', 'log_tail', 'kept'):
            fits = isinstance(value, list) and all(isinstance(item, str) for item in value)
        elif key in ('install', 'again', 'rolled_back'):
            fits = isinstance(value, bool)
        elif key == 'exit_code':
            fits = type(value) is int and -2 ** 31 <= value < 2 ** 31
        else:
            fits = isinstance(value, str)
        if fits:
            clean[key] = value
    return clean if clean.get('state') in RUN_STATES else {'state': 'idle'}


def apply_state(ctx):
    """The last background run; a queued or running one whose unit is gone was interrupted."""
    path = ctx.state_file(STATUS_FILE)
    status = clean_status(read_json_file(path) or {})
    if status['state'] in ('queued', 'running') and ctx.unit_active(ctx.unit()) is False:
        status = clean_status(read_json_file(path) or {})  # it may have finished between the two reads
        if status['state'] in ('queued', 'running'):
            status['state'] = 'interrupted'
    if status['state'] == 'running':
        status['log_tail'] = log_tail(ctx.state_file(LOG_FILE), LOG_TAIL_RUNNING)
    return status


# ---- commands ---------------------------------------------------------------------------------------------------
def cmd_get(ctx):
    manifest = ctx.manifest()
    files = ctx.env_files()
    installed = ctx.installed()
    first_locked = ctx.first_values_locked(installed)
    values, problems = {}, {}
    for field in manifest['fields']:
        values[field['key']], problem = field_value(ctx, field, files)
        if problem:
            problems[field['key']] = problem
    actions = []
    for action in manifest['actions']:
        entry = {name: action[name] for name in ('id', 'label', 'description', 'group')}
        if 'confirm' in action:
            entry['confirm'] = action['confirm']
        entry['available'] = action_available(action, files, manifest)
        if not entry['available'] and action['available_when']['note']:
            entry['note'] = action['available_when']['note']
        actions.append(entry)
    docs = {name: manifest['docs'][name] for name in DOCS
            if name in manifest['docs'] and doc_listed(ctx, manifest['docs'][name])}
    if 'homepage' in manifest['docs']:
        docs['homepage'] = manifest['docs']['homepage']
    answer = {'ok': True, 'schema': PROTOCOL, 'engine': ENGINE_VERSION, 'app': manifest['app'],
              'title': manifest['title'], 'package_version': package_version(ctx, manifest), 'installed': installed,
              'fields': [describe(field, first_locked) for field in manifest['fields']], 'values': values,
              'actions': actions, 'apply': apply_state(ctx), 'docs': docs}
    if problems:
        answer['problems'] = problems
    pending = pending_restart(ctx)
    if pending:
        answer['pending_restart'] = pending
    return answer


def read_request(ctx, allowed):
    """The JSON object on stdin (at most 64 KiB) with only `allowed` keys."""
    with contextlib.suppress(AttributeError, OSError, ValueError):
        if os.isatty(ctx.stdin.fileno()):
            raise Refusal('input', '請從標準輸入傳入 JSON 物件，例如：echo \'{}\' | scripts/settings.py apply')
    raw = ctx.stdin.read(MAX_INPUT + 1)
    if len(raw) > MAX_INPUT:
        raise Refusal('input', '設定內容超過 64 KiB。')
    try:
        request = strict_json(raw.decode('utf-8')) if raw.strip() else None
    except (UnicodeDecodeError, ValueError, RecursionError):
        request = None
    if not isinstance(request, dict):
        raise Refusal('input', '設定內容必須是一個 JSON 物件，從標準輸入傳入。')
    if set(request) - set(allowed):
        raise Refusal('input', '設定內容只能有 ' + '、'.join(allowed) + '。')
    return request


def _names(request, name, fields):
    value = request.get(name, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value) or \
            len(set(value)) != len(value):
        raise Refusal('input', f'{name} 必須是不重複的設定項目名稱陣列。')
    for item in value:
        if item not in fields:
            raise Refusal('unknown-field', f'沒有「{item[:64]}」這個設定項目。', item[:64])
    return value


@contextlib.contextmanager
def settings_lock(ctx):
    """One apply/action at a time for this app, and never while its run or the package installer runs."""
    fd = os.open(ctx.state_dir() / LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refusal('busy', '另一個設定變更正在處理，請稍後再試。') from None
        active = ctx.unit_active(ctx.unit())
        if active is None:
            raise Refusal('systemd-unavailable', '無法連線到這個帳號的 systemd（systemctl --user）。')
        if active:
            raise Refusal('busy', '設定正在套用中，請等目前的套用完成。')
        if ctx.installer_running():
            raise Refusal('busy', '套件的安裝或升級程式正在執行，請等它結束後再試。')
        yield
    finally:
        os.close(fd)


def new_id():
    return time.strftime('%Y%m%d-%H%M%S') + f'-{os.getpid()}-{secrets.token_hex(16)}'


def drop_rollback(ctx):
    """Remove the copies a settings run kept of the env files it changed."""
    index = read_json_file(ctx.state_file(ROLLBACK_FILE)) or {}
    names = [entry.get('copy') for entry in index.get('files', []) if isinstance(entry, dict)]
    for name in [ROLLBACK_FILE, *(n for n in names if isinstance(n, str) and re.fullmatch(r'rollback-\d{1,3}\.env', n))]:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(ctx.state_file(name))


def keep_rollback(ctx, run_id, saved, kept):
    """Copies (mode 0600) of the env files the settings run `run_id` changed, as they were before, and an index that
    names them and the secret fields that cannot be put back."""
    drop_rollback(ctx)
    files = []
    for number, (rel, before) in enumerate(sorted(saved.items())):
        name = f'rollback-{number}.env'
        if before is not None:
            write_atomic(ctx.state_file(name), before)
        files.append({'rel': rel, 'copy': name, 'existed': before is not None})
    write_json_file(ctx.state_file(ROLLBACK_FILE), {'id': run_id, 'files': files, 'kept': list(kept)})


def start_run(ctx, plan, again=False, rollback=None):
    """Hand the plan to the transient unit. A plan names fields, units and an action, never values. rollback:
    (saved, kept) of a settings run (see keep_rollback), for putting the env keys back after a failure within the
    same time limit (apply_timeout)."""
    manifest = ctx.manifest()
    run_id = new_id()
    request = {'id': run_id, 'requested_at': now(), **{key: plan[key] for key in PLAN_KEYS if key in plan}}
    if again:
        request['again'] = True
    ctx.state_dir()
    if rollback is not None:
        try:
            keep_rollback(ctx, run_id, *rollback)
        except (OSError, Refusal):  # no copy, no put-back: the run goes on as before 2.0.7
            rollback = None
    if rollback is None:
        drop_rollback(ctx)
    write_json_file(ctx.state_file(REQUEST_FILE), request)
    write_json_file(ctx.state_file(STATUS_FILE), {**request, 'state': 'queued'})
    argv = ['systemd-run', '--user', '--quiet', '--collect', f'--unit={ctx.unit()}',
            f'--property=RuntimeMaxSec={manifest["apply_timeout"]}',
            f'--description=Apply {manifest["app"]} settings ({run_id})', '--',
            ctx.python, '-I', str(ctx.engine), 'run']
    code, _, err = ctx.call(argv, timeout=60)
    if code != 0:
        detail = (err.strip().splitlines() or [''])[-1][:200]
        write_json_file(ctx.state_file(STATUS_FILE), {
            **request, 'state': 'failed', 'finished_at': now(), 'code': 'start-failed',
            'error': '無法啟動背景套用（systemd-run --user）' + (f'：{detail}' if detail else '') + '。'})
        with contextlib.suppress(FileNotFoundError):
            os.unlink(ctx.state_file(REQUEST_FILE))
        drop_rollback(ctx)
        saved = '新的值已保存，下次套用時生效；可以按「重新套用」再試。' if plan.get('kind') == 'settings' else ''
        raise Refusal('start-failed', f'無法啟動背景套用（systemd-run --user）。{saved}')
    return run_id


def cmd_apply(ctx):
    request = read_request(ctx, ('set', 'clear', 'confirm', 'id'))
    expected_id = request.get('id')
    if 'id' in request:
        if not isinstance(expected_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,63}', expected_id):
            raise Refusal('input', '作業 id 格式不正確。')
        if 'set' in request or 'clear' in request:
            raise Refusal('input', '作業 id 只用於重新套用。')
    manifest = ctx.manifest()
    fields = {field['key']: field for field in manifest['fields']}
    wanted = request.get('set', {})
    if not isinstance(wanted, dict):
        raise Refusal('input', 'set 必須是 {設定項目: 值} 物件。')
    for key in wanted:
        if key not in fields:
            raise Refusal('unknown-field', f'沒有「{key[:64]}」這個設定項目。', key[:64])
    clear = _names(request, 'clear', fields)
    # confirm: the keys of the confirm_change fields this request changes. A replay ({} without set and clear) may
    # instead send true, which answers every question of the run it replays (see again()).
    confirm_all = request.get('confirm') is True
    if confirm_all and (wanted or clear):
        raise Refusal('input', 'confirm 為 true 只用於重新套用；變更設定時請列出要確認的設定項目。')
    confirm = set() if confirm_all else set(_names(request, 'confirm', fields))
    for key in clear:
        if key in wanted:
            raise Refusal('input', f'{label(fields[key])}不能同時設定和清除。', key)
    ctx.env_files()  # not installed: say so before anything is created
    with settings_lock(ctx):
        files = ctx.env_files()  # read under the lock; save() still refuses a file changed since this read
        if not wanted and not clear:
            return again(ctx, files, confirm_all, confirm, expected_id=expected_id)
        changes, secret_writes = [], []  # secret_writes: (field, value, placeholder, state)
        for key, value in wanted.items():
            field, storage = fields[key], fields[key]['storage']
            if field['type'] == 'password':
                if not isinstance(value, str):
                    raise Refusal('type', f'{label(field)}的值類型不正確。', key)
                if value == '':
                    continue  # a blank password keeps the stored one
                value = normalize(field, value, reserved=manifest['reserved'], outside=frozenset())
                if storage['kind'] == 'podman_secret':
                    state = ctx.secret_state(storage['name'])
                    if state is None:
                        raise Refusal('secret-failed', f'無法確認{label(field)}的 podman secret，沒有做任何變更。', key)
                    secret_writes.append((field, value, False, state))
                    changes.append(key)
                    continue
            elif field['type'] == 'env_list':
                env = files[storage['file']]
                entries = normalize(field, value, reserved=manifest['reserved'], outside=env.keys_outside_blocks())
                if entries != env.block(key):
                    env.set_block(key, entries)
                    changes.append(key)
                continue
            else:
                value = normalize(field, value, reserved=manifest['reserved'], outside=frozenset())
            env, text = files[storage['file']], encode(field, value)
            before = [env.get(name) for name in field['env']]
            for name in field['env']:
                env.set(name, text)
            for companion in field.get('companions', ()):
                companion_value = companion['if_set'] if text != '' else companion['if_empty']
                if companion_value is None:
                    env.remove(companion['env'])
                else:
                    env.set(companion['env'], companion_value)
            if before != [text] * len(field['env']):
                changes.append(key)
        for key in clear:
            field = fields[key]
            if field['type'] != 'password' or not field['clearable']:
                raise Refusal('not-clearable', f'{label(field)}不能清除。', key)
            if field['required']:
                raise Refusal('required', f'{label(field)}不能空白。', key)
            if field['storage']['kind'] == 'podman_secret':
                state = ctx.secret_state(field['storage']['name'])
                if state is None:
                    raise Refusal('secret-failed', f'無法確認{label(field)}的 podman secret，沒有做任何變更。', key)
                if state == 'set':
                    # Never removed: a Quadlet Secret= line must resolve. A random placeholder replaces the value.
                    secret_writes.append((field, secrets.token_urlsafe(32), True, state))
                    changes.append(key)
                continue
            env = files[field['storage']['file']]
            if any(env.get(name) is not None for name in field['env']):
                for name in field['env']:
                    env.remove(name)
                changes.append(key)
        if not changes:
            raise Refusal('no-change', '設定沒有變更。')
        first_locked = ctx.first_values_locked(ctx.installed())
        for key in changes:
            field = fields[key]
            if field['apply'] == 'first' and first_locked:
                raise Refusal('first-only', f'{label(field)}只在第一次安裝時使用，安裝後不能在這裡變更。', key)
            if 'confirm_change' in field and key not in confirm:
                raise Refusal('confirm-required', f'{label(field)}的變更需要再次確認：{field["confirm_change"]}', key)
        # Side effects from here on. Every check that can refuse runs first: the request is whole and valid, and each
        # env file that changes passes the checks of its save(). Then the secrets (the step most likely to fail),
        # then the env files. A refusal before the first write changed nothing; one after it says what was stored.
        stored = []  # the keys whose new value is in place
        saved = {}  # rel: the bytes before (None: no file) of each env file written
        try:
            for env in files.values():
                env.check()
            for field, value, placeholder, state in secret_writes:
                labels = ['--label', f'io.woowtech.app={manifest["app"]}']
                if placeholder:
                    labels += ['--label', f'{PLACEHOLDER_LABEL}=true']
                code = ctx.secret_write(field['storage']['name'], value, labels, exists=state != 'missing')
                if code != 0:
                    raise Refusal('secret-failed', f'無法清除{label(field)}的 podman secret。' if placeholder else
                                  f'無法把{label(field)}存進 podman secret。', field['key'])
                stored.append(field['key'])
            for rel, env in files.items():
                if env.changed:
                    before = env.original
                    env.save()
                    saved[rel] = before
                    stored += [key for key in changes if fields[key]['storage']['kind'] != 'podman_secret'
                               and fields[key]['storage']['file'] == rel]
        except (Refusal, OSError) as error:
            refusal = error if isinstance(error, Refusal) else \
                Refusal('failed', f'無法寫入設定檔（{error.strerror or type(error).__name__}）。')
            if not stored:
                raise Refusal(refusal.code, f'沒有做任何變更：{refusal}', refusal.field) from None
            raise partial_apply(ctx, fields, changes, stored, refusal) from None
        changed = [fields[key] for key in changes]
        plan = settings_plan(manifest, changed)
        if not plan['install'] and not plan['restart']:
            # Stored only (values for the first install, before it ran): nothing to restart or render.
            run_id = new_id()
            ctx.state_dir()
            drop_rollback(ctx)
            write_json_file(ctx.state_file(STATUS_FILE), {'id': run_id, **plan, 'state': 'succeeded',
                                                          'requested_at': now(), 'finished_at': now()})
            return {'ok': True, 'started': False, 'id': run_id, 'changes': changes, 'install': False, 'restart': []}
        kept = [field['key'] for field, *_ in secret_writes]
        run_id = start_run(ctx, plan, rollback=(saved, kept))
        return {'ok': True, 'started': True, 'id': run_id, 'changes': changes, 'install': plan['install'],
                'restart': plan['restart']}


def settings_plan(manifest, changed):
    """The background run of the changed fields: the installer for install fields, then a try-restart of the units
    the runtime fields name."""
    return {'kind': 'settings', 'changes': [field['key'] for field in changed],
            'install': any(field['apply'] == 'install' for field in changed),
            'restart': [unit for unit in manifest['units'] if any(unit in field['restart'] for field in changed)]}


def partial_apply(ctx, fields, changes, stored, refusal):
    """The answer to a refusal that came after some values were stored (a secret replaced, one env file written): it
    names what was stored and what was not. The stored part is recorded as a failed run, so that {} (重新套用) makes
    those values take effect."""
    def names(keys):
        return '、'.join(label(fields[key]) for key in keys)
    rest = [key for key in changes if key not in stored]
    plan = settings_plan(ctx.manifest(), [fields[key] for key in stored])
    message = f'已保存{names(stored)}；{names(rest)}沒有保存：{refusal}'
    if plan['install'] or plan['restart']:
        message += '已保存的值要按「重新套用」才會生效。'
        with contextlib.suppress(OSError, Refusal):
            ctx.state_dir()
            write_json_file(ctx.state_file(STATUS_FILE), {'id': new_id(), 'requested_at': now(), **plan,
                                                          'state': 'failed', 'finished_at': now(), 'code': 'partial',
                                                          'error': message})
    return Refusal('partial', message, refusal.field)


def again(ctx, files, confirm_all=False, confirm=frozenset(), expected_id=None):
    """{}: run the last failed or interrupted run again with its plan (the values of a settings run are stored).
    The questions of the run are asked again, whatever was confirmed the first time: a replayed change of a
    confirm_change field needs {"confirm": true} or its key in confirm, a replayed action with confirm needs
    {"confirm": true}."""
    last = apply_state(ctx)
    if expected_id is not None and (last.get('id') != expected_id or last.get('state') not in ('failed', 'interrupted')):
        raise Refusal('stale-run', '上次作業已不是指定的失敗或中斷作業；請重新讀取狀態。')
    if last.get('state') not in ('failed', 'interrupted') or last.get('kind') not in ('settings', 'action'):
        raise Refusal('no-change', '沒有需要重新套用的變更。')
    if last.get('rolled_back') is True:
        raise Refusal('no-change', '上次的變更已改回套用前的設定，沒有需要重新套用的變更；請重新修改設定後再儲存。')
    plan = {key: last[key] for key in PLAN_KEYS if key in last}
    manifest = ctx.manifest()
    if plan['kind'] == 'action':
        action = next((a for a in manifest['actions'] if a['id'] == plan.get('action')), None)
        if action is None:
            raise Refusal('unknown-action', '上次的維護動作已不在這個套件版本裡。')
        if not action_available(action, files, manifest):
            raise Refusal('unavailable', f'「{action["label"]}」目前無法使用。{action["available_when"]["note"]}')
        if 'confirm' in action and not confirm_all:
            raise Refusal('confirm-required', f'再執行一次「{action["label"]}」需要再次確認：{action["confirm"]}')
    else:
        fields = {field['key']: field for field in manifest['fields']}
        for key in plan.get('changes', []):
            field = fields.get(key)
            if field is not None and 'confirm_change' in field and not confirm_all and key not in confirm:
                raise Refusal('confirm-required', f'重新套用{label(field)}的變更需要再次確認：{field["confirm_change"]}',
                              key)
    run_id = start_run(ctx, plan, again=True)
    answer = {'ok': True, 'started': True, 'id': run_id, 'again': True, 'changes': list(plan.get('changes', []))}
    if plan['kind'] == 'action':
        answer['action'] = plan['action']
    else:
        answer.update(install=bool(plan.get('install')), restart=list(plan.get('restart', [])))
    return answer


def cmd_action(ctx, action_id):
    request = read_request(ctx, ('confirm',))
    manifest = ctx.manifest()
    action = next((a for a in manifest['actions'] if a['id'] == action_id), None)
    if action is None:
        raise Refusal('unknown-action', f'沒有「{action_id[:48]}」這個維護動作。')
    files = ctx.env_files()
    if not action_available(action, files, manifest):
        raise Refusal('unavailable', f'「{action["label"]}」目前無法使用。{action["available_when"]["note"]}')
    if 'confirm' in action and request.get('confirm') is not True:
        raise Refusal('confirm-required', f'「{action["label"]}」需要再次確認：{action["confirm"]}')
    with settings_lock(ctx):
        run_id = start_run(ctx, {'kind': 'action', 'action': action_id, 'changes': []})
    return {'ok': True, 'started': True, 'id': run_id, 'action': action_id}


def doc_listed(ctx, rel):
    """The document is a regular file of the package (not a symlink, not below a symlinked directory outside)."""
    path = ctx.package / rel
    return path.is_file() and not path.is_symlink() and within(path, ctx.package)


def cmd_doc(ctx, name):
    rel = ctx.manifest()['docs'].get(name)
    got = None
    if rel and within((ctx.package / rel).parent, ctx.package):
        got = read_regular(ctx.package / rel, MAX_DOC, rel, truncate=True)  # refuses a symlink itself
    if got is None:
        raise Refusal('doc-missing', '套件沒有提供這份文件。')
    data, _, truncated = got
    if truncated and b'\n' in data:
        data = data[:data.rindex(b'\n') + 1]  # whole lines only
    return {'ok': True, 'doc': name, 'path': rel, 'markdown': data.decode('utf-8', errors='replace'),
            'truncated': truncated}


# ---- the background run -----------------------------------------------------------------------------------------
def script_argv(ctx, argv):
    """A package script: bash for .sh, this Python for .py, else the file itself; never through a shell string."""
    path = ctx.package / argv[0]
    if not within(path, ctx.package) or not path.is_file():
        raise Refusal('failed', f'套件裡找不到 {argv[0]}。')
    if argv[0].endswith('.sh'):
        return ['bash', str(path), *argv[1:]]
    if argv[0].endswith('.py'):
        return [ctx.python, '-I', str(path), *argv[1:]]
    return [str(path), *argv[1:]]


def run_logged(ctx, argv, log, timeout, extra_env=None):
    """Exit code of a long command whose output goes to the log; its whole process group is stopped on a timeout
    (124). 127 when it cannot start."""
    env = dict(os.environ)
    env.update(extra_env or {})
    log.flush()
    try:
        process = subprocess.Popen(argv, cwd=str(ctx.package), stdin=subprocess.DEVNULL, stdout=log,
                                   stderr=subprocess.STDOUT, env=env, start_new_session=True, close_fds=True)
    except OSError as error:
        log.write(f'{now()} cannot start {Path(argv[0]).name}: {error.strerror}\n')
        return 127
    try:
        return process.wait(timeout=max(1, timeout))
    except subprocess.TimeoutExpired:
        for sig, grace in ((signal.SIGTERM, 15), (signal.SIGKILL, 5)):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, sig)
            try:
                process.wait(timeout=grace)
                break
            except subprocess.TimeoutExpired:
                continue
        return 124


def restart_units(ctx, units, log, deadline):
    """systemctl --user try-restart of the declared units that are installed and running on this host. An app the
    owner stopped stays stopped (it reads the new settings when it starts again); never systemctl start/restart."""
    manifest = ctx.manifest()
    running = []
    for unit in units:
        if unit not in manifest['units']:
            log.write(f'{now()} skipped {unit}: not a unit of this package version\n')
        elif ctx.unit_property(unit, 'LoadState') != 'loaded':
            log.write(f'{now()} skipped {unit}: not installed on this host\n')
        elif ctx.unit_property(unit, 'ActiveState') not in RUNNING_STATES:
            log.write(f'{now()} skipped {unit}: not running; it reads the new settings when it is started\n')
        else:
            running.append(unit)
    if not running:
        return
    log.write(f'{now()} try-restart {" ".join(running)}\n')
    code = run_logged(ctx, ['systemctl', '--user', 'try-restart', *running], log,
                      min(600, deadline - time.monotonic()))
    if code == 124:
        raise Refusal('timeout', f'重新啟動 {"、".join(running)} 沒有在時間內完成。')
    failed = [unit for unit in running if ctx.unit_property(unit, 'ActiveState') == 'failed']
    if code or failed:
        refusal = Refusal('restart-failed', f'重新啟動 {"、".join(failed or running)} 失敗，請查看紀錄或「日誌」。')
        refusal.units = running  # they were running before: a rollback starts again the ones the restart stopped
        raise refusal
    crashed = watch_units(ctx, running, log, deadline)
    if crashed:
        refusal = Refusal('restart-failed', f'{"、".join(crashed)} 重新啟動後隨即停止或不斷重新啟動，請查看紀錄或「日誌」。')
        refusal.units, refusal.crashed = running, crashed  # a rollback restarts the crashed ones, not a try-restart
        raise refusal
    log.write(f'{now()} restarted\n')


def watch_units(ctx, units, log, deadline, settle=None):
    """The units, just (try-)restarted with success, that stop, fail, wait in auto-restart or are restarted by systemd
    (NRestarts grows) within settle seconds (RESTART_SETTLE_SECONDS; less when the run's deadline comes first). Ends
    as soon as one does. A unit whose NRestarts systemd does not report is not watched (and logged so)."""
    settle = RESTART_SETTLE_SECONDS if settle is None else settle
    baseline = {}
    for unit in units:
        count = ctx.unit_properties(unit, WATCH_PROPERTIES).get('NRestarts', '')
        if NRESTARTS.fullmatch(count):
            baseline[unit] = int(count)
        else:
            log.write(f'{now()} cannot watch {unit}: systemd does not report its restarts\n')
    end = min(time.monotonic() + settle, deadline)
    if not baseline or end <= time.monotonic():
        return []
    log.write(f'{now()} watching {" ".join(baseline)} for {settle}s\n')
    while True:
        crashed = []
        for unit, count in baseline.items():
            fields = ctx.unit_properties(unit, WATCH_PROPERTIES)
            active, sub, restarts = (fields.get(name, '') for name in WATCH_PROPERTIES)
            if not fields:
                continue  # systemctl did not answer this time; the next look decides
            if active not in WATCH_RUNNING or sub == 'auto-restart' or \
                    (NRESTARTS.fullmatch(restarts) and int(restarts) > count):
                log.write(f'{now()} {unit} did not stay up: ActiveState={active} SubState={sub} '
                          f'NRestarts={count}->{restarts}\n')
                crashed.append(unit)
        left = end - time.monotonic()
        if crashed or left <= 0:
            return crashed
        time.sleep(min(WATCH_INTERVAL, left))


def install_argv(ctx, manifest, changes):
    install = manifest['install']
    if install is None:
        raise Refusal('failed', '這個套件版本沒有安裝程式設定（install）。')
    argv = script_argv(ctx, install['argv'])
    if install['pass_set']:  # --set KEY=VALUE of the changed install fields (never a password)
        files = ctx.env_files()
        fields = {field['key']: field for field in manifest['fields']}
        for key in changes:
            field = fields.get(key)
            if field and field['apply'] == 'install' and field['type'] != 'password' \
                    and field['storage']['kind'] == 'env':
                for name in field['env']:
                    value = files[field['storage']['file']].get(name)
                    if value is not None:
                        argv += ['--set', f'{name}={value}']
    return argv


def roll_back(ctx, request, log, budget, restarted=(), crashed=()):
    """After a failed settings run: put the env keys of the fields it changed back to the values the apply kept a copy
    of (other keys stay as they are now: the installer may have written some), then run the installer (install
    fields) and try-restart the units (runtime fields) again with them. restarted: the units the failed try-restart
    acted on (they were running before it); the ones it left stopped or failed are started again (reset-failed and
    restart), since try-restart leaves a unit that is not running alone; so are the ones that stopped or kept being
    restarted by systemd right after it (crashed), and they are watched again. Podman secrets are not put back (the
    engine never reads their values): their fields are listed as kept. {} when the run kept no copy (a replay, an
    engine before 2.0.7)."""
    index = read_json_file(ctx.state_file(ROLLBACK_FILE))
    if not index or index.get('id') != request['id'] or not isinstance(index.get('files'), list):
        return {}
    kept = [key for key in index.get('kept', []) if isinstance(key, str)]
    manifest = ctx.manifest()
    fields = {field['key']: field for field in manifest['fields']}
    changes = [key for key in request.get('changes', []) if isinstance(key, str) and key in fields]
    deadline = time.monotonic() + budget
    # a changed password is not put back: the message says the rest was, not that everything was
    undone = '改回套用前的設定（密碼除外）後' if kept else '改回套用前的設定後'
    if budget < ROLLBACK_MIN_SECONDS:
        return {'rolled_back': False, 'kept': kept, 'rollback_error': '剩下的時間不夠改回套用前的設定。'}
    log.write(f'{now()} rolling back to the settings before this run\n')

    def put_keys(rel, target, source):  # the env keys (or block) of the changed fields stored in rel, from source
        for key in changes:
            field = fields[key]
            if field['storage']['kind'] == 'podman_secret' or field['storage']['file'] != rel:
                continue
            if field['storage']['kind'] == 'env_block':
                target.set_block(key, source.block(key))
                continue
            for name in [*field['env'], *(c['env'] for c in field.get('companions', ()))]:
                value = source.get(name)
                if value is None:
                    target.remove(name)
                else:
                    target.set(name, value)

    newer = {}  # rel: the file as this run left it (its new values), put back if the rollback cannot finish
    try:
        for entry in index['files']:
            rel, copy = entry.get('rel'), entry.get('copy')
            if rel not in {field['storage']['file'] for field in fields.values()} or not isinstance(copy, str) \
                    or not re.fullmatch(r'rollback-\d{1,3}\.env', copy):
                raise Refusal('rollback-failed', '套用前設定的備份不完整。')
            current = EnvFile.load(ctx.home / rel, f'~/{rel}')  # refuses a symlink, another owner, a damaged file
            before = EnvFile.load(ctx.state_file(copy), copy) if entry.get('existed') else EnvFile(copy, copy)
            if entry.get('existed') and not before.exists:
                raise Refusal('rollback-failed', '套用前設定的備份不見了。')
            snapshot = EnvFile(current.path, current.display, list(current.lines))
            put_keys(rel, current, before)
            current.save()  # refuses a file changed since it was read here
            newer[rel] = snapshot
            log.write(f'{now()} restored the changed keys of ~/{rel}\n')
        extra = {'WOOW_SETTINGS_CHANGES': ','.join(changes), 'WOOW_SETTINGS_ROLLBACK': '1'}
        if request.get('install'):
            name = manifest['install']['argv'][0] if manifest['install'] else 'install'
            log.write(f'{now()} running {name} with the earlier settings\n')
            code = run_logged(ctx, install_argv(ctx, manifest, changes), log, deadline - time.monotonic(), extra)
            log.write(f'{now()} {name} exited {code}\n')
            if code:
                raise Refusal('rollback-failed', f'{undone}，安裝程式（{name}）也停止了（結束碼 {code}）。')
        units = [u for u in request.get('restart', []) if isinstance(u, str) and u in manifest['units']]
        revive = [u for u in units if u in restarted and
                  (u in crashed or ctx.unit_property(u, 'ActiveState') not in RUNNING_STATES)]
        if revive:
            log.write(f'{now()} restart {" ".join(revive)} (stopped or failed after this run\'s restart)\n')
            run_logged(ctx, ['systemctl', '--user', 'reset-failed', *revive], log, 30)
            code = run_logged(ctx, ['systemctl', '--user', 'restart', *revive], log,
                              min(600, deadline - time.monotonic()))
            down = [u for u in revive if ctx.unit_property(u, 'ActiveState') not in RUNNING_STATES]
            if not code and not down:
                down = watch_units(ctx, revive, log, deadline)
            if code or down:
                raise Refusal('rollback-failed', f'{undone}，{"、".join(down or revive)} 仍無法啟動。')
        restart_units(ctx, [u for u in units if u not in revive], log, deadline)
    except (Refusal, OSError) as error:
        reason = str(error) if isinstance(error, Refusal) else f'無法改回設定檔（{error.strerror or type(error).__name__}）。'
        log.write(f'{now()} rollback failed\n')
        # The earlier values did not come back either: the files hold this run's values again, so that the saved
        # settings, the page and 重新套用 (which applies what is saved) agree.
        for rel, snapshot in newer.items():
            try:
                current = EnvFile.load(ctx.home / rel, f'~/{rel}')
                put_keys(rel, current, snapshot)
                current.save()
                log.write(f'{now()} kept the new values in ~/{rel}\n')
            except (Refusal, OSError):
                log.write(f'{now()} could not put the new values back in ~/{rel}\n')
                reason += f'~/{rel} 目前是套用前的值。'
        return {'rolled_back': False, 'kept': kept, 'rollback_error': reason}
    log.write(f'{now()} rolled back\n')
    return {'rolled_back': True, 'kept': kept}


def cmd_run(ctx):
    request_path, status_path = ctx.state_file(REQUEST_FILE), ctx.state_file(STATUS_FILE)
    request, queued = read_json_file(request_path), read_json_file(status_path) or {}
    if not request or request.get('kind') not in ('settings', 'action') or not isinstance(request.get('id'), str) \
            or queued.get('id') != request['id'] or queued.get('state') != 'queued':
        raise Refusal('no-request', '沒有等待執行的設定變更。')
    status = {key: request[key] for key in ('id', 'kind', 'action', 'changes', 'install', 'restart', 'again',
                                            'requested_at') if key in request}
    status.update(state='running', started_at=now())
    write_json_file(status_path, status)
    started, final = time.monotonic(), {'state': 'succeeded'}
    log_path = ctx.state_file(LOG_FILE)
    descriptor = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600)
    os.fchmod(descriptor, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8', errors='replace') as log:
        try:
            manifest = ctx.manifest()
            deadline = started + manifest['apply_timeout'] - 30
            changes = [key for key in request.get('changes', []) if isinstance(key, str)]
            extra = {'WOOW_SETTINGS_CHANGES': ','.join(changes)}
            if request['kind'] == 'settings':
                log.write(f'{now()} applying {", ".join(changes) or "the saved settings"}\n')
                if request.get('install'):
                    name = manifest['install']['argv'][0] if manifest['install'] else 'install'
                    argv = install_argv(ctx, manifest, changes)
                    log.write(f'{now()} running {name}\n')
                    code = run_logged(ctx, argv, log, deadline - time.monotonic(), extra)
                    log.write(f'{now()} {name} exited {code}\n')
                    if code == 124:
                        raise Refusal('timeout', f'安裝程式（{name}）沒有在時間內完成。')
                    if code:
                        final['exit_code'] = code
                        raise Refusal('install-failed', f'安裝程式（{name}）停止了（結束碼 {code}），請查看紀錄。')
                restart_units(ctx, [u for u in request.get('restart', []) if isinstance(u, str)], log, deadline)
            else:
                action = next((a for a in manifest['actions'] if a['id'] == request.get('action')), None)
                if action is None:
                    raise Refusal('unknown-action', '這個維護動作已不在這個套件版本裡。')
                log.write(f'{now()} action {action["id"]}: running {action["argv"][0]}\n')
                code = run_logged(ctx, script_argv(ctx, action['argv']), log,
                                  min(action['timeout'], deadline - time.monotonic()), extra)
                log.write(f'{now()} {action["argv"][0]} exited {code}\n')
                if code == 124:
                    raise Refusal('timeout', f'「{action["label"]}」沒有在時間內完成。')
                if code:
                    final['exit_code'] = code
                    raise Refusal('action-failed', f'「{action["label"]}」執行失敗（結束碼 {code}），請查看紀錄。')
                restart_units(ctx, action['restart'], log, deadline)
            log.write(f'{now()} done\n')
        except Refusal as refusal:
            final.update(state='failed', code=refusal.code, error=str(refusal))
            log.write(f'{now()} failed: {refusal.code}\n')
            if request['kind'] == 'settings' and refusal.code in ROLLBACK_CODES:
                try:
                    back = roll_back(ctx, request, log, deadline - time.monotonic(),
                                     getattr(refusal, 'units', ()), getattr(refusal, 'crashed', ()))
                except Exception as error:  # never the message; the run is still recorded as failed
                    back = {'rolled_back': False, 'rollback_error': f'改回設定時發生錯誤（{type(error).__name__}）。'}
                if back:
                    kept = '、'.join(label(f) for f in ctx.manifest()['fields'] if f['key'] in back.get('kept', []))
                    note = ('已回退：已自動改回套用前的設定並重新套用。' if back['rolled_back'] else
                            f'沒有改回套用前的設定：{back["rollback_error"]}目前保存的是這次的新值，可以按「重新套用」再試，或修改後再儲存。')
                    if kept:
                        note += f'密碼不會改回：{kept}維持這次的變更。'
                    final.update(error=f'{final["error"]}{note}', rolled_back=back['rolled_back'],
                                 kept=back.get('kept', []))
        except Exception as error:  # recorded as a failed run rather than left "running"; never the message
            final.update(state='failed', code='failed', error=f'套用時發生錯誤（{type(error).__name__}）。')
            log.write(f'{now()} failed: {type(error).__name__}\n')
    drop_rollback(ctx)
    status.update(final, finished_at=now())
    if status['state'] == 'failed':
        status['log_tail'] = log_tail(log_path, LOG_TAIL_FINAL)
    write_json_file(status_path, status)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(request_path)
    answer = {'ok': status['state'] == 'succeeded', 'id': status['id'], 'state': status['state']}
    if 'code' in final:
        answer.update(code=final['code'], error=final['error'])
    return answer


# ---- entry point ------------------------------------------------------------------------------------------------
USAGE = '用法：settings.py get | apply | action <id> | doc guide|changelog（apply 與 action 從標準輸入讀一個 JSON 物件）'
# Characters str.splitlines() treats as line breaks that json.dumps(ensure_ascii=False) leaves raw: NEL, LS, PS.
LINE_SEPARATORS = tuple(chr(code) for code in (0x85, 0x2028, 0x2029))


def emit(stream, data, code=0):
    """One JSON line. U+0085, U+2028 and U+2029 are escaped too: str.splitlines(), which the Cockpit helper uses to
    find the last line, would split a value that holds one of them (a log line, a document, a hand-edited value)."""
    text = json.dumps(data, ensure_ascii=False)
    for separator in LINE_SEPARATORS:
        text = text.replace(separator, json.dumps(separator)[1:-1])  # the ASCII escape of the character
    stream.write((text + '\n').encode('utf-8'))
    stream.flush()
    return code


def main(argv, ctx=None):
    stream = ctx.stdout if ctx is not None else sys.stdout.buffer
    try:
        ctx = ctx or Context.from_environment()
        verb, args = (argv[0], argv[1:]) if argv else ('', [])
        if verb == 'get' and not args:
            return emit(stream, cmd_get(ctx))
        if verb == 'apply' and not args:
            return emit(stream, cmd_apply(ctx))
        if verb == 'action' and len(args) == 1:
            return emit(stream, cmd_action(ctx, args[0]))
        if verb == 'doc' and len(args) == 1 and args[0] in DOCS:
            return emit(stream, cmd_doc(ctx, args[0]))
        if verb == 'run' and not args:
            answer = cmd_run(ctx)
            return emit(stream, answer, 0 if answer['ok'] else 1)
        if verb in ('-h', '--help'):
            sys.stderr.write(__doc__)
        return emit(stream, {'ok': False, 'code': 'usage', 'error': USAGE}, 2)
    except Refusal as refusal:
        data = {'ok': False, 'code': refusal.code, 'error': str(refusal)}
        if refusal.field:
            data['field'] = refusal.field
        return emit(stream, data, 1)
    except Exception as error:  # an engine bug or an unexpected system error: never print values, only the kind
        detail = f'：{error.strerror}' if isinstance(error, OSError) and error.strerror else ''
        return emit(stream, {'ok': False, 'code': 'failed', 'error': f'內部錯誤（{type(error).__name__}{detail}）。'},
                    1)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
