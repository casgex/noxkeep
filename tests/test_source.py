"""Tests for noxkeep.source: the real rclone, a folder as the cloud."""

import ctypes
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

from noxkeep import accounts
from noxkeep.control import Control
from noxkeep.errors import AccessEndedError, CancelledError, RemoteError
from noxkeep.keys import KdfParams
from noxkeep.source import CloudFile, CloudSource, _mtime_ns, can_import
from noxkeep.vault import _SPARE_BYTES, create_vault, open_vault

# What OneDrive says about its Personal Vault.
_LOCKED = "invalidRequest: invalidResourceId: ObjectHandle is Invalid"
_IN_OPEN = 0x20


class CanImportTests(unittest.TestCase):
    """Only the text of a target is looked at."""

    def test_accounts(self):
        for target in (
            "mine:", "mine:a/b", "C:x", "a b.c+d@e-f:x", "ü:", "x:a..b"
        ):
            self.assertTrue(can_import(target), target)

    def test_others(self):
        for target in (
            "", "mine", "/local/path", "/a:b", "./mine:x", "a/b:c", ":x",
            ":s3,env_auth=true:bucket", "name,option=x:path", "-a:x",
            " a:x", "a :x", "mine:a\x00", "a\n:x",
            "mine:..", "mine:a/../b", "mine:a\nb", "mine:a\x7f",
            "mine:a\x85b",
        ):
            self.assertFalse(can_import(target), repr(target))
            with self.assertRaises(ValueError):
                CloudSource(target)


class TimeTests(unittest.TestCase):
    """Times as rclone writes them, and others."""

    def test_times(self):
        for text, expected in (
            ("1970-01-01T00:00:01.5Z", 1_500_000_000),
            ("1970-01-01T01:00:01.000000001+01:00", 1_000_000_001),
            ("9999-12-31T23:59:59Z", 253_402_300_799 * 10**9),
            ("1969-12-31T23:59:59.9Z", 0),
            ("0001-01-01T00:00:00+23:59", 0),
            ("9999-12-31T24:00:00Z", 0),
            ("2020-01-01T00:00:00.\u00b2Z", 0),
            ("2020-01-01T00:00:00.\u0661Z", 0),
            ("10000-01-01T00:00:00Z", 0),
            ("\ud800", 0), (".", 0), ("", 0), (None, 0), (5, 0),
        ):
            with self.subTest(text=text):
                self.assertEqual(_mtime_ns(text), expected)


