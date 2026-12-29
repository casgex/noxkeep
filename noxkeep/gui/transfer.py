"""Upload, restore, progress and result screens."""

from collections import Counter
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QListWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from noxkeep._text import escape_text, format_size
from noxkeep.control import Progress
from noxkeep.gui.files import paths_from_urls
from noxkeep.gui.neon import NeonBar, NeonCheck
from noxkeep.gui.text import step_text
from noxkeep.gui.widgets import (
    CHANGED_FOLDER,
    Banner,
    ElidedLabel,
    button,
    is_changed_name,
    narrow_column,
    plain_label,
    title_label,
)


def _without_dots(path: Path) -> Path:
    """Return ``path`` without "..", so that its real name is shown."""
    if ".." not in path.parts:
        return path
    if path.name == "..":
        return path.resolve()
    return path.parent.resolve() / path.name


class UploadPage(QWidget):
    """Choose files or folders to upload to the vault."""

    start_wanted = Signal(object, bool)
    back_wanted = Signal()

    def __init__(
        self,
        existing: set[str],
        into: str = "",
        parent: QWidget | None = None,
    ) -> None:
        """Create the page for the names already in the folder ``into``."""
        super().__init__(parent)
        self.setAcceptDrops(True)
        self._existing = set(existing)
        self._sources: list[Path] = []
        layout = QVBoxLayout(self)
        title = "Upload"
        if into:
            title = f'Upload to "{escape_text(into)}"'
        layout.addWidget(title_label(title, capitals=not into))
        self.sourcesView = QTreeWidget(self)
        self.sourcesView.setObjectName("sourcesView")
        self.sourcesView.setHeaderLabels(
            ["File or folder", "In the vault"]
        )
        self.sourcesView.setRootIsDecorated(False)
        self.sourcesView.setAlternatingRowColors(True)
        self.sourcesView.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self.sourcesView.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        header = self.sourcesView.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(
            1, QHeaderView.ResizeMode.ResizeToContents
        )
        layout.addWidget(self.sourcesView)
        row = QHBoxLayout()
        self.filesButton = button("Add files…", "filesButton", "file")
        self.folderButton = button(
            "Add folder…", "folderButton", "folder"
        )
        self.removeButton = button("Remove", "removeButton", "remove")
        self.filesButton.clicked.connect(self._choose_files)
        self.folderButton.clicked.connect(self._choose_folder)
        self.removeButton.clicked.connect(self._remove_selected)
        row.addWidget(self.filesButton)
        row.addWidget(self.folderButton)
        row.addWidget(self.removeButton)
        row.addStretch(1)
        layout.addLayout(row)
        self.againBox = NeonCheck(
            "Send unchanged files again too", self
        )
        self.againBox.setObjectName("againBox")
        layout.addWidget(self.againBox)
        self.errorBanner = Banner("error", "errorBanner")
        layout.addWidget(self.errorBanner)
        bottom = QHBoxLayout()
        self.backButton = button("Back", "backButton")
        self.startButton = button("Upload", "startButton")
        self.startButton.setDefault(True)
        self.backButton.clicked.connect(self.back_wanted.emit)
        self.startButton.clicked.connect(self._start)
        bottom.addWidget(self.backButton)
        bottom.addStretch(1)
        bottom.addWidget(self.startButton)
        layout.addLayout(bottom)
        self.sourcesView.itemSelectionChanged.connect(
            self._selection_changed
        )
        self._refresh()

    def _selection_changed(self) -> None:
        """Allow to remove rows only when some are selected."""
        self.removeButton.setEnabled(
            bool(self.sourcesView.selectedItems())
        )

    def _refresh(self) -> None:
        """Enable or disable buttons and show duplicate names."""
        self._selection_changed()
        names = Counter(path.name for path in self._sources)
        duplicate = ""
        for path in self._sources:
            if names[path.name] > 1:
                duplicate = path.name
                break
        if duplicate:
            self.errorBanner.show_text(
                'Two entries are called '
                f'"{escape_text(duplicate)}". Upload them one '
                "after the other."
            )
        else:
            self.errorBanner.show_text("")
        self.startButton.setEnabled(
            bool(self._sources) and not duplicate
        )

    def _start(self) -> None:
        """Send the chosen sources and the ``again`` choice."""
        self.start_wanted.emit(
            list(self._sources), self.againBox.isChecked()
        )

    def _add_item(self, path: Path) -> None:
        """Add one tree row for ``path``."""
        item = QTreeWidgetItem()
        item.setText(0, escape_text(str(path)))
        if path.name in self._existing:
            item.setText(
                1,
                'replaces or updates "'
                f"{escape_text(path.name)}\"",
            )
        else:
            item.setText(1, "new")
        self.sourcesView.addTopLevelItem(item)

    def add_sources(self, paths: list[Path]) -> None:
        """Add ``paths`` that are not in the list already."""
        for path in map(_without_dots, paths):
            if path not in self._sources:
                self._sources.append(path)
                self._add_item(path)
        self._refresh()

    def sources(self) -> list[Path]:
        """Return the chosen sources in the order added."""
        return list(self._sources)

    def show_error(self, text: str) -> None:
        """Show an already escaped error text."""
        self.errorBanner.show_text(text)

    def _choose_files(self) -> None:
        """Open a non-blocking dialog to pick files."""
        dialog = QFileDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dialog.setFileMode(QFileDialog.FileMode.ExistingFiles)
        dialog.filesSelected.connect(self._files_picked)
        dialog.open()

    def _files_picked(self, files: list[str]) -> None:
        """Add the files picked in the dialog."""
        self._add_picked(files)

    def _choose_folder(self) -> None:
        """Open a non-blocking dialog to pick a folder."""
        dialog = QFileDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dialog.setFileMode(QFileDialog.FileMode.Directory)
        dialog.setOption(QFileDialog.Option.ShowDirsOnly, True)
        dialog.fileSelected.connect(self._folder_picked)
        dialog.open()

    def _folder_picked(self, folder: str) -> None:
        """Add the folder picked in the dialog."""
        self._add_picked([folder])

    def _add_picked(self, names: list[str]) -> None:
        """Add names from a dialog, but none that Qt may have changed."""
        good = [name for name in names if not is_changed_name(name)]
        self.add_sources([Path(name) for name in good])
        if len(good) < len(names):
            self.show_error(
                "A name with unusual characters cannot be chosen here. "
                "Drag that file into the window instead."
            )

    def _remove_selected(self) -> None:
        """Remove the selected rows from the list."""
        rows = [
            self.sourcesView.indexOfTopLevelItem(item)
            for item in self.sourcesView.selectedItems()
        ]
        # The rows are in the order of the list; never read a name back.
        for row in sorted(rows, reverse=True):
            del self._sources[row]
            self.sourcesView.takeTopLevelItem(row)
        self._refresh()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        """Accept a drag only with local file URLs."""
        if event.mimeData().hasUrls() and any(
            url.isLocalFile() for url in event.mimeData().urls()
        ):
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        """Add the dropped local files to the list."""
        urls = [
            url for url in event.mimeData().urls() if url.isLocalFile()
        ]
        if urls:
            event.acceptProposedAction()
            self.add_sources(paths_from_urls(urls))


