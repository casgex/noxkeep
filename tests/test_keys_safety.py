"""Safety tests for cloudvault.keys.

Derived only from DESIGN.md, in particular the "Replacing files
safely", "Errors" and "Keys" sections.  The implementation is not
present in this tree; these tests use only the documented public API
and patch ``os.*`` and ``cloudvault.keys.Argon2id`` through their
modules, as the implementation is documented to call them through
modules.

All key-file creation / loading / changing uses

    KdfParams(memory_kib=64, iterations=1, lanes=1)

except where a test explicitly exercises an out-of-range cost, which
by definition cannot use that parameter set.
"""

import errno
import json
import os
import socket
import stat
import unittest
from pathlib import Path
from unittest import mock

from cloudvault.errors import KeyFileError
from cloudvault.keys import (
    KdfParams,
    change_passphrase,
    create_key_file,
    load_key_file,
)

try:  # package import:  python -m unittest tests.test_keys_safety
    from tests.test_keys import (
        FAST,
        KNOWN_KEY,
        PASS,
        PASS2,
        KeysTestCase,
        _flip_hex,
    )
except ImportError:  # top-level import:  python -m unittest test_keys_safety
    from test_keys import (
        FAST,
        KNOWN_KEY,
        PASS,
        PASS2,
        KeysTestCase,
        _flip_hex,
    )


def _drop(key):
    return lambda obj: obj.pop(key)


def _drop_kdf(key):
    return lambda obj: obj["kdf"].pop(key)


# Out-of-range costs, as integer mutations of a valid key file.
# memory must satisfy 8 * lanes <= memory_kib <= 1048576,
# iterations 1..20, lanes 1..16.
_OUT_OF_RANGE_COST_MUTATIONS = {
    "memory-zero": lambda o: o["kdf"].__setitem__("memory_kib", 0),
    "memory-below-8-per-lane": lambda o: o["kdf"].__setitem__("memory_kib", 7),
    "memory-negative": lambda o: o["kdf"].__setitem__("memory_kib", -1),
    "memory-above-max": lambda o: o["kdf"].__setitem__("memory_kib", 1048577),
    "memory-huge": lambda o: o["kdf"].__setitem__("memory_kib", 2 ** 31),
    "memory-huge-2": lambda o: o["kdf"].__setitem__("memory_kib", 2 ** 63 - 1),
    "iterations-zero": lambda o: o["kdf"].__setitem__("iterations", 0),
    "iterations-negative": lambda o: o["kdf"].__setitem__("iterations", -1),
    "iterations-above-max": lambda o: o["kdf"].__setitem__("iterations", 21),
    "iterations-huge": lambda o: o["kdf"].__setitem__("iterations", 100000),
    "lanes-zero": lambda o: o["kdf"].__setitem__("lanes", 0),
    "lanes-negative": lambda o: o["kdf"].__setitem__("lanes", -1),
    "lanes-above-max": lambda o: o["kdf"].__setitem__("lanes", 17),
    "lanes-huge": lambda o: o["kdf"].__setitem__("lanes", 1000),
    # 64 KiB < 8 * 9 lanes: the memory/lanes relation, not either
    # bound alone, must be checked.
    "memory-too-small-for-9-lanes": lambda o: o["kdf"].__setitem__("lanes", 9),
    "memory-too-small-for-16-lanes": lambda o: o["kdf"].update(
        memory_kib=127, lanes=16),
    "memory-too-small-for-2-lanes": lambda o: o["kdf"].update(
        memory_kib=15, lanes=2),
}

# KdfParams outside the documented ranges.
_OUT_OF_RANGE_PARAMS = [
    KdfParams(memory_kib=0, iterations=1, lanes=1),
    KdfParams(memory_kib=7, iterations=1, lanes=1),
    KdfParams(memory_kib=-1, iterations=1, lanes=1),
    KdfParams(memory_kib=1048577, iterations=1, lanes=1),
    KdfParams(memory_kib=2 ** 31, iterations=1, lanes=1),
    KdfParams(memory_kib=64, iterations=1, lanes=9),
    KdfParams(memory_kib=127, iterations=1, lanes=16),
    KdfParams(memory_kib=64, iterations=0, lanes=1),
    KdfParams(memory_kib=64, iterations=-1, lanes=1),
    KdfParams(memory_kib=64, iterations=21, lanes=1),
    KdfParams(memory_kib=64, iterations=100000, lanes=1),
    KdfParams(memory_kib=64, iterations=1, lanes=0),
    KdfParams(memory_kib=64, iterations=1, lanes=-1),
    KdfParams(memory_kib=64, iterations=1, lanes=17),
    KdfParams(memory_kib=64, iterations=1, lanes=1000),
]


