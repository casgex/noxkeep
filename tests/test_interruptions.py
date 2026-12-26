"""Interruption / crash-safety tests.

Derived only from DESIGN.md, in particular "Replacing files safely".
The implementation is not present in this tree; tests use only the
documented public API and patch ``os.*`` / ``tempfile.mkstemp``
through their modules, as the implementation is documented to call
them through modules.

All key-file operations use the fast setting
``KdfParams(memory_kib=64, iterations=1, lanes=1)``.
"""

import contextlib
import errno
import os
import re
import signal
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cloudvault.container import decrypt_file, encrypt_file
from cloudvault.errors import KeyFileError, TamperedError
from cloudvault.keys import (
    KdfParams,
    change_passphrase,
    create_key_file,
    load_key_file,
)

FAST = KdfParams(memory_kib=64, iterations=1, lanes=1)

try:  # package import:  python -m unittest tests.test_interruptions
    from tests.test_container import (
        FIXED_MTIME_NS,
        MASTER_KEY,
        WRONG_KEY,
        ContainerTestCase,
        independent_decrypt,
    )
    from tests.test_keys import KNOWN_KEY, PASS, PASS2
except ImportError:  # top-level import:  python -m unittest test_interruptions
    from test_container import (
        FIXED_MTIME_NS,
        MASTER_KEY,
        WRONG_KEY,
        ContainerTestCase,
        independent_decrypt,
    )
    from test_keys import KNOWN_KEY, PASS, PASS2

_TMP_NAME_RE = re.compile(r"^\.cloudvault-tmp-[a-z0-9_]{8}$")


def _raise_ki(*args, **kwargs):
    raise KeyboardInterrupt


def _raise_ki_recording(calls):
    def _fn(*args, **kwargs):
        calls.append(args)
        raise KeyboardInterrupt

    return _fn


def _os_error(err_no):
    return OSError(err_no, os.strerror(err_no))


