#!/usr/bin/python3 -I
"""Switch only LiteLLM's Cockpit source to this checkout. Keep both directories for rollback and daily backups."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import stat
import subprocess
import sys
import tempfile

# SHA-256 of git ls-tree -rz <commit>. The installed versions use the same
# settings engine. Keep the original checkout: the backup unit names it directly.
BASE = "22d2846e212c7390cf5465b425b3a45532547515"
PERIOD_BASE = "12782f8a65fb59482cd08bba0f7f6e8a6da85b8a"
SOURCES = {
    PERIOD_BASE: "307e51782348da8ba3b79201777b4cf71189f894756e2414bd6814932554bbbb",
    "3afb50133930e3daafffb0b4686a28c527538387": "577f27a81789c7b2ab9f0df6f63a32ac85fa807d0da80db54543a71c502f9d63",
    BASE: "6184954c22f9417650f25c3a9a0e048cce429b22af8389e36508822a4d8d6a4e",
}
# Previous Git blob IDs for the four edited files. The two scripts are new.
CHANGES = {
    ".github/workflows/repo-checks.yml": b"d7f67cb36a38ccd1e2a7d60e7fc1bd3f1f5cd0e5",
    "CHANGELOG.md": b"cfcfbcde811fa32f67ad9b4e901755bc30b66bcb",
    "README.md": b"d61ad35e995fa9a9e3d7cc12c34ce486b9536f61",
    "README_zh-TW.md": b"ff247904f95840aad5186e131ffb76a275595df2",
    "scripts/cockpit-source.py": None,
    "tests/cockpit-source.py": None,
}
# The 2026-12-14 package already contains both commands. Its successor
# changes only documentation, this tool and its tests, and one pinned label.
# Keep the old transition independent: it cannot change config/settings.json.
PERIOD_CHANGES = {
    "CHANGELOG.md": b"59090fd2c8c5b2b1adf0340a54dd77b9db5db3fb",
    "README.md": b"07157bbb1588f620ff02c67c088431d54664915a",
    "README_zh-TW.md": b"07e813549bdc8b7340461b2582dc2b91d52827a6",
    "scripts/cockpit-source.py": b"b15e37b10fc612d5baaff876ebef10391deb7843",
    "tests/cockpit-source.py": b"79954e0d5c9a06016d15ea024c796ddda964e3df",
    "config/settings.json": b"2ccbf4274981778335f3bd4e33e535ef7c71a036",
}
# Exact blob in package-2026-12-15 (b22e50d2), including the existing default and options.
PERIOD_SETTINGS = b"aeb15bf2788ce4b993cdea988907f85573056fd1"
# package-2026-12-15.2 is also a valid historical *target*. Keep the
# source-only exclusion above independent from this additional installed tree.
DURATION_SOURCE = "12de2a3622daae78a39f78872a89df9efed9e3ab"
INSTALLED = {**SOURCES, DURATION_SOURCE: "387b443756990ae300997a30151cbd76e8cb5c7bbc88e54356750a10a47638bc"}
# Restore these five blobs to reconstruct the complete package-2026-12-17
# listing, including the untouched settings, env example, engine and units.
DURATION_BASE = "c8c2cb2653a774c3d9551e54689fdeb5dda91e33"
DURATION_TREE = "f396fb5210dfbcad4ce834cde1ec1b108a14db9bcfe92505e6abe6cf47e0c2ab"
DURATION_CHANGES = {
    "CHANGELOG.md": b"196d6a2a882748f959840cf9f7d8ab0a72a090af",
    "README.md": b"fd83c8cc4f2bc8f501d87f2e4b9d8409ff4f1504",
    "README_zh-TW.md": b"8f47e775ab675f0b3d7d6556ea43ea276e3c4547",
    "scripts/cockpit-source.py": b"3e2511e1638abc66dd2e66b75610d448c8918fcd",
    "tests/cockpit-source.py": b"dfe8a0b0d816a3be9eb5512c3008be2702442ce2",
}
DOCS = {"guide": "README_zh-TW.md", "changelog": "CHANGELOG.md"}
UID = os.getuid()
CLEAN = {"HOME": "/nonexistent", "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
         "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_OPTIONAL_LOCKS": "0",
         "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_ALLOW_PROTOCOL": "",
         "GIT_TERMINAL_PROMPT": "0"}


class Refusal(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise Refusal(reason)


def exists(path):
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def home_dir():
    home = Path(pwd.getpwuid(UID).pw_dir)
    require(UID != 0 and UID == os.geteuid() and os.environ.get("HOME") == str(home)
            and home.is_absolute() and home.resolve(strict=True) == home, "owner HOME required")
    require(not any(k in os.environ for k in ("QL_STATE_ROOT", "QL_LOCK_HELD", "QL_DRY_RUN")),
            "custom or inherited Quadlet state")
    directory(home)
    return home


def directory(path):
    st = path.lstat()
    require(st.st_uid == UID and stat.S_ISDIR(st.st_mode) and not st.st_mode & 0o002,
            "unsafe directory")
    return st


def chain(home, path):
    require(home in path.parents and ".." not in path.parts, "path outside HOME")
    here = home
    for part in path.relative_to(home).parts:
        here /= part
        directory(here)


def ordinary(st):
    require(stat.S_ISREG(st.st_mode) and st.st_uid == UID and st.st_nlink == 1
            and not st.st_mode & 0o7002, "unsafe regular file")


def signature(st):
    return [st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns,
            st.st_size, stat.S_IMODE(st.st_mode), st.st_gid]


def read(path, limit=1048576):
    original = path.lstat()
    ordinary(original)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        data = file.read(limit + 1)
        after = os.fstat(file.fileno())
    require(len(data) <= limit and signature(original) == signature(after), "oversize or changed file")
    return data, signature(after)


def run(argv, env=CLEAN):
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=env, timeout=20, check=False)
    require(result.returncode == 0, "local query failed: " + Path(argv[0]).name)
    return result.stdout


def digest(data):
    return hashlib.sha256(data).hexdigest()


def check_target(files, source):
    """Reconstruct the appropriate baseline from the approved target without its parents."""
    if source == DURATION_SOURCE:
        expected, changes = DURATION_TREE, DURATION_CHANGES
    elif source == PERIOD_BASE:
        expected, changes = SOURCES[PERIOD_BASE], PERIOD_CHANGES
        require(files.get("config/settings.json") == (b"100644", PERIOD_SETTINGS),
                "unexpected retention settings")
    else:
        expected, changes = SOURCES[BASE], CHANGES
    require(changes.keys() <= files.keys(), "missing source update file")
    base = []
    for name, (mode, oid) in files.items():
        if name in changes:
            previous = changes[name]
            require(oid != previous, "incomplete source update")
            if previous is None:
                require(mode == b"100755", "source command and test must be executable")
                continue
            oid = previous
        base.append(mode + b" blob " + oid + b"\t" + name.encode() + b"\0")
    require(digest(b"".join(base)) == expected, "changes outside the source update")


def checkout(home, root, approved, source=None):
    """Check an installed version (approved=None) or the independently approved target."""
    chain(home, root)
    dot = root / ".git"
    if stat.S_ISREG(dot.lstat().st_mode):
        ordinary(dot.lstat())  # A linked Git worktree has a file here.
    else:
        directory(dot)

    def git(*args):
        return run(["/usr/bin/git", "--no-optional-locks", "-c", "core.fsmonitor=false",
                    "-c", "core.hooksPath=/dev/null", "-C", str(root), *args])

    commit = git("rev-parse", "HEAD").decode().strip()
    require(git("rev-parse", "--show-toplevel") == f"{root}\n".encode(), "wrong checkout")
    listing = git("ls-tree", "-rz", "HEAD")
    tree = digest(listing)
    if approved is None:
        require(INSTALLED.get(commit) == tree, "unrecognized installed source")
    else:
        require(commit == approved and commit not in SOURCES, "wrong target commit")
    files = {}
    for entry in listing.split(b"\0")[:-1]:
        meta, raw = entry.split(b"\t", 1)
        mode, kind, oid = meta.split()
        require(kind == b"blob" and mode in (b"100644", b"100755"), "unsupported Git entry")
        files[raw.decode()] = (mode, oid)
    if approved is not None:
        require(source in INSTALLED, "missing installed source")
        if source == DURATION_SOURCE:
            # The raw header also works for shallow approved checkouts and PR merges.
            first_parent = git("cat-file", "commit", commit).split(b"\n", 2)[1]
            require(first_parent == b"parent " + DURATION_BASE.encode(), "wrong release parent")
        check_target(files, source)
    expected_index = b"".join(mode + b" " + oid + b" 0\t" + name.encode() + b"\0"
                              for name, (mode, oid) in files.items())
    require(git("ls-files", "--stage", "-z") == expected_index, "index drift")
    docs = {}

    def walk(folder):
        for path in folder.iterdir():
            if path == dot:
                continue
            name = str(path.relative_to(root))
            st = path.lstat()
            if stat.S_ISDIR(st.st_mode):
                require(any(file.startswith(name + "/") for file in files), "extra directory")
                directory(path)
                walk(path)
                continue
            require(name in files, "untracked or ignored file")
            mode, oid = files.pop(name)
            data, _ = read(path)
            actual = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest().encode()
            require(oid == actual and bool(st.st_mode & 0o100) == (mode == b"100755"),
                    "checkout file drift")
            if name in DOCS.values():
                docs[name] = digest(data)
    walk(root)
    require(not files and len(docs) == 2, "incomplete checkout")
    return commit, tree, docs


def menu_snapshot(env, package):
    """Validate only the pinned select fields, using EnvFile.get's last KEY= line wins rule."""
    settings = json.loads(read(package / "config/settings.json")[0])
    menus = {field["env"]: field for field in settings["fields"] if field["type"] == "select"}
    raw, stamp = read(env)
    current = {}
    for line in raw.decode().split("\n"):
        name, sep, value = line.partition("=")
        if sep and name in menus:
            current[name] = value
    for name, field in menus.items():
        require(current.get(name, field["default"]) in {option["value"] for option in field["options"]},
                name + " is outside the settings menu; review the existing value before switching")
    return stamp


