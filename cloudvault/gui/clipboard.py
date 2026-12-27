"""Copies a secret and takes it off the clipboard again."""

import enum
import time

from PySide6.QtCore import QMimeData, QObject, QTimer, Signal
from PySide6.QtGui import QGuiApplication

KEEP_FOR_SECONDS = 60


def _now() -> float:
    """Return a time that also runs while the computer sleeps."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


class CopyState(enum.Enum):
    """What is known about a secret that was copied."""

    COPIED = "copied"
    GONE = "gone"
    # Another program has put it back, or nobody can tell.
    MAYBE = "maybe"


class SecretClipboard(QObject):
    """Holds one secret on the clipboard for a short time.

    What was copied after it is left alone, unless it is the same text: a
    phone or another program can put that back without the mark.
    """

    changed = Signal(object)

    def __init__(
        self, parent: QObject | None = None, keep_for: float = KEEP_FOR_SECONDS
    ) -> None:
        """Prepare the clipboard; nothing is copied yet."""
        super().__init__(parent)
        self.state = CopyState.GONE
        self._keep_for = keep_for
        self._data: QMimeData | None = None
        self._text = ""
        self._until = 0.0
        self._next_look = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(max(20, min(500, int(keep_for * 100))))
        self._timer.timeout.connect(self._look)

    def copy(self, text: str) -> None:
        """Copy ``text`` and mark it as a secret."""
        data = QMimeData()
        data.setText(text)
        # Password managers use this too. The clipboard history of KDE
        # leaves out what has it.
        data.setData("x-kde-passwordManagerHint", b"secret")
        self._data = data
        self._text = text
        self._until = _now() + self._keep_for
        self._next_look = 0.0
        QGuiApplication.clipboard().setMimeData(data)
        self._timer.start()
        self._set_state(CopyState.COPIED)

    def clear(self) -> None:
        """Take the secret off the clipboard now and forget it."""
        if not self._text:
            return
        if self._is_ours() or self._same(self._seen()):
            QGuiApplication.clipboard().clear()
        self._end()

    def _look(self) -> None:
        """Clear the clipboard when it is time, or note that it changed."""
        late = _now() >= self._until
        if self._is_ours():
            if late:
                self.clear()
            return
        seen = self._seen() if _now() >= self._next_look else None
        if seen is not None and not self._same(seen):
            self._end()
        elif late:
            if seen is not None:
                # The desktop may refuse this. The next look will tell.
                QGuiApplication.clipboard().clear()
            self._set_state(CopyState.MAYBE)

    def _is_ours(self) -> bool:
        """Return whether the clipboard still has what was copied here."""
        return QGuiApplication.clipboard().mimeData() is self._data

    def _seen(self) -> str | None:
        """Return the text on the clipboard, or None if nobody can tell.

        Wayland shows what others copied only to the window in use. Without
        that, Qt still has the formats of the last copy, but no text.
        """
        if (
            QGuiApplication.platformName().startswith("wayland")
            and QGuiApplication.focusWindow() is None
        ):
            return None
        data = QGuiApplication.clipboard().mimeData()
        if data is None or not data.hasText():
            return ""
        start = _now()
        text = data.text()
        if _now() - start > 0.5:
            # The other program is slow, and the window hangs meanwhile.
            self._next_look = _now() + 30
        return text or None

    def _same(self, seen: str | None) -> bool:
        """Return whether ``seen`` has the words of the secret."""
        return seen is not None and seen.split() == self._text.split()

    def _end(self) -> None:
        """Forget the secret; it is no longer on the clipboard."""
        self._timer.stop()
        self._data = None
        self._text = ""
        self._set_state(CopyState.GONE)

    def _set_state(self, state: CopyState) -> None:
        """Tell the window about a new state."""
        if state is not self.state:
            self.state = state
            self.changed.emit(state)
