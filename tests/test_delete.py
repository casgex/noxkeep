"""Tests for deleting files from a vault."""

import fcntl
import json
import os
import shutil
import subprocess
import time
import unittest
from unittest.mock import patch

import cloudvault.remote as remote_module
import cloudvault.vault as vault_module
from cloudvault.control import Control
from cloudvault.errors import (
    AccessEndedError,
    CancelledError,
    RemoteError,
    VaultStateError,
)
from cloudvault.remote import Remote
from cloudvault.vault import open_vault, recover_vault, select

from tests.test_vault import VaultTestCase


def by_path(entries, path):
    return [entry for entry in entries if entry.path == path]


def by_suffix(entries, suffix):
    return [entry for entry in entries if entry.path.endswith(suffix)]


class SelectTestCase(VaultTestCase):
    def setUp(self):
        super().setUp()
        self.vault, self.source = self.make_uploaded_tree()

    def test_select_none_means_all_sorted(self):
        entries = self.vault.list_files()
        self.assertEqual(
            select(entries, None), sorted(entries, key=lambda e: e.path)
        )

    def test_select_single_file_and_folder(self):
        entries = self.vault.list_files()
        self.assertEqual(
            [e.path for e in select(entries, ["tree/docs/a.txt"])],
            ["tree/docs/a.txt"],
        )
        self.assertEqual(
            [e.path for e in select(entries, ["tree/docs"])],
            ["tree/docs/a.txt", "tree/docs/sub/b.txt"],
        )
        self.assertEqual(
            [e.path for e in select(entries, ["tree/docs/"])],
            ["tree/docs/a.txt", "tree/docs/sub/b.txt"],
        )

    def test_select_multiple_paths_sorted(self):
        entries = self.vault.list_files()
        result = select(
            entries, ["tree/top.txt", "tree/docs/a.txt"]
        )
        self.assertEqual(
            [e.path for e in result],
            ["tree/docs/a.txt", "tree/top.txt"],
        )

    def test_select_empty_list_is_value_error(self):
        with self.assertRaises(ValueError):
            select(self.vault.list_files(), [])

    def test_select_unmatched_path_is_value_error(self):
        with self.assertRaises(ValueError):
            select(self.vault.list_files(), ["no/such.txt"])
        # One good and one bad path: still an error.
        with self.assertRaises(ValueError):
            select(self.vault.list_files(), ["tree/top.txt", "nope"])

    def test_select_folder_prefix_does_not_match_sibling(self):
        entries = self.vault.list_files()
        # "tree/doc" is a prefix of "tree/docs" but not a folder of it.
        with self.assertRaises(ValueError):
            select(entries, ["tree/doc"])


