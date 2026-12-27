"""Safety tests for cloudvault.vault, using local folders as the cloud.

These tests follow DESIGN2.md, section "Stage 2" (Layout, Transfer,
Index, Vault, Limits).  Most tests use the real rclone program, exactly
as in ``tests/test_vault.py``.  The fault-injection test needs many
operations, so it replaces the methods of ``cloudvault.remote.Remote``
by a small fake that works on the local folder with ``shutil`` and
``os`` instead of starting rclone each time.  The other tests patch
``Remote`` methods with wrappers that call the real method.
``RCLONE_CONFIG`` is always pointed at an empty file in the temporary
directory, and the fast KDF parameters are used throughout.
"""

import json
import os
import shutil
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from cloudvault.errors import (
    AccessEndedError,
    RemoteError,
    RemoteNotFoundError,
    TamperedError,
    VaultStateError,
)
from cloudvault.keys import KdfParams
from cloudvault.remote import Remote
from cloudvault.vault import create_vault, open_vault, recover_vault

from tests.test_vault import VaultTestCase

# Fast enough for tests; the production default is never used here.
FAST_PARAMS = KdfParams(memory_kib=64, iterations=1, lanes=1)


# -- A small fake Remote working on the local folder --------------------
#
# Signatures and errors follow the Transfer section of the spec:
# upload verifies the size afterwards, download creates its target
# with O_EXCL, refuses a missing file with RemoteNotFoundError, a
# folder with RemoteError, and more than max_size bytes with
# TamperedError, delete of a missing file is fine, names of a missing
# folder is [], and size of a missing file is None.


def _fake_base(self):
    if getattr(self, "local_path", None) is None:
        raise RemoteError("fake Remote requires a local target")
    return Path(self.local_path)


def _fake_resolve(base, name):
    parts = [part for part in Path(name).parts if part not in ("", ".")]
    return base.joinpath(*parts) if parts else base


def _fake_upload(self, local, name):
    local = Path(local)
    if not local.is_file():
        raise RemoteError(f"upload source is not a file: {local}")
    destination = _fake_resolve(_fake_base(self), name)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(local, destination)
    destination.chmod(0o600)
    if destination.stat().st_size != local.stat().st_size:
        raise RemoteError(f"uploaded size differs for {name}")


def _fake_download(self, name, local, max_size=None):
    local = Path(local)
    source = _fake_resolve(_fake_base(self), name)
    if source.is_symlink() or not source.exists():
        raise RemoteNotFoundError(name)
    if source.is_dir():
        raise RemoteError(f"cannot download a folder: {name}")
    if max_size is not None and source.stat().st_size > max_size:
        raise TamperedError(f"downloaded file larger than allowed: {name}")
    if os.path.lexists(local):
        raise FileExistsError(local)
    fd = os.open(
        local,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
    )
    try:
        with open(source, "rb") as source_file:
            while True:
                chunk = source_file.read(1024 * 1024)
                if not chunk:
                    break
                os.write(fd, chunk)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        local.unlink(missing_ok=True)
        raise
    os.close(fd)


def _fake_size(self, name):
    target = _fake_resolve(_fake_base(self), name)
    if target.is_symlink() or not target.exists():
        return None
    if target.is_dir():
        raise RemoteError(f"size of a folder: {name}")
    return target.stat().st_size


def _fake_delete(self, name):
    target = _fake_resolve(_fake_base(self), name)
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        raise RemoteError(f"cannot delete a folder: {name}")
    # Missing is fine.


def _fake_names(self, folder):
    target = _fake_resolve(_fake_base(self), folder)
    if not target.is_dir():
        return []
    return sorted(
        entry.name for entry in os.scandir(target) if entry.is_file()
    )


def _fake_sizes(self, folder):
    base = _fake_resolve(_fake_base(self), folder)
    return {
        name: (base / name).stat().st_size
        for name in _fake_names(self, folder)
    }


def _fake_is_empty(self):
    base = _fake_base(self)
    if not base.is_dir():
        return True
    return not any(base.iterdir())


_FAKE_METHODS = {
    "upload": _fake_upload,
    "download": _fake_download,
    "size": _fake_size,
    "delete": _fake_delete,
    "names": _fake_names,
    "sizes": _fake_sizes,
    "is_empty": _fake_is_empty,
}


@contextmanager
def install_fake_remote():
    """Replace every Remote method by the local-folder fake."""
    patchers = [
        patch.object(Remote, name, fake)
        for name, fake in _FAKE_METHODS.items()
    ]
    for patcher in patchers:
        patcher.start()
    try:
        yield
    finally:
        for patcher in reversed(patchers):
            patcher.stop()


