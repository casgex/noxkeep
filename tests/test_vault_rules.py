"""Rule tests for cloudvault Stage 2 (DESIGN2.md).

These cover behaviours that the other vault/CLI tests do not notice
when they break: byte-wise index verification, Ctrl-C before the index
is sent, warnings on clean-up failures, foreign vault ids, monotonic
``state.json`` writes, ctime-based leftover removal, no-download on
existing restore targets, recover clean-up, signal handling in the CLI,
warning-before-error ordering and a failing stdout during ``init``.

Vault tests use the fake Remote from ``tests.test_vault_safety`` (no
rclone, fast KDF parameters).  CLI tests mock
``cloudvault.cli.open_vault`` / ``cloudvault.cli.create_vault`` and
drive ``cloudvault.cli.main`` through the runner from
``tests.test_cli``.
"""

import contextlib
import io
import json
import os
import signal
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import tests.test_cli as cli_tests
from cloudvault.cli import main
from cloudvault.errors import RemoteError, TamperedError, VaultStateError
from cloudvault.index import Index, write_index
from cloudvault.keys import load_key_file
from cloudvault.remote import Remote
from cloudvault.vault import Listing, Report, _write_state, recover_vault

from tests.test_vault import VaultTestCase
from tests.test_vault_safety import install_fake_remote


# -- Vault rules ------------------------------------------------------------


