"""Import screens: ask once, then choose what to bring in."""

from PySide6.QtCore import QAbstractItemModel, QModelIndex, Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from noxkeep._text import count_all, escape_text, format_size
from noxkeep.gui.neon import NeonBoxes, NeonCheck
from noxkeep.gui.widgets import (
    Banner,
    button,
    narrow_column,
    plain_label,
    title_label,
    tool_tip,
)
from noxkeep.source import CloudFile, CloudListing


class OfferPage(QWidget):
    """Ask once, after a new vault was made, about importing."""

    import_wanted = Signal()
    later_wanted = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        """Create the page with the question and two buttons."""
        super().__init__(parent)
        layout = narrow_column(self)
        layout.addWidget(title_label("Your vault is ready"))
        layout.addWidget(
            plain_label(
                "Do you want to bring in the files that are "
                "already in your cloud?"
            )
        )
        row = QHBoxLayout()
        later = button("Not now", "laterButton")
        bring = button("Import…", "importButton")
        bring.setDefault(True)
        later.clicked.connect(self.later_wanted.emit)
        bring.clicked.connect(self.import_wanted.emit)
        row.addWidget(later)
        row.addWidget(bring)
        layout.addLayout(row)
        self.setFocusProxy(bring)
        bring.setFocus()


class _Node:
    """One row of the cloud tree: a folder or a file."""

    __slots__ = ("name", "parent", "row", "children", "file", "size",
                 "state")

    def __init__(
        self,
        name: str,
        parent: "_Node | None",
        file: CloudFile | None = None,
    ) -> None:
        """Create a ticked node and add it to ``parent``."""
        self.name = name
        self.parent = parent
        self.row = 0
        self.children: list[_Node] = []
        self.file = file
        self.size = 0 if file is None else max(file.size, 0)
        self.state = Qt.CheckState.Checked
        if parent is not None:
            parent.children.append(self)