@contextmanager
def install_counting_fake(fault_n=None, fault_mode=None, counter=None):
    """Fake Remote that counts calls and optionally faults one of them.

    With ``fault_n`` set, the n-th call (1-based) raises either before
    doing anything (``"before"``) or after doing its work
    (``"after"`` / ``"interrupt"`` for RemoteError / KeyboardInterrupt).
    """
    if counter is None:
        counter = {"count": 0}
    counter.setdefault("faulted", False)

    def make_wrapper(fake):
        def wrapper(self, *args, **kwargs):
            counter["count"] += 1
            if fault_n is not None and counter["count"] == fault_n:
                counter["faulted"] = True
                if fault_mode == "before":
                    raise RemoteError(
                        f"injected fault before call {fault_n}"
                    )
                result = fake(self, *args, **kwargs)
                if fault_mode == "after":
                    raise RemoteError(
                        f"injected fault after call {fault_n}"
                    )
                if fault_mode == "interrupt":
                    raise KeyboardInterrupt(
                        f"injected interrupt after call {fault_n}"
                    )
                raise AssertionError(f"unknown fault mode {fault_mode!r}")
            return fake(self, *args, **kwargs)

        return wrapper

    patchers = [
        patch.object(Remote, name, make_wrapper(fake))
        for name, fake in _FAKE_METHODS.items()
    ]
    for patcher in patchers:
        patcher.start()
    try:
        yield counter
    finally:
        for patcher in reversed(patchers):
            patcher.stop()


# -- 1. Fail at every step -----------------------------------------------


class AtomicFaultTestCase(VaultTestCase):
    OLD = {"src/a": b"a-old", "src/b": b"b-old"}
    NEW = {"src/a": b"a-new", "src/b": b"b-new", "src/c": b"c-new"}

    def _build_atomic_scenario(self, base):
        base.mkdir(parents=True)
        cloud = base / "cloud"
        cloud.mkdir()
        vault_dir = base / "vault"
        source = base / "src"
        source.mkdir()
        self.write_file(source / "a", b"a-old")
        self.write_file(source / "b", b"b-old")
        self.create(folder=vault_dir, cloud=cloud)
        vault = self.open_it(folder=vault_dir)
        report = vault.upload(source)
        self.assertEqual(sorted(report.done), ["src/a", "src/b"])
        self.assertEqual(report.failed, [])
        self.assertEqual(report.skipped, [])
        self.write_file(source / "a", b"a-new")
        self.write_file(source / "b", b"b-new")
        self.write_file(source / "c", b"c-new")
        return vault_dir, cloud, source

    @staticmethod
    def _collect(destination):
        result = {}
        if destination.is_dir():
            for path in sorted(destination.rglob("*")):
                if path.is_file() and not path.is_symlink():
                    result[str(path.relative_to(destination))] = (
                        path.read_bytes()
                    )
        return result

    def test_fail_at_every_remote_step_keeps_atomic_restore(self):
        # Count the Remote calls of one normal replacing upload.
        with install_fake_remote():
            vault_dir, _cloud, source = self._build_atomic_scenario(
                self.root / "counting"
            )
        counter = {"count": 0}
        with install_counting_fake(counter=counter) as counted:
            vault = self.open_it(folder=vault_dir)
            report = vault.upload(source)
        self.assertIs(counted, counter)
        self.assertEqual(
            sorted(report.done), ["src/a", "src/b", "src/c"]
        )
        self.assertEqual(report.failed, [])
        total = counter["count"]
        self.assertGreater(total, 0)

        for n in range(1, total + 1):
            for mode in ("before", "after", "interrupt"):
                with self.subTest(call=n, mode=mode):
                    base = self.root / f"fault-{n}-{mode}"
                    with install_fake_remote():
                        vault_dir, _cloud, source = (
                            self._build_atomic_scenario(base)
                        )
                        vault = self.open_it(folder=vault_dir)
                        raised = None
                        counter = {"count": 0}
                        with install_counting_fake(
                            fault_n=n,
                            fault_mode=mode,
                            counter=counter,
                        ):
                            try:
                                vault.upload(source)
                            except (RemoteError, KeyboardInterrupt) as exc:
                                raised = exc
                        self.assertTrue(counter["faulted"])
                    # Without faults, open again and restore everything.
                    with install_fake_remote():
                        fresh = self.open_it(folder=vault_dir)
                        destination = base / "restored"
                        restore_report = fresh.restore(destination)
                        actual = self._collect(destination)
                        self.assert_work_empty(folder=vault_dir)
                    self.assertEqual(restore_report.failed, [])
                    self.assertEqual(
                        sorted(restore_report.done), sorted(actual)
                    )
                    self.assertIn(actual, (self.OLD, self.NEW))
                    if raised is None:
                        # A normal return means the new set is in.
                        self.assertEqual(actual, self.NEW)
                    elif isinstance(raised, KeyboardInterrupt):
                        self.assertEqual(mode, "interrupt")
                    else:
                        self.assertIsInstance(raised, RemoteError)
                        self.assertIn(mode, ("before", "after"))


