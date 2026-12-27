"""Tests for created folders in a vault."""

import json
import os
import shutil
import time
import unittest
from unittest.mock import patch

from cloudvault.container import decrypt_file
from cloudvault.control import Control
from cloudvault.errors import (
    CancelledError,
    UnsafePathError,
    VaultStateError,
)
from cloudvault.index import index_key
from cloudvault.vault import (
    choose,
    create_vault,
    open_vault,
    recover_vault,
)

from tests import test_delete
from tests.test_vault import VaultTestCase


def failed_paths(report):
    return {path for path, _reason in report.failed}


class ListingTestCase(VaultTestCase):
    def test_list_all_sorted_files_and_folders(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("b.txt", b"b"))
        vault.upload(self.write_source("a.txt", b"a"))
        vault.create_folder("zeta")
        vault.create_folder("alpha/beta")

        listing = vault.list_all()

        self.assertEqual(
            [entry.path for entry in listing.files], ["a.txt", "b.txt"]
        )
        self.assertEqual(
            listing.folders, ["alpha", "alpha/beta", "zeta"]
        )
        self.assertEqual(
            [entry.path for entry in vault.list_files()],
            ["a.txt", "b.txt"],
        )

    def test_empty_folders(self):
        self.create()
        vault = self.open_it()
        vault.create_folder("a/b")
        vault.create_folder("empty")
        vault.create_folder("withfile")
        vault.upload(
            self.write_source("x.txt", b"x"),
            stored_as="withfile/x.txt",
        )

        self.assertEqual(
            vault.list_all().empty_folders(), ["a", "a/b", "empty"]
        )

    def test_list_all_cancelled(self):
        self.create()
        vault = self.open_it()
        control = Control()
        control.cancel()
        with self.assertRaises(CancelledError):
            vault.list_all(control=control)


class CreateFolderTestCase(VaultTestCase):
    def test_create_folder_creates_parents_and_one_index(self):
        self.create()
        vault = self.open_it()
        before_objects = self.cloud_object_names()

        listing = vault.create_folder("photos/2026")

        self.assertEqual(listing.folders, ["photos", "photos/2026"])
        self.assertEqual(listing.files, [])
        self.assertEqual(self.cloud_object_names(), before_objects)
        self.assertEqual(
            self.cloud_index_names(),
            ["000000000001.cvlt", "000000000002.cvlt"],
        )
        self.assert_work_empty()

    def test_create_folder_returns_new_listing_with_files(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("a.txt", b"a"))
        listing = vault.create_folder("docs")
        self.assertEqual([e.path for e in listing.files], ["a.txt"])
        self.assertEqual(listing.folders, ["docs"])

    def test_create_existing_folder_is_value_error(self):
        self.create()
        vault = self.open_it()
        vault.create_folder("photos")
        before = self.cloud_snapshot()
        with self.assertRaises(ValueError):
            vault.create_folder("photos")
        self.assertEqual(self.cloud_snapshot(), before)

    def test_create_folder_implied_by_file_is_value_error(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("x.txt", b"x"),
                     stored_as="docs/x.txt")
        before = self.cloud_snapshot()
        with self.assertRaises(ValueError):
            vault.create_folder("docs")
        self.assertEqual(self.cloud_snapshot(), before)

    def test_create_folder_at_file_path_is_value_error(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("a.txt", b"a"))
        before = self.cloud_snapshot()
        with self.assertRaises(ValueError):
            vault.create_folder("a.txt")
        self.assertEqual(self.cloud_snapshot(), before)

    def test_create_folder_below_file_is_value_error(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("a.txt", b"a"))
        before = self.cloud_snapshot()
        with self.assertRaises(ValueError):
            vault.create_folder("a.txt/sub")
        self.assertEqual(self.cloud_snapshot(), before)

    def test_unsafe_paths(self):
        self.create()
        vault = self.open_it()
        before = self.cloud_snapshot()
        for path in ("", "a//b", "../x", "/x"):
            with self.subTest(path=path):
                with self.assertRaises(UnsafePathError):
                    vault.create_folder(path)
        self.assertEqual(self.cloud_snapshot(), before)

    def test_create_folder_cancelled(self):
        self.create()
        vault = self.open_it()
        before = self.cloud_snapshot()
        control = Control()
        control.cancel()
        with self.assertRaises(CancelledError):
            vault.create_folder("photos", control=control)
        self.assertEqual(self.cloud_snapshot(), before)


