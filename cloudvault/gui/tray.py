"""The icon next to the clock, while folders are uploaded automatically."""

from PySide6.QtCore import QObject, QRectF, QTimer, Signal
from PySide6.QtDBus import QDBus, QDBusConnection, QDBusMessage
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from cloudvault.gui import theme

_SIZE = 64
_AGAIN_SECONDS = 5
_WATCHER = "org.kde.StatusNotifierWatcher"


def _is_there() -> bool:
    """Return whether the desktop has a place for such icons now.

    Qt asks only once and remembers the answer. When CloudVault starts at
    login, the desktop may not be ready yet, so ask without Qt's help
    before the first icon is made.
    """
    question = QDBusMessage.createMethodCall(
        _WATCHER,
        "/StatusNotifierWatcher",
        "org.freedesktop.DBus.Properties",
        "Get",
    )
    question.setArguments([_WATCHER, "IsStatusNotifierHostRegistered"])
    question.setAutoStartService(False)
    answer = QDBusConnection.sessionBus().call(
        question, QDBus.CallMode.Block, 1000
    )
    if answer.type() != QDBusMessage.MessageType.ReplyMessage:
        return False
    values = answer.arguments()
    value = values[0] if values else False
    return bool(value.variant() if hasattr(value, "variant") else value)


class Tray(QObject):
    """Shows that uploads go on, also while there is no window.

    Everybody who looks at the screen can see it, also when the vault is
    locked. So it never shows a name.
    """

    open_wanted = Signal()
    now_wanted = Signal()
    quit_wanted = Signal()

    def __init__(self, icon: QIcon, parent: QObject | None = None) -> None:
        """Create it without showing it."""
        super().__init__(parent)
        self._base = icon.pixmap(_SIZE, _SIZE)
        self._look = ""
        self.menu = QMenu()
        self.menu.setObjectName("trayMenu")
        self.status_entry = self.menu.addAction("")
        self.status_entry.setEnabled(False)
        self.menu.addSeparator()
        self.open_entry = self.menu.addAction("Open CloudVault")
        self.now_entry = self.menu.addAction("Upload now")
        self.menu.addSeparator()
        self.quit_entry = self.menu.addAction("Quit CloudVault")
        self.open_entry.triggered.connect(self.open_wanted)
        self.now_entry.triggered.connect(self.now_wanted)
        self.quit_entry.triggered.connect(self.quit_wanted)
        # Made when it is first needed and possible.
        self.icon: QSystemTrayIcon | None = None
        self._active = False
        self._tip = ""
        self._timer = QTimer(self)
        self._timer.setInterval(_AGAIN_SECONDS * 1000)
        self._timer.timeout.connect(self._show)

    @property
    def usable(self) -> bool:
        """Return whether the user can see the icon and click on it."""
        return (
            self.icon is not None and self.icon.isVisible() and _is_there()
        )

    def update(
        self, active: bool, text: str, *, busy: bool, problem: bool
    ) -> None:
        """Show the state, or no icon if not ``active``."""
        if not active:
            self.hide()
            return
        self._active = True
        self.status_entry.setText(text)
        self._tip = f"CloudVault: {text}"
        self.now_entry.setEnabled(not busy)
        look = "problem" if problem else "busy" if busy else "quiet"
        if look != self._look:
            self._look = look
            if self.icon is not None:
                self.icon.setIcon(self._picture(look))
        self._show()

    def _show(self) -> None:
        """Show the icon, or try it again later."""
        if self.icon is None:
            if not _is_there():
                self._timer.start()
                return
            self._timer.stop()
            self.icon = QSystemTrayIcon(self._picture(self._look), self)
            self.icon.setContextMenu(self.menu)
            self.icon.activated.connect(self._activated)
        if self.icon.toolTip() != self._tip:
            self.icon.setToolTip(self._tip)
        if self._active and not self.icon.isVisible():
            self.icon.show()

    def hide(self) -> None:
        """Take the icon away."""
        self._active = False
        self._timer.stop()
        if self.icon is not None:
            self.icon.hide()

    def _picture(self, look: str) -> QIcon:
        """Return the icon with a mark in the corner."""
        picture = QPixmap(self._base)
        color = {"busy": theme.CYAN, "problem": theme.RED}.get(look)
        if color is not None:
            painter = QPainter(picture)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(QColor(theme.BLACK), 5))
            painter.setBrush(QColor(color))
            side = picture.width() * 0.42
            painter.drawEllipse(QRectF(
                picture.width() - side - 3, picture.height() - side - 3,
                side, side,
            ))
            painter.end()
        return QIcon(picture)

    def _activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        """Open the window with a click."""
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.open_wanted.emit()
