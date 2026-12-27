"""Tests for cloudvault.cli, using local folders as the rclone target.

The real rclone program is used.  ``RCLONE_CONFIG`` is always pointed at an
empty file in a temporary directory, so no real cloud account is ever
touched, and every command is given ``--vault`` so the user's home folder
is never used.  Passphrases and recovery codes are only supplied through
the patched ``getpass.getpass``.

Creating a vault uses real key stretching, so the workflow and upload
classes create one vault in ``setUpClass`` and copy it per test.  The
init tests each need their own fresh vault, so they create one per test.
"""

import contextlib
import io
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cloudvault.cli import main


PASS = "test-passphrase-12345"
WRONG_PASS = "wrong-passphrase-67890"
NEW_PASS = "new-passphrase-abcdef"
RECOVERY_RE = re.compile(r"^([A-Z2-7]{4}-){13}[A-Z2-7]{4}$")
WRONG_RECOVERY_CODE = "-".join(["AAAA"] * 14)


class CliTestCase(unittest.TestCase):
    """Base class: temporary folder, isolated rclone config, CLI runner."""

    # -- infrastructure ---------------------------------------------------

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

        config = self.root / "rclone.conf"
        config.write_bytes(b"")
        patcher = patch.dict(os.environ, {"RCLONE_CONFIG": str(config)})
        patcher.start()
        # Registered after the TemporaryDirectory cleanup, so (LIFO) the
        # environment is restored before the directory is removed.
        self.addCleanup(patcher.stop)

        self.cloud_dir = self.root / "cloud"
        self.cloud_dir.mkdir()
        self.vault_dir = self.root / "vault"

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def run_cli(argv, inputs=()):
        """Run main(argv), feeding getpass from ``inputs``.

        Returns (exit code, stdout, stderr).  ``inputs`` may contain
        exception instances (e.g. KeyboardInterrupt) to simulate Ctrl-C
        at a prompt.
        """
        out, err = io.StringIO(), io.StringIO()
        with patch("getpass.getpass", side_effect=list(inputs)), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = main(list(argv))
        return code, out.getvalue(), err.getvalue()

    @staticmethod
    def init_vault(vault, cloud, passphrase):
        return CliTestCase.run_cli(
            ["--vault", str(vault), "init", "--remote", str(cloud)],
            [passphrase, passphrase],
        )

    @staticmethod
    def init_recover_vault(vault, cloud, recovery_code, passphrase):
        return CliTestCase.run_cli(
            [
                "--vault", str(vault), "init", "--remote", str(cloud),
                "--recover",
            ],
            [recovery_code, passphrase, passphrase],
        )

    @staticmethod
    def extract_recovery_code(stdout):
        for line in stdout.splitlines():
            if RECOVERY_RE.fullmatch(line.strip()):
                return line.strip()
        raise AssertionError(f"no recovery code line in stdout: {stdout!r}")

    @staticmethod
    def write_file(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    # -- assertions -------------------------------------------------------

    def assert_no_traceback(self, stderr):
        self.assertNotIn("Traceback", stderr)

    def assert_error_line(self, stderr):
        self.assertTrue(
            any("error: " in line for line in stderr.splitlines()),
            f"expected an 'error: ' line in stderr: {stderr!r}",
        )

    def assert_nothing_created(self, folder):
        self.assertTrue(
            not folder.exists() or not any(folder.iterdir()),
            f"expected nothing created at {folder}, found "
            f"{list(folder.iterdir()) if folder.exists() else 'n/a'}",
        )

    def assert_list_ends_with(self, stdout, expected):
        self.assertEqual(stdout.rstrip().splitlines()[-1], expected)


class CliInitTest(CliTestCase):
    def test_init_prints_recovery_code_on_own_line(self):
        code, out, err = self.init_vault(self.vault_dir, self.cloud_dir, PASS)
        self.assertEqual(code, 0, err)
        self.assert_no_traceback(err)
        code_line = self.extract_recovery_code(out)
        # On its own line, exactly 14 groups of 4 characters.
        self.assertIn(f"\n{code_line}\n", f"\n{out}\n")
        self.assertTrue(self.vault_dir.is_dir())

    def test_init_then_list_is_empty(self):
        code, _, err = self.init_vault(self.vault_dir, self.cloud_dir, PASS)
        self.assertEqual(code, 0, err)
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "list"], [PASS]
        )
        self.assertEqual(code, 0, err)
        self.assert_list_ends_with(out, "0 files")

    def test_init_different_passphrases_creates_nothing(self):
        code, out, err = self.run_cli(
            [
                "--vault", str(self.vault_dir), "init",
                "--remote", str(self.cloud_dir),
            ],
            [PASS, NEW_PASS],
        )
        self.assertEqual(code, 1)
        self.assert_error_line(err)
        self.assert_no_traceback(err)
        self.assertNotIn(PASS, out + err)
        self.assertNotIn(NEW_PASS, out + err)
        self.assert_nothing_created(self.vault_dir)

    def test_init_too_short_passphrase_creates_nothing(self):
        code, out, err = self.run_cli(
            [
                "--vault", str(self.vault_dir), "init",
                "--remote", str(self.cloud_dir),
            ],
            ["x", "x"],
        )
        self.assertEqual(code, 1)
        self.assert_error_line(err)
        self.assert_no_traceback(err)
        self.assert_nothing_created(self.vault_dir)

    def test_init_missing_remote_is_usage_error(self):
        code, _, err = self.run_cli(
            ["--vault", str(self.vault_dir), "init"], [PASS, PASS]
        )
        self.assertEqual(code, 2)
        self.assert_error_line(err)
        self.assert_no_traceback(err)

    def test_init_ctrl_c_at_prompt_gives_130(self):
        code, out, err = self.run_cli(
            [
                "--vault", str(self.vault_dir), "init",
                "--remote", str(self.cloud_dir),
            ],
            [KeyboardInterrupt()],
        )
        self.assertEqual(code, 130)
        self.assert_no_traceback(err)
        self.assert_nothing_created(self.vault_dir)

    def test_no_command_line_option_for_passphrase(self):
        for option in ("--passphrase", "--password"):
            with self.subTest(option=option):
                code, out, err = self.run_cli(
                    [
                        "--vault", str(self.vault_dir), "init",
                        "--remote", str(self.cloud_dir),
                        option, PASS,
                    ],
                    [PASS, PASS],
                )
                self.assertEqual(code, 2)
                self.assert_no_traceback(err)
                self.assert_nothing_created(self.vault_dir)

    def test_init_recover_into_second_vault_lists_same_files(self):
        code, out, err = self.init_vault(self.vault_dir, self.cloud_dir, PASS)
        self.assertEqual(code, 0, err)
        recovery_code = self.extract_recovery_code(out)

        source = self.write_file(self.root / "sources" / "doc.txt", b"hello\n")
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "upload", str(source)], [PASS]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("uploaded: doc.txt", out)

        second = self.root / "vault2"
        code, out, err = self.init_recover_vault(
            second, self.cloud_dir, recovery_code, NEW_PASS
        )
        self.assertEqual(code, 0, err)
        self.assert_no_traceback(err)
        self.assertNotIn(recovery_code, out + err)

        code, out, err = self.run_cli(
            ["--vault", str(second), "list"], [NEW_PASS]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("doc.txt", out)
        self.assert_list_ends_with(out, "1 files")

    def test_init_recover_wrong_code_creates_nothing(self):
        code, out, err = self.init_vault(self.vault_dir, self.cloud_dir, PASS)
        self.assertEqual(code, 0, err)

        second = self.root / "vault2"
        code, out, err = self.init_recover_vault(
            second, self.cloud_dir, WRONG_RECOVERY_CODE, NEW_PASS
        )
        self.assertEqual(code, 1)
        self.assert_error_line(err)
        self.assert_no_traceback(err)
        self.assertNotIn(WRONG_RECOVERY_CODE, out + err)
        self.assertNotIn(NEW_PASS, out + err)
        self.assert_nothing_created(second)

    def test_init_recover_ctrl_c_at_first_prompt_gives_130(self):
        code, out, err = self.run_cli(
            [
                "--vault", str(self.vault_dir), "init",
                "--remote", str(self.cloud_dir), "--recover",
            ],
            [KeyboardInterrupt()],
        )
        self.assertEqual(code, 130)
        self.assert_no_traceback(err)
        self.assert_nothing_created(self.vault_dir)


class CliWorkflowTest(CliTestCase):
    """One shared vault with a folder uploaded once in setUpClass.

    Each test gets a copy of the vault folder; the tests here are
    read-only with respect to the cloud, so sharing the cloud target
    between copies is safe.
    """

    FILES = {
        "a.txt": b"alpha\n",
        "sub/b.txt": b"beta content\n",
        "sub/deep/c.bin": bytes(range(256)),
    }

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)

        config = cls.root / "rclone.conf"
        config.write_bytes(b"")
        cls._env_patcher = patch.dict(
            os.environ, {"RCLONE_CONFIG": str(config)}
        )
        cls._env_patcher.start()

        cls.cloud_dir = cls.root / "cloud"
        cls.cloud_dir.mkdir()
        cls.vault_template = cls.root / "vault"

        code, out, err = CliTestCase.init_vault(
            cls.vault_template, cls.cloud_dir, PASS
        )
        if code != 0:
            raise AssertionError(f"setUpClass init failed: {code} {err}")

        source = cls.root / "sources" / "photos"
        for relative, data in cls.FILES.items():
            CliTestCase.write_file(source / relative, data)
        code, out, err = CliTestCase.run_cli(
            ["--vault", str(cls.vault_template), "upload", str(source)],
            [PASS],
        )
        if code != 0:
            raise AssertionError(f"setUpClass upload failed: {code} {err}")

    @classmethod
    def tearDownClass(cls):
        patcher = getattr(cls, "_env_patcher", None)
        if patcher is not None:
            patcher.stop()
        tmp = getattr(cls, "_tmp", None)
        if tmp is not None:
            tmp.cleanup()

    def setUp(self):
        super().setUp()
        self.vault_dir = self.root / "vault-copy"
        shutil.copytree(self.vault_template, self.vault_dir)

    def test_list_shows_uploaded_files_and_count(self):
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "list"], [PASS]
        )
        self.assertEqual(code, 0, err)
        for relative in self.FILES:
            self.assertIn(f"photos/{relative}", out)
        self.assert_list_ends_with(out, "3 files")

    def test_restore_all_matches_uploaded_content(self):
        dest = self.root / "restore"
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "restore", "--all",
             "--to", str(dest)],
            [PASS],
        )
        self.assertEqual(code, 0, err)
        for relative, data in self.FILES.items():
            self.assertIn(f"restored: photos/{relative}", out)
            self.assertEqual((dest / "photos" / relative).read_bytes(), data)

    def test_restore_single_path(self):
        dest = self.root / "restore"
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "restore", "photos/a.txt",
             "--to", str(dest)],
            [PASS],
        )
        self.assertEqual(code, 0, err)
        self.assertIn("restored: photos/a.txt", out)
        self.assertEqual((dest / "photos" / "a.txt").read_bytes(), b"alpha\n")
        self.assertFalse((dest / "photos" / "sub" / "b.txt").exists())

    def test_restore_unknown_path_is_exit_1(self):
        dest = self.root / "restore"
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "restore", "photos/nope.txt",
             "--to", str(dest)],
            [PASS],
        )
        self.assertEqual(code, 1)
        self.assert_error_line(err)
        self.assert_no_traceback(err)
        self.assertNotIn(PASS, out + err)

    def test_restore_existing_without_overwrite_is_exit_1(self):
        dest = self.root / "restore"
        existing = self.write_file(dest / "photos" / "a.txt", b"SENTINEL")
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "restore", "photos/a.txt",
             "--to", str(dest)],
            [PASS],
        )
        self.assertEqual(code, 1)
        self.assertIn("failed: photos/a.txt:", err)
        self.assertNotIn("restored: photos/a.txt", out)
        self.assert_no_traceback(err)
        self.assertEqual(existing.read_bytes(), b"SENTINEL")

    def test_restore_existing_with_overwrite_succeeds(self):
        dest = self.root / "restore"
        existing = self.write_file(dest / "photos" / "a.txt", b"SENTINEL")
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "restore", "photos/a.txt",
             "--to", str(dest), "--overwrite"],
            [PASS],
        )
        self.assertEqual(code, 0, err)
        self.assertIn("restored: photos/a.txt", out)
        self.assertEqual(existing.read_bytes(), b"alpha\n")

    def test_wrong_passphrase_is_exit_1_and_not_leaked(self):
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "list"], [WRONG_PASS]
        )
        self.assertEqual(code, 1)
        self.assert_error_line(err)
        self.assert_no_traceback(err)
        self.assertNotIn(WRONG_PASS, out + err)
        self.assertNotIn(PASS, out + err)

    def test_restore_both_path_and_all_is_exit_2(self):
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "restore", "photos/a.txt",
             "--all", "--to", str(self.root / "restore")],
            [PASS],
        )
        self.assertEqual(code, 2)
        self.assert_error_line(err)
        self.assert_no_traceback(err)

    def test_restore_without_path_or_all_is_exit_2(self):
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "restore",
             "--to", str(self.root / "restore")],
            [PASS],
        )
        self.assertEqual(code, 2)
        self.assert_error_line(err)
        self.assert_no_traceback(err)

    def test_restore_missing_to_is_exit_2(self):
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "restore", "photos/a.txt"],
            [PASS],
        )
        self.assertEqual(code, 2)
        self.assert_error_line(err)
        self.assert_no_traceback(err)

    def test_unknown_command_is_exit_2(self):
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "frobnicate"], [PASS]
        )
        self.assertEqual(code, 2)
        self.assert_error_line(err)
        self.assert_no_traceback(err)

    def test_upload_missing_source_argument_is_exit_2(self):
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "upload"], [PASS]
        )
        self.assertEqual(code, 2)
        self.assert_error_line(err)
        self.assert_no_traceback(err)


