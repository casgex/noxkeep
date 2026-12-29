"""Tests for noxkeep.vault, using local folders as the rclone target.

The real rclone program is used, exactly as in the remote tests.
``RCLONE_CONFIG`` is always pointed at an empty file in the temporary
directory, so no real cloud account is ever touched.
"""

import fcntl
import json
import os
import re
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from noxkeep.errors import (
    KeyFileError,
    RemoteError,
    TamperedError,
    VaultError,
    VaultStateError,
)
from noxkeep.keys import KdfParams
from noxkeep.remote import Remote
from noxkeep.vault import create_vault, open_vault, recover_vault

# Fast enough for tests; the production default is never used here.
FAST_PARAMS = KdfParams(memory_kib=64, iterations=1, lanes=1)
HEX32 = re.compile(r"^[0-9a-f]{32}$")


def local_file_id(path):
    """File id of an encrypted file: bytes 5 to 20, as hex."""
    data = path.read_bytes()
    assert len(data) >= 21
    return data[5:21].hex()


class VaultTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

        config = self.root / "rclone.conf"
        config.write_bytes(b"")
        patcher = patch.dict(os.environ, {"RCLONE_CONFIG": str(config)})
        patcher.start()
        # Registered after the TemporaryDirectory cleanup, so (LIFO) the
        # environment is restored before the directory is removed.
        self.addCleanup(patcher.stop)

        self.cloud_dir = self.root / "cloud"
        self.cloud_dir.mkdir()
        self.vault_dir = self.root / "vault"
        self.passphrase = "test-passphrase-123"
        self.params = FAST_PARAMS

    # -- helpers ---------------------------------------------------------

    def create(self, folder=None, cloud=None, passphrase=None):
        return create_vault(
            self.vault_dir if folder is None else folder,
            str(self.cloud_dir if cloud is None else cloud),
            self.passphrase if passphrase is None else passphrase,
            params=self.params,
        )

    def open_it(self, folder=None, passphrase=None):
        return open_vault(
            self.vault_dir if folder is None else folder,
            self.passphrase if passphrase is None else passphrase,
        )

    def write_file(self, path, data, mtime_ns=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if mtime_ns is not None:
            os.utime(path, ns=(mtime_ns, mtime_ns))
        return path

    def write_source(self, relative, data, mtime_ns=None):
        return self.write_file(
            self.root / "sources" / relative, data, mtime_ns
        )

    def make_tree(self, base, files):
        for relative, data in files.items():
            self.write_file(base / relative, data)
        return base

    def read_json(self, path):
        return json.loads(path.read_text(encoding="ascii"))

    def assert_mode(self, path, expected):
        self.assertEqual(
            stat.S_IMODE(os.lstat(path).st_mode),
            expected,
            f"mode of {path}",
        )

    def assert_work_empty(self, folder=None):
        work = (self.vault_dir if folder is None else folder) / "work"
        self.assertTrue(work.is_dir(), f"{work} is not a directory")
        self.assertEqual(list(work.iterdir()), [])

    def cloud_index_names(self, cloud=None):
        folder = (self.cloud_dir if cloud is None else cloud) / "index"
        if not folder.is_dir():
            return []
        return sorted(p.name for p in folder.iterdir() if p.is_file())

    def cloud_object_names(self, cloud=None):
        folder = (self.cloud_dir if cloud is None else cloud) / "objects"
        if not folder.is_dir():
            return []
        return sorted(p.name for p in folder.iterdir() if p.is_file())

    def cloud_snapshot(self, cloud=None):
        cloud = self.cloud_dir if cloud is None else cloud
        result = {}
        for path in sorted(cloud.rglob("*")):
            if path.is_file() and not path.is_symlink():
                result[str(path.relative_to(cloud))] = path.read_bytes()
        return result

    def make_uploaded_tree(self):
        """Create a vault with docs/a.txt, docs/sub/b.txt and top.txt."""
        self.create()
        vault = self.open_it()
        source = self.make_tree(
            self.root / "sources" / "tree",
            {
                "docs/a.txt": b"alpha",
                "docs/sub/b.txt": b"beta",
                "top.txt": b"top",
            },
        )
        report = vault.upload(source)
        self.assertEqual(report.failed, [])
        self.assertEqual(report.skipped, [])
        return vault, source


class CreateAndOpenTestCase(VaultTestCase):
    def test_create_layout_modes_and_config(self):
        code = self.create()

        self.assertIsInstance(code, str)
        self.assertTrue(code)

        self.assert_mode(self.vault_dir, 0o700)
        self.assert_mode(self.vault_dir / "vault.key", 0o600)
        self.assert_mode(self.vault_dir / "config.json", 0o600)
        self.assert_mode(self.vault_dir / "state.json", 0o600)
        self.assert_mode(self.vault_dir / "work", 0o700)

        config = self.read_json(self.vault_dir / "config.json")
        self.assertEqual(config["format"], "cloudvault-config")
        self.assertEqual(config["version"], 1)
        self.assertEqual(config["remote"], str(self.cloud_dir))
        self.assertRegex(config["vault_id"], HEX32)

        state = self.read_json(self.vault_dir / "state.json")
        self.assertEqual(state["format"], "cloudvault-state")
        self.assertEqual(state["version"], 1)
        self.assertEqual(state["generation"], 1)
        self.assertRegex(state["index_id"], HEX32)
        self.assertEqual(
            state["index_id"],
            local_file_id(
                self.cloud_dir / "index" / "000000000001.cvlt"
            ),
        )

        self.assertEqual(self.cloud_index_names(), ["000000000001.cvlt"])
        self.assertEqual(self.cloud_object_names(), [])
        self.assert_work_empty()

        vault = self.open_it()
        self.assertEqual(vault.list_files(), [])
        self.assert_work_empty()

    def test_create_in_preexisting_empty_folder(self):
        self.vault_dir.mkdir()
        code = self.create()
        self.assertTrue(code)
        self.assertTrue((self.vault_dir / "vault.key").is_file())
        self.assertEqual(self.open_it().list_files(), [])

    def test_create_refuses_nonempty_folder(self):
        self.vault_dir.mkdir()
        sentinel = self.vault_dir / "keep-me.txt"
        sentinel.write_bytes(b"keep")

        with self.assertRaises(VaultStateError):
            self.create()

        self.assertEqual(sentinel.read_bytes(), b"keep")
        self.assertFalse((self.vault_dir / "vault.key").exists())

    def test_create_refuses_nonempty_cloud_and_leaves_nothing_behind(self):
        (self.cloud_dir / "junk.txt").write_bytes(b"junk")

        with self.assertRaises(VaultStateError):
            self.create()

        self.assertFalse(self.vault_dir.exists())

    def test_create_refuses_nonempty_cloud_leaves_empty_folder(self):
        self.vault_dir.mkdir()
        (self.cloud_dir / "junk.txt").write_bytes(b"junk")

        with self.assertRaises(VaultStateError):
            self.create()

        self.assertTrue(self.vault_dir.is_dir())
        self.assertEqual(list(self.vault_dir.iterdir()), [])

    def test_open_with_wrong_passphrase(self):
        self.create()
        with self.assertRaises(KeyFileError):
            self.open_it(passphrase="definitely-the-wrong-passphrase")

    def test_open_missing_folder(self):
        with self.assertRaises(VaultStateError):
            self.open_it(folder=self.root / "no-such-vault")

    def test_open_missing_config(self):
        self.create()
        (self.vault_dir / "config.json").unlink()
        with self.assertRaises(VaultStateError):
            self.open_it()

    def test_open_damaged_config(self):
        self.create()
        (self.vault_dir / "config.json").write_bytes(b"not json")
        with self.assertRaises(VaultStateError):
            self.open_it()


class UploadTestCase(VaultTestCase):
    def test_upload_single_file(self):
        self.create()
        vault = self.open_it()
        mtime_ns = 1600000000123456789
        source = self.write_source(
            "hello.txt", b"hello vault", mtime_ns=mtime_ns
        )

        report = vault.upload(source)

        self.assertEqual(report.done, ["hello.txt"])
        self.assertEqual(report.skipped, [])
        self.assertEqual(report.failed, [])
        self.assertEqual(vault.warnings, [])

        entries = vault.list_files()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.path, "hello.txt")
        self.assertEqual(entry.size, len(b"hello vault"))
        self.assertEqual(entry.mtime_ns, mtime_ns)
        self.assertRegex(entry.object_id, HEX32)
        self.assertEqual(self.cloud_object_names(), [entry.object_id + ".cvlt"])
        self.assertEqual(
            self.cloud_index_names(),
            ["000000000001.cvlt", "000000000002.cvlt"],
        )
        self.assert_work_empty()

    def test_upload_empty_file(self):
        self.create()
        vault = self.open_it()
        source = self.write_source("empty.txt", b"")

        report = vault.upload(source)
        self.assertEqual(report.done, ["empty.txt"])
        self.assertEqual(vault.list_files()[0].size, 0)

        destination = self.root / "restored"
        report = vault.restore(destination, path="empty.txt")
        self.assertEqual(report.done, ["empty.txt"])
        self.assertEqual((destination / "empty.txt").read_bytes(), b"")

    def test_upload_large_file_round_trip(self):
        self.create()
        vault = self.open_it()
        data = (bytes(range(256)) * 8192)[: 2 * 1024 * 1024]
        self.assertEqual(len(data), 2 * 1024 * 1024)
        source = self.write_source("large.bin", data)

        self.assertEqual(vault.upload(source).done, ["large.bin"])

        destination = self.root / "restored"
        vault.restore(destination, path="large.bin")
        self.assertEqual((destination / "large.bin").read_bytes(), data)

    def test_upload_odd_characters(self):
        self.create()
        vault = self.open_it()
        name = "café ☃ file!.txt"
        source = self.write_source(name, b"odd name")

        self.assertEqual(vault.upload(source).done, [name])

        destination = self.root / "restored"
        vault.restore(destination, path=name)
        self.assertEqual((destination / name).read_bytes(), b"odd name")

    def test_upload_folder_tree(self):
        self.create()
        vault = self.open_it()
        source = self.make_tree(
            self.root / "sources" / "tree",
            {
                "docs/a.txt": b"alpha",
                "docs/sub/b.txt": b"beta",
                "top.txt": b"top",
            },
        )
        (source / "empty-dir").mkdir()

        report = vault.upload(source)

        self.assertEqual(
            sorted(report.done),
            [
                "tree/docs/a.txt",
                "tree/docs/sub/b.txt",
                "tree/top.txt",
            ],
        )
        self.assertEqual(report.skipped, [])
        self.assertEqual(report.failed, [])
        self.assertEqual(
            [entry.path for entry in vault.list_files()],
            sorted(report.done),
        )
        self.assert_work_empty()

    def test_upload_stored_as_file(self):
        self.create()
        vault = self.open_it()
        source = self.write_source("original.txt", b"data")

        report = vault.upload(source, stored_as="custom/report.txt")

        self.assertEqual(report.done, ["custom/report.txt"])
        self.assertEqual(
            [entry.path for entry in vault.list_files()],
            ["custom/report.txt"],
        )

    def test_upload_stored_as_folder(self):
        self.create()
        vault = self.open_it()
        source = self.make_tree(
            self.root / "sources" / "input",
            {"a.txt": b"a", "sub/b.txt": b"b"},
        )

        report = vault.upload(source, stored_as="backup")

        self.assertEqual(
            sorted(report.done), ["backup/a.txt", "backup/sub/b.txt"]
        )

    def test_upload_again_replaces_content_and_deletes_old_object(self):
        self.create()
        vault = self.open_it()
        source = self.write_source("versioned.txt", b"version one")

        vault.upload(source)
        old_id = vault.list_files()[0].object_id
        self.assertTrue(
            (self.cloud_dir / "objects" / (old_id + ".cvlt")).exists()
        )

        source.write_bytes(b"version two!!")
        report = vault.upload(source)

        self.assertEqual(report.done, ["versioned.txt"])
        entries = vault.list_files()
        self.assertEqual(len(entries), 1)
        self.assertNotEqual(entries[0].object_id, old_id)
        self.assertEqual(entries[0].size, len(b"version two!!"))
        self.assertFalse(
            (self.cloud_dir / "objects" / (old_id + ".cvlt")).exists()
        )
        self.assertTrue(
            (self.cloud_dir / "objects" / (entries[0].object_id + ".cvlt"))
            .exists()
        )
        self.assertEqual(
            self.cloud_index_names(),
            [
                "000000000002.cvlt",
                "000000000003.cvlt",
            ],
        )

        destination = self.root / "restored"
        vault.restore(destination, path="versioned.txt")
        self.assertEqual(
            (destination / "versioned.txt").read_bytes(), b"version two!!"
        )
        self.assert_work_empty()

    def test_no_name_or_content_readable_in_cloud_and_no_key_file(self):
        self.create()
        vault = self.open_it()
        source = self.write_source(
            "secret-diary.txt", b"TOP-SECRET-CONTENT-98765"
        )
        vault.upload(source)

        key_bytes = (self.vault_dir / "vault.key").read_bytes()
        for path in sorted(self.cloud_dir.rglob("*")):
            if path.is_file():
                data = path.read_bytes()
                self.assertNotIn(b"secret-diary.txt", data)
                self.assertNotIn(b"TOP-SECRET-CONTENT-98765", data)
                self.assertNotIn(key_bytes, data)
                self.assertNotIn(path.name, ("vault.key", "config.json", "state.json"))

    def test_upload_skips_links_pipes_and_temp_names_with_reasons(self):
        self.create()
        vault = self.open_it()

        external = self.root / "external"
        external.mkdir()
        (external / "secret.txt").write_bytes(b"external")

        mixed = self.root / "sources" / "mixed"
        self.write_file(mixed / "real.txt", b"real")
        os.symlink("real.txt", mixed / "link-file")
        os.symlink(external, mixed / "link-dir")
        os.mkfifo(mixed / "pipe")
        self.write_file(mixed / ".cloudvault-tmp-abc12345", b"temp")
        # Nine characters after the prefix: not a temporary name.
        self.write_file(mixed / ".cloudvault-tmp-abc123456", b"keep me")

        report = vault.upload(mixed)

        self.assertEqual(
            sorted(report.done),
            ["mixed/.cloudvault-tmp-abc123456", "mixed/real.txt"],
        )
        self.assertEqual(report.failed, [])
        self.assertEqual(
            {path for path, _reason in report.skipped},
            {
                "mixed/link-file",
                "mixed/link-dir",
                "mixed/pipe",
                "mixed/.cloudvault-tmp-abc12345",
            },
        )
        for _path, reason in report.skipped:
            self.assertIsInstance(reason, str)
            self.assertTrue(reason)
        self.assertEqual(
            [entry.path for entry in vault.list_files()],
            sorted(report.done),
        )
        self.assert_work_empty()

    def test_upload_source_is_a_link(self):
        self.create()
        vault = self.open_it()

        target = self.write_source("target.txt", b"target")
        link = self.root / "sources" / "link.txt"
        os.symlink(target, link)
        with self.assertRaises(ValueError):
            vault.upload(link)

        folder = self.root / "sources" / "real-dir"
        folder.mkdir(parents=True)
        folder_link = self.root / "sources" / "dir-link"
        os.symlink(folder, folder_link)
        with self.assertRaises(ValueError):
            vault.upload(folder_link)

    def test_upload_missing_and_fifo_sources(self):
        self.create()
        vault = self.open_it()

        with self.assertRaises(ValueError):
            vault.upload(self.root / "sources" / "missing.txt")

        pipe = self.root / "sources" / "pipe"
        pipe.parent.mkdir(exist_ok=True)
        os.mkfifo(pipe)
        with self.assertRaises(ValueError):
            vault.upload(pipe)

    def test_upload_source_is_vault_folder(self):
        self.create()
        vault = self.open_it()
        with self.assertRaises(ValueError):
            vault.upload(self.vault_dir)

    def test_upload_source_inside_vault_folder(self):
        self.create()
        vault = self.open_it()
        inside = self.vault_dir / "inside.txt"
        inside.write_bytes(b"inside")
        try:
            with self.assertRaises(ValueError):
                vault.upload(inside)
        finally:
            inside.unlink(missing_ok=True)

    def test_upload_tree_containing_vault_and_cloud_folders(self):
        tree = self.root / "tree"
        tree.mkdir()
        vault_folder = tree / "vault"
        cloud_folder = tree / "cloud"
        cloud_folder.mkdir()
        self.write_file(tree / "outside.txt", b"outside")

        self.create(folder=vault_folder, cloud=cloud_folder)
        vault = self.open_it(folder=vault_folder)

        report = vault.upload(tree)

        self.assertEqual(report.done, ["tree/outside.txt"])
        self.assertEqual(report.failed, [])
        skipped_paths = [path for path, _reason in report.skipped]
        self.assertTrue(
            any(
                path == "tree/vault" or path.startswith("tree/vault/")
                for path in skipped_paths
            ),
            skipped_paths,
        )
        self.assertTrue(
            any(
                path == "tree/cloud" or path.startswith("tree/cloud/")
                for path in skipped_paths
            ),
            skipped_paths,
        )
        self.assertEqual(len(self.cloud_object_names(cloud_folder)), 1)
        self.assert_work_empty(folder=vault_folder)

    def test_folder_file_conflict_sends_nothing(self):
        self.create()
        vault = self.open_it()
        source = self.write_source("single.txt", b"single")
        vault.upload(source, stored_as="a")

        before = self.cloud_snapshot()
        before_indexes = self.cloud_index_names()

        conflict = self.make_tree(
            self.root / "sources" / "conflict-dir", {"x.txt": b"x"}
        )
        report = vault.upload(conflict, stored_as="a")
        self.assertEqual(report.done, [])
        self.assertEqual([p for p, _ in report.failed], ["a/x.txt"])
        self.assertEqual(self.cloud_snapshot(), before)
        self.assertEqual(self.cloud_index_names(), before_indexes)
        self.assert_work_empty()

        other = self.write_source("other.txt", b"other")
        report = vault.upload(other, stored_as="a/b.txt")
        self.assertEqual(report.done, [])
        self.assertEqual([p for p, _ in report.failed], ["a/b.txt"])
        self.assertEqual(self.cloud_snapshot(), before)
        self.assertEqual(self.cloud_index_names(), before_indexes)
        self.assertEqual([e.path for e in vault.list_files()], ["a"])
        self.assert_work_empty()

    @unittest.skipIf(os.geteuid() == 0, "root can read regardless of mode")
    def test_unreadable_file_fails_and_others_go_on(self):
        self.create()
        vault = self.open_it()
        folder = self.root / "sources" / "perm"
        good = self.write_file(folder / "good.txt", b"good")
        bad = self.write_file(folder / "bad.txt", b"bad")
        bad.chmod(0o000)
        try:
            report = vault.upload(folder)

            self.assertEqual(report.done, ["perm/good.txt"])
            self.assertEqual(
                {path for path, _reason in report.failed},
                {"perm/bad.txt"},
            )
            for _path, reason in report.failed:
                self.assertTrue(reason)
            self.assertEqual(
                [entry.path for entry in vault.list_files()],
                ["perm/good.txt"],
            )
            self.assert_work_empty()
        finally:
            bad.chmod(0o600)
        self.assertTrue(good.is_file())

    @unittest.skipIf(os.geteuid() == 0, "root can read regardless of mode")
    def test_unreadable_folder_is_failed(self):
        self.create()
        vault = self.open_it()
        folder = self.root / "sources" / "perm-parent"
        self.write_file(folder / "good.txt", b"good")
        self.write_file(folder / "locked" / "secret.txt", b"secret")
        (folder / "locked").chmod(0o000)
        try:
            report = vault.upload(folder)

            self.assertEqual(report.done, ["perm-parent/good.txt"])
            self.assertTrue(
                any(
                    path == "perm-parent/locked"
                    or path.startswith("perm-parent/locked/")
                    for path, _reason in report.failed
                ),
                report.failed,
            )
        finally:
            (folder / "locked").chmod(0o700)

    def test_upload_empty_folder_sends_nothing(self):
        self.create()
        vault = self.open_it()
        empty = self.root / "sources" / "empty-folder"
        empty.mkdir(parents=True)

        report = vault.upload(empty)

        self.assertEqual(report.done, [])
        self.assertEqual(report.skipped, [])
        self.assertEqual(report.failed, [])
        self.assertEqual(self.cloud_index_names(), ["000000000001.cvlt"])
        self.assertEqual(vault.list_files(), [])


