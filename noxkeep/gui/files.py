"""The files screen of the Noxkeep window."""

import os
import urllib.parse
from pathlib import Path
from typing import Sequence

from PySide6.QtCore import (
    QItemSelection,
    QItemSelectionModel,
    QModelIndex,
    QPersistentModelIndex,
    QPoint,
    QRectF,
    QSortFilterProxyModel,
    QTimer,
    Qt,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QDragEnterEvent,
    QContextMenuEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QIcon,
    QPainter,
    QPaintEvent,
    QPen,
    QResizeEvent,
    QStandardItem,
    QStandardItemModel,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QBoxLayout,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QMenu,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from noxkeep._text import (
    count,
    escape_text,
    format_size,
    format_time,
)
from noxkeep.gui import theme
from noxkeep.gui.widgets import Banner, button, plain_label
from noxkeep.index import IndexEntry
from noxkeep.vault import Listing, choose

PATH_ROLE = Qt.ItemDataRole.UserRole
SEARCH_ROLE = Qt.ItemDataRole.UserRole + 1
SORT_ROLE = Qt.ItemDataRole.UserRole + 2
_NARROW = 760


def paths_from_urls(urls: list[QUrl]) -> list[Path]:
    """Return local file paths for ``urls``, keeping undecodable bytes."""
    result: list[Path] = []
    for url in urls:
        # A file of another computer is not the one with this path here.
        if not url.isLocalFile() or url.host() not in ("", "localhost"):
            continue
        raw = urllib.parse.unquote_to_bytes(
            url.path(QUrl.ComponentFormattingOption.FullyEncoded)
        )
        if raw.startswith(b"/"):
            result.append(Path(os.fsdecode(raw)))
    return result


class FilesView(QTreeView):
    """A tree that can mark the folder that dragged files go into."""

    def __init__(self, parent: QWidget | None = None) -> None:
        """Create the tree without a marked folder."""
        super().__init__(parent)
        self._target = QPersistentModelIndex()

    def mark(self, index: QModelIndex) -> None:
        """Mark the row of ``index``, or none with an invalid index."""
        self._target = QPersistentModelIndex(index)
        self.viewport().update()

    def marked_row(self) -> QRectF:
        """Return where the marked row is, empty if there is none."""
        if not self._target.isValid():
            return QRectF()
        row = self.visualRect(QModelIndex(self._target))
        if row.isEmpty():
            return QRectF()
        row.setLeft(0)
        row.setRight(self.viewport().width() - 1)
        return QRectF(row)

    def paintEvent(self, event: QPaintEvent) -> None:
        """Draw the tree, then a frame over the marked row."""
        super().paintEvent(event)
        row = self.marked_row()
        if row.isEmpty():
            return
        strong = QColor(theme.YELLOW)
        light = QColor(strong)
        light.setAlpha(60)
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(strong, 2))
        painter.setBrush(light)
        painter.drawPolygon(theme.cut_shape(row.adjusted(1, 1, -1, -1), 8))
        painter.end()


