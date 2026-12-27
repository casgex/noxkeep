"""History tests for cloudvault Stage 2 (DESIGN2.md, Vault).

These cover the index ``history`` chain between two computers: a hidden
upload, normal alternating uploads, recovery after a hidden upload,
``unfinished`` pairs for another computer's index, links and ``..`` in
user-given folders, ``:local`` remotes, ``RCLONE_PROGRESS``, cleanup
notes on an interrupted ``create_vault``, and warning-before-error
ordering for exception notes in the CLI.

The vault tests use the fake Remote from ``tests/test_vault_safety.py``
(no rclone, fast KDF parameters), except the ``RCLONE_PROGRESS`` test,
which uses the real rclone program.  ``VaultTestCase`` is accessed
through the ``tests.test_vault`` module reference so that importing
this module does not collect ``tests.test_vault``'s tests twice.
"""

import json
import os
import shutil
import signal
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import tests.test_cli as cli_tests
import tests.test_vault as vault_tests

from cloudvault.errors import (
    RemoteError,
    RemoteNotFoundError,
    TamperedError,
    VaultStateError,
)
from cloudvault.remote import Remote
from cloudvault.vault import create_vault, open_vault, recover_vault


# -- A small fake Remote working on the local folder --------------------
#
# Signatures and errors follow the Transfer section of the spec:
# upload verifies the size afterwards, download creates its target
# with O_EXCL, refuses a missing file with RemoteNotFoundError, a
# folder with RemoteError, and more than max_size bytes with
# TamperedError, delete of a missing file is fine, names of a missing
# folder is [], and size of a missing file is None.
# (Copied from tests/test_vault_safety.py.)


def _fake_base(self):
    if getattr(self, "local_path", None) is None:
        raise RemoteError("fake Remote requires a local target")
    return Path(self.local_path)


def _fake_resolve(base, name):
    parts = [part for part in Path(name).parts if part not in ("", ".")]
    return base.joinpath(*parts) if parts else base


def _fake_upload(self, local, name):
    local = Path(local)
    if not local.is_file():
        raise RemoteError(f"upload source is not a file: {local}")
    destination = _fake_resolve(_fake_base(self), name)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(local, destination)
    destination.chmod(0o600)
    if destination.stat().st_size != local.stat().st_size:
        raise RemoteError(f"uploaded size differs for {name}")


def _fake_download(self, name, local, max_size=None):
    local = Path(local)
    source = _fake_resolve(_fake_base(self), name)
    if source.is_symlink() or not source.exists():
        raise RemoteNotFoundError(name)
    if source.is_dir():
        raise RemoteError(f"cannot download a folder: {name}")
    if max_size is not None and source.stat().st_size > max_size:
        raise TamperedError(f"downloaded file larger than allowed: {name}")
    if os.path.lexists(local):
        raise FileExistsError(local)
    fd = os.open(
        local,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
    )
    try:
        with open(source, "rb") as source_file:
            while True:
                chunk = source_file.read(1024 * 1024)
                if not chunk:
                    break
                os.write(fd, chunk)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        local.unlink(missing_ok=True)
        raise
    os.close(fd)


def _fake_size(self, name):
    target = _fake_resolve(_fake_base(self), name)
    if target.is_symlink() or not target.exists():
        return None
    if target.is_dir():
        raise RemoteError(f"size of a folder: {name}")
    return target.stat().st_size


def _fake_delete(self, name):
    target = _fake_resolve(_fake_base(self), name)
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        raise RemoteError(f"cannot delete a folder: {name}")
    # Missing is fine.


def _fake_names(self, folder):
    target = _fake_resolve(_fake_base(self), folder)
    if not target.is_dir():
        return []
    return sorted(
        entry.name for entry in os.scandir(target) if entry.is_file()
    )


def _fake_is_empty(self):
    base = _fake_base(self)
    if not base.is_dir():
        return True
    return not any(base.iterdir())


_FAKE_METHODS = {
    "upload": _fake_upload,
    "download": _fake_download,
    "size": _fake_size,
    "delete": _fake_delete,
    "names": _fake_names,
    "is_empty": _fake_is_empty,
}


@contextmanager
def install_fake_remote():
    """Replace every Remote method by the local-folder fake."""
    patchers = [
        patch.object(Remote, name, fake)
        for name, fake in _FAKE_METHODS.items()
    ]
    for patcher in patchers:
        patcher.start()
    try:
        yield
    finally:
        for patcher in reversed(patchers):
            patcher.stop()


# -- 1. Hidden upload, and 3. Recovery after one -------------------------


