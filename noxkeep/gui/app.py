"""The main window: opens the vault, does the work, locks and closes."""

import argparse
import functools
import gc
import hmac
import os
import resource
import signal
import socket
import stat
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QEvent, QSocketNotifier, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QMainWindow,
    QMessageBox,
    QStackedWidget,
    QWidget,
)

from noxkeep._text import (
    amount,
    count_all,
    delete_question,
    escape_text,
)
from noxkeep import automatic
from noxkeep.gui import theme
from noxkeep.accounts import (
    GOOGLE,
    ONEDRIVE,
    Account,
    ImportSignIn,
    ReadAccess,
    Renewal,
    SignIn,
    can_renew,
    cloud_name,
    look_up_account,
    needs_account,
    remove_account,
)
from noxkeep.container import is_reliable
from noxkeep.control import Control
from noxkeep.errors import (
    AccessEndedError,
    CancelledError,
    ReadingEndedError,
    SignInNeededError,
    UnsafePathError,
    VaultError,
)
from noxkeep.gui.automatic import AutomaticPage
from noxkeep.gui.background import Background
from noxkeep.gui.clipboard import CopyState, SecretClipboard
from noxkeep.gui.connect import ConnectPage
from noxkeep.gui.files import FilesPage
from noxkeep.gui.folder import FolderDialog
from noxkeep.gui.importing import ImportPage, OfferPage
from noxkeep.gui.menu import (
    MenuError,
    add_entry,
    add_login,
    has_login,
    has_other_login,
    remove_entry,
    remove_login,
)
from noxkeep.gui.neon import Backdrop, NeonButton
from noxkeep.gui.notify import notify
from noxkeep.gui.single import Single
from noxkeep.gui.start import (
    CodePage,
    RevealPage,
    SetupPage,
    StartPage,
    UnlockPage,
)
from noxkeep.gui.task import Task, rclone_targets
from noxkeep.gui.text import (
    automatic_rows,
    automatic_status,
    describe_error,
    import_summary,
    summary,
    tray_status,
)
from noxkeep.gui.tray import Tray
from noxkeep.gui.transfer import (
    ProgressPage,
    RestorePage,
    ResultPage,
    UploadPage,
)
from noxkeep.importing import import_all
from noxkeep.index import IndexEntry
from noxkeep.keys import load_key_file, to_recovery_code
from noxkeep.remote import Remote
from noxkeep.source import CloudFile, CloudListing, CloudSource, can_import
from noxkeep.vault import (
    Listing,
    Report,
    Vault,
    check_folder_path,
    choose,
    create_vault,
    open_vault,
    recover_vault,
    usual_folder,
    vault_target,
)

LOCK_AFTER_SECONDS = 600
_MARKER = "recovery-code-not-confirmed"
# There after the user was told once that uploads go on without a window.
_HINT = "closing-explained"
_USE = frozenset(
    {
        QEvent.Type.KeyPress,
        QEvent.Type.MouseButtonPress,
        QEvent.Type.MouseMove,
        QEvent.Type.Wheel,
        QEvent.Type.TouchBegin,
        QEvent.Type.TouchUpdate,
        QEvent.Type.DragMove,
    }
)

_ENDED_RESTORE = (
    "The sign-in ended before all files were restored. Press Restore to try "
    "again. Files that are already there then count as failed, unless you "
    "let them be replaced."
)
_ENDED_IMPORT = (
    "The sign-in ended before everything was imported. Press Import to go on."
)


def _now() -> float:
    """Return a time that also runs while the computer sleeps."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def _has_vault(folder: Path) -> bool:
    """Return whether ``folder`` looks like a vault."""
    return any(
        os.path.lexists(folder / name)
        for name in ("vault.key", "config.json")
    )


def _set_marker(folder: Path, name: str = _MARKER) -> None:
    """Note something, usually that the code was not confirmed yet.

    The file is empty. If the program ends while the recovery code is
    shown, the code is shown again after the next unlock.
    """
    try:
        os.close(
            os.open(
                folder / name,
                os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
        )
        # The name must survive a power failure too.
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _has_marker(folder: Path) -> bool:
    """Return whether the recovery code was not confirmed yet."""
    try:
        return stat.S_ISREG(os.lstat(folder / _MARKER).st_mode)
    except OSError:
        return False


def _clear_marker(folder: Path) -> None:
    """Note that the user has the recovery code."""
    try:
        os.unlink(folder / _MARKER)
    except OSError:
        pass


# After closing, the files of an unfinished part are deleted in the cloud
# for so long. What is left is encrypted and does no harm.
_TIDY_SECONDS = 10
_STILL_UPLOADING = "Automatic uploads go on while the vault is locked."


def _after(
    wait: Callable[[Control], None], work: Callable[[Control], Any]
) -> Callable[[Control], Any]:
    """Return ``work`` that first waits for the automatic uploads."""

    def run(control: Control) -> Any:
        wait(control)
        return work(control)

    return run


def _look_at_access(
    work: Callable[[Control], Any], target: str
) -> Callable[[Control], Any]:
    """Return ``work`` that also notes if an ended access can be renewed.

    This asks rclone, so it must not happen in the thread of the window.
    """

    def run(control: Control) -> Any:
        try:
            result = work(control)
        except AccessEndedError as exc:
            exc.renewable = can_renew(target)
            raise
        ended = getattr(result, "access_ended", None)
        if ended is not None:
            ended.renewable = can_renew(target)
        return result

    return run


def _read_access(sign_in: ImportSignIn, control: Control) -> ReadAccess:
    """Sign in for an import; hand the access over and keep none.

    The result of a task is forgotten in every way that it can end.
    """
    sign_in.run(control)
    access, sign_in.access = sign_in.access, None
    return access


def _names_in(listing: Listing, folder: str) -> set[str]:
    """Return the names of what is directly in ``folder``, "" is the top."""
    start = f"{folder}/" if folder else ""
    paths = [entry.path for entry in listing.files] + listing.folders
    return {
        path[len(start):].partition("/")[0]
        for path in paths
        if path.startswith(start)
    }


def _details(report: Report | None, warnings: list[str]) -> list[str]:
    """Return the lines that need the user's attention."""
    lines = [f"Warning: {escape_text(warning)}" for warning in warnings]
    if report is not None:
        for word, items in (
            ("Failed", report.failed),
            ("Skipped", report.skipped),
        ):
            lines += [
                f"{word}: {escape_text(path)}: {escape_text(reason)}"
                for path, reason in items
            ]
    return lines


