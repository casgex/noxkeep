"""Tests for the main window: work, locking, closing and signals."""

import fcntl
import functools
import gc
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import unittest
import weakref
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import (
        QEvent,
        QItemSelectionModel,
        QModelIndex,
        QPoint,
        Qt,
    )
    from PySide6.QtGui import QAction
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import (
        QApplication,
        QLabel,
        QLineEdit,
        QListWidget,
        QMessageBox,
        QPushButton,
        QTreeView,
        QWidget,
    )
except ImportError as exc:
    raise unittest.SkipTest("PySide6 is missing") from exc

import noxkeep.accounts as accounts
import noxkeep.gui.app as app_module
import noxkeep.gui.connect as connect_module
import noxkeep.vault as vault_module
from noxkeep.automatic import Settings
from noxkeep.control import Control
from noxkeep.errors import AccessEndedError, RemoteError
from noxkeep.gui.app import MainWindow
from noxkeep.gui.connect import ConnectPage
from noxkeep.gui.files import FilesPage
from noxkeep.gui.folder import FolderDialog
from noxkeep.gui.start import (
    CodePage,
    RevealPage,
    SetupPage,
    StartPage,
    UnlockPage,
)
from noxkeep.gui.task import Task, rclone_targets
from noxkeep.gui.transfer import (
    ProgressPage,
    RestorePage,
    ResultPage,
    UploadPage,
)
from noxkeep.index import IndexEntry
from noxkeep.keys import create_key_file, to_recovery_code
from noxkeep.remote import Remote
from noxkeep.vault import (
    Listing,
    create_vault,
    open_vault,
    recover_vault,
)

from tests.test_keys import old_recovery_code
from tests.test_vault import FAST_PARAMS, VaultTestCase

APP = QApplication.instance() or QApplication([])
MARKER = "recovery-code-not-confirmed"


class WindowTestCase(VaultTestCase):
    """Drives a real window with a local folder as the cloud."""

    def setUp(self):
        super().setUp()
        for name, real in (
            ("create_vault", create_vault),
            ("recover_vault", recover_vault),
        ):
            fast = functools.partial(real, params=FAST_PARAMS)
            patcher = patch.object(app_module, name, fast)
            patcher.start()
            self.addCleanup(patcher.stop)

        # Never on the desktop of whoever runs the tests.
        patcher = patch.dict(os.environ, {
            "HOME": str(self.root / "home"),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_RUNTIME_DIR": str(self.root / "run"),
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={self.root / 'bus'}",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(app_module, "notify")
        self.notified = patcher.start()
        self.addCleanup(patcher.stop)

    def window(self, **options):
        """Show a window for ``vault_dir``."""
        window = MainWindow(self.vault_dir, **options)
        self.addCleanup(self.drop, window)
        window.show()
        return window

    def drop(self, window):
        """Stop everything of ``window``."""
        if window.task is not None:
            window.task.control.cancel()
            window.task.control.skip_clean_up()
            window.task.wait()
        for task in (window._targets, window._cloud):
            if task is not None:
                task.wait()
        round_task = window._background._task
        window._background.close(quickly=True)
        if round_task is not None:
            round_task.wait()
        window._quitting = True
        window.close()
        window.deleteLater()
        APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def wait(self, condition, seconds=15):
        """Let the window work until ``condition()`` is true."""
        end = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), end, "waited too long")
            QTest.qWait(10)

    def wait_page(self, window, kind):
        """Wait for a screen of class ``kind`` and return it."""
        self.wait(lambda: isinstance(window.page, kind))
        return window.page

    def press(self, window, name):
        """Press a button or a menu entry of the current screen."""
        kind = QAction if name.endswith("Entry") else QPushButton
        button = window.page.findChild(kind, name)
        self.assertTrue(button.isEnabled(), name)
        button.trigger() if kind is QAction else button.click()

    def type_in(self, window, name, text):
        """Fill a field of the current screen."""
        window.page.findChild(QLineEdit, name).setText(text)

    def text(self, window, name):
        """Return the text of a label of the current screen."""
        return window.page.findChild(QLabel, name).text()

    def unlocked(self, **options):
        """Return a window that shows the files of an existing vault."""
        if not self.vault_dir.exists():
            self.create()
        window = self.window(**options)
        self.type_in(window, "passphraseEdit", self.passphrase)
        self.press(window, "unlockButton")
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        return window

    def slow(self, limit="1M"):
        """Make every transfer slow."""
        patcher = patch.dict(os.environ, {"RCLONE_BWLIMIT": limit})
        patcher.start()
        self.addCleanup(patcher.stop)

    def start_upload(self, window, *sources):
        """Upload ``sources`` through the screen."""
        window.show_upload(list(sources))
        self.press(window, "startButton")

    def fill_setup(self, window, code=None):
        """Fill in the form for a new or an existing vault."""
        page = window.page
        page.target_box.setCurrentText(str(self.cloud_dir))
        if code is not None:
            self.type_in(window, "codeEdit", code)
        self.type_in(window, "passphraseEdit", self.passphrase)
        self.type_in(window, "repeatEdit", self.passphrase)

    def confirm_code(self, window):
        """Type the two words back; return the whole code."""
        page = window.page
        words = self.text(window, "codeLabel").split()[1::2]
        self.press(window, "writtenButton")
        for name, number in zip(("firstEdit", "secondEdit"), page.asked):
            self.type_in(window, name, words[number])
        self.press(window, "confirmButton")
        return " ".join(words)

    def questions(self, window):
        """Return the open questions."""
        return [
            box
            for box in window.findChildren(QMessageBox)
            if box.isVisible()
        ]


class Setup(WindowTestCase):
    """Creating, recovering and unlocking."""

    def test_create(self):
        window = self.window()
        self.assertIsInstance(window.page, StartPage)
        self.press(window, "createButton")
        self.assertIsInstance(window.page, SetupPage)
        self.fill_setup(window)
        self.press(window, "okButton")
        self.assertIsInstance(window.page, ProgressPage)
        self.wait_page(window, CodePage)
        self.assertTrue((self.vault_dir / MARKER).exists())
        code = self.confirm_code(window)
        self.assertFalse((self.vault_dir / MARKER).exists())
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        self.assertEqual(window.entries, [])
        key = open_vault(self.vault_dir, self.passphrase).master_key
        self.assertEqual(code, to_recovery_code(key))

    def test_unconfirmed_code_is_shown_again(self):
        window = self.window()
        window.show_setup(False)
        self.fill_setup(window)
        self.press(window, "okButton")
        self.wait_page(window, CodePage)
        code = self.text(window, "codeLabel")
        self.assertFalse(window.close())
        box = self.questions(window)[0]
        self.assertIn("shown again", box.text())
        box.defaultButton().click()
        self.assertTrue(window.isVisible())
        window.close()
        self.questions(window)[0].buttons()[0].click()
        self.wait(lambda: not window.isVisible(), 2)

        window = self.window()
        self.type_in(window, "passphraseEdit", self.passphrase)
        self.press(window, "unlockButton")
        self.wait_page(window, CodePage)
        self.assertEqual(self.text(window, "codeLabel"), code)
        self.confirm_code(window)
        self.wait_page(window, FilesPage)

    def test_failed_setup_keeps_the_form(self):
        (self.cloud_dir / "other").write_bytes(b"x")
        window = self.window()
        self.press(window, "createButton")
        self.fill_setup(window)
        self.press(window, "okButton")
        page = self.wait_page(window, SetupPage)
        self.assertIn("not empty", page.error_banner.text())
        self.assertEqual(page.passphrase_edit.text(), self.passphrase)
        self.assertFalse(self.vault_dir.exists())

    def test_recover(self):
        code = self.create()
        self.vault_dir = self.root / "second"
        window = self.window()
        self.press(window, "recoverButton")
        self.fill_setup(window, code)
        self.press(window, "okButton")
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        self.assertEqual(window.entries, [])
        self.assertFalse((self.vault_dir / MARKER).exists())

    def test_recover_with_an_old_code(self):
        """Vaults made before there were words."""
        self.create()
        key = open_vault(self.vault_dir, self.passphrase).master_key
        self.vault_dir = self.root / "second"
        window = self.window()
        self.press(window, "recoverButton")
        self.fill_setup(window, old_recovery_code(key))
        self.press(window, "okButton")
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        self.assertEqual(window.vault.master_key, key)

    def test_recover_with_a_wrong_word(self):
        code = self.create().split()
        code[6] = "secretly"
        self.vault_dir = self.root / "second"
        window = self.window()
        self.press(window, "recoverButton")
        page = window.page
        self.fill_setup(window, " ".join(code))
        self.press(window, "okButton")
        self.wait(lambda: window.task is None)
        self.assertIs(window.page, page)
        self.assertIn("Word 7 of the", page.error_banner.text())
        self.assertFalse(self.vault_dir.exists())

    def test_wrong_passphrase(self):
        self.create()
        window = self.window()
        self.type_in(window, "passphraseEdit", "wrong")
        self.press(window, "unlockButton")
        page = window.page
        self.assertFalse(page.passphrase_edit.isEnabled())
        self.wait(lambda: window.task is None)
        self.assertIsInstance(page, UnlockPage)
        self.assertTrue(page.error_banner.text())
        self.assertTrue(page.passphrase_edit.isEnabled())
        self.assertIsNone(window.vault)

    def set_target(self, target):
        """Let the vault say that its files are at ``target``."""
        path = self.vault_dir / "config.json"
        document = json.loads(path.read_text())
        document["remote"] = target
        path.write_text(json.dumps(document))

    def test_unlock_screen_names_the_cloud(self):
        self.create()
        window = self.window()
        label = window.page.cloud_label
        self.assertEqual(
            label.text(), "Stored in: a folder on this computer"
        )
        (self.root / "rclone.conf").write_text("[mine]\ntype = drive\n")
        self.set_target("mine:noxkeep")
        window.show_start()
        self.assertEqual(window.page.cloud_label.text(), "Stored in: …")
        self.wait(lambda: window._cloud is None)
        self.assertEqual(
            window.page.cloud_label.text(), "Stored in: Google Drive"
        )
        for target in ("", ":local:/x"):
            self.set_target(target)
            window.show_start()
            self.assertEqual(
                window.page.cloud_label.text(), "Stored in: unknown"
            )
        (self.vault_dir / "config.json").write_text("{")
        window.show_start()
        self.assertEqual(
            window.page.cloud_label.text(), "Stored in: unknown"
        )

    def test_late_name_of_another_vault_is_not_shown(self):
        self.create()
        self.set_target("mine:noxkeep")
        go = threading.Event()
        self.addCleanup(go.set)

        def slow(_target, _control):
            go.wait(10)
            return "Wrong"

        with patch.object(app_module, "cloud_name", slow):
            window = self.window()
            task = window._cloud
        self.set_target(str(self.root))
        window.show_start()
        go.set()
        task.wait()
        QTest.qWait(50)
        self.assertEqual(
            window.page.cloud_label.text(),
            "Stored in: a folder on this computer",
        )

    def test_targets_come_from_rclone(self):
        self.assertEqual(rclone_targets(Control()), [])
        (self.root / "rclone.conf").write_text(
            "[one]\ntype = local\n[two]\ntype = local\n"
        )
        self.assertEqual(
            rclone_targets(Control()), ["one:noxkeep", "two:noxkeep"]
        )
        window = self.window()
        self.press(window, "createButton")
        self.wait(lambda: window._targets is None)
        self.assertEqual(window.page.target_box.count(), 2)
        self.assertEqual(window.page.target_box.currentText(), "")


