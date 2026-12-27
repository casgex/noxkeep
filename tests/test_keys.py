"""Tests for cloudvault.keys and cloudvault.errors.

Derived only from the "Errors" and "Keys" sections of DESIGN.md.
The implementation is not present in this tree; tests use only the
documented public API.

All key-file creation / loading / changing uses the fast setting

    KdfParams(memory_kib=64, iterations=1, lanes=1)

except where a test explicitly exercises a boundary of the documented
loading ranges with a still-fast parameter set (e.g. memory 8 KiB,
lanes 16, iterations 20).  The default KdfParams values are checked
as attributes only, never by creating a file with them.
"""

import base64
import contextlib
import copy
import dataclasses
import hashlib
import json
import os
import re
import stat
import tempfile
import threading
import time
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

import cloudvault.keys as keys_module
from cloudvault._words import WORDS
from cloudvault.errors import (
    FormatError,
    KeyFileError,
    RecoveryCodeError,
    SourceChangedError,
    TamperedError,
    UnsafePathError,
    VaultError,
)
from cloudvault.keys import (
    WORD_COUNT,
    KdfParams,
    change_passphrase,
    create_key_file,
    from_recovery_code,
    generate_master_key,
    load_key_file,
    read_words,
    recovery_lines,
    to_recovery_code,
    word_number,
)

FAST = KdfParams(memory_kib=64, iterations=1, lanes=1)
PASS = "correct horse battery staple"          # >= 12 characters
PASS2 = "a second passphrase, also long"
KNOWN_KEY = bytes(range(32))                    # deterministic master key
SECRET_PASS = "S3cret-Passphrase-XYZ-12345"
SECRET_PASS_WRONG = "WrongSecret-98765-abcdef"
SHORT_SECRET = "XyZ9!"                          # distinctive, < 12 chars


def _flip_hex(value):
    """Return a hex string differing in exactly its first character."""
    return ("1" if value[0] == "0" else "0") + value[1:]


def _decompose(text):
    return unicodedata.normalize("NFD", text)


