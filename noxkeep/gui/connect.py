"""The screen to connect a cloud account."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFormLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from noxkeep._text import escape_text
from noxkeep.gui.neon import NeonBar
from noxkeep.gui.widgets import (
    Banner,
    button,
    narrow_column,
    plain_label,
    title_label,
)

ID_PAGE = "https://console.cloud.google.com/auth/overview/personal"
IDS_PAGE = "https://console.cloud.google.com/auth/clients"
API_PAGE = (
    "https://console.cloud.google.com/apis/enableflow;"
    "apiid=drive.googleapis.com"
)
NEW_ID = """Step 1 of 2: make your own ID

Google wants to know which program asks for access. An open source program \
may not bring an ID along, so everybody makes their own, once. Never delete \
it: rclone finds your vault only with the ID that made it.

1. Open Google's page and sign in with the account whose Drive you want to \
use. Only this account can use the ID.
2. Choose to create a new project, and "Desktop app" as the type of the \
application.
3. Read the terms. If you agree, accept them and press "Continue".
4. Google shows a client ID and a client secret. Copy both into the fields \
below. Google shows the whole secret only this once."""
OLD_ID = """Step 1 of 2: the ID of your vault

Use the ID that made the vault. rclone cannot find the vault with another ID.

1. Open Google's page and sign in with the account that has the vault. \
Choose the project of the ID at the top.
2. Open the ID and copy the client ID into the field below.
3. Fill in the client secret too. If you do not have it any more, press \
"Add secret" at Google and copy the new one."""
API = """Step 2 of 2: switch on the Google Drive API

Without it, your ID cannot be used for Google Drive. If it is switched on \
already, just sign in.

1. Open Google's page. Check that it shows the project from step 1; if not, \
choose it there.
2. Press "Enable". If Google shows "Next" first, press that before.
3. Come back to this window and sign in."""
RENEW = """The sign-in to your cloud account {account} has ended. \
Your files in the cloud are still there.

Sign in again with the same account as before. Your browser opens for \
this; Noxkeep never sees your password.

Only the access is renewed. Nothing else in the settings of rclone \
changes."""
IMPORT = """Noxkeep only sees its own files in your Google Drive. To import \
others, sign in once more, with the same account.

