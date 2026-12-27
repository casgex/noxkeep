"""Regression tests for fixes in the encryption core.

The behaviours covered here are the ones described for the core fixes:
coarse filesystem timestamps, ``..`` after a symbolic link, Ctrl-C while
a temporary file is being made, ``hold_interrupts``, stored paths with
surrogate characters, and ``vault_id``.

Everything runs in a ``tempfile.TemporaryDirectory`` and uses the fast
KDF parameters, never the production defaults.
"""

import json
import os
import re
import signal
import tempfile
import time
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from cloudvault._files import hold_interrupts
from cloudvault.container import decrypt_file, encrypt_file
from cloudvault.errors import SourceChangedError, UnsafePathError
from cloudvault.keys import (
    KdfParams,
    change_passphrase,
    create_key_file,
    load_key_file,
    vault_id,
)

MASTER_KEY = bytes(range(32))
FAST_PARAMS = KdfParams(memory_kib=64, iterations=1, lanes=1)
HEX32 = re.compile(r"^[0-9a-f]{32}$")
TMP_PREFIX = ".cloudvault-tmp-"
OLD_PASSPHRASE = "test-passphrase-123"
NEW_PASSPHRASE = "new-passphrase-456"


class CoreFixesTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    # -- helpers ---------------------------------------------------------

    def write_file(self, path, data):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def assert_no_temp_files(self, base=None):
        base = self.root if base is None else Path(base)
        leftovers = []
        for dirpath, _dirnames, filenames in os.walk(base):
            for name in filenames:
                if name.startswith(TMP_PREFIX):
                    leftovers.append(os.path.join(dirpath, name))
        self.assertEqual(leftovers, [])

    def decrypt_and_check(self, encrypted, expected):
        decoded = self.root / ("decoded-" + Path(encrypted).name)
        decoded.unlink(missing_ok=True)
        decrypt_file(encrypted, decoded, MASTER_KEY)
        self.assertEqual(decoded.read_bytes(), expected)
        return decoded

    def make_symlink_layout(self):
        """Return (real, real/deep, other) with other/link -> real/deep."""
        real = self.root / "real"
        deep = real / "deep"
        deep.mkdir(parents=True)
        other = self.root / "other"
        other.mkdir()
        os.symlink(deep, other / "link")
        return real, deep, other

    @contextmanager
    def record_mkstemps(self):
        """Patch tempfile.mkstemp, recording every name it returns."""
        recorded = []
        real_mkstemp = tempfile.mkstemp

        def recording(*args, **kwargs):
            fd, name = real_mkstemp(*args, **kwargs)
            recorded.append(name)
            return fd, name

        with patch("tempfile.mkstemp", recording):
            yield recorded

    @contextmanager
    def interrupting_mkstemps(self):
        """Patch tempfile.mkstemp to raise SIGINT after creating a file."""
        real_mkstemp = tempfile.mkstemp

        def interrupting(*args, **kwargs):
            fd, name = real_mkstemp(*args, **kwargs)
            signal.raise_signal(signal.SIGINT)
            return fd, name

        with patch("tempfile.mkstemp", interrupting):
            yield

    @contextmanager
    def interrupting_key_open(self, path):
        """Patch cloudvault.keys.os.open to raise SIGINT on first open
        of *path* (right after the key file is created)."""
        triggered = []
        real_open = os.open
        wanted = os.fspath(path)

        def interrupting_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            if not triggered and args:
                try:
                    actual = os.fspath(args[0])
                except (TypeError, ValueError):
                    actual = None
                if actual == wanted:
                    triggered.append(True)
                    signal.raise_signal(signal.SIGINT)
            return fd

        with patch("cloudvault.keys.os.open", interrupting_open):
            yield triggered

    def assert_temps_in(self, recorded, expected_folder):
        self.assertTrue(recorded, "expected at least one temporary file")
        for name in recorded:
            self.assertEqual(
                os.path.realpath(os.path.dirname(name)),
                os.path.realpath(expected_folder),
                f"temporary file {name} was not made in {expected_folder}",
            )


