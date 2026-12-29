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

import noxkeep.accounts as accounts
from noxkeep.accounts import (
    GOOGLE,
    ImportSignIn,
    ReadAccess,
    Renewal,
    SignIn,
)
from noxkeep.control import Control
from noxkeep.errors import AccessEndedError, CancelledError, RemoteError
from noxkeep.index import Index, write_index
from noxkeep.remote import Remote
from noxkeep.vault import Vault

from tests.fake_google import (
    CLIENT_ID,
    CLIENT_SECRET,
    READ_REFRESH,
    READ_TOKEN,
    FakeGoogle,
)
from tests.fake_microsoft import (
    REFRESH,
    TOKEN,
    VAULT,
    FakeMicrosoft,
    play_browser,
)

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
        self.assertIn("go back to Noxkeep", page)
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
        self.assertEqual((self.result, self.error), ("onedrive", None))
        self.assertEqual(answers, [False])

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


ENDED = (
    '{"access_token":"old","token_type":"Bearer","refresh_token":"old",'
    '"expiry":"2026-01-01T00:00:00Z"}'
)
KEY = bytes(range(32))
OTHER = "[other]\ntype = drive\nscope = drive\ntoken = keep\n\n"


def renewal(target):
    """Return an attempt for the vault with the key ``KEY``."""
    vault = Vault(Path("unused"), Remote(target), KEY, "0" * 32)
    return Renewal(target, vault.owns_index)


class LeftSocketTests(SignInCase):
    """rclone can end without removing its socket."""

    def test_next_rclone_starts(self):
        for _ in range(2):
            with accounts._Rclone(self.runtime, None, self.control) as rclone:
                rclone.call("rc/noop", {})
                rclone._proc.kill()
        self.assertEqual(list(self.runtime.iterdir()), [])


class RemovalTests(SignInCase):
    """Taking an account out of the settings of rclone."""

    text = (
        "[mine]\ntype = drive\nclient_id = made-up\ntoken = {}\n\n"
        "[mine2]\ntype = onedrive\ndrive_type = personal\n\n"
        "[box]\ntype = dropbox\n"
    )

    def google(self, name="mine"):
        """Return an account of Google Drive."""
        return accounts.Account(name, "Google Drive", True)

    def refused(self, name, words):
        """Check that ``name`` stays, and why."""
        before = self.settings.read_text()
        for call, given in (
            (accounts.look_up_account, name),
            (accounts.remove_account, self.google(name)),
        ):
            with self.assertRaises(RemoteError) as caught:
                call(given, Control())
            self.assertIn(words, str(caught.exception))
        self.assertEqual(self.settings.read_text(), before)

    def test_remove(self):
        self.write_settings(self.text)
        self.assertEqual(
            accounts.look_up_account("mine", Control()),
            accounts.Account("mine", "Google Drive", True),
        )
        self.assertEqual(
            accounts.look_up_account("mine2", Control()),
            accounts.Account("mine2", "OneDrive Personal", False),
        )
        self.assertEqual(self.settings.read_text(), self.text)
        accounts.remove_account(self.google(), Control())
        self.assertEqual(
            self.settings.read_text().strip(),
            self.text[self.text.index("[mine2]"):].strip(),
        )
        self.assertEqual(self.microsoft.requests, [])
        accounts.remove_account(
            accounts.Account("mine2", "OneDrive Personal", False), Control()
        )
        self.assertEqual(
            self.settings.read_text().strip(),
            self.text[self.text.index("[box]"):].strip(),
        )

    def test_last_account(self):
        self.write_settings("[mine]\ntype = drive\nclient_id = x\n")
        accounts.remove_account(self.google(), Control())
        self.assertEqual(self.settings.read_text().strip(), "")

    def test_changed_since_the_question(self):
        text = "[mine]\ntype = onedrive\n"
        self.write_settings(text)
        with self.assertRaises(RemoteError) as caught:
            accounts.remove_account(self.google(), Control())
        self.assertIn("changed", str(caught.exception))
        self.assertEqual(self.settings.read_text(), text)

    def test_names_that_are_refused(self):
        self.write_settings(self.text + "\n[--config]\ntype = drive\n")
        for name in ("missing", "Mine", "", "--config"):
            with self.subTest(name):
                self.refused(name, "does not know")
        self.refused("box", "rclone config delete box")

    def test_needed_by_another_account(self):
        for place, needed in (
            ("mine:folder", True),
            ("mine,scope=drive:folder", True),
            ("other:a mine:b", True),
            ('"mine:b"', True),
            ("mine2:folder", False),
            ("not-mine:folder", False),
            ("other:mine", False),
        ):
            with self.subTest(place):
                self.write_settings(
                    f"{self.text}\n[secret]\ntype = crypt\n"
                    f"remote = {place}\n"
                )
                if needed:
                    self.refused("mine", "secret")
                else:
                    accounts.remove_account(self.google(), Control())
                    self.assertNotIn("[mine]", self.settings.read_text())

    def test_settings_with_a_password(self):
        self.write_settings("RCLONE_ENCRYPT_V0:\nabc\n")
        self.refused("mine", "cannot read")

    @unittest.skipIf(os.geteuid() == 0, "root may write everywhere")
    def test_settings_that_cannot_be_written(self):
        self.write_settings(self.text)
        self.settings.parent.chmod(0o500)
        self.addCleanup(self.settings.parent.chmod, 0o700)
        with self.assertRaises(RemoteError) as caught:
            accounts.remove_account(self.google(), Control())
        self.assertIn("could not remove", str(caught.exception))
        self.assertEqual(self.settings.read_text(), self.text)

    def test_cancelled(self):
        self.write_settings(self.text)
        control = Control()
        control.cancel()
        with self.assertRaises(CancelledError):
            accounts.remove_account(self.google(), control)
        self.assertEqual(self.settings.read_text(), self.text)