This access can only read, and Noxkeep forgets it after the import."""


def _address(url: str, name: str) -> QLineEdit:
    """Return a field to copy the address of a page from."""
    edit = QLineEdit(url)
    edit.setObjectName(name)
    edit.setReadOnly(True)
    edit.setCursorPosition(0)
    return edit


def _add_steps(
    layout: QVBoxLayout,
    text: str,
    name: str,
    page_button: QWidget,
    address: QLineEdit,
) -> None:
    """Add a guide, with what opens the page right below its step 1."""
    first, others = text.split("\n2. ")
    layout.addWidget(plain_label(first, f"{name}Label"))
    layout.addWidget(page_button)
    form = QFormLayout()
    form.addRow("Page address", address)
    layout.addLayout(form)
    layout.addWidget(plain_label(f"2. {others}", f"{name}StepsLabel"))


class ConnectPage(QWidget):
    """Show how to connect a cloud account."""

    back_wanted = Signal()
    start_wanted = Signal()
    cancel_wanted = Signal()
    browser_wanted = Signal(str)
    drive_chosen = Signal(str)
    google_wanted = Signal(str, str)
    page_wanted = Signal(str)
    renew_wanted = Signal()

    def __init__(self, existing: bool = False, parent=None) -> None:
        """Create the screen; ``existing`` if there is a vault already."""
        super().__init__(parent)
        self._existing = existing
        self._url = ""
        self._blocked = False
        self._origin = 0
        layout = narrow_column(self)
        self.title = title_label("Connect a cloud account")
        layout.addWidget(self.title)
        self.error_banner = Banner("error", "errorBanner")
        layout.addWidget(self.error_banner)
        self.views = QStackedWidget()
        self.views.setObjectName("views")
        layout.addWidget(self.views)
        self._build_choice()
        self._build_waiting()
        self._build_drives()
        self._build_id()
        self._build_api()
        self._build_renewal()
        self.views.setCurrentIndex(0)

    def _build_choice(self) -> None:
        """Build the first view, with the introduction."""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        intro = "\n\n".join(
            [
                "You sign in to your cloud in your browser. "
                "Noxkeep never sees your password.",
                "rclone is the program that Noxkeep uses "
                "for the transfer. It keeps the access in "
                "its settings on this computer. You can "
                "take the access back at any time in your "
                "Microsoft or Google account. With Google, "
                "Noxkeep may then not find your vault any "
                "more.",
            ]
        )
        layout.addWidget(plain_label(intro, "introLabel"))
        self.onedrive_button = button("OneDrive", "onedriveButton")
        layout.addWidget(self.onedrive_button)
        layout.addWidget(
            plain_label(
                "Ready after one sign-in. Microsoft asks if "
                "rclone may read and change all files in "
                "your OneDrive. Noxkeep only uses the "
                "folder you choose for the vault.",
                "onedriveLabel",
            )
        )
        self.google_button = button("Google Drive", "googleButton")
        layout.addWidget(self.google_button)
        layout.addWidget(
            plain_label(
                "Needs an ID of your own from Google first; "
                "the next pages show how. rclone can then "
                "only reach files that it created itself.",
                "googleLabel",
            )
        )
        self.back_button = button("Back", "backButton")
        layout.addWidget(self.back_button)
        layout.addStretch(1)
        self.onedrive_button.clicked.connect(self._start_onedrive)
        self.google_button.clicked.connect(self._show_id)
        self.back_button.clicked.connect(self.back_wanted.emit)
        self.views.addWidget(page)

    def _build_waiting(self) -> None:
        """Build the second view, while waiting."""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        self.wait_label = plain_label("", "waitLabel")
        layout.addWidget(self.wait_label)
        self.busy_bar = NeonBar()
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
        layout.addStretch(1)
        self.views.addWidget(page)

    def _build_id(self) -> None:
        """Build the fourth view, step 1 of Google."""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        self.id_page_button = button(
            "Open Google's page", "idPageButton"
        )
        self._id_page = IDS_PAGE if self._existing else ID_PAGE
        self.id_address_edit = _address(self._id_page, "idAddressEdit")
        _add_steps(
            layout,
            OLD_ID if self._existing else NEW_ID,
            "id",
            self.id_page_button,
            self.id_address_edit,
        )
        form = QFormLayout()
        layout.addLayout(form)
        self.client_id_edit = QLineEdit()
        self.client_id_edit.setObjectName("clientIdEdit")
        form.addRow("Client ID", self.client_id_edit)
        self.client_secret_edit = QLineEdit()
        self.client_secret_edit.setObjectName("clientSecretEdit")
        self.client_secret_edit.setEchoMode(
            QLineEdit.EchoMode.Password
        )
        form.addRow("Client secret", self.client_secret_edit)
        self.next_button = button("Next", "nextButton")
        self.next_button.setEnabled(False)
        layout.addWidget(self.next_button)
        self.id_back_button = button("Back", "idBackButton")
        layout.addWidget(self.id_back_button)
        layout.addStretch(1)
        self.id_page_button.clicked.connect(self._open_id_page)
        self.client_id_edit.textChanged.connect(self._refresh_next)
        self.client_secret_edit.textChanged.connect(
            self._refresh_next
        )
        self.client_id_edit.returnPressed.connect(self._enter_id)
        self.client_secret_edit.returnPressed.connect(self._enter_id)
        self.next_button.clicked.connect(self._next_from_id)
        self.id_back_button.clicked.connect(self._back_to_choice)
        self.views.addWidget(page)

    def _build_api(self) -> None:
        """Build the fifth view, step 2 of Google."""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        self.api_page_button = button(
            "Open Google's page", "apiPageButton"
        )
        self.api_address_edit = _address(API_PAGE, "apiAddressEdit")
        _add_steps(
            layout, API, "api", self.api_page_button, self.api_address_edit
        )
        self.sign_in_button = button("Sign in", "signInButton")
        layout.addWidget(self.sign_in_button)
        self.api_back_button = button("Back", "apiBackButton")
        layout.addWidget(self.api_back_button)
        layout.addStretch(1)
        self.api_page_button.clicked.connect(self._open_api_page)
        self.sign_in_button.clicked.connect(self._sign_in_google)
        self.api_back_button.clicked.connect(self._back_to_id)
        self.views.addWidget(page)

    def _build_renewal(self) -> None:
        """Build the sixth view, to sign in again."""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        self.renew_label = plain_label("", "renewLabel")
        layout.addWidget(self.renew_label)
        self.renew_button = button("Sign in again", "renewButton")
        layout.addWidget(self.renew_button)
        self.renew_back_button = button("Back", "renewBackButton")
        layout.addWidget(self.renew_back_button)
        layout.addStretch(1)
        self.renew_button.clicked.connect(self._renew)
        self.renew_back_button.clicked.connect(self.back_wanted.emit)
        self.views.addWidget(page)

    def show_renewal(self, account: str) -> None:
        """Show view 5 for the account whose sign-in has ended."""
        self._show_sign_in(
            "Sign in again",
            RENEW.format(account=escape_text(account)),
            "Sign in again",
        )

    def show_import_sign_in(self) -> None:
        """Show view 5 for the access that an import needs."""
        self._show_sign_in("Import from Google Drive", IMPORT, "Sign in")

    def _show_sign_in(self, title: str, text: str, action: str) -> None:
        """Show view 5 with these texts."""
        self.title.setText(title)
        self.renew_label.setText(text)
        self.renew_button.setText(action)
        self.views.setCurrentIndex(5)

    def show_choice(self) -> None:
        """Show the view the sign-in began in, keeping the banner."""
        self.views.setCurrentIndex(self._origin)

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
            if self._origin == 4:
                text += (
                    "\n\nIf Google shows an error instead, "
                    "press Cancel and check the client ID."
                )
            elif self._origin == 5:
                text += (
                    "\n\nIf an error appears there instead, "
                    "press Cancel. If Google says that the "
                    "client was deleted, restore it first "
                    "in the Google Cloud console."
                )
        else:
            text = "The browser could not be opened."
        self.wait_label.setText(text)

    def show_error(self, text: str) -> None:
        """Show an error and go back to the choice view."""
        self.error_banner.show_text(text)
        self.show_choice()

    def show_problem(self, text: str) -> None:
        """Show a problem in the banner without changing the view."""
        self.error_banner.show_text(text)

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

    def _renew(self) -> None:
        """Remember view 5, clear the banner, and ask to renew."""
        self.error_banner.show_text("")
        self._origin = 5
        self.renew_wanted.emit()

    def _start_onedrive(self) -> None:
        """Remember a OneDrive sign-in and ask to start it."""
        self._origin = 0
        self.start_wanted.emit()

    def _sign_in_google(self) -> None:
        """Remember a Google sign-in and send the stripped fields."""
        self._origin = 4
        self.google_wanted.emit(
            self.client_id_edit.text().strip(),
            self.client_secret_edit.text().strip(),
        )

    def _show_id(self) -> None:
        """Clear the banner and show step 1 of Google."""
        self.error_banner.show_text("")
        self.views.setCurrentIndex(3)

    def _next_from_id(self) -> None:
        """Clear the banner and show step 2 of Google."""
        self.error_banner.show_text("")
        self.views.setCurrentIndex(4)

    def _back_to_choice(self) -> None:
        """Clear the banner and show the choice view."""
        self.error_banner.show_text("")
        self.views.setCurrentIndex(0)

    def _back_to_id(self) -> None:
        """Clear the banner and show step 1 of Google."""
        self.error_banner.show_text("")
        self.views.setCurrentIndex(3)

    def _open_id_page(self) -> None:
        """Clear the banner and ask to open the ID page."""
        self.error_banner.show_text("")
        self.page_wanted.emit(self._id_page)

    def _open_api_page(self) -> None:
        """Clear the banner and ask to open the API page."""
        self.error_banner.show_text("")
        self.page_wanted.emit(API_PAGE)

    def _refresh_next(self, *args) -> None:
        """Enable Next only when both fields have non-blank text."""
        self.next_button.setEnabled(
            bool(self.client_id_edit.text().strip())
            and bool(self.client_secret_edit.text().strip())
        )

    def _enter_id(self) -> None:
        """Go to step 2 from Enter, only while Next is enabled."""
        if self.next_button.isEnabled():
            self._next_from_id()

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
