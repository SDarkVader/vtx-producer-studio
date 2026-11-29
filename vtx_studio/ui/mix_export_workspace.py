"""Broadcast-Grade Mix Console & Unified A/V Export Workspace for VTX Producer Studio.

Pure native PySide6 raster QPainter UI (ZERO WebGL/OpenGL):
  - Top Broadcast Metering Deck: ITU-R BS.1770 LUFS (M / S / I), Target LUFS presets,
    True Peak (dBTP) + clickable latched CLIP LED, Phase Correlation bar (-1..+1),
    and pure QPainter 4096-pt Log Spectrum (20 Hz-20 kHz) with peak-hold trace.
  - Middle Horizontal Mix Console: Fixed strips (`music`, `veh`, `sfx`, `amb`) plus
    dynamic channel strips for every audio track in `project.tracks`, each with
    DbFader, live LevelMeterBar + GR readout, M/S/Duck pills, Pan/Space/Echo dials,
    and collapsible Tone & Dynamics section.
  - Right Column: Master 4-Band EQ, Glue Comp, M/S Width, Brickwall Limiter,
    TwoTapResetButton, Global Space/Echo Sends & Ducking with Test Duck.
  - Bottom Unified Export Studio: MP4, WebM, Master WAV, Stems ZIP, Seamless Loop WAV,
    Project JSON, Cue Sheet CSV, Pitch Report, and Descript Handoff on a cancellable
    background QThread with live QProgressBar and Open Folder button.
"""

from __future__ import annotations

import copy
import math
import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QThread, Signal
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from vtx_studio.core.models import MasterMixState, ProjectState, StripState
from vtx_studio.ui.theme import COLORS
from vtx_studio.ui.widgets import (
    DbFader,
    LevelMeterBar,
    RotaryDial,
    SectionCard,
    TwoTapResetButton,
)
from vtx_studio.video.exporter import ExportCancelledError

FIXED_STRIP_META: list[tuple[str, str, str, str]] = [
    ("music", "Radio Deck (Live)", "#4fd18b", "LIVE BUS"),
    ("veh", "Vehicle", "#38d9c0", "LIVE BUS"),
    ("sfx", "SFX / Foley", "#d084ff", "LIVE BUS"),
    ("amb", "Ambience", "#5aa9ff", "LIVE BUS"),
]

HP_FREQ_PRESETS: list[int] = [10, 20, 30, 40, 60, 80, 120, 200]


def _c(key: str, default: str) -> str:
    aliases = {
        "bg_panel": "panel",
        "bg_card": "card",
        "text_primary": "text",
        "text_secondary": "muted",
    }
    mapped = aliases.get(key, key)
    return str(COLORS.get(mapped, COLORS.get(key, default)))


def _safe_slug(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "VTX_Studio").strip()).strip("_")
    return cleaned[:48] or "VTX_Studio"


def _fmt_db(val: float, floor: float = -70.0) -> str:
    if not math.isfinite(val) or val <= floor:
        return "-inf"
    return f"{val:+.1f}"


def _style_pill(btn: QPushButton, accent: str = "#38d9c0", pad: str = "4px 8px") -> None:
    btn.setCheckable(True)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setStyleSheet(
        f"""
        QPushButton {{
            background: {_c('bg_card', '#161c26')};
            color: {_c('text_secondary', '#9fb0c3')};
            border: 1px solid {_c('border', '#263244')};
            border-radius: 5px;
            padding: {pad};
            font-size: 11px;
            font-weight: 700;
        }}
        QPushButton:hover {{
            border-color: {accent};
            color: {_c('text_primary', '#eef7f8')};
        }}
        QPushButton:checked {{
            background: {accent};
            color: #0b0f14;
            border-color: {accent};
        }}
        """
    )


def _style_btn(btn: QPushButton, accent: str = "#38d9c0", filled: bool = False, pad: str = "6px 10px") -> None:
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    if filled:
        btn.setStyleSheet(
            f"""
            QPushButton {{
                background: {accent};
                color: #0b0f14;
                border: 1px solid {accent};
                border-radius: 6px;
                padding: {pad};
                font-size: 12px;
                font-weight: 700;
            }}
            QPushButton:hover {{
                background: {_c('text_primary', '#eef7f8')};
                border-color: {_c('text_primary', '#eef7f8')};
            }}
            QPushButton:disabled {{
                background: #1f2836;
                color: #5b6b80;
                border-color: #263244;
            }}
            """
        )
    else:
        btn.setStyleSheet(
            f"""
            QPushButton {{
                background: {_c('bg_card', '#161c26')};
                color: {_c('text_primary', '#eef7f8')};
                border: 1px solid {_c('border', '#263244')};
                border-radius: 6px;
                padding: {pad};
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton:hover {{
                border-color: {accent};
                background: #1c2432;
            }}
            QPushButton:disabled {{
                color: #5b6b80;
                border-color: #1c2432;
            }}
            """
        )


def _open_path_folder(path_str: str) -> None:
    p = Path(path_str)
    folder = p.parent if p.is_file() or p.suffix else p
    if not folder.exists():
        return
    if sys.platform == "win32":
        os.startfile(str(folder))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(folder)])
    else:
        subprocess.Popen(["xdg-open", str(folder)])


class _StoreSignalBridge(QObject):
    event_received = Signal(str, object)


