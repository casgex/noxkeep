"""Hiding tests: metadata length, long paths, whole-chunk padding,
vault ids, temporary-name refusal, recovery-code separators, coarse
times and expected_path checks.

Derived only from DESIGN.md.  The implementation is not present in
this tree; these tests use only the documented public API, plus
independent calculations written below from the format description.

All key-file work uses the fast setting
``KdfParams(memory_kib=64, iterations=1, lanes=1)``.
"""

import json
import os
import struct
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from cloudvault.container import (
    Metadata,
    decrypt_file,
    encrypt_file,
    read_metadata,
)
from cloudvault.errors import RecoveryCodeError, TamperedError
from cloudvault.keys import (
    KdfParams,
    change_passphrase,
    create_key_file,
    from_recovery_code,
    load_key_file,
    to_recovery_code,
)

try:  # package import:  python -m unittest tests.test_hiding
    from tests.test_container import (
        CHUNK,
        FIXED_MTIME_NS,
        MASTER_KEY,
        ContainerTestCase,
        _pattern,
        independent_decrypt,
    )
    from tests.test_keys import old_recovery_code
except ImportError:  # top-level import:  python -m unittest test_hiding
    from test_container import (
        CHUNK,
        FIXED_MTIME_NS,
        MASTER_KEY,
        ContainerTestCase,
        _pattern,
        independent_decrypt,
    )
    from test_keys import old_recovery_code

FAST = KdfParams(memory_kib=64, iterations=1, lanes=1)
PASS = "correct horse battery staple"          # >= 12 characters
PASS2 = "a second passphrase, also long"
KNOWN_KEY = bytes(range(32))                    # fixed 32-byte key
OTHER_KEY = bytes(range(31, -1, -1))            # different 32-byte key

# Longest allowed representations, from the "Allowed when reading"
# rule: size < 2**63 gives at most 19 digits; mtime_ns down to
# -(2**63) * 10**9 gives a minus sign plus 28 digits, 29 characters.
_LONGEST_MTIME_NS = -9223372036854775808000000000
_LONGEST_SIZE = 2 ** 63 - 1


def _hkdf(key, *, salt, info, length=32):
    return HKDF(
        algorithm=hashes.SHA256(),
        length=length,
        salt=salt,
        info=info,
    ).derive(key)


