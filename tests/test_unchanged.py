"""Tests for R1-R13: upload only new or changed files."""

import json
import mmap
import os
import stat
import tempfile
import time
import types
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import cloudvault.container as container_module
import cloudvault.vault as vault_module
from cloudvault.container import encrypt_file, encrypted_size
from cloudvault.errors import RemoteError
from cloudvault.index import IndexEntry
from cloudvault.remote import Remote
from cloudvault.vault import create_vault, open_vault, recover_vault

import tests.test_cli as cli_tests
from tests.test_vault import FAST_PARAMS, VaultTestCase


def file_system_of(folder):
    """Type of the file system that new files in ``folder`` are on."""
    with tempfile.TemporaryFile(dir=folder) as handle:
        return container_module._file_system(handle.fileno())


# Temporary folders are often in memory (tmpfs), where CloudVault makes
# no record on purpose; the tests here treat it as a normal file system.
TEST_FILE_SYSTEM = file_system_of(None)


def _is_valid_record(data):
    return (
        isinstance(data, dict)
        and set(data) == {"format", "version", "files"}
        and data["format"] == "cloudvault-uploaded"
        and data["version"] == 1
        and isinstance(data["files"], list)
    )


class UnchangedBase(VaultTestCase):
    """Helpers; new files count as old enough for the record."""

    def setUp(self):
        super().setUp()
        self._min_age_patcher = patch.object(
            vault_module, "_MIN_CTIME_AGE_NS", 0
        )
        self._min_age_patcher.start()
        self.addCleanup(self._min_age_patcher.stop)
        reliable = patch.object(
            container_module,
            "_RELIABLE_FILE_SYSTEMS",
            container_module._RELIABLE_FILE_SYSTEMS | {TEST_FILE_SYSTEM},
        )
        reliable.start()
        self.addCleanup(reliable.stop)

    # helpers
    @property
    def record_path(self):
        return self.vault_dir / "uploaded.json"

    def record_bytes(self):
        return self.record_path.read_bytes()

    def three_file_tree(self, base_name="tree"):
        source = self.make_tree(
            self.root / "sources" / base_name,
            {"a.txt": b"alpha", "b.txt": b"bravo", "c.txt": b"charlie"},
        )
        return source, [
            f"{base_name}/a.txt",
            f"{base_name}/b.txt",
            f"{base_name}/c.txt",
        ]

    def upload_three(self):
        self.create()
        vault = self.open_it()
        source, paths = self.three_file_tree()
        report = vault.upload(source)
        self.assertEqual(sorted(report.done), sorted(paths))
        self.assertEqual(report.failed, [])
        return vault, source, paths

    def entry_map(self, vault):
        return {e.path: e for e in vault.list_files()}

    def restore_all(self, vault, name="restored"):
        dest = self.root / name
        report = vault.restore(dest)
        self.assertEqual(report.failed, [])
        return dest, report