class DeleteTestCase(VaultTestCase):
    def test_delete_single_file(self):
        vault, _source = self.make_uploaded_tree()
        entries = vault.list_files()
        target = by_suffix(entries, "/a.txt")[0]
        before_indexes = self.cloud_index_names()
        before_objects = set(self.cloud_object_names())

        report = vault.delete([target])

        self.assertEqual(report.done, [target.path])
        self.assertEqual(report.skipped, [])
        self.assertEqual(report.failed, [])
        self.assertEqual(report.unchanged, [])
        self.assertEqual(
            [e.path for e in vault.list_files()],
            sorted(e.path for e in entries if e is not target),
        )
        self.assertEqual(
            self.cloud_object_names(),
            sorted(before_objects - {target.object_id + ".cvlt"}),
        )
        indexes = self.cloud_index_names()
        # The one before stays, older ones are deleted.
        last = int(before_indexes[-1].partition(".")[0])
        self.assertEqual(
            indexes, [before_indexes[-1], f"{last + 1:012d}.cvlt"]
        )
        self.assert_work_empty()

        # The remaining files restore with the same content.
        destination = self.root / "restored"
        vault.restore(destination)
        self.assertEqual(
            (destination / "tree/top.txt").read_bytes(), b"top"
        )
        self.assertEqual(
            (destination / "tree/docs/sub/b.txt").read_bytes(), b"beta"
        )
        self.assertFalse((destination / "tree/docs/a.txt").exists())
        self.assert_work_empty()

    def test_delete_folder_via_select(self):
        vault, _source = self.make_uploaded_tree()
        entries = select(vault.list_files(), ["tree/docs"])
        report = vault.delete(entries)
        self.assertEqual(
            report.done, ["tree/docs/a.txt", "tree/docs/sub/b.txt"]
        )
        self.assertEqual(report.skipped, [])
        self.assertEqual(report.failed, [])
        self.assertEqual(report.unchanged, [])
        self.assertEqual(
            [e.path for e in vault.list_files()], ["tree/top.txt"]
        )
        self.assert_work_empty()

    def test_delete_all_then_upload_again(self):
        vault, _source = self.make_uploaded_tree()
        expected = ["tree/docs/a.txt", "tree/docs/sub/b.txt",
                    "tree/top.txt"]
        report = vault.delete(vault.list_files())
        self.assertEqual(report.done, expected)
        self.assertEqual(vault.list_files(), [])
        self.assertEqual(self.cloud_object_names(), [])
        self.assert_work_empty()

        source = self.write_source("again.txt", b"again")
        self.assertEqual(vault.upload(source).done, ["again.txt"])
        self.assert_work_empty()

    def test_delete_no_entries_changes_nothing(self):
        vault, _source = self.make_uploaded_tree()
        before = self.cloud_snapshot()
        with self.assertRaises(ValueError):
            vault.delete([])
        self.assertEqual(self.cloud_snapshot(), before)
        self.assert_work_empty()

    def test_delete_entry_no_longer_in_vault(self):
        vault, _source = self.make_uploaded_tree()
        entries = vault.list_files()
        target = by_suffix(entries, "/a.txt")[0]
        vault.delete([target])
        before = self.cloud_snapshot()
        with self.assertRaises(VaultStateError):
            vault.delete([target])
        self.assertEqual(self.cloud_snapshot(), before)
        self.assert_work_empty()

    def test_delete_replaced_entry_changes_nothing(self):
        self.create()
        vault = self.open_it()
        source = self.write_source("file.txt", b"version one")
        vault.upload(source)
        stale = vault.list_files()[0]
        source.write_bytes(b"version two")
        vault.upload(source)
        self.assertNotEqual(
            vault.list_files()[0].object_id, stale.object_id
        )
        before = self.cloud_snapshot()
        with self.assertRaises(VaultStateError):
            vault.delete([stale])
        self.assertEqual(self.cloud_snapshot(), before)
        self.assert_work_empty()

    def test_delete_keeps_file_added_after_list_read(self):
        vault, _source = self.make_uploaded_tree()
        entries = vault.list_files()
        vault.upload(self.write_source("new.txt", b"new"))
        target = by_suffix(entries, "/a.txt")[0]
        report = vault.delete([target])
        self.assertEqual(report.done, [target.path])
        self.assertIn(
            "new.txt", [e.path for e in vault.list_files()]
        )
        self.assert_work_empty()

    def test_deleted_file_can_be_uploaded_again_as_done(self):
        self.create()
        vault = self.open_it()
        source = self.write_source("file.txt", b"data")
        vault.upload(source)
        vault.delete(vault.list_files())
        report = vault.upload(source)
        self.assertEqual(report.done, ["file.txt"])
        self.assertEqual(report.unchanged, [])
        self.assertEqual(report.skipped, [])
        self.assertEqual(report.failed, [])
        self.assert_work_empty()

    def test_delete_does_not_touch_local_files(self):
        vault, source = self.make_uploaded_tree()
        vault.delete(vault.list_files())
        self.assertEqual((source / "docs/a.txt").read_bytes(), b"alpha")
        self.assertEqual((source / "top.txt").read_bytes(), b"top")

    def test_delete_cancelled_before_changes_nothing(self):
        vault, _source = self.make_uploaded_tree()
        before = self.cloud_snapshot()
        control = Control()
        control.cancel()
        with self.assertRaises(CancelledError):
            vault.delete(vault.list_files(), control=control)
        self.assertEqual(self.cloud_snapshot(), before)
        self.assert_work_empty()

    def test_delete_with_lock_taken_is_vault_state_error(self):
        vault, _source = self.make_uploaded_tree()
        lock_path = self.vault_dir / "lock"
        with open(lock_path, "a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                vault2 = self.open_it()
            except VaultStateError:
                pass
            else:
                with self.assertRaises(VaultStateError):
                    vault2.delete(vault.list_files())
        self.assertEqual(len(self.open_it().list_files()), 3)

    def test_delete_seen_by_another_vault_folder(self):
        code = self.create()
        vault = self.open_it()
        vault.upload(self.write_source("first.txt", b"first"))
        vault.upload(self.write_source("second.txt", b"second"))

        second_folder = self.root / "vault2"
        recover_vault(
            second_folder, str(self.cloud_dir), code,
            self.passphrase, params=self.params,
        )
        second = open_vault(second_folder, self.passphrase)
        target = by_path(second.list_files(), "first.txt")[0]
        second.delete([target])

        self.assertEqual(
            [e.path for e in self.open_it().list_files()], ["second.txt"]
        )
        self.assert_work_empty()
        self.assert_work_empty(folder=second_folder)

    def test_delete_odd_character_names_only_these(self):
        self.create()
        vault = self.open_it()
        names = [
            "line\nbreak.txt",
            'quote"x.txt',
            "[x].txt",
            "star*.txt",
            "{a,b}.txt",
            "café ☃.txt",
            " leading.txt",
        ]
        for name in names:
            self.assertEqual(
                vault.upload(
                    self.write_source("seed.txt", b"seed"),
                    stored_as=name,
                ).done,
                [name],
            )
        keep = self.write_source("keep.txt", b"keep")
        vault.upload(keep, stored_as="keep.txt")

        entries = vault.list_files()
        targets = [e for e in entries if e.path in set(names)]
        self.assertEqual(len(targets), len(names))
        report = vault.delete(targets)

        self.assertEqual(report.done, sorted(names))
        self.assertEqual(report.skipped, [])
        self.assertEqual(report.failed, [])
        self.assertEqual(
            [e.path for e in vault.list_files()], ["keep.txt"]
        )
        self.assert_work_empty()


class StoppedDeleteTestCase(VaultTestCase):
    """The vault stays whole wherever deleting stops."""

    def prepare(self):
        """Return a vault with four files, two of them to delete."""
        self.create()
        vault = self.open_it()
        source = self.make_tree(
            self.root / "from" / "docs",
            {"a": b"a", "b": b"b", "s/c": b"c", "s/d": b"d"},
        )
        vault.upload(source)
        return vault, select(vault.list_files(), ["docs/s"])

    def run_stopped(self, vault, chosen, stop_at, after):
        """Delete in a child that dies at one step; return if it did.

        Steps are calls of rclone and changes of files here.
        """
        pid = os.fork()
        if pid == 0:
            steps = 0

            def dying(real):
                def call(*args, **kwargs):
                    nonlocal steps
                    steps += 1
                    if steps == stop_at and not after:
                        os._exit(7)
                    result = real(*args, **kwargs)
                    if steps == stop_at:
                        os._exit(7)
                    return result
                return call

            code = 1
            try:
                subprocess.run = dying(subprocess.run)
                os.replace = dying(os.replace)
                os.unlink = dying(os.unlink)
                vault.delete(chosen)
                code = 0
            finally:
                os._exit(code)
        _pid, status = os.waitpid(pid, 0)
        code = os.waitstatus_to_exitcode(status)
        self.assertIn(code, (0, 7))
        return code == 7

    def check_stops(self, after):
        vault, chosen = self.prepare()
        saved = self.root / "saved"
        shutil.copytree(self.vault_dir, saved / "vault")
        shutil.copytree(self.cloud_dir, saved / "cloud")
        outcomes = []
        for stop_at in range(1, 100):
            for name, place in (
                ("vault", self.vault_dir), ("cloud", self.cloud_dir)
            ):
                shutil.rmtree(place)
                shutil.copytree(saved / name, place)
            stopped = self.run_stopped(vault, chosen, stop_at, after)
            with self.subTest(stop_at=stop_at):
                left = [e.path for e in vault.list_files()]
                self.assertEqual(vault.warnings, [])
                self.assertIn(left, (
                    ["docs/a", "docs/b"],
                    ["docs/a", "docs/b", "docs/s/c", "docs/s/d"],
                ))
                outcomes.append(len(left))
                out = self.root / f"out{stop_at}"
                self.assertEqual(vault.restore(out).done, left)
                if len(left) == 4:
                    vault.delete(chosen)
                self.assertEqual(len(vault.list_files()), 2)
            if not stopped:
                break
        self.assertFalse(stopped)
        # First nothing is gone, then everything; never back and forth.
        self.assertEqual(outcomes, sorted(outcomes, reverse=True))
        self.assertEqual(set(outcomes), {2, 4})

    def test_killed_before_each_step(self):
        self.check_stops(after=False)

    def test_killed_after_each_step(self):
        self.check_stops(after=True)

    def test_index_does_not_arrive(self):
        vault, chosen = self.prepare()
        before = self.cloud_snapshot()
        with patch.object(
            Remote, "upload", side_effect=RemoteError("no answer")
        ), self.assertRaises(RemoteError) as caught:
            vault.delete(chosen)
        self.assertIn("read the list again", caught.exception.__notes__[0])
        self.assertEqual(self.cloud_snapshot(), before)
        self.assertEqual(len(vault.list_files()), 4)

    def test_changed_index_in_the_cloud(self):
        """Another computer uploads after the index was read."""
        vault, chosen = self.prepare()
        objects = self.cloud_object_names()
        real = Remote.names
        calls = []

        def names(remote, folder):
            calls.append(folder)
            if len(calls) == 2:
                newest = max((self.cloud_dir / "index").iterdir())
                number = int(newest.stem) + 1
                shutil.copy(newest, newest.with_name(f"{number:012d}.cvlt"))
            return real(remote, folder)

        with patch.object(Remote, "names", names), self.assertRaises(
            VaultStateError
        ):
            vault.delete(chosen)
        self.assertEqual(self.cloud_object_names(), objects)

    def test_unknown_unreadable_index(self):
        vault, chosen = self.prepare()
        (self.cloud_dir / "index/000000000009.cvlt").write_bytes(b"x")
        before = self.cloud_snapshot()
        with self.assertRaises(VaultStateError):
            vault.delete(chosen)
        self.assertEqual(self.cloud_snapshot(), before)

    def test_clean_up_fails(self):
        for control in (None, Control()):
            with self.subTest(control=control):
                shutil.rmtree(self.root / "from", ignore_errors=True)
                shutil.rmtree(self.vault_dir, ignore_errors=True)
                shutil.rmtree(self.cloud_dir)
                self.cloud_dir.mkdir()
                vault, chosen = self.prepare()
                objects = self.cloud_dir / "objects"
                objects.chmod(0o500)
                try:
                    report = vault.delete(chosen, control=control)
                finally:
                    objects.chmod(0o700)
                self.assertEqual(report.done, ["docs/s/c", "docs/s/d"])
                (warning,) = vault.warnings
                self.assertIn("up to 2 encrypted files", warning)
                self.assertEqual(len(vault.list_files()), 2)
                self.assertEqual(vault.warnings, [])

    def test_clean_up_skipped(self):
        vault, chosen = self.prepare()
        control = Control()
        real = control.start_deleting

        def start():
            real()
            self.assertFalse(control.cancel())
            control.skip_clean_up()

        control.start_deleting = start
        self.assertEqual(len(vault.delete(chosen, control=control).done), 2)
        self.assertIn("skipped", vault.warnings[0])
        self.assertEqual(len(self.cloud_object_names()), 4)
        self.assertEqual(len(vault.list_files()), 2)

    def test_cancel_while_the_list_is_made(self):
        vault, chosen = self.prepare()
        before = self.cloud_snapshot()
        control = Control()
        real = vault_module.write_index

        def write(*args):
            self.assertTrue(control.cancel())
            return real(*args)

        with patch.object(
            vault_module, "write_index", write
        ), self.assertRaises(CancelledError):
            vault.delete(chosen, control=control)
        self.assertEqual(self.cloud_snapshot(), before)
        self.assert_work_empty()

    def test_missing_objects_can_be_deleted(self):
        vault, chosen = self.prepare()
        (self.cloud_dir / f"objects/{chosen[0].object_id}.cvlt").unlink()
        self.assertEqual(len(vault.delete(chosen).done), 2)
        self.assertEqual(vault.warnings, [])
        self.assertEqual(len(self.cloud_object_names()), 2)

    def test_progress(self):
        vault, chosen = self.prepare()
        seen = []
        control = Control()
        control.cleaned = lambda *numbers: seen.append(numbers)
        vault.delete(chosen, control=control)
        # Then the old index.
        self.assertEqual(seen, [(0, 2), (1, 2), (2, 2), (0, 1), (1, 1)])

    def test_record_keeps_the_others(self):
        vault, chosen = self.prepare()
        record = self.vault_dir / "uploaded.json"
        row = [1, 1, 1, 1]
        rows = sorted(
            [e.object_id, *row] for e in vault.list_files()
        )
        document = self.read_json(record)
        document["files"] = rows
        record.write_text(json.dumps(document))
        vault.delete(chosen)
        gone = {e.object_id for e in chosen}
        self.assertEqual(
            self.read_json(record)["files"],
            [r for r in rows if r[0] not in gone],
        )


class DeleteManyTestCase(VaultTestCase):
    """``Remote.delete_many`` with a local folder."""

    def setUp(self):
        super().setUp()
        self.remote = Remote(str(self.cloud_dir))
        self.work = self.root / "wo, rk \"'"
        self.work.mkdir()
        self.objects = self.cloud_dir / "objects"
        self.objects.mkdir()
        for name in "abcd":
            (self.objects / name).write_bytes(b"x")

    def left(self):
        return sorted(p.name for p in self.objects.iterdir())

    def delete(self, names, control=None):
        """Delete ``names``; return how many files were reported."""
        seen = []
        if control is not None:
            control.begin()
            self.remote.control = control
        self.remote.delete_many(
            "objects", names, self.work, lambda: seen.append(1)
        )
        self.assertEqual(list(self.work.iterdir()), [])
        return len(seen)

    def test_only_the_given_names(self):
        for control in (None, Control()):
            for name in "ab":
                (self.objects / name).write_bytes(b"x")
            self.assertEqual(self.delete(["a", "b", "gone"], control), 2)
            self.assertEqual(self.left(), ["c", "d"])

    def test_no_names_delete_nothing(self):
        with patch("subprocess.run") as run:
            self.assertEqual(self.delete([]), 0)
        run.assert_not_called()

    def test_names_are_no_patterns(self):
        for name in ("*", "[ab]", "{a,b}", "# a", "; a", "- a"):
            self.assertEqual(self.delete([name]), 0)
        self.assertEqual(self.left(), ["a", "b", "c", "d"])

    def test_invalid_names(self):
        for name in ("", "a\nb", "a\r"):
            with self.assertRaises(ValueError):
                self.delete(["a", name])
        self.assertEqual(self.left(), ["a", "b", "c", "d"])

    def test_settings_of_the_user(self):
        for name, value in (
            ("RCLONE_VERBOSE", "1"),
            ("RCLONE_QUIET", "true"),
            ("RCLONE_MAX_DELETE", "0"),
            ("RCLONE_LOG_LEVEL", "ERROR"),
            ("RCLONE_LOG_FILE", str(self.root / "log")),
        ):
            for control in (None, Control()):
                with self.subTest(name=name), patch.dict(
                    os.environ, {name: value}
                ):
                    for file in "ab":
                        (self.objects / file).write_bytes(b"x")
                    self.assertEqual(self.delete(["a", "b"], control), 2)
                    self.assertEqual(self.left(), ["c", "d"])

    def test_missing_folder(self):
        shutil.rmtree(self.objects)
        self.assertEqual(self.delete(["a"]), 0)

    def fake(self, body):
        """Put a program named rclone first on the path."""
        folder = self.root / "bin"
        folder.mkdir()
        script = folder / "rclone"
        script.write_text("#!/bin/sh\n" + body)
        script.chmod(0o755)
        path = f"{folder}{os.pathsep}{os.environ['PATH']}"
        patcher = patch.dict(os.environ, {"PATH": path})
        patcher.start()
        self.addCleanup(patcher.stop)

    LINE = 'echo \'{"level":"info","msg":"Deleted","object":"%s"}\' >&2\n'

    def test_time_limit_is_for_silence(self):
        """Many files take long, but each one shows that it goes on."""
        self.fake("".join("sleep 0.3\n" + self.LINE % n for n in "abcd"))
        control = Control()
        control.start_deleting()
        with patch.object(remote_module, "_DELETE_MANY_SECONDS", 0.8):
            self.assertEqual(self.delete(list("abcd"), control), 4)

    def test_silent_program_is_stopped(self):
        self.fake(self.LINE % "a" + "exec sleep 10\n")
        control = Control()
        control.start_deleting()
        started = time.monotonic()
        with patch.object(
            remote_module, "_DELETE_MANY_SECONDS", 0.5
        ), self.assertRaises(RemoteError):
            self.delete(["a", "b"], control)
        self.assertLess(time.monotonic() - started, 5)

    def test_access_ended(self):
        self.fake(
            "echo '{\"level\":\"error\",\"msg\":\"try \\\"rclone config "
            "reconnect gdrive:\\\"\"}' >&2\nexit 1\n"
        )
        with self.assertRaises(AccessEndedError):
            self.delete(["a"])


if __name__ == "__main__":
    unittest.main()
