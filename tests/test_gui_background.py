"""Tests for the automatic uploads in the window."""

import gc
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import tests.test_gui_app as app_tests  # Skips without PySide6.

import subprocess
import time
import unittest
from unittest.mock import patch

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QComboBox, QLabel, QTreeView, QWidget

import noxkeep.container as container_module
import noxkeep.gui.background as background_module
import noxkeep.vault as vault_module
from noxkeep import automatic
from noxkeep.automatic import Settings
from noxkeep.errors import (
    AccessEndedError,
    CancelledError,
    RemoteError,
)
from noxkeep.gui import notify as notify_module
from noxkeep.gui.automatic import AutomaticPage
from noxkeep.gui.files import FilesPage
from noxkeep.gui.start import UnlockPage
from noxkeep.gui.transfer import ProgressPage, ResultPage
from noxkeep.remote import Remote
from noxkeep.vault import Vault
from tests.test_unchanged import TEST_FILE_SYSTEM


class BackgroundTools(app_tests.WindowTestCase):
    """A window with folders that are uploaded automatically."""

    def setUp(self):
        super().setUp()
        for module, name, value in (
            (vault_module, "_MIN_CTIME_AGE_NS", 0),
            (
                container_module,
                "_RELIABLE_FILE_SYSTEMS",
                container_module._RELIABLE_FILE_SYSTEMS
                | {TEST_FILE_SYSTEM},
            ),
        ):
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.docs = self.make_tree(
            self.root / "home/docs", {"a": b"a", "b": b"b"}
        )

    def chosen(self, *folders, **options):
        """Return an unlocked window that uploads ``folders``."""
        if not self.vault_dir.exists():
            self.create()
        automatic.save(self.vault_dir, Settings(folders or (self.docs,)))
        window = self.unlocked(**options)
        self.assertTrue(window._background.active)
        return window

    def rest(self, window):
        """Wait until the background has nothing to do."""
        background = window._background
        self.wait(
            lambda: not background.busy
            and background._due > background_module.now(),
            60,
        )

    def paths(self):
        """Return the paths in the vault."""
        return [entry.path for entry in self.open_it().list_files()]

    def status(self, window):
        """Return the line on the files screen."""
        return window._files.findChild(QLabel, "automaticLabel").text()

    def again(self, window):
        """Do another round now."""
        window._background.start_now()
        self.rest(window)

    def damage(self, folder):
        """Change all files in ``folder``."""
        for path in folder.iterdir():
            path.write_bytes(b"damaged!")