class HiddenUploadTestCase(vault_tests.VaultTestCase):
    def _build_hidden_upload(self):
        """A uploads (gen 2), B uploads b1 (gen 3), index 3 is hidden,
        then A uploads twice (its own gens 3 and 4)."""
        code = self.create()
        self.assertEqual(
            self.open_it().upload(self.write_source("a1.txt", b"a1")).done,
            ["a1.txt"],
        )

        second_dir = self.root / "vault2"
        recover_vault(
            second_dir,
            str(self.cloud_dir),
            code,
            self.passphrase,
            params=self.params,
        )
        self.assertEqual(
            self.open_it(folder=second_dir)
            .upload(self.write_source("b1.txt", b"b1"))
            .done,
            ["b1.txt"],
        )
        # B's upload deletes the index below the one it read.
        self.assertEqual(
            self.cloud_index_names(),
            ["000000000002.cvlt", "000000000003.cvlt"],
        )

        backup = self.root / "hidden-000000000003.cvlt"
        (self.cloud_dir / "index" / "000000000003.cvlt").rename(backup)

        for name in ("a2.txt", "a3.txt"):
            self.assertEqual(
                self.open_it()
                .upload(self.write_source(name, name.encode("ascii")))
                .done,
                [name],
            )
        # A's second upload deletes the index below the one it read.
        self.assertEqual(
            self.cloud_index_names(),
            ["000000000003.cvlt", "000000000004.cvlt"],
        )
        return code, second_dir

    def test_hidden_upload_makes_second_computer_refuse(self):
        with install_fake_remote():
            _code, second_dir = self._build_hidden_upload()
            before = (second_dir / "state.json").read_bytes()

            with self.assertRaises(TamperedError):
                self.open_it(folder=second_dir).list_files()
            self.assertEqual(
                (second_dir / "state.json").read_bytes(), before
            )

            with self.assertRaises(TamperedError):
                self.open_it(folder=second_dir).upload(
                    self.write_source("b2.txt", b"b2")
                )
            self.assertEqual(
                (second_dir / "state.json").read_bytes(), before
            )

            # A still works.
            self.assertEqual(
                sorted(
                    entry.path for entry in self.open_it().list_files()
                ),
                ["a1.txt", "a2.txt", "a3.txt"],
            )
            self.assertEqual(
                self.open_it()
                .upload(self.write_source("a4.txt", b"a4"))
                .done,
                ["a4.txt"],
            )
            self.assertIn(
                "a4.txt",
                [entry.path for entry in self.open_it().list_files()],
            )
            self.assert_work_empty()
            self.assert_work_empty(folder=second_dir)

    def test_recover_into_third_folder_after_hidden_upload(self):
        with install_fake_remote():
            code, _second_dir = self._build_hidden_upload()

            third_dir = self.root / "vault3"
            warnings = recover_vault(
                third_dir,
                str(self.cloud_dir),
                code,
                self.passphrase,
                params=self.params,
            )
            self.assertIsInstance(warnings, list)

            third = self.open_it(folder=third_dir)
            self.assertEqual(
                third.upload(self.write_source("b1.txt", b"b1")).done,
                ["b1.txt"],
            )
            self.assertEqual(
                sorted(entry.path for entry in third.list_files()),
                ["a1.txt", "a2.txt", "a3.txt", "b1.txt"],
            )

            # A works too, and sees b1 again.
            self.assertEqual(
                sorted(
                    entry.path for entry in self.open_it().list_files()
                ),
                ["a1.txt", "a2.txt", "a3.txt", "b1.txt"],
            )
            self.assertEqual(
                self.open_it()
                .upload(self.write_source("a-after.txt", b"after"))
                .done,
                ["a-after.txt"],
            )
            self.assertIn(
                "b1.txt",
                [entry.path for entry in self.open_it().list_files()],
            )
            self.assert_work_empty()
            self.assert_work_empty(folder=third_dir)


# -- 2. Two computers taking turns ---------------------------------------


class AlternatingUploadsTestCase(vault_tests.VaultTestCase):
    def test_two_computers_taking_turns_five_times_each(self):
        with install_fake_remote():
            code = self.create()
            second_dir = self.root / "vault2"
            recover_vault(
                second_dir,
                str(self.cloud_dir),
                code,
                self.passphrase,
                params=self.params,
            )

            expected = []
            for number in range(5):
                for folder, name in (
                    (self.vault_dir, f"a{number}.txt"),
                    (second_dir, f"b{number}.txt"),
                ):
                    report = self.open_it(folder=folder).upload(
                        self.write_source(name, name.encode("ascii"))
                    )
                    self.assertEqual(report.done, [name])
                    self.assertEqual(report.failed, [])
                    expected.append(name)

            for folder in (self.vault_dir, second_dir):
                self.assertEqual(
                    sorted(
                        entry.path
                        for entry in self.open_it(folder=folder).list_files()
                    ),
                    sorted(expected),
                )
            self.assert_work_empty()
            self.assert_work_empty(folder=second_dir)