class InterruptionTestCase(ContainerTestCase):
    # -- shared helpers ---------------------------------------------------

    def _create_key(self, path, passphrase=PASS, master_key=KNOWN_KEY):
        return create_key_file(
            path, passphrase, master_key=master_key, params=FAST)

    def _assert_no_tmp_files(self):
        leftovers = [
            name for name in self._names()
            if name.startswith(".cloudvault-tmp-")
        ]
        self.assertEqual(leftovers, [], f"temporary files left: {leftovers}")

    def _first_fsync_raises_ki(self):
        real_fsync = os.fsync
        state = {"called": False}

        def fsync(fd, *args, **kwargs):
            if not state["called"]:
                state["called"] = True
                raise KeyboardInterrupt
            return real_fsync(fd, *args, **kwargs)

        return fsync, state

    def _after_real_raises_ki(self, real_fn, calls):
        def _fn(*args, **kwargs):
            result = real_fn(*args, **kwargs)
            calls.append(args)
            raise KeyboardInterrupt

        return _fn

    @staticmethod
    def _fd_count():
        return len(os.listdir("/proc/self/fd"))

    # -- interruption-before-commit helpers -------------------------------

    def _encrypt_interrupt(self, kind):
        source = self._make_source(
            "interrupt-src.bin", b"interrupt hello",
            mtime_ns=FIXED_MTIME_NS)
        target = self.dir / "interrupt.cvlt"
        target.write_bytes(b"old encrypted target")
        os.chmod(target, 0o644)
        before = self._names()
        fsync_state = {"called": False}
        calls = []
        with contextlib.ExitStack() as stack:
            if kind == "write":
                stack.enter_context(
                    mock.patch("os.write", side_effect=_raise_ki))
            elif kind == "fsync":
                fsync, fsync_state = self._first_fsync_raises_ki()
                stack.enter_context(
                    mock.patch("os.fsync", side_effect=fsync))
            elif kind == "replace":
                stack.enter_context(
                    mock.patch("os.replace",
                               side_effect=_raise_ki_recording(calls)))
            else:  # pragma: no cover - guard against typos
                raise AssertionError(f"unknown interrupt kind {kind!r}")
            with self.assertRaises(KeyboardInterrupt):
                encrypt_file(source, target, MASTER_KEY, "interrupt.bin")
        if kind == "fsync":
            self.assertTrue(fsync_state["called"],
                            "patched os.fsync was never called")
        if kind == "replace":
            self.assertTrue(calls, "patched os.replace was never called")
        self.assertEqual(target.read_bytes(), b"old encrypted target")
        self.assertEqual(self._mode(target), 0o644)
        self.assertEqual(self._names(), before)
        self._assert_no_tmp_files()

    def _decrypt_interrupt(self, kind, *, overwrite):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        out = self.dir / "interrupt-out.bin"
        if overwrite:
            out.write_bytes(b"previous contents")
            os.chmod(out, 0o644)
        before = self._names()
        fsync_state = {"called": False}
        calls = []
        with contextlib.ExitStack() as stack:
            if kind == "write":
                stack.enter_context(
                    mock.patch("os.write", side_effect=_raise_ki))
            elif kind == "fsync":
                fsync, fsync_state = self._first_fsync_raises_ki()
                stack.enter_context(
                    mock.patch("os.fsync", side_effect=fsync))
            elif kind == "replace":
                stack.enter_context(
                    mock.patch("os.replace",
                               side_effect=_raise_ki_recording(calls)))
            elif kind == "link":
                stack.enter_context(
                    mock.patch("os.link",
                               side_effect=_raise_ki_recording(calls)))
            else:  # pragma: no cover
                raise AssertionError(f"unknown interrupt kind {kind!r}")
            with self.assertRaises(KeyboardInterrupt):
                decrypt_file(target, out, MASTER_KEY, overwrite=overwrite)
        if kind == "fsync":
            self.assertTrue(fsync_state["called"],
                            "patched os.fsync was never called")
        if kind in ("replace", "link"):
            self.assertTrue(calls,
                            f"patched os.{kind} was never called")
        if overwrite:
            self.assertEqual(out.read_bytes(), b"previous contents")
            self.assertEqual(self._mode(out), 0o644)
        else:
            self.assertFalse(out.exists())
        self.assertEqual(self._names(), before)
        self._assert_no_tmp_files()

    def _change_interrupt(self, kind):
        path = self.dir / "interrupt.json"
        key = self._create_key(path)
        before_bytes = path.read_bytes()
        before = self._names()
        fsync_state = {"called": False}
        calls = []
        with contextlib.ExitStack() as stack:
            if kind == "write":
                stack.enter_context(
                    mock.patch("os.write", side_effect=_raise_ki))
            elif kind == "fsync":
                fsync, fsync_state = self._first_fsync_raises_ki()
                stack.enter_context(
                    mock.patch("os.fsync", side_effect=fsync))
            elif kind == "replace":
                stack.enter_context(
                    mock.patch("os.replace",
                               side_effect=_raise_ki_recording(calls)))
            else:  # pragma: no cover
                raise AssertionError(f"unknown interrupt kind {kind!r}")
            with self.assertRaises(KeyboardInterrupt):
                change_passphrase(path, PASS, PASS2, params=FAST)
        if kind == "fsync":
            self.assertTrue(fsync_state["called"],
                            "patched os.fsync was never called")
        if kind == "replace":
            self.assertTrue(calls, "patched os.replace was never called")
        self.assertEqual(path.read_bytes(), before_bytes)
        self.assertEqual(load_key_file(path, PASS), key)
        with self.assertRaises(KeyFileError):
            load_key_file(path, PASS2)
        self.assertEqual(self._names(), before)
        self._assert_no_tmp_files()

    def _create_interrupt(self, kind):
        path = self.dir / "interrupt.json"
        self.assertFalse(path.exists())
        fsync_state = {"called": False}
        with contextlib.ExitStack() as stack:
            if kind == "write":
                stack.enter_context(
                    mock.patch("os.write", side_effect=_raise_ki))
            elif kind == "fsync":
                fsync, fsync_state = self._first_fsync_raises_ki()
                stack.enter_context(
                    mock.patch("os.fsync", side_effect=fsync))
            else:  # pragma: no cover
                raise AssertionError(f"unknown interrupt kind {kind!r}")
            with self.assertRaises(KeyboardInterrupt):
                self._create_key(path)
        if kind == "fsync":
            self.assertTrue(fsync_state["called"],
                            "patched os.fsync was never called")
        self.assertFalse(path.exists())
        self.assertEqual(self._names(), [])
        self._assert_no_tmp_files()


# ---------------------------------------------------------------------------
# 1. Interruption before the commit point leaves the target as it was.
# ---------------------------------------------------------------------------

