"""Tests for cloudvault.container.

Derived only from the "Encrypted file, version 1" section of DESIGN.md
(and the "Errors" section for the exception types).  The implementation
is not present in this tree; tests use only the documented public API,
plus an independent encryptor/decryptor written below from the format
description using only ``struct``, ``json`` and the ``cryptography``
package (AESGCM, HKDF, hashes).

All tests use a fresh temporary directory and the fixed 32-byte
master key ``bytes(range(32))``.
"""

import dataclasses
import json
import os
import stat
import threading
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from cloudvault.container import Metadata, decrypt_file, encrypt_file, read_metadata
from cloudvault.errors import (
    FormatError,
    SourceChangedError,
    TamperedError,
    UnsafePathError,
    VaultError,
)

MASTER_KEY = bytes(range(32))                    # fixed 32-byte key
WRONG_KEY = bytes(range(31, -1, -1))             # different 32-byte key
CHUNK = 1048576                                  # plaintext chunk size
FIXED_MTIME_NS = 1600000000123456789             # distinctive mtime
MAGIC = b"CVLT"
VERSION = 0x01
# Fixed header up to (but not including) the metadata nonce:
# magic(4) + version(1) + file id(16) + key nonce(12)
# + wrapped file key(48) = 81 bytes.  Then metadata nonce(12) and
# metadata length(4): the fixed header is 97 bytes.
PREFIX_LEN = 81
FIXED_HEADER_LEN = 97


# ---------------------------------------------------------------------------
# Independent implementation of the format (struct / json / cryptography
# only -- no cloudvault code is used in these two functions).
# ---------------------------------------------------------------------------

def _hkdf(key, *, salt, info):
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=info,
    ).derive(key)