# -- 4. unfinished with another computer's index -------------------------


class UnfinishedOtherComputerTestCase(vault_tests.VaultTestCase):
    @staticmethod
    def _write_state_unfinished(vault_dir, unfinished):
        state_path = vault_dir / "state.json"
        state = json.loads(state_path.read_text(encoding="ascii"))
        state["unfinished"] = unfinished
        state_path.write_text(
            json.dumps(state, sort_keys=True, separators=(",", ":")),
            encoding="ascii",
        )

    def test_wrong_id_refused_and_correct_id_allows_upload(self):
        with install_fake_remote():
            code = self.create()
            self.assertEqual(
                self.open_it().upload(
                    self.write_source("first.txt", b"first")
                ).done,
                ["first.txt"],
            )

            second_dir = self.root / "vault2"
            recover_vault(
                second_dir,
                str(self.cloud_dir),
                code,
                self.passphrase,
                params=self.params,
            )
            self.assertEqual(
                self.open_it(folder=second_dir)
                .upload(self.write_source("from-b.txt", b"from b"))
                .done,
                ["from-b.txt"],
            )

            damaged = self.cloud_dir / "index" / "000000000003.cvlt"
            self.assertTrue(damaged.is_file())
            data = bytearray(damaged.read_bytes())
            data[-1] ^= 0xFF
            damaged.write_bytes(bytes(data))
            correct_id = damaged.read_bytes()[5:21].hex()

            # A has not seen B's index; a wrong id does not make it
            # A's own unfinished upload.
            self._write_state_unfinished(self.vault_dir, [[3, "f" * 32]])
            with self.assertRaises(VaultStateError):
                self.open_it().upload(
                    self.write_source("second.txt", b"second")
                )
            self.assertTrue(damaged.is_file())

            # With the number and the file id of the damaged index,
            # the upload goes ahead.
            self._write_state_unfinished(self.vault_dir, [[3, correct_id]])
            report = self.open_it().upload(
                self.write_source("second.txt", b"second")
            )
            self.assertEqual(report.done, ["second.txt"])
            self.assertEqual(report.failed, [])
            self.assertIn("000000000004.cvlt", self.cloud_index_names())
            self.assertEqual(
                sorted(entry.path for entry in self.open_it().list_files()),
                ["first.txt", "second.txt"],
            )
            self.assert_work_empty()


# -- 5. Links and ".." ---------------------------------------------------


class LinkAndDotDotTestCase(vault_tests.VaultTestCase):
    def test_links_and_dotdot(self):
        with install_fake_remote():
            real = self.root / "real"
            real.mkdir()
            link = self.root / "ln"
            os.symlink(real, link)

            code = self.create(folder=link / "v", cloud=self.cloud_dir)
            self.assertTrue((real / "v" / "vault.key").is_file())
            vault = self.open_it(folder=link / "v")
            self.assertEqual(
                vault.upload(self.write_source("linked.txt", b"linked")).done,
                ["linked.txt"],
            )

            second = link / "v2"
            recover_vault(
                second,
                str(self.cloud_dir),
                code,
                self.passphrase,
                params=self.params,
            )
            self.assertTrue((real / "v2" / "vault.key").is_file())
            self.assertEqual(
                [entry.path for entry in self.open_it(folder=link / "v2").list_files()],
                ["linked.txt"],
            )

            # Restore through the link, to a new folder and to the
            # link itself: the files land in real/.
            self.open_it(folder=link / "v").restore(link / "new")
            self.assertEqual((real / "new" / "linked.txt").read_bytes(), b"linked")
            self.open_it(folder=link / "v").restore(link)
            self.assertEqual((real / "linked.txt").read_bytes(), b"linked")

            # An existing vault can be opened through a link to it.
            vault_link = self.root / "vault-link"
            os.symlink(real / "v", vault_link)
            self.assertEqual(
                [e.path for e in self.open_it(folder=vault_link).list_files()],
                ["linked.txt"],
            )

            fresh_target = real / "fresh-target"
            fresh_target.mkdir()
            fresh_cloud = self.root / "cloud-fresh"
            fresh_cloud.mkdir()
            fresh_link = self.root / "fresh-link"
            os.symlink(fresh_target, fresh_link)
            with self.assertRaises(VaultStateError):
                self.create(folder=fresh_link, cloud=fresh_cloud)
            self.assertEqual(list(fresh_target.iterdir()), [])

            # ln2/../out resolves through ln2 to real/out.
            deep = real / "deep"
            deep.mkdir()
            link2 = self.root / "ln2"
            os.symlink(deep, link2)
            self.open_it(folder=link / "v").restore(link2 / ".." / "out")
            self.assertEqual((real / "out" / "linked.txt").read_bytes(), b"linked")
            self.assertFalse((self.root / "out").exists())
            self.assertFalse((deep / "out").exists())

            self.assert_work_empty(folder=real / "v")
            self.assert_work_empty(folder=real / "v2")


