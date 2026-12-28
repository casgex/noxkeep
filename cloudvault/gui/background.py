"""Automatic uploads while the window is open, also when it is locked."""

import gc
import time
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, QTimer, Signal

from cloudvault import automatic
from cloudvault.automatic import (
    FolderResult,
    Round,
    RoundResult,
    Settings,
)
from cloudvault.control import Control
from cloudvault.errors import (
    AccessEndedError,
    CancelledError,
    RemoteError,
    VaultBusyError,
    VaultError,
)
from cloudvault.gui.task import Task, forget_frames
from cloudvault.gui.text import describe_error
from cloudvault.vault import Vault

# After an interruption, and after a failure that may be over soon.
RESUME_SECONDS = 60
RETRY_SECONDS = 15 * 60
# Without a working upload for so long, the user should know.
QUIET_SECONDS = 24 * 60 * 60
QUIET_FAILURES = 3


def now() -> float:
    """Return a time that also runs while the computer sleeps."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


class Background(QObject):
    """Uploads the chosen folders of one vault again and again.

    It has the key of the vault until ``close``, so also while the window
    is locked. It never works at the same time as another task on the
    vault: ``hold`` stops it, ``release`` lets it go on.
    """

    # Something that the window shows is different now.
    changed = Signal()
    # A new list of what is in the vault.
    listed = Signal(object)
    # The user must do something; a short text without names.
    attention = Signal(str)
    # A round has ended, so it is not busy any more.
    ended = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        """Create it without a vault."""
        super().__init__(parent)
        self._vault: Vault | None = None
        self.settings = Settings()
        # Why the settings could not be read.
        self.settings_error = ""
        self.results: dict[Path, FolderResult] = {}
        self.warnings: list[str] = []
        self.error: BaseException | None = None
        # The time of day of the last round that worked, as seconds.
        self.last_time: float | None = None
        self._allowed: set[Path] = set()
        self._round: Round | None = None
        # The same, but kept after ``close`` until its thread has ended.
        self._last: Round | None = None
        self._task: Task | None = None
        self._held = False
        # Whether the user wants another round right after this one.
        self._again = False
        # Whether something was saved that nobody has listed yet.
        self._unlisted = False
        self._due = 0.0
        self._failures = 0
        self._failing_since = 0.0
        # The same for single files that the cloud does not take.
        self._refusals = 0
        self._refused_since = 0.0
        # What needs the user now: a short text for each thing.
        self.problems: dict[Any, str] = {}
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)

    # -- the vault --------------------------------------------------------

    @property
    def active(self) -> bool:
        """Return whether there is something to upload."""
        return self._vault is not None and bool(self.settings.folders)

    @property
    def busy(self) -> bool:
        """Return whether a round is running, or still stopping."""
        return self._task is not None

    @property
    def running(self) -> Round | None:
        """Return the round that is running."""
        return self._round

    def open(self, vault: Vault, *, works: bool = True) -> None:
        """Take over ``vault``; the first round starts at once.

        ``works`` is whether the cloud has just answered.
        """
        old = self._vault
        if (
            old is not None
            and old.folder == vault.folder
            and old.master_key == vault.master_key
            and old.remote.target == vault.remote.target
        ):
            if not works:
                self._unlisted = True
            elif self.error is not None:
                # The vault was just read, so it may work again.
                self._due = now()
            return
        self.close()
        self._vault = vault.another()
        self._unlisted = not works
        try:
            self.settings = automatic.load(vault.folder)
        except (VaultError, OSError) as exc:
            self.settings_error = describe_error(exc)
        self._due = now()
        self._timer.start()
        self.changed.emit()

    def close(self, *, quickly: bool = False) -> None:
        """Stop, and forget the key and all names.

        A round that is running may need some seconds more: see ``busy``.
        """
        self._timer.stop()
        if self._last is not None:
            self._last.cancel(quickly=quickly)
        self._round = None
        self._vault = None
        self.settings = Settings()
        self.settings_error = ""
        self.results = {}
        self.warnings = []
        self.error = None
        self.last_time = None
        self._allowed = set()
        self._failures = 0
        self._refusals = 0
        self.problems = {}
        self._again = False
        self._unlisted = False
        self._forget()
        self.changed.emit()

    def _forget(self) -> None:
        """Remove the key from the memory if nothing needs it any more."""
        if self._vault is None and not self.busy:
            gc.collect()

    # -- other tasks on the vault -----------------------------------------

    def hold(self) -> Callable[[Control], None]:
        """Stop for another task.

        Returns what that task must call first, in its own thread: it
        waits until the round has ended.
        """
        self._held = True
        if self._round is not None:
            self._round.cancel()
        task = self._task

        def wait(control: Control) -> None:
            while task is not None and task.is_running():
                if control.cancelled:
                    raise CancelledError("cancelled")
                time.sleep(0.05)

        return wait

    def release(self) -> None:
        """Go on after another task."""
        self._held = False

    # -- what the user chooses --------------------------------------------

    def change(self, settings: Settings) -> None:
        """Store new settings and use them at once.

        Raises ``OSError`` or ``VaultError`` if they cannot be stored.
        """
        automatic.save(self._vault.folder, settings)
        old, self.settings = self.settings, settings
        self.settings_error = ""
        gone = set(old.folders) - set(settings.folders)
        for folder in gone:
            self.results.pop(folder, None)
            self._allowed.discard(folder)
            self.problems.pop(folder, None)
        if self._round is not None and gone:
            self._round.cancel()
            self._again = True
        elif set(settings.folders) - set(old.folders):
            self.start_now()
        elif self._round is None and settings.every != old.every:
            self._due = min(self._due, now() + settings.every * 60)
        self.changed.emit()

    def allow(self, folder: Path) -> None:
        """Upload ``folder`` although many files in it have changed."""
        self._allowed.add(folder)
        self.start_now()

    def start_now(self) -> None:
        """Do not wait for the next time."""
        self._due = now()
        self._again = self._round is not None
        self._tick()

    # -- rounds -----------------------------------------------------------

    def _tick(self) -> None:
        """Start a round if it is time; show how far it is."""
        if self._round is not None:
            self.changed.emit()
        elif (
            self.active
            and not self._held
            and not self.busy
            and now() >= self._due
        ):
            self._start()

    def _start(self) -> None:
        """Do a round in a second thread."""
        run = Round(
            self._vault,
            self.settings.folders,
            self._allowed,
            read=self._unlisted,
            last=[
                path
                for item in self.results.values()
                if item.report is not None
                for path, _reason in item.report.failed
            ],
        )
        self._round = self._last = run
        self._task = Task(
            lambda _control: run.run(),
            lambda task: self._finished(task, run),
            self,
        )
        self._task.start()
        self.changed.emit()

    def _finished(self, task: Task, run: Round) -> None:
        """Note what came out of a round."""
        self._task = None
        self._last = None
        result, error = task.result, task.error
        task.forget()
        task.deleteLater()
        if result is not None:
            # The frames of the errors have the key.
            forget_frames(result.error)
            for item in result.folders:
                forget_frames(item.changes)
        if self._round is run:
            self._round = None
            # Otherwise the vault was closed while it was running.
            self._note(result or RoundResult(error=error), run)
        del task, run
        self._forget()
        self.ended.emit()

    def _note(self, result: RoundResult, run: Round) -> None:
        """Keep the result and plan the next round."""
        error = result.error
        if isinstance(error, CancelledError):
            # The last folder goes on in a minute.
            self._allowed -= {
                item.folder for item in result.folders if _is_over(item)
            }
        else:
            # What the user allowed counts once, not for later damage.
            self._allowed -= run.allowed
        saved = result.saved
        for item in result.folders:
            if item.report is not None:
                # Do not keep names that nothing needs.
                item.report.done = []
                item.report.unchanged = []
            if item.folder not in self.settings.folders:
                continue
            old = self.results.get(item.folder)
            if (
                not _is_over(item)
                and old is not None
                and old.changes is not None
                and item.folder not in run.allowed
            ):
                # It was interrupted, so the question is still open.
                continue
            self.results[item.folder] = item
        self.warnings = result.warnings
        if isinstance(error, CancelledError):
            self._due = now() + RESUME_SECONDS
        else:
            self.error = error
            wait = self.settings.every * 60
            if isinstance(error, VaultBusyError):
                wait = RESUME_SECONDS
            elif isinstance(error, RemoteError):
                wait = min(wait, RETRY_SECONDS)
            self._due = now() + wait
            self._count_failures(result)
        if self._again:
            self._again = False
            self._due = now()
        if result.listing is None:
            self._unlisted = self._unlisted or saved
        else:
            self._unlisted = False
            self.listed.emit(result.listing)
        self._tell(error)
        self.changed.emit()

    def _count_failures(self, result: RoundResult) -> None:
        """Note since when nothing works, or that it works again."""
        if result.error is None and any(
            not item.problem for item in result.folders
        ):
            self.last_time = time.time()
            self._failures = 0
            if not any(
                item.report is not None and item.report.refused
                for item in result.folders
            ):
                self._refusals = 0
                return
            if self._refusals == 0:
                self._refused_since = now()
            self._refusals += 1
            return
        if self._failures == 0:
            self._failing_since = now()
        self._failures += 1

    def _tell(self, error: BaseException | None) -> None:
        """Call for the user once for each thing that needs them."""
        if isinstance(error, CancelledError):
            return
        problems: dict[Any, str] = {}
        if self._failures:
            # Nothing says yet that these are over.
            problems = {
                key: text
                for key, text in self.problems.items()
                if isinstance(key, str)
            }
        for folder, item in self.results.items():
            if item.changes is not None:
                problems[folder] = (
                    "Many files have changed. Open CloudVault and check "
                    "them before they are uploaded."
                )
        if isinstance(error, AccessEndedError):
            problems["access"] = (
                "The sign-in to your cloud has ended. Open CloudVault and "
                "press Refresh."
            )
        elif error is not None and not isinstance(
            error, (RemoteError, VaultBusyError)
        ):
            problems["error"] = "The automatic uploads have a problem."
        elif (
            # Sleep counts as time, so one failure says nothing.
            self._failures >= QUIET_FAILURES
            and now() >= self._failing_since + QUIET_SECONDS
        ):
            problems["quiet"] = (
                "Automatic uploads have not worked for a day."
            )
        if (
            self._refusals >= QUIET_FAILURES
            and now() >= self._refused_since + QUIET_SECONDS
        ):
            problems["refused"] = (
                "Your cloud does not take some files. Open CloudVault to "
                "see why."
            )
        old, self.problems = self.problems, problems
        for key, text in problems.items():
            if key not in old:
                self.attention.emit(text)


def _is_over(item: FolderResult) -> bool:
    """Return whether a folder was not just interrupted."""
    return item.finished or bool(item.problem) or item.changes is not None