class RestoreTestCase(VaultTestCase):
    def test_restore_everything(self):
        vault, _source = self.make_uploaded_tree()
        destination = self.root / "restore-all"

        report = vault.restore(destination)

        self.assertEqual(
            sorted(report.done),
            ["tree/docs/a.txt", "tree/docs/sub/b.txt", "tree/top.txt"],
        )
        self.assertEqual(report.skipped, [])
        self.assertEqual(report.failed, [])
        self.assertEqual((destination / "tree/docs/a.txt").read_bytes(), b"alpha")
        self.assertEqual(
            (destination / "tree/docs/sub/b.txt").read_bytes(), b"beta"
        )
        self.assertEqual((destination / "tree/top.txt").read_bytes(), b"top")
        self.assert_mode(destination, 0o700)
        self.assert_mode(destination / "tree", 0o700)
        self.assert_mode(destination / "tree/docs", 0o700)
        self.assert_work_empty()

    def test_restore_folder(self):
        vault, _source = self.make_uploaded_tree()
        destination = self.root / "restore-folder"

        report = vault.restore(destination, path="tree/docs")

        self.assertEqual(
            sorted(report.done),
            ["tree/docs/a.txt", "tree/docs/sub/b.txt"],
        )
        self.assertEqual(report.failed, [])
        self.assertEqual((destination / "tree/docs/a.txt").read_bytes(), b"alpha")
        self.assertFalse((destination / "tree/top.txt").exists())

    def test_restore_single_file(self):
        vault, _source = self.make_uploaded_tree()
        destination = self.root / "restore-one"

        report = vault.restore(destination, path="tree/docs/a.txt")

        self.assertEqual(report.done, ["tree/docs/a.txt"])
        self.assertEqual(
            (destination / "tree/docs/a.txt").read_bytes(), b"alpha"
        )
        self.assertFalse((destination / "tree/top.txt").exists())
        self.assert_work_empty()

    def test_restore_no_match(self):
        vault, _source = self.make_uploaded_tree()
        with self.assertRaises(ValueError):
            vault.restore(self.root / "restore", path="nope.txt")

    def test_restore_refuses_existing_without_overwrite_and_replaces_with_it(self):
        self.create()
        vault = self.open_it()
        source = self.write_source("hello.txt", b"original")
        vault.upload(source)
        destination = self.root / "restore"

        vault.restore(destination, path="hello.txt")
        target = destination / "hello.txt"
        target.write_bytes(b"changed locally")

        report = vault.restore(destination, path="hello.txt")
        self.assertEqual(report.done, [])
        self.assertEqual(
            {path for path, _reason in report.failed}, {"hello.txt"}
        )
        self.assertEqual(target.read_bytes(), b"changed locally")

        report = vault.restore(
            destination, path="hello.txt", overwrite=True
        )
        self.assertEqual(report.done, ["hello.txt"])
        self.assertEqual(target.read_bytes(), b"original")
        self.assert_work_empty()

    def test_restore_refuses_folder_that_is_a_symbolic_link(self):
        vault, _source = self.make_uploaded_tree()
        destination = self.root / "restore"
        destination.mkdir()
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        os.symlink(elsewhere, destination / "tree")

        # tree/docs/a.txt is below destination/tree, which is a link.
        report = vault.restore(destination, path="tree/docs/a.txt")

        self.assertEqual(report.done, [])
        self.assertEqual(
            {path for path, _reason in report.failed},
            {"tree/docs/a.txt"},
        )
        self.assertFalse((elsewhere / "docs/a.txt").exists())
        self.assertTrue((destination / "tree").is_symlink())
        self.assert_work_empty()

    def test_restore_preserves_content_size_and_mtime(self):
        self.create()
        vault = self.open_it()
        mtime_ns = 1600000000123456789
        source = self.write_source(
            "timed.txt", b"timed content", mtime_ns=mtime_ns
        )
        vault.upload(source)

        destination = self.root / "restore"
        vault.restore(destination, path="timed.txt")

        restored = destination / "timed.txt"
        self.assertEqual(restored.read_bytes(), b"timed content")
        self.assertEqual(restored.stat().st_size, len(b"timed content"))
        self.assertEqual(restored.stat().st_mtime_ns, mtime_ns)

    def test_missing_object_fails_only_that_file(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("a.txt", b"a"))
        vault.upload(self.write_source("b.txt", b"b"))

        entries = {entry.path: entry for entry in vault.list_files()}
        name = entries["b.txt"].object_id + ".cvlt"
        (self.cloud_dir / "objects" / name).unlink()

        destination = self.root / "restore"
        report = vault.restore(destination)

        self.assertEqual(report.done, ["a.txt"])
        self.assertEqual(
            {path for path, _reason in report.failed}, {"b.txt"}
        )
        self.assertEqual((destination / "a.txt").read_bytes(), b"a")
        self.assertFalse((destination / "b.txt").exists())
        self.assert_work_empty()

    def test_new_temp_leftover_in_restore_folder_is_kept(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("top.txt", b"top"))

        destination = self.root / "restore"
        destination.mkdir()
        leftover = destination / ".cloudvault-tmp-abc12345"
        leftover.write_bytes(b"still writing")

        report = vault.restore(destination)

        self.assertEqual(report.done, ["top.txt"])
        self.assertEqual(leftover.read_bytes(), b"still writing")
        self.assertEqual((destination / "top.txt").read_bytes(), b"top")


