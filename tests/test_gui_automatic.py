"""Tests for the automatic uploads screen."""

import html
import os
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QObject, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import (
        QApplication,
        QAbstractItemView,
        QComboBox,
        QFileDialog,
        QHeaderView,
        QLabel,
        QPushButton,
        QTreeWidget,
        QTreeWidgetItem,
    )
except ImportError as exc:
    raise unittest.SkipTest("PySide6 is missing") from exc

from cloudvault._text import escape_text
from cloudvault.gui.automatic import AutomaticPage
from cloudvault.gui.widgets import CHANGED_FOLDER, Banner

app = QApplication.instance() or QApplication([])


def child[T: QObject](widget: QObject, cls: type[T], name: str) -> T:
    """Return the child of type ``cls`` with the given object name."""
    for found in widget.findChildren(QObject):
        if found.objectName() == name and isinstance(found, cls):
            return found
    raise AssertionError(f"no {cls.__name__} named {name}")


def make_page() -> AutomaticPage:
    """Return a new automatic uploads page."""
    return AutomaticPage()


def sample_rows() -> list[tuple[Path, str, bool]]:
    """Return rows with one plain and two upload-anyway folders."""
    return [
        (Path("/data/one"), "Up to date", False),
        (Path("/data/two"), "Needs upload", True),
        (Path("/data/three"), "Up to date", True),
    ]


