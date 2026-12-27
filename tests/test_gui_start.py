import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import (
        QAbstractButton,
        QApplication,
        QCheckBox,
        QComboBox,
        QLabel,
        QLineEdit,
        QPushButton,
        QWidget,
    )
    from PySide6.QtTest import QTest
except ImportError as exc:
    import unittest

    raise unittest.SkipTest("PySide6 is missing") from exc

import unittest
from pathlib import Path

from cloudvault.gui.start import (
    CodePage,
    SetupPage,
    StartPage,
    UnlockPage,
)

app = QApplication.instance() or QApplication([])


def widget(page, cls, name):
    """Return the named child widget, or fail the test."""
    found = page.findChild(cls, name)
    assert found is not None, f"missing {cls.__name__} {name}"
    return found


class StartPageTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path("/vault")
        self.page = StartPage(self.folder)
        self.page.show()

    def tearDown(self):
        self.page.close()

    def test_title_and_buttons(self):
        title = widget(self.page, QLabel, "titleLabel")
        self.assertEqual(title.text(), "Welcome to CloudVault")
        self.assertEqual(
            widget(self.page, QPushButton, "createButton").text(),
            "Create a new vault",
        )
        self.assertEqual(
            widget(self.page, QPushButton, "recoverButton").text(),
            "Open an existing vault with its recovery code",
        )
        self.assertEqual(
            widget(self.page, QPushButton, "folderButton").text(),
            "Use another vault folder…",
        )
        self.assertEqual(
            widget(self.page, QWidget, "folderLabel").text(),
            "Vault folder: /vault",
        )

    def test_create_and_recover_signals_once(self):
        got = []
        self.page.create_chosen.connect(
            lambda *a: got.append(("create", a)))
        self.page.recover_chosen.connect(
            lambda *a: got.append(("recover", a)))
        widget(self.page, QPushButton, "createButton").click()
        widget(self.page, QPushButton, "recoverButton").click()
        self.assertEqual(got, [("create", ()), ("recover", ())])

    def test_folder_label_escapes_odd_characters(self):
        folder = Path("/v<b>\n\u202e\udcff")
        page = StartPage(folder)
        try:
            page.show()
            text = widget(page, QWidget, "folderLabel").text()
            self.assertNotIn("\n", text)
            self.assertIn("\\x0a", text)
            self.assertIn("\\u202e", text)
            self.assertIn("\\udcff", text)
            self.assertIn("<b>", text)
            self.assertEqual(
                widget(page, QWidget, "folderLabel").textFormat(),
                Qt.TextFormat.PlainText,
            )
        finally:
            page.close()


class UnlockPageTests(unittest.TestCase):
    def setUp(self):
        self.page = UnlockPage(Path("/vault"))
        self.page.show()
        self.edit = widget(self.page, QLineEdit, "passphraseEdit")
        self.button = widget(self.page, QPushButton, "unlockButton")

    def tearDown(self):
        self.page.close()

    def test_field_and_button_start_disabled(self):
        self.assertEqual(
            self.edit.echoMode(), QLineEdit.EchoMode.Password
        )
        self.assertEqual(self.edit.placeholderText(), "Passphrase")
        self.assertFalse(self.button.isEnabled())
        self.edit.setText("secret")
        self.assertTrue(self.button.isEnabled())

    def test_unlock_sends_clears_and_hides_banner(self):
        banner = widget(self.page, QWidget, "errorBanner")
        self.page.show_error("Wrong passphrase.")
        self.assertFalse(banner.isHidden())
        got = []
        self.page.unlock_wanted.connect(lambda *a: got.append(a))
        self.edit.setText("secret")
        self.button.click()
        self.assertEqual(got, [("secret",)])
        self.assertEqual(self.edit.text(), "")
        self.assertFalse(self.button.isEnabled())
        self.assertTrue(banner.isHidden())

    def test_show_error_clears_field_and_focuses_it(self):
        banner = widget(self.page, QWidget, "errorBanner")
        self.edit.setText("secret")
        self.page.show_error("Wrong passphrase.")
        self.assertEqual(banner.text(), "Wrong passphrase.")
        self.assertEqual(self.edit.text(), "")
        self.assertIs(self.page.focusWidget(), self.edit)

    def test_busy_disables_inputs(self):
        self.edit.setText("secret")
        self.page.set_busy(True)
        self.assertFalse(self.edit.isEnabled())
        self.assertFalse(self.button.isEnabled())
        self.assertFalse(
            widget(self.page, QPushButton, "folderButton").isEnabled()
        )
        self.page.set_busy(False)
        self.assertTrue(self.edit.isEnabled())
        self.assertTrue(self.button.isEnabled())


