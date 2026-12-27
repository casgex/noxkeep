"""Start screens: choosing, unlocking and setting up a vault."""

import secrets
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from cloudvault.gui.widgets import (
    CHANGED_FOLDER,
    Banner,
    ElidedLabel,
    button,
    is_changed_name,
    narrow_column,
    plain_label,
    title_label,
)


class StartPage(QWidget):
    """Welcome screen for a folder without a vault."""

    create_chosen = Signal()
    recover_chosen = Signal()
    folder_chosen = Signal(object)

    def __init__(self, folder: Path, parent=None) -> None:
        """Create the welcome screen for ``folder``."""
        super().__init__(parent)
        layout = narrow_column(self)
        layout.addWidget(title_label("Welcome to CloudVault"))
        layout.addWidget(
            plain_label(
                "CloudVault encrypts your files on this computer "
                "before they go to the cloud.",
                "introLabel",
            )
        )
        self.folder_label = ElidedLabel("folderLabel")
        self.folder_label.show_text(f"Vault folder: {folder}")
        layout.addWidget(self.folder_label)
        self.create_button = button(
            "Create a new vault", "createButton"
        )
        self.recover_button = button(
            "Open an existing vault with its recovery code",
            "recoverButton",
        )
        self.folder_button = button(
            "Use another vault folder…", "folderButton"
        )
        self.create_button.clicked.connect(self.create_chosen.emit)
        self.recover_button.clicked.connect(self.recover_chosen.emit)
        self.folder_button.clicked.connect(self._choose_folder)
        self.error_banner = Banner("error", "errorBanner")
        layout.addWidget(self.error_banner)
        layout.addWidget(self.create_button)
        layout.addWidget(self.recover_button)
        layout.addWidget(self.folder_button)

    def _choose_folder(self) -> None:
        """Open a non-blocking dialog for an existing folder."""
        dialog = QFileDialog(self)
        dialog.setFileMode(QFileDialog.FileMode.Directory)
        dialog.setOption(QFileDialog.Option.ShowDirsOnly)
        dialog.fileSelected.connect(self._folder_picked)
        dialog.setAttribute(
            Qt.WidgetAttribute.WA_DeleteOnClose, True
        )
        dialog.open()

    def _folder_picked(self, path: str) -> None:
        """Send the folder picked in the dialog."""
        if is_changed_name(path):
            self.error_banner.show_text(CHANGED_FOLDER)
            return
        self.folder_chosen.emit(Path(path))


class UnlockPage(QWidget):
    """Screen to unlock a vault with its passphrase."""

    unlock_wanted = Signal(str)
    folder_chosen = Signal(object)

    def __init__(self, folder: Path, parent=None) -> None:
        """Create the unlock screen for ``folder``."""
        super().__init__(parent)
        self._busy = False
        layout = narrow_column(self)
        layout.addWidget(title_label("Unlock your vault"))
        self.folder_label = ElidedLabel("folderLabel")
        self.folder_label.show_text(f"Vault folder: {folder}")
        layout.addWidget(self.folder_label)
        self.passphrase_edit = QLineEdit()
        self.passphrase_edit.setObjectName("passphraseEdit")
        self.passphrase_edit.setEchoMode(
            QLineEdit.EchoMode.Password
        )
        self.passphrase_edit.setPlaceholderText("Passphrase")
        layout.addWidget(self.passphrase_edit)
        self.note_banner = Banner("info", "noteBanner")
        layout.addWidget(self.note_banner)
        self.error_banner = Banner("error", "errorBanner")
        layout.addWidget(self.error_banner)
        self.unlock_button = button("Unlock", "unlockButton")
        self.unlock_button.setDefault(True)
        self.folder_button = button(
            "Use another vault folder…", "folderButton"
        )
        self.passphrase_edit.textChanged.connect(self._refresh)
        self.passphrase_edit.returnPressed.connect(
            self.unlock_button.click
        )
        self.unlock_button.clicked.connect(self._unlock)
        self.folder_button.clicked.connect(self._choose_folder)
        layout.addWidget(self.unlock_button)
        layout.addWidget(self.folder_button)
        self._refresh()

    def _refresh(self) -> None:
        """Set which buttons and inputs are enabled."""
        self.passphrase_edit.setEnabled(not self._busy)
        self.folder_button.setEnabled(not self._busy)
        self.unlock_button.setEnabled(
            not self._busy and bool(self.passphrase_edit.text())
        )

    def set_busy(self, busy: bool) -> None:
        """Disable all inputs and buttons while busy."""
        self._busy = busy
        self._refresh()

    def show_note(self, text: str) -> None:
        """Show something that happened before the vault was locked."""
        self.note_banner.show_text(text)

    def show_error(self, text: str) -> None:
        """Show an error, clear the passphrase and focus it."""
        self.error_banner.show_text(text)
        self.passphrase_edit.clear()
        self.passphrase_edit.setFocus()

    def _unlock(self) -> None:
        """Send the passphrase and clear the field at once."""
        text = self.passphrase_edit.text()
        if not text or self._busy:
            return
        self.error_banner.show_text("")
        self.unlock_wanted.emit(text)
        self.passphrase_edit.clear()

    def _choose_folder(self) -> None:
        """Open a non-blocking dialog for an existing folder."""
        dialog = QFileDialog(self)
        dialog.setFileMode(QFileDialog.FileMode.Directory)
        dialog.setOption(QFileDialog.Option.ShowDirsOnly)
        dialog.fileSelected.connect(self._folder_picked)
        dialog.setAttribute(
            Qt.WidgetAttribute.WA_DeleteOnClose, True
        )
        dialog.open()

    def _folder_picked(self, path: str) -> None:
        """Send the folder picked in the dialog."""
        if is_changed_name(path):
            self.error_banner.show_text(CHANGED_FOLDER)
            return
        self.folder_chosen.emit(Path(path))