class UploadIntoTestCase(VaultTestCase):
    def test_upload_into_created_folder(self):
        self.create()
        vault = self.open_it()
        vault.create_folder("photos/2026")
        source = self.write_source("pic.jpg", b"pic")

        report = vault.upload(source, into="photos/2026")

        self.assertEqual(report.done, ["photos/2026/pic.jpg"])
        self.assertEqual(
            [e.path for e in vault.list_files()],
            ["photos/2026/pic.jpg"],
        )

    def test_other_upload_keeps_created_folders(self):
        self.create()
        vault = self.open_it()
        vault.create_folder("photos")
        vault.upload(self.write_source("a.txt", b"a"))
        self.assertEqual(vault.list_all().folders, ["photos"])

    def test_upload_named_like_created_folder_fails(self):
        self.create()
        vault = self.open_it()
        vault.create_folder("photos")
        before_indexes = self.cloud_index_names()

        report = vault.upload(self.write_source("photos", b"pic"))

        self.assertEqual(report.done, [])
        self.assertIn("photos", failed_paths(report))
        self.assertEqual(vault.list_all().folders, ["photos"])
        self.assertEqual(self.cloud_index_names(), before_indexes)

    def test_upload_into_cancelled(self):
        self.create()
        vault = self.open_it()
        vault.create_folder("photos")
        before = self.cloud_snapshot()
        control = Control()
        control.cancel()
        with self.assertRaises(CancelledError):
            vault.upload(
                self.write_source("a.txt", b"a"),
                into="photos",
                control=control,
            )
        self.assertEqual(self.cloud_snapshot(), before)


class DeleteFoldersTestCase(VaultTestCase):
    def test_delete_created_folder(self):
        self.create()
        vault = self.open_it()
        vault.create_folder("b")
        vault.create_folder("a")

        report = vault.delete([], folders=["b", "a"])

        self.assertEqual(report.folders, ["a", "b"])
        self.assertEqual(vault.list_all().folders, [])

    def test_delete_files_keeps_created_folder(self):
        self.create()
        vault = self.open_it()
        vault.create_folder("docs")
        vault.upload(self.write_source("a.txt", b"a"),
                     stored_as="docs/a.txt")

        report = vault.delete(vault.list_files())

        self.assertEqual(report.folders, [])
        self.assertEqual(vault.list_all().folders, ["docs"])

    def test_delete_folder_no_longer_present(self):
        self.create()
        vault = self.open_it()
        vault.create_folder("docs")
        vault.delete([], folders=["docs"])
        before = self.cloud_snapshot()
        with self.assertRaises(VaultStateError):
            vault.delete([], folders=["docs"])
        self.assertEqual(self.cloud_snapshot(), before)

    def test_delete_never_created_folder(self):
        self.create()
        vault = self.open_it()
        before = self.cloud_snapshot()
        with self.assertRaises(VaultStateError):
            vault.delete([], folders=["nope"])
        self.assertEqual(self.cloud_snapshot(), before)

    def test_delete_no_entries_and_no_folders(self):
        self.create()
        vault = self.open_it()
        before = self.cloud_snapshot()
        with self.assertRaises(ValueError):
            vault.delete([])
        self.assertEqual(self.cloud_snapshot(), before)

    def test_delete_files_and_folders_together(self):
        self.create()
        vault = self.open_it()
        vault.create_folder("docs")
        vault.create_folder("empty")
        vault.upload(self.write_source("a.txt", b"a"),
                     stored_as="docs/a.txt")

        report = vault.delete(
            vault.list_files(), folders=["empty", "docs"]
        )

        self.assertEqual(report.done, ["docs/a.txt"])
        self.assertEqual(report.folders, ["docs", "empty"])
        self.assertEqual(vault.list_all().folders, [])