class Reveal(WindowTestCase):
    """Copying the recovery code and showing it again."""

    def setUp(self):
        super().setUp()
        self.board = QApplication.clipboard()
        self.board.setText("before")

    def ask(self, window, passphrase):
        """Ask for the code with ``passphrase`` and wait for the answer."""
        self.press(window, "codeEntry")
        page = self.wait_page(window, RevealPage)
        self.type_in(window, "passphraseEdit", passphrase)
        self.press(window, "showButton")
        self.assertFalse(page.passphrase_edit.isEnabled())
        self.assertEqual(page.passphrase_edit.text(), "")
        self.wait(lambda: window.task is None)
        self.assertIs(window.page, page)
        return page

    def test_show_and_copy(self):
        window = self.unlocked()
        code = to_recovery_code(window.vault.master_key)
        page = self.ask(window, self.passphrase)
        self.assertEqual(
            self.text(window, "codeLabel").split()[1::2], code.split()
        )
        self.assertTrue(page.done_button.isVisible())
        self.assertFalse(page.passphrase_edit.isVisible())
        self.assertEqual(self.board.text(), "before")
        self.press(window, "copyButton")
        self.assertEqual(self.board.text(), code)
        self.assertIn("Copied for one minute", self.text(window, "copyNote"))
        self.board.setText("other")
        self.wait(
            lambda: "No longer" in self.text(window, "copyNote")
        )
        self.press(window, "copyButton")
        self.press(window, "doneButton")
        self.assertIsInstance(window.page, FilesPage)
        # There is still time to paste it, and the page says so.
        self.assertEqual(self.board.text(), code)
        self.ask(window, self.passphrase)
        self.assertIn("Copied for", self.text(window, "copyNote"))
        window._clipboard.clear()
        self.assertIn("No longer", self.text(window, "copyNote"))
        self.press(window, "doneButton")
        self.ask(window, self.passphrase)
        self.assertIn("Only for", self.text(window, "copyNote"))
        self.press(window, "copyButton")
        with patch("sys.excepthook") as problem:
            window.lock()
        problem.assert_not_called()
        self.assertEqual(self.board.text(), "")
        self.assertEqual(window._clipboard._keep_for, 60)

    def test_wrong_passphrase(self):
        window = self.unlocked()
        page = self.ask(window, "wrong passphrase")
        self.assertIn("rong passphrase", page.error_banner.text())
        self.assertEqual(self.text(window, "codeLabel"), "")
        self.assertFalse(page.code_view.isVisible())
        self.press(window, "backButton")
        self.assertIsInstance(window.page, FilesPage)
        self.assertIsNotNone(window.vault)

    def test_other_key_file(self):
        """Its passphrase must not show the code of the open vault."""
        window = self.unlocked()
        path = self.vault_dir / "vault.key"
        path.unlink()
        create_key_file(path, "another passphrase", params=FAST_PARAMS)
        page = self.ask(window, "another passphrase")
        self.assertIn("The key file has changed", page.error_banner.text())
        self.assertEqual(self.text(window, "codeLabel"), "")

    def test_missing_key_file(self):
        window = self.unlocked()
        (self.vault_dir / "vault.key").unlink()
        page = self.ask(window, self.passphrase)
        self.assertEqual(page.error_banner.text(), "Cannot read the key file")
        self.assertEqual(self.text(window, "codeLabel"), "")

    def test_new_vault(self):
        window = self.window()
        window.show_setup(False)
        self.fill_setup(window)
        self.press(window, "okButton")
        self.wait_page(window, CodePage)
        self.press(window, "copyButton")
        copied = self.board.text()
        self.assertIn("Copied", self.text(window, "copyNote"))
        self.assertEqual(self.confirm_code(window), copied)
        self.wait_page(window, FilesPage)
        self.assertEqual(self.board.text(), copied)
        self.wait(lambda: window.task is None)
        window.close()
        self.assertEqual(self.board.text(), "")

    def test_closing_without_the_marker_says_where_the_code_is(self):
        window = self.window()
        window.show_setup(False)
        self.fill_setup(window)
        self.press(window, "okButton")
        self.wait_page(window, CodePage)
        (self.vault_dir / MARKER).unlink()
        window.close()
        box = self.questions(window)[0]
        self.assertIn("Recovery code…", box.text())
        box.defaultButton().click()
        key = self.vault_dir / "vault.key"
        away = key.rename(self.root / "away")
        window.close()
        box = self.questions(window)[-1]
        self.assertIn("It will not be shown again!", box.text())
        away.rename(key)
        box.buttons()[0].click()
        self.wait(lambda: not window.isVisible(), 2)
        window = self.unlocked()
        self.ask(window, self.passphrase)
        self.assertTrue(self.text(window, "codeLabel"))

    def test_what_was_copied_after_it_stays_when_closing(self):
        window = self.unlocked()
        self.ask(window, self.passphrase)
        self.press(window, "copyButton")
        self.board.setText("other")
        window.close()
        self.assertEqual(self.board.text(), "other")

    def test_locks_with_the_code_on_the_screen(self):
        window = self.unlocked(lock_after=1)
        self.ask(window, self.passphrase)
        self.press(window, "copyButton")
        self.wait(lambda: isinstance(window.page, UnlockPage))
        self.assertIsNone(window.vault)
        self.assertEqual(self.board.text(), "")
        APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertIsNone(window.findChild(RevealPage))

    def test_not_during_a_task(self):
        window = self.unlocked()
        window.refresh()
        page = window.page
        window.show_reveal()
        self.assertIs(window.page, page)
        self.wait(lambda: window.task is None)