def documents(package, expected):
    # Execute only the verified doc command. The engine never needs the owner's env files for doc.
    for key, filename in DOCS.items():
        answer = json.loads(run(["/usr/bin/python3", "-I", "-B", str(package / "scripts/settings.py"),
                                "doc", key]))
        require(answer.get("ok") is True and answer.get("doc") == key and answer.get("path") == filename
                and answer.get("truncated") is False
                and digest(answer["markdown"].encode()) == expected[filename], "document mismatch")


def idle(home, state, quadlet):
    require(not exists(state / "settings-request.json"), "pending settings request")
    pending = quadlet / "pending-restart"
    require(not exists(pending) or not read(pending)[0], "pending restart")
    status = state / "settings-apply.json"
    if exists(status):
        require(json.loads(read(status)[0]).get("state") in ("idle", "succeeded"),
                "unresolved settings apply")
    env = dict(CLEAN, HOME=str(home), XDG_RUNTIME_DIR=f"/run/user/{UID}")
    output = run(["/usr/bin/systemctl", "--user", "show", "litellm-settings-apply.service",
                  "--property=LoadState", "--property=ActiveState"], env)
    lines = sorted(output.decode().splitlines())
    require(lines in (["ActiveState=inactive", "LoadState=loaded"],
                      ["ActiveState=inactive", "LoadState=not-found"]), "settings unit busy or unknown")