def _padded_size(size):
    """The "Hiding the size" rule, calculated locally."""
    n = max(size, 4096)
    e = n.bit_length() - 1
    s = e.bit_length()
    step = 1 << (e - s)
    return -(-n // step) * step


def _expected_metadata_length(path):
    """Metadata length from the DESIGN.md rule, calculated here.

    Take the JSON length the metadata would have if ``size`` and
    ``mtime_ns`` had their longest allowed values (19 and 29
    characters), round that length up to a multiple of 256 bytes,
    and add the 16-byte GCM tag.  The result depends on the path
    only.
    """
    assert len(str(_LONGEST_MTIME_NS)) == 29
    assert len(str(_LONGEST_SIZE)) == 19
    encoded = json.dumps(
        {"mtime_ns": _LONGEST_MTIME_NS, "path": path,
         "size": _LONGEST_SIZE},
        ensure_ascii=True, separators=(",", ":"),
    ).encode("ascii")
    return ((len(encoded) + 255) // 256) * 256 + 16


def _header_metadata_length(data):
    return struct.unpack(">I", data[93:97])[0]


class KeyTestCase(unittest.TestCase):
    """Common fixture for the key-file tests: a fresh directory."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    @staticmethod
    def _read_json(path):
        return json.loads(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. Metadata length depends on the path only.
# ---------------------------------------------------------------------------

class TestMetadataLengthDependsOnlyOnPath(ContainerTestCase):
    def test_metadata_length_for_path_lengths_1_to_300(self):
        source = self.dir / "length-src.bin"
        target = self.dir / "length-enc.cvlt"
        sizes = (0, 5, 500, 4000)
        mtimes = (0, 1, 1798000000123456789)
        data_by_size = {size: _pattern(size) for size in sizes}
        for path_length in range(1, 301):
            stored_path = "a" * path_length
            expected = _expected_metadata_length(stored_path)
            seen = None
            for size in sizes:
                for mtime_ns in mtimes:
                    with self.subTest(path_length=path_length, size=size,
                                      mtime_ns=mtime_ns):
                        source.write_bytes(data_by_size[size])
                        os.utime(source, ns=(mtime_ns, mtime_ns))
                        encrypt_file(source, target, MASTER_KEY,
                                     stored_path)
                        length = _header_metadata_length(
                            target.read_bytes())
                        self.assertEqual(length, expected)
                        if seen is None:
                            seen = length
                        else:
                            self.assertEqual(length, seen)


# ---------------------------------------------------------------------------
# 2. The longest path outside the basic plane.
# ---------------------------------------------------------------------------

class TestLongestAstralPath(ContainerTestCase):
    def test_4096_astral_characters_round_trip(self):
        stored_path = "\U0001F600" * 4096   # U+1F600, 4096 characters
        self.assertEqual(len(stored_path), 4096)
        data = b"longest astral path content"
        _, target, metadata = self._encrypt(
            data, stored_path, source_name="astral-src.bin",
            target_name="astral-enc.cvlt")
        self.assertEqual(metadata, Metadata(path=stored_path, size=len(data),
                                            mtime_ns=FIXED_MTIME_NS))
        self.assertEqual(
            _header_metadata_length(target.read_bytes()),
            _expected_metadata_length(stored_path))
        self.assertEqual(read_metadata(target, MASTER_KEY), metadata)
        metadata_dict, plain = independent_decrypt(
            target.read_bytes(), MASTER_KEY)
        self.assertEqual(metadata_dict,
                         {"mtime_ns": FIXED_MTIME_NS,
                          "path": stored_path, "size": len(data)})
        self.assertEqual(plain, data)
        out = self.dir / "astral-out.bin"
        self.assertEqual(decrypt_file(target, out, MASTER_KEY), metadata)
        self.assertEqual(out.read_bytes(), data)
        self.assertEqual(os.stat(out).st_mtime_ns, FIXED_MTIME_NS)


# ---------------------------------------------------------------------------
# 3. Padding filling a whole last chunk, with a non-zero last byte.
# ---------------------------------------------------------------------------

def _forge_whole_chunk_padding(target, *, path, mtime_ns, master_key,
                               size=64 * CHUNK + 1):
    """Forge an authenticated container chunk by chunk to ``target``.

    Exactly ``size`` bytes are real content; the content is padded
    with zero bytes to ``_padded_size(size)`` except that the very
    last byte (inside the last chunk, which is entirely padding) is
    0x01.  At most one chunk is held in memory at a time.
    """
    padded = _padded_size(size)
    if padded - CHUNK <= size:
        raise ValueError("chosen size does not make the last chunk "
                         "entirely padding")
    file_id = os.urandom(16)
    file_key = os.urandom(32)
    key_nonce = os.urandom(12)
    wrap_key = _hkdf(master_key, salt=file_id,
                     info=b"cloudvault v1 wrap")
    wrapped_file_key = AESGCM(wrap_key).encrypt(
        key_nonce, file_key, b"CVLT" + bytes([1]) + file_id)

    metadata_key = _hkdf(file_key, salt=None,
                         info=b"cloudvault v1 metadata")
    metadata_json = json.dumps(
        {"mtime_ns": mtime_ns, "path": path, "size": size},
        ensure_ascii=True, separators=(",", ":"),
    ).encode("ascii")
    metadata_plain = metadata_json + b" " * ((-len(metadata_json)) % 256)
    metadata_nonce = os.urandom(12)
    prefix = b"CVLT" + bytes([1]) + file_id + key_nonce + wrapped_file_key
    metadata_cipher = AESGCM(metadata_key).encrypt(
        metadata_nonce, metadata_plain,
        prefix + struct.pack(">I", len(metadata_plain) + 16))
    header = prefix + metadata_nonce + struct.pack(
        ">I", len(metadata_cipher)) + metadata_cipher

    content_key = _hkdf(file_key, salt=None,
                        info=b"cloudvault v1 content")
    zero_chunk = b"\x00" * CHUNK
    real_chunk = b"A" * CHUNK
    chunk_count = -(-padded // CHUNK)
    with open(target, "wb") as handle:
        handle.write(header)
        for index in range(chunk_count):
            start = index * CHUNK
            end = min(start + CHUNK, padded)
            chunk_length = end - start
            is_last = index == chunk_count - 1
            if is_last:
                # Entirely padding, but the last byte is non-zero.
                chunk = bytearray(CHUNK)
                chunk[-1] = 0x01
                chunk_bytes = bytes(chunk)
            elif start >= size:
                chunk_bytes = zero_chunk[:chunk_length]
            elif end <= size:
                chunk_bytes = real_chunk[:chunk_length]
            else:
                chunk_bytes = (b"A" * (size - start)
                               + b"\x00" * (chunk_length - (size - start)))
            nonce = index.to_bytes(11, "big") + (b"\x01" if is_last
                                                  else b"\x00")
            handle.write(AESGCM(content_key).encrypt(
                nonce, chunk_bytes, prefix))
    return padded


class TestForgedWholeChunkPadding(ContainerTestCase):
    def test_non_zero_last_byte_in_whole_padding_chunk(self):
        size = 64 * CHUNK + 1
        padded = _padded_size(size)
        # The example from the task: 67108865 pads to 66 chunks and
        # the last chunk starts after the real content ends.
        self.assertEqual(padded, 66 * CHUNK)
        self.assertGreater(padded - CHUNK, size)
        self.assertGreater(padded - size, CHUNK)

        bad = self.dir / "whole-chunk-padding.cvlt"
        self.assertEqual(
            _forge_whole_chunk_padding(
                bad, path="forged/whole-chunk.bin",
                mtime_ns=FIXED_MTIME_NS, master_key=MASTER_KEY,
                size=size),
            padded)
        with open(bad, "rb") as handle:
            metadata_length = _header_metadata_length(handle.read(97))
        self.assertEqual(
            os.path.getsize(bad),
            97 + metadata_length + padded + 66 * 16)
        # The header is valid and authenticated: only the padding
        # check in the last chunk can refuse the file.
        self.assertEqual(
            read_metadata(bad, MASTER_KEY),
            Metadata(path="forged/whole-chunk.bin", size=size,
                     mtime_ns=FIXED_MTIME_NS))
        out = self.dir / "whole-chunk-out.bin"
        with self.assertRaises(TamperedError):
            decrypt_file(bad, out, MASTER_KEY)
        self.assertFalse(out.exists())


# ---------------------------------------------------------------------------
# 4. vault_id follows the HKDF rule and survives change / restore.
# ---------------------------------------------------------------------------

def _expected_vault_id(master_key):
    return _hkdf(master_key, salt=None,
                 info=b"cloudvault v1 vault id", length=16).hex()


class TestVaultId(KeyTestCase):
    def test_vault_id_rule_change_and_recovery_restore(self):
        path = self.dir / "key.json"
        key = create_key_file(path, PASS, master_key=KNOWN_KEY,
                              params=FAST)
        self.assertEqual(key, KNOWN_KEY)
        expected = _expected_vault_id(KNOWN_KEY)
        self.assertEqual(self._read_json(path)["vault_id"], expected)
        self.assertRegex(expected, r"\A[0-9a-f]{32}\Z")

        change_passphrase(path, PASS, PASS2, params=FAST)
        self.assertEqual(self._read_json(path)["vault_id"], expected)
        self.assertEqual(load_key_file(path, PASS2), KNOWN_KEY)

        restored_key = from_recovery_code(to_recovery_code(KNOWN_KEY))
        self.assertEqual(restored_key, KNOWN_KEY)
        restored_path = self.dir / "restored.json"
        returned = create_key_file(restored_path, PASS,
                                   master_key=restored_key, params=FAST)
        self.assertEqual(returned, KNOWN_KEY)
        self.assertEqual(self._read_json(restored_path)["vault_id"],
                         expected)
        self.assertEqual(load_key_file(restored_path, PASS), KNOWN_KEY)

    def test_vault_id_differs_for_another_master_key(self):
        known_path = self.dir / "known.json"
        other_path = self.dir / "other.json"
        create_key_file(known_path, PASS, master_key=KNOWN_KEY,
                        params=FAST)
        create_key_file(other_path, PASS, master_key=OTHER_KEY,
                        params=FAST)
        known_id = self._read_json(known_path)["vault_id"]
        other_id = self._read_json(other_path)["vault_id"]
        self.assertEqual(known_id, _expected_vault_id(KNOWN_KEY))
        self.assertEqual(other_id, _expected_vault_id(OTHER_KEY))
        self.assertNotEqual(other_id, known_id)


# ---------------------------------------------------------------------------
# 5. Temporary-file prefix names are refused for key files.
# ---------------------------------------------------------------------------

class TestTmpPrefixKeyFileName(KeyTestCase):
    def test_tmp_prefix_names_refused_and_create_nothing(self):
        names = (
            ".cloudvault-tmp-",
            ".cloudvault-tmp-a",
            ".cloudvault-tmp-12345678",
            ".cloudvault-tmp-abc_def-123",
        )
        for name in names:
            with self.subTest(name=name):
                path = self.dir / name
                with self.assertRaises(ValueError):
                    create_key_file(path, PASS, master_key=KNOWN_KEY,
                                    params=FAST)
                self.assertFalse(path.exists())
                self.assertEqual({p.name for p in self.dir.iterdir()},
                                 set())

    def test_cloudvault_key_name_allowed(self):
        path = self.dir / ".cloudvault-key.json"
        key = create_key_file(path, PASS, master_key=KNOWN_KEY,
                              params=FAST)
        self.assertEqual(key, KNOWN_KEY)
        self.assertTrue(path.is_file())
        self.assertEqual(load_key_file(path, PASS), KNOWN_KEY)


# ---------------------------------------------------------------------------
# 6. Recovery-code separators and foreign letters.
# ---------------------------------------------------------------------------

class TestRecoveryCodeSeparators(unittest.TestCase):
    SEPARATORS = (
        ("no-break space", " "),
        ("narrow no-break space", " "),
        ("en dash", "–"),
        ("em dash", "—"),
        ("non-breaking hyphen", "‑"),
        ("minus sign", "−"),
        ("soft hyphen", "­"),
        ("zero-width space", "​"),
        ("byte order mark", "﻿"),
    )

    def test_separator_between_groups_accepted(self):
        code = old_recovery_code(KNOWN_KEY)
        for name, separator in self.SEPARATORS:
            with self.subTest(separator=name):
                self.assertEqual(
                    from_recovery_code(code.replace("-", separator)),
                    KNOWN_KEY)

    def test_foreign_letter_refused(self):
        code = old_recovery_code(KNOWN_KEY)
        variants = {
            # A foreign letter where a group separator belongs.
            "foreign letter for separator": code.replace("-", "é"),
            # A foreign letter replacing a Base32 character.
            "foreign letter for character": "é" + code[1:],
            # An extra alphabet letter between groups: wrong length.
            "extra letter between groups": code[:4] + "Z" + code[4:],
        }
        for name, variant in variants.items():
            with self.subTest(variant=name):
                with self.assertRaises(RecoveryCodeError):
                    from_recovery_code(variant)


# ---------------------------------------------------------------------------
# 7. Coarse (whole-second) change times.
# ---------------------------------------------------------------------------

class TestCoarseTimes(ContainerTestCase):
    def _source(self, name, mtime_ns=FIXED_MTIME_NS):
        source = self.dir / name
        source.write_bytes(b"coarse time content")
        os.utime(source, ns=(mtime_ns, mtime_ns))
        return source

    def test_rounded_ctime_waits_at_most_two_seconds(self):
        source = self._source("coarse-src.bin")
        target = self.dir / "coarse-enc.cvlt"
        source_identity = (os.stat(source).st_dev,
                           os.stat(source).st_ino)
        real_fstat = os.fstat

        def rounded_fstat(fd, *args, **kwargs):
            real = real_fstat(fd, *args, **kwargs)
            fields = {name: getattr(real, name)
                      for name in dir(real) if name.startswith("st_")}
            if (fields["st_dev"], fields["st_ino"]) == source_identity:
                fields["st_ctime_ns"] = (
                    real.st_ctime_ns // 1_000_000_000) * 1_000_000_000
            return types.SimpleNamespace(**fields)

        sleeps = []
        with mock.patch("cloudvault.container.time.sleep",
                        side_effect=sleeps.append), \
                mock.patch("os.fstat", side_effect=rounded_fstat):
            metadata = encrypt_file(source, target, MASTER_KEY,
                                    "coarse.bin")
        self.assertTrue(sleeps, "fresh coarse source did not sleep")
        self.assertLessEqual(sum(sleeps), 2.0)
        self.assertEqual(
            metadata,
            Metadata(path="coarse.bin", size=len(b"coarse time content"),
                     mtime_ns=FIXED_MTIME_NS))
        _, plain = independent_decrypt(target.read_bytes(), MASTER_KEY)
        self.assertEqual(plain, b"coarse time content")
        out = self.dir / "coarse-out.bin"
        self.assertEqual(decrypt_file(target, out, MASTER_KEY), metadata)
        self.assertEqual(out.read_bytes(), b"coarse time content")
        self.assertEqual(os.stat(out).st_mtime_ns, FIXED_MTIME_NS)

    def test_normal_ctime_does_not_sleep(self):
        source = None
        for attempt in range(10):
            candidate = self._source(f"normal-{attempt}-src.bin")
            if os.stat(candidate).st_ctime_ns % 1_000_000_000 != 0:
                source = candidate
                break
        if source is None:
            self.skipTest("file system always reports whole-second "
                          "change times")
        target = self.dir / "normal-enc.cvlt"
        sleeps = []
        with mock.patch("cloudvault.container.time.sleep",
                        side_effect=sleeps.append):
            metadata = encrypt_file(source, target, MASTER_KEY,
                                    "normal.bin")
        self.assertEqual(sleeps, [])
        self.assertEqual(
            metadata,
            Metadata(path="normal.bin", size=len(b"coarse time content"),
                     mtime_ns=FIXED_MTIME_NS))
        out = self.dir / "normal-out.bin"
        self.assertEqual(decrypt_file(target, out, MASTER_KEY), metadata)
        self.assertEqual(out.read_bytes(), b"coarse time content")


# ---------------------------------------------------------------------------
# 8. expected_path checks happen before anything is written.
# ---------------------------------------------------------------------------

class TestExpectedPathBeforeWriting(ContainerTestCase):
    def test_empty_expected_path_is_tampered(self):
        _, target, _ = self._encrypt(b"hello", "docs/hello.txt")
        out = self.dir / "empty-expected-out.bin"
        with self.assertRaises(TamperedError):
            decrypt_file(target, out, MASTER_KEY, expected_path="")
        self.assertFalse(out.exists())

    def test_wrong_expected_path_never_calls_mkstem(self):
        _, target, _ = self._encrypt(b"hello", "docs/hello.txt")
        out = self.dir / "wrong-expected-out.bin"
        with mock.patch("tempfile.mkstemp",
                        side_effect=AssertionError(
                            "mkstemp called for wrong expected_path")) \
                as mkstemp:
            with self.assertRaises(TamperedError):
                decrypt_file(target, out, MASTER_KEY,
                             expected_path="docs/other.txt")
        mkstemp.assert_not_called()
        self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
