"""Tests for the import of readable files from the cloud account."""

import os
import threading
import time
import unittest
from collections import Counter, namedtuple
from dataclasses import dataclass, replace
from unittest.mock import patch

import noxkeep.index as index_module
import noxkeep.vault as vault_module
from noxkeep.container import max_encrypted_size
from noxkeep.control import Control
from noxkeep.errors import (
    AccessEndedError,
    CancelledError,
    FormatError,
    RemoteError,
    VaultStateError,
)
from noxkeep.importing import import_all
from noxkeep.remote import Remote
from noxkeep.vault import Vault

from tests.test_vault import VaultTestCase
from tests.test_vault_safety import install_fake_remote

NOTE = "the last files may already be in the vault; read the list again"
MTIME = 1_600_000_000_123_456_789
Usage = namedtuple("Usage", "total used free")


@dataclass(frozen=True)
class File:
    """A stand-in for ``CloudFile``."""

    path: str
    size: int
    mtime_ns: int = MTIME
    converted: bool = False


class Source:
    """A cloud account with files, some of which make trouble."""

    def __init__(self, contents):
        self.contents = contents
        self.errors = {}
        self.fetched = []
        self.before = lambda path: None
        self.runs = True

    def files(self):
        """Return the files as a listing has them."""
        return [
            File(path, len(data))
            for path, data in sorted(self.contents.items())
        ]

    def look_up(self, file, control):
        """Do nothing: this only makes the first fetch quicker."""

    def fetch(self, file, local, on_bytes=None, control=None):
        """Write the file in two pieces; an error comes in between."""
        self.fetched.append(file.path)
        data = self.contents[file.path]
        half = len(data) // 2
        # Left there on purpose: the vault must remove it in any case.
        local.with_name(local.name + ".partial").write_bytes(b"readable")
        with open(local, "xb") as handle:
            handle.write(data[:half])
            on_bytes(half)
            self.before(file.path)
            if file.path in self.errors:
                raise self.errors[file.path]
            handle.write(data[half:])
        on_bytes(len(data))
        os.utime(local, ns=(file.mtime_ns, file.mtime_ns))