class TestLoadValidationBeforeArgon2(KeysTestCase):
    def _assert_load_rejected_without_argon2(self, path):
        with mock.patch("cloudvault.keys.Argon2id") as argon2id:
            with self.assertRaises(KeyFileError):
                load_key_file(path, PASS)
        argon2id.assert_not_called()

    def test_out_of_range_costs_never_call_argon2(self):
        for name, mutate in _OUT_OF_RANGE_COST_MUTATIONS.items():
            with self.subTest(cost=name):
                path, _ = self._mutated(
                    mutate, path=self.dir / f"cost-{name}.json")
                self._assert_load_rejected_without_argon2(path)

    def test_malformed_fields_never_call_argon2(self):
        mutations = {
            "format-wrong": lambda o: o.__setitem__("format", "other"),
            "format-trailing-space": lambda o: o.__setitem__(
                "format", "cloudvault-key "),
            "format-as-int": lambda o: o.__setitem__("format", 1),
            "format-as-none": lambda o: o.__setitem__("format", None),
            "version-zero": lambda o: o.__setitem__("version", 0),
            "version-two": lambda o: o.__setitem__("version", 2),
            "version-negative": lambda o: o.__setitem__("version", -1),
            "version-as-string": lambda o: o.__setitem__("version", "1"),
            "version-as-float": lambda o: o.__setitem__("version", 1.0),
            "version-as-bool": lambda o: o.__setitem__("version", True),
            "version-as-none": lambda o: o.__setitem__("version", None),
            "vault_id-empty": lambda o: o.__setitem__("vault_id", ""),
            "vault_id-short": lambda o: o.__setitem__("vault_id", "ab" * 15),
            "vault_id-long": lambda o: o.__setitem__("vault_id", "ab" * 17),
            "vault_id-non-hex": lambda o: o.__setitem__("vault_id", "zz" * 16),
            "vault_id-as-int": lambda o: o.__setitem__("vault_id", 123),
            "vault_id-as-none": lambda o: o.__setitem__("vault_id", None),
            "kdf-as-list": lambda o: o.__setitem__("kdf", []),
            "kdf-as-string": lambda o: o.__setitem__("kdf", "argon2id"),
            "kdf-as-none": lambda o: o.__setitem__("kdf", None),
            "kdf.name-wrong": lambda o: o["kdf"].__setitem__("name", "argon2i"),
            "kdf.name-case": lambda o: o["kdf"].__setitem__("name", "Argon2id"),
            "kdf.name-as-int": lambda o: o["kdf"].__setitem__("name", 3),
            "kdf.name-as-none": lambda o: o["kdf"].__setitem__("name", None),
            "kdf.salt-empty": lambda o: o["kdf"].__setitem__("salt", ""),
            "kdf.salt-short": lambda o: o["kdf"].__setitem__("salt", "ab" * 15),
            "kdf.salt-long": lambda o: o["kdf"].__setitem__("salt", "ab" * 17),
            "kdf.salt-non-hex": lambda o: o["kdf"].__setitem__(
                "salt", "zz" * 16),
            "kdf.salt-as-int": lambda o: o["kdf"].__setitem__("salt", 123),
            "kdf.memory_kib-as-string": lambda o: o["kdf"].__setitem__(
                "memory_kib", "64"),
            "kdf.memory_kib-as-float": lambda o: o["kdf"].__setitem__(
                "memory_kib", 64.0),
            "kdf.memory_kib-as-bool": lambda o: o["kdf"].__setitem__(
                "memory_kib", True),
            "kdf.memory_kib-as-none": lambda o: o["kdf"].__setitem__(
                "memory_kib", None),
            "kdf.iterations-as-string": lambda o: o["kdf"].__setitem__(
                "iterations", "1"),
            "kdf.iterations-as-float": lambda o: o["kdf"].__setitem__(
                "iterations", 1.0),
            "kdf.iterations-as-bool": lambda o: o["kdf"].__setitem__(
                "iterations", True),
            "kdf.iterations-as-none": lambda o: o["kdf"].__setitem__(
                "iterations", None),
            "kdf.lanes-as-string": lambda o: o["kdf"].__setitem__("lanes", "1"),
            "kdf.lanes-as-float": lambda o: o["kdf"].__setitem__("lanes", 1.0),
            "kdf.lanes-as-bool": lambda o: o["kdf"].__setitem__("lanes", True),
            "kdf.lanes-as-none": lambda o: o["kdf"].__setitem__("lanes", None),
            "nonce-empty": lambda o: o.__setitem__("nonce", ""),
            "nonce-short": lambda o: o.__setitem__("nonce", "ab" * 11),
            "nonce-long": lambda o: o.__setitem__("nonce", "ab" * 13),
            "nonce-non-hex": lambda o: o.__setitem__("nonce", "zz" * 12),
            "nonce-as-int": lambda o: o.__setitem__("nonce", 123),
            "wrapped_key-empty": lambda o: o.__setitem__("wrapped_key", ""),
            "wrapped_key-short": lambda o: o.__setitem__(
                "wrapped_key", "ab" * 47),
            "wrapped_key-long": lambda o: o.__setitem__(
                "wrapped_key", "ab" * 49),
            "wrapped_key-non-hex": lambda o: o.__setitem__(
                "wrapped_key", "zz" * 48),
            "wrapped_key-as-int": lambda o: o.__setitem__("wrapped_key", 123),
            "missing-format": _drop("format"),
            "missing-version": _drop("version"),
            "missing-vault_id": _drop("vault_id"),
            "missing-kdf": _drop("kdf"),
            "missing-nonce": _drop("nonce"),
            "missing-wrapped_key": _drop("wrapped_key"),
            "missing-kdf.name": _drop_kdf("name"),
            "missing-kdf.salt": _drop_kdf("salt"),
            "missing-kdf.memory_kib": _drop_kdf("memory_kib"),
            "missing-kdf.iterations": _drop_kdf("iterations"),
            "missing-kdf.lanes": _drop_kdf("lanes"),
            "extra-top-level": lambda o: o.__setitem__("extra", 1),
            "extra-kdf-field": lambda o: o["kdf"].__setitem__("extra", 1),
        }
        for name, mutate in mutations.items():
            with self.subTest(field=name):
                path, _ = self._mutated(
                    mutate, path=self.dir / f"bad-{name}.json")
                self._assert_load_rejected_without_argon2(path)

    def test_malformed_raw_contents_never_call_argon2(self):
        for index, raw in enumerate((
            b"",
            b"not json at all",
            b"[1, 2, 3]",
            b'"a string"',
            b"null",
            b"42",
            b"{}",
            b'{"format": "cloudvault-key", "version": 1',
        )):
            with self.subTest(raw=raw):
                path = self.dir / f"raw-{index}.json"
                path.write_bytes(raw)
                self._assert_load_rejected_without_argon2(path)

    def test_oversized_file_never_calls_argon2(self):
        path, _ = self._create()
        padded = path.read_bytes() + b" " * (64 * 1024 + 1 - len(path.read_bytes()))
        self.assertGreater(len(padded), 64 * 1024)
        path.write_bytes(padded)
        self._assert_load_rejected_without_argon2(path)