class TestInterruptBeforeCommit(InterruptionTestCase):
    def test_encrypt_write_interrupt(self):
        self._encrypt_interrupt("write")

    def test_encrypt_first_fsync_interrupt(self):
        self._encrypt_interrupt("fsync")

    def test_encrypt_replace_interrupt(self):
        self._encrypt_interrupt("replace")

    def test_decrypt_overwrite_write_interrupt(self):
        self._decrypt_interrupt("write", overwrite=True)

    def test_decrypt_overwrite_first_fsync_interrupt(self):
        self._decrypt_interrupt("fsync", overwrite=True)

    def test_decrypt_overwrite_replace_interrupt(self):
        self._decrypt_interrupt("replace", overwrite=True)

    def test_decrypt_no_overwrite_write_interrupt(self):
        self._decrypt_interrupt("write", overwrite=False)

    def test_decrypt_no_overwrite_first_fsync_interrupt(self):
        self._decrypt_interrupt("fsync", overwrite=False)

    def test_decrypt_no_overwrite_link_interrupt(self):
        self._decrypt_interrupt("link", overwrite=False)

    def test_change_write_interrupt(self):
        self._change_interrupt("write")

    def test_change_first_fsync_interrupt(self):
        self._change_interrupt("fsync")

    def test_change_replace_interrupt(self):
        self._change_interrupt("replace")

    def test_create_write_interrupt(self):
        self._create_interrupt("write")

    def test_create_first_fsync_interrupt(self):
        self._create_interrupt("fsync")

    def test_create_replace_or_link_interrupt(self):
        # create_key_file may write directly with O_EXCL (DESIGN: a
        # crash can leave an incomplete key file) and never call
        # os.replace/os.link, or may commit through one of them.
        # Either way an interruption before the commit must leave no
        # key file behind; if neither is used the call must succeed
        # completely.
        path = self.dir / "interrupt.json"
        calls = []
        interrupted = False
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch(
                "os.replace", side_effect=_raise_ki_recording(calls)))
            stack.enter_context(mock.patch(
                "os.link", side_effect=_raise_ki_recording(calls)))
            try:
                result = self._create_key(path)
            except KeyboardInterrupt:
                interrupted = True
                result = None
        if calls:
            self.assertTrue(interrupted)
            self.assertFalse(path.exists())
            self.assertEqual(self._names(), [])
            self._assert_no_tmp_files()
        else:
            self.assertFalse(interrupted)
            self.assertEqual(result, KNOWN_KEY)
            self.assertEqual(load_key_file(path, PASS), KNOWN_KEY)
            self.assertEqual(self._names(), [path.name])


# ---------------------------------------------------------------------------
# 2. Interruption after the real commit leaves the new target complete.
# ---------------------------------------------------------------------------