class CoarseTimeTestCase(CoreFixesTestCase):
    """encrypt_file must not trust a coarse (whole-second) ctime."""

    def _whole_second_now(self, offset_seconds):
        base = (time.time_ns() // 1_000_000_000) * 1_000_000_000
        return base + offset_seconds * 1_000_000_000

    def _encrypt_with_fake_ctime(self, ctime_ns, change=None):
        """Encrypt one file with fstat reporting *ctime_ns* for the source.

        The wrapper reports the real values for every other descriptor
        and for the source inode returns a SimpleNamespace with the
        (mutable) fake size/mtime/ctime.  ``change``, if given, is
        called with that state dict from the fake sleep, so the second
        fstat sees different values.
        """
        source = self.write_file(self.root / "source.txt", b"coarse time data")
        target = self.root / "out.cvlt"
        real_stat = os.stat(source)
        state = {
            "st_size": real_stat.st_size,
            "st_mtime_ns": real_stat.st_mtime_ns,
            "st_ctime_ns": ctime_ns,
        }
        sleep_calls = []
        source_fstat_calls = []

        def fake_sleep(seconds):
            sleep_calls.append(seconds)
            if change is not None:
                change(state)

        real_fstat = os.fstat

        def fake_fstat(fd):
            real_result = real_fstat(fd)
            if (real_result.st_dev, real_result.st_ino) == (
                real_stat.st_dev,
                real_stat.st_ino,
            ):
                source_fstat_calls.append(fd)
                return types.SimpleNamespace(
                    st_mode=real_result.st_mode,
                    st_dev=real_result.st_dev,
                    st_ino=real_result.st_ino,
                    st_size=state["st_size"],
                    st_mtime_ns=state["st_mtime_ns"],
                    st_ctime_ns=state["st_ctime_ns"],
                )
            return real_result

        with patch("cloudvault.container.time.sleep", fake_sleep), patch(
            "cloudvault.container.os.fstat", fake_fstat
        ):
            encrypt_file(source, target, MASTER_KEY, "source.txt")
        return source, target, sleep_calls, source_fstat_calls

    def _assert_slept_once(self, sleep_calls):
        self.assertEqual(len(sleep_calls), 1, f"sleep calls: {sleep_calls}")
        self.assertGreaterEqual(sleep_calls[0], 0)
        self.assertLessEqual(sleep_calls[0], 2.0)

    def test_coarse_ctime_within_two_seconds_in_the_past_sleeps_and_succeeds(self):
        _source, target, sleep_calls, fstats = (
            self._encrypt_with_fake_ctime(self._whole_second_now(-1))
        )

        self._assert_slept_once(sleep_calls)
        self.assertGreaterEqual(len(fstats), 2)
        self.assertTrue(target.is_file())
        self.decrypt_and_check(target, b"coarse time data")

    def test_coarse_ctime_within_two_seconds_in_the_future_sleeps_and_succeeds(self):
        _source, target, sleep_calls, fstats = (
            self._encrypt_with_fake_ctime(self._whole_second_now(1))
        )

        self._assert_slept_once(sleep_calls)
        self.assertGreaterEqual(len(fstats), 2)
        self.assertTrue(target.is_file())
        self.decrypt_and_check(target, b"coarse time data")

    def test_ctime_changed_during_sleep_raises_and_leaves_nothing(self):
        def change(state):
            state["st_ctime_ns"] += 1_000_000_000

        with self.assertRaises(SourceChangedError):
            self._encrypt_with_fake_ctime(
                self._whole_second_now(-1), change=change
            )
        self.assertFalse((self.root / "out.cvlt").exists())
        self.assert_no_temp_files()

    def test_mtime_changed_during_sleep_raises_and_leaves_nothing(self):
        def change(state):
            state["st_mtime_ns"] += 1_000_000_000

        with self.assertRaises(SourceChangedError):
            self._encrypt_with_fake_ctime(
                self._whole_second_now(-1), change=change
            )
        self.assertFalse((self.root / "out.cvlt").exists())
        self.assert_no_temp_files()

    def test_size_changed_during_sleep_raises_and_leaves_nothing(self):
        def change(state):
            state["st_size"] += 1

        with self.assertRaises(SourceChangedError):
            self._encrypt_with_fake_ctime(
                self._whole_second_now(-1), change=change
            )
        self.assertFalse((self.root / "out.cvlt").exists())
        self.assert_no_temp_files()

    def test_coarse_ctime_older_than_two_seconds_does_not_sleep(self):
        _source, target, sleep_calls, _fstats = (
            self._encrypt_with_fake_ctime(self._whole_second_now(-3))
        )

        self.assertEqual(sleep_calls, [])
        self.assertTrue(target.is_file())
        self.decrypt_and_check(target, b"coarse time data")

    def test_coarse_ctime_more_than_two_seconds_in_the_future_does_not_sleep(self):
        _source, target, sleep_calls, _fstats = (
            self._encrypt_with_fake_ctime(self._whole_second_now(3))
        )

        self.assertEqual(sleep_calls, [])
        self.assertTrue(target.is_file())
        self.decrypt_and_check(target, b"coarse time data")


class DotDotAfterSymlinkTestCase(CoreFixesTestCase):
    """other/link/../out resolves through the link: it is real/out."""

    def test_encrypt_file_via_link_dotdot(self):
        real, _deep, other = self.make_symlink_layout()
        source = self.write_file(self.root / "plain.txt", b"symlink dotdot")

        with self.record_mkstemps() as recorded:
            encrypt_file(
                source,
                other / "link" / ".." / "out.cvlt",
                MASTER_KEY,
                "plain.txt",
            )

        self.assert_temps_in(recorded, real)
        self.assertTrue((real / "out.cvlt").is_file())
        self.assertFalse((other / "out.cvlt").exists())
        self.decrypt_and_check(real / "out.cvlt", b"symlink dotdot")

    def test_decrypt_file_via_link_dotdot(self):
        real, _deep, other = self.make_symlink_layout()
        source = self.write_file(self.root / "plain.txt", b"decrypt dotdot")
        encrypted = self.root / "encrypted.cvlt"
        encrypt_file(source, encrypted, MASTER_KEY, "plain.txt")

        with self.record_mkstemps() as recorded:
            decrypt_file(
                encrypted, other / "link" / ".." / "out.txt", MASTER_KEY
            )

        self.assert_temps_in(recorded, real)
        self.assertEqual((real / "out.txt").read_bytes(), b"decrypt dotdot")
        self.assertFalse((other / "out.txt").exists())

    def test_change_passphrase_via_link_dotdot(self):
        real, _deep, other = self.make_symlink_layout()
        key_path = real / "vault.key"
        create_key_file(key_path, OLD_PASSPHRASE, params=FAST_PARAMS)
        before = key_path.read_bytes()

        with self.record_mkstemps() as recorded:
            change_passphrase(
                other / "link" / ".." / "vault.key",
                OLD_PASSPHRASE,
                NEW_PASSPHRASE,
                params=FAST_PARAMS,
            )

        self.assert_temps_in(recorded, real)
        self.assertTrue(key_path.is_file())
        self.assertFalse((other / "vault.key").exists())
        self.assertNotEqual(key_path.read_bytes(), before)
        # The new passphrase works, the old one does not.
        load_key_file(key_path, NEW_PASSPHRASE)
        with self.assertRaises(Exception):
            load_key_file(key_path, OLD_PASSPHRASE)


class InterruptWhileMakingTempTestCase(CoreFixesTestCase):
    """Ctrl-C while the temporary file is being made cleans up."""

    def test_encrypt_file_interrupt_leaves_no_target_or_temp(self):
        source = self.write_file(self.root / "plain.txt", b"interrupt me")
        target = self.root / "out.cvlt"

        with self.interrupting_mkstemps():
            with self.assertRaises(KeyboardInterrupt):
                encrypt_file(source, target, MASTER_KEY, "plain.txt")

        self.assertFalse(target.exists())
        self.assert_no_temp_files()

    def test_encrypt_file_interrupt_keeps_existing_target(self):
        source = self.write_file(self.root / "plain.txt", b"interrupt me")
        target = self.write_file(self.root / "out.cvlt", b"sentinel")

        with self.interrupting_mkstemps():
            with self.assertRaises(KeyboardInterrupt):
                encrypt_file(source, target, MASTER_KEY, "plain.txt")

        self.assertEqual(target.read_bytes(), b"sentinel")
        self.assert_no_temp_files()

    def test_decrypt_file_interrupt_leaves_no_target_or_temp(self):
        source = self.write_file(self.root / "plain.txt", b"decrypt me")
        encrypted = self.root / "encrypted.cvlt"
        encrypt_file(source, encrypted, MASTER_KEY, "plain.txt")
        target = self.root / "out.txt"

        with self.interrupting_mkstemps():
            with self.assertRaises(KeyboardInterrupt):
                decrypt_file(encrypted, target, MASTER_KEY)

        self.assertFalse(target.exists())
        self.assert_no_temp_files()

    def test_decrypt_file_interrupt_keeps_existing_target(self):
        source = self.write_file(self.root / "plain.txt", b"decrypt me")
        encrypted = self.root / "encrypted.cvlt"
        encrypt_file(source, encrypted, MASTER_KEY, "plain.txt")
        target = self.write_file(self.root / "out.txt", b"sentinel")

        with self.interrupting_mkstemps():
            with self.assertRaises(KeyboardInterrupt):
                decrypt_file(encrypted, target, MASTER_KEY, overwrite=True)

        self.assertEqual(target.read_bytes(), b"sentinel")
        self.assert_no_temp_files()

    def test_change_passphrase_interrupt_keeps_key_file_unchanged(self):
        key_path = self.root / "vault.key"
        create_key_file(key_path, OLD_PASSPHRASE, params=FAST_PARAMS)
        before = key_path.read_bytes()

        with self.interrupting_mkstemps():
            with self.assertRaises(KeyboardInterrupt):
                change_passphrase(
                    key_path,
                    OLD_PASSPHRASE,
                    NEW_PASSPHRASE,
                    params=FAST_PARAMS,
                )

        self.assertEqual(key_path.read_bytes(), before)
        self.assert_no_temp_files()

    def test_create_key_file_interrupt_leaves_no_key_file_and_can_retry(self):
        key_path = self.root / "new.key"

        with self.interrupting_key_open(key_path) as triggered:
            with self.assertRaises(KeyboardInterrupt):
                create_key_file(
                    key_path, OLD_PASSPHRASE, params=FAST_PARAMS
                )

        self.assertTrue(triggered, "os.open wrapper was not exercised")
        self.assertFalse(key_path.exists())

        # Creating it again works.
        create_key_file(key_path, OLD_PASSPHRASE, params=FAST_PARAMS)
        self.assertTrue(key_path.is_file())
        load_key_file(key_path, OLD_PASSPHRASE)

    def test_create_key_file_existing_file_is_unchanged(self):
        path = self.write_file(self.root / "existing.key", b"keep-me")

        with self.assertRaises(FileExistsError):
            create_key_file(path, OLD_PASSPHRASE, params=FAST_PARAMS)

        self.assertEqual(path.read_bytes(), b"keep-me")

    def test_create_key_file_existing_key_file_is_unchanged(self):
        path = self.root / "vault.key"
        create_key_file(path, OLD_PASSPHRASE, params=FAST_PARAMS)
        before = path.read_bytes()

        with self.assertRaises(FileExistsError):
            create_key_file(path, NEW_PASSPHRASE, params=FAST_PARAMS)

        self.assertEqual(path.read_bytes(), before)


class HoldInterruptsTestCase(CoreFixesTestCase):
    def _current_mask(self):
        # Querying with an empty set returns the current mask unchanged.
        return signal.pthread_sigmask(signal.SIG_BLOCK, set())

    def setUp(self):
        super().setUp()
        self.old_mask = self._current_mask()
        self.addCleanup(
            signal.pthread_sigmask, signal.SIG_SETMASK, self.old_mask
        )

    def test_sigint_inside_body_is_delivered_only_after_the_body(self):
        events = []
        try:
            with hold_interrupts():
                events.append("inside")
                signal.raise_signal(signal.SIGINT)
                events.append("after-signal")
            events.append("after-with")
        except KeyboardInterrupt:
            events.append("delivered")

        self.assertEqual(
            events, ["inside", "after-signal", "delivered"]
        )
        self.assertEqual(self._current_mask(), self.old_mask)

    def test_mask_is_restored_after_normal_exit(self):
        inside_mask = None
        with hold_interrupts():
            inside_mask = self._current_mask()
        self.assertIn(signal.SIGINT, inside_mask)
        self.assertEqual(self._current_mask(), self.old_mask)

    def test_mask_is_restored_after_exception(self):
        with self.assertRaises(ValueError):
            with hold_interrupts():
                raise ValueError("boom")
        self.assertEqual(self._current_mask(), self.old_mask)


class StoredPathSurrogateTestCase(CoreFixesTestCase):
    def test_high_surrogate_pair_and_lone_high_surrogate_are_unsafe(self):
        for index, stored_path in enumerate(
            (chr(0xD83D) + chr(0xDE00), chr(0xD800))
        ):
            with self.subTest(stored_path=repr(stored_path)):
                source = self.write_file(
                    self.root / "source.txt", b"surrogate"
                )
                target = self.root / f"out-{index}.cvlt"
                with self.assertRaises(UnsafePathError):
                    encrypt_file(
                        source, target, MASTER_KEY, stored_path
                    )

    def test_low_surrogates_work(self):
        for index, stored_path in enumerate(("\udc80", "\udcff")):
            with self.subTest(stored_path=repr(stored_path)):
                source = self.write_file(
                    self.root / "source.txt", b"surrogate ok"
                )
                target = self.root / f"out-{index}.cvlt"
                encrypt_file(source, target, MASTER_KEY, stored_path)
                self.assertTrue(target.is_file())
                self.decrypt_and_check(target, b"surrogate ok")


class VaultIdTestCase(CoreFixesTestCase):
    def test_vault_id_format_and_determinism(self):
        first = vault_id(MASTER_KEY)
        self.assertRegex(first, HEX32)
        self.assertEqual(first, vault_id(MASTER_KEY))

    def test_vault_id_matches_key_file_json(self):
        key_path = self.root / "vault.key"
        create_key_file(
            key_path,
            OLD_PASSPHRASE,
            params=FAST_PARAMS,
            master_key=MASTER_KEY,
        )

        parsed = json.loads(key_path.read_text(encoding="utf-8"))
        self.assertRegex(parsed["vault_id"], HEX32)
        self.assertEqual(parsed["vault_id"], vault_id(MASTER_KEY))


if __name__ == "__main__":
    unittest.main()
