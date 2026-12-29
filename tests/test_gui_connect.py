"""Tests for the screen to connect a cloud account."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QPoint, Qt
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

from noxkeep.gui import connect
from noxkeep.gui.connect import API_PAGE, ID_PAGE, IDS_PAGE, ConnectPage

app = QApplication.instance() or QApplication([])


def widget(page, cls, name):
    """Return the named child widget, or fail the test."""
    found = page.findChild(cls, name)
    assert found is not None, f"missing {cls.__name__} {name}"
    return found


INTRO = (
    "You sign in with your browser. Noxkeep never sees your password."
)
ONEDRIVE_LABEL = (
    "Quick: just sign in. Microsoft calls Noxkeep's helper \"rclone\"."
)
GOOGLE_LABEL = (
    "Takes longer: you first make an ID at Google, step by step."
)
GOOGLE_WAIT_TEXT = (
    "Your browser opens now. Sign in there and agree. Then come "
    "back to this window.\n\n"
    "If Google shows an error instead, press Cancel and check the "
    "client ID."
)
DRIVE_TEXT = (
    "Your account has several drives. Take the one called OneDrive, "
    "unless you know that you need another one."
)
RENEW_TEXT = (
    "The sign-in to your cloud account {account} has ended. "
    "Your files in the cloud are still there.\n\n"
    "Sign in again with the same account as before. "
    "Your browser opens for this; Noxkeep never sees "
    "your password.\n\n"
    "Only the access is renewed. Nothing else in the "
    "settings of rclone changes."
)
RENEW_WAIT_TEXT = (
    "Your browser opens now. Sign in there and agree. "
    "Then come back to this window.\n\n"
    "If an error appears there instead, press Cancel. "
    "If Google says that the client was deleted, "
    "restore it first in the Google Cloud console."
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

    def step2(self, client_id="abc", client_secret="xyz"):
        """Go through step 1 of Google."""
        widget(self.page, QPushButton, "googleButton").click()
        widget(self.page, QLineEdit, "clientIdEdit").setText(client_id)
        widget(self.page, QLineEdit, "clientSecretEdit").setText(client_secret)
        widget(self.page, QPushButton, "nextButton").click()

    def guide(self, name):
        """Return the text of a guide, which is around its button."""
        return "\n".join(
            widget(self.page, QLabel, f"{name}{part}").text()
            for part in ("Label", "StepsLabel"))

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

    def test_banner_is_outside_views(self):
        self.assertFalse(self.views().isAncestorOf(self.banner()))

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

    def test_view0_google_button_and_labels(self):
        self.assertEqual(
            widget(self.page, QPushButton, "googleButton").text(),
            "Google Drive")
        self.assertEqual(
            widget(self.page, QLabel, "onedriveLabel").text(),
            ONEDRIVE_LABEL)
        self.assertEqual(
            widget(self.page, QLabel, "googleLabel").text(), GOOGLE_LABEL)

    def test_google_button_shows_view3(self):
        widget(self.page, QPushButton, "googleButton").click()
        self.assertEqual(self.views().currentIndex(), 3)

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

    # View 3: step 1 of Google

    def test_view3_texts(self):
        widget(self.page, QPushButton, "googleButton").click()
        self.assertEqual(self.views().currentIndex(), 3)
        self.assertEqual(self.guide("id"), connect.NEW_ID)
        self.assertEqual(
            widget(self.page, QPushButton, "idPageButton").text(),
            "Open Google's page")
        self.assertEqual(
            widget(self.page, QPushButton, "nextButton").text(), "Next")
        self.assertEqual(
            widget(self.page, QPushButton, "idBackButton").text(),
            "Back")

    def test_existing_vault_needs_its_own_id(self):
        """With a new ID, rclone would not see the vault."""
        self.page.close()
        self.page = ConnectPage(existing=True)
        got = self.collect("page_wanted")
        widget(self.page, QPushButton, "googleButton").click()
        text = self.guide("id")
        self.assertEqual(text, connect.OLD_ID)
        self.assertIn("Use the ID that made the vault", text)
        self.assertNotIn("new project", text)
        widget(self.page, QPushButton, "idPageButton").click()
        self.assertEqual(got, [(IDS_PAGE,)])
        self.assertEqual(
            widget(self.page, QLineEdit, "idAddressEdit").text(), IDS_PAGE)

    def test_page_opens_right_below_step_1(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                self.page.close()
                self.page = ConnectPage(existing=existing)
                self.page.resize(900, 620)
                self.page.show()
                self.step2()
                for name, view, last in (
                    ("id", 3, "clientIdEdit"), ("api", 4, "signInButton")
                ):
                    self.views().setCurrentIndex(view)
                    QApplication.processEvents()
                    self.assertIn(
                        "\n1. Open Google's page",
                        widget(self.page, QLabel, f"{name}Label").text())
                    tops = [
                        self.page.findChild(QWidget, found).mapTo(
                            self.page, QPoint(0, 0)).y()
                        for found in (
                            f"{name}Label", f"{name}PageButton",
                            f"{name}AddressEdit", f"{name}StepsLabel", last)
                    ]
                    self.assertEqual(tops, sorted(set(tops)))

    def test_back_is_at_the_bottom_away_from_the_choices(self):
        self.page.resize(900, 620)
        self.step2()
        for view, back, above in (
            (0, "backButton", "googleLabel"),
            (3, "idBackButton", "nextButton"),
            (4, "apiBackButton", "signInButton"),
            (5, "renewBackButton", "renewButton"),
        ):
            with self.subTest(view=view):
                self.views().setCurrentIndex(view)
                QApplication.processEvents()
                top, bottom = (
                    found.mapTo(self.page, QPoint(0, edge)).y()
                    for found, edge in (
                        (self.page.findChild(QWidget, back), 0),
                        (self.page.findChild(QWidget, back),
                         self.page.findChild(QWidget, back).height()),
                    )
                )
                other = self.page.findChild(QWidget, above)
                end = other.mapTo(self.page, QPoint(0, other.height())).y()
                self.assertGreater(top - end, 24)
                self.assertLess(self.page.height() - bottom, 40)

    def test_texts_name_the_buttons_of_google(self):
        for text, words in (
            (connect.NEW_ID, ("Desktop app", "Continue", "Never delete")),
            (connect.OLD_ID, ("Add secret",)),
            (connect.API, ("Enable", "already")),
        ):
            for word in words:
                self.assertIn(word, text)
            for line in text.splitlines():
                self.assertNotIn("  ", line)

    def test_id_page_button_sends_id_page(self):
        got = self.collect("page_wanted")
        widget(self.page, QPushButton, "googleButton").click()
        widget(self.page, QPushButton, "idPageButton").click()
        self.assertEqual(got, [(ID_PAGE,)])

    def test_id_address_edit_is_read_only_and_shows_id_page(self):
        widget(self.page, QPushButton, "googleButton").click()
        edit = widget(self.page, QLineEdit, "idAddressEdit")
        self.assertEqual(edit.text(), ID_PAGE)
        self.assertTrue(edit.isReadOnly())
        self.assertEqual(edit.cursorPosition(), 0)

    def test_client_secret_echo_is_password(self):
        widget(self.page, QPushButton, "googleButton").click()
        edit = widget(self.page, QLineEdit, "clientSecretEdit")
        self.assertEqual(
            edit.echoMode(), QLineEdit.EchoMode.Password)

    def test_next_enabled_only_with_non_white_space(self):
        widget(self.page, QPushButton, "googleButton").click()
        id_edit = widget(self.page, QLineEdit, "clientIdEdit")
        secret_edit = widget(self.page, QLineEdit, "clientSecretEdit")
        next_button = widget(self.page, QPushButton, "nextButton")
        id_edit.setText("")
        secret_edit.setText("")
        self.assertFalse(next_button.isEnabled())
        id_edit.setText("abc")
        self.assertFalse(next_button.isEnabled())
        secret_edit.setText("   ")
        self.assertFalse(next_button.isEnabled())
        id_edit.setText("   ")
        secret_edit.setText("xyz")
        self.assertFalse(next_button.isEnabled())
        id_edit.setText("abc")
        self.assertTrue(next_button.isEnabled())
        id_edit.setText("  abc  ")
        secret_edit.setText("\txyz\n")
        self.assertTrue(next_button.isEnabled())
        id_edit.setText("")
        self.assertFalse(next_button.isEnabled())
        id_edit.setText("abc")
        secret_edit.setText("")
        self.assertFalse(next_button.isEnabled())

    def test_next_button_shows_view4(self):
        self.step2()
        self.assertEqual(self.views().currentIndex(), 4)

    def test_id_back_shows_view0_and_keeps_fields(self):
        widget(self.page, QPushButton, "googleButton").click()
        widget(self.page, QLineEdit, "clientIdEdit").setText("keep-id")
        widget(self.page, QLineEdit, "clientSecretEdit").setText(
            "keep-secret")
        widget(self.page, QPushButton, "idBackButton").click()
        self.assertEqual(self.views().currentIndex(), 0)
        widget(self.page, QPushButton, "googleButton").click()
        self.assertEqual(self.views().currentIndex(), 3)
        self.assertEqual(
            widget(self.page, QLineEdit, "clientIdEdit").text(),
            "keep-id")
        self.assertEqual(
            widget(self.page, QLineEdit, "clientSecretEdit").text(),
            "keep-secret")

    def test_enter_in_id_field_shows_view4(self):
        widget(self.page, QPushButton, "googleButton").click()
        id_edit = widget(self.page, QLineEdit, "clientIdEdit")
        widget(self.page, QLineEdit, "clientSecretEdit").setText("xyz")
        id_edit.setText("abc")
        QTest.keyClick(id_edit, Qt.Key.Key_Return)
        self.assertEqual(self.views().currentIndex(), 4)

    def test_enter_in_secret_field_shows_view4(self):
        widget(self.page, QPushButton, "googleButton").click()
        widget(self.page, QLineEdit, "clientIdEdit").setText("abc")
        secret_edit = widget(self.page, QLineEdit, "clientSecretEdit")
        secret_edit.setText("xyz")
        QTest.keyClick(secret_edit, Qt.Key.Key_Enter)
        self.assertEqual(self.views().currentIndex(), 4)

    def test_enter_in_field_does_nothing_while_next_disabled(self):
        widget(self.page, QPushButton, "googleButton").click()
        id_edit = widget(self.page, QLineEdit, "clientIdEdit")
        secret_edit = widget(self.page, QLineEdit, "clientSecretEdit")
        QTest.keyClick(id_edit, Qt.Key.Key_Return)
        self.assertEqual(self.views().currentIndex(), 3)
        id_edit.setText("abc")
        secret_edit.setText("   ")
        QTest.keyClick(secret_edit, Qt.Key.Key_Enter)
        self.assertEqual(self.views().currentIndex(), 3)

    # View 4: step 2 of Google

    def test_view4_texts(self):
        self.step2()
        self.assertEqual(self.views().currentIndex(), 4)
        self.assertEqual(self.guide("api"), connect.API)
        self.assertEqual(
            widget(self.page, QPushButton, "apiPageButton").text(),
            "Open Google's page")
        self.assertEqual(
            widget(self.page, QPushButton, "signInButton").text(),
            "Sign in")
        self.assertEqual(
            widget(self.page, QPushButton, "apiBackButton").text(),
            "Back")

    def test_api_page_button_sends_api_page(self):
        got = self.collect("page_wanted")
        self.step2()
        widget(self.page, QPushButton, "apiPageButton").click()
        self.assertEqual(got, [(API_PAGE,)])

    def test_api_address_edit_is_read_only_and_shows_api_page(self):
        self.step2()
        edit = widget(self.page, QLineEdit, "apiAddressEdit")
        self.assertEqual(edit.text(), API_PAGE)
        self.assertTrue(edit.isReadOnly())
        self.assertEqual(edit.cursorPosition(), 0)

    def test_api_back_shows_view3_and_keeps_fields(self):
        self.step2("keep-id", "keep-secret")
        widget(self.page, QPushButton, "apiBackButton").click()
        self.assertEqual(self.views().currentIndex(), 3)
        self.assertEqual(
            widget(self.page, QLineEdit, "clientIdEdit").text(),
            "keep-id")
        self.assertEqual(
            widget(self.page, QLineEdit, "clientSecretEdit").text(),
            "keep-secret")

    def test_fields_keep_texts_round_trip(self):
        self.step2("round-id", "round-secret")
        widget(self.page, QPushButton, "apiBackButton").click()
        widget(self.page, QPushButton, "idBackButton").click()
        widget(self.page, QPushButton, "googleButton").click()
        self.assertEqual(self.views().currentIndex(), 3)
        self.assertEqual(
            widget(self.page, QLineEdit, "clientIdEdit").text(),
            "round-id")
        self.assertEqual(
            widget(self.page, QLineEdit, "clientSecretEdit").text(),
            "round-secret")
        self.assertTrue(
            widget(self.page, QPushButton, "nextButton").isEnabled())

    def test_sign_in_sends_stripped_texts(self):
        got = self.collect("google_wanted")
        self.step2("  id-123\t", "\n secret-xyz  ")
        widget(self.page, QPushButton, "signInButton").click()
        self.assertEqual(got, [("id-123", "secret-xyz")])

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

    def test_show_waiting_clears_banner_after_problem(self):
        self.page.show_problem("Please wait")
        self.assertEqual(self.banner().text(), "Please wait")
        self.page.show_waiting()
        self.assertEqual(self.banner().text(), "")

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

    def test_show_choice_after_onedrive_goes_to_view0(self):
        widget(self.page, QPushButton, "onedriveButton").click()
        self.page.show_problem("Still here")
        self.page.show_choice()
        self.assertEqual(self.views().currentIndex(), 0)
        self.assertEqual(self.banner().text(), "Still here")

    def test_show_choice_after_google_goes_to_view4(self):
        self.step2("keep-id", "keep-secret")
        widget(self.page, QPushButton, "signInButton").click()
        self.page.show_problem("Still here")
        self.page.show_choice()
        self.assertEqual(self.views().currentIndex(), 4)
        self.assertEqual(self.banner().text(), "Still here")
        self.assertEqual(
            widget(self.page, QLineEdit, "clientIdEdit").text(),
            "keep-id")
        self.assertEqual(
            widget(self.page, QLineEdit, "clientSecretEdit").text(),
            "keep-secret")

    def test_show_choice_after_google_via_show_waiting(self):
        self.step2()
        widget(self.page, QPushButton, "signInButton").click()
        self.page.show_waiting()
        self.page.show_choice()
        self.assertEqual(self.views().currentIndex(), 4)

    def test_show_error_after_onedrive_goes_to_view0(self):
        widget(self.page, QPushButton, "onedriveButton").click()
        self.page.show_waiting()
        self.page.show_error("OneDrive failed")
        self.assertEqual(self.views().currentIndex(), 0)
        self.assertEqual(self.banner().text(), "OneDrive failed")

    def test_show_error_after_google_goes_to_view4(self):
        self.step2("keep-id", "keep-secret")
        widget(self.page, QPushButton, "signInButton").click()
        self.page.show_error("Google failed")
        self.assertEqual(self.views().currentIndex(), 4)
        self.assertEqual(self.banner().text(), "Google failed")
        self.assertFalse(self.banner().isHidden())
        self.assertEqual(
            widget(self.page, QLineEdit, "clientIdEdit").text(),
            "keep-id")
        self.assertEqual(
            widget(self.page, QLineEdit, "clientSecretEdit").text(),
            "keep-secret")

    def test_show_choice_switches_between_google_and_onedrive(self):
        self.step2()
        widget(self.page, QPushButton, "signInButton").click()
        self.page.show_choice()
        self.assertEqual(self.views().currentIndex(), 4)
        widget(self.page, QPushButton, "apiBackButton").click()
        widget(self.page, QPushButton, "idBackButton").click()
        widget(self.page, QPushButton, "onedriveButton").click()
        self.page.show_choice()
        self.assertEqual(self.views().currentIndex(), 0)
        widget(self.page, QPushButton, "googleButton").click()
        widget(self.page, QPushButton, "nextButton").click()
        widget(self.page, QPushButton, "signInButton").click()
        self.page.show_choice()
        self.assertEqual(self.views().currentIndex(), 4)

    def test_show_error_switches_between_google_and_onedrive(self):
        self.step2()
        widget(self.page, QPushButton, "signInButton").click()
        self.page.show_error("First")
        self.assertEqual(self.views().currentIndex(), 4)
        widget(self.page, QPushButton, "apiBackButton").click()
        widget(self.page, QPushButton, "idBackButton").click()
        widget(self.page, QPushButton, "onedriveButton").click()
        self.page.show_error("Second")
        self.assertEqual(self.views().currentIndex(), 0)
        self.assertEqual(self.banner().text(), "Second")
        widget(self.page, QPushButton, "googleButton").click()
        widget(self.page, QPushButton, "nextButton").click()
        widget(self.page, QPushButton, "signInButton").click()
        self.page.show_error("Third")
        self.assertEqual(self.views().currentIndex(), 4)
        self.assertEqual(self.banner().text(), "Third")

    def test_show_problem_does_not_change_view(self):
        self.page.show_problem("In view 0")
        self.assertEqual(self.views().currentIndex(), 0)
        self.assertEqual(self.banner().text(), "In view 0")
        widget(self.page, QPushButton, "googleButton").click()
        self.page.show_problem("In view 3")
        self.assertEqual(self.views().currentIndex(), 3)
        self.assertEqual(self.banner().text(), "In view 3")
        self.assertFalse(self.banner().isHidden())
        widget(self.page, QLineEdit, "clientIdEdit").setText("abc")
        widget(self.page, QLineEdit, "clientSecretEdit").setText("xyz")
        widget(self.page, QPushButton, "nextButton").click()
        self.page.show_problem("In view 4")
        self.assertEqual(self.views().currentIndex(), 4)
        self.assertEqual(self.banner().text(), "In view 4")
        self.assertFalse(self.banner().isHidden())
        self.page.show_waiting()
        self.page.show_problem("In view 1")
        self.assertEqual(self.views().currentIndex(), 1)
        self.assertEqual(self.banner().text(), "In view 1")

    # Banner cleared by buttons

    def test_google_button_clears_banner(self):
        self.page.show_problem("Clear me")
        widget(self.page, QPushButton, "googleButton").click()
        self.assertEqual(self.banner().text(), "")

    def test_id_page_button_clears_banner(self):
        widget(self.page, QPushButton, "googleButton").click()
        self.page.show_problem("Clear me")
        widget(self.page, QPushButton, "idPageButton").click()
        self.assertEqual(self.banner().text(), "")

    def test_next_button_clears_banner(self):
        widget(self.page, QPushButton, "googleButton").click()
        widget(self.page, QLineEdit, "clientIdEdit").setText("abc")
        widget(self.page, QLineEdit, "clientSecretEdit").setText("xyz")
        self.page.show_problem("Clear me")
        widget(self.page, QPushButton, "nextButton").click()
        self.assertEqual(self.banner().text(), "")

    def test_id_back_button_clears_banner(self):
        widget(self.page, QPushButton, "googleButton").click()
        self.page.show_problem("Clear me")
        widget(self.page, QPushButton, "idBackButton").click()
        self.assertEqual(self.banner().text(), "")

    def test_api_page_button_clears_banner(self):
        self.step2()
        self.page.show_problem("Clear me")
        widget(self.page, QPushButton, "apiPageButton").click()
        self.assertEqual(self.banner().text(), "")

    def test_api_back_button_clears_banner(self):
        self.step2()
        self.page.show_problem("Clear me")
        widget(self.page, QPushButton, "apiBackButton").click()
        self.assertEqual(self.banner().text(), "")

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

    def test_set_browser_opened_true_during_onedrive_sign_in(self):
        widget(self.page, QPushButton, "onedriveButton").click()
        self.page.show_waiting()
        self.page.show_url("https://example.test/signin")
        self.page.set_browser_opened(True)
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            "Your browser opens now. Sign in there and agree. "
            "Then come back to this window.")
        self.page.set_browser_opened(False)
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            "The browser could not be opened.")
        self.page.set_browser_opened(True)
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            "Your browser opens now. Sign in there and agree. "
            "Then come back to this window.")

    def test_set_browser_opened_true_during_google_sign_in(self):
        self.step2()
        widget(self.page, QPushButton, "signInButton").click()
        self.page.show_waiting()
        self.page.show_url("https://example.test/signin")
        self.page.set_browser_opened(True)
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            GOOGLE_WAIT_TEXT)
        self.page.set_browser_opened(False)
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            "The browser could not be opened.")
        self.page.set_browser_opened(True)
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            GOOGLE_WAIT_TEXT)

    def test_set_browser_opened_follows_last_sign_in(self):
        self.step2()
        widget(self.page, QPushButton, "signInButton").click()
        self.page.show_waiting()
        self.page.show_url("https://example.test/signin")
        self.page.set_browser_opened(True)
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            GOOGLE_WAIT_TEXT)
        self.page.show_choice()
        widget(self.page, QPushButton, "apiBackButton").click()
        widget(self.page, QPushButton, "idBackButton").click()
        widget(self.page, QPushButton, "onedriveButton").click()
        self.page.show_waiting()
        self.page.show_url("https://example.test/signin")
        self.page.set_browser_opened(True)
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            "Your browser opens now. Sign in there and agree. "
            "Then come back to this window.")
        self.page.show_choice()
        widget(self.page, QPushButton, "googleButton").click()
        widget(self.page, QPushButton, "nextButton").click()
        widget(self.page, QPushButton, "signInButton").click()
        self.page.show_waiting()
        self.page.show_url("https://example.test/signin")
        self.page.set_browser_opened(True)
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            GOOGLE_WAIT_TEXT)

    # View 5: sign in again

    def test_show_renewal_view_title_text_and_buttons(self):
        self.assertEqual(self.views().count(), 6)
        self.page.show_renewal("alice@example.test")
        self.assertEqual(self.views().currentIndex(), 5)
        self.assertEqual(
            widget(self.page, QLabel, "titleLabel").text(),
            "Sign in again")
        self.assertEqual(
            widget(self.page, QLabel, "renewLabel").text(),
            RENEW_TEXT.format(account="alice@example.test"))
        self.assertEqual(
            widget(self.page, QPushButton, "renewButton").text(),
            "Sign in again")
        self.assertEqual(
            widget(self.page, QPushButton, "renewBackButton").text(),
            "Back")

    def test_show_import_sign_in(self):
        self.page.show_import_sign_in()
        self.assertEqual(self.views().currentIndex(), 5)
        self.assertEqual(self.page.title.text(), "Import from Google Drive")
        self.assertIn(
            "This access can only read", self.page.renew_label.text()
        )
        self.assertEqual(self.page.renew_button.text(), "Sign in")
        sent = []
        self.page.renew_wanted.connect(lambda: sent.append("sign in"))
        self.page.back_wanted.connect(lambda: sent.append("back"))
        self.page.renew_button.click()
        self.page.show_waiting()
        self.page.show_url("https://example.test/signin")
        self.assertEqual(self.page.wait_label.text(), RENEW_WAIT_TEXT)
        self.page.show_error("No")
        self.assertEqual(self.views().currentIndex(), 5)
        self.page.renew_back_button.click()
        self.assertEqual(sent, ["sign in", "back"])

    def test_show_renewal_keeps_banner_text(self):
        self.page.show_problem("Still here")
        self.page.show_renewal("bob@example.test")
        self.assertEqual(self.views().currentIndex(), 5)
        self.assertEqual(self.banner().text(), "Still here")

    def test_show_renewal_account_with_bold_markup_shown_as_is(self):
        self.page.show_renewal("a<b>z")
        text = widget(self.page, QLabel, "renewLabel").text()
        self.assertIn("a<b>z", text)
        self.assertEqual(text, RENEW_TEXT.format(account="a<b>z"))

    def test_show_renewal_escapes_the_account(self):
        self.page.show_renewal("a\u202eb")
        self.assertNotIn(
            "\u202e", widget(self.page, QLabel, "renewLabel").text())

    def test_show_renewal_empty_account(self):
        self.page.show_renewal("")
        self.assertEqual(self.views().currentIndex(), 5)
        self.assertEqual(
            widget(self.page, QLabel, "renewLabel").text(),
            RENEW_TEXT.format(account=""))

    def test_renew_button_sends_once_and_clears_banner(self):
        got = self.collect("renew_wanted")
        self.page.show_renewal("alice@example.test")
        self.page.show_problem("Clear me")
        widget(self.page, QPushButton, "renewButton").click()
        self.assertEqual(got, [()])
        self.assertEqual(self.banner().text(), "")

    def test_renew_back_button_sends_back_wanted(self):
        renew = self.collect("renew_wanted")
        back = self.collect("back_wanted")
        self.page.show_renewal("alice@example.test")
        widget(self.page, QPushButton, "renewBackButton").click()
        self.assertEqual(renew, [])
        self.assertEqual(back, [()])

    def test_show_choice_after_renew_button_goes_to_view5(self):
        self.page.show_renewal("alice@example.test")
        widget(self.page, QPushButton, "renewButton").click()
        self.page.show_problem("Still here")
        self.page.show_choice()
        self.assertEqual(self.views().currentIndex(), 5)
        self.assertEqual(self.banner().text(), "Still here")

    def test_show_error_after_renew_button_goes_to_view5(self):
        self.page.show_renewal("alice@example.test")
        widget(self.page, QPushButton, "renewButton").click()
        self.page.show_error("Renewal failed")
        self.assertEqual(self.views().currentIndex(), 5)
        self.assertEqual(self.banner().text(), "Renewal failed")
        self.assertFalse(self.banner().isHidden())

    def test_show_choice_onedrive_then_google_then_renewal(self):
        widget(self.page, QPushButton, "onedriveButton").click()
        self.page.show_choice()
        self.assertEqual(self.views().currentIndex(), 0)
        self.step2()
        widget(self.page, QPushButton, "signInButton").click()
        self.page.show_choice()
        self.assertEqual(self.views().currentIndex(), 4)
        self.page.show_renewal("alice@example.test")
        widget(self.page, QPushButton, "renewButton").click()
        self.page.show_choice()
        self.assertEqual(self.views().currentIndex(), 5)

    def test_show_error_onedrive_then_google_then_renewal(self):
        widget(self.page, QPushButton, "onedriveButton").click()
        self.page.show_error("OneDrive failed")
        self.assertEqual(self.views().currentIndex(), 0)
        self.assertEqual(self.banner().text(), "OneDrive failed")
        self.step2()
        widget(self.page, QPushButton, "signInButton").click()
        self.page.show_error("Google failed")
        self.assertEqual(self.views().currentIndex(), 4)
        self.assertEqual(self.banner().text(), "Google failed")
        self.page.show_renewal("alice@example.test")
        widget(self.page, QPushButton, "renewButton").click()
        self.page.show_error("Renewal failed")
        self.assertEqual(self.views().currentIndex(), 5)
        self.assertEqual(self.banner().text(), "Renewal failed")

    def test_set_browser_opened_after_renew_button(self):
        self.page.show_renewal("alice@example.test")
        widget(self.page, QPushButton, "renewButton").click()
        self.page.show_waiting()
        self.page.show_url("https://example.test/signin")
        self.page.set_browser_opened(True)
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            RENEW_WAIT_TEXT)
        self.page.set_browser_opened(False)
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            "The browser could not be opened.")
        self.page.set_browser_opened(True)
        self.assertEqual(
            widget(self.page, QLabel, "waitLabel").text(),
            RENEW_WAIT_TEXT)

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