class RestorePage(QWidget):
    """Choose a folder to restore files into."""

    start_wanted = Signal(object, object, bool)
    back_wanted = Signal()

    def __init__(
        self,
        paths: list[str] | None,
        count_text: str,
        parent: QWidget | None = None,
    ) -> None:
        """Create the page for ``paths`` and a summary text."""
        super().__init__(parent)
        self._paths = paths
        self._destination: Path | None = None
        layout = narrow_column(self)
        layout.addWidget(title_label("Restore"))
        if paths is None:
            what = "Everything in the vault"
        else:
            lines = [escape_text(path) for path in paths[:5]]
            if len(paths) > 5:
                lines.append(f"and {len(paths) - 5} more")
            what = "\n".join(lines)
        self.whatLabel = plain_label(what, "whatLabel")
        layout.addWidget(self.whatLabel)
        self.countLabel = plain_label(count_text, "countLabel")
        layout.addWidget(self.countLabel)
        self.destinationLabel = ElidedLabel("destinationLabel")
        self.destinationLabel.show_text("No folder chosen yet")
        layout.addWidget(self.destinationLabel)
        self.chooseButton = button("Choose folder…", "chooseButton")
        self.chooseButton.clicked.connect(self._choose_folder)
        layout.addWidget(self.chooseButton)
        self.overwriteBox = NeonCheck(
            "Replace files that already exist there", self
        )
        self.overwriteBox.setObjectName("overwriteBox")
        self.overwriteBox.toggled.connect(self._overwrite_changed)
        layout.addWidget(self.overwriteBox)
        self.warningBanner = Banner("warning", "warningBanner")
        layout.addWidget(self.warningBanner)
        layout.addWidget(
            plain_label("The files keep their folders from the vault.")
        )
        self.errorBanner = Banner("error", "errorBanner")
        layout.addWidget(self.errorBanner)
        bottom = QHBoxLayout()
        self.backButton = button("Back", "backButton")
        self.startButton = button("Restore", "startButton")
        self.startButton.setDefault(True)
        self.backButton.clicked.connect(self.back_wanted.emit)
        self.startButton.clicked.connect(self._start)
        bottom.addWidget(self.backButton)
        bottom.addStretch(1)
        bottom.addWidget(self.startButton)
        layout.addLayout(bottom)
        self._refresh()

    def _refresh(self) -> None:
        """Enable the main button only with a folder."""
        self.startButton.setEnabled(self._destination is not None)

    def _start(self) -> None:
        """Send the paths, folder and overwrite choice."""
        if self._destination is not None:
            self.start_wanted.emit(
                self._paths,
                self._destination,
                self.overwriteBox.isChecked(),
            )

    def _overwrite_changed(self, checked: bool) -> None:
        """Show the warning only while overwriting is ticked."""
        if checked:
            self.warningBanner.show_text(
                "Files with the same name in this folder "
                "will be lost."
            )
        else:
            self.warningBanner.show_text("")

    def _choose_folder(self) -> None:
        """Open a non-blocking dialog to pick a folder."""
        dialog = QFileDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dialog.setFileMode(QFileDialog.FileMode.Directory)
        dialog.setOption(QFileDialog.Option.ShowDirsOnly, True)
        dialog.fileSelected.connect(self._folder_picked)
        dialog.open()

    def _folder_picked(self, folder: str) -> None:
        """Use the folder picked in the dialog."""
        if is_changed_name(folder):
            self.show_error(CHANGED_FOLDER)
            return
        self.show_error("")
        self.set_destination(Path(folder))

    def set_destination(self, folder: Path) -> None:
        """Set the folder to restore into."""
        self._destination = folder
        self.destinationLabel.show_text(f"To: {folder}")
        self._refresh()

    def show_error(self, text: str) -> None:
        """Show an already escaped error text."""
        self.errorBanner.show_text(text)


