"""Connecting a cloud account.

rclone does the sign-in in the browser and keeps the access. All of it
happens with settings in a temporary folder; only a finished account is
added to the real settings of rclone, in one step. So a cancelled or
failed sign-in leaves nothing behind.

rclone takes its orders through a socket in that folder, which only this
user can open. Nothing secret is in a command line or in an output.
"""

import contextlib
import errno
import http.client
import json
import os
import re
import select
import socket
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from cloudvault.control import Control
from cloudvault.errors import RemoteError

SIGN_IN_SECONDS = 15 * 60
_CALL_SECONDS = 120
# The first rclone that tells the address for the browser.
_OLDEST = (1, 75)
# The files of the user. Without this, rclone also asks for files that
# others share with the user and for SharePoint sites.
_SCOPES = "Files.ReadWrite offline_access"
# rclone always uses this port.
_PORT = 53682
_ADDRESS = f"http://127.0.0.1:{_PORT}/auth?state="
# What the browser shows at the end. It does not repeat the message that
# came with the request: any web page can send one.
_PAGE = (
    '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
    "<title>CloudVault</title></head>"
    '<body style="font-family: sans-serif; margin: 4em">'
    "{{ if .OK }}<h1>You are signed in</h1>"
    "<p>Close this page and go back to CloudVault.</p>"
    "{{ else }}<h1>The sign-in did not work</h1>"
    "<p>Go back to CloudVault and try again.</p>{{ end }}"
    "</body></html>"
)


@dataclass(frozen=True)
class _Cloud:
    """What rclone must know about one kind of account."""

    kind: str
    # The name of the first account of this kind.
    name: str
    parameters: dict[str, str]
    # What to answer to the questions of rclone.
    answers: dict[str, str]
    # The settings of a finished account.
    kept: tuple[str, ...]


ONEDRIVE = _Cloud(
    "onedrive",
    "onedrive",
    {"access_scopes": _SCOPES},
    {"config_type": "onedrive", "config_drive_ok": "true"},
    ("access_scopes", "token", "drive_id", "drive_type"),
)
# With this scope, rclone only reaches files that it created itself.
GOOGLE = _Cloud(
    "drive",
    "gdrive",
    {"scope": "drive.file"},
    {"config_change_team_drive": "false"},
    ("client_id", "client_secret", "scope", "token"),
)


class _RefusedError(Exception):
    """rclone answered with an error."""


