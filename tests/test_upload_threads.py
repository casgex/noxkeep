"""Tests for uploads that handle several files at the same time."""

import errno
import os
import signal
import threading
import time
import unittest
from functools import partial
from unittest.mock import patch

import noxkeep.vault as vault_module
from noxkeep.container import max_encrypted_size
from noxkeep.automatic import Round
from noxkeep.control import Control
from noxkeep.errors import AccessEndedError, CancelledError, RemoteError
from noxkeep.remote import Remote
from noxkeep.vault import Vault

from tests.test_import import Source, Usage
from tests.test_unchanged import UnchangedBase
from tests.test_vault_safety import install_fake_remote

WRONG_SIZE = "uploaded file has the wrong size"


class UploadThreadsTestCase(UnchangedBase):
    """A vault with a stand-in for the cloud, and folders to upload."""

    def setUp(self):
        super().setUp()
        fake = install_fake_remote()
        fake.__enter__()
        self.addCleanup(fake.__exit__, None, None, None)
        self.create()
        self.vault = self.open_it()

    def tearDown(self):
        self.assert_work_empty()
        super().tearDown()

    def docs(self, number, name="d"):
        """Return a folder with ``number`` files."""
        return self.make_tree(
            self.root / "home" / name,
            {f"{i:02d}": b"file %02d" % i for i in range(number)},
        )

    def limit(self, name, value):
        """Change a limit of the vault for this test."""
        patcher = patch.object(vault_module, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ways(self):
        """Return the upload by hand and the automatic one."""
        return (
            ("hand", self.vault.upload),
            ("part", partial(self.vault.upload_part, many=True)),
        )

    def watched(self, seconds=0.03):
        """Return the groups of files that were under way together."""
        lock = threading.Lock()
        active, groups = [], []
        real = Vault._upload_file

        def upload(vault, job):
            with lock:
                active.append(job.file)
                groups.append(list(active))
            time.sleep(seconds)
            try:
                real(vault, job)
            finally:
                with lock:
                    active.remove(job.file)

        patcher = patch.object(Vault, "_upload_file", upload)
        patcher.start()
        self.addCleanup(patcher.stop)
        return groups

    def sending(self, before=None, after=None):
        """Call these with the remote and the name of each object."""
        real = Remote.upload

        def upload(remote, local, name, **options):
            is_object = name.startswith("objects/")
            if before and is_object:
                before(remote, name)
            real(remote, local, name, **options)
            if after and is_object:
                after(remote, name)

        return patch.object(Remote, "upload", upload)

    def encrypting(self, hook):
        """Call ``hook`` with the stored path before it is encrypted."""
        real = vault_module.encrypt_file_observed

        def encrypt(source, target, key, path, **options):
            hook(path)
            return real(source, target, key, path, **options)

        return patch.object(vault_module, "encrypt_file_observed", encrypt)

    def stored(self):
        """Return the paths in the vault; there are no other objects."""
        entries = self.open_it().list_files()
        self.assertEqual(
            self.cloud_object_names(),
            sorted(f"{entry.object_id}.cvlt" for entry in entries),
        )
        return [entry.path for entry in entries]

    def everything(self):
        """Return what is in the cloud, and the files of the vault."""
        return self.cloud_snapshot(), [
            (self.vault_dir / name).read_bytes()
            for name in ("state.json", "uploaded.json")
        ]

    def test_eight_at_once_and_the_report_in_order(self):
        groups = self.watched(0)
        for way, upload in self.ways():
            source = self.docs(24, way)
            upload(source)
            for path in source.iterdir():
                if path.name not in ("05", "17"):
                    path.write_bytes(b"new")
            # Only eight files together get past this.
            eight = threading.Barrier(8)

            def hook(path):
                number = int(path[-2:])
                if number < 9:
                    eight.wait(10)
                # The first ones take the longest.
                time.sleep((24 - number) / 200)
                if number in (3, 20):
                    raise PermissionError(errno.EACCES, "no access")

            groups.clear()
            with self.subTest(way=way), self.encrypting(hook):
                report = upload(source)
                self.assertEqual(max(map(len, groups)), 8)
                self.assertEqual(
                    report.unchanged, [f"{way}/05", f"{way}/17"]
                )
                self.assertEqual(
                    [path for path, _why in report.failed],
                    [f"{way}/03", f"{way}/20"],
                )
                self.assertEqual(report.done, [
                    f"{way}/{i:02d}" for i in range(24)
                    if i not in (3, 5, 17, 20)
                ])
            self.assertEqual(upload(source).done, [f"{way}/03", f"{way}/20"])

    def test_an_end_waits_for_all_files_and_deletes_them(self):
        """Others arrive late, after they were told to stop."""
        def refuse(_control):
            raise RemoteError("no answer")

        def end_access(_control):
            raise AccessEndedError("mine")

        def interrupt(_control):
            # The second one comes while the threads are awaited.
            os.kill(os.getpid(), signal.SIGINT)
            threading.Timer(
                0.1, os.kill, (os.getpid(), signal.SIGINT)
            ).start()

        ends = (
            (refuse, RemoteError), (end_access, AccessEndedError),
            (Control.cancel, CancelledError), (interrupt, KeyboardInterrupt),
        )
        self.vault.upload(self.docs(3))
        self.docs(20)
        before = self.everything()
        for way, upload in self.ways():
            for end, error in ends:
                control = Control()
                lock = threading.Lock()
                others = threading.Semaphore(0)
                turns = []

                def send(remote, name):
                    with lock:
                        turns.append(name)
                        first = len(turns) == 1
                    if first:
                        for _ in range(7):
                            others.acquire(timeout=10)
                        end(control)
                    place = self.cloud_dir / name
                    place.write_bytes(b"a part")
                    others.release()
                    try:
                        while True:
                            remote.control.check()
                            time.sleep(0.01)
                    finally:
                        time.sleep(0.3)
                        place.write_bytes(b"arrived after all")

                with (
                    self.subTest(way=way, end=end), self.sending(send),
                    patch.object(Vault, "_still_answers", return_value=False),
                ):
                    with self.assertRaises(error):
                        upload(self.root / "home/d", control=control)
                    self.assertEqual(len(turns), 8)
                    self.assertEqual(self.everything(), before)
                    self.assertEqual(self.vault.warnings, [])
                    self.assert_work_empty()

    def interrupted_start(self, number, ready):
        """Interrupt the start of one thread, before the pool knows it."""
        real = threading.Thread.start
        starts = []

        def start(thread):
            real(thread)
            if thread.name.startswith("ThreadPoolExecutor"):
                starts.append(thread)
                if len(starts) == number:
                    ready.wait(10)
                    raise KeyboardInterrupt

        return patch.object(threading.Thread, "start", start)

    def test_an_interrupt_while_a_thread_is_started(self):
        self.vault.upload(self.docs(3))
        self.docs(12)
        before = self.everything()
        for way, upload in self.ways():
            for number in (1, 3, 8):
                all_sending = threading.Event()
                turns = []

                def send(remote, name):
                    turns.append(name)
                    if len(turns) == number:
                        all_sending.set()
                    try:
                        while True:
                            remote.control.check()
                            time.sleep(0.01)
                    finally:
                        time.sleep(0.3)
                        (self.cloud_dir / name).write_bytes(b"late")

                with (
                    self.subTest(way=way, number=number), self.sending(send),
                    self.interrupted_start(number, all_sending),
                ):
                    with self.assertRaises(KeyboardInterrupt):
                        upload(self.root / "home/d")
                    left = self.everything()
                    # Whatever still runs would show up now.
                    time.sleep(0.5)
                    self.assertEqual(len(turns), number)
                    self.assertEqual(left, before)
                    self.assertEqual(self.everything(), before)
                    self.assert_work_empty()

    def test_an_interrupt_right_before_the_wait(self):
        """The clean-up itself makes sure that all threads have ended."""
        def send(remote, name):
            sending.set()
            try:
                while True:
                    remote.control.check()
                    time.sleep(0.01)
            finally:
                time.sleep(0.3)
                (self.cloud_dir / name).write_bytes(b"late")

        def skipped(*_args):
            sending.wait(10)
            raise KeyboardInterrupt

        source = self.docs(3)
        before = self.cloud_snapshot()
        for way, upload in self.ways():
            sending = threading.Event()
            control = Control()
            with (
                self.subTest(way=way), self.sending(send),
                patch.object(vault_module._Threads, "next_ready", skipped),
                patch.object(vault_module._Threads, "__exit__", skipped),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    upload(source, control=control)
                self.assertEqual(self.cloud_snapshot(), before)
                self.assert_work_empty()

    def test_an_interrupt_while_an_import_begins(self):
        """The first two threads belong to no file."""
        for number in (1, 2):
            running = []
            begun = threading.Event()

            def slow(control):
                running.append(1)
                if len(running) == number:
                    begun.set()
                try:
                    while True:
                        control.check()
                        time.sleep(0.01)
                finally:
                    time.sleep(0.3)
                    running.pop()

            source = Source({"a": b"a"})
            source.look_up = lambda _file, control: slow(control)
            with (
                self.subTest(number=number),
                patch.object(
                    Remote, "sizes", lambda remote, _folder: slow(
                        remote.control
                    ),
                ),
                self.interrupted_start(number, begun),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    self.vault.import_part(source, source.files())
                self.assertEqual(running, [])

    def test_a_name_that_is_there_twice(self):
        """Its size is -1 then; a name that is missing is asked for."""
        real_sizes, real_size = Remote.sizes, Remote.size
        for way, upload in self.ways():
            source = self.docs(4, way)
            sent, asked = [], []

            def sizes(remote, folder):
                found = real_sizes(remote, folder)
                if sent:
                    found[sent[0]] = -1
                    del found[sent[1]]
                return found

            def size(remote, name):
                asked.append(name.removeprefix("objects/"))
                return real_size(remote, name)

            with (
                self.subTest(way=way),
                self.sending(after=lambda _remote, name: sent.append(
                    name.removeprefix("objects/")
                )),
                patch.object(Remote, "sizes", sizes),
                patch.object(Remote, "size", size),
            ):
                report = upload(source)
                self.assertEqual(asked, [sent[1]])
                self.assertEqual(
                    [why for _path, why in report.failed], [WRONG_SIZE]
                )
                self.assertEqual(len(report.done), 3)
                self.assertNotIn(sent[0], self.cloud_object_names())
                sent.clear()
                self.stored()

    def test_many_objects_of_the_wrong_size_end_a_round(self):
        self.limit("_REFUSED_IN_ROW", 5)
        self.limit("_PART_SECONDS", 0)
        real = Vault.upload_part
        for wrong, parts in ((5, 1), (4, 2)):
            source = self.docs(10, f"d{wrong}")
            sent, calls = [], []

            def damage(_remote, name):
                with lock:
                    sent.append(name)
                    if len(sent) <= wrong:
                        (self.cloud_dir / name).write_bytes(b"short")

            def part(vault, *args, **options):
                calls.append(1)
                return real(vault, *args, **options)

            lock = threading.Lock()
            with (
                self.subTest(wrong=wrong), self.sending(after=damage),
                patch.object(Vault, "upload_part", part),
            ):
                result = Round(self.vault.another(), [source]).run()
                self.assertIsNone(result.error)
                [item] = result.folders
                self.assertEqual(len(calls), parts)
                self.assertEqual(item.report.stopped, parts == 1)
                self.assertEqual(item.finished, parts == 2)
                self.assertEqual(len(item.report.failed), wrong)
                self.stored()

    def test_an_object_of_the_wrong_size(self):
        for way, upload in self.ways():
            source = self.docs(5, way)
            upload(source)
            old = {
                entry.path: entry for entry in self.open_it().list_files()
            }
            for name in ("00", "01", "02", "05"):
                (source / name).write_bytes(b"changed")

            def damage(_remote, name):
                place = self.cloud_dir / name
                with lock:
                    sent.append(name)
                    if len(sent) == 1:
                        place.write_bytes(b"short")
                    elif len(sent) == 2:
                        place.unlink()

            lock = threading.Lock()
            sent = []
            with self.subTest(way=way), self.sending(after=damage):
                report = upload(source)
                self.assertEqual(
                    [why for _path, why in report.failed], [WRONG_SIZE] * 2
                )
                self.assertEqual((len(report.done), report.refused), (2, 2))
                bad = {path for path, _why in report.failed}
                self.assertEqual(
                    sorted(bad.union(report.done)),
                    [f"{way}/{i}" for i in ("00", "01", "02", "05")],
                )
                self.stored()
                for entry in self.open_it().list_files():
                    if entry.path in bad:
                        self.assertEqual(entry, old[entry.path])
                # Next time they are sent again.
            self.assertEqual(set(upload(source).done), bad)

    def test_only_objects_of_the_wrong_size(self):
        source = self.docs(3)
        before = self.cloud_snapshot()
        for way, upload in self.ways():
            with self.subTest(way=way), self.sending(
                after=lambda _remote, name: (
                    self.cloud_dir / name
                ).write_bytes(b"short")
            ):
                report = upload(source)
                self.assertEqual((report.done, len(report.failed)), ([], 3))
                self.assertEqual(self.cloud_snapshot(), before)

    def test_the_sizes_are_asked_for_once(self):
        with (
            patch.object(Remote, "size", side_effect=AssertionError),
            patch.object(Remote, "sizes", autospec=True,
                         side_effect=Remote.sizes) as sizes,
        ):
            self.vault.upload(self.docs(20))
        # Before the first file and after the last one.
        self.assertEqual(sizes.call_count, 2)

    def test_a_part_ends_with_files_under_way(self):
        source = self.docs(10)
        groups = self.watched()
        self.limit("_PART_SECONDS", 0)
        first = threading.Lock()

        def slow(_remote, _name):
            # All but one are still on their way when the part ends.
            if not first.acquire(blocking=False):
                time.sleep(0.3)

        with self.sending(slow):
            report = self.vault.upload_part(source)
        self.assertEqual(report.done, [f"d/{i:02d}" for i in range(8)])
        self.assertEqual((report.failed, report.more), ([], True))
        self.assertEqual(len(groups), 8)
        self.assertEqual(self.stored(), report.done)
        report = self.vault.upload_part(source, leave=report.done)
        self.assertEqual(report.done, ["d/08", "d/09"])
        self.assertFalse(report.more)

    def test_many_refused_files_end_a_part(self):
        def refuse(_remote, _name):
            raise RemoteError("quota exceeded")

        with self.sending(after=refuse):
            report = self.vault.upload_part(self.docs(40))
        self.assertTrue(report.stopped)
        # Those that were under way at the tenth one count too.
        self.assertIn(report.refused, range(10, 18))
        self.assertEqual(len(report.failed), report.refused)
        self.assertEqual(self.stored(), [])

    def test_not_too_many_bytes_at_once(self):
        groups = self.watched()
        self.limit("_BYTES_AT_ONCE", 100)
        source = self.make_tree(self.root / "home/sizes", {
            name: bytes(size)
            for name, size in zip("abcde", (60, 40, 200, 30, 70))
        })
        for way, upload in self.ways():
            groups.clear()
            with self.subTest(way=way):
                self.assertEqual(
                    len(upload(source).done), 5
                )
                self.assertGreater(max(map(len, groups)), 1)
                for group in groups:
                    if len(group) > 1:
                        self.assertLessEqual(sum(f.size for f in group), 100)
            for path in source.iterdir():
                os.utime(path)

    def test_the_space_is_counted_for_all(self):
        groups = self.watched()
        size = 100_000
        for times, most in ((3, 3), (2.9, 2), (0.5, 1)):
            source = self.make_tree(
                self.root / f"home/{times}",
                {name: bytes(size) for name in "abcd"},
            )
            free = Usage(0, 0, vault_module._SPARE_BYTES + int(
                max_encrypted_size(size) * times
            ))
            groups.clear()
            with self.subTest(times=times), patch.object(
                vault_module.shutil, "disk_usage", return_value=free
            ):
                self.assertEqual(len(self.vault.upload(source).done), 4)
                self.assertEqual(max(map(len, groups)), most)

    def test_progress_never_goes_back(self):
        source = self.make_tree(
            self.root / "home/p", {f"{i}": b"x" * 1000 * i for i in range(20)}
        )
        self.vault.upload(source)
        for i in range(3, 20):
            (source / f"{i}").write_bytes(b"y" * 1000 * i)

        def hook(path):
            if path == "p/7":
                raise PermissionError(errno.EACCES, "no access")

        events, threads = [], set()

        def note(progress):
            events.append(progress)
            threads.add(threading.get_ident())

        with self.encrypting(hook), patch("noxkeep.control._INTERVAL", 0):
            report = self.vault.upload(source, control=Control(note))
        self.assertEqual((len(report.done), len(report.unchanged)), (16, 3))
        counts = [(e.files_done, e.bytes_done) for e in events]
        for before, after in zip(counts, counts[1:]):
            self.assertLessEqual(before[0], after[0])
            self.assertLessEqual(before[1], after[1])
        self.assertEqual(counts[-1], (20, 190_000))
        self.assertEqual(threads, {threading.get_ident()})


if __name__ == "__main__":
    unittest.main()
