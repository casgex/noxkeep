"""The look of the window: neon on black, with cut corners.

Inspired by science fiction games. All shapes are drawn here; there are no
pictures or fonts of others. Movement is short, never repeats while nothing
happens, and is off if the desktop has its animations turned off.
"""

import os
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSettings, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QIcon,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtWidgets import QApplication, QStyle

BLACK = "#07080c"
DEEP = "#0c0e15"
PANEL = "#141824"
LINE = "#2c3447"
YELLOW = "#fcee0a"
CYAN = "#25e2f5"
RED = "#ff4a66"
TEXT = "#e8f1f2"
DIM = "#93a5b1"
SELECTED = "#0d5361"

# Used if they are installed; otherwise the fixed font of the desktop.
_FAMILIES = ["Rajdhani", "Chakra Petch", "Oxanium"]

_animated = False

_SHEET = f"""
QMainWindow, QDialog, QMessageBox {{ background: {DEEP}; }}
QWidget {{ color: {TEXT}; }}
QLineEdit, QComboBox {{
    background: {BLACK}; border: 1px solid {LINE};
    border-left: 3px solid {CYAN}; padding: 6px 8px;
    selection-background-color: {CYAN}; selection-color: {BLACK};
}}
QLineEdit:focus, QComboBox:focus {{
    border-color: {YELLOW}; border-left-color: {YELLOW};
}}
QLineEdit:disabled, QComboBox:disabled {{
    color: {DIM}; border-left-color: {LINE};
}}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{
    background: {PANEL}; border: 1px solid {CYAN};
    selection-background-color: {SELECTED}; selection-color: {TEXT};
}}
QTreeView, QListView {{
    background: {BLACK}; alternate-background-color: #0b0d14;
    border: 1px solid {LINE}; outline: 1px solid {YELLOW};
}}
QTreeView:focus, QListView:focus {{ border-color: {CYAN}; }}
QTreeView::item {{ padding: 4px 2px; border: none; }}
QTreeView::item:hover {{ background: #132833; }}
QTreeView::item:selected {{ background: {SELECTED}; color: #ffffff; }}
QHeaderView {{ background: {BLACK}; }}
QHeaderView::section {{
    background: {PANEL}; color: {CYAN}; border: none;
    border-bottom: 1px solid {CYAN}; border-right: 1px solid {LINE};
    padding: 5px 8px;
}}
QTreeView::indicator {{
    width: 14px; height: 14px; border: 1px solid {CYAN};
    background: {BLACK};
}}
QTreeView::indicator:checked {{
    background: {YELLOW}; border: 1px solid {YELLOW};
}}
QTreeView::indicator:indeterminate {{ border: 1px solid {YELLOW}; }}
QMenu {{
    background: {PANEL}; border: 1px solid {CYAN}; padding: 6px 0;
}}
QMenu::item {{ padding: 8px 28px 8px 12px; }}
QMenu::item:selected {{ background: {YELLOW}; color: {BLACK}; }}
QMenu::item:disabled {{ color: {DIM}; background: transparent; }}
QMenu::separator {{ height: 1px; background: {LINE}; margin: 6px 10px; }}
QMenu::icon {{ padding-left: 10px; }}
QCheckBox {{ spacing: 9px; }}
QCheckBox::indicator {{
    width: 14px; height: 14px; border: 1px solid {CYAN};
    background: {BLACK};
}}
QCheckBox::indicator:checked {{
    background: {YELLOW}; border: 1px solid {YELLOW};
}}
QCheckBox::indicator:indeterminate {{ border: 1px solid {YELLOW}; }}
QCheckBox::indicator:disabled {{ border-color: {LINE}; }}
QCheckBox:focus {{ color: {YELLOW}; }}
QPushButton {{
    background: {PANEL}; color: {CYAN}; border: 1px solid {CYAN};
    padding: 7px 16px;
}}
QPushButton:default {{ background: {YELLOW}; color: {BLACK}; }}
QPushButton:hover, QPushButton:focus {{ border: 1px solid #ffffff; }}
QScrollBar {{ background: {BLACK}; border: none; }}
QScrollBar:vertical {{ width: 11px; }}
QScrollBar:horizontal {{ height: 11px; }}
QScrollBar::handle {{ background: {LINE}; min-height: 28px; margin: 2px; }}
QScrollBar::handle:hover {{ background: {CYAN}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: none; }}
QToolTip {{
    background: {PANEL}; color: {TEXT}; border: 1px solid {YELLOW};
    padding: 4px;
}}
"""