def _padded_size(size):
    """The "Hiding the size" rule from DESIGN.md, calculated locally.

    ``cloudvault.container.padded_size`` is deliberately not imported:
    these helpers must stay an independent implementation of the
    format.  With ``n = max(size, 4096)``, ``e`` the position of the
    top bit of ``n`` and ``s`` the number of bits of ``e``, round
    ``n`` up to a multiple of ``2 ** (e - s)``.
    """
    n = max(size, 4096)
    e = n.bit_length() - 1
    s = e.bit_length()
    step = 1 << (e - s)
    return -(-n // step) * step


def independent_decrypt(data, master_key):
    """Decrypt a version-1 container from scratch.

    Returns ``(metadata_dict, plaintext)`` where metadata_dict has
    exactly the keys ``mtime_ns``, ``path`` and ``size``.
    Structural problems raise ``ValueError``; authentication failures
    propagate as ``cryptography.exceptions.InvalidTag``.
    """
    if len(master_key) != 32:
        raise ValueError("master key must be 32 bytes")
    if len(data) < FIXED_HEADER_LEN + 272 + 16:
        raise ValueError("file too short")
    if data[:4] != MAGIC:
        raise ValueError("bad magic")
    if data[4] != VERSION:
        raise ValueError("bad version")

    file_id = data[5:21]
    key_nonce = data[21:33]
    wrapped_file_key = data[33:81]
    metadata_nonce = data[81:93]
    metadata_length = struct.unpack(">I", data[93:97])[0]
    if not 272 <= metadata_length <= 65552:
        raise ValueError("metadata length out of range")
    if len(data) < FIXED_HEADER_LEN + metadata_length + 16:
        raise ValueError("file too short for metadata")

    wrap_key = _hkdf(master_key, salt=file_id,
                     info=b"cloudvault v1 wrap")
    file_key = AESGCM(wrap_key).decrypt(
        key_nonce, wrapped_file_key, data[:21])

    metadata_key = _hkdf(file_key, salt=None,
                         info=b"cloudvault v1 metadata")
    metadata_plain = AESGCM(metadata_key).decrypt(
        metadata_nonce,
        data[FIXED_HEADER_LEN:FIXED_HEADER_LEN + metadata_length],
        data[:PREFIX_LEN] + data[93:97],
    )
    # Padded JSON: plaintext is a multiple of 256 bytes, ASCII only,
    # with only spaces after the closing brace.
    if len(metadata_plain) % 256 != 0:
        raise ValueError("metadata plaintext is not a multiple of 256")
    if any(byte > 127 for byte in metadata_plain):
        raise ValueError("metadata plaintext is not ASCII")
    core = metadata_plain.rstrip(b" ")
    if metadata_plain[len(core):] != b" " * (len(metadata_plain) - len(core)):
        raise ValueError("metadata padding is not only spaces")
    if not core.endswith(b"}"):
        raise ValueError("metadata does not end with }")
    metadata = json.loads(core.decode("ascii"))
    if set(metadata) != {"mtime_ns", "path", "size"}:
        raise ValueError("metadata fields are wrong")
    if type(metadata["mtime_ns"]) is not int or type(metadata["size"]) is not int:
        raise ValueError("metadata numbers are not ints")
    if not isinstance(metadata["path"], str):
        raise ValueError("metadata path is not a string")

    content_key = _hkdf(file_key, salt=None,
                        info=b"cloudvault v1 content")
    plaintext = bytearray()
    offset = FIXED_HEADER_LEN + metadata_length
    index = 0
    while offset < len(data):
        remaining = len(data) - offset
        if remaining < 16:
            raise ValueError("trailing bytes shorter than a GCM tag")
        is_last = remaining <= CHUNK + 16
        cipher_length = remaining if is_last else CHUNK + 16
        nonce = index.to_bytes(11, "big") + (b"\x01" if is_last else b"\x00")
        chunk_plain = AESGCM(content_key).decrypt(
            nonce, data[offset:offset + cipher_length], data[:PREFIX_LEN])
        if not is_last and len(chunk_plain) != CHUNK:
            raise ValueError("non-last chunk is not a full chunk")
        if is_last and len(chunk_plain) > CHUNK:
            raise ValueError("last chunk is longer than one chunk")
        if len(chunk_plain) == 0:
            raise ValueError("empty chunk")
        plaintext.extend(chunk_plain)
        offset += cipher_length
        index += 1
    size = metadata["size"]
    if size < 0:
        raise ValueError("metadata size is negative")
    if len(plaintext) != _padded_size(size):
        raise ValueError("content length does not match padded metadata size")
    if any(plaintext[size:]):
        raise ValueError("padding is not all zero bytes")
    return metadata, bytes(plaintext[:size])


def independent_encrypt(plaintext, path, mtime_ns, master_key, *,
                        metadata_size=None, metadata_bytes=None):
    """Build a version-1 container from scratch.

    Used to forge containers that ``encrypt_file`` would refuse
    (unsafe paths, wrong size in the metadata) but which are
    correctly authenticated, and as a cross-check that the package
    reads independently produced files.  ``metadata_size`` overrides
    the size written to the metadata when forging a mismatch.
    """
    file_id = os.urandom(16)
    file_key = os.urandom(32)
    key_nonce = os.urandom(12)
    wrap_key = _hkdf(master_key, salt=file_id,
                     info=b"cloudvault v1 wrap")
    wrapped_file_key = AESGCM(wrap_key).encrypt(
        key_nonce, file_key, MAGIC + bytes([VERSION]) + file_id)

    metadata_key = _hkdf(file_key, salt=None,
                         info=b"cloudvault v1 metadata")
    metadata_obj = {
        "mtime_ns": mtime_ns,
        "path": path,
        "size": len(plaintext) if metadata_size is None else metadata_size,
    }
    if metadata_bytes is not None:
        if not isinstance(metadata_bytes, bytes):
            raise ValueError("metadata_bytes must be bytes")
        metadata_json = metadata_bytes
    else:
        metadata_json = json.dumps(
            metadata_obj, ensure_ascii=True, separators=(",", ":")
        ).encode("ascii")
    metadata_plain = metadata_json + b" " * ((-len(metadata_json)) % 256)
    if not 256 <= len(metadata_plain) <= 65536:
        raise ValueError("forged metadata does not fit the format")
    metadata_nonce = os.urandom(12)
    prefix = MAGIC + bytes([VERSION]) + file_id + key_nonce + wrapped_file_key
    metadata_cipher = AESGCM(metadata_key).encrypt(
        metadata_nonce,
        metadata_plain,
        prefix + struct.pack(">I", len(metadata_plain) + 16),
    )
    header = prefix + metadata_nonce + struct.pack(">I", len(metadata_cipher)) \
        + metadata_cipher

    content_key = _hkdf(file_key, salt=None,
                        info=b"cloudvault v1 content")
    # Pad with zero bytes up to the padded size of the actual
    # plaintext, not of the (possibly forged) ``metadata_size``:
    # the chunks must carry the real content, so a forged size
    # shows up as a wrong padded length or a non-zero byte in
    # what the reader treats as padding.
    padded = plaintext + b"\x00" * (_padded_size(len(plaintext))
                                    - len(plaintext))
    chunks = [padded[i:i + CHUNK]
              for i in range(0, len(padded), CHUNK)]
    encrypted_chunks = []
    for index, chunk in enumerate(chunks):
        is_last = index == len(chunks) - 1
        nonce = index.to_bytes(11, "big") + (b"\x01" if is_last else b"\x00")
        encrypted_chunks.append(
            AESGCM(content_key).encrypt(nonce, chunk, prefix))
    return header + b"".join(encrypted_chunks)


def _pattern(size):
    """Deterministic plaintext of the given size, cycling all bytes."""
    return (bytes(range(256)) * ((size // 256) + 1))[:size]


def _chunk_cipher_lengths(size):
    # Ciphertext is built from the padded content, not the raw size.
    padded = _padded_size(size)
    count = -(-padded // CHUNK)
    lengths = [CHUNK + 16] * (count - 1)
    lengths.append(padded - (count - 1) * CHUNK + 16)
    return lengths


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

class ContainerTestCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    # -- helpers ---------------------------------------------------------

    def _make_source(self, name, data, mtime_ns=None):
        path = self.dir / name
        if path.parent != self.dir:
            path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if mtime_ns is not None:
            os.utime(path, ns=(mtime_ns, mtime_ns))
        return path

    def _encrypt(self, data, stored_path="data/file.bin", *,
                 source_name="source.bin", target_name="encrypted.cvlt",
                 master_key=MASTER_KEY, mtime_ns=FIXED_MTIME_NS):
        source = self._make_source(source_name, data, mtime_ns=mtime_ns)
        target = self.dir / target_name
        metadata = encrypt_file(source, target, master_key, stored_path)
        return source, target, metadata

    def _names(self):
        return sorted(p.name for p in self.dir.iterdir())

    @staticmethod
    def _mode(path):
        return stat.S_IMODE(os.stat(path).st_mode)

    @staticmethod
    def _metadata_length(data):
        return struct.unpack(">I", data[93:97])[0]

    def _header_and_chunks(self, data):
        metadata_length = self._metadata_length(data)
        header = data[:FIXED_HEADER_LEN + metadata_length]
        chunks = []
        offset = len(header)
        while offset < len(data):
            remaining = len(data) - offset
            take = remaining if remaining <= CHUNK + 16 else CHUNK + 16
            chunks.append(data[offset:offset + take])
            offset += take
        return header, chunks

    def _mutated_file(self, data, name="mutated.cvlt"):
        path = self.dir / name
        path.write_bytes(data)
        return path

    def _decrypt_expecting(self, exc, bad, out, master_key=MASTER_KEY,
                           **kwargs):
        with self.assertRaises(exc):
            decrypt_file(bad, out, master_key, **kwargs)
        self.assertFalse(out.exists(),
                         f"target {out} must not be created on error")


class TestMetadataDataclass(unittest.TestCase):
    def test_positional_and_keyword_fields(self):
        metadata = Metadata("a/b.txt", 42, 123456789)
        self.assertEqual(metadata.path, "a/b.txt")
        self.assertEqual(metadata.size, 42)
        self.assertEqual(metadata.mtime_ns, 123456789)
        self.assertEqual(
            Metadata(path="a/b.txt", size=42, mtime_ns=123456789), metadata)

    def test_frozen(self):
        metadata = Metadata("a.txt", 1, 2)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            metadata.path = "other.txt"
        with self.assertRaises(dataclasses.FrozenInstanceError):
            metadata.size = 99
        with self.assertRaises(dataclasses.FrozenInstanceError):
            metadata.mtime_ns = 99


class TestRoundTripAndSizes(ContainerTestCase):
    def test_encrypt_returns_metadata_from_source(self):
        _, _, metadata = self._encrypt(
            b"hello world", "docs/hello.txt", mtime_ns=FIXED_MTIME_NS)
        self.assertEqual(metadata, Metadata(path="docs/hello.txt",
                                            size=11,
                                            mtime_ns=FIXED_MTIME_NS))

    def test_round_trip_sizes(self):
        for size in (0, 1, 1048575, 1048576, 1048577, 2 * 1048576 + 5):
            with self.subTest(size=size):
                data = _pattern(size)
                stored_path = f"sizes/{size}.bin"
                _, target, metadata = self._encrypt(
                    data, stored_path,
                    source_name=f"src-{size}.bin",
                    target_name=f"enc-{size}.cvlt")
                expected = Metadata(path=stored_path, size=size,
                                    mtime_ns=FIXED_MTIME_NS)
                self.assertEqual(metadata, expected)

                # Independent decryption agrees on metadata and bytes.
                independent_metadata, independent_plain = \
                    independent_decrypt(target.read_bytes(), MASTER_KEY)
                self.assertEqual(independent_metadata,
                                 {"mtime_ns": FIXED_MTIME_NS,
                                  "path": stored_path, "size": size})
                self.assertEqual(independent_plain, data)

                self.assertEqual(read_metadata(target, MASTER_KEY), expected)

                out = self.dir / f"out-{size}.bin"
                self.assertEqual(decrypt_file(target, out, MASTER_KEY),
                                 expected)
                self.assertEqual(out.read_bytes(), data)
                self.assertEqual(os.stat(out).st_mtime_ns, FIXED_MTIME_NS)
                self.assertEqual(self._mode(target), 0o600)
                self.assertEqual(self._mode(out), 0o600)

    def test_header_layout_and_length_formula(self):
        for size in (0, 1, 1048575, 1048576, 1048577, 2 * 1048576 + 5):
            with self.subTest(size=size):
                _, target, _ = self._encrypt(
                    _pattern(size), f"layout/{size}.bin",
                    source_name=f"lay-src-{size}.bin",
                    target_name=f"lay-enc-{size}.cvlt")
                data = target.read_bytes()
                self.assertEqual(data[:4], MAGIC)
                self.assertEqual(data[4], VERSION)
                metadata_length = self._metadata_length(data)
                self.assertGreaterEqual(metadata_length, 272)
                self.assertLessEqual(metadata_length, 65552)
                # Ciphertext length = padded plaintext (a multiple
                # of 256) + 16-byte GCM tag.
                self.assertEqual(metadata_length % 256, 16)
                expected_total = FIXED_HEADER_LEN + metadata_length \
                    + sum(_chunk_cipher_lengths(size))
                self.assertEqual(len(data), expected_total)

    def test_empty_file_is_padded_to_one_minimum_chunk(self):
        _, target, _ = self._encrypt(b"", "empty.bin")
        data = target.read_bytes()
        metadata_length = self._metadata_length(data)
        # No chunk is ever empty: an empty file is padded to the
        # 4096-byte minimum, giving one chunk of 4096 bytes + tag.
        self.assertEqual(len(data),
                         FIXED_HEADER_LEN + metadata_length + 4096 + 16)
        metadata_dict, plain = independent_decrypt(data, MASTER_KEY)
        self.assertEqual(metadata_dict["size"], 0)
        self.assertEqual(plain, b"")


class TestIndependentFormat(ContainerTestCase):
    def test_encrypt_output_decrypts_independently(self):
        data = b"independent verification of the container format"
        _, target, _ = self._encrypt(data, "docs/report.txt")
        metadata_dict, plain = independent_decrypt(
            target.read_bytes(), MASTER_KEY)
        self.assertEqual(metadata_dict,
                         {"mtime_ns": FIXED_MTIME_NS,
                          "path": "docs/report.txt", "size": len(data)})
        self.assertEqual(plain, data)

    def test_independent_encryption_reads_with_package_api(self):
        data = _pattern(3000)
        forged = independent_encrypt(data, "made/elsewhere.bin",
                                     FIXED_MTIME_NS, MASTER_KEY)
        # The forged file itself is independently consistent.
        metadata_dict, plain = independent_decrypt(forged, MASTER_KEY)
        self.assertEqual(plain, data)
        self.assertEqual(metadata_dict["path"], "made/elsewhere.bin")

        source = self._mutated_file(forged, "forged.cvlt")
        expected = Metadata(path="made/elsewhere.bin", size=len(data),
                            mtime_ns=FIXED_MTIME_NS)
        self.assertEqual(read_metadata(source, MASTER_KEY), expected)
        out = self.dir / "forged-out.bin"
        self.assertEqual(decrypt_file(source, out, MASTER_KEY), expected)
        self.assertEqual(out.read_bytes(), data)

    def test_independent_decrypt_rejects_chunk_tampering(self):
        _, target, _ = self._encrypt(b"hello", "small.txt")
        data = bytearray(target.read_bytes())
        data[-1] ^= 0x01
        with self.assertRaises(InvalidTag):
            independent_decrypt(bytes(data), MASTER_KEY)

    def test_independent_decrypt_rejects_wrong_key(self):
        _, target, _ = self._encrypt(b"hello", "small.txt")
        with self.assertRaises(InvalidTag):
            independent_decrypt(target.read_bytes(), WRONG_KEY)


class TestFreshnessAndConfidentiality(ContainerTestCase):
    def test_two_encryptions_differ_everywhere_after_version(self):
        source = self._make_source("fresh-src.bin", b"same content",
                                   mtime_ns=FIXED_MTIME_NS)
        first = self.dir / "first.cvlt"
        second = self.dir / "second.cvlt"
        encrypt_file(source, first, MASTER_KEY, "same/path.bin")
        encrypt_file(source, second, MASTER_KEY, "same/path.bin")
        one, two = first.read_bytes(), second.read_bytes()
        self.assertEqual(len(one), len(two))
        self.assertEqual(one[:5], MAGIC + bytes([VERSION]))
        self.assertEqual(two[:5], MAGIC + bytes([VERSION]))
        # Every random-derived segment must differ: file id, key
        # nonce, wrapped file key, metadata nonce, metadata
        # ciphertext and chunk ciphertext.  (The metadata length
        # field is expected to be equal: same path, size and mtime
        # give the same padded length.)
        self.assertNotEqual(one[5:21], two[5:21])        # file id
        self.assertNotEqual(one[21:33], two[21:33])      # key nonce
        self.assertNotEqual(one[33:81], two[33:81])      # wrapped key
        self.assertNotEqual(one[81:93], two[81:93])      # metadata nonce
        metadata_length = self._metadata_length(one)
        self.assertEqual(self._metadata_length(two), metadata_length)
        header_end = FIXED_HEADER_LEN + metadata_length
        self.assertNotEqual(one[FIXED_HEADER_LEN:header_end],
                            two[FIXED_HEADER_LEN:header_end])
        self.assertNotEqual(one[header_end:], two[header_end:])
        # And overwhelmingly many individual bytes after the version
        # byte differ (random ciphertext bytes coincide by chance
        # occasionally, so a literal every-byte check would be flaky).
        differing = sum(1 for a, b in zip(one[5:], two[5:]) if a != b)
        self.assertGreater(differing / len(one[5:]), 0.9)

    def test_no_plaintext_or_file_name_in_encrypted_bytes(self):
        plaintext = (b"THE-UNIQUE-SECRET-PLAINTEXT-9f3k-ZETA-"
                     b"QUANTUM-HARBOR-7311")
        stored_path = "private-vault/filename-9f3k-secret.txt"
        _, target, _ = self._encrypt(plaintext, stored_path)
        data = target.read_bytes()
        self.assertNotIn(plaintext, data)
        self.assertNotIn(b"THE-UNIQUE-SECRET-PLAINTEXT-9f3k-ZETA", data)
        self.assertNotIn(stored_path.encode("ascii"), data)
        self.assertNotIn(b"filename-9f3k-secret.txt", data)
        self.assertNotIn(b"private-vault", data)
        # Sanity: the file is still a valid container for this data.
        metadata_dict, plain = independent_decrypt(data, MASTER_KEY)
        self.assertEqual(plain, plaintext)
        self.assertEqual(metadata_dict["path"], stored_path)


class TestSingleByteFlips(ContainerTestCase):
    def test_flipping_one_bit_in_every_byte_is_refused(self):
        source, target, _ = self._encrypt(
            b"hello", "small.txt",
            source_name="small.bin", target_name="small.cvlt")
        original = target.read_bytes()
        out = self.dir / "flipped-out.bin"
        for index, original_byte in enumerate(original):
            with self.subTest(byte_index=index, byte=original_byte):
                mutated = bytearray(original)
                mutated[index] ^= 0x01
                bad = self._mutated_file(bytes(mutated), "mutated.cvlt")
                # Magic/version/metadata-length flips are FormatError
                # and authentication failures are TamperedError; both
                # are VaultError and both must refuse the file.
                with self.assertRaises(VaultError):
                    decrypt_file(bad, out, MASTER_KEY)
                self.assertFalse(out.exists())
                self.assertEqual(self._names(),
                                 ["mutated.cvlt", "small.bin", "small.cvlt"])


class TestTruncation(ContainerTestCase):
    def test_cut_at_each_part_boundary_and_chunk_boundary(self):
        # Padded to 1081344 bytes: two chunks, a full one + 12288.
        data = _pattern(CHUNK + 1)
        _, target, _ = self._encrypt(
            data, "two-chunks.bin",
            source_name="two-src.bin", target_name="two-enc.cvlt")
        original = target.read_bytes()
        metadata_length = self._metadata_length(original)
        header_end = FIXED_HEADER_LEN + metadata_length
        chunk_boundary = header_end + CHUNK + 16
        cuts = [0, 1, 3, 4, 5, 6, 20, 21, 22, 32, 33, 34,
                80, 81, 82, 92, 93, 94, 96, 97,
                header_end - 1, header_end, chunk_boundary,
                len(original) - 1]
        self.assertEqual(len(cuts), len(set(cuts)))
        out = self.dir / "cut-out.bin"
        for cut in cuts:
            with self.subTest(cut=cut):
                bad = self._mutated_file(original[:cut], "cut.cvlt")
                if cut < header_end:
                    # Too short to hold the declared structure.
                    expected = FormatError
                else:
                    # Cut inside or between chunks: authentication /
                    # completeness failure, not a format error.
                    expected = TamperedError
                self._decrypt_expecting(expected, bad, out)

    def test_truncated_header_is_format_error_for_read_metadata(self):
        _, target, _ = self._encrypt(b"hello", "small.txt")
        original = target.read_bytes()
        for cut in (0, 4, 5, 21, 81, 93, 96):
            with self.subTest(cut=cut):
                bad = self._mutated_file(original[:cut], "cut-meta.cvlt")
                with self.assertRaises(FormatError):
                    read_metadata(bad, MASTER_KEY)


class TestChunkTampering(ContainerTestCase):
    def test_appended_bytes_are_refused(self):
        _, target, _ = self._encrypt(b"hello", "small.txt")
        original = target.read_bytes()
        out = self.dir / "appended-out.bin"
        appendages = {
            "one byte": b"\x00",
            "sixteen bytes": b"X" * 16,
            "thirty-two bytes": b"X" * 32,
            "a whole extra chunk": b"Y" * (CHUNK + 16),
        }
        for name, extra in appendages.items():
            with self.subTest(appendage=name):
                bad = self._mutated_file(original + extra, "appended.cvlt")
                self._decrypt_expecting(TamperedError, bad, out)

    def _three_chunk_file(self):
        _, target, _ = self._encrypt(
            _pattern(2 * CHUNK + 5), "three-chunks.bin",
            source_name="three-src.bin", target_name="three-enc.cvlt")
        header, chunks = self._header_and_chunks(target.read_bytes())
        self.assertEqual(len(chunks), 3)
        self.assertEqual(len(chunks[0]), CHUNK + 16)
        self.assertEqual(len(chunks[1]), CHUNK + 16)
        # The padded size of 2 * CHUNK + 5 is 2162688, so the last
        # chunk carries 65536 padded bytes, not just the 5 real ones.
        self.assertEqual(len(chunks[2]), 65536 + 16)
        return header, chunks

    def test_swapped_repeated_and_removed_chunks(self):
        header, chunks = self._three_chunk_file()
        c0, c1, c2 = chunks
        cases = {
            "swapped first and second": [c1, c0, c2],
            "swapped first and last": [c2, c1, c0],
            "swapped last two": [c0, c2, c1],
            "repeated first chunk": [c0, c0, c2],
            "repeated middle chunk as last": [c0, c1, c1],
            "removed middle chunk": [c0, c2],
            "removed first chunk": [c1, c2],
            "removed last chunk": [c0, c1],
            "only one chunk": [c0],
        }
        out = self.dir / "chunk-tamper-out.bin"
        for name, new_chunks in cases.items():
            with self.subTest(case=name):
                bad = self._mutated_file(header + b"".join(new_chunks),
                                         "chunk-tamper.cvlt")
                self._decrypt_expecting(TamperedError, bad, out)

    def test_header_joined_with_chunks_of_another_file(self):
        _, target_a, _ = self._encrypt(
            b"A" * 100, "same/path.bin",
            source_name="a.bin", target_name="a.cvlt")
        _, target_b, _ = self._encrypt(
            b"B" * 100, "same/path.bin",
            source_name="b.bin", target_name="b.cvlt")
        header_a, chunks_a = self._header_and_chunks(target_a.read_bytes())
        header_b, chunks_b = self._header_and_chunks(target_b.read_bytes())
        out = self.dir / "spliced-out.bin"
        cases = {
            "header A with chunks B": header_a + b"".join(chunks_b),
            "header B with chunks A": header_b + b"".join(chunks_a),
        }
        for name, spliced in cases.items():
            with self.subTest(case=name):
                bad = self._mutated_file(spliced, "spliced.cvlt")
                self._decrypt_expecting(TamperedError, bad, out)

    def test_header_joined_with_chunks_of_different_size(self):
        _, target_a, _ = self._encrypt(
            b"A" * 10, "short.bin",
            source_name="short-src.bin", target_name="short.cvlt")
        _, target_b, _ = self._encrypt(
            _pattern(CHUNK + 1), "long.bin",
            source_name="long-src.bin", target_name="long.cvlt")
        header_a, _ = self._header_and_chunks(target_a.read_bytes())
        _, chunks_b = self._header_and_chunks(target_b.read_bytes())
        bad = self._mutated_file(header_a + b"".join(chunks_b), "mixed.cvlt")
        self._decrypt_expecting(TamperedError, bad,
                               self.dir / "mixed-out.bin")


class TestHeaderAndKeyErrors(ContainerTestCase):
    def test_wrong_magic_is_format_error(self):
        _, target, _ = self._encrypt(b"hello", "small.txt")
        data = bytearray(target.read_bytes())
        data[:4] = b"XXXX"
        bad = self._mutated_file(bytes(data))
        with self.assertRaises(FormatError):
            read_metadata(bad, MASTER_KEY)
        self._decrypt_expecting(FormatError, bad, self.dir / "magic-out.bin")

    def test_wrong_version_is_format_error(self):
        _, target, _ = self._encrypt(b"hello", "small.txt")
        original = target.read_bytes()
        for version in (0x00, 0x02, 0xFF):
            with self.subTest(version=version):
                data = bytearray(original)
                data[4] = version
                bad = self._mutated_file(bytes(data))
                with self.assertRaises(FormatError):
                    read_metadata(bad, MASTER_KEY)
                self._decrypt_expecting(FormatError, bad,
                                        self.dir / "version-out.bin")

    def test_metadata_length_out_of_range_is_format_error(self):
        _, target, _ = self._encrypt(b"hello", "small.txt")
        original = target.read_bytes()
        for bad_length in (0, 1, 271, 65553, 2 ** 32 - 1):
            with self.subTest(metadata_length=bad_length):
                data = bytearray(original)
                data[93:97] = struct.pack(">I", bad_length)
                bad = self._mutated_file(bytes(data))
                with self.assertRaises(FormatError):
                    read_metadata(bad, MASTER_KEY)
                self._decrypt_expecting(FormatError, bad,
                                        self.dir / "length-out.bin")

    def test_tampered_header_fields_are_tampered_error(self):
        _, target, _ = self._encrypt(b"hello", "small.txt")
        original = target.read_bytes()
        cases = {
            "file id": 5,
            "key nonce": 21,
            "wrapped file key": 33,
            "metadata nonce": 81,
            "metadata ciphertext": 97,
        }
        for name, index in cases.items():
            with self.subTest(field=name):
                data = bytearray(original)
                data[index] ^= 0x01
                bad = self._mutated_file(bytes(data))
                with self.assertRaises(TamperedError):
                    read_metadata(bad, MASTER_KEY)
                self._decrypt_expecting(TamperedError, bad,
                                        self.dir / "tamper-out.bin")

    def test_wrong_master_key(self):
        _, target, _ = self._encrypt(b"hello", "small.txt")
        with self.assertRaises(TamperedError):
            read_metadata(target, WRONG_KEY)
        self._decrypt_expecting(TamperedError, target,
                                self.dir / "wrong-key-out.bin",
                                master_key=WRONG_KEY)
        self.assertEqual(self._names(),
                         ["encrypted.cvlt", "source.bin"])

    def test_master_key_must_be_32_bytes(self):
        source = self._make_source("key-src.bin", b"hello")
        target = self.dir / "key-enc.cvlt"
        for bad_key in (b"", bytes(31), bytes(33), bytes(64)):
            with self.subTest(length=len(bad_key), operation="encrypt"):
                with self.assertRaises(ValueError):
                    encrypt_file(source, target, bad_key, "small.txt")
                self.assertFalse(target.exists())

        _, encrypted, _ = self._encrypt(b"hello", "small.txt",
                                        source_name="good-src.bin",
                                        target_name="good-enc.cvlt")
        for bad_key in (b"", bytes(31), bytes(33)):
            with self.subTest(length=len(bad_key), operation="read_metadata"):
                with self.assertRaises(ValueError):
                    read_metadata(encrypted, bad_key)
            with self.subTest(length=len(bad_key), operation="decrypt"):
                self._decrypt_expecting(ValueError, encrypted,
                                        self.dir / "bad-key-out.bin",
                                        master_key=bad_key)

    def test_forged_size_mismatch_is_tampered(self):
        # A forged size of 4 puts the real byte 'o' in the padding;
        # 4097 would need a padded length of 4352, not 4096.  (A
        # size in the same padded bucket as 5, e.g. 6, is not
        # detectable from the chunks alone beyond the padding check,
        # so it is not used here.)
        for forged_size in (4, 4097):
            with self.subTest(forged_size=forged_size):
                forged = independent_encrypt(
                    b"hello", "forged/size.bin", FIXED_MTIME_NS, MASTER_KEY,
                    metadata_size=forged_size)
                bad = self._mutated_file(forged, "size-forged.cvlt")
                # read_metadata only reads the header, so it reports
                # the (wrong) stored size; decryption must refuse.
                self.assertEqual(
                    read_metadata(bad, MASTER_KEY),
                    Metadata(path="forged/size.bin", size=forged_size,
                             mtime_ns=FIXED_MTIME_NS))
                self._decrypt_expecting(TamperedError, bad,
                                        self.dir / "size-out.bin")


class TestUnsafePaths(ContainerTestCase):
    UNSAFE = [
        "",
        "/",
        "/absolute/path",
        "a//b",
        "a/",
        "/a",
        "a/./b",
        ".",
        "..",
        "../a",
        "a/../b",
        "a/..",
        "a\x00b",
        "\x00",
        "a/" + "b" * 4096,      # longer than 4096 characters in total
        "a" * 4097,
        "é" * 4097,         # 4097 characters (not bytes)
    ]

    def test_unsafe_paths_refused_on_encrypt(self):
        source = self._make_source("unsafe-src.bin", b"hello")
        target = self.dir / "unsafe-enc.cvlt"
        for path in self.UNSAFE:
            with self.subTest(stored_path=path):
                with self.assertRaises(UnsafePathError):
                    encrypt_file(source, target, MASTER_KEY, path)
                self.assertFalse(target.exists())
                self.assertEqual(self._names(), ["unsafe-src.bin"])

    def test_valid_paths_accepted_on_encrypt(self):
        valid = [
            "a",
            "a/b/c.txt",
            ".hidden/file",
            "a..b/...",
            "a b/c d",
            "é/ü.txt",
            "a" * 4096,              # exactly 4096 characters
            "é" * 4096,         # exactly 4096 characters
        ]
        for index, path in enumerate(valid):
            with self.subTest(stored_path=path):
                source, target, metadata = self._encrypt(
                    b"hello", path,
                    source_name=f"valid-{index}-src.bin",
                    target_name=f"valid-{index}-enc.cvlt")
                self.assertEqual(metadata.path, path)
                self.assertEqual(read_metadata(target, MASTER_KEY).path, path)

    def test_unsafe_paths_refused_on_read(self):
        # Forged but correctly authenticated containers: the stored
        # path must be checked again when reading.
        out = self.dir / "unsafe-read-out.bin"
        for path in self.UNSAFE:
            with self.subTest(stored_path=path):
                forged = independent_encrypt(
                    b"hello", path, FIXED_MTIME_NS, MASTER_KEY)
                bad = self._mutated_file(forged, "unsafe-forged.cvlt")
                with self.assertRaises(UnsafePathError):
                    read_metadata(bad, MASTER_KEY)
                with self.assertRaises(UnsafePathError):
                    decrypt_file(bad, out, MASTER_KEY)
                self.assertFalse(out.exists())


class TestSurrogatePaths(ContainerTestCase):
    def test_surrogate_escape_in_stored_path_round_trips(self):
        path = "folder/\udcff\udcfe-report.txt"
        _, target, metadata = self._encrypt(b"surrogate content", path)
        self.assertEqual(metadata.path, path)
        self.assertEqual(read_metadata(target, MASTER_KEY).path, path)
        metadata_dict, plain = independent_decrypt(target.read_bytes(),
                                                   MASTER_KEY)
        self.assertEqual(metadata_dict["path"], path)
        self.assertEqual(plain, b"surrogate content")
        out = self.dir / "surrogate-out.bin"
        self.assertEqual(decrypt_file(target, out, MASTER_KEY).path, path)
        self.assertEqual(out.read_bytes(), b"surrogate content")

    def test_independently_encrypted_surrogate_path_round_trips(self):
        path = "\udc80\udc81/\udcff.txt"
        forged = independent_encrypt(b"forged surrogate", path,
                                     FIXED_MTIME_NS, MASTER_KEY)
        source = self._mutated_file(forged, "surrogate-forged.cvlt")
        self.assertEqual(read_metadata(source, MASTER_KEY).path, path)
        out = self.dir / "surrogate-forged-out.bin"
        self.assertEqual(decrypt_file(source, out, MASTER_KEY).path, path)
        self.assertEqual(out.read_bytes(), b"forged surrogate")


class TestMtimeAndMode(ContainerTestCase):
    def test_modification_time_is_restored(self):
        source = self._make_source("mtime-src.bin", b"timed",
                                   mtime_ns=FIXED_MTIME_NS)
        target = self.dir / "mtime-enc.cvlt"
        metadata = encrypt_file(source, target, MASTER_KEY, "timed.bin")
        self.assertEqual(metadata.mtime_ns, FIXED_MTIME_NS)
        out = self.dir / "mtime-out.bin"
        decrypt_file(target, out, MASTER_KEY)
        self.assertEqual(os.stat(out).st_mtime_ns, FIXED_MTIME_NS)

    def test_encrypted_and_decrypted_files_are_mode_0600(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        self.assertEqual(self._mode(target), 0o600)
        out = self.dir / "secret-out.bin"
        decrypt_file(target, out, MASTER_KEY)
        self.assertEqual(self._mode(out), 0o600)

    def test_replacing_a_0644_target_still_gives_0600(self):
        _, target, _ = self._encrypt(b"first", "first.bin",
                                     target_name="replace.cvlt")
        os.chmod(target, 0o644)
        source = self._make_source("second-src.bin", b"second")
        encrypt_file(source, target, MASTER_KEY, "second.bin")
        self.assertEqual(self._mode(target), 0o600)
        metadata_dict, plain = independent_decrypt(target.read_bytes(),
                                                   MASTER_KEY)
        self.assertEqual(plain, b"second")
        self.assertEqual(metadata_dict["path"], "second.bin")

    def test_decrypt_overwrite_of_0644_target_gives_0600(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        out = self.dir / "overwrite-out.bin"
        out.write_bytes(b"previous contents that are longer than secret")
        os.chmod(out, 0o644)
        decrypt_file(target, out, MASTER_KEY, overwrite=True)
        self.assertEqual(out.read_bytes(), b"secret")
        self.assertEqual(self._mode(out), 0o600)
        self.assertEqual(os.stat(out).st_mtime_ns, FIXED_MTIME_NS)


class TestOverwriteAndAtomicity(ContainerTestCase):
    def test_encrypt_replaces_existing_target(self):
        _, target, _ = self._encrypt(b"first version", "v1.bin",
                                     source_name="v1-src.bin",
                                     target_name="shared.cvlt")
        source = self._make_source("v2-src.bin", b"second version")
        metadata = encrypt_file(source, target, MASTER_KEY, "v2.bin")
        self.assertEqual(
            metadata,
            Metadata(path="v2.bin", size=14,
                     mtime_ns=os.stat(source).st_mtime_ns))
        metadata_dict, plain = independent_decrypt(target.read_bytes(),
                                                   MASTER_KEY)
        self.assertEqual(plain, b"second version")
        self.assertEqual(metadata_dict["path"], "v2.bin")
        self.assertEqual(self._names(),
                         ["shared.cvlt", "v1-src.bin", "v2-src.bin"])

    def test_failed_encrypt_leaves_existing_target_unchanged(self):
        source = self._make_source("fail-src.bin", b"hello")
        target = self.dir / "existing.cvlt"
        target.write_bytes(b"original target contents")
        os.chmod(target, 0o644)
        failures = [
            ("unsafe path", lambda: encrypt_file(
                source, target, MASTER_KEY, "../evil")),
            ("bad key length", lambda: encrypt_file(
                source, target, bytes(31), "ok.bin")),
            ("missing source", lambda: encrypt_file(
                self.dir / "no-such.bin", target, MASTER_KEY, "ok.bin")),
        ]
        for name, attempt in failures:
            with self.subTest(failure=name):
                with self.assertRaises((UnsafePathError, ValueError,
                                        FileNotFoundError)):
                    attempt()
                self.assertEqual(target.read_bytes(),
                                 b"original target contents")
                self.assertEqual(self._mode(target), 0o644)
                self.assertEqual(self._names(),
                                 ["existing.cvlt", "fail-src.bin"])

    def test_decrypt_without_overwrite_refuses_existing_target(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        out = self.dir / "existing-out.bin"
        out.write_bytes(b"do not touch me")
        with self.assertRaises(FileExistsError):
            decrypt_file(target, out, MASTER_KEY)
        self.assertEqual(out.read_bytes(), b"do not touch me")
        self.assertEqual(self._names(),
                         ["encrypted.cvlt", "existing-out.bin", "source.bin"])

    def test_decrypt_without_overwrite_refuses_appearing_target(self):
        # Simulate the target appearing between the check and the
        # final link: decrypt_file must use os.link, so the link
        # must fail and the appearing target must survive.
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        out = self.dir / "race-out.bin"
        real_link = os.link
        appeared = []

        def link_race(src, dst, *args, **kwargs):
            Path(dst).write_bytes(b"appeared while decrypting")
            appeared.append(True)
            return real_link(src, dst, *args, **kwargs)

        with mock.patch("os.link", side_effect=link_race):
            with self.assertRaises(FileExistsError):
                decrypt_file(target, out, MASTER_KEY)
        self.assertTrue(appeared, "decrypt_file did not use os.link")
        self.assertEqual(out.read_bytes(), b"appeared while decrypting")
        self.assertEqual(self._names(),
                         ["encrypted.cvlt", "race-out.bin", "source.bin"])

    def test_failed_decrypt_with_overwrite_leaves_target_unchanged(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        data = bytearray(target.read_bytes())
        data[-1] ^= 0x01
        bad = self._mutated_file(bytes(data), "bad.cvlt")
        out = self.dir / "keep-me.bin"
        out.write_bytes(b"previous contents")
        with self.assertRaises(TamperedError):
            decrypt_file(bad, out, MASTER_KEY, overwrite=True)
        self.assertEqual(out.read_bytes(), b"previous contents")
        self.assertEqual(self._names(),
                         ["bad.cvlt", "encrypted.cvlt", "keep-me.bin",
                          "source.bin"])

    def test_no_temporary_files_left_after_decrypt_errors(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        out = self.dir / "never-created.bin"

        data = bytearray(target.read_bytes())
        data[-1] ^= 0x01
        bad = self._mutated_file(bytes(data), "err.cvlt")
        before = self._names()
        with self.assertRaises(TamperedError):
            decrypt_file(bad, out, MASTER_KEY)
        self.assertFalse(out.exists())
        self.assertEqual(self._names(), before)

        before = self._names()
        with self.assertRaises(TamperedError):
            decrypt_file(target, out, WRONG_KEY)
        self.assertFalse(out.exists())
        self.assertEqual(self._names(), before)

    def test_encrypt_into_missing_directory_is_oserror(self):
        source = self._make_source("orphan-src.bin", b"hello")
        with self.assertRaises(FileNotFoundError):
            encrypt_file(source, self.dir / "no-such-dir" / "out.cvlt",
                         MASTER_KEY, "ok.bin")
        self.assertEqual(self._names(), ["orphan-src.bin"])

    def test_encrypt_onto_directory_is_oserror_and_leaves_no_temp(self):
        source = self._make_source("dir-target-src.bin", b"hello")
        target_dir = self.dir / "target-dir"
        target_dir.mkdir()
        with self.assertRaises(OSError):
            encrypt_file(source, target_dir, MASTER_KEY, "ok.bin")
        self.assertTrue(target_dir.is_dir())
        self.assertEqual(list(target_dir.iterdir()), [])
        self.assertEqual(self._names(), ["dir-target-src.bin", "target-dir"])


class TestSourceTypesAndMissingFiles(ContainerTestCase):
    def test_missing_sources_are_oserrors(self):
        missing = self.dir / "no-such.bin"
        with self.assertRaises(FileNotFoundError):
            encrypt_file(missing, self.dir / "out.cvlt", MASTER_KEY, "ok.bin")
        self.assertFalse((self.dir / "out.cvlt").exists())
        with self.assertRaises(FileNotFoundError):
            read_metadata(missing, MASTER_KEY)
        with self.assertRaises(FileNotFoundError):
            decrypt_file(missing, self.dir / "out.bin", MASTER_KEY)
        self.assertFalse((self.dir / "out.bin").exists())

    def test_directory_source_is_value_error(self):
        directory = self.dir / "a-directory"
        directory.mkdir()
        with self.assertRaises(ValueError):
            encrypt_file(directory, self.dir / "out.cvlt", MASTER_KEY, "ok.bin")
        self.assertFalse((self.dir / "out.cvlt").exists())

    def test_symlink_source_is_value_error(self):
        real = self._make_source("real.bin", b"hello")
        link = self.dir / "link.bin"
        os.symlink(real, link)
        with self.assertRaises(ValueError):
            encrypt_file(link, self.dir / "out.cvlt", MASTER_KEY, "ok.bin")
        self.assertFalse((self.dir / "out.cvlt").exists())
        self.assertEqual(self._names(), ["link.bin", "real.bin"])

    def test_broken_symlink_source_is_value_error(self):
        link = self.dir / "broken.bin"
        os.symlink(self.dir / "does-not-exist.bin", link)
        with self.assertRaises(ValueError):
            encrypt_file(link, self.dir / "out.cvlt", MASTER_KEY, "ok.bin")
        self.assertFalse((self.dir / "out.cvlt").exists())

    def test_named_pipe_source_is_value_error_without_blocking(self):
        pipe = self.dir / "pipe.bin"
        os.mkfifo(pipe)
        with self.assertRaises(ValueError):
            encrypt_file(pipe, self.dir / "out.cvlt", MASTER_KEY, "ok.bin")
        self.assertFalse((self.dir / "out.cvlt").exists())


class TestReadMetadataDoesNotReadChunks(ContainerTestCase):
    def test_chunk_tampering_does_not_affect_read_metadata(self):
        _, target, metadata = self._encrypt(b"hello", "small.txt")
        data = bytearray(target.read_bytes())
        data[-1] ^= 0x01
        bad = self._mutated_file(bytes(data))
        self.assertEqual(read_metadata(bad, MASTER_KEY), metadata)
        self._decrypt_expecting(TamperedError, bad,
                                self.dir / "chunk-meta-out.bin")

    def test_truncation_after_metadata_does_not_affect_read_metadata(self):
        _, target, metadata = self._encrypt(b"hello", "small.txt")
        original = target.read_bytes()
        bad = self._mutated_file(original[:FIXED_HEADER_LEN
                                          + self._metadata_length(original)])
        self.assertEqual(read_metadata(bad, MASTER_KEY), metadata)
        self._decrypt_expecting(TamperedError, bad,
                                self.dir / "trunc-meta-out.bin")

    def test_appended_bytes_do_not_affect_read_metadata(self):
        _, target, metadata = self._encrypt(b"hello", "small.txt")
        bad = self._mutated_file(target.read_bytes() + b"trailing junk")
        self.assertEqual(read_metadata(bad, MASTER_KEY), metadata)
        self._decrypt_expecting(TamperedError, bad,
                                self.dir / "append-meta-out.bin")

    def test_swapped_chunks_do_not_affect_read_metadata(self):
        _, target, metadata = self._encrypt(
            _pattern(CHUNK + 1), "two-chunks.bin",
            source_name="two-src.bin", target_name="two-enc.cvlt")
        header, chunks = self._header_and_chunks(target.read_bytes())
        bad = self._mutated_file(header + chunks[1] + chunks[0])
        self.assertEqual(read_metadata(bad, MASTER_KEY), metadata)


class TestReadAndDecryptSourceTypes(ContainerTestCase):
    def _run_within_5_seconds(self, operation):
        result = {}

        def runner():
            try:
                result["value"] = operation()
            except BaseException as exc:  # noqa: BLE001 - captured for assertion
                result["error"] = exc

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive(),
                         "operation blocked for more than 5 seconds")
        return result

    def _assert_format_error_without_blocking(self, operation):
        result = self._run_within_5_seconds(operation)
        self.assertIn("error", result,
                      f"expected FormatError, got {result.get('value')!r}")
        self.assertIsInstance(result["error"], FormatError,
                              f"expected FormatError, got {result['error']!r}")

    def test_symlink_to_valid_encrypted_file_is_format_error(self):
        _, target, _ = self._encrypt(b"hello", "small.txt")
        link = self.dir / "link.cvlt"
        os.symlink(target, link)
        self._assert_format_error_without_blocking(
            lambda: read_metadata(link, MASTER_KEY))
        out = self.dir / "symlink-out.bin"
        self._assert_format_error_without_blocking(
            lambda: decrypt_file(link, out, MASTER_KEY))
        self.assertFalse(out.exists())

    def test_named_pipe_is_format_error_without_blocking(self):
        pipe = self.dir / "pipe.cvlt"
        os.mkfifo(pipe)
        self._assert_format_error_without_blocking(
            lambda: read_metadata(pipe, MASTER_KEY))
        out = self.dir / "pipe-out.bin"
        self._assert_format_error_without_blocking(
            lambda: decrypt_file(pipe, out, MASTER_KEY))
        self.assertFalse(out.exists())

    def test_missing_file_is_file_not_found_for_read_and_decrypt(self):
        missing = self.dir / "missing.cvlt"
        with self.assertRaises(FileNotFoundError):
            read_metadata(missing, MASTER_KEY)
        out = self.dir / "missing-out.bin"
        with self.assertRaises(FileNotFoundError):
            decrypt_file(missing, out, MASTER_KEY)
        self.assertFalse(out.exists())


class TestSourceChangedDuringEncrypt(ContainerTestCase):
    def test_appending_to_source_during_encrypt_is_source_changed(self):
        source = self._make_source("changing-src.bin", b"original data")
        target = self.dir / "changing.cvlt"
        real_read = os.read
        mutated = []

        def read_and_mutate_once(*args, **kwargs):
            data = real_read(*args, **kwargs)
            if not mutated:
                mutated.append(True)
                # Append via the built-in open (not os.read) so this
                # does not recurse into the patched os.read.
                with open(source, "ab") as handle:
                    handle.write(b"X")
            return data

        with mock.patch("cloudvault.container.os.read",
                        side_effect=read_and_mutate_once):
            with self.assertRaises(SourceChangedError):
                encrypt_file(source, target, MASTER_KEY, "changing.bin")

        self.assertTrue(mutated, "patched os.read was never called")
        self.assertFalse(target.exists())
        self.assertEqual(self._names(), ["changing-src.bin"])


class TestForgedInvalidMetadata(ContainerTestCase):
    def _metadata_bytes(self, **overrides):
        obj = {"mtime_ns": FIXED_MTIME_NS, "path": "forged/bad.bin",
               "size": 5}
        obj.update(overrides)
        return json.dumps(obj, ensure_ascii=True,
                          separators=(",", ":")).encode("ascii")

    def test_invalid_metadata_is_format_error(self):
        cases = {
            "not JSON": b"this is not json",
            "missing field": json.dumps(
                {"mtime_ns": FIXED_MTIME_NS, "path": "forged/bad.bin"},
                separators=(",", ":")).encode("ascii"),
            "additional field": self._metadata_bytes(extra=1),
            "negative size": self._metadata_bytes(size=-1),
            "bool as size": self._metadata_bytes(size=True),
            "mtime_ns 2**63": self._metadata_bytes(mtime_ns=2 ** 63 * 10 ** 9),
        }
        for name, metadata_bytes in cases.items():
            with self.subTest(case=name):
                forged = independent_encrypt(
                    b"hello", "forged/bad.bin", FIXED_MTIME_NS, MASTER_KEY,
                    metadata_bytes=metadata_bytes)
                bad = self._mutated_file(forged, "forged-bad.cvlt")
                with self.assertRaises(FormatError):
                    read_metadata(bad, MASTER_KEY)
                out = self.dir / "forged-bad-out.bin"
                with self.assertRaises(FormatError):
                    decrypt_file(bad, out, MASTER_KEY)
                self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
