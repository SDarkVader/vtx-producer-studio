"""Dark teal/amber studio theme, QSS stylesheet, and pure-raster QImage helpers."""

from __future__ import annotations

import numpy as np
from PySide6.QtGui import QImage

COLORS: dict[str, str] = {
    "bg": "#081419",
    "panel": "#0d2028",
    "card": "#112832",
    "elevated": "#17343f",
    "border": "#214654",
    "text": "#e6f2f4",
    "muted": "#86aab4",
    "amber": "#f0a830",
    "cyan": "#38d9c0",
    "danger": "#f05a5a",
    "ok": "#4ad97b",
    "video": "#4fa8e8",
    "audio": "#38d9c0",
    "radio": "#f0a830",
}


def toast_color_for_level(level: str | None) -> str:
    """Normalize toast severity levels across all workspaces into canonical studio colors."""
    lvl = str(level or "info").strip().lower()
    if lvl in ("error", "danger", "critical", "fail", "failed"):
        return COLORS["danger"]
    if lvl in ("warn", "warning", "amber", "caution"):
        return COLORS["amber"]
    if lvl in ("ok", "success", "done"):
        return COLORS["ok"]
    return COLORS["cyan"]


def numpy_rgb_to_qimage(arr: np.ndarray | None) -> QImage:
    """Safely convert a NumPy uint8 `(H, W, 3)` RGB array into a deep-copied QImage."""
    if arr is None:
        return QImage()
    a = np.asarray(arr)
    if a.size == 0:
        return QImage()
    if a.dtype != np.uint8:
        if np.issubdtype(a.dtype, np.floating):
            max_v = float(np.max(a)) if a.size else 1.0
            if max_v <= 1.5:
                a = np.clip(a * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
            else:
                a = np.clip(a, 0.0, 255.0).astype(np.uint8)
        else:
            a = np.clip(a, 0, 255).astype(np.uint8)

    if a.ndim == 2:
        a = np.stack((a, a, a), axis=-1)
    elif a.ndim == 3 and a.shape[2] == 1:
        a = np.repeat(a, 3, axis=2)
    elif a.ndim == 3 and a.shape[2] == 4:
        rgba = np.ascontiguousarray(a, dtype=np.uint8)
        h, w, _ = rgba.shape
        qimg = QImage(rgba.data, w, h, w * 4, QImage.Format.Format_RGBA8888)
        return qimg.copy()
    elif a.ndim != 3 or a.shape[2] < 3:
        return QImage()
    elif a.shape[2] > 3:
        a = a[:, :, :3]

    rgb = np.ascontiguousarray(a, dtype=np.uint8)
    h, w, _ = rgb.shape
    qimg = QImage(rgb.data, w, h, w * 3, QImage.Format.Format_RGB888)
    return qimg.copy()


def build_stylesheet() -> str:
    """Return clean dark teal/amber cockpit QSS for VTX Producer Studio."""
    c = COLORS
    return f"""
    * {{
        font-family: "Segoe UI", "Inter", "Arial", sans-serif;
        font-size: 12px;
        color: {c["text"]};
        outline: none;
    }}

    QMainWindow, QWidget {{
        background-color: {c["bg"]};
        color: {c["text"]};
    }}

    QDialog {{
        background-color: {c["panel"]};
    }}

    /* Header & Panels */
    QFrame#StudioHeader {{
        background-color: {c["panel"]};
        border-bottom: 1px solid {c["border"]};
    }}

    QFrame#SectionCard {{
        background-color: {c["card"]};
        border: 1px solid {c["border"]};
        border-radius: 8px;
    }}

    QFrame#SectionCardHeader {{
        background-color: {c["elevated"]};
        border-top-left-radius: 7px;
        border-top-right-radius: 7px;
        border-bottom: 1px solid {c["border"]};
    }}

    QFrame#PanelBox {{
        background-color: {c["panel"]};
        border: 1px solid {c["border"]};
        border-radius: 8px;
    }}

    QLabel {{
        background: transparent;
        color: {c["text"]};
    }}

    QLabel[muted="true"] {{
        color: {c["muted"]};
    }}

    QLabel[role="title"] {{
        font-size: 14px;
        font-weight: 700;
        color: {c["text"]};
    }}

    QLabel[role="badge"] {{
        background-color: {c["elevated"]};
        border: 1px solid {c["border"]};
        border-radius: 10px;
        padding: 2px 8px;
        font-size: 11px;
        font-weight: 600;
        color: {c["cyan"]};
    }}

    QLabel[role="mono"] {{
        font-family: "Cascadia Mono", "Consolas", "Courier New", monospace;
        font-weight: 600;
    }}

    /* Buttons */
    QPushButton {{
        background-color: {c["elevated"]};
        color: {c["text"]};
        border: 1px solid {c["border"]};
        border-radius: 6px;
        padding: 5px 11px;
        font-weight: 600;
        min-height: 20px;
    }}

    QPushButton:hover {{
        background-color: #1d4250;
        border-color: {c["cyan"]};
    }}

    QPushButton:pressed {{
        background-color: #102a35;
    }}

    QPushButton:disabled {{
        background-color: {c["panel"]};
        color: #4f6c75;
        border-color: #18323c;
    }}

    QPushButton:checked {{
        background-color: #18494b;
        border-color: {c["cyan"]};
        color: #ffffff;
    }}

    /* Navigation Tabs (Pill buttons in Header) */
    QPushButton[navTab="true"] {{
        background-color: transparent;
        border: 1px solid transparent;
        border-radius: 13px;
        padding: 5px 10px;
        font-size: 12px;
        font-weight: 600;
        color: {c["muted"]};
    }}

    QPushButton[navTab="true"]:hover {{
        background-color: {c["elevated"]};
        color: {c["text"]};
        border-color: {c["border"]};
    }}

    QPushButton[navTab="true"]:checked {{
        background-color: #164049;
        border: 1px solid {c["cyan"]};
        color: #ffffff;
    }}

    /* Filter Pills */
    QPushButton[pill="true"] {{
        background-color: {c["panel"]};
        border: 1px solid {c["border"]};
        border-radius: 11px;
        padding: 3px 9px;
        font-size: 11px;
        color: {c["muted"]};
        min-height: 16px;
    }}

    QPushButton[pill="true"]:hover {{
        color: {c["text"]};
        border-color: {c["cyan"]};
    }}

    QPushButton[pill="true"]:checked {{
        background-color: #18474c;
        border-color: {c["cyan"]};
        color: {c["text"]};
    }}

    /* Accent / Amber / Danger Buttons */
    QPushButton[accent="cyan"] {{
        background-color: #14494a;
        border-color: {c["cyan"]};
        color: #e9fffc;
    }}

    QPushButton[accent="cyan"]:hover {{
        background-color: #1a6162;
    }}

    QPushButton[accent="amber"] {{
        background-color: #4a3412;
        border-color: {c["amber"]};
        color: #fff3d6;
    }}

    QPushButton[accent="amber"]:hover {{
        background-color: #634618;
    }}

    QPushButton[accent="amber"]:checked {{
        background-color: {c["amber"]};
        color: #0b1418;
        border-color: #ffc55a;
    }}

    QPushButton[danger="true"] {{
        background-color: #4f1a1f;
        border-color: {c["danger"]};
        color: #ffe8e8;
        font-weight: 700;
    }}

    QPushButton[danger="true"]:hover {{
        background-color: #702229;
        border-color: #ff7777;
    }}

    QPushButton[danger="true"]:checked {{
        background-color: {c["danger"]};
        border-color: #ff8e8e;
        color: #ffffff;
    }}

    /* Inputs */
    QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
        background-color: {c["bg"]};
        color: {c["text"]};
        border: 1px solid {c["border"]};
        border-radius: 6px;
        padding: 4px 8px;
        selection-background-color: {c["cyan"]};
        selection-color: #071418;
    }}

    QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus,
    QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{
        border-color: {c["cyan"]};
    }}

    QComboBox::drop-down {{
        border: none;
        width: 22px;
    }}

    QComboBox::down-arrow {{
        width: 0px;
        height: 0px;
        border-left: 4px solid transparent;
        border-right: 4px solid transparent;
        border-top: 5px solid {c["muted"]};
    }}

    QComboBox QAbstractItemView {{
        background-color: {c["panel"]};
        border: 1px solid {c["border"]};
        selection-background-color: #19454e;
        selection-color: {c["text"]};
        padding: 4px;
    }}

    QSpinBox::up-button, QSpinBox::down-button,
    QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{
        background-color: {c["elevated"]};
        border-left: 1px solid {c["border"]};
        width: 16px;
    }}

    /* Checkboxes */
    QCheckBox {{
        spacing: 7px;
        background: transparent;
    }}

    QCheckBox::indicator {{
        width: 15px;
        height: 15px;
        border-radius: 4px;
        border: 1px solid {c["border"]};
        background-color: {c["bg"]};
    }}

    QCheckBox::indicator:checked {{
        background-color: {c["cyan"]};
        border-color: {c["cyan"]};
    }}

    /* Tabs */
    QTabWidget::pane {{
        border: 1px solid {c["border"]};
        border-radius: 8px;
        background-color: {c["panel"]};
        top: -1px;
    }}

    QTabBar::tab {{
        background-color: {c["bg"]};
        color: {c["muted"]};
        border: 1px solid {c["border"]};
        border-bottom: none;
        border-top-left-radius: 7px;
        border-top-right-radius: 7px;
        padding: 6px 14px;
        margin-right: 3px;
        font-weight: 600;
    }}

    QTabBar::tab:selected {{
        background-color: {c["card"]};
        color: {c["text"]};
        border-color: {c["cyan"]};
    }}

    QTabBar::tab:hover:!selected {{
        color: {c["text"]};
        background-color: {c["elevated"]};
    }}

    /* Lists & Trees */
    QListWidget, QTreeWidget, QTableWidget {{
        background-color: {c["bg"]};
        border: 1px solid {c["border"]};
        border-radius: 6px;
        alternate-background-color: #0b1b22;
        padding: 3px;
    }}

    QListWidget::item {{
        padding: 5px 7px;
        border-radius: 5px;
        margin: 1px 0px;
    }}

    QListWidget::item:selected {{
        background-color: #163d48;
        border: 1px solid {c["cyan"]};
        color: #ffffff;
    }}

    QListWidget::item:hover:!selected {{
        background-color: {c["elevated"]};
    }}

    /* Sliders */
    QSlider::groove:horizontal {{
        height: 6px;
        background: {c["bg"]};
        border: 1px solid {c["border"]};
        border-radius: 3px;
    }}

    QSlider::sub-page:horizontal {{
        background: {c["cyan"]};
        border-radius: 3px;
    }}

    QSlider::handle:horizontal {{
        background: {c["text"]};
        border: 2px solid {c["cyan"]};
        width: 14px;
        height: 14px;
        margin: -5px 0px;
        border-radius: 7px;
    }}

    QSlider::handle:horizontal:hover {{
        background: #ffffff;
        border-color: {c["amber"]};
    }}

    /* Splitters */
    QSplitter::handle {{
        background-color: {c["border"]};
    }}

    QSplitter::handle:horizontal {{
        width: 3px;
    }}

    QSplitter::handle:vertical {{
        height: 3px;
    }}

    QSplitter::handle:hover {{
        background-color: {c["cyan"]};
    }}

    /* Progress Bar */
    QProgressBar {{
        background-color: {c["bg"]};
        border: 1px solid {c["border"]};
        border-radius: 6px;
        text-align: center;
        color: {c["text"]};
        font-weight: 600;
        min-height: 18px;
    }}

    QProgressBar::chunk {{
        background-color: {c["cyan"]};
        border-radius: 5px;
    }}

    /* ScrollArea & ScrollBars */
    QScrollArea {{
        border: none;
        background: transparent;
    }}

    QScrollBar:vertical {{
        background: {c["bg"]};
        width: 10px;
        margin: 2px;
        border-radius: 5px;
    }}

    QScrollBar::handle:vertical {{
        background: #234957;
        min-height: 28px;
        border-radius: 5px;
    }}

    QScrollBar::handle:vertical:hover {{
        background: {c["cyan"]};
    }}

    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
        height: 0px;
        background: none;
    }}

    QScrollBar:horizontal {{
        background: {c["bg"]};
        height: 10px;
        margin: 2px;
        border-radius: 5px;
    }}

    QScrollBar::handle:horizontal {{
        background: #234957;
        min-width: 28px;
        border-radius: 5px;
    }}

    QScrollBar::handle:horizontal:hover {{
        background: {c["cyan"]};
    }}

    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
    QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
        width: 0px;
        background: none;
    }}

    /* Status Bar */
    QStatusBar {{
        background-color: {c["panel"]};
        border-top: 1px solid {c["border"]};
        color: {c["muted"]};
    }}

    QToolTip {{
        background-color: {c["elevated"]};
        color: {c["text"]};
        border: 1px solid {c["cyan"]};
        padding: 4px 8px;
        border-radius: 4px;
    }}
    """