class ChooseTestCase(VaultTestCase):
    def setUp(self):
        super().setUp()
        self.create()
        self.vault = self.open_it()
        self.vault.upload(self.write_source("a.txt", b"a"),
                          stored_as="docs/a.txt")
        self.vault.upload(self.write_source("b.txt", b"b"),
                          stored_as="docs/sub/b.txt")
        self.vault.upload(self.write_source("top.txt", b"top"))
        self.vault.create_folder("docs/empty")
        self.vault.create_folder("other")
        self.listing = self.vault.list_all()

    def test_choose_none_is_all(self):
        result = choose(self.listing, None)
        self.assertEqual(result.files, self.listing.files)
        self.assertEqual(result.folders, self.listing.folders)

    def test_choose_file_and_folder(self):
        result = choose(self.listing, ["docs/a.txt"])
        self.assertEqual([e.path for e in result.files], ["docs/a.txt"])
        self.assertEqual(result.folders, [])
        result = choose(self.listing, ["docs"])
        self.assertEqual(
            [e.path for e in result.files],
            ["docs/a.txt", "docs/sub/b.txt"],
        )
        self.assertEqual(result.folders, ["docs/empty"])

    def test_choose_created_folder_exact(self):
        result = choose(self.listing, ["other"])
        self.assertEqual(result.files, [])
        self.assertEqual(result.folders, ["other"])

    def test_choose_empty_list_is_value_error(self):
        with self.assertRaises(ValueError):
            choose(self.listing, [])

    def test_choose_unmatched_is_value_error(self):
        with self.assertRaises(ValueError):
            choose(self.listing, ["no/such"])
        with self.assertRaises(ValueError):
            choose(self.listing, ["top.txt", "nope"])


class RestoreFoldersTestCase(VaultTestCase):
    def test_restore_creates_empty_folders(self):
        self.create()
        vault = self.open_it()
        vault.create_folder("empty/nested")
        vault.upload(self.write_source("a.txt", b"a"))
        destination = self.root / "restored"

        report = vault.restore(destination)

        self.assertEqual(report.done, ["a.txt"])
        self.assertEqual(report.folders, ["empty", "empty/nested"])
        self.assertTrue((destination / "empty" / "nested").is_dir())
        self.assertEqual((destination / "a.txt").read_bytes(), b"a")

    def test_restore_into_existing_folder_is_fine(self):
        self.create()
        vault = self.open_it()
        vault.create_folder("empty")
        destination = self.root / "restored"
        vault.restore(destination)
        report = vault.restore(destination)
        self.assertEqual(report.folders, ["empty"])
        self.assertTrue((destination / "empty").is_dir())

    def test_restore_file_in_the_way_is_failed(self):
        self.create()
        vault = self.open_it()
        vault.create_folder("docs")
        destination = self.root / "restored"
        destination.mkdir()
        (destination / "docs").write_bytes(b"blocker")

        report = vault.restore(destination)

        self.assertIn("docs", failed_paths(report))
        self.assertNotIn("docs", report.folders)
        self.assertEqual((destination / "docs").read_bytes(), b"blocker")

    def test_restore_symlink_in_the_way_is_failed(self):
        self.create()
        vault = self.open_it()
        vault.create_folder("docs")
        destination = self.root / "restored"
        destination.mkdir()
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        os.symlink(elsewhere, destination / "docs")

        report = vault.restore(destination)

        self.assertIn("docs", failed_paths(report))
        self.assertNotIn("docs", report.folders)
        self.assertTrue((destination / "docs").is_symlink())
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_restore_cancelled(self):
        self.create()
        vault = self.open_it()
        vault.create_folder("docs")
        destination = self.root / "restored"
        control = Control()
        control.cancel()
        with self.assertRaises(CancelledError):
            vault.restore(destination, control=control)
        self.assertFalse(destination.exists())


class RecoverFoldersTestCase(VaultTestCase):
    def test_recover_sees_created_folders(self):
        code = self.create()
        vault = self.open_it()
        vault.create_folder("photos/2026")
        vault.upload(self.write_source("a.txt", b"a"))

        second_folder = self.root / "vault2"
        recover_vault(
            second_folder, str(self.cloud_dir), code,
            self.passphrase, params=self.params,
        )
        second = open_vault(second_folder, self.passphrase)

        self.assertEqual(
            second.list_all().folders, ["photos", "photos/2026"]
        )



