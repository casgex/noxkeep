"""Tests for the screen to connect a cloud account."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import (
        QApplication,
        QLabel,
        QLineEdit,
        QListWidget,
        QProgressBar,
        QPushButton,
        QStackedWidget,
        QWidget,
    )
    from PySide6.QtTest import QTest
except ImportError as exc:
    raise unittest.SkipTest("PySide6 is missing") from exc

from cloudvault.gui.connect import ConnectPage

app = QApplication.instance() or QApplication([])


def widget(page, cls, name):
    """Return the named child widget, or fail the test."""
    found = page.findChild(cls, name)
    assert found is not None, f"missing {cls.__name__} {name}"
    return found


INTRO = (
    "You sign in to Microsoft in your browser. CloudVault never sees "
    "your password.\n\n"
    "Microsoft asks if rclone may read and change all files in your "
    "OneDrive. rclone is the program that CloudVault uses for the "
    "transfer. CloudVault only uses the folder you choose for the "
    "vault.\n\n"
    "rclone keeps the access in its settings on this computer. You "
    "can take it back at any time in your Microsoft account."
)
DRIVE_TEXT = (
    "Your account has several drives. Take the one called OneDrive, "
    "unless you know that you need another one."
)


class ConnectPageTests(unittest.TestCase):
    """What the screen shows and sends."""

    def setUp(self):
        self.page = ConnectPage()
        self.page.show()

    def tearDown(self):
        self.page.close()

    def views(self):
        return widget(self.page, QStackedWidget, "views")

    def banner(self):
        return widget(self.page, QWidget, "errorBanner")

    def collect(self, name):
        got = []
        getattr(self.page, name).connect(lambda *a: got.append(a))
        return got

    # Initial / choice view

    def test_initial_view_title_and_intro(self):
        self.assertEqual(self.views().currentIndex(), 0)
        self.assertEqual(
            widget(self.page, QLabel, "titleLabel").text(),
            "Connect a cloud account",
        )
        self.assertEqual(
            widget(self.page, QLabel, "introLabel").text(), INTRO)

    def test_initial_banner_hidden(self):
        self.assertTrue(self.banner().isHidden())

    def test_onedrive_and_back_buttons(self):
        self.assertEqual(
            widget(self.page, QPushButton, "onedriveButton").text(),
            "OneDrive")
        self.assertEqual(
            widget(self.page, QPushButton, "backButton").text(), "Back")
        start = self.collect("start_wanted")
        back = self.collect("back_wanted")
        widget(self.page, QPushButton, "onedriveButton").click()
        widget(self.page, QPushButton, "backButton").click()
        self.assertEqual(start, [()])
        self.assertEqual(back, [()])

    def test_waiting_widgets_initial_state(self):
        self.assertEqual(
            widget(self.page, QPushButton, "browserButton").text(),
            "Open the browser again")
        self.assertFalse(
            widget(self.page, QPushButton, "browserButton").isEnabled())
        self.assertEqual(
            widget(self.page, QPushButton, "cancelButton").text(),
            "Cancel")
        bar = widget(self.page, QProgressBar, "busyBar")
        self.assertEqual((bar.minimum(), bar.maximum()), (0, 0))
        self.assertEqual(bar.text(), "")

    def test_drive_widgets_initial_state(self):
        self.assertEqual(
            widget(self.page, QLabel, "driveLabel").text(), DRIVE_TEXT)
        self.assertEqual(
            widget(self.page, QPushButton, "useButton").text(),
            "Use this drive")
        self.assertFalse(
            widget(self.page, QPushButton, "useButton").isEnabled())
        self.assertEqual(
            widget(self.page, QPushButton, "cancelDriveButton").text(),
            "Cancel")

    # show_waiting / show_choice / show_error

    def test_show_waiting(self):
        self.page.show_error("Boom")
        self.page.show_waiting()
        self.assertEqual(self.views().currentIndex(), 1)
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            "Starting the sign-in…")
        self.assertEqual(self.banner().text(), "")
        self.assertFalse(
            widget(self.page, QPushButton, "browserButton").isEnabled())
        self.assertTrue(
            widget(self.page, QPushButton, "cancelButton").isEnabled())

    def test_show_waiting_forgets_address(self):
        self.page.show_waiting()
        self.page.show_url("https://example.test/a")
        self.page.show_waiting()
        got = self.collect("browser_wanted")
        self.page.show_url("https://example.test/a")
        self.assertEqual(got, [("https://example.test/a",)])

    def test_show_choice_keeps_banner_text(self):
        self.page.show_error("Still here")
        self.page.show_choice()
        self.assertEqual(self.views().currentIndex(), 0)
        self.assertEqual(self.banner().text(), "Still here")

    def test_show_error_shows_banner_and_view0(self):
        self.page.show_waiting()
        self.page.show_error("Something failed")
        self.assertEqual(self.views().currentIndex(), 0)
        self.assertEqual(self.banner().text(), "Something failed")
        self.assertFalse(self.banner().isHidden())

    def test_cancel_buttons(self):
        got = self.collect("cancel_wanted")
        widget(self.page, QPushButton, "cancelButton").click()
        widget(self.page, QPushButton, "cancelDriveButton").click()
        self.assertEqual(got, [(), ()])

    # show_url

    def test_show_url_new_address(self):
        self.page.show_waiting()
        got = self.collect("browser_wanted")
        self.page.show_url("https://example.test/signin")
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            "Your browser opens now. Sign in there and agree. "
            "Then come back to this window.")
        self.assertTrue(
            widget(self.page, QPushButton, "browserButton").isEnabled())
        self.assertEqual(got, [("https://example.test/signin",)])

    def test_show_url_duplicate_is_ignored(self):
        self.page.show_waiting()
        self.page.show_url("https://example.test/a")
        got = self.collect("browser_wanted")
        self.page.show_url("https://example.test/a")
        self.page.show_url("https://example.test/a")
        self.assertEqual(got, [])

    def test_show_url_newest_address_and_button(self):
        self.page.show_waiting()
        got = self.collect("browser_wanted")
        self.page.show_url("https://example.test/old")
        self.page.show_url("https://example.test/new")
        widget(self.page, QPushButton, "browserButton").click()
        self.assertEqual(got, [("https://example.test/old",),
                               ("https://example.test/new",),
                               ("https://example.test/new",)])

    def test_show_url_empty_after_address(self):
        self.page.show_waiting()
        self.page.show_url("https://example.test/a")
        got = self.collect("browser_wanted")
        self.page.show_url("")
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            "Signed in. Reading your account…")
        self.assertFalse(
            widget(self.page, QPushButton, "browserButton").isEnabled())
        self.assertEqual(got, [])

    def test_show_url_empty_first_does_nothing(self):
        self.page.show_waiting()
        got = self.collect("browser_wanted")
        self.page.show_url("")
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            "Starting the sign-in…")
        self.assertEqual(got, [])

    # show_drives

    def test_show_drives_fills_list_and_view(self):
        self.page.show_drives([("id-1", "OneDrive"), ("id-2", "Team")])
        self.assertEqual(self.views().currentIndex(), 2)
        lst = widget(self.page, QListWidget, "driveList")
        self.assertEqual(lst.count(), 2)
        self.assertEqual(lst.item(0).text(), "OneDrive")
        self.assertEqual(lst.item(1).text(), "Team")
        self.assertEqual(
            lst.item(0).data(Qt.ItemDataRole.UserRole), "id-1")
        self.assertEqual(
            lst.item(1).data(Qt.ItemDataRole.UserRole), "id-2")

    def test_show_drives_selects_first_onedrive(self):
        self.page.show_drives([("a", "Team"),
                               ("b", "OneDrive Personal"),
                               ("c", "OneDrive")])
        lst = widget(self.page, QListWidget, "driveList")
        self.assertEqual(lst.currentRow(), 1)
        self.assertTrue(
            widget(self.page, QPushButton, "useButton").isEnabled())

    def test_show_drives_selects_exact_onedrive(self):
        self.page.show_drives([("a", "OneDriveBackup"), ("b", "OneDrive")])
        lst = widget(self.page, QListWidget, "driveList")
        self.assertEqual(lst.currentRow(), 1)

    def test_show_drives_no_onedrive_no_selection(self):
        self.page.show_drives([("a", "OneDriveBackup"), ("b", "Team")])
        lst = widget(self.page, QListWidget, "driveList")
        self.assertEqual(lst.currentRow(), -1)
        self.assertFalse(
            widget(self.page, QPushButton, "useButton").isEnabled())

    def test_show_drives_empty(self):
        self.page.show_drives([])
        self.assertEqual(self.views().currentIndex(), 2)
        self.assertEqual(
            widget(self.page, QListWidget, "driveList").count(), 0)
        self.assertFalse(
            widget(self.page, QPushButton, "useButton").isEnabled())

    def test_use_button_emits_id_not_text(self):
        self.page.show_drives([("real-id", "OneDrive")])
        got = self.collect("drive_chosen")
        widget(self.page, QPushButton, "useButton").click()
        self.assertEqual(got, [("real-id",)])

    def test_use_button_after_manual_selection(self):
        self.page.show_drives([("a", "Team"), ("b", "Other")])
        lst = widget(self.page, QListWidget, "driveList")
        lst.setCurrentRow(1)
        self.assertTrue(
            widget(self.page, QPushButton, "useButton").isEnabled())
        got = self.collect("drive_chosen")
        widget(self.page, QPushButton, "useButton").click()
        self.assertEqual(got, [("b",)])

    def test_double_click_row_emits_id(self):
        self.page.show_drives([("a", "Team"), ("b", "OneDrive")])
        lst = widget(self.page, QListWidget, "driveList")
        got = self.collect("drive_chosen")
        pos = lst.visualItemRect(lst.item(1)).center()
        QTest.mouseClick(
            lst.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        QTest.mouseDClick(
            lst.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        self.assertEqual(got, [("b",)])

    def test_drive_text_odd_characters_escaped_id_kept(self):
        raw = "OneDrive <b>\n\u202e"
        self.page.show_drives([("id-9", raw)])
        lst = widget(self.page, QListWidget, "driveList")
        shown = lst.item(0).text()
        self.assertNotEqual(shown, raw)
        self.assertNotIn("\n", shown)
        self.assertNotIn("\u202e", shown)
        self.assertEqual(
            lst.item(0).data(Qt.ItemDataRole.UserRole), "id-9")

    def test_choosing_a_drive_leads_back_to_waiting(self):
        self.page.show_waiting()
        self.page.show_drives([("a", "Team"), ("b", "OneDrive")])
        self.page.set_reading()
        self.assertEqual(self.views().currentIndex(), 1)
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            "Signed in. Reading your account…")
        self.assertTrue(
            widget(self.page, QPushButton, "cancelButton").isEnabled())

    def test_drives_after_a_cancel_are_ignored(self):
        self.page.show_waiting()
        self.page.set_cancelling()
        self.page.show_drives([("a", "OneDrive"), ("b", "Team")])
        self.assertEqual(self.views().currentIndex(), 1)

    def test_address_to_copy(self):
        """It can be copied as it is, and goes away afterwards."""
        edit = widget(self.page, QLineEdit, "addressEdit")
        label = widget(self.page, QLabel, "addressLabel")
        url = "http://127.0.0.1:53682/auth?state=" + "x" * 200
        for end in (
            lambda: self.page.show_url(""),
            self.page.set_cancelling,
            self.page.show_waiting,
        ):
            self.page.show_waiting()
            self.assertTrue(edit.isHidden())
            self.assertTrue(label.isHidden())
            self.page.show_url(url)
            self.assertFalse(edit.isHidden())
            self.assertFalse(label.isHidden())
            self.assertEqual(edit.text(), url)
            self.assertTrue(edit.isReadOnly())
            end()
            self.assertTrue(edit.isHidden())
            self.assertTrue(label.isHidden())
            self.assertEqual(edit.text(), "")

    def test_browser_that_does_not_open_at_first(self):
        text = widget(self.page, QLabel, "waitLabel").text
        self.page.show_waiting()
        self.page.show_url("http://127.0.0.1:53682/auth?state=x")
        self.page.set_browser_opened(False)
        self.assertEqual(text(), "The browser could not be opened.")
        self.page.set_browser_opened(True)
        self.assertIn("Your browser opens now", text())

    # Cancelling / too late

    def test_set_cancelling(self):
        self.page.show_waiting()
        self.page.show_url("https://example.test/a")
        self.page.set_cancelling()
        self.assertEqual(self.views().currentIndex(), 1)
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(), "Cancelling…")
        self.assertFalse(
            widget(self.page, QPushButton, "browserButton").isEnabled())
        self.assertFalse(
            widget(self.page, QPushButton, "cancelButton").isEnabled())

    def test_set_cancelling_freezes_show_url_until_waiting(self):
        self.page.show_waiting()
        self.page.set_cancelling()
        got = self.collect("browser_wanted")
        self.page.show_url("https://example.test/a")
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(), "Cancelling…")
        self.assertEqual(got, [])
        self.page.show_waiting()
        self.page.show_url("https://example.test/a")
        self.assertEqual(got, [("https://example.test/a",)])

    def test_set_too_late(self):
        self.page.show_waiting()
        self.page.show_url("https://example.test/a")
        self.page.set_too_late()
        self.assertEqual(self.views().currentIndex(), 1)
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            "It is too late to cancel. The account is being saved.")
        self.assertFalse(
            widget(self.page, QPushButton, "browserButton").isEnabled())
        self.assertFalse(
            widget(self.page, QPushButton, "cancelButton").isEnabled())

    def test_set_too_late_freezes_show_url_until_waiting(self):
        self.page.show_waiting()
        self.page.set_too_late()
        got = self.collect("browser_wanted")
        self.page.show_url("https://example.test/a")
        self.assertEqual(got, [])
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            "It is too late to cancel. The account is being saved.")
        self.page.show_waiting()
        self.page.show_url("https://example.test/a")
        self.assertEqual(got, [("https://example.test/a",)])


if __name__ == "__main__":
    unittest.main()
