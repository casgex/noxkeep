"""Tests for several sources, several paths, and Cancel while creating."""

import fcntl
import os
from pathlib import Path
from unittest.mock import patch

import cloudvault.vault as vault_module
from cloudvault.control import Control
from cloudvault.errors import (
    CancelledError,
    RemoteError,
    UnsafePathError,
    VaultStateError,
)
from cloudvault.remote import Remote
from cloudvault.vault import create_vault, open_vault, recover_vault

from tests.test_vault import FAST_PARAMS, VaultTestCase


class SeveralSources(VaultTestCase):
    """Uploads and restores of more than one thing."""

    def make_two(self):
        """Return a folder and a file from different places."""
        folder = self.make_tree(
            self.root / "one" / "docs", {"a": b"a", "sub/b": b"bb"}
        )
        single = self.write_file(self.root / "two" / "note", b"note")
        return folder, single

    def test_one_index_for_several_sources(self):
        self.create()
        vault = self.open_it()
        folder, single = self.make_two()
        report = vault.upload([folder, str(single)])
        self.assertEqual(report.done, ["docs/a", "docs/sub/b", "note"])
        self.assertEqual(
            [e.path for e in vault.list_files()], report.done
        )
        indexes = sorted(os.listdir(self.cloud_dir / "index"))
        self.assertEqual(indexes[-1], "000000000002.cvlt")

    def test_wrong_sources_change_nothing(self):
        self.create()
        vault = self.open_it()
        folder, single = self.make_two()
        twin = self.write_file(self.root / "three" / "note", b"other")
        before = self.cloud_snapshot()
        for sources in (
            [],
            [single, twin],
            [single, single],
            [folder, self.root / "missing"],
            [single, self.vault_dir],
            [single, self.cloud_dir],
        ):
            with self.subTest(sources=sources):
                with self.assertRaises(ValueError):
                    vault.upload(sources)
                self.assertEqual(self.cloud_snapshot(), before)
        with self.assertRaises(ValueError):
            vault.upload([folder, single], stored_as="x")

    def test_error_names_the_wrong_source(self):
        self.create()
        vault = self.open_it()
        folder, single = self.make_two()
        link = self.root / "link"
        link.symlink_to(single)
        with self.assertRaisesRegex(ValueError, "link.*symbolic link"):
            vault.upload([folder, link, single])
        with self.assertRaisesRegex(ValueError, "^source must not"):
            vault.upload(link)
        with self.assertRaisesRegex(UnsafePathError, '^"/": '):
            vault.upload([single, Path("/")])

    def test_refused_operation_keeps_the_warnings(self):
        """They may belong to an operation that is still running."""
        self.create()
        vault = self.open_it()
        vault.warnings = ["old"]
        with open(self.vault_dir / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(VaultStateError):
                vault.list_files()
        self.assertEqual(vault.warnings, ["old"])
        vault.list_files()
        self.assertEqual(vault.warnings, [])

    def test_missing_state_is_explained(self):
        self.create()
        (self.vault_dir / "state.json").unlink()
        with self.assertRaisesRegex(VaultStateError, "recovery code"):
            self.open_it().list_files()

    def test_cancel_undoes_all_sources(self):
        self.create()
        vault = self.open_it()
        before = self.cloud_snapshot()

        def callback(progress):
            if progress.files_done == 2:
                control.cancel()

        control = Control(callback)
        with patch("cloudvault.control._INTERVAL", 0):
            with self.assertRaises(CancelledError):
                vault.upload(list(self.make_two()), control=control)
        self.assertEqual(self.cloud_snapshot(), before)

    def test_restore_several_paths(self):
        self.create()
        vault = self.open_it()
        vault.upload(list(self.make_two()))
        report = vault.restore(
            self.root / "out", path=["note", "docs/sub/", "docs/sub/b"]
        )
        self.assertEqual(report.done, ["docs/sub/b", "note"])
        for wrong in ([], ["note", "nothing"], ["doc"], ["docs/s"], [""]):
            with self.subTest(wrong=wrong):
                with self.assertRaises(ValueError):
                    vault.restore(self.root / "out2", path=wrong)
        self.assertFalse((self.root / "out2").exists())


class CancelCreate(VaultTestCase):
    """Cancel while a vault is made or recovered."""

    def make(self, control):
        """Create a vault in ``vault_dir``."""
        return create_vault(
            self.vault_dir,
            str(self.cloud_dir),
            self.passphrase,
            params=FAST_PARAMS,
            control=control,
        )

    def recover(self, code, control):
        """Recover the vault into another folder."""
        return recover_vault(
            self.root / "second",
            str(self.cloud_dir),
            code,
            self.passphrase,
            params=FAST_PARAMS,
            control=control,
        )

    def cancel_in(self, method, moment):
        """Cancel a Control right before or after a call of ``Remote``."""
        control = Control()
        real = getattr(Remote, method)

        def wrapper(*args, **kwargs):
            if moment == "before":
                control.cancel()
            result = real(*args, **kwargs)
            control.cancel()
            return result

        return control, patch.object(Remote, method, wrapper)

    def test_cancel_leaves_nothing(self):
        for method in ("is_empty", "upload", "download"):
            for moment in ("before", "after"):
                control, patcher = self.cancel_in(method, moment)
                with self.subTest(method=method, moment=moment):
                    with patcher, self.assertRaises(CancelledError):
                        self.make(control)
                    self.assertFalse(self.vault_dir.exists())
                    self.assertFalse(
                        any(self.cloud_snapshot().values())
                    )
        self.make(None)
        open_vault(self.vault_dir, self.passphrase).list_files()

    def test_too_late_to_cancel(self):
        control = Control()
        answers = []
        real = vault_module._write_state

        def write_state(*args):
            answers.append(control.cancel())
            real(*args)

        with patch.object(vault_module, "_write_state", write_state):
            code = self.make(control)
            self.assertEqual(answers, [False])
            control = Control()
            self.assertEqual(self.recover(code, control), [])
        self.assertEqual(answers, [False, False])
        open_vault(self.root / "second", self.passphrase).list_files()

    def test_failed_deletion_is_told(self):
        """The advice survives a cancel."""
        control, patcher = self.cancel_in("upload", "after")
        with patcher, patch.object(
            Remote, "delete", side_effect=RemoteError("no answer")
        ):
            with self.assertRaises(CancelledError) as caught:
                self.make(control)
        self.assertIn("delete index/", caught.exception.__notes__[0])

    def test_error_and_cancel_together(self):
        control = Control()

        def upload(*args):
            control.cancel()
            raise RemoteError("no answer")

        with patch.object(Remote, "upload", upload), patch.object(
            Remote, "delete", side_effect=RemoteError("no answer")
        ):
            with self.assertRaises(CancelledError) as caught:
                self.make(control)
        self.assertIsInstance(caught.exception.__cause__, VaultStateError)
        self.assertIn("delete index/", str(caught.exception.__cause__))

    def test_cancel_recovery(self):
        code = self.make(None)
        before = self.cloud_snapshot()
        for method in ("names", "download"):
            for moment in ("before", "after"):
                control, patcher = self.cancel_in(method, moment)
                with self.subTest(method=method, moment=moment):
                    with patcher, self.assertRaises(CancelledError):
                        self.recover(code, control)
                    self.assertFalse((self.root / "second").exists())
        self.assertEqual(self.cloud_snapshot(), before)

    def test_control_is_for_one_operation(self):
        control = Control()
        code = self.make(control)
        with self.assertRaises(ValueError):
            self.recover(code, control)