class ChangedFolderTests(unittest.TestCase):
    def test_changed_folder_from_a_dialog_is_refused(self):
        for page in (StartPage(Path("/v")), UnlockPage(Path("/v"))):
            with self.subTest(page=type(page)):
                got = []
                page.folder_chosen.connect(got.append)
                page._folder_picked("/a/vault\ufffd")
                self.assertEqual(got, [])
                banner = widget(page, QWidget, "errorBanner")
                self.assertFalse(banner.isHidden())
                page._folder_picked("/a/vault")
                self.assertEqual(got, [Path("/a/vault")])
        page = SetupPage(Path("/v"), False)
        page._folder_picked("/a/cloud\ufffd")
        self.assertEqual(page.target_box.currentText(), "")
        self.assertFalse(widget(page, QWidget, "errorBanner").isHidden())


class SetupPageTests(unittest.TestCase):
    def make(self, recover):
        page = SetupPage(Path("/vault"), recover)
        page.show()
        self.addCleanup(page.close)
        return page

    def fill(self, page, target="gdrive:v", code="CODE",
             password="first words"):
        widget(page, QComboBox, "targetBox").setEditText(target)
        if code is not None:
            edit = page.findChild(QLineEdit, "codeEdit")
            if edit is not None:
                edit.setText(code)
        widget(page, QLineEdit, "passphraseEdit").setText(password)
        widget(page, QLineEdit, "repeatEdit").setText(password)

    def test_create_title_no_code_field(self):
        page = self.make(False)
        self.assertEqual(
            widget(page, QLabel, "titleLabel").text(),
            "Create a new vault",
        )
        self.assertIsNone(page.findChild(QLineEdit, "codeEdit"))
        self.assertEqual(
            widget(page, QPushButton, "okButton").text(), "Create vault"
        )
        hint = widget(page, QLabel, "targetHint").text()
        self.assertIn("An account that is set up in rclone", hint)
        self.assertNotIn("same place", hint)
        for name in ("passphraseEdit", "repeatEdit"):
            self.assertEqual(
                widget(page, QLineEdit, name).echoMode(),
                QLineEdit.EchoMode.Password,
            )
        box = widget(page, QComboBox, "targetBox")
        self.assertTrue(box.isEditable())
        self.assertEqual(box.currentText(), "")
        self.assertEqual(
            box.lineEdit().placeholderText(),
            "for example gdrive:cloudvault"
        )

    def test_recover_title_code_field_and_hint(self):
        page = self.make(True)
        self.assertEqual(
            widget(page, QLabel, "titleLabel").text(),
            "Open a vault with its recovery code",
        )
        self.assertIsNotNone(page.findChild(QLineEdit, "codeEdit"))
        self.assertEqual(
            widget(page, QPushButton, "okButton").text(), "Open vault"
        )
        self.assertIn(
            "Use the same place as for the original vault.",
            widget(page, QLabel, "targetHint").text(),
        )

    def test_ok_disabled_until_complete(self):
        page = self.make(True)
        ok = widget(page, QPushButton, "okButton")
        self.assertFalse(ok.isEnabled())
        self.fill(page)
        self.assertTrue(ok.isEnabled())
        widget(page, QLineEdit, "codeEdit").setText("  ")
        self.assertFalse(ok.isEnabled())
        self.fill(page, code="CODE")
        widget(page, QLineEdit, "repeatEdit").setText("different")
        self.assertFalse(ok.isEnabled())
        widget(page, QLineEdit, "repeatEdit").setText("first words")
        widget(page, QComboBox, "targetBox").setEditText("   ")
        self.assertFalse(ok.isEnabled())

    def test_match_label_only_when_repeat_differs(self):
        page = self.make(False)
        label = widget(page, QLabel, "matchLabel")
        self.assertEqual(label.text(), "")
        widget(page, QLineEdit, "passphraseEdit").setText("one")
        self.assertEqual(label.text(), "")
        widget(page, QLineEdit, "repeatEdit").setText("two")
        self.assertEqual(
            label.text(), "The two passphrases are not the same."
        )
        widget(page, QLineEdit, "repeatEdit").setText("one")
        self.assertEqual(label.text(), "")

    def test_submitted_create_strips_target_not_password(self):
        page = self.make(False)
        got = []
        page.submitted.connect(lambda *a: got.append(a))
        self.fill(page, target="  gdrive:v  ", password="  spaced pass  ")
        widget(page, QPushButton, "okButton").click()
        self.assertEqual(
            got, [("gdrive:v", "", "  spaced pass  ")]
        )

    def test_place_without_a_colon_is_refused(self):
        """rclone would take it as a folder on this computer."""
        for target, right in (
            ("gdrive", False),
            ("some/folder", False),
            ("gdrive:", True),
            ("gdrive:cloudvault", True),
            ("/mnt/disk/vault", True),
        ):
            with self.subTest(target=target):
                page = self.make(False)
                got = []
                page.submitted.connect(lambda *a: got.append(a))
                self.fill(page, target=target)
                widget(page, QPushButton, "okButton").click()
                self.assertEqual(len(got), int(right))
                banner = widget(page, QWidget, "errorBanner")
                self.assertEqual(banner.isHidden(), right)

    def test_typed_place_is_not_changed(self):
        page = self.make(False)
        page.set_targets(["gdrive:cloudvault"])
        got = []
        page.submitted.connect(lambda *a: got.append(a[0]))
        self.fill(page, target="")
        box = widget(page, QComboBox, "targetBox")
        # Qt completes only in a field that has the focus.
        page.show()
        page.activateWindow()
        box.setFocus()
        self.assertTrue(QTest.qWaitForWindowActive(page))
        for typed in ("gdrive:cloud", "GDrive:CloudVault"):
            box.lineEdit().clear()
            # The box has the focus and hands the keys to its field.
            QTest.keyClicks(box, typed)
            QTest.keyClick(box, Qt.Key.Key_Return)
        self.assertEqual(got, ["gdrive:cloud", "GDrive:CloudVault"])
        self.assertEqual(box.count(), 1)

    def test_folder_that_ends_with_a_space(self):
        page = self.make(False)
        got = []
        page.submitted.connect(lambda *a: got.append(a[0]))
        self.fill(page)
        page._folder_picked("/mnt/cloud ")
        widget(page, QPushButton, "okButton").click()
        self.assertEqual(got, ["/mnt/cloud "])

    def test_submitted_recover(self):
        page = self.make(True)
        got = []
        page.submitted.connect(lambda *a: got.append(a))
        self.fill(page, target="gdrive:v", code="my code",
                  password="words here")
        widget(page, QPushButton, "okButton").click()
        self.assertEqual(
            got, [("gdrive:v", "my code", "words here")]
        )

    def test_back_signal(self):
        page = self.make(False)
        got = []
        page.back_wanted.connect(lambda *a: got.append(a))
        widget(page, QPushButton, "backButton").click()
        self.assertEqual(got, [()])

    def test_set_targets_keeps_current_text(self):
        page = self.make(False)
        box = widget(page, QComboBox, "targetBox")
        box.setEditText("mine:vault")
        page.set_targets(["other:vault", "third:vault"])
        self.assertEqual(box.currentText(), "mine:vault")
        self.assertIn("other:vault", [box.itemText(i)
                                       for i in range(box.count())])

    def test_show_error_keeps_fields_and_busy_disables(self):
        page = self.make(False)
        self.fill(page)
        banner = widget(page, QWidget, "errorBanner")
        page.show_error("That place is not free.")
        self.assertEqual(banner.text(), "That place is not free.")
        self.assertEqual(
            widget(page, QLineEdit, "passphraseEdit").text(),
            "first words",
        )
        page.set_busy(True)
        self.assertFalse(widget(page, QPushButton, "okButton").isEnabled())
        self.assertFalse(widget(page, QComboBox, "targetBox").isEnabled())
        page.set_busy(False)
        self.assertTrue(widget(page, QPushButton, "okButton").isEnabled())