def use(app: QApplication) -> None:
    """Give ``app`` this look."""
    global _animated
    # The desktop says 0 if the user has turned animations off. Its own
    # style must be asked, before it is replaced.
    _animated = _kde_animated() and app.style().styleHint(
        QStyle.StyleHint.SH_Widget_Animation_Duration
    ) > 0
    app.setStyle("Fusion")
    app.setPalette(_palette())
    app.setStyleSheet(_SHEET)


def _kde_animated() -> bool:
    """Return ``False`` if animations are off in the settings of KDE."""
    base = os.environ.get("XDG_CONFIG_HOME", "")
    if not base.startswith("/"):
        base = str(Path.home() / ".config")
    settings = QSettings(f"{base}/kdeglobals", QSettings.Format.IniFormat)
    try:
        return float(settings.value("KDE/AnimationDurationFactor", 1)) > 0
    except (TypeError, ValueError):
        return True


def app_icon() -> QIcon:
    """Return the picture of the program."""
    return QIcon(str(Path(__file__).with_name("noxkeep.svg")))


def animated() -> bool:
    """Return whether things may move."""
    return _animated


def _palette() -> QPalette:
    """Return the colors for what the style sheet does not cover."""
    roles = QPalette.ColorRole
    palette = QPalette()
    for role, color in (
        (roles.Window, DEEP),
        (roles.WindowText, TEXT),
        (roles.Base, BLACK),
        (roles.AlternateBase, "#0b0d14"),
        (roles.Text, TEXT),
        (roles.PlaceholderText, DIM),
        (roles.Button, PANEL),
        (roles.ButtonText, TEXT),
        (roles.BrightText, YELLOW),
        (roles.ToolTipBase, PANEL),
        (roles.ToolTipText, TEXT),
        (roles.Highlight, SELECTED),
        (roles.HighlightedText, "#ffffff"),
        (roles.Link, CYAN),
        (roles.LinkVisited, CYAN),
        (roles.Accent, CYAN),
    ):
        palette.setColor(role, QColor(color))
    for role in (roles.WindowText, roles.Text, roles.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(DIM))
    return palette


def display_font(size: float, *, capitals: bool = True) -> QFont:
    """Return the font for titles and buttons.

    ``capitals`` only changes how the text looks. It is not for names of
    files, because "a" and "A" are different ones.
    """
    fixed = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
    font = QFont(fixed)
    font.setFamilies([*_FAMILIES, *fixed.families()])
    font.setPointSizeF(size)
    font.setWeight(QFont.Weight.Bold)
    if capitals:
        font.setCapitalization(QFont.Capitalization.AllUppercase)
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 1)
    return font


def cut_shape(area: QRectF, cut: float) -> QPolygonF:
    """Return ``area`` without its lower right and upper left corner."""
    small = cut * 0.5
    return QPolygonF([
        QPointF(area.left() + small, area.top()),
        QPointF(area.right(), area.top()),
        QPointF(area.right(), area.bottom() - cut),
        QPointF(area.right() - cut, area.bottom()),
        QPointF(area.left(), area.bottom()),
        QPointF(area.left(), area.top() + small),
    ])