class Transfers(WindowTestCase):
    """Uploads and restores through the screens."""

    def test_upload_and_restore(self):
        window = self.unlocked()
        folder = self.make_tree(
            self.root / "from" / "docs", {"a": b"a", "s/b": b"bb"}
        )
        note = self.write_file(self.root / "from" / "note", b"note")
        self.start_upload(window, folder, note)
        page = self.wait_page(window, ResultPage)
        self.assertEqual(self.text(window, "titleLabel"), "Upload finished")
        self.assertIn("3 uploaded", self.text(window, "summaryLabel"))
        self.press(window, "doneButton")
        del page
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        self.assertEqual(len(window.entries), 3)

        window.page.findChild(QTreeView, "filesView").selectAll()
        self.press(window, "restoreButton")
        page = window.page
        self.assertIsInstance(page, RestorePage)
        self.assertIn("3 files", self.text(window, "countLabel"))
        page.set_destination(self.root / "out")
        self.press(window, "startButton")
        self.wait_page(window, ResultPage)
        self.assertIn("3 restored", self.text(window, "summaryLabel"))
        self.assertEqual((self.root / "out/docs/s/b").read_bytes(), b"bb")
        self.press(window, "doneButton")
        self.assertIsInstance(window.page, FilesPage)

        window.show_restore(["note"])
        window.page.set_destination(self.root / "out")
        self.press(window, "startButton")
        self.wait_page(window, ResultPage)
        details = window.page.findChild(QListWidget, "detailsList")
        self.assertEqual(details.count(), 1)
        self.assertIn("Failed: note", details.item(0).text())
        self.assertIn("not everything", self.text(window, "titleLabel"))

    def test_wrong_source_returns_to_the_form(self):
        window = self.unlocked()
        note = self.write_file(self.root / "note", b"note")
        window.show_upload([note])
        note.unlink()
        self.press(window, "startButton")
        self.wait(lambda: window.task is None)
        page = window.page
        self.assertIsInstance(page, UploadPage)
        self.assertEqual(page.sources(), [note])
        self.assertIn("does not exist", self.text(
            window, "errorBannerText"))

    def test_cancel_upload(self):
        window = self.unlocked()
        before = self.cloud_snapshot()
        self.slow()
        big = self.write_file(self.root / "big", os.urandom(8_000_000))
        self.start_upload(window, big)
        self.wait(
            lambda: window.task.latest is not None
            and window.task.latest.step == "sending"
        )
        self.press(window, "cancelButton")
        self.assertIn("Cancelling", self.text(window, "stepLabel"))
        self.wait_page(window, ResultPage)
        self.assertEqual(
            self.text(window, "titleLabel"), "Upload cancelled"
        )
        self.assertIn("Nothing", self.text(window, "summaryLabel"))
        self.assertEqual(self.cloud_snapshot(), before)

    def test_too_late_to_cancel(self):
        window = self.unlocked()
        go_on = threading.Event()
        self.addCleanup(go_on.set)
        real = Remote.upload

        def upload(remote, local, name, **options):
            if name.startswith("index/"):
                go_on.wait(10)
            real(remote, local, name, **options)

        note = self.write_file(self.root / "note", b"note")
        with patch.object(Remote, "upload", upload):
            self.start_upload(window, note)
            self.wait(
                lambda: window.task.latest is not None
                and window.task.latest.step == "finishing"
            )
            window.cancel()
            button = window.page.findChild(QPushButton, "cancelButton")
            self.assertIn("Too late", button.text())
            self.assertFalse(button.isEnabled())
            go_on.set()
            self.wait_page(window, ResultPage)
        self.assertEqual(self.text(window, "titleLabel"), "Upload finished")

    def test_list_fails_after_an_upload(self):
        """The old list must not look like the new one."""
        window = self.unlocked()
        self.start_upload(window, self.write_file(self.root / "f", b"x"))
        self.wait_page(window, ResultPage)
        with patch.object(Remote, "names", side_effect=RemoteError("gone")):
            self.press(window, "doneButton")
            self.wait_page(window, FilesPage)
            self.wait(lambda: window.task is None)
        self.assertIn("not read yet", self.text(window, "emptyLabel"))
        self.assertIsNone(window.entries)

    def test_all_warnings_after_a_restore(self):
        window = self.unlocked()
        source = self.root / "many"
        for number in range(7):
            self.write_file(source / str(number), b"x")
        window.vault.upload(source)
        for path in (self.cloud_dir / "objects").iterdir():
            path.unlink()
        window.refresh()
        self.wait(lambda: window.entries and window.task is None)
        window.restore(None, self.root / "out", False)
        self.wait_page(window, ResultPage)
        window.show_files()
        self.press(window, "warningsButton")
        shown = window.page.findChild(QListWidget, "detailsList")
        self.assertEqual(shown.count(), 7)

    def test_vault_in_use_shows_no_old_warnings(self):
        window = self.unlocked()
        window.vault.warnings = ["old"]
        source = self.write_file(self.root / "f", b"x")
        with open(self.vault_dir / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.start_upload(window, source)
            page = self.wait_page(window, ResultPage)
        self.assertIn("in use", page.problemBanner.text())
        self.assertEqual(page.detailsList.count(), 0)

    def test_list_fails(self):
        self.create()
        with patch.object(
            Remote, "names", side_effect=RemoteError("no <b>answer\x1b")
        ):
            window = self.unlocked()
            banner = self.text(window, "errorBannerText")
            self.assertEqual(banner, "No <b>answer\\x1b")
        self.press(window, "uploadButton")
        self.assertIsInstance(window.page, FilesPage)
        self.assertIn("Refresh", self.text(window, "errorBannerText"))
        self.press(window, "refreshEntry")
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        self.assertEqual(self.text(window, "errorBannerText"), "")


class Deleting(WindowTestCase):
    """Deleting files through the button and the question."""

    def setUp(self):
        super().setUp()
        self.create()
        self.open_it().upload(self.make_tree(
            self.root / "from" / "docs",
            {"a": b"a", "s/b": b"bb", "s/c": b"ccc"},
        ))
        self.start = self.cloud_snapshot()

    def ask(self, window, path="docs/s"):
        """Select ``path`` and press "Delete…"; return the question."""
        view = window.page.findChild(QTreeView, "filesView")
        view.expandAll()
        model = view.model()
        index = QModelIndex()
        for name in path.split("/"):
            (index,) = [
                model.index(row, 0, index)
                for row in range(model.rowCount(index))
                if model.index(row, 0, index).data() == name
            ]
        view.selectionModel().select(
            index,
            QItemSelectionModel.SelectionFlag.ClearAndSelect
            | QItemSelectionModel.SelectionFlag.Rows,
        )
        self.press(window, "deleteButton")
        (box,) = self.questions(window)
        return box

    def answer(self, box, text):
        """Press the button of the question with ``text``."""
        (button,) = [b for b in box.buttons() if b.text() == text]
        button.click()

    def test_delete(self):
        window = self.unlocked()
        box = self.ask(window)
        self.assertEqual(
            box.text(),
            "Delete 2 files (5 B) from the vault? This cannot be undone. "
            "The files on your computer stay.",
        )
        self.assertEqual(box.defaultButton().text(), "Back")
        self.answer(box, "Delete")
        self.wait_page(window, ResultPage)
        self.assertEqual(self.text(window, "titleLabel"), "Deleted")
        self.assertEqual(
            self.text(window, "summaryLabel"), "2 files deleted"
        )
        self.press(window, "doneButton")
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        self.assertEqual([e.path for e in window.entries], ["docs/a"])
        self.assertEqual(
            (self.root / "from/docs/s/b").read_bytes(), b"bb"
        )

    def test_enter_and_escape_delete_nothing(self):
        window = self.unlocked()
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Escape):
            box = self.ask(window)
            QTest.keyClick(box, key)
            self.wait(lambda: not self.questions(window))
            self.assertIsNone(window.task)
            self.assertIsInstance(window.page, FilesPage)
        self.assertEqual(self.cloud_snapshot(), self.start)

    def test_files_that_a_search_hides(self):
        window = self.unlocked()
        self.type_in(window, "searchEdit", "s/b")
        QTest.qWait(400)
        box = self.ask(window)
        self.assertIn("Delete 2 files", box.text())
        self.assertIn("Your search hides 1 of them.", box.text())
        self.answer(box, "Back")

    def test_locked_with_an_open_question(self):
        window = self.unlocked()
        self.ask(window)
        window.lock()
        self.wait(lambda: not self.questions(window))
        self.assertIsNone(window.task)
        self.assertEqual(self.cloud_snapshot(), self.start)

    def test_changed_on_another_computer(self):
        window = self.unlocked()
        box = self.ask(window)
        self.write_file(self.root / "from/docs/s/b", b"new")
        self.open_it().upload(self.root / "from/docs")
        now = self.cloud_snapshot()
        self.answer(box, "Delete")
        self.wait_page(window, ResultPage)
        self.assertEqual(self.text(window, "titleLabel"), "Deleting failed")
        self.assertIn("nothing was deleted", self.text(
            window, "problemBannerText"))
        self.assertEqual(self.cloud_snapshot(), now)
        self.assertIsNone(window.entries)

    def test_cancel(self):
        window = self.unlocked()
        box = self.ask(window)
        go_on = threading.Event()
        self.addCleanup(go_on.set)
        real = Remote.names

        def names(remote, folder):
            go_on.wait(10)
            return real(remote, folder)

        with patch.object(Remote, "names", names):
            self.answer(box, "Delete")
            self.press(window, "cancelButton")
            go_on.set()
            self.wait_page(window, ResultPage)
        self.assertEqual(
            self.text(window, "titleLabel"), "Deleting cancelled"
        )
        self.assertIn("Nothing", self.text(window, "summaryLabel"))
        self.assertEqual(self.cloud_snapshot(), self.start)