# -- 2. Order -------------------------------------------------------------


class OrderTestCase(VaultTestCase):
    def test_objects_then_index_then_download_then_deletes(self):
        self.create()
        vault = self.open_it()
        source = self.write_source("versioned.txt", b"version one")
        vault.upload(source)
        source.write_bytes(b"version two!!")

        originals = {
            name: getattr(Remote, name)
            for name in ("upload", "download", "size", "delete", "names",
                         "is_empty")
        }
        record = []
        state_at_first_delete = []

        def upload_wrapper(self, *args, **kwargs):
            record.append(("upload", args[1] if len(args) > 1 else kwargs.get("name")))
            return originals["upload"](self, *args, **kwargs)

        def download_wrapper(self, *args, **kwargs):
            record.append(("download", args[0] if args else kwargs.get("name")))
            return originals["download"](self, *args, **kwargs)

        def size_wrapper(self, *args, **kwargs):
            record.append(("size", args[0] if args else kwargs.get("name")))
            return originals["size"](self, *args, **kwargs)

        case = self

        def delete_wrapper(self, *args, **kwargs):
            if not state_at_first_delete:
                state_at_first_delete.append(
                    case.read_json(case.vault_dir / "state.json")["generation"]
                )
            record.append(("delete", args[0] if args else kwargs.get("name")))
            return originals["delete"](self, *args, **kwargs)

        def names_wrapper(self, *args, **kwargs):
            record.append(("names", args[0] if args else kwargs.get("folder")))
            return originals["names"](self, *args, **kwargs)

        def is_empty_wrapper(self, *args, **kwargs):
            record.append(("is_empty", None))
            return originals["is_empty"](self, *args, **kwargs)

        wrappers = {
            "upload": upload_wrapper,
            "download": download_wrapper,
            "size": size_wrapper,
            "delete": delete_wrapper,
            "names": names_wrapper,
            "is_empty": is_empty_wrapper,
        }
        with patch.multiple(Remote, **wrappers):
            report = vault.upload(source)
        self.assertEqual(report.done, ["versioned.txt"])
        self.assertEqual(report.failed, [])

        object_uploads = [
            i for i, (method, key) in enumerate(record)
            if method == "upload" and key and key.startswith("objects/")
        ]
        index_uploads = [
            i for i, (method, key) in enumerate(record)
            if method == "upload" and key and key.startswith("index/")
        ]
        self.assertTrue(object_uploads)
        self.assertTrue(index_uploads)
        index_upload = index_uploads[0]
        self.assertTrue(all(i < index_upload for i in object_uploads))

        index_downloads_after = [
            i for i, (method, key) in enumerate(record)
            if method == "download" and key and key.startswith("index/")
            and i > index_upload
        ]
        self.assertTrue(index_downloads_after)
        index_download = index_downloads_after[0]

        deletes = [i for i, (method, _key) in enumerate(record)
                   if method == "delete"]
        self.assertTrue(deletes)
        self.assertGreater(deletes[0], index_download)

        new_generation = int(
            Path(record[index_upload][1]).stem
        )
        self.assertEqual(state_at_first_delete, [new_generation])
        self.assertEqual(
            self.read_json(self.vault_dir / "state.json")["generation"],
            new_generation,
        )
        self.assert_work_empty()


# -- 3. Two computers ------------------------------------------------------


