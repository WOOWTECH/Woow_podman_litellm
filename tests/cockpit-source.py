#!/usr/bin/python3 -I
"""Test real LiteLLM source trees, locks and receipts in a temporary HOME. No host services."""
import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
COMMAND = "scripts/cockpit-source.py"
spec = importlib.util.spec_from_file_location("source", ROOT / COMMAND)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)
FIRST = "3afb50133930e3daafffb0b4686a28c527538387"
DURATION_SOURCE = "12de2a3622daae78a39f78872a89df9efed9e3ab"
DURATION_BASE = "c8c2cb2653a774c3d9551e54689fdeb5dda91e33"
FAKE_IDLE = b"LoadState=not-found\nActiveState=inactive\n"


def git(path, *args, data=None):
    return subprocess.run(["/usr/bin/git", "--no-optional-locks", "-c", "core.fsmonitor=false",
                           "-c", "core.hooksPath=/dev/null", "-C", str(path), *args],
                          input=data, stdout=subprocess.PIPE, env=tool.CLEAN, check=True).stdout


def fixture(path, rev):
    """A private index and HEAD. Borrow immutable source commits read-only."""
    path.mkdir()
    git(path, "init", "-q", "--template=")
    objects = git(ROOT, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()
    info = path / ".git/objects/info"
    info.mkdir(exist_ok=True)
    (info / "alternates").write_text(objects + "/objects\n")
    (path / ".git/HEAD").write_text(rev + "\n")
    git(path, "read-tree", "HEAD")
    git(path, "checkout-index", "--all")


def snapshot_commit(path, names, *, parent=tool.BASE):
    """Make a disposable Git object solely in the fixture. Never edit the caller's index or refs."""
    git(path, "update-index", "--add", "--", *names)
    tree = git(path, "write-tree").decode().strip()
    who = "Fixture <fixture@example.invalid> 1700000000 +0000"
    body = f"tree {tree}\nparent {parent}\nauthor {who}\ncommitter {who}\n\nFixture\n"
    rev = git(path, "hash-object", "-w", "-t", "commit", "--stdin", data=body.encode()).decode().strip()
    (path / ".git/HEAD").write_text(rev + "\n")
    return rev


def snapshot(paths):
    return {str(f): (tool.signature(f.stat()), hashlib.sha256(f.read_bytes()).digest())
            for path in paths for f in ([path] if path.is_file() else path.rglob("*"))
            if f.is_file()}


class SourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="litellm-source-")
        cls.addClassCleanup(temp.cleanup)
        cls.base = Path(temp.name)
        for old in (FIRST, tool.BASE):
            fixture(cls.base / old, old)
        # A PR checkout can be a merge commit. Build this bounded transition on
        # the explicit baseline even when future releases change other files.
        product = cls.base / "product"
        shutil.copytree(cls.base / tool.BASE, product)
        for name in tool.CHANGES:
            shutil.copy2(ROOT / name, product / name)
        cls.approved = snapshot_commit(product, tool.CHANGES)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=self.base, prefix="synthetic-home-")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))
        passwd = SimpleNamespace(getpwuid=lambda uid: SimpleNamespace(pw_dir=str(self.home)))
        self.enterContext(patch.object(tool, "pwd", passwd))
        self.service = FAKE_IDLE
        self.calls = []
        original_run = tool.run

        def only_offline(argv, env=tool.CLEAN):
            if argv[0] == "/usr/bin/systemctl":
                self.assertEqual(argv[1:], ["--user", "show", "litellm-settings-apply.service",
                                            "--property=LoadState", "--property=ActiveState"])
                return self.service
            if argv[0] == "/usr/bin/python3":
                self.assertEqual(argv[-2], "doc")
                self.assertIn(argv[-1], tool.DOCS)
                self.assertEqual(env["HOME"], "/nonexistent")
                self.calls.append((Path(argv[-3]).parents[1], argv[-1]))
            else:
                self.assertEqual(argv[0], "/usr/bin/git")
            return original_run(argv, env)
        self.enterContext(patch.object(tool, "run", only_offline))
        self.old = self.home / "old checkout"
        self.new = self.home / "new checkout"
        self.source = FIRST
        shutil.copytree(self.base / self.source, self.old)
        shutil.copytree(self.base / "product", self.new)
        self.enterContext(patch.object(tool, "__file__", str(self.new / COMMAND)))
        self.ptr = self.home / ".config/litellm/package-dir"
        self.state = self.home / ".local/state/litellm"
        self.ql = self.state.parent / "woow-quadlet/litellm"
        self.records = self.state / "cockpit-source"
        for path in (self.ptr.parent, self.ql, self.state):
            path.mkdir(mode=0o700, parents=True)
        self.raw = (str(self.old) + "\n").encode()
        self.ptr.write_bytes(self.raw)
        self.ptr.chmod(0o640)
        self.env = self.ptr.parent / "litellm.env"
        self.env.write_text("SYNTHETIC=marker\n")
        self.manifest = self.ql / "manifest"
        self.manifest.write_text("synthetic installed unit manifest\n")
        self.protected = [self.env, self.manifest, self.old, self.new]
        for rel in (".config/systemd/user/litellm-backup.timer", ".config/systemd/user/litellm-backup.service",
                    ".config/containers/systemd/litellm.container", ".config/litellm/config.yaml", "data/marker"):
            sentinel = self.home / rel
            sentinel.parent.mkdir(exist_ok=True, parents=True)
            if rel.endswith(".service"):
                sentinel.write_text(f"[Service]\nExecStart={self.old}/scripts/backup.sh --daily\n")
            else:
                sentinel.write_text("synthetic")
            self.protected.append(sentinel)

    def cli(self, *args, ok=True):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main(list(args))
        self.assertEqual(code, 0 if ok else 1, err.getvalue() or out.getvalue())
        if ok:
            return json.loads(out.getvalue())
        self.assertEqual(out.getvalue(), "")
        return err.getvalue()

    def apply(self):
        result = self.cli("--target-commit", self.approved, "--apply")
        self.assertEqual(result["action"], "apply")
        return result["receipt"]

    def refuse(self, target=None):
        before = tool.pointer(self.ptr) if self.ptr.is_file() and not self.ptr.is_symlink() else None
        self.cli("--target-commit", target or self.approved, "--apply", ok=False)
        if before:
            self.assertEqual(tool.pointer(self.ptr), before)

    def round_trip(self):
        protected = snapshot(self.protected)
        baseline = snapshot([self.home])
        check = self.cli("--target-commit", self.approved)
        self.assertEqual(check["action"], "check")
        self.assertEqual(check["commits"], [self.source, self.approved])
        self.assertEqual(snapshot([self.home]), baseline)
        self.assertFalse(self.records.exists())
        self.calls.clear()
        rid = self.apply()
        record = self.records / (rid + ".json")
        self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.records.stat().st_mode), 0o700)
        tx = json.loads(record.read_bytes())
        self.assertEqual(tx["raw"].encode(), self.raw)
        self.assertEqual(tx["new"], str(self.new))
        self.assertEqual(tx["commits"], [self.source, self.approved])
        self.assertEqual(tx["trees"], [tool.digest(git(root, "ls-tree", "-rz", "HEAD"))
                                       for root in (self.old, self.new)])
        self.assertEqual(self.ptr.read_text(), str(self.new) + "\n")
        self.assertEqual(stat.S_IMODE(self.ptr.stat().st_mode), 0o640)
        self.assertEqual(self.calls[-2:], [(self.new, "guide"), (self.new, "changelog")])
        self.assertEqual(snapshot(self.protected), protected)
        self.assertFalse((self.ql / "lock.d").exists())
        self.assertFalse((self.state / "settings.lock").exists())
        self.assertEqual(self.cli("--rollback", rid)["action"], "rollback")
        self.assertEqual(self.ptr.read_bytes(), self.raw)
        self.assertEqual(stat.S_IMODE(self.ptr.stat().st_mode), 0o640)
        self.assertEqual(self.calls[-2:], [(self.old, "guide"), (self.old, "changelog")])
        self.assertEqual(json.loads(record.read_bytes())["phase"], "rolled_back")
        self.assertEqual(snapshot(self.protected), protected)
        self.cli("--rollback", rid, ok=False)
        self.assertFalse(list(self.ptr.parent.glob(".package-dir.*")))

    def test_from_3afb501(self):
        self.round_trip()

    def test_from_22d2846(self):
        self.source = tool.BASE
        self.old.rename(self.home / "unused fixture")
        shutil.copytree(self.base / self.source, self.old)
        self.round_trip()

    def period_update(self):
        """Exercise the package-only transition from the release installed on 2026-12-14."""
        self.source = "12782f8a65fb59482cd08bba0f7f6e8a6da85b8a"
        self.old.rename(self.home / "unused source")
        self.new.rename(self.home / "unused target")
        fixture(self.old, self.source)
        fixture(self.new, self.source)
        names = ("README.md", "README_zh-TW.md", "CHANGELOG.md", "config/settings.json",
                 "scripts/cockpit-source.py", "tests/cockpit-source.py")
        # This operation is restricted to the old label-only release. Include its
        # actual files, never the current PR (which can legitimately change defaults).
        released = self.home / "period-release"
        fixture(released, "12de2a3622daae78a39f78872a89df9efed9e3ab")
        for name in names:
            shutil.copy2(released / name, self.new / name)
        self.approved = snapshot_commit(self.new, names)

    def test_period_label_round_trip(self):
        self.period_update()
        self.round_trip()

    def test_period_refuses_the_new_installation_profile(self):
        self.period_update()
        name = "config/settings.json"
        shutil.copy2(ROOT / name, self.new / name)
        self.refuse(snapshot_commit(self.new, [name]))
        self.assertFalse(self.records.exists())

    def test_period_refuses_a_different_default_or_option(self):
        self.period_update()
        name = "config/settings.json"
        target = self.new / name
        original = target.read_text()
        for old, other in [('"90d"', '"91d"'), ('"7d"', '"8d"')]:
            with self.subTest(value=old):
                updated = original.replace(old, other)
                self.assertNotEqual(updated, original)
                target.write_text(updated)
                self.refuse(snapshot_commit(self.new, [name]))
                self.assertFalse(self.records.exists())

    def test_period_refuses_unrelated_source_change(self):
        self.period_update()
        name = "scripts/backup.sh"
        with (self.new / name).open("a") as stream:
            stream.write("\n# unrelated change\n")
        self.refuse(snapshot_commit(self.new, [name]))

    def test_legacy_transition_still_refuses_settings_file_edits(self):
        name = "config/settings.json"
        shutil.copy2(ROOT / name, self.new / name)
        self.refuse(snapshot_commit(self.new, [name]))

    def test_period_failed_readback_restores_exact_value(self):
        self.period_update()
        self.failed_readback_restores_exact_value()

    def duration_update(self):
        """Only the five delivery files vary from the published profile, even on a future CI merge."""
        self.source = DURATION_SOURCE
        self.old.rename(self.home / "unused source")
        self.new.rename(self.home / "unused target")
        fixture(self.old, self.source)
        fixture(self.new, DURATION_BASE)
        names = ("README.md", "README_zh-TW.md", "CHANGELOG.md", COMMAND, "tests/cockpit-source.py")
        for name in names:
            shutil.copy2(ROOT / name, self.new / name)
        self.approved = snapshot_commit(self.new, names, parent=DURATION_BASE)

    def test_duration_round_trip_preserves_custom_values(self):
        self.duration_update()
        self.env.write_text("LITELLM_UI_SESSION_DURATION=7h\nLITELLM_SPEND_LOGS_RETENTION=180d\n"
                            "LITELLM_LOG=ERROR\nLITELLM_API_DOCS=true\n")
        self.round_trip()

    def test_duration_round_trip_missing_keys_are_not_added(self):
        self.duration_update()
        self.round_trip()

    def test_duration_all_hours_and_incompatible_menus(self):
        self.duration_update()
        for hour in range(1, 25):
            with self.subTest(hour=hour):
                self.env.write_text(f"LITELLM_UI_SESSION_DURATION={hour}h\n")
                self.assertEqual(self.cli("--target-commit", self.approved)["action"], "check")
        for key, bad in (("LITELLM_UI_SESSION_DURATION", "25h"), ("LITELLM_UI_SESSION_DURATION", "04h"),
                         ("LITELLM_UI_SESSION_DURATION", ""), ("LITELLM_LOG", "TEST_ONLY_MARKER"),
                         ("LITELLM_SPEND_LOGS_RETENTION", "48h")):
            with self.subTest(key=key, value=bad):
                self.env.write_text(f"{key}={bad}\n")
                before = snapshot(self.protected)
                error = self.cli("--target-commit", self.approved, ok=False)
                self.assertIn(key, error)
                self.assertNotIn("TEST_ONLY_MARKER", error)
                self.refuse()
                self.assertFalse(self.records.exists())
                self.assertEqual(snapshot(self.protected), before)

    def test_duration_refuses_wrong_pair_and_unchanged_release(self):
        self.duration_update()
        # Installing this exact release from the 14th remains a valid historical pair.
        self.assertEqual(tool.checkout(self.home, self.old, DURATION_SOURCE, tool.PERIOD_BASE)[0],
                         DURATION_SOURCE)
        for rev in (FIRST, tool.BASE, tool.PERIOD_BASE, DURATION_BASE):
            with self.subTest(rev=rev):
                self.ptr.write_text(str(self.home / rev) + "\n")
                fixture(self.home / rev, rev)
                self.refuse()
        self.ptr.write_bytes(self.raw)
        self.refuse(DURATION_BASE)
        self.refuse(snapshot_commit(self.new, [], parent=DURATION_SOURCE))
        self.assertEqual(snapshot_commit(self.new, [], parent=DURATION_BASE), self.approved)
        with patch.object(tool, "__file__", str(self.home / DURATION_BASE / COMMAND)):
            self.refuse(DURATION_BASE)
        snapshot_commit(self.old, [], parent=DURATION_SOURCE)
        self.refuse()
        self.assertFalse(self.records.exists())

    def test_duration_refuses_any_other_product_change(self):
        self.duration_update()
        for name in ("config/litellm.env.example", "config/settings.json", "scripts/settings.py",
                     "scripts/backup.sh", "scripts/install.sh", "quadlet/litellm.container"):
            with self.subTest(path=name):
                target = self.new / name
                data = target.read_bytes()
                target.write_bytes(data + b"\n")
                self.refuse(snapshot_commit(self.new, [name], parent=DURATION_BASE))
                target.write_bytes(data)
                self.assertEqual(snapshot_commit(self.new, [name], parent=DURATION_BASE), self.approved)
        name = "README.md"
        (self.new / name).write_bytes(git(ROOT, "show", DURATION_BASE + ":" + name))
        self.refuse(snapshot_commit(self.new, [name], parent=DURATION_BASE))
        self.assertFalse(self.records.exists())

    def test_duration_rechecks_env_without_overwriting_changes(self):
        self.duration_update()
        with self.after_prepare(lambda: self.env.write_text("LITELLM_UI_SESSION_DURATION=25h\n")):
            self.refuse()
        self.assertEqual(self.env.read_text(), "LITELLM_UI_SESSION_DURATION=25h\n")
        record, = self.records.glob("*.json")
        self.assertEqual(json.loads(record.read_bytes())["phase"], "aborted")

    def test_duration_rollback_keeps_later_env_and_does_not_record_values(self):
        self.duration_update()
        self.env.write_text("OTHER=TEST_ONLY_MARKER\nLITELLM_UI_SESSION_DURATION=7h\n")
        rid = self.apply()
        # A later, CLI-supported retention period outside the menu must not block recovery.
        self.env.write_text("LITELLM_SPEND_LOGS_RETENTION=48h\n")
        changed = snapshot(self.protected)
        self.assertEqual(self.cli("--rollback", rid)["action"], "rollback")
        self.assertEqual(snapshot(self.protected), changed)
        self.assertEqual(self.ptr.read_bytes(), self.raw)
        receipt = (self.records / (rid + ".json")).read_text()
        self.assertNotIn("TEST_ONLY_MARKER", receipt)
        self.assertNotIn("LITELLM_UI_SESSION_DURATION", receipt)
        self.cli("--rollback", rid, ok=False)

    def test_duration_failed_readback_restores_exact_value(self):
        self.duration_update()
        self.failed_readback_restores_exact_value()

    def test_owner_and_overrides(self):
        for key in ["HOME", "QL_STATE_ROOT", "QL_LOCK_HELD", "QL_DRY_RUN"]:
            with self.subTest(key=key), patch.dict(os.environ, {key: "/nonexistent"}):
                self.refuse()

    def test_requires_approved_full_sha(self):
        for sha in (self.approved[:12], tool.BASE, "a" * 40, "HEAD"):
            self.refuse(sha)

    def bad_args(self, *args):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            tool.main(list(args))
        self.assertEqual(exc.exception.code, 2)

    def test_no_implicit_apply_or_foreign_checkout_flag(self):
        self.bad_args("--apply")
        self.bad_args("--rollback", "a" * 32, "--apply")
        self.bad_args("--target-commit", self.approved, "--rollback", "a" * 32)
        self.bad_args("--target-commit", self.approved, str(self.old))
        self.assertEqual(self.ptr.read_bytes(), self.raw)

    def test_same_directory(self):
        self.ptr.write_text(str(self.new) + "\n")
        self.refuse()

    def test_unapproved_installed_commit(self):
        snapshot_commit(self.old, ["CHANGELOG.md"])
        self.refuse()

    def test_foreign_change_even_with_supplied_sha(self):
        (self.new / "scripts/backup.sh").write_text("changed backup")
        self.refuse(snapshot_commit(self.new, ["scripts/backup.sh"]))

    def test_incomplete_update(self):
        shutil.copy2(self.base / tool.BASE / "README.md", self.new / "README.md")
        self.refuse(snapshot_commit(self.new, ["README.md"]))

    def test_wrong_command_location(self):
        with patch.object(tool, "__file__", str(self.old / COMMAND)):
            self.refuse()

    def test_rollback_not_from_another_copy(self):
        rid = self.apply()
        copy = self.home / "another checkout"
        shutil.copytree(self.new, copy)
        with patch.object(tool, "__file__", str(copy / COMMAND)):
            self.cli("--rollback", rid, ok=False)
        self.assertEqual(self.ptr.read_text(), str(self.new) + "\n")
        self.cli("--rollback", rid)

    def test_missing_or_nonregular_pointer(self):
        self.ptr.unlink()
        self.refuse()
        self.ptr.mkdir()
        self.refuse()
        self.ptr.rmdir()
        self.ptr.symlink_to(self.env)
        self.refuse()
        self.ptr.unlink()
        os.link(self.env, self.ptr)
        self.cli("--target-commit", self.approved, "--apply", ok=False)

    def test_checkout_links(self):
        link = self.home / "linked"
        link.symlink_to(self.new, target_is_directory=True)
        with patch.object(tool, "__file__", str(link / COMMAND)):
            self.refuse()
        page = self.new / "README_zh-TW.md"
        page.unlink()
        page.symlink_to(self.old / page.name)
        self.refuse()

    def test_old_and_new_drift(self):
        for tree in [self.old, self.new]:
            with self.subTest(tree=tree.name):
                page = tree / "README_zh-TW.md"
                original = page.read_bytes()
                page.write_bytes(original + b"drift")
                self.refuse()
                page.write_bytes(original)
                page.chmod(0o755)
                self.refuse()
                page.chmod(0o600)
                extra = tree / "ignored.pyc"
                extra.touch()
                self.refuse()
                extra.unlink()

    def test_index_only_drift(self):
        git(self.new, "update-index", "--force-remove", "--", "README_zh-TW.md")
        self.refuse()

    def test_ql_lock(self):
        lock = self.ql / "lock.d"
        lock.mkdir()
        (lock / "owner").write_text("foreign\n")
        self.refuse()
        self.assertEqual((lock / "owner").read_text(), "foreign\n")

    def test_settings_lock(self):
        lock = self.state / "settings.lock"
        with lock.open("w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.refuse()
        self.apply()
        self.assertTrue(lock.exists())

    def test_pending_and_unresolved(self):
        for p, data in [(self.ql / "pending-restart", b"something.service\n"),
                        (self.state / "settings-request.json", b"{}")]:
            p.write_bytes(data)
            self.refuse()
            p.unlink()
        for state in ["running", "queued", "failed", "interrupted", "unknown"]:
            (self.state / "settings-apply.json").write_text(json.dumps({"state": state}))
            self.refuse()
        (self.state / "settings-apply.json").write_text('{"state":"succeeded"}')
        self.service = b"LoadState=loaded\nActiveState=activating\n"
        self.refuse()
        self.service = b""
        self.refuse()

    def test_manual_refuses_stale_receipt(self):
        rid = self.apply()
        self.cli("--rollback", "../invalid", ok=False)
        self.ptr.write_text(str(self.new) + "\n")
        self.cli("--rollback", rid, ok=False)
        self.assertEqual(self.ptr.read_text(), str(self.new) + "\n")

    def test_manual_refuses_altered_old_or_manifest(self):
        rid = self.apply()
        extra = self.old / "extra"
        extra.touch()
        self.cli("--rollback", rid, ok=False)
        extra.unlink()
        self.manifest.write_text("another install")
        self.cli("--rollback", rid, ok=False)
        self.assertEqual(self.ptr.read_text(), str(self.new) + "\n")

    def test_manual_refuses_in_flight_apply(self):
        rid = self.apply()
        self.service = b"LoadState=loaded\nActiveState=active\n"
        self.cli("--rollback", rid, ok=False)
        self.assertEqual(self.ptr.read_text(), str(self.new) + "\n")

    def test_failed_readback_restores_exact_value(self):
        self.failed_readback_restores_exact_value()

    def failed_readback_restores_exact_value(self):
        real = tool.documents
        def fail_new(package, expected):
            if package == self.new and tool.pointer(self.ptr)[0] == self.new:
                raise tool.Refusal("forced readback failure")
            return real(package, expected)
        with patch.object(tool, "documents", fail_new):
            self.cli("--target-commit", self.approved, "--apply", ok=False)
        record, = self.records.glob("*.json")
        self.assertEqual(json.loads(record.read_bytes())["phase"], "auto_restored")
        self.assertEqual(self.ptr.read_bytes(), self.raw)
        self.assertEqual(stat.S_IMODE(self.ptr.stat().st_mode), 0o640)

    @contextlib.contextmanager
    def after_prepare(self, change):
        real = tool.record
        def recorded(path, tx, phase):
            result = real(path, tx, phase)
            if phase == "prepared":
                change()
            return result
        with patch.object(tool, "record", recorded):
            yield

    def test_settings_lock_replaced(self):
        lock = self.state / "settings.lock"
        def swap():
            lock.rename(lock.with_name("previous"))
            lock.write_text("foreign")
        with self.after_prepare(swap):
            self.refuse()
        self.assertEqual(lock.read_text(), "foreign")

    def test_ql_owner_overwritten(self):
        owner = self.ql / "lock.d/owner"
        with self.after_prepare(lambda: owner.write_text("foreign")):
            self.refuse()
        self.assertEqual(owner.read_text(), "foreign")

    def test_ql_directory_replaced(self):
        lock = self.ql / "lock.d"
        def swap():
            lock.rename(self.ql / "prior-lock")
            lock.mkdir()
            (lock / "owner").write_text("foreign")
        with self.after_prepare(swap):
            self.refuse()
        self.assertEqual((lock / "owner").read_text(), "foreign")

    def test_old_checkout_drift_after_preparation(self):
        with self.after_prepare(lambda: (self.old / "README_zh-TW.md").write_text("changed")):
            self.refuse()

    def test_new_checkout_drift_after_preparation(self):
        with self.after_prepare(lambda: (self.new / "README_zh-TW.md").write_text("changed")):
            self.refuse()

    def test_pending_appears_after_preparation(self):
        with self.after_prepare(lambda: (self.ql / "pending-restart").write_text("synthetic")):
            self.refuse()

    def test_modified_receipt(self):
        rid = self.apply()
        receipt = self.records / (rid + ".json")
        tx = json.loads(receipt.read_text())
        tx["raw"] = "/other\n"
        receipt.write_text(json.dumps(tx))
        self.cli("--rollback", rid, ok=False)
        self.assertEqual(self.ptr.read_text(), str(self.new) + "\n")

    def test_preserve_external_replacement(self):
        real = tool.documents
        def change(package, expected):
            if package == self.new and tool.pointer(self.ptr)[0] == self.new:
                self.ptr.write_text("/another-checkout\n")
                raise tool.Refusal("concurrent replacement")
            return real(package, expected)
        with patch.object(tool, "documents", change):
            self.cli("--target-commit", self.approved, "--apply", ok=False)
        record, = self.records.glob("*.json")
        self.assertEqual(json.loads(record.read_bytes())["phase"], "needs_review")
        self.assertEqual(self.ptr.read_text(), "/another-checkout\n")

    def expect_review(self, change):
        real = tool.documents
        def interrupted(package, expected):
            if package == self.new and tool.pointer(self.ptr)[0] == self.new:
                change()
                raise tool.Refusal("post-publication conflict")
            real(package, expected)
        with patch.object(tool, "documents", interrupted):
            self.cli("--target-commit", self.approved, "--apply", ok=False)
        receipt, = self.records.glob("*.json")
        self.assertEqual(json.loads(receipt.read_bytes())["phase"], "needs_review")
        self.assertEqual(self.ptr.read_text(), str(self.new) + "\n")

    def test_keep_rewritten_pointer_to_same_path(self):
        self.expect_review(lambda: self.ptr.write_text(str(self.new) + "\n"))

    def test_keep_evidence_on_concurrent_pending(self):
        self.expect_review(lambda: (self.ql / "pending-restart").write_text("marker"))

    def test_keep_evidence_on_manifest_drift(self):
        self.expect_review(lambda: self.manifest.write_text("another installation"))

    def test_both_native_locks_held(self):
        def observe():
            owner = (self.ql / "lock.d/owner").read_text().splitlines()[0].split("|")
            self.assertEqual(owner[1], str(os.getpid()))
            self.assertEqual(owner[2], Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19])
            with (self.state / "settings.lock").open("rb") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.after_prepare(observe):
            self.apply()

    def test_rename_failure(self):
        real = os.replace
        def fail_promotion(src, dest):
            if dest == self.ptr:
                raise OSError("forced failure")
            real(src, dest)
        with patch.object(tool.os, "replace", fail_promotion):
            self.refuse()
        self.assertFalse(list(self.ptr.parent.glob(".package-dir.*")))
        record, = self.records.glob("*.json")
        self.assertEqual(json.loads(record.read_bytes())["phase"], "aborted")


if __name__ == "__main__":
    os.umask(0o077)
    unittest.main(verbosity=2)
