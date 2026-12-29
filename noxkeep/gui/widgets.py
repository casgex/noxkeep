"""Small widgets that all screens use.

Every text goes through ``escape_text`` and is shown as plain text, so a
file name can neither look like formatting nor change the direction.
"""

import html

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from noxkeep._text import escape_text
from noxkeep.gui import theme
from noxkeep.gui.neon import NeonButton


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


class _Title(_PlainLabel):
    """A title with a yellow bar in front."""

    def paintEvent(self, event) -> None:
        """Draw the bar, then the text."""
        painter = QPainter(self)
        painter.fillRect(
            QRectF(0, 4, 4, self.height() - 8), QColor(theme.YELLOW)
        )
        painter.end()
        super().paintEvent(event)


def title_label(text: str, *, capitals: bool = True) -> QLabel:
    """Return the title of a screen.

    One with the name of a file is not for ``capitals``.
    """
    label = _Title()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setText(text)
    label.setObjectName("titleLabel")
    label.setContentsMargins(14, 2, 0, 2)
    label.setFont(
        theme.display_font(
            label.font().pointSizeF() * 1.5, capitals=capitals
        )
    )
    return label


def button(text: str, name: str, sign: str = "") -> NeonButton:
    """Return a button; ``sign`` is a name in ``theme``."""
    result = NeonButton(text, sign)
    result.setObjectName(name)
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


def tool_tip(*lines: str) -> str:
    """Return ``lines`` so that Qt shows them as they are, never as HTML."""
    text = "<br>".join(html.escape(escape_text(line)) for line in lines)
    return f"<qt>{text}</qt>"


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
    """A framed message with a sign; hidden while it has no text."""

    _COLORS = {
        "error": theme.RED,
        "warning": theme.YELLOW,
        "info": theme.CYAN,
    }

    def __init__(self, kind: str, name: str) -> None:
        """Create a hidden banner: "error", "warning" or "info"."""
        super().__init__()
        self.setObjectName(name)
        self._color = self._COLORS[kind]
        icon = QLabel()
        icon.setPixmap(theme.sign_icon(kind, self._color).pixmap(18, 18))
        self._label = plain_label("", name + "Text")
        row = QHBoxLayout(self)
        row.setContentsMargins(16, 9, 14, 9)
        row.addWidget(icon, 0, Qt.AlignmentFlag.AlignTop)
        row.addWidget(self._label, 1)
        self.hide()

    def paintEvent(self, event) -> None:
        """Draw the frame in the color of the message."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        area = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        color = QColor(self._color)
        painter.setPen(QPen(color, 1.2))
        color.setAlpha(28)
        painter.setBrush(color)
        painter.drawPolygon(theme.cut_shape(area, 11))
        painter.fillRect(
            QRectF(area.left(), area.top() + 7, 4, area.height() - 7),
            QColor(self._color),
        )
        painter.end()

    def text(self) -> str:
        """Return the shown text."""
        return self._label.text()

    def show_text(self, text: str) -> None:
        """Show ``text`` (already escaped), or hide the banner if empty."""
        self._label.setText(text)
        self.setVisible(bool(text))