class LimitsTestCase(VaultTestCase):
    """Names that a disk cannot store, and very deep folders."""

    def test_length_of_a_name(self):
        self.create()
        vault = self.open_it()
        before = self.cloud_snapshot()
        for name in ("x" * 256, "\u5199" * 86, "a/" + "x" * 256 + "/b"):
            with self.assertRaisesRegex(ValueError, "too long"):
                vault.create_folder(name)
        self.assertEqual(self.cloud_snapshot(), before)
        longest = ["x" * 255, "\u5199" * 85]
        for name in longest:
            vault.create_folder(name)
            vault.upload(self.write_source("a", b"a"), into=name)
        report = vault.restore(self.root / "out")
        self.assertEqual((report.failed, report.folders), ([], longest))
        self.assertEqual(len(report.done), 2)

    def test_deep_folders_are_restored_fast(self):
        self.create()
        vault = self.open_it()
        vault.create_folder("/".join(["a"] * 1000))
        started = time.monotonic()
        report = vault.restore(self.root / "out")
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(len(report.folders), 1000)
        self.assertEqual(report.failed, [])

    def test_only_what_is_blocked_fails(self):
        self.create()
        vault = self.open_it()
        for name in ("a/b/c", "a/d", "e"):
            vault.create_folder(name)
        self.write_file(self.root / "out/a/b", b"in the way")
        report = vault.restore(self.root / "out")
        self.assertEqual([p for p, _ in report.failed], ["a/b", "a/b/c"])
        self.assertEqual(report.folders, ["a", "a/d", "e"])


class StoppedCreateTestCase(VaultTestCase):
    """The vault stays whole wherever making a folder stops."""

    prepare = test_delete.StoppedDeleteTestCase.prepare
    run_stopped = test_delete.StoppedDeleteTestCase.run_stopped

    def test_killed_while_creating(self):
        vault, _chosen = self.prepare()
        saved = self.root / "saved"
        shutil.copytree(self.vault_dir, saved / "vault")
        shutil.copytree(self.cloud_dir, saved / "cloud")
        create = vault.create_folder
        outcomes = []
        for stop_at in range(1, 100):
            for name, place in (
                ("vault", self.vault_dir), ("cloud", self.cloud_dir)
            ):
                shutil.rmtree(place)
                shutil.copytree(saved / name, place)
            with patch.object(vault, "delete", lambda _chosen: create("n")):
                stopped = self.run_stopped(vault, None, stop_at, True)
            with self.subTest(stop_at=stop_at):
                listing = vault.list_all()
                self.assertEqual(vault.warnings, [])
                self.assertEqual(len(listing.files), 4)
                outcomes.append(len(listing.folders))
                if not listing.folders:
                    vault.create_folder("n")
                self.assertEqual(vault.list_all().folders, ["n"])
            if not stopped:
                break
        self.assertFalse(stopped)
        self.assertEqual(outcomes, sorted(outcomes))
        self.assertEqual(set(outcomes), {0, 1})


class OlderVersionTestCase(VaultTestCase):
    """Only vaults with created folders need the new index."""

    def version(self, vault):
        """Return the version of the newest index."""
        newest = max((self.cloud_dir / "index").iterdir())
        plain = self.root / "plain"
        decrypt_file(
            newest, plain, index_key(vault.master_key), overwrite=True
        )
        return json.loads(plain.read_bytes())["version"]

    def test_unknown_unreadable_index(self):
        """Such as one of a CloudVault that is newer than this one."""
        self.create()
        vault = self.open_it()
        (self.cloud_dir / "index/000000000009.cvlt").write_bytes(b"x")
        before = self.cloud_snapshot()
        with self.assertRaises(VaultStateError):
            vault.create_folder("new")
        self.assertEqual(self.cloud_snapshot(), before)

    def test_version_of_the_index(self):
        self.create()
        vault = self.open_it()
        self.assertEqual(self.version(vault), 1)
        vault.upload(self.write_source("a", b"a"))
        self.assertEqual(self.version(vault), 1)
        vault.create_folder("new")
        self.assertEqual(self.version(vault), 2)
        vault.upload(self.write_source("b", b"b"))
        self.assertEqual(self.version(vault), 2)
        vault.delete([], ["new"])
        self.assertEqual(self.version(vault), 1)


if __name__ == "__main__":
    unittest.main()
