"""Pure raster QPainter custom widgets for VTX Producer Studio (ZERO WebGL/OpenGL)."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QImage,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPen,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from vtx_studio.ui.theme import COLORS, numpy_rgb_to_qimage


def _clamp(val: float, lo: float, hi: float) -> float:
    return lo if val < lo else hi if val > hi else val


# ---------------------------------------------------------------------------
# RotaryDial
# ---------------------------------------------------------------------------
class RotaryDial(QWidget):
    """Tactile studio rotary knob with vertical drag, fine Shift mode, wheel, and double-click reset."""

    valueChanged = Signal(float)
    deltaMoved = Signal(float)

    def __init__(
        self,
        label: str = "",
        min_val: float = 0.0,
        max_val: float = 1.0,
        default_val: float = 0.0,
        unit: str = "",
        decimals: int = 1,
        endless: bool = False,
        accent: str = "#38d9c0",
        size: int = 58,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._label = str(label)
        self._min = float(min_val)
        self._max = float(max_val) if float(max_val) > float(min_val) else float(min_val) + 1.0
        self._default = float(default_val) if endless else _clamp(float(default_val), self._min, self._max)
        self._value = self._default
        self._unit = str(unit)
        self._decimals = max(0, int(decimals))
        self._endless = bool(endless)
        self._accent = QColor(accent or COLORS["cyan"])
        self._dial_size = max(36, int(size))
        self._endless_angle = 0.0

        self._dragging = False
        self._drag_last_y = 0.0
        self._hovered = False

        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.WheelFocus)

        top_pad = 15 if self._label else 4
        bot_pad = 17
        w = max(self._dial_size + 14, 64)
        h = self._dial_size + top_pad + bot_pad
        self.setMinimumSize(w, h)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def sizeHint(self) -> QSize:
        top_pad = 15 if self._label else 4
        bot_pad = 17
        return QSize(max(self._dial_size + 14, 64), self._dial_size + top_pad + bot_pad)

    def value(self) -> float:
        return float(self._value)

    def setValue(self, val: float, block_signal: bool = False) -> None:
        new_val = float(val) if self._endless else _clamp(float(val), self._min, self._max)
        if abs(new_val - self._value) < 1e-9:
            return
        self._value = new_val
        self.update()
        if not block_signal:
            self.valueChanged.emit(self._value)

    def setAccent(self, color: str) -> None:
        self._accent = QColor(color)
        self.update()

    def _norm(self) -> float:
        span = self._max - self._min
        if span <= 1e-12:
            return 0.0
        return _clamp((self._value - self._min) / span, 0.0, 1.0)

    def _format_value(self) -> str:
        if self._decimals == 0:
            s = f"{int(round(self._value))}"
        else:
            s = f"{self._value:.{self._decimals}f}"
        if self._unit:
            return f"{s}{self._unit}"
        return s

    def enterEvent(self, event: Any) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._drag_last_y = event.position().y()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging:
            y = event.position().y()
            dy = self._drag_last_y - y
            self._drag_last_y = y
            fine = 0.1 if (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) else 1.0
            span = self._max - self._min
            delta = (dy / 140.0) * span * fine
            if abs(delta) > 1e-9:
                if self._endless:
                    self._endless_angle = (self._endless_angle + dy * 2.2 * fine) % 360.0
                    self._value += delta
                    self.update()
                    self.deltaMoved.emit(delta)
                    self.valueChanged.emit(self._value)
                else:
                    old = self._value
                    self._value = _clamp(self._value + delta, self._min, self._max)
                    if abs(self._value - old) > 1e-9:
                        self.update()
                        self.deltaMoved.emit(self._value - old)
                        self.valueChanged.emit(self._value)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            old = self._value
            self._value = self._default
            self._endless_angle = 0.0
            self.update()
            if abs(self._value - old) > 1e-9:
                self.deltaMoved.emit(self._value - old)
                self.valueChanged.emit(self._value)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        steps = event.angleDelta().y() / 120.0
        if abs(steps) < 1e-6:
            return
        fine = 0.1 if (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) else 1.0
        span = self._max - self._min
        delta = steps * span * 0.04 * fine
        if self._endless:
            self._endless_angle = (self._endless_angle + steps * 16.0 * fine) % 360.0
            self._value += delta
            self.update()
            self.deltaMoved.emit(delta)
            self.valueChanged.emit(self._value)
        else:
            old = self._value
            self._value = _clamp(self._value + delta, self._min, self._max)
            if abs(self._value - old) > 1e-9:
                self.update()
                self.deltaMoved.emit(self._value - old)
                self.valueChanged.emit(self._value)
        event.accept()

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        w = float(self.width())
        h = float(self.height())
        top_pad = 15.0 if self._label else 4.0
        bot_pad = 17.0
        avail = min(w - 8.0, h - top_pad - bot_pad, float(self._dial_size))
        r = max(14.0, avail * 0.5)
        cx = w * 0.5
        cy = top_pad + (h - top_pad - bot_pad) * 0.5

        # Top label
        if self._label:
            lbl_font = QFont("Segoe UI", 8)
            lbl_font.setWeight(QFont.Weight.DemiBold)
            p.setFont(lbl_font)
            p.setPen(QColor(COLORS["muted"]))
            p.drawText(
                QRectF(0.0, 0.0, w, 14.0),
                Qt.AlignmentFlag.AlignCenter,
                self._label,
            )

        # Arc geometry: 270 deg sweep from 225 deg (bottom-left) clockwise to -45 deg (bottom-right)
        arc_r = r - 3.0
        arc_rect = QRectF(cx - arc_r, cy - arc_r, arc_r * 2.0, arc_r * 2.0)

        track_pen = QPen(QColor(COLORS["border"]), 3.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(track_pen)
        if self._endless:
            p.drawEllipse(arc_rect)
        else:
            p.drawArc(arc_rect, 225 * 16, -270 * 16)

        # Active arc
        accent_pen = QPen(self._accent, 3.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(accent_pen)
        if self._endless:
            # Draw subtle rotating tick arc on endless dial
            start_qt = int((90.0 - self._endless_angle) * 16)
            p.drawArc(arc_rect, start_qt - 25 * 16, 50 * 16)
        else:
            norm = self._norm()
            if self._min < 0.0 < self._max:
                # Bipolar arc from 0 point
                zero_norm = (0.0 - self._min) / (self._max - self._min)
                zero_deg = 225.0 - zero_norm * 270.0
                val_deg = 225.0 - norm * 270.0
                span_deg = val_deg - zero_deg
                if abs(span_deg) > 0.5:
                    p.drawArc(arc_rect, int(round(zero_deg * 16)), int(round(span_deg * 16)))
            else:
                span_deg = -norm * 270.0
                if abs(span_deg) > 0.5:
                    p.drawArc(arc_rect, 225 * 16, int(round(span_deg * 16)))

        # Knob cap
        cap_r = arc_r - 5.0
        cap_rect = QRectF(cx - cap_r, cy - cap_r, cap_r * 2.0, cap_r * 2.0)
        grad = QLinearGradient(cx, cy - cap_r, cx, cy + cap_r)
        grad.setColorAt(0.0, QColor("#1f3f4c" if self._hovered else "#18333f"))
        grad.setColorAt(1.0, QColor("#0a1920"))
        p.setBrush(QBrush(grad))
        p.setPen(QPen(self._accent if self._dragging else QColor("#2b5668"), 1.2))
        p.drawEllipse(cap_rect)

        # Pointer notch
        if self._endless:
            ang_deg = 90.0 - self._endless_angle
        else:
            ang_deg = 225.0 - self._norm() * 270.0
        ang_rad = math.radians(ang_deg)
        p1 = QPointF(cx + math.cos(ang_rad) * (cap_r * 0.28), cy - math.sin(ang_rad) * (cap_r * 0.28))
        p2 = QPointF(cx + math.cos(ang_rad) * (cap_r * 0.86), cy - math.sin(ang_rad) * (cap_r * 0.86))
        p.setPen(QPen(self._accent, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(p1, p2)

        # Bottom numeric readout
        val_font = QFont("Cascadia Mono", 8)
        val_font.setStyleHint(QFont.StyleHint.Monospace)
        p.setFont(val_font)
        p.setPen(QColor(COLORS["text"]))
        p.drawText(
            QRectF(0.0, h - bot_pad, w, bot_pad),
            Qt.AlignmentFlag.AlignCenter,
            self._format_value(),
        )
        p.end()


# ---------------------------------------------------------------------------
# DbFader
# ---------------------------------------------------------------------------
class DbFader(QWidget):
    """Vertical console dB fader with VTX audio taper (0 dB at ~80% travel) and double-click reset."""

    valueChanged = Signal(float)

    def __init__(
        self,
        label: str = "",
        min_db: float = -60.0,
        max_db: float = 12.0,
        default_db: float = 0.0,
        accent: str = "#38d9c0",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._label = str(label)
        self._min_db = float(min_db)
        self._max_db = float(max_db) if float(max_db) > float(min_db) else float(min_db) + 12.0
        self._default_db = _clamp(float(default_db), self._min_db, self._max_db)
        self._value = self._default_db
        self._accent = QColor(accent or COLORS["cyan"])
        self._dragging = False
        self._hovered = False

        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMouseTracking(True)
        self.setMinimumSize(46, 150)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)

    def sizeHint(self) -> QSize:
        return QSize(50, 180)

    def value(self) -> float:
        return float(self._value)

    def setValue(self, val: float, block_signal: bool = False) -> None:
        nv = _clamp(float(val), self._min_db, self._max_db)
        if abs(nv - self._value) < 1e-6:
            return
        self._value = nv
        self.update()
        if not block_signal:
            self.valueChanged.emit(self._value)

    def _db_to_pos(self, db: float) -> float:
        """Map dB to normalized travel `[0.0, 1.0]` with 0 dB at 0.80 when `min_db < 0 < max_db`."""
        d = _clamp(db, self._min_db, self._max_db)
        if self._min_db < 0.0 < self._max_db:
            if d >= 0.0:
                return 0.80 + 0.20 * (d / self._max_db)
            frac = (d - self._min_db) / (0.0 - self._min_db)
            return 0.80 * (max(0.0, frac) ** 1.65)
        return (d - self._min_db) / max(1e-6, self._max_db - self._min_db)

    def _pos_to_db(self, pos: float) -> float:
        p = _clamp(pos, 0.0, 1.0)
        if self._min_db < 0.0 < self._max_db:
            if p >= 0.80:
                return ((p - 0.80) / 0.20) * self._max_db
            frac = (p / 0.80) ** (1.0 / 1.65)
            return self._min_db + frac * (0.0 - self._min_db)
        return self._min_db + p * (self._max_db - self._min_db)

    def _track_bounds(self) -> tuple[float, float]:
        top = 18.0 if self._label else 10.0
        bot = float(self.height()) - 22.0
        return top, max(top + 20.0, bot)

    def _y_to_db(self, y: float) -> float:
        top, bot = self._track_bounds()
        pos = 1.0 - (y - top) / max(1.0, bot - top)
        return self._pos_to_db(pos)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self.setValue(self._y_to_db(event.position().y()))
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging:
            target = self._y_to_db(event.position().y())
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                target = self._value + (target - self._value) * 0.2
            self.setValue(target)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.setValue(self._default_db)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        steps = event.angleDelta().y() / 120.0
        if abs(steps) < 1e-6:
            return
        step_db = 0.25 if (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) else 1.5
        self.setValue(self._value + steps * step_db)
        event.accept()

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        top, bot = self._track_bounds()
        cx = w * 0.56

        if self._label:
            p.setFont(QFont("Segoe UI", 8, QFont.Weight.DemiBold))
            p.setPen(QColor(COLORS["muted"]))
            p.drawText(QRectF(0.0, 0.0, w, 14.0), Qt.AlignmentFlag.AlignCenter, self._label)

        # Calibrated tick marks on left
        tick_font = QFont("Cascadia Mono", 6)
        p.setFont(tick_font)
        for mark in (12, 6, 0, -6, -12, -24, -48):
            if self._min_db <= mark <= self._max_db:
                pos = self._db_to_pos(float(mark))
                yy = bot - pos * (bot - top)
                is_zero = mark == 0
                p.setPen(QPen(QColor(COLORS["amber"] if is_zero else COLORS["border"]), 1.4 if is_zero else 1.0))
                p.drawLine(QPointF(cx - 12.0, yy), QPointF(cx - 6.0, yy))
                p.drawLine(QPointF(cx + 6.0, yy), QPointF(cx + 11.0, yy))
                if mark in (12, 0, -12, -24):
                    p.setPen(QColor(COLORS["amber"] if is_zero else COLORS["muted"]))
                    txt = "0" if is_zero else f"{mark:+d}" if mark > 0 else f"{mark}"
                    p.drawText(QRectF(0.0, yy - 6.0, cx - 13.0, 12.0), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, txt)

        # Recessed slot
        slot_rect = QRectF(cx - 3.0, top, 6.0, bot - top)
        p.setBrush(QColor("#050d11"))
        p.setPen(QPen(QColor(COLORS["border"]), 1.0))
        p.drawRoundedRect(slot_rect, 3.0, 3.0)

        # Active fill
        val_pos = self._db_to_pos(self._value)
        cap_y = bot - val_pos * (bot - top)
        if bot - cap_y > 1.0:
            fill_rect = QRectF(cx - 2.0, cap_y, 4.0, bot - cap_y)
            p.setBrush(self._accent)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(fill_rect, 2.0, 2.0)

        # Machined fader cap
        cap_w = 24.0
        cap_h = 13.0
        cap_rect = QRectF(cx - cap_w * 0.5, cap_y - cap_h * 0.5, cap_w, cap_h)
        grad = QLinearGradient(cap_rect.topLeft(), cap_rect.bottomLeft())
        grad.setColorAt(0.0, QColor("#2a5566"))
        grad.setColorAt(0.5, QColor("#183440"))
        grad.setColorAt(1.0, QColor("#0d2028"))
        p.setBrush(QBrush(grad))
        p.setPen(QPen(self._accent if self._dragging else QColor("#45798c"), 1.2))
        p.drawRoundedRect(cap_rect, 3.0, 3.0)

        # Center line on cap
        p.setPen(QPen(self._accent, 1.8))
        p.drawLine(QPointF(cap_rect.left() + 3.0, cap_y), QPointF(cap_rect.right() - 3.0, cap_y))

        # Numeric dB readout
        p.setFont(QFont("Cascadia Mono", 8))
        p.setPen(QColor(COLORS["text"]))
        txt = "-∞" if self._value <= self._min_db + 0.15 else f"{self._value:+.1f}"
        p.drawText(QRectF(0.0, h - 18.0, w, 16.0), Qt.AlignmentFlag.AlignCenter, txt)
        p.end()


# ---------------------------------------------------------------------------
# LevelMeterBar
# ---------------------------------------------------------------------------
class LevelMeterBar(QWidget):
    """Broadcast peak/RMS/GR level meter bar (vertical or horizontal, pure QPainter)."""

    def __init__(
        self,
        orientation: str = "vertical",
        show_peak_text: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._orientation = "horizontal" if str(orientation).lower().startswith("h") else "vertical"
        self._show_peak_text = bool(show_peak_text)
        self._rms_db = -120.0
        self._peak_db = -120.0
        self._gr_db = 0.0
        self._clip = False

        if self._orientation == "vertical":
            self.setMinimumSize(18 if not show_peak_text else 30, 80)
            self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        else:
            self.setMinimumSize(90, 18)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def sizeHint(self) -> QSize:
        if self._orientation == "vertical":
            return QSize(20 if not self._show_peak_text else 32, 160)
        return QSize(160, 20)

    def set_level(
        self,
        rms_db: float,
        peak_db: float,
        gr_db: float = 0.0,
        clip: bool = False,
    ) -> None:
        self._rms_db = float(rms_db)
        self._peak_db = float(peak_db)
        self._gr_db = float(gr_db)
        self._clip = bool(clip) or (self._peak_db >= -0.05)
        self.update()

    @staticmethod
    def _db_norm(db: float) -> float:
        return _clamp((db + 60.0) / 60.0, 0.0, 1.0)

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())

        rms_n = self._db_norm(self._rms_db)
        pk_n = self._db_norm(self._peak_db)
        gr_mag = _clamp(abs(self._gr_db) / 24.0, 0.0, 1.0)

        if self._orientation == "vertical":
            text_h = 14.0 if self._show_peak_text else 0.0
            clip_h = 6.0
            bar_top = clip_h + 3.0
            bar_h = max(8.0, h - bar_top - text_h - 2.0)
            bar_rect = QRectF(2.0, bar_top, max(6.0, w - 4.0), bar_h)

            # Clip LED at top
            led_rect = QRectF(2.0, 1.0, max(6.0, w - 4.0), clip_h)
            p.setBrush(QColor(COLORS["danger"] if self._clip else "#1c2d34"))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(led_rect, 2.0, 2.0)

            # Well
            p.setBrush(QColor("#050d11"))
            p.setPen(QPen(QColor(COLORS["border"]), 1.0))
            p.drawRoundedRect(bar_rect, 3.0, 3.0)

            # RMS gradient fill
            if rms_n > 0.005:
                fill_h = bar_h * rms_n
                grad = QLinearGradient(bar_rect.left(), bar_rect.bottom(), bar_rect.left(), bar_rect.top())
                grad.setColorAt(0.0, QColor(COLORS["cyan"]))
                grad.setColorAt(0.72, QColor(COLORS["ok"]))
                grad.setColorAt(0.88, QColor(COLORS["amber"]))
                grad.setColorAt(1.0, QColor(COLORS["danger"]))
                p.setBrush(QBrush(grad))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawRoundedRect(
                    QRectF(bar_rect.left() + 1.0, bar_rect.bottom() - fill_h, bar_rect.width() - 2.0, fill_h),
                    2.0,
                    2.0,
                )

            # Peak line
            if pk_n > 0.01:
                py = bar_rect.bottom() - bar_h * pk_n
                pk_col = COLORS["danger"] if self._peak_db > -2.0 else COLORS["amber"] if self._peak_db > -10.0 else "#ffffff"
                p.setPen(QPen(QColor(pk_col), 2.0))
                p.drawLine(QPointF(bar_rect.left() + 1.0, py), QPointF(bar_rect.right() - 1.0, py))

            # Gain reduction drop-down overlay on right edge
            if gr_mag > 0.01:
                gr_h = bar_h * gr_mag
                p.setBrush(QColor(COLORS["amber"]))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawRect(QRectF(bar_rect.right() - 4.0, bar_rect.top() + 1.0, 3.0, gr_h))

            if self._show_peak_text:
                p.setFont(QFont("Cascadia Mono", 7))
                p.setPen(QColor(COLORS["danger"] if self._clip else COLORS["muted"]))
                txt = "-∞" if self._peak_db <= -59.5 else f"{self._peak_db:.0f}"
                p.drawText(QRectF(0.0, h - text_h, w, text_h), Qt.AlignmentFlag.AlignCenter, txt)
        else:
            text_w = 38.0 if self._show_peak_text else 0.0
            clip_w = 8.0
            bar_w = max(12.0, w - text_w - clip_w - 8.0)
            bar_rect = QRectF(2.0, 3.0, bar_w, max(6.0, h - 6.0))

            p.setBrush(QColor("#050d11"))
            p.setPen(QPen(QColor(COLORS["border"]), 1.0))
            p.drawRoundedRect(bar_rect, 3.0, 3.0)

            if rms_n > 0.005:
                fill_w = bar_w * rms_n
                grad = QLinearGradient(bar_rect.left(), bar_rect.top(), bar_rect.right(), bar_rect.top())
                grad.setColorAt(0.0, QColor(COLORS["cyan"]))
                grad.setColorAt(0.72, QColor(COLORS["ok"]))
                grad.setColorAt(0.88, QColor(COLORS["amber"]))
                grad.setColorAt(1.0, QColor(COLORS["danger"]))
                p.setBrush(QBrush(grad))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawRoundedRect(
                    QRectF(bar_rect.left() + 1.0, bar_rect.top() + 1.0, fill_w, bar_rect.height() - 2.0),
                    2.0,
                    2.0,
                )

            if pk_n > 0.01:
                px = bar_rect.left() + bar_w * pk_n
                p.setPen(QPen(QColor("#ffffff"), 2.0))
                p.drawLine(QPointF(px, bar_rect.top() + 1.0), QPointF(px, bar_rect.bottom() - 1.0))

            # Clip LED on right of bar
            led_rect = QRectF(bar_rect.right() + 3.0, 3.0, clip_w, bar_rect.height())
            p.setBrush(QColor(COLORS["danger"] if self._clip else "#1c2d34"))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(led_rect, 2.0, 2.0)

            if self._show_peak_text:
                p.setFont(QFont("Cascadia Mono", 8))
                p.setPen(QColor(COLORS["danger"] if self._clip else COLORS["muted"]))
                txt = "-∞" if self._peak_db <= -59.5 else f"{self._peak_db:.1f}"
                p.drawText(
                    QRectF(led_rect.right() + 2.0, 0.0, text_w, h),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    txt,
                )

        p.end()


# ---------------------------------------------------------------------------
# MiniSpectrumWidget
# ---------------------------------------------------------------------------
class MiniSpectrumWidget(QWidget):
    """Compact 14-band live header spectrum analyzer + latched clip LED."""

    clipClicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._bands: list[float] = [0.0] * 14
        self._peaks: list[float] = [0.0] * 14
        self._clip = False
        self.setFixedSize(132, 30)
        self.setToolTip("Live 14-band Master Spectrum + Clip LED (click to clear clip)")

    def set_snapshot(self, snap: dict[str, Any] | None) -> None:
        if not isinstance(snap, dict):
            return
        raw = snap.get("bands_14")
        if isinstance(raw, (list, tuple)) and len(raw) >= 14:
            for i in range(14):
                v = _clamp(float(raw[i]), 0.0, 1.0)
                self._bands[i] = v
                self._peaks[i] = max(v, self._peaks[i] - 0.035)
        self._clip = bool(snap.get("clip", False))
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clipClicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())

        # Capsule background
        p.setBrush(QColor("#061015"))
        p.setPen(QPen(QColor(COLORS["border"]), 1.0))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), 6.0, 6.0)

        # 14 bars
        led_area = 16.0
        inner_x = 5.0
        inner_w = w - led_area - 8.0
        inner_h = h - 8.0
        gap = 2.0
        bar_w = max(2.0, (inner_w - gap * 13.0) / 14.0)

        grad = QLinearGradient(0.0, h - 4.0, 0.0, 4.0)
        grad.setColorAt(0.0, QColor(COLORS["cyan"]))
        grad.setColorAt(0.75, QColor(COLORS["amber"]))
        grad.setColorAt(1.0, QColor(COLORS["danger"]))

        p.setPen(Qt.PenStyle.NoPen)
        for i in range(14):
            bx = inner_x + i * (bar_w + gap)
            bh = max(1.5, self._bands[i] * inner_h)
            p.setBrush(QBrush(grad))
            p.drawRoundedRect(QRectF(bx, h - 4.0 - bh, bar_w, bh), 1.0, 1.0)
            pk = self._peaks[i]
            if pk > 0.04:
                py = h - 4.0 - pk * inner_h
                p.setBrush(QColor("#e6f2f4"))
                p.drawRect(QRectF(bx, py - 1.0, bar_w, 1.5))

        # Clip LED on right
        led_r = 4.5
        led_cx = w - 9.0
        led_cy = h * 0.5
        p.setBrush(QColor(COLORS["danger"] if self._clip else "#1c333c"))
        p.setPen(QPen(QColor("#ff9090" if self._clip else COLORS["border"]), 1.0))
        p.drawEllipse(QPointF(led_cx, led_cy), led_r, led_r)
        p.end()


# ---------------------------------------------------------------------------
# TwoTapResetButton
# ---------------------------------------------------------------------------
class TwoTapResetButton(QPushButton):
    """Safety reset button: first click arms for 2.5 s, second click emits `confirmed`."""

    confirmed = Signal()

    def __init__(
        self,
        label: str = "Reset",
        confirm_label: str = "Confirm?",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(label, parent)
        self._label = str(label)
        self._confirm_label = str(confirm_label)
        self._armed = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(2500)
        self._timer.timeout.connect(self._disarm)
        self.clicked.connect(self._on_click)

    def _disarm(self) -> None:
        self._armed = False
        self._timer.stop()
        self.setText(self._label)
        self.setProperty("danger", False)
        self.setProperty("accent", "")
        self.style().unpolish(self)
        self.style().polish(self)

    def _on_click(self) -> None:
        if not self._armed:
            self._armed = True
            self.setText(self._confirm_label)
            self.setProperty("danger", True)
            self.style().unpolish(self)
            self.style().polish(self)
            self._timer.start()
        else:
            self._disarm()
            self.confirmed.emit()


# ---------------------------------------------------------------------------
# WaveformCanvas
# ---------------------------------------------------------------------------
class WaveformCanvas(QWidget):
    """Interactive pure-raster waveform display with seek, trim handles, and loop bounds."""

    seekRequested = Signal(float)
    trimChanged = Signal(float, float)
    loopChanged = Signal(float, float)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._peaks: list[float] = []
        self._duration_s = 0.0
        self._playhead_s = 0.0
        self._trim_in_s = 0.0
        self._trim_out_s = 0.0
        self._loop_in_s = 0.0
        self._loop_out_s = 0.0
        self._drag_mode: str = ""  # 'seek' | 'trim_in' | 'trim_out' | 'loop_in' | 'loop_out'

        self.setMinimumHeight(96)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setMouseTracking(True)

    def set_peaks(self, peaks: list[float], duration_s: float) -> None:
        self._peaks = [float(_clamp(v, 0.0, 1.0)) for v in (peaks or [])]
        self._duration_s = max(0.0, float(duration_s))
        if self._trim_out_s <= 0.0 or self._trim_out_s > self._duration_s:
            self._trim_out_s = self._duration_s
        if self._loop_out_s <= 0.0 or self._loop_out_s > self._duration_s:
            self._loop_out_s = self._duration_s
        self.update()

    def set_playhead(self, time_s: float) -> None:
        self._playhead_s = _clamp(float(time_s), 0.0, max(0.0, self._duration_s))
        self.update()

    def set_trim(self, in_s: float, out_s: float) -> None:
        dur = max(0.01, self._duration_s)
        ti = _clamp(float(in_s), 0.0, dur)
        to = _clamp(float(out_s), ti, dur)
        self._trim_in_s = ti
        self._trim_out_s = to
        self.update()

    def set_loop(self, in_s: float, out_s: float) -> None:
        dur = max(0.01, self._duration_s)
        li = _clamp(float(in_s), 0.0, dur)
        lo = _clamp(float(out_s), li, dur)
        self._loop_in_s = li
        self._loop_out_s = lo
        self.update()

    def _t_to_x(self, t: float) -> float:
        pad = 8.0
        inner = max(1.0, float(self.width()) - 2.0 * pad)
        if self._duration_s <= 1e-6:
            return pad
        return pad + _clamp(t / self._duration_s, 0.0, 1.0) * inner

    def _x_to_t(self, x: float) -> float:
        pad = 8.0
        inner = max(1.0, float(self.width()) - 2.0 * pad)
        return _clamp((x - pad) / inner, 0.0, 1.0) * self._duration_s

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton or self._duration_s <= 1e-6:
            return
        x = event.position().x()
        y = event.position().y()
        h = float(self.height())
        li_x = self._t_to_x(self._loop_in_s)
        lo_x = self._t_to_x(self._loop_out_s)
        ti_x = self._t_to_x(self._trim_in_s)
        to_x = self._t_to_x(self._trim_out_s)

        if y <= 22.0 and abs(x - li_x) <= 9.0:
            self._drag_mode = "loop_in"
        elif y <= 22.0 and abs(x - lo_x) <= 9.0:
            self._drag_mode = "loop_out"
        elif y >= h - 22.0 and abs(x - ti_x) <= 9.0:
            self._drag_mode = "trim_in"
        elif y >= h - 22.0 and abs(x - to_x) <= 9.0:
            self._drag_mode = "trim_out"
        else:
            self._drag_mode = "seek"
            t = self._x_to_t(x)
            self._playhead_s = t
            self.update()
            self.seekRequested.emit(t)
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if not self._drag_mode or self._duration_s <= 1e-6:
            return
        t = self._x_to_t(event.position().x())
        min_gap = min(0.05, self._duration_s * 0.05)
        if self._drag_mode == "seek":
            self._playhead_s = t
            self.update()
            self.seekRequested.emit(t)
        elif self._drag_mode == "trim_in":
            self._trim_in_s = _clamp(t, 0.0, max(0.0, self._trim_out_s - min_gap))
            self.update()
            self.trimChanged.emit(self._trim_in_s, self._trim_out_s)
        elif self._drag_mode == "trim_out":
            self._trim_out_s = _clamp(t, min(self._duration_s, self._trim_in_s + min_gap), self._duration_s)
            self.update()
            self.trimChanged.emit(self._trim_in_s, self._trim_out_s)
        elif self._drag_mode == "loop_in":
            self._loop_in_s = _clamp(t, 0.0, max(0.0, self._loop_out_s - min_gap))
            self.update()
            self.loopChanged.emit(self._loop_in_s, self._loop_out_s)
        elif self._drag_mode == "loop_out":
            self._loop_out_s = _clamp(t, min(self._duration_s, self._loop_in_s + min_gap), self._duration_s)
            self.update()
            self.loopChanged.emit(self._loop_in_s, self._loop_out_s)
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_mode = ""
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())

        # Background well
        p.setBrush(QColor("#061116"))
        p.setPen(QPen(QColor(COLORS["border"]), 1.0))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), 6.0, 6.0)

        pad = 8.0
        mid_y = h * 0.5

        # Centerline
        p.setPen(QPen(QColor("#16303b"), 1.0))
        p.drawLine(QPointF(pad, mid_y), QPointF(w - pad, mid_y))

        if self._duration_s <= 1e-6 or not self._peaks:
            p.setPen(QColor(COLORS["muted"]))
            p.setFont(QFont("Segoe UI", 9))
            p.drawText(QRectF(0.0, 0.0, w, h), Qt.AlignmentFlag.AlignCenter, "No Audio Waveform Loaded")
            p.end()
            return

        # Loop region highlight
        li_x = self._t_to_x(self._loop_in_s)
        lo_x = self._t_to_x(self._loop_out_s)
        if lo_x > li_x + 1.0:
            loop_col = QColor(COLORS["amber"])
            loop_col.setAlpha(34)
            p.setBrush(loop_col)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRect(QRectF(li_x, 4.0, lo_x - li_x, h - 8.0))
            p.setPen(QPen(QColor(COLORS["amber"]), 2.0))
            p.drawLine(QPointF(li_x, 4.0), QPointF(lo_x, 4.0))

        # Waveform peak bars
        n = len(self._peaks)
        inner_w = max(1.0, w - 2.0 * pad)
        max_amp = (h - 28.0) * 0.5
        step = inner_w / max(1, n)
        bar_w = max(1.2, step * 0.72)
        p.setPen(Qt.PenStyle.NoPen)
        for i, pk in enumerate(self._peaks):
            bx = pad + i * step
            bh = max(1.5, pk * max_amp)
            in_loop = li_x <= bx <= lo_x
            p.setBrush(QColor(COLORS["cyan"] if in_loop else "#2c6b77"))
            p.drawRect(QRectF(bx, mid_y - bh, bar_w, bh * 2.0))

        # Outside trim shade
        ti_x = self._t_to_x(self._trim_in_s)
        to_x = self._t_to_x(self._trim_out_s)
        shade = QColor(4, 10, 14, 155)
        p.setBrush(shade)
        if ti_x > pad:
            p.drawRect(QRectF(pad, 2.0, ti_x - pad, h - 4.0))
        if to_x < w - pad:
            p.drawRect(QRectF(to_x, 2.0, (w - pad) - to_x, h - 4.0))

        # Trim lines & bottom handles
        p.setPen(QPen(QColor(COLORS["cyan"]), 1.5))
        p.drawLine(QPointF(ti_x, 2.0), QPointF(ti_x, h - 2.0))
        p.drawLine(QPointF(to_x, 2.0), QPointF(to_x, h - 2.0))
        p.setBrush(QColor(COLORS["cyan"]))
        p.drawRoundedRect(QRectF(ti_x - 5.0, h - 14.0, 10.0, 11.0), 2.0, 2.0)
        p.drawRoundedRect(QRectF(to_x - 5.0, h - 14.0, 10.0, 11.0), 2.0, 2.0)

        # Loop top handles
        p.setBrush(QColor(COLORS["amber"]))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(QRectF(li_x - 5.0, 3.0, 10.0, 11.0), 2.0, 2.0)
        p.drawRoundedRect(QRectF(lo_x - 5.0, 3.0, 10.0, 11.0), 2.0, 2.0)

        # Playhead
        ph_x = self._t_to_x(self._playhead_s)
        p.setPen(QPen(QColor("#ffffff"), 2.0))
        p.drawLine(QPointF(ph_x, 2.0), QPointF(ph_x, h - 2.0))
        p.setBrush(QColor(COLORS["amber"]))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(ph_x, mid_y), 4.0, 4.0)
        p.end()


# ---------------------------------------------------------------------------
# SectionCard
# ---------------------------------------------------------------------------
class SectionCard(QFrame):
    """Clean dark studio card with accented header, optional header widget, and optional collapse toggle."""

    def __init__(
        self,
        title: str,
        accent: str = "#38d9c0",
        collapsible: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SectionCard")
        self._accent = accent or COLORS["cyan"]
        self._collapsible = bool(collapsible)
        self._collapsed = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._header = QFrame(self)
        self._header.setObjectName("SectionCardHeader")
        self._header_layout = QHBoxLayout(self._header)
        self._header_layout.setContentsMargins(10, 6, 10, 6)
        self._header_layout.setSpacing(8)

        # Accent pill bar
        bar = QFrame(self._header)
        bar.setFixedSize(4, 14)
        bar.setStyleSheet(f"background-color: {self._accent}; border-radius: 2px; border: none;")
        self._header_layout.addWidget(bar)

        self._title_lbl = QLabel(title, self._header)
        self._title_lbl.setStyleSheet("font-weight: 700; font-size: 12px; background: transparent;")
        self._header_layout.addWidget(self._title_lbl)
        self._header_layout.addStretch(1)

        self._header_extra_slot = QHBoxLayout()
        self._header_extra_slot.setContentsMargins(0, 0, 0, 0)
        self._header_extra_slot.setSpacing(6)
        self._header_layout.addLayout(self._header_extra_slot)

        self._toggle_btn: QPushButton | None = None
        if self._collapsible:
            self._toggle_btn = QPushButton("▾", self._header)
            self._toggle_btn.setFixedSize(22, 20)
            self._toggle_btn.setStyleSheet(
                "QPushButton { padding: 0px; min-height: 16px; border-radius: 4px; }"
            )
            self._toggle_btn.clicked.connect(self.toggle_collapsed)
            self._header_layout.addWidget(self._toggle_btn)

        outer.addWidget(self._header)

        self._body = QWidget(self)
        self._body.setStyleSheet("background: transparent;")
        self.body_layout = QVBoxLayout(self._body)
        self.body_layout.setContentsMargins(10, 8, 10, 10)
        self.body_layout.setSpacing(8)
        outer.addWidget(self._body, 1)

    def add_widget(self, w: QWidget, stretch: int = 0) -> None:
        self.body_layout.addWidget(w, stretch)

    def add_layout(self, layout: QLayout, stretch: int = 0) -> None:
        self.body_layout.addLayout(layout, stretch)

    def set_header_widget(self, w: QWidget) -> None:
        while self._header_extra_slot.count():
            item = self._header_extra_slot.takeAt(0)
            if item.widget() is not None:
                item.widget().setParent(None)
        if w is not None:
            self._header_extra_slot.addWidget(w)

    def set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = bool(collapsed)
        self._body.setVisible(not self._collapsed)
        if self._toggle_btn is not None:
            self._toggle_btn.setText("▸" if self._collapsed else "▾")

    def toggle_collapsed(self) -> None:
        self.set_collapsed(not self._collapsed)


# ---------------------------------------------------------------------------
# ImageDisplayWidget
# ---------------------------------------------------------------------------
class ImageDisplayWidget(QWidget):
    """Pure raster QPainter video/scope display with aspect-ratio fitting, safe zones, timecode & badge."""

    def __init__(
        self,
        placeholder: str = "No Signal",
        aspect_ratio: float = 16.0 / 9.0,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._placeholder = str(placeholder)
        self._aspect = max(0.2, float(aspect_ratio))
        self._image: QImage = QImage()
        self._safe_zones = False
        self._timecode = ""
        self._badge = ""
        self.setMinimumSize(120, 72)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def set_frame(self, frame_rgb: np.ndarray | None) -> None:
        if frame_rgb is None:
            self._image = QImage()
        else:
            self._image = numpy_rgb_to_qimage(frame_rgb)
        self.update()

    def set_qimage(self, image: QImage | None) -> None:
        if image is None or image.isNull():
            self._image = QImage()
        else:
            self._image = image
        self.update()

    def set_overlay(
        self,
        safe_zones: bool = False,
        timecode: str = "",
        badge: str = "",
    ) -> None:
        self._safe_zones = bool(safe_zones)
        self._timecode = str(timecode or "")
        self._badge = str(badge or "")
        self.update()

    def _content_rect(self) -> QRectF:
        w = max(1.0, float(self.width()) - 4.0)
        h = max(1.0, float(self.height()) - 4.0)
        if not self._image.isNull() and self._image.height() > 0:
            ar = float(self._image.width()) / float(self._image.height())
        else:
            ar = self._aspect
        if w / h > ar:
            rh = h
            rw = rh * ar
        else:
            rw = w
            rh = rw / ar
        x = (float(self.width()) - rw) * 0.5
        y = (float(self.height()) - rh) * 0.5
        return QRectF(x, y, rw, rh)

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        w = float(self.width())
        h = float(self.height())

        # Dark studio matte background
        p.setBrush(QColor("#040b0e"))
        p.setPen(QPen(QColor(COLORS["border"]), 1.0))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), 6.0, 6.0)

        target = self._content_rect()

        if not self._image.isNull():
            p.drawImage(target, self._image)
        else:
            # Subtle studio crosshair placeholder
            p.setBrush(QColor("#08151b"))
            p.setPen(QPen(QColor("#17333e"), 1.0))
            p.drawRect(target)
            p.setPen(QPen(QColor("#142c36"), 1.0, Qt.PenStyle.DotLine))
            p.drawLine(QPointF(target.left(), target.center().y()), QPointF(target.right(), target.center().y()))
            p.drawLine(QPointF(target.center().x(), target.top()), QPointF(target.center().x(), target.bottom()))
            p.setFont(QFont("Segoe UI", 10, QFont.Weight.DemiBold))
            p.setPen(QColor(COLORS["muted"]))
            p.drawText(target, Qt.AlignmentFlag.AlignCenter, self._placeholder)

        # Broadcast Safe Zones (Action 90% / Title 80% + Center)
        if self._safe_zones:
            act_w = target.width() * 0.90
            act_h = target.height() * 0.90
            act_rect = QRectF(
                target.center().x() - act_w * 0.5,
                target.center().y() - act_h * 0.5,
                act_w,
                act_h,
            )
            tit_w = target.width() * 0.80
            tit_h = target.height() * 0.80
            tit_rect = QRectF(
                target.center().x() - tit_w * 0.5,
                target.center().y() - tit_h * 0.5,
                tit_w,
                tit_h,
            )
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(56, 217, 192, 160), 1.0, Qt.PenStyle.DashLine))
            p.drawRect(act_rect)
            p.setPen(QPen(QColor(240, 168, 48, 175), 1.0, Qt.PenStyle.DashLine))
            p.drawRect(tit_rect)
            cx, cy = target.center().x(), target.center().y()
            p.setPen(QPen(QColor(230, 242, 244, 150), 1.0))
            p.drawLine(QPointF(cx - 8.0, cy), QPointF(cx + 8.0, cy))
            p.drawLine(QPointF(cx, cy - 8.0), QPointF(cx, cy + 8.0))

        # Top-left badge pill
        if self._badge:
            badge_font = QFont("Cascadia Mono", 8, QFont.Weight.Bold)
            p.setFont(badge_font)
            fm = p.fontMetrics()
            bw = float(fm.horizontalAdvance(self._badge)) + 14.0
            bh = 20.0
            brect = QRectF(target.left() + 8.0, target.top() + 8.0, bw, bh)
            bg = QColor(10, 24, 30, 215)
            upper_badge = self._badge.upper()
            if "REC" in upper_badge:
                border_c = QColor(COLORS["danger"])
            elif "BYPASS" in upper_badge or "COUNT-IN" in upper_badge:
                border_c = QColor(COLORS["amber"])
            else:
                border_c = QColor(COLORS["cyan"])
            p.setBrush(bg)
            p.setPen(QPen(border_c, 1.0))
            p.drawRoundedRect(brect, 4.0, 4.0)
            p.setPen(border_c)
            p.drawText(brect, Qt.AlignmentFlag.AlignCenter, self._badge)

        # Bottom-right timecode pill
        if self._timecode:
            tc_font = QFont("Cascadia Mono", 9, QFont.Weight.Bold)
            p.setFont(tc_font)
            fm = p.fontMetrics()
            tw = float(fm.horizontalAdvance(self._timecode)) + 16.0
            th = 22.0
            trect = QRectF(target.right() - tw - 8.0, target.bottom() - th - 8.0, tw, th)
            p.setBrush(QColor(8, 20, 25, 220))
            p.setPen(QPen(QColor(COLORS["border"]), 1.0))
            p.drawRoundedRect(trect, 4.0, 4.0)
            p.setPen(QColor(COLORS["text"]))
            p.drawText(trect, Qt.AlignmentFlag.AlignCenter, self._timecode)

        p.end()
