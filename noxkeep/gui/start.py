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

from noxkeep.gui import theme
from noxkeep.gui.clipboard import CopyState
from noxkeep.gui.neon import Emblem, NeonCheck, NeonCombo
from noxkeep.keys import (
    WORD_COUNT,
    read_words,
    recovery_lines,
    word_number,
)
from noxkeep.gui.widgets import (
    CHANGED_FOLDER,
    Banner,
    ElidedLabel,
    button,
    is_changed_name,
    narrow_column,
    plain_label,
    title_label,
    tool_tip,
)
from noxkeep.vault import usual_folder


def _folder_label(folder: Path) -> ElidedLabel:
    """Show the vault folder, but only if it is not the usual one."""
    label = ElidedLabel("folderLabel")
    label.show_text(f"Vault folder: {folder}")
    label.setVisible(folder != usual_folder())
    return label


class StartPage(QWidget):
    """Welcome screen for a folder without a vault."""

    create_chosen = Signal()
    recover_chosen = Signal()
    folder_chosen = Signal(object)

    def __init__(self, folder: Path, parent=None) -> None:
        """Create the welcome screen for ``folder``."""
        super().__init__(parent)
        layout = narrow_column(self)
        layout.addWidget(Emblem(theme.app_icon()))
        layout.addWidget(title_label("Welcome to Noxkeep"))
        layout.addWidget(
            plain_label(
                "Noxkeep encrypts your files on this computer "
                "before they go to the cloud.",
                "introLabel",
            )
        )
        self.folder_label = _folder_label(folder)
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
        self.create_button.setDefault(True)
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

    def show_error(self, text: str) -> None:
        """Show an error."""
        self.error_banner.show_text(text)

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
        layout.addWidget(Emblem(theme.app_icon()))
        layout.addWidget(title_label("Unlock your vault"))
        self.cloud_label = ElidedLabel("cloudLabel")
        self.cloud_label.show_text("Stored in: …")
        self.cloud_label.setToolTip(tool_tip(f"Vault folder: {folder}"))
        layout.addWidget(self.cloud_label)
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

    def show_cloud(self, name: str) -> None:
        """Show where the files of this vault are."""
        self.cloud_label.show_text(f"Stored in: {name}")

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


def _places(target: str) -> list[str]:
    """Return ``target`` and the same place with the old program name."""
    if not target.endswith(":noxkeep"):
        return [target]
    return [target, target.removesuffix("noxkeep") + "cloudvault"]


