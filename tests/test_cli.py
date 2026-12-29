"""Tests for noxkeep.cli, using local folders as the rclone target.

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
import pty
import re
import select
import shutil
import signal
import sys
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from noxkeep.cli import _ask_recovery_code, _confirmed, main
from noxkeep.errors import RecoveryCodeError
from noxkeep.vault import open_vault

from tests.test_keys import old_recovery_code


PASS = "test-passphrase-12345"
WRONG_PASS = "wrong-passphrase-67890"
NEW_PASS = "new-passphrase-abcdef"
RECOVERY_RE = re.compile(r"([0-9]{1,2} [a-z]{3,8} *){5}")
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
                patch("noxkeep.cli._open_terminal", return_value=None), \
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
    def init_recover_vault(vault, cloud, answers, passphrase):
        return CliTestCase.run_cli(
            [
                "--vault", str(vault), "init", "--remote", str(cloud),
                "--recover",
            ],
            [*answers, passphrase, passphrase],
        )

    @staticmethod
    def extract_recovery_code(stdout):
        lines = [
            line.strip()
            for line in stdout.splitlines()
            if RECOVERY_RE.fullmatch(line.strip())
        ]
        if len(lines) != 5:
            raise AssertionError(f"no recovery code in stdout: {stdout!r}")
        return lines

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
    def test_init_prints_recovery_code(self):
        code, out, err = self.init_vault(self.vault_dir, self.cloud_dir, PASS)
        self.assertEqual(code, 0, err)
        self.assert_no_traceback(err)
        lines = self.extract_recovery_code(out)
        self.assertEqual(
            re.findall(r"\d+", " ".join(lines)),
            [str(number) for number in range(1, 26)],
        )
        self.assertIn("25 words on paper", out)
        self.assertTrue(self.vault_dir.is_dir())

    @contextlib.contextmanager
    def recovering_in_a_terminal(self):
        """Run ``init --recover`` in a terminal of its own."""
        env = {
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        }
        pid, terminal = pty.fork()
        if pid == 0:
            os.execve(sys.executable, [
                sys.executable, "-B", "-m", "noxkeep",
                "--vault", str(self.vault_dir), "init", "--recover",
                "--remote", str(self.cloud_dir),
            ], env)
        try:
            self.pid = pid
            yield terminal
        finally:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            os.close(terminal)

    def read_until(self, terminal, text):
        """Return what the terminal shows up to ``text``."""
        shown = b""
        while text not in shown:
            if not select.select([terminal], [], [], 20)[0]:
                self.fail(f"{text!r} is missing in {shown!r}")
            shown += os.read(terminal, 4096)
        return shown

    def test_pasted_lines(self):
        """All lines are read, none is shown, whenever they arrive."""
        code, out, err = self.init_vault(self.vault_dir, self.cloud_dir, PASS)
        self.assertEqual(code, 0, err)
        lines = [f"{x}\n".encode() for x in self.extract_recovery_code(out)]
        words = re.findall(rb"[a-z]+", b"".join(lines))
        for name, pieces in (
            ("at once", [b"".join(lines)]),
            ("line by line", lines),
            ("word by word", [b"%s\n" % word for word in words]),
            ("a line too much", [b"".join(lines) + b"\n"]),
        ):
            self.vault_dir = self.root / name
            with (
                self.subTest(name),
                self.recovering_in_a_terminal() as terminal,
            ):
                shown = self.read_until(terminal, b"Recovery code: ")
                for piece in pieces:
                    os.write(terminal, piece)
                shown += self.read_until(terminal, b"New passphrase: ")
                os.write(terminal, f"{PASS}\n".encode())
                shown += self.read_until(terminal, b"Repeat passphrase: ")
                os.write(terminal, f"{PASS}\n".encode())
                shown += self.read_until(terminal, b"vault opened")
                self.assertNotIn(PASS.encode(), shown)
                # "phrase" can be one of the words.
                shown = re.sub(rb"(New|Repeat) passphrase: ", b"", shown)
                for word in words:
                    if len(word) > 5:
                        self.assertNotIn(word, shown)

    def test_wrong_word_is_told_before_the_passphrase(self):
        """It is not taken for the end of the words."""
        words = ["zebra", "xxxx", *["zebra"] * 23]
        code, _out, err = self.run_cli(
            ["--vault", str(self.vault_dir), "init", "--recover",
             "--remote", str(self.cloud_dir)],
            words,
        )
        self.assertEqual(code, 1)
        self.assertIn("word 2 of the recovery code is not on", err)
        self.assertNotIn("xxxx", err)

        prompts = []
        answers = iter(words)

        def ask(prompt, more=False):
            prompts.append(prompt)
            return next(answers)

        with self.assertRaises(RecoveryCodeError):
            _ask_recovery_code(ask)
        self.assertEqual(
            prompts[:3],
            ["Recovery code: ", "More words (1 of 25): ",
             "More words (2 of 25): "],
        )
        self.assertEqual(len(prompts), 25)

    def echoes(self, terminal, on=False):
        """Return if the terminal shows what is typed, or turn it on."""
        mode = termios.tcgetattr(terminal)
        if on:
            mode[3] |= termios.ECHO
            termios.tcsetattr(terminal, termios.TCSANOW, mode)
        return bool(mode[3] & termios.ECHO)

    def test_hidden_again_after_a_pause(self):
        """After Ctrl+Z, a shell lets the terminal show what is typed."""
        with self.recovering_in_a_terminal() as terminal:
            self.read_until(terminal, b"Recovery code: ")
            os.kill(self.pid, signal.SIGSTOP)
            os.waitpid(self.pid, os.WUNTRACED)
            self.assertTrue(self.echoes(terminal, on=True))
            os.kill(self.pid, signal.SIGCONT)
            end = time.monotonic() + 20
            while self.echoes(terminal):
                self.assertLess(time.monotonic(), end)
                time.sleep(0.01)
            # Each question makes sure of it, too.
            self.echoes(terminal, on=True)
            os.write(terminal, b"zebra\n")
            self.read_until(terminal, b"More words")
            self.assertFalse(self.echoes(terminal))

    def test_terminal_closed_at_a_question(self):
        errors = self.root / "errors"
        for number, answer in enumerate((b"", b"zebra\n")):
            pid, terminal = pty.fork()
            if pid == 0:
                os.dup2(os.open(errors, os.O_WRONLY | os.O_CREAT), 2)
                os.chdir(Path(__file__).resolve().parents[1])
                os.execv(sys.executable, [
                    sys.executable, "-B", "-m", "noxkeep",
                    "--vault", str(self.vault_dir), "init", "--recover",
                    "--remote", str(self.cloud_dir),
                ])
            with self.subTest(number):
                try:
                    self.read_until(terminal, b"Recovery code: ")
                    if answer:
                        os.write(terminal, answer)
                        self.read_until(terminal, b"More words")
                finally:
                    os.close(terminal)
                    status = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
                self.assertEqual(status, 128 + signal.SIGHUP)
                self.assertEqual(errors.read_text(), "")

    def test_a_crash_writes_no_memory_to_a_file(self):
        with self.recovering_in_a_terminal() as terminal:
            self.read_until(terminal, b"Recovery code: ")
            limits = Path(f"/proc/{self.pid}/limits").read_text()
            self.assertRegex(limits, r"Max core file size +0 +0 ")

    def test_terminal_shows_typing_again_afterwards(self):
        for name, answer, message in (
            ("wrong", b"zebra\n\n", b"has 25 words, not 1"),
            ("Ctrl+C", b"\x03", b"interrupted"),
            ("Ctrl+D", b"\x04", b"no passphrase given"),
        ):
            with (
                self.subTest(name),
                self.recovering_in_a_terminal() as terminal,
            ):
                self.read_until(terminal, b"Recovery code: ")
                self.assertFalse(self.echoes(terminal))
                os.write(terminal, answer)
                self.read_until(terminal, message)
                end = time.monotonic() + 20
                while not self.echoes(terminal):
                    self.assertLess(time.monotonic(), end)
                    time.sleep(0.01)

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

        # In one line, or as it is printed.
        words = re.findall("[a-z]+", " ".join(recovery_code))
        for name, answers in (
            ("other", [" ".join(recovery_code)]),
            ("lines", [" ".join(words[:12]), " ".join(words[12:])]),
            ("vault2", recovery_code),
        ):
            second = self.root / name
            code, out, err = self.init_recover_vault(
                second, self.cloud_dir, answers, NEW_PASS
            )
            self.assertEqual(code, 0, err)
            self.assert_no_traceback(err)
            for line in recovery_code:
                self.assertNotIn(line, out + err)

        # Codes from before there were words are still good.
        key = open_vault(self.vault_dir, PASS).master_key
        code, out, err = self.init_recover_vault(
            self.root / "old", self.cloud_dir, [old_recovery_code(key)],
            NEW_PASS,
        )
        self.assertEqual(code, 0, err)

        # An empty line ends it.
        code, out, err = self.init_recover_vault(
            self.root / "third", self.cloud_dir, [*recovery_code[:4], ""],
            NEW_PASS,
        )
        self.assertEqual(code, 1)
        self.assertIn("has 25 words, not 20", err)
        self.assert_nothing_created(self.root / "third")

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

    def delete(self, answer, *paths):
        """Run ``delete`` in copies of the vault and the cloud."""
        cloud = self.root / "cloud-copy"
        if not cloud.exists():
            shutil.copytree(type(self).cloud_dir, cloud)
            config = self.vault_dir / "config.json"
            config.write_text(config.read_text().replace(
                str(type(self).cloud_dir), str(cloud)
            ))
        with patch("sys.stdin", io.StringIO(answer)):
            result = self.run_cli(
                ["--vault", str(self.vault_dir), "delete", *paths], [PASS]
            )
        _code, out, _err = self.run_cli(
            ["--vault", str(self.vault_dir), "list"], [PASS]
        )
        return *result, out

    def test_delete(self):
        code, out, err, left = self.delete("y\n", "photos/sub")
        self.assertEqual(code, 0, err)
        self.assertEqual(
            out,
            "deleted: photos/sub/b.txt\ndeleted: photos/sub/deep/c.bin\n"
            "2 files deleted\n",
        )
        self.assertIn("Delete 2 files (269 B) from the vault?", err)
        self.assertIn("cannot be undone", err)
        self.assert_list_ends_with(left, "1 files")
        self.assertIn("photos/a.txt", left)

    def test_delete_needs_a_yes(self):
        for answer in ("", "\n", "n\n", "yep\n", "photos\n"):
            with self.subTest(answer=answer):
                code, out, err, left = self.delete(answer, "photos/a.txt")
                self.assertEqual((code, out), (1, ""))
                self.assertIn("nothing was deleted", err)
                self.assert_list_ends_with(left, "3 files")

    def test_create_folder(self):
        self.delete("n\n", "photos/a.txt")  # Work with copies.
        before = ["--vault", str(self.vault_dir)]
        code, out, err = self.run_cli(
            [*before, "create-folder", "photos/new/"], [PASS]
        )
        self.assertEqual((code, out, err), (0, "created: photos/new/\n", ""))
        code, _out, err = self.run_cli(
            [*before, "create-folder", "photos/new"], [PASS]
        )
        self.assertEqual(code, 1)
        self.assertIn("already in the vault", err)
        _code, out, _err = self.run_cli([*before, "list"], [PASS])
        self.assertRegex(out, r"(?m)^     empty {18}photos/new/$")
        self.assert_list_ends_with(out, "3 files")
        code, out, err, left = self.delete("y\n", "photos")
        self.assertIn("3 files (275 B) and 1 empty folder from", err)
        self.assertIn("deleted: photos/new/\n", out)
        self.assertIn("\n3 files and 1 empty folder deleted\n", out)
        self.assertNotIn("photos", left)

    def test_delete_without_an_input(self):
        with patch("sys.stdin", None):
            self.assertFalse(_confirmed("Delete?"))

    def test_typed_before_the_question(self):
        """The question comes late; an early ``y`` is no answer."""
        ours, theirs = pty.openpty()
        self.addCleanup(os.close, ours)
        with open(theirs, encoding="utf-8") as terminal:
            os.write(ours, b"y\n")
            time.sleep(0.2)
            err = io.StringIO()
            answer = threading.Timer(1, os.write, (ours, b"n\n"))
            answer.start()
            self.addCleanup(answer.join)
            with patch("sys.stdin", terminal), \
                    contextlib.redirect_stderr(err):
                self.assertFalse(_confirmed("Delete?"))
        self.assertEqual(err.getvalue(), "Delete? [y/N] ")

    def test_delete_with_one_wrong_path(self):
        code, _out, err, left = self.delete("y\n", "photos/a.txt", "nope")
        self.assertEqual(code, 1)
        self.assertNotIn("Delete", err)
        self.assert_list_ends_with(left, "3 files")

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