class CodePageTests(unittest.TestCase):
    CODE = "AAAA-BBBB-CCCC-DDDD-EEEE-FFFF-GGGG-HHHH"

    def setUp(self):
        self.page = CodePage(self.CODE)
        self.page.show()

    def tearDown(self):
        self.page.close()

    def go_step2(self):
        widget(self.page, QPushButton, "writtenButton").click()
        return self.page.asked

    def test_step1_layout_and_asked_empty(self):
        label = widget(self.page, QLabel, "codeLabel")
        self.assertEqual(
            label.text(),
            "AAAA-BBBB-CCCC-DDDD\nEEEE-FFFF-GGGG-HHHH",
        )
        self.assertEqual(self.page.asked, ())
        self.assertEqual(
            label.textInteractionFlags(),
            Qt.TextInteractionFlag.NoTextInteraction,
        )
        self.assertFalse(label.isVisible() is False and label.isHidden())

    def test_step2_hides_and_clears_code_label(self):
        asked = self.go_step2()
        label = widget(self.page, QLabel, "codeLabel")
        self.assertEqual(label.text(), "")
        self.assertTrue(label.isHidden())
        self.assertEqual(len(asked), 2)
        self.assertLess(asked[0], asked[1])
        groups = self.CODE.split("-")
        self.assertTrue(all(0 <= i < len(groups) for i in asked))
        self.assertIsNotNone(
            self.page.findChild(QLineEdit, "firstEdit")
        )
        self.assertIsNotNone(
            self.page.findChild(QLineEdit, "secondEdit")
        )

    def test_wrong_group_refused_then_right_accepted(self):
        got = []
        self.page.confirmed.connect(lambda *a: got.append(a))
        asked = self.go_step2()
        groups = self.CODE.split("-")
        wrong = "XXXX" if groups[asked[0]] != "XXXX" else "YYYY"
        widget(self.page, QLineEdit, "firstEdit").setText(wrong)
        widget(self.page, QLineEdit, "secondEdit").setText(groups[asked[1]])
        widget(self.page, QPushButton, "confirmButton").click()
        self.assertEqual(got, [])
        banner = widget(self.page, QWidget, "errorBanner")
        self.assertFalse(banner.isHidden())
        self.assertEqual(
            banner.text(),
            "This does not match the code. Look at your paper "
            "and try again.",
        )
        first = " " + groups[asked[0]].lower() + " "
        second = groups[asked[1]].lower() + " - "
        widget(self.page, QLineEdit, "firstEdit").setText(first)
        widget(self.page, QLineEdit, "secondEdit").setText(second)
        widget(self.page, QPushButton, "confirmButton").click()
        self.assertEqual(got, [()])

    def test_again_returns_to_step1_and_reasks(self):
        self.go_step2()
        widget(self.page, QPushButton, "againButton").click()
        label = widget(self.page, QLabel, "codeLabel")
        self.assertFalse(label.isHidden())
        self.assertEqual(label.text(),
                         "AAAA-BBBB-CCCC-DDDD\nEEEE-FFFF-GGGG-HHHH")
        self.assertEqual(self.page.asked, ())
        asked = self.go_step2()
        self.assertEqual(len(asked), 2)


if __name__ == "__main__":
    unittest.main()