class RenewalTests(SignInCase):
    """Signing in again to the OneDrive account of a vault."""

    account = (
        "[mine]\ntype = onedrive\ndrive_id = drive-1\n"
        "drive_type = personal\naccess_scopes = Files.ReadWrite "
        "offline_access\nchunk_size = 20Mi\ntoken = {}\n"
    )

    def setUp(self):
        super().setUp()
        self.microsoft.vault = VAULT
        self.microsoft.content = {"f3": self.index(KEY)}
        self.before = OTHER + self.account.format(ENDED)
        self.write_settings(self.before)

    def attempt(self, target="mine:noxkeep"):
        """Return a new attempt."""
        return renewal(target)

    def index(self, key):
        """Return an encrypted index."""
        with tempfile.TemporaryDirectory(dir=self.root) as temp:
            file = Path(temp, "index")
            write_index(Index("0" * 32, 1, {}), file, key, Path(temp))
            return file.read_bytes()

    def assert_unchanged(self):
        self.assertEqual(self.settings.read_text(), self.before)

    def test_renew(self):
        """The vault is readable afterwards, and only the token is new."""
        remote = Remote("mine:noxkeep")
        with self.assertRaises(AccessEndedError) as caught:
            remote.names("index")
        self.assertEqual(caught.exception.account, "mine")
        self.assertIn("reconnect mine:", str(caught.exception))
        play_browser(self.start())
        self.finish()
        self.assertIsNone(self.error)
        self.assertEqual(self.result, "mine")
        self.assertIn(TOKEN, self.value("mine", "token"))
        self.assertIn(REFRESH, self.value("mine", "token"))
        self.assertEqual(remote.names("index"), ["000000000001.cvlt"])

        def rest(text):
            return sorted(
                line
                for line in text.splitlines()
                if line and not line.startswith("token = {")
            )

        self.assertEqual(rest(self.settings.read_text()), rest(self.before))
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o600)

    def test_access_taken_back(self):
        """The cloud refuses an access that did not run out yet."""
        self.microsoft.taken_back = True
        self.write_settings(
            self.before.replace("2026-01-01", "2999-01-01")
        )
        remote = Remote("mine:noxkeep")
        local = self.root / "file"
        local.write_bytes(b"x")
        name = "index/000000000001.cvlt"
        for control in (None, Control()):
            remote.control = control
            for call in (
                lambda: remote.names("index"),
                lambda: remote.size(name),
                lambda: remote.download(name, self.root / "new", 100),
                lambda: remote.upload(local, name),
            ):
                with self.assertRaises(AccessEndedError) as caught:
                    call()
                self.assertIsNone(caught.exception.account)

    def test_cloud_name(self):
        self.write_settings(
            "[g]\ntype = drive\n"
            "[p]\ntype = onedrive\ndrive_type = personal\n"
            "[b1]\ntype = onedrive\ndrive_type = business\n"
            "[b2]\ntype = onedrive\ndrive_type = business\n"
            "[s]\ntype = onedrive\ndrive_type = documentLibrary\n"
            "[o]\ntype = onedrive\n"
            "[box]\ntype = dropbox\n[odd]\nx = y\n"
        )
        for target, expected in (
            ("g:noxkeep", "Google Drive"),
            ("g,scope=drive:noxkeep", "Google Drive"),
            ("p:", "OneDrive Personal"),
            ("b1:noxkeep", "OneDrive Business (b1)"),
            ("b2:noxkeep", "OneDrive Business (b2)"),
            ("s:noxkeep", "SharePoint"),
            ("o:noxkeep", "OneDrive"),
            ("box:noxkeep", "box"),
            ("odd:noxkeep", "odd"),
            ("missing:noxkeep", "missing"),
            ("missing,pass=secret:noxkeep", "missing"),
            (":s3,secret_access_key=secret:noxkeep", "the cloud"),
        ):
            with self.subTest(target):
                self.assertEqual(
                    accounts.cloud_name(target, Control()), expected
                )
        self.write_settings("RCLONE_ENCRYPT_V0:\nabc\n")
        self.assertEqual(accounts.cloud_name("g:x", Control()), "g")

    def test_cloud_name_without_rclone(self):
        with patch.dict(os.environ, {"PATH": str(self.root / "none")}):
            self.assertEqual(accounts.cloud_name("g:x", Control()), "g")

    def test_can_renew(self):
        self.write_settings(
            self.before + "[box]\ntype = dropbox\n[odd]\nx = y\n"
        )
        for target, expected in (
            ("mine:noxkeep", True),
            ("mine:", True),
            ("box:noxkeep", False),
            ("odd:noxkeep", False),
            ("missing:noxkeep", False),
            ("mine,scope=drive:noxkeep", False),
            ("/a/folder", False),
        ):
            with self.subTest(target):
                self.assertIs(accounts.can_renew(target), expected)
        self.write_settings("RCLONE_ENCRYPT_V0:\nabc\n")
        self.assertIs(accounts.can_renew("mine:noxkeep"), False)

    def test_place_directly_in_the_account(self):
        self.microsoft.vault = [
            ("f2", "index", "root"), ("f3", "000000000001.cvlt", "f2")
        ]
        self.sign_in = self.attempt("mine:")
        play_browser(self.start())
        self.finish()
        self.assertEqual(self.result, "mine")

    def test_account_without_the_vault(self):
        """Somebody signed in with another account."""
        for vault in ([], VAULT[:1], VAULT[:2]):
            with self.subTest(vault):
                self.microsoft.vault = vault
                self.sign_in, self.control = self.attempt(), Control()
                self.thread = threading.Thread(target=self._run)
                play_browser(self.start())
                self.finish()
                self.assertIsInstance(self.error, RemoteError)
                self.assertIn("not in this account", str(self.error))
                self.assert_unchanged()

    def test_account_with_another_vault(self):
        """The window suggests the same name to everybody."""
        self.microsoft.content = {"f3": self.index(b"x" * 32)}
        play_browser(self.start())
        self.finish()
        self.assertIn("not in this account", str(self.error))
        self.assert_unchanged()

    def test_huge_index_is_not_downloaded(self):
        real = accounts._Rclone.call
        orders = []

        def call(rclone, path, params, *args):
            orders.append(path)
            answer = real(rclone, path, params, *args)
            for entry in answer.get("list", []):
                entry["Size"] = 2 * 1024**3
            return answer

        with patch.object(accounts._Rclone, "call", call):
            play_browser(self.start())
            self.finish()
        self.assertIn("not in this account", str(self.error))
        self.assertIn("operations/list", orders)
        self.assertNotIn("operations/copyfile", orders)
        self.assert_unchanged()

    def test_newest_index_is_damaged(self):
        names = [f"{number:012d}.cvlt" for number in range(1, 6)]
        names += ["note1.txt", "note2.txt", "note3.txt"]
        files = [(f"x{i}", name, "f2") for i, name in enumerate(names)]
        self.microsoft.vault = [*VAULT[:2], *files]
        self.microsoft.content = {file[0]: b"damaged" for file in files}
        # Only the second newest one is good.
        self.microsoft.content["x3"] = self.index(KEY)
        play_browser(self.start())
        self.finish()
        self.assertEqual((self.result, self.error), ("mine", None))

    def test_cancel(self):
        self.start()
        self.assertTrue(self.control.cancel())
        self.finish()
        self.assertIsInstance(self.error, CancelledError)
        self.assert_unchanged()

    def test_refused_in_the_browser(self):
        play_browser(self.start(), refuse=True)
        self.finish()
        self.assertIn("refused in the browser", str(self.error))
        self.assert_unchanged()

    def test_too_late_to_cancel(self):
        answers = []
        real = accounts._Rclone.call

        def call(rclone, path, params, *args):
            if path == "config/update" and params["name"] == "mine":
                answers.append(self.control.cancel())
            return real(rclone, path, params, *args)

        with patch.object(accounts._Rclone, "call", call):
            play_browser(self.start())
            self.finish()
        self.assertEqual((self.result, self.error), ("mine", None))
        self.assertEqual(answers, [False])

    def test_other_kinds_of_accounts(self):
        self.before = "[mine]\ntype = webdav\n"
        self.write_settings(self.before)
        for target in ("mine:x", "missing:x"):
            with self.subTest(target):
                self.sign_in, self.control = self.attempt(target), Control()
                self.thread = threading.Thread(target=self._run)
                self.thread.start()
                self.finish()
                self.assertIsInstance(self.error, RemoteError)
                self.assertIn("only be renewed in a terminal", str(self.error))
                self.assertEqual(self.sign_in.url, "")
                self.assert_unchanged()

    def test_access_that_is_not_saved(self):
        """rclone does not tell, so it must be looked up."""
        real = accounts._Rclone.call

        def call(rclone, path, params, *args):
            if path == "config/update" and params["name"] == "mine":
                return {}
            return real(rclone, path, params, *args)

        with patch.object(accounts._Rclone, "call", call):
            play_browser(self.start())
            self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assertIn("could not save the new access", str(self.error))
        self.assert_unchanged()

    def test_no_secret_in_a_message(self):
        self.microsoft.token_error = "server_error"
        play_browser(self.start())
        self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assertNotIn("old", str(self.error))
        self.assert_unchanged()