class TamperAndRecoveryTestCase(VaultTestCase):
    def test_putting_back_older_index_raises_tampered(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("hello.txt", b"hello"))
        self.assertEqual(
            self.cloud_index_names(),
            ["000000000001.cvlt", "000000000002.cvlt"],
        )

        (self.cloud_dir / "index" / "000000000002.cvlt").unlink()

        with self.assertRaises(TamperedError):
            self.open_it().list_files()
        self.assert_work_empty()

    def test_deleting_all_indexes_raises_vault_state_not_empty_list(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("hello.txt", b"hello"))

        for name in self.cloud_index_names():
            (self.cloud_dir / "index" / name).unlink()

        with self.assertRaises(VaultStateError):
            self.open_it().list_files()
        self.assert_work_empty()

    def test_damaged_newest_index_warns_uses_older_and_next_upload_higher(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("first.txt", b"first"))

        damaged = bytearray(
            (self.cloud_dir / "index" / "000000000002.cvlt").read_bytes()
        )
        damaged[-1] ^= 0xFF
        (self.cloud_dir / "index" / "000000000003.cvlt").write_bytes(
            bytes(damaged)
        )

        reader = self.open_it()
        entries = reader.list_files()
        self.assertEqual([entry.path for entry in entries], ["first.txt"])
        self.assertTrue(reader.warnings)
        self.assert_work_empty()

        second = self.write_source("second.txt", b"second")
        with self.assertRaisesRegex(VaultStateError, "000000000003.cvlt"):
            reader.upload(second)
        (self.cloud_dir / "index" / "000000000003.cvlt").unlink()

        report = reader.upload(second)
        self.assertEqual(report.done, ["second.txt"])
        self.assertIn("000000000003.cvlt", self.cloud_index_names())
        self.assertEqual(
            self.read_json(self.vault_dir / "state.json")["generation"], 3
        )
        self.assertEqual(
            [entry.path for entry in self.open_it().list_files()],
            ["first.txt", "second.txt"],
        )
        self.assert_work_empty()

    def test_swapped_objects_are_refused(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("a.txt", b"aaa"))
        vault.upload(self.write_source("b.txt", b"bbb"))

        entries = {entry.path: entry for entry in vault.list_files()}
        a_object = self.cloud_dir / "objects" / (entries["a.txt"].object_id + ".cvlt")
        b_object = self.cloud_dir / "objects" / (entries["b.txt"].object_id + ".cvlt")
        a_bytes, b_bytes = a_object.read_bytes(), b_object.read_bytes()
        self.assertNotEqual(a_bytes, b_bytes)
        a_object.write_bytes(b_bytes)
        b_object.write_bytes(a_bytes)

        destination = self.root / "restore"
        report = vault.restore(destination)

        self.assertEqual(report.done, [])
        self.assertEqual(
            {path for path, _reason in report.failed}, {"a.txt", "b.txt"}
        )
        self.assertFalse((destination / "a.txt").exists())
        self.assertFalse((destination / "b.txt").exists())
        self.assert_work_empty()

    def test_old_object_put_back_under_new_name_is_refused(self):
        self.create()
        vault = self.open_it()
        source = self.write_source("file.txt", b"version one")
        vault.upload(source)
        old_id = vault.list_files()[0].object_id
        saved_old = (self.cloud_dir / "objects" / (old_id + ".cvlt")).read_bytes()

        source.write_bytes(b"version two")
        vault.upload(source)
        new_id = vault.list_files()[0].object_id
        self.assertNotEqual(old_id, new_id)
        self.assertFalse(
            (self.cloud_dir / "objects" / (old_id + ".cvlt")).exists()
        )

        # Put the old (validly encrypted) object back under the new name.
        (self.cloud_dir / "objects" / (new_id + ".cvlt")).write_bytes(saved_old)

        destination = self.root / "restore"
        report = vault.restore(destination, path="file.txt")

        self.assertEqual(report.done, [])
        self.assertEqual(
            {path for path, _reason in report.failed}, {"file.txt"}
        )
        self.assertFalse((destination / "file.txt").exists())
        self.assert_work_empty()

    def test_another_computers_upload_is_seen(self):
        code = self.create()
        vault = self.open_it()
        vault.upload(self.write_source("first.txt", b"first"))

        second_folder = self.root / "vault2"
        warnings = recover_vault(
            second_folder,
            str(self.cloud_dir),
            code,
            self.passphrase,
            params=self.params,
        )
        self.assertIsInstance(warnings, list)
        self.assert_work_empty(folder=second_folder)

        second = open_vault(second_folder, self.passphrase)
        second.upload(self.write_source("second.txt", b"second"))

        self.assertEqual(
            [entry.path for entry in self.open_it().list_files()],
            ["first.txt", "second.txt"],
        )
        self.assert_work_empty()
        self.assert_work_empty(folder=second_folder)

    def test_recover_with_wrong_code_changes_nothing(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("hello.txt", b"hello"))
        before = self.cloud_snapshot()

        second_folder = self.root / "vault2"
        with self.assertRaises((VaultError, ValueError)):
            recover_vault(
                second_folder,
                str(self.cloud_dir),
                "definitely-not-the-right-recovery-code",
                self.passphrase,
                params=self.params,
            )
        self.assertFalse(second_folder.exists())
        self.assertEqual(self.cloud_snapshot(), before)
        self.assertEqual(
            [entry.path for entry in vault.list_files()], ["hello.txt"]
        )

        # A pre-existing empty folder stays empty.
        second_folder.mkdir()
        with self.assertRaises((VaultError, ValueError)):
            recover_vault(
                second_folder,
                str(self.cloud_dir),
                "definitely-not-the-right-recovery-code",
                self.passphrase,
                params=self.params,
            )
        self.assertEqual(list(second_folder.iterdir()), [])
        self.assertEqual(self.cloud_snapshot(), before)


