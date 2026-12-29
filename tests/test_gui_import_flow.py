"""Tests for the import in the main window, from the menu to the vault.

The cloud account is an rclone remote that leads to a temporary folder.
"""

import configparser
import contextlib
import gc
import os
import threading
import unittest
import weakref
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QEvent, QEventLoop, Qt, QTimer
    from PySide6.QtGui import QAction
    from PySide6.QtWidgets import QListWidget, QWidget
except ImportError as exc:
    raise unittest.SkipTest("PySide6 is missing") from exc

import noxkeep.gui.app as app_module
import noxkeep.importing as importing_module
import noxkeep.vault as vault_module
from noxkeep.accounts import ReadAccess
from noxkeep.errors import (
    AccessEndedError,
    ReadingEndedError,
    RemoteError,
    SignInNeededError,
)
from noxkeep.gui.connect import ConnectPage
from noxkeep.gui.files import FilesPage
from noxkeep.gui.importing import ImportPage, OfferPage
from noxkeep.gui.start import CodePage, UnlockPage
from noxkeep.gui.text import import_summary
from noxkeep.gui.transfer import ProgressPage, ResultPage
from noxkeep.remote import Remote
from noxkeep.source import CloudSource
from noxkeep.vault import Report, create_vault

from tests.fake_google import CLIENT_ID, CLIENT_SECRET, READONLY, FakeGoogle
from tests.fake_microsoft import REFRESH, TOKEN, play_browser
from tests.test_gui_app import APP, PretendSignIn, WindowTestCase
from tests.test_vault import FAST_PARAMS

GO_ON = "What was imported is in your vault. Import again to go on."


class Blocked:
    """Stands in for a method that waits until the test goes on."""

    def __init__(self, test):
        self.reached = threading.Event()
        self.go_on = threading.Event()
        test.addCleanup(self.go_on.set)

    def wait(self, check):
        """Wait like rclone does; ``check`` raises after a cancel."""
        self.reached.set()
        while not self.go_on.wait(0.02):
            check()


class ImportScreens(WindowTestCase):
    """A vault in an account with files, and the way through an import."""

    def setUp(self):
        super().setUp()
        (self.root / "rclone.conf").write_text(
            f"[mine]\ntype = alias\nremote = {self.cloud_dir}\n"
        )
        (self.root / "run").mkdir(mode=0o700)
        self.make_tree(
            self.cloud_dir,
            {"docs/a.txt": b"alpha", "docs/s/b.txt": b"beta", "top": b"top"},
        )
        (self.cloud_dir / "empty").mkdir()

    def tearDown(self):
        # The originals are only read, and rclone left nothing behind.
        self.assertEqual(
            (self.cloud_dir / "docs/a.txt").read_bytes(), b"alpha"
        )
        self.assertEqual(list((self.root / "run").glob("noxkeep-*")), [])
        super().tearDown()

    def opened(self):
        """Return a window with an open vault in the cloud account."""
        if not self.vault_dir.exists():
            self.create(cloud="mine:noxkeep")
        return self.unlocked()

    def choosing(self, window=None):
        """Return a window that shows what is in the cloud."""
        window = window or self.opened()
        self.press(window, "importEntry")
        self.assertIsInstance(window.page, ProgressPage)
        self.wait_page(window, ImportPage)
        return window

    def result(self, window):
        """Wait for the result; return title, text and problem."""
        page = self.wait_page(window, ResultPage)
        return (
            self.text(window, "titleLabel"),
            self.text(window, "summaryLabel"),
            page.problemBanner.text(),
        )

    def finish(self, window):
        """Leave the result; return the paths in the vault."""
        self.press(window, "doneButton")
        self.wait(lambda: window.task is None)
        self.assertIsInstance(window.page, FilesPage)
        return [entry.path for entry in window.entries]

    def replace(self, target, name, new):
        """Replace a method until the test ends; return the patcher."""
        patcher = patch.object(target, name, new)
        patcher.start()
        self.addCleanup(patcher.stop)
        return patcher

    def refuse(self, errors):
        """Let files fail: ``errors`` has the error of each path."""
        real = CloudSource.fetch

        def fetch(source, file, *args):
            if file.path in errors:
                raise errors[file.path]
            real(source, file, *args)

        self.replace(CloudSource, "fetch", fetch)

    def blocked_fetch(self, name):
        """Let the file ``name`` wait like a slow transfer."""
        real = CloudSource.fetch
        blocked = Blocked(self)

        def fetch(source, file, *args):
            if file.path == name:
                blocked.wait(source._rclone._control.check)
            real(source, file, *args)

        self.replace(CloudSource, "fetch", fetch)
        return blocked

    def save_each_file(self):
        """End each part of the import after one file."""
        self.replace(vault_module, "_FILES_AT_ONCE", 1)
        self.replace(vault_module, "_PART_SECONDS", 0)



