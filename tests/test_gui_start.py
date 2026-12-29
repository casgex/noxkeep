import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import (
        QAbstractButton,
        QApplication,
        QCheckBox,
        QComboBox,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QPushButton,
        QVBoxLayout,
        QWidget,
    )
    from PySide6.QtTest import QTest
except ImportError as exc:
    import unittest

    raise unittest.SkipTest("PySide6 is missing") from exc

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import noxkeep.gui.start as start_module
from noxkeep.gui.clipboard import CopyState
from noxkeep.gui.start import (
    CODE_INFO_TEXT,
    COPY_HINT,
    COPY_NOTES,
    CodePage,
    CodeView,
    RevealPage,
    SetupPage,
    StartPage,
    UnlockPage,
)

app = QApplication.instance() or QApplication([])
COPIED = "Copied for one minute. Paste it into your password manager now."


def setUpModule():
    """Never look at the vault of whoever runs the tests."""
    home = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(home.cleanup)
    patcher = patch.dict(os.environ, {"HOME": home.name})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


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
        self.assertEqual(title.text(), "Welcome to Noxkeep")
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

    def test_usual_folder_is_not_shown(self):
        with patch.object(
            start_module, "usual_folder", lambda: Path("/vault")
        ):
            pages = [
                StartPage(Path("/vault")),
                SetupPage(Path("/vault"), False),
                SetupPage(Path("/vault"), True),
            ]
        for page in pages:
            page.show()
            self.assertFalse(
                widget(page, QWidget, "folderLabel").isVisible()
            )
            page.close()
        self.assertTrue(
            widget(self.page, QWidget, "folderLabel").isVisible()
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

    def test_shows_the_cloud_and_not_the_folder(self):
        page = UnlockPage(Path("/v<b>"))
        try:
            label = widget(page, QLabel, "cloudLabel")
            self.assertEqual(label.text(), "Stored in: …")
            page.show_cloud("Google Drive")
            self.assertEqual(label.text(), "Stored in: Google Drive")
            self.assertEqual(
                label.toolTip(), "<qt>Vault folder: /v&lt;b&gt;</qt>"
            )
            for other in page.findChildren(QLabel):
                self.assertNotIn("/v<b>", other.text())
        finally:
            page.close()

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
        self.assertIn("The name of a connected account", hint)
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
            "for example gdrive:noxkeep"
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
            ("gdrive:noxkeep", True),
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
        page.set_targets(["gdrive:noxkeep"])
        got = []
        page.submitted.connect(lambda *a: got.append(a[0]))
        self.fill(page, target="")
        box = widget(page, QComboBox, "targetBox")
        # Qt completes only in a field that has the focus.
        page.show()
        page.activateWindow()
        box.setFocus()
        self.assertTrue(QTest.qWaitForWindowActive(page))
        for typed in ("gdrive:cloud", "GDrive:Noxkeep"):
            box.lineEdit().clear()
            # The box has the focus and hands the keys to its field.
            QTest.keyClicks(box, typed)
            QTest.keyClick(box, Qt.Key.Key_Return)
        self.assertEqual(got, ["gdrive:cloud", "GDrive:Noxkeep"])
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

    def test_recover_offers_the_old_place_too(self):
        both = ["mine:noxkeep", "mine:cloudvault"]
        for recover, places in ((True, both), (False, both[:1])):
            with self.subTest(recover=recover):
                page = self.make(recover)
                box = widget(page, QComboBox, "targetBox")
                page.set_targets(["mine:noxkeep"])
                self.assertEqual(
                    [box.itemText(i) for i in range(box.count())], places
                )
                box.clear()
                page.use_account("mine")
                self.assertEqual(
                    [box.itemText(i) for i in range(box.count())], places
                )
                self.assertEqual(box.currentText(), "mine:noxkeep")

    def test_remove_needs_an_account_of_the_list(self):
        page = self.make(False)
        remove = widget(page, QPushButton, "removeButton")
        page.set_targets(["one:noxkeep", "two:noxkeep"])
        for text, name in (
            ("", ""),
            ("one", ""),
            ("three:noxkeep", ""),
            ("/one:noxkeep", ""),
            ("one:noxkeep", "one"),
            (" two:other", "two"),
        ):
            with self.subTest(text):
                got = []
                page.target_box.setCurrentText(text)
                page.remove_wanted.connect(got.append)
                self.assertEqual(remove.isEnabled(), bool(name))
                remove.click()
                self.assertEqual(got, [name] if name else [])
                page.remove_wanted.disconnect(got.append)
        page.set_busy(True)
        self.assertFalse(remove.isEnabled())

    def test_forget_account(self):
        page = self.make(True)
        page.set_targets(["one:noxkeep", "one2:noxkeep"])
        page.use_account("one")
        page.forget_account("one")
        box = page.target_box
        self.assertEqual(
            [box.itemText(i) for i in range(box.count())],
            ["one2:noxkeep", "one2:cloudvault"],
        )
        self.assertEqual(box.currentText(), "")
        self.assertIn("one was removed", page.note_banner.text())
        self.assertFalse(
            widget(page, QPushButton, "removeButton").isEnabled()
        )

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

    def test_code_hint_and_show_box_only_for_recover(self):
        page = self.make(True)
        hint = widget(page, QLabel, "codeHint")
        self.assertEqual(hint.text(), "")
        box = widget(page, QCheckBox, "showCodeBox")
        self.assertEqual(box.text(), "Show what I type")
        self.assertFalse(box.isChecked())
        plain = self.make(False)
        self.assertIsNone(plain.findChild(QLabel, "codeHint"))
        self.assertIsNone(plain.findChild(QCheckBox, "showCodeBox"))

    def test_show_code_box_toggles_echo_mode(self):
        page = self.make(True)
        edit = widget(page, QLineEdit, "codeEdit")
        box = widget(page, QCheckBox, "showCodeBox")
        self.assertEqual(edit.echoMode(), QLineEdit.EchoMode.Password)
        box.setChecked(True)
        self.assertEqual(edit.echoMode(), QLineEdit.EchoMode.Normal)
        box.setChecked(False)
        self.assertEqual(edit.echoMode(), QLineEdit.EchoMode.Password)
        box.click()
        self.assertEqual(edit.echoMode(), QLineEdit.EchoMode.Normal)
        box.click()
        self.assertEqual(edit.echoMode(), QLineEdit.EchoMode.Password)

    def set_hint(self, page, text):
        """Type text in codeEdit and return the hint shown."""
        widget(page, QLineEdit, "codeEdit").setText(text)
        return widget(page, QLabel, "codeHint").text()

    def test_code_hint_counts_finished_words(self):
        page = self.make(True)
        cases = (
            ("", ""),
            ("abandon amount ", "2 of 25 words"),
            ("abandon amount li", "2 of 25 words"),
            (
                "1. Abandon, 2. AMOUNT\n3. liar ",
                "3 of 25 words",
            ),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(self.set_hint(page, text), expected)

    def test_code_hint_ignores_old_style_code(self):
        page = self.make(True)
        old = (
            "ABCD-EFGH-IJKL-MNOP-QRST-UVWX-YZ23-4567-"
            "ABCD-EFGH-IJKL-MNOP-QRST-UVWX"
        )
        self.assertEqual(self.set_hint(page, old), "")

    def test_code_hint_reports_first_unknown_word(self):
        page = self.make(True)
        cases = (
            (
                "abandon amount rivr ",
                "Word 3 is not on the list.",
            ),
            (
                "abandon rivr amount liar",
                "Word 2 is not on the list.",
            ),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(self.set_hint(page, text), expected)

    def test_code_hint_full_and_extra_words(self):
        page = self.make(True)
        code = (
            "abandon amount liar amount expire adjust "
            "cage candy arch gather drum bullet absurd "
            "math era live bid rhythm alien crouch "
            "range attend journey true fashion"
        )
        self.assertEqual(self.set_hint(page, code), "25 of 25 words")
        self.assertEqual(
            self.set_hint(page, code + " zebra"), "26 of 25 words"
        )

    def test_code_hint_never_echoes_typed_words(self):
        page = self.make(True)
        for text in (
            "abandon amount ",
            "abandon amount rivr ",
            "abandon rivr amount liar",
            "1. Abandon, 2. AMOUNT\n3. liar ",
            "zebra xxxx",
        ):
            with self.subTest(text=text):
                hint = self.set_hint(page, text)
                for word in (
                    "abandon", "amount", "rivr", "liar", "zebra", "xxxx"
                ):
                    self.assertNotIn(word, hint.lower())

    def test_forget_secrets_clears_code_and_hint(self):
        page = self.make(True)
        edit = widget(page, QLineEdit, "codeEdit")
        box = widget(page, QCheckBox, "showCodeBox")
        self.assertEqual(
            self.set_hint(page, "abandon amount "), "2 of 25 words"
        )
        box.setChecked(True)
        page.forget_secrets()
        self.assertEqual(edit.text(), "")
        self.assertEqual(widget(page, QLabel, "codeHint").text(), "")
        self.assertFalse(box.isChecked())

    def test_forgotten_code_does_not_come_back(self):
        """Neither with Ctrl+Z nor by showing the field."""
        for ticked in (False, True):
            with self.subTest(ticked=ticked):
                page = self.make(True)
                page.show()
                box = widget(page, QCheckBox, "showCodeBox")
                box.setChecked(ticked)
                edit = widget(page, QLineEdit, "codeEdit")
                QTest.keyClicks(edit, "abandon amount")
                self.assertEqual(edit.text(), "abandon amount")
                page.forget_secrets()
                box.setChecked(True)
                QTest.keyClick(
                    edit, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier
                )
                self.assertEqual(edit.text(), "")

    def test_keyboards_must_not_learn_the_code(self):
        page = self.make(True)
        edit = widget(page, QLineEdit, "codeEdit")
        for ticked in (False, True, False):
            widget(page, QCheckBox, "showCodeBox").setChecked(ticked)
            for hint in (
                Qt.InputMethodHint.ImhSensitiveData,
                Qt.InputMethodHint.ImhNoPredictiveText,
            ):
                self.assertTrue(edit.inputMethodHints() & hint)

    def test_busy_disables_show_code_box(self):
        page = self.make(True)
        box = widget(page, QCheckBox, "showCodeBox")
        page.set_busy(True)
        self.assertFalse(box.isEnabled())
        page.set_busy(False)
        self.assertTrue(box.isEnabled())


class CodePageTests(unittest.TestCase):
    CODE = (
        "abandon amount liar amount expire adjust cage candy arch "
        "gather drum bullet absurd math era live bid rhythm alien "
        "crouch range attend journey true fashion"
    )

    def setUp(self):
        self.page = CodePage(self.CODE)
        self.page.show()

    def tearDown(self):
        self.page.close()

    @property
    def words(self):
        """The code as a list of its 25 words."""
        return self.CODE.split()

    def go_step2(self):
        widget(self.page, QPushButton, "writtenButton").click()
        return self.page.asked

    def answer(self, first, second):
        """Put both answers in their fields."""
        widget(self.page, QLineEdit, "firstEdit").setText(first)
        widget(self.page, QLineEdit, "secondEdit").setText(second)

    def expected_tokens(self):
        """Numbered word tokens as shown on the code label."""
        tokens = []
        for number, word in enumerate(self.words, start=1):
            tokens.extend((str(number), word))
        return tokens

    def test_step1_shows_five_lines_of_five_words(self):
        label = widget(self.page, QLabel, "codeLabel")
        lines = label.text().splitlines()
        self.assertEqual(len(lines), 5)
        self.assertEqual(
            lines[0].split(),
            ["1", "abandon", "2", "amount", "3", "liar",
             "4", "amount", "5", "expire"],
        )
        self.assertEqual(
            lines[-1].split(),
            ["21", "range", "22", "attend", "23", "journey",
             "24", "true", "25", "fashion"],
        )
        for line in lines:
            self.assertEqual(len(line.split()), 10)
        self.assertEqual(label.text().split(), self.expected_tokens())
        self.assertEqual(self.page.asked, ())

    def test_code_label_cannot_be_selected(self):
        label = widget(self.page, QLabel, "codeLabel")
        self.assertEqual(
            label.textInteractionFlags(),
            Qt.TextInteractionFlag.NoTextInteraction,
        )
        self.assertFalse(label.isHidden())

    def test_info_label_mentions_25_words_in_order(self):
        self.assertEqual(
            widget(self.page, QLabel, "infoLabel").text(),
            CODE_INFO_TEXT,
        )

    def test_title_and_written_button_text(self):
        self.assertEqual(
            widget(self.page, QLabel, "titleLabel").text(),
            "Save your recovery code",
        )
        self.assertEqual(
            widget(self.page, QPushButton, "writtenButton").text(),
            "I have saved them",
        )

    def test_code_label_is_the_views_label(self):
        self.assertIs(self.page.code_label, self.page.code_view.code_label)
        self.assertIsInstance(self.page.code_view, CodeView)

    def test_info_label_stays_below_the_view(self):
        self.assertGreater(
            widget(self.page, QLabel, "infoLabel").y(),
            self.page.code_view.y(),
        )

    def test_written_hides_words_and_asks_two_words(self):
        asked = self.go_step2()
        label = widget(self.page, QLabel, "codeLabel")
        self.assertEqual(label.text(), "")
        self.assertFalse(label.isVisible())
        self.assertTrue(self.page.code_view.isHidden())
        self.assertEqual(
            widget(self.page, QPushButton, "writtenButton").text(),
            "I have saved them",
        )
        self.assertEqual(len(asked), 2)
        self.assertLess(asked[0], asked[1])
        self.assertTrue(all(0 <= i < 25 for i in asked))
        self.assertEqual(
            widget(self.page, QLabel, "firstLabel").text(),
            f"Word {asked[0] + 1}",
        )
        self.assertEqual(
            widget(self.page, QLabel, "secondLabel").text(),
            f"Word {asked[1] + 1}",
        )
        self.assertIsNotNone(
            self.page.findChild(QLineEdit, "firstEdit")
        )
        self.assertIsNotNone(
            self.page.findChild(QLineEdit, "secondEdit")
        )

    def test_confirm_with_both_right_words(self):
        got = []
        self.page.confirmed.connect(lambda *a: got.append(a))
        asked = self.go_step2()
        self.answer(self.words[asked[0]], self.words[asked[1]])
        widget(self.page, QPushButton, "confirmButton").click()
        self.assertEqual(got, [()])

    def test_confirm_accepts_prefix_capitals_and_spaces(self):
        got = []
        self.page.confirmed.connect(lambda *a: got.append(a))
        asked = self.go_step2()
        first = "  " + self.words[asked[0]][:4].upper() + " "
        second = " " + self.words[asked[1]][:4].upper() + "  "
        self.answer(first, second)
        widget(self.page, QPushButton, "confirmButton").click()
        self.assertEqual(got, [()])

    def test_enter_in_a_field_confirms(self):
        got = []
        self.page.confirmed.connect(lambda *a: got.append(a))
        asked = self.go_step2()
        first = widget(self.page, QLineEdit, "firstEdit")
        second = widget(self.page, QLineEdit, "secondEdit")
        first.setText(self.words[asked[0]])
        second.setText(self.words[asked[1]])
        first.setFocus()
        QTest.keyClick(first, Qt.Key.Key_Return)
        self.assertEqual(got, [()])

    def test_wrong_answers_are_refused(self):
        got = []
        self.page.confirmed.connect(lambda *a: got.append(a))
        asked = self.go_step2()
        right_first = self.words[asked[0]]
        right_second = self.words[asked[1]]
        other = next(
            word for word in self.words
            if word not in (right_first, right_second)
        )
        cases = (
            ("another word", other, right_second),
            ("another second word", right_first, other),
            ("not on the list", "xxxx", right_second),
            ("unknown prefix", right_first, "rivr"),
            ("empty first", "", right_second),
            ("empty second", right_first, ""),
            ("both empty", "", ""),
            ("wrong ending", right_first + "x", right_second),
            ("wrong ending second", right_first, right_second + "s"),
        )
        if right_first != right_second:
            cases += (("swapped", right_second, right_first),)
        for name, first, second in cases:
            with self.subTest(name=name):
                self.answer(first, second)
                widget(self.page, QPushButton, "confirmButton").click()
                self.assertEqual(got, [])
                banner = widget(self.page, QWidget, "errorBanner")
                self.assertFalse(banner.isHidden())
                self.assertEqual(
                    banner.text(),
                    "This does not match. Look at the words you "
                    "saved and try again.",
                )

    def test_again_shows_words_and_clears_asked(self):
        self.go_step2()
        self.assertEqual(
            widget(self.page, QPushButton, "againButton").text(),
            "Show the words again",
        )
        widget(self.page, QPushButton, "againButton").click()
        label = widget(self.page, QLabel, "codeLabel")
        self.assertFalse(label.isHidden())
        self.assertEqual(label.text().split(), self.expected_tokens())
        self.assertEqual(self.page.asked, ())
        asked = self.go_step2()
        self.assertEqual(len(asked), 2)
        self.assertLess(asked[0], asked[1])

    def test_copy_click_forwards_to_page_once(self):
        got = []
        self.page.copy_wanted.connect(lambda *a: got.append(a))
        widget(self.page, QPushButton, "copyButton").click()
        self.assertEqual(got, [()])
        self.assertEqual(
            widget(self.page, QLabel, "codeLabel").text().split(),
            self.expected_tokens(),
        )

    def test_show_copied_is_passed_to_the_view(self):
        self.page.show_copied(CopyState.COPIED)
        self.assertEqual(
            widget(self.page, QLabel, "copyNote").text(),
            COPIED,
        )
        self.page.show_copied(CopyState.GONE)
        self.assertEqual(
            widget(self.page, QLabel, "copyNote").text(),
            "No longer on the clipboard.",
        )

    def test_show_step1_restores_view_after_step2(self):
        self.go_step2()
        self.page._show_step1()
        self.assertFalse(self.page.code_view.isHidden())
        self.assertEqual(
            widget(self.page, QLabel, "codeLabel").text().split(),
            self.expected_tokens(),
        )

    def test_note_stays_true_while_the_words_are_hidden(self):
        note = widget(self.page, QLabel, "copyNote")
        self.page.show_copied(CopyState.COPIED)
        self.go_step2()
        widget(self.page, QPushButton, "againButton").click()
        self.assertEqual(note.text(), COPIED)
        self.go_step2()
        self.page.show_copied(CopyState.GONE)
        widget(self.page, QPushButton, "againButton").click()
        self.assertEqual(note.text(), "No longer on the clipboard.")


class CodeViewTests(unittest.TestCase):
    CODE = CodePageTests.CODE

    def setUp(self):
        self.view = CodeView()
        self.view.show()
        self.addCleanup(self.view.close)

    def test_layout_order_margins_and_children(self):
        layout = self.view.layout()
        self.assertIsInstance(layout, QVBoxLayout)
        margins = layout.contentsMargins()
        self.assertEqual(
            (margins.left(), margins.top(),
             margins.right(), margins.bottom()),
            (0, 0, 0, 0),
        )
        self.assertIs(layout.itemAt(0).widget(), self.view.code_label)
        row = layout.itemAt(1).layout()
        self.assertIsInstance(row, QHBoxLayout)
        self.assertIs(row.itemAt(0).widget(), self.view.copy_button)
        self.assertIs(row.itemAt(1).widget(), self.view.copy_note)
        self.assertEqual(layout.count(), 2)
        self.assertEqual(self.view.copy_button.text(), "Copy")
        self.assertEqual(self.view.copy_note.text(), COPY_HINT)

    def test_code_label_properties_and_warning(self):
        label = self.view.code_label
        self.assertFalse(label.wordWrap())
        self.assertEqual(
            label.textInteractionFlags(),
            Qt.TextInteractionFlag.NoTextInteraction,
        )
        for word in ("password manager", "emails", "chats"):
            self.assertIn(word, COPY_HINT)

    def test_texts_are_short(self):
        """Nobody reads a long warning."""
        self.assertEqual(set(COPY_NOTES), set(CopyState))
        for text in (CODE_INFO_TEXT, COPY_HINT, *COPY_NOTES.values()):
            self.assertLess(len(text), 100)

    def test_show_code_and_forget(self):
        self.assertEqual(self.view.copy_note.text(), COPY_HINT)
        self.view.show_code(self.CODE)
        words = self.view.code_label.text()
        self.assertEqual(len(words.splitlines()), 5)
        self.assertEqual(words.split()[1::2], self.CODE.split())
        self.view.forget()
        self.assertEqual(self.view.code_label.text(), "")

    def test_show_copied_changes_note_both_ways(self):
        self.view.show_copied(CopyState.COPIED)
        self.assertEqual(
            self.view.copy_note.text(),
            COPIED,
        )
        self.view.show_copied(CopyState.GONE)
        self.assertEqual(
            self.view.copy_note.text(),
            "No longer on the clipboard.",
        )

    def test_copy_click_emits_once_without_changing_display(self):
        self.view.show_code(self.CODE)
        shown = self.view.code_label.text()
        got = []
        self.view.copy_wanted.connect(lambda *a: got.append(a))
        self.view.copy_button.click()
        self.assertEqual(got, [()])
        self.assertEqual(self.view.code_label.text(), shown)
        self.assertEqual(self.view.copy_note.text(), COPY_HINT)


class RevealPageTests(unittest.TestCase):
    CODE = CodePageTests.CODE
    def setUp(self):
        self.page = RevealPage()
        self.page.show()
        self.addCleanup(self.page.close)

    def edit(self):
        return widget(self.page, QLineEdit, "passphraseEdit")

    def test_ask_structure_and_hidden_shown_part(self):
        self.assertEqual(
            widget(self.page, QLabel, "titleLabel").text(),
            "Show your recovery code",
        )
        self.assertEqual(
            widget(self.page, QLabel, "askLabel").text(),
            "Type your passphrase. Make sure nobody sees your screen.",
        )
        self.assertEqual(
            self.edit().echoMode(), QLineEdit.EchoMode.Password
        )
        self.assertEqual(self.edit().placeholderText(), "Passphrase")
        self.assertEqual(
            widget(self.page, QPushButton, "backButton").text(), "Back"
        )
        show = widget(self.page, QPushButton, "showButton")
        self.assertEqual(show.text(), "Show")
        self.assertTrue(show.isDefault())
        self.assertFalse(show.isEnabled())
        self.assertTrue(self.page._shown.isHidden())
        self.assertFalse(self.page._ask.isHidden())
        for part in (self.page._ask, self.page._shown):
            self.assertIsInstance(part.layout(), QVBoxLayout)
            m = part.layout().contentsMargins()
            self.assertEqual(
                (m.left(), m.top(), m.right(), m.bottom()), (0, 0, 0, 0)
            )
        self.assertEqual(
            widget(self.page, QLabel, "infoLabel").text(), CODE_INFO_TEXT
        )
        self.assertEqual(
            widget(self.page, QPushButton, "doneButton").text(), "Done"
        )

    def test_show_button_enabled_only_with_text_and_not_busy(self):
        show = widget(self.page, QPushButton, "showButton")
        self.edit().setText("secret")
        self.assertTrue(show.isEnabled())
        self.edit().setText("")
        self.assertFalse(show.isEnabled())
        self.edit().setText("secret")
        self.page.set_busy(True)
        self.assertFalse(show.isEnabled())
        self.page.set_busy(False)
        self.assertTrue(show.isEnabled())

    def test_show_emits_clears_field_and_hides_banner(self):
        banner = widget(self.page, QWidget, "errorBanner")
        self.page.show_error("Wrong passphrase.")
        got = []
        self.page.passphrase_given.connect(lambda *a: got.append(a))
        self.edit().setText("secret")
        widget(self.page, QPushButton, "showButton").click()
        self.assertEqual(got, [("secret",)])
        self.assertEqual(self.edit().text(), "")
        self.assertTrue(banner.isHidden())

    def test_enter_in_field_clicks_show(self):
        got = []
        self.page.passphrase_given.connect(got.append)
        self.edit().setText("secret")
        self.edit().setFocus()
        QTest.keyClick(self.edit(), Qt.Key.Key_Return)
        self.assertEqual(got, ["secret"])
        self.assertEqual(self.edit().text(), "")

    def test_back_and_done_emit_back_wanted(self):
        got = []
        self.page.back_wanted.connect(lambda *a: got.append(a))
        widget(self.page, QPushButton, "backButton").click()
        self.page.show_code(self.CODE)
        widget(self.page, QPushButton, "doneButton").click()
        self.assertEqual(got, [(), ()])

    def test_busy_disables_ask_inputs(self):
        self.edit().setText("secret")
        self.page.set_busy(True)
        self.assertFalse(self.edit().isEnabled())
        self.assertFalse(
            widget(self.page, QPushButton, "showButton").isEnabled()
        )
        self.assertFalse(
            widget(self.page, QPushButton, "backButton").isEnabled()
        )
        self.page.set_busy(False)
        self.assertTrue(self.edit().isEnabled())
        self.assertTrue(
            widget(self.page, QPushButton, "backButton").isEnabled()
        )

    def test_show_error_sets_banner_clears_and_focuses(self):
        self.edit().setText("secret")
        self.page.show_error("Wrong passphrase.")
        banner = widget(self.page, QWidget, "errorBanner")
        self.assertEqual(banner.text(), "Wrong passphrase.")
        self.assertFalse(banner.isHidden())
        self.assertEqual(self.edit().text(), "")
        self.assertIs(self.page.focusWidget(), self.edit())

    def test_show_code_switches_parts_and_focuses_done(self):
        self.page.show_code(self.CODE)
        self.assertTrue(self.page._ask.isHidden())
        self.assertFalse(self.page._shown.isHidden())
        self.assertEqual(
            self.page.code_view.code_label.text().split()[-1], "fashion"
        )
        self.assertEqual(
            self.page.focusWidget(),
            widget(self.page, QPushButton, "doneButton"),
        )

    def test_show_copied_is_passed_to_the_view(self):
        self.page.show_copied(CopyState.COPIED)
        self.assertEqual(
            widget(self.page, QLabel, "copyNote").text(),
            COPIED,
        )
        self.page.show_copied(CopyState.GONE)
        self.assertEqual(
            widget(self.page, QLabel, "copyNote").text(),
            "No longer on the clipboard.",
        )


if __name__ == "__main__":
    unittest.main()