class SetupPage(QWidget):
    """Create a vault, or open one with its recovery code."""

    submitted = Signal(str, str, str)
    back_wanted = Signal()
    connect_wanted = Signal()

    def __init__(
        self, folder: Path, recover: bool, parent=None
    ) -> None:
        """Create the setup screen for ``folder``."""
        super().__init__(parent)
        self.recover = recover
        self._busy = False
        # The folder from the dialog, which may end with a space.
        self._picked = ""
        layout = narrow_column(self)
        if recover:
            layout.addWidget(
                title_label("Open a vault with its recovery code")
            )
        else:
            layout.addWidget(title_label("Create a new vault"))
        self.folder_label = ElidedLabel("folderLabel")
        self.folder_label.show_text(f"Vault folder: {folder}")
        layout.addWidget(self.folder_label)
        form = QFormLayout()
        self.target_box = QComboBox()
        self.target_box.setObjectName("targetBox")
        self.target_box.setEditable(True)
        # The box must not replace what was typed by a similar entry.
        self.target_box.setCompleter(None)
        self.target_box.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.target_box.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.target_box.lineEdit().setPlaceholderText(
            "for example gdrive:cloudvault"
        )
        form.addRow("Place in the cloud", self.target_box)
        self.connect_button = button(
            "Connect a cloud account…", "connectButton"
        )
        form.addRow("", self.connect_button)
        self.local_button = button(
            "Folder on this computer…", "localButton"
        )
        form.addRow("", self.local_button)
        hint = (
            "The name of a connected account, a colon and a folder. "
            "The buttons fill this in."
        )
        if recover:
            hint += " Use the same place as for the original vault."
        self.target_hint = plain_label(hint, "targetHint")
        form.addRow("", self.target_hint)
        layout.addLayout(form)
        if recover:
            self.code_edit = QLineEdit()
            self.code_edit.setObjectName("codeEdit")
            self.code_edit.setEchoMode(
                QLineEdit.EchoMode.Password
            )
            form.addRow("Recovery code", self.code_edit)
            self.code_edit.textChanged.connect(self._refresh)
            self.code_edit.returnPressed.connect(
                self.ok_button_click
            )
        else:
            self.code_edit = None
        self.passphrase_edit = QLineEdit()
        self.passphrase_edit.setObjectName("passphraseEdit")
        self.passphrase_edit.setEchoMode(
            QLineEdit.EchoMode.Password
        )
        form.addRow("New passphrase", self.passphrase_edit)
        self.repeat_edit = QLineEdit()
        self.repeat_edit.setObjectName("repeatEdit")
        self.repeat_edit.setEchoMode(
            QLineEdit.EchoMode.Password
        )
        form.addRow("Repeat passphrase", self.repeat_edit)
        self.match_label = plain_label("", "matchLabel")
        layout.addWidget(self.match_label)
        layout.addWidget(
            plain_label(
                "Choose a long passphrase, for example five "
                "random words. Nobody can reset it.",
                "infoLabel",
            )
        )
        self.note_banner = Banner("info", "noteBanner")
        layout.addWidget(self.note_banner)
        self.error_banner = Banner("error", "errorBanner")
        layout.addWidget(self.error_banner)
        row = QHBoxLayout()
        self.back_button = button("Back", "backButton")
        if recover:
            self.ok_button = button("Open vault", "okButton")
        else:
            self.ok_button = button("Create vault", "okButton")
        self.ok_button.setDefault(True)
        row.addWidget(self.back_button)
        row.addWidget(self.ok_button)
        layout.addLayout(row)
        self.target_box.currentTextChanged.connect(self._refresh)
        line_edit = self.target_box.lineEdit()
        if line_edit is not None:
            line_edit.returnPressed.connect(self.ok_button_click)
        self.passphrase_edit.textChanged.connect(self._refresh)
        self.repeat_edit.textChanged.connect(self._refresh)
        self.passphrase_edit.returnPressed.connect(
            self.ok_button_click
        )
        self.repeat_edit.returnPressed.connect(
            self.ok_button_click
        )
        self.connect_button.clicked.connect(self.connect_wanted.emit)
        self.local_button.clicked.connect(self._choose_folder)
        self.back_button.clicked.connect(self.back_wanted.emit)
        self.ok_button.clicked.connect(self._submit)
        self._inputs = [
            self.target_box,
            self.connect_button,
            self.local_button,
            self.passphrase_edit,
            self.repeat_edit,
        ]
        if self.code_edit is not None:
            self._inputs.append(self.code_edit)
        self._refresh()

    def ok_button_click(self) -> None:
        """Press the main button, as Enter in a field does."""
        self.ok_button.click()

    def _refresh(self) -> None:
        """Set which buttons and inputs are enabled."""
        if self.repeat_edit.text() and (
            self.repeat_edit.text() != self.passphrase_edit.text()
        ):
            self.match_label.setText(
                "The two passphrases are not the same."
            )
        else:
            self.match_label.setText("")
        complete = (
            bool(self.target_box.currentText().strip())
            and bool(self.passphrase_edit.text())
            and self.passphrase_edit.text()
            == self.repeat_edit.text()
        )
        if self.recover and self.code_edit is not None:
            complete = complete and bool(
                self.code_edit.text().strip()
            )
        for widget in self._inputs:
            widget.setEnabled(not self._busy)
        self.back_button.setEnabled(not self._busy)
        self.ok_button.setEnabled(not self._busy and complete)

    def set_targets(self, targets: list[str]) -> None:
        """Fill the target list and keep the current text."""
        current = self.target_box.currentText()
        self.target_box.blockSignals(True)
        self.target_box.clear()
        self.target_box.addItems(targets)
        line_edit = self.target_box.lineEdit()
        if line_edit is not None:
            line_edit.setText(current)
        else:
            self.target_box.setCurrentText(current)
        self.target_box.blockSignals(False)
        self._refresh()

    def forget_secrets(self) -> None:
        """Clear what was typed, but keep the place."""
        self.passphrase_edit.clear()
        self.repeat_edit.clear()
        if self.code_edit is not None:
            self.code_edit.clear()

    def use_account(self, name: str) -> None:
        """Fill in a place in the account that was just connected."""
        target = f"{name}:cloudvault"
        self.target_box.addItem(target)
        self.target_box.setCurrentText(target)
        self.show_error("")
        text = f"Your account is connected. rclone calls it {name}."
        if self.recover:
            text += (
                " If your vault is in another folder than cloudvault, "
                "change the place above."
            )
        self.note_banner.show_text(text)

    def set_busy(self, busy: bool) -> None:
        """Disable all inputs and buttons while busy."""
        self._busy = busy
        self._refresh()

    def show_error(self, text: str) -> None:
        """Show an error and keep all fields."""
        self.note_banner.show_text("")
        self.error_banner.show_text(text)

    def _submit(self) -> None:
        """Send the entered values."""
        if self._busy or not self.ok_button.isEnabled():
            return
        target = self.target_box.currentText()
        if target != self._picked:
            target = target.strip()
        if ":" not in target and not target.startswith("/"):
            # rclone would use a folder on this computer.
            self.show_error(
                "Write an account, a colon and a folder, for example "
                "gdrive:cloudvault, or choose a folder on this computer."
            )
            return
        self.show_error("")
        code = ""
        if self.code_edit is not None:
            code = self.code_edit.text()
        self.submitted.emit(
            target,
            code,
            self.passphrase_edit.text(),
        )

    def _choose_folder(self) -> None:
        """Open a non-blocking dialog for an existing folder."""
        dialog = QFileDialog(self)
        dialog.setFileMode(QFileDialog.FileMode.Directory)
        dialog.setOption(QFileDialog.Option.ShowDirsOnly)
        dialog.fileSelected.connect(self._folder_picked)
        dialog.setAttribute(
            Qt.WidgetAttribute.WA_DeleteOnClose, True
        )
        dialog.open()

    def _folder_picked(self, path: str) -> None:
        """Put the chosen folder path into the target box."""
        if is_changed_name(path):
            self.show_error(CHANGED_FOLDER)
            return
        self.show_error("")
        self._picked = str(Path(path))
        self.target_box.setCurrentText(self._picked)
        self._refresh()