class SetupPage(QWidget):
    """Create a vault, or open one with its recovery code."""

    submitted = Signal(str, str, str)
    back_wanted = Signal()
    connect_wanted = Signal()
    remove_wanted = Signal(str)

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
        self.folder_label = _folder_label(folder)
        layout.addWidget(self.folder_label)
        form = QFormLayout()
        self.target_box = NeonCombo()
        self.target_box.setObjectName("targetBox")
        self.target_box.setEditable(True)
        # The box must not replace what was typed by a similar entry.
        self.target_box.setCompleter(None)
        self.target_box.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.target_box.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.target_box.lineEdit().setPlaceholderText(
            "for example gdrive:noxkeep"
        )
        form.addRow("Place in the cloud", self.target_box)
        self.connect_button = button(
            "Connect a cloud account…", "connectButton"
        )
        form.addRow("", self.connect_button)
        self.remove_button = button(
            "Remove this account…", "removeButton"
        )
        self.remove_button.setToolTip(
            "Choose one of the accounts in the list first."
        )
        form.addRow("", self.remove_button)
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
            self.code_edit.setPlaceholderText(
                "25 words, or the code of an older vault"
            )
            code_row = QHBoxLayout()
            self.show_code_box = NeonCheck("Show what I type")
            self.show_code_box.setObjectName("showCodeBox")
            code_row.addWidget(self.show_code_box)
            self.code_hint = plain_label("", "codeHint")
            self.code_hint.setWordWrap(False)
            code_row.addWidget(self.code_hint, 1)
            form.addRow("", code_row)
            self.show_code_box.toggled.connect(
                self._code_visibility
            )
            self.code_edit.textChanged.connect(self._refresh)
            self.code_edit.textChanged.connect(
                self._update_code_hint
            )
            self.code_edit.returnPressed.connect(
                self.ok_button_click
            )
        else:
            self.code_edit = None
            self.code_hint = None
            self.show_code_box = None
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
        self.remove_button.clicked.connect(
            lambda: self.remove_wanted.emit(self._account())
        )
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
        if self.show_code_box is not None:
            self._inputs.append(self.show_code_box)
        self._refresh()

    def ok_button_click(self) -> None:
        """Press the main button, as Enter in a field does."""
        self.ok_button.click()

    def _code_visibility(self, checked: bool) -> None:
        """Show or hide what is typed in the code field."""
        if self.code_edit is not None:
            mode = (
                QLineEdit.EchoMode.Normal
                if checked
                else QLineEdit.EchoMode.Password
            )
            self.code_edit.setEchoMode(mode)
            # Shown or not, no keyboard program should learn the words.
            self.code_edit.setInputMethodHints(
                self.code_edit.inputMethodHints()
                | Qt.InputMethodHint.ImhSensitiveData
                | Qt.InputMethodHint.ImhNoPredictiveText
            )

    def _update_code_hint(self, text: str) -> None:
        """Update the hint about the typed recovery code."""
        if self.code_hint is None:
            return
        numbers = read_words(text)
        if numbers and numbers[-1] is None and text[-1].isalpha():
            # This word is probably not finished yet.
            numbers.pop()
        if not numbers:
            self.code_hint.setText("")
            return
        for place, number in enumerate(numbers, 1):
            if number is None:
                self.code_hint.setText(
                    f"Word {place} is not on the list."
                )
                return
        self.code_hint.setText(
            f"{len(numbers)} of {WORD_COUNT} words"
        )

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
        self.remove_button.setEnabled(
            not self._busy and bool(self._account())
        )
        self.back_button.setEnabled(not self._busy)
        self.ok_button.setEnabled(not self._busy and complete)

    def _account(self) -> str:
        """Return the account of the place if it is in the list, or ""."""
        name, colon, _path = self.target_box.currentText().partition(":")
        name = name.strip()
        listed = {
            self.target_box.itemText(position).partition(":")[0]
            for position in range(self.target_box.count())
        }
        return name if colon and name in listed else ""

    def forget_account(self, name: str) -> None:
        """Take an account that was removed out of the list."""
        self.target_box.blockSignals(True)
        for position in reversed(range(self.target_box.count())):
            text = self.target_box.itemText(position)
            if text.partition(":")[0] == name:
                self.target_box.removeItem(position)
        self.target_box.setCurrentText("")
        self.target_box.blockSignals(False)
        self.show_error("")
        self.note_banner.show_text(
            f"The account {name} was removed. Its files stay in the cloud."
        )
        self._refresh()

    def set_targets(self, targets: list[str]) -> None:
        """Fill the target list and keep the current text."""
        if self.recover:
            targets = [place for name in targets for place in _places(name)]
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
        if self.show_code_box is not None:
            self.show_code_box.setChecked(False)
        if self.code_edit is not None:
            # After ``clear``, Ctrl+Z would bring the text back.
            self.code_edit.setText("")
        if self.code_hint is not None:
            self.code_hint.setText("")

    def use_account(self, name: str) -> None:
        """Fill in a place in the account that was just connected."""
        target = f"{name}:noxkeep"
        self.target_box.addItems(
            _places(target) if self.recover else [target]
        )
        self.target_box.setCurrentText(target)
        self.show_error("")
        text = f"Your account is connected. rclone calls it {name}."
        if self.recover:
            text += (
                " If your vault is in another folder, for example "
                "cloudvault, change the place above."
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
                "gdrive:noxkeep, or choose a folder on this computer."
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


CODE_INFO_TEXT = (
    "Write these 25 words on paper, in this order. Whoever has them can "
    "open your vault."
)
COPY_HINT = "Only for your password manager, not for emails or chats."
COPY_NOTES = {
    CopyState.COPIED: (
        "Copied for one minute. Paste it into your password manager now."
    ),
    CopyState.GONE: "No longer on the clipboard.",
    CopyState.MAYBE: "Another program may still have the words.",
}


class CodeView(QWidget):
    """Show the 25 words of a recovery code and a copy button."""

    copy_wanted = Signal()

    def __init__(self, parent=None) -> None:
        """Create the code view."""
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.code_label = plain_label("", "codeLabel")
        font = QFontDatabase.systemFont(
            QFontDatabase.SystemFont.FixedFont
        )
        font.setPointSizeF(font.pointSizeF() * 1.3)
        self.code_label.setFont(font)
        self.code_label.setWordWrap(False)
        self.code_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.NoTextInteraction
        )
        layout.addWidget(self.code_label)
        row = QHBoxLayout()
        self.copy_button = button("Copy", "copyButton", "copy")
        self.copy_note = plain_label(COPY_HINT, "copyNote")
        row.addWidget(self.copy_button)
        row.addWidget(self.copy_note, 1)
        layout.addLayout(row)
        self.copy_button.clicked.connect(self.copy_wanted.emit)

    def show_code(self, code: str) -> None:
        """Show the words, five per line."""
        self.code_label.setText("\n".join(recovery_lines(code)))

    def forget(self) -> None:
        """Empty the code."""
        self.code_label.setText("")

    def show_copied(self, state: CopyState) -> None:
        """Say whether the code is on the clipboard."""
        self.copy_note.setText(COPY_NOTES[state])