class FilesPage(QWidget):
    """Show the files in a vault, with search and restore actions."""

    upload_wanted = Signal()
    automatic_wanted = Signal()
    import_wanted = Signal()
    sources_dropped = Signal(object)
    # Files to upload, which can be none yet, and the folder for them.
    upload_into_wanted = Signal(object, object)
    # The folder in which a new one is wanted; "" is the top.
    folder_wanted = Signal(object)
    restore_wanted = Signal(object)
    delete_wanted = Signal(object, int)
    refresh_wanted = Signal()
    lock_wanted = Signal()
    warnings_wanted = Signal()
    code_wanted = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        """Create the files screen."""
        super().__init__(parent)
        self._busy = False
        self._entries: list[IndexEntry] = []
        # The created folders, and the first item of every folder's row.
        self._folders: list[str] = []
        self._folder_items: dict[str, QStandardItem] = {}
        # Whether ``_entries`` is what the vault really holds.
        self._known = False
        # The items hold a position in this list and not the path itself:
        # Qt cannot keep names with undecodable bytes.
        self._paths: list[str] = []
        # Number of files and bytes of each file and folder.
        self._totals: dict[str, tuple[int, int]] = {}
        self._warnings: list[str] = []
        # The folder under something that is dragged, or "".
        self._drop_target = ""

        top = QHBoxLayout()
        self._search_edit = QLineEdit()
        self._search_edit.setObjectName("searchEdit")
        self._search_edit.setPlaceholderText("Search")
        self._search_edit.setClearButtonEnabled(True)
        top.addWidget(self._search_edit, 1)
        # What is not needed all the time.
        menu = QMenu(self)
        menu.setObjectName("vaultMenu")
        self._folder_entry = self._entry(
            menu, "New folder…", "folder-new", "folderEntry"
        )
        self._automatic_entry = self._entry(
            menu, "Automatic uploads…", "automatic", "automaticEntry"
        )
        self._import_entry = self._entry(
            menu, "Import from the cloud…", "import", "importEntry"
        )
        self._restore_all_entry = self._entry(
            menu, "Restore all…", "restore", "restoreAllEntry"
        )
        menu.addSeparator()
        self._refresh_entry = self._entry(
            menu, "Refresh", "refresh", "refreshEntry"
        )
        self._code_entry = self._entry(
            menu, "Recovery code…", "key", "codeEntry"
        )
        self._lock_entry = self._entry(menu, "Lock", "lock", "lockEntry")
        self._menu_button = button("Menu", "menuButton", "menu")
        self._menu_button.setMenu(menu)
        top.addWidget(self._menu_button)

        self._error_banner = Banner("error", "errorBanner")
        self._warning_banner = Banner("warning", "warningBanner")
        self._warnings_button = button(
            "Show all warnings", "warningsButton"
        )
        self._warnings_button.hide()

        self._files_view = FilesView()
        self._files_view.setObjectName("filesView")
        self._files_view.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self._files_view.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._files_view.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self._files_view.setUniformRowHeights(True)
        self._files_view.setAlternatingRowColors(True)

        self._empty_label = plain_label("", "emptyLabel")
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.hide()

        self._selection_label = plain_label("", "selectionLabel")
        self._count_label = plain_label("", "countLabel")
        # These two are only there while something is selected.
        self._delete_button = button("Delete…", "deleteButton", "delete")
        self._delete_button.set_danger()
        self._delete_button.setAutoDefault(False)
        self._restore_button = button(
            "Restore…", "restoreButton", "restore"
        )
        self._upload_button = button(
            "Upload…", "uploadButton", "upload"
        )
        self._upload_button.setDefault(True)
        self._automatic_label = plain_label("", "automaticLabel")
        self._automatic_label.hide()

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self._error_banner)
        layout.addWidget(self._warning_banner)
        layout.addWidget(
            self._warnings_button, 0, Qt.AlignmentFlag.AlignLeft
        )
        layout.addWidget(self._files_view, 1)
        layout.addWidget(self._empty_label, 1)
        texts = QVBoxLayout()
        texts.setSpacing(2)
        texts.addStretch(1)
        texts.addWidget(self._selection_label)
        texts.addWidget(self._count_label)
        texts.addWidget(self._automatic_label)
        texts.addStretch(1)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self._delete_button)
        buttons.addWidget(self._restore_button)
        buttons.addWidget(self._upload_button)
        # The texts are beside the buttons, or above them in a small window.
        self._bottom = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._bottom.addLayout(texts, 1)
        self._bottom.addLayout(buttons)
        layout.addLayout(self._bottom)

        self._model = QStandardItemModel()
        self._model.setHorizontalHeaderLabels(
            ["Name", "Size", "Changed"]
        )
        self._proxy = QSortFilterProxyModel(self)
        self._proxy.setDynamicSortFilter(False)
        self._proxy.setRecursiveFilteringEnabled(True)
        self._proxy.setFilterRole(SEARCH_ROLE)
        self._proxy.setFilterCaseSensitivity(
            Qt.CaseSensitivity.CaseInsensitive
        )
        self._proxy.setSortRole(SORT_ROLE)
        self._proxy.setSourceModel(self._model)
        self._files_view.setModel(self._proxy)
        self._files_view.setSortingEnabled(True)
        self._files_view.sortByColumn(
            0, Qt.SortOrder.AscendingOrder
        )
        header = self._files_view.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column, sample in ((1, "1023.9 MiB"), (2, "2026-12-30 23:59")):
            header.setSectionResizeMode(
                column, QHeaderView.ResizeMode.Interactive
            )
            header.resizeSection(
                column,
                self.fontMetrics().horizontalAdvance(sample) + 40,
            )

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(200)
        self._search_timer.timeout.connect(self._apply_search)

        self.setAcceptDrops(True)

        self._search_edit.textChanged.connect(self._on_search_changed)
        self._search_edit.returnPressed.connect(self._apply_search)
        for entry, action in (
            (self._refresh_entry, self.refresh_wanted.emit),
            (self._lock_entry, self.lock_wanted.emit),
            (self._code_entry, self.code_wanted.emit),
            (self._automatic_entry, self.automatic_wanted.emit),
            (self._import_entry, self.import_wanted.emit),
            (self._restore_all_entry, self._on_restore_all),
            (
                self._folder_entry,
                lambda: self.folder_wanted.emit(self._selected_folder()),
            ),
        ):
            entry.triggered.connect(lambda _checked, go=action: go())
        self._upload_button.clicked.connect(self.upload_wanted.emit)
        self._warnings_button.clicked.connect(
            self.warnings_wanted.emit
        )
        self._restore_button.clicked.connect(self._on_restore_selected)
        self._delete_button.clicked.connect(self._on_delete)
        self._files_view.selectionModel().selectionChanged.connect(
            self._on_selection_changed
        )
        self._update_buttons()
        self._update_empty()

    @staticmethod
    def _entry(menu: QMenu, text: str, sign: str, name: str) -> QAction:
        """Add an entry to ``menu`` and return it."""
        entry = menu.addAction(theme.sign_icon(sign), text)
        entry.setObjectName(name)
        return entry

    def resizeEvent(self, event: QResizeEvent) -> None:
        """Give the texts below the list enough room."""
        super().resizeEvent(event)
        self._bottom.setDirection(
            QBoxLayout.Direction.TopToBottom
            if self.width() < _NARROW
            else QBoxLayout.Direction.LeftToRight
        )

    def set_unknown(self) -> None:
        """Forget the files, because the shown list may be wrong."""
        self.set_files([])
        self._known = False
        self._count_label.setText("")
        self._update_empty()

    def set_files(
        self, entries: list[IndexEntry], folders: Sequence[str] = ()
    ) -> None:
        """Replace all files, keeping the current search text.

        ``folders`` are the created ones, which can be empty.
        """
        self._end_drag()
        self._known = True
        self._folders = sorted(folders)
        self._entries = sorted(entries, key=lambda entry: entry.path)
        self._rebuild_model()
        total = sum(entry.size for entry in self._entries)
        self._count_label.setText(
            f"{count(len(self._entries), 'file', 'files')}, "
            f"{format_size(total)}"
        )
        self._apply_search()
        self._on_selection_changed()
        self._update_buttons()

    def update_files(
        self, entries: list[IndexEntry], folders: Sequence[str] = ()
    ) -> None:
        """Replace all files while the user may be looking at them.

        Keeps what is open and selected, and the place in the list.
        """
        view = self._files_view
        rows = self._all_rows()
        opened = {path for path, index in rows if view.isExpanded(index)}
        chosen = {
            path for path, index in rows
            if view.selectionModel().isSelected(index)
        }
        current = self._path_in(view.currentIndex())
        place = view.verticalScrollBar().value()
        self.set_files(entries, folders)
        selection = QItemSelection()
        for path, index in self._all_rows():
            if path in opened:
                view.expand(index)
            if path in chosen:
                selection.select(index, index.siblingAtColumn(2))
            if path == current:
                view.selectionModel().setCurrentIndex(
                    index, QItemSelectionModel.SelectionFlag.NoUpdate
                )
        view.selectionModel().select(
            selection, QItemSelectionModel.SelectionFlag.ClearAndSelect
        )
        view.doItemsLayout()
        view.verticalScrollBar().setValue(place)

    def _all_rows(self) -> list[tuple[str, QModelIndex]]:
        """Return path and first cell of all rows that a search leaves."""
        rows: list[tuple[str, QModelIndex]] = []
        todo = [QModelIndex()]
        while todo:
            parent = todo.pop()
            for row in range(self._proxy.rowCount(parent)):
                index = self._proxy.index(row, 0, parent)
                rows.append((self._path_in(index), index))
                if self._proxy.hasChildren(index):
                    todo.append(index)
        return rows

    def _path_in(self, index: QModelIndex) -> str:
        """Return the path that belongs to a row, "" if there is none."""
        first = index.siblingAtColumn(0)
        return self._paths[first.data(PATH_ROLE)] if index.isValid() else ""

    def set_can_import(self, possible: bool) -> None:
        """Offer the import from the cloud in the menu, or not."""
        self._import_entry.setVisible(possible)

    def show_automatic(self, text: str) -> None:
        """Say how the automatic uploads are going."""
        self._automatic_label.setText(text)
        self._automatic_label.setVisible(bool(text))

    def reveal(self, folder: str) -> None:
        """Select ``folder`` and show it, also if a search hides it."""
        item = self._folder_items[folder]
        if self._search_edit.text():
            self._search_edit.clear()
            self._apply_search()
        index = self._proxy.mapFromSource(item.index())
        above = index.parent()
        while above.isValid():
            self._files_view.expand(above)
            above = above.parent()
        self._select(index)
        self._files_view.scrollTo(index)

    def _select(self, index: QModelIndex) -> None:
        """Select only the row of ``index``."""
        self._files_view.selectionModel().setCurrentIndex(
            index,
            QItemSelectionModel.SelectionFlag.ClearAndSelect
            | QItemSelectionModel.SelectionFlag.Rows,
        )

    def _selected_folder(self) -> str:
        """Return the folder that is meant by the selection, or ""."""
        paths = self._effective_paths()
        return self._folder_of(paths[0]) if len(paths) == 1 else ""

    def _folder_of(self, path: str) -> str:
        """Return ``path`` if it is a folder, else the one it is in."""
        if path in self._folder_items:
            return path
        return path.rpartition("/")[0]

    def _path_at(self, position: QPoint) -> str:
        """Return what is at a place on the screen, "" if nothing."""
        view = self._files_view
        place = view.viewport().mapFromGlobal(position)
        if not view.isVisible() or not view.viewport().rect().contains(place):
            return ""
        index = view.indexAt(place).siblingAtColumn(0)
        return self._paths[index.data(PATH_ROLE)] if index.isValid() else ""

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        """Show the menu for a row, or for the top of the vault."""
        view = self._files_view
        area = view.viewport() if view.isVisible() else self._empty_label
        if event.reason() == QContextMenuEvent.Reason.Keyboard:
            index = view.currentIndex()
            if not view.selectionModel().isSelected(index):
                index = QModelIndex()
            place = view.visualRect(index).center()
            if not index.isValid() or not area.rect().contains(place):
                place = area.rect().center()
        else:
            place = area.mapFromGlobal(event.globalPos())
            index = view.indexAt(place) if view.isVisible() else QModelIndex()
        if self._busy or not self._known or not area.rect().contains(place):
            event.ignore()
            return
        event.accept()
        folder = ""
        if index.isValid():
            index = index.siblingAtColumn(0)
            if not view.selectionModel().isSelected(index):
                self._select(index)
            folder = self._folder_of(self._paths[index.data(PATH_ROLE)])
        else:
            view.clearSelection()
        self._make_menu(folder).popup(area.mapToGlobal(place))

    def _make_menu(self, folder: str) -> QMenu:
        """Return the menu for the selection; new things go to ``folder``."""
        menu = QMenu(self)
        menu.setObjectName("filesMenu")
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        chosen = self._files_view.selectionModel().hasSelection()
        for text, sign, enabled, action in (
            (
                "New folder…",
                "folder-new",
                True,
                lambda: self.folder_wanted.emit(folder),
            ),
            (
                "Upload here…",
                "upload",
                True,
                lambda: self.upload_into_wanted.emit([], folder),
            ),
            ("", "", True, None),
            ("Restore…", "restore", chosen, self._on_restore_selected),
            ("Delete…", "delete", chosen, self._on_delete),
        ):
            if action is None:
                menu.addSeparator()
                continue
            entry = menu.addAction(theme.sign_icon(sign), text)
            entry.setEnabled(enabled)
            entry.triggered.connect(lambda _checked, go=action: go())
        return menu

    def set_warnings(self, warnings: list[str]) -> None:
        """Show at most the first five escaped warnings."""
        self._warnings = list(warnings)
        shown = [escape_text(text) for text in self._warnings[:5]]
        if len(self._warnings) > 5:
            shown.append(f"and {len(self._warnings) - 5} more")
        self._warning_banner.show_text("\n".join(shown))
        self._warnings_button.setVisible(len(self._warnings) > 5)
        self._update_buttons()

    def show_error(self, text: str) -> None:
        """Show an already escaped error, or hide the banner."""
        self._error_banner.show_text(text)

    def set_busy(self, busy: bool) -> None:
        """Disable all inputs and buttons while ``busy``."""
        self._busy = busy
        self._end_drag()
        self._update_buttons()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        """Accept a drag only when it has local file URLs."""
        if self._has_local_file(event):
            event.acceptProposedAction()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        """Accept a move only when it has local file URLs."""
        if self._has_local_file(event):
            event.acceptProposedAction()
            # While busy, nothing that is dropped is used.
            folder = "" if self._busy else self._drop_folder(event)
            if folder == self._drop_target:
                return  # Counting a large selection takes long.
            self._drop_target = folder
            self._mark(folder)
            if folder:
                self._show_selection(f'Upload to "{escape_text(folder)}"')
            else:
                self._update_selection_label()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        """Stop showing where the files would go."""
        self._end_drag()

    def _mark(self, folder: str) -> None:
        """Mark the row of ``folder``, or none with ""."""
        index = QModelIndex()
        if folder:
            item = self._folder_items[folder]
            index = self._proxy.mapFromSource(item.index())
        self._files_view.mark(index)

    def _end_drag(self) -> None:
        """Show the selection again instead of the folder."""
        if self._drop_target:
            self._drop_target = ""
            self._mark("")
            self._update_selection_label()

    def _drop_folder(self, event: QDropEvent) -> str:
        """Return the folder that something is dropped on, or ""."""
        path = self._path_at(self.mapToGlobal(event.position().toPoint()))
        return path if path in self._folder_items else ""

    def dropEvent(self, event: QDropEvent) -> None:
        """Send the dropped local files as ``Path`` objects."""
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            return
        paths = paths_from_urls(mime.urls())
        folder = self._drop_folder(event)
        self._end_drag()
        if paths:
            event.acceptProposedAction()
            if folder:
                self.upload_into_wanted.emit(paths, folder)
            else:
                self.sources_dropped.emit(paths)

    def _has_local_file(self, event: object) -> bool:
        """Return whether ``event`` carries a local file URL."""
        mime = getattr(event, "mimeData", lambda: None)()
        return bool(
            mime is not None
            and mime.hasUrls()
            and any(url.isLocalFile() for url in mime.urls())
        )

    def _on_search_changed(self, _text: str) -> None:
        """Restart the delayed search after a change."""
        self._search_timer.start()
        self._update_buttons()

    def _apply_search(self) -> None:
        """Apply the search text and expand or collapse the tree."""
        self._search_timer.stop()
        text = self._search_edit.text()
        # Rows that come back into an open tree are very slow, and they
        # are not sorted in.
        self._files_view.collapseAll()
        self._proxy.setFilterFixedString(text)
        self._proxy.sort(self._proxy.sortColumn(), self._proxy.sortOrder())
        if text:
            self._files_view.expandAll()
        self._update_empty()
        self._update_buttons()

    def _update_empty(self) -> None:
        """Show the empty label instead of the tree when needed."""
        if not self._known:
            self._empty_label.setText(
                "The list of files was not read yet. Press Refresh."
            )
            self._empty_label.show()
            self._files_view.hide()
        elif not self._entries and not self._folders:
            self._empty_label.setText(
                "Your vault is empty. Drag files or folders here, "
                "or press Upload."
            )
            self._empty_label.show()
            self._files_view.hide()
        elif self._proxy.rowCount() == 0:
            self._empty_label.setText("No file matches your search.")
            self._empty_label.show()
            self._files_view.hide()
        else:
            self._empty_label.hide()
            self._files_view.show()

    def _update_buttons(self) -> None:
        """Set which buttons and inputs are enabled."""
        busy = self._busy
        self._search_edit.setEnabled(not busy)
        self._menu_button.setEnabled(not busy)
        for entry in (
            self._refresh_entry,
            self._code_entry,
            self._lock_entry,
            self._folder_entry,
            self._automatic_entry,
            self._import_entry,
        ):
            entry.setEnabled(not busy)
        self._restore_all_entry.setEnabled(
            not busy and bool(self._entries or self._folders)
        )
        self._upload_button.setEnabled(not busy)
        chosen = self._files_view.selectionModel().hasSelection()
        for choice in (self._restore_button, self._delete_button):
            choice.setEnabled(not busy and chosen)
            choice.setVisible(chosen)
        self._warnings_button.setEnabled(
            not busy and len(self._warnings) > 5
        )
        if len(self._warnings) <= 5:
            self._warnings_button.hide()

    def _on_selection_changed(self, *args: object) -> None:
        """Update the selection text and the restore button."""
        self._update_selection_label()
        self._update_buttons()

    def _show_selection(self, text: str) -> None:
        """Show ``text`` instead of the number of files, or that again."""
        self._selection_label.setText(text)
        self._selection_label.setVisible(bool(text))
        self._count_label.setVisible(not text)

    def _update_selection_label(self) -> None:
        """Show how many files and bytes the selection really covers."""
        paths = self._effective_paths()
        totals = [self._totals[path] for path in paths]
        if not totals:
            self._show_selection("")
            return
        if not any(files for files, _size in totals):
            chosen = choose(Listing([], self._folders), paths)
            number = len(chosen.empty_folders())
            self._show_selection(
                f"Selected: {count(number, 'empty folder', 'empty folders')}"
            )
            return
        self._show_selection(
            f"Selected: {count(sum(t[0] for t in totals), 'file', 'files')}"
            f", {format_size(sum(t[1] for t in totals))}"
        )

    def _effective_paths(self) -> list[str]:
        """Return selected paths without items inside a selected folder."""
        rows = self._files_view.selectionModel().selectedRows(0)
        paths = {self._paths[row.data(PATH_ROLE)] for row in rows}
        return sorted(
            path
            for path in paths
            if not any(
                path[:position] in paths
                for position, char in enumerate(path)
                if char == "/"
            )
        )

    def _on_restore_selected(self) -> None:
        """Send the effective selection for restoring."""
        paths = self._effective_paths()
        if paths:
            self.restore_wanted.emit(paths)

    def _on_delete(self) -> None:
        """Send the effective selection for deleting."""
        if self._search_timer.isActive():
            self._apply_search()
        paths = self._effective_paths()
        if paths:
            self.delete_wanted.emit(paths, self._hidden_files(paths))

    def _hidden_files(self, paths: list[str]) -> int:
        """Count hidden files and empty folders at or below ``paths``."""
        shown: set[str] = set()
        # Not recursive: folders can be thousands of levels deep.
        waiting = [QModelIndex()]
        while waiting:
            parent = waiting.pop()
            for row in range(self._proxy.rowCount(parent)):
                index = self._proxy.index(row, 0, parent)
                shown.add(self._paths[index.data(PATH_ROLE)])
                waiting.append(index)
        chosen = choose(Listing(self._entries, self._folders), paths)
        below = [entry.path for entry in chosen.files]
        return sum(
            path not in shown for path in below + chosen.empty_folders()
        )

    def _on_restore_all(self) -> None:
        """Send ``None`` to restore everything."""
        self.restore_wanted.emit(None)

    def _rebuild_model(self) -> None:
        """Build the tree in one pass over the sorted entries."""
        model = QStandardItemModel()
        model.setHorizontalHeaderLabels(["Name", "Size", "Changed"])
        self._paths = []
        self._totals = {}
        folder_icon = theme.sign_icon("folder", theme.YELLOW)
        file_icon = theme.sign_icon("file")
        folders: dict[str, list[QStandardItem]] = {}

        def folder_item(parts: list[str], files: int, size: int):
            """Return the item of a folder and count what is in it."""
            parent = model.invisibleRootItem()
            prefix = ""
            for part in parts:
                prefix = part if not prefix else prefix + "/" + part
                old_files, old_size = self._totals.get(prefix, (0, 0))
                self._totals[prefix] = (old_files + files, old_size + size)
                if prefix not in folders:
                    row = self._make_row(prefix, part, folder_icon, "0")
                    parent.appendRow(row)
                    folders[prefix] = row
                parent = folders[prefix][0]
            return parent

        for path in self._folders:
            folder_item(path.split("/"), 0, 0)
        for entry in self._entries:
            *parents, name = entry.path.split("/")
            parent = folder_item(parents, 1, entry.size)
            self._totals[entry.path] = (1, entry.size)
            row = self._make_row(entry.path, name, file_icon, "1")
            row[1].setText(format_size(entry.size))
            row[1].setData(entry.size, SORT_ROLE)
            row[2].setText(format_time(entry.mtime_ns))
            # Qt only takes numbers of 64 bits.
            row[2].setData(
                max(-(2**63), min(entry.mtime_ns, 2**63 - 1)), SORT_ROLE
            )
            parent.appendRow(row)
        empty = set(Listing(self._entries, self._folders).empty_folders())
        for prefix, row in folders.items():
            files, size = self._totals[prefix]
            if files:
                row[1].setText(format_size(size))
            elif prefix in empty:
                row[1].setText("empty")
            row[1].setData(size, SORT_ROLE)
        self._folder_items = {path: row[0] for path, row in folders.items()}
        self._proxy.setSourceModel(model)
        self._model = model

    def _make_row(
        self, path: str, name: str, icon: QIcon, order: str
    ) -> list[QStandardItem]:
        """Return the three items of a row without size and time."""
        escaped = escape_text(name)
        first = QStandardItem(icon, escaped)
        first.setData(len(self._paths), PATH_ROLE)
        self._paths.append(path)
        first.setData(escape_text(path), SEARCH_ROLE)
        first.setData(order + escaped.lower(), SORT_ROLE)
        row = [first, QStandardItem(), QStandardItem()]
        for item in row[1:]:
            item.setData(0, SORT_ROLE)
        return row
