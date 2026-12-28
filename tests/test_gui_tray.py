"""Tests for the icon next to the clock and for starting at login."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import tests.test_gui_background as background_tests  # Skips without Qt.

import socket
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QCheckBox,
    QMessageBox,
    QPushButton,
    QSystemTrayIcon,
    QTreeWidget,
    QTreeWidgetItem,
)

import cloudvault.gui.app as app_module
import cloudvault.gui.tray as tray_module
from cloudvault.errors import RemoteError
from cloudvault.gui import theme
from cloudvault.gui.app import _Others
from cloudvault.gui.menu import add_login, login_path
from cloudvault.gui.single import Single
from cloudvault.gui.start import CodePage, UnlockPage
from cloudvault.gui.transfer import ProgressPage
from cloudvault.gui.tray import Tray

APP = background_tests.app_tests.APP


class TrayTestCase(background_tests.BackgroundTools):
    """A window with an icon that the desktop shows."""

    def setUp(self):
        super().setUp()
        patcher = patch.object(tray_module, "_is_there", return_value=True)
        self.there = patcher.start()
        self.addCleanup(patcher.stop)

    def with_tray(self, window):
        """Give ``window`` an icon and count how often it is gone."""
        tray = Tray(theme.app_icon(), window)
        window.set_tray(tray)
        self.gone = Mock()
        window.gone.connect(self.gone)
        return tray

    def started(self, *folders):
        """Return window and icon after the first automatic upload."""
        window = self.chosen(*folders)
        tray = self.with_tray(window)
        self.rest(window)
        return window, tray

    def answer(self, window, text):
        """Press a button of the open question."""
        (box,) = window.findChildren(QMessageBox)
        (button,) = (
            b for b in box.findChildren(QPushButton) if b.text() == text
        )
        button.click()
        APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)


class Closing(TrayTestCase):
    """Closing the window with and without automatic uploads."""

    def test_uploads_go_on_without_a_window(self):
        window, tray = self.started()
        window.close()
        self.assertFalse(window.isVisible())
        self.assertIsNone(window.vault)
        self.assertIsNone(window.entries)
        self.gone.assert_not_called()
        self.assertTrue(tray.icon.isVisible())
        self.write_file(self.docs / "new", b"new")
        self.again(window)
        self.assertIn("docs/new", self.paths())
        tray.open_entry.trigger()
        self.assertTrue(window.isVisible())
        self.assertIsInstance(window.page, UnlockPage)

    def test_said_only_once(self):
        window, tray = self.started()
        for _ in range(2):
            window.close()
            self.assertFalse(window.isVisible())
            window.appear()
        self.notified.assert_called_once()
        self.assertNotIn("docs", str(self.notified.call_args))

    def test_ends_without_automatic_uploads(self):
        window = self.unlocked()
        tray = self.with_tray(window)
        self.assertIsNone(tray.icon)
        window.close()
        self.gone.assert_called_once()

    def test_ends_without_a_place_for_the_icon(self):
        self.there.return_value = False
        window, tray = self.started()
        self.assertIsNone(tray.icon)
        window.close()
        self.gone.assert_called_once()

    def test_ends_when_the_place_is_gone(self):
        window, tray = self.started()
        self.there.return_value = False
        window.close()
        self.gone.assert_called_once()

    def test_place_that_comes_later(self):
        self.there.return_value = False
        with patch.object(tray_module, "_AGAIN_SECONDS", 0.02):
            window, tray = self.started()
            self.assertIsNone(tray.icon)
            self.there.return_value = True
            self.wait(lambda: tray.icon is not None)
        self.assertTrue(tray.icon.isVisible())
        self.assertFalse(tray._timer.isActive())

    def test_quit_entry(self):
        for hidden in (False, True):
            with self.subTest(hidden=hidden):
                window, tray = self.started()
                if hidden:
                    window.close()
                tray.quit_entry.trigger()
                self.wait(lambda: self.gone.called)
                self.assertFalse(window.isVisible())
                self.assertFalse(tray.icon.isVisible())
                self.assertFalse(window._background.active)

    def test_quit_entry_asks_during_work_and_can_be_taken_back(self):
        window, tray = self.started()
        started, go_on = self.block()
        window.close()
        window.appear()
        window._start(
            "Working", lambda _control: (started.set(), go_on.wait(20)),
            lambda _task: window.show_start(),
        )
        self.wait(started.is_set)
        self.assertIsInstance(window.page, ProgressPage)
        tray.quit_entry.trigger()
        self.answer(window, "Back")
        go_on.set()
        self.wait(lambda: window.task is None)
        window.close()
        self.gone.assert_not_called()
        self.assertFalse(window.isVisible())

    def test_quit_entry_after_the_work(self):
        window, tray = self.started()
        started, go_on = self.block()
        window._start(
            "Working", lambda _control: (started.set(), go_on.wait(20)),
            lambda _task: window.show_files(),
        )
        self.wait(started.is_set)
        tray.quit_entry.trigger()
        self.answer(window, "Cancel and close")
        go_on.set()
        self.wait(lambda: self.gone.called)

    def test_unfinished_question_does_not_stay(self):
        """The work ends while the question of "Quit" is open."""
        window, tray = self.started()
        started, go_on = self.block()
        window._start(
            "Working", lambda _control: (started.set(), go_on.wait(20)),
            lambda _task: window.show_files(),
        )
        self.wait(started.is_set)
        tray.quit_entry.trigger()
        go_on.set()
        self.wait(lambda: window.task is None)
        window.close()
        self.gone.assert_not_called()

    def test_code_that_is_not_confirmed_is_asked_first(self):
        window, tray = self.started()
        window._show_code("word " * 25)
        self.assertIsInstance(window.page, CodePage)
        window.close()
        self.assertTrue(window.isVisible())
        self.gone.assert_not_called()
        self.answer(window, "Back")
        tray.quit_entry.trigger()
        self.answer(window, "Back")
        window.show_files()
        # The wish to quit was taken back.
        window.close()
        self.assertFalse(window.isVisible())
        self.gone.assert_not_called()

    def test_quitting_closes_an_open_question(self):
        window, tray = self.started()
        window._show(window._files)
        action = Mock()
        window._ask("Delete it?", "Delete", action)
        box = window._question
        with patch.object(
            type(window._background), "busy", property(lambda _s: True)
        ):
            tray.quit_entry.trigger()
            self.assertTrue(window._ending)
            self.assertFalse(box.isVisible())
            window._start("Working", action, action)
            self.assertIsNone(window.task)
        action.assert_not_called()

    def test_coming_back_while_the_work_ends(self):
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                window, tray = self.started()
                started, go_on = self.block()
                window._start(
                    "", lambda _control: (started.set(), go_on.wait(20)),
                    lambda _task: window.show_files(),
                )
                self.wait(started.is_set)
                window.close()
                self.assertTrue(window._closing)
                if cancelled:
                    window.task.control.cancel()
                self.assertEqual(window.appear(), not cancelled)
                go_on.set()
                self.wait(lambda: window.task is None)
                self.assertEqual(window.isVisible(), not cancelled)

    def block(self):
        """Return two events to hold a piece of work."""
        go_on = threading.Event()
        self.addCleanup(go_on.set)
        return threading.Event(), go_on


class Icon(TrayTestCase):
    """What the icon shows."""

    def test_texts_have_no_names(self):
        window, tray = self.started()
        self.assertIn("Last automatic upload", tray.status_entry.text())
        window._background.error = OSError(5, "bad", "/home/x/secret")
        window._background.changed.emit()
        self.assertEqual(
            tray.status_entry.text(), "The automatic uploads have a problem."
        )
        window._background.error = RemoteError("secret")
        window._background.changed.emit()
        self.assertIn("It is tried again", tray.status_entry.text())
        for text in (tray.status_entry.text(), tray.icon.toolTip()):
            self.assertNotIn("secret", text)

    def test_problem_changes_the_picture(self):
        window, tray = self.started()
        self.assertEqual(tray._look, "quiet")
        self.damage(self.docs)
        for number in range(30):
            self.write_file(self.docs / f"m{number}", b"1")
        self.again(window)
        for path in self.docs.iterdir():
            path.write_bytes(b"damaged")
        self.again(window)
        self.assertEqual(tray._look, "problem")
        self.assertIn("Many files have changed", tray.status_entry.text())
        self.assertNotIn("docs", tray.icon.toolTip())

    def test_upload_now(self):
        window, tray = self.started()
        self.write_file(self.docs / "later", b"later")
        tray.now_entry.trigger()
        self.assertFalse(tray.now_entry.isEnabled())
        self.assertEqual(tray._look, "busy")
        self.rest(window)
        self.assertTrue(tray.now_entry.isEnabled())
        self.assertIn("docs/later", self.paths())

    def test_click(self):
        window, tray = self.started()
        window.close()
        tray.icon.activated.emit(QSystemTrayIcon.ActivationReason.Context)
        self.assertFalse(window.isVisible())
        tray.icon.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
        self.assertTrue(window.isVisible())

    def test_click_after_sleep_does_not_keep_the_vault_open(self):
        for minimised in (False, True):
            with self.subTest(minimised=minimised):
                window, tray = self.started()
                window._lock_timer.stop()
                if minimised:
                    window.showMinimized()
                later = app_module._now() + 8 * 3600
                with patch.object(app_module, "_now", return_value=later):
                    tray.open_entry.trigger()
                self.assertIsNone(window.vault)
                self.assertTrue(window.isVisible())
                self.assertIsInstance(window.page, UnlockPage)

    def test_gone_after_the_last_folder_is_removed(self):
        window, tray = self.started()
        window.show_automatic()
        window.page.remove_wanted.emit(self.docs)
        self.wait(lambda: not tray.icon.isVisible())
        window.close()
        self.wait(lambda: self.gone.called)


class Login(TrayTestCase):
    """The choice to start at login."""

    def box(self, window):
        """Return the box on the screen with the folders."""
        window.show_automatic()
        return window.page.findChild(QCheckBox, "loginBox")

    def test_on_and_off(self):
        window = self.unlocked()
        box = self.box(window)
        self.assertFalse(box.isChecked())
        self.assertFalse(login_path().exists())
        self.assertTrue(login_path().is_relative_to(self.root))
        box.click()
        self.assertTrue(box.isChecked())
        text = login_path().read_text()
        self.assertIn(f'--vault "{self.vault_dir}"', text)
        window.show_files()
        self.assertTrue(self.box(window).isChecked())
        self.box(window).click()
        self.assertFalse(login_path().exists())
        self.assertFalse(self.box(window).isChecked())

    def test_usual_folder_needs_no_option(self):
        window = self.unlocked()
        with patch.object(
            app_module, "_usual_folder", return_value=self.vault_dir
        ):
            self.box(window).click()
        self.assertNotIn("--vault", login_path().read_text())

    def test_another_vault_is_not_replaced_silently(self):
        add_login(self.root / "other")
        before = login_path().read_text()
        window = self.unlocked()
        for text, on in (("Back", False), ("Replace", True)):
            box = self.box(window)
            self.assertFalse(box.isChecked())
            box.click()
            self.assertEqual(login_path().read_text(), before)
            self.answer(window, text)
            self.assertEqual(box.isChecked(), on)
            self.assertEqual(login_path().read_text() == before, not on)

    def test_file_of_another_program(self):
        login_path().parent.mkdir(parents=True)
        login_path().write_text("[Desktop Entry]\n")
        window = self.unlocked()
        box = self.box(window)
        box.click()
        self.assertFalse(box.isChecked())
        self.assertIn("nother program", window.page.errorBanner.text())
        self.assertEqual(login_path().read_text(), "[Desktop Entry]\n")


class Again(TrayTestCase):
    """Starting CloudVault a second time."""

    def second(self, folder):
        """Return a process that starts the window for ``folder``."""
        code = (
            "import sys; from pathlib import Path\n"
            "from cloudvault.gui.single import Single\n"
            "print(Single(Path(sys.argv[1])).claim('tok', 3))"
        )
        return subprocess.Popen(
            [sys.executable, "-B", "-c", code, str(folder)],
            stdout=subprocess.PIPE, text=True,
            cwd=Path(__file__).parents[1],
        )

    def outcome(self, process):
        """Let the window work until ``process`` has ended."""
        self.wait(lambda: process.poll() is not None)
        with process.stdout:
            return process.stdout.read().strip()

    def answering(self, window):
        """Let ``window`` answer other programs."""
        Path(os.environ["XDG_RUNTIME_DIR"]).mkdir()
        single = Single(self.vault_dir)
        self.assertTrue(single.claim())
        self.assertIsInstance(single.listener, socket.socket)
        others = _Others(window, single)
        self.addCleanup(others.end)
        return others

    def test_shows_the_hidden_window(self):
        window, _tray = self.started()
        self.answering(window)
        window.close()
        with patch.dict(os.environ):
            self.assertEqual(
                self.outcome(self.second(self.vault_dir)), "False"
            )
            self.assertEqual(os.environ["XDG_ACTIVATION_TOKEN"], "tok")
        self.assertTrue(window.isVisible())
        # Opening the window does not open the vault.
        self.assertIsInstance(window.page, UnlockPage)
        self.assertIsNone(window.vault)

    def test_shows_a_minimised_window(self):
        window, _tray = self.started()
        for state in (
            Qt.WindowState.WindowNoState, Qt.WindowState.WindowMaximized
        ):
            window.setWindowState(state | Qt.WindowState.WindowMinimized)
            self.assertTrue(window.appear())
            self.assertEqual(window.windowState(), state)

    def test_another_vault(self):
        window, _tray = self.started()
        self.answering(window)
        other = self.root / "other"
        self.assertEqual(self.outcome(self.second(other)), "True")
        window.use_folder(other)
        with patch.dict(os.environ):
            self.assertEqual(self.outcome(self.second(other)), "False")
        self.assertEqual(self.outcome(self.second(self.vault_dir)), "True")

    def test_vault_that_another_window_has(self):
        window, _tray = self.started()
        self.answering(window)
        window.lock()
        other = self.root / "other"
        theirs = Single(other)
        self.assertTrue(theirs.claim())
        self.addCleanup(theirs.release)
        shown = Mock(return_value=True)
        stop = threading.Event()

        def answer():
            while not stop.is_set():
                theirs.answer(shown)
                stop.wait(0.01)

        thread = threading.Thread(target=answer)
        thread.start()
        try:
            window.use_folder(other)
        finally:
            stop.set()
            thread.join()
        shown.assert_called_once()
        self.assertEqual(window.folder, self.vault_dir)
        self.assertTrue(window._background.active)
        self.assertIn(
            "open in another window",
            window.page.error_banner.text(),
        )
        with patch.dict(os.environ):
            self.assertEqual(
                self.outcome(self.second(self.vault_dir)), "False"
            )

    def test_ending_window_is_not_shown(self):
        window, _tray = self.started()
        others = self.answering(window)
        window.quit()
        process = self.second(self.vault_dir)
        QTest.qWait(500)
        self.assertFalse(window.isVisible())
        self.assertIsNone(process.poll())
        others.end()
        self.assertEqual(self.outcome(process), "True")


class LooksTestCase(unittest.TestCase):
    """The theme itself."""

    def setUp(self):
        self.style = APP.style().objectName()
        self.palette = APP.palette()

    def tearDown(self):
        APP.setStyleSheet("")
        APP.setPalette(self.palette)
        theme._animated = False

    def test_animations_can_be_off(self):
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            for text, wanted in (
                ("", True),
                ("[KDE]\nAnimationDurationFactor=0.5\n", True),
                ("[KDE]\nAnimationDurationFactor=0\n", False),
                ("[KDE]\nAnimationDurationFactor=nonsense\n", True),
            ):
                Path(folder, "kdeglobals").write_text(text)
                with (
                    self.subTest(text=text),
                    patch.dict(os.environ, XDG_CONFIG_HOME=folder),
                ):
                    self.assertEqual(theme._kde_animated(), wanted)

    def test_every_sign_can_be_drawn(self):
        for name in theme._SIGNS:
            picture = theme.sign_icon(name).pixmap(32, 32).toImage()
            drawn = any(
                picture.pixelColor(x, y).alpha()
                for x in range(picture.width())
                for y in range(picture.height())
            )
            self.assertTrue(drawn, name)

    def test_text_can_be_read(self):
        """Contrast as in WCAG 2, at least 4.5 to 1."""
        def light(color):
            parts = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            r, g, b = (
                p / 12.92 if p <= 0.04045 else ((p + 0.055) / 1.055) ** 2.4
                for p in parts
            )
            return 0.2126 * r + 0.7152 * g + 0.0722 * b

        for front, back in (
            (theme.TEXT, theme.PANEL), (theme.TEXT, theme.SELECTED),
            (theme.DIM, theme.PANEL), (theme.CYAN, theme.PANEL),
            (theme.RED, theme.PANEL), (theme.BLACK, theme.YELLOW),
            (theme.BLACK, theme.CYAN), (theme.BLACK, theme.RED),
        ):
            one, two = sorted((light(front), light(back)))
            self.assertGreater((two + 0.05) / (one + 0.05), 4.5,
                               (front, back))

    def test_names_keep_their_letters(self):
        from cloudvault.gui.transfer import UploadPage
        from PySide6.QtGui import QFont
        from PySide6.QtWidgets import QLabel

        for into, capitals in (("", True), ("Docs", False)):
            page = UploadPage(set(), into)
            font = page.findChild(QLabel, "titleLabel").font()
            self.assertEqual(
                font.capitalization() == QFont.Capitalization.AllUppercase,
                capitals,
            )

    def test_no_movement_when_it_is_off(self):
        from cloudvault.gui.neon import NeonBar, NeonButton

        for on in (False, True):
            theme._animated = on
            bar = NeonBar()
            bar.setRange(0, 0)
            bar.show()
            self.addCleanup(bar.close)
            bar.grab()
            self.assertEqual(bar._timer.isActive(), on)
            button = NeonButton("Go", "upload")
            button.show()
            self.addCleanup(button.close)
            QTest.mouseMove(button)
            APP.sendEvent(button, enter_event())
            running = button._motion.State.Running
            self.assertEqual(button._motion.state() == running, on)
            button.grab()
        bar.setRange(0, 5)
        bar.grab()
        self.assertFalse(bar._timer.isActive())

    def test_place_of_the_keyboard_is_seen(self):
        theme.use(APP)
        view = QTreeWidget()
        for name in "abc":
            view.addTopLevelItem(QTreeWidgetItem([name]))
        view.setSelectionMode(view.SelectionMode.ExtendedSelection)
        view.show()
        self.addCleanup(view.close)
        view.activateWindow()
        view.setFocus()
        self.assertTrue(QTest.qWaitForWindowActive(view))
        view.setCurrentItem(view.topLevelItem(0))
        before = view.grab().toImage()
        QTest.keyClick(
            view, Qt.Key.Key_Down, Qt.KeyboardModifier.ControlModifier
        )
        self.assertNotEqual(view.grab().toImage(), before)

    def test_button_works_with_the_keyboard(self):
        from cloudvault.gui.neon import NeonButton

        button = NeonButton("Go")
        pressed = Mock()
        button.clicked.connect(pressed)
        button.show()
        self.addCleanup(button.close)
        QTest.keyClick(button, Qt.Key.Key_Space)
        pressed.assert_called_once()


def enter_event():
    """Return the event of a pointer that comes to a widget."""
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QEnterEvent

    place = QPointF(5, 5)
    return QEnterEvent(place, place, place)


if __name__ == "__main__":
    unittest.main()
