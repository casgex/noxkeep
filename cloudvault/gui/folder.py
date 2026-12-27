"""Dialog that asks for the name of a new folder."""

from collections.abc import Callable, Collection

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLineEdit,
    QVBoxLayout,
)

from cloudvault._text import escape_text
from cloudvault.gui.widgets import Banner, button, plain_label


class FolderDialog(QDialog):
    """Ask for the name of a new folder in ``place``."""

    name_chosen = Signal(str)

    def __init__(
        self,
        place: str,
        taken: Collection[str],
        check: Callable[[str], str],
        parent=None,
    ) -> None:
        """Create the dialog for a new folder in ``place``.

        ``taken`` holds names already there and ``check(name)``
        returns an error text for other disallowed names, or "".
        """
        super().__init__(parent)
        self._taken = taken
        self._check = check
        self.setWindowTitle("New folder")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        if place:
            text = f'New folder in "{escape_text(place)}"'
        else:
            text = "New folder at the top of the vault"
        self._place_label = plain_label(text, "placeLabel")

        self._name_edit = QLineEdit()
        self._name_edit.setObjectName("nameEdit")
        self._name_edit.setPlaceholderText("Name")

        self._error_banner = Banner("error", "errorBanner")

        self._back_button = button("Back", "backButton")
        self._create_button = button("Create", "createButton")
        self._create_button.setDefault(True)
        self._create_button.setEnabled(False)

        self._back_button.clicked.connect(self.reject)
        self._create_button.clicked.connect(self._create)
        self._name_edit.textChanged.connect(self._on_text_changed)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self._back_button)
        buttons.addWidget(self._create_button)

        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        layout.addWidget(self._place_label)
        layout.addWidget(self._name_edit)
        layout.addWidget(self._error_banner)
        layout.addLayout(buttons)

        self._name_edit.setFocus()

    def _on_text_changed(self, text: str) -> None:
        """Enable Create for a non-empty name and hide the banner."""
        self._create_button.setEnabled(bool(text))
        self._error_banner.show_text("")

    def _create(self) -> None:
        """Check the name as typed; create it or show the error."""
        name = self._name_edit.text()
        if not name.strip():
            error = "Type a name."
        elif "/" in name:
            error = 'A name cannot have a "/" in it.'
        elif name in self._taken:
            error = "This name is already there."
        else:
            error = self._check(name)
        if error:
            self._error_banner.show_text(escape_text(error))
            self.adjustSize()
            return
        self.accept()
        self.name_chosen.emit(name)