class CodePage(QWidget):
    """Show the recovery code once, then check two words."""

    confirmed = Signal()
    copy_wanted = Signal()

    def __init__(self, code: str, parent=None) -> None:
        """Create the code screen for ``code``."""
        super().__init__(parent)
        self._words = code.split()
        self.asked: tuple[int, int] = ()
        layout = narrow_column(self, 640)
        layout.addWidget(title_label("Save your recovery code"))
        self.code_view = CodeView()
        self.code_label = self.code_view.code_label
        self.code_view.show_code(code)
        self.code_view.copy_wanted.connect(self.copy_wanted.emit)
        layout.addWidget(self.code_view)
        self.info_label = plain_label(CODE_INFO_TEXT, "infoLabel")
        layout.addWidget(self.info_label)
        self.written_button = button("I have saved them", "writtenButton")
        self.written_button.setDefault(True)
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
            "Show the words again", "againButton"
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

    def show_copied(self, state: CopyState) -> None:
        """Pass the clipboard state on to the view."""
        self.code_view.show_copied(state)

    def _show_step2(self) -> None:
        """Hide the code and ask for two words."""
        self.code_view.hide()
        self.code_view.forget()
        self.info_label.hide()
        self.written_button.hide()
        self.error_banner.show_text("")
        self._step2.show()
        self._pick_words()

    def _pick_words(self) -> None:
        """Pick two different words, smaller one first."""
        indices = secrets.SystemRandom().sample(
            range(len(self._words)), 2
        )
        self.asked = tuple(sorted(indices))
        self.first_label.setText(f"Word {self.asked[0] + 1}")
        self.second_label.setText(f"Word {self.asked[1] + 1}")
        self.first_edit.setText("")
        self.second_edit.setText("")
        self.first_edit.setFocus()

    def _show_step1(self) -> None:
        """Go back to showing the whole code."""
        self._step2.hide()
        self.asked = ()
        self.error_banner.show_text("")
        self.code_view.show_code(" ".join(self._words))
        self.code_view.show()
        self.info_label.show()
        self.written_button.show()
        self.written_button.setFocus()

    def _confirm(self) -> None:
        """Check the two entered words."""
        if len(self.asked) != 2:
            return
        typed = [
            word_number(edit.text())
            for edit in (self.first_edit, self.second_edit)
        ]
        if typed == [word_number(self._words[place]) for place in self.asked]:
            self.error_banner.show_text("")
            self.confirmed.emit()
        else:
            self.error_banner.show_text(
                "This does not match. Look at the words you "
                "saved and try again."
            )


