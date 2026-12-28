"""One window for each vault: a second start shows the first window.

The first program holds a lock and listens on a socket, both in a folder
that only this user can open. Nothing secret goes through the socket.
"""

import fcntl
import hashlib
import os
import socket
import stat
import time
from pathlib import Path
from typing import Callable

_SECONDS = 30.0
_SHOW = b"show\0"
_SHOWN = b"shown"
_ENDING = b"ending"
_MOST = 4096


def _runtime_folder() -> Path | None:
    """Return the private folder for sockets, or ``None`` without one."""
    base = os.environ.get("XDG_RUNTIME_DIR", "")
    if not base.startswith("/"):
        return None
    folder = Path(base) / "cloudvault"
    try:
        os.mkdir(folder, 0o700)
    except FileExistsError:
        pass
    except OSError:
        return None
    try:
        info = os.lstat(folder)
    except OSError:
        return None
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        return None
    return folder


class Single:
    """The right to show the window for the vault in ``folder``."""

    def __init__(self, folder: Path) -> None:
        """Prepare it; nothing is claimed yet."""
        self._lock = -1
        self.listener: socket.socket | None = None
        self._choose(folder)

    def _choose(self, folder: Path) -> None:
        """Set the names of the lock and the socket."""
        place = _runtime_folder()
        self._socket_path = ""
        self._lock_path = ""
        if place is not None:
            real = os.fsencode(os.path.realpath(folder))
            name = hashlib.sha256(real).hexdigest()[:24]
            self._socket_path = str(place / f"{name}.sock")
            self._lock_path = str(place / f"{name}.lock")
            if len(os.fsencode(self._socket_path)) > 100:
                self._socket_path = self._lock_path = ""

    def claim(self, token: str = "", seconds: float = _SECONDS) -> bool | None:
        """Return ``True`` if this program is the first one.

        Otherwise the other one is asked to show its window: ``False`` if
        it did, ``None`` if it does not answer. One that is just ending is
        waited for. ``token`` allows the other one to come to the front.
        """
        if not self._lock_path:
            return True
        end = time.monotonic() + seconds
        while True:
            try:
                if self._try():
                    return True
            except OSError:
                # Better two windows than none.
                self.release()
                return True
            if self._ask(token) == _SHOWN:
                return False
            if time.monotonic() >= end:
                return None
            time.sleep(0.1)

    def move(self, folder: Path) -> bool:
        """Stand for the vault in ``folder`` from now on.

        If another program does that already, it shows its window, nothing
        changes here, and the result is ``False``.
        """
        other = Single(folder)
        if other._lock_path == self._lock_path:
            return True
        if not other.claim(seconds=0):
            return False
        self.release()
        self._lock_path = other._lock_path
        self._socket_path = other._socket_path
        self._lock, other._lock = other._lock, -1
        self.listener, other.listener = other.listener, None
        return True

    def _try(self) -> bool:
        """Take the lock and listen; return whether that worked."""
        fd = os.open(
            self._lock_path,
            os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o600,
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        self._lock = fd
        # Only the holder of the lock may touch the socket.
        try:
            os.unlink(self._socket_path)
        except FileNotFoundError:
            pass
        self.listener = socket.socket(
            socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC
        )
        self.listener.bind(self._socket_path)
        self.listener.listen(8)
        self.listener.setblocking(False)
        return True

    def _ask(self, token: str) -> bytes:
        """Ask the first program to show its window; return the answer."""
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as other:
                other.settimeout(5)
                other.connect(self._socket_path)
                other.sendall(_SHOW + token.encode("ascii", "ignore")[:1024])
                other.shutdown(socket.SHUT_WR)
                return other.recv(_MOST)
        except OSError:
            return b""

    def answer(self, show: Callable[[str], bool]) -> None:
        """Answer one program that asks; for when the listener is ready.

        ``show`` gets the token and returns whether the window is shown.
        """
        if self.listener is None:
            return
        try:
            other, _address = self.listener.accept()
        except OSError:
            return
        with other:
            other.settimeout(0.5)
            data = b""
            try:
                while len(data) < _MOST:
                    more = other.recv(_MOST)
                    if not more:
                        break
                    data += more
                if not data.startswith(_SHOW):
                    return
                token = data[len(_SHOW):].decode("ascii", "ignore")
                if not token.isprintable():
                    token = ""
                other.sendall(_SHOWN if show(token) else _ENDING)
            except OSError:
                pass

    def release(self) -> None:
        """Let another program be the first one."""
        if self.listener is not None:
            self.listener.close()
            self.listener = None
            try:
                os.unlink(self._socket_path)
            except OSError:
                pass
        if self._lock >= 0:
            os.close(self._lock)
            self._lock = -1
