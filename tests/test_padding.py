"""Tests for size hiding by padding (DESIGN.md, "Hiding the size").

Derived only from the "Encrypted file, version 1" section.  The
``padded_size`` values below are calculated by hand from the rule
``n = max(size, 4096)``, ``e = n.bit_length() - 1``,
``s = e.bit_length()``, ``step = 2 ** (e - s)``, padded size ``n``
rounded up to a multiple of ``step``; the implementation is not
consulted for them, and the helpers here do not import
``padded_size`` either.
"""

import json
import os
import random
import struct
import unittest

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from cloudvault.container import decrypt_file, encrypt_file, padded_size
from cloudvault.errors import TamperedError

try:  # package import:  python -m unittest tests.test_padding
    from tests.test_container import (
        CHUNK,
        FIXED_MTIME_NS,
        MASTER_KEY,
        ContainerTestCase,
        _pattern,
        independent_decrypt,
    )
except ImportError:  # top-level import:  python -m unittest test_padding
    from test_container import (
        CHUNK,
        FIXED_MTIME_NS,
        MASTER_KEY,
        ContainerTestCase,
        _pattern,
        independent_decrypt,
    )


def _hkdf(key, *, salt, info):
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=info,
    ).derive(key)


def _forge_with_content(content, path, mtime_ns, master_key, *, size):
    """Forge a correctly authenticated container from exact bytes.

    ``content`` is exactly what goes into the chunks (split into
    CHUNK-sized pieces, no padding added or removed by this helper)
    and ``size`` is the size written to the metadata, so callers can
    make padding that is wrong in any chosen way.
    """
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
    header = prefix + metadata_nonce + struct.pack(">I", len(metadata_cipher)) \
        + metadata_cipher

    content_key = _hkdf(file_key, salt=None,
                        info=b"cloudvault v1 content")
    chunks = [content[i:i + CHUNK]
              for i in range(0, len(content), CHUNK)] or [b""]
    encrypted = []
    for index, chunk in enumerate(chunks):
        is_last = index == len(chunks) - 1
        nonce = index.to_bytes(11, "big") + (b"\x01" if is_last else b"\x00")
        encrypted.append(AESGCM(content_key).encrypt(nonce, chunk, prefix))
    return header + b"".join(encrypted)


class TestPaddedSizeHandCalculated(unittest.TestCase):
    # (size, padded size) worked out from the rule by hand:
    # 0 and 1 are raised to n = 4096 (e=12, s=4, step=256), as is
    # 4095; 4096 is already a multiple of 256; 4097 needs 17 steps.
    # 1048575: e=19, s=5, step=16384, 64 steps = 1048576.
    # 1048576: e=20, s=5, step=32768, 32 steps = 1048576.
    # 1048577: e=20, step=32768, 33 steps = 1081344.
    # 2**40 + 1: e=40, s=6, step=2**34, 65 steps = 1116691496960.
    CASES = [
        (0, 4096),
        (1, 4096),
        (4095, 4096),
        (4096, 4096),
        (4097, 4352),
        (1048575, 1048576),
        (1048576, 1048576),
        (1048577, 1081344),
        (2 ** 40 + 1, 1116691496960),
    ]

    def test_hand_calculated_values(self):
        for size, expected in self.CASES:
            with self.subTest(size=size):
                self.assertEqual(padded_size(size), expected)


class TestPaddedSizeProperties(unittest.TestCase):
    def test_properties_for_2000_pseudo_random_sizes(self):
        rng = random.Random(20261226)  # fixed seed: reproducible
        sizes = [rng.randint(0, 2 ** 40) for _ in range(2000)]
        self.assertEqual(len(sizes), 2000)
        for size in sizes:
            with self.subTest(size=size):
                padded = padded_size(size)
                self.assertGreaterEqual(padded, size)
                self.assertGreaterEqual(padded, 4096)
                self.assertEqual(padded_size(padded), padded)
                if size > 4096:
                    # At most 6.3 % larger, checked in integers.
                    self.assertLessEqual(padded * 1000, size * 1063)
                if size >= 1048576:
                    # At most 3.2 % larger, checked in integers.
                    self.assertLessEqual(padded * 1000, size * 1032)
        # Monotonic: a larger size never pads to a smaller length.
        ordered = sorted(sizes)
        for smaller, larger in zip(ordered, ordered[1:]):
            self.assertLessEqual(padded_size(smaller), padded_size(larger))


