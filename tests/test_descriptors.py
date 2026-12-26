"""Descriptor-count tests for read_metadata / load_key_file paths.

Derived only from DESIGN.md.  All key-file operations use the fast
setting ``KdfParams(memory_kib=64, iterations=1, lanes=1)``.
"""

import errno
import os
import unittest
from pathlib import Path
from unittest import mock

from cloudvault.container import decrypt_file, encrypt_file, read_metadata
from cloudvault.errors import FormatError, KeyFileError
from cloudvault.keys import KdfParams, create_key_file, load_key_file

FAST = KdfParams(memory_kib=64, iterations=1, lanes=1)

try:  # package import:  python -m unittest tests.test_descriptors
    from tests.test_container import (
        FIXED_MTIME_NS,
        MASTER_KEY,
        ContainerTestCase,
    )
    from tests.test_keys import KNOWN_KEY, PASS
except ImportError:  # top-level import:  python -m unittest test_descriptors
    from test_container import (
        FIXED_MTIME_NS,
        MASTER_KEY,
        ContainerTestCase,
    )
    from test_keys import KNOWN_KEY, PASS


class DescriptorTestCase(ContainerTestCase):
    def setUp(self):
        super().setUp()
        create_key_file(
            self.dir / "key.json", PASS, master_key=KNOWN_KEY, params=FAST)

    @staticmethod
    def _fd_count():
        return len(os.listdir("/proc/self/fd"))

    def _assert_fd_stable(self, operation, rounds=30):
        try:
            before = self._fd_count()
        except OSError:
            self.skipTest("/proc/self/fd is not available")
        for index in range(rounds):
            with self.subTest(round=index):
                operation(index)
        self.assertEqual(self._fd_count(), before)


class TestDescriptorCounts(DescriptorTestCase):
    def test_read_metadata_success_no_fd_leak(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")

        def _op(_index):
            metadata = read_metadata(target, MASTER_KEY)
            self.assertEqual(metadata.path, "secret.bin")
            self.assertEqual(metadata.size, len(b"secret"))
            self.assertEqual(metadata.mtime_ns, FIXED_MTIME_NS)

        self._assert_fd_stable(_op)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "os.mkfifo unavailable")
    def test_non_regular_sources_no_fd_leak(self):
        folder = self.dir / "a-folder"
        folder.mkdir()
        pipe = self.dir / "a-pipe"
        os.mkfifo(pipe)

        def _op(index):
            for bad in (folder, pipe):
                with self.subTest(bad=bad.name, operation="read_metadata"):
                    with self.assertRaises(FormatError):
                        read_metadata(bad, MASTER_KEY)
                with self.subTest(bad=bad.name, operation="decrypt_file"):
                    out = self.dir / f"bad-dec-{bad.name}-{index}.bin"
                    with self.assertRaises(FormatError):
                        decrypt_file(bad, out, MASTER_KEY)
                    self.assertFalse(out.exists())
                with self.subTest(bad=bad.name, operation="encrypt_file"):
                    target = self.dir / f"bad-enc-{bad.name}-{index}.cvlt"
                    with self.assertRaises(ValueError):
                        encrypt_file(bad, target, MASTER_KEY, "bad.bin")
                    self.assertFalse(target.exists())
                with self.subTest(bad=bad.name, operation="load_key_file"):
                    with self.assertRaises(KeyFileError):
                        load_key_file(bad, PASS)

        self._assert_fd_stable(_op)

    def test_decrypt_link_eperm_fallback_no_fd_leak(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")

        def _op(index):
            out = self.dir / f"fallback-out-{index}.bin"
            calls = []

            def fail_link(*args, **kwargs):
                calls.append(args)
                raise OSError(errno.EPERM, os.strerror(errno.EPERM))

            with mock.patch("os.link", side_effect=fail_link):
                decrypt_file(target, out, MASTER_KEY)
            self.assertTrue(calls, "decrypt_file did not try os.link")
            self.assertEqual(out.read_bytes(), b"secret")

        self._assert_fd_stable(_op)


if __name__ == "__main__":
    unittest.main()
