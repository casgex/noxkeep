"""Safety tests for cloudvault.container.

Derived only from DESIGN.md, in particular the "Replacing files
safely" and "Encrypted file, version 1" sections.  The implementation
is not present in this tree; these tests use only the documented
public API and patch ``os.*`` / ``tempfile.*`` through their modules,
as the implementation is documented to call them through modules.

Helpers (base class, MASTER_KEY, independent_encrypt,
independent_decrypt, _pattern) are imported from test_container.
"""

import calendar
import errno
import json
import os
import socket
import stat
import struct
import unittest
from pathlib import Path
from unittest import mock

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from cloudvault.container import Metadata, decrypt_file, encrypt_file, read_metadata
from cloudvault.errors import (
    FormatError,
    SourceChangedError,
    TamperedError,
)

try:  # package import:  python -m unittest tests.test_container_safety
    from tests.test_container import (
        CHUNK,
        FIXED_MTIME_NS,
        MASTER_KEY,
        ContainerTestCase,
        _pattern,
        independent_decrypt,
        independent_encrypt,
    )
except ImportError:  # top-level import:  python -m unittest test_container_safety
    from test_container import (
        CHUNK,
        FIXED_MTIME_NS,
        MASTER_KEY,
        ContainerTestCase,
        _pattern,
        independent_decrypt,
        independent_encrypt,
    )


def _hkdf(key, *, salt, info):
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=info,
    ).derive(key)


