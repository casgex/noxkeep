"""Small widgets that all screens use.

Every text goes through ``escape_text`` and is shown as plain text, so a
file name can neither look like formatting nor change the direction.
"""

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon, QPainter
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from cloudvault._text import escape_text


def _wrappable(text: str) -> str:
    """Shorten very long lines and let long words wrap.

    A label is as wide as its longest word, so a long file name could
    push the buttons off the screen.
    """
    lines = []
    for line in text.split("\n"):
        if len(line) > 400:
            line = line[:200] + " … " + line[-200:]
        words = []
        for word in line.split(" "):
            if len(word) > 40:
                # A space without width.
                word = "\u200b".join(
                    word[start:start + 20]
                    for start in range(0, len(word), 20)
                )
            words.append(word)
        lines.append(" ".join(words))
    return "\n".join(lines)


# Shown when ``is_changed_name`` refuses a folder.
CHANGED_FOLDER = (
    "The name of this folder has unusual characters and cannot be used "
    "here. Choose a folder with an ordinary name."
)


def is_changed_name(name: str) -> bool:
    """Return whether Qt may have changed a name in a file dialog.

    It puts U+FFFD in the place of bytes that it cannot decode, and a file
    that is really called like this can exist too.
    """
    return "\ufffd" in name


class _PlainLabel(QLabel):
    """A label that remembers its text without the changes for wrapping."""

    _plain = ""

    def setText(self, text: str) -> None:
        """Show ``text``."""
        self._plain = text
        super().setText(_wrappable(text))

    def text(self) -> str:
        """Return the text as it was given."""
        return self._plain


def plain_label(text: str = "", name: str = "") -> QLabel:
    """Return a label that shows ``text`` as it is and wraps it."""
    label = _PlainLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setText(text)
    label.setObjectName(name)
    return label


def title_label(text: str) -> QLabel:
    """Return the title of a screen."""
    label = plain_label(text, "titleLabel")
    font = label.font()
    font.setPointSizeF(font.pointSizeF() * 1.5)
    font.setBold(True)
    label.setFont(font)
    return label


def button(text: str, name: str, icon: str = "") -> QPushButton:
    """Return a button; ``icon`` is a name from the icon theme."""
    result = QPushButton(text)
    result.setObjectName(name)
    if icon:
        result.setIcon(QIcon.fromTheme(icon))
    return result


def narrow_column(
    page: QWidget, width: int = 520, *, fill: bool = False
) -> QVBoxLayout:
    """Give ``page`` a centred column and return its layout.

    With ``fill`` the column uses the whole height, for a list.
    """
    column = QWidget()
    column.setMaximumWidth(width)
    column.setSizePolicy(
        QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum
    )
    if fill:
        column.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
    inner = QVBoxLayout(column)
    inner.setSpacing(12)
    middle = QHBoxLayout()
    middle.addStretch(1)
    middle.addWidget(column, 100)
    middle.addStretch(1)
    outer = QVBoxLayout(page)
    if fill:
        outer.addLayout(middle, 1)
    else:
        outer.addStretch(1)
        outer.addLayout(middle)
        outer.addStretch(2)
    return inner


class ElidedLabel(QLabel):
    """One line of plain text, shortened in the middle if too long."""

    def __init__(self, name: str = "") -> None:
        """Create an empty label."""
        super().__init__()
        self.setObjectName(name)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed
        )

    def show_text(self, text: str) -> None:
        """Show ``text``, which may come from a file name."""
        self.setText(escape_text(text))

    def minimumSizeHint(self) -> QSize:
        """Allow any width."""
        return QSize(0, super().minimumSizeHint().height())

    def paintEvent(self, event) -> None:
        """Draw the shortened text."""
        painter = QPainter(self)
        text = self.fontMetrics().elidedText(
            self.text(), Qt.TextElideMode.ElideMiddle, self.width()
        )
        self.style().drawItemText(
            painter,
            self.rect(),
            int(self.alignment()),
            self.palette(),
            self.isEnabled(),
            text,
            self.foregroundRole(),
        )


class Banner(QFrame):
    """A framed message with an icon; hidden while it has no text."""

    _ICONS = {
        "error": QStyle.StandardPixmap.SP_MessageBoxCritical,
        "warning": QStyle.StandardPixmap.SP_MessageBoxWarning,
        "info": QStyle.StandardPixmap.SP_MessageBoxInformation,
    }

    def __init__(self, kind: str, name: str) -> None:
        """Create a hidden banner: "error", "warning" or "info"."""
        super().__init__()
        self.setObjectName(name)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        icon = QLabel()
        size = self.style().pixelMetric(
            QStyle.PixelMetric.PM_SmallIconSize
        )
        icon.setPixmap(
            self.style().standardIcon(self._ICONS[kind]).pixmap(size, size)
        )
        self._label = plain_label("", name + "Text")
        row = QHBoxLayout(self)
        row.addWidget(icon, 0, Qt.AlignmentFlag.AlignTop)
        row.addWidget(self._label, 1)
        self.hide()

    def text(self) -> str:
        """Return the shown text."""
        return self._label.text()

    def show_text(self, text: str) -> None:
        """Show ``text`` (already escaped), or hide the banner if empty."""
        self._label.setText(text)
        self.setVisible(bool(text))
