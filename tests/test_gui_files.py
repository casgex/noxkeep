import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import (
        QItemSelectionModel,
        QMimeData,
        QModelIndex,
        QPoint,
        QPointF,
        Qt,
        QUrl,
    )
    from PySide6.QtGui import (
        QAction,
        QContextMenuEvent,
        QDragLeaveEvent,
        QDragMoveEvent,
        QDropEvent,
    )
    from PySide6.QtWidgets import (
        QApplication,
        QLabel,
        QLineEdit,
        QMenu,
        QPushButton,
        QTreeView,
        QWidget,
    )
    from PySide6.QtTest import QTest
    from shiboken6 import isValid
except ImportError as exc:
    import unittest

    raise unittest.SkipTest("PySide6 is missing") from exc

import time
import unittest
from pathlib import Path
from unittest.mock import patch

from noxkeep.gui import theme
from noxkeep.gui.files import FilesPage, paths_from_urls
from noxkeep.index import IndexEntry

app = QApplication.instance() or QApplication([])

SEARCH_ROLE = 257  # the escaped whole path


def widget(page, cls, name):
    """Return the named child widget, or fail the test."""
    found = page.findChild(cls, name)
    assert found is not None, f"missing {cls.__name__} {name}"
    return found


def entry(path, size, mtime_ns=1_700_000_000_000_000_000):
    """Return an IndexEntry with a distinct dummy object id."""
    return IndexEntry(path, "a" * 32, size, mtime_ns)


def walk(model, parent=None):
    """Yield (index, row texts) for every visible model row."""
    if parent is None:
        parent = QModelIndex()
    for row in range(model.rowCount(parent)):
        index = model.index(row, 0, parent)
        texts = tuple(model.data(model.index(row, col, parent))
                      for col in range(model.columnCount(parent)))
        yield index, texts
        yield from walk(model, index)


def by_path(model):
    """Map the shown paths to model indices."""
    result = {}
    for index, _texts in walk(model):
        result[model.data(index, SEARCH_ROLE)] = index
    return result