class TestVaultRules(VaultTestCase):
    # 1. The index is compared byte by byte.
    def test_new_index_download_with_changed_byte_rejected(self):
        with install_fake_remote():
            self.create()
            vault = self.open_it()
            vault.upload(self.write_source("first.txt", b"first"))
            generation_before = self.read_json(
                self.vault_dir / "state.json"
            )["generation"]
            new_index = f"index/{generation_before + 1:012d}.cvlt"

            original_download = Remote.download
            original_delete = Remote.delete
            deletes = []

            def download_wrapper(self, *args, **kwargs):
                result = original_download(self, *args, **kwargs)
                name = args[0] if args else kwargs.get("name")
                if name == new_index:
                    local = Path(
                        args[1] if len(args) > 1 else kwargs.get("local")
                    )
                    data = bytearray(local.read_bytes())
                    data[-1] ^= 0xFF
                    local.write_bytes(bytes(data))
                return result

            def delete_wrapper(self, *args, **kwargs):
                deletes.append(args[0] if args else kwargs.get("name"))
                return original_delete(self, *args, **kwargs)

            with (
                patch.object(Remote, "download", download_wrapper),
                patch.object(Remote, "delete", delete_wrapper),
            ):
                with self.assertRaises(RemoteError):
                    vault.upload(self.write_source("second.txt", b"second"))

            self.assertEqual(
                self.read_json(self.vault_dir / "state.json")["generation"],
                generation_before,
            )
            self.assertEqual(deletes, [])

    # 2. Ctrl-C before the index is sent: sent objects are removed again.
    def test_keyboard_interrupt_on_second_object_removes_sent_objects(self):
        with install_fake_remote():
            self.create()
            vault = self.open_it()
            vault.upload(self.write_source("initial.txt", b"initial"))
            objects_before = self.cloud_object_names()

            original_upload = Remote.upload
            object_uploads = {"count": 0}

            def upload_wrapper(self, *args, **kwargs):
                result = original_upload(self, *args, **kwargs)
                name = args[1] if len(args) > 1 else kwargs.get("name")
                if name and name.startswith("objects/"):
                    object_uploads["count"] += 1
                    if object_uploads["count"] == 2:
                        raise KeyboardInterrupt("interrupt on second object")
                return result

            folder = self.make_tree(
                self.root / "sources" / "pair",
                {"x.txt": b"x", "y.txt": b"y"},
            )
            with patch.object(Remote, "upload", upload_wrapper):
                with self.assertRaises(KeyboardInterrupt):
                    vault.upload(folder)

            self.assertEqual(object_uploads["count"], 2)
            self.assertEqual(self.cloud_object_names(), objects_before)

    # 3. Delete failures during clean-up are warnings, not errors.
    def test_delete_failure_in_cleanup_warns_but_upload_succeeds(self):
        with install_fake_remote():
            self.create()
            self.open_it().upload(
                self.write_source("versioned.txt", b"version one")
            )
            source = self.write_source("versioned.txt", b"version two!!")

            def failing_delete(self, *args, **kwargs):
                raise RemoteError("simulated delete failure")

            vault = self.open_it()
            with patch.object(Remote, "delete", failing_delete):
                report = vault.upload(source)

            self.assertEqual(report.done, ["versioned.txt"])
            self.assertEqual(report.failed, [])
            self.assertTrue(vault.warnings, vault.warnings)

    # 4. An index belonging to another vault_id is tampering.
    def test_index_with_other_vault_id_is_tampered(self):
        with install_fake_remote():
            self.create()
            generation = self.read_json(
                self.vault_dir / "state.json"
            )["generation"]
            next_generation = generation + 1
            target = (
                self.cloud_dir
                / "index"
                / f"{next_generation:012d}.cvlt"
            )
            master_key = load_key_file(
                self.vault_dir / "vault.key", self.passphrase
            )
            write_index(
                Index(
                    vault_id="0" * 32,
                    generation=next_generation,
                    files={},
                ),
                target,
                master_key,
                self.vault_dir / "work",
            )

            with self.assertRaises(TamperedError):
                self.open_it().list_files()

    # 5. config.json with another valid vault_id does not open.
    def test_config_with_other_valid_vault_id_rejected(self):
        self.create()
        config_path = self.vault_dir / "config.json"
        config = self.read_json(config_path)
        config["vault_id"] = "0" * 32 if config["vault_id"] != "0" * 32 else "1" * 32
        config_path.write_text(
            json.dumps(config, sort_keys=True, separators=(",", ":")),
            encoding="ascii",
        )

        with self.assertRaises(VaultStateError):
            self.open_it()

    # 6. _write_state never lowers the generation.
    def test_write_state_with_lower_generation_rejected_and_unchanged(self):
        with install_fake_remote():
            self.create()
            self.open_it().upload(self.write_source("a.txt", b"a"))
            state_path = self.vault_dir / "state.json"
            before = state_path.read_bytes()
            state = self.read_json(state_path)
            self.assertGreater(state["generation"], 1)

            with self.assertRaises(VaultStateError):
                _write_state(
                    self.vault_dir,
                    state["generation"] - 1,
                    state["index_id"],
                    list(state.get("unfinished", [])),
                )

            self.assertEqual(state_path.read_bytes(), before)

    # 7. Restore removes old temp leftovers by change time, not mtime.
    def test_restore_removes_only_old_temp_leftovers(self):
        with install_fake_remote():
            self.create()
            self.open_it().upload(self.write_source("top.txt", b"top"))

            # Patched clock two days ahead: a just-created leftover looks
            # more than a day old and is removed.
            destination = self.root / "restore-patched"
            destination.mkdir()
            leftover = destination / ".cloudvault-tmp-abcdefgh"
            leftover.write_bytes(b"old")
            real_time_ns = time.time_ns
            with patch(
                "cloudvault.vault.time.time_ns",
                side_effect=lambda: real_time_ns()
                + 2 * 24 * 3600 * 10**9,
            ):
                report = self.open_it().restore(destination)
            self.assertEqual(report.done, ["top.txt"])
            self.assertFalse(leftover.exists())

            # Real clock: an old mtime does not matter; a recent change
            # time keeps the file, and other names / a folder survive.
            destination2 = self.root / "restore-real"
            destination2.mkdir()
            recent = destination2 / ".cloudvault-tmp-abcdefgh"
            recent.write_bytes(b"still writing")
            old_ns = time.time_ns() - 10 * 24 * 3600 * 10**9
            os.utime(recent, ns=(old_ns, old_ns))
            other = destination2 / "keep-me.txt"
            other.write_bytes(b"keep")
            report = self.open_it().restore(destination2)
            self.assertEqual(report.done, ["top.txt"])
            self.assertEqual(recent.read_bytes(), b"still writing")
            self.assertEqual(other.read_bytes(), b"keep")

            # Now check a directory whose name matches the temp pattern
            # exactly: use a separate destination and restore again.
            destination3 = self.root / "restore-dir-leftover"
            destination3.mkdir()
            dir_leftover = destination3 / ".cloudvault-tmp-abcdefgh"
            dir_leftover.mkdir()
            report = self.open_it().restore(destination3)
            self.assertEqual(report.done, ["top.txt"])
            self.assertTrue(dir_leftover.is_dir())

    # 8. Existing target without overwrite: no object download at all.
    def test_restore_existing_without_overwrite_downloads_no_objects(self):
        with install_fake_remote():
            self.create()
            vault = self.open_it()
            vault.upload(self.write_source("hello.txt", b"original"))
            destination = self.root / "restore"
            vault.restore(destination, path="hello.txt")
            target = destination / "hello.txt"
            target.write_bytes(b"changed locally")

            original_download = Remote.download
            downloads = []

            def download_wrapper(self, *args, **kwargs):
                name = args[0] if args else kwargs.get("name")
                downloads.append(name)
                return original_download(self, *args, **kwargs)

            with patch.object(Remote, "download", download_wrapper):
                report = vault.restore(destination, path="hello.txt")

            self.assertEqual(report.done, [])
            self.assertEqual(
                {path for path, _reason in report.failed}, {"hello.txt"}
            )
            self.assertEqual(target.read_bytes(), b"changed locally")
            self.assertFalse(
                [name for name in downloads if name.startswith("objects/")],
                downloads,
            )

    # 9. A late recover failure removes exactly what recover created.
    def test_recover_late_failure_cleans_up(self):
        with install_fake_remote():
            code = self.create()

            new_folder = self.root / "recovered-new"
            self.assertFalse(new_folder.exists())
            with patch(
                "cloudvault.vault._write_state",
                side_effect=OSError("late failure"),
            ):
                with self.assertRaises(OSError):
                    recover_vault(
                        new_folder,
                        str(self.cloud_dir),
                        code,
                        self.passphrase,
                        params=self.params,
                    )
            self.assertFalse(new_folder.exists())

            empty_folder = self.root / "recovered-empty"
            empty_folder.mkdir()
            with patch(
                "cloudvault.vault._write_state",
                side_effect=OSError("late failure"),
            ):
                with self.assertRaises(OSError):
                    recover_vault(
                        empty_folder,
                        str(self.cloud_dir),
                        code,
                        self.passphrase,
                        params=self.params,
                    )
            self.assertTrue(empty_folder.is_dir())
            self.assertEqual(list(empty_folder.iterdir()), [])