class CliUploadTest(CliTestCase):
    """Uploads against one vault created in setUpClass.

    Each test gets a copy of the vault folder and uses unique stored
    names, so uploads from one test do not change what another test
    asserts (list assertions check presence, not exact counts).
    """

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)

        config = cls.root / "rclone.conf"
        config.write_bytes(b"")
        cls._env_patcher = patch.dict(
            os.environ, {"RCLONE_CONFIG": str(config)}
        )
        cls._env_patcher.start()

        cls.cloud_dir = cls.root / "cloud"
        cls.cloud_dir.mkdir()
        cls.vault_template = cls.root / "vault"

        code, out, err = CliTestCase.init_vault(
            cls.vault_template, cls.cloud_dir, PASS
        )
        if code != 0:
            raise AssertionError(f"setUpClass init failed: {code} {err}")

    @classmethod
    def tearDownClass(cls):
        patcher = getattr(cls, "_env_patcher", None)
        if patcher is not None:
            patcher.stop()
        tmp = getattr(cls, "_tmp", None)
        if tmp is not None:
            tmp.cleanup()

    def setUp(self):
        super().setUp()
        self.vault_dir = self.root / "vault-copy"
        shutil.copytree(self.vault_template, self.vault_dir)

    def test_upload_folder_then_list_then_restore_all(self):
        files = {"one.txt": b"one\n", "nested/two.txt": b"two\n"}
        source = self.root / "sources" / "whole"
        for relative, data in files.items():
            self.write_file(source / relative, data)

        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "upload", str(source)], [PASS]
        )
        self.assertEqual(code, 0, err)
        for relative in files:
            self.assertIn(f"uploaded: whole/{relative}", out)

        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "list"], [PASS]
        )
        self.assertEqual(code, 0, err)
        for relative in files:
            self.assertIn(f"whole/{relative}", out)

        dest = self.root / "restore"
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "restore", "--all",
             "--to", str(dest)],
            [PASS],
        )
        self.assertEqual(code, 0, err)
        for relative, data in files.items():
            self.assertEqual(
                (dest / "whole" / relative).read_bytes(), data
            )

    def test_upload_single_file_with_as(self):
        source = self.write_file(
            self.root / "sources" / "input.txt", b"custom name\n"
        )
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "upload", str(source),
             "--as", "custom/nested/name.txt"],
            [PASS],
        )
        self.assertEqual(code, 0, err)
        self.assertIn("uploaded: custom/nested/name.txt", out)

        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "list"], [PASS]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("custom/nested/name.txt", out)

        dest = self.root / "restore"
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "restore",
             "custom/nested/name.txt", "--to", str(dest)],
            [PASS],
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            (dest / "custom" / "nested" / "name.txt").read_bytes(),
            b"custom name\n",
        )

    def test_upload_single_file_uses_basename_by_default(self):
        source = self.write_file(
            self.root / "sources" / "plain.txt", b"plain\n"
        )
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "upload", str(source)], [PASS]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("uploaded: plain.txt", out)

        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "list"], [PASS]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("plain.txt", out)

    def test_upload_missing_source_is_exit_1(self):
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "upload",
             str(self.root / "does-not-exist.txt")],
            [PASS],
        )
        self.assertEqual(code, 1)
        self.assert_error_line(err)
        self.assert_no_traceback(err)
        self.assertNotIn("uploaded:", out)

    def test_upload_wrong_passphrase_is_exit_1(self):
        source = self.write_file(
            self.root / "sources" / "secret.txt", b"secret\n"
        )
        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "upload", str(source)],
            [WRONG_PASS],
        )
        self.assertEqual(code, 1)
        self.assert_error_line(err)
        self.assert_no_traceback(err)
        self.assertNotIn("uploaded:", out)
        self.assertNotIn(WRONG_PASS, out + err)

    def test_upload_symlink_is_skipped(self):
        target = self.write_file(
            self.root / "outside.txt", b"outside\n"
        )
        folder = self.root / "sources" / "linktree"
        folder.mkdir(parents=True)
        self.write_file(folder / "real.txt", b"real\n")
        os.symlink(target, folder / "link.txt")

        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "upload", str(folder)], [PASS]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("uploaded: linktree/real.txt", out)
        self.assertIn("skipped:", err)
        self.assertIn("linktree/link.txt", err)

    def test_filename_with_newline_and_escape_is_printed_escaped(self):
        weird_name = "evil\x1b[31m\nname.txt"
        source = self.write_file(
            self.root / "sources" / weird_name, b"weird\n"
        )

        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "upload", str(source)], [PASS]
        )
        self.assertEqual(code, 0, err)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\x1b", err)
        self.assertIn("uploaded:", out)
        # The raw newline must not split the "uploaded:" line.
        self.assertEqual(len(out.strip().splitlines()), 2)  # and a summary
        self.assertTrue(
            "\\x1b" in out or "\\u001b" in out or "\\033" in out,
            f"escape character not visibly escaped in stdout: {out!r}",
        )

        code, out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "list"], [PASS]
        )
        self.assertEqual(code, 0, err)
        self.assertNotIn("\x1b", out)
        self.assertIn("name.txt", out)
        self.assertIn("31m", out)
        self.assertTrue(
            "\\x1b" in out or "\\u001b" in out or "\\033" in out,
            f"escape character not visibly escaped in list output: {out!r}",
        )


if __name__ == "__main__":
    unittest.main()
