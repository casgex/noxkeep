"""Widgets that draw themselves in the look of ``theme``."""

import random

from PySide6.QtCore import (
    QPointF,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
)
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QStyle,
    QStyleOptionButton,
    QStyleOptionViewItem,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from noxkeep.gui import theme

_CUT = 11.0


def _glitch(painter: QPainter, area: QRectF, draw, strength: float) -> None:
    """Call ``draw(color)`` in torn stripes; ``None`` is the real color.

    ``strength`` goes from 1 to 0.
    """
    shift = 5 * strength
    for color, side in ((theme.CYAN, -shift), (theme.RED, shift)):
        painter.save()
        painter.setOpacity(0.75)
        painter.translate(side, 0)
        draw(QColor(color))
        painter.restore()
    stripes = 5
    height = area.height() / stripes
    for number in range(stripes):
        painter.save()
        painter.setClipRect(QRectF(
            area.left() - 12, area.top() + number * height,
            area.width() + 24, height + 1,
        ))
        painter.translate(random.uniform(-shift, shift), 0)
        draw(None)
        painter.restore()


class NeonButton(QPushButton):
    """A button with cut corners; the default one is yellow."""

    def __init__(self, text: str, sign: str = "") -> None:
        """Create the button; ``sign`` is a name in ``theme``."""
        super().__init__(text)
        self._sign = sign
        self._danger = False
        self.setFont(theme.display_font(self.font().pointSizeF()))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._motion = QVariantAnimation(self)
        self._motion.setDuration(200)
        self._motion.setStartValue(1.0)
        self._motion.setEndValue(0.0)
        self._motion.valueChanged.connect(lambda _value: self.update())

    def set_danger(self) -> None:
        """Mark it as a button that destroys something."""
        self._danger = True
        self.update()

    def sizeHint(self) -> QSize:
        """Return the size for text, sign and corners."""
        metrics = self.fontMetrics()
        text = self.text().replace("&&", "&")
        width = metrics.horizontalAdvance(text) + 32
        if self._sign:
            width += 24 if text else 0
        if self.menu() is not None:
            width += 16
        return QSize(max(width, 44), metrics.height() + 17)

    def minimumSizeHint(self) -> QSize:
        """Never cut off the text."""
        return self.sizeHint()

    def enterEvent(self, event) -> None:
        """Flicker for a moment when the pointer comes."""
        super().enterEvent(event)
        if self.isEnabled() and theme.animated():
            self._motion.start()

    def _colors(self) -> tuple[QColor | None, QColor, QColor]:
        """Return fill, edge and text color."""
        main = QColor(theme.RED if self._danger else theme.CYAN)
        if not self.isEnabled():
            return None, QColor(theme.LINE), QColor("#66747f")
        if self.isDown():
            return QColor("#ffffff"), QColor("#ffffff"), QColor(theme.BLACK)
        if self.isDefault():
            fill = QColor(theme.YELLOW)
            if self.underMouse():
                fill = QColor("#fff76a")
            return fill, fill, QColor(theme.BLACK)
        if self.underMouse():
            return main, main, QColor(theme.BLACK)
        soft = QColor(main)
        soft.setAlpha(26)
        return soft, main, main

    def paintEvent(self, event) -> None:
        """Draw the shape, the sign and the text."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        area = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        fill, edge, ink = self._colors()
        painter.setPen(QPen(edge, 1.4))
        painter.setBrush(fill if fill is not None else Qt.BrushStyle.NoBrush)
        painter.drawPolygon(theme.cut_shape(area, _CUT))
        if self.hasFocus() and self.isEnabled():
            ring = theme.BLACK if self.isDefault() else "#ffffff"
            painter.setPen(QPen(QColor(ring), 1.4))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPolygon(
                theme.cut_shape(area.adjusted(3, 3, -3, -3), _CUT - 2)
            )

        def draw(color: QColor | None) -> None:
            self._draw_content(painter, area, color or ink)

        strength = self._motion.currentValue()
        if self._motion.state() == QVariantAnimation.State.Running:
            _glitch(painter, area, draw, strength)
        else:
            draw(None)
        painter.end()

    def _draw_content(
        self, painter: QPainter, area: QRectF, color: QColor
    ) -> None:
        """Draw sign and text in the middle, and an arrow for a menu."""
        text = self.text().replace("&&", "&")
        metrics = self.fontMetrics()
        width = metrics.horizontalAdvance(text)
        sign = 16.0 if self._sign else 0.0
        gap = 8.0 if self._sign and text else 0.0
        arrow = 16.0 if self.menu() is not None else 0.0
        left = area.center().x() - (sign + gap + width + arrow) / 2
        if self._sign:
            theme.draw_sign(
                painter, self._sign,
                QRectF(left, area.center().y() - 8, 16, 16), color,
            )
        painter.setPen(color)
        painter.setFont(self.font())
        painter.drawText(
            QRectF(left + sign + gap, area.top(), width + 4, area.height()),
            int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
            text,
        )
        if arrow:
            right = left + sign + gap + width + 13
            middle = area.center().y()
            painter.setPen(QPen(color, 1.8))
            painter.drawPolyline([
                QPointF(right - 4, middle - 2), QPointF(right, middle + 2),
                QPointF(right + 4, middle - 2),
            ])


def _check_mark(painter: QPainter, box: QRectF) -> None:
    """Draw the mark of a ticked box."""
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(QColor(theme.BLACK), 2.2))
    painter.drawPolyline([
        QPointF(box.left() + 3.5, box.center().y()),
        QPointF(box.center().x() - 1, box.bottom() - 4),
        QPointF(box.right() - 3, box.top() + 4),
    ])


def _part_mark(painter: QPainter, box: QRectF) -> None:
    """Draw the mark of a partly ticked box."""
    painter.fillRect(box.adjusted(4, 4, -4, -4), QColor(theme.YELLOW))


class NeonCheck(QCheckBox):
    """A box with a check mark, which a style sheet cannot draw."""

    def paintEvent(self, event) -> None:
        """Draw the mark over the box."""
        super().paintEvent(event)
        state = self.checkState()
        if state == Qt.CheckState.Unchecked:
            return
        option = QStyleOptionButton()
        self.initStyleOption(option)
        box = QRectF(self.style().subElementRect(
            QStyle.SubElement.SE_CheckBoxIndicator, option, self
        ))
        painter = QPainter(self)
        if state == Qt.CheckState.Checked:
            _check_mark(painter, box)
        else:
            _part_mark(painter, box)
        painter.end()


class NeonBoxes(QStyledItemDelegate):
    """The marks of the boxes in a list: ticked, or only partly."""

    def paint(self, painter: QPainter, option, index) -> None:
        """Draw the row, then the mark over its box."""
        super().paint(painter, option, index)
        item = QStyleOptionViewItem(option)
        self.initStyleOption(item, index)
        features = QStyleOptionViewItem.ViewItemFeature
        if not item.features & features.HasCheckIndicator:
            return
        box = QRectF(item.widget.style().subElementRect(
            QStyle.SubElement.SE_ItemViewItemCheckIndicator,
            item, item.widget,
        ))
        painter.save()
        if item.checkState == Qt.CheckState.Checked:
            _check_mark(painter, box)
        elif item.checkState == Qt.CheckState.PartiallyChecked:
            _part_mark(painter, box)
        painter.restore()


class NeonCombo(QComboBox):
    """A list to open, with an arrow in the color of the theme."""

    def paintEvent(self, event) -> None:
        """Draw the arrow over the field."""
        super().paintEvent(event)
        x, y = self.width() - 15.0, self.height() / 2
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = theme.CYAN if self.isEnabled() else theme.LINE
        painter.setPen(QPen(QColor(color), 1.8))
        painter.drawPolyline([
            QPointF(x - 5, y - 2), QPointF(x, y + 3), QPointF(x + 5, y - 2),
        ])
        painter.end()


class NeonBar(QProgressBar):
    """A progress bar made of blocks."""

    def __init__(self) -> None:
        """Create the bar."""
        super().__init__()
        self.setTextVisible(False)
        self._step = 0
        self._timer = QTimer(self)
        self._timer.setInterval(90)
        self._timer.timeout.connect(self._go_on)

    def sizeHint(self) -> QSize:
        """Return the usual height."""
        return QSize(240, 18)

    def _go_on(self) -> None:
        """Move the blocks while the end is not known."""
        self._step += 1
        self.update()

    def _unknown(self) -> bool:
        """Return whether the end is not known."""
        return self.minimum() == self.maximum()

    def paintEvent(self, event) -> None:
        """Draw the blocks."""
        moving = self._unknown() and self.isVisible() and theme.animated()
        if moving != self._timer.isActive():
            if moving:
                self._timer.start()
            else:
                self._timer.stop()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        area = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        painter.setPen(QPen(QColor(theme.LINE), 1))
        painter.setBrush(QColor(theme.BLACK))
        painter.drawPolygon(theme.cut_shape(area, 8))
        inner = area.adjusted(6, 4, -9, -4)
        number = max(1, int(inner.width() // 10))
        width = inner.width() / number
        span = self.maximum() - self.minimum()
        part = (self.value() - self.minimum()) / span if span else 0
        painter.setPen(Qt.PenStyle.NoPen)
        for block in range(number):
            if self._unknown():
                away = (self._step - block) % number
                lit = away < 6
                color = QColor(theme.CYAN)
                color.setAlpha(max(40, 255 - away * 40))
            else:
                lit = part > 0 and block < max(1, round(part * number))
                color = QColor(theme.YELLOW)
            if not lit:
                color = QColor(theme.PANEL)
            painter.setBrush(color)
            painter.drawRect(QRectF(
                inner.left() + block * width, inner.top(),
                width - 2.5, inner.height(),
            ))
        painter.end()


class Backdrop(QWidget):
    """The black room behind all screens, with a head line.

    The head has the name of the program and whether the vault is open.
    """

    def __init__(self, content: QWidget, icon: QIcon) -> None:
        """Put ``content`` below the head."""
        super().__init__()
        name = QLabel("Noxkeep")
        name.setObjectName("nameLabel")
        name.setFont(theme.display_font(15))
        name.setStyleSheet(f"color: {theme.YELLOW};")
        picture = QLabel()
        picture.setPixmap(icon.pixmap(26, 26))
        self._state = QLabel()
        self._state.setObjectName("stateLabel")
        self._state.setFont(theme.display_font(9))
        head = QHBoxLayout()
        head.setContentsMargins(20, 12, 20, 6)
        head.setSpacing(10)
        head.addWidget(picture)
        head.addWidget(name)
        head.addStretch(1)
        head.addWidget(self._state)
        self._head = head
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addLayout(head)
        content.setContentsMargins(11, 8, 11, 8)
        layout.addWidget(content, 1)
        self._sweep = _Sweep(self)

    def show_state(self, text: str, color: str) -> None:
        """Show the state of the vault in the head."""
        self._state.setText(text)
        self._state.setStyleSheet(
            f"color: {color}; border: 1px solid {color}; padding: 3px 9px;"
        )

    def sweep(self) -> None:
        """Let a line of light run over a new screen."""
        self._sweep.run()

    def resizeEvent(self, event) -> None:
        """Keep the light over everything."""
        super().resizeEvent(event)
        self._sweep.setGeometry(self.rect())

    def paintEvent(self, event) -> None:
        """Draw the room."""
        painter = QPainter(self)
        area = QRectF(self.rect())
        shade = QLinearGradient(area.topLeft(), area.bottomRight())
        shade.setColorAt(0, QColor("#10131d"))
        shade.setColorAt(0.55, QColor(theme.DEEP))
        shade.setColorAt(1, QColor("#170b16"))
        painter.fillRect(area, shade)
        painter.setPen(QPen(QColor(37, 226, 245, 11), 1))
        for x in range(0, self.width(), 40):
            painter.drawLine(x, 0, x, self.height())
        for y in range(0, self.height(), 40):
            painter.drawLine(0, y, self.width(), y)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        line = self._head.geometry().bottom() + 3.0
        painter.setPen(QPen(QColor(theme.YELLOW), 2))
        painter.drawPolyline([
            QPointF(20, line), QPointF(190, line), QPointF(198, line + 6),
            QPointF(area.right() - 20, line + 6),
        ])
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(theme.YELLOW))
        for number in range(5):
            x = area.right() - 24 - number * 11
            painter.drawPolygon([
                QPointF(x - 7, line + 1), QPointF(x - 1, line + 1),
                QPointF(x + 2, line - 4), QPointF(x - 4, line - 4),
            ])
        painter.end()


class _Sweep(QWidget):
    """A line of light that runs down once."""

    def __init__(self, parent: QWidget) -> None:
        """Create it over ``parent`` without disturbing the mouse."""
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.hide()
        self._motion = QVariantAnimation(self)
        self._motion.setDuration(260)
        self._motion.setStartValue(0.0)
        self._motion.setEndValue(1.0)
        self._motion.valueChanged.connect(lambda _value: self.update())
        self._motion.finished.connect(self.hide)

    def run(self) -> None:
        """Start from the top."""
        if theme.animated() and self.parentWidget().isVisible():
            self.raise_()
            self.show()
            self._motion.stop()
            self._motion.start()

    def paintEvent(self, event) -> None:
        """Draw the light at its place."""
        painter = QPainter(self)
        y = self._motion.currentValue() * (self.height() + 90)
        light = QLinearGradient(0, y - 90, 0, y)
        light.setColorAt(0, QColor(37, 226, 245, 0))
        light.setColorAt(1, QColor(37, 226, 245, 60))
        painter.fillRect(QRectF(0, y - 90, self.width(), 90), light)
        painter.fillRect(
            QRectF(0, y, self.width(), 2), QColor(theme.CYAN)
        )
        painter.end()


class Emblem(QWidget):
    """The big sign of the program on the first screens."""

    def __init__(self, icon: QIcon) -> None:
        """Create it with the picture of the program."""
        super().__init__()
        self._icon = icon
        self.setFixedHeight(118)

    def paintEvent(self, event) -> None:
        """Draw the picture between brackets."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        middle = QRectF(self.rect()).center()
        self._icon.paint(
            painter,
            QRectF(middle.x() - 44, middle.y() - 44, 88, 88).toRect(),
        )
        painter.setPen(QPen(QColor(theme.CYAN), 2))
        for side in (-1, 1):
            x = middle.x() + side * 66
            painter.drawPolyline([
                QPointF(x - side * 12, middle.y() - 50),
                QPointF(x, middle.y() - 38), QPointF(x, middle.y() + 38),
                QPointF(x - side * 12, middle.y() + 50),
            ])
            painter.drawLine(
                QPointF(x + side * 8, middle.y()),
                QPointF(x + side * 70, middle.y()),
            )
        painter.end()