class TestOutOfRangeCostsOnWrite(KeysTestCase):
    def test_create_out_of_range_gives_value_error_and_no_file(self):
        for index, params in enumerate(_OUT_OF_RANGE_PARAMS):
            with self.subTest(params=params):
                path = self.dir / f"badcost-{index}.json"
                with self.assertRaises(ValueError):
                    create_key_file(path, PASS, master_key=KNOWN_KEY,
                                    params=params)
                self.assertFalse(path.exists())
                self.assertEqual({p.name for p in self.dir.iterdir()}, set())

    def test_change_out_of_range_gives_value_error_and_old_file_unchanged(self):
        path, key = self._create(master_key=KNOWN_KEY)
        before = path.read_bytes()
        for params in _OUT_OF_RANGE_PARAMS:
            with self.subTest(params=params):
                with self.assertRaises(ValueError):
                    change_passphrase(path, PASS, PASS2, params=params)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual({p.name for p in self.dir.iterdir()},
                                 {path.name})
        self.assertEqual(load_key_file(path, PASS), key)
        with self.assertRaises(KeyFileError):
            load_key_file(path, PASS2)


class TestWriteAndSyncFailures(KeysTestCase):
    def _assert_no_temp_left(self, names_before):
        self.assertEqual({p.name for p in self.dir.iterdir()}, names_before)

    def test_create_os_write_enospc_leaves_no_file(self):
        def fail_write(*args, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch("os.write", side_effect=fail_write):
            with self.assertRaises(OSError) as caught:
                create_key_file(self.path, PASS, master_key=KNOWN_KEY,
                                params=FAST)
        self.assertEqual(caught.exception.errno, errno.ENOSPC)
        self.assertFalse(self.path.exists())
        self._assert_no_temp_left(set())

    def test_create_os_fsync_eio_leaves_no_file(self):
        def fail_fsync(*args, **kwargs):
            raise OSError(errno.EIO, "Input/output error")

        with mock.patch("os.fsync", side_effect=fail_fsync):
            with self.assertRaises(OSError) as caught:
                create_key_file(self.path, PASS, master_key=KNOWN_KEY,
                                params=FAST)
        self.assertEqual(caught.exception.errno, errno.EIO)
        self.assertFalse(self.path.exists())
        self._assert_no_temp_left(set())

    def test_change_os_write_enospc_preserves_old_file(self):
        path, key = self._create(master_key=KNOWN_KEY)
        before = path.read_bytes()
        names_before = {p.name for p in self.dir.iterdir()}

        def fail_write(*args, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch("os.write", side_effect=fail_write):
            with self.assertRaises(OSError) as caught:
                change_passphrase(path, PASS, PASS2, params=FAST)
        self.assertEqual(caught.exception.errno, errno.ENOSPC)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(load_key_file(path, PASS), key)
        with self.assertRaises(KeyFileError):
            load_key_file(path, PASS2)
        self._assert_no_temp_left(names_before)

    def test_change_os_fsync_eio_preserves_old_file(self):
        path, key = self._create(master_key=KNOWN_KEY)
        before = path.read_bytes()
        names_before = {p.name for p in self.dir.iterdir()}

        def fail_fsync(*args, **kwargs):
            raise OSError(errno.EIO, "Input/output error")

        with mock.patch("os.fsync", side_effect=fail_fsync):
            with self.assertRaises(OSError) as caught:
                change_passphrase(path, PASS, PASS2, params=FAST)
        self.assertEqual(caught.exception.errno, errno.EIO)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(load_key_file(path, PASS), key)
        with self.assertRaises(KeyFileError):
            load_key_file(path, PASS2)
        self._assert_no_temp_left(names_before)


class TestLastFolderSyncIgnored(KeysTestCase):
    def test_folder_fsync_after_replace_failing_is_ignored(self):
        path, key = self._create(master_key=KNOWN_KEY)
        real_fsync = os.fsync
        real_replace = os.replace
        state = {"replaced": False, "post_replace_dir_fsync": False}

        def fsync(fd, *args, **kwargs):
            if state["replaced"] and stat.S_ISDIR(os.fstat(fd).st_mode):
                state["post_replace_dir_fsync"] = True
                raise OSError(errno.EIO, "Input/output error")
            return real_fsync(fd, *args, **kwargs)

        def replace(src, dst, *args, **kwargs):
            state["replaced"] = True
            return real_replace(src, dst, *args, **kwargs)

        with mock.patch("os.fsync", side_effect=fsync), \
                mock.patch("os.replace", side_effect=replace):
            change_passphrase(path, PASS, PASS2, params=FAST)

        self.assertTrue(state["replaced"])
        self.assertTrue(state["post_replace_dir_fsync"],
                        "no folder fsync after os.replace was attempted")
        self.assertEqual(load_key_file(path, PASS2), key)
        with self.assertRaises(KeyFileError):
            load_key_file(path, PASS)
        self.assertEqual({p.name for p in self.dir.iterdir()}, {path.name})


class TestSyncOrder(KeysTestCase):
    def _recorders(self):
        events = []
        real_fsync = os.fsync
        real_replace = os.replace
        real_link = os.link

        def fsync(fd, *args, **kwargs):
            kind = "fsync_dir" if stat.S_ISDIR(os.fstat(fd).st_mode) \
                else "fsync_file"
            result = real_fsync(fd, *args, **kwargs)
            events.append(kind)
            return result

        def replace(src, dst, *args, **kwargs):
            events.append("replace")
            return real_replace(src, dst, *args, **kwargs)

        def link(src, dst, *args, **kwargs):
            events.append("link")
            return real_link(src, dst, *args, **kwargs)

        return events, fsync, replace, link

    def test_change_passphrase_sync_order(self):
        path, _ = self._create(master_key=KNOWN_KEY)
        events, fsync, replace, link = self._recorders()
        with mock.patch("os.fsync", side_effect=fsync), \
                mock.patch("os.replace", side_effect=replace), \
                mock.patch("os.link", side_effect=link):
            change_passphrase(path, PASS, PASS2, params=FAST)
        self.assertEqual(events,
                         ["fsync_file", "fsync_dir", "replace", "fsync_dir"])

    def test_create_key_file_sync_order(self):
        events, fsync, _replace, _link = self._recorders()
        with mock.patch("os.fsync", side_effect=fsync):
            create_key_file(self.path, PASS, master_key=KNOWN_KEY,
                            params=FAST)
        self.assertEqual(events, ["fsync_file", "fsync_dir"])


class TestShortWrites(KeysTestCase):
    def _capped_write(self, limit, calls):
        real_write = os.write

        def capped_write(fd, data, *args, **kwargs):
            calls.append(len(data))
            return real_write(fd, data[:limit], *args, **kwargs)

        return capped_write

    def test_create_with_at_most_10_bytes_per_write(self):
        calls = []
        with mock.patch("os.write", side_effect=self._capped_write(10, calls)):
            key = create_key_file(self.path, PASS, master_key=KNOWN_KEY,
                                  params=FAST)
        self.assertGreater(len(calls), 1)
        self.assertEqual(key, KNOWN_KEY)
        self.assertEqual(load_key_file(self.path, PASS), KNOWN_KEY)
        json.loads(Path(self.path).read_text(encoding="utf-8"))

    def test_change_with_at_most_10_bytes_per_write(self):
        path, key = self._create(master_key=KNOWN_KEY)
        calls = []
        with mock.patch("os.write", side_effect=self._capped_write(10, calls)):
            change_passphrase(path, PASS, PASS2, params=FAST)
        self.assertGreater(len(calls), 1)
        self.assertEqual(load_key_file(path, PASS2), key)
        with self.assertRaises(KeyFileError):
            load_key_file(path, PASS)


class TestSurrogatePassphrase(KeysTestCase):
    # 11 ASCII characters plus U+DCFF (a lone surrogate): 12 characters,
    # but not encodable as UTF-8.
    SURROGATE_PASS = "12345678901" + chr(0xDCFF)

    def test_create_surrogate_passphrase_value_error_without_chaining(self):
        self.assertGreaterEqual(len(self.SURROGATE_PASS), 12)
        with self.assertRaises(ValueError) as caught:
            create_key_file(self.path, self.SURROGATE_PASS,
                            master_key=KNOWN_KEY, params=FAST)
        self.assertIsNone(caught.exception.__cause__)
        self.assertIsNone(caught.exception.__context__)
        self.assertFalse(self.path.exists())

    def test_load_surrogate_passphrase_key_file_error_without_chaining(self):
        path, key = self._create(master_key=KNOWN_KEY)
        with self.assertRaises(KeyFileError) as caught:
            load_key_file(path, self.SURROGATE_PASS)
        self.assertIsNone(caught.exception.__cause__)
        self.assertIsNone(caught.exception.__context__)
        self.assertEqual(load_key_file(path, PASS), key)


class TestWrongPassphraseMessage(KeysTestCase):
    def test_wrong_passphrase_message(self):
        path, _ = self._create()
        with self.assertRaises(KeyFileError) as caught:
            load_key_file(path, PASS2)
        self.assertIn("wrong passphrase", str(caught.exception))


class TestLongKeyFileName(KeysTestCase):
    def test_255_byte_name_create_load_and_change(self):
        name = "a" * 250 + ".json"
        self.assertEqual(len(name.encode("utf-8")), 255)
        path = self.dir / name
        key = create_key_file(path, PASS, master_key=KNOWN_KEY,
                              params=FAST)
        self.assertEqual(key, KNOWN_KEY)
        self.assertEqual(load_key_file(path, PASS), KNOWN_KEY)
        change_passphrase(path, PASS, PASS2, params=FAST)
        self.assertEqual(load_key_file(path, PASS2), KNOWN_KEY)
        with self.assertRaises(KeyFileError):
            load_key_file(path, PASS)


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "no Unix sockets")
class TestUnixSocketKeyFile(KeysTestCase):
    def test_unix_socket_is_key_file_error(self):
        sock_path = self.dir / "socket.json"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(sock_path))
            with self.assertRaises(KeyFileError):
                load_key_file(sock_path, PASS)
        finally:
            sock.close()


class TestOldCopyStillWorks(KeysTestCase):
    def test_copy_of_old_file_still_opens_after_change(self):
        path, key = self._create(master_key=KNOWN_KEY)
        copy_path = self.dir / "copy.json"
        copy_path.write_bytes(path.read_bytes())

        change_passphrase(path, PASS, PASS2, params=FAST)

        # Documented behaviour: changing the passphrase does not
        # change the master key, so an older copy still opens with
        # the older passphrase.
        self.assertEqual(load_key_file(copy_path, PASS), key)
        self.assertEqual(load_key_file(path, PASS2), key)
        with self.assertRaises(KeyFileError):
            load_key_file(copy_path, PASS2)
        with self.assertRaises(KeyFileError):
            load_key_file(path, PASS)


if __name__ == "__main__":
    unittest.main()
