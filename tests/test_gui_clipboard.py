"""Tests for the clipboard that forgets."""

import os
import time
import unittest
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

try:
    from PySide6.QtCore import QMimeData
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from cloudvault.gui.clipboard import CopyState, SecretClipboard
except ImportError as exc:
    raise unittest.SkipTest(f"PySide6 is missing: {exc}") from exc

APP = QApplication.instance() or QApplication([])
HINT = "x-kde-passwordManagerHint"
COPIED, GONE, MAYBE = CopyState.COPIED, CopyState.GONE, CopyState.MAYBE


class SecretClipboardTests(unittest.TestCase):
    """Uses the clipboard of the test, not the one of the desktop."""

    def setUp(self):
        self.assertEqual(APP.platformName(), "offscreen")
        self.board = QApplication.clipboard()
        self.board.setText("before")
        self.states = []

    def make(self, keep_for=60):
        secret = SecretClipboard(keep_for=keep_for)
        secret.changed.connect(self.states.append)
        self.addCleanup(secret.clear)
        return secret

    def wait_until_changed(self):
        end = time.monotonic() + 10
        while self.states[-1:] != [GONE]:
            self.assertLess(time.monotonic(), end, "waited too long")
            QTest.qWait(10)

    def test_nothing_happens_before_copying(self):
        self.make().clear()
        self.assertEqual(self.board.text(), "before")
        self.assertEqual(self.states, [])

    def test_copied_and_marked_as_secret(self):
        self.make().copy("river candle")
        self.assertEqual(self.board.text(), "river candle")
        data = self.board.mimeData()
        self.assertEqual(bytes(data.data(HINT)), b"secret")
        self.assertEqual(self.states, [COPIED])

    def test_stays_for_the_whole_time(self):
        """Also while the computer sleeps, the time goes on."""
        with patch("cloudvault.gui.clipboard._now") as now:
            now.return_value = 1000.0
            secret = self.make(keep_for=0.5)
            secret.copy("river candle")
            now.return_value = 1000.49
            QTest.qWait(200)
            self.assertEqual(self.board.text(), "river candle")
            now.return_value = 1000.5
            self.wait_until_changed()
        self.assertEqual(self.board.text(), "")
        self.assertEqual(self.states, [COPIED, GONE])

    def test_copying_again_starts_the_time_again(self):
        with patch("cloudvault.gui.clipboard._now") as now:
            now.return_value = 1000.0
            secret = self.make(keep_for=0.5)
            secret.copy("river candle")
            now.return_value = 1000.4
            secret.copy("river candle")
            now.return_value = 1000.8
            QTest.qWait(200)
            self.assertEqual(self.board.text(), "river candle")

    def test_clear(self):
        secret = self.make()
        secret.copy("river candle")
        secret.clear()
        secret.clear()
        self.assertEqual(self.board.text(), "")
        self.assertEqual(self.states, [COPIED, GONE])

    def test_what_was_copied_after_it_stays(self):
        picture = QMimeData()
        picture.setData("image/png", b"x")
        for name, end in (
            ("cleared", lambda secret: secret.clear()),
            ("noticed", lambda secret: self.wait_until_changed()),
        ):
            with self.subTest(name):
                self.states.clear()
                secret = self.make()
                secret.copy("river candle")
                self.board.setText("something else")
                end(secret)
                self.assertEqual(self.board.text(), "something else")
                self.assertEqual(self.states, [COPIED, GONE])
        self.states.clear()
        self.make().copy("river candle")
        self.board.setMimeData(picture)
        self.wait_until_changed()
        self.assertTrue(self.board.mimeData().hasFormat("image/png"))

    def test_same_words_from_another_program(self):
        """A phone can send them back; they are cleared all the same."""
        with patch("cloudvault.gui.clipboard._now") as now:
            now.return_value = 1000.0
            secret = self.make(keep_for=0.5)
            secret.copy("river candle")
            self.board.setText("river candle")
            QTest.qWait(200)
            self.assertEqual(self.states, [COPIED])
            self.assertEqual(self.board.text(), "river candle")
            now.return_value = 1000.5
            self.wait_until_changed()
        self.assertEqual(self.board.text(), "")
        self.states.clear()
        secret.copy("river candle")
        self.board.setText("river candle")
        secret.clear()
        self.assertEqual(self.board.text(), "")

    def test_forgets_the_words_at_the_end(self):
        secret = self.make()
        secret.copy("river candle")
        secret.clear()
        self.assertNotIn("river candle", vars(secret).values())
        self.assertFalse(secret._timer.isActive())
        self.board.setText("river candle")
        secret.clear()
        self.assertEqual(self.board.text(), "river candle")

    def test_words_that_cannot_be_cleared_or_seen(self):
        """It says so, and goes on trying."""
        for name, seen in (("refused", "river candle"), ("hidden", None)):
            with self.subTest(name):
                self.states.clear()
                secret = self.make(keep_for=0.1)
                with patch.object(secret, "_seen", return_value=seen):
                    secret.copy("river candle")
                    self.board.setText("other")
                    QTest.qWait(400)
                    self.assertEqual(self.states, [COPIED, MAYBE])
                    self.assertIs(secret.state, MAYBE)
                    self.board.setText("river candle")
                    if seen is None:
                        # What cannot be seen is not cleared blindly.
                        QTest.qWait(100)
                        self.assertEqual(self.board.text(), "river candle")
                self.wait_until_changed()
                self.assertEqual(self.board.text(), "")

    def test_only_the_window_in_use_sees_what_others_copied(self):
        secret = self.make()
        left = QMimeData()  # As Qt has it when another window is in use.
        left.setData("text/plain", b"")
        app = "cloudvault.gui.clipboard.QGuiApplication"
        for name, change in (
            ("empty", self.board.clear),
            ("left over", lambda: self.board.setMimeData(left)),
            ("text", lambda: self.board.setText("other")),
        ):
            with (
                self.subTest(name),
                patch(f"{app}.platformName", return_value="wayland"),
                patch(f"{app}.focusWindow", return_value=None),
            ):
                change()
                self.assertIsNone(secret._seen())
        with (
            patch(f"{app}.platformName", return_value="wayland"),
            patch(f"{app}.focusWindow", return_value=object()),
        ):
            self.assertEqual(secret._seen(), "other")
            self.board.clear()
            self.assertEqual(secret._seen(), "")

    def test_same_words_with_a_line_end(self):
        secret = self.make(keep_for=0.1)
        secret.copy("river candle")
        self.board.setText("river\ncandle\n")
        self.wait_until_changed()
        self.assertEqual(self.board.text(), "")

    def test_slow_program(self):
        """Its text is not known, and the window must not hang all the time."""

        class Slow(QMimeData):
            asked = 0

            def hasText(self):
                return True

            def text(self):
                self.asked += 1
                now.return_value += 2
                return ""

        slow = Slow()
        with patch("cloudvault.gui.clipboard._now") as now:
            now.return_value = 1000.0
            secret = self.make(keep_for=0.1)
            secret.copy("river candle")
            with patch.object(secret, "_is_ours", return_value=False), \
                    patch.object(self.board, "mimeData", return_value=slow), \
                    patch("cloudvault.gui.clipboard.QGuiApplication."
                          "clipboard", return_value=self.board):
                QTest.qWait(200)
                self.assertEqual(slow.asked, 1)
                self.assertEqual(self.states, [COPIED, MAYBE])
                now.return_value += 31
                QTest.qWait(200)
                self.assertEqual(slow.asked, 2)


if __name__ == "__main__":
    unittest.main()