class ImportFlow(ImportScreens):
    """Importing through the screens."""

    # -- the whole way ----------------------------------------------------

    def test_from_the_menu_to_the_files(self):
        window = self.choosing()
        self.assertIn("3 files", self.text(window, "amountLabel"))
        self.press(window, "startButton")
        self.assertEqual(self.result(window), (
            "Import finished",
            "3 files and 1 empty folder imported, 0 already there, "
            "0 not imported",
            "",
        ))
        self.assertEqual(
            self.finish(window), ["docs/a.txt", "docs/s/b.txt", "top"]
        )
        self.assertEqual(window.folders, ["empty"])
        window.vault.restore(self.root / "out")
        self.assertEqual(
            (self.root / "out/docs/s/b.txt").read_bytes(), b"beta"
        )

        self.choosing(window)
        self.press(window, "startButton")
        self.assertEqual(
            self.result(window)[1],
            "0 imported, 4 already there, 0 not imported",
        )

    def test_unticked_files_stay_out(self):
        window = self.choosing()
        model = window.page.cloudView.model()
        for row in range(model.rowCount()):
            index = model.index(row, 0)
            if index.data() in ("docs", "empty"):
                model.setData(
                    index, Qt.CheckState.Unchecked,
                    Qt.ItemDataRole.CheckStateRole,
                )
        self.press(window, "startButton")
        self.assertIn("1 imported", self.result(window)[1])
        self.assertEqual(self.finish(window), ["top"])
        self.assertEqual(window.folders, [])

    def test_back(self):
        window = self.choosing()
        self.press(window, "backButton")
        self.assertIsInstance(window.page, FilesPage)
        self.assertIsNone(window.task)

    def test_file_that_is_different(self):
        window = self.opened()
        self.start_upload(window, self.write_source("top", b"other"))
        self.result(window)
        self.finish(window)
        self.choosing(window)
        self.press(window, "startButton")
        title, text, _problem = self.result(window)
        self.assertEqual(title, "Import finished, but not everything worked")
        self.assertIn("1 not imported", text)
        details = window.page.findChild(QListWidget, "detailsList")
        self.assertEqual(details.count(), 1)
        self.assertIn("Failed: top: the vault already", details.item(0).text())

    def test_no_entry_for_a_local_vault(self):
        local = self.root / "local"
        local.mkdir()
        self.create(cloud=local)
        window = self.unlocked()
        entry = window.page.findChild(QAction, "importEntry")
        self.assertFalse(entry.isVisible())
        self.vault_dir = self.root / "second"
        window = self.opened()
        entry = window.page.findChild(QAction, "importEntry")
        self.assertTrue(entry.isVisible())

    # -- cancel and errors ------------------------------------------------

    def test_cancel_while_listing(self):
        window = self.opened()
        blocked = Blocked(self)
        self.replace(
            CloudSource, "listing",
            lambda source: blocked.wait(source._rclone._control.check),
        )
        self.press(window, "importEntry")
        self.wait(blocked.reached.is_set)
        self.wait(lambda: "Reading" in self.text(window, "stepLabel"))
        self.press(window, "cancelButton")
        self.wait_page(window, FilesPage)
        self.assertEqual(self.text(window, "errorBannerText"), "")
        self.assertIsNotNone(window.entries)

    def test_cancel_at_the_end_of_the_listing(self):
        window = self.opened()
        real = CloudSource.listing

        def listing(source):
            found = real(source)
            self.assertTrue(window.task.control.cancel())
            return found

        self.replace(CloudSource, "listing", listing)
        self.press(window, "importEntry")
        self.wait(lambda: window.task is None)
        self.assertIsInstance(window.page, FilesPage)

    def test_error_while_listing(self):
        window = self.opened()
        with patch.object(
            CloudSource, "listing", side_effect=RemoteError("no <b>answer")
        ):
            self.press(window, "importEntry")
            self.wait(lambda: window.task is None)
        self.assertIsInstance(window.page, FilesPage)
        self.assertEqual(
            self.text(window, "errorBannerText"), "No <b>answer"
        )
        self.choosing(window)
        self.press(window, "backButton")
        self.assertEqual(self.text(window, "errorBannerText"), "")

    def test_cancel_keeps_what_was_saved(self):
        self.save_each_file()
        blocked = self.blocked_fetch("docs/s/b.txt")
        window = self.choosing()
        self.press(window, "startButton")
        self.wait(blocked.reached.is_set)
        self.wait(
            lambda: self.text(window, "stepLabel") == "Downloading"
        )
        self.press(window, "cancelButton")
        self.assertEqual(self.result(window), (
            "Import cancelled",
            "1 file and 1 empty folder imported, 0 already there, "
            f"2 not imported\n{GO_ON}",
            "",
        ))
        self.assertEqual(self.finish(window), ["docs/a.txt"])
        self.assert_work_empty()

    def test_cancel_before_anything_was_saved(self):
        blocked = self.blocked_fetch("docs/a.txt")
        window = self.choosing()
        self.press(window, "startButton")
        self.wait(blocked.reached.is_set)
        self.press(window, "cancelButton")
        self.assertEqual(self.result(window), (
            "Import cancelled",
            "0 imported, 0 already there, 4 not imported",
            "",
        ))
        self.assertEqual(self.finish(window), [])

    def test_cancel_while_rclone_starts(self):
        blocked = Blocked(self)
        window = self.choosing()
        self.replace(
            CloudSource, "_check_account",
            lambda _source, rclone: blocked.wait(rclone._control.check),
        )
        self.press(window, "startButton")
        self.wait(blocked.reached.is_set)
        self.press(window, "cancelButton")
        self.assertEqual(self.result(window)[0], "Import cancelled")

    def test_cancel_while_a_part_is_finished(self):
        self.save_each_file()
        blocked = Blocked(self)
        real = Remote.upload

        def upload(remote, local, name, **options):
            if name.startswith("index/"):
                blocked.wait(lambda: None)
            real(remote, local, name, **options)

        window = self.choosing()
        self.replace(Remote, "upload", upload)
        self.press(window, "startButton")
        self.wait(blocked.reached.is_set)
        self.wait(lambda: self.text(window, "stepLabel") == "Finishing")
        self.press(window, "cancelButton")
        self.assertIn("Cancelling", self.text(window, "stepLabel"))
        blocked.go_on.set()
        title, text, _problem = self.result(window)
        self.assertEqual(title, "Import cancelled")
        self.assertIn(GO_ON, text)
        self.assertEqual(self.finish(window), ["docs/a.txt"])

    def test_error_after_a_part(self):
        self.save_each_file()
        window = self.choosing()
        real = importing_module.Vault.import_part
        calls = []

        def import_part(vault, *args, **kwargs):
            calls.append(None)
            if len(calls) == 2:
                raise RemoteError("the cloud is gone")
            return real(vault, *args, **kwargs)

        self.replace(importing_module.Vault, "import_part", import_part)
        self.press(window, "startButton")
        title, text, problem = self.result(window)
        self.assertEqual(title, "Import stopped")
        self.assertIn("2 not imported", text)
        self.assertIn(GO_ON, text)
        self.assertEqual(problem, "The cloud is gone")

    def test_stopped(self):
        names = [f"many/{number:02}" for number in range(12)]
        self.make_tree(self.cloud_dir, dict.fromkeys(names, b"x"))
        window = self.choosing()
        self.replace(vault_module, "_FILES_AT_ONCE", 1)
        real = Remote.upload
        taken = []

        def upload(remote, local, name, **options):
            if name.startswith("objects/"):
                if len(taken) == 2:
                    raise RemoteError("refused")
                taken.append(name)
            real(remote, local, name, **options)

        self.replace(Remote, "upload", upload)
        self.press(window, "startButton")
        title, text, problem = self.result(window)
        self.assertEqual(title, "Import stopped")
        self.assertIn("13 not imported", text)
        self.assertEqual(
            problem, "Too many files in a row did not work."
        )
        details = window.page.findChild(QListWidget, "detailsList")
        self.assertEqual(details.count(), 10)
        self.assertEqual(
            self.finish(window), ["docs/a.txt", "docs/s/b.txt"]
        )

    # -- signing in again -------------------------------------------------

    def pretend_sign_in(self):
        """Sign in without rclone and a browser."""
        self.replace(app_module, "Renewal", PretendSignIn)
        self.replace(app_module, "can_renew", Mock(return_value=True))

    def test_sign_in_again_while_listing(self):
        self.pretend_sign_in()
        window = self.opened()
        ended = self.replace(
            CloudSource, "listing", Mock(side_effect=AccessEndedError("mine"))
        )
        self.press(window, "importEntry")
        self.wait_page(window, ConnectPage)
        ended.stop()
        self.press(window, "renewButton")
        PretendSignIn.latest.end.set()
        self.wait_page(window, ImportPage)
        self.press(window, "backButton")
        self.assertEqual(self.text(window, "errorBannerText"), "")

    def import_until_the_access_ends(self):
        """Lose the access after one saved file; return the form."""
        self.pretend_sign_in()
        self.save_each_file()
        self.errors = {"docs/s/b.txt": AccessEndedError("mine")}
        self.refuse(self.errors)
        window = self.choosing()
        form = window.page
        self.press(window, "startButton")
        self.wait_page(window, ConnectPage)
        self.assertIn("Import stopped", window._outcome)
        self.assertNotIn("b.txt", window._outcome)
        return window, form

    def test_sign_in_again_while_importing(self):
        window, form = self.import_until_the_access_ends()
        self.errors.clear()
        self.press(window, "renewButton")
        PretendSignIn.latest.end.set()
        self.assertIs(self.wait_page(window, ImportPage), form)
        self.assertIn("Press Import", form.errorBanner.text())
        self.press(window, "startButton")
        self.assertEqual(self.result(window)[:2], (
            "Import finished", "2 imported, 2 already there, 0 not imported"
        ))
        self.assertEqual(len(self.finish(window)), 3)

    def test_back_after_signing_in_again_reads_the_files(self):
        window, _form = self.import_until_the_access_ends()
        self.press(window, "renewButton")
        PretendSignIn.latest.end.set()
        self.wait_page(window, ImportPage)
        self.press(window, "backButton")
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        self.assertEqual(
            [entry.path for entry in window.entries], ["docs/a.txt"]
        )

    def test_without_signing_in_again(self):
        window, _form = self.import_until_the_access_ends()
        self.press(window, "renewBackButton")
        title, text, problem = self.result(window)
        self.assertEqual(title, "Import stopped")
        self.assertIn(GO_ON, text)
        self.assertIn("mine has ended", problem)

    # -- the offer --------------------------------------------------------

    def new_vault(self):
        """Make a vault through the screens, up to its recovery code."""
        window = self.window()
        window.show_setup(False)
        self.fill_setup(window)
        window.page.target_box.setCurrentText("mine:noxkeep")
        self.press(window, "okButton")
        self.wait_page(window, CodePage)
        return window

    def test_offer_after_a_new_vault(self):
        window = self.new_vault()
        code = self.confirm_code(window)
        self.wait_page(window, OfferPage)
        self.press(window, "importButton")
        self.wait_page(window, ImportPage)
        self.press(window, "backButton")
        self.assertIsInstance(window.page, FilesPage)
        # Never again: not after reading again, unlocking or recovering.
        window.refresh()
        self.wait(lambda: window.task is None)
        self.assertIsInstance(window.page, FilesPage)
        self.assertIsInstance(self.opened().page, FilesPage)
        self.vault_dir = self.root / "second"
        window = self.window()
        self.press(window, "recoverButton")
        self.fill_setup(window, code)
        window.page.target_box.setCurrentText("mine:noxkeep")
        self.press(window, "okButton")
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        self.assertIsInstance(window.page, FilesPage)
        self.assertEqual(window.entries, [])

    def test_not_now(self):
        window = self.new_vault()
        self.confirm_code(window)
        self.wait_page(window, OfferPage)
        self.press(window, "laterButton")
        self.assertIsInstance(window.page, FilesPage)
        self.assertIsNone(window.task)

    def test_no_offer_if_the_first_reading_fails(self):
        window = self.new_vault()
        with patch.object(Remote, "names", side_effect=RemoteError("gone")):
            self.confirm_code(window)
            self.wait(lambda: window.task is None)
        self.assertIsInstance(window.page, FilesPage)
        self.assertEqual(self.text(window, "errorBannerText"), "Gone")

    # -- locking and closing ----------------------------------------------

    def test_lock_forgets_the_names(self):
        # Python must not clean up by chance.
        gc.disable()
        self.addCleanup(gc.enable)
        for after_import in (False, True):
            with self.subTest(after_import=after_import):
                window = self.choosing()
                page = window.page
                model = page.cloudView.model()
                kept = [
                    weakref.ref(one)
                    for one in (model, *model.ticked_files())
                ]
                del page, model
                if after_import:
                    self.press(window, "startButton")
                    self.result(window)
                window._last_use -= 9 * 3600
                QTimer.singleShot(0, window._look_at_use)
                # A real event loop deletes the screens before the clean-up
                # of Python; ``QTest.qWait`` does it the other way round.
                loop = QEventLoop()
                QTimer.singleShot(200, loop.quit)
                loop.exec()
                self.assertIsInstance(window.page, UnlockPage)
                self.assertEqual([r() for r in kept if r()], [])
                APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                for kind in (ImportPage, FilesPage, ResultPage):
                    self.assertEqual(window.findChildren(kind), [])
                shown = " ".join(
                    widget.text()
                    for widget in window.findChildren(QWidget)
                    if hasattr(widget, "text")
                )
                self.assertNotIn("a.txt", shown)

    def test_no_lock_during_the_import(self):
        blocked = self.blocked_fetch("top")
        window = self.choosing()
        self.press(window, "startButton")
        self.wait(blocked.reached.is_set)
        window._last_use -= 9 * 3600
        self.assertFalse(window._lock_if_unused())
        self.assertIsNotNone(window.vault)
        blocked.go_on.set()
        self.assertEqual(self.result(window)[0], "Import finished")

    def test_close_during_the_import(self):
        self.save_each_file()
        blocked = self.blocked_fetch("docs/s/b.txt")
        window = self.choosing()
        self.press(window, "startButton")
        self.wait(blocked.reached.is_set)
        self.assertFalse(window.close())
        question = self.questions(window)[0]
        self.assertEqual(
            question.text(),
            "Noxkeep is still working. Do you want to cancel and close?",
        )
        question.buttons()[0].click()
        self.wait(lambda: not window.isVisible())
        self.assertIsNone(window.vault)
        self.assert_work_empty()
        self.assertEqual(
            [entry.path for entry in self.open_it().list_files()],
            ["docs/a.txt"],
        )