# -- CLI rules ---------------------------------------------------------------


class _FailingStdout:
    def __init__(self, exc):
        self._exc = exc

    def write(self, *args, **kwargs):
        raise self._exc

    def flush(self):
        pass


class TestCliRules(unittest.TestCase):
    """CLI tests with a mocked open_vault / create_vault.

    setUp mirrors tests.test_cli.CliTestCase (temporary folder, isolated
    rclone config, --vault paths) and installs harmless SIGTERM/SIGHUP
    handlers so a broken signal implementation cannot kill the test run.
    """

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

    def _run_list_with_vault(self, mock_vault):
        with patch(
            "cloudvault.cli.open_vault", Mock(return_value=mock_vault)
        ):
            return cli_tests.CliTestCase.run_cli(
                ["--vault", str(self.vault_dir), "list"],
                [cli_tests.PASS],
            )

    # 10. SIGTERM / SIGHUP become orderly stops; ignored stays ignored.
    def test_sigterm_during_list_returns_143_and_restores_handler(self):
        handler_before = signal.getsignal(signal.SIGTERM)
        mock_vault = Mock()
        mock_vault.warnings = []

        def list_all():
            signal.raise_signal(signal.SIGTERM)
            return []

        mock_vault.list_all.side_effect = list_all
        code, _out, _err = self._run_list_with_vault(mock_vault)
        self.assertEqual(code, 143)
        self.assertEqual(signal.getsignal(signal.SIGTERM), handler_before)

    def test_sighup_during_list_returns_129_and_restores_handler(self):
        handler_before = signal.getsignal(signal.SIGHUP)
        mock_vault = Mock()
        mock_vault.warnings = []

        def list_all():
            signal.raise_signal(signal.SIGHUP)
            return []

        mock_vault.list_all.side_effect = list_all
        code, _out, _err = self._run_list_with_vault(mock_vault)
        self.assertEqual(code, 129)
        self.assertEqual(signal.getsignal(signal.SIGHUP), handler_before)

    def test_sighup_ignored_stays_ignored_and_returns_0(self):
        previous = signal.getsignal(signal.SIGHUP)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGHUP, previous)

        mock_vault = Mock()
        mock_vault.warnings = []
        mock_vault.list_all.return_value = Listing([], [])
        code, _out, _err = self._run_list_with_vault(mock_vault)
        self.assertEqual(code, 0)
        self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)

    # 11. Warnings are printed once, before any error.
    def test_upload_warning_printed_once(self):
        mock_vault = Mock()
        mock_vault.warnings = ["careful"]
        mock_vault.upload.return_value = Report(
            done=["src.txt"], skipped=[], failed=[]
        )
        with patch(
            "cloudvault.cli.open_vault", Mock(return_value=mock_vault)
        ):
            code, _out, err = cli_tests.CliTestCase.run_cli(
                [
                    "--vault", str(self.vault_dir),
                    "upload", str(self.root / "src.txt"),
                ],
                [cli_tests.PASS],
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(err.count("warning: careful"), 1, err)

    def test_warning_before_error_and_exit_1(self):
        mock_vault = Mock()
        mock_vault.warnings = ["careful"]
        mock_vault.list_all.side_effect = TamperedError("bad")
        code, _out, err = self._run_list_with_vault(mock_vault)
        self.assertEqual(code, 1)
        self.assertEqual(err.count("warning: careful"), 1, err)
        self.assertIn("error: bad", err)
        self.assertLess(
            err.index("warning: careful"), err.index("error: bad"), err
        )

    # 12. A failing stdout after init reports the recovery code problem.
    def _run_init_with_failing_stdout(self, exc):
        err = io.StringIO()
        with (
            patch(
                "cloudvault.cli.create_vault", return_value="CODE-TEST"
            ),
            patch(
                "getpass.getpass",
                side_effect=[cli_tests.PASS, cli_tests.PASS],
            ),
            patch("cloudvault.cli._open_terminal", return_value=None),
            patch("sys.stdout", _FailingStdout(exc)),
            contextlib.redirect_stderr(err),
        ):
            code = main(
                [
                    "--vault", str(self.vault_dir),
                    "init", "--remote", str(self.cloud_dir),
                ]
            )
        return code, err.getvalue()

    def test_init_stdout_oserror_reports_recovery_code_problem(self):
        code, err = self._run_init_with_failing_stdout(
            OSError(28, "No space left on device")
        )
        self.assertEqual(code, 1)
        self.assertIn("recovery code could not be shown", err)

    def test_init_stdout_keyboard_interrupt_returns_130(self):
        code, _err = self._run_init_with_failing_stdout(KeyboardInterrupt())
        self.assertEqual(code, 130)


if __name__ == "__main__":
    unittest.main()
