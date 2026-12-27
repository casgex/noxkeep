"""Tests for connecting an account: the real rclone, a pretend cloud."""

import errno
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cloudvault.accounts as accounts
from cloudvault.accounts import GOOGLE, SignIn
from cloudvault.control import Control
from cloudvault.errors import CancelledError, RemoteError

from tests.fake_google import CLIENT_ID, CLIENT_SECRET, FakeGoogle
from tests.fake_microsoft import REFRESH, TOKEN, FakeMicrosoft, play_browser

OLD = "[onedrive]\ntype = local\n\n[OneDrive2]\ntype = local\n"


@unittest.skipUnless(shutil.which("rclone"), "rclone is not installed")
class SignInCase(unittest.TestCase):
    """A home folder of its own, and a pretend cloud."""

    fake = FakeMicrosoft

    def attempt(self):
        """Return a new attempt."""
        return SignIn()

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=tempfile.gettempdir())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.settings = self.root / ".config/rclone/rclone.conf"
        self.runtime = self.root / "run"
        self.runtime.mkdir(mode=0o700)
        self.microsoft = self.fake()
        self.addCleanup(self.microsoft.close)
        env = {
            **{
                key: value
                for key, value in os.environ.items()
                if not key.upper().startswith(("RCLONE_", "XDG_"))
                and not key.upper().endswith("_PROXY")
            },
            "HOME": str(self.root),
            "XDG_RUNTIME_DIR": str(self.runtime),
            **self.microsoft.env,
        }
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sign_in = self.attempt()
        self.control = Control()
        self.result = None
        self.error = None
        self.thread = threading.Thread(target=self._run)

    def tearDown(self):
        self.control.cancel()
        if self.thread.ident is not None:
            self.thread.join(20)
        self.assertEqual(list(self.runtime.iterdir()), [])
        self.assertEqual((self.sign_in.url, self.sign_in.drives), ("", []))
        self.assertNotIn(
            "UNEXPECTED", " ".join(self.microsoft.requests)
        )

    def _run(self):
        try:
            self.result = self.sign_in.run(self.control)
        except BaseException as exc:
            self.error = exc

    def wait(self, ready, seconds=20):
        """Wait until ``ready`` returns something true."""
        end = time.monotonic() + seconds
        while not (value := ready()):
            self.assertLess(time.monotonic(), end, self.error)
            time.sleep(0.01)
        return value

    def start(self):
        """Start and return the address for the browser."""
        self.thread.start()
        return self.wait(
            lambda: self.sign_in.url or not self.thread.is_alive()
        )

    def finish(self):
        """Wait for the end."""
        self.thread.join(20)
        self.assertFalse(self.thread.is_alive())

    def write_settings(self, text):
        """Give rclone settings that exist already."""
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.settings.write_text(text)
        self.settings.chmod(0o600)

    def value(self, name, key):
        """Return one setting, as rclone reads it."""
        out = subprocess.run(
            ["rclone", "config", "show", name],
            capture_output=True, text=True, check=True,
        ).stdout
        lines = dict(
            line.split(" = ", 1) for line in out.splitlines() if " = " in line
        )
        return lines.get(key)