class TestPaddingRoundTrips(ContainerTestCase):
    def test_5000_and_5001_bytes_give_same_encrypted_length(self):
        # Both pad to 5120 bytes (e=12, step=256, 20 steps), so
        # with the same stored path and mtime the encrypted files
        # must be exactly the same length.
        self.assertEqual(padded_size(5000), 5120)
        self.assertEqual(padded_size(5001), 5120)
        _, first, _ = self._encrypt(
            _pattern(5000), "same/path.bin",
            source_name="five-thousand.bin",
            target_name="five-thousand.cvlt")
        _, second, _ = self._encrypt(
            _pattern(5001), "same/path.bin",
            source_name="five-thousand-one.bin",
            target_name="five-thousand-one.cvlt")
        self.assertEqual(len(first.read_bytes()), len(second.read_bytes()))
        for target, size in ((first, 5000), (second, 5001)):
            out = self.dir / f"round-trip-{size}.bin"
            decrypt_file(target, out, MASTER_KEY)
            self.assertEqual(out.read_bytes(), _pattern(size))

    def test_content_ending_in_zero_bytes_comes_back_exactly(self):
        cases = [
            b"hello\x00\x00\x00\x00\x00",
            b"\x00" * 100,
            b"data\x00",
            b"\x00",
        ]
        for index, data in enumerate(cases):
            with self.subTest(index=index, data=data):
                _, target, _ = self._encrypt(
                    data, f"zeros/{index}.bin",
                    source_name=f"zeros-src-{index}.bin",
                    target_name=f"zeros-enc-{index}.cvlt")
                _, independent_plain = independent_decrypt(
                    target.read_bytes(), MASTER_KEY)
                self.assertEqual(independent_plain, data)
                out = self.dir / f"zeros-out-{index}.bin"
                decrypt_file(target, out, MASTER_KEY)
                self.assertEqual(out.read_bytes(), data)

    def test_round_trip_where_padding_crosses_a_chunk_boundary(self):
        # The smallest such size: 67108865 = 64 * CHUNK + 1 has
        # e=26, s=5, step=2**21, so it pads to 69206016 =
        # 66 * CHUNK.  The padding (2097151 bytes) starts in the
        # first chunk after 64 * CHUNK and crosses the chunk
        # boundary at 65 * CHUNK into the next chunk.
        self.assertEqual(padded_size(67108865), 69206016)
        data = _pattern(67108865)
        _, target, metadata = self._encrypt(
            data, "crossing.bin",
            source_name="crossing-src.bin",
            target_name="crossing.cvlt")
        self.assertEqual(metadata.size, 67108865)
        _, independent_plain = independent_decrypt(
            target.read_bytes(), MASTER_KEY)
        self.assertEqual(independent_plain, data)
        out = self.dir / "crossing-out.bin"
        decrypt_file(target, out, MASTER_KEY)
        self.assertEqual(out.read_bytes(), data)

    def test_round_trip_with_padding_in_the_second_chunk(self):
        # 1048577 pads to 1081344: the second chunk holds one
        # real byte followed by 12287 padding bytes.
        self.assertEqual(padded_size(1048577), 1081344)
        data = _pattern(1048577)
        _, target, _ = self._encrypt(
            data, "second-chunk.bin",
            source_name="second-src.bin",
            target_name="second.cvlt")
        out = self.dir / "second-out.bin"
        decrypt_file(target, out, MASTER_KEY)
        self.assertEqual(out.read_bytes(), data)


class TestForgedPadding(ContainerTestCase):
    def test_wrong_padding_is_tampered_and_leaves_no_target(self):
        plaintext = b"hello"  # real padded size: 4096
        cases = {
            # First padding byte is 0x01 instead of 0x00.
            "non-zero padding byte": b"hello\x01" + b"\x00" * (4096 - 6),
            # Only 4090 padding bytes: one short of 4096 total.
            "one padding byte too few": plaintext + b"\x00" * (4095 - 5),
            # 8191 padding bytes: 4096 too many (8192 total).
            "4096 too many": plaintext + b"\x00" * (8192 - 5),
            # The plaintext alone, with no padding at all.
            "no padding at all": plaintext,
        }
        for name, content in cases.items():
            with self.subTest(case=name):
                forged = _forge_with_content(
                    content, "forged/padding.bin", FIXED_MTIME_NS,
                    MASTER_KEY, size=len(plaintext))
                bad = self._mutated_file(forged, "forged-padding.cvlt")
                self._decrypt_expecting(
                    TamperedError, bad,
                    self.dir / "forged-padding-out.bin")
                self.assertEqual(self._names(), ["forged-padding.cvlt"])


if __name__ == "__main__":
    unittest.main()