@unittest.skipUnless(shutil.which("rclone"), "rclone is not installed")
class SourceCase(unittest.TestCase):
    """A home folder of its own, and a folder as the cloud."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cloud = self.root / "cloud"
        self.work = self.root / "work"
        self.runtime = self.root / "run"
        for folder in (self.cloud, self.work):
            folder.mkdir()
        self.runtime.mkdir(mode=0o700)
        self.settings = self.root / "rclone.conf"
        self.settings.write_text(
            f"[mine]\ntype = alias\nremote = {self.cloud}\n"
        )
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith(("RCLONE_", "XDG_"))
            and not key.upper().endswith("_PROXY")
        }
        env.update(
            HOME=str(self.root),
            RCLONE_CONFIG=str(self.settings),
            XDG_RUNTIME_DIR=str(self.runtime),
            XDG_CONFIG_HOME=str(self.root / "config"),
            XDG_CACHE_HOME=str(self.root / "cache"),
        )
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        # No socket and no folder for it stays.
        self.assertEqual(list(self.runtime.iterdir()), [])

    def put(self, path, data=b"x"):
        """Put a file into the cloud."""
        file = self.cloud / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
        return file

    def open(self, target="mine:noxkeep", control=None):
        """Return the source for ``target``, ready to be opened."""
        if control is None:
            control = Control()
            control.begin()
        return CloudSource(target).open(control)

    def listed(self, target):
        """Return the paths of the files and folders in a listing."""
        with self.open(target) as source:
            found = source.listing()
        return [file.path for file in found.files], found.folders


class ListingTests(SourceCase):
    """What is listed, and what is not."""

    def test_files_folders_sizes_and_times(self):
        names = ["-dash", "line\nbreak", "\U0001F600.txt", "n" * 255]
        for name in names:
            self.put(name)
        file = self.put("sub/deep/a.txt", b"hello")
        os.utime(file, ns=(1_600_000_000_123456789,) * 2)
        (self.cloud / "empty").mkdir()
        with self.open() as source:
            found = source.listing()
        self.assertEqual(
            [one.path for one in found.files],
            # rclone shows a line break as a picture of one.
            sorted(
                [n.replace("\n", "\u240a") for n in names]
                + ["sub/deep/a.txt"]
            ),
        )
        self.assertEqual(found.folders, ["empty", "sub", "sub/deep"])
        self.assertIn(
            CloudFile("sub/deep/a.txt", 5, 1_600_000_000_123456789),
            found.files,
        )
        self.assertGreater(found.free, 0)

    def test_vault_is_left_out(self):
        cases = [
            ("mine:noxkeep", "noxkeep"),
            ("mine:/noxkeep/", "noxkeep"),
            ("mine:Noxkeep", "noxkeep"),
            ("mine:a//b", "a/b"),
            ("mine:./a/b", "a/b"),
            ("mine:n*[1]{a}?\\b", "n*[1]{a}?\\b"),
            ("mine:{{x}}", "{{x}}"),
            ("mine:Caf\u00e9", "cafe\u0301"),
            ("mine:cafe\u0301", "CAF\u00c9"),
        ]
        for target, folder in cases:
            with self.subTest(target=target):
                self.put(f"{folder}/notes.txt")
                self.put(f"{folder}2/keep")
                self.put("top.cvlt")
                self.put("x/y.CVLT")
                files, folders = self.listed(target)
                self.assertEqual(files, [f"{folder}2/keep"])
                self.assertNotIn(folder, folders)
                self.assertIn(f"{folder}2", folders)
                shutil.rmtree(self.cloud)

    def test_vault_at_the_top(self):
        for path in ("index/a", "Objects/b", "c.cvlt", "my/index/d"):
            self.put(path)
        self.put("e.cvlt.d/f")
        files, folders = self.listed("mine:")
        self.assertEqual(files, ["e.cvlt.d/f", "my/index/d"])
        self.assertEqual(folders, ["e.cvlt.d", "my", "my/index"])

    def test_rclone_does_not_look_into_the_vault(self):
        self.put("noxkeep/objects/a")
        self.put("seen/a")
        libc = ctypes.CDLL(None, use_errno=True)
        watches = []
        for folder in ("noxkeep/objects", "seen"):
            watch = libc.inotify_init1(os.O_NONBLOCK)
            self.addCleanup(os.close, watch)
            self.assertGreaterEqual(
                libc.inotify_add_watch(
                    watch, os.fsencode(self.cloud / folder), _IN_OPEN
                ),
                0,
            )
            watches.append(watch)
        self.listed("mine:noxkeep")
        with self.assertRaises(BlockingIOError):
            os.read(watches[0], 4096)
        self.assertTrue(os.read(watches[1], 4096))

    def test_accounts_that_cannot_be_used(self):
        with self.assertRaisesRegex(RemoteError, "does not know"):
            with self.open("other:"):
                pass
        self.settings.write_text("[mine]\ntype = drive\n")
        with self.assertRaisesRegex(RemoteError, "Google Drive"):
            with self.open():
                pass

    def test_refusals_and_odd_answers(self):
        call = accounts._Rclone.call
        answers = {}

        def pretend(rclone, path, *args):
            if path not in answers:
                return call(rclone, path, *args)
            if isinstance(answers[path], str):
                raise accounts._RefusedError(answers[path])
            return answers[path]

        with patch.object(accounts._Rclone, "call", pretend):
            with self.open() as source:
                answers["operations/about"] = "not\nsupported"
                self.assertIsNone(source.listing().free)
                entry = {"Path": "a", "IsDir": False, "Size": -1}
                answers["operations/list"] = {"list": [entry]}
                self.assertEqual(
                    source.listing().files, [CloudFile("a", -1, 0)]
                )
                answers["operations/list"] = {"list": [{"Path": 1}]}
                with self.assertRaisesRegex(RemoteError, "invalid rclone"):
                    source.listing()
                answers["operations/list"] = (
                    'run "rclone config reconnect mine:" now'
                )
                with self.assertRaises(AccessEndedError) as ended:
                    source.listing()
                self.assertEqual(ended.exception.account, "mine")

    def test_a_folder_that_looks_like_an_ended_access(self):
        call = accounts._Rclone.call
        top = None

        def pretend(rclone, path, params, *args):
            if path == "operations/list":
                if "opt" in params:
                    raise accounts._RefusedError(text)
                if top is not None:
                    raise accounts._RefusedError(top)
            return call(rclone, path, params, *args)

        def error():
            with self.open() as source:
                with self.assertRaises(RemoteError) as caught:
                    source.listing()
            return caught.exception

        advice = 'maybe run "rclone config reconnect {}:"'
        names = ("authError", advice.format("evil"), advice.format("mine"))
        with patch.object(accounts._Rclone, "call", pretend):
            for text in names:
                for top in (None, "no answer", advice.format("evil")):
                    with self.subTest(text=text, top=top):
                        self.assertIs(type(error()), RemoteError)
            for top, account in (
                ("401, authError", None), (advice.format("mine"), "mine")
            ):
                with self.subTest(top=top):
                    ended = error()
                    self.assertIsInstance(ended, AccessEndedError)
                    self.assertEqual(ended.account, account)

    def locked(self, *closed, error=_LOCKED):
        """Pretend that the cloud does not open the folders ``closed``."""
        call = accounts._Rclone.call
        asked = []

        def pretend(rclone, path, params, *args):
            if path == "operations/list":
                folder = params["remote"]
                deep = params.get("opt", {}).get("recurse", False)
                asked.append((folder, deep))
                rules = params.get("_filter", {}).get("ExcludeRule", ())
                if folder in closed or deep and any(
                    f"/{one}/**" not in rules
                    and (not folder or one.startswith(f"{folder}/"))
                    for one in closed
                ):
                    raise accounts._RefusedError(
                        f"error in ListJSON: couldn't list files: {error}"
                    )
            return call(rclone, path, params, *args)

        patcher = patch.object(accounts._Rclone, "call", pretend)
        patcher.start()
        self.addCleanup(patcher.stop)
        return asked

    def test_locked_folders_are_left_out_and_named(self):
        for path in (
            "a.txt", "b/c/d.txt", "b/open/e.txt", "b/top.cvlt",
            "b/vault/objects/x", "z/f.txt",
        ):
            self.put(path)
        for folder in ("Tresor", "b/shut", "empty"):
            (self.cloud / folder).mkdir()
        asked = self.locked("Tresor", "b/shut")
        with self.open("mine:b/vault") as source:
            found = source.listing()
        self.assertEqual(
            [one.path for one in found.files],
            ["a.txt", "b/c/d.txt", "b/open/e.txt", "z/f.txt"],
        )
        self.assertEqual(
            found.folders, ["b", "b/c", "b/open", "empty", "z"]
        )
        self.assertEqual(found.unreadable, ["Tresor", "b/shut"])
        self.assertGreater(found.free, 0)
        # Each folder is asked for once more at most, and none forever.
        self.assertLessEqual(max(map(asked.count, asked)), 2)

    def test_a_locked_folder_at_the_top_costs_no_second_list(self):
        for path in ("a/b/x", "c/y", "[odd]*/z"):
            self.put(path)
        for name in ("Tresor", "{shut}"):
            (self.cloud / name).mkdir()
        asked = self.locked("Tresor")
        with self.open() as source:
            found = source.listing()
        self.assertEqual(
            [one.path for one in found.files], ["[odd]*/z", "a/b/x", "c/y"]
        )
        self.assertEqual(
            found.folders, ["[odd]*", "a", "a/b", "c", "{shut}"]
        )
        self.assertEqual(found.unreadable, ["Tresor"])
        self.assertEqual([one for one in asked if one[1]], [("", True)])

    def test_many_folders_are_listed_at_the_same_time(self):
        for number in range(6):
            (self.cloud / str(number)).mkdir()
        together = threading.Barrier(6, timeout=10)
        call = accounts._Rclone.call

        def pretend(rclone, path, params, *args):
            if path == "operations/list" and params["remote"]:
                together.wait()
            return call(rclone, path, params, *args)

        with patch.object(accounts._Rclone, "call", pretend):
            with self.open() as source:
                command = source._rclone._command
                self.assertEqual(len(source.listing().folders), 6)
        self.assertIn("--checkers=32", command)

    def test_a_locked_top_ends_the_listing(self):
        self.locked("")
        with self.open() as source:
            with self.assertRaisesRegex(RemoteError, "invalidResourceId"):
                source.listing()

    def test_other_refusals_end_the_listing(self):
        (self.cloud / "Tresor").mkdir()
        for error, kind in (
            ("generalException", RemoteError),
            ('cannot open "invalidResourceId"', RemoteError),
            ("invalidRequest: invalidResourceId: stale ID", RemoteError),
            ("401, InvalidAuthenticationToken", AccessEndedError),
        ):
            # The top is asked again if it may be an ended access.
            with self.subTest(error=error):
                self.locked("Tresor", "", error=error)
                with self.open() as source:
                    with self.assertRaises(RemoteError) as caught:
                        source.listing()
                self.assertIs(type(caught.exception), kind)

    def test_a_folder_that_is_listed_twice_or_in_itself(self):
        self.put("a/x")
        call = accounts._Rclone.call
        asked = []

        def pretend(rclone, path, params, *args):
            if path != "operations/list":
                return call(rclone, path, params, *args)
            asked.append(params["remote"])
            self.assertLess(len(asked), 10)
            if params["opt"]["recurse"] and params["remote"] != "b":
                raise accounts._RefusedError(_LOCKED)
            entry = {"Path": "a", "IsDir": True, "Size": -1}
            if params["remote"]:
                return {"list": [entry, {"Path": "a/x", "IsDir": False}]}
            return {"list": [entry, entry]}

        with patch.object(accounts._Rclone, "call", pretend):
            with self.open() as source:
                found = source.listing()
        self.assertEqual([one.path for one in found.files], ["a/x"])
        self.assertEqual(found.folders, ["a"])

    def test_cancel_between_two_folders(self):
        for name in "abc":
            self.put(f"{name}/x")
        (self.cloud / "shut").mkdir()
        asked = self.locked("shut")
        control = Control()
        control.begin()
        pretend = accounts._Rclone.call

        def cancelling(rclone, path, params, *args):
            answer = pretend(rclone, path, params, *args)
            if path == "operations/list" and not params["opt"]["recurse"]:
                control.cancel()
            return answer

        with patch.object(accounts._Rclone, "call", cancelling):
            with self.assertRaises(CancelledError):
                with self.open(control=control) as source:
                    source.listing()
        self.assertEqual(asked, [("", False)])

    def test_another_refusal_while_looking_for_the_locked_one(self):
        self.put("a/x")
        call = accounts._Rclone.call

        def pretend(rclone, path, params, *args):
            if path == "operations/list" and params["remote"] == "a":
                raise accounts._RefusedError("generalException")
            if path == "operations/list" and params["opt"]["recurse"]:
                raise accounts._RefusedError(_LOCKED)
            return call(rclone, path, params, *args)

        with patch.object(accounts._Rclone, "call", pretend):
            with self.open() as source:
                with self.assertRaisesRegex(RemoteError, "general"):
                    source.listing()

    def test_another_refusal_of_the_folder_itself(self):
        self.put("a/x")
        call = accounts._Rclone.call

        def pretend(rclone, path, params, *args):
            if path == "operations/list" and params.get("opt"):
                if params["opt"]["recurse"]:
                    raise accounts._RefusedError(_LOCKED)
                if params["remote"] == "a":
                    raise accounts._RefusedError(text)
            return call(rclone, path, params, *args)

        with patch.object(accounts._Rclone, "call", pretend):
            for text in ("generalException", "invalidResourceId: stale"):
                with self.subTest(text=text), self.open() as source:
                    with self.assertRaisesRegex(RemoteError, text):
                        source.listing()

    def test_cancel_while_the_cloud_is_silent(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        port = server.getsockname()[1]
        self.settings.write_text(
            f"[mine]\ntype = http\nurl = http://127.0.0.1:{port}/\n"
        )
        control = Control()
        control.begin()
        timer = threading.Timer(1, control.cancel)
        self.addCleanup(timer.cancel)
        with self.assertRaises(CancelledError):
            with self.open("mine:noxkeep", control) as source:
                timer.start()
                start = time.monotonic()
                proc = source._rclone._proc
                source.listing()
        self.assertLess(time.monotonic() - start, 3)
        self.assertIsNotNone(proc.returncode)


class FetchTests(SourceCase):
    """Fetching one file."""

    def test_names(self):
        names = [
            "-dash", "line\nbreak", "\U0001F600", "n" * 255, "a{b}*", "d/e"
        ]
        for name in names:
            self.put(name, name.encode())
        with self.open() as source:
            for file in source.listing().files:
                local = self.work / Path(file.path).name
                source.fetch(file, local)
                self.assertEqual(os.listdir(self.work), [local.name])
                self.assertEqual(
                    local.read_bytes(),
                    file.path.replace("\u240a", "\n").encode(),
                )
                local.unlink()
        self.assertEqual(list(self.work.iterdir()), [])

    def test_changed_and_gone(self):
        self.put("a", b"longer than before")
        with self.open() as source:
            source.fetch(CloudFile("a", 1, 0), self.work / "file-1")
            with self.assertRaisesRegex(RemoteError, "not found"):
                source.fetch(CloudFile("gone", 1, 0), self.work / "file-2")
        self.assertEqual(os.listdir(self.work), ["file-1"])
        self.assertEqual(
            (self.work / "file-1").read_bytes(), b"longer than before"
        )

    def test_names_that_look_like_an_ended_access(self):
        names = (
            "authError.txt", "d/InvalidAuthenticationToken",
            '"rclone config reconnect evil:"',
            # rclone puts some names in quotes itself.
            "d/rclone config reconnect evil:",
        )
        call = accounts._Rclone.call
        text = ""

        def pretend(rclone, path, *args):
            if path == "operations/copyfile":
                raise accounts._RefusedError(text)
            return call(rclone, path, *args)

        with self.open() as source, patch.object(
            accounts._Rclone, "call", pretend
        ):
            for name in names:
                last = name.rpartition("/")[2]
                for text in (f"{name}: denied", f'open "{last}": denied'):
                    with self.subTest(text=text):
                        with self.assertRaises(RemoteError) as caught:
                            source.fetch(
                                CloudFile(name, 1, 0), self.work / "a"
                            )
                        self.assertIs(type(caught.exception), RemoteError)
            text = "401, authError"
            with self.assertRaises(AccessEndedError):
                source.fetch(CloudFile("a", 1, 0), self.work / "a")

    def test_the_disk_gets_full(self):
        def usage(folder):
            self.assertEqual(folder, self.work)
            asked.append(folder)
            low = len(asked) > 3
            return Usage(0, 0, _SPARE_BYTES - low)

        asked = []
        Usage = namedtuple("Usage", "total used free")
        with patch.object(shutil, "disk_usage", usage):
            with self.assertRaisesRegex(RemoteError, "not enough free sp"):
                self.slow_fetch(None)
        self.assertEqual(len(asked), 4)
        self.assertEqual(os.listdir(self.work), ["file-10"])

    def slow_fetch(self, on_bytes, control=None):
        """Fetch a big file slowly, with a long name, beside others."""
        self.put("big", bytes(8_000_000))
        (self.work / "file-10").write_bytes(b"other")
        local = self.work / ("file-1" + "n" * 200)
        with self.open(control=control) as source:
            source._rclone.call("core/bwlimit", {"rate": "4M"})
            proc = source._rclone._proc
            # Run after the source is closed: rclone must have ended.
            self.addCleanup(lambda: self.assertIsNotNone(proc.returncode))
            source.fetch(CloudFile("big", 8_000_000, 0), local, on_bytes)
        return local

    def test_bytes_rise(self):
        seen = []
        local = self.slow_fetch(seen.append)
        self.assertGreaterEqual(len(seen), 2)
        self.assertEqual(seen, sorted(set(seen)))
        self.assertEqual(local.stat().st_size, 8_000_000)

    def test_failing_question_is_ignored(self):
        call = accounts._Rclone.call

        def pretend(rclone, path, *args):
            if path == "core/stats":
                raise RemoteError("no answer")
            return call(rclone, path, *args)

        with patch.object(accounts._Rclone, "call", pretend):
            local = self.slow_fetch(self.fail)
        self.assertEqual(local.stat().st_size, 8_000_000)

    def test_error_from_on_bytes(self):
        def stop(_sent):
            raise KeyError("stop")

        with self.assertRaises(KeyError):
            self.slow_fetch(stop)
        self.assertEqual(os.listdir(self.work), ["file-10"])

    def test_cancel(self):
        control = Control()
        control.begin()
        start = time.monotonic()
        timer = threading.Timer(0.8, control.cancel)
        self.addCleanup(timer.cancel)
        timer.start()
        with self.assertRaises(CancelledError):
            self.slow_fetch(None, control)
        self.assertLess(time.monotonic() - start, 1.8)
        self.assertEqual(os.listdir(self.work), ["file-10"])


_CHILD = """
import sys
from pathlib import Path
from noxkeep.control import Control
from noxkeep.importing import import_all
from noxkeep.source import CloudFile, CloudSource
from noxkeep.vault import open_vault