class SignInTests(SignInCase):
    """The whole way to a OneDrive account."""

    def test_connect(self):
        url = self.start()
        address, page = play_browser(url)
        self.finish()
        self.assertIsNone(self.error)
        self.assertEqual(self.result, "onedrive")
        self.assertTrue(
            address.startswith("https://login.microsoftonline.com/common/")
        )
        self.assertIn("scope=Files.ReadWrite+offline_access", address)
        self.assertIn("go back to CloudVault", page)
        self.assertEqual(self.value("onedrive", "type"), "onedrive")
        self.assertEqual(self.value("onedrive", "drive_id"), "drive-1")
        self.assertEqual(self.value("onedrive", "drive_type"), "personal")
        token = self.value("onedrive", "token")
        self.assertIn(TOKEN, token)
        self.assertIn(REFRESH, token)
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o600)
        text = self.settings.read_text()
        self.assertNotIn("config_", text)
        self.assertNotIn("[new]", text)

    def test_existing_accounts_stay(self):
        """Also one with the same name in other letters."""
        self.write_settings(OLD)
        play_browser(self.start())
        self.finish()
        self.assertEqual(self.result, "onedrive3")
        self.assertTrue(self.settings.read_text().startswith(OLD.strip()))

    def test_account_that_appears_during_the_sign_in_stays(self):
        url = self.start()
        self.write_settings(OLD)
        play_browser(url)
        self.finish()
        self.assertEqual(self.result, "onedrive3")
        self.assertTrue(self.settings.read_text().startswith(OLD.strip()))

    def test_choose_a_drive(self):
        self.microsoft.drives = [("bad", "Bundles"), ("good", "OneDrive")]
        play_browser(self.start())
        drives = self.wait(lambda: self.sign_in.drives)
        self.assertEqual(self.sign_in.url, "")
        self.assertEqual(
            drives,
            [("bad", "Bundles (personal)"), ("good", "OneDrive (personal)")],
        )
        self.assertFalse(self.settings.exists())
        self.sign_in.choose("good")
        self.finish()
        self.assertIsNone(self.error)
        self.assertEqual(self.value("onedrive", "drive_id"), "good")

    def test_unknown_drive(self):
        self.microsoft.drives = [("a", "A"), ("b", "B")]
        play_browser(self.start())
        self.wait(lambda: self.sign_in.drives)
        self.sign_in.choose("c")
        self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assertIn("unknown drive", str(self.error))
        self.assertFalse(self.settings.exists())

    def assert_nothing_left(self, before):
        """The settings are as before, and rclone no longer listens."""
        self.assertEqual(self.settings.read_text(), before)
        with socket.socket() as sock:
            self.assertNotEqual(
                sock.connect_ex(("127.0.0.1", 53682)), 0
            )

    def test_cancel_while_waiting_for_the_browser(self):
        self.write_settings(OLD)
        self.start()
        began = time.monotonic()
        self.assertTrue(self.control.cancel())
        self.finish()
        self.assertLess(time.monotonic() - began, 2)
        self.assertIsInstance(self.error, CancelledError)
        self.assert_nothing_left(OLD)

    def test_cancel_while_choosing(self):
        self.write_settings(OLD)
        self.microsoft.drives = [("a", "A"), ("b", "B")]
        play_browser(self.start())
        self.wait(lambda: self.sign_in.drives)
        self.assertTrue(self.control.cancel())
        self.finish()
        self.assertIsInstance(self.error, CancelledError)
        self.assert_nothing_left(OLD)

    def test_cancel_at_the_last_moment(self):
        self.write_settings(OLD)
        real = accounts._free_name

        def late(*args):
            self.control.cancel()
            return real(*args)

        with patch.object(accounts, "_free_name", late):
            play_browser(self.start())
            self.finish()
        self.assertIsInstance(self.error, CancelledError)
        self.assert_nothing_left(OLD)

    def test_too_late_to_cancel(self):
        answers = []
        real = accounts._Rclone.call

        def call(rclone, path, params, *args):
            if params.get("name") == "onedrive":
                answers.append(self.control.cancel())
            return real(rclone, path, params, *args)

        with patch.object(accounts._Rclone, "call", call):
            play_browser(self.start())
            self.finish()
        self.assertEqual(answers, [False])
        self.assertEqual((self.result, self.error), ("onedrive", None))

    def test_refused_in_the_browser(self):
        self.write_settings(OLD)
        _address, page = play_browser(self.start(), refuse=True)
        self.finish()
        self.assertIn("did not work", page)
        self.assertNotIn("<b>", page)
        self.assertIsInstance(self.error, RemoteError)
        self.assertIn("refused", str(self.error))
        self.assertFalse(self.control.cancel())
        self.assert_nothing_left(OLD)

    def test_text_from_a_web_page_is_not_shown(self):
        """Any page in the browser can send such an answer."""
        for error, end in (
            ("Your computer is infected", "in the browser"),
            ("server_error", "in the browser (server_error)"),
        ):
            with self.subTest(error):
                self.sign_in, self.control = SignIn(), Control()
                self.thread = threading.Thread(target=self._run)
                _address, page = play_browser(
                    self.start(), error=error, state="wrong"
                )
                self.finish()
                self.assertIn("did not work", page)
                self.assertNotIn("infected", page)
                self.assertNotIn("+00", page)
                self.assertTrue(str(self.error).endswith(end), self.error)

    def test_onedrive_errors_do_not_name_google(self):
        self.microsoft.token_error = "invalid_client"
        play_browser(self.start())
        self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assertIn("could not be connected", str(self.error))
        self.assertNotIn("Google", str(self.error))
        self.assertFalse(self.settings.exists())

    def test_page_of_an_earlier_attempt(self):
        """Its answer has another state; neither is shown."""
        url = self.start()
        _address, page = play_browser(url, state="old-state")
        self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assertIn("earlier attempt", str(self.error))
        for text in (page, str(self.error)):
            self.assertNotIn("old-state", text)
            self.assertNotIn(url.split("state=")[1], text)

    def test_unusable_drive(self):
        self.microsoft.drives = [("bad", "Bundles"), ("good", "OneDrive")]
        self.microsoft.unusable = ["bad"]
        play_browser(self.start())
        self.wait(lambda: self.sign_in.drives)
        self.sign_in.choose("bad")
        self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assertIn("take another one", str(self.error))
        self.assertNotIn("{", str(self.error))
        self.assertFalse(self.settings.exists())

    def test_no_token(self):
        self.write_settings(OLD)
        self.microsoft.token_error = "invalid_grant"
        play_browser(self.start())
        self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assertLess(len(str(self.error)), 400)
        self.assert_nothing_left(OLD)

    def test_no_drive(self):
        self.write_settings(OLD)
        self.microsoft.drives = []
        play_browser(self.start())
        self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assertIn("could not be connected: ", str(self.error))
        self.assert_nothing_left(OLD)

    def test_another_sign_in_is_open(self):
        with socket.create_server(("127.0.0.1", 53682)):
            self.thread.start()
            self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assertIn("another sign-in", str(self.error))

    def test_nobody_else_can_catch_the_code(self):
        """The browser may take "localhost" for ::1."""
        self.start()
        for address in ("::1", "::"):
            with self.subTest(address), socket.socket(
                socket.AF_INET6, socket.SOCK_STREAM
            ) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                with self.assertRaises(OSError):
                    sock.bind((address, 53682))
        # A browser that tries ::1 first must go on to 127.0.0.1.
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection(("::1", 53682), 5)

    def test_somebody_listens_already_on_the_second_address(self):
        with socket.create_server(
            ("::1", 53682), family=socket.AF_INET6
        ):
            self.thread.start()
            self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assertIn("another sign-in", str(self.error))

    def test_computer_without_ipv6(self):
        real = socket.socket

        def no_ipv6(family=-1, *args, **kwargs):
            if family == socket.AF_INET6:
                raise OSError(errno.EAFNOSUPPORT, "no IPv6")
            return real(family, *args, **kwargs)

        with (
            patch.object(accounts.socket, "socket", no_ipv6),
            accounts._second_address_taken(),
        ):
            pass

    def test_variables_cannot_open_rclone(self):
        """They could let others give orders, or log the token."""
        log = self.root / "log"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        os.environ.update(
            RCLONE_RC_ADDR=f"127.0.0.1:{port}",
            RCLONE_LOG_FILE=str(log),
            RCLONE_LOG_LEVEL="DEBUG",
            RCLONE_DUMP="headers,bodies",
            RCLONE_CONFIG=str(self.root / "elsewhere"),
        )
        url = self.start()
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", port), 5)
        play_browser(url)
        self.finish()
        self.assertEqual(self.result, "onedrive")
        self.assertFalse(log.exists())
        self.assertIn(TOKEN, (self.root / "elsewhere").read_text())
        self.assertFalse(self.settings.exists())

    def pretend_rclone(self, script):
        """Put a program called rclone before the real one."""
        tools = self.root / "tools"
        tools.mkdir()
        path = tools / "rclone"
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)
        os.environ["PATH"] = f"{tools}:{os.environ['PATH']}"

    def test_old_rclone(self):
        self.pretend_rclone("echo rclone v1.74.3")
        self.thread.start()
        self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assertIn("needs rclone 1.75 or newer", str(self.error))
        self.assertIn("this is 1.74", str(self.error))

    def test_unusual_version(self):
        for text in ("rclone v1.75.0", "rclone v2.0", "rclone beta", ""):
            with (
                self.subTest(text),
                patch.object(accounts, "_output", lambda *_args, t=text: t),
            ):
                accounts._check_version(Control())

    def test_cancel_while_rclone_hangs(self):
        self.pretend_rclone("exec sleep 15")
        self.thread.start()
        time.sleep(0.3)
        began = time.monotonic()
        self.assertTrue(self.control.cancel())
        self.finish()
        self.assertLess(time.monotonic() - began, 2)
        self.assertIsInstance(self.error, CancelledError)

    def test_nobody_signs_in(self):
        with patch.object(accounts, "SIGN_IN_SECONDS", 0.5):
            self.thread.start()
            self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assertIn("too long", str(self.error))
        self.assertFalse(self.settings.exists())

    def test_rclone_is_killed(self):
        self.write_settings(OLD)
        self.start()
        for number in self.running():
            os.kill(number, signal.SIGKILL)
        self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assert_nothing_left(OLD)

    def test_rclone_is_killed_while_choosing(self):
        self.write_settings(OLD)
        self.microsoft.drives = [("a", "A"), ("b", "B")]
        play_browser(self.start())
        self.wait(lambda: self.sign_in.drives)
        for number in self.running():
            os.kill(number, signal.SIGKILL)
        self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assert_nothing_left(OLD)

    def running(self):
        """Return the numbers of the rclone processes of this test."""
        mine = []
        for path in Path("/proc").glob("[0-9]*/cmdline"):
            try:
                if str(self.runtime).encode() in path.read_bytes():
                    mine.append(int(path.parent.name))
            except OSError:
                pass
        return mine

    def test_secrets_stay_private(self):
        """Nothing in a command line; only this user reaches the socket."""
        seen = []
        real = subprocess.Popen

        def popen(command, *args, **kwargs):
            seen.append(" ".join(command))
            return real(command, *args, **kwargs)

        self.microsoft.drives = [("a", "A"), ("b", "B")]
        with patch.object(subprocess, "Popen", popen):
            url = self.start()
            state = url.split("state=")[1]
            [folder] = self.runtime.iterdir()
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
            self.assertEqual(len(self.running()), 1)
            play_browser(url)
            self.wait(lambda: self.sign_in.drives)
            own = folder / "rclone.conf"
            self.assertIn(TOKEN, own.read_text())
            self.sign_in.choose("a")
            self.finish()
        self.assertIsNone(self.error)
        self.assertGreater(len(seen), 3)
        for secret in (state, TOKEN, REFRESH, "made-up-code"):
            self.assertNotIn(secret, "\n".join(seen))
        self.assertEqual(self.running(), [])

    def test_settings_with_a_password(self):
        text = (
            "# Encrypted rclone configuration File\n\n"
            "RCLONE_ENCRYPT_V0:\nx\n"
        )
        self.write_settings(text)
        self.thread.start()
        self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assertIn("password", str(self.error))
        self.assertEqual(self.settings.read_text(), text)

    @unittest.skipIf(os.geteuid() == 0, "root may write everywhere")
    def test_settings_that_cannot_be_written(self):
        self.write_settings(OLD)
        self.settings.parent.chmod(0o500)
        self.addCleanup(self.settings.parent.chmod, 0o700)
        play_browser(self.start())
        self.thread.join(60)
        self.assertIsInstance(self.error, RemoteError)
        self.assertIn("could not save", str(self.error))
        self.assertEqual(self.settings.read_text(), OLD)

    def test_no_rclone(self):
        with patch.dict(os.environ, {"PATH": str(self.root)}):
            self.thread.start()
            self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assertIn("not installed", str(self.error))

    def test_foreign_address_is_not_opened(self):
        real = accounts._Rclone.call

        def call(rclone, path, params, *args):
            answer = real(rclone, path, params, *args)
            if path == "config/oauthstatus" and "authUrl" in answer:
                answer["authUrl"] = "file:///etc/passwd"
                asked.append(answer)
            return answer

        asked = []
        with patch.object(accounts._Rclone, "call", call):
            self.thread.start()
            self.wait(lambda: len(asked) > 2)
            self.assertEqual(self.sign_in.url, "")
            self.control.cancel()
            self.finish()

    def test_without_a_runtime_folder(self):
        for value in ("", ".", str(self.root / "missing")):
            with (
                self.subTest(value),
                patch.dict(os.environ, {"XDG_RUNTIME_DIR": value}),
            ):
                self.assertIsNone(accounts._private_place())