class _Rclone:
    """A running rclone that takes orders through a private socket."""

    def __init__(
        self, folder: Path, config: Path | None, control: Control
    ) -> None:
        """Prepare it; ``config`` replaces the settings of the user."""
        self._socket = folder / ("own" if config else "real")
        self._control = control
        self._proc: subprocess.Popen[bytes] | None = None
        self._command = [
            "rclone",
            "rcd",
            "--rc-no-auth",
            f"--rc-addr=unix://{self._socket}",
            "--ask-password=false",
        ]
        if config is not None:
            self._command.append(f"--config={config}")
        else:
            # It tries this often to write its settings.
            self._command.append("--low-level-retries=2")

    def __enter__(self) -> "_Rclone":
        """Start rclone and wait until it listens."""
        try:
            self._proc = subprocess.Popen(
                self._command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=_environment(),
            )
        except FileNotFoundError as exc:
            raise RemoteError("rclone is not installed") from exc
        try:
            end = time.monotonic() + 20
            while True:
                try:
                    self._connect().close()
                    return self
                except (FileNotFoundError, ConnectionRefusedError):
                    self._look(end)
                    time.sleep(0.05)
        except OSError as exc:
            self.__exit__()
            raise RemoteError(
                f"cannot talk to rclone: {exc.strerror or exc}"
            ) from exc
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_args: object) -> None:
        """End rclone, but not a browser or anything else."""
        self._proc.terminate()
        try:
            self._proc.wait(3)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()

    def _connect(self) -> socket.socket:
        """Return a new connection."""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(20)
            sock.connect(str(self._socket))
        except BaseException:
            sock.close()
            raise
        return sock

    def _look(self, end: float) -> None:
        """Raise if there is no point in waiting any longer."""
        self._control.check()
        if self._proc.poll() is not None:
            raise RemoteError("rclone ended unexpectedly")
        if time.monotonic() > end:
            raise RemoteError("rclone or the sign-in took too long")

    def wait_for(self, ready: Callable[[], bool], seconds: float) -> None:
        """Wait until ``ready``; notice a cancel within 0.1 seconds."""
        end = time.monotonic() + seconds
        while not ready():
            self._look(end)

    def call(
        self,
        path: str,
        params: dict[str, Any],
        seconds: float = _CALL_SECONDS,
        meanwhile: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Send one order and return the answer.

        ``meanwhile`` is called about ten times a second until then.
        """
        try:
            sock = self._connect()
            with sock:
                link = http.client.HTTPConnection("localhost")
                link.sock = sock
                link.request(
                    "POST",
                    f"/{path}",
                    json.dumps(params),
                    {"Content-Type": "application/json"},
                )
                poller = select.poll()
                poller.register(sock, select.POLLIN)

                def answered() -> bool:
                    if poller.poll(100):
                        return True
                    if meanwhile is not None:
                        meanwhile()
                    return False

                self.wait_for(answered, seconds)
                answer = link.getresponse()
                data = json.loads(answer.read())
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise RemoteError("rclone gave no usable answer") from exc
        if not isinstance(data, dict):
            raise RemoteError("rclone gave no usable answer")
        if answer.status != 200:
            raise _RefusedError(str(data.get("error", "")))
        return data


def _another() -> RemoteError:
    """Return the error for a port that is in use."""
    return RemoteError(
        "another sign-in of rclone is open on this computer; close it "
        "and try again"
    )


def _explain_google(text: str) -> str:
    """Return what a refusal by Google means, or "" if it is unknown."""
    if "invalid_client" in text or "unauthorized_client" in text:
        return (
            "Google did not accept the client ID or the client secret; "
            "check that both are complete and belong together"
        )
    if "accessNotConfigured" in text or "SERVICE_DISABLED" in text:
        return (
            "the Google Drive API is not switched on for this ID; switch it "
            "on, wait a few minutes and sign in again"
        )
    if "insufficientPermissions" in text:
        return "Google gave no access to Drive; sign in again and agree to it"
    return ""


def _explain(text: str, cloud: _Cloud = ONEDRIVE) -> RemoteError:
    """Return the error for a message of rclone."""
    if "address already in use" in text:
        return _another()
    if "Auth state doesn't match" in text:
        return RemoteError(
            "the page in the browser belonged to an earlier attempt; close "
            "all sign-in pages and try again"
        )
    if "Auth Error" in text or "Parse form error" in text:
        # The rest of the message can come from any web page.
        if "access_denied" in text:
            return RemoteError("the sign-in was refused in the browser")
        found = re.search(r"remote server: ([a-z_]{1,40})\b", text)
        return RemoteError(
            "the sign-in was not completed in the browser"
            + (f" ({found[1]})" if found else "")
        )
    if cloud is GOOGLE and (known := _explain_google(text)):
        return RemoteError(known)
    if "Failed to query root for drive" in text:
        return RemoteError(
            "this drive cannot be used; sign in again and take another one, "
            "usually OneDrive"
        )
    text = " ".join(text.split())
    if len(text) > 300:
        text = text[:300] + "…"
    return RemoteError(f"the account could not be connected: {text}")


def _environment() -> dict[str, str]:
    """Return the variables for rclone.

    Variables can make rclone listen for orders from everybody, or write
    all it sends into a log. Only those that lead to its settings stay.
    """
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("RCLONE_")
        or key.startswith("RCLONE_CONFIG")
        or key in ("RCLONE_PASSWORD_COMMAND", "RCLONE_CA_CERT")
    }


def _output(control: Control, *args: str) -> str | None:
    """Return what a short rclone command writes, or None if it fails."""
    try:
        proc = subprocess.Popen(
            ["rclone", *args, "--ask-password=false"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_environment(),
        )
    except FileNotFoundError as exc:
        raise RemoteError("rclone is not installed") from exc
    except OSError as exc:
        raise RemoteError("rclone does not work") from exc
    end = time.monotonic() + 20
    with proc:
        try:
            while True:
                try:
                    out, _none = proc.communicate(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    control.check()
                    if time.monotonic() > end:
                        raise RemoteError("rclone does not answer") from None
        except BaseException:
            proc.kill()
            raise
    if proc.returncode != 0:
        return None
    return out.decode("utf-8", errors="replace")


def _check_version(control: Control) -> None:
    """Raise if this rclone is known to be too old."""
    text = _output(control, "version") or ""
    found = re.match(r"rclone v([0-9]+)\.([0-9]+)", text)
    if found and (int(found[1]), int(found[2])) < _OLDEST:
        raise RemoteError(
            "connecting an account needs rclone "
            f"{_OLDEST[0]}.{_OLDEST[1]} or newer; this is "
            f"{found[1]}.{found[2]}"
        )


def _names(control: Control) -> list[str]:
    """Return the names of the accounts that rclone knows."""
    text = _output(control, "listremotes")
    if text is None:
        raise RemoteError(
            "rclone cannot read its settings. If they are protected with a "
            'password, connect the account in a terminal with "rclone '
            'config".'
        )
    return [line.removesuffix(":") for line in text.splitlines()]


@contextlib.contextmanager
def _second_address_taken() -> Iterator[None]:
    """Keep others from listening in the place of rclone.

    Microsoft sends the browser to "localhost". That can also mean ::1,
    where rclone does not listen, and where another user of the computer
    could catch the code. The socket never listens, so the browser goes on
    to 127.0.0.1. Google always sends it there.
    """
    with contextlib.ExitStack() as stack:
        try:
            sock = stack.enter_context(
                socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            )
            sock.bind(("::1", _PORT))
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                raise _another() from None
            # This computer has no IPv6.
        yield


def _private_place() -> str | None:
    """Return a folder in memory for the temporary folder, if any."""
    place = os.environ.get("XDG_RUNTIME_DIR", "")
    if place.startswith("/") and os.access(place, os.W_OK | os.X_OK):
        return place
    return None


def _free_name(first: str, taken: list[str]) -> str:
    """Return ``first``, or with a number if that is used already."""
    used = {name.casefold() for name in taken}
    name = first
    number = 2
    while name in used:
        name = f"{first}{number}"
        number += 1
    return name


def _check_id(client_id: str, client_secret: str) -> None:
    """Raise if these cannot be a client ID and its secret from Google.

    Other characters could also add lines to the settings of rclone.
    """
    if not re.fullmatch(
        r"[A-Za-z0-9._-]+\.apps\.googleusercontent\.com", client_id
    ):
        raise RemoteError(
            "this is not a client ID of Google; it ends with "
            ".apps.googleusercontent.com"
        )
    if not re.fullmatch(r"[A-Za-z0-9._-]+", client_secret) or (
        client_secret.endswith(".apps.googleusercontent.com")
    ):
        raise RemoteError(
            "this is not a client secret of Google; copy it again, without "
            "spaces"
        )


class SignIn:
    """One attempt to connect an account.

    ``run`` does the work in a second thread. The window looks at
    ``url`` and ``drives`` and answers with ``choose``.
    """

    def __init__(
        self,
        cloud: _Cloud = ONEDRIVE,
        client_id: str = "",
        client_secret: str = "",
    ) -> None:
        """Prepare the attempt; Google needs an ID and its secret."""
        self._cloud = cloud
        self._parameters = dict(cloud.parameters)
        if cloud is GOOGLE:
            self._parameters["client_id"] = client_id
            self._parameters["client_secret"] = client_secret
        # The address for the browser, while rclone waits for the sign-in.
        self.url = ""
        # Id and text of each drive, while one must be chosen.
        self.drives: list[tuple[str, str]] = []
        self._chosen = ""
        self._answered = threading.Event()

    def choose(self, drive: str) -> None:
        """Take the drive with this id, one of ``drives``."""
        self._chosen = drive
        self._answered.set()

    def run(self, control: Control) -> str:
        """Connect the account; return its name in rclone."""
        control.begin()
        try:
            if self._cloud is GOOGLE:
                _check_id(
                    self._parameters["client_id"],
                    self._parameters["client_secret"],
                )
            # Better now than after the sign-in.
            _check_version(control)
            _names(control)
            with tempfile.TemporaryDirectory(
                prefix="cloudvault-", dir=_private_place()
            ) as temp:
                folder = Path(temp)
                own_settings = folder / "rclone.conf"
                with (
                    _second_address_taken(),
                    _Rclone(folder, own_settings, control) as own,
                ):
                    account = self._sign_in(own)
                with _Rclone(folder, None, control) as real:
                    return self._save(real, account, control)
        except _RefusedError as exc:
            raise _explain(str(exc), self._cloud) from None
        finally:
            self.url = ""
            self.drives = []
            control.end()

    def _sign_in(self, rclone: _Rclone) -> dict[str, str]:
        """Sign in and return the settings of the new account."""
        parameters = {
            **self._parameters,
            "config_auth_no_browser": "true",
            "config_template": _PAGE,
        }
        answers = self._cloud.answers
        order: dict[str, Any] = {
            "name": "new",
            "type": self._cloud.kind,
            "parameters": parameters,
            "opt": {"nonInteractive": True},
        }
        reply = rclone.call("config/create", order)
        for _ in range(20):
            if not reply.get("State"):
                break
            if reply.get("Error"):
                raise _explain(str(reply["Error"]), self._cloud)
            option = reply.get("Option") or {}
            question = option.get("Name")
            seconds: float = _CALL_SECONDS
            meanwhile = None
            if question == "config_is_local":
                result = "true"
                seconds = SIGN_IN_SECONDS

                def meanwhile() -> None:
                    self._find_url(rclone)

            elif question == "config_driveid":
                result = self._drive(rclone, option.get("Examples") or [])
            elif question in answers:
                result = answers[question]
            else:
                raise RemoteError("rclone asked something unexpected")
            order["opt"] = {
                "nonInteractive": True,
                "continue": True,
                "state": reply["State"],
                "result": result,
            }
            reply = rclone.call("config/update", order, seconds, meanwhile)
            self.url = ""
        found = rclone.call("config/get", {"name": "new"})
        account = {key: found.get(key) for key in self._cloud.kept}
        if not all(isinstance(v, str) and v for v in account.values()):
            raise RemoteError("the account could not be connected")
        if self._cloud is GOOGLE:
            # A sign-in also works while the Drive API is switched off.
            rclone.call("operations/list", {"fs": "new:", "remote": ""})
        return account

    def _find_url(self, rclone: _Rclone) -> None:
        """Ask rclone for the address that the browser must open."""
        if self.url:
            return
        url = rclone.call("config/oauthstatus", {}, 20).get("authUrl", "")
        # It is opened in the browser, so it must be what we expect.
        if isinstance(url, str) and url.startswith(_ADDRESS):
            self.url = url

    def _drive(self, rclone: _Rclone, examples: list[dict[str, str]]) -> str:
        """Return the id of the drive to use; ask if there are several."""
        drives = [(e["Value"], e.get("Help") or e["Value"]) for e in examples]
        if not drives:
            raise RemoteError("the account has no drive")
        if len(drives) == 1:
            return drives[0][0]
        self.drives = drives
        rclone.wait_for(lambda: self._answered.wait(0.1), SIGN_IN_SECONDS)
        self.drives = []
        if self._chosen not in [drive for drive, _text in drives]:
            raise RemoteError("unknown drive")
        return self._chosen

    def _save(
        self, rclone: _Rclone, account: dict[str, str], control: Control
    ) -> str:
        """Add the account to the real settings of rclone."""
        # rclone would replace an account with the same name.
        name = _free_name(self._cloud.name, _names(control))
        control.commit()
        rclone.call(
            "config/create",
            {
                "name": name,
                "type": self._cloud.kind,
                "parameters": account,
                "opt": {"nonInteractive": True},
            },
        )
        # rclone does not tell if it could not write the file.
        if name not in _names(control):
            raise RemoteError("rclone could not save the account")
        return name