class TwoComputersTestCase(VaultTestCase):
    def test_second_computer_uploads_between_index_and_first_delete(self):
        code = self.create()
        first = self.open_it()
        first.upload(self.write_source("shared.txt", b"shared v1"))

        second_dir = self.root / "vault2"
        recover_vault(
            second_dir,
            str(self.cloud_dir),
            code,
            self.passphrase,
            params=self.params,
        )

        shared = self.root / "sources" / "shared.txt"
        shared.write_bytes(b"shared v2")
        from_b = self.write_source("from-b.txt", b"from b")

        original_delete = Remote.delete
        state = {"triggered": False, "in_b": False, "b_report": None,
                 "b_indexes": None, "b_error": None}

        case = self

        def delete_wrapper(self, *args, **kwargs):
            if not state["triggered"] and not state["in_b"]:
                state["triggered"] = True
                state["in_b"] = True
                try:
                    second = open_vault(second_dir, case.passphrase)
                    state["b_report"] = second.upload(from_b)
                    state["b_indexes"] = case.cloud_index_names()
                except BaseException as exc:  # re-raised below
                    state["b_error"] = exc
                finally:
                    state["in_b"] = False
                if state["b_error"] is not None:
                    raise state["b_error"]
            return original_delete(self, *args, **kwargs)

        with patch.object(Remote, "delete", delete_wrapper):
            report = first.upload(shared)

        self.assertTrue(state["triggered"])
        self.assertIsNone(state["b_error"])
        self.assertEqual(report.done, ["shared.txt"])
        self.assertEqual(report.failed, [])
        self.assertEqual(state["b_report"].done, ["from-b.txt"])
        self.assertEqual(state["b_report"].failed, [])

        self.assertEqual(
            sorted(entry.path for entry in self.open_it().list_files()),
            ["from-b.txt", "shared.txt"],
        )
        self.assertEqual(
            sorted(entry.path
                   for entry in open_vault(second_dir, self.passphrase)
                   .list_files()),
            ["from-b.txt", "shared.txt"],
        )
        # B's index is a higher number and must survive A's deletes.
        self.assertTrue(state["b_indexes"])
        b_index = state["b_indexes"][-1]
        self.assertIn(b_index, self.cloud_index_names())
        self.assert_work_empty()
        self.assert_work_empty(folder=second_dir)


# -- 4. Listing tricks -----------------------------------------------------


class ListingTrickTestCase(VaultTestCase):
    def _check_listing_trick(self, trick):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("initial.txt", b"initial"))
        generation_before = self.read_json(
            self.vault_dir / "state.json"
        )["generation"]
        indexes_before = self.cloud_index_names()
        objects_before = self.cloud_object_names()

        original_names = Remote.names
        count = {"index": 0}

        def names_wrapper(self, folder):
            if folder == "index":
                count["index"] += 1
                result = list(original_names(self, folder))
                if count["index"] == 2:
                    if trick == "lowest":
                        return result[:1]
                    if trick == "empty":
                        return []
                    if trick == "higher":
                        numbers = [
                            int(Path(name).stem) for name in result
                        ]
                        return result + [
                            f"{max(numbers) + 10:012d}.cvlt"
                        ]
                    raise AssertionError(trick)
                return result
            return original_names(self, folder)

        with patch.object(Remote, "names", names_wrapper):
            with self.assertRaises(VaultStateError):
                vault.upload(self.write_source("new.txt", b"new"))

        self.assertGreaterEqual(count["index"], 2)
        self.assertEqual(
            self.read_json(self.vault_dir / "state.json")["generation"],
            generation_before,
        )
        self.assertEqual(self.cloud_index_names(), indexes_before)
        self.assertEqual(self.cloud_object_names(), objects_before)
        self.assert_work_empty()

    def test_second_index_listing_only_lowest(self):
        self._check_listing_trick("lowest")

    def test_second_index_listing_empty(self):
        self._check_listing_trick("empty")

    def test_second_index_listing_additional_higher(self):
        self._check_listing_trick("higher")


# -- 5. Damaged higher index ------------------------------------------------