def _forge_chunked(chunks, path, mtime_ns, master_key, *, size=None):
    """Forge a correctly-authenticated container with given chunks.

    Unlike independent_encrypt, the chunk boundaries are supplied by
    the caller, so a full non-last chunk can be followed by an empty
    last chunk -- a shape encrypt_file would never produce.  No
    padding is added here: the caller supplies the exact chunk
    plaintexts, and by default the metadata size is their total
    length, so a caller wanting a correctly padded file must pad
    the chunk bytes themselves.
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
        {"mtime_ns": mtime_ns, "path": path,
         "size": sum(len(c) for c in chunks) if size is None else size},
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
    encrypted = []
    for index, chunk in enumerate(chunks):
        is_last = index == len(chunks) - 1
        nonce = index.to_bytes(11, "big") + (b"\x01" if is_last else b"\x00")
        encrypted.append(AESGCM(content_key).encrypt(nonce, chunk, prefix))
    return header + b"".join(encrypted)


class TestExtremeMtimes(ContainerTestCase):
    def _round_trip_mtime(self, name, mtime_ns):
        try:
            source = self._make_source(name + "-src.bin", b"extreme time", mtime_ns=mtime_ns)
        except OSError:
            self.skipTest("file system cannot store this mtime")
        # Skip if this file system cannot store the time exactly.
        try:
            actual = os.stat(source).st_mtime_ns
        except OSError:
            self.skipTest("file system cannot report this mtime")
        if actual != mtime_ns:
            self.skipTest("file system cannot store this mtime exactly")
        target = self.dir / (name + ".cvlt")
        metadata = encrypt_file(source, target, MASTER_KEY, name + ".bin")
        self.assertEqual(metadata.mtime_ns, mtime_ns)
        metadata_dict, plain = independent_decrypt(target.read_bytes(), MASTER_KEY)
        self.assertEqual(metadata_dict["mtime_ns"], mtime_ns)
        self.assertEqual(plain, b"extreme time")
        out = self.dir / (name + "-out.bin")
        self.assertEqual(
            decrypt_file(target, out, MASTER_KEY),
            Metadata(path=name + ".bin", size=len(b"extreme time"),
                     mtime_ns=mtime_ns))
        self.assertEqual(out.read_bytes(), b"extreme time")
        self.assertEqual(os.stat(out).st_mtime_ns, mtime_ns)

    def test_year_2300_mtime_round_trips(self):
        mtime_ns = calendar.timegm((2300, 1, 1, 0, 0, 0, 0, 0, 0)) * 10 ** 9 + 123456789
        self._round_trip_mtime("year-2300", mtime_ns)

    def test_before_1677_mtime_round_trips(self):
        mtime_ns = calendar.timegm((1670, 1, 1, 0, 0, 0, 0, 0, 0)) * 10 ** 9 + 987654321
        self._round_trip_mtime("before-1677", mtime_ns)


class TestSourceChangedDuringEncrypt(ContainerTestCase):
    def _run_mutation(self, name, mutate):
        original = b"0123456789" if mutate == "same-size" else b"original data"
        source = self._make_source(name + "-src.bin", original,
                                   mtime_ns=FIXED_MTIME_NS)
        target = self.dir / (name + ".cvlt")
        target.write_bytes(b"old target contents")
        before = self._names()
        original_stat = os.stat(source)
        real_read = os.read
        mutated = []

        def read_and_mutate(fd, count, *args, **kwargs):
            data = real_read(fd, count, *args, **kwargs)
            if not mutated:
                mutated.append(True)
                if mutate == "same-size":
                    with open(source, "r+b") as handle:
                        handle.write(b"ABCDEFGHIJ")
                    os.utime(source, ns=(original_stat.st_atime_ns,
                                         original_stat.st_mtime_ns))
                elif mutate == "appended":
                    with open(source, "ab") as handle:
                        handle.write(b"X")
                elif mutate == "shortened":
                    with open(source, "r+b") as handle:
                        handle.truncate(4)
            return data

        with mock.patch("os.read", side_effect=read_and_mutate):
            with self.assertRaises(SourceChangedError):
                encrypt_file(source, target, MASTER_KEY, name + ".bin")
        self.assertTrue(mutated, "patched os.read was never called")
        self.assertEqual(target.read_bytes(), b"old target contents")
        self.assertEqual(self._names(), before)

    def test_same_size_overwrite_with_restored_mtime(self):
        self._run_mutation("same-size", "same-size")

    def test_appended(self):
        self._run_mutation("appended", "appended")

    def test_shortened(self):
        self._run_mutation("shortened", "shortened")


class TestLongTargetNames(ContainerTestCase):
    def test_255_byte_target_names_for_encrypt_and_decrypt(self):
        enc_name = "a" * 250 + ".cvlt"   # 250 + 5 = 255 bytes
        out_name = "d" * 251 + ".bin"    # 251 + 4 = 255 bytes
        self.assertEqual(len(enc_name.encode()), 255)
        self.assertEqual(len(out_name.encode()), 255)
        source = self._make_source("long-src.bin", b"long name data",
                                   mtime_ns=FIXED_MTIME_NS)
        target = self.dir / enc_name
        metadata = encrypt_file(source, target, MASTER_KEY, "long.bin")
        self.assertEqual(metadata, Metadata(path="long.bin",
                                            size=len(b"long name data"),
                                            mtime_ns=FIXED_MTIME_NS))
        out = self.dir / out_name
        self.assertEqual(decrypt_file(target, out, MASTER_KEY), metadata)
        self.assertEqual(out.read_bytes(), b"long name data")
        self.assertEqual(self._names(),
                         sorted([source.name, enc_name, out_name]))


class TestLinkFallback(ContainerTestCase):
    def _encrypted(self, data=b"secret"):
        return self._encrypt(data, "secret.bin")

    def test_link_eperm_still_restores_without_overwrite(self):
        _, target, _ = self._encrypted()
        out = self.dir / "restored.bin"
        link_calls = []

        def fail_link(*args, **kwargs):
            link_calls.append(args)
            raise PermissionError(errno.EPERM, "Operation not permitted")

        with mock.patch("os.link", side_effect=fail_link):
            metadata = decrypt_file(target, out, MASTER_KEY)
        self.assertTrue(link_calls, "decrypt_file did not try os.link")
        self.assertEqual(metadata.path, "secret.bin")
        self.assertEqual(out.read_bytes(), b"secret")
        self.assertEqual(os.stat(out).st_mtime_ns, FIXED_MTIME_NS)
        self.assertEqual(self._names(),
                         ["encrypted.cvlt", "restored.bin", "source.bin"])

    def test_link_eperm_with_existing_target_is_file_exists(self):
        _, target, _ = self._encrypted()
        out = self.dir / "existing.bin"
        out.write_bytes(b"do not touch me")

        def fail_link(*args, **kwargs):
            raise PermissionError(errno.EPERM, "Operation not permitted")

        with mock.patch("os.link", side_effect=fail_link):
            with self.assertRaises(FileExistsError):
                decrypt_file(target, out, MASTER_KEY)
        self.assertEqual(out.read_bytes(), b"do not touch me")
        self.assertEqual(self._names(),
                         ["encrypted.cvlt", "existing.bin", "source.bin"])

    def test_link_and_replace_failing_leaves_nothing(self):
        _, target, _ = self._encrypted()
        out = self.dir / "should-not-exist.bin"

        def fail_link(*args, **kwargs):
            raise PermissionError(errno.EPERM, "Operation not permitted")

        def fail_replace(*args, **kwargs):
            raise OSError(errno.EIO, "input/output error")

        with mock.patch("os.link", side_effect=fail_link), \
                mock.patch("os.replace", side_effect=fail_replace):
            with self.assertRaises(OSError) as caught:
                decrypt_file(target, out, MASTER_KEY)
        self.assertEqual(caught.exception.errno, errno.EIO)
        self.assertFalse(out.exists())
        self.assertEqual(self._names(), ["encrypted.cvlt", "source.bin"])


class TestExpectedPath(ContainerTestCase):
    def test_correct_expected_path_works(self):
        _, target, _ = self._encrypt(b"hello", "docs/hello.txt")
        out = self.dir / "ok.bin"
        metadata = decrypt_file(target, out, MASTER_KEY,
                                expected_path="docs/hello.txt")
        self.assertEqual(metadata.path, "docs/hello.txt")
        self.assertEqual(out.read_bytes(), b"hello")

    def test_wrong_expected_path_is_tampered_and_target_unchanged(self):
        _, target, _ = self._encrypt(b"hello", "docs/hello.txt")
        out = self.dir / "keep.bin"
        out.write_bytes(b"previous contents")
        before = self._names()
        with self.assertRaises(TamperedError):
            decrypt_file(target, out, MASTER_KEY,
                         overwrite=True, expected_path="docs/other.txt")
        self.assertEqual(out.read_bytes(), b"previous contents")
        self.assertEqual(self._names(), before)

    def test_wrong_expected_path_creates_nothing(self):
        _, target, _ = self._encrypt(b"hello", "docs/hello.txt")
        out = self.dir / "never.bin"
        with self.assertRaises(TamperedError):
            decrypt_file(target, out, MASTER_KEY,
                         expected_path="wrong/path.txt")
        self.assertFalse(out.exists())
        self.assertEqual(self._names(), ["encrypted.cvlt", "source.bin"])


class TestSameSourceAndTarget(ContainerTestCase):
    def test_encrypt_same_path(self):
        source = self._make_source("same.bin", b"hello")
        with self.assertRaises(ValueError):
            encrypt_file(source, source, MASTER_KEY, "same.bin")
        self.assertEqual(source.read_bytes(), b"hello")
        self.assertEqual(self._names(), ["same.bin"])

    def test_encrypt_through_hard_link(self):
        source = self._make_source("orig.bin", b"hello")
        alias = self.dir / "alias.bin"
        os.link(source, alias)
        with self.assertRaises(ValueError):
            encrypt_file(source, alias, MASTER_KEY, "orig.bin")
        self.assertEqual(source.read_bytes(), b"hello")
        self.assertEqual(self._names(), ["alias.bin", "orig.bin"])

    def test_decrypt_same_path(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        original = target.read_bytes()
        with self.assertRaises(ValueError):
            decrypt_file(target, target, MASTER_KEY)
        self.assertEqual(target.read_bytes(), original)
        with self.assertRaises(ValueError):
            decrypt_file(target, target, MASTER_KEY, overwrite=True)
        self.assertEqual(target.read_bytes(), original)

    def test_decrypt_through_hard_link(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        original = target.read_bytes()
        alias = self.dir / "alias.cvlt"
        os.link(target, alias)
        with self.assertRaises(ValueError):
            decrypt_file(target, alias, MASTER_KEY)
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(self._names(),
                         ["alias.cvlt", "encrypted.cvlt", "source.bin"])


class TestSyncOrder(ContainerTestCase):
    def _record_order(self):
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

    def test_encrypt_order(self):
        events, fsync, replace, _link = self._record_order()
        source = self._make_source("order-src.bin", b"hello")
        target = self.dir / "order.cvlt"
        with mock.patch("os.fsync", side_effect=fsync), \
                mock.patch("os.replace", side_effect=replace):
            encrypt_file(source, target, MASTER_KEY, "order.bin")
        self.assertEqual(events,
                         ["fsync_file", "fsync_dir", "replace", "fsync_dir"])

    def test_decrypt_without_overwrite_order(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        events, fsync, _replace, link = self._record_order()
        out = self.dir / "order-out.bin"
        with mock.patch("os.fsync", side_effect=fsync), \
                mock.patch("os.link", side_effect=link):
            decrypt_file(target, out, MASTER_KEY)
        self.assertEqual(events,
                         ["fsync_file", "fsync_dir", "link", "fsync_dir"])


class TestFolderSyncFailures(ContainerTestCase):
    def _fsync_failing(self, failing_kind, failing_errno, which):
        """Wrapper: fail folder fsyncs of kind ``which``.

        which == "first" fails only the first folder fsync,
        which == "second" only the second, which == "always" all.
        """
        real_fsync = os.fsync
        seen = {"dir": 0}

        def fsync(fd, *args, **kwargs):
            is_dir = stat.S_ISDIR(os.fstat(fd).st_mode)
            if is_dir:
                seen["dir"] += 1
            result = real_fsync(fd, *args, **kwargs)
            if is_dir and (
                    which == "always"
                    or (which == "first" and seen["dir"] == 1)
                    or (which == "second" and seen["dir"] == 2)):
                raise OSError(failing_errno, os.strerror(failing_errno))
            return result

        return fsync

    def test_folder_fsync_eio_before_replace(self):
        source = self._make_source("eio-src.bin", b"hello")
        target = self.dir / "eio.cvlt"
        target.write_bytes(b"old target contents")
        before = self._names()
        with mock.patch("os.fsync",
                        side_effect=self._fsync_failing(None, errno.EIO, "first")):
            with self.assertRaises(OSError) as caught:
                encrypt_file(source, target, MASTER_KEY, "eio.bin")
        self.assertEqual(caught.exception.errno, errno.EIO)
        self.assertEqual(target.read_bytes(), b"old target contents")
        self.assertEqual(self._names(), before)

    def test_folder_fsync_eio_after_replace(self):
        source = self._make_source("eio2-src.bin", b"hello")
        target = self.dir / "eio2.cvlt"
        with mock.patch("os.fsync",
                        side_effect=self._fsync_failing(None, errno.EIO, "second")):
            metadata = encrypt_file(source, target, MASTER_KEY, "eio2.bin")
        self.assertEqual(metadata.path, "eio2.bin")
        _, plain = independent_decrypt(target.read_bytes(), MASTER_KEY)
        self.assertEqual(plain, b"hello")
        self.assertEqual(self._names(), ["eio2-src.bin", "eio2.cvlt"])

    def test_folder_fsync_eio_after_link(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        out = self.dir / "eio-out.bin"
        with mock.patch("os.fsync",
                        side_effect=self._fsync_failing(None, errno.EIO, "second")):
            decrypt_file(target, out, MASTER_KEY)
        self.assertEqual(out.read_bytes(), b"secret")
        self.assertEqual(self._names(),
                         ["eio-out.bin", "encrypted.cvlt", "source.bin"])

    def test_folder_fsync_always_einval_is_ignored(self):
        source = self._make_source("einval-src.bin", b"hello")
        target = self.dir / "einval.cvlt"
        with mock.patch("os.fsync",
                        side_effect=self._fsync_failing(None, errno.EINVAL, "always")):
            encrypt_file(source, target, MASTER_KEY, "einval.bin")
        _, plain = independent_decrypt(target.read_bytes(), MASTER_KEY)
        self.assertEqual(plain, b"hello")

        out = self.dir / "einval-out.bin"
        with mock.patch("os.fsync",
                        side_effect=self._fsync_failing(None, errno.EINVAL, "always")):
            decrypt_file(target, out, MASTER_KEY)
        self.assertEqual(out.read_bytes(), b"hello")


class TestShortReadsAndWrites(ContainerTestCase):
    def _round_trip_with_limit(self, data, limit):
        source = self._make_source("capped-src.bin", data,
                                   mtime_ns=FIXED_MTIME_NS)
        target = self.dir / "capped.cvlt"
        out = self.dir / "capped-out.bin"
        real_read = os.read
        real_write = os.write

        def capped_read(fd, count, *args, **kwargs):
            return real_read(fd, min(count, limit), *args, **kwargs)

        def capped_write(fd, data_arg, *args, **kwargs):
            return real_write(fd, data_arg[:limit], *args, **kwargs)

        with mock.patch("os.read", side_effect=capped_read), \
                mock.patch("os.write", side_effect=capped_write):
            encrypt_file(source, target, MASTER_KEY, "capped.bin")
            decrypt_file(target, out, MASTER_KEY)
        self.assertEqual(out.read_bytes(), data)
        self.assertEqual(os.stat(out).st_mtime_ns, FIXED_MTIME_NS)
        metadata_dict, plain = independent_decrypt(target.read_bytes(), MASTER_KEY)
        self.assertEqual(plain, data)

    def test_5000_bytes_limit_1000(self):
        self._round_trip_with_limit(_pattern(5000), 1000)

    def test_one_chunk_plus_five_limit_100000(self):
        self._round_trip_with_limit(_pattern(1048576 + 5), 100000)


class TestWriteEnospc(ContainerTestCase):
    def test_encrypt_enospc_leaves_old_target(self):
        source = self._make_source("enospc-src.bin", b"hello")
        target = self.dir / "enospc.cvlt"
        target.write_bytes(b"old target contents")
        before = self._names()

        def fail_write(*args, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch("os.write", side_effect=fail_write):
            with self.assertRaises(OSError) as caught:
                encrypt_file(source, target, MASTER_KEY, "enospc.bin")
        self.assertEqual(caught.exception.errno, errno.ENOSPC)
        self.assertEqual(target.read_bytes(), b"old target contents")
        self.assertEqual(self._names(), before)

    def test_decrypt_enospc_leaves_old_target(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        out = self.dir / "enospc-out.bin"
        out.write_bytes(b"previous contents")
        before = self._names()

        def fail_write(*args, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch("os.write", side_effect=fail_write):
            with self.assertRaises(OSError) as caught:
                decrypt_file(target, out, MASTER_KEY, overwrite=True)
        self.assertEqual(caught.exception.errno, errno.ENOSPC)
        self.assertEqual(out.read_bytes(), b"previous contents")
        self.assertEqual(self._names(), before)


class TestEmptyLastChunk(ContainerTestCase):
    def test_full_chunk_plus_empty_last_chunk_is_tampered(self):
        # The metadata size is CHUNK, whose padded size is also
        # CHUNK, so the total decrypted length alone would pass:
        # refusal must come from the empty chunk itself.
        forged = _forge_chunked([b"A" * CHUNK, b""], "forged/full.bin",
                                FIXED_MTIME_NS, MASTER_KEY)
        bad = self._mutated_file(forged, "empty-last.cvlt")
        out = self.dir / "empty-last-out.bin"
        with self.assertRaises(TamperedError):
            decrypt_file(bad, out, MASTER_KEY)
        self.assertFalse(out.exists())
        self.assertEqual(self._names(), ["empty-last.cvlt"])


class TestUnixSocketSource(ContainerTestCase):
    def test_unix_socket(self):
        sock_path = self.dir / "socket.bin"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(sock_path))
            with self.assertRaises(ValueError):
                encrypt_file(sock_path, self.dir / "socket.cvlt",
                             MASTER_KEY, "socket.bin")
            self.assertFalse((self.dir / "socket.cvlt").exists())
            with self.assertRaises(FormatError):
                read_metadata(sock_path, MASTER_KEY)
            out = self.dir / "socket-out.bin"
            with self.assertRaises(FormatError):
                decrypt_file(sock_path, out, MASTER_KEY)
            self.assertFalse(out.exists())
        finally:
            sock.close()
        self.assertEqual(self._names(), ["socket.bin"])


if __name__ == "__main__":
    unittest.main()