class CloudModel(QAbstractItemModel):
    """The cloud listing as a tree of plain Python nodes.

    The tree holds every node, so none is freed while Qt points to it.
    """

    changed = Signal()

    def __init__(
        self, listing: CloudListing, parent: QWidget | None = None
    ) -> None:
        """Build the tree once from ``listing``; all boxes ticked."""
        super().__init__(parent)
        self._root = _Node("", None)
        folders = {"": self._root}

        def folder(path: str) -> _Node:
            """Return the folder at ``path``, made with those above."""
            missing = []
            while path not in folders:
                missing.append(path)
                path = path.rpartition("/")[0]
            for one in reversed(missing):
                folders[one] = _Node(
                    one.rpartition("/")[2], folders[path]
                )
                path = one
            return folders[path]

        # In the order of the listing, and two with one path are two rows.
        self._listed_folders = [
            (path, folder(path))
            for path in dict.fromkeys(listing.folders) if path
        ]
        self._files = []
        for file in listing.files:
            above, _sep, name = file.path.rpartition("/")
            self._files.append(_Node(name, folder(above), file))
        order = [self._root]
        for node in order:  # grows while it is read: parents come first
            node.children.sort(
                key=lambda child: (
                    child.file is not None,
                    child.name.casefold(),
                )
            )
            for row, child in enumerate(node.children):
                child.row = row
            order.extend(node.children)
        for node in reversed(order[1:]):
            node.parent.size += node.size

    def _node(self, index: QModelIndex) -> _Node:
        """Return the node of ``index``, the top for an invalid one."""
        return index.internalPointer() if index.isValid() else self._root

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        """Return how many rows ``parent`` has."""
        if parent.column() > 0:
            return 0
        return len(self._node(parent).children)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        """Return the two columns, Name and Size."""
        return 2

    def index(
        self,
        row: int,
        column: int,
        parent: QModelIndex = QModelIndex(),
    ) -> QModelIndex:
        """Return the index for ``row`` and ``column`` under ``parent``."""
        children = self._node(parent).children
        if (
            parent.column() > 0
            or not 0 <= row < len(children)
            or not 0 <= column < 2
        ):
            return QModelIndex()
        return self.createIndex(row, column, children[row])

    def parent(self, index: QModelIndex) -> QModelIndex:
        """Return the index of the parent of ``index``."""
        node = self._node(index).parent
        if node is None or node is self._root:
            return QModelIndex()
        return self.createIndex(node.row, 0, node)

    def data(
        self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole
    ) -> object:
        """Return the text, box state or alignment for ``index``."""
        if not index.isValid():
            return None
        node = index.internalPointer()
        if role == Qt.ItemDataRole.DisplayRole:
            if index.column() == 0:
                return escape_text(node.name)
            if node.file is not None and node.file.size < 0:
                return ""
            return format_size(node.size)
        if role == Qt.ItemDataRole.ToolTipRole and index.column() == 0:
            # The list cuts long names.
            return tool_tip(node.name)
        if role == Qt.ItemDataRole.CheckStateRole and index.column() == 0:
            return node.state
        if role == Qt.ItemDataRole.TextAlignmentRole and index.column() == 1:
            return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        return None

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> str | None:
        """Return the column names for the header."""
        if (
            orientation == Qt.Orientation.Horizontal
            and role == Qt.ItemDataRole.DisplayRole
            and 0 <= section < 2
        ):
            return ("Name", "Size")[section]
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        """Return the flags for ``index``; column 0 has a box."""
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        result = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if index.column() == 0:
            result |= Qt.ItemFlag.ItemIsUserCheckable
        return result

    def setData(
        self,
        index: QModelIndex,
        value: object,
        role: int = Qt.ItemDataRole.EditRole,
    ) -> bool:
        """Tick or untick ``index`` and everything below it."""
        if (
            not index.isValid()
            or index.column() != 0
            or role != Qt.ItemDataRole.CheckStateRole
        ):
            return False
        # A click on a box gives a plain number.
        state = Qt.CheckState(value)
        if state == Qt.CheckState.PartiallyChecked:
            return False
        node = index.internalPointer()
        self._set_below(node, state)
        roles = [Qt.ItemDataRole.CheckStateRole]
        self.dataChanged.emit(index, index, roles)
        above = node.parent
        while above is not self._root:
            states = {child.state for child in above.children}
            above.state = (
                states.pop() if len(states) == 1
                else Qt.CheckState.PartiallyChecked
            )
            changed = self.createIndex(above.row, 0, above)
            self.dataChanged.emit(changed, changed, roles)
            above = above.parent
        self.changed.emit()
        return True

    def _set_below(self, node: _Node, state: Qt.CheckState) -> None:
        """Set the box of ``node`` and of everything in it."""
        stack = [node]
        while stack:
            child = stack.pop()
            child.state = state
            stack.extend(child.children)

    def set_all(self, state: Qt.CheckState) -> None:
        """Tick or untick everything, with one signal for all."""
        rows = self._root.children
        if not rows:
            return
        self._set_below(self._root, state)
        self.dataChanged.emit(
            self.index(0, 0),
            self.index(len(rows) - 1, 0),
            [Qt.ItemDataRole.CheckStateRole],
        )
        self.changed.emit()

    def all_state(self) -> Qt.CheckState:
        """Return the state of the top rows taken together."""
        states = {node.state for node in self._root.children}
        if len(states) == 1:
            return states.pop()
        return Qt.CheckState.PartiallyChecked

    def toggle(self, index: QModelIndex) -> None:
        """Tick the row of ``index``, or untick it if fully ticked."""
        box = index.siblingAtColumn(0)
        state = Qt.CheckState.Checked
        if self._node(box).state == state:
            state = Qt.CheckState.Unchecked
        self.setData(box, state, Qt.ItemDataRole.CheckStateRole)

    def ticked_files(self) -> list[CloudFile]:
        """Return the ticked files in the order of the listing."""
        return [
            node.file for node in self._files
            if node.state == Qt.CheckState.Checked
        ]

    def ticked_empty_folders(self) -> list[str]:
        """Return the ticked folders that have nothing in them."""
        return [
            path for path, node in self._listed_folders
            if not node.children and node.state == Qt.CheckState.Checked
        ]


class _CloudView(QTreeView):
    """A tree whose space bar works in both columns."""

    def keyPressEvent(self, event: QKeyEvent) -> None:
        """Change the box of the current row with the space bar."""
        if (
            event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Select)
            and self.currentIndex().isValid()
        ):
            self.model().toggle(self.currentIndex())
            return
        super().keyPressEvent(event)


class _AllBox(NeonCheck):
    """A box that a click never makes partly ticked."""

    def nextCheckState(self) -> None:
        """Tick, or untick if fully ticked."""
        self.setCheckState(
            Qt.CheckState.Unchecked
            if self.checkState() == Qt.CheckState.Checked
            else Qt.CheckState.Checked
        )


# The tool tip must fit on a screen.
_MOST_NAMES = 50


def _show_left_out(banner: Banner, reason: str, paths: list[str]) -> None:
    """Show a short line about what stays outside, if anything.

    More names are in the tool tip.
    """
    if not paths:
        return
    names = ", ".join(escape_text(path) for path in paths[:3])
    if len(paths) > 3:
        names += f" and {len(paths) - 3:,} more"
    banner.show_text(f"{reason}, so left out: {names}")
    lines = paths[:_MOST_NAMES]
    if len(paths) > _MOST_NAMES:
        lines = [*lines, f"and {len(paths) - _MOST_NAMES:,} more"]
    banner.setToolTip(tool_tip(*lines))