class PretendImportSignIn(PretendSignIn):
    """Stands in for ``ImportSignIn``."""

    access = None
    # A weak reference to each access that was handed out.
    made = []

    def run(self, control):
        name = super().run(control)
        self.access = ReadAccess({"token": "made-up"}, "")
        self.made.append(weakref.ref(self.access))
        return name


class ImportWithSignIn(ImportScreens):
    """An account that needs a sign-in of its own, like Google Drive.

    The stand-in source reads through the same alias account; only what
    the window does with the source and its access is tested here.
    """

    def setUp(self):
        super().setUp()
        self.replace(app_module, "ImportSignIn", PretendImportSignIn)
        self.sources = []
        self.accesses = PretendImportSignIn.made = []
        self.used = []
        real_open = CloudSource.open

        def make(target, access=None):
            source = CloudSource(target)
            source.access = access
            self.sources.append(weakref.ref(source))
            return source

        @contextlib.contextmanager
        def opened(source, control):
            if source.access is None:
                raise SignInNeededError("importing needs a sign-in")
            self.used.append(id(source))
            with real_open(source, control):
                yield source

        self.replace(app_module, "CloudSource", make)
        self.replace(CloudSource, "open", opened)
        # Python must not clean up by chance.
        gc.disable()
        self.addCleanup(gc.enable)

    def asked(self, window=None):
        """Return a window that asks for the sign-in of an import."""
        window = window or self.opened()
        self.press(window, "importEntry")
        self.wait_page(window, ConnectPage)
        self.assertEqual(window.page.title.text(), "Import from Google Drive")
        return window

    def sign_in(self, window, error=None):
        """Press "Sign in" and let the sign-in end."""
        self.press(window, "renewButton")
        sign_in = PretendSignIn.latest
        sign_in.error = error
        sign_in.end.set()
        return sign_in

    def choosing(self, window=None):
        window = self.asked(window)
        self.sign_in(window)
        self.wait_page(window, ImportPage)
        return window

    def assert_dropped(self):
        """Nothing holds a source or its access any more."""
        self.assertTrue(self.accesses)
        APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        gc.collect()
        self.assertEqual(
            [r() for r in self.sources + self.accesses if r()], []
        )

    def test_one_sign_in_for_list_and_import(self):
        window = self.choosing()
        source = window._source
        self.assertEqual(source.access.settings, {"token": "made-up"})
        self.assertIsNone(PretendSignIn.latest.access)
        del source
        self.press(window, "startButton")
        self.assertEqual(self.result(window)[0], "Import finished")
        # The one without access, then listing and importing with it.
        self.assertEqual(len(self.sources), 2)
        self.assertEqual(len(self.used), 2)
        self.assertEqual(self.used[0], self.used[1])
        self.assert_dropped()
        self.finish(window)
        self.asked(window)

    def test_back_from_the_sign_in(self):
        window = self.asked()
        self.press(window, "renewBackButton")
        self.assertIsInstance(window.page, FilesPage)
        self.assertEqual(self.text(window, "errorBannerText"), "")

    def test_failed_and_cancelled_sign_in(self):
        window = self.asked()
        self.sign_in(window, RemoteError("not your vault"))
        self.wait(lambda: window.task is None)
        self.assertEqual(window.page.views.currentIndex(), 5)
        self.assertEqual(window.page.error_banner.text(), "Not your vault")
        self.press(window, "renewButton")
        self.press(window, "cancelButton")
        self.wait(lambda: window.task is None)
        self.assertEqual(window.page.views.currentIndex(), 5)
        self.assertIsNone(window._source)

    def test_leaving_the_list(self):
        window = self.choosing()
        self.press(window, "backButton")
        self.assert_dropped()

    def test_listing_fails(self):
        for error, shown in (
            (RemoteError("gone"), "Gone"),
            (ReadingEndedError(), "The sign-in for this import has ended"),
        ):
            with self.subTest(error=error):
                self.replace(app_module, "can_renew", Mock(return_value=True))
                window = self.asked()
                with patch.object(
                    CloudSource, "listing", side_effect=error
                ):
                    self.sign_in(window)
                    self.wait_page(window, FilesPage)
                self.assertIn(shown, self.text(window, "errorBannerText"))
                self.assert_dropped()

    def test_access_of_the_vault_has_ended_before_the_sign_in(self):
        self.replace(app_module, "Renewal", PretendSignIn)
        self.replace(app_module, "can_renew", Mock(return_value=True))
        window = self.asked()
        self.sign_in(window, AccessEndedError("mine"))
        self.wait(lambda: window.task is None)
        self.assertEqual(window.page.title.text(), "Sign in again")
        self.sign_in(window)
        self.wait(
            lambda: window.task is None
            and window.page.title.text() == "Import from Google Drive"
        )
        self.sign_in(window)
        self.wait_page(window, ImportPage)

    def test_reading_ends_while_importing(self):
        self.replace(app_module, "can_renew", Mock(return_value=True))
        self.refuse({"top": ReadingEndedError()})
        window = self.choosing()
        self.press(window, "startButton")
        title, _text, problem = self.result(window)
        self.assertEqual(title, "Import stopped")
        self.assertIn("for this import has ended", problem)
        self.assert_dropped()

    def test_access_of_the_vault_ends_while_importing(self):
        self.replace(app_module, "Renewal", PretendSignIn)
        self.replace(app_module, "can_renew", Mock(return_value=True))
        errors = {"top": AccessEndedError("mine")}
        self.refuse(errors)
        window = self.choosing()
        form = window.page
        self.press(window, "startButton")
        self.wait_page(window, ConnectPage)
        self.assertIsNotNone(window._source)
        errors.clear()
        self.sign_in(window)
        self.assertIs(self.wait_page(window, ImportPage), form)
        self.press(window, "startButton")
        self.assertEqual(self.result(window)[0], "Import finished")
        self.assertEqual(len(self.used), 3)
        self.assertEqual(len(set(self.used)), 1)
        self.assert_dropped()

    def test_lock_forgets_the_access(self):
        window = self.choosing()
        window._last_use -= 9 * 3600
        self.assertTrue(window._lock_if_unused())
        self.assert_dropped()

    def test_window_ends_with_the_list(self):
        window = self.choosing()
        window.close()
        self.assert_dropped()

    def test_lock_as_the_sign_in_ends(self):
        for saving in (False, True):
            with self.subTest(saving=saving):
                window = self.asked()
                self.press(window, "renewButton")
                sign_in = PretendSignIn.latest
                if saving:
                    # Too late to cancel: the access comes all the same.
                    sign_in.saving = True
                    self.assertTrue(sign_in.saved.wait(5))
                window._last_use -= 9 * 3600
                self.assertTrue(window._lock_if_unused())
                sign_in.end.set()
                self.wait_page(window, UnlockPage)
                self.assertIsNone(sign_in.access)
                self.assertIsNone(window._source)
                if saving:
                    self.assert_dropped()