class OldAccountRenewalTests(SignInCase):
    """An account that was made with ``rclone config``."""

    def attempt(self):
        """Return a new attempt."""
        return renewal("mine:noxkeep")

    index = RenewalTests.index

    def test_renew(self):
        """No question about the drive, and no other setting is added."""
        self.microsoft.vault = VAULT
        self.microsoft.content = {"f3": self.index(KEY)}
        self.microsoft.drives = [("other", "Bundles"), ("drive-1", "OneDrive")]
        self.write_settings(
            "[mine]\ntype = onedrive\ndrive_id = drive-1\n"
            f"drive_type = personal\ntoken = {ENDED}\n"
        )
        play_browser(self.start())
        self.finish()
        self.assertEqual((self.result, self.error), ("mine", None))
        self.assertIn(TOKEN, self.value("mine", "token"))
        self.assertEqual(
            {
                line.split(" = ")[0]
                for line in self.settings.read_text().splitlines()
                if " = " in line
            },
            {"type", "drive_id", "drive_type", "token"},
        )


class GoogleRenewalTests(RenewalTests):
    """The same for Google Drive, with the ID of the account."""

    fake = FakeGoogle
    account = (
        f"[mine]\ntype = drive\nclient_id = {CLIENT_ID}\n"
        f"client_secret = {CLIENT_SECRET}\nscope = drive.file\n"
        "team_drive = \ntoken = {}\n"
    )

    def test_account_without_an_id(self):
        """``rclone config`` does not demand one."""
        self.microsoft.any_client = True
        self.before = OTHER + (
            f"[mine]\ntype = drive\nscope = drive\ntoken = {ENDED}\n"
        )
        self.write_settings(self.before)
        play_browser(self.start())
        self.finish()
        self.assertEqual((self.result, self.error), ("mine", None))
        self.assertIn(TOKEN, self.value("mine", "token"))
        self.assertNotIn("client_id", self.settings.read_text())

    def test_drive_api_is_off(self):
        self.microsoft.refusal = "accessNotConfigured"
        play_browser(self.start())
        self.finish()
        self.assertIn("is not switched on", str(self.error))
        self.assert_unchanged()


