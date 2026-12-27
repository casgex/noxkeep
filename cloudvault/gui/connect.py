"""The screen to connect a cloud account."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from cloudvault._text import escape_text
from cloudvault.gui.widgets import (
    Banner,
    button,
    narrow_column,
    plain_label,
    title_label,
)


class ConnectPage(QWidget):
    """Show how to connect a OneDrive account."""

    back_wanted = Signal()
    start_wanted = Signal()
    cancel_wanted = Signal()
    browser_wanted = Signal(str)
    drive_chosen = Signal(str)

    def __init__(self, parent=None) -> None:
        """Create the connect screen."""
        super().__init__(parent)
        self._url = ""
        self._blocked = False
        layout = narrow_column(self)
        layout.addWidget(title_label("Connect a cloud account"))
        self.views = QStackedWidget()
        self.views.setObjectName("views")
        layout.addWidget(self.views)
        self._build_choice()
        self._build_waiting()
        self._build_drives()
        self.views.setCurrentIndex(0)

    def _build_choice(self) -> None:
        """Build the first view, with the introduction."""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        intro = "\n\n".join(
            [
                "You sign in to Microsoft in your browser. "
                "CloudVault never sees your password.",
                "Microsoft asks if rclone may read and change "
                "all files in your OneDrive. rclone is the "
                "program that CloudVault uses for the "
                "transfer. CloudVault only uses the folder "
                "you choose for the vault.",
                "rclone keeps the access in its settings on "
                "this computer. You can take it back at any "
                "time in your Microsoft account.",
            ]
        )
        layout.addWidget(plain_label(intro, "introLabel"))
        self.error_banner = Banner("error", "errorBanner")
        layout.addWidget(self.error_banner)
        self.onedrive_button = button("OneDrive", "onedriveButton")
        self.back_button = button("Back", "backButton")
        layout.addWidget(self.onedrive_button)
        layout.addWidget(self.back_button)
        layout.addStretch(1)
        self.onedrive_button.clicked.connect(self.start_wanted.emit)
        self.back_button.clicked.connect(self.back_wanted.emit)
        self.views.addWidget(page)

    def _build_waiting(self) -> None:
        """Build the second view, while waiting."""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        self.wait_label = plain_label("", "waitLabel")
        layout.addWidget(self.wait_label)
        self.busy_bar = QProgressBar()
        self.busy_bar.setObjectName("busyBar")
        self.busy_bar.setRange(0, 0)
        self.busy_bar.setTextVisible(False)
        layout.addWidget(self.busy_bar)
        self.browser_button = button(
            "Open the browser again", "browserButton"
        )
        self.browser_button.setEnabled(False)
        layout.addWidget(self.browser_button)
        self.address_label = plain_label(
            "If no page opens, or to use another browser on this "
            "computer, copy this address:",
            "addressLabel",
        )
        layout.addWidget(self.address_label)
        self.address_edit = QLineEdit()
        self.address_edit.setObjectName("addressEdit")
        self.address_edit.setReadOnly(True)
        layout.addWidget(self.address_edit)
        self._show_address("")
        self.cancel_button = button("Cancel", "cancelButton")
        layout.addWidget(self.cancel_button)
        layout.addStretch(1)
        self.browser_button.clicked.connect(self._open_browser)
        self.cancel_button.clicked.connect(self.cancel_wanted.emit)
        self.views.addWidget(page)

    def _build_drives(self) -> None:
        """Build the third view, with the drives."""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(
            plain_label(
                "Your account has several drives. Take the "
                "one called OneDrive, unless you know that "
                "you need another one.",
                "driveLabel",
            )
        )
        self.drive_list = QListWidget()
        self.drive_list.setObjectName("driveList")
        layout.addWidget(self.drive_list)
        self.use_button = button("Use this drive", "useButton")
        self.use_button.setEnabled(False)
        layout.addWidget(self.use_button)
        self.cancel_drive_button = button(
            "Cancel", "cancelDriveButton"
        )
        layout.addWidget(self.cancel_drive_button)
        self.drive_list.currentItemChanged.connect(
            self._refresh_use
        )
        self.drive_list.itemDoubleClicked.connect(
            self._choose_drive
        )
        self.use_button.clicked.connect(self._use_selected)
        self.cancel_drive_button.clicked.connect(
            self.cancel_wanted.emit
        )
        self.views.addWidget(page)

    def show_choice(self) -> None:
        """Show the first view, keeping the error text."""
        self.views.setCurrentIndex(0)

    def show_waiting(self) -> None:
        """Show the waiting view and start again."""
        self.error_banner.show_text("")
        self._url = ""
        self._blocked = False
        self._show_address("")
        self.wait_label.setText("Starting the sign-in…")
        self.browser_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.views.setCurrentIndex(1)

    def show_url(self, url: str) -> None:
        """Show a new address, or that sign-in is done."""
        if self._blocked or url == self._url:
            return
        had_url = bool(self._url)
        self._url = url
        if url:
            self.set_browser_opened(True)
            self.browser_button.setEnabled(True)
            self._show_address(url)
            self.browser_wanted.emit(url)
        elif had_url:
            self.wait_label.setText(
                "Signed in. Reading your account…"
            )
            self.browser_button.setEnabled(False)
            self._show_address("")

    def show_drives(self, drives: list[tuple[str, str]]) -> None:
        """Fill the drive list and show the third view."""
        if self._blocked:
            return
        self.drive_list.clear()
        chosen = -1
        for index, (drive_id, text) in enumerate(drives):
            item = QListWidgetItem(escape_text(text))
            item.setData(Qt.ItemDataRole.UserRole, drive_id)
            self.drive_list.addItem(item)
            if chosen < 0 and (
                text == "OneDrive" or text.startswith("OneDrive ")
            ):
                chosen = index
        if chosen >= 0:
            self.drive_list.setCurrentRow(chosen)
        self._refresh_use()
        self.views.setCurrentIndex(2)

    def set_reading(self) -> None:
        """Show that rclone looks at the account after the sign-in."""
        self.wait_label.setText("Signed in. Reading your account…")
        self.browser_button.setEnabled(False)
        self.views.setCurrentIndex(1)

    def set_browser_opened(self, opened: bool) -> None:
        """Tell whether the browser could be started."""
        if opened:
            text = (
                "Your browser opens now. Sign in there and "
                "agree. Then come back to this window."
            )
        else:
            text = "The browser could not be opened."
        self.wait_label.setText(text)

    def show_error(self, text: str) -> None:
        """Show an error and go back to the first view."""
        self.error_banner.show_text(text)
        self.views.setCurrentIndex(0)

    def set_cancelling(self) -> None:
        """Show that cancelling is in progress."""
        self._blocked = True
        self._show_address("")
        self.wait_label.setText("Cancelling…")
        self.browser_button.setEnabled(False)
        self.cancel_button.setEnabled(False)
        self.views.setCurrentIndex(1)

    def set_too_late(self) -> None:
        """Show that cancelling is too late now."""
        self._blocked = True
        self.wait_label.setText(
            "It is too late to cancel. "
            "The account is being saved."
        )
        self.browser_button.setEnabled(False)
        self.cancel_button.setEnabled(False)
        self.views.setCurrentIndex(1)

    def _show_address(self, url: str) -> None:
        """Show the address to copy, or nothing if it is empty."""
        self.address_edit.setText(url)
        self.address_edit.setCursorPosition(0)
        self.address_edit.setVisible(bool(url))
        self.address_label.setVisible(bool(url))

    def _open_browser(self) -> None:
        """Send the newest address to open in the browser."""
        if self._url:
            self.browser_wanted.emit(self._url)

    def _refresh_use(self, *args) -> None:
        """Enable the drive button only when a row is chosen."""
        self.use_button.setEnabled(
            self.drive_list.currentItem() is not None
        )

    def _choose_drive(self, item: QListWidgetItem) -> None:
        """Send the id stored in a drive row."""
        drive_id = item.data(Qt.ItemDataRole.UserRole)
        if drive_id is not None:
            self.drive_chosen.emit(str(drive_id))

    def _use_selected(self) -> None:
        """Send the id of the chosen drive row."""
        item = self.drive_list.currentItem()
        if item is not None:
            self._choose_drive(item)