class RevealPage(QWidget):
    """Show the recovery code after the passphrase was typed again."""

    passphrase_given = Signal(str)
    back_wanted = Signal()
    copy_wanted = Signal()

    def __init__(self, parent=None) -> None:
        """Create the reveal screen."""
        super().__init__(parent)
        self._busy = False
        layout = narrow_column(self, 640)
        layout.addWidget(title_label("Show your recovery code"))
        self._ask = QWidget()
        ask_layout = QVBoxLayout(self._ask)
        ask_layout.setContentsMargins(0, 0, 0, 0)
        self.ask_label = plain_label(
            "Type your passphrase. Make sure nobody sees your screen.",
            "askLabel",
        )
        ask_layout.addWidget(self.ask_label)
        self.passphrase_edit = QLineEdit()
        self.passphrase_edit.setObjectName("passphraseEdit")
        self.passphrase_edit.setEchoMode(
            QLineEdit.EchoMode.Password
        )
        self.passphrase_edit.setPlaceholderText("Passphrase")
        ask_layout.addWidget(self.passphrase_edit)
        self.error_banner = Banner("error", "errorBanner")
        ask_layout.addWidget(self.error_banner)
        row = QHBoxLayout()
        self.back_button = button("Back", "backButton")
        self.show_button = button("Show", "showButton")
        self.show_button.setDefault(True)
        row.addWidget(self.back_button)
        row.addWidget(self.show_button)
        ask_layout.addLayout(row)
        layout.addWidget(self._ask)
        self._shown = QWidget()
        shown_layout = QVBoxLayout(self._shown)
        shown_layout.setContentsMargins(0, 0, 0, 0)
        self.code_view = CodeView()
        self.code_view.copy_wanted.connect(self.copy_wanted.emit)
        shown_layout.addWidget(self.code_view)
        self.info_label = plain_label(CODE_INFO_TEXT, "infoLabel")
        shown_layout.addWidget(self.info_label)
        self.done_button = button("Done", "doneButton")
        shown_layout.addWidget(self.done_button)
        layout.addWidget(self._shown)
        self._shown.hide()
        self.passphrase_edit.textChanged.connect(self._refresh)
        self.passphrase_edit.returnPressed.connect(
            self.show_button.click
        )
        self.show_button.clicked.connect(self._show)
        self.back_button.clicked.connect(self.back_wanted.emit)
        self.done_button.clicked.connect(self.back_wanted.emit)
        self._refresh()

    def _refresh(self) -> None:
        """Enable the show button only with text and not busy."""
        self.passphrase_edit.setEnabled(not self._busy)
        self.back_button.setEnabled(not self._busy)
        self.show_button.setEnabled(
            not self._busy and bool(self.passphrase_edit.text())
        )

    def _show(self) -> None:
        """Send the passphrase and clear the field at once."""
        text = self.passphrase_edit.text()
        if not text or self._busy:
            return
        self.error_banner.show_text("")
        self.passphrase_given.emit(text)
        self.passphrase_edit.setText("")

    def set_busy(self, busy: bool) -> None:
        """Disable the ask inputs and buttons while busy."""
        self._busy = busy
        self._refresh()

    def show_error(self, text: str) -> None:
        """Show an error, clear the passphrase and focus it."""
        self.error_banner.show_text(text)
        self.passphrase_edit.setText("")
        self.passphrase_edit.setFocus()

    def show_code(self, code: str) -> None:
        """Show the code instead of the passphrase field."""
        self._ask.hide()
        self.code_view.show_code(code)
        self._shown.show()
        self.done_button.setFocus()

    def show_copied(self, state: CopyState) -> None:
        """Pass the clipboard state on to the view."""
        self.code_view.show_copied(state)