class ProgressPage(QWidget):
    """Show the progress of one operation."""

    cancel_wanted = Signal()
    skip_wanted = Signal()

    def __init__(
        self,
        title: str,
        parent: QWidget | None = None,
        *,
        in_parts: bool = False,
    ) -> None:
        """Create the page with its title.

        Work ``in_parts`` can be cancelled while one of them finishes.
        """
        super().__init__(parent)
        self._in_parts = in_parts
        self._cancelling = False
        self._too_late = False
        layout = narrow_column(self)
        self.titleLabel = title_label(title)
        layout.addWidget(self.titleLabel)
        self.stepLabel = plain_label("", "stepLabel")
        layout.addWidget(self.stepLabel)
        self.pathLabel = ElidedLabel("pathLabel")
        layout.addWidget(self.pathLabel)
        self.bar = NeonBar()
        self.bar.setObjectName("bar")
        self.bar.setRange(0, 0)
        layout.addWidget(self.bar)
        self.amountLabel = plain_label("", "amountLabel")
        layout.addWidget(self.amountLabel)
        row = QHBoxLayout()
        self.cancelButton = button("Cancel", "cancelButton")
        self.skipButton = button("Stop cleaning up", "skipButton")
        self.cancelButton.clicked.connect(self.cancel_wanted.emit)
        self.skipButton.clicked.connect(self._skip)
        self.skipButton.hide()
        row.addWidget(self.cancelButton)
        row.addWidget(self.skipButton)
        row.addStretch(1)
        layout.addLayout(row)

    def _skip(self) -> None:
        """Ask once to stop the clean-up."""
        self.skipButton.setEnabled(False)
        self.skip_wanted.emit()

    def show_progress(self, progress: Progress) -> None:
        """Show one ``Progress`` report."""
        if progress.step != "cleaning up":
            if not self._cancelling:
                self.stepLabel.setText(step_text(progress.step))
        else:
            self._cancelling = False
            self.stepLabel.setText(step_text(progress.step))
        self.pathLabel.show_text(progress.path)
        if progress.step in ("finishing", "cleaning up"):
            if progress.file_total > 0:
                self.bar.setRange(0, 1000)
                self.bar.setValue(
                    progress.file_done * 1000 // progress.file_total
                )
            else:
                self.bar.setRange(0, 0)
        elif progress.bytes_total > 0:
            self.bar.setRange(0, 1000)
            self.bar.setValue(
                progress.bytes_done * 1000 // progress.bytes_total
            )
        elif progress.files_total > 0:
            self.bar.setRange(0, 1000)
            self.bar.setValue(
                progress.files_done * 1000 // progress.files_total
            )
        else:
            self.bar.setRange(0, 0)
        if progress.files_total > 0 and progress.step != "cleaning up":
            self.amountLabel.setText(
                f"{progress.files_done:,} of {progress.files_total:,} "
                f"files, {format_size(progress.bytes_done)} of "
                f"{format_size(progress.bytes_total)}"
            )
        else:
            self.amountLabel.setText("")
        if progress.step == "cleaning up":
            self.skipButton.setVisible(True)
            self.cancelButton.setVisible(False)
        elif progress.step == "finishing":
            # With files to delete, the new version is already safe.
            self.skipButton.setVisible(progress.file_total > 0)
            self.cancelButton.setVisible(True)
            self.cancelButton.setEnabled(
                self._in_parts
                and not self._cancelling
                and not self._too_late
            )
        else:
            self.skipButton.setVisible(False)
            self.cancelButton.setVisible(True)
            self.cancelButton.setEnabled(
                not self._cancelling and not self._too_late
            )

    def set_cancelling(self) -> None:
        """Show that cancelling was asked for."""
        self._cancelling = True
        self.cancelButton.setEnabled(False)
        self.stepLabel.setText("Cancelling…")

    def set_too_late(self) -> None:
        """Show that cancelling is no longer possible."""
        self._too_late = True
        self.cancelButton.setEnabled(False)
        self.cancelButton.setText("Too late to cancel")