class KeysTestCase(unittest.TestCase):
    """Common fixtures: a fresh temporary directory per test."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "key.json"

    # -- helpers ---------------------------------------------------------

    def _create(self, *, passphrase=PASS, master_key=None, params=FAST,
                path=None, name=None):
        if path is None:
            path = self.dir / name if name else self.path
        key = create_key_file(path, passphrase, master_key=master_key,
                              params=params)
        return path, key

    @staticmethod
    def _read_json(path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    @staticmethod
    def _write_json(path, obj):
        Path(path).write_text(json.dumps(obj), encoding="utf-8")

    def _mutated(self, mutate, *, passphrase=PASS, master_key=KNOWN_KEY,
                 params=FAST, path=None):
        """Create a valid file, mutate its JSON, write it back.

        Returns (path, master_key).  The mutation is applied to a fresh
        copy of a freshly created file each time.
        """
        if path is None:
            path = self.path
        _, key = self._create(passphrase=passphrase,
                              master_key=master_key, params=params,
                              path=path)
        obj = self._read_json(path)
        mutate(obj)
        self._write_json(path, obj)
        return path, key

    def _mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)


class TestErrorHierarchy(unittest.TestCase):
    def test_vault_error_is_exception(self):
        self.assertTrue(issubclass(VaultError, Exception))

    def test_all_documented_subclasses(self):
        for cls in (KeyFileError, RecoveryCodeError, FormatError,
                    TamperedError, SourceChangedError, UnsafePathError):
            with self.subTest(cls=cls.__name__):
                self.assertTrue(issubclass(cls, VaultError))
                self.assertIsNot(cls, VaultError)

    def test_subclasses_are_distinct(self):
        classes = {KeyFileError, RecoveryCodeError, FormatError,
                   TamperedError, SourceChangedError, UnsafePathError}
        self.assertEqual(len(classes), 6)


class TestKdfParams(unittest.TestCase):
    def test_defaults(self):
        params = KdfParams()
        self.assertEqual(params.memory_kib, 262144)
        self.assertEqual(params.iterations, 3)
        self.assertEqual(params.lanes, 4)

    def test_explicit_values(self):
        params = KdfParams(memory_kib=64, iterations=1, lanes=1)
        self.assertEqual((params.memory_kib, params.iterations,
                          params.lanes), (64, 1, 1))

    def test_frozen(self):
        params = KdfParams(memory_kib=64, iterations=1, lanes=1)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            params.memory_kib = 128
        with self.assertRaises(dataclasses.FrozenInstanceError):
            params.iterations = 2
        with self.assertRaises(dataclasses.FrozenInstanceError):
            params.lanes = 2

    def test_equality(self):
        self.assertEqual(KdfParams(64, 1, 1), FAST)
        self.assertNotEqual(KdfParams(128, 1, 1), FAST)
        self.assertNotEqual(KdfParams(64, 2, 1), FAST)
        self.assertNotEqual(KdfParams(64, 1, 2), FAST)


class TestGenerateMasterKey(unittest.TestCase):
    def test_length_and_type(self):
        key = generate_master_key()
        self.assertIsInstance(key, bytes)
        self.assertEqual(len(key), 32)

    def test_successive_calls_differ(self):
        # 32 random bytes: a collision is cryptographically negligible.
        self.assertNotEqual(generate_master_key(), generate_master_key())


class TestCreateAndLoad(KeysTestCase):
    def test_round_trip_generated_key(self):
        path, key = self._create()
        self.assertIsInstance(key, bytes)
        self.assertEqual(len(key), 32)
        self.assertEqual(load_key_file(path, PASS), key)

    def test_round_trip_supplied_key(self):
        path, key = self._create(master_key=KNOWN_KEY)
        self.assertEqual(key, KNOWN_KEY)
        self.assertEqual(load_key_file(path, PASS), KNOWN_KEY)

    def test_two_creations_produce_different_random_fields(self):
        path1, _ = self._create(path=self.dir / "a.json")
        path2, _ = self._create(path=self.dir / "b.json")
        obj1, obj2 = self._read_json(path1), self._read_json(path2)
        self.assertNotEqual(obj1["vault_id"], obj2["vault_id"])
        self.assertNotEqual(obj1["kdf"]["salt"], obj2["kdf"]["salt"])
        self.assertNotEqual(obj1["nonce"], obj2["nonce"])

    def test_json_structure_and_field_formats(self):
        path, _ = self._create(params=KdfParams(memory_kib=128,
                                                iterations=2, lanes=2))
        raw = path.read_bytes()
        obj = json.loads(raw.decode("utf-8"))
        self.assertEqual(set(obj), {"format", "version", "vault_id",
                                    "kdf", "nonce", "wrapped_key"})
        self.assertEqual(obj["format"], "cloudvault-key")
        self.assertEqual(obj["version"], 1)
        self.assertIsInstance(obj["version"], int)
        self.assertRegex(obj["vault_id"], r"\A[0-9a-f]{32}\Z")
        self.assertEqual(set(obj["kdf"]),
                         {"name", "salt", "memory_kib", "iterations",
                          "lanes"})
        self.assertEqual(obj["kdf"]["name"], "argon2id")
        self.assertRegex(obj["kdf"]["salt"], r"\A[0-9a-f]{32}\Z")
        self.assertEqual(obj["kdf"]["memory_kib"], 128)
        self.assertEqual(obj["kdf"]["iterations"], 2)
        self.assertEqual(obj["kdf"]["lanes"], 2)
        for field in ("memory_kib", "iterations", "lanes"):
            self.assertIsInstance(obj["kdf"][field], int)
        self.assertRegex(obj["nonce"], r"\A[0-9a-f]{24}\Z")
        # 32-byte master key + 16-byte GCM tag = 48 bytes = 96 hex chars.
        self.assertRegex(obj["wrapped_key"], r"\A[0-9a-f]{96}\Z")

    def test_file_mode_0600(self):
        path, _ = self._create()
        self.assertEqual(self._mode(path), 0o600)

    def test_wrong_passphrase_is_key_file_error(self):
        path, _ = self._create()
        with self.assertRaises(KeyFileError):
            load_key_file(path, PASS2)

    def test_loading_does_not_check_passphrase_length(self):
        # A short passphrase at load time must fail as a wrong
        # passphrase (KeyFileError), not as a ValueError.
        path, _ = self._create()
        with self.assertRaises(KeyFileError):
            load_key_file(path, "short")
        with self.assertRaises(KeyFileError):
            load_key_file(path, "")

    def test_load_missing_file_is_oserror(self):
        with self.assertRaises(FileNotFoundError):
            load_key_file(self.dir / "does-not-exist.json", PASS)

    def test_load_directory_is_key_file_error(self):
        with self.assertRaises(KeyFileError):
            load_key_file(self.dir, PASS)

    def test_create_in_missing_directory_is_oserror(self):
        with self.assertRaises(FileNotFoundError):
            create_key_file(self.dir / "no-such-dir" / "key.json", PASS,
                            params=FAST)

    def test_supplied_master_key_must_be_32_bytes(self):
        for bad in (b"", bytes(31), bytes(33), bytes(64)):
            with self.subTest(length=len(bad)):
                path = self.dir / f"bad-{len(bad)}.json"
                with self.assertRaises(ValueError):
                    create_key_file(path, PASS, master_key=bad,
                                    params=FAST)
                self.assertFalse(path.exists())

    def test_short_passphrase_rejected_and_no_file_created(self):
        for bad in ("", "short", "12345678901"):  # 0, 5, 11 characters
            with self.subTest(passphrase=bad):
                path = self.dir / f"short-{len(bad)}.json"
                with self.assertRaises(ValueError):
                    create_key_file(path, bad, params=FAST)
                self.assertFalse(path.exists())

    def test_twelve_character_passphrase_accepted(self):
        path, key = self._create(passphrase="123456789012")
        self.assertEqual(load_key_file(path, "123456789012"), key)

    def test_existing_file_is_not_overwritten(self):
        path, key = self._create(master_key=KNOWN_KEY)
        before = path.read_bytes()
        with self.assertRaises(FileExistsError):
            create_key_file(path, PASS2, master_key=b"\xff" * 32,
                            params=FAST)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(load_key_file(path, PASS), key)
        self.assertEqual(self._mode(path), 0o600)

    def test_existing_empty_file_is_not_overwritten(self):
        self.path.write_bytes(b"")
        with self.assertRaises(FileExistsError):
            create_key_file(self.path, PASS, params=FAST)
        self.assertEqual(self.path.read_bytes(), b"")

    def test_load_empty_and_truncated_files(self):
        self.path.write_bytes(b"")
        with self.assertRaises(KeyFileError):
            load_key_file(self.path, PASS)
        path, _ = self._create(path=self.dir / "full.json")
        self.path.write_bytes(path.read_bytes()[:20])
        with self.assertRaises(KeyFileError):
            load_key_file(self.path, PASS)

    def test_load_non_json_and_non_object_json(self):
        for raw in (b"not json at all", b"[1, 2, 3]", b'"a string"',
                    b"null", b"42"):
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                with self.assertRaises(KeyFileError):
                    load_key_file(self.path, PASS)

    def test_boundary_kdf_parameters_accepted(self):
        # Lower bounds (memory = 8 * lanes), and high iterations /
        # lanes, all with tiny absolute cost so they stay fast.
        cases = [
            KdfParams(memory_kib=8, iterations=1, lanes=1),
            KdfParams(memory_kib=128, iterations=1, lanes=16),
            KdfParams(memory_kib=64, iterations=20, lanes=1),
        ]
        for index, params in enumerate(cases):
            with self.subTest(params=params):
                path, key = self._create(
                    params=params, path=self.dir / f"boundary-{index}.json")
                self.assertEqual(load_key_file(path, PASS), key)


class TestLoadSpecialFiles(KeysTestCase):
    def test_load_symlink_to_valid_key_file_is_key_file_error(self):
        path, _ = self._create()
        link = self.dir / "link.json"
        os.symlink(path, link)
        with self.assertRaises(KeyFileError):
            load_key_file(link, PASS)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "os.mkfifo unavailable")
    def test_load_named_pipe_is_key_file_error_without_blocking(self):
        pipe = self.dir / "pipe.json"
        os.mkfifo(pipe)
        outcome = {}

        def _load():
            try:
                outcome["result"] = load_key_file(pipe, PASS)
            except BaseException as exc:  # captured for assertion below
                outcome["exception"] = exc

        thread = threading.Thread(target=_load, daemon=True)
        thread.start()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive(),
                         "load_key_file blocked on a named pipe")
        self.assertNotIn("result", outcome)
        self.assertIsInstance(outcome.get("exception"), KeyFileError)

    def test_load_missing_file_is_file_not_found_error(self):
        with self.assertRaises(FileNotFoundError):
            load_key_file(self.dir / "missing.json", PASS)


class TestIndependentFormat(KeysTestCase):
    def test_file_opens_independently_with_only_documented_primitives(self):
        # Fixture creation through the package API; everything below
        # this point opens the file using only json, hashlib and
        # cryptography (Argon2id / AESGCM) -- no other package code.
        import hashlib
        import json
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

        passphrase = "independent verification passphrase"  # ASCII: NFC = itself
        path, _ = self._create(passphrase=passphrase,
                               master_key=KNOWN_KEY, params=FAST)

        obj = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(obj["format"], "cloudvault-key")
        self.assertEqual(obj["version"], 1)
        self.assertRegex(obj["vault_id"], r"\A[0-9a-f]{32}\Z")
        self.assertEqual(obj["kdf"]["name"], "argon2id")
        self.assertRegex(obj["kdf"]["salt"], r"\A[0-9a-f]{32}\Z")
        self.assertRegex(obj["nonce"], r"\A[0-9a-f]{24}\Z")
        self.assertRegex(obj["wrapped_key"], r"\A[0-9a-f]{96}\Z")

        kek = Argon2id(
            salt=bytes.fromhex(obj["kdf"]["salt"]),
            length=32,
            iterations=obj["kdf"]["iterations"],
            lanes=obj["kdf"]["lanes"],
            memory_cost=obj["kdf"]["memory_kib"],
        ).derive(passphrase.encode("utf-8"))

        # Additional data: every field except nonce and wrapped_key,
        # canonical JSON.
        aad_obj = {
            "format": obj["format"],
            "version": obj["version"],
            "vault_id": obj["vault_id"],
            "kdf": obj["kdf"],
        }
        aad = json.dumps(aad_obj, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")

        decrypted = AESGCM(kek).decrypt(
            bytes.fromhex(obj["nonce"]),
            bytes.fromhex(obj["wrapped_key"]),
            aad,
        )
        self.assertEqual(decrypted, KNOWN_KEY)
        self.assertEqual(hashlib.sha256(decrypted).hexdigest(),
                         hashlib.sha256(KNOWN_KEY).hexdigest())

        # Negative controls: the additional data really binds the
        # other fields, and the passphrase really derives the KEK.
        tampered_aad = dict(aad_obj)
        tampered_aad["vault_id"] = _flip_hex(obj["vault_id"])
        tampered = json.dumps(tampered_aad, sort_keys=True,
                              separators=(",", ":")).encode("utf-8")
        with self.assertRaises(InvalidTag):
            AESGCM(kek).decrypt(bytes.fromhex(obj["nonce"]),
                                bytes.fromhex(obj["wrapped_key"]), tampered)

        wrong_kek = Argon2id(
            salt=bytes.fromhex(obj["kdf"]["salt"]),
            length=32,
            iterations=obj["kdf"]["iterations"],
            lanes=obj["kdf"]["lanes"],
            memory_cost=obj["kdf"]["memory_kib"],
        ).derive(b"wrong passphrase 123456")
        with self.assertRaises(InvalidTag):
            AESGCM(wrong_kek).decrypt(bytes.fromhex(obj["nonce"]),
                                      bytes.fromhex(obj["wrapped_key"]),
                                      aad)


class TestFieldTampering(KeysTestCase):
    """Changing any single field of a key file must be refused."""

    def test_each_field_changed_is_refused(self):
        mutations = {
            "format": lambda o: o.__setitem__("format", "cloudvault-key-2"),
            "version": lambda o: o.__setitem__("version", 2),
            "vault_id": lambda o: o.__setitem__("vault_id",
                                                 _flip_hex(o["vault_id"])),
            "kdf.name": lambda o: o["kdf"].__setitem__("name", "argon2i"),
            "kdf.salt": lambda o: o["kdf"].__setitem__(
                "salt", _flip_hex(o["kdf"]["salt"])),
            # Still inside the documented loading bounds, so refusal
            # must come from authentication / additional data, not
            # from a bounds check.
            "kdf.memory_kib": lambda o: o["kdf"].__setitem__(
                "memory_kib", o["kdf"]["memory_kib"] + 64),
            "kdf.iterations": lambda o: o["kdf"].__setitem__(
                "iterations", o["kdf"]["iterations"] + 1),
            "kdf.lanes": lambda o: o["kdf"].__setitem__(
                "lanes", o["kdf"]["lanes"] + 1),
            "nonce": lambda o: o.__setitem__("nonce", _flip_hex(o["nonce"])),
            "wrapped_key": lambda o: o.__setitem__(
                "wrapped_key", _flip_hex(o["wrapped_key"])),
        }
        for name, mutate in mutations.items():
            with self.subTest(field=name):
                path, _ = self._mutated(mutate,
                                        path=self.dir / f"t-{name}.json")
                with self.assertRaises(KeyFileError):
                    load_key_file(path, PASS)

    def test_wrong_types_and_lengths_are_refused(self):
        mutations = {
            "version-as-string": lambda o: o.__setitem__("version", "1"),
            "version-as-float": lambda o: o.__setitem__("version", 1.0),
            "version-as-bool": lambda o: o.__setitem__("version", True),
            "format-as-int": lambda o: o.__setitem__("format", 1),
            "vault_id-short": lambda o: o.__setitem__("vault_id", "ab" * 15),
            "vault_id-long": lambda o: o.__setitem__("vault_id", "ab" * 17),
            "vault_id-non-hex": lambda o: o.__setitem__("vault_id",
                                                         "zz" * 16),
            "vault_id-as-int": lambda o: o.__setitem__("vault_id", 123),
            "kdf-as-list": lambda o: o.__setitem__("kdf", []),
            "kdf.name-as-int": lambda o: o["kdf"].__setitem__("name", 3),
            "kdf.salt-short": lambda o: o["kdf"].__setitem__("salt", "ab" * 15),
            "kdf.salt-non-hex": lambda o: o["kdf"].__setitem__(
                "salt", "zz" * 16),
            "kdf.memory_kib-as-string": lambda o: o["kdf"].__setitem__(
                "memory_kib", "64"),
            "kdf.memory_kib-as-bool": lambda o: o["kdf"].__setitem__(
                "memory_kib", True),
            "kdf.iterations-as-float": lambda o: o["kdf"].__setitem__(
                "iterations", 1.0),
            "kdf.lanes-as-string": lambda o: o["kdf"].__setitem__(
                "lanes", "1"),
            "nonce-short": lambda o: o.__setitem__("nonce", "ab" * 11),
            "nonce-long": lambda o: o.__setitem__("nonce", "ab" * 13),
            "nonce-non-hex": lambda o: o.__setitem__("nonce", "zz" * 12),
            "wrapped_key-short": lambda o: o.__setitem__(
                "wrapped_key", "ab" * 47),
            "wrapped_key-long": lambda o: o.__setitem__(
                "wrapped_key", "ab" * 49),
            "wrapped_key-non-hex": lambda o: o.__setitem__(
                "wrapped_key", "zz" * 48),
        }
        for name, mutate in mutations.items():
            with self.subTest(field=name):
                path, _ = self._mutated(mutate,
                                        path=self.dir / f"bad-{name}.json")
                with self.assertRaises(KeyFileError):
                    load_key_file(path, PASS)

    def test_missing_and_extra_fields_are_refused(self):
        def drop(key):
            return lambda o: o.pop(key)

        def drop_kdf(key):
            return lambda o: o["kdf"].pop(key)

        mutations = {
            "missing-format": drop("format"),
            "missing-version": drop("version"),
            "missing-vault_id": drop("vault_id"),
            "missing-kdf": drop("kdf"),
            "missing-nonce": drop("nonce"),
            "missing-wrapped_key": drop("wrapped_key"),
            "missing-kdf.name": drop_kdf("name"),
            "missing-kdf.salt": drop_kdf("salt"),
            "missing-kdf.memory_kib": drop_kdf("memory_kib"),
            "missing-kdf.iterations": drop_kdf("iterations"),
            "missing-kdf.lanes": drop_kdf("lanes"),
            "extra-top-level": lambda o: o.__setitem__("extra", 1),
            "extra-kdf-field": lambda o: o["kdf"].__setitem__("extra", 1),
        }
        for name, mutate in mutations.items():
            with self.subTest(field=name):
                path, _ = self._mutated(mutate,
                                        path=self.dir / f"miss-{name}.json")
                with self.assertRaises(KeyFileError):
                    load_key_file(path, PASS)

    def test_oversized_file_is_refused(self):
        path, _ = self._create()
        padded = path.read_bytes() + b" " * 70000
        self.assertGreater(len(padded), 64 * 1024)
        self.path.write_bytes(padded)
        with self.assertRaises(KeyFileError):
            load_key_file(self.path, PASS)

    def test_exactly_64_kib_file_is_not_refused_for_size(self):
        # Trailing whitespace is valid JSON, so a file of exactly
        # 64 KiB must still load; 64 KiB + 1 byte must not.
        path, key = self._create()
        raw = path.read_bytes()
        exactly = raw + b" " * (64 * 1024 - len(raw))
        self.assertEqual(len(exactly), 64 * 1024)
        self.path.write_bytes(exactly)
        self.assertEqual(load_key_file(self.path, PASS), key)

        self.path.write_bytes(exactly + b" ")
        with self.assertRaises(KeyFileError):
            load_key_file(self.path, PASS)


class TestCostBounds(KeysTestCase):
    """Extreme cost values are refused before any Argon2 work."""

    def test_extreme_cost_values_refused_quickly(self):
        cases = {
            "memory-zero": lambda o: o["kdf"].__setitem__("memory_kib", 0),
            "memory-below-8-per-lane": lambda o: o["kdf"].__setitem__(
                "memory_kib", 7),
            "memory-above-max": lambda o: o["kdf"].__setitem__(
                "memory_kib", 1048577),
            "memory-huge": lambda o: o["kdf"].__setitem__(
                "memory_kib", 2 ** 31),
            "iterations-zero": lambda o: o["kdf"].__setitem__(
                "iterations", 0),
            "iterations-above-max": lambda o: o["kdf"].__setitem__(
                "iterations", 21),
            "iterations-huge": lambda o: o["kdf"].__setitem__(
                "iterations", 100000),
            "lanes-zero": lambda o: o["kdf"].__setitem__("lanes", 0),
            "lanes-above-max": lambda o: o["kdf"].__setitem__("lanes", 17),
            "lanes-huge": lambda o: o["kdf"].__setitem__("lanes", 1000),
            # 64 KiB < 8 * 9 lanes: memory/lanes relation, not either
            # bound alone, must be checked.
            "memory-too-small-for-lanes": lambda o: o["kdf"].__setitem__(
                "lanes", 9),
        }
        for name, mutate in cases.items():
            with self.subTest(case=name):
                path, _ = self._mutated(
                    mutate, path=self.dir / f"cost-{name}.json")
                start = time.monotonic()
                with self.assertRaises(KeyFileError):
                    load_key_file(path, PASS)
                elapsed = time.monotonic() - start
                # Pre-validation is a JSON parse and integer checks;
                # actually running Argon2 at these costs would take
                # far longer (or try to allocate gigabytes).
                self.assertLess(elapsed, 5.0)


class TestChangePassphrase(KeysTestCase):
    def test_success_keeps_key_and_vault_id_and_rewraps(self):
        path, key = self._create(master_key=KNOWN_KEY)
        before = self._read_json(path)
        change_passphrase(path, PASS, PASS2,
                          params=KdfParams(memory_kib=128,
                                           iterations=2, lanes=2))
        after = self._read_json(path)
        self.assertEqual(load_key_file(path, PASS2), key)
        self.assertEqual(after["vault_id"], before["vault_id"])
        self.assertNotEqual(after["kdf"]["salt"], before["kdf"]["salt"])
        self.assertNotEqual(after["nonce"], before["nonce"])
        self.assertEqual(after["kdf"]["memory_kib"], 128)
        self.assertEqual(after["kdf"]["iterations"], 2)
        self.assertEqual(after["kdf"]["lanes"], 2)
        self.assertEqual(self._mode(path), 0o600)
        with self.assertRaises(KeyFileError):
            load_key_file(path, PASS)

    def test_change_to_same_passphrase_rewraps(self):
        path, key = self._create(master_key=KNOWN_KEY)
        before = self._read_json(path)
        change_passphrase(path, PASS, PASS, params=FAST)
        after = self._read_json(path)
        self.assertEqual(load_key_file(path, PASS), key)
        self.assertNotEqual(after["kdf"]["salt"], before["kdf"]["salt"])
        self.assertNotEqual(after["nonce"], before["nonce"])

    def test_wrong_old_passphrase_leaves_file_unchanged(self):
        path, key = self._create(master_key=KNOWN_KEY)
        before = path.read_bytes()
        with self.assertRaises(KeyFileError):
            change_passphrase(path, PASS2, "yet another passphrase",
                              params=FAST)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(load_key_file(path, PASS), key)

    def test_short_new_passphrase_leaves_file_unchanged(self):
        path, key = self._create(master_key=KNOWN_KEY)
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            change_passphrase(path, PASS, "too short", params=FAST)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(load_key_file(path, PASS), key)

    def test_missing_file_is_oserror(self):
        with self.assertRaises(FileNotFoundError):
            change_passphrase(self.dir / "nope.json", PASS, PASS2,
                              params=FAST)

    def test_failed_os_replace_leaves_old_file_and_no_temp_file(self):
        path, key = self._create(master_key=KNOWN_KEY)
        before = path.read_bytes()
        names_before = {p.name for p in self.dir.iterdir()}
        failure = OSError("simulated os.replace failure")
        extra_ctx = (mock.patch.object(keys_module, "replace",
                                       side_effect=failure)
                     if hasattr(keys_module, "replace")
                     else contextlib.nullcontext())
        with mock.patch("os.replace", side_effect=failure), extra_ctx:
            with self.assertRaises(OSError):
                change_passphrase(path, PASS, PASS2, params=FAST)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(load_key_file(path, PASS), key)
        with self.assertRaises(KeyFileError):
            load_key_file(path, PASS2)
        # No temporary file may remain in the folder.
        self.assertEqual({p.name for p in self.dir.iterdir()},
                         names_before)

    def test_failed_os_replace_does_not_change_mode(self):
        path, _ = self._create()
        with mock.patch("os.replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                change_passphrase(path, PASS, PASS2, params=FAST)
        self.assertEqual(self._mode(path), 0o600)


class TestUnicodePassphrases(KeysTestCase):
    def test_decomposed_passphrase_loads_with_composed_form(self):
        passphrase = "pässwörd-1234"  # 14 characters in NFC
        path, key = self._create(passphrase=_decompose(passphrase),
                                 master_key=KNOWN_KEY)
        self.assertEqual(load_key_file(path, passphrase), key)
        self.assertEqual(load_key_file(path, _decompose(passphrase)),
                         key)

    def test_composed_passphrase_loads_with_decomposed_form(self):
        passphrase = "pässwörd-1234"
        path, key = self._create(passphrase=passphrase,
                                 master_key=KNOWN_KEY)
        self.assertEqual(load_key_file(path, _decompose(passphrase)),
                         key)

    def test_length_is_counted_after_normalisation(self):
        # "e" + U+0301 (combining acute) is 2 code points raw but
        # composes to a single "é" in NFC: 11 copies are 22 raw code
        # points yet only 11 after normalisation, hence too short;
        # 12 copies are 12 after normalisation, hence accepted.
        decomposed = "e" + chr(0x301)
        composed = chr(0xE9)  # é
        decomposed_11 = decomposed * 11
        self.assertEqual(len(unicodedata.normalize("NFC", decomposed_11)),
                         11)
        with self.assertRaises(ValueError):
            create_key_file(self.path, decomposed_11, params=FAST)
        self.assertFalse(self.path.exists())

        decomposed_12 = decomposed * 12
        path, key = self._create(passphrase=decomposed_12,
                                 master_key=KNOWN_KEY)
        self.assertEqual(load_key_file(path, composed * 12), key)
        self.assertEqual(load_key_file(path, decomposed_12), key)

    def test_change_passphrase_length_after_normalisation(self):
        decomposed = "e" + chr(0x301)
        composed = chr(0xE9)  # é
        path, key = self._create(master_key=KNOWN_KEY)
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            change_passphrase(path, PASS, decomposed * 11, params=FAST)
        self.assertEqual(path.read_bytes(), before)
        change_passphrase(path, PASS, decomposed * 12, params=FAST)
        self.assertEqual(load_key_file(path, composed * 12), key)


def old_recovery_code(key):
    """Return a code as CloudVault made it before there were words."""
    check = hashlib.sha256(b"cloudvault recovery v1" + key).digest()[:3]
    text = base64.b32encode(key + check).decode("ascii")
    return "-".join(text[i:i + 4] for i in range(0, 56, 4))


class TestOldRecoveryCode(unittest.TestCase):
    """These are on paper already and must work for ever."""

    CODE_RE = re.compile(r"\A(?:[A-Z2-7]{4}-){13}[A-Z2-7]{4}\Z")

    def test_code_made_before_there_were_words(self):
        code = (
            "AAAQ-EAYE-AUDA-OCAJ-BIFQ-YDIO-B4IB-"
            "CEQT-CQKR-MFYY-DENB-WHA5-DYP6-XO3U"
        )
        self.assertEqual(from_recovery_code(code), bytes(range(32)))
        self.assertEqual(old_recovery_code(bytes(range(32))), code)

    def test_format(self):
        code = old_recovery_code(KNOWN_KEY)
        self.assertIsInstance(code, str)
        self.assertRegex(code, self.CODE_RE)
        self.assertEqual(len(code), 69)  # 56 chars + 13 dashes
        self.assertEqual(len(code.replace("-", "")), 56)
        self.assertEqual([len(g) for g in code.split("-")], [4] * 14)
        self.assertEqual(code, code.upper())

    def test_round_trip_deterministic_keys(self):
        for key in (bytes(32), b"\xff" * 32, b"\x00" * 31 + b"\x01",
                    KNOWN_KEY, bytes([i % 256 for i in range(32)])):
            with self.subTest(key=key.hex()):
                self.assertEqual(from_recovery_code(old_recovery_code(key)),
                                 key)

    def test_round_trip_generated_keys(self):
        for _ in range(5):
            key = generate_master_key()
            self.assertEqual(from_recovery_code(old_recovery_code(key)),
                             key)

    def test_lower_case_accepted(self):
        code = old_recovery_code(KNOWN_KEY)
        self.assertEqual(from_recovery_code(code.lower()), KNOWN_KEY)

    def test_dashes_removed_accepted(self):
        code = old_recovery_code(KNOWN_KEY)
        self.assertEqual(from_recovery_code(code.replace("-", "")),
                         KNOWN_KEY)

    def test_separators_may_be_spaces_tabs_line_breaks(self):
        code = old_recovery_code(KNOWN_KEY)
        variants = {
            "spaces for dashes": code.replace("-", " "),
            "tabs for dashes": code.replace("-", "\t"),
            "newlines for dashes": code.replace("-", "\n"),
            "crlf for dashes": code.replace("-", "\r\n"),
            "leading/trailing whitespace": "  \t\n" + code + " \n\t ",
            "double dashes": code.replace("-", "--"),
            # Whitespace inside groups, not just between them.
            "space inside groups": " ".join(
                g[:2] + " " + g[2:] for g in code.split("-")),
            "mixed separators": " \t\n".join(code.split("-")),
        }
        for name, variant in variants.items():
            with self.subTest(variant=name):
                self.assertEqual(from_recovery_code(variant), KNOWN_KEY)

    def test_confusable_digits_read_as_letters(self):
        # Find a key whose code contains O, I and B all at once.
        target = None
        for n in range(256):
            candidate = n.to_bytes(4, "big") + bytes(28)
            code = old_recovery_code(candidate)
            if {"O", "I", "B"} <= set(code):
                target = (candidate, code)
                break
        self.assertIsNotNone(target, "no key with O, I and B found")
        key, code = target
        substituted = (code.replace("O", "0").replace("I", "1")
                       .replace("B", "8"))
        self.assertIn("0", substituted)
        self.assertIn("1", substituted)
        self.assertIn("8", substituted)
        self.assertEqual(from_recovery_code(substituted), key)
        # Lower case with substitutions as well.
        self.assertEqual(
            from_recovery_code(substituted.lower().replace("-", " ")),
            key)

    def test_wrong_length_rejected(self):
        stripped = old_recovery_code(KNOWN_KEY).replace("-", "")
        self.assertEqual(len(stripped), 56)
        for bad in ("", "AAAA", stripped[:-1], stripped + "A",
                    stripped[:-2], "A" * 55, "A" * 57):
            with self.subTest(length=len(bad)):
                with self.assertRaises(RecoveryCodeError):
                    from_recovery_code(bad)

    def test_other_characters_rejected(self):
        stripped = old_recovery_code(KNOWN_KEY).replace("-", "")
        for bad_char in ("9", "!", "=", "+", "*"):
            with self.subTest(char=bad_char):
                with self.assertRaises(RecoveryCodeError):
                    from_recovery_code(bad_char + stripped[1:])
                with self.assertRaises(RecoveryCodeError):
                    from_recovery_code(stripped + bad_char)

    def test_wrong_checksum_rejected(self):
        code = old_recovery_code(KNOWN_KEY)
        stripped = code.replace("-", "")
        # Flip the last character: it encodes only the final
        # checksum byte, so the key is unchanged and the checksum
        # is guaranteed to mismatch.
        flipped_last = stripped[:-1] + ("A" if stripped[-1] != "A"
                                        else "B")
        with self.assertRaises(RecoveryCodeError):
            from_recovery_code(flipped_last)
        # Flip the first character to another valid Base32 letter:
        # the decoded key changes, invalidating the checksum.
        flipped_first = ("A" if stripped[0] != "A" else "B") + stripped[1:]
        with self.assertRaises(RecoveryCodeError):
            from_recovery_code(flipped_first)
        # A code whose groups are swapped is not the same payload.
        groups = code.split("-")
        swapped = "-".join([groups[1], groups[0]] + groups[2:])
        with self.assertRaises(RecoveryCodeError):
            from_recovery_code(swapped)


class TestRecoveryCode(unittest.TestCase):
    """The recovery code as 25 words."""

    KEY = bytes(range(32))
    CODE = (
        "abandon amount liar amount expire adjust cage candy arch gather drum "
        "bullet absurd math era live bid rhythm alien crouch range attend "
        "journey true fashion"
    )

    def test_known_code(self):
        """Never change this: the words are on paper."""
        self.assertEqual(to_recovery_code(self.KEY), self.CODE)
        self.assertEqual(from_recovery_code(self.CODE), self.KEY)

    def test_word_list(self):
        self.assertEqual(len(WORDS), 2048)
        self.assertEqual(len({word[:4] for word in WORDS}), 2048)
        self.assertEqual(
            hashlib.sha256("\n".join(WORDS).encode()).hexdigest(),
            "187db04a869dd9bc7be80d21a86497d692c0db6abd3aa8cb6be5d618ff757fae",
        )

    def test_round_trip(self):
        keys = [bytes(32), b"\xff" * 32, b"\x00" * 31 + b"\x01", KNOWN_KEY]
        keys += [generate_master_key() for _ in range(200)]
        for key in keys:
            code = to_recovery_code(key)
            self.assertEqual(len(code.split()), WORD_COUNT)
            self.assertEqual(from_recovery_code(code), key)

    def test_ways_to_type_it(self):
        words = self.CODE.split()
        numbered = [f"{n}. {word}" for n, word in enumerate(words, 1)]
        for name, text in {
            "four letters": " ".join(word[:4] for word in words),
            "capitals": self.CODE.upper(),
            "lines": "\r\n".join(words),
            "line separators of Qt": "\u2028".join(words),
            "commas": ", ".join(words),
            "dashes": "-".join(words),
            "numbers": " ".join(numbered),
            "as it is shown": "\n".join(recovery_lines(self.CODE)),
            "spaces around": f"  \n{self.CODE}\t ",
            "invisible": self.CODE.replace("a", "a\u200b"),
        }.items():
            with self.subTest(name):
                self.assertEqual(from_recovery_code(text), self.KEY)

    def test_mistakes(self):
        words = self.CODE.split()
        swapped = [words[1], words[0], *words[2:]]
        other = [*words[:6], "zebra", *words[7:]]
        unknown = [*words[:6], "secretly", *words[7:]]
        ending = [*words[:4], "expirt", *words[5:]]
        for text, message in (
            (" ".join(swapped), "wrong or in the wrong place"),
            (" ".join(other), "wrong or in the wrong place"),
            (" ".join(unknown), "word 7 of the recovery code is not on"),
            (" ".join(ending), "word 5 of the recovery code is not on"),
            (" ".join(words[:-1]), "has 25 words, not 24"),
            (f"{self.CODE} zebra", "has 25 words, not 26"),
            (" ".join(["secretly"] * 25), "invalid recovery code"),
        ):
            with self.subTest(message):
                with self.assertRaises(RecoveryCodeError) as caught:
                    from_recovery_code(text)
                self.assertIn(message, str(caught.exception))
                for word in (*words, "secretly", "zebra", "expirt"):
                    if word not in ("era", "math"):
                        self.assertNotIn(word, str(caught.exception).split())

    def test_every_single_mistake_with_a_word_is_found(self):
        """Up to one in 500,000, which is not in this example."""
        words = self.CODE.split()
        for place in range(WORD_COUNT):
            for word in WORDS[::16]:
                if word != words[place]:
                    text = [*words[:place], word, *words[place + 1:]]
                    with self.assertRaises(RecoveryCodeError):
                        from_recovery_code(" ".join(text))

    def test_word_number(self):
        for text, expected in (
            ("abandon", 0), ("ABAN", 0), (" aband ", 0), ("zoo", 2047),
            ("act", 19), ("acti", 20), ("action", 20),
            ("aba", None), ("abandoned", None), ("abanx", None),
            ("", None), ("actx", None), ("a b", None),
        ):
            with self.subTest(text):
                self.assertEqual(word_number(text), expected)

    def test_old_codes_do_not_look_like_words(self):
        for _ in range(200):
            code = old_recovery_code(generate_master_key())
            for text in (code, code.replace("-", " "), code.replace("-", "")):
                self.assertEqual(read_words(text), [])

    def test_recovery_lines(self):
        lines = recovery_lines(self.CODE)
        self.assertEqual(
            lines[0],
            " 1 abandon    2 amount     3 liar       4 amount     5 expire",
        )
        self.assertEqual(len(lines), 5)
        self.assertLess(max(map(len, lines)), 80)

    def test_to_recovery_code_requires_32_bytes(self):
        for bad in (b"", bytes(31), bytes(33), bytes(64)):
            with self.subTest(length=len(bad)):
                with self.assertRaises(ValueError):
                    to_recovery_code(bad)

    def test_created_key_file_from_recovery_code(self):
        # The documented restore flow: key from a code, then a new
        # key file wrapping exactly that key.
        key = generate_master_key()
        restored = from_recovery_code(to_recovery_code(key))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "key.json"
            returned = create_key_file(path, PASS, master_key=restored,
                                       params=FAST)
            self.assertEqual(returned, key)
            self.assertEqual(load_key_file(path, PASS), key)


class TestErrorMessagesContainNoSecrets(KeysTestCase):
    def _assert_clean(self, message, *secrets):
        for secret in secrets:
            if isinstance(secret, bytes):
                self.assertNotIn(secret.hex(), message)
                self.assertNotIn(secret.hex().upper(), message)
                self.assertNotIn(repr(secret), message)
            else:
                self.assertNotIn(secret, message)

    def test_wrong_passphrase_message(self):
        path, _ = self._create(passphrase=SECRET_PASS,
                               master_key=KNOWN_KEY)
        with self.assertRaises(KeyFileError) as ctx:
            load_key_file(path, SECRET_PASS_WRONG)
        self._assert_clean(str(ctx.exception), SECRET_PASS,
                           SECRET_PASS_WRONG, KNOWN_KEY)

    def test_tampered_file_message(self):
        path, _ = self._mutated(
            lambda o: o.__setitem__("wrapped_key",
                                    _flip_hex(o["wrapped_key"])),
            passphrase=SECRET_PASS, master_key=KNOWN_KEY)
        with self.assertRaises(KeyFileError) as ctx:
            load_key_file(path, SECRET_PASS)
        self._assert_clean(str(ctx.exception), SECRET_PASS, KNOWN_KEY)

    def test_short_passphrase_messages(self):
        with self.assertRaises(ValueError) as ctx:
            create_key_file(self.path, SHORT_SECRET, params=FAST)
        self._assert_clean(str(ctx.exception), SHORT_SECRET)

        path, _ = self._create(passphrase=SECRET_PASS,
                               master_key=KNOWN_KEY,
                               path=self.dir / "ok.json")
        with self.assertRaises(ValueError) as ctx:
            change_passphrase(path, SECRET_PASS, SHORT_SECRET,
                              params=FAST)
        self._assert_clean(str(ctx.exception), SHORT_SECRET, SECRET_PASS)

    def test_change_with_wrong_old_message(self):
        path, _ = self._create(passphrase=SECRET_PASS,
                               master_key=KNOWN_KEY)
        with self.assertRaises(KeyFileError) as ctx:
            change_passphrase(path, SECRET_PASS_WRONG, PASS2, params=FAST)
        self._assert_clean(str(ctx.exception), SECRET_PASS,
                           SECRET_PASS_WRONG, PASS2, KNOWN_KEY)

    def test_recovery_code_messages(self):
        bad_code = "9" * 56
        with self.assertRaises(RecoveryCodeError) as ctx:
            from_recovery_code(bad_code)
        self._assert_clean(str(ctx.exception), bad_code)

        good = to_recovery_code(KNOWN_KEY)
        corrupted = f"{good} zebra"
        with self.assertRaises(RecoveryCodeError) as ctx:
            from_recovery_code(corrupted)
        self._assert_clean(str(ctx.exception), corrupted, good, KNOWN_KEY)

        secret_key = b"supersecretkey123"
        with self.assertRaises(ValueError) as ctx:
            to_recovery_code(secret_key)
        self._assert_clean(str(ctx.exception), secret_key)


if __name__ == "__main__":
    unittest.main()