class BackgroundTestCase(BackgroundTools):
    """What the automatic uploads do in the window."""

    # -- choosing folders ----------------------------------------------

    def test_nothing_happens_without_a_choice(self):
        window = self.unlocked()
        before = self.cloud_snapshot()
        window._background.start_now()
        self.assertFalse(window._background.busy)
        self.assertFalse((self.vault_dir / "automatic.json").exists())
        self.assertEqual(self.status(window), "")
        self.assertEqual(self.cloud_snapshot(), before)

    def test_choose_a_folder(self):
        window = self.unlocked()
        self.press(window, "automaticEntry")
        page = window.page
        self.assertIsInstance(page, AutomaticPage)
        page.add_folder(self.docs)
        self.assertEqual(
            automatic.load(self.vault_dir).folders, (self.docs,)
        )
        self.rest(window)
        self.assertEqual(self.paths(), ["docs/a", "docs/b"])
        (row,) = background_rows(window)
        self.assertEqual(row, (self.docs, "Up to date", False))
        self.assertIn(
            "Last automatic upload: ",
            page.findChild(QLabel, "statusLabel").text(),
        )
        self.press(window, "backButton")
        self.assertEqual([e.path for e in window.entries], self.paths())
        self.assertIn("Last automatic upload: ", self.status(window))

    def test_folders_that_cannot_be_chosen(self):
        window = self.chosen()
        self.rest(window)
        window.show_automatic()
        page = window.page
        for folder, text in (
            (self.docs, "This folder is already on the list."),
            (self.vault_dir, "This folder belongs to the vault."),
            (self.root / "nothing", "This is not a folder."),
        ):
            page.add_folder(folder)
            self.assertEqual(banner(page), text)
        with patch.object(app_tests.app_module, "is_reliable",
                          return_value=False):
            page.add_folder(
                self.make_tree(self.root / "usb", {"a": b"a"})
            )
        self.assertIn("cannot be recognised on this disk", banner(page))
        self.assertEqual(window._background.settings.folders, (self.docs,))

    def test_a_name_that_is_in_the_vault_asks(self):
        self.create()
        self.open_it().upload(self.make_tree(
            self.root / "other/docs", {"a": b"old"}
        ))
        window = self.unlocked()
        window.show_automatic()
        window.page.add_folder(self.docs)
        (box,) = self.questions(window)
        self.assertIn('"docs" is already in the vault', box.text())
        self.assertFalse(window._background.active)
        (add,) = [b for b in box.buttons() if b.text() == "Add"]
        add.click()
        self.rest(window)
        self.assertEqual(self.paths(), ["docs/a", "docs/b"])

    def test_remove_and_interval(self):
        window = self.chosen()
        self.rest(window)
        window.show_automatic()
        page = window.page
        box = page.findChild(QComboBox, "everyBox")
        box.setCurrentIndex(0)
        box.activated.emit(0)
        settings = automatic.load(self.vault_dir)
        self.assertEqual(settings.every, 15)
        left = window._background._due - background_module.now()
        self.assertLessEqual(left, 15 * 60)
        page.remove_wanted.emit(self.docs)
        self.assertEqual(
            automatic.load(self.vault_dir), Settings((), 15)
        )
        self.assertFalse(window._background.active)
        self.assertEqual(self.paths(), ["docs/a", "docs/b"])

    def test_settings_that_cannot_be_stored(self):
        window = self.unlocked()
        window.show_automatic()
        with patch.object(automatic, "save", side_effect=OSError(28, "Full")):
            window.page.add_folder(self.docs)
        self.assertIn("Full", banner(window.page))
        self.assertFalse(window._background.active)

    def test_damaged_settings(self):
        self.create()
        (self.vault_dir / "automatic.json").write_text("{}")
        window = self.unlocked()
        self.assertIn("do not work", self.status(window))
        window.show_automatic()
        self.assertIn("damaged", banner(window.page))
        window.page.add_folder(self.docs)
        self.rest(window)
        self.assertEqual(banner(window.page), "")
        self.assertEqual(self.paths(), ["docs/a", "docs/b"])

    # -- when ----------------------------------------------------------

    def test_uploads_after_unlocking_and_later(self):
        window = self.chosen()
        self.rest(window)
        self.assertEqual(self.paths(), ["docs/a", "docs/b"])
        background = window._background
        left = background._due - background_module.now()
        self.assertTrue(3500 < left <= 3600, left)
        self.write_file(self.docs / "new", b"new")
        QTest.qWait(1200)
        self.assertEqual(len(self.paths()), 2)
        later = background_module.now() + 3601
        with patch.object(background_module, "now", lambda: later):
            background._tick()
            self.assertTrue(background.busy)
            self.wait(lambda: not background.busy)
        self.assertEqual(len(self.paths()), 3)
        self.assertEqual(len(window.entries), 3)

    def test_the_list_keeps_what_the_user_does(self):
        self.create()
        self.open_it().upload(self.make_tree(
            self.root / "old", {f"s{i}/f": b"x" for i in range(5)}
        ))
        window = self.chosen()
        self.rest(window)
        view = window.page.findChild(QTreeView, "filesView")
        rows = dict(window.page._all_rows())
        view.collapseAll()
        view.expand(rows["old"])
        view.expand(rows["old/s3"])
        view.expand(rows["old/s1"])
        view.setCurrentIndex(rows["old/s3/f"])
        self.write_file(self.docs / "new", b"new")
        self.again(window)
        rows = dict(window.page._all_rows())
        self.assertIn("docs/new", rows)
        self.assertEqual(
            sorted(p for p, i in rows.items() if view.isExpanded(i)),
            ["old", "old/s1", "old/s3"],
        )
        (row,) = view.selectionModel().selectedRows()
        self.assertEqual(row, rows["old/s3/f"])
        self.assertEqual(view.currentIndex(), rows["old/s3/f"])

    # -- together with other work --------------------------------------

    def test_other_work_goes_first(self):
        window = self.chosen()
        self.rest(window)
        self.slow("20k")
        big = self.write_file(self.docs / "big", b"x" * 3_000_000)
        background = window._background
        background.start_now()
        self.wait(lambda: background.running.latest is not None
                  and background.running.latest.step == "sending")
        window.create_folder("mine")
        self.assertIsInstance(window.page, ProgressPage)
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.task is None)
        self.assertEqual(window.folders, ["mine"])
        self.wait(lambda: not background.busy)
        self.assertNotIn("docs/big", self.paths())
        left = background._due - background_module.now()
        self.assertTrue(0 < left <= background_module.RESUME_SECONDS)
        big.unlink()

    def test_what_an_interrupted_round_saved_is_shown_later(self):
        window = self.chosen()
        self.rest(window)
        self.write_file(self.docs / "new", b"new")
        real = Vault.upload_part

        def once(vault, *args, **options):
            report = real(vault, *args, **options)
            window._background._round.cancel()
            return report

        with patch.object(Vault, "upload_part", once):
            self.again(window)
        self.assertEqual(len(self.paths()), 3)
        self.assertEqual(len(window.entries), 2)
        self.again(window)
        self.assertEqual(len(window.entries), 3)
        with patch.object(Vault, "list_all") as listing:
            self.again(window)
        listing.assert_not_called()

    def test_no_round_during_other_work(self):
        window = self.chosen()
        self.rest(window)
        self.slow("20k")
        self.start_upload(
            window, self.write_file(self.root / "x", b"x" * 300_000)
        )
        window._background.start_now()
        self.assertFalse(window._background.busy)
        window.cancel()
        self.wait_page(window, ResultPage)
        self.wait(lambda: window.task is None)
        window._background._tick()
        self.assertTrue(window._background.busy)
        self.rest(window)

    def test_cancel_while_waiting_for_a_round(self):
        window = self.chosen()
        self.rest(window)
        before = self.cloud_snapshot()
        with patch.object(
            window._background, "hold",
            return_value=lambda control: _until_cancelled(control),
        ):
            window.create_folder("mine")
            window.cancel()
            self.wait(lambda: window.task is None)
        self.assertEqual(self.cloud_snapshot(), before)

    # -- locking and closing -------------------------------------------

    def test_goes_on_while_locked(self):
        window = self.chosen()
        self.rest(window)
        window.lock()
        self.assertIsInstance(window.page, UnlockPage)
        self.assertIsNone(window.vault)
        self.assertIsNone(window.entries)
        self.assertIn(
            "Automatic uploads go on",
            window.page.findChild(QWidget, "noteBanner").text(),
        )
        self.write_file(self.docs / "new", b"new")
        self.again(window)
        self.assertEqual(len(self.paths()), 3)
        self.assertIsNone(window.entries)
        self.assertIsInstance(window.page, UnlockPage)
        background = window._background
        due = background._due
        self.type_in(window, "passphraseEdit", self.passphrase)
        self.press(window, "unlockButton")
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.entries is not None)
        self.assertEqual(len(window.entries), 3)
        self.assertEqual(background._due, due)

    def test_locking_without_folders_forgets_the_key(self):
        window = self.unlocked()
        key = window.vault.master_key
        window.lock()
        QTest.qWait(50)
        gc.collect()
        self.assertIsNone(window._background._vault)
        self.assertFalse(any(
            isinstance(item, vault_module.Vault) and item.master_key == key
            for item in gc.get_objects()
        ))

    def test_nobody_is_here(self):
        window = self.chosen(lock_after=0.6)
        self.wait_page(window, UnlockPage)
        self.assertTrue(window._background.active)

    def test_another_vault_folder_stops_it(self):
        window = self.chosen()
        self.rest(window)
        window.lock()
        window.use_folder(self.root / "other")
        self.assertFalse(window._background.active)

    def test_close_waits_for_the_round(self):
        window = self.chosen()
        self.rest(window)
        self.slow("20k")
        self.write_file(self.docs / "big", b"x" * 3_000_000)
        window._background.start_now()
        self.wait(lambda: self.cloud_partial())
        with patch.object(app_tests.app_module.QApplication, "quit") as quit_:
            window.close()
            self.assertFalse(window.isVisible())
            self.assertIsNone(window.vault)
            self.wait(lambda: quit_.called)
        self.assertFalse(window._background.busy)
        self.assertEqual(self.paths(), ["docs/a", "docs/b"])
        self.assertEqual(list((self.vault_dir / "work").iterdir()), [])

    def test_close_twice_does_not_tidy_up(self):
        window = self.chosen()
        self.rest(window)
        self.slow("20k")
        self.write_file(self.docs / "big", b"x" * 3_000_000)
        background = window._background
        background.start_now()
        self.wait(lambda: self.cloud_partial())
        run = background.running
        with patch.object(app_tests.app_module.QApplication, "quit") as quit_:
            window.close()
            self.assertFalse(run._skip)
            window.close()
            self.assertTrue(run._skip)
            self.wait(lambda: quit_.called)

    def cloud_partial(self):
        """Return whether a file is on its way."""
        objects = self.cloud_dir / "objects"
        return any(p.name.endswith(".partial") for p in objects.iterdir())

    def test_quit_by_a_signal(self):
        window = self.chosen()
        self.rest(window)
        self.slow("20k")
        self.write_file(self.docs / "big", b"x" * 3_000_000)
        window._background.start_now()
        self.wait(lambda: self.cloud_partial())
        with patch.object(app_tests.app_module.QApplication, "quit") as quit_:
            window.quit()
            self.wait(lambda: quit_.called)
        self.assertFalse(window._background.busy)

    # -- problems ------------------------------------------------------

    def test_many_changes_ask_once(self):
        for number in range(25):
            self.write_file(self.docs / f"m{number}", b"%d" % number)
        window = self.chosen()
        self.rest(window)
        before = self.cloud_snapshot()
        self.damage(self.docs)
        window.lock()
        for _ in range(3):
            self.again(window)
        self.assertEqual(self.cloud_snapshot(), before)
        self.notified.assert_called_once()
        self.assertNotIn("docs", self.notified.call_args.args[0])
        self.type_in(window, "passphraseEdit", self.passphrase)
        self.press(window, "unlockButton")
        self.wait_page(window, FilesPage)
        self.wait(lambda: window.entries is not None)
        self.assertIn("Many files have changed", self.status(window))
        window.show_automatic()
        self.assertEqual(
            background_rows(window),
            [(
                self.docs,
                "27 of 27 files have changed. Are they all right?",
                True,
            )],
        )
        self.press(window, "anywayButton")
        self.rest(window)
        self.assertNotEqual(self.cloud_snapshot(), before)
        self.assertEqual(background_rows(window)[0][1:],
                         ("Up to date", False))
        # The next time it asks again.
        for path in self.docs.iterdir():
            path.write_bytes(b"damaged again!")
        self.again(window)
        self.assertTrue(background_rows(window)[0][2])

    def test_what_was_allowed_counts_once(self):
        for number in range(25):
            self.write_file(self.docs / f"m{number}", b"%d" % number)
        window = self.chosen()
        self.rest(window)
        background = window._background
        before = self.cloud_snapshot()
        self.damage(self.docs)
        for error, left in (
            (RemoteError("no answer"), set()),
            (CancelledError("cancelled"), {self.docs}),
        ):
            with patch.object(Remote, "names", side_effect=error):
                background.allow(self.docs)
                self.rest(window)
            self.assertEqual(background._allowed, left)
        background._allowed.clear()
        with patch.object(
            Vault, "list_all", side_effect=RemoteError("no answer")
        ), patch.object(
            Vault, "upload_part",
            return_value=vault_module.Report(["docs/a"], [], []),
        ):
            background.allow(self.docs)
            self.rest(window)
        self.assertEqual(background._allowed, set())
        self.docs.rename(self.root / "away")
        background.allow(self.docs)
        self.rest(window)
        (self.root / "away").rename(self.docs)
        self.again(window)
        self.assertTrue(background_rows(window)[0][2])
        self.assertEqual(self.cloud_snapshot(), before)

    def vaults(self):
        """Return how many objects with a key are in the memory."""
        return sum(
            isinstance(item, vault_module.Vault)
            for item in gc.get_objects()
        )

    def test_the_key_goes_when_the_last_round_has_ended(self):
        window = self.chosen()
        self.rest(window)
        self.slow("20k")
        self.write_file(self.docs / "big", b"x" * 3_000_000)
        gc.disable()
        self.addCleanup(gc.enable)
        for how in ("folder removed", "another vault"):
            with self.subTest(how):
                window._background.start_now()
                self.wait(lambda: self.cloud_partial())
                if how == "folder removed":
                    window.show_automatic()
                    window.page.remove_wanted.emit(self.docs)
                    window.lock()
                else:
                    window.lock()
                    window.use_folder(self.root / "other")
                self.wait(lambda: not window._background.busy, 60)
                QTest.qWait(50)
                self.assertEqual(self.vaults(), 0)
            if how == "folder removed":
                automatic.save(self.vault_dir, Settings((self.docs,)))
                self.type_in(window, "passphraseEdit", self.passphrase)
                self.press(window, "unlockButton")
                self.wait_page(window, FilesPage)
                self.wait(lambda: window.task is None)

    def test_tidying_up_after_closing_has_an_end(self):
        window = self.chosen()
        self.rest(window)
        self.slow("20k")
        self.write_file(self.docs / "big", b"x" * 3_000_000)
        window._background.start_now()
        self.wait(lambda: self.cloud_partial())
        run = window._background.running
        with (
            patch.object(app_tests.app_module, "_TIDY_SECONDS", 0),
            patch.object(app_tests.app_module.QApplication, "quit") as end,
        ):
            window.close()
            self.wait(lambda: end.called)
        self.assertTrue(run._skip)

    def test_the_cloud_does_not_answer(self):
        window = self.chosen()
        self.rest(window)
        background = window._background
        with patch.object(
            Remote, "names", side_effect=RemoteError("no answer")
        ):
            self.again(window)
            self.assertIn("It is tried again", self.status(window))
            left = background._due - background_module.now()
            self.assertLessEqual(left, background_module.RETRY_SECONDS)
            self.notified.assert_not_called()
            window.lock()
            # The computer slept for days: one more failure is not a day.
            background._failures = 1
            background._failing_since = background_module.now() - 90_000
            self.again(window)
            self.notified.assert_not_called()
            self.again(window)
            self.again(window)
        self.notified.assert_called_once()
        self.again(window)
        self.assertIsNone(background.error)
        self.assertEqual(background._failures, 0)

    def test_offline_while_unlocking(self):
        self.create()
        automatic.save(self.vault_dir, Settings((self.docs,)))
        real = Remote.names
        with patch.object(
            Remote, "names", side_effect=RemoteError("no network")
        ):
            window = self.unlocked()
            self.rest(window)
            self.assertIn("It is tried again", self.status(window))
            self.assertIsNone(window.entries)
            self.assertNotEqual(banner(window.page), "")
        self.assertIs(Remote.names, real)
        self.again(window)
        self.assertEqual(self.paths(), ["docs/a", "docs/b"])
        self.assertEqual(len(window.entries), 2)
        self.assertEqual(banner(window.page), "")
        # The list also comes back if there is nothing to send.
        with patch.object(
            Remote, "names", side_effect=RemoteError("no network")
        ):
            window._forget_listing()
            window.refresh()
            self.wait(lambda: window.task is None)
        self.again(window)
        self.assertEqual(len(window.entries), 2)

    def test_the_cloud_refuses_files_for_long(self):
        window = self.chosen()
        self.rest(window)
        background = window._background
        self.write_file(self.docs / "big", b"big")
        window.lock()
        with (
            patch.object(
                Remote, "upload", side_effect=RemoteError("quota exceeded")
            ),
            patch.object(Vault, "_still_answers", return_value=True),
        ):
            self.again(window)
            background._refused_since -= 90_000
            self.again(window)
            self.notified.assert_not_called()
            self.again(window)
            self.again(window)
        self.notified.assert_called_once()
        self.assertIn("does not take", self.notified.call_args.args[0])
        self.assertEqual(
            background_rows(window)[0][1], "1 file could not be uploaded"
        )
        self.again(window)
        self.assertEqual((background._refusals, background.problems), (0, {}))

    def test_cancel_a_restore_that_waits(self):
        window = self.chosen()
        self.rest(window)
        with patch.object(
            window._background, "hold", return_value=_until_cancelled
        ):
            window.show_restore(None)
            window.page.set_destination(self.root / "out")
            self.press(window, "startButton")
            self.assertIsInstance(window.page, ProgressPage)
            window.cancel()
            page = self.wait_page(window, ResultPage)
        self.assertIsNotNone(page)
        self.assertIsNone(window.task)

    def test_an_unfinished_folder_is_not_up_to_date(self):
        window = self.chosen()
        self.rest(window)
        self.write_file(self.docs / "new", b"new")
        with patch.object(
            Vault, "upload_part", side_effect=RemoteError("no answer")
        ):
            self.again(window)
        self.assertEqual(background_rows(window)[0][1], "Not finished yet")
        window.show_automatic()
        self.assertIn(
            "No answer",
            window.page.findChild(QLabel, "statusLabel").text(),
        )
        self.again(window)
        self.assertEqual(background_rows(window)[0][1], "Up to date")

    def test_a_folder_that_broke_off_after_a_part(self):
        self.write_file(self.docs / "c", b"c")
        real = Vault.upload_part

        def once(vault, *args, leave, **options):
            if leave:
                raise RemoteError("no answer")
            return real(vault, *args, leave=leave, **options)

        with (
            patch.object(vault_module, "_FILES_AT_ONCE", 1),
            patch.object(vault_module, "_PART_SECONDS", 0),
            patch.object(Vault, "upload_part", once),
        ):
            window = self.chosen()
            self.rest(window)
        self.assertEqual(self.paths(), ["docs/a"])
        self.assertEqual(background_rows(window)[0][1], "Not finished yet")

    def test_the_question_stays_after_a_network_error(self):
        for number in range(25):
            self.write_file(self.docs / f"m{number}", b"%d" % number)
        window = self.chosen()
        self.rest(window)
        self.damage(self.docs)
        window.lock()
        for _ in range(3):
            self.again(window)
            with patch.object(
                Remote, "names", side_effect=RemoteError("no answer")
            ):
                self.again(window)
            self.assertTrue(background_rows(window)[0][2])
        self.notified.assert_called_once()

    def test_a_message_that_nobody_saw_comes_with_the_lock(self):
        for number in range(25):
            self.write_file(self.docs / f"m{number}", b"%d" % number)
        window = self.chosen()
        self.rest(window)
        self.damage(self.docs)
        with patch.object(window, "isActiveWindow", return_value=True):
            self.again(window)
            self.notified.assert_not_called()
            window.lock()
        self.notified.assert_called_once()
        self.again(window)
        self.notified.assert_called_once()

    def test_the_vault_is_in_use_for_long(self):
        window = self.chosen()
        self.rest(window)
        background = window._background
        with self.open_it()._locked():
            self.again(window)
            self.assertIn("in use", self.status(window))
            left = background._due - background_module.now()
            self.assertLessEqual(left, background_module.RESUME_SECONDS)
            window.lock()
            background._failing_since -= 90_000
            self.again(window)
            self.again(window)
        self.notified.assert_called_once()

    def test_no_folder_is_there_for_long(self):
        window = self.chosen(self.root / "home/gone")
        self.rest(window)
        self.assertIsNone(window._background.last_time)
        self.assertIn("did not find your folders", self.status(window))
        window._background._failing_since -= 90_000
        window.lock()
        self.again(window)
        self.again(window)
        self.notified.assert_called_once()

    def test_the_sign_in_has_ended(self):
        window = self.chosen()
        self.rest(window)
        window.lock()
        with patch.object(
            Remote, "names", side_effect=AccessEndedError("gdrive")
        ):
            self.again(window)
            self.again(window)
        self.notified.assert_called_once()
        self.assertIn("Refresh", self.notified.call_args.args[0])
        for error in (RemoteError("no network"), AccessEndedError("gdrive")):
            with patch.object(Remote, "names", side_effect=error):
                self.again(window)
        self.notified.assert_called_once()
        # Unlocking reads the vault again, so there is no need to wait.
        self.type_in(window, "passphraseEdit", self.passphrase)
        self.press(window, "unlockButton")
        self.wait_page(window, FilesPage)
        self.wait(lambda: window._background.error is None, 60)

    def test_names_of_uploaded_files_are_not_kept(self):
        window = self.chosen()
        self.rest(window)
        (item,) = window._background.results.values()
        self.assertEqual(
            (item.report.done, item.report.unchanged), ([], [])
        )

    def test_files_that_fail_are_in_the_details(self):
        (self.docs / "secret").write_bytes(b"x")
        (self.docs / "secret").chmod(0)
        if os.access(self.docs / "secret", os.R_OK):
            self.skipTest("this user can read everything")
        window = self.chosen()
        self.rest(window)
        self.assertIn("not everything worked", self.status(window))
        window.show_automatic()
        self.assertEqual(
            background_rows(window)[0][1], "1 file could not be uploaded"
        )
        self.press(window, "detailsButton")
        self.assertIsInstance(window.page, ResultPage)
        self.press(window, "doneButton")
        self.assertIsInstance(window.page, AutomaticPage)

    def test_no_error_keeps_the_key(self):
        """The frames of an exception would hold the vault."""
        window = self.chosen()
        self.rest(window)
        with patch.object(
            Remote, "names", side_effect=RemoteError("no answer")
        ):
            self.again(window)
        self.assertIsNone(window._background.error.__traceback__)


class NotifyTestCase(unittest.TestCase):
    """The message on the desktop."""

    def test_message(self):
        with patch.object(subprocess, "Popen") as popen:
            notify_module.notify("text")
        self.assertEqual(popen.call_args.args[0][-1], "text")

    def test_without_the_program(self):
        with patch.object(subprocess, "Popen", side_effect=OSError):
            notify_module.notify("text")


def _until_cancelled(control):
    """Wait like a task that waits for a round."""
    while not control.cancelled:
        time.sleep(0.01)
    raise CancelledError("cancelled")


def background_rows(window):
    """Return what the screen shows about each folder."""
    return app_tests.app_module.automatic_rows(window._background)


def banner(page):
    """Return the shown error."""
    return page.findChild(QWidget, "errorBanner").text()


if __name__ == "__main__":
    unittest.main()