class ResultPage(QWidget):
    """Show the result of one operation."""

    done_wanted = Signal()

    def __init__(
        self,
        title: str,
        summary: str,
        problem: str = "",
        details: list[str] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        """Create the page with its texts, already escaped."""
        super().__init__(parent)
        layout = narrow_column(self, 800, fill=bool(details))
        self.titleLabel = title_label(title)
        layout.addWidget(self.titleLabel)
        self.summaryLabel = plain_label(summary, "summaryLabel")
        layout.addWidget(self.summaryLabel)
        self.problemBanner = Banner("error", "problemBanner")
        if problem:
            self.problemBanner.show_text(problem)
        layout.addWidget(self.problemBanner)
        self.detailsList = QListWidget(self)
        self.detailsList.setObjectName("detailsList")
        self.detailsList.setWordWrap(True)
        shown = details or []
        for detail in shown[:1000]:
            self.detailsList.addItem(detail)
        if len(shown) > 1000:
            self.detailsList.addItem(f"and {len(shown) - 1000:,} more")
        self.detailsList.setVisible(bool(shown))
        layout.addWidget(self.detailsList)
        self.doneButton = button("Done", "doneButton")
        self.doneButton.setDefault(True)
        self.doneButton.clicked.connect(self.done_wanted.emit)
        layout.addWidget(self.doneButton)