class AutomaticPageTests(unittest.TestCase):
    """Check every point of the automatic uploads screen."""

    def setUp(self) -> None:
        """Remember the signals seen by each test."""
        self.seen: list[tuple[str, object]] = []

    def collect(self, page: AutomaticPage) -> None:
        """Connect every signal to the recorder."""
        page.back_wanted.connect(self._record_back)
        page.add_wanted.connect(self._record_add)
        page.remove_wanted.connect(self._record_remove)
        page.anyway_wanted.connect(self._record_anyway)
        page.every_chosen.connect(self._record_every)
        page.now_wanted.connect(self._record_now)
        page.details_wanted.connect(self._record_details)

    def _record_back(self) -> None:
        """Record a back signal."""
        self.seen.append(("back", None))

    def _record_add(self, path: Path) -> None:
        """Record an add signal."""
        self.seen.append(("add", path))

    def _record_remove(self, path: Path) -> None:
        """Record a remove signal."""
        self.seen.append(("remove", path))

    def _record_anyway(self, path: Path) -> None:
        """Record an upload-anyway signal."""
        self.seen.append(("anyway", path))

    def _record_every(self, minutes: int) -> None:
        """Record an interval signal."""
        self.seen.append(("every", minutes))

    def _record_now(self) -> None:
        """Record an upload-now signal."""
        self.seen.append(("now", None))

    def _record_details(self) -> None:
        """Record a details signal."""
        self.seen.append(("details", None))

    def shown_page(self) -> AutomaticPage:
        """Return a shown page with signals recorded."""
        page = make_page()
        self.collect(page)
        page.show()
        QTest.qWait(10)
        return page

    def seen_for(self, name: str) -> list[object]:
        """Return the values seen for one signal."""
        return [value for kind, value in self.seen if kind == name]

    def tree(self, page: AutomaticPage) -> QTreeWidget:
        """Return the folders tree of ``page``."""
        return child(page, QTreeWidget, "foldersView")

    def top_item(
        self, page: AutomaticPage, index: int
    ) -> QTreeWidgetItem:
        """Return one top-level row of the folders tree."""
        return self.tree(page).topLevelItem(index)

    def select_row(self, page: AutomaticPage, index: int) -> None:
        """Select one row of the folders tree."""
        self.tree(page).setCurrentItem(self.top_item(page, index))
        QTest.qWait(10)

    def selected_path(self, page: AutomaticPage) -> Path | None:
        """Return the selected folder of ``page``, or None."""
        selected = self.tree(page).selectedItems()
        if not selected:
            return None
        return selected[0].data(0, Qt.ItemDataRole.UserRole)

    def test_initial_layout_and_texts(self) -> None:
        """The title, info, tree and buttons start as specified."""
        page = self.shown_page()
        self.assertEqual(
            child(page, QLabel, "titleLabel").text(),
            "Automatic uploads",
        )
        self.assertEqual(
            child(page, QLabel, "infoLabel").text(),
            "New and changed files are uploaded by themselves. "
            "Deleted files stay in the vault.",
        )
        self.assertEqual(
            child(page, QLabel, "statusLabel").text(), ""
        )
        self.assertFalse(
            child(page, Banner, "errorBanner").isVisible()
        )
        tree = self.tree(page)
        self.assertEqual(
            [tree.headerItem().text(i) for i in range(2)],
            ["Folder", "State"],
        )
        self.assertFalse(tree.rootIsDecorated())
        self.assertEqual(
            tree.selectionMode(),
            QAbstractItemView.SelectionMode.SingleSelection,
        )
        self.assertTrue(tree.alternatingRowColors())
        self.assertEqual(
            tree.textElideMode(), Qt.TextElideMode.ElideMiddle
        )
        self.assertEqual(tree.accessibleName(), "Folders")
        self.assertEqual(
            tree.header().sectionResizeMode(1),
            QHeaderView.ResizeMode.Stretch,
        )
        every = child(page, QComboBox, "everyBox")
        self.assertEqual(every.count(), 3)
        self.assertEqual(
            [every.itemText(i) for i in range(3)],
            ["every 15 minutes", "every hour", "once a day"],
        )
        self.assertEqual(
            [every.itemData(i) for i in range(3)],
            [15, 60, 1440],
        )
        self.assertIs(
            child(page, QLabel, "everyLabel").buddy(), every
        )
        remove = child(page, QPushButton, "removeButton")
        self.assertFalse(remove.isEnabled())
        self.assertFalse(
            child(page, QPushButton, "anywayButton").isVisible()
        )
        now = child(page, QPushButton, "nowButton")
        self.assertFalse(now.isEnabled())
        self.assertFalse(
            child(page, QPushButton, "detailsButton").isVisible()
        )

    def test_set_folders_replaces_rows(self) -> None:
        """Setting folders again replaces the old rows."""
        page = self.shown_page()
        page.set_folders(sample_rows())
        self.assertEqual(self.tree(page).topLevelItemCount(), 3)
        first = self.top_item(page, 0)
        self.assertEqual(
            first.data(0, Qt.ItemDataRole.UserRole), Path("/data/one")
        )
        self.assertEqual(
            self.top_item(page, 1).text(1), "Needs upload"
        )
        page.set_folders([(Path("/only"), "Ready", False)])
        self.assertEqual(self.tree(page).topLevelItemCount(), 1)
        self.assertEqual(self.selected_path(page), None)
        remove = child(page, QPushButton, "removeButton")
        self.assertFalse(remove.isEnabled())

    def test_set_folders_selects_first_anyway(self) -> None:
        """With no selection, the first upload-anyway row is selected."""
        page = self.shown_page()
        page.set_folders(sample_rows())
        self.assertEqual(self.selected_path(page), Path("/data/two"))
        remove = child(page, QPushButton, "removeButton")
        self.assertTrue(remove.isEnabled())
        anyway = child(page, QPushButton, "anywayButton")
        self.assertTrue(anyway.isVisible())

    def test_set_folders_without_anyway_selects_nothing(self) -> None:
        """No upload-anyway row means no automatic selection."""
        page = self.shown_page()
        page.set_folders([(Path("/one"), "Ready", False)])
        self.assertEqual(self.selected_path(page), None)
        self.assertFalse(
            child(page, QPushButton, "anywayButton").isVisible()
        )

    def test_set_folders_keeps_selection(self) -> None:
        """A folder that stays in the list stays selected."""
        page = self.shown_page()
        page.set_folders(sample_rows())
        self.select_row(page, 0)
        page.set_folders(list(reversed(sample_rows())))
        self.assertEqual(
            self.selected_path(page), Path("/data/one")
        )
        self.assertFalse(
            child(page, QPushButton, "anywayButton").isVisible()
        )

    def test_a_new_state_does_not_rebuild_the_list(self) -> None:
        """The same rows only change their text."""
        page = self.shown_page()
        page.set_folders([(Path("/one"), "Ready", False)])
        item = self.top_item(page, 0)
        page.set_folders([(Path("/one"), "Many", True)])
        self.assertIs(self.top_item(page, 0), item)
        self.assertEqual(item.text(1), "Many")
        self.assertEqual(self.selected_path(page), Path("/one"))
        self.assertTrue(
            child(page, QPushButton, "anywayButton").isVisible()
        )

    def test_set_folders_fallback_when_selected_removed(self) -> None:
        """Removing the selection selects the first upload-anyway row."""
        page = self.shown_page()
        page.set_folders(sample_rows())
        self.select_row(page, 0)
        page.set_folders([
            (Path("/new"), "Ready", False),
            (Path("/data/two"), "Needs upload", True),
        ])
        self.assertEqual(
            self.selected_path(page), Path("/data/two")
        )

    def test_remove_signal(self) -> None:
        """Remove sends the selected folder."""
        page = self.shown_page()
        page.set_folders(sample_rows())
        child(page, QPushButton, "removeButton").click()
        self.select_row(page, 0)
        child(page, QPushButton, "removeButton").click()
        self.assertEqual(
            self.seen_for("remove"),
            [Path("/data/two"), Path("/data/one")],
        )

    def test_remove_disabled_without_selection(self) -> None:
        """Remove is disabled and silent without a selection."""
        page = self.shown_page()
        page.set_folders([(Path("/one"), "Ready", False)])
        button = child(page, QPushButton, "removeButton")
        self.assertFalse(button.isEnabled())
        button.click()
        self.assertEqual(self.seen_for("remove"), [])

    def test_anyway_signal_and_visibility(self) -> None:
        """Upload anyway shows only for rows that fit and sends them."""
        page = self.shown_page()
        page.set_folders(sample_rows())
        anyway = child(page, QPushButton, "anywayButton")
        self.assertTrue(anyway.isVisible())
        anyway.click()
        self.select_row(page, 0)
        self.assertFalse(anyway.isVisible())
        self.select_row(page, 2)
        self.assertTrue(anyway.isVisible())
        anyway.click()
        self.assertEqual(
            self.seen_for("anyway"),
            [Path("/data/two"), Path("/data/three")],
        )

    def test_now_signal_and_enabled_rules(self) -> None:
        """Upload now needs folders and no running upload."""
        page = self.shown_page()
        now = child(page, QPushButton, "nowButton")
        self.assertFalse(now.isEnabled())
        page.set_folders(sample_rows())
        self.assertTrue(now.isEnabled())
        page.set_running(True)
        self.assertFalse(now.isEnabled())
        page.set_running(False)
        self.assertTrue(now.isEnabled())
        now.click()
        self.assertEqual(len(self.seen_for("now")), 1)
        page.set_running(True)
        page.set_folders([])
        self.assertFalse(now.isEnabled())

    def test_details_visibility_and_signal(self) -> None:
        """Details is hidden at first, then shown and sends its signal."""
        page = self.shown_page()
        details = child(page, QPushButton, "detailsButton")
        self.assertFalse(details.isVisible())
        page.set_details(True)
        self.assertTrue(details.isVisible())
        details.click()
        self.assertEqual(len(self.seen_for("details")), 1)
        page.set_details(False)
        self.assertFalse(details.isVisible())

    def test_every_chosen_from_activation(self) -> None:
        """Choosing an interval by hand sends its minutes."""
        page = self.shown_page()
        every = child(page, QComboBox, "everyBox")
        every.activated.emit(1)
        every.activated.emit(2)
        self.assertEqual(self.seen_for("every"), [60, 1440])
        every.setCurrentIndex(0)
        self.assertEqual(self.seen_for("every"), [60, 1440])

    def test_set_every_sends_nothing(self) -> None:
        """set_every shows the interval without sending a signal."""
        page = self.shown_page()
        every = child(page, QComboBox, "everyBox")
        page.set_every(60)
        self.assertEqual(every.currentData(), 60)
        self.assertEqual(every.currentText(), "every hour")
        page.set_every(1440)
        self.assertEqual(every.currentData(), 1440)
        page.set_every(15)
        self.assertEqual(every.currentData(), 15)
        self.assertEqual(self.seen_for("every"), [])

    def test_show_status_and_error(self) -> None:
        """Status and error texts show, and an empty error hides."""
        page = self.shown_page()
        page.show_status("Uploading…")
        self.assertEqual(
            child(page, QLabel, "statusLabel").text(), "Uploading…"
        )
        banner = child(page, Banner, "errorBanner")
        page.show_error("Something went wrong.")
        self.assertEqual(banner.text(), "Something went wrong.")
        self.assertTrue(banner.isVisible())
        page.show_error("")
        self.assertEqual(banner.text(), "")
        self.assertFalse(banner.isVisible())

    def test_add_folder_sends_signal(self) -> None:
        """add_folder sends the given folder."""
        page = self.shown_page()
        page.add_folder(Path("/picked"))
        self.assertEqual(self.seen_for("add"), [Path("/picked")])

    def test_add_button_opens_dialog_and_closing_is_silent(self) -> None:
        """Add opens a non-blocking dialog; closing sends nothing."""
        page = self.shown_page()
        child(page, QPushButton, "addButton").click()
        QTest.qWait(10)
        dialogs = page.findChildren(QFileDialog)
        self.assertEqual(len(dialogs), 1)
        self.assertTrue(dialogs[0].isVisible())
        dialogs[0].reject()
        QTest.qWait(10)
        self.assertEqual(self.seen_for("add"), [])

    def test_dialog_picked_sends_path(self) -> None:
        """A folder from the dialog is sent as a Path."""
        page = self.shown_page()
        page._folder_picked("/picked/folder")
        self.assertEqual(
            self.seen_for("add"), [Path("/picked/folder")]
        )

    def test_dialog_picked_with_changed_name_is_refused(self) -> None:
        """A name Qt may have changed shows an error and sends nothing."""
        page = self.shown_page()
        page._folder_picked(chr(0xFFFD))
        self.assertEqual(self.seen_for("add"), [])
        banner = child(page, Banner, "errorBanner")
        self.assertEqual(banner.text(), CHANGED_FOLDER)
        self.assertTrue(banner.isVisible())

    def test_special_folder_name_shown_safely(self) -> None:
        """Markup, an ampersand and a line break stay plain text."""
        page = self.shown_page()
        path = Path("/data/<b>fish & chips\nsecond line")
        page.set_folders([(path, "Needs upload", True)])
        item = self.top_item(page, 0)
        expected = escape_text(str(path))
        self.assertEqual(item.text(0), expected)
        self.assertIn("<b>", item.text(0))
        self.assertIn("&", item.text(0))
        self.assertNotIn("\n", item.text(0))
        self.assertIn("\\x0a", item.text(0))
        self.assertEqual(
            item.toolTip(0), f"<qt>{html.escape(expected)}</qt>"
        )
        self.assertEqual(
            item.data(0, Qt.ItemDataRole.UserRole), path
        )
        self.assertEqual(item.text(1), "Needs upload")

    def test_back_signal(self) -> None:
        """Back sends back_wanted."""
        page = self.shown_page()
        child(page, QPushButton, "backButton").click()
        self.assertEqual(len(self.seen_for("back")), 1)


if __name__ == "__main__":
    unittest.main()