# -- 6. ":local" remotes --------------------------------------------------


class RemoteLocalTargetTestCase(unittest.TestCase):
    def test_local_remote_syntax_rejected(self):
        for target in (":local:/tmp/x", ":local,links=true:/tmp/x"):
            with self.subTest(target=target):
                with self.assertRaises(ValueError):
                    Remote(target)


# -- 7. RCLONE_PROGRESS with the real rclone ------------------------------


class RcloneProgressTestCase(vault_tests.VaultTestCase):
    def test_upload_list_restore_with_rclone_progress(self):
        with patch.dict(os.environ, {"RCLONE_PROGRESS": "true"}):
            self.create()
            vault = self.open_it()
            self.assertEqual(
                vault.upload(self.write_source("progress.txt", b"progress")).done,
                ["progress.txt"],
            )
            self.assertEqual(
                [entry.path for entry in vault.list_files()],
                ["progress.txt"],
            )

            destination = self.root / "restored"
            report = vault.restore(destination, path="progress.txt")
            self.assertEqual(report.done, ["progress.txt"])
            self.assertEqual(report.failed, [])
            self.assertEqual(
                (destination / "progress.txt").read_bytes(), b"progress"
            )
            self.assert_work_empty()


# -- 8. Interrupted create_vault cleanup note -----------------------------


class CreateInterruptCleanupTestCase(vault_tests.VaultTestCase):
    def test_interrupt_in_download_with_failing_delete_leaves_note(self):
        with install_fake_remote():
            original_upload = Remote.upload
            original_download = Remote.download
            original_delete = Remote.delete
            sent_index = {"value": False}
            deleted = []

            def upload_wrapper(self, *args, **kwargs):
                result = original_upload(self, *args, **kwargs)
                name = args[1] if len(args) > 1 else kwargs.get("name")
                if name and name.startswith("index/"):
                    sent_index["value"] = True
                return result

            def download_wrapper(self, *args, **kwargs):
                if sent_index["value"]:
                    raise KeyboardInterrupt("interrupt in download")
                return original_download(self, *args, **kwargs)

            def delete_wrapper(self, *args, **kwargs):
                deleted.append(args[0] if args else kwargs.get("name"))
                raise RemoteError("simulated delete failure")

            with (
                patch.object(Remote, "upload", upload_wrapper),
                patch.object(Remote, "download", download_wrapper),
                patch.object(Remote, "delete", delete_wrapper),
            ):
                with self.assertRaises(KeyboardInterrupt) as ctx:
                    self.create()

            self.assertTrue(sent_index["value"])
            self.assertIn("index/000000000001.cvlt", deleted)
            notes = getattr(ctx.exception, "__notes__", None)
            self.assertTrue(notes, "expected notes on the KeyboardInterrupt")
            self.assertTrue(
                any(
                    "index/000000000001.cvlt" in note for note in notes
                ),
                notes,
            )


# -- 9. CLI: exception notes are warnings before the error ----------------


class CliNoteTestCase(unittest.TestCase):
    """CLI test with create_vault mocked, as in tests.test_vault_rules."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

        config = self.root / "rclone.conf"
        config.write_bytes(b"")
        patcher = patch.dict(os.environ, {"RCLONE_CONFIG": str(config)})
        patcher.start()
        self.addCleanup(patcher.stop)

        self.cloud_dir = self.root / "cloud"
        self.cloud_dir.mkdir()
        self.vault_dir = self.root / "vault"

        old_term = signal.getsignal(signal.SIGTERM)
        old_hup = signal.getsignal(signal.SIGHUP)

        def harmless(signum, frame):
            pass

        signal.signal(signal.SIGTERM, harmless)
        signal.signal(signal.SIGHUP, harmless)
        self.addCleanup(signal.signal, signal.SIGTERM, old_term)
        self.addCleanup(signal.signal, signal.SIGHUP, old_hup)

    def test_create_vault_note_printed_as_warning_before_error(self):
        error = RemoteError("x")
        error.add_note("delete it")
        with patch(
            "cloudvault.cli.create_vault", side_effect=error
        ):
            code, _out, err = cli_tests.CliTestCase.run_cli(
                [
                    "--vault", str(self.vault_dir),
                    "init", "--remote", str(self.cloud_dir),
                ],
                [cli_tests.PASS, cli_tests.PASS],
            )
        self.assertEqual(code, 1)
        self.assertIn("warning: delete it", err)
        self.assertIn("error: x", err)
        self.assertLess(
            err.index("warning: delete it"), err.index("error: x"), err
        )


if __name__ == "__main__":
    unittest.main()