# Each sign is made of lines on a field of 24 by 24. A tuple of numbers is
# one line through these points; ("o", x, y, r) is a circle.
_SIGNS: dict[str, tuple[tuple, ...]] = {
    "folder": ((3, 6, 9, 6, 11, 9, 21, 9, 21, 16, 18, 19, 3, 19, 3, 6),),
    "folder-new": (
        (3, 6, 9, 6, 11, 9, 21, 9, 21, 16, 18, 19, 3, 19, 3, 6),
        (12, 11.5, 12, 16.5),
        (9.5, 14, 14.5, 14),
    ),
    "file": (
        (6, 3, 14, 3, 18, 7, 18, 21, 6, 21, 6, 3),
        (14, 3, 14, 7, 18, 7),
        (9, 12, 15, 12),
        (9, 16, 13, 16),
    ),
    "upload": ((12, 16, 12, 4), (7, 9, 12, 4, 17, 9),
               (4, 15, 4, 20, 18, 20, 20, 18, 20, 15)),
    "restore": ((12, 4, 12, 16), (7, 11, 12, 16, 17, 11),
                (4, 15, 4, 20, 18, 20, 20, 18, 20, 15)),
    "import": ((8, 15, 5, 15, 3, 13, 3, 10, 5, 8, 7, 8, 9, 4, 14, 4, 17, 8,
                19, 8, 21, 10, 21, 13, 19, 15, 16, 15),
               (12, 10, 12, 20), (8.5, 17, 12, 20.5, 15.5, 17)),
    "delete": ((4, 7, 20, 7), (9, 7, 9, 4, 15, 4, 15, 7),
               (6, 7, 7, 20, 17, 20, 18, 7), (10, 11, 10, 16),
               (14, 11, 14, 16)),
    "refresh": ((19, 5, 19, 10, 14, 10), (19, 10, 16, 6, 11, 5, 7, 7, 5, 12,
                                          7, 17, 12, 19, 17, 17)),
    "lock": ((5, 11, 19, 11, 19, 18, 17, 20, 5, 20, 5, 11),
             (8, 11, 8, 6, 10, 4, 14, 4, 16, 6, 16, 11), (12, 14, 12, 17)),
    "key": (("o", 8, 12, 4), (12, 12, 21, 12, 21, 16), (17, 12, 17, 15)),
    "automatic": (("o", 12, 12, 8.5), (12, 7, 12, 12, 16, 14)),
    "menu": ((4, 7, 20, 7), (4, 12, 20, 12), (4, 17, 15, 17)),
    "add": ((12, 5, 12, 19), (5, 12, 19, 12)),
    "remove": ((5, 12, 19, 12),),
    "copy": ((8, 8, 20, 8, 20, 20, 8, 20, 8, 8),
             (8, 16, 4, 16, 4, 4, 16, 4, 16, 8)),
    "error": ((8, 3, 16, 3, 21, 8, 21, 16, 16, 21, 8, 21, 3, 16, 3, 8, 8, 3),
              (12, 7, 12, 13), (12, 16, 12, 17)),
    "warning": ((12, 3, 22, 20, 2, 20, 12, 3), (12, 9, 12, 14),
                (12, 16.5, 12, 17.5)),
    "info": (("o", 12, 12, 9), (12, 11, 12, 17), (12, 7, 12, 8)),
}


def draw_sign(
    painter: QPainter, name: str, area: QRectF, color: QColor
) -> None:
    """Draw the sign ``name`` into ``area``."""
    path = QPainterPath()
    for line in _SIGNS[name]:
        if line[0] == "o":
            _word, x, y, radius = line
            path.addEllipse(QPointF(x, y), radius, radius)
            continue
        path.moveTo(line[0], line[1])
        for position in range(2, len(line), 2):
            path.lineTo(line[position], line[position + 1])
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.translate(area.topLeft())
    painter.scale(area.width() / 24, area.height() / 24)
    pen = QPen(color, 1.9)
    pen.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawPath(path)
    painter.restore()


def sign_icon(name: str, color: str = CYAN) -> QIcon:
    """Return the sign ``name`` for menus and lists."""
    icon = QIcon()
    for mode, shade in (
        (QIcon.Mode.Normal, color),
        (QIcon.Mode.Active, BLACK),
        (QIcon.Mode.Selected, color),
        (QIcon.Mode.Disabled, LINE),
    ):
        for size in (16, 32, 64):
            picture = QPixmap(size, size)
            picture.fill(Qt.GlobalColor.transparent)
            painter = QPainter(picture)
            draw_sign(painter, name, QRectF(0, 0, size, size), QColor(shade))
            painter.end()
            icon.addPixmap(picture, mode)
    return icon