class ImportFromGoogle(WindowTestCase):
    """A vault in Google Drive, with the real sign-in, rclone and vault.

    Google is pretended, and the browser is played by ``play_browser``.
    """

    ACCOUNT = {
        "type": "drive",
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "scope": "drive.file",
        "token": (
            f'{{"access_token":"{TOKEN}","token_type":"Bearer",'
            f'"refresh_token":"{REFRESH}",'
            '"expiry":"2999-01-01T00:00:00Z"}'
        ),
    }

    def setUp(self):
        super().setUp()
        self.google = FakeGoogle()
        self.addCleanup(self.google.close)
        env = patch.dict(os.environ, self.google.env)
        env.start()
        self.addCleanup(env.stop)
        for name in list(os.environ):
            # ``env.stop`` brings these back.
            if name.endswith("_proxy") or (
                name.startswith("RCLONE_") and name != "RCLONE_CONFIG"
            ):
                del os.environ[name]
        (self.root / "run").mkdir(mode=0o700)
        lines = [f"{key} = {value}" for key, value in self.ACCOUNT.items()]
        (self.root / "rclone.conf").write_text(
            "\n".join(["[mine]", *lines, ""])
        )
        create_vault(
            self.vault_dir, "mine:noxkeep", self.passphrase,
            params=FAST_PARAMS,
        )
        # Whether the user says no in the browser, for each sign-in.
        self.refusals = []

        def open_url(url):
            refuse = self.refusals.pop(0) if self.refusals else False
            play_browser(url.toString(), refuse=refuse)
            return True

        browser = patch.object(
            app_module.QDesktopServices, "openUrl", open_url
        )
        browser.start()
        self.addCleanup(browser.stop)

    def tearDown(self):
        paths = [path for _method, path, _access in self.google.log]
        self.assertNotIn("/revoke", paths)
        self.assertNotIn("UNEXPECTED", " ".join(self.google.requests))
        self.assertEqual(
            {m for m, _path, access in self.google.log if access == READONLY}
            - {"GET"},
            set(),
        )
        self.assertEqual(list((self.root / "run").glob("noxkeep-*")), [])
        settings = configparser.ConfigParser(interpolation=None)
        settings.read(self.root / "rclone.conf")
        self.assertEqual(settings.sections(), ["mine"])
        for key, value in self.ACCOUNT.items():
            self.assertEqual(settings["mine"][key], value, key)
        super().tearDown()

    def asked(self, window):
        """Choose the import; wait for the page of its sign-in."""
        self.press(window, "importEntry")
        page = self.wait_page(window, ConnectPage)
        self.assertEqual(page.title.text(), "Import from Google Drive")
        return window

    def choosing(self, window):
        """Sign in and wait for the list."""
        self.asked(window)
        self.press(window, "renewButton")
        self.wait_page(window, ImportPage)
        return window

    def refused(self, window, text):
        """Sign in and expect ``text`` on the sign-in page."""
        self.press(window, "renewButton")
        self.wait(lambda: window.task is None)
        self.assertIsInstance(window.page, ConnectPage)
        self.assertEqual(window.page.views.currentIndex(), 5)
        self.assertIn(text, window.page.error_banner.text())
        self.assertIsNone(window._source)

    def leave_result(self, window):
        """Leave the result page; return the paths in the vault."""
        self.press(window, "doneButton")
        self.wait(lambda: window.task is None)
        self.assertIsInstance(window.page, FilesPage)
        return sorted(entry.path for entry in window.entries)

    def upload_works(self, window):
        """Upload a file with the access of the vault."""
        source = self.write_file(self.root / "later.txt", b"later")
        self.start_upload(window, source)
        self.wait_page(window, ResultPage)
        self.assertEqual(
            self.text(window, "titleLabel"), "Upload finished"
        )
        self.assertIn("later.txt", self.leave_result(window))

    def test_the_whole_way(self):
        google = self.google
        google.put("notes.txt", b"notes")
        google.put("skip.txt", b"not this one")
        google.put_document("document", "Letter", b"a letter")
        google.put_document("form", "Survey")
        google.put("report.pdf", b"first")
        google.put("report.pdf", b"second")
        for name in ("one", "two"):
            google.put(name, name.encode(), google.put_folder("things"))
        window = self.choosing(self.unlocked())
        page = window.page
        self.assertEqual(
            page.unsupportedBanner.text(),
            "No Office format, so left out: Survey",
        )
        model = page.cloudView.model()
        rows = {
            model.index(row, 0).data(): model.index(row, 0)
            for row in range(model.rowCount())
        }
        self.assertEqual(sorted(rows), [
            "Letter.docx", "notes.txt", "report (2).pdf", "report.pdf",
            "skip.txt", "things",
        ])
        model.setData(
            rows["skip.txt"], Qt.CheckState.Unchecked,
            Qt.ItemDataRole.CheckStateRole,
        )
        source = weakref.ref(window._source)
        access = weakref.ref(window._source._access)
        del page, model, rows
        self.press(window, "startButton")
        self.wait_page(window, ResultPage)
        self.assertEqual(
            self.text(window, "titleLabel"), "Import finished"
        )
        self.assertIn(
            "6 imported, 0 already there, 0 not imported",
            self.text(window, "summaryLabel"),
        )
        self.assertIsNone(window._source)
        APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        gc.collect()
        self.assertEqual((source(), access()), (None, None))
        contents = {
            "Letter.docx": b"a letter", "notes.txt": b"notes",
            "report.pdf": b"first", "report (2).pdf": b"second",
            "things/one": b"one", "things/two": b"two",
        }
        self.assertEqual(self.leave_result(window), sorted(contents))
        window.vault.restore(self.root / "out")
        for path, content in contents.items():
            self.assertEqual(
                (self.root / "out" / path).read_bytes(), content, path
            )
        self.upload_works(window)

    def test_refused_in_the_browser(self):
        self.google.put("notes.txt", b"notes")
        window = self.asked(self.unlocked())
        self.refusals.append(True)
        self.refused(window, "refused in the browser")
        self.press(window, "renewButton")
        self.wait_page(window, ImportPage)
        self.assertEqual(window.page.cloudView.model().rowCount(), 1)

    def test_account_without_the_vault(self):
        self.google.put("notes.txt", b"notes")
        window = self.asked(self.unlocked())
        self.google.foreign = True
        self.refused(window, "not in this account")
        self.press(window, "renewBackButton")
        self.assertIsInstance(window.page, FilesPage)

    def test_the_access_is_erased_after_a_failed_fetch(self):
        gone = self.google.put("a", b"a")
        self.google.put("b", b"b")
        gc.disable()
        self.addCleanup(gc.enable)
        window = self.choosing(self.unlocked())
        settings = window._source._access.settings
        self.assertIn("token", settings)
        del self.google.others[gone]
        self.press(window, "startButton")
        self.wait_page(window, ResultPage)
        self.assertIn(
            "1 imported, 0 already there, 1 not imported",
            self.text(window, "summaryLabel"),
        )
        # Whatever still points to it.
        self.assertEqual(settings, {})

    def test_reading_access_taken_back_during_the_import(self):
        for name in ("a", "b", "c"):
            self.google.put(name, name.encode())
        # One file in each part, so that one is saved before the end.
        for name, value in (("_FILES_AT_ONCE", 1), ("_PART_SECONDS", 0)):
            patcher = patch.object(vault_module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        window = self.choosing(self.unlocked())

        def take_back(number):
            if number in self.google.others:
                self.google.ended = {READONLY}

        self.google.before_content = take_back
        self.press(window, "startButton")
        page = self.wait_page(window, ResultPage)
        self.assertEqual(self.text(window, "titleLabel"), "Import stopped")
        self.assertIn(
            "The sign-in for this import has ended",
            page.problemBanner.text(),
        )
        self.assertIn(
            "1 imported, 0 already there, 2 not imported",
            self.text(window, "summaryLabel"),
        )
        self.assertIsNone(window._source)
        self.assertEqual(self.leave_result(window), ["a"])
        self.google.ended = set()
        self.google.before_content = lambda number: None
        self.asked(window)
        self.press(window, "renewBackButton")
        self.upload_works(window)


class Summary(unittest.TestCase):
    """The line with the numbers."""

    def test_numbers(self):
        report = Report(["f"] * 1234, [("d", "")], [("x", "")], ["u"] * 12)
        self.assertEqual(
            import_summary(report, 1247, 1, complete=True),
            "1,234 imported, 12 already there, 2 not imported",
        )

    def test_empty_folders(self):
        report = Report([], [("c", "")], [], folders=["a"])
        for complete, numbers in (
            (True, "2 already there, 1 not imported"),
            (False, "0 already there, 3 not imported"),
        ):
            self.assertEqual(
                import_summary(report, 0, 4, complete=complete),
                f"1 empty folder imported, {numbers}",
            )


if __name__ == "__main__":
    unittest.main()