class FailureAndLockTestCase(VaultTestCase):
    def test_lock_taken_gives_vault_state_error(self):
        self.create()
        lock_path = self.vault_dir / "lock"
        with open(lock_path, "a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                vault = self.open_it()
            except VaultStateError:
                vault = None
            else:
                with self.assertRaises(VaultStateError):
                    vault.list_files()

        # Once released, operations work again.
        self.assertEqual(self.open_it().list_files(), [])

    def test_upload_remote_failure_halfway_leaves_old_index_usable(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("initial.txt", b"initial"))
        before = self.cloud_snapshot()

        original_upload = Remote.upload
        calls = {"count": 0}

        def flaky_upload(self, local, name, **options):
            calls["count"] += 1
            if calls["count"] == 2:
                raise RemoteError("simulated failure on second object")
            return original_upload(self, local, name, **options)

        folder = self.make_tree(
            self.root / "sources" / "pair",
            {"first.txt": b"first", "second.txt": b"second"},
        )
        with patch.object(Remote, "upload", flaky_upload):
            with self.assertRaises(RemoteError):
                vault.upload(folder)

        self.assertEqual(calls["count"], 2)
        self.assertEqual(self.cloud_snapshot(), before)
        self.assertEqual(
            [entry.path for entry in vault.list_files()], ["initial.txt"]
        )
        self.assert_work_empty()

    def test_error_after_index_begun_deletes_no_objects(self):
        self.create()
        vault = self.open_it()
        source = self.write_source("new.txt", b"new")

        original_upload = Remote.upload
        original_download = Remote.download
        state = {"index_uploaded": False}

        def upload_wrapper(self, local, name, **options):
            result = original_upload(self, local, name, **options)
            if name.startswith("index/"):
                state["index_uploaded"] = True
                raise RemoteError("simulated failure after index sent")
            return result

        def download_wrapper(self, name, local, max_size):
            if state["index_uploaded"] and name.startswith("index/"):
                raise RemoteError("simulated failure after index sent")
            return original_download(self, name, local, max_size)

        with (
            patch.object(Remote, "upload", upload_wrapper),
            patch.object(Remote, "download", download_wrapper),
        ):
            with self.assertRaises(RemoteError):
                vault.upload(source)

        self.assertTrue(state["index_uploaded"])
        # The new index and the object sent before it are still there.
        self.assertEqual(
            self.cloud_index_names(),
            ["000000000001.cvlt", "000000000002.cvlt"],
        )
        self.assertEqual(len(self.cloud_object_names()), 1)
        self.assertEqual(
            self.read_json(self.vault_dir / "state.json")["generation"], 1
        )
        self.assert_work_empty()

    def test_work_is_empty_after_each_operation(self):
        self.create()
        self.assert_work_empty()
        vault = self.open_it()
        vault.upload(self.write_source("hello.txt", b"hello"))
        self.assert_work_empty()
        vault.list_files()
        self.assert_work_empty()
        vault.restore(self.root / "restore", path="hello.txt")
        self.assert_work_empty()
        with self.assertRaises(ValueError):
            vault.restore(self.root / "restore", path="missing.txt")
        self.assert_work_empty()
        with self.assertRaises(ValueError):
            vault.upload(self.root / "missing.txt")
        self.assert_work_empty()


if __name__ == "__main__":
    unittest.main()