class UnchangedTestCase(UnchangedBase):
    # 1
    def test_second_upload_unchanged_tree(self):
        vault, source, paths = self.upload_three()
        before_snap = self.cloud_snapshot()
        before_record = self.record_bytes()
        before_list = [(e.path, e.object_id, e.size, e.mtime_ns)
                       for e in vault.list_files()]
        report = self.open_it().upload(source)
        self.assertEqual(report.done, [])
        self.assertEqual(sorted(report.unchanged), sorted(paths))
        self.assertEqual(report.failed, [])
        self.assertEqual(report.skipped, [])
        self.assertEqual(self.cloud_snapshot(), before_snap)
        self.assertEqual(self.record_bytes(), before_record)
        self.assertEqual(
            [(e.path, e.object_id, e.size, e.mtime_ns)
             for e in self.open_it().list_files()],
            before_list,
        )

    # 2
    def test_one_of_three_changed(self):
        vault, source, paths = self.upload_three()
        before = self.entry_map(vault)
        (source / "b.txt").write_bytes(b"BRAVO-changed")
        report = self.open_it().upload(source)
        self.assertEqual(report.done, ["tree/b.txt"])
        self.assertEqual(sorted(report.unchanged),
                         ["tree/a.txt", "tree/c.txt"])
        after = self.entry_map(self.open_it())
        self.assertEqual(after["tree/a.txt"].object_id,
                         before["tree/a.txt"].object_id)
        self.assertEqual(after["tree/c.txt"].object_id,
                         before["tree/c.txt"].object_id)
        self.assertNotEqual(after["tree/b.txt"].object_id,
                            before["tree/b.txt"].object_id)
        dest, _ = self.restore_all(self.open_it(), "restored2")
        self.assertEqual((dest / "tree/a.txt").read_bytes(), b"alpha")
        self.assertEqual((dest / "tree/b.txt").read_bytes(), b"BRAVO-changed")
        self.assertEqual((dest / "tree/c.txt").read_bytes(), b"charlie")

    # 3
    def test_same_size_and_restored_mtime_still_sent(self):
        self.create()
        vault = self.open_it()
        mtime = 1600000000123456789
        source = self.write_source("f.txt", b"before", mtime_ns=mtime)
        vault.upload(source)
        source.write_bytes(b"after!")  # same length as b"before"
        os.utime(source, ns=(mtime, mtime))
        report = self.open_it().upload(source)
        self.assertEqual(report.done, ["f.txt"])
        self.assertEqual(report.unchanged, [])
        dest, _ = self.restore_all(self.open_it(), "restored3")
        self.assertEqual((dest / "f.txt").read_bytes(), b"after!")

    # 4
    def test_new_file_added_only_it_sent(self):
        vault, source, paths = self.upload_three()
        (source / "d.txt").write_bytes(b"delta")
        report = self.open_it().upload(source)
        self.assertEqual(report.done, ["tree/d.txt"])
        self.assertEqual(sorted(report.unchanged), sorted(paths))

    # 5
    def test_replaced_by_same_size_and_time_file_sent(self):
        self.create()
        vault = self.open_it()
        source = self.write_source("f.txt", b"before", mtime_ns=1600000000123456789)
        vault.upload(source)
        replacement = self.root / "sources" / "replacement.txt"
        replacement.write_bytes(b"after!")
        os.utime(replacement, ns=(1600000000123456789, 1600000000123456789))
        os.replace(replacement, source)
        report = self.open_it().upload(source)
        self.assertEqual(report.done, ["f.txt"])
        self.assertEqual(report.unchanged, [])
        dest, _ = self.restore_all(self.open_it(), "restored5")
        self.assertEqual((dest / "f.txt").read_bytes(), b"after!")

    # 6
    def test_chmod_only_sent(self):
        self.create()
        vault = self.open_it()
        source = self.write_source("f.txt", b"content")
        vault.upload(source)
        os.chmod(source, 0o600 if stat.S_IMODE(source.stat().st_mode) != 0o600 else 0o644)
        report = self.open_it().upload(source)
        self.assertEqual(report.done, ["f.txt"])
        self.assertEqual(report.unchanged, [])

    # 7
    def test_object_deleted_from_cloud_resent(self):
        self.create()
        vault = self.open_it()
        source = self.write_source("f.txt", b"content")
        vault.upload(source)
        entry = self.open_it().list_files()[0]
        (self.cloud_dir / "objects" / (entry.object_id + ".cvlt")).unlink()
        report = self.open_it().upload(source)
        self.assertEqual(report.done, ["f.txt"])
        self.assertEqual(report.unchanged, [])
        dest, _ = self.restore_all(self.open_it(), "restored7")
        self.assertEqual((dest / "f.txt").read_bytes(), b"content")

    # 8
    def test_again_sends_all_then_unchanged(self):
        vault, source, paths = self.upload_three()
        report = self.open_it().upload(source, again=True)
        self.assertEqual(sorted(report.done), sorted(paths))
        self.assertEqual(report.unchanged, [])
        report = self.open_it().upload(source)
        self.assertEqual(report.done, [])
        self.assertEqual(sorted(report.unchanged), sorted(paths))

    # 9
    def test_record_missing_sends_all_no_warning(self):
        vault, source, paths = self.upload_three()
        self.record_path.unlink()
        fresh = self.open_it()
        report = fresh.upload(source)
        self.assertEqual(sorted(report.done), sorted(paths))
        self.assertEqual(report.unchanged, [])
        self.assertEqual(report.failed, [])
        self.assertFalse(
            any("the record of uploaded files" in w for w in fresh.warnings),
            fresh.warnings,
        )

    # 10
    def test_damaged_record_sends_all_one_warning_then_valid(self):
        vault, source, paths = self.upload_three()
        valid_bytes = self.record_bytes()
        valid = json.loads(valid_bytes)
        row = valid["files"][0]
        cases = {}

        def dumps(obj):
            return json.dumps(obj).encode()

        cases["not JSON"] = b"{not json"
        def with_rows(*rows):
            return dumps({**valid, "files": list(rows)})

        cases["wrong version"] = dumps({**valid, "version": 2})
        cases["extra field"] = dumps({**valid, "extra": 1})
        cases["bool as number"] = with_rows([*row[:2], True, *row[3:]])
        cases["duplicate object id"] = with_rows(row, row)
        cases["upper-case object id"] = with_rows(["A" * 32, *row[1:]])
        cases["negative ino"] = with_rows([row[0], -1, *row[2:]])
        cases["wrong row length"] = with_rows(row[:-1])

        for name, payload in cases.items():
            with self.subTest(case=name):
                self.record_path.write_bytes(payload)
                fresh = self.open_it()
                report = fresh.upload(source)
                self.assertEqual(sorted(report.done), sorted(paths), report)
                self.assertEqual(report.failed, [])
                record_warnings = [
                    w for w in fresh.warnings
                    if w.startswith("the record of uploaded files cannot be used")
                ]
                self.assertEqual(len(record_warnings), 1, fresh.warnings)
                self.assertTrue(_is_valid_record(json.loads(self.record_bytes())))
        # symbolic link case
        with self.subTest(case="symbolic link"):
            target = self.root / "record-target.json"
            target.write_bytes(valid_bytes)
            self.record_path.unlink()
            os.symlink(target, self.record_path)
            fresh = self.open_it()
            report = fresh.upload(source)
            self.assertEqual(sorted(report.done), sorted(paths), report)
            self.assertEqual(report.failed, [])
            record_warnings = [
                w for w in fresh.warnings
                if w.startswith("the record of uploaded files cannot be used")
            ]
            self.assertEqual(len(record_warnings), 1, fresh.warnings)
            self.assertFalse(self.record_path.is_symlink())
            self.assertTrue(_is_valid_record(json.loads(self.record_bytes())))

    # 11
    def test_record_format_mode_sorted_no_names(self):
        self.create()
        vault = self.open_it()
        sources = {
            "alpha.txt": self.write_source("alpha.txt", b"alpha"),
            "beta.txt": self.write_source("beta.txt", b"beta"),
        }
        for p in sources.values():
            vault.upload(p)
        self.assert_mode(self.record_path, 0o600)
        raw = self.record_bytes().decode()
        data = json.loads(raw)
        self.assertEqual(set(data), {"format", "version", "files"})
        self.assertEqual(data["format"], "cloudvault-uploaded")
        self.assertEqual(data["version"], 1)
        ids = [r[0] for r in data["files"]]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(len(ids), 2)
        for name in sources:
            self.assertNotIn(name, raw)
            self.assertNotIn(name, data["files"].__repr__())
        by_id = {e.object_id: e for e in self.open_it().list_files()}
        for object_id, ino, size, mtime_ns, ctime_ns in data["files"]:
            src = sources[by_id[object_id].path]
            st = os.stat(src)
            self.assertEqual((ino, size, mtime_ns, ctime_ns),
                             (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
        self.assertNotIn("uploaded.json", self.cloud_snapshot())
        self.assertNotIn("uploaded.json", self.cloud_object_names())
        self.assertNotIn("uploaded.json", self.cloud_index_names())

    # 12
    def test_record_drops_replaced_object_keeps_others(self):
        self.create()
        vault = self.open_it()
        other = self.write_source("other.txt", b"other")
        vault.upload(other)
        source = self.write_source("main.txt", b"version one")
        vault.upload(source)
        old_id = {e.path: e for e in vault.list_files()}["main.txt"].object_id
        source.write_bytes(b"version two!!")
        self.open_it().upload(source)
        data = json.loads(self.record_bytes())
        ids = {r[0] for r in data["files"]}
        self.assertNotIn(old_id, ids)
        self.assertEqual(ids, {e.object_id for e in self.open_it().list_files()})

    # 13
    def test_r4a_fresh_file_no_row_and_age_passes(self):
        self._min_age_patcher.stop()
        try:
            self.create()
            vault = self.open_it()
            source = self.write_source("fresh.txt", b"fresh")
            vault.upload(source)
            data = json.loads(self.record_bytes()) if self.record_path.exists() else {"files": []}
            self.assertEqual(data["files"], [])
            report = self.open_it().upload(source)
            self.assertEqual(report.done, ["fresh.txt"])
            self.assertEqual(report.unchanged, [])

            # Aged file: second vault/cloud, sleep before first upload.
            cloud2 = self.root / "cloud2"
            cloud2.mkdir()
            vault2_dir = self.root / "vault2"
            create_vault(vault2_dir, str(cloud2), self.passphrase, params=self.params)
            v2 = open_vault(vault2_dir, self.passphrase)
            aged = self.write_source("aged.txt", b"aged")
            time.sleep(1.1)
            with patch.object(
                vault_module, "_MIN_CTIME_AGE_NS", 1_000_000_000
            ):
                v2.upload(aged)
            report = open_vault(vault2_dir, self.passphrase).upload(aged)
            self.assertEqual(report.done, [])
            self.assertEqual(report.unchanged, ["aged.txt"])
        finally:
            self._min_age_patcher.start()

    # 14
    def test_r4b_record_row(self):
        self._min_age_patcher.stop()
        try:
            started = 1_800_000_000_000_000_000
            const = vault_module._MIN_CTIME_AGE_NS
            self.assertEqual(const, 60_000_000_000)
            def info(ctime):
                return types.SimpleNamespace(st_ino=1, st_size=2, st_mtime_ns=3, st_ctime_ns=ctime)
            with self.subTest(case="multiple of 10M"):
                self.assertIsNone(vault_module._record_row(info(1_700_000_000_000_000_000), started))
            with self.subTest(case="old and not multiple"):
                ctime = started - const - 123
                self.assertNotEqual(ctime % 10_000_000, 0)
                self.assertEqual(vault_module._record_row(info(ctime), started), (1, 2, 3, ctime))
            with self.subTest(case="future"):
                self.assertIsNone(vault_module._record_row(info(started + 1), started))
            with self.subTest(case="too recent"):
                self.assertIsNone(vault_module._record_row(info(started - 1), started))
        finally:
            self._min_age_patcher.start()

    # 15
    def test_recovered_vault_first_sends_all_second_nothing(self):
        code = self.create()
        source, paths = self.three_file_tree()
        second_dir = self.root / "vault2"
        recover_vault(second_dir, str(self.cloud_dir), code, self.passphrase, params=self.params)
        v2 = open_vault(second_dir, self.passphrase)
        report = v2.upload(source)
        self.assertEqual(sorted(report.done), sorted(paths))
        report = open_vault(second_dir, self.passphrase).upload(source)
        self.assertEqual(report.done, [])
        self.assertEqual(sorted(report.unchanged), sorted(paths))

    # 16
    def test_other_computer_changed_same_path_first_computer_resends(self):
        code = self.create()
        vault = self.open_it()
        first = self.write_source("mine.txt", b"first computer")
        vault.upload(first, stored_as="shared.txt")
        second_dir = self.root / "vault2"
        recover_vault(second_dir, str(self.cloud_dir), code, self.passphrase, params=self.params)
        other = self.write_source("theirs.txt", b"second computer changed")
        open_vault(second_dir, self.passphrase).upload(other, stored_as="shared.txt")
        report = self.open_it().upload(first, stored_as="shared.txt")
        self.assertEqual(report.done, ["shared.txt"])
        self.assertEqual(report.unchanged, [])

    # 17
    def test_record_write_failure_warns_upload_succeeds(self):
        self.create()
        vault = self.open_it()
        source = self.write_source("f.txt", b"content")
        with patch.object(vault_module, "_write_record", side_effect=OSError("full")):
            report = vault.upload(source)
        self.assertEqual(report.done, ["f.txt"])
        self.assertEqual(report.failed, [])
        warnings = [w for w in vault.warnings
                    if w.startswith("the record of uploaded files could not be saved")]
        self.assertEqual(len(warnings), 1, vault.warnings)
        dest, _ = self.restore_all(self.open_it(), "restored17")
        self.assertEqual((dest / "f.txt").read_bytes(), b"content")

    # 18
    def test_failed_upload_leaves_record_unchanged(self):
        vault, source, paths = self.upload_three()
        before = self.record_bytes()
        (source / "a.txt").write_bytes(b"changed")
        with patch.object(Remote, "upload", side_effect=RemoteError("boom")):
            with self.assertRaises(RemoteError):
                self.open_it().upload(source)
        self.assertEqual(self.record_bytes(), before)


class ExactRulesTestCase(UnchangedBase):
    """Rules that a normal upload hardly ever reaches."""

    def test_every_value_must_match(self):
        source = self.write_source("f.txt", b"content")
        info = os.lstat(source)
        entry = IndexEntry("f.txt", "a" * 32, 7, info.st_mtime_ns)
        row = (info.st_ino, 7, info.st_mtime_ns, info.st_ctime_ns)

        def unchanged(entry=entry, row=row, missing=(), path=source):
            return vault_module._is_unchanged(
                path, entry, set(missing), {"a" * 32: row}
            )

        self.assertTrue(unchanged())
        for position in range(4):
            other = list(row)
            other[position] += 1
            with self.subTest(position=position):
                self.assertFalse(unchanged(row=tuple(other)))
        self.assertFalse(unchanged(entry=None))
        self.assertFalse(unchanged(entry=replace(entry, size=8)))
        self.assertFalse(
            unchanged(entry=replace(entry, mtime_ns=entry.mtime_ns + 1))
        )
        self.assertFalse(unchanged(entry=replace(entry, object_id="b" * 32)))
        self.assertFalse(unchanged(missing=["f.txt"]))
        self.assertFalse(unchanged(path=self.root / "gone"))

    def test_only_regular_files_can_be_unchanged(self):
        folder = self.root / "folder"
        folder.mkdir()
        link = self.root / "link"
        link.symlink_to(folder)
        for path in (folder, link):
            info = os.lstat(path)
            entry = IndexEntry(
                "x", "a" * 32, info.st_size, info.st_mtime_ns
            )
            row = (
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )
            with self.subTest(path=path.name):
                self.assertFalse(
                    vault_module._is_unchanged(
                        path, entry, set(), {"a" * 32: row}
                    )
                )

    def test_change_right_after_encrypting_is_sent_next_time(self):
        self.create()
        mtime = 1600000000123456789
        source = self.write_source("f.txt", b"before", mtime_ns=mtime)
        real = vault_module.encrypt_file_observed

        def encrypt_then_change(*args, **kwargs):
            result = real(*args, **kwargs)
            source.write_bytes(b"after!")
            os.utime(source, ns=(mtime, mtime))
            return result

        with patch.object(
            vault_module, "encrypt_file_observed", encrypt_then_change
        ):
            self.open_it().upload(source)
        report = self.open_it().upload(source)
        self.assertEqual(report.done, ["f.txt"])
        dest, _ = self.restore_all(self.open_it())
        self.assertEqual((dest / "f.txt").read_bytes(), b"after!")

    def test_folder_swapped_after_encrypting_is_sent_next_time(self):
        """Swapping folders does not alter the times of the files in them."""
        self.create()
        mtime = 1600000000123456789
        source = self.write_source("now/f.txt", b"before", mtime_ns=mtime)
        self.write_source("later/f.txt", b"after!", mtime_ns=mtime)
        real = vault_module.encrypt_file_observed

        def encrypt_then_swap(*args, **kwargs):
            result = real(*args, **kwargs)
            source.parent.rename(self.root / "sources" / "old")
            (self.root / "sources" / "later").rename(source.parent)
            return result

        with patch.object(
            vault_module, "encrypt_file_observed", encrypt_then_swap
        ):
            self.open_it().upload(source)
        report = self.open_it().upload(source)
        self.assertEqual(report.done, ["f.txt"])
        dest, _ = self.restore_all(self.open_it())
        self.assertEqual((dest / "f.txt").read_bytes(), b"after!")

    def test_write_through_a_memory_mapping_is_sent(self):
        """A second write to a mapped page alone changes no time."""
        if file_system_of("/var/tmp") not in {"btrfs", "ext4", "xfs"}:
            self.skipTest("/var/tmp is not on a disk file system")
        self.create()
        with tempfile.TemporaryDirectory(dir="/var/tmp") as folder:
            source = Path(folder) / "db.bin"
            source.write_bytes(bytes(8192))
            with open(source, "r+b") as handle:
                with mmap.mmap(handle.fileno(), 0) as mapped:
                    mapped[:6] = b"before"
                    time.sleep(0.05)
                    self.open_it().upload(source)
                    mapped[:6] = b"after!"
            report = self.open_it().upload(source)
            self.assertEqual(report.done, ["db.bin"])
            dest, _ = self.restore_all(self.open_it())
            self.assertEqual(
                (dest / "db.bin").read_bytes(), source.read_bytes()
            )

    def assert_sent_but_not_recorded(self):
        source = self.write_source("f.txt", b"content")
        for _ in range(2):
            report = self.open_it().upload(source)
            self.assertEqual(report.done, ["f.txt"])
            self.assertEqual(report.failed, [])
        self.assertEqual(json.loads(self.record_bytes())["files"], [])

    def test_no_row_on_other_file_systems(self):
        self.create()
        for kind in ("tmpfs", "fuse.rclone", "nfs4", None):
            with self.subTest(kind=kind), patch.object(
                container_module, "_file_system", return_value=kind
            ), patch.object(
                container_module,
                "_RELIABLE_FILE_SYSTEMS",
                frozenset({"btrfs", "ext4", "xfs", "f2fs"}),
            ):
                self.assert_sent_but_not_recorded()

    def test_mount_names_cannot_fake_a_type(self):
        """Only newline and space separate; the kernel escapes both."""
        for odd in ("\u2028", "\x85", "\x0b", "\r", "\x0c", "\xa0"):
            name = f"/mnt/a{odd}7 1 0:1 / / rw - btrfs x"
            name = name.replace(" ", "\\040")
            table = (
                f"5 1 0:9 / {name} rw - btrfs /dev/a rw\n"
                f"6 1 0:9 / /b{odd}7 rw shared:1 - ext4 /dev/b rw\n"
                f"7 1 0:8 / /tmp{odd} rw - tmpfs tmpfs rw\n"
            ).encode()
            with self.subTest(odd=repr(odd)):
                kinds = [
                    container_module._mount_type(table, number)
                    for number in (b"5", b"6", b"7", b"8", b"")
                ]
                self.assertEqual(
                    kinds, ["btrfs", "ext4", "tmpfs", None, None]
                )

    def test_no_row_if_the_source_cannot_be_synced(self):
        self.create()
        source = self.write_source("f.txt", b"content")
        inode = source.stat().st_ino
        real = os.fsync

        def fsync(fd):
            if os.fstat(fd).st_ino == inode:
                raise OSError("no sync")
            return real(fd)

        with patch("os.fsync", fsync):
            report = self.open_it().upload(source)
        self.assertEqual(report.done, ["f.txt"])
        self.assertEqual(json.loads(self.record_bytes())["files"], [])

    def test_plain_encrypt_file_does_not_sync_the_source(self):
        """The readable index must not be forced onto the disk."""
        source = self.write_source("f.txt", b"content")
        inode = source.stat().st_ino
        synced = []
        real = os.fsync

        def fsync(fd):
            synced.append(os.fstat(fd).st_ino)
            return real(fd)

        with patch("os.fsync", fsync):
            encrypt_file(source, self.root / "out", bytes(32), "f.txt")
        self.assertTrue(synced)
        self.assertNotIn(inode, synced)

    def test_record_too_large_for_the_memory(self):
        vault, source, paths = self.upload_three()
        with patch.object(
            vault_module, "_read_record", side_effect=MemoryError
        ):
            report = vault.upload(source)
        self.assertEqual(sorted(report.done), paths)
        self.assertEqual(len(vault.warnings), 1)
        self.assertTrue(
            vault.warnings[0].startswith(
                "the record of uploaded files cannot be used"
            )
        )

    def test_encrypted_size_is_exact(self):
        sizes = (0, 1, 4096, 4097, 65535, 65536, 65537, 200_000, 1_048_577)
        paths = ("f", "a" * 200, "\u00e4" * 100, "d/" * 300 + "f")
        times = (0, -1, 1_600_000_000_123_456_789)
        out = self.root / "out"
        for number, size in enumerate(sizes):
            source = self.write_source("f", bytes(size))
            path = paths[number % len(paths)]
            mtime = times[number % len(times)]
            os.utime(source, ns=(mtime, mtime))
            with self.subTest(size=size, path=path[:3], mtime=mtime):
                encrypt_file(source, out, bytes(32), path)
                self.assertEqual(
                    out.stat().st_size, encrypted_size(path, size, mtime)
                )

    def test_object_with_wrong_size_is_reported_and_repaired(self):
        vault, source, paths = self.upload_three()
        entry = self.entry_map(vault)["tree/b.txt"]
        stored = self.cloud_dir / "objects" / f"{entry.object_id}.cvlt"
        whole = stored.read_bytes()
        for damaged in (b"", whole[:-1], whole + b"x"):
            with self.subTest(size=len(damaged)):
                entry = self.entry_map(self.open_it())["tree/b.txt"]
                name = f"{entry.object_id}.cvlt"
                (self.cloud_dir / "objects" / name).write_bytes(damaged)
                vault = self.open_it()
                vault.list_files()
                self.assertEqual(
                    vault.warnings,
                    ["wrong size in the cloud: tree/b.txt"],
                )
                report = vault.upload(source)
                self.assertEqual(report.done, ["tree/b.txt"])
                self.assertEqual(vault.warnings, [])
        dest, _ = self.restore_all(self.open_it())
        self.assertEqual((dest / "tree/b.txt").read_bytes(), b"bravo")

    def test_record_is_saved_before_the_clean_up(self):
        vault, source, paths = self.upload_three()
        (source / "a.txt").write_bytes(b"changed")
        with patch.object(Remote, "delete", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.open_it().upload(source)
        report = self.open_it().upload(source)
        self.assertEqual(report.done, [])
        self.assertEqual(sorted(report.unchanged), paths)


class UnchangedCliTestCase(cli_tests.CliTestCase):
    PASS = "test-passphrase-12345"

    def setUp(self):
        super().setUp()
        self._min_age_patcher = patch.object(
            vault_module, "_MIN_CTIME_AGE_NS", 0
        )
        self._min_age_patcher.start()
        self.addCleanup(self._min_age_patcher.stop)
        reliable = patch.object(
            container_module,
            "_RELIABLE_FILE_SYSTEMS",
            container_module._RELIABLE_FILE_SYSTEMS | {TEST_FILE_SYSTEM},
        )
        reliable.start()
        self.addCleanup(reliable.stop)

    def test_cli_upload_unchanged_again_and_restore_counts(self):
        code, out, err = self.init_vault(self.vault_dir, self.cloud_dir, self.PASS)
        self.assertEqual(code, 0, err)
        source = self.root / "sources" / "pair"
        self.write_file(source / "a.txt", b"a")
        self.write_file(source / "b.txt", b"b")
        argv = ["--vault", str(self.vault_dir), "upload", str(source)]
        code, out, err = self.run_cli(argv, [self.PASS])
        self.assertEqual(code, 0, err)
        code, out, err = self.run_cli(argv, [self.PASS])
        self.assertEqual(code, 0, err)
        self.assert_list_ends_with(out, "0 uploaded, 2 unchanged, 0 skipped, 0 failed")
        code, out, err = self.run_cli(argv + ["--again"], [self.PASS])
        self.assertEqual(code, 0, err)
        self.assert_list_ends_with(out, "2 uploaded, 0 unchanged, 0 skipped, 0 failed")
        dest = self.root / "restored-cli"
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "restore", "--all", "--to", str(dest)],
            [self.PASS],
        )
        self.assertEqual(code, 0, err)
        self.assert_list_ends_with(out, "2 restored, 0 skipped, 0 failed")


if __name__ == "__main__":
    unittest.main()