class DamagedHigherIndexTestCase(VaultTestCase):
    DAMAGED = "000000000003.cvlt"

    def _make_damaged_higher_index(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("first.txt", b"first"))
        damaged = bytearray(
            (self.cloud_dir / "index" / "000000000002.cvlt").read_bytes()
        )
        damaged[-1] ^= 0xFF
        (self.cloud_dir / "index" / self.DAMAGED).write_bytes(bytes(damaged))
        return vault

    def test_upload_refuses_unseen_damaged_higher_index(self):
        self._make_damaged_higher_index()
        with self.assertRaises(VaultStateError) as ctx:
            self.open_it().upload(self.write_source("second.txt", b"second"))
        self.assertIn(self.DAMAGED, str(ctx.exception))
        self.assertTrue((self.cloud_dir / "index" / self.DAMAGED).is_file())
        self.assert_work_empty()

    def test_list_uses_older_index_with_warning(self):
        self._make_damaged_higher_index()
        vault = self.open_it()
        self.assertEqual(
            [entry.path for entry in vault.list_files()], ["first.txt"]
        )
        self.assertTrue(vault.warnings)
        self.assert_work_empty()

    def test_unfinished_higher_index_allows_upload(self):
        self._make_damaged_higher_index()
        # "unfinished" holds [generation, index id] pairs; the id is
        # bytes 5 to 20 of the damaged index file, as hex.
        damaged_id = (
            (self.cloud_dir / "index" / self.DAMAGED)
            .read_bytes()[5:21]
            .hex()
        )
        state = self.read_json(self.vault_dir / "state.json")
        state["unfinished"] = [[3, damaged_id]]
        (self.vault_dir / "state.json").write_text(
            json.dumps(state, sort_keys=True, separators=(",", ":")),
            encoding="ascii",
        )
        report = self.open_it().upload(
            self.write_source("second.txt", b"second")
        )
        self.assertEqual(report.done, ["second.txt"])
        self.assertEqual(report.failed, [])
        self.assertIn("000000000004.cvlt", self.cloud_index_names())
        self.assertEqual(
            sorted(entry.path for entry in self.open_it().list_files()),
            ["first.txt", "second.txt"],
        )
        self.assert_work_empty()

    def test_full_unfinished_list_does_not_block_uploads(self):
        self.create()
        state = self.read_json(self.vault_dir / "state.json")
        state["unfinished"] = [[2, f"{n:032x}"] for n in range(1000)]
        (self.vault_dir / "state.json").write_text(
            json.dumps(state), encoding="ascii"
        )
        report = self.open_it().upload(self.write_source("a.txt", b"a"))
        self.assertEqual(report.done, ["a.txt"])
        after = self.read_json(self.vault_dir / "state.json")
        self.assertEqual(after["unfinished"], [])

    def test_too_short_own_index_is_named_as_probably_own(self):
        self.create()
        state = self.read_json(self.vault_dir / "state.json")
        state["unfinished"] = [[2, "a" * 32]]
        (self.vault_dir / "state.json").write_text(
            json.dumps(state), encoding="ascii"
        )
        (self.cloud_dir / "index" / "000000000002.cvlt").write_bytes(b"")
        with self.assertRaisesRegex(VaultStateError, "probably"):
            self.open_it().upload(self.write_source("a.txt", b"a"))


# -- 6. Restore faults ------------------------------------------------------


class RestoreFaultTestCase(VaultTestCase):
    def _upload_four(self):
        self.create()
        vault = self.open_it()
        for name, data in (
            ("a.txt", b"aaa"), ("b.txt", b"bbb"),
            ("c.txt", b"ccc"), ("d.txt", b"ddd"),
        ):
            self.assertEqual(
                vault.upload(self.write_source(name, data)).done, [name]
            )
        return vault

    def test_first_damaged_second_remote_error_restores_rest(self):
        vault = self._upload_four()
        entries = {entry.path: entry for entry in vault.list_files()}
        a_object = self.cloud_dir / "objects" / (entries["a.txt"].object_id + ".cvlt")
        damaged = bytearray(a_object.read_bytes())
        damaged[-1] ^= 0xFF
        a_object.write_bytes(bytes(damaged))
        b_name = "objects/" + entries["b.txt"].object_id + ".cvlt"

        original_download = Remote.download

        def download_wrapper(self, *args, **kwargs):
            name = args[0] if args else kwargs.get("name")
            if name == b_name:
                raise RemoteError("simulated failure for b")
            return original_download(self, *args, **kwargs)

        destination = self.root / "restored"
        with patch.object(Remote, "download", download_wrapper):
            report = vault.restore(destination)
        self.assertEqual(sorted(report.done), ["c.txt", "d.txt"])
        self.assertEqual(
            {path for path, _reason in report.failed}, {"a.txt", "b.txt"}
        )
        self.assertEqual((destination / "c.txt").read_bytes(), b"ccc")
        self.assertEqual((destination / "d.txt").read_bytes(), b"ddd")
        self.assertFalse((destination / "a.txt").exists())
        self.assertFalse((destination / "b.txt").exists())
        self.assert_work_empty()

    def test_report_tells_if_the_access_ended(self):
        """Only if nothing could be restored after that."""
        self.create()
        vault = self.open_it()
        for name in ("a", "b", "c"):
            vault.upload(self.write_file(self.root / name, b"x"))
        real = vault.remote.download
        error = AccessEndedError("gdrive")
        for lost, expected in (({1, 2}, error), ({1}, None), (set(), None)):
            with self.subTest(lost):
                left = [0, 1, 2]

                def download(name, *args):
                    if name.startswith("objects/") and left.pop(0) in lost:
                        raise error
                    return real(name, *args)

                with patch.object(vault.remote, "download", download):
                    report = vault.restore(self.root / f"out{len(lost)}")
                self.assertEqual(len(report.failed), len(lost))
                self.assertIs(report.access_ended, expected)

    def test_remote_error_for_every_file_stops_after_three_downloads(self):
        vault = self._upload_four()
        original_download = Remote.download
        attempts = {"objects": 0}

        def download_wrapper(self, *args, **kwargs):
            name = args[0] if args else kwargs.get("name")
            if name and name.startswith("objects/"):
                attempts["objects"] += 1
                raise RemoteError("simulated failure for every object")
            return original_download(self, *args, **kwargs)

        destination = self.root / "restored"
        with patch.object(Remote, "download", download_wrapper):
            report = vault.restore(destination)
        self.assertEqual(attempts["objects"], 3)
        self.assertEqual(report.done, [])
        self.assertEqual(
            {path for path, _reason in report.failed},
            {"a.txt", "b.txt", "c.txt", "d.txt"},
        )
        self.assertEqual(list(destination.rglob("*")), [])
        self.assert_work_empty()