class Folders(WindowTestCase):
    """Creating folders in the vault and using them."""

    def setUp(self):
        super().setUp()
        self.create()
        self.open_it().upload(self.make_tree(
            self.root / "from" / "docs", {"a": b"a"}
        ))

    def dialog(self, window, place=""):
        """Ask for a new folder in ``place``; return the dialog."""
        window._files.folder_wanted.emit(place)
        (dialog,) = [
            d for d in window.findChildren(FolderDialog) if d.isVisible()
        ]
        return dialog

    def make(self, window, name, place=""):
        """Create a folder through the dialog."""
        dialog = self.dialog(window, place)
        dialog.findChild(QLineEdit, "nameEdit").setText(name)
        dialog.findChild(QPushButton, "createButton").click()

    def test_create_upload_and_delete(self):
        window = self.unlocked()
        self.make(window, "new", "docs")
        self.assertEqual(self.text(window, "titleLabel"), "Creating a folder")
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        self.assertEqual(window.folders, ["docs/new"])
        view = window.page.findChild(QTreeView, "filesView")
        (row,) = view.selectionModel().selectedRows()
        self.assertEqual(row.data(), "new")

        window._files.upload_into_wanted.emit([], "docs/new")
        self.assertEqual(
            self.text(window, "titleLabel"), 'Upload to "docs/new"'
        )
        note = self.write_file(self.root / "note", b"note")
        window.page.add_sources([note])
        self.press(window, "startButton")
        self.wait_page(window, ResultPage)
        self.press(window, "doneButton")
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        self.assertEqual(
            [e.path for e in window.entries], ["docs/a", "docs/new/note"]
        )

        window.ask_delete(["docs/new/note"], 0)
        self.press_question(window, "Delete")
        self.press(window, "doneButton")
        self.wait(lambda: window.entries is not None)
        self.assertEqual(window.folders, ["docs/new"])
        window.ask_delete(["docs/new"], 0)
        (box,) = self.questions(window)
        self.assertEqual(
            box.text(),
            "Delete 1 empty folder from the vault? This cannot be undone.",
        )
        self.press_question(window, "Delete")
        self.assertEqual(
            self.text(window, "summaryLabel"), "1 empty folder deleted"
        )
        self.assertEqual(self.open_it().list_all().folders, [])

    def press_question(self, window, text):
        """Answer the question and wait for the result."""
        (box,) = self.questions(window)
        (button,) = [b for b in box.buttons() if b.text() == text]
        button.click()
        self.wait_page(window, ResultPage)

    def test_names_that_are_taken_or_not_allowed(self):
        window = self.unlocked()
        before = self.cloud_snapshot()
        for place, name, error in (
            ("", "docs", "already there"),
            ("docs", "a", "already there"),
            ("docs", "..", "cannot be used"),
            ("", "x" * 5000, "cannot be used"),
            ("", ".cloudvault-tmp-abcdefgh", "temporary file"),
            ("", "\u5199" * 86, "The name is too long."),
        ):
            with self.subTest(name=name[:9]):
                dialog = self.dialog(window, place)
                dialog.findChild(QLineEdit, "nameEdit").setText(name)
                dialog.findChild(QPushButton, "createButton").click()
                self.assertIn(
                    error, dialog.findChild(QWidget, "errorBanner").text()
                )
                self.assertIsNone(window.task)
                dialog.reject()
                APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertEqual(self.cloud_snapshot(), before)

    def test_replaced_names_are_those_of_the_folder(self):
        window = self.unlocked()
        sources = [
            self.write_file(self.root / "x" / name, b"") for name in ("a", "b")
        ]
        window.show_upload(sources, "docs")
        view = window.page.sourcesView
        self.assertEqual(
            [view.topLevelItem(row).text(1) for row in (0, 1)],
            ['replaces or updates "a"', "new"],
        )

    def test_created_meanwhile_on_another_computer(self):
        window = self.unlocked()
        self.open_it().create_folder("new")
        self.make(window, "new")
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        self.assertIn("already in the vault", window.page.findChild(
            QWidget, "errorBanner").text())
        self.assertIsNone(window.entries)

    def test_failure_forgets_the_list(self):
        window = self.unlocked()
        with patch.object(
            Remote, "upload", side_effect=RemoteError("no answer")
        ):
            self.make(window, "new")
            self.wait(lambda: window.task is None)
        self.assertIsInstance(window.page, FilesPage)
        self.assertIsNone(window.entries)
        self.assertIn("read the list again", window.page.findChild(
            QWidget, "errorBanner").text())

    def test_locked_with_the_open_dialog(self):
        self.open_it().create_folder("new")
        window = self.unlocked()
        self.assertEqual(window.folders, ["new"])
        self.dialog(window)
        window.lock()
        QTest.qWait(50)
        self.assertEqual(window.findChildren(FolderDialog), [])
        self.assertIsNone(window.task)
        self.assertEqual(window.folders, [])

    def test_restore_an_empty_folder(self):
        self.open_it().create_folder("photos/2026")
        window = self.unlocked()
        window.show_restore(["photos"])
        self.assertEqual(
            self.text(window, "countLabel"), "2 empty folders"
        )
        window.page.set_destination(self.root / "out")
        self.press(window, "startButton")
        self.wait_page(window, ResultPage)
        self.assertEqual(
            self.text(window, "summaryLabel"),
            "0 files and 2 folders restored, 0 failed",
        )
        self.assertTrue((self.root / "out/photos/2026").is_dir())


class RemoveAccount(WindowTestCase):
    """Removing an account, with the real rclone and made-up settings."""

    def setUp(self):
        super().setUp()
        self.settings = self.root / "rclone.conf"
        self.settings.write_text(
            "[one]\ntype = drive\nclient_id = made-up\n\n"
            "[two]\ntype = onedrive\n"
        )

    def form(self, target="one:noxkeep"):
        """Return a window with the form for a new vault."""
        window = self.window()
        window.show_setup(False)
        self.wait(lambda: window._targets is None)
        window.page.target_box.setCurrentText(target)
        return window

    def ask(self, window):
        """Press the button and return the question."""
        self.press(window, "removeButton")
        self.wait(lambda: self.questions(window))
        return self.questions(window)[0]

    def test_remove(self):
        window = self.form()
        self.type_in(window, "passphraseEdit", "typed before")
        box = self.ask(window)
        self.assertIn("Google Drive (one)", box.text())
        self.assertIn("client ID", box.text())
        self.assertIn("[one]", self.settings.read_text())
        box.buttons()[0].click()
        self.wait(lambda: window.page.target_box.count() == 1)
        self.assertNotIn("[one]", self.settings.read_text())
        self.assertIn("[two]", self.settings.read_text())
        self.assertIn("one was removed", window.page.note_banner.text())
        self.assertEqual(window.page.passphrase_edit.text(), "typed before")
        self.assertTrue(window.page.back_button.isEnabled())

    def test_back(self):
        before = self.settings.read_text()
        window = self.form("two:noxkeep")
        box = self.ask(window)
        self.assertNotIn("client ID", box.text())
        self.assertEqual(box.defaultButton().text(), "Back")
        box.defaultButton().click()
        self.assertEqual(window.page.target_box.count(), 2)
        self.assertTrue(window.page.back_button.isEnabled())
        self.assertIsNone(window.task)
        self.assertEqual(self.settings.read_text(), before)

    def vault_at(self, target):
        """Make the usual vault say that its files are at ``target``."""
        path = self.vault_dir / "config.json"
        if target is None:
            path.write_text("damaged")
            return
        document = json.loads(path.read_text())
        document["remote"] = target
        path.write_text(json.dumps(document))

    def test_account_of_the_usual_vault(self):
        self.create()
        config = (self.vault_dir / "config.json").read_text()
        for target, stays in (
            ("one:noxkeep", True),
            ("one,scope=drive:noxkeep", True),
            (":alias,remote='one:':noxkeep", True),
            (None, True),
            ("two:noxkeep", False),
        ):
            (self.vault_dir / "config.json").write_text(config)
            self.vault_at(target)
            with self.subTest(target), patch.object(
                app_module, "usual_folder", lambda: self.vault_dir
            ):
                window = self.form()
                window.folder = self.root / "another"
                self.press(window, "removeButton")
                self.assertEqual(window.task is None, stays)
                if stays:
                    self.assertIn(
                        "Your vault on", window.page.error_banner.text()
                    )
                else:
                    self.wait(lambda: self.questions(window))

    def test_vault_made_while_the_question_is_open(self):
        self.create()
        with patch.object(
            app_module, "usual_folder", lambda: self.vault_dir
        ):
            window = self.form()
            window.folder = self.root / "another"
            box = self.ask(window)
            self.vault_at("one:noxkeep")
            box.buttons()[0].click()
        self.assertIn("needs it", window.page.error_banner.text())
        self.assertIsNone(window.task)
        self.assertIn("[one]", self.settings.read_text())

    def test_closing_does_not_hide_a_failure(self):
        for error in (RemoteError("no way"), None):
            go = threading.Event()

            def slow(_account, _control):
                go.wait(10)
                if error is not None:
                    raise error

            with self.subTest(error=error), patch.object(
                app_module, "remove_account", slow
            ):
                window = self.form()
                self.ask(window).buttons()[0].click()
                self.assertFalse(window.close())
                go.set()
                self.wait(lambda: window.task is None)
                self.assertEqual(window.isVisible(), error is not None)
                if error is not None:
                    self.assertEqual(
                        window.page.error_banner.text(), "No way"
                    )

    def test_failure(self):
        window = self.form()
        box = self.ask(window)
        with patch.object(
            app_module, "remove_account", side_effect=RemoteError("no way")
        ):
            box.buttons()[0].click()
            self.wait(lambda: window.page.error_banner.text())
        self.assertEqual(window.page.error_banner.text(), "No way")
        self.assertEqual(window.page.target_box.count(), 2)
        self.assertTrue(window.page.back_button.isEnabled())


class PretendSignIn:
    """Stands in for ``SignIn``: the test decides what happens."""

    latest = None

    def __init__(self, *args):
        PretendSignIn.latest = self
        self.args = args
        self.url = ""
        self.drives = []
        self.chosen = []
        self.end = threading.Event()
        self.error = None
        self.saving = False
        self.saved = threading.Event()

    def choose(self, drive):
        self.chosen.append(drive)

    def run(self, control):
        control.begin()
        try:
            while not self.end.wait(0.01):
                control.check()
                if self.saving:
                    control.commit()
                    self.saved.set()
            if self.error is not None:
                raise self.error
            return "onedrive2"
        finally:
            control.end()


