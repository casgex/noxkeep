"""Tests for one running rclone instead of many commands.

The cloud is an account of the type ``alias`` that is a local folder, with
settings of its own in a temporary folder.
"""

import os
import shutil
import socket
import subprocess
import threading
import time
import unittest
from unittest.mock import patch

import noxkeep._rclone as rclone_module
import noxkeep.remote as remote_module
from noxkeep._rclone import _Rclone, _RefusedError
from noxkeep.control import Control
from noxkeep.errors import (
    AccessEndedError,
    CancelledError,
    RemoteError,
    RemoteNotFoundError,
    TamperedError,
)
from noxkeep.importing import import_all
from noxkeep.remote import Remote
from noxkeep.source import CloudSource
from noxkeep.vault import Vault, create_vault, recover_vault

from tests.test_vault import VaultTestCase


@unittest.skipUnless(shutil.which("rclone"), "rclone is not installed")
class ConnectedCase(VaultTestCase):
    """A folder that rclone knows as an account."""

    def setUp(self):
        super().setUp()
        self.runtime = self.root / "run"
        self.runtime.mkdir(mode=0o700)
        self.work = self.root / "work"
        self.work.mkdir()
        self.settings = self.root / "rclone.conf"
        self.settings.write_text(
            f"[mine]\ntype = alias\nremote = {self.cloud_dir}\n"
        )
        self.environment(HOME=self.root, XDG_RUNTIME_DIR=self.runtime)

    def tearDown(self):
        # No socket stays, and nothing half done.
        self.assertEqual(list(self.runtime.iterdir()), [])
        self.assertEqual(
            [p for p in self.work.iterdir() if p.name.startswith("fetch-")],
            [],
        )
        super().tearDown()

    def environment(self, **values):
        """Set variables until the end of the test."""
        patcher = patch.dict(
            os.environ, {key: str(value) for key, value in values.items()}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def starts(self):
        """Return a list that gets each start of rclone."""
        real = subprocess.Popen
        seen = []

        def popen(command, *args, **options):
            seen.append(command[command.index("rclone") + 1])
            return real(command, *args, **options)

        patcher = patch.object(subprocess, "Popen", popen)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen


class BothWaysTestCase(ConnectedCase):
    """Commands and a running rclone do the same."""

    def outcome(self, action, remote):
        """Return the result or the kind of error."""
        try:
            return action(remote)
        except Exception as exc:
            return type(exc), getattr(exc, "account", None)

    def both(self, action, target="mine:v", prepare=None):
        """Do ``action`` in both ways; return the one result."""
        results = []
        for connected in (False, True):
            shutil.rmtree(self.cloud_dir)
            self.make_tree(self.cloud_dir / "v", {
                "index/b": b"22", "index/a": b"1", "index/sub/c": b"3",
                "objects/ä [x]*": b"4444", "objects/{y}": b"",
            })
            (self.cloud_dir / "empty/index").mkdir(parents=True)
            if prepare:
                prepare()
            remote = Remote(target)
            remote.control = Control()
            remote.control.begin()
            if connected:
                with remote.connected():
                    result = self.outcome(action, remote)
                    self.assertIsNotNone(remote._rclone)
                self.assertIsNone(remote._rclone)
            else:
                result = self.outcome(action, remote)
            for folder in self.cloud_dir.glob("v/index"):
                folder.chmod(0o700)
            files = {
                str(path.relative_to(self.cloud_dir)): path.read_bytes()
                for path in self.cloud_dir.rglob("*") if path.is_file()
            }
            results.append((result, files))
        self.assertEqual(results[0], results[1])
        return results[1]

    def test_names_sizes_and_size(self):
        for name, expected in (("index", ["a", "b"]), ("none", [])):
            self.assertEqual(
                self.both(lambda r: r.names(name))[0], expected
            )
        self.assertEqual(
            self.both(lambda r: r.sizes("objects"))[0],
            {"ä [x]*": 4, "{y}": 0},
        )
        self.assertEqual(self.both(lambda r: r.sizes("none"))[0], {})
        for name, expected in (
            ("index/b", 2), ("index/none", None), ("none/b", None),
            ("index", (RemoteError, None)),
        ):
            with self.subTest(name=name):
                self.assertEqual(
                    self.both(lambda r: r.size(name))[0], expected
                )

    def test_is_empty(self):
        for target, expected in (
            ("mine:v", False), ("mine:empty", True), ("mine:none", True),
            ("mine:", False), ("mine:v/", False),
        ):
            with self.subTest(target=target):
                self.assertIs(
                    self.both(lambda r: r.is_empty(), target)[0], expected
                )

    def test_upload(self):
        local = self.write_file(self.work / "up", b"new")
        for name in ("index/b", "new/deep/x"):
            files = self.both(lambda r: r.upload(local, name))[1]
            self.assertEqual(files[f"v/{name}"], b"new")
        # The same size and time do not count as the same file.
        os.utime(local, (1000, 1000))

        def same():
            self.write_file(self.cloud_dir / "v/x", b"old", 1000 * 10**9)

        files = self.both(lambda r: r.upload(local, "x"), prepare=same)[1]
        self.assertEqual(files["v/x"], b"new")
        result = self.both(lambda r: r.upload(self.work / "none", "x"))[0]
        self.assertIs(result[0], FileNotFoundError)
        if os.geteuid():
            def closed():
                (self.cloud_dir / "v/index").chmod(0o500)

            result = self.both(
                lambda r: r.upload(local, "index/new"), prepare=closed
            )[0]
            self.assertIs(result[0], RemoteError)

    def test_a_setting_that_sends_nothing(self):
        self.environment(RCLONE_DRY_RUN="true")
        local = self.write_file(self.work / "up", b"new")
        result = self.both(lambda r: r.upload(local, "x"))[0]
        self.assertIs(result[0], RemoteError)

    def test_download(self):
        def get(name, most):
            def action(remote):
                target = self.work / "down"
                try:
                    remote.download(name, target, most)
                    self.assert_mode(target, 0o600)
                    return target.read_bytes()
                finally:
                    target.unlink(missing_ok=True)
                    self.assertEqual(os.listdir(self.work), [])
            return self.both(action)[0]

        self.assertEqual(get("objects/ä [x]*", 4), b"4444")
        self.assertEqual(get("objects/{y}", 4), b"")
        self.assertIs(get("objects/ä [x]*", 3)[0], TamperedError)
        for name in ("index/none", "none/none"):
            self.assertIs(get(name, 9)[0], RemoteNotFoundError)

        there = self.write_file(self.work / "there", b"mine")
        result = self.both(lambda r: r.download("index/a", there, 9))[0]
        self.assertIs(result[0], FileExistsError)
        self.assertEqual(there.read_bytes(), b"mine")

    def test_a_big_file_that_is_larger_than_allowed(self):
        with open(self.cloud_dir / "big", "wb") as file:
            file.truncate(3 * 10**9)
        remote = Remote("mine:")
        remote.control = Control()
        with remote.connected():
            most = 0
            real = _Rclone.call

            def call(rclone, path, params, *args):
                nonlocal most
                if path == "operations/copyfile":
                    # No disk is filled because of a size that is claimed.
                    self.assertIn(",no_preallocate:", params["dstFs"])
                try:
                    return real(rclone, path, params, *args)
                finally:
                    for path in self.work.rglob("file"):
                        most = max(most, path.stat().st_blocks * 512)

            with patch.object(_Rclone, "call", call):
                with self.assertRaises(TamperedError):
                    remote.download("big", self.work / "x", 10**6)
        self.assertLessEqual(most, 2 * 10**6)
        self.assertEqual(os.listdir(self.work), [])

    def test_delete(self):
        for name in ("index/a", "index/none", "none/none"):
            with self.subTest(name=name):
                result, files = self.both(lambda r: r.delete(name))
                self.assertIsNone(result)
                self.assertNotIn(f"v/{name}", files)

    def test_delete_many(self):
        # Settings that would stop it.
        self.environment(RCLONE_MAX_DELETE="1")

        def many(folder, names):
            def action(remote):
                deleted = []
                remote.delete_many(
                    folder, names, self.work, lambda: deleted.append(1)
                )
                self.assertEqual(os.listdir(self.work), [])
                return len(deleted)
            return self.both(action)

        self.assertEqual(many("index", [])[0], 0)
        result, files = many("objects", ["{y}", "ä [x]*", "none"])
        self.assertEqual(result, 2)
        self.assertEqual(
            sorted(files), ["v/index/a", "v/index/b", "v/index/sub/c"]
        )
        self.assertEqual(many("index", ["none"])[0], 0)
        self.assertEqual(many("none", ["x"])[0], 0)
        self.assertIs(many("index", ["a\nb"])[0][0], ValueError)


class RunningTestCase(ConnectedCase):
    """What only a running rclone can get wrong."""

    def remote(self, target="mine:"):
        """Return a target with a control that has begun."""
        remote = Remote(target)
        remote.control = Control()
        remote.control.begin()
        return remote

    def test_one_start_also_when_nested(self):
        starts = self.starts()
        remote = self.remote()
        with remote.connected():
            first = remote._rclone
            with remote.connected():
                self.assertIs(remote._rclone, first)
            self.assertIs(remote._rclone, first)
            remote.names("index")
            other = self.remote()
            with other.connected(first):
                other.names("index")
            # It belongs to somebody else and still runs.
            remote.names("index")
        self.assertEqual(starts, ["rcd"])

    def test_a_local_folder_stays_as_it_is(self):
        starts = self.starts()
        remote = self.remote(str(self.cloud_dir))
        with remote.connected():
            remote.names("index")
        self.assertEqual(starts, ["lsf"])

    def test_settings_cannot_open_it_to_others(self):
        self.environment(
            RCLONE_RC_ADDR="127.0.0.1:1", RCLONE_RC_USER="x",
            RCLONE_BWLIMIT="1M",
        )
        remote = self.remote()
        with remote.connected():
            self.assertEqual(remote.names("index"), [])
            limit = remote._rclone.call("core/bwlimit", {})
        self.assertEqual(limit["rate"], "1Mi")

    def test_errors_of_rclone(self):
        ended = 'maybe run "rclone config reconnect mine:"'
        local = self.write_file(self.work / "up", b"x")
        remote = self.remote()
        for text, status, kind in (
            (ended, 500, AccessEndedError),
            ("401, authError", 500, AccessEndedError),
            ("401, InvalidAuthenticationToken", 404, AccessEndedError),
            ("other\n thing", 500, RemoteError),
        ):
            def refuse(*_args):
                raise _RefusedError(text, status)

            for action in (
                lambda: remote.names("index"),
                lambda: remote.sizes("index"),
                lambda: remote.size("a"),
                lambda: remote.delete("a"),
                lambda: remote.is_empty(),
                lambda: remote.delete_many(
                    "index", ["a"], self.work, lambda: None
                ),
                lambda: remote.upload(local, "a"),
                lambda: remote.download("a", self.work / "d", 9),
            ):
                with self.subTest(text=text), remote.connected():
                    with patch.object(_Rclone, "call", refuse):
                        with self.assertRaises(RemoteError) as caught:
                            action()
                    self.assertIs(type(caught.exception), kind)
                    if text == ended:
                        self.assertEqual(caught.exception.account, "mine")
        self.assertEqual(os.listdir(self.work), ["up"])

    def test_sending_is_tried_again(self):
        local = self.write_file(self.work / "up", b"x")
        real = _Rclone.call
        for failures, works in ((2, True), (3, False)):
            tries = []

            def call(rclone, path, *args):
                if path == "operations/copyfile":
                    tries.append(path)
                    if len(tries) <= failures:
                        raise _RefusedError("reset")
                return real(rclone, path, *args)

            remote = self.remote()
            with self.subTest(failures=failures), remote.connected():
                with patch.object(_Rclone, "call", call):
                    if works:
                        remote.upload(local, "a")
                    else:
                        with self.assertRaises(RemoteError):
                            remote.upload(local, "a")
                self.assertEqual(len(tries), 3)

    def test_cancel_a_transfer(self):
        self.environment(RCLONE_BWLIMIT="1M")
        big = self.write_file(self.work / "big", bytes(20_000_000))
        shutil.copy(big, self.cloud_dir / "there")
        for action in (
            lambda r: r.upload(big, "objects/new"),
            lambda r: r.download("there", self.work / "down", 10**9),
        ):
            events = []
            remote = Remote("mine:")
            remote.control = control = Control(events.append)
            control.begin()
            control.plan(1, 20_000_000)
            control.start_file("x", 20_000_000)
            control.step("sending", 20_000_000)
            ended = []

            def cancel():
                ended.append(time.monotonic())
                control.cancel()

            with remote.connected():
                timer = threading.Timer(1.5, cancel)
                timer.start()
                with self.assertRaises(CancelledError):
                    action(remote)
                self.assertLess(time.monotonic() - ended[0], 0.6)
                # Nothing comes afterwards.
                before = os.listdir(self.work), self.cloud_object_names()
                self.assertEqual(before[0], ["big"])
                time.sleep(0.3)
                self.assertEqual(
                    (os.listdir(self.work), self.cloud_object_names()),
                    before,
                )
            done = [event.bytes_done for event in events]
            self.assertEqual(done, sorted(done))
            self.assertGreater(done[-1], 0)
            self.assertLess(done[-1], 20_000_000)
            for path in (self.cloud_dir / "objects").glob("*"):
                path.unlink()

    def test_an_end_waits_until_rclone_has_ended_the_copy(self):
        asked = []

        def call(_rclone, path, params, *_others):
            if path == "operations/copyfile":
                asked.append(params["_group"])
                raise CancelledError("cancelled")
            if path == "job/list":
                asked.append(path)
                return {"runningIds": [7, 8] if len(asked) < 4 else [7]}
            return {"group": asked[0] if params["jobid"] == 8 else "job/7"}

        remote = self.remote()
        local = self.write_file(self.work / "up", b"x")
        with remote.connected(), patch.object(_Rclone, "call", call):
            with self.assertRaises(CancelledError):
                remote.upload(local, "a")
        self.assertEqual(asked[1:], ["job/list"] * 3)

    def test_a_copy_that_may_go_on_ends_rclone(self):
        def refused():
            raise _RefusedError("no")

        for answer in (
            refused, dict, lambda: {"runningIds": 7},
            lambda: {"runningIds": [7]}, lambda: {"runningIds": [8]},
        ):
            def call(_rclone, path, params, *_others):
                if path == "operations/copyfile":
                    self.group = params["_group"]
                    raise CancelledError("cancelled")
                if path == "job/list":
                    return answer()
                return {"group": self.group} if params["jobid"] == 7 else {}

            remote = self.remote()
            self.write_file(self.cloud_dir / "index/a", b"1")
            local = self.write_file(self.work / "up", b"x")
            with self.subTest(answer=answer), remote.connected():
                with (
                    patch.object(_Rclone, "call", call),
                    patch.object(rclone_module, "_END_SECONDS", 0.2),
                    self.assertRaises(CancelledError),
                ):
                    remote.upload(local, "a")
                self.assertFalse(remote._rclone.runs)
                with self.assertRaises(RemoteError):
                    remote.names("index")
                # The clean-up goes on without it.
                remote.control.clean_up()
                remote.delete("index/a")
                self.assertEqual(remote.names("index"), [])

    def test_filters_of_the_user_hide_nothing(self):
        self.write_file(self.cloud_dir / "index/a", b"1")
        self.environment(
            RCLONE_EXCLUDE="a", RCLONE_MAX_SIZE="0", RCLONE_FILTER="- *"
        )
        remote = self.remote()
        with remote.connected():
            self.assertEqual(remote.names("index"), ["a"])
            self.assertEqual(remote.sizes("index"), {"a": 1})

    def test_a_running_rclone_without_needed_settings_is_not_used(self):
        remote = self.remote()
        with remote.connected():
            self.environment(RCLONE_BWLIMIT="1M")
            other = self.remote()
            with other.connected(remote._rclone):
                self.assertIsNot(other._rclone, remote._rclone)

    def test_time_limits_while_deleting(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        self.settings.write_text(
            "[mine]\ntype = http\n"
            f"url = http://127.0.0.1:{server.getsockname()[1]}/\n"
        )
        remote = self.remote()
        with remote.connected():
            for actions in (
                (remote.control.start_deleting,),
                (remote.control.skip_clean_up,),
            ):
                for action in actions:
                    action()
                start = time.monotonic()
                with patch.object(
                    remote_module, "_CLEAN_UP_CALL_SECONDS",
                    100 if remote.control.clean_up_skipped else 0.5,
                ):
                    with self.assertRaisesRegex(RemoteError, "too long"):
                        remote.names("index")
                self.assertLess(time.monotonic() - start, 1.5)

    def test_rclone_dies(self):
        remote = self.remote()
        with remote.connected():
            remote._rclone._proc.kill()
            remote._rclone._proc.wait()
            with self.assertRaises(RemoteError):
                remote.names("index")
            with self.assertRaises(RemoteError):
                remote.upload(self.write_file(self.work / "a", b"a"), "a")


class VaultConnectedTestCase(ConnectedCase):
    """Each operation of a vault with a control starts rclone once."""

    def test_create_and_recover(self):
        starts = self.starts()
        code = create_vault(
            self.vault_dir, "mine:v", "long passphrase", params=self.params,
            control=Control(),
        )
        recover_vault(
            self.root / "again", "mine:v", code, "long passphrase",
            params=self.params, control=Control(),
        )
        self.assertEqual(starts, ["rcd"] * 2)

    def test_operations(self):
        self.create(cloud="mine:v")
        vault = self.open_it()
        self.cloud_dir = self.cloud_dir / "v"
        source = self.make_tree(
            self.root / "sources/s", {"a": b"alpha", "b/c": b"beta"}
        )
        starts = self.starts()
        for action in (
            lambda control: vault.upload(source, control=control),
            lambda control: vault.upload(source, again=True, control=control),
            lambda control: vault.upload_part(source, control=control),
            lambda control: vault.create_folder("new", control=control),
            lambda control: vault.restore(
                self.root / "back", control=control
            ),
            lambda control: vault.delete(
                [e for e in entries if e.path == "s/a"], control=control
            ),
        ):
            entries = vault.list_files(control=Control())
            starts.clear()
            action(Control())
            self.assertEqual(starts, ["rcd"])
            self.assertEqual(vault.warnings, [])
            self.assert_work_empty()
        self.assertEqual((self.root / "back/s/b/c").read_bytes(), b"beta")
        self.assertEqual(
            [entry.path for entry in vault.list_files()], ["s/b/c"]
        )
        self.assertEqual(len(self.cloud_object_names()), 1)
        starts.clear()
        vault.list_files()
        self.assertNotIn("rcd", starts)

    def import_with(self, contents, control=None, hook=None):
        """Import files of the account with the real source."""
        self.make_tree(self.cloud_dir, contents)
        self.create(cloud="mine:v")
        vault = self.open_it()
        control = control or Control()
        source = CloudSource("mine:v")
        opening = control.part(0, 0, 0, 0)
        opening.begin()
        self.started = self.starts()
        with source.open(opening):
            files = source.listing().files
            if hook:
                hook(source)
            return vault, import_all(vault, source, files, [], control)

    def test_an_import_starts_rclone_once(self):
        contents = {f"d/{i}": b"file %d" % i for i in range(20)}
        vault, report = self.import_with(contents)
        self.assertEqual(self.started, ["rcd"])
        self.assertEqual(report.done, sorted(contents))
        vault.restore(self.root / "back")
        for path, data in contents.items():
            self.assertEqual((self.root / "back" / path).read_bytes(), data)

    def test_cancel_an_import(self):
        control = Control()

        def slow(source):
            source.rclone.call("core/bwlimit", {"rate": "4M"})
            threading.Timer(1, control.cancel).start()

        contents = {f"d/{i}": bytes(1_000_000) for i in range(20)}
        start = time.monotonic()
        with self.assertRaises(CancelledError):
            self.import_with(contents, control, slow)
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(self.started, ["rcd"])
        self.assert_work_empty()
        self.cloud_dir = self.cloud_dir / "v"
        self.assertEqual(self.cloud_object_names(), [])
        self.assertEqual(self.open_it().list_files(), [])

    def test_one_file_at_a_time_without_a_running_rclone(self):
        """Several could renew the access to a cloud at the same time."""
        source = self.make_tree(
            self.root / "sources/s", {f"{i}": b"%d" % i for i in range(4)}
        )
        self.create(cloud="mine:v")
        cloud, local = self.open_it(), self.open_it()
        local.remote = Remote(str(self.cloud_dir / "v"))
        real = Vault._upload_file
        lock = threading.Lock()
        active, most = [], []

        def upload(vault, job):
            with lock:
                active.append(job)
                most.append(len(active))
            time.sleep(0.2)
            real(vault, job)
            with lock:
                active.remove(job)

        with patch.object(Vault, "_upload_file", upload):
            for vault, control, expected in (
                (cloud, None, 1), (cloud, Control(), 4), (local, None, 4),
            ):
                most.clear()
                with self.subTest(target=vault.remote.target, most=expected):
                    report = vault.upload(source, again=True, control=control)
                    self.assertEqual(len(report.done), 4)
                    self.assertEqual(max(most), expected)

    def test_cancel_an_upload(self):
        """With one running rclone, and with one for each file."""
        source = self.make_tree(
            self.root / "sources/s",
            {f"{i}": bytes(1_000_000) for i in range(20)},
        )
        self.create(cloud="mine:v")
        connected = self.open_it()
        self.cloud_dir = self.cloud_dir / "v"
        single = self.open_it()
        single.remote = Remote(str(self.cloud_dir))
        self.environment(RCLONE_BWLIMIT="1M")
        for vault, commands in ((connected, 1), (single, 8)):
            before = self.cloud_snapshot()
            control = Control()
            starts = self.starts()
            timer = threading.Timer(1, control.cancel)
            timer.start()
            start = time.monotonic()
            with self.subTest(commands=commands):
                with self.assertRaises(CancelledError):
                    vault.upload(source, control=control)
                self.assertLess(time.monotonic() - start, 6)
                self.assertGreaterEqual(len(starts), commands)
                self.assertEqual(self.cloud_snapshot(), before)
                self.assertEqual(vault.warnings, [])
                self.assert_work_empty()


if __name__ == "__main__":
    unittest.main()