# -- 7. File / folder conflicts ----------------------------------------------


class FileFolderConflictTestCase(VaultTestCase):
    def test_file_becomes_folder(self):
        self.create()
        vault = self.open_it()
        source = self.make_tree(
            self.root / "sources" / "d",
            {"x": b"x-file", "other.txt": b"other-v1"},
        )
        self.assertEqual(
            sorted(vault.upload(source).done), ["d/other.txt", "d/x"]
        )
        (source / "x").unlink()
        self.write_file(source / "x" / "inner", b"inner")
        self.write_file(source / "other.txt", b"other-v2")

        report = vault.upload(source)

        self.assertIn("d/other.txt", report.done)
        self.assertEqual(
            {path for path, _reason in report.failed}, {"d/x/inner"}
        )
        for path, reason in report.failed:
            if path == "d/x/inner":
                self.assertIn("d/x", reason)
        self.assertNotIn("d/x/inner", report.done)
        self.assert_work_empty()

    def test_folder_becomes_file(self):
        self.create()
        vault = self.open_it()
        source = self.make_tree(
            self.root / "sources" / "d",
            {"x/inner": b"inner", "other.txt": b"other-v1"},
        )
        self.assertEqual(
            sorted(vault.upload(source).done),
            ["d/other.txt", "d/x/inner"],
        )
        shutil.rmtree(source / "x")
        self.write_file(source / "x", b"x-file")
        self.write_file(source / "other.txt", b"other-v2")

        report = vault.upload(source)

        self.assertIn("d/other.txt", report.done)
        self.assertEqual(
            {path for path, _reason in report.failed}, {"d/x"}
        )
        for path, reason in report.failed:
            if path == "d/x":
                self.assertIn("d/x/inner", reason)
        self.assertNotIn("d/x", report.done)
        self.assert_work_empty()


# -- 8. Overlap ---------------------------------------------------------------