vault = open_vault(Path(sys.argv[1]), "test-passphrase-123")
control = Control()
with CloudSource("mine:noxkeep").open(control.part(0, 0, 0, 0)) as source:
    source._rclone.call("core/bwlimit", {"rate": "1M"})
    print(source._rclone._proc.pid, flush=True)
    import_all(vault, source, [CloudFile("big", 30000000, 0)], [], control)
"""


class KilledTests(SourceCase):
    """What stays when the program is killed."""

    @unittest.skipUnless(shutil.which("setpriv"), "setpriv is missing")
    def test_rclone_ends_and_the_next_operation_cleans_up(self):
        self.put("big", bytes(30_000_000))
        folder = self.root / "vault"
        create_vault(
            folder, "mine:noxkeep", "test-passphrase-123",
            params=KdfParams(memory_kib=64, iterations=1, lanes=1),
        )
        child = subprocess.Popen(
            [sys.executable, "-s", "-c", _CHILD, str(folder)],
            stdout=subprocess.PIPE, text=True,
            cwd=Path(__file__).parent.parent,
        )
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        pid = int(child.stdout.readline())
        work = folder / "work"
        self.wait(lambda: any(
            path.is_file() and path.stat().st_size
            for path in work.rglob("*")
        ))
        self.assertTrue(self.runs(pid))
        child.send_signal(signal.SIGKILL)
        self.wait(lambda: not self.runs(pid))
        self.assertNotEqual(list(work.iterdir()), [])
        vault = open_vault(folder, "test-passphrase-123")
        self.assertEqual(vault.list_files(), [])
        self.assertEqual(list(work.iterdir()), [])
        # Only the folder of the socket is left, in memory.
        for left in self.runtime.iterdir():
            shutil.rmtree(left)

    def test_without_setpriv(self):
        which = shutil.which
        with patch.object(
            shutil, "which",
            lambda name: None if name == "setpriv" else which(name),
        ):
            with self.open() as source:
                self.assertEqual(source._rclone._proc.args[0], "rclone")
                self.assertEqual(source.listing().files, [])

    def test_without_rclone(self):
        which = shutil.which
        with patch.object(
            shutil, "which",
            lambda name: None if name == "rclone" else which(name),
        ):
            with self.assertRaisesRegex(RemoteError, "not installed"):
                with self.open():
                    pass

    def wait(self, ready):
        """Wait a few seconds until ``ready`` returns true."""
        end = time.monotonic() + 10
        while not ready():
            self.assertLess(time.monotonic(), end)
            time.sleep(0.02)

    @staticmethod
    def runs(pid):
        """Return whether a process runs and is not a dead entry."""
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except (FileNotFoundError, ProcessLookupError):
            return False
        return stat.rpartition(")")[2].split()[0] != "Z"


if __name__ == "__main__":
    unittest.main()
