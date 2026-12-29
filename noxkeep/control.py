"""Progress reporting and safe cancellation for vault operations."""

import threading
import time
from dataclasses import dataclass, replace
from typing import Callable, Sequence

from noxkeep.errors import CancelledError

_INTERVAL = 0.1


@dataclass(frozen=True)
class Progress:
    """Progress of one operation, as reported to the callback."""

    step: str
    path: str
    file_done: int
    file_total: int
    files_done: int
    files_total: int
    bytes_done: int
    bytes_total: int


class Control:
    """Progress and cancellation for one vault operation.

    One ``Control`` belongs to one operation. ``cancel()`` may be
    called from any thread; it only sets a flag. ``check()`` turns a
    pending cancel into a ``CancelledError`` while the operation is
    still in its cancellable, ``"running"``, state.
    """

    def __init__(
        self, progress: Callable[[Progress], None] | None = None
    ) -> None:
        """Create a control reporting to ``progress``, if given."""
        self._progress = progress
        self._progress_dead = False
        # A signal handler may call ``cancel`` while this thread holds it.
        self._lock = threading.RLock()
        self._state = "new"
        self._used = False
        self._cancelled = False
        self._skip_clean_up = False
        self._deleting = False
        self._step = ""
        self._path = ""
        self._file_done = 0
        self._file_total = 0
        self._files_done = 0
        self._files_total = 0
        self._bytes_total = 0
        self._base_bytes = 0
        self._current_bytes = 0
        self._planned = 0
        self._last_emit: float | None = None
        self._held = False
        # The control of the whole, if this is only one part of it.
        self._outer: Control | None = None
        self._fetched = False

    def part(
        self,
        files_before: int,
        bytes_before: int,
        files_total: int,
        bytes_total: int,
    ) -> "Control":
        """Return a control for one part of this long operation.

        A cancel of the whole ends the part while the part can still be
        cancelled. The progress goes to the callback of the whole, with
        what the parts before did and the totals of the whole.
        """

        def report(progress: Progress) -> None:
            """Report the progress of the part as that of the whole."""
            self._report(replace(
                progress,
                files_done=files_before + progress.files_done,
                files_total=files_total,
                bytes_done=bytes_before + progress.bytes_done,
                bytes_total=bytes_total,
            ))

        part = Control(report)
        part._outer = self
        self._deleting = False
        return part

    @property
    def cancelled(self) -> bool:
        """Return whether a ``cancel()`` call returned ``True``."""
        return self._cancelled

    @property
    def deleting(self) -> bool:
        """Return whether only files that nobody needs are deleted."""
        return self._deleting

    def begin(self) -> None:
        """Mark this control as used, entering the running state."""
        with self._lock:
            if self._used:
                raise ValueError("control already used")
            self._used = True
            self._state = "running"

    def cancel(self) -> bool:
        """Request cancellation; return whether it took effect."""
        with self._lock:
            if self._state in ("committed", "ended"):
                return False
            if self._state == "cleaning":
                return self._cancelled
            if self._cancelled:
                return True
            self._cancelled = True
            return True

    def check(self) -> None:
        """Raise ``CancelledError`` if cancelled while running."""
        if self._state == "running" and self._is_unwanted():
            raise CancelledError("cancelled")

    def _is_unwanted(self) -> bool:
        """Return whether this, or the whole it is part of, is cancelled."""
        return self._cancelled or (
            self._outer is not None and self._outer.cancelled
        )

    def commit(self) -> None:
        """Pass the point of no return, or raise if cancelled."""
        with self._lock:
            if self._state in ("committed", "ended"):
                return
            # In this order, a cancel from a signal handler right here is
            # either refused or seen.
            self._state = "committed"
            if self._is_unwanted():
                self._state = "running"
                raise CancelledError("cancelled")

    def skip_clean_up(self) -> None:
        """Stop deleting files that are no longer needed in the cloud.

        These are the files that a failed or cancelled upload sent, or
        the old versions after a finished one. For a cloud that does not
        answer. May be called from any thread; the encrypted files that
        stay in the cloud do no harm.
        """
        self._skip_clean_up = True

    @property
    def clean_up_skipped(self) -> bool:
        """Return whether ``skip_clean_up`` was called."""
        return self._skip_clean_up or (
            self._outer is not None and self._outer.clean_up_skipped
        )

    def start_deleting(self) -> None:
        """From now on, limit the time of each rclone call."""
        self._deleting = True
        if self._outer is not None:
            self._outer.start_deleting()

    def cleaned(self, done: int, total: int) -> None:
        """Report that ``done`` of ``total`` files were deleted."""
        self._file_done = done
        self._file_total = total
        self._emit()

    def clean_up(self) -> None:
        """Enter clean-up: no longer cancellable, report the step."""
        with self._lock:
            if self._state == "ended":
                return
            self._state = "cleaning"
        self.start_deleting()
        self._step = "cleaning up"
        self._file_done = 0
        self._file_total = 0
        self._emit(force=True)

    def close(self) -> bool:
        """Refuse any later cancel; return whether one was accepted."""
        with self._lock:
            self._state = "ended"
            return self._cancelled

    def end(self) -> None:
        """End the operation, flushing a held-back progress report."""
        with self._lock:
            self._state = "ended"
        if self._held:
            self._emit(force=True)

    def plan(self, files_total: int, bytes_total: int) -> None:
        """Set the totals for the whole operation and reset counts."""
        self._files_total = files_total
        self._bytes_total = bytes_total
        self._files_done = 0
        self._base_bytes = 0
        self._current_bytes = 0
        self._planned = 0
        self._emit()

    def start_file(self, path: str, planned: int) -> None:
        """Begin reporting for ``path`` with a planned size."""
        self.check()
        self._path = path
        self._planned = planned
        self._fetched = False
        self._file_done = 0
        self._file_total = 0

    def step(self, name: str, file_total: int = 0) -> None:
        """Switch to step ``name`` for the current file."""
        self.check()
        self._step = name
        self._fetched = self._fetched or name == "fetching"
        self._file_total = file_total
        self._file_done = 0
        self._emit(force=True)

    def advance(self, file_done: int) -> None:
        """Report ``file_done`` bytes of the current file's step.

        Only the transfer counts for the whole operation: encrypting
        and decrypting are fast, and counting both would make the
        total go back. A file that is fetched before it is sent counts
        half for each. Index files, which have no total, count nothing.
        """
        self.check()
        if self._file_total <= 0:
            return
        self._file_done = min(max(file_done, 0), self._file_total)
        if self._step in ("fetching", "sending", "downloading"):
            part = self._planned * self._file_done // self._file_total
            if self._step == "fetching":
                part //= 2
            elif self._fetched:
                part = (self._planned + part) // 2
            self._current_bytes = max(
                self._current_bytes, self._base_bytes + part
            )
        self._emit()

    def finish_file(self) -> None:
        """Mark the current file handled, adding its planned size."""
        planned = self._planned
        self._planned = 0
        self._file_done = 0
        self._file_total = 0
        self.count_file(planned)

    def count_file(self, size: int) -> None:
        """Count one file of ``size`` bytes as handled."""
        self._base_bytes += size
        self._files_done += 1
        self._current_bytes = max(self._current_bytes, self._base_bytes)
        self._emit()

    def under_way(self, files: Sequence[Progress]) -> None:
        """Report files that are handled at the same time.

        Each has its own progress; the first one is shown.
        """
        self.check()
        first = files[0]
        is_new = (first.step, first.path) != (self._step, self._path)
        self._step = first.step
        self._path = first.path
        self._file_done = first.file_done
        self._file_total = first.file_total
        self._current_bytes = max(
            self._current_bytes,
            self._base_bytes + sum(file.bytes_done for file in files),
        )
        self._emit(force=is_new)

    def _emit(self, *, force: bool = False) -> None:
        """Send a progress report, throttled unless ``force``."""
        if self._progress is None or self._progress_dead:
            return
        now = time.monotonic()
        if (
            not force
            and self._last_emit is not None
            and now - self._last_emit < _INTERVAL
        ):
            self._held = True
            return
        self._last_emit = now
        self._held = False
        self._report(Progress(
            step=self._step,
            path=self._path,
            file_done=self._file_done,
            file_total=self._file_total,
            files_done=self._files_done,
            files_total=self._files_total,
            bytes_done=min(self._current_bytes, self._bytes_total),
            bytes_total=self._bytes_total,
        ))

    def _report(self, report: Progress) -> None:
        """Call the callback, unless it has failed before."""
        if self._progress is None or self._progress_dead:
            return
        try:
            self._progress(report)
        except Exception:
            self._progress_dead = True
        except BaseException:
            # It ends the operation, but must not end the clean-up too.
            self._progress_dead = True
            raise