class OverlapTestCase(VaultTestCase):
    def test_create_vault_inside_cloud(self):
        inside = self.cloud_dir / "inside-vault"
        with self.assertRaises(ValueError):
            self.create(folder=inside, cloud=self.cloud_dir)
        self.assertFalse(inside.exists())
        self.assertEqual(list(self.cloud_dir.iterdir()), [])

    def test_create_cloud_inside_vault(self):
        vault_dir = self.root / "overlap-vault"
        with self.assertRaises(ValueError):
            self.create(folder=vault_dir, cloud=vault_dir / "cloud")
        self.assertFalse(vault_dir.exists())

    def test_create_vault_equal_to_cloud(self):
        with self.assertRaises(ValueError):
            self.create(folder=self.cloud_dir, cloud=self.cloud_dir)
        self.assertEqual(list(self.cloud_dir.iterdir()), [])

        same = self.root / "same"
        with self.assertRaises(ValueError):
            self.create(folder=same, cloud=same)
        self.assertFalse(same.exists())

    def test_recover_overlapping_folders(self):
        code = self.create()
        with self.assertRaises(ValueError):
            recover_vault(
                self.cloud_dir / "inside-vault",
                str(self.cloud_dir),
                code,
                self.passphrase,
                params=self.params,
            )
        self.assertFalse((self.cloud_dir / "inside-vault").exists())

        folder = self.root / "recover-vault"
        with self.assertRaises(ValueError):
            recover_vault(
                folder,
                str(folder / "cloud"),
                code,
                self.passphrase,
                params=self.params,
            )
        self.assertFalse(folder.exists())

        same = self.root / "recover-same"
        with self.assertRaises(ValueError):
            recover_vault(
                same, str(same), code, self.passphrase, params=self.params
            )
        self.assertFalse(same.exists())

    def test_restore_into_vault_or_cloud(self):
        vault, _source = self.make_uploaded_tree()
        with self.assertRaises(ValueError):
            vault.restore(self.vault_dir)
        with self.assertRaises(ValueError):
            vault.restore(self.cloud_dir)
        with self.assertRaises(ValueError):
            vault.restore(self.vault_dir / "nested")
        with self.assertRaises(ValueError):
            vault.restore(self.cloud_dir / "nested")
        self.assert_work_empty()

    def test_stored_path_leading_into_vault_folder_fails(self):
        self.create()
        vault = self.open_it()
        self.assertEqual(self.vault_dir.name, "vault")
        vault.upload(
            self.write_source("evil.txt", b"evil"),
            stored_as="vault/evil.txt",
        )
        config_before = (self.vault_dir / "config.json").read_bytes()

        destination = self.vault_dir.parent
        report = vault.restore(
            destination, path="vault/evil.txt", overwrite=True
        )
        self.assertEqual(report.done, [])
        self.assertEqual(
            {path for path, _reason in report.failed}, {"vault/evil.txt"}
        )
        self.assertEqual(
            (self.vault_dir / "config.json").read_bytes(), config_before
        )
        self.assertFalse((self.vault_dir / "evil.txt").exists())
        self.assert_work_empty()

    def test_stored_name_equal_to_vault_folder_fails(self):
        self.create()
        vault = self.open_it()
        vault.upload(
            self.write_source("evil.txt", b"evil"), stored_as="vault"
        )
        config_before = (self.vault_dir / "config.json").read_bytes()

        report = vault.restore(
            self.vault_dir.parent, path="vault", overwrite=True
        )
        self.assertEqual(report.done, [])
        self.assertEqual(
            {path for path, _reason in report.failed}, {"vault"}
        )
        self.assertEqual(
            (self.vault_dir / "config.json").read_bytes(), config_before
        )
        self.assertTrue(self.vault_dir.is_dir())
        self.assert_work_empty()


# -- 9. create_vault failure and reentrancy ------------------------------------


class CreateFailureTestCase(VaultTestCase):
    def test_create_download_failure_after_index_sent_cleans_up(self):
        self.vault_dir.mkdir()
        original_upload = Remote.upload
        original_download = Remote.download
        sent = {"index": False}

        def upload_wrapper(self, *args, **kwargs):
            result = original_upload(self, *args, **kwargs)
            name = args[1] if len(args) > 1 else kwargs.get("name")
            if name and name.startswith("index/"):
                sent["index"] = True
            return result

        def download_wrapper(self, *args, **kwargs):
            if sent["index"]:
                raise RemoteError("simulated failure after index sent")
            return original_download(self, *args, **kwargs)

        with (
            patch.object(Remote, "upload", upload_wrapper),
            patch.object(Remote, "download", download_wrapper),
        ):
            with self.assertRaises(RemoteError):
                self.create()
        self.assertTrue(sent["index"])
        self.assertTrue(self.vault_dir.is_dir())
        self.assertEqual(list(self.vault_dir.iterdir()), [])
        self.assertEqual(
            [p for p in self.cloud_dir.rglob("*") if not p.is_dir()], []
        )

        # Creating works afterwards.
        self.assertTrue(self.create())
        self.assertEqual(self.open_it().list_files(), [])
        self.assert_work_empty()

    def test_nested_create_on_same_empty_folder_outer_still_works(self):
        self.vault_dir.mkdir()
        original_upload = Remote.upload
        state = {"entered": False, "inner_error": None, "inner_code": None}

        case = self

        def upload_wrapper(self, *args, **kwargs):
            if not state["entered"]:
                state["entered"] = True
                try:
                    state["inner_code"] = case.create(
                        folder=case.vault_dir, cloud=case.cloud_dir
                    )
                except BaseException as exc:
                    state["inner_error"] = exc
            return original_upload(self, *args, **kwargs)

        with patch.object(Remote, "upload", upload_wrapper):
            code = self.create()

        self.assertTrue(state["entered"])
        self.assertIsNone(state["inner_code"])
        self.assertIsInstance(state["inner_error"], VaultStateError)
        self.assertTrue(code)
        self.assertTrue((self.vault_dir / "vault.key").is_file())
        self.assertTrue((self.vault_dir / "config.json").is_file())
        self.assertEqual(
            self.read_json(self.vault_dir / "state.json")["generation"], 1
        )
        self.assertEqual(self.cloud_index_names(), ["000000000001.cvlt"])
        self.assertEqual(self.open_it().list_files(), [])
        self.assert_work_empty()


