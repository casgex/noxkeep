"""Work in a second thread, so the window stays usable."""

import re
import subprocess
import threading
from typing import Any, Callable

from PySide6.QtCore import QObject, Signal

from cloudvault.control import Control, Progress


def forget_frames(exc: BaseException | None) -> None:
    """Drop the tracebacks: their frames hold passphrases and keys."""
    seen: set[int] = set()
    todo = [exc]
    while todo:
        item = todo.pop()
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        item.__traceback__ = None
        todo += [item.__cause__, item.__context__]


class Task(QObject):
    """One piece of work in its own thread.

    The thread is not a daemon: Python waits for it at the end, so that
    temporary files with readable content are always removed. ``finished``
    is delivered in the thread of the window.
    """

    finished = Signal(object)

    def __init__(
        self,
        work: Callable[[Control], Any],
        done: Callable[["Task"], None],
        parent: QObject,
    ) -> None:
        """Prepare ``work``; ``done`` is called in the window's thread."""
        super().__init__(parent)
        self._work: Callable[[Control], Any] | None = work
        self._latest: Progress | None = None
        self.control = Control(self._note)
        self.result: Any = None
        self.error: BaseException | None = None
        self.finished.connect(done)
        self._thread = threading.Thread(
            target=self._run, name="cloudvault-work", daemon=False
        )

    @property
    def latest(self) -> Progress | None:
        """Return the newest progress, which the window looks at."""
        return self._latest

    def start(self) -> None:
        """Start the thread."""
        self._thread.start()

    def is_running(self) -> bool:
        """Return whether the thread still works; for any thread."""
        return self._thread.is_alive()

    def wait(self) -> None:
        """Wait until the thread has ended."""
        if self._thread.ident is not None:
            self._thread.join()

    def forget(self) -> None:
        """Drop the result, which can hold the key and all names.

        The task and its control point to each other, so Python may keep
        them for a long time.
        """
        self.result = None
        self.error = None
        self._latest = None

    def _note(self, progress: Progress) -> None:
        """Keep the newest progress; called in the second thread."""
        self._latest = progress

    def _run(self) -> None:
        """Do the work and tell the window."""
        work, self._work = self._work, None
        try:
            self.result = work(self.control)
        except BaseException as exc:
            forget_frames(exc)
            self.error = exc
        del work
        try:
            self.finished.emit(self)
        except RuntimeError:
            # The window is already gone.
            pass


def rclone_targets(_control: Control) -> list[str]:
    """Return a suggested place for each account set up in rclone."""
    try:
        result = subprocess.run(
            ["rclone", "listremotes", "--ask-password=false"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    names = result.stdout.decode("utf-8", errors="replace").splitlines()
    return [
        f"{name}cloudvault"
        for name in names
        if re.fullmatch(r"[\w.+@ -]+:", name)
    ]