class Connect(WindowTestCase):
    """Connecting an account; nothing here reaches rclone or a browser."""

    def setUp(self):
        super().setUp()
        self.opened = []
        self.browser_works = True

        def open_url(url):
            self.opened.append(url.toString())
            return self.browser_works

        for patcher in (
            patch.object(app_module, "SignIn", PretendSignIn),
            patch.object(app_module, "Renewal", PretendSignIn),
            patch.object(app_module.QDesktopServices, "openUrl", open_url),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def connecting(self, recover=False):
        """Return a window that waits for the sign-in, and the sign-in."""
        window = self.window()
        window.show_setup(recover)
        window.page.set_targets(["gdrive:noxkeep"])
        self.type_in(window, "passphraseEdit", "typed before")
        self.press(window, "connectButton")
        self.assertIsInstance(window.page, ConnectPage)
        self.assertIsNone(window.task)
        self.press(window, "onedriveButton")
        self.assertIsNotNone(window.task)
        self.assertEqual(PretendSignIn.latest.args, (accounts.ONEDRIVE,))
        return window, PretendSignIn.latest

    def google(self):
        """Return a window at the last step of the guide for Google."""
        window = self.window()
        window.show_setup(False)
        self.press(window, "connectButton")
        self.press(window, "googleButton")
        self.type_in(window, "clientIdEdit", " made-up-id ")
        self.type_in(window, "clientSecretEdit", "made-up-secret")
        self.press(window, "nextButton")
        return window

    def test_google(self):
        window = self.google()
        self.press(window, "signInButton")
        sign_in = PretendSignIn.latest
        self.assertEqual(
            sign_in.args, (accounts.GOOGLE, "made-up-id", "made-up-secret")
        )
        self.assertEqual(self.view(window), 1)
        sign_in.error = RemoteError("not switched on")
        sign_in.end.set()
        self.wait(lambda: window.task is None)
        # The values are still there for another attempt.
        self.assertEqual(self.view(window), 4)
        self.assertEqual(window.page.error_banner.text(), "Not switched on")
        self.press(window, "signInButton")
        second = PretendSignIn.latest
        self.assertIsNot(sign_in, second)
        self.assertEqual(second.args, sign_in.args)
        second.end.set()
        self.wait_page(window, SetupPage)

    def test_pages_of_google(self):
        window = self.google()
        self.press(window, "apiPageButton")
        self.press(window, "apiBackButton")
        self.press(window, "idPageButton")
        self.assertEqual(
            self.opened, [connect_module.API_PAGE, connect_module.ID_PAGE]
        )
        self.assertEqual(window.page.error_banner.text(), "")
        self.browser_works = False
        self.press(window, "idPageButton")
        self.assertEqual(self.view(window), 3)
        self.assertIn("could not", window.page.error_banner.text())

    def test_google_for_a_recovery(self):
        for recover in (False, True):
            window = self.window()
            window.show_setup(recover)
            self.press(window, "connectButton")
            self.press(window, "googleButton")
            self.assertEqual(
                "Use the ID that made" in self.text(window, "idStepsLabel"),
                recover,
            )

    def test_long_time_at_the_sign_in_page(self):
        window, sign_in = self.connecting()
        form = window._form
        window._lock_timer.setInterval(50)
        QTest.qWait(250)
        self.assertEqual(form.passphrase_edit.text(), "typed before")
        window._lock_after = 0.2
        self.wait(lambda: not form.passphrase_edit.text())
        window._lock_after = 600
        self.assertEqual(self.view(window), 1)
        self.assertIsNotNone(window.task)
        sign_in.end.set()
        self.assertIs(self.wait_page(window, SetupPage), form)

    def test_long_time_at_google(self):
        """The guide stays, but nothing secret stays in the form."""
        for recover in (False, True):
            with self.subTest(recover):
                window = self.window()
                window.show_setup(recover)
                form = window.page
                form.target_box.setCurrentText("gdrive:elsewhere")
                fields = [form.passphrase_edit, form.repeat_edit]
                if recover:
                    fields.append(form.code_edit)
                for field in fields:
                    field.setText("typed before")
                self.press(window, "connectButton")
                self.press(window, "googleButton")
                self.type_in(window, "clientSecretEdit", "made-up-secret")
                window._lock_after = 0.2
                window._lock_timer.setInterval(50)
                self.wait(lambda: not form.passphrase_edit.text())
                window._lock_after = 600
                self.assertEqual({field.text() for field in fields}, {""})
                self.assertEqual(self.view(window), 3)
                self.assertEqual(
                    window.page.client_secret_edit.text(), "made-up-secret"
                )
                self.press(window, "idBackButton")
                self.press(window, "backButton")
                self.assertIs(window.page, form)
                self.assertEqual(
                    form.target_box.currentText(), "gdrive:elsewhere"
                )

    def view(self, window):
        return window.page.views.currentIndex()

    def test_connect(self):
        window, sign_in = self.connecting()
        self.assertEqual(self.view(window), 1)
        sign_in.url = "http://127.0.0.1:53682/auth?state=a%2Fb"
        self.wait(lambda: self.opened)
        QTest.qWait(250)
        self.assertEqual(self.opened, [sign_in.url])
        self.press(window, "browserButton")
        self.assertEqual(self.opened, [sign_in.url] * 2)
        sign_in.url = ""
        self.wait(lambda: "Signed in" in self.text(window, "waitLabel"))
        sign_in.end.set()
        page = self.wait_page(window, SetupPage)
        self.assertEqual(page.target_box.currentText(), "onedrive2:noxkeep")
        self.assertEqual(page.passphrase_edit.text(), "typed before")
        self.assertIn("onedrive2", page.note_banner.text())
        self.assertNotIn("another folder", page.note_banner.text())
        self.assertIsNone(window.task)

    def test_long_first_sign_in(self):
        """Without an open vault there is nothing to lock."""
        window, sign_in = self.connecting()
        window._lock_timer.stop()
        window._last_use -= 3600
        sign_in.end.set()
        page = self.wait_page(window, SetupPage)
        self.assertEqual(page.target_box.currentText(), "onedrive2:noxkeep")
        self.assertFalse(window._lock_next)

    def test_connect_for_a_recovery(self):
        window, sign_in = self.connecting(recover=True)
        sign_in.end.set()
        page = self.wait_page(window, SetupPage)
        self.assertEqual(page.target_box.currentText(), "onedrive2:noxkeep")
        self.assertIn("another folder", page.note_banner.text())
        page.show_error("something")
        self.assertEqual(page.note_banner.text(), "")

    def test_back(self):
        window = self.window()
        window.show_setup(False)
        form = window.page
        self.press(window, "connectButton")
        self.press(window, "backButton")
        self.assertIs(window.page, form)

    def test_choose_a_drive(self):
        window, sign_in = self.connecting()
        sign_in.drives = [("a", "Bundles"), ("b", "OneDrive (personal)")]
        self.wait(lambda: self.view(window) == 2)
        QTest.qWait(250)
        self.press(window, "useButton")
        self.assertEqual(sign_in.chosen, ["b"])
        QTest.qWait(250)
        self.assertEqual(self.view(window), 1)
        sign_in.end.set()
        self.wait_page(window, SetupPage)

    def ended(self, account="gdrive"):
        """Return a window with an open vault whose access has ended."""
        window = self.unlocked()
        remote = window.vault.remote
        patcher = patch.object(remote, "target", "gdrive:noxkeep")
        self.real_names = remote.names
        remote.names = Mock(side_effect=AccessEndedError(account))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.can_renew = Mock(return_value=True)
        kind = patch.object(app_module, "can_renew", self.can_renew)
        kind.start()
        self.addCleanup(kind.stop)
        self.restore_access = lambda: (
            patcher.stop(), setattr(remote, "names", self.real_names)
        )
        return window

    def renew(self, window):
        """Press the button and let the sign-in succeed."""
        self.press(window, "renewButton")
        self.assertEqual(self.view(window), 1)
        sign_in = PretendSignIn.latest
        self.assertEqual(
            sign_in.args, ("gdrive:noxkeep", window.vault.owns_index)
        )
        self.restore_access()
        sign_in.end.set()

    def test_sign_in_again_for_the_list(self):
        window = self.ended()
        self.press(window, "refreshEntry")
        self.wait_page(window, ConnectPage)
        self.assertEqual(self.view(window), 5)
        self.assertIn("gdrive has ended", self.text(window, "renewLabel"))
        self.renew(window)
        page = self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        self.assertIsNotNone(window.entries)
        self.assertTrue(
            page.findChild(QWidget, "errorBanner").isHidden()
        )

    def test_sign_in_again_later(self):
        window = self.ended()
        self.press(window, "refreshEntry")
        self.wait_page(window, ConnectPage)
        self.press(window, "renewBackButton")
        page = self.wait_page(window, FilesPage)
        self.assertIn(
            "gdrive has ended", page.findChild(QWidget, "errorBanner").text()
        )

    def test_sign_in_again_during_an_upload(self):
        """The chosen files are still there afterwards."""
        window = self.ended()
        source = self.write_file(self.root / "new.txt", b"new")
        window.show_upload([source])
        form = window.page
        self.press(window, "startButton")
        self.wait_page(window, ConnectPage)
        self.renew(window)
        self.assertIs(self.wait_page(window, UploadPage), form)
        self.assertEqual(form.sources(), [source])
        # What a lock would tell now must still be true.
        self.assertEqual(window._outcome, "Upload failed")
        self.press(window, "startButton")
        page = self.wait_page(window, ResultPage)
        self.assertIn(
            "Upload finished", self.text(window, "titleLabel"), page
        )

    def test_upload_without_signing_in_again(self):
        window = self.ended()
        window.show_upload([self.write_file(self.root / "new.txt", b"new")])
        self.press(window, "startButton")
        self.wait_page(window, ConnectPage)
        self.press(window, "renewBackButton")
        self.wait_page(window, ResultPage)
        self.assertIn("Upload failed", self.text(window, "titleLabel"))

    def test_sign_in_again_during_deleting(self):
        window = self.ended()
        entry = IndexEntry("a", "0" * 32, 1, 0)
        window.delete(Listing([entry], []))
        self.wait_page(window, ConnectPage)
        self.assertEqual(self.view(window), 5)
        self.renew(window)
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        self.assertEqual(window.entries, [])

    def test_failed_renewal(self):
        window = self.ended()
        self.press(window, "refreshEntry")
        self.wait_page(window, ConnectPage)
        self.press(window, "renewButton")
        sign_in = PretendSignIn.latest
        sign_in.error = RemoteError("your vault is not in this account")
        sign_in.end.set()
        self.wait(lambda: window.task is None)
        self.assertEqual(self.view(window), 5)
        self.assertIn("not in this", window.page.error_banner.text())

    def test_no_renewal_for_another_account(self):
        """The place is a filter over the account that has ended."""
        window = self.ended("below")
        self.press(window, "refreshEntry")
        page = self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        self.assertIs(window.page, page)
        self.assertIn(
            "reconnect below:", page.findChild(QWidget, "errorBanner").text()
        )

    def test_lock_during_the_renewal(self):
        """A sign-in is no use of the window, also while it is saved."""
        for saving in (False, True):
            with self.subTest(saving=saving):
                window = self.ended()
                window.show_upload(
                    [self.write_file(self.root / "new.txt", b"new")]
                )
                self.press(window, "startButton")
                self.wait_page(window, ConnectPage)
                self.press(window, "renewButton")
                sign_in = PretendSignIn.latest
                window._look_at_use()
                self.assertFalse(window._lock_next)
                if saving:
                    sign_in.saving = True
                    self.assertTrue(sign_in.saved.wait(5))
                # The computer slept.
                window._last_use -= 9 * 3600
                self.assertTrue(window._lock_if_unused())
                if saving:
                    sign_in.end.set()
                self.wait_page(window, UnlockPage)
                self.assertIsNone(window.vault)
                self.assertIsNone(window._sign_in)
                self.assertFalse(window._lock_next)
                self.assertIn("Upload failed", window._missed)
                self.restore_access()
                self.type_in(window, "passphraseEdit", self.passphrase)
                self.press(window, "unlockButton")
                self.wait_page(window, FilesPage)
                self.wait(lambda: window.task is None)

    def test_closing_during_the_renewal_frees_the_vault(self):
        """The renewal holds the key; the hidden window must not."""
        gc.disable()
        self.addCleanup(gc.enable)
        for quitting in (False, True):
            with self.subTest(quitting=quitting):
                window = self.ended()
                folder = self.make_tree(self.root / "docs", {"a": b"a"})
                background = window._background
                background.change(Settings((folder,)))
                window.tray = Mock(usable=True)
                self.press(window, "refreshEntry")
                self.wait_page(window, ConnectPage)
                self.press(window, "renewButton")
                vaults = [
                    weakref.ref(window.vault), weakref.ref(background._vault)
                ]
                if quitting:
                    window.quit()
                else:
                    window.close()
                    self.questions(window)[0].buttons()[0].click()
                self.wait(lambda: window.task is None)
                self.wait(lambda: not window.isVisible())
                self.assertIsNone(window._sign_in)
                self.assertFalse(window._lock_next)
                PretendSignIn.latest = None
                self.restore_access()
                background.close(quickly=True)
                self.wait(lambda: not background.busy)
                QTest.qWait(100)
                gc.collect()
                self.assertEqual([one() for one in vaults if one()], [])

    def test_no_renewal_for_other_kinds_of_accounts(self):
        window = self.ended()
        self.can_renew.return_value = False
        self.press(window, "refreshEntry")
        self.wait(lambda: window.task is None)
        self.assertIsInstance(window.page, FilesPage)
        self.assertIn(
            "reconnect gdrive:",
            window.page.findChild(QWidget, "errorBanner").text(),
        )
        self.can_renew.assert_called_once_with("gdrive:noxkeep")

    def test_renewal_if_rclone_names_no_account(self):
        window = self.ended(None)
        self.press(window, "refreshEntry")
        self.wait_page(window, ConnectPage)
        self.assertIn("gdrive has ended", self.text(window, "renewLabel"))

    def restore_until_the_access_ends(self):
        """Lose the access after one of two files; return the form."""
        window = self.unlocked()
        files = [
            self.write_file(self.root / name, b"text") for name in ("a", "b")
        ]
        self.start_upload(window, *files)
        self.wait_page(window, ResultPage)
        self.press(window, "doneButton")
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        remote = window.vault.remote
        env = {
            "RCLONE_CONFIG_GDRIVE_TYPE": "alias",
            "RCLONE_CONFIG_GDRIVE_REMOTE": remote.target,
        }
        real = remote.download
        restored = []

        def download(name, *args):
            if name.startswith("objects/"):
                if restored:
                    raise AccessEndedError("gdrive")
                restored.append(name)
            return real(name, *args)

        for patcher in (
            patch.dict(os.environ, env),
            patch.object(remote, "target", "gdrive:"),
            patch.object(remote, "download", download),
            patch.object(app_module, "can_renew", Mock(return_value=True)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        window.show_restore(None)
        form = window.page
        form.set_destination(self.root / "out")
        self.press(window, "startButton")
        self.wait_page(window, ConnectPage)
        self.assertEqual(self.view(window), 5)
        self.assertIn("1 restored, 1 failed", window._outcome)
        remote.download = real
        return window, form

    def test_sign_in_again_during_a_restore(self):
        window, form = self.restore_until_the_access_ends()
        self.press(window, "renewButton")
        PretendSignIn.latest.end.set()
        self.assertIs(self.wait_page(window, RestorePage), form)
        self.assertIn("before all files", form.errorBanner.text())
        self.press(window, "startButton")
        self.wait_page(window, ResultPage)
        self.assertIn(
            "1 restored, 1 failed", self.text(window, "summaryLabel")
        )
        self.assertEqual((self.root / "out/a").read_bytes(), b"text")
        self.assertEqual((self.root / "out/b").read_bytes(), b"text")

    def test_restore_without_signing_in_again(self):
        window, _form = self.restore_until_the_access_ends()
        self.press(window, "renewBackButton")
        self.wait_page(window, ResultPage)
        self.assertIn(
            "1 restored, 1 failed", self.text(window, "summaryLabel")
        )

    def test_sign_in_ends_before_the_timer_looks(self):
        """The computer slept, and the connection was lost."""
        window = self.ended()
        self.press(window, "refreshEntry")
        self.wait_page(window, ConnectPage)
        self.press(window, "renewButton")
        window._lock_timer.stop()
        window._last_use -= 9 * 3600
        sign_in = PretendSignIn.latest
        sign_in.error = RemoteError("no connection")
        sign_in.end.set()
        self.wait_page(window, UnlockPage)
        self.assertIsNone(window.vault)

    def test_open_vault_locks_on_this_page(self):
        window = self.ended()
        window.show_upload([self.write_file(self.root / "new.txt", b"new")])
        self.press(window, "startButton")
        self.wait_page(window, ConnectPage)
        window._lock_after = 0.2
        window._lock_timer.setInterval(50)
        self.wait_page(window, UnlockPage)
        self.assertIsNone(window.vault)
        self.assertIn("Upload failed", window._missed)

    def test_cancel_and_try_again(self):
        window, first = self.connecting()
        self.press(window, "cancelButton")
        self.wait(lambda: window.task is None)
        self.assertEqual(self.view(window), 0)
        self.assertEqual(window.page.error_banner.text(), "")
        self.press(window, "onedriveButton")
        second = PretendSignIn.latest
        self.assertIsNot(first, second)
        second.drives = [("a", "A"), ("b", "B")]
        self.wait(lambda: self.view(window) == 2)
        window.page.drive_list.setCurrentRow(1)
        self.press(window, "useButton")
        self.assertEqual((first.chosen, second.chosen), ([], ["b"]))
        second.end.set()
        self.wait_page(window, SetupPage)

    def test_failure(self):
        window, sign_in = self.connecting()
        sign_in.error = RemoteError("the sign-in was <b>refused</b>\u202e")
        sign_in.end.set()
        self.wait(lambda: window.task is None)
        self.assertEqual(self.view(window), 0)
        text = window.page.error_banner.text()
        self.assertTrue(text.startswith("The sign-in was <b>refused</b>"))
        self.assertNotIn("\u202e", text)

    def test_no_browser(self):
        self.browser_works = False
        window, sign_in = self.connecting()
        sign_in.url = "http://127.0.0.1:53682/auth?state=abc"
        self.wait(lambda: self.opened)
        edit = window.page.address_edit
        self.assertEqual(edit.text(), sign_in.url)
        self.assertFalse(edit.isHidden())
        self.assertIn("could not", self.text(window, "waitLabel"))
        self.browser_works = True
        self.press(window, "browserButton")
        self.assertIn("opens now", self.text(window, "waitLabel"))

    def test_too_late_to_cancel(self):
        window, sign_in = self.connecting()
        sign_in.saving = True
        self.assertTrue(sign_in.saved.wait(10))
        self.press(window, "cancelButton")
        self.assertIn("too late", self.text(window, "waitLabel"))
        sign_in.end.set()
        self.wait_page(window, SetupPage)

    def test_close_asks_and_cancels(self):
        window, _sign_in = self.connecting()
        window.close()
        self.assertTrue(window.isVisible())
        box = window.findChild(QMessageBox)
        self.assertIn("still working", box.text())
        box.buttons()[0].click()
        self.wait(lambda: not window.isVisible())
        self.assertIsNone(window.task)

    def test_signal_ends_it(self):
        window, _sign_in = self.connecting()
        window.quit()
        self.wait(lambda: not window.isVisible(), 2)

    def test_does_not_lock_during_the_sign_in(self):
        window, sign_in = self.connecting()
        window._lock_after = 0.2
        window._lock_timer.setInterval(50)
        QTest.qWait(600)
        self.assertIsInstance(window.page, ConnectPage)
        sign_in.end.set()
        self.wait_page(window, SetupPage)
        # The form holds a passphrase, so it goes away when nobody is there.
        self.wait_page(window, StartPage)


class LockAndClose(WindowTestCase):
    """The key must be forgotten, and work must end in good order."""

    def test_lock_forgets_everything(self):
        window = self.unlocked()
        window.show_upload([self.write_file(self.root / "n", b"n")])
        window.lock()
        self.assertIsInstance(window.page, UnlockPage)
        self.assertIsNone(window.vault)
        self.assertIsNone(window.entries)
        APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertEqual(window.findChildren(FilesPage), [])
        self.assertEqual(window.findChildren(UploadPage), [])

    def test_lock_when_unused(self):
        window = self.unlocked(lock_after=1.0)
        for _ in range(8):
            QTest.qWait(200)
            QTest.mouseMove(window.windowHandle(), QPoint(5, 5))
            QTest.keyClick(window.windowHandle(), Qt.Key.Key_Shift)
        self.assertIsNotNone(window.vault)
        self.wait(lambda: window.vault is None, 4)
        self.assertIsInstance(window.page, UnlockPage)

    def test_default_time(self):
        self.assertEqual(app_module.LOCK_AFTER_SECONDS, 600)
        self.assertEqual(self.window()._lock_after, 600)

    def test_typed_passphrase_is_dropped(self):
        self.create()
        window = self.window(lock_after=0.3)
        self.type_in(window, "passphraseEdit", "typed")
        page = window.page
        self.wait(lambda: window.page is not page, 4)
        self.assertEqual(window.page.passphrase_edit.text(), "")

    def test_no_lock_during_an_upload(self):
        window = self.unlocked(lock_after=1.0)
        self.slow("2M")
        big = self.write_file(self.root / "big", os.urandom(4_000_000))
        started = time.monotonic()
        self.start_upload(window, big)
        page = window.page
        while window.task is not None:
            self.assertIs(window.page, page)
            self.assertIsNotNone(window.vault)
            QTest.qWait(10)
        self.assertGreater(time.monotonic() - started, 1.2)
        self.assertIsInstance(window.page, ResultPage)
        # The time begins again when the upload ends.
        QTest.qWait(500)
        self.assertIsNotNone(window.vault)
        self.wait(lambda: window.vault is None, 4)

    def test_no_lock_while_unlocking(self):
        self.create()
        real = app_module.open_vault

        def slow_open(*args):
            time.sleep(1.2)
            return real(*args)

        with patch.object(app_module, "open_vault", slow_open):
            window = self.window(lock_after=0.3)
            self.type_in(window, "passphraseEdit", self.passphrase)
            page = window.page
            self.press(window, "unlockButton")
            for _ in range(8):
                QTest.qWait(100)
                self.assertIsNotNone(window.task)
                self.assertIs(window.page, page)
            window._lock_after = 600
            self.wait_page(window, FilesPage)

    def test_python_waits_for_the_work(self):
        """A daemon thread would leave readable temporary files."""
        window = self.unlocked()
        self.slow()
        big = self.write_file(self.root / "big", os.urandom(4_000_000))
        self.start_upload(window, big)
        threads = [
            thread
            for thread in threading.enumerate()
            if thread.name == "noxkeep-work"
        ]
        self.assertEqual([thread.daemon for thread in threads], [False])

    def test_close_during_an_upload(self):
        window = self.unlocked()
        before = self.cloud_snapshot()
        self.slow()
        big = self.write_file(self.root / "big", os.urandom(8_000_000))
        self.start_upload(window, big)
        self.wait(
            lambda: window.task.latest is not None
            and window.task.latest.step == "sending"
        )
        self.assertFalse(window.close())
        self.questions(window)[0].defaultButton().click()
        QTest.qWait(50)
        self.assertIsNotNone(window.task)
        window.close()
        window.close()
        self.assertEqual(len(self.questions(window)), 1)
        self.questions(window)[0].buttons()[0].click()
        self.wait(lambda: not window.isVisible())
        self.assertIsNone(window.task)
        self.assertIsNone(window.vault)
        self.assertEqual(self.cloud_snapshot(), before)

    def test_question_goes_away_when_the_work_ends(self):
        window = self.unlocked()
        self.slow("2M")
        big = self.write_file(self.root / "big", os.urandom(3_000_000))
        self.start_upload(window, big)
        window.close()
        self.assertEqual(len(self.questions(window)), 1)
        self.wait_page(window, ResultPage)
        self.assertEqual(self.questions(window), [])
        self.assertTrue(window.isVisible())
        self.assertTrue(window.close())

    def test_new_vault_shows_its_code_before_closing(self):
        """Closing too late to cancel must not lose the code."""
        window = self.window()
        window.show_setup(False)
        self.fill_setup(window)
        real = app_module.open_vault

        def slow_open(*args):
            time.sleep(0.5)
            return real(*args)

        with patch.object(app_module, "open_vault", slow_open):
            self.press(window, "okButton")
            self.wait(lambda: (self.vault_dir / MARKER).exists())
            window.close()
            self.questions(window)[0].buttons()[0].click()
            self.wait_page(window, CodePage)
        self.assertTrue(window.isVisible())

    def test_result_is_told_after_a_lock(self):
        """Nobody may miss that a backup is not complete."""
        window = self.unlocked(lock_after=0.6)
        source = self.write_file(self.root / "in" / "good", b"x").parent
        self.write_file(source / "bad", b"x").chmod(0)
        self.start_upload(window, source)
        self.wait_page(window, ResultPage)
        self.wait_page(window, UnlockPage)
        window._lock_after = 600
        text = window.page.note_banner.text()
        self.assertIn("not everything worked", text)
        self.assertIn("1 failed", text)
        self.assertNotIn("bad", text)
        self.type_in(window, "passphraseEdit", self.passphrase)
        self.press(window, "unlockButton")
        self.wait_page(window, FilesPage)
        window.lock()
        self.assertEqual(window.page.note_banner.text(), "")

    def test_upload_that_did_not_start_is_told_after_a_lock(self):
        window = self.unlocked()
        self.start_upload(window, self.root / "missing")
        self.wait(lambda: window.task is None)
        self.assertIsInstance(window.page, UploadPage)
        window.lock()
        self.assertEqual(
            window.page.note_banner.text(), "Upload did not start"
        )
        # Not after the user has left the form.
        window = self.unlocked()
        self.start_upload(window, self.root / "missing")
        self.wait(lambda: window.task is None)
        self.press(window, "backButton")
        window.show_upload([])
        window.lock()
        self.assertEqual(window.page.note_banner.text(), "")

    def test_code_is_not_locked_away(self):
        """Without the marker, the code would never be shown again."""
        window = self.window(lock_after=0.4)
        window.show_setup(False)
        self.fill_setup(window)
        with patch.object(app_module, "_set_marker", lambda _folder: None):
            self.press(window, "okButton")
            page = self.wait_page(window, CodePage)
            QTest.qWait(1000)
            self.assertIs(window.page, page)
        self.wait_page(window, UnlockPage)
        self.assertTrue((self.vault_dir / MARKER).exists())

    def test_use_of_a_dialog_counts(self):
        window = self.unlocked(lock_after=1.0)
        dialog = QMessageBox(window)
        dialog.open()
        for _ in range(10):
            QTest.qWait(200)
            QTest.keyClick(dialog.windowHandle(), Qt.Key.Key_Shift)
        self.assertIsNotNone(window.vault)
        self.wait(lambda: window.vault is None, 4)

    def test_lock_after_sleep(self):
        """The first movement after waking must not keep it open."""
        for place, page in enumerate((FilesPage, UnlockPage)):
            with self.subTest(page=page):
                window = self.unlocked()
                if page is UnlockPage:
                    window.lock()
                    self.type_in(window, "passphraseEdit", "typed")
                later = app_module._now() + 8 * 3600
                with patch.object(app_module, "_now", lambda: later):
                    QTest.mouseMove(
                        window.windowHandle(), QPoint(9 + place, 9)
                    )
                    self.assertIsNone(window.vault)
                    self.assertIsInstance(window.page, UnlockPage)
                    self.assertEqual(window.page.passphrase_edit.text(), "")
                    # Typing works at once.
                    window.page.passphrase_edit.setFocus()
                    QTest.keyClick(window.windowHandle(), Qt.Key.Key_A)
                    self.assertEqual(
                        window.page.passphrase_edit.text(), "a"
                    )

    def test_tasks_keep_nothing(self):
        """Python may keep a finished task for a long time."""
        tasks = []
        real = Task.start

        def start(task):
            tasks.append(task)
            real(task)

        with patch.object(Task, "start", start):
            window = self.unlocked()
            window.unlock("wrong")
            self.wait(lambda: window.task is None)
        self.assertEqual(len(tasks), 3)
        for task in tasks:
            self.assertIsNone(task.result)
            self.assertIsNone(task.error)

    def test_planted_marker(self):
        """Only a real file counts, and a link is not followed."""
        self.create()
        marker = self.vault_dir / MARKER
        marker.mkdir()
        self.unlocked()
        marker.rmdir()
        marker.symlink_to(self.root / "target")
        self.unlocked()
        app_module._set_marker(self.vault_dir)
        self.assertFalse((self.root / "target").exists())

    def test_lock_frees_the_vault(self):
        # Python must not clean up by chance.
        gc.disable()
        self.addCleanup(gc.enable)
        window = self.unlocked()
        window.show_restore(None)
        self.start_upload(window, self.write_file(self.root / "f", b"x"))
        self.wait_page(window, ResultPage)
        window.refresh()
        self.wait(lambda: window.task is None)
        window.restore(None, self.root / "out", False)
        self.wait_page(window, ResultPage)
        vault = weakref.ref(window.vault)
        window.lock()
        QTest.qWait(100)
        self.assertIsNone(vault())

    def close_too_late(self, change):
        """Choose "Cancel and close" while the upload ends."""
        window = self.unlocked()
        source = self.write_file(self.root / "in" / "good", b"x").parent
        change(source)
        real = window.vault.upload

        def slow_end(*args, **kwargs):
            report = real(*args, **kwargs)
            time.sleep(0.8)
            return report

        with patch.object(window.vault, "upload", slow_end):
            self.start_upload(window, source)
            task = window.task
            self.wait(lambda: task.control._state == "ended")
            window.close()
            self.questions(window)[0].buttons()[0].click()
            self.wait(lambda: window.task is None)
        return window

    def test_close_too_late_after_success(self):
        window = self.close_too_late(lambda _source: None)
        self.assertFalse(window.isVisible())

    def test_close_too_late_shows_what_failed(self):
        window = self.close_too_late(
            lambda source: self.write_file(source / "bad", b"").chmod(0)
        )
        self.assertTrue(window.isVisible())
        self.assertIsInstance(window.page, ResultPage)
        self.assertIn("1 failed", self.text(window, "summaryLabel"))
        self.assertTrue(window.close())

    def test_errors_keep_no_frames(self):
        """Frames would keep the passphrase and the key alive."""
        window = self.window()
        done = []

        def work(_control):
            try:
                raise ValueError("first")
            except ValueError as exc:
                raise RuntimeError("second") from exc

        task = Task(work, done.append, window)
        task.start()
        self.wait(lambda: done)
        self.assertIsNone(task.error.__traceback__)
        self.assertIsNone(task.error.__cause__.__traceback__)

    def test_program_errors_show_no_names(self):
        hooks = (sys.excepthook, sys.unraisablehook)
        stream = io.StringIO()
        try:
            app_module._install_hooks()
            try:
                raise ValueError("/home/someone/secret-name")
            except ValueError as exc:
                with redirect_stderr(stream):
                    sys.excepthook(type(exc), exc, exc.__traceback__)
        finally:
            sys.excepthook, sys.unraisablehook = hooks
        self.assertIn("ValueError at test_gui_app.py", stream.getvalue())
        self.assertNotIn("secret", stream.getvalue())


DRIVER = """
import sys
from pathlib import Path
from PySide6.QtCore import QTimer
import noxkeep.gui.app as app
real = app.MainWindow.__init__
def init(self, *args):
    real(self, *args)
    timer = QTimer(self)
    def step():
        if self.vault is None and self.task is None:
            self.unlock(sys.argv[2])
        elif self.entries and self.task is None:
            timer.stop()
            self.restore(None, Path(sys.argv[3]), False)
            print("restoring", flush=True)
    timer.timeout.connect(step)
    timer.start(20)
app.MainWindow.__init__ = init
sys.exit(app.main(["--vault", sys.argv[1]]))
"""


class Signals(WindowTestCase):
    """The whole program, ended from outside."""

    def test_signal_during_a_restore(self):
        """No readable temporary file may stay behind."""
        self.create()
        vault = self.open_it()
        vault.upload(self.write_file(self.root / "big", bytes(60_000_000)))
        for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            out = self.root / f"out{number}"
            with self.subTest(number=number):
                proc = subprocess.Popen(
                    [
                        sys.executable, "-B", "-c", DRIVER,
                        str(self.vault_dir), self.passphrase, str(out),
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=Path(__file__).parents[1],
                    env={**os.environ, "RCLONE_BWLIMIT": "20M"},
                )
                self.addCleanup(proc.stdout.close)
                self.addCleanup(proc.stderr.close)
                self.addCleanup(proc.wait)
                self.addCleanup(proc.kill)
                self.assertEqual(proc.stdout.readline(), b"restoring\n")
                time.sleep(0.8)
                self.assertIsNone(proc.poll())
                proc.send_signal(number)
                self.assertEqual(proc.wait(timeout=10), 0)
                self.assertEqual(proc.stderr.read(), b"")
                left = [p for p in out.rglob("*") if p.is_file()]
                self.assertEqual(left, [])
                self.assertEqual(
                    os.listdir(self.vault_dir / "work"), []
                )

    def test_signal_while_old_files_are_deleted(self):
        """The new version is safe, so the program ends soon."""
        window = self.unlocked()
        source = self.root / "many"
        for number in range(30):
            self.write_file(source / str(number), b"old")
        window.vault.upload(source)
        window.refresh()
        self.wait(lambda: window.entries and window.task is None)
        for number in range(30):
            self.write_file(source / str(number), b"newer")
        real = Remote.delete

        def slow_delete(remote, name):
            time.sleep(0.3)
            real(remote, name)

        with patch.object(Remote, "delete", slow_delete):
            self.start_upload(window, source)
            task = window.task
            self.wait(lambda: task.control.deleting, 40)
            start = time.monotonic()
            window.quit()
            self.wait(lambda: not window.isVisible())
            self.assertLess(time.monotonic() - start, 2)
        report = self.open_it().restore(self.root / "out")
        self.assertEqual(len(report.done), 30)
        self.assertEqual(
            (self.root / "out" / "many" / "7").read_bytes(), b"newer"
        )

    def test_second_signal_ends_the_clean_up(self):
        window = self.unlocked()
        source = self.root / "many"
        for number in range(30):
            self.write_file(source / str(number), b"x")
        real = Remote.delete

        def slow_delete(remote, name):
            time.sleep(0.3)
            real(remote, name)

        with patch.object(Remote, "delete", slow_delete):
            self.start_upload(window, source)
            task = window.task
            self.wait(
                lambda: task.latest is not None
                and task.latest.files_done >= 20,
                40,
            )
            window.quit()
            self.wait(lambda: task.control.deleting)
            start = time.monotonic()
            window.quit()
            self.wait(lambda: not window.isVisible())
            self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(self.open_it().list_files(), [])

    def test_signal_while_a_failed_vault_is_removed(self):
        """The first index must go, or the place cannot be used again."""
        window = self.window()
        window.show_setup(False)
        self.fill_setup(window)
        started = self.root / "started"
        slow = self.write_file(
            self.root / "bin" / "rclone",
            (
                '#!/bin/sh\n'
                'case " $* " in *" deletefile "*)\n'
                f'  : > "{started}"; sleep 1;;\n'
                'esac\n'
                f'exec "{shutil.which("rclone")}" "$@"\n'
            ).encode(),
        )
        slow.chmod(0o755)
        path = f"{slow.parent}:{os.environ['PATH']}"
        with (
            patch.dict(os.environ, {"PATH": path}),
            patch.object(
                vault_module,
                "_verify_uploaded",
                side_effect=RemoteError("gone"),
            ),
        ):
            self.press(window, "okButton")
            self.wait(started.exists)
            window.quit()
            self.wait(lambda: not window.isVisible())
        self.assertFalse(self.vault_dir.exists())
        left = [p for p in self.cloud_dir.rglob("*") if p.is_file()]
        self.assertEqual(left, [])

    def test_quit_before_the_program_runs(self):
        window = self.window()
        window.quit()
        self.assertTrue(window.isVisible())
        self.wait(lambda: not window.isVisible(), 2)

    def test_signal_while_nothing_happens(self):
        proc = subprocess.Popen(
            [
                sys.executable, "-B", "-m", "noxkeep.gui",
                "--vault", str(self.vault_dir),
            ],
            cwd=Path(__file__).parents[1],
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        time.sleep(1.5)
        self.assertIsNone(proc.poll())
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=2), 0)


if __name__ == "__main__":
    unittest.main()