@contextlib.contextmanager
def locks(state, quadlet, write):
    """Mirror settings_lock() and ql_lock(). Never remove or inherit a pre-existing QL lock."""
    lock, qlock = state / "settings.lock", quadlet / "lock.d"
    require(not exists(qlock), "Quadlet lock exists")
    with contextlib.ExitStack() as stack:
        settings = qsig = owner_sig = None
        if exists(lock) or write:
            flags = os.O_NOFOLLOW | os.O_NONBLOCK
            create = not exists(lock)
            if not create:
                ordinary(lock.lstat())
            fd = os.open(lock, flags | (os.O_RDWR | os.O_EXCL | os.O_CREAT if create else os.O_RDONLY), 0o600)
            stack.callback(os.close, fd)
            st = os.fstat(fd)
            ordinary(st)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            settings = signature(st)
            require(signature(lock.lstat()) == settings, "settings lock replaced")
            if create:
                def drop_settings():
                    if exists(lock) and signature(lock.lstat()) == settings:
                        lock.unlink()
                stack.callback(drop_settings)
        if write:
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            start = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
            qlock.mkdir(mode=0o700)
            original_dir = directory(qlock)
            owner = qlock / "owner"
            with owner.open("x") as handle:
                handle.write(f"{boot}|{os.getpid()}|{start}\napp={state.name}\nscript=cockpit-source.py\n")
                handle.flush()
                owner_sig = signature(os.fstat(handle.fileno()))
            qsig = signature(directory(qlock))
            require(qsig[:2] == signature(original_dir)[:2], "Quadlet lock replaced")

            def drop_ql():
                if exists(qlock) and signature(qlock.lstat()) == qsig and exists(owner) \
                        and signature(owner.lstat()) == owner_sig:
                    owner.unlink()
                    qlock.rmdir()
            stack.callback(drop_ql)

        def held():
            require((signature(lock.lstat()) if exists(lock) else None) == settings, "settings lock lost")
            require((signature(qlock.lstat()) if exists(qlock) else None) == qsig, "Quadlet lock lost")
            if write:
                require(signature(owner.lstat()) == owner_sig, "Quadlet owner changed")
        held()
        yield held


