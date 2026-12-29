"""A running rclone that does many orders, one after the other or together.

Each start of rclone signs in to the cloud and looks up the folders again,
which takes seconds. It takes its orders through a socket in a folder that
only this user can open. Nothing secret is in a command line or in an output.
"""

import contextlib
import copy
import http.client
import itertools
import json
import os
import select
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterator

from noxkeep.control import Control
from noxkeep.errors import RemoteError

_CALL_SECONDS = 120
_COPY_SECONDS = 24 * 60 * 60
_STATS_SECONDS = 0.5
_END_SECONDS = 5
# Bigger pieces send big files faster. rclone keeps one piece of each file in
# memory.
_SEND_OPTIONS = (
    "--drive-chunk-size=32M",
    "--drive-upload-cutoff=32M",
    "--onedrive-chunk-size=40M",
)
_numbers = itertools.count(1)


class _RefusedError(Exception):
    """rclone answered with an error; ``status`` 404 means "not found"."""

    def __init__(self, text: str, status: int = 500) -> None:
        """Create the error with the text of rclone."""
        super().__init__(text)
        self.status = status


class _Rclone:
    """A running rclone that takes orders through a private socket."""

    def __init__(
        self,
        folder: Path,
        config: Path | None,
        control: Control,
        options: tuple[str, ...] = (),
        environment: dict[str, str] | None = None,
    ) -> None:
        """Prepare it; ``config`` replaces the settings of the user."""
        self._environment = environment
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
        self._command.extend(options)

    def __enter__(self) -> "_Rclone":
        """Start rclone and wait until it listens.

        The thread that starts it must wait for all who use it: rclone is
        told to end when that thread does, so that it never outlives Noxkeep.
        """
        # ``setpriv`` would start even if there is no rclone.
        if shutil.which("rclone") is None:
            raise RemoteError("rclone is not installed")
        command = self._command
        if shutil.which("setpriv") is not None:
            command = ["setpriv", "--pdeathsig", "TERM", "--", *command]
        try:
            self._proc = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self._environment or _environment(),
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
        # rclone does not always do this, and the next one needs the name.
        with contextlib.suppress(OSError):
            self._socket.unlink()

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
            raise _RefusedError(str(data.get("error", "")), answer.status)
        return data

    def used_by(self, control: Control) -> "_Rclone":
        """Return the same running rclone for work with this control."""
        other = copy.copy(self)
        other._control = control
        return other

    def copy_file(
        self,
        source: tuple[str, str],
        target: tuple[str, str],
        settings: dict[str, Any],
        meanwhile: Callable[[], None],
        on_bytes: Callable[[int], None] | None = None,
    ) -> None:
        """Copy one file; both places are an rclone target and a name.

        More about it in ``_copy``.
        """
        self._copy(
            "operations/copyfile",
            {
                "srcFs": source[0],
                "srcRemote": source[1],
                "dstFs": target[0],
                "dstRemote": target[1],
                "_config": settings,
            },
            meanwhile,
            on_bytes,
        )

    def copy_id(
        self,
        source: tuple[str, str],
        target: str,
        meanwhile: Callable[[], None],
        on_bytes: Callable[[int], None] | None = None,
    ) -> None:
        """Copy one file of Google Drive to the local path ``target``.

        ``source`` is an rclone target and an ID. More in ``_copy``.
        """
        self._copy(
            "backend/command",
            {
                "command": "copyid",
                "fs": source[0],
                "arg": [source[1], target],
            },
            meanwhile,
            on_bytes,
        )

    def _copy(
        self,
        path: str,
        params: dict[str, Any],
        meanwhile: Callable[[], None],
        on_bytes: Callable[[int], None] | None,
    ) -> None:
        """Send an order that copies one file, and wait until it is done.

        ``meanwhile`` is called about ten times a second, ``on_bytes`` when
        more has been copied. When this ends, also with an error, rclone no
        longer works on the file.
        """
        group = f"noxkeep-{next(_numbers)}"
        next_stats = 0.0
        reported = 0

        def look() -> None:
            """Do what must be done, and ask for the bytes now and then."""
            nonlocal next_stats, reported
            meanwhile()
            if on_bytes is None or time.monotonic() < next_stats:
                return
            next_stats = time.monotonic() + _STATS_SECONDS
            try:
                answer = self.call("core/stats", {"group": group}, 20)
            except (_RefusedError, RemoteError):
                return
            copied = _copied_bytes(answer)
            if copied > reported:
                reported = copied
                on_bytes(copied)

        try:
            self.call(path, {**params, "_group": group}, _COPY_SECONDS, look)
        except _RefusedError:
            raise
        except BaseException:
            self._wait_for_end(group)
            raise

    def _wait_for_end(self, group: str) -> None:
        """Wait until rclone has noticed that nobody waits for an answer.

        That takes a moment, in which it could still write a file that was
        just removed. If it is not certain that it has ended the copy,
        rclone itself is ended.
        """
        free = self.used_by(Control())
        end = time.monotonic() + _END_SECONDS
        with contextlib.suppress(
            _RefusedError, RemoteError, KeyError, TypeError
        ):
            while time.monotonic() < end:
                running = free.call("job/list", {}, 5)["runningIds"] or []
                if not any(
                    free.call("job/status", {"jobid": job}, 5)["group"]
                    == group
                    for job in running
                ):
                    return
                time.sleep(0.01)
        self._proc.kill()
        self._proc.wait()

    @property
    def runs(self) -> bool:
        """Whether rclone has not ended."""
        return self._proc.poll() is None


@contextlib.contextmanager
def _running(
    control: Control,
    options: tuple[str, ...] = (),
    environment: dict[str, str] | None = None,
    *,
    own_settings: bool = False,
) -> Iterator[_Rclone]:
    """Run an rclone with the settings of the user.

    With ``own_settings`` it has new, empty ones instead, which are gone
    with it.
    """
    with (
        tempfile.TemporaryDirectory(
            prefix="noxkeep-", dir=_private_place()
        ) as temp,
        _Rclone(
            Path(temp),
            Path(temp, "rclone.conf") if own_settings else None,
            control,
            options,
            environment,
        ) as rclone,
    ):
        yield rclone


def _copied_bytes(answer: dict[str, Any]) -> int:
    """Return the bytes of the one file in a ``core/stats`` answer, or 0."""
    try:
        copied = answer["transferring"][0]["bytes"]
    except (KeyError, IndexError, TypeError):
        return 0
    return copied if type(copied) is int else 0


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


def _private_place() -> str | None:
    """Return a folder in memory for the temporary folder, if any."""
    place = os.environ.get("XDG_RUNTIME_DIR", "")
    if place.startswith("/") and os.access(place, os.W_OK | os.X_OK):
        return place
    return None