# -- 10. Oversized / folder objects --------------------------------------------


class OversizedObjectTestCase(VaultTestCase):
    def _upload_two(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("a.txt", b"small a"))
        vault.upload(self.write_source("b.txt", b"small b"))
        return vault

    def test_object_replaced_by_much_larger_file(self):
        vault = self._upload_two()
        entries = {entry.path: entry for entry in vault.list_files()}
        a_object = self.cloud_dir / "objects" / (entries["a.txt"].object_id + ".cvlt")
        a_object.write_bytes(b"X" * (5 * 1024 * 1024))
        self.assertGreater(a_object.stat().st_size, 1024 * 1024)

        destination = self.root / "restored"
        report = vault.restore(destination)
        self.assertEqual(report.done, ["b.txt"])
        self.assertEqual(
            {path for path, _reason in report.failed}, {"a.txt"}
        )
        self.assertEqual((destination / "b.txt").read_bytes(), b"small b")
        self.assertFalse((destination / "a.txt").exists())
        self.assert_work_empty()

    def test_object_replaced_by_folder(self):
        vault = self._upload_two()
        entries = {entry.path: entry for entry in vault.list_files()}
        a_object = self.cloud_dir / "objects" / (entries["a.txt"].object_id + ".cvlt")
        a_object.unlink()
        a_object.mkdir()

        destination = self.root / "restored"
        report = vault.restore(destination)
        self.assertEqual(report.done, ["b.txt"])
        self.assertEqual(
            {path for path, _reason in report.failed}, {"a.txt"}
        )
        self.assertEqual((destination / "b.txt").read_bytes(), b"small b")
        self.assertFalse((destination / "a.txt").exists())
        self.assert_work_empty()


# -- 11. Tampered / misnamed indexes ---------------------------------------------


class TamperedIndexTestCase(VaultTestCase):
    def test_same_generation_different_index_id_is_tampered(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("hello.txt", b"hello"))
        state = self.read_json(self.vault_dir / "state.json")
        state["index_id"] = "0" * 32 if state["index_id"] != "0" * 32 else "1" * 32
        (self.vault_dir / "state.json").write_text(
            json.dumps(state, sort_keys=True, separators=(",", ":")),
            encoding="ascii",
        )
        with self.assertRaises(TamperedError):
            self.open_it().list_files()
        self.assert_work_empty()

    def test_index_under_different_number_is_skipped_with_warning(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("first.txt", b"first"))
        source = self.cloud_dir / "index" / "000000000002.cvlt"
        (self.cloud_dir / "index" / "000000000003.cvlt").write_bytes(
            source.read_bytes()
        )
        reader = self.open_it()
        self.assertEqual(
            [entry.path for entry in reader.list_files()], ["first.txt"]
        )
        self.assertTrue(reader.warnings)
        self.assert_work_empty()


# -- 12. Missing object warning ----------------------------------------------------


class MissingObjectWarningTestCase(VaultTestCase):
    def test_list_files_warns_with_path_for_missing_object(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("a.txt", b"a"))
        vault.upload(self.write_source("b.txt", b"b"))
        entries = {entry.path: entry for entry in vault.list_files()}
        (self.cloud_dir / "objects" / (entries["b.txt"].object_id + ".cvlt")).unlink()

        reader = self.open_it()
        self.assertEqual(
            sorted(entry.path for entry in reader.list_files()),
            ["a.txt", "b.txt"],
        )
        self.assertTrue(
            any("b.txt" in warning for warning in reader.warnings),
            reader.warnings,
        )
        self.assert_work_empty()


if __name__ == "__main__":
    unittest.main()