@contextlib.contextmanager
def staged(path, data, mode=0o600, gid=None):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    tmp = Path(tmp)
    inode = os.fstat(fd)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            if gid is not None and gid != os.fstat(file.fileno()).st_gid:
                os.fchown(file.fileno(), -1, gid)
            os.fchmod(file.fileno(), mode)
            os.fsync(file.fileno())
        yield tmp
    finally:
        if exists(tmp) and os.path.samestat(inode, tmp.lstat()):
            tmp.unlink()


def replace(tmp, dest):
    os.replace(tmp, dest)
    fd = os.open(dest.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def record(path, tx, phase):
    body = dict(tx, phase=phase)
    body["checksum"] = digest(json.dumps(body, sort_keys=True).encode())
    data = json.dumps(body, sort_keys=True).encode()
    with staged(path, data + b"\n") as tmp:
        replace(tmp, path)
    return read(path)


def parse_path(text):
    path = Path(text)
    require(path.is_absolute() and str(path) == text and ".." not in path.parts
            and not any(ch in text for ch in ("\0", "\n", "\r")), "non-canonical checkout")
    return path


def pointer(path):
    data, stamp = read(path, 65536)
    require(data.endswith(b"\n") and not stamp[5] & 0o022, "unsafe package-dir")
    return parse_path(data[:-1].decode()), stamp


def manifest(quadlet):
    data, stamp = read(quadlet / "manifest")
    require(data.strip(), "missing installed manifest")
    return [digest(data), stamp]


def switch(home, approved, apply, rollback):
    script = Path(__file__).absolute()
    require(script == script.resolve(strict=True) and script.parts[-2:] == ("scripts", "cockpit-source.py"),
            "run scripts/cockpit-source.py directly from the approved checkout")
    product = script.parents[1]
    chain(home, product)
    state = home / ".local/state/litellm"
    quadlet = state.parent / "woow-quadlet/litellm"
    path = home / ".config/litellm/package-dir"
    receipts = state / "cockpit-source"
    chain(home, path.parent)
    chain(home, quadlet)
    write = apply or rollback is not None
    if exists(state):
        directory(state)
    elif write:
        state.mkdir(mode=0o700)
    if exists(receipts):
        require(stat.S_IMODE(directory(receipts).st_mode) == 0o700, "unsafe receipts directory")
    with locks(state, quadlet, write) as held:
        idle(home, state, quadlet)
        installed = manifest(quadlet)
        current, stamp = pointer(path)
        if rollback is not None:
            require(re.fullmatch("[a-f0-9]{32}", rollback), "invalid receipt id")
            receipt = receipts / (rollback + ".json")
            data, meta = read(receipt)
            require(meta[5] == 0o600, "unsafe receipt permissions")
            tx = json.loads(data)
            seal = tx.pop("checksum")
            require(seal == digest(json.dumps(tx, sort_keys=True).encode()), "receipt was altered")
            require(tx["phase"] == "committed" and tx["id"] == rollback and tx["published"] == stamp
                    and tx["new"] == str(current) and current == product
                    and tx["original"][5:] == stamp[5:], "stale receipt or different checkout")
            require(tx["raw"].endswith("\n"), "invalid old pointer")
            old = parse_path(tx["raw"][:-1])
            approved = tx["commits"][1]
        else:
            old = current
        require(re.fullmatch("[a-f0-9]{40}", approved), "approved full target commit required")
        require(old != product and old not in product.parents and product not in old.parents,
                "overlapping checkouts")
        previous = checkout(home, old, None)
        release = checkout(home, product, approved, previous[0])
        require(not old.samefile(product), "same checkout")
        roots = [signature(directory(p))[:2] for p in (old, product)]
        proof = dict(app="litellm", uid=UID, home=str(home), manifest=installed, roots=roots,
                     commits=[previous[0], release[0]], trees=[previous[1], release[1]],
                     documents=[previous[2], release[2]])
        if rollback:
            require(all(tx[key] == value for key, value in proof.items()), "stale release or installation")
            destination = old
            original_docs, target_docs = release[2], previous[2]
        else:
            tx = dict(proof, raw=str(current) + "\n", original=stamp, new=str(product))
            destination = product
            original_docs, target_docs = previous[2], release[2]
        # Only this forward transition introduces a menu. Never gate recovery on later env edits.
        env = path.parent / "litellm.env"
        menu = menu_snapshot(env, product) if previous[0] == DURATION_SOURCE and not rollback else None
        documents(current, original_docs)
        documents(destination, target_docs)

        def guard(expected=(current, stamp)):
            held()
            chain(home, path.parent)
            chain(home, quadlet)
            if exists(state):
                directory(state)
            for root, pin, snapshot, identity in ((old, None, previous, roots[0]),
                                                  (product, approved, release, roots[1])):
                require(signature(directory(root))[:2] == identity
                        and checkout(home, root, pin, previous[0]) == snapshot, "checkout changed")
            idle(home, state, quadlet)
            if menu is not None:
                require(menu_snapshot(env, product) == menu, "settings changed during switch")
            require(pointer(path) == expected and manifest(quadlet) == installed,
                    "pointer or manifest changed")
            held()

        guard()
        if not write:
            require(not exists(quadlet / "lock.d"), "Quadlet lock appeared")
            return dict(action="check", app="litellm", commits=proof["commits"], documents=target_docs)
        if rollback is None:
            receipts.mkdir(mode=0o700, exist_ok=True)
            tx["id"] = secrets.token_hex(16)
            receipt = receipts / (tx["id"] + ".json")
            require(not exists(receipt), "receipt collision")
        print("receipt-id=" + tx["id"], file=sys.stderr, flush=True)
        mode, gid = stamp[5:]
        with staged(path, (str(destination) + "\n").encode(), mode, gid) as tmp:
            staged_ptr = pointer(tmp)
            identity = staged_ptr[1][:2]
            tx["staged"] = identity
            require(staged_ptr[0] == destination and staged_ptr[1][5:] == stamp[5:], "bad staging")
            require(stat.S_IMODE(directory(receipts).st_mode) == 0o700, "unsafe receipt directory")
            if rollback:
                require(read(receipt) == (data, meta), "receipt changed")
            prepared = record(receipt, tx, "reverting" if rollback else "prepared")
            published = None

            def same_receipt():
                require(stat.S_IMODE(directory(receipts).st_mode) == 0o700
                        and read(receipt) == prepared, "transaction evidence changed")
            try:
                guard()
                same_receipt()
                require(pointer(tmp) == staged_ptr, "staged pointer changed")
                replace(tmp, path)
                selected, published = pointer(path)
                require(selected == destination and published[:2] == identity
                        and published[5:] == stamp[5:], "published pointer changed")
                require(checkout(home, selected, None if rollback else approved, previous[0])
                        == (previous if rollback else release), "target changed")
                documents(selected, target_docs)
                guard((selected, published))
                same_receipt()
                tx["restored" if rollback else "published"] = published
                record(receipt, tx, "rolled_back" if rollback else "committed")
            except BaseException:
                phase = "needs_review"
                try:
                    selected, observed = pointer(path)
                    if (selected, observed) == (current, stamp):
                        phase = "committed" if rollback else "aborted"
                    elif not rollback and selected == destination and observed == published \
                            and observed[:2] == identity:
                        # Do not overwrite another writer's pointer, even if it names the same path.
                        # The new tree may have failed validation, so verify only the old tree here.
                        held()
                        chain(home, path.parent)
                        chain(home, quadlet)
                        require(signature(directory(current))[:2] == roots[0]
                                and checkout(home, current, None) == previous, "old tree drift")
                        with staged(path, tx["raw"].encode(), mode, gid) as undo:
                            idle(home, state, quadlet)
                            held()
                            same_receipt()
                            require(manifest(quadlet) == installed and pointer(path) == (selected, observed)
                                    and pointer(undo)[0] == current, "rollback conflict")
                            replace(undo, path)
                        restored, tx["restored"] = pointer(path)
                        require(restored == current and tx["restored"][5:] == stamp[5:], "restore error")
                        documents(restored, original_docs)
                        phase = "auto_restored"
                finally:
                    same_receipt()
                    record(receipt, tx, phase)
                raise
        return dict(action="rollback" if rollback else "apply", app="litellm",
                    receipt=tx["id"], commit=(previous if rollback else release)[0], documents=target_docs)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument("--target-commit", metavar="SHA",
                           help="full SHA from the approved release. Checks only unless --apply is given")
    operation.add_argument("--rollback", metavar="ID", help="restore the prior checkout by receipt ID")
    parser.add_argument("--apply", action="store_true", help="publish this verified checkout")
    args = parser.parse_args(argv)
    if args.apply and args.rollback is not None:
        parser.error("--apply requires --target-commit")
    try:
        report = switch(home_dir(), args.target_commit, args.apply, args.rollback)
    except (Refusal, OSError, ValueError, TypeError, IndexError, KeyError, AttributeError,
            subprocess.TimeoutExpired) as error:
        reason = str(error) if isinstance(error, Refusal) else type(error).__name__
        print("stopped: " + reason, file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
