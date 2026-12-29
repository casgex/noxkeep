"""Tests for the automatic uploads: parts, the safety stop, rounds."""

import os
import shutil
import threading
import unittest
from unittest.mock import patch

import noxkeep.vault as vault_module
from noxkeep.automatic import Round
from noxkeep.errors import (
    CancelledError,
    ManyChangesError,
    RemoteError,
    VaultBusyError,
)
from noxkeep.remote import Remote
from noxkeep.vault import Vault

import tests.test_unchanged as unchanged_tests
from tests import test_delete


class RoundBase(unchanged_tests.UnchangedBase):
    """A vault and a folder with files."""

    def setUp(self):
        super().setUp()
        self.create()
        self.vault = self.open_it()

    def docs(self, number=4, name="docs"):
        """Return a folder with ``number`` files."""
        return self.make_tree(
            self.root / "home" / name,
            {f"f{i:03d}": b"file %d" % i for i in range(number)},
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
        """Return the paths in the vault."""
        return [entry.path for entry in self.open_it().list_files()]

    def generation(self):
        """Return the number of the newest index."""
        return int(max(self.cloud_index_names())[:12])


class PartsTestCase(RoundBase):
    """An upload that saves what it has sent from time to time."""

    def test_one_part_is_a_normal_upload(self):
        source = self.docs()
        report = self.vault.upload_part(source)
        self.assertFalse(report.more)
        self.assertEqual(len(report.done), 4)
        before = self.cloud_snapshot()
        report = self.vault.upload_part(source)
        self.assertEqual((report.done, report.more), ([], False))
        self.assertEqual(len(report.unchanged), 4)
        self.assertEqual(self.cloud_snapshot(), before)

    def test_parts_go_on_where_they_ended(self):
        source = self.docs()
        self.parts()
        leave = []
        for number in range(1, 5):
            report = self.vault.upload_part(source, leave=leave)
            self.assertEqual(len(report.done), 1)
            self.assertEqual(report.more, number < 4)
            leave += report.done
            self.assertEqual(self.stored(), sorted(leave))
        self.assertEqual(len(leave), 4)

    def test_a_normal_upload_is_never_cut(self):
        self.parts()
        report = self.vault.upload(self.docs())
        self.assertEqual((len(report.done), report.more), (4, False))

    def test_a_part_that_breaks_off_keeps_the_ones_before(self):
        source = self.docs()
        self.parts()
        first = self.vault.upload_part(source).done
        real = Remote.upload

        def fail(remote, local, name, **options):
            if name.startswith("objects/"):
                raise RemoteError("no answer")
            return real(remote, local, name, **options)

        with (
            patch.object(Remote, "upload", fail),
            patch.object(Vault, "_still_answers", return_value=False),
        ):
            with self.assertRaises(RemoteError):
                self.vault.upload_part(source, leave=first)
        self.assertEqual(self.stored(), first)
        self.assertEqual(len(self.cloud_object_names()), 1)

    def refusing(self, *numbers):
        """Return an upload that fails for some of the files, by turn."""
        self.one_at_a_time()
        real = Remote.upload
        count = 0

        def upload(remote, local, name, **options):
            nonlocal count
            result = real(remote, local, name, **options)
            if name.startswith("objects/"):
                count += 1
                if count in numbers:
                    raise RemoteError("quota exceeded")
            return result

        return patch.object(Remote, "upload", upload)

    def test_a_refused_file_does_not_stop_the_others(self):
        source = self.docs(4)
        with self.refusing(1, 3):
            report = self.vault.upload_part(source)
        self.assertEqual(report.done, ["docs/f001", "docs/f003"])
        self.assertEqual(
            report.failed,
            [("docs/f000", "quota exceeded"),
             ("docs/f002", "quota exceeded")],
        )
        self.assertEqual((report.refused, report.stopped), (2, False))
        self.assertEqual(self.stored(), report.done)
        # Nothing of the refused ones is left.
        self.assertEqual(len(self.cloud_object_names()), 2)
        with self.refusing(1, 2):
            report = self.vault.upload_part(source)
        self.assertEqual((len(report.failed), report.done), (2, []))
        self.assertEqual(len(self.cloud_object_names()), 2)

    def test_many_refused_files_end_it(self):
        source = self.docs(8)
        with (
            patch.object(vault_module, "_REFUSED_IN_ROW", 3),
            self.refusing(1, 2, 4, 5, 6),
        ):
            result = Round(
                self.vault.another(), [source, self.docs(1, "other")]
            ).run()
        self.assertIsNone(result.error)
        item, other = result.folders
        self.assertTrue(item.report.stopped)
        self.assertEqual(item.report.refused, 5)
        self.assertEqual(other.report.done, ["other/f000"])
        self.assertFalse(item.finished)
        self.assertEqual(item.report.done, ["docs/f002"])
        # Two in a row were not too many, only three.
        self.assertEqual(len(item.report.failed), 5)
        self.assertEqual(self.stored(), ["docs/f002", "other/f000"])
        self.assertEqual(len(self.cloud_object_names()), 2)

    def test_files_that_failed_are_tried_last(self):
        source = self.docs(6)
        with (
            patch.object(vault_module, "_REFUSED_IN_ROW", 3),
            self.refusing(1, 2, 3),
        ):
            report = self.vault.upload_part(source)
        self.assertTrue(report.stopped)
        with (
            patch.object(vault_module, "_REFUSED_IN_ROW", 3),
            self.refusing(4, 5, 6),
        ):
            result = Round(
                self.vault.another(), [source],
                last=[path for path, _ in report.failed],
            ).run()
        self.assertEqual(
            result.folders[0].report.done,
            ["docs/f003", "docs/f004", "docs/f005"],
        )

    def test_replaced_files_are_deleted_with_one_call(self):
        source = self.docs(5)
        self.vault.upload_part(source)
        for path in source.iterdir():
            path.write_bytes(b"changed")
        with patch.object(Remote, "delete") as single:
            self.vault.upload_part(source)
        self.assertFalse(any(
            call.args[0].startswith("objects/")
            for call in single.call_args_list
        ))
        self.assertEqual(len(self.cloud_object_names()), 5)

    def test_a_cloud_that_is_gone_ends_it_at_once(self):
        self.one_at_a_time()
        source = self.docs(3)
        sent = []

        def upload(_remote, _local, name, **_options):
            sent.append(name)
            broken.start()
            raise RemoteError("no answer")

        broken = patch.object(
            Remote, "names", side_effect=RemoteError("no answer")
        )
        try:
            with patch.object(Remote, "upload", upload):
                with self.assertRaises(RemoteError):
                    self.vault.upload_part(source)
        finally:
            broken.stop()
        self.assertEqual(len(sent), 1)

    def test_a_normal_upload_still_stops_at_a_refused_file(self):
        with self.refusing(2), self.assertRaises(RemoteError):
            self.vault.upload(self.docs(3))
        self.assertEqual(self.stored(), [])

    def test_unfinished_parts_are_deleted_with_one_call(self):
        source = self.docs(5)
        calls = []
        real = Remote.delete_many

        def many(remote, folder, names, *args):
            calls.append(len(names))
            return real(remote, folder, names, *args)

        with (
            patch.object(Vault, "_send_index", side_effect=RemoteError("x")),
            patch.object(Remote, "delete_many", many),
        ):
            with self.assertRaises(RemoteError):
                self.vault.upload_part(source)
        self.assertEqual(calls, [5])
        self.assertEqual(self.cloud_object_names(), [])

    def test_files_that_would_always_be_sent_are_skipped(self):
        source = self.docs()
        with patch.object(vault_module, "is_reliable", return_value=False):
            report = self.vault.upload_part(source)
        self.assertEqual(report.done, [])
        self.assertEqual(len(report.skipped), 4)
        self.assertEqual(self.stored(), [])


class ManyChangesTestCase(RoundBase):
    """Many changed files are not sent without a question."""

    def change(self, source, number):
        """Change ``number`` files as an encrypting virus does."""
        for path in sorted(source.iterdir())[:number]:
            path.write_bytes(b"damaged!")

    def test_limits(self):
        for total, changed, stops in (
            (19, 19, False), (20, 20, True), (80, 20, True),
            (81, 20, False), (90, 23, True),
        ):
            with self.subTest(total=total, changed=changed):
                source = self.docs(total, f"d{total}")
                self.vault.upload_part(source)
                self.change(source, changed)
                before = self.cloud_snapshot()
                if not stops:
                    done = self.vault.upload_part(source).done
                    self.assertEqual(len(done), changed)
                    continue
                with self.assertRaises(ManyChangesError) as caught:
                    self.vault.upload_part(source)
                self.assertEqual(
                    (caught.exception.changed, caught.exception.known),
                    (changed, total),
                )
                self.assertEqual(self.cloud_snapshot(), before)

    def test_very_many_are_always_too_many(self):
        source = self.docs(90)
        self.vault.upload_part(source)
        self.change(source, 21)
        with patch.object(vault_module, "_MANY_ALWAYS", 21):
            with self.assertRaises(ManyChangesError):
                self.vault.upload_part(source)

    def test_allowed(self):
        source = self.docs(20)
        self.vault.upload_part(source)
        self.change(source, 20)
        self.assertEqual(
            len(self.vault.upload_part(source, many=True).done), 20
        )
        self.assertEqual(self.vault.upload_part(source).done, [])

    def test_same_size_and_time_but_other_content(self):
        source = self.docs(20)
        self.vault.upload_part(source)
        for path in source.iterdir():
            info = path.stat()
            path.write_bytes(b"x" * info.st_size)
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        with self.assertRaises(ManyChangesError):
            self.vault.upload_part(source)

    def test_new_files_do_not_count(self):
        source = self.docs(20)
        self.vault.upload_part(source)
        self.make_tree(source, {f"new{i}": b"n" for i in range(100)})
        self.assertEqual(len(self.vault.upload_part(source).done), 100)

    def test_without_a_record_the_same_files_do_not_count(self):
        source = self.docs(25)
        self.vault.upload_part(source)
        self.record_path.unlink()
        self.assertEqual(len(self.vault.upload_part(source).done), 25)
        self.record_path.unlink()
        self.change(source, 20)
        with self.assertRaises(ManyChangesError):
            self.vault.upload_part(source)

    def test_it_also_stops_between_parts(self):
        source = self.docs(30)
        self.vault.upload_part(source)
        self.make_tree(source, {"a_new": b"n"})
        self.parts()
        self.change(source, 3)
        report = self.vault.upload_part(source)
        self.assertTrue(report.more)
        self.change(source, 31)
        with self.assertRaises(ManyChangesError):
            self.vault.upload_part(source, leave=report.done)

    def test_damage_during_an_upload(self):
        # Else the damage could also come while a file is encrypted.
        self.one_at_a_time()
        source = self.docs(20)
        self.vault.upload_part(source)
        self.make_tree(source, {"a_new": b"n"})
        before = self.stored()
        real = Remote.upload

        def damaged(remote, local, name, **options):
            if name.startswith("objects/"):
                self.change(source, 21)
            return real(remote, local, name, **options)

        with patch.object(Remote, "upload", damaged):
            with self.assertRaises(ManyChangesError):
                self.vault.upload_part(source)
        self.assertEqual(self.stored(), before)
        self.assertEqual(len(self.cloud_object_names()), 20)
        for path in source.iterdir():
            path.write_bytes(b"damaged again")
        with patch.object(Remote, "upload", damaged):
            report = self.vault.upload_part(source, many=True)
        self.assertEqual(len(report.done), 21)

    def test_files_deleted_during_an_upload_do_not_count(self):
        source = self.docs(30)
        self.vault.upload_part(source)
        self.make_tree(source, {"a_new": b"n"})
        real = Remote.upload

        def deleting(remote, local, name, **options):
            for path in sorted(source.iterdir())[1:26]:
                path.unlink()
            return real(remote, local, name, **options)

        with patch.object(Remote, "upload", deleting):
            report = self.vault.upload_part(source)
        self.assertEqual(report.done, ["docs/a_new"])
        self.assertEqual(len(self.stored()), 31)

    def test_a_normal_upload_does_not_ask(self):
        source = self.docs(20)
        self.vault.upload(source)
        self.change(source, 20)
        self.assertEqual(len(self.vault.upload(source).done), 20)


class RoundTestCase(RoundBase):
    """One round over all chosen folders."""

    def round(self, *folders, allowed=()):
        """Return a round with an own access to the vault."""
        return Round(self.vault.another(), folders, allowed)

    def test_folders_and_listing(self):
        first, second = self.docs(3), self.docs(2, "photos")
        result = self.round(first, second).run()
        self.assertIsNone(result.error)
        self.assertEqual(
            [len(item.report.done) for item in result.folders], [3, 2]
        )
        self.assertEqual(
            [e.path for e in result.listing.files], self.stored()
        )
        before = self.cloud_snapshot()
        result = self.round(first, second).run()
        self.assertIsNone(result.listing)
        self.assertEqual(self.cloud_snapshot(), before)

    def test_deleted_files_stay_in_the_vault(self):
        source = self.docs(3)
        self.round(source).run()
        for path in source.iterdir():
            path.unlink()
        self.assertIsNone(self.round(source).run().error)
        source.rmdir()
        (item,) = self.round(source).run().folders
        self.assertEqual(item.problem, "Not found")
        self.assertEqual(len(self.stored()), 3)

    def test_parts_are_put_together(self):
        self.parts()
        source = self.docs(4)
        (source / "f001").chmod(0)
        if os.access(source / "f001", os.R_OK):
            self.skipTest("this user can read everything")
        (source / "link").symlink_to("f000")
        result = self.round(source).run()
        report = result.folders[0].report
        self.assertEqual(
            report.done, ["docs/f000", "docs/f002", "docs/f003"]
        )
        self.assertEqual([p for p, _ in report.failed], ["docs/f001"])
        self.assertEqual([p for p, _ in report.skipped], ["docs/link"])

    def test_files_that_always_change_are_sent_once(self):
        self.parts()
        source = self.docs(3)
        real = Vault.upload_part
        calls = []

        def busy(vault, *args, **options):
            self.assertLess(len(calls), 5, "it never ends")
            calls.append(1)
            for number, path in enumerate(sorted(source.iterdir())):
                path.write_bytes(b"%d %d" % (len(calls), number))
            return real(vault, *args, **options)

        with patch.object(Vault, "upload_part", busy):
            result = self.round(source).run()
        self.assertIsNone(result.error)
        self.assertEqual(len(result.folders[0].report.done), 3)
        self.assertEqual(len(calls), 3)

    def test_one_bad_folder_does_not_stop_the_others(self):
        many = self.docs(20, "many")
        good = self.docs(1, "good")
        self.round(many).run()
        for path in many.iterdir():
            path.write_bytes(b"damaged!")
        inside = self.vault_dir / "own"
        inside.mkdir()
        link = self.root / "home" / "link"
        link.symlink_to(good)
        result = self.round(many, inside, link, good).run()
        self.assertIsNone(result.error)
        first, second, third, last = result.folders
        self.assertEqual(first.changes.changed, 20)
        self.assertEqual(
            second.problem, "Source is inside the vault folder"
        )
        self.assertEqual(third.problem, "Not found")
        self.assertEqual(last.report.done, ["good/f000"])
        result = self.round(many, allowed=[many]).run()
        self.assertEqual(len(result.folders[0].report.done), 20)

    def test_the_cloud_does_not_answer(self):
        source = self.docs(2)
        with patch.object(
            Remote, "names", side_effect=RemoteError("no answer")
        ):
            result = self.round(source, self.docs(1, "other")).run()
        self.assertIsInstance(result.error, RemoteError)
        self.assertEqual(len(result.folders), 1)
        self.assertFalse(result.folders[0].finished)

    def test_vault_in_use(self):
        with self.vault._locked():
            result = self.round(self.docs()).run()
        self.assertIsInstance(result.error, VaultBusyError)

    def test_cancel_before_and_between(self):
        source = self.docs(4)
        early = self.round(source)
        early.cancel()
        self.assertIsInstance(early.run().error, CancelledError)
        self.assertEqual(self.stored(), [])

        self.parts()
        real = Vault.upload_part
        run = self.round(source)

        def once(vault, *args, **options):
            report = real(vault, *args, **options)
            run.cancel()
            return report

        with patch.object(Vault, "upload_part", once):
            result = run.run()
        self.assertIsInstance(result.error, CancelledError)
        self.assertEqual(len(self.stored()), 1)

    def test_cancel_during_a_part(self):
        source = self.docs(3)
        run = self.round(source)
        real = Remote.upload

        def slow(remote, local, name, **options):
            result = real(remote, local, name, **options)
            if len(self.cloud_object_names()) >= 2:
                run.cancel()
            return result

        with patch.object(Remote, "upload", slow):
            result = run.run()
        self.assertIsInstance(result.error, CancelledError)
        self.assertEqual(self.stored(), [])
        self.assertEqual(self.cloud_object_names(), [])

    def test_cancel_from_another_thread(self):
        with patch.dict(os.environ, {"RCLONE_BWLIMIT": "10k"}):
            source = self.make_tree(
                self.root / "home/big", {"a": b"x" * 5_000_000}
            )
            run = self.round(source)
            threading.Timer(0.8, run.cancel).start()
            result = run.run()
        self.assertIsInstance(result.error, CancelledError)
        self.assertEqual(self.stored(), [])
        self.assertIsNone(run.latest)


class StoppedPartsTestCase(RoundBase):
    """Whatever was saved before the program dies is there."""

    def test_killed_at_each_step(self):
        source = self.docs(3)
        self.parts()
        run_stopped = test_delete.StoppedDeleteTestCase.run_stopped
        saved = self.root / "saved"
        shutil.copytree(self.vault_dir, saved / "vault")
        shutil.copytree(self.cloud_dir, saved / "cloud")
        counts = []
        for stop_at in range(1, 200):
            for name, place in (
                ("vault", self.vault_dir), ("cloud", self.cloud_dir)
            ):
                shutil.rmtree(place)
                shutil.copytree(saved / name, place)
            vault = self.vault.another()
            vault.delete = lambda _chosen: Round(vault, [source]).run()
            stopped = run_stopped(self, vault, None, stop_at, True)
            with self.subTest(stop_at=stop_at):
                counts.append(len(vault.list_files()))
                self.assertEqual(vault.warnings, [])
                result = Round(vault, [source]).run()
                self.assertIsNone(result.error)
                self.assertEqual(len(self.stored()), 3)
            if not stopped:
                break
        self.assertFalse(stopped)
        self.assertEqual(counts, sorted(counts))
        self.assertEqual(set(counts), {0, 1, 2, 3})


if __name__ == "__main__":
    unittest.main()