class CodePage(QWidget):
    """Show the recovery code once, then check two groups."""

    confirmed = Signal()

    def __init__(self, code: str, parent=None) -> None:
        """Create the code screen for ``code``."""
        super().__init__(parent)
        self._groups = code.split("-")
        self.asked: tuple[int, int] = ()
        layout = narrow_column(self)
        layout.addWidget(title_label("Write down your recovery code"))
        self.code_label = plain_label("", "codeLabel")
        font = QFontDatabase.systemFont(
            QFontDatabase.SystemFont.FixedFont
        )
        font.setPointSizeF(font.pointSizeF() * 1.4)
        self.code_label.setFont(font)
        self.code_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.NoTextInteraction
        )
        self._show_code()
        layout.addWidget(self.code_label)
        self.info_label = plain_label(
            "Write it on paper and keep it in a safe place. "
            "It opens everything, even without the passphrase. "
            "If you lose both, your files are lost.",
            "infoLabel",
        )
        layout.addWidget(self.info_label)
        self.written_button = button(
            "I have written it down", "writtenButton"
        )
        layout.addWidget(self.written_button)
        self.error_banner = Banner("error", "errorBanner")
        layout.addWidget(self.error_banner)
        self._step2 = QWidget()
        self._step2.setObjectName("step2")
        step2_layout = QVBoxLayout(self._step2)
        self.first_label = plain_label("", "firstLabel")
        step2_layout.addWidget(self.first_label)
        self.first_edit = QLineEdit()
        self.first_edit.setObjectName("firstEdit")
        step2_layout.addWidget(self.first_edit)
        self.second_label = plain_label("", "secondLabel")
        step2_layout.addWidget(self.second_label)
        self.second_edit = QLineEdit()
        self.second_edit.setObjectName("secondEdit")
        step2_layout.addWidget(self.second_edit)
        button_row = QHBoxLayout()
        self.confirm_button = button("Confirm", "confirmButton")
        self.confirm_button.setDefault(True)
        self.again_button = button(
            "Show the code again", "againButton"
        )
        button_row.addWidget(self.confirm_button)
        button_row.addWidget(self.again_button)
        step2_layout.addLayout(button_row)
        layout.addWidget(self._step2)
        self._step2.hide()
        self.first_edit.returnPressed.connect(
            self.confirm_button.click
        )
        self.second_edit.returnPressed.connect(
            self.confirm_button.click
        )
        self.written_button.clicked.connect(self._show_step2)
        self.confirm_button.clicked.connect(self._confirm)
        self.again_button.clicked.connect(self._show_step1)

    def _show_code(self) -> None:
        """Show the groups, four per line."""
        lines = []
        for start in range(0, len(self._groups), 4):
            lines.append("-".join(self._groups[start:start + 4]))
        self.code_label.setText("\n".join(lines))

    def _show_step2(self) -> None:
        """Hide the code and ask for two groups."""
        self.code_label.hide()
        self.code_label.setText("")
        self.info_label.hide()
        self.written_button.hide()
        self.error_banner.show_text("")
        self._step2.show()
        self._pick_groups()

    def _pick_groups(self) -> None:
        """Pick two different groups, smaller one first."""
        indices = secrets.SystemRandom().sample(
            range(len(self._groups)), 2
        )
        self.asked = tuple(sorted(indices))
        self.first_label.setText(f"Group {self.asked[0] + 1}")
        self.second_label.setText(f"Group {self.asked[1] + 1}")
        self.first_edit.clear()
        self.second_edit.clear()
        self.first_edit.setFocus()

    def _show_step1(self) -> None:
        """Go back to showing the whole code."""
        self._step2.hide()
        self.asked = ()
        self.error_banner.show_text("")
        self._show_code()
        self.code_label.show()
        self.info_label.show()
        self.written_button.show()
        self.written_button.setFocus()

    def _confirm(self) -> None:
        """Check the two entered groups."""
        if len(self.asked) != 2:
            return
        first = self._normalise(self.first_edit.text())
        second = self._normalise(self.second_edit.text())
        if (
            first == self._normalise(self._groups[self.asked[0]])
            and second
            == self._normalise(self._groups[self.asked[1]])
        ):
            self.error_banner.show_text("")
            self.confirmed.emit()
        else:
            self.error_banner.show_text(
                "This does not match the code. Look at "
                "your paper and try again."
            )

    @staticmethod
    def _normalise(text: str) -> str:
        """Ignore case, spaces and dashes in a group."""
        return "".join(
            char for char in text if char != " " and char != "-"
        ).casefold()