class ImportSignInTests(SignInCase):
    """A second access to the Google Drive of a vault, only to read."""

    fake = FakeGoogle
    account = (
        f"[mine]\ntype = drive\nclient_id = {CLIENT_ID}\n"
        f"client_secret = {CLIENT_SECRET}\nscope = drive.file\n"
        "chunk_size = 16Mi\nroot_folder_id = root-id\nteam_drive = \n"
        f'token = {{"access_token":"{TOKEN}","token_type":"Bearer",'
        f'"refresh_token":"{REFRESH}","expiry":"2999-01-01T00:00:00Z"}}\n'
    )
    index = RenewalTests.index
    assert_unchanged = RenewalTests.assert_unchanged

    def setUp(self):
        super().setUp()
        self.microsoft.vault = VAULT
        self.microsoft.content = {"f3": self.index(KEY)}
        self.before = OTHER + self.account
        self.write_settings(self.before)

    def tearDown(self):
        super().tearDown()
        log = self.microsoft.log
        self.assertNotIn("/revoke", [path for _method, path, _a in log])
        self.assertEqual(
            {method for method, _path, a in log if a} - {"GET"}, set()
        )
        self.assert_unchanged()

    def attempt(self, target="mine:noxkeep"):
        """Return a new attempt."""
        return ImportSignIn(target)

    def sign_in_with(self, target):
        """Do a whole attempt for ``target``."""
        self.sign_in, self.control = self.attempt(target), Control()
        self.result = self.error = None
        self.thread = threading.Thread(target=self._run)
        play_browser(self.start())
        self.finish()

    def test_access(self):
        self.assertIsNone(self.sign_in.access)
        address, _page = play_browser(self.start())
        self.finish()
        self.assertEqual((self.result, self.error), ("mine", None))
        self.assertIn(
            "scope=https%3A%2F%2Fwww.googleapis.com%2Fauth%2F"
            "drive.readonly&", address,
        )
        self.assertIn(f"client_id={CLIENT_ID}&", address)
        settings = dict(self.sign_in.access.settings)
        token = settings.pop("token")
        self.assertIn(READ_TOKEN, token)
        self.assertIn(READ_REFRESH, token)
        self.assertEqual(settings, {
            "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
            "root_folder_id": "root-id", "scope": "drive.readonly",
        })
        self.assertEqual(self.sign_in.access.vault, "f1")

    def test_repr_has_no_secret(self):
        access = ReadAccess(
            {"token": "a-token", "client_secret": "b-secret"}, "f1"
        )
        for text in (repr(access), str(access), f"{[access]}"):
            self.assertNotIn("a-token", text)
            self.assertNotIn("b-secret", text)

    def test_secrets_are_in_no_command_line(self):
        seen = []
        real = subprocess.Popen

        def popen(command, *args, **kwargs):
            seen.append(" ".join(command))
            return real(command, *args, **kwargs)

        with patch.object(subprocess, "Popen", popen):
            play_browser(self.start())
            self.finish()
        self.assertIsNone(self.error)
        self.assertGreater(len(seen), 3)
        for secret in (READ_TOKEN, READ_REFRESH, CLIENT_SECRET, CLIENT_ID):
            self.assertNotIn(secret, "\n".join(seen))

    def test_another_account(self):
        fake = self.microsoft
        fake.foreign = True

        def refused():
            self.sign_in_with("mine:noxkeep")
            self.assertIsInstance(self.error, RemoteError)
            self.assertIn("not in this account", str(self.error))
            self.assertIsNone(self.sign_in.access)

        refused()
        index = fake.put_folder("index", fake.put_folder("noxkeep"))
        refused()
        # A copy opens with the key, but it is not the vault.
        fake.put("000000000001.cvlt", self.index(KEY), index)
        refused()

    def test_vault_that_its_own_access_does_not_find(self):
        """Nobody has to sign in for that."""
        for vault in ([], VAULT[:1]):
            with self.subTest(vault):
                self.microsoft.vault = vault
                self.sign_in, self.control = self.attempt(), Control()
                self.thread = threading.Thread(target=self._run)
                self.thread.start()
                self.finish()
                self.assertIn("not in this account", str(self.error))
                self.assertNotIn("/token", self.microsoft.requests)

    def test_access_of_the_vault_has_ended(self):
        self.microsoft.taken_back = True
        for text in (self.before, self.before.replace("2999-", "2026-")):
            self.before = text
            self.write_settings(text)
            self.microsoft.ended = {"drive.file"}
            self.sign_in, self.control = self.attempt(), Control()
            self.thread = threading.Thread(target=self._run)
            self.thread.start()
            self.finish()
            self.assertIs(type(self.error), AccessEndedError)
            self.assertEqual(self.error.account, "mine")
            self.assertIn("reconnect mine:", str(self.error))

    def test_an_id_that_could_change_the_order(self):
        fake = self.microsoft
        number = fake.put_folder("noxkeep")
        fake.others["a,scope=drive"] = fake.others.pop(number)
        self.sign_in_with("mine:noxkeep")
        self.assertIn("invalid rclone output", str(self.error))

    def test_other_folders_with_the_name_of_the_vault(self):
        """The vault does not see those of the user, this access does."""
        fake = self.microsoft
        fake.vault = [
            ("f0", "deep", "root"), ("f1", "noxkeep", "f0"), *VAULT[1:]
        ]
        for _ in range(2):
            deep = fake.put_folder("deep")
            fake.put_folder("index", fake.put_folder("noxkeep", deep))
        fake.put_shortcut("deep", deep)
        # The user can also make one beside the real one.
        fake.put("000000000009.cvlt", b"x", fake.put_folder("index", "f1"))
        # The user's come first, as they can in the real one.
        items = fake._items
        fake._items = lambda access: dict(reversed(items(access).items()))
        for target in ("mine:deep/noxkeep", "mine:/deep/noxkeep/"):
            with self.subTest(target):
                self.sign_in_with(target)
                self.assertEqual((self.result, self.error), ("mine", None))
                self.assertEqual(self.sign_in.access.vault, "f1")
    def test_vault_directly_in_the_account(self):
        self.microsoft.vault = [
            ("f2", "index", "root"), ("f3", "000000000001.cvlt", "f2")
        ]
        self.sign_in_with("mine:")
        self.assertEqual((self.result, self.error), ("mine", None))
        self.assertEqual(self.sign_in.access.vault, "")

    def test_other_kinds_of_accounts(self):
        for kind in ("onedrive", "webdav"):
            self.before = f"[mine]\ntype = {kind}\n"
            self.write_settings(self.before)
            with self.subTest(kind):
                self.sign_in, self.control = self.attempt(), Control()
                self.thread = threading.Thread(target=self._run)
                self.thread.start()
                self.finish()
                self.assertIs(type(self.error), RemoteError)
                self.assertEqual(self.microsoft.requests, [])

    def test_cancel_and_refusal(self):
        self.start()
        self.assertTrue(self.control.cancel())
        self.finish()
        self.assertIsInstance(self.error, CancelledError)
        self.assertIsNone(self.sign_in.access)
        self.sign_in, self.control = self.attempt(), Control()
        self.thread = threading.Thread(target=self._run)
        play_browser(self.start(), refuse=True)
        self.finish()
        self.assertIn("refused in the browser", str(self.error))
        self.assertIsNone(self.sign_in.access)

    def test_cancel_at_the_last_moment(self):
        real = self.sign_in._save

        def late(*args):
            self.control.cancel()
            return real(*args)

        self.sign_in._save = late
        play_browser(self.start())
        self.finish()
        self.assertIsInstance(self.error, CancelledError)
        self.assertIsNone(self.sign_in.access)

    def test_no_secret_in_an_error(self):
        self.microsoft.token_error = "server_error"
        play_browser(self.start())
        self.finish()
        self.assertIsInstance(self.error, RemoteError)
        self.assertNotIn(CLIENT_SECRET, str(self.error))
        self.assertNotIn("made-up", str(self.error))