class ImportPage(QWidget):
    """Choose which files from the cloud go into the vault."""

    start_wanted = Signal(object, object)
    back_wanted = Signal()

    def __init__(
        self, listing: CloudListing, parent: QWidget | None = None
    ) -> None:
        """Create the page for one listing of the cloud."""
        super().__init__(parent)
        self._free = listing.free
        layout = QVBoxLayout(self)
        layout.addWidget(title_label("Import from the cloud"))
        # Made before the list, so that Tab goes from top to bottom.
        self.allBox = _AllBox("Everything", self)
        self.allBox.setObjectName("allBox")
        self.cloudView = _CloudView(self)
        self.cloudView.setObjectName("cloudView")
        self.cloudView.setAccessibleName("Files in your cloud")
        self._model = CloudModel(listing, self)
        self.cloudView.setModel(self._model)
        self.cloudView.setItemDelegateForColumn(0, NeonBoxes(self.cloudView))
        self.cloudView.setUniformRowHeights(True)
        self.cloudView.setAllColumnsShowFocus(True)
        self.cloudView.setAlternatingRowColors(True)
        self.cloudView.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        header = self.cloudView.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.resizeSection(
            1, self.fontMetrics().horizontalAdvance("1023.9 MiB") + 40
        )
        above = QHBoxLayout()
        above.setSpacing(0)
        # Over the boxes of the top rows.
        above.addSpacing(self.cloudView.indentation() + 6)
        above.addWidget(self.allBox)
        above.addStretch(1)
        layout.addLayout(above)
        layout.addWidget(self.cloudView, 1)
        self.emptyLabel = plain_label(
            "There is nothing to import."
            if listing.unreadable or listing.unsupported
            else "There are no files in your cloud.",
            "emptyLabel",
        )
        self.emptyLabel.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.emptyLabel, 1)
        self.amountLabel = plain_label("", "amountLabel")
        layout.addWidget(self.amountLabel)
        self.unreadableBanner = Banner("info", "unreadableBanner")
        _show_left_out(
            self.unreadableBanner, "Locked by your cloud", listing.unreadable
        )
        layout.addWidget(self.unreadableBanner)
        self.unsupportedBanner = Banner("info", "unsupportedBanner")
        _show_left_out(
            self.unsupportedBanner, "No Office format", listing.unsupported
        )
        layout.addWidget(self.unsupportedBanner)
        self.warningBanner = Banner("warning", "warningBanner")
        layout.addWidget(self.warningBanner)
        self.keepLabel = plain_label(
            "The originals stay in your cloud.", "keepLabel"
        )
        layout.addWidget(self.keepLabel)
        self.errorBanner = Banner("error", "errorBanner")
        layout.addWidget(self.errorBanner)
        bottom = QHBoxLayout()
        self.backButton = button("Back", "backButton")
        self.startButton = button("Import", "startButton")
        self.startButton.setDefault(True)
        self.backButton.clicked.connect(self.back_wanted.emit)
        self.startButton.clicked.connect(self._start)
        bottom.addWidget(self.backButton)
        bottom.addStretch(1)
        bottom.addWidget(self.startButton)
        layout.addLayout(bottom)
        empty = not listing.files and not listing.folders
        self.emptyLabel.setVisible(empty)
        for widget in (
            self.allBox, self.cloudView, self.amountLabel, self.keepLabel
        ):
            widget.setVisible(not empty)
        self.setFocusProxy(self.backButton if empty else self.cloudView)
        self.cloudView.setCurrentIndex(self._model.index(0, 0))
        self.setFocus()
        self.allBox.clicked.connect(
            lambda: self._model.set_all(self.allBox.checkState())
        )
        self._model.changed.connect(self._model_changed)
        self._refresh()

    def _model_changed(self) -> None:
        """Repaint open folders and refresh the amounts."""
        self.cloudView.viewport().update()
        self._refresh()

    def _refresh(self) -> None:
        """Show how much is ticked, warn if too much, gate Import."""
        self.allBox.setCheckState(self._model.all_state())
        files = self._model.ticked_files()
        folders = self._model.ticked_empty_folders()
        total = sum(max(file.size, 0) for file in files)
        self.amountLabel.setText(
            count_all(len(files), len(folders), f" ({format_size(total)})")
        )
        if self._free is not None and total > self._free:
            self.warningBanner.show_text(
                f"Your cloud has only {format_size(self._free)} free."
            )
        else:
            self.warningBanner.show_text("")
        self.startButton.setEnabled(bool(files or folders))

    def _start(self) -> None:
        """Send the ticked files and empty folders."""
        self.start_wanted.emit(
            self._model.ticked_files(),
            self._model.ticked_empty_folders(),
        )

    def show_error(self, text: str) -> None:
        """Show an already escaped error text."""
        self.errorBanner.show_text(text)
