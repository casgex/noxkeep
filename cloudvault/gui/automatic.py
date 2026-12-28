"""Automatic uploads screen."""

import html
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QTreeWidget,
    QTreeWidgetItem,
    QWidget,
)

from cloudvault._text import escape_text
from cloudvault.gui.neon import NeonCheck, NeonCombo
from cloudvault.gui.widgets import (
    CHANGED_FOLDER,
    Banner,
    button,
    is_changed_name,
    narrow_column,
    plain_label,
    title_label,
)


def _tool_tip(text: str) -> str:
    """Return ``text`` so that Qt shows it as it is, never as HTML."""
    return f"<qt>{html.escape(text)}</qt>"


class AutomaticPage(QWidget):
    """Show folders that are uploaded by themselves."""

    back_wanted = Signal()
    add_wanted = Signal(object)
    remove_wanted = Signal(object)
    anyway_wanted = Signal(object)
    every_chosen = Signal(int)
    login_wanted = Signal(bool)
    now_wanted = Signal()
    details_wanted = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        """Create the automatic uploads screen."""
        super().__init__(parent)
        self._running = False
        self._rows: list[tuple[Path, str, bool]] = []
        layout = narrow_column(self, fill=True)
        layout.addWidget(title_label("Automatic uploads"))
        self.infoLabel = plain_label(
            "New and changed files are uploaded by themselves. "
            "Deleted files stay in the vault.",
            "infoLabel",
        )
        layout.addWidget(self.infoLabel)
        self.errorBanner = Banner("error", "errorBanner")
        layout.addWidget(self.errorBanner)
        self.foldersView = QTreeWidget(self)
        self.foldersView.setObjectName("foldersView")
        self.foldersView.setHeaderLabels(["Folder", "State"])
        self.foldersView.setRootIsDecorated(False)
        self.foldersView.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.foldersView.setAlternatingRowColors(True)
        self.foldersView.setTextElideMode(
            Qt.TextElideMode.ElideMiddle
        )
        self.foldersView.setAccessibleName("Folders")
        header = self.foldersView.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(
            0, QHeaderView.ResizeMode.Interactive
        )
        header.setSectionResizeMode(
            1, QHeaderView.ResizeMode.Stretch
        )
        header.resizeSection(0, 230)
        layout.addWidget(self.foldersView)
        row = QHBoxLayout()
        self.addButton = button(
            "Add folder…", "addButton", "add"
        )
        self.removeButton = button(
            "Remove", "removeButton", "remove"
        )
        self.anywayButton = button("Upload anyway", "anywayButton")
        self.addButton.clicked.connect(self._choose_folder)
        self.removeButton.clicked.connect(self._remove_selected)
        self.anywayButton.clicked.connect(self._anyway_selected)
        row.addWidget(self.addButton)
        row.addWidget(self.removeButton)
        row.addWidget(self.anywayButton)
        row.addStretch(1)
        layout.addLayout(row)
        interval_row = QHBoxLayout()
        self.everyLabel = plain_label("Upload", "everyLabel")
        self.everyBox = NeonCombo(self)
        self.everyBox.setObjectName("everyBox")
        self.everyBox.setAccessibleName("Upload")
        self.everyLabel.setBuddy(self.everyBox)
        self.everyBox.addItem("every 15 minutes", 15)
        self.everyBox.addItem("every hour", 60)
        self.everyBox.addItem("once a day", 1440)
        self.everyBox.activated.connect(self._every_activated)
        interval_row.addWidget(self.everyLabel)
        interval_row.addWidget(self.everyBox)
        interval_row.addStretch(1)
        self.loginBox = NeonCheck("Start at login", self)
        self.loginBox.setObjectName("loginBox")
        self.loginBox.clicked.connect(
            lambda on: self.login_wanted.emit(on)
        )
        interval_row.addWidget(self.loginBox)
        layout.addLayout(interval_row)
        self.statusLabel = plain_label("", "statusLabel")
        layout.addWidget(self.statusLabel)
        bottom = QHBoxLayout()
        self.backButton = button("Back", "backButton")
        self.detailsButton = button("Details…", "detailsButton")
        self.nowButton = button("Upload now", "nowButton")
        self.backButton.clicked.connect(self.back_wanted.emit)
        self.detailsButton.clicked.connect(self.details_wanted.emit)
        self.nowButton.clicked.connect(self.now_wanted.emit)
        bottom.addWidget(self.backButton)
        bottom.addStretch(1)
        bottom.addWidget(self.detailsButton)
        bottom.addWidget(self.nowButton)
        layout.addLayout(bottom)
        self.foldersView.itemSelectionChanged.connect(
            self._selection_changed
        )
        self.detailsButton.setVisible(False)
        self._refresh()

    def set_folders(
        self, rows: list[tuple[Path, str, bool]]
    ) -> None:
        """Replace the shown folders.

        The same folders again only get their new state, so that this
        does not disturb a user who is in the list.
        """
        selected = self._selected_path()
        same = [row[0] for row in rows] == [row[0] for row in self._rows]
        self._rows = list(rows)
        if same:
            for index, (_folder, state, anyway) in enumerate(rows):
                item = self.foldersView.topLevelItem(index)
                self._set_state(item, state, anyway)
            if selected is None:
                self._select(self._first_question())
            self._refresh()
            return
        self.foldersView.clear()
        for folder, state, anyway in rows:
            item = QTreeWidgetItem()
            text = escape_text(str(folder))
            item.setText(0, text)
            item.setToolTip(0, _tool_tip(text))
            item.setData(0, Qt.ItemDataRole.UserRole, folder)
            self._set_state(item, state, anyway)
            self.foldersView.addTopLevelItem(item)
        if selected not in [row[0] for row in rows]:
            selected = self._first_question()
        self._select(selected)
        self._refresh()

    def _set_state(
        self, item: QTreeWidgetItem, state: str, anyway: bool
    ) -> None:
        """Show the state of one folder."""
        text = escape_text(state)
        item.setText(1, text)
        item.setToolTip(1, _tool_tip(text))
        item.setData(0, Qt.ItemDataRole.UserRole + 1, anyway)

    def _first_question(self) -> Path | None:
        """Return the first folder that waits for "Upload anyway"."""
        for folder, _state, anyway in self._rows:
            if anyway:
                return folder
        return None

    def _select(self, wanted: Path | None) -> None:
        """Select the row of the folder ``wanted``."""
        for index, row in enumerate(self._rows):
            if row[0] == wanted:
                item = self.foldersView.topLevelItem(index)
                self.foldersView.setCurrentItem(item)

    def set_every(self, minutes: int) -> None:
        """Show ``minutes`` without sending ``every_chosen``."""
        for index in range(self.everyBox.count()):
            if self.everyBox.itemData(index) == minutes:
                self.everyBox.blockSignals(True)
                try:
                    self.everyBox.setCurrentIndex(index)
                finally:
                    self.everyBox.blockSignals(False)
                return

    def set_login(self, on: bool) -> None:
        """Show whether CloudVault starts at login."""
        self.loginBox.setChecked(on)

    def set_running(self, running: bool) -> None:
        """Disable "Upload now" while an upload runs."""
        self._running = running
        self._refresh()

    def set_details(self, there: bool) -> None:
        """Show "Details…" only when there are details."""
        self.detailsButton.setVisible(there)

    def show_status(self, text: str) -> None:
        """Show ``text`` as the status."""
        self.statusLabel.setText(text)

    def show_error(self, text: str) -> None:
        """Show an error, or hide the banner when empty."""
        self.errorBanner.show_text(text)

    def add_folder(self, path: Path) -> None:
        """Send the folder picked for automatic uploads."""
        self.add_wanted.emit(path)

    def _selected_path(self) -> Path | None:
        """Return the selected folder, or None."""
        selected = self.foldersView.selectedItems()
        if not selected:
            return None
        data = selected[0].data(0, Qt.ItemDataRole.UserRole)
        if isinstance(data, Path):
            return data
        return None

    def _selection_changed(self) -> None:
        """Update the buttons after the selection changes."""
        self._refresh()

    def _refresh(self) -> None:
        """Enable buttons and show what fits the selection."""
        selected = self.foldersView.selectedItems()
        self.removeButton.setEnabled(bool(selected))
        anyway = False
        if selected:
            anyway = bool(
                selected[0].data(0, Qt.ItemDataRole.UserRole + 1)
            )
        self.anywayButton.setVisible(bool(selected) and anyway)
        self.nowButton.setEnabled(bool(self._rows) and not self._running)

    def _remove_selected(self) -> None:
        """Send the selected folder for removal."""
        path = self._selected_path()
        if path is not None:
            self.remove_wanted.emit(path)

    def _anyway_selected(self) -> None:
        """Send the selected folder for an upload anyway."""
        path = self._selected_path()
        if path is not None:
            self.anyway_wanted.emit(path)

    def _every_activated(self, index: int) -> None:
        """Send the interval chosen by the user."""
        data = self.everyBox.itemData(index)
        if isinstance(data, int):
            self.every_chosen.emit(data)

    def _choose_folder(self) -> None:
        """Open a non-blocking dialog for an existing folder."""
        dialog = QFileDialog(self)
        dialog.setFileMode(QFileDialog.FileMode.Directory)
        dialog.setOption(QFileDialog.Option.ShowDirsOnly, True)
        dialog.fileSelected.connect(self._folder_picked)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dialog.open()

    def _folder_picked(self, path: str) -> None:
        """Send the folder picked in the dialog."""
        if is_changed_name(path):
            self.show_error(CHANGED_FOLDER)
            return
        self.show_error("")
        self.add_folder(Path(path))