# ======================================================================
# PURE RASTER QPAINTER METERS (SpectrumCanvas & PhaseCorrelationBar)
# ======================================================================
class SpectrumCanvas(QWidget):
    """Pure QPainter 4096-pt Log Spectrum (20 Hz-20 kHz) with Peak-Hold Trace."""

    FREQ_TICKS = (
        (20.0, "20"),
        (50.0, "50"),
        (100.0, "100"),
        (200.0, "200"),
        (500.0, "500"),
        (1000.0, "1k"),
        (2000.0, "2k"),
        (5000.0, "5k"),
        (10000.0, "10k"),
        (20000.0, "20k"),
    )

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._bands: list[float] = [0.0] * 64
        self._peaks: list[float] = [0.0] * 64
        self.setMinimumHeight(112)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_spectrum(self, bands_64: list[float], peaks_64: list[float]) -> None:
        if bands_64:
            self._bands = [max(0.0, min(1.0, float(v))) for v in bands_64]
        if peaks_64:
            self._peaks = [max(0.0, min(1.0, float(v))) for v in peaks_64]
        self.update()

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        if w < 10 or h < 10:
            p.end()
            return

        # Background frame
        bg_rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
        p.setBrush(QColor("#0a0e14"))
        p.setPen(QPen(QColor(_c("border", "#243042")), 1.0))
        p.drawRoundedRect(bg_rect, 6.0, 6.0)

        left_m = 28.0
        right_m = 8.0
        top_m = 10.0
        bot_m = 18.0
        plot_w = max(10.0, w - left_m - right_m)
        plot_h = max(10.0, h - top_m - bot_m)

        # Horizontal dB grid lines (-72..0 dB in 18 dB steps)
        grid_font = QFont("Consolas", 8)
        p.setFont(grid_font)
        for db in (-72, -54, -36, -18, 0):
            norm = (db + 90.0) / 90.0
            y = top_m + (1.0 - norm) * plot_h
            p.setPen(QPen(QColor("#1a2330"), 1.0))
            p.drawLine(QPointF(left_m, y), QPointF(left_m + plot_w, y))
            p.setPen(QColor("#5b6d82"))
            p.drawText(QRectF(2.0, y - 6.0, left_m - 5.0, 12.0), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, str(db))

        # Vertical log-frequency grid lines (20 Hz - 20 kHz)
        log_lo = math.log10(20.0)
        log_hi = math.log10(20000.0)
        for hz, lbl in self.FREQ_TICKS:
            frac = (math.log10(hz) - log_lo) / (log_hi - log_lo)
            x = left_m + frac * plot_w
            p.setPen(QPen(QColor("#1a2330"), 1.0))
            p.drawLine(QPointF(x, top_m), QPointF(x, top_m + plot_h))
            p.setPen(QColor("#6c7f96"))
            p.drawText(QRectF(x - 16.0, top_m + plot_h + 2.0, 32.0, 14.0), Qt.AlignmentFlag.AlignCenter, lbl)

        # Spectrum Bars (64 log bands)
        n = len(self._bands)
        if n > 0:
            bar_step = plot_w / n
            bar_w = max(1.5, bar_step - 1.2)
            grad = QLinearGradient(0.0, top_m + plot_h, 0.0, top_m)
            grad.setColorAt(0.0, QColor("#176d66"))
            grad.setColorAt(0.55, QColor("#38d9c0"))
            grad.setColorAt(0.82, QColor("#f0a830"))
            grad.setColorAt(1.0, QColor("#ff5c72"))

            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(grad)
            for i, val in enumerate(self._bands):
                if val <= 0.002:
                    continue
                bh = val * plot_h
                x = left_m + i * bar_step + 0.5
                y = top_m + plot_h - bh
                p.drawRoundedRect(QRectF(x, y, bar_w, bh), 1.0, 1.0)

            # Peak-hold trace line
            if len(self._peaks) == n:
                path = QPainterPath()
                for i, pv in enumerate(self._peaks):
                    px = left_m + (i + 0.5) * bar_step
                    py = top_m + plot_h - pv * plot_h
                    if i == 0:
                        path.moveTo(px, py)
                    else:
                        path.lineTo(px, py)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(QColor("#f5b84b"), 1.4))
                p.drawPath(path)

        # Title watermark
        p.setPen(QColor("#4e6178"))
        p.drawText(
            QRectF(left_m + 4.0, top_m, 220.0, 14.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
            "4096-pt LOG SPECTRUM  20 Hz - 20 kHz",
        )
        p.end()


class PhaseCorrelationBar(QWidget):
    """Pure QPainter Stereo Phase Correlation bar (-1.0 to +1.0)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._corr: float = 1.0
        self.setFixedHeight(26)
        self.setMinimumWidth(140)

    def set_correlation(self, corr: float) -> None:
        self._corr = max(-1.0, min(1.0, float(corr)))
        self.update()

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        if w < 20 or h < 10:
            p.end()
            return

        bar_y = 2.0
        bar_h = 11.0
        p.setBrush(QColor("#0a0e14"))
        p.setPen(QPen(QColor(_c("border", "#243042")), 1.0))
        p.drawRoundedRect(QRectF(0.5, bar_y, w - 1.0, bar_h), 4.0, 4.0)

        mid_x = w * 0.5
        val_x = ((self._corr + 1.0) * 0.5) * (w - 4.0) + 2.0

        # Colored fill from center to value
        if self._corr >= 0.0:
            col = QColor("#38d9c0") if self._corr >= 0.2 else QColor("#f0a830")
            fill_rect = QRectF(mid_x, bar_y + 2.0, max(2.0, val_x - mid_x), bar_h - 4.0)
        else:
            col = QColor("#ff5c72")
            fill_rect = QRectF(val_x, bar_y + 2.0, max(2.0, mid_x - val_x), bar_h - 4.0)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        p.drawRoundedRect(fill_rect, 2.0, 2.0)

        # Center 0 tick & needle
        p.setPen(QPen(QColor("#7e92a8"), 1.0))
        p.drawLine(QPointF(mid_x, bar_y + 1.0), QPointF(mid_x, bar_y + bar_h - 1.0))
        p.setPen(QPen(QColor("#eef7f8"), 2.0))
        p.drawLine(QPointF(val_x, bar_y), QPointF(val_x, bar_y + bar_h))

        # Labels (-1, 0, +1, live value)
        p.setFont(QFont("Consolas", 8))
        p.setPen(QColor("#7e92a8"))
        p.drawText(QRectF(0.0, bar_y + bar_h + 1.0, 24.0, 12.0), Qt.AlignmentFlag.AlignLeft, "-1")
        p.drawText(QRectF(mid_x - 32.0, bar_y + bar_h + 1.0, 64.0, 12.0), Qt.AlignmentFlag.AlignCenter, f"Φ {self._corr:+.2f}")
        p.drawText(QRectF(w - 24.0, bar_y + bar_h + 1.0, 24.0, 12.0), Qt.AlignmentFlag.AlignRight, "+1")
        p.end()


# ======================================================================
# CHANNEL STRIP CARD
# ======================================================================
class ChannelStripCard(QFrame):
    """Single studio mixer strip with DbFader, LevelMeterBar, M/S/Duck, Sends & Collapsible Tone/Dynamics."""

    stripEdited = Signal(str, dict)

    def __init__(
        self,
        strip_id: str,
        title: str,
        accent: str,
        state: StripState,
        tag_text: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.strip_id = strip_id
        self._accent = accent or "#38d9c0"
        self._tag_text = tag_text
        self._syncing = False

        self.setObjectName("ChannelStripCard")
        self.setFixedWidth(220)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self._apply_card_style()

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        # Strip Header + Routing Badge
        self.lbl_title = QLabel(title)
        self.lbl_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_title.setStyleSheet(
            f"color: {_c('text_primary', '#eef7f8')}; font-weight: 700; font-size: 12px; border: none;"
        )
        self.lbl_title.setToolTip(f"{title} ({strip_id})")
        root.addWidget(self.lbl_title)

        self.lbl_tag = QLabel(tag_text)
        self.lbl_tag.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._apply_tag_style(tag_text)
        self.lbl_tag.setVisible(bool(tag_text))
        root.addWidget(self.lbl_tag)

        # Mute / Solo / Duck pills
        msd_row = QHBoxLayout()
        msd_row.setSpacing(4)
        self.btn_mute = QPushButton("M")
        _style_pill(self.btn_mute, accent="#ff5c72", pad="3px 6px")
        self.btn_mute.setToolTip("Mute strip")
        self.btn_mute.toggled.connect(lambda v: self._emit({"mute": bool(v)}))
        msd_row.addWidget(self.btn_mute)

        self.btn_solo = QPushButton("S")
        _style_pill(self.btn_solo, accent="#f0a830", pad="3px 6px")
        self.btn_solo.setToolTip("Solo strip")
        self.btn_solo.toggled.connect(lambda v: self._emit({"solo": bool(v)}))
        msd_row.addWidget(self.btn_solo)

        self.btn_duck = QPushButton("Duck")
        _style_pill(self.btn_duck, accent="#38d9c0", pad="3px 6px")
        self.btn_duck.setToolTip("Receive sidechain ducking")
        self.btn_duck.toggled.connect(lambda v: self._emit({"duck_receive": bool(v)}))
        msd_row.addWidget(self.btn_duck)
        root.addLayout(msd_row)

        # Pan / Space / Echo dials
        send_row = QHBoxLayout()
        send_row.setSpacing(4)
        self.dial_pan = RotaryDial(
            label="Pan", min_val=-1.0, max_val=1.0, default_val=0.0, decimals=2, accent=self._accent, size=44
        )
        self.dial_pan.valueChanged.connect(lambda v: self._emit({"pan": float(v)}))
        send_row.addWidget(self.dial_pan)

        self.dial_space = RotaryDial(
            label="Space", min_val=0.0, max_val=1.0, default_val=0.0, decimals=2, accent="#5aa9ff", size=44
        )
        self.dial_space.valueChanged.connect(lambda v: self._emit({"send_space": float(v)}))
        send_row.addWidget(self.dial_space)

        self.dial_echo = RotaryDial(
            label="Echo", min_val=0.0, max_val=1.0, default_val=0.0, decimals=2, accent="#d084ff", size=44
        )
        self.dial_echo.valueChanged.connect(lambda v: self._emit({"send_echo": float(v)}))
        send_row.addWidget(self.dial_echo)
        root.addLayout(send_row)

        # Fader + Live LevelMeterBar + GR Readout
        fader_row = QHBoxLayout()
        fader_row.setSpacing(8)
        self.fader = DbFader(
            label="Fader", min_db=-60.0, max_db=12.0, default_db=0.0, accent=self._accent
        )
        self.fader.setMinimumHeight(140)
        self.fader.valueChanged.connect(lambda v: self._emit({"fader_db": float(v)}))
        fader_row.addWidget(self.fader, 1)

        meter_col = QVBoxLayout()
        meter_col.setSpacing(3)
        self.meter = LevelMeterBar(orientation="vertical", show_peak_text=True)
        self.meter.setMinimumWidth(26)
        self.meter.setMinimumHeight(124)
        meter_col.addWidget(self.meter, 1)

        self.lbl_gr = QLabel("GR 0.0")
        self.lbl_gr.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_gr.setStyleSheet(
            "color: #f0a830; font-family: Consolas, monospace; font-size: 10px; border: none;"
        )
        meter_col.addWidget(self.lbl_gr)
        fader_row.addLayout(meter_col)
        root.addLayout(fader_row, 1)

        # Collapsible Tone & Dynamics Toggle
        self.btn_tone_toggle = QPushButton("▸ Tone && Dynamics")
        self.btn_tone_toggle.setCheckable(True)
        self.btn_tone_toggle.setChecked(False)
        self.btn_tone_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_tone_toggle.setStyleSheet(
            f"""
            QPushButton {{
                background: #0d1219;
                color: {_c('text_secondary', '#9fb0c3')};
                border: 1px solid {_c('border', '#243042')};
                border-radius: 5px;
                padding: 4px 6px;
                font-size: 11px;
                font-weight: 600;
                text-align: left;
            }}
            QPushButton:checked {{
                color: {self._accent};
                border-color: {self._accent};
            }}
            """
        )
        self.btn_tone_toggle.toggled.connect(self._on_tone_toggled)
        root.addWidget(self.btn_tone_toggle)

        # Collapsible Tone & Dynamics Panel
        self.tone_panel = QWidget()
        self.tone_panel.setVisible(False)
        tp = QVBoxLayout(self.tone_panel)
        tp.setContentsMargins(0, 4, 0, 0)
        tp.setSpacing(6)

        # Row A: Trim + Cockpit LP + HP Hz
        top_td = QHBoxLayout()
        top_td.setSpacing(4)
        self.dial_trim = RotaryDial(
            label="Trim", min_val=-24.0, max_val=24.0, default_val=0.0, unit="dB", decimals=1, accent="#38d9c0", size=42
        )
        self.dial_trim.valueChanged.connect(lambda v: self._emit({"trim_db": float(v)}))
        top_td.addWidget(self.dial_trim)

        hp_col = QVBoxLayout()
        hp_col.setSpacing(4)
        self.btn_cockpit = QPushButton("Cockpit LP")
        _style_pill(self.btn_cockpit, accent="#f0a830", pad="2px 4px")
        self.btn_cockpit.toggled.connect(lambda v: self._emit({"cockpit_lp": bool(v)}))
        hp_col.addWidget(self.btn_cockpit)

        self.cmb_hp = QComboBox()
        for hz in HP_FREQ_PRESETS:
            self.cmb_hp.addItem(f"HP {hz} Hz", float(hz))
        self.cmb_hp.currentIndexChanged.connect(self._on_hp_changed)
        hp_col.addWidget(self.cmb_hp)
        top_td.addLayout(hp_col, 1)
        tp.addLayout(top_td)

        # Row B: 3-Band EQ (Low, Mid, MidFreq, High)
        eq_grid = QGridLayout()
        eq_grid.setSpacing(4)
        self.dial_eq_low = RotaryDial(
            label="Low", min_val=-15.0, max_val=15.0, default_val=0.0, unit="dB", decimals=1, accent="#4fd18b", size=40
        )
        self.dial_eq_low.valueChanged.connect(lambda v: self._emit({"eq_low_db": float(v)}))
        eq_grid.addWidget(self.dial_eq_low, 0, 0)

        self.dial_eq_mid = RotaryDial(
            label="Mid", min_val=-15.0, max_val=15.0, default_val=0.0, unit="dB", decimals=1, accent="#4fd18b", size=40
        )
        self.dial_eq_mid.valueChanged.connect(lambda v: self._emit({"eq_mid_db": float(v)}))
        eq_grid.addWidget(self.dial_eq_mid, 0, 1)

        self.dial_eq_mid_hz = RotaryDial(
            label="Mid Hz", min_val=200.0, max_val=6000.0, default_val=1000.0, unit="Hz", decimals=0, accent="#5aa9ff", size=40
        )
        self.dial_eq_mid_hz.valueChanged.connect(lambda v: self._emit({"eq_mid_hz": float(v)}))
        eq_grid.addWidget(self.dial_eq_mid_hz, 0, 2)

        self.dial_eq_high = RotaryDial(
            label="High", min_val=-15.0, max_val=15.0, default_val=0.0, unit="dB", decimals=1, accent="#4fd18b", size=40
        )
        self.dial_eq_high.valueChanged.connect(lambda v: self._emit({"eq_high_db": float(v)}))
        eq_grid.addWidget(self.dial_eq_high, 1, 0)

        # Compressor: Thresh, Ratio, Makeup
        self.dial_comp_thresh = RotaryDial(
            label="Thresh", min_val=-48.0, max_val=0.0, default_val=-18.0, unit="dB", decimals=1, accent="#f0a830", size=40
        )
        self.dial_comp_thresh.valueChanged.connect(lambda v: self._emit({"comp_thresh": float(v)}))
        eq_grid.addWidget(self.dial_comp_thresh, 1, 1)

        self.dial_comp_ratio = RotaryDial(
            label="Ratio", min_val=1.0, max_val=12.0, default_val=3.0, unit=":1", decimals=1, accent="#f0a830", size=40
        )
        self.dial_comp_ratio.valueChanged.connect(lambda v: self._emit({"comp_ratio": float(v)}))
        eq_grid.addWidget(self.dial_comp_ratio, 1, 2)

        self.dial_makeup = RotaryDial(
            label="Makeup", min_val=-12.0, max_val=24.0, default_val=0.0, unit="dB", decimals=1, accent="#d084ff", size=40
        )
        self.dial_makeup.valueChanged.connect(lambda v: self._emit({"makeup_db": float(v)}))
        eq_grid.addWidget(self.dial_makeup, 2, 1)

        tp.addLayout(eq_grid)
        root.addWidget(self.tone_panel)

        self.sync_from_state(state)

    def _apply_card_style(self) -> None:
        self.setStyleSheet(
            f"""
            QFrame#ChannelStripCard {{
                background: {_c('bg_card', '#121821')};
                border: 1px solid {_c('border', '#243042')};
                border-top: 3px solid {self._accent};
                border-radius: 8px;
            }}
            """
        )

    def _apply_tag_style(self, tag_text: str) -> None:
        if tag_text == "VIDEO AUDIO":
            fg = COLORS.get("video", "#4fa8e8")
        elif tag_text == "AUDIO TRACK":
            fg = COLORS.get("audio", "#38d9c0")
        else:
            fg = self._accent
        self.lbl_tag.setStyleSheet(
            f"color: {fg}; background: #0a1118; border: 1px solid {fg}; "
            f"border-radius: 4px; padding: 1px 6px; font-size: 9px; font-weight: 700; letter-spacing: 0.6px;"
        )

    def update_header(self, title: str, accent: str, tag_text: str = "") -> None:
        """Update strip label, routing badge & accent color in-place without recreating the card."""
        if self.lbl_title.text() != title:
            self.lbl_title.setText(title)
            self.lbl_title.setToolTip(f"{title} ({self.strip_id})")
        new_accent = accent or "#38d9c0"
        if new_accent != self._accent:
            self._accent = new_accent
            self._apply_card_style()
        if tag_text != self._tag_text:
            self._tag_text = tag_text
            self.lbl_tag.setText(tag_text)
            self.lbl_tag.setVisible(bool(tag_text))
            self._apply_tag_style(tag_text)

    def _emit(self, fields: dict[str, Any]) -> None:
        if not self._syncing:
            self.stripEdited.emit(self.strip_id, fields)

    def _on_tone_toggled(self, checked: bool) -> None:
        self.tone_panel.setVisible(checked)
        self.btn_tone_toggle.setText("▾ Tone && Dynamics" if checked else "▸ Tone && Dynamics")

    def _on_hp_changed(self) -> None:
        hz = self.cmb_hp.currentData()
        if hz is not None:
            self._emit({"hp_hz": float(hz)})

    def sync_from_state(self, st: StripState) -> None:
        self._syncing = True
        try:
            self.btn_mute.setChecked(bool(st.mute))
            self.btn_solo.setChecked(bool(st.solo))
            self.btn_duck.setChecked(bool(st.duck_receive))
            self.dial_pan.setValue(float(st.pan), block_signal=True)
            self.dial_space.setValue(float(st.send_space), block_signal=True)
            self.dial_echo.setValue(float(st.send_echo), block_signal=True)
            self.fader.setValue(float(st.fader_db), block_signal=True)

            self.dial_trim.setValue(float(st.trim_db), block_signal=True)
            self.btn_cockpit.setChecked(bool(st.cockpit_lp))
            # Pick nearest HP preset
            best_i = min(range(len(HP_FREQ_PRESETS)), key=lambda i: abs(HP_FREQ_PRESETS[i] - float(st.hp_hz)))
            self.cmb_hp.setCurrentIndex(best_i)

            self.dial_eq_low.setValue(float(st.eq_low_db), block_signal=True)
            self.dial_eq_mid.setValue(float(st.eq_mid_db), block_signal=True)
            self.dial_eq_mid_hz.setValue(float(st.eq_mid_hz), block_signal=True)
            self.dial_eq_high.setValue(float(st.eq_high_db), block_signal=True)
            self.dial_comp_thresh.setValue(float(st.comp_thresh), block_signal=True)
            self.dial_comp_ratio.setValue(float(st.comp_ratio), block_signal=True)
            self.dial_makeup.setValue(float(st.makeup_db), block_signal=True)
        finally:
            self._syncing = False

    def update_meter(self, m: dict[str, float]) -> None:
        rms_db = float(m.get("rms_db", -120.0))
        peak_db = float(m.get("peak_db", -120.0))
        gr_db = float(m.get("gr_db", 0.0))
        self.meter.set_level(rms_db, peak_db, gr_db=gr_db, clip=(peak_db >= -0.1))
        self.lbl_gr.setText(f"GR {gr_db:.1f}" if abs(gr_db) >= 0.05 else "GR 0.0")


# ======================================================================
# BACKGROUND EXPORT WORKER (QThread)
# ======================================================================
class _ExportWorker(QThread):
    progress = Signal(float)
    finished_ok = Signal(str)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(
        self,
        task_fn: Callable[[Callable[[float], None], threading.Event], Path],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._task_fn = task_fn
        self.cancel_event = threading.Event()

    def request_cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        try:
            out_path = self._task_fn(lambda p: self.progress.emit(float(p)), self.cancel_event)
            if self.cancel_event.is_set():
                self.cancelled.emit()
            else:
                self.finished_ok.emit(str(out_path))
        except ExportCancelledError:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(str(exc))


# ======================================================================
# MAIN WORKSPACE: MixExportWorkspace
# ======================================================================
class MixExportWorkspace(QWidget):
    """Broadcast Metering Deck + Multi-Strip Mix Console + Master Suite + Unified Export Studio."""

    def __init__(self, ctx: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._strip_cards: dict[str, ChannelStripCard] = {}
        self._strip_order_key: tuple[str, ...] = ()
        self._console_divider: QFrame | None = None
        self._dirty_events: set[str] = set()
        self._syncing_master = False
        self._export_worker: _ExportWorker | None = None
        self._last_export_path: str = ""

        self._disposed = False
        self._bridge = _StoreSignalBridge(self)
        self._bridge.event_received.connect(self._on_store_event, Qt.ConnectionType.QueuedConnection)
        self._unsubs: list[Any] = []
        if getattr(self.ctx, "store", None) is not None:
            for ev in ("project_changed", "mix_changed", "project_loaded"):
                self._unsubs.append(
                    self.ctx.store.subscribe(
                        ev,
                        lambda p, _ev=ev: None if self._disposed else self._bridge.event_received.emit(_ev, p),
                    )
                )

        self._build_ui()
        self._rebuild_strips(force=True)
        self._sync_master_ui()

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        if self._dirty_events:
            dirty = set(self._dirty_events)
            self._dirty_events.clear()
            self._rebuild_strips(force=("project_loaded" in dirty))
            self._sync_master_ui()
        self.refresh_tick()

    def cleanup(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        if self._export_worker is not None and self._export_worker.isRunning():
            self._export_worker.request_cancel()
            self._export_worker.wait(1500)
        for unsub in self._unsubs:
            try:
                unsub()
            except Exception:
                pass
        self._unsubs.clear()

    def closeEvent(self, event: Any) -> None:
        self.cleanup()
        super().closeEvent(event)

    def _notify(self, message: str, level: str = "info") -> None:
        store = getattr(self.ctx, "store", None)
        if store is not None and hasattr(store, "notify_toast"):
            lvl = {"warning": "warn", "danger": "error", "success": "ok"}.get(level, level)
            store.notify_toast(message, lvl)

    # ------------------------------------------------------------------
    # Build Layout
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # 1. TOP BROADCAST METERING DECK
        root.addWidget(self._build_metering_deck())

        # 2. MIDDLE SPLIT: Mix Console (left) + Master Suite/Sends/Ducking (right)
        mid_splitter = QSplitter(Qt.Orientation.Horizontal)
        mid_splitter.setHandleWidth(6)
        mid_splitter.addWidget(self._build_console_area())
        mid_splitter.addWidget(self._build_master_column())
        mid_splitter.setSizes([960, 420])
        root.addWidget(mid_splitter, 1)

        # 3. BOTTOM: UNIFIED EXPORT STUDIO
        root.addWidget(self._build_export_studio())

    # ------------------------------------------------------------------
    # 1. Top Broadcast Metering Deck
    # ------------------------------------------------------------------
    def _build_metering_deck(self) -> QWidget:
        card = SectionCard("Broadcast Metering Deck (ITU-R BS.1770 LUFS / True Peak / 4096-pt Log Spectrum)", accent="#38d9c0")
        row = QHBoxLayout()
        row.setSpacing(12)

        # Left Telemetry Cluster
        left_box = QVBoxLayout()
        left_box.setSpacing(6)

        # LUFS Readouts Row
        lufs_row = QHBoxLayout()
        lufs_row.setSpacing(8)

        self.lbl_lufs_m = self._make_meter_tile("MOMENTARY (M)", "-inf", "#38d9c0", lufs_row)
        self.lbl_lufs_s = self._make_meter_tile("SHORT-TERM (S)", "-inf", "#5aa9ff", lufs_row)
        self.lbl_lufs_i = self._make_meter_tile("INTEGRATED (I)", "-inf", "#f0a830", lufs_row)
        self.lbl_true_peak = self._make_meter_tile("TRUE PEAK (dBTP)", "-inf", "#eef7f8", lufs_row)

        # Latched CLIP LED (clickable to clear)
        clip_col = QVBoxLayout()
        clip_col.setSpacing(3)
        lbl_cl = QLabel("CLIP")
        lbl_cl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_cl.setStyleSheet(f"color: {_c('text_secondary', '#9fb0c3')}; font-size: 9px; font-weight: 700;")
        clip_col.addWidget(lbl_cl)
        self.btn_clip_led = QPushButton("OK")
        self.btn_clip_led.setFixedSize(56, 30)
        self.btn_clip_led.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_clip_led.setToolTip("Latched True Peak / Sample Clip indicator — click to clear")
        self.btn_clip_led.clicked.connect(self._clear_clip_led)
        self._set_clip_led_visual(False)
        clip_col.addWidget(self.btn_clip_led)
        lufs_row.addLayout(clip_col)

        left_box.addLayout(lufs_row)

        # Target LUFS presets + Reset Integrated + Phase Correlation
        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(6)
        lbl_tgt = QLabel("Target:")
        lbl_tgt.setStyleSheet(f"color: {_c('text_secondary', '#9fb0c3')}; font-size: 11px; font-weight: 600;")
        ctrl_row.addWidget(lbl_tgt)

        self._lufs_target_btns: dict[int, QPushButton] = {}
        for tgt in (-24, -18, -16):
            btn = QPushButton(f"{tgt} LUFS")
            _style_pill(btn, accent="#38d9c0", pad="3px 8px")
            btn.clicked.connect(lambda _c=False, t=tgt: self._set_target_lufs(float(t)))
            self._lufs_target_btns[tgt] = btn
            ctrl_row.addWidget(btn)

        self.btn_loudness_match = QPushButton("Loudness Match")
        _style_pill(self.btn_loudness_match, accent="#f0a830", pad="3px 8px")
        self.btn_loudness_match.setToolTip(
            "Engage BS.1770 LUFS loudness matching to the selected Target LUFS live and in exports"
        )
        self.btn_loudness_match.toggled.connect(self._on_loudness_match_toggled)
        ctrl_row.addWidget(self.btn_loudness_match)

        btn_reset_int = QPushButton("Reset Integrated")
        _style_btn(btn_reset_int, accent="#5aa9ff", pad="3px 8px")
        btn_reset_int.clicked.connect(self._reset_integrated_lufs)
        ctrl_row.addWidget(btn_reset_int)

        self.phase_bar = PhaseCorrelationBar()
        ctrl_row.addWidget(self.phase_bar, 1)

        left_box.addLayout(ctrl_row)
        row.addLayout(left_box, 5)

        # Right: Pure QPainter 4096-pt Log Spectrum
        self.spectrum = SpectrumCanvas()
        row.addWidget(self.spectrum, 6)

        card.add_layout(row)
        return card

    def _make_meter_tile(self, title: str, initial: str, color: str, parent_layout: QHBoxLayout) -> QLabel:
        frame = QFrame()
        frame.setStyleSheet(
            f"background: #0a0e14; border: 1px solid {_c('border', '#243042')}; border-radius: 6px;"
        )
        v = QVBoxLayout(frame)
        v.setContentsMargins(8, 4, 8, 4)
        v.setSpacing(1)
        lbl_t = QLabel(title)
        lbl_t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_t.setStyleSheet(f"color: {_c('text_secondary', '#9fb0c3')}; font-size: 9px; font-weight: 700; border: none;")
        v.addWidget(lbl_t)
        lbl_v = QLabel(initial)
        lbl_v.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_v.setMinimumWidth(68)
        lbl_v.setStyleSheet(
            f"color: {color}; font-family: Consolas, monospace; font-size: 16px; font-weight: 700; border: none;"
        )
        v.addWidget(lbl_v)
        parent_layout.addWidget(frame)
        return lbl_v

    def _set_clip_led_visual(self, clipped: bool) -> None:
        if clipped:
            self.btn_clip_led.setText("CLIP")
            self.btn_clip_led.setStyleSheet(
                "background: #ff3b57; color: #ffffff; border: 1px solid #ff8a9b; "
                "border-radius: 5px; font-family: Consolas, monospace; font-size: 12px; font-weight: 800;"
            )
        else:
            self.btn_clip_led.setText("SAFE")
            self.btn_clip_led.setStyleSheet(
                "background: #102420; color: #38d9c0; border: 1px solid #1f4c46; "
                "border-radius: 5px; font-family: Consolas, monospace; font-size: 11px; font-weight: 700;"
            )

    def _clear_clip_led(self) -> None:
        audio = getattr(self.ctx, "audio", None)
        if audio is not None and hasattr(audio, "master"):
            audio.master.meter.clear_clip()
        self._set_clip_led_visual(False)

    def _reset_integrated_lufs(self) -> None:
        audio = getattr(self.ctx, "audio", None)
        if audio is not None and hasattr(audio, "master"):
            audio.master.meter.reset_integrated()
        self._set_clip_led_visual(False)

    def _set_target_lufs(self, target: float) -> None:
        store = getattr(self.ctx, "store", None)
        if store is not None:
            store.update_master(push_undo=True, undo_key="master:target_lufs", target_lufs=float(target))
        self._sync_target_lufs_pills(target)

    def _on_loudness_match_toggled(self, checked: bool) -> None:
        if self._syncing_master:
            return
        store = getattr(self.ctx, "store", None)
        if store is not None:
            store.update_master(push_undo=True, undo_key="master:loudness_match", loudness_match=bool(checked))
        audio = getattr(self.ctx, "audio", None)
        if audio is not None:
            audio.sync_from_project()

    def _sync_target_lufs_pills(self, target: float) -> None:
        rounded = int(round(target))
        for val, btn in self._lufs_target_btns.items():
            btn.blockSignals(True)
            btn.setChecked(val == rounded)
            btn.blockSignals(False)

    # ------------------------------------------------------------------
    # 2. Middle-Left: Horizontal Channel Strip Console
    # ------------------------------------------------------------------
    def _build_console_area(self) -> QWidget:
        card = SectionCard("Mix Console (Live Buses + All Timeline Tracks)", accent="#5aa9ff")
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setFrameShape(QFrame.Shape.NoFrame)

        self._console_host = QWidget()
        self._console_layout = QHBoxLayout(self._console_host)
        self._console_layout.setContentsMargins(2, 2, 2, 4)
        self._console_layout.setSpacing(8)
        self._console_layout.addStretch(1)

        scroll.setWidget(self._console_host)
        card.add_widget(scroll)
        return card

    def _desired_strip_specs(self) -> list[tuple[str, str, str, str]]:
        specs: list[tuple[str, str, str, str]] = list(FIXED_STRIP_META)
        store = getattr(self.ctx, "store", None)
        if store is not None:
            video_accent = COLORS.get("video", "#4fa8e8")
            audio_accent = COLORS.get("audio", "#38d9c0")
            for trk in store.project.tracks:
                if trk.kind == "video":
                    specs.append((trk.id, trk.name, video_accent, "VIDEO AUDIO"))
                else:
                    specs.append((trk.id, trk.name, audio_accent, "AUDIO TRACK"))
        return specs

    def _rebuild_strips(self, force: bool = False) -> None:
        store = getattr(self.ctx, "store", None)
        if store is None:
            return
        specs = self._desired_strip_specs()
        new_ids = tuple(sid for sid, _, _, _ in specs)

        # Fast path: same strip ID order -> update headers & values in-place (preserves open drawers!)
        if not force and new_ids == self._strip_order_key:
            for sid, title, accent, tag in specs:
                card = self._strip_cards.get(sid)
                if card is None:
                    continue
                card.update_header(title, accent, tag)
                st = store.project.strips.get(sid)
                if st is not None:
                    card.sync_from_state(st)
            return

        # In-place structural reconciliation keyed by strip_id (NEVER destroys surviving cards!)
        self._strip_order_key = new_ids
        new_id_set = set(new_ids)

        # Delete ONLY removed strip cards
        for old_sid in list(self._strip_cards.keys()):
            if old_sid not in new_id_set:
                old_card = self._strip_cards.pop(old_sid)
                old_card.setParent(None)
                old_card.deleteLater()

        # Detach layout items WITHOUT destroying surviving ChannelStripCard widgets
        while self._console_layout.count() > 0:
            item = self._console_layout.takeAt(0)
            w = item.widget()
            if w is not None and w is self._console_divider:
                w.setParent(None)
                w.deleteLater()
                self._console_divider = None

        for idx, (sid, title, accent, tag) in enumerate(specs):
            # Subtle divider between fixed 4 live buses and dynamic timeline tracks
            if idx == len(FIXED_STRIP_META):
                div = QFrame()
                div.setFrameShape(QFrame.Shape.VLine)
                div.setStyleSheet(f"color: {_c('border', '#2a384d')};")
                self._console_divider = div
                self._console_layout.addWidget(div)

            st = store.project.strips.get(sid)
            if st is None:
                st = StripState(id=sid, name=title)
                store.project.strips[sid] = st

            card = self._strip_cards.get(sid)
            if card is None:
                card = ChannelStripCard(sid, title, accent, st, tag_text=tag)
                card.stripEdited.connect(self._on_strip_edited)
                self._strip_cards[sid] = card
            else:
                card.update_header(title, accent, tag)
                card.sync_from_state(st)
            self._console_layout.addWidget(card)

        self._console_layout.addStretch(1)

    def _on_strip_edited(self, strip_id: str, fields: dict[str, Any]) -> None:
        store = getattr(self.ctx, "store", None)
        if store is not None:
            fkey = ",".join(sorted(fields.keys())) if fields else "edit"
            store.update_strip(
                strip_id,
                push_undo=True,
                undo_key=f"strip:{strip_id}:{fkey}",
                **fields,
            )
        audio = getattr(self.ctx, "audio", None)
        if audio is not None:
            audio.sync_from_project()

    # ------------------------------------------------------------------
    # 3. Middle-Right: Master Suite & Sends/Ducking (2 Focused Sub-Tabs)
    # ------------------------------------------------------------------
    def _build_master_column(self) -> QWidget:
        self.master_tabs = QTabWidget()
        self.master_tabs.setDocumentMode(True)
        self.master_tabs.setMinimumWidth(370)
        self.master_tabs.setStyleSheet(
            f"""
            QTabWidget::pane {{
                border: 1px solid {_c('border', '#214654')};
                border-radius: 8px;
                background: {_c('bg_panel', '#0d2028')};
                padding: 4px;
            }}
            QTabBar::tab {{
                background: {_c('bg_card', '#112832')};
                color: {_c('text_secondary', '#86aab4')};
                border: 1px solid {_c('border', '#214654')};
                border-bottom: none;
                border-top-left-radius: 7px;
                border-top-right-radius: 7px;
                padding: 6px 14px;
                margin-right: 4px;
                font-weight: 700;
                font-size: 12px;
            }}
            QTabBar::tab:selected {{
                background: {_c('bg_panel', '#0d2028')};
                color: #f0a830;
                border-color: #f0a830;
            }}
            QTabBar::tab:hover:!selected {{
                color: {_c('text_primary', '#e6f2f4')};
            }}
            """
        )

        # ---- Sub-Tab 1: Master Bus Suite ----
        tab_master = QWidget()
        tm_lay = QVBoxLayout(tab_master)
        tm_lay.setContentsMargins(4, 4, 4, 4)
        tm_lay.setSpacing(6)

        master_card = SectionCard("Master Bus Suite", accent="#f0a830")
        self.btn_reset_master = TwoTapResetButton(label="Reset Master", confirm_label="Confirm Reset?")
        self.btn_reset_master.confirmed.connect(self._reset_master_bus)
        master_card.set_header_widget(self.btn_reset_master)

        # 4-Band EQ Row
        eq_row = QHBoxLayout()
        eq_row.setSpacing(6)
        self.dial_m_sub = RotaryDial(label="Sub", min_val=-12.0, max_val=12.0, default_val=0.0, unit="dB", decimals=1, accent="#4fd18b", size=44)
        self.dial_m_sub.valueChanged.connect(lambda v: self._update_master(eq_sub_db=float(v)))
        eq_row.addWidget(self.dial_m_sub)

        self.dial_m_low = RotaryDial(label="Low", min_val=-12.0, max_val=12.0, default_val=0.0, unit="dB", decimals=1, accent="#4fd18b", size=44)
        self.dial_m_low.valueChanged.connect(lambda v: self._update_master(eq_low_db=float(v)))
        eq_row.addWidget(self.dial_m_low)

        self.dial_m_mid = RotaryDial(label="Mid", min_val=-12.0, max_val=12.0, default_val=0.0, unit="dB", decimals=1, accent="#4fd18b", size=44)
        self.dial_m_mid.valueChanged.connect(lambda v: self._update_master(eq_mid_db=float(v)))
        eq_row.addWidget(self.dial_m_mid)

        self.dial_m_high = RotaryDial(label="High", min_val=-12.0, max_val=12.0, default_val=0.0, unit="dB", decimals=1, accent="#4fd18b", size=44)
        self.dial_m_high.valueChanged.connect(lambda v: self._update_master(eq_high_db=float(v)))
        eq_row.addWidget(self.dial_m_high)
        master_card.add_layout(eq_row)

        # Glue Comp Row
        glue_row = QHBoxLayout()
        glue_row.setSpacing(8)
        self.dial_g_thresh = RotaryDial(label="Glue Thr", min_val=-36.0, max_val=0.0, default_val=-12.0, unit="dB", decimals=1, accent="#f0a830", size=44)
        self.dial_g_thresh.valueChanged.connect(lambda v: self._update_master(glue_thresh=float(v)))
        glue_row.addWidget(self.dial_g_thresh)

        self.dial_g_ratio = RotaryDial(label="Ratio", min_val=1.0, max_val=10.0, default_val=2.5, unit=":1", decimals=1, accent="#f0a830", size=44)
        self.dial_g_ratio.valueChanged.connect(lambda v: self._update_master(glue_ratio=float(v)))
        glue_row.addWidget(self.dial_g_ratio)

        self.dial_g_makeup = RotaryDial(label="Makeup", min_val=-6.0, max_val=18.0, default_val=0.0, unit="dB", decimals=1, accent="#f0a830", size=44)
        self.dial_g_makeup.valueChanged.connect(lambda v: self._update_master(glue_makeup_db=float(v)))
        glue_row.addWidget(self.dial_g_makeup)
        master_card.add_layout(glue_row)

        # Output Row: Trim, M/S Width, Brickwall Limiter Ceil
        out_row = QHBoxLayout()
        out_row.setSpacing(8)
        self.dial_m_trim = RotaryDial(label="Trim", min_val=-12.0, max_val=12.0, default_val=0.0, unit="dB", decimals=1, accent="#5aa9ff", size=44)
        self.dial_m_trim.valueChanged.connect(lambda v: self._update_master(trim_db=float(v)))
        out_row.addWidget(self.dial_m_trim)

        self.dial_m_width = RotaryDial(label="Width", min_val=0.0, max_val=2.0, default_val=1.0, unit="x", decimals=2, accent="#38d9c0", size=44)
        self.dial_m_width.valueChanged.connect(lambda v: self._update_master(width=float(v)))
        out_row.addWidget(self.dial_m_width)

        self.dial_m_ceil = RotaryDial(label="Lim Ceil", min_val=-6.0, max_val=-0.1, default_val=-1.0, unit="dB", decimals=1, accent="#ff5c72", size=44)
        self.dial_m_ceil.valueChanged.connect(lambda v: self._update_master(limiter_ceil_db=float(v)))
        out_row.addWidget(self.dial_m_ceil)
        master_card.add_layout(out_row)

        tm_lay.addWidget(master_card)
        tm_lay.addStretch(1)

        # ---- Sub-Tab 2: Global Sends & Sidechain Ducking ----
        tab_sends = QWidget()
        ts_lay = QVBoxLayout(tab_sends)
        ts_lay.setContentsMargins(4, 4, 4, 4)
        ts_lay.setSpacing(8)

        sends_card = SectionCard("Global Space & Echo Sends", accent="#5aa9ff")
        s_row1 = QHBoxLayout()
        s_row1.setSpacing(6)
        self.dial_sp_decay = RotaryDial(label="Sp Decay", min_val=0.2, max_val=6.0, default_val=1.8, unit="s", decimals=2, accent="#5aa9ff", size=44)
        self.dial_sp_decay.valueChanged.connect(lambda v: self._update_master(space_decay=float(v)))
        s_row1.addWidget(self.dial_sp_decay)

        self.dial_sp_damp = RotaryDial(label="Sp Damp", min_val=400.0, max_val=16000.0, default_val=4500.0, unit="Hz", decimals=0, accent="#5aa9ff", size=44)
        self.dial_sp_damp.valueChanged.connect(lambda v: self._update_master(space_damp=float(v)))
        s_row1.addWidget(self.dial_sp_damp)

        self.dial_ec_time = RotaryDial(label="Ec Time", min_val=0.04, max_val=1.5, default_val=0.32, unit="s", decimals=2, accent="#d084ff", size=44)
        self.dial_ec_time.valueChanged.connect(lambda v: self._update_master(echo_time_s=float(v)))
        s_row1.addWidget(self.dial_ec_time)

        self.dial_ec_fb = RotaryDial(label="Ec Fb", min_val=0.0, max_val=0.90, default_val=0.35, unit="", decimals=2, accent="#d084ff", size=44)
        self.dial_ec_fb.valueChanged.connect(lambda v: self._update_master(echo_feedback=float(v)))
        s_row1.addWidget(self.dial_ec_fb)

        self.dial_ec_tone = RotaryDial(label="Ec Tone", min_val=400.0, max_val=12000.0, default_val=3200.0, unit="Hz", decimals=0, accent="#d084ff", size=44)
        self.dial_ec_tone.valueChanged.connect(lambda v: self._update_master(echo_tone_hz=float(v)))
        s_row1.addWidget(self.dial_ec_tone)
        sends_card.add_layout(s_row1)
        ts_lay.addWidget(sends_card)

        duck_card = SectionCard("Sidechain Ducking", accent="#38d9c0")
        duck_hdr = QWidget()
        dh_l = QHBoxLayout(duck_hdr)
        dh_l.setContentsMargins(0, 0, 0, 0)
        dh_l.setSpacing(6)

        self.lbl_duck_indicator = QLabel("DUCK IDLE  0.0 dB")
        self._set_duck_indicator_visual(False, 0.0)
        dh_l.addWidget(self.lbl_duck_indicator)

        self.btn_test_duck = QPushButton("Test Duck")
        _style_btn(self.btn_test_duck, accent="#38d9c0", filled=True, pad="4px 10px")
        self.btn_test_duck.clicked.connect(self._trigger_test_duck)
        dh_l.addWidget(self.btn_test_duck)
        duck_card.set_header_widget(duck_hdr)

        d_row = QHBoxLayout()
        d_row.setSpacing(6)
        self.dial_dk_depth = RotaryDial(label="Duck dB", min_val=-24.0, max_val=0.0, default_val=-9.0, unit="dB", decimals=1, accent="#38d9c0", size=44)
        self.dial_dk_depth.valueChanged.connect(lambda v: self._update_master(duck_depth_db=float(v)))
        d_row.addWidget(self.dial_dk_depth)

        self.dial_dk_att = RotaryDial(label="Attack", min_val=0.005, max_val=0.25, default_val=0.02, unit="s", decimals=3, accent="#38d9c0", size=44)
        self.dial_dk_att.valueChanged.connect(lambda v: self._update_master(duck_attack_s=float(v)))
        d_row.addWidget(self.dial_dk_att)

        self.dial_dk_hold = RotaryDial(label="Hold", min_val=0.0, max_val=1.5, default_val=0.15, unit="s", decimals=2, accent="#38d9c0", size=44)
        self.dial_dk_hold.valueChanged.connect(lambda v: self._update_master(duck_hold_s=float(v)))
        d_row.addWidget(self.dial_dk_hold)

        self.dial_dk_rel = RotaryDial(label="Release", min_val=0.05, max_val=2.0, default_val=0.35, unit="s", decimals=2, accent="#38d9c0", size=44)
        self.dial_dk_rel.valueChanged.connect(lambda v: self._update_master(duck_release_s=float(v)))
        d_row.addWidget(self.dial_dk_rel)
        duck_card.add_layout(d_row)
        ts_lay.addWidget(duck_card)
        ts_lay.addStretch(1)

        self.master_tabs.addTab(tab_master, "Master Suite")
        self.master_tabs.addTab(tab_sends, "Sends && Ducking")
        return self.master_tabs

    def _set_duck_indicator_visual(self, active: bool, gain_db: float) -> None:
        if not hasattr(self, "lbl_duck_indicator"):
            return
        db_val = min(0.0, float(gain_db))
        if active:
            self.lbl_duck_indicator.setText(f"● DUCK ACTIVE  {db_val:+.1f} dB")
            self.lbl_duck_indicator.setStyleSheet(
                "color: #061015; background: #38d9c0; border: 1px solid #38d9c0; "
                "border-radius: 4px; padding: 2px 7px; font-family: Consolas, monospace; "
                "font-size: 10px; font-weight: 800;"
            )
        else:
            self.lbl_duck_indicator.setText("DUCK IDLE  0.0 dB")
            self.lbl_duck_indicator.setStyleSheet(
                f"color: {_c('text_secondary', '#9fb0c3')}; background: #0a0e14; "
                f"border: 1px solid {_c('border', '#243042')}; border-radius: 4px; "
                "padding: 2px 7px; font-family: Consolas, monospace; font-size: 10px; font-weight: 700;"
            )

    def _update_master(self, **fields: Any) -> None:
        if self._syncing_master:
            return
        store = getattr(self.ctx, "store", None)
        if store is not None:
            fkey = ",".join(sorted(fields.keys())) if fields else "edit"
            store.update_master(push_undo=True, undo_key=f"master:{fkey}", **fields)
        audio = getattr(self.ctx, "audio", None)
        if audio is not None:
            audio.sync_from_project()

    def _reset_master_bus(self) -> None:
        defaults = MasterMixState()
        store = getattr(self.ctx, "store", None)
        if store is not None:
            store.update_master(
                push_undo=True,
                trim_db=defaults.trim_db,
                eq_sub_db=defaults.eq_sub_db,
                eq_low_db=defaults.eq_low_db,
                eq_mid_db=defaults.eq_mid_db,
                eq_high_db=defaults.eq_high_db,
                glue_thresh=defaults.glue_thresh,
                glue_ratio=defaults.glue_ratio,
                glue_makeup_db=defaults.glue_makeup_db,
                width=defaults.width,
                limiter_ceil_db=defaults.limiter_ceil_db,
            )
        audio = getattr(self.ctx, "audio", None)
        if audio is not None:
            audio.sync_from_project()
        self._sync_master_ui()
        self._notify("Master bus reset to unity defaults.", "info")

    def _trigger_test_duck(self) -> None:
        audio = getattr(self.ctx, "audio", None)
        if audio is not None:
            audio.trigger_duck()

    def _sync_master_ui(self) -> None:
        store = getattr(self.ctx, "store", None)
        if store is None:
            return
        m = store.project.master
        self._syncing_master = True
        try:
            self.dial_m_sub.setValue(float(m.eq_sub_db), block_signal=True)
            self.dial_m_low.setValue(float(m.eq_low_db), block_signal=True)
            self.dial_m_mid.setValue(float(m.eq_mid_db), block_signal=True)
            self.dial_m_high.setValue(float(m.eq_high_db), block_signal=True)
            self.dial_g_thresh.setValue(float(m.glue_thresh), block_signal=True)
            self.dial_g_ratio.setValue(float(m.glue_ratio), block_signal=True)
            self.dial_g_makeup.setValue(float(m.glue_makeup_db), block_signal=True)
            self.dial_m_trim.setValue(float(m.trim_db), block_signal=True)
            self.dial_m_width.setValue(float(m.width), block_signal=True)
            self.dial_m_ceil.setValue(float(m.limiter_ceil_db), block_signal=True)

            self.dial_sp_decay.setValue(float(m.space_decay), block_signal=True)
            self.dial_sp_damp.setValue(float(m.space_damp), block_signal=True)
            self.dial_ec_time.setValue(float(m.echo_time_s), block_signal=True)
            self.dial_ec_fb.setValue(float(m.echo_feedback), block_signal=True)
            self.dial_ec_tone.setValue(float(m.echo_tone_hz), block_signal=True)

            self.dial_dk_depth.setValue(float(m.duck_depth_db), block_signal=True)
            self.dial_dk_att.setValue(float(m.duck_attack_s), block_signal=True)
            self.dial_dk_hold.setValue(float(m.duck_hold_s), block_signal=True)
            self.dial_dk_rel.setValue(float(m.duck_release_s), block_signal=True)

            self._sync_target_lufs_pills(float(m.target_lufs))
            if hasattr(self, "btn_loudness_match"):
                self.btn_loudness_match.blockSignals(True)
                self.btn_loudness_match.setChecked(bool(getattr(m, "loudness_match", False)))
                self.btn_loudness_match.blockSignals(False)
            self._sync_bit_depth_pills(int(m.wav_bit_depth))
        finally:
            self._syncing_master = False

    # ------------------------------------------------------------------
    # 4. Bottom: Unified Export Studio
    # ------------------------------------------------------------------
    def _build_export_studio(self) -> QWidget:
        card = SectionCard("Unified A/V & Production Export Studio", accent="#38d9c0")

        # Settings bar: WAV bit-depth + Video Res / FPS / CRF
        cfg_row = QHBoxLayout()
        cfg_row.setSpacing(8)

        cfg_row.addWidget(QLabel("WAV Bit Depth:"))
        self._bit_depth_btns: dict[int, QPushButton] = {}
        for bits, label in ((16, "16-bit Dither"), (24, "24-bit"), (32, "32-bit Float")):
            btn = QPushButton(label)
            _style_pill(btn, accent="#f0a830", pad="4px 8px")
            btn.clicked.connect(lambda _c=False, b=bits: self._set_wav_bit_depth(b))
            self._bit_depth_btns[bits] = btn
            cfg_row.addWidget(btn)

        cfg_row.addSpacing(12)
        cfg_row.addWidget(QLabel("Video Res:"))
        self.cmb_vid_res = QComboBox()
        self.cmb_vid_res.addItem("Project Default", None)
        self.cmb_vid_res.addItem("1920x1080 (1080p)", (1920, 1080))
        self.cmb_vid_res.addItem("1280x720 (720p)", (1280, 720))
        self.cmb_vid_res.addItem("1080x1920 (Vertical)", (1080, 1920))
        self.cmb_vid_res.addItem("854x480 (480p)", (854, 480))
        cfg_row.addWidget(self.cmb_vid_res)

        cfg_row.addWidget(QLabel("FPS:"))
        self.cmb_vid_fps = QComboBox()
        self.cmb_vid_fps.addItem("Project", None)
        for fps in (24, 30, 60):
            self.cmb_vid_fps.addItem(f"{fps} fps", float(fps))
        cfg_row.addWidget(self.cmb_vid_fps)

        cfg_row.addWidget(QLabel("CRF:"))
        self.spn_vid_crf = QSpinBox()
        self.spn_vid_crf.setRange(10, 35)
        self.spn_vid_crf.setValue(18)
        self.spn_vid_crf.setToolTip("Lower CRF = higher visual quality (18 recommended)")
        cfg_row.addWidget(self.spn_vid_crf)
        cfg_row.addStretch(1)
        card.add_layout(cfg_row)

        # Primary & Metadata Export Buttons
        btn_row1 = QHBoxLayout()
        btn_row1.setSpacing(6)
        self._export_buttons: list[QPushButton] = []

        def _add_exp_btn(layout: QHBoxLayout, text: str, accent: str, filled: bool, slot: Callable[[], None]) -> None:
            b = QPushButton(text)
            _style_btn(b, accent=accent, filled=filled)
            b.clicked.connect(slot)
            self._export_buttons.append(b)
            layout.addWidget(b)

        _add_exp_btn(btn_row1, "Export Video (MP4)", "#38d9c0", True, lambda: self._start_video_export("mp4"))
        _add_exp_btn(btn_row1, "Export Video (WebM)", "#5aa9ff", True, lambda: self._start_video_export("webm"))
        _add_exp_btn(btn_row1, "Export Master WAV", "#f0a830", True, self._start_master_wav_export)
        _add_exp_btn(btn_row1, "Export Stems ZIP", "#d084ff", False, self._start_stems_zip_export)
        _add_exp_btn(btn_row1, "Export Seamless Loop WAV", "#4fd18b", False, self._start_seamless_loop_export)
        btn_row1.addStretch(1)
        card.add_layout(btn_row1)

        btn_row2 = QHBoxLayout()
        btn_row2.setSpacing(6)
        _add_exp_btn(btn_row2, "Export Project JSON", "#5aa9ff", False, self._export_project_json)
        _add_exp_btn(btn_row2, "Cue Sheet CSV", "#5aa9ff", False, self._export_cue_sheet_csv)
        _add_exp_btn(btn_row2, "Pitch Report", "#d084ff", False, self._export_pitch_report)
        _add_exp_btn(btn_row2, "Descript Handoff", "#4fd18b", False, self._export_descript_handoff)
        btn_row2.addStretch(1)
        card.add_layout(btn_row2)

        # Progress + Cancel + Output Path + Open Folder
        prog_row = QHBoxLayout()
        prog_row.setSpacing(8)

        self.export_progress = QProgressBar()
        self.export_progress.setRange(0, 100)
        self.export_progress.setValue(0)
        self.export_progress.setFixedHeight(22)
        self.export_progress.setStyleSheet(
            f"""
            QProgressBar {{
                background: #0a0e14;
                border: 1px solid {_c('border', '#243042')};
                border-radius: 5px;
                color: {_c('text_primary', '#eef7f8')};
                text-align: center;
                font-size: 11px;
                font-weight: 700;
            }}
            QProgressBar::chunk {{
                background: #38d9c0;
                border-radius: 4px;
            }}
            """
        )
        prog_row.addWidget(self.export_progress, 2)

        self.btn_cancel_export = QPushButton("Cancel Export")
        _style_btn(self.btn_cancel_export, accent="#ff5c72")
        self.btn_cancel_export.setEnabled(False)
        self.btn_cancel_export.clicked.connect(self._cancel_export)
        prog_row.addWidget(self.btn_cancel_export)

        self.edt_export_path = QLineEdit()
        self.edt_export_path.setReadOnly(True)
        self.edt_export_path.setPlaceholderText("Last exported file path will appear here...")
        prog_row.addWidget(self.edt_export_path, 3)

        self.btn_open_folder = QPushButton("Open Folder")
        _style_btn(self.btn_open_folder, accent="#5aa9ff")
        self.btn_open_folder.setEnabled(False)
        self.btn_open_folder.clicked.connect(self._open_last_export_folder)
        prog_row.addWidget(self.btn_open_folder)

        card.add_layout(prog_row)
        return card

    def _set_wav_bit_depth(self, bits: int) -> None:
        self._update_master(wav_bit_depth=int(bits))
        self._sync_bit_depth_pills(bits)

    def _sync_bit_depth_pills(self, bits: int) -> None:
        for b, btn in self._bit_depth_btns.items():
            btn.blockSignals(True)
            btn.setChecked(b == bits)
            btn.blockSignals(False)

    def _default_export_dir(self) -> Path:
        vault = getattr(self.ctx, "vault", None)
        if vault is not None and hasattr(vault, "exports_dir"):
            return Path(vault.exports_dir)
        return Path.home()

    def _project_snapshot(self) -> ProjectState:
        proj = self.ctx.store.project
        return ProjectState.from_dict(copy.deepcopy(proj.to_dict()))

    def _current_bit_depth(self) -> int:
        store = getattr(self.ctx, "store", None)
        if store is not None:
            return int(getattr(store.project.master, "wav_bit_depth", 24))
        return 24

    def _set_export_busy(self, busy: bool, status_text: str = "") -> None:
        for b in self._export_buttons:
            b.setEnabled(not busy)
        self.btn_cancel_export.setEnabled(busy)
        if busy:
            self.export_progress.setValue(0)
            self.export_progress.setFormat(status_text or "Exporting... %p%")
        else:
            self.export_progress.setFormat("%p%")

    def _launch_export_worker(
        self,
        label: str,
        task_fn: Callable[[Callable[[float], None], threading.Event], Path],
    ) -> None:
        if self._export_worker is not None and self._export_worker.isRunning():
            self._notify("An export is already running. Cancel it first to start another.", "warning")
            return
        self._set_export_busy(True, f"{label}  %p%")
        worker = _ExportWorker(task_fn, parent=self)
        worker.progress.connect(lambda p: self.export_progress.setValue(max(0, min(100, int(round(p * 100.0))))))
        worker.finished_ok.connect(self._on_export_finished)
        worker.failed.connect(self._on_export_failed)
        worker.cancelled.connect(self._on_export_cancelled)
        worker.finished.connect(worker.deleteLater)
        self._export_worker = worker
        worker.start()

    def _cancel_export(self) -> None:
        if self._export_worker is not None and self._export_worker.isRunning():
            self._export_worker.request_cancel()
            self.btn_cancel_export.setEnabled(False)
            self.export_progress.setFormat("Cancelling...")

    def _on_export_finished(self, out_path: str) -> None:
        self._export_worker = None
        self._last_export_path = out_path
        self.export_progress.setValue(100)
        self._set_export_busy(False)
        self.edt_export_path.setText(out_path)
        self.btn_open_folder.setEnabled(True)
        self._notify(f"Export complete: {Path(out_path).name}", "success")

    def _on_export_failed(self, err: str) -> None:
        self._export_worker = None
        self.export_progress.setValue(0)
        self._set_export_busy(False)
        self._notify(f"Export failed: {err}", "error")

    def _on_export_cancelled(self) -> None:
        self._export_worker = None
        self.export_progress.setValue(0)
        self._set_export_busy(False)
        self._notify("Export cancelled.", "warning")

    def _open_last_export_folder(self) -> None:
        if self._last_export_path:
            _open_path_folder(self._last_export_path)

    def _start_video_export(self, fmt: str) -> None:
        slug = _safe_slug(self.ctx.store.project.name)
        ext = "webm" if fmt == "webm" else "mp4"
        default_path = str(self._default_export_dir() / f"{slug}.{ext}")
        filt = "WebM Video (*.webm)" if ext == "webm" else "MP4 Video (*.mp4)"
        out_path, _ = QFileDialog.getSaveFileName(self, f"Export Video ({ext.upper()})", default_path, filt)
        if not out_path:
            return

        snap = self._project_snapshot()
        vault = self.ctx.vault
        exporter = self.ctx.exporter
        res = self.cmb_vid_res.currentData()
        width, height = res if isinstance(res, tuple) else (None, None)
        fps = self.cmb_vid_fps.currentData()
        crf = int(self.spn_vid_crf.value())

        def _run(prog_cb: Callable[[float], None], cancel_ev: threading.Event) -> Path:
            return exporter.export_video(
                snap,
                vault,
                out_path,
                format=ext,
                width=width,
                height=height,
                fps=fps,
                crf=crf,
                progress_cb=prog_cb,
                cancel_event=cancel_ev,
            )

        self._launch_export_worker(f"Rendering {ext.upper()}", _run)

    def _start_master_wav_export(self) -> None:
        slug = _safe_slug(self.ctx.store.project.name)
        default_path = str(self._default_export_dir() / f"{slug}_Master.wav")
        out_path, _ = QFileDialog.getSaveFileName(self, "Export Master WAV", default_path, "WAV Audio (*.wav)")
        if not out_path:
            return

        snap = self._project_snapshot()
        vault = self.ctx.vault
        exporter = self.ctx.exporter
        bits = self._current_bit_depth()

        def _run(prog_cb: Callable[[float], None], _cancel_ev: threading.Event) -> Path:
            return exporter.export_master_wav(snap, vault, out_path, bit_depth=bits, progress_cb=prog_cb)

        self._launch_export_worker(f"Rendering {bits}-bit Master WAV", _run)

    def _start_stems_zip_export(self) -> None:
        slug = _safe_slug(self.ctx.store.project.name)
        default_path = str(self._default_export_dir() / f"{slug}_Stems.zip")
        out_path, _ = QFileDialog.getSaveFileName(self, "Export Stems ZIP", default_path, "ZIP Archive (*.zip)")
        if not out_path:
            return

        snap = self._project_snapshot()
        vault = self.ctx.vault
        exporter = self.ctx.exporter
        bits = self._current_bit_depth()

        def _run(prog_cb: Callable[[float], None], _cancel_ev: threading.Event) -> Path:
            return exporter.export_stems_zip(snap, vault, out_path, bit_depth=bits, progress_cb=prog_cb)

        self._launch_export_worker("Rendering Stems ZIP", _run)

    def _start_seamless_loop_export(self) -> None:
        slug = _safe_slug(self.ctx.store.project.name)
        default_path = str(self._default_export_dir() / f"{slug}_Loop.wav")
        out_path, _ = QFileDialog.getSaveFileName(self, "Export Seamless Loop WAV", default_path, "WAV Audio (*.wav)")
        if not out_path:
            return

        snap = self._project_snapshot()
        vault = self.ctx.vault
        exporter = self.ctx.exporter
        bits = self._current_bit_depth()

        def _run(prog_cb: Callable[[float], None], _cancel_ev: threading.Event) -> Path:
            prog_cb(0.15)
            p = exporter.export_seamless_loop(snap, vault, out_path, bit_depth=bits)
            prog_cb(1.0)
            return p

        self._launch_export_worker("Rendering Seamless Loop", _run)

    def _export_project_json(self) -> None:
        slug = _safe_slug(self.ctx.store.project.name)
        default_path = str(self._default_export_dir() / f"{slug}.vtx.json")
        out_path, _ = QFileDialog.getSaveFileName(self, "Export Project JSON", default_path, "VTX Project JSON (*.json)")
        if not out_path:
            return
        try:
            dest = self.ctx.exporter.export_project_json(self.ctx.store.project, out_path)
            self._on_export_finished(str(dest))
        except Exception as exc:
            self._notify(f"Project JSON export failed: {exc}", "error")

    def _export_cue_sheet_csv(self) -> None:
        slug = _safe_slug(self.ctx.store.project.name)
        default_path = str(self._default_export_dir() / f"{slug}_CueSheet.csv")
        out_path, _ = QFileDialog.getSaveFileName(self, "Export Cue Sheet CSV", default_path, "CSV Spreadsheet (*.csv)")
        if not out_path:
            return
        try:
            dest = self.ctx.exporter.export_cue_sheet_csv(self.ctx.store.project, out_path, vault=self.ctx.vault)
            self._on_export_finished(str(dest))
        except Exception as exc:
            self._notify(f"Cue Sheet CSV export failed: {exc}", "error")

    def _export_pitch_report(self) -> None:
        slug = _safe_slug(self.ctx.store.project.name)
        default_path = str(self._default_export_dir() / f"{slug}_PitchReport.json")
        out_path, _ = QFileDialog.getSaveFileName(self, "Export Pitch Report JSON", default_path, "JSON Report (*.json)")
        if not out_path:
            return
        snap = self._project_snapshot()
        vault = self.ctx.vault
        exporter = self.ctx.exporter

        def _run(prog_cb: Callable[[float], None], _cancel_ev: threading.Event) -> Path:
            prog_cb(0.2)
            dest = exporter.export_pitch_report_json(snap, vault, out_path)
            prog_cb(1.0)
            return dest

        self._launch_export_worker("Analyzing YIN Pitch Report", _run)

    def _export_descript_handoff(self) -> None:
        slug = _safe_slug(self.ctx.store.project.name)
        default_path = str(self._default_export_dir() / f"{slug}_DescriptBrief.txt")
        out_path, _ = QFileDialog.getSaveFileName(self, "Export Descript Handoff", default_path, "Text Brief (*.txt)")
        if not out_path:
            return
        try:
            dest = self.ctx.exporter.export_descript_handoff(self.ctx.store.project, self.ctx.vault, out_path)
            self._on_export_finished(str(dest))
        except Exception as exc:
            self._notify(f"Descript handoff export failed: {exc}", "error")

    # ------------------------------------------------------------------
    # Store Sync (Visibility-Gated) & 28 Hz Live Metering Tick
    # ------------------------------------------------------------------
    def _on_store_event(self, event: str, _payload: Any) -> None:
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        if not self.isVisible():
            self._dirty_events.add(event)
            return
        if event == "project_loaded":
            self._rebuild_strips(force=True)
            self._sync_master_ui()
        elif event in ("project_changed", "mix_changed"):
            self._rebuild_strips(force=False)
            self._sync_master_ui()

    def refresh_tick(self) -> None:
        """Called at ~28 Hz by VTXMainWindow; no-op when workspace is hidden."""
        if self._disposed or getattr(self.ctx, "_closed", False) or not self.isVisible():
            return
        audio = getattr(self.ctx, "audio", None)
        if audio is None or not hasattr(audio, "get_meter_snapshot"):
            return

        snap = audio.get_meter_snapshot()
        lufs_m = float(snap.get("lufs_m", -120.0))
        lufs_s = float(snap.get("lufs_s", -120.0))
        lufs_i = float(snap.get("lufs_i", -120.0))
        tp_db = float(snap.get("true_peak_db", -120.0))
        corr = float(snap.get("correlation", 1.0))
        clipped = bool(snap.get("clip", False))

        self.lbl_lufs_m.setText(_fmt_db(lufs_m))
        self.lbl_lufs_s.setText(_fmt_db(lufs_s))
        self.lbl_lufs_i.setText(_fmt_db(lufs_i))
        self.lbl_true_peak.setText(_fmt_db(tp_db))
        self._set_clip_led_visual(clipped)
        self.phase_bar.set_correlation(corr)

        self.spectrum.set_spectrum(
            snap.get("bands_64", []),
            snap.get("bands_64_peaks", []),
        )

        # Live Sidechain Ducking status pill
        if hasattr(audio, "get_ducking_state"):
            try:
                ds = audio.get_ducking_state()
                if isinstance(ds, dict):
                    self._set_duck_indicator_visual(
                        bool(ds.get("active", False)),
                        float(ds.get("gain_db", 0.0)),
                    )
            except Exception:
                pass

        strip_meters = snap.get("strips", {})
        if isinstance(strip_meters, dict):
            for sid, card in self._strip_cards.items():
                m = strip_meters.get(sid)
                if isinstance(m, dict):
                    card.update_meter(m)
