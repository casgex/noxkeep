"""Tests for the new folder dialog."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QObject, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import (
        QApplication,
        QDialog,
        QLabel,
        QLineEdit,
    )
except ImportError as exc:
    raise unittest.SkipTest("PySide6 is missing") from exc

from cloudvault.gui.folder import FolderDialog

app = QApplication.instance() or QApplication([])


def make_dialog(place="", taken=(), check=None):
    """Return a dialog, using a check that allows every name."""
    if check is None:
        check = lambda name: ""
    return FolderDialog(place, taken, check)


def child(dialog, cls, name):
    """Return the child of type ``cls`` with the given object name."""
    for widget in dialog.findChildren(QObject):
        if widget.objectName() == name and isinstance(widget, cls):
            return widget
    raise AssertionError(f"no {cls.__name__} named {name}")


class FolderDialogTests(unittest.TestCase):
    """Check every point of the folder dialog specification."""

    def setUp(self) -> None:
        """Remember the widgets used by each test."""
        self.seen = []

    def collect(self, dialog):
        """Connect a slot recording names and the result at emission."""

        def slot(name):
            """Record ``name`` and the dialog result when it is emitted."""
            self.seen.append((name, dialog.result()))

        dialog.name_chosen.connect(slot)

    def test_title_and_top_label(self) -> None:
        """The title and top-of-vault label are as specified."""
        dialog = make_dialog("")
        self.assertEqual(dialog.windowTitle(), "New folder")
        label = child(dialog, QLabel, "placeLabel")
        self.assertEqual(
            label.text(), "New folder at the top of the vault"
        )
        dialog.reject()

    def test_place_label_escapes_place(self) -> None:
        """The place label quotes and escapes the place."""
        dialog = make_dialog("a\\b\x01")
        label = child(dialog, QLabel, "placeLabel")
        self.assertEqual(
            label.text(), 'New folder in "a\\\\b\\x01"'
        )
        dialog.reject()

    def test_edit_placeholder_focus_and_default_button(self) -> None:
        """The edit has its placeholder and focus; Create is default."""
        dialog = make_dialog("docs")
        dialog.show()
        QTest.qWait(10)
        edit = child(dialog, QLineEdit, "nameEdit")
        self.assertEqual(edit.placeholderText(), "Name")
        self.assertTrue(edit.hasFocus())
        create = child(dialog, QObject, "createButton")
        self.assertTrue(create.isDefault())
        self.assertTrue(
            dialog.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        )
        dialog.reject()

    def test_create_disabled_when_empty(self) -> None:
        """Create is disabled for an empty name and enabled otherwise."""
        dialog = make_dialog()
        create = child(dialog, QObject, "createButton")
        self.assertFalse(create.isEnabled())
        child(dialog, QLineEdit, "nameEdit").setText("x")
        self.assertTrue(create.isEnabled())
        child(dialog, QLineEdit, "nameEdit").setText("")
        self.assertFalse(create.isEnabled())
        dialog.reject()

    def test_back_rejects_without_signal(self) -> None:
        """Back closes with reject() and emits nothing."""
        dialog = make_dialog()
        self.collect(dialog)
        child(dialog, QObject, "backButton").click()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)
        self.assertEqual(self.seen, [])

    def test_escape_rejects_without_signal(self) -> None:
        """Escape closes the dialog without emitting."""
        dialog = make_dialog()
        self.collect(dialog)
        dialog.show()
        QTest.qWait(10)
        results = []
        dialog.finished.connect(results.append)
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        self.assertEqual(results, [0])
        self.assertEqual(self.seen, [])

    def test_success_accepts_first_then_emits_once(self) -> None:
        """A good name is accepted first, then emitted exactly once."""
        dialog = make_dialog()
        self.collect(dialog)
        child(dialog, QLineEdit, "nameEdit").setText("  New One  ")
        child(dialog, QObject, "createButton").click()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        accepted = QDialog.DialogCode.Accepted
        self.assertEqual(self.seen, [("  New One  ", accepted)])

    def test_enter_creates(self) -> None:
        """Enter in the name field creates the folder."""
        dialog = make_dialog()
        self.collect(dialog)
        edit = child(dialog, QLineEdit, "nameEdit")
        dialog.show()
        edit.setText("Via Enter")
        QTest.qWait(10)
        QTest.keyClick(edit, Qt.Key.Key_Return)
        self.assertEqual([name for name, _ in self.seen], ["Via Enter"])

    def _error_case(self, text, taken=(), check=None):
        """Return dialog and banner after creating with ``text``."""
        dialog = make_dialog("", taken, check)
        self.collect(dialog)
        dialog.show()
        QTest.qWait(10)
        child(dialog, QLineEdit, "nameEdit").setText(text)
        child(dialog, QObject, "createButton").click()
        banner = child(dialog, QObject, "errorBanner")
        return dialog, banner

    def test_spaces_error(self) -> None:
        """A name of only spaces asks for a name and stays open."""
        dialog, banner = self._error_case("   ")
        self.assertEqual(banner.text(), "Type a name.")
        self.assertTrue(banner.isVisibleTo(dialog))
        self.assertEqual(dialog.result(), 0)
        self.assertEqual(self.seen, [])
        dialog.reject()

    def test_slash_error(self) -> None:
        """A name with a slash is refused."""
        dialog, banner = self._error_case("a/b")
        self.assertEqual(banner.text(), 'A name cannot have a "/" in it.')
        self.assertEqual(dialog.result(), 0)
        self.assertEqual(self.seen, [])
        dialog.reject()

    def test_taken_error(self) -> None:
        """A name already there is refused."""
        dialog, banner = self._error_case("Old", taken=["Old"])
        self.assertEqual(banner.text(), "This name is already there.")
        self.assertEqual(dialog.result(), 0)
        self.assertEqual(self.seen, [])
        dialog.reject()

    def test_check_error(self) -> None:
        """An error from check() is shown and nothing is emitted."""
        dialog, banner = self._error_case(
            "Bad", check=lambda name: "Not allowed."
        )
        self.assertEqual(banner.text(), "Not allowed.")
        self.assertEqual(dialog.result(), 0)
        self.assertEqual(self.seen, [])
        dialog.reject()

    def test_check_not_called_for_earlier_errors(self) -> None:
        """Earlier checks run before check() is called."""
        calls = []
        dialog, banner = self._error_case(
            "a/b", check=lambda name: calls.append(name) or "x"
        )
        self.assertEqual(calls, [])
        dialog.reject()

    def test_banner_hides_when_text_changes(self) -> None:
        """Changing the text after an error hides the banner."""
        dialog, banner = self._error_case("a/b")
        self.assertTrue(banner.isVisibleTo(dialog))
        child(dialog, QLineEdit, "nameEdit").setText("a/b!")
        self.assertEqual(banner.text(), "")
        self.assertFalse(banner.isVisible())
        dialog.reject()

    def test_no_signal_after_error_then_back(self) -> None:
        """An error followed by Back still emits nothing."""
        dialog, banner = self._error_case("a/b")
        child(dialog, QObject, "backButton").click()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)
        self.assertEqual(self.seen, [])


if __name__ == "__main__":
    unittest.main()