class FilesPageTests(unittest.TestCase):
    def setUp(self):
        self.page = FilesPage()
        self.page.show()
        self.view = widget(self.page, QTreeView, "filesView")

    def tearDown(self):
        self.page.close()

    def sample(self):
        return [
            entry("docs/b.txt", 200),
            entry("zeta.txt", 10),
            entry("docs/a.txt", 100),
            entry("Alpha.txt", 50),
            entry("apple/x.txt", 7),
        ]

    def test_buttons_for_a_selection(self):
        self.page.set_files(self.sample())
        buttons = [
            widget(self.page, QPushButton, name)
            for name in ("deleteButton", "restoreButton")
        ]
        self.assertTrue(all(b.isHidden() for b in buttons))
        self.view.selectAll()
        self.assertFalse(any(b.isHidden() for b in buttons))
        self.assertTrue(widget(self.page, QLabel, "countLabel").isHidden())
        self.view.clearSelection()
        self.assertTrue(all(b.isHidden() for b in buttons))
        self.assertFalse(widget(self.page, QLabel, "countLabel").isHidden())

    def test_empty_vault(self):
        self.page.set_files([])
        self.assertFalse(widget(self.page, QLabel, "emptyLabel").isHidden())
        self.assertEqual(
            widget(self.page, QLabel, "emptyLabel").text(),
            "Your vault is empty. Drag files or folders here, "
            "or press Upload.",
        )
        self.assertEqual(
            widget(self.page, QLabel, "countLabel").text(),
            "0 files, 0 B",
        )
        self.assertFalse(
            widget(self.page, QAction, "restoreAllEntry").isEnabled()
        )
        self.assertFalse(
            widget(self.page, QPushButton, "restoreButton").isEnabled()
        )

    def test_unknown_is_not_empty(self):
        label = widget(self.page, QLabel, "emptyLabel")
        unread = "The list of files was not read yet. Press Refresh."
        self.assertEqual(label.text(), unread)
        self.page.set_files(self.sample())
        self.assertTrue(label.isHidden())
        self.page.set_unknown()
        self.assertFalse(label.isHidden())
        self.assertEqual(label.text(), unread)
        self.assertEqual(widget(self.page, QLabel, "countLabel").text(), "")
        self.assertFalse(
            widget(self.page, QAction, "restoreAllEntry").isEnabled()
        )
        self.page.set_files([])
        self.assertIn("empty", label.text())

    def test_extreme_times(self):
        """A wrong date must not hide the other files."""
        self.page.set_files(
            [
                entry("late", 1, 10**19),
                entry("early", 1, -(10**19)),
                entry("normal", 1),
            ]
        )
        self.view.sortByColumn(2, Qt.SortOrder.AscendingOrder)
        names = [row[0] for _i, row in walk(self.view.model())]
        self.assertEqual(names, ["early", "normal", "late"])

    def test_order_after_a_search(self):
        names = ["Z/x", "z/y", "c/deep/k", "a.txt", "b.txt", "B.txt",
                 "0new", "A/q"]
        self.page.set_files([entry(name, 1) for name in names])
        before = [row[0] for _i, row in walk(self.view.model())]
        edit = widget(self.page, QLineEdit, "searchEdit")
        for text in ("x", ""):
            edit.setText(text)
            QTest.qWait(300)
        after = [row[0] for _i, row in walk(self.view.model())]
        self.assertEqual(after, before)

    def test_clearing_a_search_is_fast(self):
        self.page.set_files([entry(f"f/{n}", 1) for n in range(20_000)])
        edit = widget(self.page, QLineEdit, "searchEdit")
        times = []
        for text in ("9", ""):
            edit.setText(text)
            start = time.monotonic()
            self.page._apply_search()
            times.append(time.monotonic() - start)
        self.assertLess(times[1], 0.9)

    def test_folders_first_then_files_case_insensitive(self):
        self.page.set_files(self.sample())
        model = self.view.model()
        roots = [text for _i, text in walk(model)
                 if _i.parent() == QModelIndex()]
        names = [row[0] for row in roots]
        self.assertEqual(names, ["apple", "docs", "Alpha.txt",
                                 "zeta.txt"])

    def test_folder_sum_and_file_formats(self):
        self.page.set_files(self.sample())
        rows = {row[0]: row for _i, row in walk(self.view.model())}
        self.assertEqual(rows["docs"][1], "300 B")
        self.assertFalse(rows["docs"][2])
        self.assertEqual(rows["apple"][1], "7 B")
        self.assertEqual(rows["Alpha.txt"][1], "50 B")
        self.assertTrue(rows["Alpha.txt"][2].startswith("2023-"))
        self.assertEqual(
            widget(self.page, QLabel, "countLabel").text(),
            "5 files, 367 B",
        )

    def test_search_filters_after_delay(self):
        self.page.set_files(self.sample())
        widget(self.page, QLineEdit, "searchEdit").setText("docs")
        QTest.qWait(300)
        model = self.view.model()
        roots = [text for _i, text in walk(model)
                 if _i.parent() == QModelIndex()]
        self.assertEqual([row[0] for row in roots], ["docs"])
        self.assertTrue(widget(self.page, QLabel, "emptyLabel").isHidden())

    def test_search_no_match_shows_empty_label(self):
        self.page.set_files(self.sample())
        widget(self.page, QLineEdit, "searchEdit").setText("nomatch")
        QTest.qWait(300)
        self.assertFalse(widget(self.page, QLabel, "emptyLabel").isHidden())
        self.assertEqual(
            widget(self.page, QLabel, "emptyLabel").text(),
            "No file matches your search.",
        )
        self.assertTrue(self.view.isHidden())

    def test_clearing_search_restores_all(self):
        self.page.set_files(self.sample())
        edit = widget(self.page, QLineEdit, "searchEdit")
        edit.setText("docs")
        QTest.qWait(300)
        edit.setText("")
        QTest.qWait(300)
        self.assertEqual(len(list(walk(self.view.model()))), 7)
        self.assertFalse(self.view.isHidden())

    def test_restore_folder_excludes_inner_file(self):
        self.page.set_files(self.sample())
        indices = by_path(self.view.model())
        model = self.view.model()
        for path in ("docs", "docs/a.txt"):
            index = indices[path]
            self.view.selectionModel().select(
                index, QItemSelectionModel.Select
                | QItemSelectionModel.Rows)
        got = []
        self.page.restore_wanted.connect(lambda *a: got.append(a))
        widget(self.page, QPushButton, "restoreButton").click()
        self.assertEqual(got, [(["docs"],)])

    def test_restore_all_sends_none(self):
        self.page.set_files(self.sample())
        self.assertTrue(
            widget(self.page, QAction, "restoreAllEntry").isEnabled()
        )
        got = []
        self.page.restore_wanted.connect(lambda *a: got.append(a))
        widget(self.page, QAction, "restoreAllEntry").trigger()
        self.assertEqual(got, [(None,)])

    def test_selection_label_for_file_and_folder(self):
        self.page.set_files(self.sample())
        label = widget(self.page, QLabel, "selectionLabel")
        self.assertEqual(label.text(), "")
        indices = by_path(self.view.model())
        index = indices["Alpha.txt"]
        self.view.selectionModel().select(
            index, QItemSelectionModel.Select | QItemSelectionModel.Rows)
        self.assertTrue(
            widget(self.page, QPushButton, "restoreButton").isEnabled()
        )
        self.assertEqual(label.text(), "Selected: 1 file, 50 B")
        index = indices["docs"]
        self.view.selectionModel().select(
            index,
            QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows,
        )
        self.assertEqual(label.text(), "Selected: 2 files, 300 B")

    def test_search_selection_covers_hidden_files(self):
        self.page.set_files(self.sample())
        widget(self.page, QLineEdit, "searchEdit").setText("docs/a")
        QTest.qWait(300)
        indices = by_path(self.view.model())
        self.assertIn("docs", indices)
        self.view.selectionModel().select(
            indices["docs"],
            QItemSelectionModel.Select | QItemSelectionModel.Rows)
        self.assertEqual(
            widget(self.page, QLabel, "selectionLabel").text(),
            "Selected: 2 files, 300 B",
        )
        got = []
        self.page.restore_wanted.connect(lambda *a: got.append(a))
        widget(self.page, QPushButton, "restoreButton").click()
        self.assertEqual(got, [(["docs"],)])

    def test_warnings_up_to_five_and_button_hidden(self):
        self.page.set_warnings(["one", "two", "three", "four", "five"])
        banner = widget(self.page, QWidget, "warningBanner")
        self.assertFalse(banner.isHidden())
        self.assertEqual(banner.text(), "one\ntwo\nthree\nfour\nfive")
        self.assertTrue(
            widget(self.page, QPushButton, "warningsButton").isHidden()
        )

    def test_warnings_over_five_truncated_and_signal(self):
        self.page.set_warnings(
            [f"warn{i}" for i in range(1, 8)])
        banner = widget(self.page, QWidget, "warningBanner")
        self.assertEqual(
            banner.text(),
            "warn1\nwarn2\nwarn3\nwarn4\nwarn5\nand 2 more",
        )
        got = []
        self.page.warnings_wanted.connect(lambda *a: got.append(a))
        button = widget(self.page, QPushButton, "warningsButton")
        self.assertFalse(button.isHidden())
        button.click()
        self.assertEqual(got, [()])

    def test_warnings_and_error_are_escaped(self):
        self.page.set_warnings(["<b>bad</b>\nnext"])
        self.assertIn("\\x0a", widget(self.page, QWidget,
                                    "warningBanner").text())
        banner = widget(self.page, QWidget, "errorBanner")
        self.page.show_error("already\\x0aescaped")
        self.assertEqual(banner.text(), "already\\x0aescaped")
        self.assertFalse(banner.isHidden())
        self.page.show_error("")
        self.assertTrue(banner.isHidden())

    def test_busy_disables_inputs_and_buttons(self):
        self.page.set_files(self.sample())
        self.page.set_busy(True)
        self.assertFalse(
            widget(self.page, QLineEdit, "searchEdit").isEnabled()
        )
        self.assertFalse(
            widget(self.page, QAction, "refreshEntry").isEnabled()
        )
        self.assertFalse(
            widget(self.page, QPushButton, "uploadButton").isEnabled()
        )
        self.assertFalse(
            widget(self.page, QAction, "codeEntry").isEnabled()
        )
        self.assertFalse(
            widget(self.page, QAction, "importEntry").isEnabled()
        )
        self.page.set_busy(False)
        self.assertTrue(
            widget(self.page, QLineEdit, "searchEdit").isEnabled()
        )

    def test_names_escaped_but_paths_unchanged(self):
        names = ["<b>.txt", "line\nbreak.txt", "\u202ertl.txt",
                 "bad\udcff.txt"]
        self.page.set_files([entry(name, 1) for name in names])
        model = self.view.model()
        shown = {row[0] for _i, row in walk(model)}
        self.assertIn("<b>.txt", shown)
        self.assertIn("line\\x0abreak.txt", shown)
        self.assertIn("bad\\udcff.txt", shown)
        got = []
        self.page.restore_wanted.connect(got.append)
        self.view.selectAll()
        widget(self.page, QPushButton, "restoreButton").click()
        self.assertEqual(got, [sorted(names)])

    def test_set_files_replaces_and_keeps_search(self):
        self.page.set_files(self.sample())
        edit = widget(self.page, QLineEdit, "searchEdit")
        edit.setText("docs")
        QTest.qWait(300)
        self.page.set_files([entry("docs/only.txt", 3)])
        self.assertEqual(edit.text(), "docs")
        self.assertEqual(set(by_path(self.view.model())),
                         {"docs", "docs/only.txt"})


    def test_delete_button_disabled_without_selection(self):
        self.page.set_files(self.sample())
        button = widget(self.page, QPushButton, "deleteButton")
        self.assertFalse(button.isEnabled())
        self.assertFalse(button.isDefault())
        self.assertFalse(button.autoDefault())

    def test_delete_button_enabled_with_selection(self):
        self.page.set_files(self.sample())
        indices = by_path(self.view.model())
        self.view.selectionModel().select(
            indices["docs"],
            QItemSelectionModel.Select | QItemSelectionModel.Rows)
        self.assertTrue(
            widget(self.page, QPushButton, "deleteButton").isEnabled()
        )

    def test_delete_button_disabled_while_busy(self):
        self.page.set_files(self.sample())
        indices = by_path(self.view.model())
        self.view.selectionModel().select(
            indices["docs"],
            QItemSelectionModel.Select | QItemSelectionModel.Rows)
        self.page.set_busy(True)
        self.assertFalse(
            widget(self.page, QPushButton, "deleteButton").isEnabled()
        )

    def test_delete_folder_sends_path_once_with_no_hidden(self):
        self.page.set_files(self.sample())
        indices = by_path(self.view.model())
        self.view.selectionModel().select(
            indices["docs"],
            QItemSelectionModel.Select | QItemSelectionModel.Rows)
        got = []
        self.page.delete_wanted.connect(lambda *a: got.append(a))
        widget(self.page, QPushButton, "deleteButton").click()
        self.assertEqual(got, [(["docs"], 0)])

    def test_delete_folder_counts_hidden_files(self):
        self.page.set_files(self.sample())
        widget(self.page, QLineEdit, "searchEdit").setText("docs/a")
        QTest.qWait(300)
        indices = by_path(self.view.model())
        self.view.selectionModel().select(
            indices["docs"],
            QItemSelectionModel.Select | QItemSelectionModel.Rows)
        got = []
        self.page.delete_wanted.connect(lambda *a: got.append(a))
        widget(self.page, QPushButton, "deleteButton").click()
        self.assertEqual(got, [(["docs"], 1)])

    def test_delete_pending_search_applies_first(self):
        self.page.set_files(self.sample())
        indices = by_path(self.view.model())
        self.view.selectionModel().select(
            indices["docs"],
            QItemSelectionModel.Select | QItemSelectionModel.Rows)
        widget(self.page, QLineEdit, "searchEdit").setText("docs/a")
        got = []
        self.page.delete_wanted.connect(lambda *a: got.append(a))
        widget(self.page, QPushButton, "deleteButton").click()
        self.assertEqual(got, [(["docs"], 1)])

    def test_delete_folder_ignores_similar_names(self):
        self.page.set_files(
            [
                entry("docs/a.txt", 1),
                entry("docs-old/a.txt", 1),
                entry("docs.txt", 1),
            ]
        )
        widget(self.page, QLineEdit, "searchEdit").setText("docs/a")
        QTest.qWait(300)
        indices = by_path(self.view.model())
        self.view.selectionModel().select(
            indices["docs"],
            QItemSelectionModel.Select | QItemSelectionModel.Rows)
        got = []
        self.page.delete_wanted.connect(lambda *a: got.append(a))
        widget(self.page, QPushButton, "deleteButton").click()
        self.assertEqual(got, [(["docs"], 0)])

    def test_delete_folder_and_inner_file_sent_once(self):
        self.page.set_files(self.sample())
        indices = by_path(self.view.model())
        for path in ("docs", "docs/a.txt"):
            self.view.selectionModel().select(
                indices[path],
                QItemSelectionModel.Select | QItemSelectionModel.Rows)
        got = []
        self.page.delete_wanted.connect(lambda *a: got.append(a))
        widget(self.page, QPushButton, "deleteButton").click()
        self.assertEqual(got, [(["docs"], 0)])

    def test_delete_with_a_very_deep_folder(self):
        self.page.set_files([entry("/".join(["a"] * 2040), 1)])
        self.view.selectionModel().select(
            self.view.model().index(0, 0),
            QItemSelectionModel.Select | QItemSelectionModel.Rows)
        got = []
        self.page.delete_wanted.connect(lambda *a: got.append(a))
        widget(self.page, QPushButton, "deleteButton").click()
        self.assertEqual(got, [(["a"], 0)])

    def show_folders(self):
        """Show files, created folders and an empty one."""
        self.page.resize(900, 600)
        self.page.set_files(self.sample(), ["docs/new", "photos"])
        self.view.expandAll()
        QTest.qWait(10)
        return by_path(self.view.model())

    def menu_at(self, position, reason=QContextMenuEvent.Reason.Mouse):
        """Open the menu at a place of the list; return its actions."""
        viewport = self.view.viewport()
        event = QContextMenuEvent(
            reason, position, viewport.mapToGlobal(position)
        )
        QApplication.sendEvent(viewport, event)
        menus = [
            m for m in self.page.findChildren(QMenu, "filesMenu")
            if m.isVisible()
        ]
        if not menus:
            return None
        (menu,) = menus
        self.addCleanup(lambda: isValid(menu) and menu.close())
        return {a.text(): a for a in menu.actions() if a.text()}

    def test_folders_are_shown(self):
        indices = self.show_folders()
        model = self.view.model()
        for path, text in (
            ("photos", "empty"), ("docs/new", "empty"), ("docs", "300 B")
        ):
            index = indices[path].siblingAtColumn(1)
            self.assertEqual(model.data(index), text)
        self.view.setCurrentIndex(indices["photos"])
        self.assertEqual(
            widget(self.page, QLabel, "selectionLabel").text(),
            "Selected: 1 empty folder",
        )
        self.assertIn("5 files", widget(
            self.page, QLabel, "countLabel").text())

    def test_only_a_folder_is_not_an_empty_vault(self):
        self.page.set_files([], ["photos"])
        self.assertTrue(widget(self.page, QLabel, "emptyLabel").isHidden())
        self.assertTrue(widget(
            self.page, QAction, "restoreAllEntry").isEnabled())
        self.page.set_unknown()
        self.assertFalse(widget(
            self.page, QLabel, "emptyLabel").isHidden())

    def test_new_folder_button_uses_the_selection(self):
        indices = self.show_folders()
        got = []
        self.page.folder_wanted.connect(got.append)
        for path in ("docs/new", "docs/a.txt", "zeta.txt", None):
            self.view.clearSelection()
            if path:
                self.view.setCurrentIndex(indices[path])
            widget(self.page, QAction, "folderEntry").trigger()
        self.view.selectAll()
        widget(self.page, QAction, "folderEntry").trigger()
        self.assertEqual(got, ["docs/new", "docs", "", "", ""])

    def test_menu_of_a_folder(self):
        indices = self.show_folders()
        folders, uploads, deletes, restores = [], [], [], []
        self.page.folder_wanted.connect(folders.append)
        self.page.upload_into_wanted.connect(lambda *a: uploads.append(a))
        self.page.delete_wanted.connect(lambda *a: deletes.append(a))
        self.page.restore_wanted.connect(restores.append)
        self.view.setCurrentIndex(indices["zeta.txt"])
        for name in ("New folder…", "Upload here…", "Restore…", "Delete…"):
            place = self.view.visualRect(indices["docs/new"]).center()
            actions = self.menu_at(place)
            self.assertEqual(
                list(actions),
                ["New folder…", "Upload here…", "Restore…", "Delete…"],
            )
            actions[name].trigger()
            self.page.findChildren(QMenu, "filesMenu")[-1].close()
            QTest.qWait(10)
        self.assertEqual(folders, ["docs/new"])
        self.assertEqual(uploads, [([], "docs/new")])
        self.assertEqual(restores, [["docs/new"]])
        self.assertEqual(deletes, [(["docs/new"], 0)])

    def test_menu_of_an_empty_place(self):
        indices = self.show_folders()
        self.view.setCurrentIndex(indices["docs"])
        got = []
        self.page.folder_wanted.connect(got.append)
        low = self.view.viewport().rect().bottomLeft() + QPoint(20, -5)
        actions = self.menu_at(low)
        self.assertFalse(self.view.selectionModel().hasSelection())
        self.assertFalse(actions["Delete…"].isEnabled())
        self.assertFalse(actions["Restore…"].isEnabled())
        actions["New folder…"].trigger()
        self.assertEqual(got, [""])

    def test_menu_keeps_a_larger_selection(self):
        indices = self.show_folders()
        self.view.selectAll()
        place = self.view.visualRect(indices["photos"]).center()
        self.menu_at(place)["Delete…"].trigger()
        self.assertGreater(
            len(self.view.selectionModel().selectedRows()), 5
        )

    def test_menu_with_the_keyboard(self):
        indices = self.show_folders()
        self.view.setCurrentIndex(indices["photos"])
        got = []
        self.page.folder_wanted.connect(got.append)
        actions = self.menu_at(
            QPoint(5, 5), QContextMenuEvent.Reason.Keyboard
        )
        actions["New folder…"].trigger()
        self.assertEqual(got, ["photos"])

    def test_no_menu_while_busy_or_unknown(self):
        self.show_folders()
        self.page.set_busy(True)
        self.assertIsNone(self.menu_at(QPoint(20, 10)))
        self.page.set_busy(False)
        self.page.set_unknown()
        self.assertIsNone(self.menu_at(QPoint(20, 10)))

    def test_menu_in_an_empty_vault(self):
        self.page.resize(900, 600)
        self.page.set_files([])
        QTest.qWait(10)
        label = widget(self.page, QLabel, "emptyLabel")
        place = label.rect().center()
        QApplication.sendEvent(label, QContextMenuEvent(
            QContextMenuEvent.Reason.Mouse, place, label.mapToGlobal(place)
        ))
        (menu,) = self.page.findChildren(QMenu, "filesMenu")
        self.assertTrue(menu.isVisible())
        menu.close()

    def test_reveal(self):
        self.page.set_files(self.sample(), ["docs/new"])
        widget(self.page, QLineEdit, "searchEdit").setText("zeta")
        QTest.qWait(300)
        self.page.reveal("docs/new")
        self.assertEqual(
            widget(self.page, QLineEdit, "searchEdit").text(), ""
        )
        (row,) = self.view.selectionModel().selectedRows()
        self.assertEqual(row.data(SEARCH_ROLE), "docs/new")
        self.assertTrue(self.view.isExpanded(row.parent()))

    def drop(self, index, kind=QDropEvent):
        """Drop a file on a row, or below all rows with ``None``."""
        if index is None:
            place = self.view.viewport().rect().bottomLeft() + QPoint(9, -5)
        else:
            place = self.view.visualRect(index).center()
        self.mime = QMimeData()
        self.mime.setUrls([QUrl.fromLocalFile("/x/new.txt")])
        place = self.view.viewport().mapTo(self.page, place)
        event = kind(
            place if kind is QDragMoveEvent else QPointF(place),
            Qt.DropAction.CopyAction,
            self.mime,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        if kind is QDragMoveEvent:
            self.page.dragMoveEvent(event)
        else:
            self.page.dropEvent(event)

    def test_drop_on_a_folder(self):
        indices = self.show_folders()
        top, into = [], []
        self.page.sources_dropped.connect(top.append)
        self.page.upload_into_wanted.connect(lambda *a: into.append(a))
        label = widget(self.page, QLabel, "selectionLabel")
        self.drop(indices["docs/new"], QDragMoveEvent)
        self.assertEqual(label.text(), 'Upload to "docs/new"')
        self.page.dragLeaveEvent(QDragLeaveEvent())
        self.assertEqual(label.text(), "")
        self.drop(indices["docs/new"], QDragMoveEvent)
        self.drop(indices["docs/new"])
        self.assertEqual(label.text(), "")
        self.assertEqual(into, [([Path("/x/new.txt")], "docs/new")])
        self.drop(indices["docs/a.txt"])
        self.drop(None)
        self.assertEqual(top, [[Path("/x/new.txt")]] * 2)
        self.assertEqual(len(into), 1)

    def test_dragging_does_not_count_the_selection(self):
        indices = self.show_folders()
        with patch.object(self.page, "_update_selection_label") as update:
            for path in ("zeta.txt", "docs/a.txt", "zeta.txt"):
                self.drop(indices[path], QDragMoveEvent)
            update.assert_not_called()

    def test_folder_under_the_drag_is_marked(self):
        indices = self.show_folders()

        def marked():
            row = self.view.marked_row()
            return None if row.isEmpty() else (row.top(), row.width())

        def expected(path):
            top = self.view.visualRect(indices[path]).top()
            return top, self.view.viewport().width()

        def picture():
            return self.view.viewport().grab().toImage()

        plain = picture()
        self.assertIsNone(marked())
        for path in ("docs", "docs/new", "photos"):
            self.drop(indices[path], QDragMoveEvent)
            self.assertEqual(marked(), expected(path))
            self.assertNotEqual(picture(), plain)
        for path in ("docs/a.txt", None):
            self.drop(indices["photos"], QDragMoveEvent)
            self.drop(path and indices[path], QDragMoveEvent)
            self.assertIsNone(marked())
            self.assertEqual(picture(), plain)
        self.drop(indices["docs"], QDragMoveEvent)
        self.page.dragLeaveEvent(QDragLeaveEvent())
        self.assertEqual(picture(), plain)
        self.drop(indices["docs"], QDragMoveEvent)
        self.drop(indices["docs"])
        self.assertEqual(picture(), plain)

    def test_mark_is_seen_on_a_selected_folder(self):
        indices = self.show_folders()
        self.view.setCurrentIndex(indices["photos"])
        self.drop(indices["photos"], QDragMoveEvent)
        row = self.view.marked_row().toRect()
        picture = self.view.viewport().grab().toImage()
        # Not on the text: the frame crosses the empty end of the row.
        colors = {
            picture.pixelColor(row.right() - 20, y).name()
            for y in range(row.top(), row.bottom() + 1)
        }
        self.assertIn(theme.YELLOW, colors)
        (row,) = self.view.selectionModel().selectedRows()
        self.assertEqual(row, indices["photos"])

    def test_no_mark_while_busy_or_after_a_new_list(self):
        indices = self.show_folders()
        label = widget(self.page, QLabel, "selectionLabel")
        self.drop(indices["docs"], QDragMoveEvent)
        self.page.set_busy(True)
        self.assertTrue(self.view.marked_row().isEmpty())
        self.drop(indices["docs"], QDragMoveEvent)
        self.assertTrue(self.view.marked_row().isEmpty())
        self.assertEqual(label.text(), "")
        self.page.set_busy(False)
        self.drop(indices["docs"], QDragMoveEvent)
        self.assertFalse(self.view.marked_row().isEmpty())
        indices = self.show_folders()
        self.assertTrue(self.view.marked_row().isEmpty())
        self.drop(indices["docs"], QDragMoveEvent)
        self.assertFalse(self.view.marked_row().isEmpty())

    def test_hidden_empty_folders_count(self):
        self.page.set_files(self.sample(), ["docs/new"])
        widget(self.page, QLineEdit, "searchEdit").setText("docs/a")
        QTest.qWait(300)
        self.view.setCurrentIndex(by_path(self.view.model())["docs"])
        got = []
        self.page.delete_wanted.connect(lambda *a: got.append(a))
        widget(self.page, QPushButton, "deleteButton").click()
        self.assertEqual(got, [(["docs"], 2)])

    def test_delete_without_selection_sends_nothing(self):
        self.page.set_files(self.sample())
        got = []
        self.page.delete_wanted.connect(lambda *a: got.append(a))
        widget(self.page, QPushButton, "deleteButton").click()
        self.assertEqual(got, [])


class LongNameTests(unittest.TestCase):
    def test_long_names_do_not_widen_the_window(self):
        page = FilesPage()
        normal = page.minimumSizeHint().width()
        text = "missing in the cloud: " + "/".join(["\x01" * 250] * 6)
        page.set_warnings([text] * 6)
        page.show()
        self.assertLessEqual(page.minimumSizeHint().width(), normal + 100)
        self.assertLess(page.minimumSizeHint().height(), 900)
        page.close()


class PathsFromUrlsTests(unittest.TestCase):
    def test_other_computers_and_relative_paths(self):
        urls = [
            QUrl("file://otherhost/home/user/a"),
            QUrl("file:relative"),
            QUrl("file://localhost/b"),
            QUrl("file:///c"),
        ]
        self.assertEqual(paths_from_urls(urls), [Path("/b"), Path("/c")])

    def test_local_percent_and_nonlocal(self):
        urls = [
            QUrl("file:///tmp/my%20file.txt"),
            QUrl("https://example.invalid/x.txt"),
            QUrl("file:///tmp/plain.txt"),
        ]
        self.assertEqual(
            paths_from_urls(urls),
            [Path("/tmp/my file.txt"), Path("/tmp/plain.txt")],
        )
        self.assertEqual(paths_from_urls([]), [])

    def test_percent_encoded_invalid_byte_survives(self):
        result = paths_from_urls([QUrl("file:///tmp/%FF.txt")])
        self.assertEqual(len(result), 1)
        self.assertIn("\udcff", str(result[0]))
        self.assertTrue(str(result[0]).endswith("\udcff.txt"))

if __name__ == "__main__":
    unittest.main()