class MainWindow(QMainWindow):
    """Shows one screen at a time and does one task at a time."""

    # The window was closed for good.
    gone = Signal()

    def __init__(
        self, folder: Path, lock_after: float = LOCK_AFTER_SECONDS
    ) -> None:
        """Create the window for the vault in ``folder``."""
        super().__init__()
        self.setWindowTitle("Noxkeep")
        self.resize(900, 620)
        self.folder = folder
        self.vault: Vault | None = None
        # What is in the vault; ``None`` while that is not known.
        self.entries: list[IndexEntry] | None = None
        self.folders: list[str] = []
        self.task: Task | None = None
        self._lock_after = lock_after
        self._last_use = _now()
        self._closing = False
        self._quitting = False
        # Whether only an automatic upload keeps the program from ending.
        self._ending = False
        # Whether closing ends the program although uploads could go on.
        self._leaving = False
        # Asks for the right to show another vault, if others can have it.
        self.take_folder: Callable[[Path], bool] | None = None
        # The icon next to the clock, if there is one.
        self.tray: Tray | None = None
        self._creating = False
        self._too_late = False
        # The last result, and the one that a lock took off the screen.
        self._outcome = ""
        self._missed = ""
        self._warnings: list[str] = []
        self._question: QMessageBox | None = None
        self._files: FilesPage | None = None
        self._form: QWidget | None = None
        self._targets: Task | None = None
        self._cloud: Task | None = None
        self._sign_in: SignIn | None = None
        # The cloud of the running import. It can hold an access of its own.
        self._source: CloudSource | None = None
        # Whether to lock as soon as the sign-in has ended.
        self._lock_next = False
        # Problems that were only shown in the window.
        self._not_sent: set[str] = set()
        self._background = Background(self)
        self._background.changed.connect(self._show_background)
        self._background.listed.connect(self._listed)
        self._background.attention.connect(self._call_user)
        self._background.ended.connect(self._background_ended)
        self._clipboard = SecretClipboard(self)
        self._clipboard.changed.connect(self._copy_changed)
        self._stack = QStackedWidget()
        self._backdrop = Backdrop(self._stack, theme.app_icon())
        self.setCentralWidget(self._backdrop)
        self._progress_timer = QTimer(self)
        self._progress_timer.setInterval(100)
        self._progress_timer.timeout.connect(self._show_progress)
        self._lock_timer = QTimer(self)
        self._lock_timer.setInterval(
            max(50, min(5000, int(lock_after * 100)))
        )
        self._lock_timer.timeout.connect(self._look_at_use)
        self._lock_timer.start()
        self.show_start()

    # -- screens ----------------------------------------------------------

    @property
    def page(self) -> QWidget:
        """Return the screen that is shown."""
        return self._stack.currentWidget()

    def _show(self, page: QWidget) -> None:
        """Show ``page`` and drop the others that are not needed."""
        self._stack.addWidget(page)
        self._stack.setCurrentWidget(page)
        for position in reversed(range(self._stack.count())):
            other = self._stack.widget(position)
            if other not in (page, self._files, self._form):
                self._stack.removeWidget(other)
                other.deleteLater()
        if self.vault is not None:
            self._backdrop.show_state("Open", theme.YELLOW)
        elif _has_vault(self.folder):
            self._backdrop.show_state("Locked", theme.CYAN)
        else:
            self._backdrop.show_state("No vault", theme.DIM)
        self._backdrop.sweep()

    def show_start(self) -> None:
        """Show the first screen that fits the vault folder."""
        self._form = None
        if _has_vault(self.folder):
            page = UnlockPage(self.folder)
            page.unlock_wanted.connect(self.unlock)
            notes = [self._missed] if self._missed else []
            if self._background.active:
                notes.append(_STILL_UPLOADING)
            page.show_note("\n".join(notes))
            self._find_cloud(page)
        else:
            page = StartPage(self.folder)
            page.create_chosen.connect(lambda: self.show_setup(False))
            page.recover_chosen.connect(lambda: self.show_setup(True))
        page.folder_chosen.connect(self.use_folder)
        self._show(page)

    def _find_cloud(self, page: UnlockPage) -> None:
        """Let ``page`` tell where the files are; rclone may need a while."""
        target = vault_target(self.folder)
        # An answer for an earlier screen can be about another vault.
        self._cloud = None
        try:
            local = target is None or Remote(target).local_path is not None
        except ValueError:
            target, local = None, True
        if target is None:
            page.show_cloud("unknown")
        elif local:
            page.show_cloud("a folder on this computer")
        else:
            self._cloud = Task(
                functools.partial(cloud_name, target), self._cloud_known, self
            )
            self._cloud.start()

    def _cloud_known(self, task: Task) -> None:
        """Show the name of the cloud if it is still wanted."""
        if task is self._cloud:
            self._cloud = None
            if isinstance(self.page, UnlockPage):
                self.page.show_cloud(task.result or "unknown")
        task.deleteLater()

    def use_folder(self, folder: Path) -> None:
        """Use another vault folder until the program ends."""
        if self.take_folder is not None and not self.take_folder(folder):
            self.page.show_error("This vault is open in another window.")
            return
        if Path(folder) != self.folder:
            self._background.close()
        self.folder = Path(folder)
        self._missed = ""
        self.show_start()

    def show_setup(self, recover: bool) -> None:
        """Show the form for a new vault or for the recovery code."""
        page = SetupPage(self.folder, recover)
        page.back_wanted.connect(self.show_start)
        page.connect_wanted.connect(self.show_connect)
        page.remove_wanted.connect(self.ask_remove_account)
        page.submitted.connect(
            lambda target, code, passphrase: self.set_up(
                recover, target, code, passphrase
            )
        )
        self._form = page
        self._show(page)
        if self._targets is None:
            self._targets = Task(rclone_targets, self._targets_known, self)
            self._targets.start()

    def _targets_known(self, task: Task) -> None:
        """Offer the accounts of rclone in the form."""
        self._targets = None
        if isinstance(self._form, SetupPage) and task.result:
            self._form.set_targets(task.result)
        task.deleteLater()

    def show_connect(self) -> None:
        """Show the screen to connect a cloud account."""

        def connected(name: str) -> None:
            self._show(self._form)
            self._form.use_account(name)

        page = ConnectPage(existing=self._form.recover)
        page.back_wanted.connect(lambda: self._show(self._form))
        page.start_wanted.connect(
            lambda: self.connect_account(SignIn(ONEDRIVE), connected)
        )
        page.google_wanted.connect(
            lambda number, secret: self.connect_account(
                SignIn(GOOGLE, number, secret), connected
            )
        )
        page.page_wanted.connect(self._open_page)
        self._show_connect_page(page)

    def ask_remove_account(self, name: str) -> None:
        """Ask if an account goes away from this computer; then do it."""
        form = self._form

        def run(
            work: Callable[[Control], Any], then: Callable[[Any], None]
        ) -> None:
            def done(task: Task) -> None:
                form.set_busy(False)
                if task.error is not None:
                    form.show_error(describe_error(task.error))
                else:
                    then(task.result)

            for folder in {usual_folder(), self.folder}:
                target = vault_target(folder)
                if target is None and _has_vault(folder):
                    form.show_error(
                        "Your vault on this computer may need it: its "
                        "config.json cannot be read."
                    )
                    return
                if needs_account(target or "", name):
                    form.show_error("Your vault on this computer needs it.")
                    return
            if self.task is None:
                form.show_error("")
                form.set_busy(True)
                self._start("", work, done)

        def ask(account: Account) -> None:
            text = (
                f"Remove {account.kind} ({name}) from this computer?\n\n"
                "The files in the cloud stay. A vault there cannot be opened "
                "here until you connect the account again."
            )
            if account.has_id:
                text += " That needs the same client ID and secret."
            self._ask(text, "Remove", lambda: remove(account))

        def remove(account: Account) -> None:
            run(
                functools.partial(remove_account, account),
                lambda _none: form.forget_account(name),
            )
            # Closing the window now must not hide an error.
            self._too_late = self.task is not None

        run(functools.partial(look_up_account, name), ask)

    def _show_connect_page(self, page: ConnectPage) -> None:
        """Show a page that leads to a sign-in in the browser."""
        page.cancel_wanted.connect(self.cancel)
        page.browser_wanted.connect(self._open_browser)
        page.drive_chosen.connect(self._choose_drive)
        self._show(page)

    def _offer_renewal(
        self,
        error: BaseException | None,
        again: Callable[[], None],
        back: Callable[[], None],
    ) -> bool:
        """Show how to sign in again, if that is what ``error`` needs.

        Goes on with ``again`` after that, or with ``back`` without it.
        Returns whether the page is shown.
        """
        target = self.vault.remote.target
        account = target.partition(":")[0]
        if (
            not isinstance(error, AccessEndedError)
            # The access for an import is not the one of the vault.
            or isinstance(error, ReadingEndedError)
            or not error.renewable
            # The place can also be a kind of filter over another account.
            or error.account not in (None, account)
        ):
            return False
        page = ConnectPage()
        page.back_wanted.connect(back)
        page.renew_wanted.connect(
            lambda: self.connect_account(
                Renewal(target, self.vault.owns_index),
                lambda _name: again(),
            )
        )
        page.show_renewal(account)
        self._show_connect_page(page)
        return True

    def show_files(self) -> None:
        """Show the list of files."""
        self._form = None
        self._outcome = ""
        if self._files is None:
            page = FilesPage()
            page.upload_wanted.connect(lambda: self.show_upload([]))
            page.sources_dropped.connect(self.show_upload)
            page.upload_into_wanted.connect(self.show_upload)
            page.folder_wanted.connect(self.ask_folder)
            page.restore_wanted.connect(self.show_restore)
            page.delete_wanted.connect(self.ask_delete)
            page.refresh_wanted.connect(self.refresh)
            page.lock_wanted.connect(self.lock)
            page.code_wanted.connect(self.show_reveal)
            page.warnings_wanted.connect(self.show_warnings)
            page.automatic_wanted.connect(self.show_automatic)
            page.import_wanted.connect(self.show_import)
            page.set_can_import(can_import(self.vault.remote.target))
            self._files = page
            self._show_background()
        self._show(self._files)

    def show_warnings(self) -> None:
        """Show all warnings of the last look at the vault."""
        if self.vault is None:
            return
        self._show_result(
            "Warnings", "", "", _details(None, self._warnings), False
        )
        self._outcome = ""

    def _is_known(self) -> bool:
        """Return whether the list was read; tell the user if not."""
        if self.entries is None:
            self._files.show_error(
                "The list of files could not be read. Press Refresh first."
            )
        return self.entries is not None

    def show_upload(self, sources: list[Path], folder: str = "") -> None:
        """Show the screen to choose what to upload into ``folder``."""
        if self.task is not None or self.vault is None:
            return
        if not self._is_known():
            return
        listing = Listing(self.entries, self.folders)
        page = UploadPage(_names_in(listing, folder), folder)
        page.back_wanted.connect(self.show_files)
        page.start_wanted.connect(
            lambda chosen, again: self.upload(chosen, again, folder)
        )
        self._form = page
        self._show(page)
        if sources:
            page.add_sources(sources)

    def show_restore(self, paths: list[str] | None) -> None:
        """Show the screen to choose where to restore."""
        if self.task is not None or not (self.entries or self.folders):
            return
        chosen = choose(Listing(self.entries, self.folders), paths)
        page = RestorePage(
            paths, amount(chosen.files, len(chosen.empty_folders()))
        )
        page.back_wanted.connect(self.show_files)
        page.start_wanted.connect(self.restore)
        self._form = page
        self._show(page)

    def ask_delete(self, paths: list[str], hidden: int) -> None:
        """Ask before deleting; ``hidden`` files are not on the screen."""
        if self.task is not None or not (self.entries or self.folders):
            return
        chosen = choose(Listing(self.entries, self.folders), paths)
        self._ask(
            delete_question(
                chosen.files, hidden, len(chosen.empty_folders())
            ),
            "Delete",
            lambda: self.delete(chosen),
        )

    def ask_folder(self, place: str) -> None:
        """Ask for the name of a new folder in ``place``."""
        if self.task is not None or self.vault is None:
            return
        if not self._is_known():
            return
        start = f"{place}/" if place else ""

        def check(name: str) -> str:
            try:
                check_folder_path(start + name)
            except ValueError as exc:
                return f"{describe_error(exc)}."
            except UnsafePathError:
                return "This name cannot be used."
            return ""

        dialog = FolderDialog(
            place,
            _names_in(Listing(self.entries, self.folders), place),
            check,
            self,
        )
        dialog.name_chosen.connect(
            lambda name: self.create_folder(start + name)
        )
        dialog.open()

    def _show_result(
        self,
        title: str,
        text: str,
        problem: str,
        details: list[str],
        refresh: bool,
    ) -> None:
        """Show what came out of a task."""
        self._form = None
        self._outcome = f"{title}\n{text}".strip()
        page = ResultPage(title, text, problem, details)
        page.done_wanted.connect(self.refresh if refresh else self.show_files)
        self._show(page)

    # -- automatic uploads ------------------------------------------------

    def show_automatic(self) -> None:
        """Show which folders are uploaded automatically."""
        if self.task is not None or self.vault is None:
            return
        if not self._is_known():
            return
        page = AutomaticPage()
        page.back_wanted.connect(self.show_files)
        page.add_wanted.connect(self.add_automatic)
        page.remove_wanted.connect(
            lambda folder: self._change_automatic(
                automatic.remove(self._background.settings, folder)
            )
        )
        page.every_chosen.connect(
            lambda minutes: self._change_automatic(
                replace(self._background.settings, every=minutes)
            )
        )
        page.login_wanted.connect(self._change_login)
        page.set_login(has_login(self._login_vault()))
        page.anyway_wanted.connect(self._background.allow)
        page.now_wanted.connect(self._background.start_now)
        page.details_wanted.connect(self._show_automatic_details)
        self._form = None
        self._show(page)
        page.show_error(self._background.settings_error)
        self._show_background()

    def add_automatic(self, folder: Path) -> None:
        """Upload ``folder`` automatically from now on."""
        if self.vault is None or self.entries is None:
            return
        settings = self._background.settings
        try:
            folder = automatic.check_new(folder, settings, self.folder)
            if not is_reliable(folder):
                raise ValueError(
                    "changes of files cannot be recognised on this disk"
                )
        except (ValueError, OSError) as exc:
            self.page.show_error(f"{describe_error(exc)}.")
            return

        def add() -> None:
            self._change_automatic(automatic.add(settings, folder))

        listing = Listing(self.entries, self.folders)
        if folder.name in _names_in(listing, ""):
            self._ask(
                f'"{escape_text(folder.name)}" is already in the vault. '
                "Files with the same name are replaced.",
                "Add",
                add,
            )
        else:
            add()

    def _login_vault(self) -> Path | None:
        """Return the vault for the login entry, ``None`` for the usual."""
        return None if self.folder == usual_folder() else self.folder

    def _change_login(self, on: bool) -> None:
        """Start Noxkeep at login, or not any more."""
        if on and has_other_login(self._login_vault()):
            self.page.set_login(False)
            self._ask(
                "Noxkeep already starts at login with other settings. "
                "Replace them?",
                "Replace",
                lambda: self._set_login(True),
            )
            return
        self._set_login(on)

    def _set_login(self, on: bool) -> None:
        """Write or remove the file for the login."""
        text = ""
        try:
            if on:
                add_login(self._login_vault())
            else:
                remove_login()
        except MenuError as exc:
            text = describe_error(exc)
        if isinstance(self.page, AutomaticPage):
            self.page.show_error(text)
            self.page.set_login(has_login(self._login_vault()))

    def _change_automatic(self, settings: automatic.Settings) -> None:
        """Store other settings for the automatic uploads."""
        if self.vault is None:
            return
        try:
            self._background.change(settings)
        except (OSError, VaultError) as exc:
            text = describe_error(exc)
        else:
            text = ""
        if isinstance(self.page, AutomaticPage):
            self.page.show_error(text)
            self._show_background()

    def _show_automatic_details(self) -> None:
        """Show which files could not be uploaded, and why."""
        lines = _details(None, self._background.warnings)
        for item in self._background.results.values():
            lines += _details(item.report, [])
        page = ResultPage("Automatic uploads", "", "", lines)
        page.done_wanted.connect(self.show_automatic)
        self._show(page)

    def _show_background(self) -> None:
        """Show how the automatic uploads are going."""
        if self.tray is not None:
            self.tray.update(
                self._background.active,
                tray_status(self._background),
                busy=self._background.busy,
                problem=bool(self._background.problems),
            )
        if self._files is not None:
            self._files.show_automatic(
                automatic_status(self._background, here=False)
            )
        if isinstance(self.page, AutomaticPage):
            page = self.page
            page.set_folders(automatic_rows(self._background))
            page.set_every(self._background.settings.every)
            page.set_running(self._background.busy)
            page.show_status(automatic_status(self._background, here=True))
            page.set_details(
                bool(self._background.warnings)
                or any(
                    item.report is not None
                    and (item.report.failed or item.report.skipped)
                    for item in self._background.results.values()
                )
            )

    def _listed(self, listing: Listing) -> None:
        """Show what an automatic upload has put into the vault."""
        if self.vault is None or self._files is None:
            return
        self.entries = listing.files
        self.folders = listing.folders
        self._files.show_error("")
        self._files.update_files(listing.files, listing.folders)

    def _call_user(self, text: str) -> None:
        """Tell the user about a problem, also outside the window."""
        if not self.isActiveWindow() or self.vault is None:
            notify(text)
        else:
            self._not_sent.add(text)

    def _background_ended(self) -> None:
        """Go on with closing after the automatic uploads stopped."""
        if self._ending and not self._background.busy:
            self._end()

    # -- tasks ------------------------------------------------------------

    def _start(
        self,
        title: str,
        work: Callable[[Control], Any],
        done: Callable[[Task], None],
        *,
        alone: bool = True,
        in_parts: bool = False,
    ) -> None:
        """Do ``work`` in a second thread; show progress if ``title``.

        ``alone`` stops the automatic uploads until it has ended. Work
        ``in_parts`` can be cancelled at any time.
        """
        if self.task is not None or self._quitting or self._ending:
            return

        def finished(task: Task) -> None:
            try:
                self._finished(task, done)
            finally:
                task.forget()
                task.deleteLater()

        if title:
            page = ProgressPage(title, in_parts=in_parts)
            page.cancel_wanted.connect(self.cancel)
            page.skip_wanted.connect(self.skip_clean_up)
            self._show(page)
        self._too_late = False
        self._outcome = ""
        if self.vault is not None:
            # A refused operation keeps the warnings of the one before.
            self.vault.warnings = []
            work = _look_at_access(work, self.vault.remote.target)
            if alone:
                work = _after(self._background.hold(), work)
        self.task = Task(work, finished, self)
        self._progress_timer.start()
        self.task.start()

    def _finished(self, task: Task, done: Callable[[Task], None]) -> None:
        """Go on after a task, or end the program if that is wanted."""
        self.task = None
        self._background.release()
        lock_next = self._lock_next or (
            # It ended before the timer noticed that nobody is here.
            self._sign_in is not None
            and self.vault is not None
            and _now() - self._last_use >= self._lock_after
        )
        self._lock_next = False
        # A renewal holds the key, so it must not outlive its task.
        self._sign_in = None
        self._last_use = _now()
        self._progress_timer.stop()
        if self._question is not None:
            self._question.close()
        if self._quitting:
            self._end()
            return
        if self._closing:
            self._closing = False
            # A new vault must first show its recovery code. The user must
            # also see that something went wrong after it was too late to
            # cancel.
            if self._creating and task.error is None:
                pass
            elif self._too_late and (
                task.error is not None
                or getattr(task.result, "failed", None)
            ):
                pass
            else:
                self.close()
                return
        if lock_next:
            self.lock()
            return
        self._leaving = False
        done(task)

    def _show_progress(self) -> None:
        """Show the newest progress of the task."""
        if self._sign_in is not None and isinstance(self.page, ConnectPage):
            self.page.show_url(self._sign_in.url)
            if self._sign_in.drives:
                self.page.show_drives(self._sign_in.drives)
                self._sign_in.drives = []
            return
        if self.task is None or not isinstance(self.page, ProgressPage):
            return
        latest = self.task.latest
        if latest is not None:
            self.page.show_progress(latest)

    def cancel(self) -> None:
        """Cancel the task, if it is not too late."""
        if self.task is None or not isinstance(
            self.page, (ProgressPage, ConnectPage)
        ):
            return
        if self.task.control.cancel():
            self.page.set_cancelling()
        else:
            self.page.set_too_late()

    def skip_clean_up(self) -> None:
        """Stop deleting what is left of a cancelled upload."""
        if self.task is not None:
            self.task.control.skip_clean_up()

    def connect_account(
        self,
        sign_in: SignIn,
        connected: Callable[[Any], None],
        work: Callable[[Control], Any] | None = None,
        failed: Callable[[BaseException], bool] | None = None,
    ) -> None:
        """Sign in in the browser; then call ``connected``.

        It gets what ``work`` returns, by default the name of the account.
        ``failed`` returns whether it has dealt with an error itself.
        """
        if self.task is not None:
            return
        page = self.page
        page.show_waiting()
        self._sign_in = sign_in

        def done(task: Task) -> None:
            if isinstance(task.error, CancelledError):
                page.show_choice()
            elif task.error is not None:
                if failed is None or not failed(task.error):
                    page.show_error(describe_error(task.error))
            else:
                connected(task.result)

        outcome = self._outcome
        self._start("", work or sign_in.run, done)
        # The user must still hear of it if the window locks now.
        self._outcome = outcome

    def _open_browser(self, url: str) -> None:
        """Open the sign-in in the browser of the user."""
        self.page.set_browser_opened(QDesktopServices.openUrl(QUrl(url)))

    def _open_page(self, url: str) -> None:
        """Open a page of Google that the guide needs."""
        if not QDesktopServices.openUrl(QUrl(url)):
            self.page.show_problem(
                "The browser could not be opened. Copy the page address "
                "into a browser."
            )

    def _choose_drive(self, drive: str) -> None:
        """Go on with the chosen drive of the account."""
        if self._sign_in is not None:
            self.page.set_reading()
            self._sign_in.choose(drive)

    def unlock(self, passphrase: str) -> None:
        """Open the vault."""
        folder = self.folder
        page = self.page

        def work(_control: Control) -> tuple[Vault, bool]:
            vault = open_vault(folder, passphrase)
            return vault, _has_marker(folder)

        def done(task: Task) -> None:
            page.set_busy(False)
            if task.error is not None:
                page.show_error(describe_error(task.error))
                return
            self.vault, unconfirmed = task.result
            self._missed = ""
            if unconfirmed:
                self._show_code(to_recovery_code(self.vault.master_key))
            else:
                self.show_files()
                self.refresh()

        page.set_busy(True)
        self._start("", work, done)

    def set_up(
        self, recover: bool, target: str, code: str, passphrase: str
    ) -> None:
        """Create a vault, or open one with its recovery code."""
        folder = self.folder

        def work(control: Control) -> tuple[Vault, str]:
            new_code = ""
            if recover:
                recover_vault(
                    folder, target, code, passphrase, control=control
                )
            else:
                new_code = create_vault(
                    folder, target, passphrase, control=control
                )
                _set_marker(folder)
            return open_vault(folder, passphrase), new_code

        def done(task: Task) -> None:
            self._creating = False
            if task.error is not None:
                if _has_vault(folder):
                    # Made, but not opened: the marker keeps the code.
                    self.show_start()
                    self.page.show_error(describe_error(task.error))
                    return
                form = self._form
                self._show(form)
                form.show_error(describe_error(task.error))
                return
            self.vault, new_code = task.result
            self._form = None
            if new_code:
                self._show_code(new_code)
            else:
                self.show_files()
                self.refresh()

        self._creating = not recover
        self._start(
            "Opening your vault" if recover else "Creating your vault",
            work,
            done,
        )

    def _show_code(self, code: str) -> None:
        """Show the recovery code until the user has confirmed it."""
        page = CodePage(code)
        page.confirmed.connect(self._code_confirmed)
        page.copy_wanted.connect(lambda: self._clipboard.copy(code))
        self._show(page)

    def _code_confirmed(self) -> None:
        """Go on after the recovery code was typed back."""
        _clear_marker(self.folder)
        self.show_files()
        self.refresh(offer=True)

    def _copy_changed(self, state: CopyState) -> None:
        """Say whether the recovery code is on the clipboard."""
        if isinstance(self.page, (CodePage, RevealPage)):
            self.page.show_copied(state)

    def show_reveal(self) -> None:
        """Show the screen that shows the recovery code again."""
        if self.task is not None or self.vault is None:
            return
        page = RevealPage()
        page.back_wanted.connect(self.show_files)
        page.passphrase_given.connect(self.reveal)
        self._show(page)
        page.passphrase_edit.setFocus()

    def reveal(self, passphrase: str) -> None:
        """Show the recovery code if the passphrase is right."""
        page = self.page
        vault = self.vault
        folder = self.folder

        def work(_control: Control) -> None:
            try:
                key = load_key_file(folder / "vault.key", passphrase)
            except OSError as exc:
                raise VaultError("cannot read the key file") from exc
            if not hmac.compare_digest(key, vault.master_key):
                raise VaultError(
                    "the key file has changed; lock the vault and unlock "
                    "it again"
                )

        def done(task: Task) -> None:
            page.set_busy(False)
            if task.error is not None:
                page.show_error(describe_error(task.error))
                return
            code = to_recovery_code(vault.master_key)
            page.copy_wanted.connect(lambda: self._clipboard.copy(code))
            page.show_code(code)
            if self._clipboard.state is not CopyState.GONE:
                page.show_copied(self._clipboard.state)  # The last copy.

        page.set_busy(True)
        self._start("", work, done, alone=False)

    def refresh(self, *, offer: bool = False) -> None:
        """Read the list of files from the cloud.

        ``offer`` asks about an import afterwards if the vault is empty.
        """
        if self.task is not None or self.vault is None:
            return
        vault = self.vault

        def done(task: Task) -> None:
            self.show_files()
            self._warnings = list(vault.warnings)
            self._files.set_warnings(self._warnings)
            if task.error is not None:
                self._files.show_error(describe_error(task.error))
                # It goes on trying, for example until there is a network.
                self._background.open(vault, works=False)
                self._offer_renewal(task.error, self.refresh, self.show_files)
                return
            self._set_listing(task.result)
            self._background.open(vault)
            if (
                offer
                and not (self.entries or self.folders)
                and can_import(vault.remote.target)
            ):
                page = OfferPage()
                page.later_wanted.connect(self.show_files)
                page.import_wanted.connect(self.show_import)
                self._show(page)

        self._start(
            "Reading your vault",
            lambda control: vault.list_all(control=control),
            done,
        )

    def _set_listing(self, listing: Listing) -> None:
        """Show what is in the vault now."""
        self.entries = listing.files
        self.folders = listing.folders
        self._files.show_error("")
        self._files.set_files(listing.files, listing.folders)

    def _forget_listing(self) -> None:
        """Do not show a list that may be old, if reading it fails."""
        self.entries = None
        self.folders = []
        self._files.set_unknown()

    def create_folder(self, path: str) -> None:
        """Make an empty folder in the vault."""
        if self.vault is None:
            return
        vault = self.vault

        def done(task: Task) -> None:
            error = task.error
            self.show_files()
            # The list was not read again, so its warnings still count.
            self._warnings += [
                text for text in vault.warnings if text not in self._warnings
            ]
            self._files.set_warnings(self._warnings)
            if error is None:
                self._set_listing(task.result)
                self._files.reveal(path)
                return
            if isinstance(error, CancelledError) and not error.__cause__:
                return
            if not isinstance(error, CancelledError):
                # Even a refused name mostly means that the list is old.
                self._forget_listing()
            self._files.show_error(describe_error(error))
            self._offer_renewal(error, self.refresh, self.show_files)

        self._start(
            "Creating a folder",
            lambda control: vault.create_folder(path, control=control),
            done,
        )

    def upload(
        self, sources: list[Path], again: bool, folder: str = ""
    ) -> None:
        """Upload files and folders into ``folder``, "" is the top."""
        vault = self.vault

        def done(task: Task) -> None:
            self._transfer_done(task, upload=True)

        self._start(
            "Uploading",
            lambda control: vault.upload(
                sources, into=folder or None, again=again, control=control
            ),
            done,
        )

    def show_import(self) -> None:
        """List what is in the cloud account; let the user choose."""
        if self.task is not None or self.vault is None:
            return
        if not self._is_known():
            return
        self._files.show_error("")
        self._list_cloud(CloudSource(self.vault.remote.target))

    def _list_cloud(self, source: CloudSource) -> None:
        """List ``source``, and keep it for the import."""
        self._source = source

        def work(control: Control) -> CloudListing:
            control.begin()
            try:
                control.step("reading")
                with source.open(control):
                    listing = source.listing()
                # A cancel that was accepted must still count.
                control.commit()
                return listing
            finally:
                control.end()

        def done(task: Task) -> None:
            error = task.error
            if error is not None:
                self._drop_source()
                if isinstance(error, SignInNeededError):
                    self._offer_import_sign_in()
                    return
                self.show_files()
                if isinstance(error, CancelledError) and not error.__cause__:
                    return
                self._files.show_error(describe_error(error))
                self._offer_renewal(error, self.show_import, self.show_files)
                return
            page = ImportPage(task.result)
            page.back_wanted.connect(self._leave_import)
            page.start_wanted.connect(self.import_files)
            self._form = page
            self._show(page)

        self._start("Reading your cloud", work, done)

    def _offer_import_sign_in(self) -> None:
        """Show how to sign in once more, to read the other files."""
        target = self.vault.remote.target

        def sign_in_wanted() -> None:
            sign_in = ImportSignIn(target)
            self.connect_account(
                sign_in,
                lambda access: self._list_cloud(CloudSource(target, access)),
                functools.partial(_read_access, sign_in),
                # The access of the vault is needed too, and can have ended.
                lambda error: self._offer_renewal(
                    error, self.show_import, self.show_files
                ),
            )

        page = ConnectPage()
        page.back_wanted.connect(self.show_files)
        page.renew_wanted.connect(sign_in_wanted)
        page.show_import_sign_in()
        self._show_connect_page(page)

    def _drop_source(self) -> None:
        """Forget the source of an import, and its access at once."""
        if self._source is not None:
            self._source.forget()
            self._source = None

    def _leave_import(self) -> None:
        """Show the files; read them again if an import has changed them."""
        self._drop_source()
        if self.entries is None:
            self.refresh()
        else:
            self.show_files()

    def import_files(
        self, files: list[CloudFile], folders: list[str]
    ) -> None:
        """Bring files and empty folders of the cloud into the vault."""
        vault = self.vault
        source = self._source

        def work(control: Control) -> Report:
            # ``import_all`` begins ``control`` itself, but a cancel must
            # also work while rclone starts.
            opening = control.part(0, 0, 0, 0)
            opening.begin()
            with source.open(opening):
                return import_all(vault, source, files, folders, control)

        def done(task: Task) -> None:
            self._import_done(task, len(files), len(folders))

        self._start("Importing", work, done, in_parts=True)

    def _import_done(self, task: Task, files: int, folders: int) -> None:
        """Show the result for the numbers of chosen files and folders."""
        self._forget_listing()
        error = task.error
        if error is None:
            report = task.result
        else:
            # There is none if it ended before the first file.
            report = getattr(error, "report", None) or Report([], [], [])
        problem = ""
        if isinstance(error, CancelledError):
            title = "Import cancelled"
            if error.__cause__:
                problem = describe_error(error)
        elif error is not None:
            title = "Import stopped"
            problem = describe_error(error)
        elif report.stopped:
            title = "Import stopped"
            problem = "Too many files in a row did not work."
        else:
            title = "Import finished"
            if report.failed or report.skipped:
                title += ", but not everything worked"
        text = import_summary(
            report, files, folders, complete=error is None
        )
        if (error is not None or report.stopped) and (
            report.done or report.folders
        ):
            text += (
                "\nWhat was imported is in your vault. "
                "Import again to go on."
            )
        details = _details(report, self.vault.warnings)
        form = self._form

        def finished() -> None:
            self._drop_source()
            self._show_result(title, text, problem, details, True)

        def go_on() -> None:
            self._show(form)
            form.show_error(_ENDED_IMPORT)

        if self._offer_renewal(error, go_on, finished):
            # What a lock would tell now.
            self._outcome = f"{title}\n{text}"
        else:
            finished()

    def restore(
        self, paths: list[str] | None, folder: Path, overwrite: bool
    ) -> None:
        """Restore files and folders."""
        vault = self.vault

        def done(task: Task) -> None:
            self._transfer_done(task, upload=False)

        self._start(
            "Restoring",
            lambda control: vault.restore(
                folder, path=paths, overwrite=overwrite, control=control
            ),
            done,
        )

    def delete(self, chosen: Listing) -> None:
        """Delete files and folders from the vault, after the question."""
        vault = self.vault

        def done(task: Task) -> None:
            error = task.error
            details = _details(None, vault.warnings)
            self._forget_listing()
            if error is None:
                number = count_all(
                    len(chosen.files), len(chosen.empty_folders())
                )
                self._show_result(
                    "Deleted",
                    f"{number} deleted",
                    "",
                    details,
                    True,
                )
            elif isinstance(error, CancelledError):
                problem = describe_error(error) if error.__cause__ else ""
                self._show_result(
                    "Deleting cancelled",
                    "Nothing in your vault was changed.",
                    problem,
                    details,
                    True,
                )
            else:

                def failed() -> None:
                    self._show_result(
                        "Deleting failed",
                        "",
                        describe_error(error),
                        details,
                        True,
                    )

                if self._offer_renewal(error, self.refresh, failed):
                    self._outcome = "Deleting failed"
                else:
                    failed()

        self._start(
            "Deleting",
            lambda control: vault.delete(
                chosen.files, chosen.folders, control=control
            ),
            done,
        )

    def _transfer_done(self, task: Task, *, upload: bool) -> None:
        """Show the result of an upload or a restore."""
        word = "Upload" if upload else "Restore"
        warnings = self.vault.warnings
        error = task.error
        back_to_form = (
            isinstance(error, (ValueError, UnsafePathError))
            and self._form is not None
        )
        if upload and not back_to_form:
            self._forget_listing()
        if error is None:
            report = task.result
            title = f"{word} finished"
            if report.failed:
                title += ", but not everything worked"
            text = summary(report, upload=upload)
            details = _details(report, warnings)
            form = self._form

            def finished() -> None:
                self._show_result(title, text, "", details, upload)

            def go_on() -> None:
                self._show(form)
                form.show_error(_ENDED_RESTORE)

            if form is not None and self._offer_renewal(
                report.access_ended, go_on, finished
            ):
                self._outcome = f"{title}\n{text}"
            else:
                finished()
        elif isinstance(error, CancelledError):
            # There is none if it still waited for an automatic upload.
            report = error.report or Report([], [], [])
            if upload:
                text = "Nothing in your vault was changed."
            else:
                text = summary(report, upload=False)
            problem = describe_error(error) if error.__cause__ else ""
            self._show_result(
                f"{word} cancelled",
                text,
                problem,
                _details(report, warnings),
                upload,
            )
        elif back_to_form:
            self._outcome = f"{word} did not start"
            form = self._form
            self._show(form)
            form.show_error(describe_error(error))
        else:
            details = _details(None, warnings)

            def failed() -> None:
                self._show_result(
                    f"{word} failed",
                    "",
                    describe_error(error),
                    details,
                    upload,
                )

            form = self._form
            if form is None or not self._offer_renewal(
                error, lambda: self._show(form), failed
            ):
                failed()
            else:
                # Not why: the access may be renewed when this is read.
                self._outcome = f"{word} failed"

    # -- locking and closing ----------------------------------------------

    def lock(self) -> None:
        """Forget the key and all names, and show the first screen."""
        if self.task is not None:
            return
        self._close_dialogs()
        if (
            isinstance(self.page, (ConnectPage, ResultPage))
            or self.page is self._form
        ):
            # It has no file names. The user may not have seen it.
            self._missed = self._outcome
        if not self._background.active:
            self._background.close()
        # Nobody may have been there to see these in the window.
        for text in self._not_sent & set(self._background.problems.values()):
            notify(text)
        self._not_sent.clear()
        self._forget()
        self._files = None
        self._form = None
        self.show_start()
        # The old screens are deleted first; then nothing holds the key.
        QTimer.singleShot(0, gc.collect)

    def _close_dialogs(self) -> None:
        """Close questions and other small windows without an answer."""
        for dialog in self.findChildren(QDialog):
            dialog.close()

    def _look_at_use(self) -> None:
        """Watch all windows of this program, and lock if it is time."""
        for handle in QGuiApplication.topLevelWindows():
            handle.installEventFilter(self)
        self._lock_if_unused()

    def _lock_if_unused(self) -> bool:
        """Lock when nobody used the window for a while.

        Returns whether an open vault was locked.
        """
        was_open = self.vault is not None
        unused = _now() - self._last_use >= self._lock_after
        if isinstance(self.page, ConnectPage) and self.vault is None:
            # Making an ID or signing in can take longer than this.
            if unused:
                self._last_use = _now()
                self._form.forget_secrets()
        elif self.task is not None and self._sign_in is None:
            self._last_use = _now()
        elif unused and self.task is not None:
            # A sign-in only waits for the user, who is not here.
            self._last_use = _now()
            self._lock_next = True
            self.task.control.cancel()
        elif unused:
            self._last_use = _now()
            if isinstance(self.page, CodePage):
                # Lock only if the code is shown again afterwards.
                _set_marker(self.folder)
                if _has_marker(self.folder):
                    self.lock()
            elif not isinstance(self.page, (StartPage, UnlockPage)):
                self.lock()
            elif isinstance(self.page, UnlockPage):
                # It may hold a passphrase that was typed but not sent.
                self.show_start()
        return self._lock_next or (was_open and self.vault is None)

    def showEvent(self, event) -> None:
        """Watch the use of the window from now on."""
        super().showEvent(event)
        self.windowHandle().installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:
        """Note that the window is in use.

        After the computer slept, the first movement may come before the
        timer has looked. It must not keep the vault open.
        """
        if event.type() in _USE:
            if self._lock_if_unused():
                return True
            self._last_use = _now()
        return super().eventFilter(watched, event)

    def set_tray(self, tray: Tray) -> None:
        """Use ``tray`` as the icon next to the clock."""
        self.tray = tray
        tray.open_wanted.connect(self.appear)
        tray.now_wanted.connect(self._background.start_now)
        tray.quit_wanted.connect(self.leave)
        self._show_background()

    def appear(self, token: str = "") -> bool:
        """Show the window in front; return ``False`` if it is ending.

        ``token`` comes from the desktop and allows it to take the focus.
        """
        if self._quitting or self._ending:
            return False
        if self._closing:
            if self.task is not None and self.task.control.cancelled:
                return False
            # Only waiting for the end of the work: the user came back.
            self._closing = self._leaving = False
        if token:
            os.environ["XDG_ACTIVATION_TOKEN"] = token
        # After the computer slept, this may come before the timer.
        self._lock_if_unused()
        self._last_use = _now()
        self.setWindowState(
            self.windowState() & ~Qt.WindowState.WindowMinimized
        )
        self.show()
        self.raise_()
        self.activateWindow()
        return True

    def leave(self) -> None:
        """End the program, also if uploads could go on without a window."""
        if self.task is not None or isinstance(self.page, CodePage):
            # There is a question to answer first.
            self.appear()
        self._leaving = True
        self.close()

    def _goes_on(self) -> bool:
        """Return whether uploads go on when the window is closed."""
        return (
            not self._leaving
            and self.tray is not None
            and self.tray.usable
            and self._background.active
        )

    def _hide(self) -> None:
        """Lock, and leave only the icon next to the clock."""
        self.lock()
        self.hide()
        if not os.path.lexists(self.folder / _HINT):
            notify(
                "Uploads go on. You find Noxkeep next to the clock.",
                "dialog-information",
            )
            _set_marker(self.folder, _HINT)

    def closeEvent(self, event) -> None:
        """Close at once, or ask if something would be interrupted.

        With automatic uploads, only the window goes away.
        """
        if self._quitting:
            event.accept()
        elif self._ending and self._background.busy:
            # The user is not patient, so do not tidy up in the cloud.
            self._background.close(quickly=True)
            event.ignore()
        elif self.task is not None:
            event.ignore()
            if (
                isinstance(self.page, (ProgressPage, ConnectPage))
                and not self._closing
            ):
                self._ask(
                    "Noxkeep is still working. Do you want to cancel "
                    "and close?",
                    "Cancel and close",
                    self._cancel_and_close,
                )
            else:
                self._closing = True
        elif isinstance(self.page, CodePage):
            event.ignore()
            again = _has_marker(self.folder)
            if again:
                text = "It is shown again when you unlock the vault."
            elif os.path.lexists(self.folder / "vault.key"):
                text = "You can see it later with \"Recovery code…\"."
            else:
                text = "It will not be shown again!"
            self._ask(
                f"You have not confirmed the recovery code yet. {text}",
                "Close",
                self.quit,
            )
        else:
            event.accept()
        if event.isAccepted() and not self._quitting and self._goes_on():
            event.ignore()
            self._hide()
        if event.isAccepted() and not self._quitting:
            self._background.close()
            if self._background.busy:
                # It ends in some seconds, and then closes the window.
                self._ending = True
                self._close_dialogs()
                self._forget()
                self.hide()
                QTimer.singleShot(
                    _TIDY_SECONDS * 1000,
                    self,
                    lambda: self._background.close(quickly=True),
                )
                event.ignore()
        if event.isAccepted():
            self._forget()
            if self.tray is not None:
                self.tray.hide()
            self.gone.emit()

    def _cancel_and_close(self) -> None:
        """Cancel the task and close as soon as it has ended."""
        self._closing = True
        self._too_late = (
            self.task is not None and not self.task.control.cancel()
        )
        self.cancel()

    def _ask(
        self, text: str, yes: str, action: Callable[[], None]
    ) -> None:
        """Ask a question without stopping the window."""
        if self._question is not None:
            self._question.raise_()
            return
        box = QMessageBox(self)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.setIconPixmap(theme.sign_icon("info", theme.YELLOW).pixmap(32, 32))
        box.setWindowTitle("Noxkeep")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(text)
        accept = NeonButton(yes)
        back = NeonButton("Back")
        box.addButton(accept, QMessageBox.ButtonRole.AcceptRole)
        box.addButton(back, QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(back)
        box.setEscapeButton(back)
        self._question = box

        def answered(_result: int) -> None:
            self._question = None
            if box.clickedButton() is accept:
                action()
            else:
                self._leaving = False

        box.finished.connect(answered)
        box.open()

    def quit(self) -> None:
        """End the program without asking, after stopping the task."""
        self._quitting = True
        self._background.close(quickly=True)
        if self.task is None:
            # Later, because Qt ignores it before the event loop runs.
            QTimer.singleShot(0, self._end)
            return
        control = self.task.control
        accepted = control.cancel()
        # Do not wait for the deletion of many files that nobody needs. A
        # vault that could not be made has only one, and it must go.
        if not self._creating and (not accepted or control.deleting):
            control.skip_clean_up()

    def _forget(self) -> None:
        """Drop the key and the names."""
        self._clipboard.clear()
        self.vault = None
        self.entries = None
        self.folders = []
        self._warnings = []
        self._drop_source()

    def _end(self) -> None:
        """Close the window and end the program."""
        self._close_dialogs()
        self._forget()
        if self._background.busy:
            self._ending = True
            return
        self.close()
        QApplication.quit()


def _install_hooks() -> None:
    """Report mistakes in the program without names or secrets.

    When the window is started from the menu, the error output goes to
    the system log, and the message of an exception can hold file names.
    """

    def report(kind: type[BaseException], trace: Any) -> None:
        place = "?"
        while trace is not None:
            code = trace.tb_frame.f_code
            place = f"{Path(code.co_filename).name}:{trace.tb_lineno}"
            trace = trace.tb_next
        sys.stderr.write(f"noxkeep: {kind.__name__} at {place}\n")

    sys.excepthook = lambda kind, _exc, trace: report(kind, trace)
    threading.excepthook = lambda args: report(
        args.exc_type, args.exc_traceback
    )
    sys.unraisablehook = lambda args: report(
        args.exc_type, args.exc_traceback
    )


def _quit_on_signals(window: MainWindow) -> tuple[Any, ...]:
    """End in good order on SIGTERM, SIGHUP and SIGINT.

    Qt only gives Python a chance to look at signals when something
    happens in the window. Python writes to a socket for each signal,
    and Qt watches it. The result must be kept.
    """
    read_end, write_end = socket.socketpair()
    read_end.setblocking(False)
    write_end.setblocking(False)
    signal.set_wakeup_fd(write_end.fileno(), warn_on_full_buffer=False)
    notifier = QSocketNotifier(
        read_end.fileno(), QSocketNotifier.Type.Read, window
    )

    def wake() -> None:
        try:
            read_end.recv(4096)
        except OSError:
            pass

    notifier.activated.connect(wake)
    for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        if signal.getsignal(number) != signal.SIG_IGN:
            signal.signal(number, lambda *_args: window.quit())
    return read_end, write_end, notifier


class _Others:
    """Shows the window when Noxkeep is started again."""

    def __init__(self, window: MainWindow, single: Single) -> None:
        """Answer from now on."""
        self._window = window
        self._single = single
        self._notifier: QSocketNotifier | None = None
        window.take_folder = self._move
        self._watch()

    def _watch(self) -> None:
        """Wait for programs that ask."""
        if self._single.listener is not None:
            self._notifier = QSocketNotifier(
                self._single.listener.fileno(), QSocketNotifier.Type.Read
            )
            self._notifier.activated.connect(
                lambda *_args: self._single.answer(self._window.appear)
            )

    def _stop(self) -> None:
        """Do not wait any more; must come before closing the socket."""
        if self._notifier is not None:
            self._notifier.setEnabled(False)
            self._notifier = None

    def _move(self, folder: Path) -> bool:
        """Stand for another vault, unless another window does."""
        self._stop()
        moved = self._single.move(folder)
        self._watch()
        return moved

    def end(self) -> None:
        """Let another program be the first one."""
        self._stop()
        self._single.release()


def _change_menu(add: bool, vault: str | None) -> int:
    """Add or remove the start menu entry; return the exit code."""
    try:
        if add:
            path = add_entry(Path(vault) if vault else None)
            print(f"Noxkeep is in the start menu: {escape_text(str(path))}")
        elif remove_entry():
            print("Noxkeep is no longer in the start menu.")
        else:
            print("Noxkeep was not in the start menu.")
    except MenuError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    """Show the window; return the exit code."""
    parser = argparse.ArgumentParser(
        prog="noxkeep.gui", description="The window of Noxkeep."
    )
    parser.add_argument(
        "--vault",
        metavar="FOLDER",
        default=None,
        help="vault folder (default: ~/.local/share/noxkeep)",
    )
    menu = parser.add_mutually_exclusive_group()
    menu.add_argument(
        "--add-to-menu",
        action="store_true",
        help="add Noxkeep to the start menu and end",
    )
    menu.add_argument(
        "--remove-from-menu",
        action="store_true",
        help="remove Noxkeep from the start menu and end",
    )
    args = parser.parse_args(argv)
    if args.add_to_menu or args.remove_from_menu:
        return _change_menu(args.add_to_menu, args.vault)
    folder = Path(args.vault) if args.vault else usual_folder()
    # A crash must not write the key to a file.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    _install_hooks()
    single = Single(folder)
    first = single.claim(os.environ.get("XDG_ACTIVATION_TOKEN", ""))
    if first is None:
        text = "Noxkeep is already running but does not answer."
        print(f"error: {text}", file=sys.stderr)
        notify(text)
        return 1
    if not first:
        print("Noxkeep is already running. Its window is shown.")
        return 0
    app = QApplication(sys.argv[:1])
    app.setApplicationName("Noxkeep")
    app.setDesktopFileName("noxkeep")
    app.setWindowIcon(theme.app_icon())
    app.setQuitOnLastWindowClosed(False)
    theme.use(app)
    window = MainWindow(folder.absolute())
    window.set_tray(Tray(app.windowIcon(), window))
    window.gone.connect(app.quit, Qt.ConnectionType.QueuedConnection)
    others = _Others(window, single)
    keep = _quit_on_signals(window)
    window.show()
    code = app.exec()
    if window.task is not None:
        window.task.control.cancel()
        window.task.wait()
    signal.set_wakeup_fd(-1)
    del keep
    others.end()
    return code