class TestInterruptAfterCommit(InterruptionTestCase):
    def test_encrypt_replace_after_real(self):
        source = self._make_source(
            "after-src.bin", b"after commit hello", mtime_ns=FIXED_MTIME_NS)
        target = self.dir / "after.cvlt"
        target.write_bytes(b"old encrypted target")
        calls = []
        with mock.patch("os.replace",
                        side_effect=self._after_real_raises_ki(
                            os.replace, calls)):
            with self.assertRaises(KeyboardInterrupt):
                encrypt_file(source, target, MASTER_KEY, "after.bin")
        self.assertTrue(calls, "patched os.replace was never called")
        _, plain = independent_decrypt(target.read_bytes(), MASTER_KEY)
        self.assertEqual(plain, b"after commit hello")
        self.assertEqual(self._names(), ["after-src.bin", "after.cvlt"])
        self._assert_no_tmp_files()

    def test_decrypt_overwrite_replace_after_real(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        out = self.dir / "after-out.bin"
        out.write_bytes(b"previous contents")
        calls = []
        with mock.patch("os.replace",
                        side_effect=self._after_real_raises_ki(
                            os.replace, calls)):
            with self.assertRaises(KeyboardInterrupt):
                decrypt_file(target, out, MASTER_KEY, overwrite=True)
        self.assertTrue(calls, "patched os.replace was never called")
        self.assertEqual(out.read_bytes(), b"secret")
        self.assertEqual(os.stat(out).st_mtime_ns, FIXED_MTIME_NS)
        self.assertEqual(self._mode(out), 0o600)
        self.assertEqual(self._names(),
                         ["after-out.bin", "encrypted.cvlt", "source.bin"])
        self._assert_no_tmp_files()

    def test_decrypt_no_overwrite_link_after_real(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        out = self.dir / "after-out.bin"
        calls = []
        with mock.patch("os.link",
                        side_effect=self._after_real_raises_ki(
                            os.link, calls)):
            with self.assertRaises(KeyboardInterrupt):
                decrypt_file(target, out, MASTER_KEY)
        self.assertTrue(calls, "patched os.link was never called")
        self.assertEqual(out.read_bytes(), b"secret")
        self.assertEqual(os.stat(out).st_mtime_ns, FIXED_MTIME_NS)
        self.assertEqual(self._mode(out), 0o600)
        self.assertEqual(self._names(),
                         ["after-out.bin", "encrypted.cvlt", "source.bin"])
        self._assert_no_tmp_files()

    def test_change_replace_after_real(self):
        path = self.dir / "after.json"
        key = self._create_key(path)
        calls = []
        with mock.patch("os.replace",
                        side_effect=self._after_real_raises_ki(
                            os.replace, calls)):
            with self.assertRaises(KeyboardInterrupt):
                change_passphrase(path, PASS, PASS2, params=FAST)
        self.assertTrue(calls, "patched os.replace was never called")
        self.assertEqual(load_key_file(path, PASS2), key)
        with self.assertRaises(KeyFileError):
            load_key_file(path, PASS)
        self.assertEqual(self._names(), [path.name])
        self._assert_no_tmp_files()

    def test_create_replace_or_link_after_real(self):
        # As in the before-commit case, create_key_file may or may
        # not commit through os.replace/os.link.  If it does, an
        # interruption right after the real call must still leave a
        # complete, loadable key file and no temporary file.
        path = self.dir / "after.json"
        calls = []
        interrupted = False
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch(
                "os.replace",
                side_effect=self._after_real_raises_ki(os.replace, calls)))
            stack.enter_context(mock.patch(
                "os.link",
                side_effect=self._after_real_raises_ki(os.link, calls)))
            try:
                result = self._create_key(path)
            except KeyboardInterrupt:
                interrupted = True
                result = None
        if calls:
            self.assertTrue(interrupted)
            self.assertEqual(load_key_file(path, PASS), KNOWN_KEY)
            self.assertEqual(self._names(), [path.name])
            self._assert_no_tmp_files()
        else:
            self.assertFalse(interrupted)
            self.assertEqual(result, KNOWN_KEY)
            self.assertEqual(load_key_file(path, PASS), KNOWN_KEY)
            self.assertEqual(self._names(), [path.name])


# ---------------------------------------------------------------------------
# 3./4. Fallback when hard links are unavailable.
# ---------------------------------------------------------------------------

class TestNoHardLinks(InterruptionTestCase):
    def _fail_link(self, err_no, calls):
        def _fn(*args, **kwargs):
            calls.append(args)
            raise _os_error(err_no)

        return _fn

    def test_link_fallback_errnos_restore_without_overwrite(self):
        for err_no in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS,
                       errno.EMLINK):
            with self.subTest(err_no=err_no):
                _, target, _ = self._encrypt(
                    b"secret", "secret.bin",
                    source_name=f"fb-{err_no}-src.bin",
                    target_name=f"fb-{err_no}.cvlt")
                out = self.dir / f"fb-{err_no}-out.bin"
                calls = []
                with mock.patch("os.link",
                                side_effect=self._fail_link(err_no, calls)):
                    metadata = decrypt_file(target, out, MASTER_KEY)
                self.assertTrue(calls, "decrypt_file did not try os.link")
                self.assertEqual(metadata.path, "secret.bin")
                self.assertEqual(out.read_bytes(), b"secret")
                self.assertEqual(os.stat(out).st_mtime_ns, FIXED_MTIME_NS)
                self.assertEqual(self._mode(out), 0o600)
                self.assertEqual(
                    [n for n in self._names()
                         if not n.startswith("fb-")
                         or n.startswith((f"fb-{err_no}-", f"fb-{err_no}."))],
                    sorted([f"fb-{err_no}-src.bin", f"fb-{err_no}.cvlt",
                            f"fb-{err_no}-out.bin"]))
                self._assert_no_tmp_files()

    def test_link_eio_propagates_and_creates_no_target(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        out = self.dir / "eio-out.bin"
        calls = []
        with mock.patch("os.link",
                        side_effect=self._fail_link(errno.EIO, calls)):
            with self.assertRaises(OSError) as caught:
                decrypt_file(target, out, MASTER_KEY)
        self.assertEqual(caught.exception.errno, errno.EIO)
        self.assertTrue(calls, "decrypt_file did not try os.link")
        self.assertFalse(out.exists())
        self.assertEqual(self._names(), ["encrypted.cvlt", "source.bin"])
        self._assert_no_tmp_files()

    def test_link_fallback_race_target_appears(self):
        # Another program creates the target between the link attempt
        # and the O_EXCL reservation: FileExistsError, untouched.
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        out = self.dir / "race-out.bin"
        calls = []

        def link_race(src, dst, *args, **kwargs):
            calls.append((src, dst))
            Path(dst).write_bytes(b"other program content")
            raise _os_error(errno.EPERM)

        with mock.patch("os.link", side_effect=link_race):
            with self.assertRaises(FileExistsError):
                decrypt_file(target, out, MASTER_KEY)
        self.assertTrue(calls, "decrypt_file did not try os.link")
        self.assertEqual(out.read_bytes(), b"other program content")
        self.assertEqual(self._names(),
                         ["encrypted.cvlt", "race-out.bin", "source.bin"])
        self._assert_no_tmp_files()

    def test_replace_fallback_race_reserved_target_swapped(self):
        # The reserved empty target is swapped for another program's
        # file and os.replace then fails: the other file must not be
        # removed by the reserved-file cleanup.
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        out = self.dir / "swapped-out.bin"
        link_calls = []
        replace_calls = []

        def fail_link(*args, **kwargs):
            link_calls.append(args)
            raise _os_error(errno.EPERM)

        def replace_swaps(src, dst, *args, **kwargs):
            replace_calls.append((src, dst))
            Path(dst).unlink()
            Path(dst).write_bytes(b"other program replacement")
            raise _os_error(errno.EIO)

        with mock.patch("os.link", side_effect=fail_link), \
                mock.patch("os.replace", side_effect=replace_swaps):
            with self.assertRaises(OSError) as caught:
                decrypt_file(target, out, MASTER_KEY)
        self.assertEqual(caught.exception.errno, errno.EIO)
        self.assertTrue(link_calls, "decrypt_file did not try os.link")
        self.assertTrue(replace_calls, "fallback did not try os.replace")
        self.assertEqual(out.read_bytes(), b"other program replacement")
        self.assertEqual(
            self._names(),
            ["encrypted.cvlt", "source.bin", "swapped-out.bin"])
        self._assert_no_tmp_files()


# ---------------------------------------------------------------------------
# 5. Real SIGINT during the no-hard-link reservation.
# ---------------------------------------------------------------------------

class TestRealSigintFallback(InterruptionTestCase):
    def test_sigint_after_excl_reservation(self):
        # A program started in the background ignores SIGINT.
        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(
            signal.SIGINT, signal.default_int_handler))
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        out = self.dir / "sigint-out.bin"
        real_open = os.open
        fired = []

        def open_and_kill(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if (not fired and (flags & os.O_CREAT)
                    and (flags & os.O_EXCL)
                    and os.fsdecode(path) == str(out)):
                fired.append(True)
                os.kill(os.getpid(), signal.SIGINT)
            return fd

        def fail_link(*args, **kwargs):
            raise _os_error(errno.EPERM)

        with mock.patch("os.open", side_effect=open_and_kill), \
                mock.patch("os.link", side_effect=fail_link):
            with self.assertRaises(KeyboardInterrupt):
                decrypt_file(target, out, MASTER_KEY)
        self.assertTrue(fired,
                        "no O_EXCL open of the target was observed")
        if out.exists():
            # Complete, never empty.
            self.assertEqual(out.read_bytes(), b"secret")
            self.assertGreater(len(out.read_bytes()), 0)
            self.assertEqual(self._mode(out), 0o600)
        self._assert_no_tmp_files()


# ---------------------------------------------------------------------------
# 6. Temporary file names and location.
# ---------------------------------------------------------------------------

class TestTempFileNames(InterruptionTestCase):
    def _record_mkstemp(self, expected_parent):
        records = []
        real_mkstemp = tempfile.mkstemp

        def recording(*args, **kwargs):
            fd, path = real_mkstemp(*args, **kwargs)
            records.append(path)
            return fd, path

        return recording, records, expected_parent

    def _assert_records(self, records, expected_parent):
        self.assertTrue(records, "tempfile.mkstemp was never called")
        for path in records:
            self.assertTrue(
                _TMP_NAME_RE.fullmatch(Path(path).name),
                f"bad temporary file name {path!r}")
            self.assertEqual(Path(path).parent, expected_parent,
                             f"temporary file {path!r} is not in "
                             f"{expected_parent}")

    def test_mkstemp_names_encrypt(self):
        subdir = self.dir / "enc-sub"
        subdir.mkdir()
        source = self._make_source(
            "enc-sub/plain.bin", b"hello", mtime_ns=FIXED_MTIME_NS)
        target = subdir / "out.cvlt"
        recording, records, _ = self._record_mkstemp(subdir)
        with mock.patch("tempfile.mkstemp", side_effect=recording):
            encrypt_file(source, target, MASTER_KEY, "enc-sub/plain.bin")
        self._assert_records(records, subdir)
        self._assert_no_tmp_files()

    def test_mkstemp_names_decrypt(self):
        subdir = self.dir / "dec-sub"
        subdir.mkdir()
        _, target, _ = self._encrypt(
            b"secret", "secret.bin", source_name="dec-sub/src.bin",
            target_name="dec-sub/enc.cvlt")
        out = subdir / "out.bin"
        recording, records, _ = self._record_mkstemp(subdir)
        with mock.patch("tempfile.mkstemp", side_effect=recording):
            decrypt_file(target, out, MASTER_KEY)
        self._assert_records(records, subdir)
        self.assertEqual(out.read_bytes(), b"secret")
        self._assert_no_tmp_files()

    def test_mkstemp_names_change_passphrase(self):
        subdir = self.dir / "chg-sub"
        subdir.mkdir()
        path = subdir / "key.json"
        key = self._create_key(path)
        recording, records, _ = self._record_mkstemp(subdir)
        with mock.patch("tempfile.mkstemp", side_effect=recording):
            change_passphrase(path, PASS, PASS2, params=FAST)
        self._assert_records(records, subdir)
        self.assertEqual(load_key_file(path, PASS2), key)
        self._assert_no_tmp_files()


# ---------------------------------------------------------------------------
# 7. No descriptor stays open, over 30 rounds of each operation.
# ---------------------------------------------------------------------------

class TestNoDescriptorLeaks(InterruptionTestCase):
    def _assert_fd_stable(self, operation, rounds=30):
        try:
            before = self._fd_count()
        except OSError:
            self.skipTest("/proc/self/fd is not available")
        for index in range(rounds):
            with self.subTest(round=index):
                operation(index)
        self.assertEqual(self._fd_count(), before)

    def test_encrypt_success_no_fd_leak(self):
        source = self._make_source(
            "fd-src.bin", b"hello", mtime_ns=FIXED_MTIME_NS)

        def _op(index):
            encrypt_file(source, self.dir / f"fd-enc-{index}.cvlt",
                         MASTER_KEY, "fd.bin")

        self._assert_fd_stable(_op)

    def test_decrypt_success_no_fd_leak(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")

        def _op(index):
            out = self.dir / f"fd-out-{index}.bin"
            decrypt_file(target, out, MASTER_KEY)
            self.assertEqual(out.read_bytes(), b"secret")

        self._assert_fd_stable(_op)

    def test_decrypt_wrong_key_no_fd_leak(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")

        def _op(index):
            with self.assertRaises(TamperedError):
                decrypt_file(target, self.dir / f"fd-bad-{index}.bin",
                             WRONG_KEY)

        self._assert_fd_stable(_op)

    def test_decrypt_existing_target_no_fd_leak(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        out = self.dir / "fd-existing.bin"
        out.write_bytes(b"do not touch me")

        def _op(_index):
            with self.assertRaises(FileExistsError):
                decrypt_file(target, out, MASTER_KEY)
            self.assertEqual(out.read_bytes(), b"do not touch me")

        self._assert_fd_stable(_op)

    def test_decrypt_enospc_no_fd_leak(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")

        def _op(index):
            out = self.dir / f"fd-enospc-{index}.bin"

            def fail_write(*args, **kwargs):
                raise _os_error(errno.ENOSPC)

            with mock.patch("os.write", side_effect=fail_write):
                with self.assertRaises(OSError) as caught:
                    decrypt_file(target, out, MASTER_KEY)
            self.assertEqual(caught.exception.errno, errno.ENOSPC)
            self.assertFalse(out.exists())

        self._assert_fd_stable(_op)

    def test_encrypt_enospc_no_fd_leak(self):
        source = self._make_source("fd-enospc-src.bin", b"hello")

        def _op(index):
            target = self.dir / f"fd-enospc-enc-{index}.cvlt"

            def fail_write(*args, **kwargs):
                raise _os_error(errno.ENOSPC)

            with mock.patch("os.write", side_effect=fail_write):
                with self.assertRaises(OSError) as caught:
                    encrypt_file(source, target, MASTER_KEY, "fd.bin")
            self.assertEqual(caught.exception.errno, errno.ENOSPC)
            self.assertFalse(target.exists())

        self._assert_fd_stable(_op)

    def test_change_passphrase_success_no_fd_leak(self):
        path = self.dir / "fd-change.json"
        key = self._create_key(path)
        state = {"old": PASS, "new": PASS2}

        def _op(_index):
            change_passphrase(path, state["old"], state["new"],
                              params=FAST)
            state["old"], state["new"] = state["new"], state["old"]

        self._assert_fd_stable(_op)
        self.assertEqual(load_key_file(path, state["old"]), key)

    def test_change_passphrase_enospc_no_fd_leak(self):
        path = self.dir / "fd-change-enospc.json"
        key = self._create_key(path)

        def _op(_index):
            def fail_write(*args, **kwargs):
                raise _os_error(errno.ENOSPC)

            with mock.patch("os.write", side_effect=fail_write):
                with self.assertRaises(OSError) as caught:
                    change_passphrase(path, PASS, PASS2, params=FAST)
            self.assertEqual(caught.exception.errno, errno.ENOSPC)

        self._assert_fd_stable(_op)
        self.assertEqual(load_key_file(path, PASS), key)

    def test_create_key_file_success_no_fd_leak(self):
        def _op(index):
            result = self._create_key(self.dir / f"fd-key-{index}.json")
            self.assertEqual(result, KNOWN_KEY)

        self._assert_fd_stable(_op)

    def test_create_key_file_enospc_no_fd_leak(self):
        def _op(index):
            path = self.dir / f"fd-key-enospc-{index}.json"

            def fail_write(*args, **kwargs):
                raise _os_error(errno.ENOSPC)

            with mock.patch("os.write", side_effect=fail_write):
                with self.assertRaises(OSError) as caught:
                    self._create_key(path)
            self.assertEqual(caught.exception.errno, errno.ENOSPC)
            self.assertFalse(path.exists())

        self._assert_fd_stable(_op)

    def test_create_key_file_existing_no_fd_leak(self):
        path = self.dir / "fd-key-existing.json"
        self._create_key(path)

        def _op(_index):
            with self.assertRaises(FileExistsError):
                self._create_key(path)

        self._assert_fd_stable(_op)


# ---------------------------------------------------------------------------
# 8. Modification time ordering and os.utime failures.
# ---------------------------------------------------------------------------

class TestMtimeOrderingAndUtimeErrors(InterruptionTestCase):
    def test_utime_before_first_file_fsync(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        out = self.dir / "utime-out.bin"
        events = []
        real_utime = os.utime
        real_fsync = os.fsync

        def utime(*args, **kwargs):
            events.append("utime")
            return real_utime(*args, **kwargs)

        def fsync(fd, *args, **kwargs):
            kind = "fsync_dir" if stat.S_ISDIR(os.fstat(fd).st_mode) \
                else "fsync_file"
            events.append(kind)
            return real_fsync(fd, *args, **kwargs)

        with mock.patch("os.utime", side_effect=utime), \
                mock.patch("os.fsync", side_effect=fsync):
            decrypt_file(target, out, MASTER_KEY)
        self.assertEqual(out.read_bytes(), b"secret")
        self.assertIn("utime", events)
        self.assertIn("fsync_file", events)
        self.assertLess(events.index("utime"),
                        events.index("fsync_file"),
                        f"utime must precede the first file fsync: {events}")

    def test_utime_ignored_errnos_still_restore_content(self):
        for err_no in (errno.EPERM, errno.EINVAL, errno.ENOSYS,
                       errno.EOPNOTSUPP):
            with self.subTest(err_no=err_no):
                _, target, _ = self._encrypt(
                    b"secret", "secret.bin",
                    source_name=f"ut-{err_no}-src.bin",
                    target_name=f"ut-{err_no}.cvlt")
                out = self.dir / f"ut-{err_no}-out.bin"

                def fail_utime(*args, _err=err_no, **kwargs):
                    raise _os_error(_err)

                with mock.patch("os.utime", side_effect=fail_utime):
                    decrypt_file(target, out, MASTER_KEY)
                self.assertEqual(out.read_bytes(), b"secret")
                self._assert_no_tmp_files()

    def test_utime_eio_is_error_and_creates_no_target(self):
        _, target, _ = self._encrypt(b"secret", "secret.bin")
        out = self.dir / "utime-eio-out.bin"
        before = self._names()

        def fail_utime(*args, **kwargs):
            raise _os_error(errno.EIO)

        with mock.patch("os.utime", side_effect=fail_utime):
            with self.assertRaises(OSError) as caught:
                decrypt_file(target, out, MASTER_KEY)
        self.assertEqual(caught.exception.errno, errno.EIO)
        self.assertFalse(out.exists())
        self.assertEqual(self._names(), before)
        self._assert_no_tmp_files()


# ---------------------------------------------------------------------------
# 9. Folder sync failures and an unopenable folder.
# ---------------------------------------------------------------------------

class TestFolderSync(InterruptionTestCase):
    def _fsync_dir_failing(self, err_no, records):
        real_fsync = os.fsync

        def fsync(fd, *args, **kwargs):
            is_dir = stat.S_ISDIR(os.fstat(fd).st_mode)
            result = real_fsync(fd, *args, **kwargs)
            if is_dir:
                records.append(True)
                raise _os_error(err_no)
            return result

        return fsync

    def test_folder_fsync_ignored_errnos_for_all_functions(self):
        for err_no in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
            with self.subTest(err_no=err_no, function="encrypt"):
                records = []
                source = self._make_source(
                    f"fs-{err_no}-src.bin", b"hello",
                    mtime_ns=FIXED_MTIME_NS)
                target = self.dir / f"fs-{err_no}.cvlt"
                with mock.patch(
                        "os.fsync",
                        side_effect=self._fsync_dir_failing(err_no, records)):
                    encrypt_file(source, target, MASTER_KEY, "fs.bin")
                self.assertTrue(records, "no folder fsync was attempted")
                _, plain = independent_decrypt(target.read_bytes(),
                                               MASTER_KEY)
                self.assertEqual(plain, b"hello")

            with self.subTest(err_no=err_no, function="decrypt"):
                _, target, _ = self._encrypt(
                    b"secret", "secret.bin",
                    source_name=f"fsd-{err_no}-src.bin",
                    target_name=f"fsd-{err_no}.cvlt")
                out = self.dir / f"fsd-{err_no}-out.bin"
                records = []
                with mock.patch(
                        "os.fsync",
                        side_effect=self._fsync_dir_failing(err_no, records)):
                    decrypt_file(target, out, MASTER_KEY)
                self.assertTrue(records, "no folder fsync was attempted")
                self.assertEqual(out.read_bytes(), b"secret")

            with self.subTest(err_no=err_no, function="change_passphrase"):
                path = self.dir / f"fsc-{err_no}.json"
                key = self._create_key(path)
                records = []
                with mock.patch(
                        "os.fsync",
                        side_effect=self._fsync_dir_failing(err_no, records)):
                    change_passphrase(path, PASS, PASS2, params=FAST)
                self.assertTrue(records, "no folder fsync was attempted")
                self.assertEqual(load_key_file(path, PASS2), key)

            with self.subTest(err_no=err_no, function="create_key_file"):
                path = self.dir / f"fsn-{err_no}.json"
                records = []
                with mock.patch(
                        "os.fsync",
                        side_effect=self._fsync_dir_failing(err_no, records)):
                    result = self._create_key(path)
                self.assertTrue(records, "no folder fsync was attempted")
                self.assertEqual(result, KNOWN_KEY)
                self.assertEqual(load_key_file(path, PASS), KNOWN_KEY)

    def _open_folder_eacces(self, folder, records):
        real_open = os.open
        folder_str = str(folder)

        def open_folder(path, flags, *args, **kwargs):
            if os.fsdecode(path) == folder_str:
                records.append(path)
                raise PermissionError(errno.EACCES,
                                      "Permission denied")
            return real_open(path, flags, *args, **kwargs)

        return open_folder

    def test_folder_open_eacces_changes_nothing(self):
        # encrypt_file: pre-existing target survives.
        with self.subTest(function="encrypt"):
            source = self._make_source(
                "fo-src.bin", b"hello", mtime_ns=FIXED_MTIME_NS)
            target = self.dir / "fo.cvlt"
            target.write_bytes(b"old encrypted target")
            before = self._names()
            records = []
            with mock.patch(
                    "os.open",
                    side_effect=self._open_folder_eacces(self.dir, records)):
                with self.assertRaises(OSError) as caught:
                    encrypt_file(source, target, MASTER_KEY, "fo.bin")
            self.assertEqual(caught.exception.errno, errno.EACCES)
            self.assertTrue(records, "folder was never opened")
            self.assertEqual(target.read_bytes(), b"old encrypted target")
            self.assertEqual(self._names(), before)
            self._assert_no_tmp_files()

        # decrypt_file: no target is created.
        with self.subTest(function="decrypt"):
            _, target, _ = self._encrypt(b"secret", "secret.bin")
            out = self.dir / "fo-out.bin"
            before = self._names()
            records = []
            with mock.patch(
                    "os.open",
                    side_effect=self._open_folder_eacces(self.dir, records)):
                with self.assertRaises(OSError) as caught:
                    decrypt_file(target, out, MASTER_KEY)
            self.assertEqual(caught.exception.errno, errno.EACCES)
            self.assertTrue(records, "folder was never opened")
            self.assertFalse(out.exists())
            self.assertEqual(self._names(), before)
            self._assert_no_tmp_files()

        # change_passphrase: old key file survives byte for byte.
        with self.subTest(function="change_passphrase"):
            path = self.dir / "fo-change.json"
            key = self._create_key(path)
            before_bytes = path.read_bytes()
            before = self._names()
            records = []
            with mock.patch(
                    "os.open",
                    side_effect=self._open_folder_eacces(self.dir, records)):
                with self.assertRaises(OSError) as caught:
                    change_passphrase(path, PASS, PASS2, params=FAST)
            self.assertEqual(caught.exception.errno, errno.EACCES)
            self.assertTrue(records, "folder was never opened")
            self.assertEqual(path.read_bytes(), before_bytes)
            self.assertEqual(load_key_file(path, PASS), key)
            self.assertEqual(self._names(), before)
            self._assert_no_tmp_files()

        # create_key_file: no new key file appears.
        with self.subTest(function="create_key_file"):
            path = self.dir / "fo-create.json"
            before = self._names()
            records = []
            with mock.patch(
                    "os.open",
                    side_effect=self._open_folder_eacces(self.dir, records)):
                with self.assertRaises(OSError) as caught:
                    self._create_key(path)
            self.assertEqual(caught.exception.errno, errno.EACCES)
            self.assertTrue(records, "folder was never opened")
            self.assertFalse(path.exists())
            self.assertEqual(self._names(), before)
            self._assert_no_tmp_files()


if __name__ == "__main__":
    unittest.main()