class ImportTestCase(VaultTestCase):
    """A vault, and files in the cloud."""

    def setUp(self):
        super().setUp()
        fake = install_fake_remote()
        fake.__enter__()
        self.addCleanup(fake.__exit__, None, None, None)
        self.create()
        self.vault = self.open_it()

    def tearDown(self):
        """Nothing readable may be left, whatever the test did."""
        self.assert_work_empty()
        super().tearDown()

    def number(self, count):
        """Return a source with ``count`` files in a folder."""
        return Source({f"d/{i:02d}": b"file %02d" % i for i in range(count)})

    def run_import(self, source, folders=(), files=None, control=None):
        """Import everything in ``source``."""
        return import_all(
            self.vault, source,
            source.files() if files is None else files,
            list(folders), control or Control(),
        )

    def one_at_a_time(self):
        """Handle one file after the other."""
        patcher = patch.object(vault_module, "_FILES_AT_ONCE", 1)
        patcher.start()
        self.addCleanup(patcher.stop)

    def parts(self, seconds=0):
        """End each part after ``seconds``, with one file at least."""
        self.one_at_a_time()
        patcher = patch.object(vault_module, "_PART_SECONDS", seconds)
        patcher.start()
        self.addCleanup(patcher.stop)

    def stored(self):
        """Return the paths in the vault; there are no other objects."""
        entries = self.open_it().list_files()
        self.assertEqual(
            self.cloud_object_names(),
            sorted(f"{entry.object_id}.cvlt" for entry in entries),
        )
        return [entry.path for entry in entries]

    def upload_hook(self, before=None, after=None):
        """Patch ``Remote.upload`` to call these with the name."""
        real = Remote.upload

        def upload(remote, local, name, **options):
            if before:
                before(name)
            real(remote, local, name, **options)
            if after:
                after(name)

        return patch.object(Remote, "upload", upload)

    # -- what is imported ------------------------------------------------

    def test_same_folders_content_and_time(self):
        source = Source({
            "a/b/c.txt": b"deep", "a/ä 1": b"", "top": b"x" * 3_000_000,
        })
        report = self.run_import(source)
        self.assertEqual(report.done, sorted(source.contents))
        self.assertEqual((report.failed, report.more), ([], False))
        target = self.root / "restored"
        self.vault.restore(target)
        found = {
            str(path.relative_to(target)): path
            for path in target.rglob("*") if path.is_file()
        }
        self.assertEqual(
            {name: path.read_bytes() for name, path in found.items()},
            source.contents,
        )
        for path in found.values():
            self.assertEqual(path.stat().st_mtime_ns, MTIME)

    def test_the_readable_copy_is_gone_before_sending(self):
        def look(name):
            if name.startswith("objects/"):
                seen.append(sorted(
                    p.name for p in (self.vault_dir / "work").rglob("*")
                ))

        seen = []
        self.one_at_a_time()
        with self.upload_hook(before=look):
            self.run_import(self.number(2))
        self.assertEqual(seen, [["import-0.cvlt"], ["import-1.cvlt"]])

    def test_the_second_import_changes_nothing(self):
        source = self.number(3)
        self.run_import(source, ["empty"])
        before = self.cloud_snapshot()
        files = [
            File("d/00", 7, MTIME + 999_999_999), File("d/01", -1),
            File("d/02", 7),
        ]
        source.fetched.clear()
        report = self.run_import(source, ["empty"], files)
        self.assertEqual(report.unchanged, sorted(source.contents))
        self.assertEqual((report.done, report.failed), ([], []))
        self.assertEqual(source.fetched, [])
        self.assertEqual(self.cloud_snapshot(), before)

    def test_another_file_with_the_name_is_not_replaced(self):
        source = self.number(2)
        self.run_import(source)
        before = self.cloud_snapshot()
        report = self.run_import(source, files=[
            File("d/00", 8), File("d/01", 7, MTIME + 1_000_000_000),
        ])
        text = "the vault already has another file with this name"
        self.assertEqual(
            report.failed, [("d/00", text), ("d/01", text)]
        )
        self.assertEqual(self.cloud_snapshot(), before)

    def test_bad_and_clashing_names(self):
        self.run_import(Source({"file": b"1", "folder/x": b"2"}), ["made"])
        names = [
            "../out", "/abs", "a//b", "file/below", "folder", "made",
            "n" * 256, "new", "new/below", vault_module.TEMP_PREFIX + "a" * 8,
        ]
        source = Source(dict.fromkeys(names, b"data"))
        report = self.run_import(source, files=[File(n, 4) for n in names])
        self.assertEqual(report.done, ["new"])
        self.assertEqual(source.fetched, ["new"])
        failed = dict(report.failed)
        self.assertEqual(sorted([*failed, "new"]), sorted(names))
        self.assertIn('"file"', failed["file/below"])
        self.assertIn('"folder/x"', failed["folder"])
        self.assertIn('"made/"', failed["made"])
        self.assertIn('"new"', failed["new/below"])
        self.assertEqual(self.stored(), ["file", "folder/x", "new"])

    def test_two_files_with_one_name(self):
        for seconds in (0, 300):
            with self.subTest(seconds=seconds):
                self.parts(seconds)
                name = f"same{seconds}"
                source = Source({name: b"data"})
                report = self.run_import(
                    source, files=[File(name, 4), File(name, 4)]
                )
                self.assertEqual(report.done, [name])
                self.assertEqual(report.failed, [
                    (name, "the cloud has two files with this name")
                ])

    def test_empty_folders(self):
        self.run_import(Source({"file": b"1", "folder/x": b"2"}))
        report = self.run_import(
            Source({"other": b"3"}),
            ["e/f", "file", "file/g", "folder", "other", "bad/../x"],
        )
        self.assertEqual(report.folders, ["e/f"])
        self.assertEqual(
            [path for path, _ in report.skipped],
            ["bad/../x", "file", "file/g", "other"],
        )
        self.assertEqual(self.vault.list_all().folders, ["e/f"])
        report = self.run_import(Source({}), ["alone"])
        self.assertEqual((report.done, report.folders), ([], ["alone"]))
        self.assertEqual(self.vault.list_all().folders, ["alone", "e/f"])

    def test_nothing_to_import(self):
        before = self.cloud_snapshot()
        self.assertEqual(self.run_import(Source({})).done, [])
        self.assertEqual(self.cloud_snapshot(), before)

    def test_the_record_of_uploads_stays(self):
        path = self.write_source("mine", b"mine")
        with patch.object(vault_module, "_MIN_CTIME_AGE_NS", 0):
            self.vault.upload(path)
        record = (self.vault_dir / "uploaded.json").read_bytes()
        self.run_import(self.number(1))
        self.assertEqual(
            (self.vault_dir / "uploaded.json").read_bytes(), record
        )

    # -- parts -----------------------------------------------------------

    def test_parts_and_going_on_later(self):
        self.parts()
        source = self.number(5)
        source.errors["d/02"] = AccessEndedError("mine")
        with self.assertRaises(AccessEndedError) as caught:
            self.run_import(source, ["empty"])
        report = caught.exception.report
        self.assertEqual(report.done, ["d/00", "d/01"])
        self.assertEqual(report.folders, ["empty"])
        self.assertEqual(self.stored(), report.done)
        self.assertEqual(self.vault.list_all().folders, ["empty"])

        source.errors.clear()
        source.fetched.clear()
        report = self.run_import(source, ["empty"])
        self.assertEqual(report.unchanged, ["d/00", "d/01"])
        self.assertEqual(report.done, ["d/02", "d/03", "d/04"])
        self.assertEqual(source.fetched, report.done)
        self.assertEqual(self.stored(), sorted(source.contents))

    def test_access_ends_inside_a_part(self):
        source = self.number(3)
        source.errors["d/02"] = AccessEndedError("mine")
        with self.assertRaises(AccessEndedError) as caught:
            self.run_import(source, ["empty"])
        self.assertEqual(caught.exception.report.done, [])
        self.assertEqual(self.stored(), [])
        self.assertEqual(self.vault.list_all().folders, [])

    def test_warnings_of_all_parts(self):
        self.parts()
        real = Vault._import_locked

        def warn(vault, source, files, *args):
            vault.warnings += ["always", files[0].path]
            return real(vault, source, files, *args)

        with patch.object(Vault, "_import_locked", warn):
            self.run_import(self.number(2))
        self.assertEqual(self.vault.warnings, ["always", "d/00", "d/01"])

    # -- failures --------------------------------------------------------

    def test_one_file_fails(self):
        for error in (RemoteError("refused"), OSError(5, "refused")):
            with self.subTest(error=error):
                source = Source(
                    {f"{type(error).__name__}{i}": b"data" for i in "123"}
                )
                first, second, third = sorted(source.contents)
                source.errors[second] = error
                report = self.run_import(source)
                self.assertEqual(report.done, [first, third])
                self.assertEqual(report.failed, [(second, "refused")])
                self.assertFalse(report.stopped)
        self.assertEqual(len(self.stored()), 4)

    def test_a_file_that_is_not_taken_leaves_nothing(self):
        self.one_at_a_time()
        def refuse(name):
            if name.startswith("objects/"):
                names.append(name)
                if len(names) == 1:
                    raise RemoteError("too big")

        names = []
        with self.upload_hook(after=refuse):
            report = self.run_import(self.number(2))
        self.assertEqual(report.failed, [("d/00", "too big")])
        self.assertEqual(report.refused, 1)
        self.assertEqual(self.stored(), ["d/01"])

    def test_ten_files_not_taken_in_a_row_end_it(self):
        self.one_at_a_time()
        def refuse(name):
            if name.startswith("objects/"):
                names.append(name)
                if len(names) not in (1, 11):
                    raise RemoteError("full")

        names = []
        with self.upload_hook(before=refuse):
            report = self.run_import(self.number(30))
        self.assertTrue(report.stopped)
        # Nine in a row did not end it, the next ten did.
        self.assertEqual(len(report.failed), 9 + 10)
        self.assertEqual(self.stored(), ["d/00", "d/10"])

    def test_files_that_cannot_be_fetched_do_not_block_the_rest(self):
        source = self.number(13)
        for i in range(1, 12):
            source.errors[f"d/{i:02d}"] = RemoteError("refused")
        report = self.run_import(source)
        self.assertFalse(report.stopped)
        self.assertEqual((len(report.failed), report.refused), (11, 0))
        self.assertEqual(self.stored(), ["d/00", "d/12"])

    def test_very_many_that_cannot_be_fetched_end_it(self):
        self.one_at_a_time()
        self.assertEqual(vault_module._UNREADABLE_IN_ROW, 100)
        source = self.number(10)
        for i in (0, 1, 3, 4, 5, 6):
            source.errors[f"d/{i:02d}"] = OSError(5, "unreadable")
        with patch.object(vault_module, "_UNREADABLE_IN_ROW", 3):
            report = self.run_import(source)
        self.assertTrue(report.stopped)
        self.assertEqual(len(report.failed), 5)
        self.assertEqual(self.stored(), ["d/02"])

    def test_a_damaged_copy_is_not_unchanged(self):
        source = self.number(3)
        self.run_import(source)
        missing, short, _good = (
            self.cloud_dir / "objects" / f"{entry.object_id}.cvlt"
            for entry in self.vault.list_files()
        )
        missing.unlink()
        short.write_bytes(b"short")
        before = self.cloud_snapshot()
        report = self.run_import(source)
        text = (
            "its copy in the vault is damaged; delete it there and import "
            "again"
        )
        self.assertEqual(report.failed, [("d/00", text), ("d/01", text)])
        self.assertEqual(report.unchanged, ["d/02"])
        self.assertEqual(self.cloud_snapshot(), before)

    def test_without_a_time_the_size_decides(self):
        source = self.number(3)
        self.run_import(source)
        report = self.run_import(source, files=[
            File("d/00", 7, 0), File("d/01", 8, 0), File("d/02", -1, 0),
        ])
        self.assertEqual(report.unchanged, ["d/00"])
        self.assertEqual([p for p, _ in report.failed], ["d/01", "d/02"])

    def test_an_index_that_is_too_large(self):
        self.run_import(self.number(1))
        before = self.cloud_snapshot()
        source = Source({"n" * 250 + str(i): b"data" for i in range(9)})
        with patch.object(index_module, "_MAX_INDEX_SIZE", 2000):
            with self.assertRaisesRegex(FormatError, "too large"):
                self.run_import(source)
            self.assertEqual(self.stored(), ["d/00"])
        self.assertEqual(self.cloud_snapshot(), before)

    def test_an_ended_access_is_told_also_after_another_error(self):
        vault = self.open_it()
        ended = AccessEndedError("mine")
        with patch.object(vault.remote, "names", side_effect=ended):
            with self.assertRaises(AccessEndedError):
                vault._still_answers(RemoteError("connection reset"))

    def test_the_cloud_is_gone(self):
        self.one_at_a_time()
        source = self.number(3)
        source.errors["d/01"] = RemoteError("no answer")
        with patch.object(Vault, "_still_answers", return_value=False):
            with self.assertRaises(RemoteError):
                self.run_import(source)
        self.assertEqual(len(source.fetched), 2)
        self.assertEqual(self.stored(), [])

    def test_the_rclone_of_the_source_is_gone(self):
        """It can be another one than that of the vault, which answers."""
        self.one_at_a_time()
        source = self.number(3)
        source.errors["d/01"] = RemoteError("no answer")

        def end(path):
            source.runs = path != "d/01"

        source.before = end
        with self.assertRaises(RemoteError):
            self.run_import(source)
        self.assertEqual(len(source.fetched), 2)
        self.assertEqual(self.stored(), [])

    def test_too_little_disk_space(self):
        # The encrypted copy of this size is much bigger than the file.
        size = 2**22 + 1
        needed = size + max_encrypted_size(size)
        self.assertGreater(needed, 2 * size + 100_000)
        source = Source({"big": b"x" * size, "small": b"x"})
        text = "not enough free space on this computer"
        for files, needed in (
            (source.files(), needed),
            # Not known before the fetch how big they are.
            ([File("big", -1), File("small", -1)], max_encrypted_size(size)),
        ):
            free = Usage(0, 0, vault_module._SPARE_BYTES + needed - 1)
            with self.subTest(needed=needed), patch.object(
                vault_module.shutil, "disk_usage", return_value=free
            ):
                report = self.run_import(source, files=files)
                self.assertEqual(report.failed, [("big", text)])
        self.assertEqual(source.fetched, ["small", "big"])
        free = Usage(0, 0, free.free + 1)
        with patch.object(
            vault_module.shutil, "disk_usage", return_value=free
        ):
            report = self.run_import(source, files=[File("big", -1)])
        self.assertEqual(report.done, ["big"])

    def test_paths_that_are_too_long_for_linux(self):
        path = "/".join(["\u00e4" * 120] * 16) + "/"
        length = len(path.encode())
        fits = path + "n" * (4000 - length)
        long = path + "n" * (4001 - length)
        source = Source({fits: b"1", long: b"2"})
        report = self.run_import(source, [long + "f"])
        self.assertEqual(report.done, [fits])
        self.assertEqual(report.failed, [(long, "the path is too long")])
        self.assertEqual(
            report.skipped, [(long + "f", "the path is too long")]
        )

    def test_nothing_is_deleted_once_the_index_is_sent(self):
        def fail(name):
            if name.startswith("index/"):
                raise RemoteError("lost")

        with self.upload_hook(after=fail):
            with self.assertRaises(RemoteError) as caught:
                self.run_import(self.number(2))
        self.assertEqual(caught.exception.__notes__, [NOTE])
        self.assertEqual(self.stored(), ["d/00", "d/01"])

    def test_the_note_stays_when_a_cancel_wins(self):
        def fail(name):
            if name.startswith("index/"):
                control.cancel()
                raise RemoteError("lost")

        control = Control()
        with self.upload_hook(after=fail):
            with self.assertRaises(CancelledError) as caught:
                self.run_import(self.number(1), control=control)
        self.assertEqual(caught.exception.__notes__, [NOTE])

    def test_no_note_before_the_index_is_sent(self):
        source = self.number(1)
        source.errors["d/00"] = AccessEndedError("mine")
        with self.assertRaises(AccessEndedError) as caught:
            self.run_import(source)
        self.assertFalse(hasattr(caught.exception, "__notes__"))

    def test_a_vault_changed_meanwhile(self):
        source = self.number(1)
        other = self.cloud_dir / "index" / "000000000009.cvlt"
        source.before = lambda _path: other.write_bytes(b"new")
        with self.assertRaises(VaultStateError):
            self.run_import(source)
        self.assertEqual(self.cloud_object_names(), [])

    # -- cancel ----------------------------------------------------------

    def test_cancel_in_each_step(self):
        self.parts()
        real = vault_module.encrypt_file_observed
        for step in (
            "reading", "fetching", "encrypting", "sending", "finishing"
        ):
            with self.subTest(step=step):
                def callback(progress):
                    if progress.step == step and progress.files_done == (
                        2 if step == "finishing" else 1
                    ):
                        cancel(f"{step}1")

                def cancel(path, *_others):
                    if path == f"{step}1":
                        answers.append(control.cancel())

                def encrypt(source, target, key, path, **options):
                    if step == "encrypting":
                        cancel(path)
                    return real(source, target, key, path, **options)

                def sending(name):
                    if name.startswith("objects/") and step == "sending":
                        sent.append(name)
                        cancel(f"{step}{len(sent) - 1}")

                answers, sent = [], []
                in_thread = step in ("fetching", "encrypting", "sending")
                control = Control(None if in_thread else callback)
                source = Source({f"{step}{i}": b"data" for i in range(3)})
                if step == "fetching":
                    source.before = cancel
                with (
                    patch.object(
                        vault_module, "encrypt_file_observed", encrypt
                    ),
                    self.upload_hook(before=sending),
                    self.assertRaises(CancelledError) as caught,
                ):
                    self.run_import(source, control=control)
                self.assertTrue(answers[0])
                done = caught.exception.report.done
                self.assertEqual(len(done), 2 if step == "finishing" else 1)
                self.assertLessEqual(set(done), set(self.stored()))

    def test_cancel_at_every_moment(self):
        """The report has exactly what was saved, and nothing is left."""
        self.parts()
        real = Control.check
        moment = 0
        counts = []
        while True:
            calls = 0
            control = Control()

            def check(this):
                nonlocal calls
                if calls == moment:
                    self.assertTrue(control.cancel())
                calls += 1
                real(this)

            source = Source({f"{moment}/{i}": b"data" for i in range(3)})
            before = set(self.stored())
            try:
                with patch.object(Control, "check", check):
                    self.run_import(source, control=control)
            except CancelledError as exc:
                self.assertEqual(
                    set(self.stored()), before.union(exc.report.done), moment
                )
                self.assert_work_empty()
                counts.append(len(exc.report.done))
            else:
                break
            moment += 1
        self.assertFalse(control.cancelled)
        self.assertEqual(counts, sorted(counts))
        self.assertEqual(set(counts), {0, 1, 2, 3})

    def test_cancel_right_at_the_point_of_no_return(self):
        for state in ("before", "after"):
            with self.subTest(state=state):
                def commit(this):
                    if state == "before":
                        control.cancel()
                    real(this)
                    control.cancel()

                real = Control.commit
                control = Control()
                source = Source({f"{state}{i}": b"data" for i in range(2)})
                before = set(self.stored())
                with patch.object(Control, "commit", commit):
                    with self.assertRaises(CancelledError) as caught:
                        self.run_import(source, control=control)
                done = caught.exception.report.done
                self.assertEqual(len(done), 0 if state == "before" else 2)
                self.assertEqual(set(self.stored()), before.union(done))

    def test_cancel_between_two_parts(self):
        self.parts()
        real = Vault.import_part
        control = Control()

        def once(*args, **options):
            report = real(*args, **options)
            control.cancel()
            return report

        with patch.object(Vault, "import_part", once):
            with self.assertRaises(CancelledError) as caught:
                self.run_import(self.number(3), control=control)
        self.assertEqual(caught.exception.report.done, ["d/00"])
        self.assertEqual(self.stored(), ["d/00"])

    def test_an_error_after_a_cancel_is_a_cancel(self):
        source = self.number(2)
        control = Control()
        source.errors["d/00"] = AccessEndedError("mine")

        def gone(_vault, _exc):
            control.cancel()
            return False

        with patch.object(Vault, "_still_answers", gone):
            with self.assertRaises(CancelledError) as caught:
                self.run_import(source, control=control)
        self.assertIsInstance(caught.exception.__cause__, AccessEndedError)
        self.assertEqual(caught.exception.report.done, [])
        self.assertFalse(control.cancel())

    # -- several files at the same time ----------------------------------

    def watched(self, source, seconds=0.03):
        """Return the groups of files that were fetched together."""
        lock = threading.Lock()
        active, groups = [], []

        def fetch(file, *args):
            with lock:
                active.append(file)
                groups.append(list(active))
            time.sleep(seconds)
            try:
                real(file, *args)
            finally:
                with lock:
                    active.remove(file)

        real = source.fetch
        source.fetch = fetch
        return groups

    def test_eight_at_once_and_results_in_order(self):
        source = self.number(20)
        groups = self.watched(source)
        for i in (3, 9):
            source.errors[f"d/{i:02d}"] = RemoteError("refused")
        # The first ones take the longest.
        source.before = lambda path: time.sleep((20 - int(path[2:])) / 200)
        threads = set()
        report = self.run_import(
            source, control=Control(
                lambda _progress: threads.add(threading.get_ident())
            ),
        )
        self.assertEqual(max(map(len, groups)), 8)
        self.assertEqual([p for p, _ in report.failed], ["d/03", "d/09"])
        self.assertEqual(
            report.done,
            [f"d/{i:02d}" for i in range(20) if i not in (3, 9)],
        )
        self.assertEqual(self.stored(), report.done)
        self.assertEqual(threads, {threading.get_ident()})

    def test_not_too_many_bytes_at_once(self):
        source = Source({"a": b"", "b": b"", "c": b"", "d": b"", "e": b""})
        for sizes, alone in (
            ((60, 40, 200, 30, 70), {"c"}), ((10, -1, 10, 10, -1), {"b", "e"})
        ):
            groups = self.watched(source)
            files = [
                File(f"{len(sizes)}{sizes[1]}/{path}", size)
                for path, size in zip("abcde", sizes)
            ]
            source.contents = {file.path: b"x" for file in files}
            with self.subTest(sizes=sizes), patch.object(
                vault_module, "_BYTES_AT_ONCE", 100
            ):
                self.assertEqual(
                    len(self.run_import(source, files=files).done), 5
                )
                self.assertGreater(max(map(len, groups)), 1)
                for group in groups:
                    if len(group) > 1:
                        self.assertLessEqual(sum(f.size for f in group), 100)
                        self.assertFalse(
                            alone.intersection(f.path[-1] for f in group)
                        )

    def test_converted_files_do_not_wait_for_each_other(self):
        together = threading.Barrier(8, timeout=10)
        source = self.number(8)
        source.before = lambda path: together.wait()
        files = [
            replace(file, size=-1, converted=True) for file in source.files()
        ]
        self.assertEqual(
            len(self.run_import(source, files=files).done), 8
        )
        other = File("x", -1)
        big = File("y", 1000 * 1024**2)
        for file, under_way, waits in (
            (files[0], files[1:], False),
            (files[0], [big], True),
            (files[0], [other], True),
            (other, [files[0]], True),
        ):
            self.assertIs(
                vault_module._must_wait(file, under_way, self.root), waits
            )

    def test_the_space_is_counted_for_all(self):
        size = 1_000_000
        source = Source({name: b"x" * size for name in "abc"})
        groups = self.watched(source)
        needed = size + max_encrypted_size(size)
        for times, most in ((2, 2), (1.9, 1)):
            free = Usage(
                0, 0, vault_module._SPARE_BYTES + int(needed * times)
            )
            source.contents = {
                f"{times}/{name}": b"x" * size for name in "abc"
            }
            groups.clear()
            with self.subTest(times=times), patch.object(
                vault_module.shutil, "disk_usage", return_value=free
            ):
                self.assertEqual(len(self.run_import(source).done), 3)
                self.assertEqual(max(map(len, groups)), most)

    def test_a_file_waits_for_one_that_is_in_its_way(self):
        for works in (True, False):
            name = f"a{works}"
            source = Source({name: b"file", f"{name}/b": b"below"})
            groups = self.watched(source)
            if not works:
                source.errors[name] = RemoteError("refused")
            with self.subTest(works=works):
                report = self.run_import(source)
                self.assertEqual(
                    report.done, [name if works else f"{name}/b"]
                )
                self.assertEqual(len(report.failed), 1)
                self.assertEqual(max(map(len, groups)), 1)

    def test_an_end_waits_for_all_files_and_deletes_them(self):
        """Others are on their way when it ends, in each step."""
        def ended():
            raise AccessEndedError("mine")

        for name, end in (("cancel", None), ("ended", ended)):
            running = Counter()
            source = Source({f"{name}{i}": b"data" for i in range(12)})
            controls = {}
            control = Control()
            real = source.fetch
            sent = []

            def fetch(file, local, on_bytes, own):
                running["now"] += 1
                controls[file.path] = own
                try:
                    if file.path.endswith("0") and not file.path.endswith(
                        "10"
                    ):
                        while len(sent) < 3:
                            time.sleep(0.01)
                        threading.Timer(0.3, go_on.set).start()
                        control.cancel() if end is None else end()
                    if file.path[-1] in "1234":
                        real(file, local, on_bytes, own)
                        return
                    local.write_bytes(b"readable")
                    while True:
                        own.check()
                        time.sleep(0.01)
                finally:
                    running["now"] -= 1

            def after(name):
                """One file was sent, but its thread is not ready yet."""
                sent.append(name)
                if len(sent) == 1:
                    go_on.wait(5)

            go_on = threading.Event()
            source.fetch = fetch
            with self.subTest(name=name), self.upload_hook(after=after):
                with self.assertRaises(
                    CancelledError if end is None else AccessEndedError
                ) as caught:
                    self.run_import(source, control=control)
                self.assertEqual(running["now"], 0)
                self.assertGreaterEqual(len(sent), 3)
                self.assertEqual(caught.exception.report.done, [])
                self.assertEqual(self.stored(), [])
                self.assert_work_empty()

    def test_an_object_that_did_not_arrive_whole(self):
        def damage(name):
            if name.startswith("objects/"):
                sent.append(self.cloud_dir / name)
                if len(sent) == 1:
                    sent[0].write_bytes(b"short")
                elif len(sent) == 2:
                    sent[1].unlink()

        sent = []
        self.one_at_a_time()
        with self.upload_hook(after=damage):
            report = self.run_import(self.number(3))
        text = "uploaded file has the wrong size"
        self.assertEqual(report.failed, [("d/00", text), ("d/01", text)])
        self.assertEqual((report.done, report.refused), (["d/02"], 2))
        self.assertEqual(self.stored(), ["d/02"])

    def test_a_list_that_is_behind(self):
        with patch.object(Remote, "sizes", return_value={}):
            report = self.run_import(self.number(2))
        self.assertEqual((len(report.done), report.failed), (2, []))

    # -- progress --------------------------------------------------------

    def test_a_fetch_without_reports_counts_too(self):
        events = []
        source = Source({"a": b"x" * 100})
        fetch = source.fetch
        source.fetch = lambda file, local, *_others: fetch(
            file, local, lambda _sent: None
        )
        real = vault_module.encrypt_file_observed

        def slow(*args, **options):
            time.sleep(0.25)
            return real(*args, **options)

        with patch.object(vault_module, "encrypt_file_observed", slow):
            self.run_import(source, control=Control(events.append))
        self.assertEqual(
            {e.bytes_done for e in events if e.step == "encrypting"}, {50}
        )

    def test_progress_never_goes_back(self):
        source = Source({f"{i}": b"x" * (1000 * i) for i in range(6)})
        source.errors["2"] = RemoteError("refused")
        source.contents["../bad"] = b"x" * 500
        for seconds in (0, 300):
            with self.subTest(seconds=seconds):
                self.parts(seconds)
                events = []
                self.run_import(source, control=Control(events.append))
                counts = [(e.files_done, e.bytes_done) for e in events]
                for before, after in zip(counts, counts[1:]):
                    self.assertLessEqual(before[0], after[0])
                    self.assertLessEqual(before[1], after[1])
                self.assertEqual(counts[-1], (7, 15_500))
                self.assertEqual(
                    {(e.files_total, e.bytes_total) for e in events[1:]},
                    {(7, 15_500)},
                )
                self.assertEqual(events[0].step, "reading")


if __name__ == "__main__":
    unittest.main()