class TextTests(unittest.TestCase):
    """The name of a new account, and messages of rclone."""

    def test_long_message(self):
        text = str(accounts._explain("a\n b " + "x" * 5000))
        self.assertIn(": a b x", text)
        self.assertLess(len(text), 400)

    def test_free_name(self):
        for taken, name in (
            ([], "onedrive"),
            (["gdrive"], "onedrive"),
            (["onedrive"], "onedrive2"),
            (["ONEDRIVE", "onedrive2", "onedrive4"], "onedrive3"),
        ):
            with self.subTest(taken):
                self.assertEqual(accounts._free_name("onedrive", taken), name)


class GoogleTests(SignInCase):
    """The whole way to a Google Drive account with an own ID."""

    fake = FakeGoogle

    def attempt(self, client_id=CLIENT_ID, client_secret=CLIENT_SECRET):
        """Return a new attempt."""
        return SignIn(GOOGLE, client_id, client_secret)

    def test_connect(self):
        self.write_settings("[gdrive]\ntype = local\n")
        address, page = play_browser(self.start())
        self.finish()
        self.assertIsNone(self.error)
        self.assertEqual(self.result, "gdrive2")
        self.assertTrue(address.startswith("https://accounts.google.com/"))
        self.assertIn(f"client_id={CLIENT_ID}&", address)
        self.assertIn(
            "scope=https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fdrive.file&",
            address,
        )
        self.assertNotIn(CLIENT_SECRET, address + page)
        self.assertEqual(self.value("gdrive2", "type"), "drive")
        self.assertEqual(self.value("gdrive2", "client_id"), CLIENT_ID)
        self.assertEqual(self.value("gdrive2", "client_secret"), CLIENT_SECRET)
        self.assertEqual(self.value("gdrive2", "scope"), "drive.file")
        token = self.value("gdrive2", "token")
        self.assertIn(TOKEN, token)
        self.assertIn(REFRESH, token)
        text = self.settings.read_text()
        self.assertTrue(text.startswith("[gdrive]\ntype = local\n"))
        self.assertNotIn("config_", text)
        self.assertNotIn("[new]", text)
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o600)

    def test_new_account_is_usable(self):
        """Not only its settings: rclone can list it."""
        play_browser(self.start())
        self.finish()
        self.assertEqual(self.result, "gdrive")
        subprocess.run(
            ["rclone", "lsjson", "gdrive:"], check=True, capture_output=True
        )

    def test_wrong_secret(self):
        self.sign_in = self.attempt(client_secret="another-secret")
        play_browser(self.start())
        self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assertIn("did not accept the client ID", str(self.error))
        self.assertNotIn("another-secret", str(self.error))
        self.assertFalse(self.settings.exists())

    def test_drive_api_refuses(self):
        for reason, text in (
            ("accessNotConfigured", "is not switched on"),
            ("insufficientPermissions", "no access to Drive"),
        ):
            with self.subTest(reason):
                self.microsoft.refusal = reason
                self.sign_in, self.control = self.attempt(), Control()
                self.thread = threading.Thread(target=self._run)
                play_browser(self.start())
                self.finish()
                self.assertIsInstance(self.error, RemoteError)
                self.assertIn(text, str(self.error))
                self.assertNotIn("12345", str(self.error))
                self.assertFalse(self.settings.exists())

    def test_error_beside_a_question(self):
        """rclone can also report an error together with its question."""
        rclone = Mock()
        rclone.call.return_value = {
            "State": "x", "Error": "Reason: accessNotConfigured"
        }
        with self.assertRaisesRegex(RemoteError, "is not switched on"):
            self.sign_in._sign_in(rclone)

    def test_refused_in_the_browser(self):
        play_browser(self.start(), refuse=True)
        self.finish()
        self.assertIn("refused in the browser", str(self.error))
        self.assertFalse(self.settings.exists())

    def test_cancel(self):
        self.start()
        self.assertTrue(self.control.cancel())
        self.finish()
        self.assertIsInstance(self.error, CancelledError)
        self.assertFalse(self.settings.exists())

    def test_secret_is_in_no_command_line(self):
        self.start()
        found = subprocess.run(
            ["pgrep", "-a", "-P", str(os.getpid())],
            capture_output=True, text=True, check=True,
        ).stdout
        ours = [line for line in found.splitlines() if "rclone rcd" in line]
        self.assertEqual(len(ours), 1)
        self.assertNotIn(CLIENT_SECRET, ours[0])
        self.assertNotIn(CLIENT_ID, ours[0])

    def test_wrong_values_reach_nobody(self):
        """They could add lines to the settings of rclone."""
        for client_id, client_secret, text in (
            ("", CLIENT_SECRET, "not a client ID"),
            ("123", CLIENT_SECRET, "not a client ID"),
            (CLIENT_ID + "\n[x]", CLIENT_SECRET, "not a client ID"),
            (CLIENT_ID + "\n", CLIENT_SECRET, "not a client ID"),
            ("a b" + CLIENT_ID, CLIENT_SECRET, "not a client ID"),
            (CLIENT_SECRET, CLIENT_ID, "not a client ID"),
            (CLIENT_ID, CLIENT_ID, "not a client secret"),
            (CLIENT_ID, "", "not a client secret"),
            (CLIENT_ID, "a\ntype = local", "not a client secret"),
            (CLIENT_ID, "two words", "not a client secret"),
        ):
            with (
                self.subTest((client_id, client_secret)),
                patch.object(accounts.subprocess, "Popen") as popen,
            ):
                with self.assertRaises(RemoteError) as caught:
                    self.attempt(client_id, client_secret).run(Control())
                self.assertIn(text, str(caught.exception))
                popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
