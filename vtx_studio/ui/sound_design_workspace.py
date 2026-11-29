"""Sound Design Studio Workspace (4 Clean Sub-Tabs) for VTX Producer Studio.

Pure native PySide6 raster UI (ZERO WebGL/OpenGL):
  1. Foley & FX Synth (17 procedural generators) + Audio Conditioning Lab (`prepare_audio`)
  2. Vehicle Designer (Phantom A10-D 12-part tuning, 6 designs, 10 Hz flight replay)
  3. Scene Ambience Builder (looping + deterministic-random layers)
  4. Takes, YIN Pitch Lab & Firefly / Production Prompt Notebook
"""

from __future__ import annotations

import copy
import math
from pathlib import Path
from typing import Any

import numpy as np
from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from vtx_studio.audio.dsp import SAMPLE_RATE, clamp, prepare_audio
from vtx_studio.core.vault import compute_waveform_peaks
from vtx_studio.ui.theme import COLORS
from vtx_studio.ui.widgets import (
    RotaryDial,
    SectionCard,
    WaveformCanvas,
)


def _c(key: str, default: str) -> str:
    aliases = {
        "bg_panel": "panel",
        "bg_card": "card",
        "text_primary": "text",
        "text_secondary": "muted",
    }
    mapped = aliases.get(key, key)
    return str(COLORS.get(mapped, COLORS.get(key, default)))


def _style_pill(btn: QPushButton, accent: str = "#38d9c0") -> None:
    btn.setCheckable(True)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setStyleSheet(
        f"""
        QPushButton {{
            background: {_c('bg_card', '#161c26')};
            color: {_c('text_secondary', '#9fb0c3')};
            border: 1px solid {_c('border', '#263244')};
            border-radius: 6px;
            padding: 5px 10px;
            font-size: 12px;
            font-weight: 600;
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


def _style_action_btn(btn: QPushButton, accent: str = "#38d9c0", filled: bool = False) -> None:
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    if filled:
        btn.setStyleSheet(
            f"""
            QPushButton {{
                background: {accent};
                color: #0b0f14;
                border: 1px solid {accent};
                border-radius: 6px;
                padding: 6px 12px;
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
                padding: 6px 12px;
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


FLIGHT_CLIP_LABELS: dict[str, str] = {
    "wings": "Wing Deploy & Lock",
    "fansUp": "Wheel Fans Spin-Up",
    "vLift": "Vertical Lift-Off",
    "vLand": "Vertical Touchdown",
    "vDown": "Vertical Descent",
    "jetStart": "Booster Ignition",
    "roll": "Ground Taxi Roll",
    "hLift": "Horizontal Take-Off",
    "transition": "VTOL -> Cruise Transition",
    "hover": "Stabilized Hover",
}


class _StoreSignalBridge(QObject):
    """Thread-safe queued bridge from StudioStore callbacks to Qt main thread."""

    event_received = Signal(str, object)


class _VehiclePartCard(QFrame):
    """Compact tuning card for a single Phantom A10-D part."""

    paramChanged = Signal(str, str, object)
    testClicked = Signal(str)
    bounceClicked = Signal(str)

    def __init__(self, part: dict[str, Any], params: dict[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.part_id = str(part["id"])
        self.part_kind = str(part.get("kind", "loop"))
        self._muted = bool(params.get("muted", False))

        kind_color = {
            "loop": "#38d9c0",
            "move": "#5aa9ff",
            "hit": "#f0a830",
        }.get(self.part_kind, "#38d9c0")

        self.setObjectName("VehiclePartCard")
        self.setStyleSheet(
            f"""
            QFrame#VehiclePartCard {{
                background: {_c('bg_card', '#131922')};
                border: 1px solid {_c('border', '#243042')};
                border-top: 2px solid {kind_color};
                border-radius: 8px;
            }}
            """
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)

        # Header: Name + kind badge
        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        lbl_name = QLabel(str(part.get("name", self.part_id)))
        lbl_name.setStyleSheet(
            f"color: {_c('text_primary', '#eef7f8')}; font-weight: 700; font-size: 12px; border: none;"
        )
        hdr.addWidget(lbl_name, 1)

        lbl_kind = QLabel(self.part_kind.upper())
        lbl_kind.setStyleSheet(
            f"color: {kind_color}; background: #0d1219; border: 1px solid {kind_color}; "
            f"border-radius: 4px; padding: 1px 6px; font-size: 10px; font-weight: 700;"
        )
        hdr.addWidget(lbl_kind)
        root.addLayout(hdr)

        # Dials: Gain & Pitch
        dials_row = QHBoxLayout()
        dials_row.setSpacing(10)

        vol_val = float(params.get("volume", 1.0))
        self.dial_gain = RotaryDial(
            label="Gain",
            min_val=0.0,
            max_val=3.0,
            default_val=vol_val,
            unit="x",
            decimals=2,
            accent=kind_color,
            size=46,
        )
        self.dial_gain.valueChanged.connect(lambda v: self.paramChanged.emit(self.part_id, "volume", float(v)))
        dials_row.addWidget(self.dial_gain)

        pitch_val = float(params.get("pitch", 1.0))
        self.dial_pitch = RotaryDial(
            label="Pitch",
            min_val=0.35,
            max_val=2.5,
            default_val=pitch_val,
            unit="x",
            decimals=2,
            accent="#f0a830",
            size=46,
        )
        self.dial_pitch.valueChanged.connect(lambda v: self.paramChanged.emit(self.part_id, "pitch", float(v)))
        dials_row.addWidget(self.dial_pitch)

        clunk_val = float(params.get("clunk", 0.15))
        self.dial_clunk = RotaryDial(
            label="Clunk",
            min_val=0.0,
            max_val=1.5,
            default_val=clunk_val,
            unit="",
            decimals=2,
            accent="#d084ff",
            size=46,
        )
        self.dial_clunk.valueChanged.connect(lambda v: self.paramChanged.emit(self.part_id, "clunk", float(v)))
        dials_row.addWidget(self.dial_clunk)

        root.addLayout(dials_row)

        # Action row: Mute + Test Hit/Clunk + Bounce
        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)

        self.btn_mute = QPushButton("Mute")
        _style_pill(self.btn_mute, accent="#ff5c72")
        self.btn_mute.setChecked(self._muted)
        self.btn_mute.toggled.connect(self._on_mute_toggled)
        btn_row.addWidget(self.btn_mute)

        test_label = "Test Hit/Clunk" if self.part_kind in ("hit", "move") else "Test Loop"
        self.btn_test = QPushButton(test_label)
        _style_action_btn(self.btn_test, accent=kind_color)
        self.btn_test.clicked.connect(lambda: self.testClicked.emit(self.part_id))
        btn_row.addWidget(self.btn_test, 1)

        self.btn_bounce = QPushButton("Bounce")
        _style_action_btn(self.btn_bounce, accent="#5aa9ff")
        self.btn_bounce.setToolTip(f"Bounce {part.get('name', self.part_id)} (48 kHz) to Vault & Timeline")
        self.btn_bounce.clicked.connect(lambda: self.bounceClicked.emit(self.part_id))
        btn_row.addWidget(self.btn_bounce)

        root.addLayout(btn_row)

    def _on_mute_toggled(self, checked: bool) -> None:
        self._muted = bool(checked)
        self.paramChanged.emit(self.part_id, "muted", self._muted)

    def sync_params(self, params: dict[str, Any]) -> None:
        self.dial_gain.setValue(float(params.get("volume", 1.0)), block_signal=True)
        self.dial_pitch.setValue(float(params.get("pitch", 1.0)), block_signal=True)
        self.dial_clunk.setValue(float(params.get("clunk", 0.15)), block_signal=True)
        muted = bool(params.get("muted", False))
        self._muted = muted
        self.btn_mute.blockSignals(True)
        self.btn_mute.setChecked(muted)
        self.btn_mute.blockSignals(False)


class _SceneLayerCard(QFrame):
    """Single Ambience Scene layer editor row."""

    layerUpdated = Signal(str, dict)
    layerRemoved = Signal(str)

    def __init__(self, layer: dict[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.layer_id = str(layer.get("id", ""))
        self.setObjectName("SceneLayerCard")
        self.setStyleSheet(
            f"""
            QFrame#SceneLayerCard {{
                background: {_c('bg_card', '#131922')};
                border: 1px solid {_c('border', '#243042')};
                border-left: 3px solid #4fd18b;
                border-radius: 7px;
            }}
            """
        )

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(6)

        row1 = QHBoxLayout()
        row1.setSpacing(8)

        self.chk_enabled = QCheckBox()
        self.chk_enabled.setChecked(bool(layer.get("enabled", True)))
        self.chk_enabled.toggled.connect(lambda v: self.layerUpdated.emit(self.layer_id, {"enabled": bool(v)}))
        row1.addWidget(self.chk_enabled)

        lbl_name = QLabel(str(layer.get("name", "Layer")))
        lbl_name.setStyleSheet(
            f"color: {_c('text_primary', '#eef7f8')}; font-weight: 700; font-size: 13px; border: none;"
        )
        self._lbl_name = lbl_name
        row1.addWidget(lbl_name, 1)

        self.cmb_mode = QComboBox()
        self.cmb_mode.addItem("Loop", "loop")
        self.cmb_mode.addItem("Deterministic Random", "random")
        mode_idx = 1 if str(layer.get("mode", "loop")) == "random" else 0
        self.cmb_mode.setCurrentIndex(mode_idx)
        self.cmb_mode.currentIndexChanged.connect(self._on_mode_changed)
        row1.addWidget(self.cmb_mode)

        btn_del = QPushButton("Remove")
        _style_action_btn(btn_del, accent="#ff5c72")
        btn_del.clicked.connect(lambda: self.layerRemoved.emit(self.layer_id))
        row1.addWidget(btn_del)
        outer.addLayout(row1)

        # Row 2: Gain, Pan, Pitch, and mode-specific params
        row2 = QHBoxLayout()
        row2.setSpacing(10)

        row2.addWidget(QLabel("Gain:"))
        self.spn_gain = QDoubleSpinBox()
        self.spn_gain.setRange(-36.0, 12.0)
        self.spn_gain.setSingleStep(0.5)
        self.spn_gain.setSuffix(" dB")
        self.spn_gain.setValue(float(layer.get("level_db", -6.0)))
        self.spn_gain.valueChanged.connect(lambda v: self.layerUpdated.emit(self.layer_id, {"level_db": float(v)}))
        row2.addWidget(self.spn_gain)

        row2.addWidget(QLabel("Pitch:"))
        self.spn_pitch = QDoubleSpinBox()
        self.spn_pitch.setRange(0.5, 2.0)
        self.spn_pitch.setSingleStep(0.05)
        self.spn_pitch.setDecimals(2)
        self.spn_pitch.setSuffix("x")
        self.spn_pitch.setValue(float(layer.get("pitch", 1.0)))
        self.spn_pitch.valueChanged.connect(lambda v: self.layerUpdated.emit(self.layer_id, {"pitch": float(v)}))
        row2.addWidget(self.spn_pitch)

        self.dial_pan = RotaryDial(
            label="Pan",
            min_val=-1.0,
            max_val=1.0,
            default_val=float(layer.get("pan", 0.0)),
            unit="",
            decimals=2,
            accent="#38d9c0",
            size=44,
        )
        self.dial_pan.valueChanged.connect(lambda v: self.layerUpdated.emit(self.layer_id, {"pan": float(v)}))
        row2.addWidget(self.dial_pan)

        # Loop-mode widget
        self.chk_smooth = QCheckBox("Smooth Loop Fold")
        self.chk_smooth.setChecked(bool(layer.get("smooth", True)))
        self.chk_smooth.toggled.connect(lambda v: self.layerUpdated.emit(self.layer_id, {"smooth": bool(v)}))
        row2.addWidget(self.chk_smooth)

        # Random-mode widgets container
        self.rand_box = QWidget()
        rand_l = QHBoxLayout(self.rand_box)
        rand_l.setContentsMargins(0, 0, 0, 0)
        rand_l.setSpacing(6)
        rand_l.addWidget(QLabel("Interval:"))
        self.spn_gap_min = QDoubleSpinBox()
        self.spn_gap_min.setRange(0.2, 60.0)
        self.spn_gap_min.setSingleStep(0.25)
        self.spn_gap_min.setSuffix("s")
        self.spn_gap_min.setValue(float(layer.get("gap_min_s", 2.0)))
        self.spn_gap_min.valueChanged.connect(self._on_gap_changed)
        rand_l.addWidget(self.spn_gap_min)

        rand_l.addWidget(QLabel("to"))
        self.spn_gap_max = QDoubleSpinBox()
        self.spn_gap_max.setRange(0.2, 120.0)
        self.spn_gap_max.setSingleStep(0.25)
        self.spn_gap_max.setSuffix("s")
        self.spn_gap_max.setValue(float(layer.get("gap_max_s", 6.0)))
        self.spn_gap_max.valueChanged.connect(self._on_gap_changed)
        rand_l.addWidget(self.spn_gap_max)

        rand_l.addWidget(QLabel("Spread:"))
        self.spn_spread = QDoubleSpinBox()
        self.spn_spread.setRange(0.0, 1.0)
        self.spn_spread.setSingleStep(0.1)
        self.spn_spread.setDecimals(2)
        self.spn_spread.setValue(float(layer.get("spread", 0.6)))
        self.spn_spread.valueChanged.connect(lambda v: self.layerUpdated.emit(self.layer_id, {"spread": float(v)}))
        rand_l.addWidget(self.spn_spread)

        row2.addWidget(self.rand_box)
        row2.addStretch(1)
        outer.addLayout(row2)

        self._sync_mode_visibility()

    def _sync_mode_visibility(self) -> None:
        is_rand = self.cmb_mode.currentData() == "random"
        self.chk_smooth.setVisible(not is_rand)
        self.rand_box.setVisible(is_rand)

    def _on_mode_changed(self) -> None:
        self._sync_mode_visibility()
        self.layerUpdated.emit(self.layer_id, {"mode": str(self.cmb_mode.currentData())})

    def _on_gap_changed(self) -> None:
        gmin = float(self.spn_gap_min.value())
        gmax = max(gmin, float(self.spn_gap_max.value()))
        if gmax != self.spn_gap_max.value():
            self.spn_gap_max.blockSignals(True)
            self.spn_gap_max.setValue(gmax)
            self.spn_gap_max.blockSignals(False)
        self.layerUpdated.emit(self.layer_id, {"gap_min_s": gmin, "gap_max_s": gmax})

    def sync_from_layer(self, layer: dict[str, Any]) -> None:
        """Update controls in-place with signals blocked so active drags are never interrupted."""
        name = str(layer.get("name", "Layer"))
        if self._lbl_name.text() != name:
            self._lbl_name.setText(name)

        enabled = bool(layer.get("enabled", True))
        if self.chk_enabled.isChecked() != enabled:
            self.chk_enabled.blockSignals(True)
            self.chk_enabled.setChecked(enabled)
            self.chk_enabled.blockSignals(False)

        mode_idx = 1 if str(layer.get("mode", "loop")) == "random" else 0
        if self.cmb_mode.currentIndex() != mode_idx:
            self.cmb_mode.blockSignals(True)
            self.cmb_mode.setCurrentIndex(mode_idx)
            self.cmb_mode.blockSignals(False)
            self._sync_mode_visibility()

        gain = float(layer.get("level_db", -6.0))
        if abs(self.spn_gain.value() - gain) > 1e-4:
            self.spn_gain.blockSignals(True)
            self.spn_gain.setValue(gain)
            self.spn_gain.blockSignals(False)

        pitch = float(layer.get("pitch", 1.0))
        if abs(self.spn_pitch.value() - pitch) > 1e-4:
            self.spn_pitch.blockSignals(True)
            self.spn_pitch.setValue(pitch)
            self.spn_pitch.blockSignals(False)

        pan = float(layer.get("pan", 0.0))
        if abs(self.dial_pan.value() - pan) > 1e-4:
            self.dial_pan.setValue(pan, block_signal=True)

        smooth = bool(layer.get("smooth", True))
        if self.chk_smooth.isChecked() != smooth:
            self.chk_smooth.blockSignals(True)
            self.chk_smooth.setChecked(smooth)
            self.chk_smooth.blockSignals(False)

        gmin = float(layer.get("gap_min_s", 2.0))
        if abs(self.spn_gap_min.value() - gmin) > 1e-4:
            self.spn_gap_min.blockSignals(True)
            self.spn_gap_min.setValue(gmin)
            self.spn_gap_min.blockSignals(False)

        gmax = float(layer.get("gap_max_s", 6.0))
        if abs(self.spn_gap_max.value() - gmax) > 1e-4:
            self.spn_gap_max.blockSignals(True)
            self.spn_gap_max.setValue(gmax)
            self.spn_gap_max.blockSignals(False)

        spread = float(layer.get("spread", 0.6))
        if abs(self.spn_spread.value() - spread) > 1e-4:
            self.spn_spread.blockSignals(True)
            self.spn_spread.setValue(spread)
            self.spn_spread.blockSignals(False)


class SoundDesignWorkspace(QWidget):
    """4 Sub-Tab Sound Design Studio (Foley/Conditioning, Phantom A10-D, Scene Ambience, Takes/Pitch)."""

    _TAKE_HP_HZ: float = 60.0

    def __init__(self, ctx: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._selected_preset_id: str = ""
        self._active_category: str = "All"
        self._part_cards: dict[str, _VehiclePartCard] = {}
        self._scene_cards: list[_SceneLayerCard] = []
        self._scene_cards_by_id: dict[str, _SceneLayerCard] = {}
        self._scene_empty_label: QLabel | None = None
        self._dirty_events: set[str] = set()
        self._take_duration_s: float = 0.0
        self._updating_prompt_ui: bool = False
        self._updating_take_bounds: bool = False
        self._prompt_save_timer = QTimer(self)
        self._prompt_save_timer.setSingleShot(True)
        self._prompt_save_timer.setInterval(350)
        self._prompt_save_timer.timeout.connect(self._persist_prompt_notes)

        self._disposed: bool = False
        self._bridge = _StoreSignalBridge(self)
        self._bridge.event_received.connect(self._on_store_event, Qt.ConnectionType.QueuedConnection)
        self._unsubs: list[Any] = []
        if getattr(self.ctx, "store", None) is not None:
            for ev in ("vault_changed", "project_changed", "project_loaded"):
                self._unsubs.append(
                    self.ctx.store.subscribe(
                        ev,
                        lambda p, _ev=ev: None if self._disposed else self._bridge.event_received.emit(_ev, p),
                    )
                )

        self._build_ui()
        self._populate_initial_state()

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        if self._dirty_events:
            dirty = set(self._dirty_events)
            self._dirty_events.clear()
            if "project_loaded" in dirty or "vault_changed" in dirty:
                self._refresh_asset_combos()
            if "project_loaded" in dirty or "project_changed" in dirty:
                self._sync_vehicle_ui()
                self._rebuild_scene_layers()
                self._sync_prompt_notes_ui()

    def toggle_space_audition(self) -> None:
        """Context-aware Spacebar audition toggle invoked by VTXMainWindow when Sound Design is active."""
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        tab_idx = self.subtabs.currentIndex()
        sd = getattr(self.ctx, "sound_design", None)
        if tab_idx == 0:
            # Foley Synth & Conditioning
            audio = getattr(self.ctx, "audio", None)
            has_sfx = False
            if audio is not None and hasattr(audio, "_oneshots"):
                try:
                    with audio._lock:
                        has_sfx = any(getattr(v, "strip_id", "") == "sfx" for v in audio._oneshots)
                except Exception:
                    has_sfx = False
            if has_sfx:
                self._stop_sfx_preview()
            else:
                self._audition_preset()
        elif tab_idx == 1:
            # Vehicle Designer
            if sd is not None and bool(getattr(sd, "_veh_streams", None)):
                self._stop_vehicle_all()
            else:
                self._play_vehicle_engine()
        elif tab_idx == 2:
            # Scene Ambience Builder
            if sd is not None and bool(getattr(sd, "_scene_active", False)):
                sd.stop_scene()
            else:
                self._audition_scene()
        else:
            # Takes, Pitch Lab & Prompts
            if sd is not None and getattr(sd, "_take_stream", None) is not None:
                sd.stop_take()
            else:
                self._play_take(loop=True)

    def cleanup(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        try:
            self._prompt_save_timer.stop()
        except Exception:
            pass
        for unsub in self._unsubs:
            try:
                unsub()
            except Exception:
                pass
        self._unsubs.clear()

    def closeEvent(self, event: Any) -> None:
        self.cleanup()
        super().closeEvent(event)

    # ------------------------------------------------------------------
    # Shared Helpers
    # ------------------------------------------------------------------
    def _notify(self, message: str, level: str = "info") -> None:
        store = getattr(self.ctx, "store", None)
        if store is not None and hasattr(store, "notify_toast"):
            lvl = {"warning": "warn", "danger": "error", "success": "ok"}.get(level, level)
            store.notify_toast(message, lvl)

    def _stop_sfx_preview(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is not None:
            sd.stop_take()
        audio = getattr(self.ctx, "audio", None)
        if audio is not None and hasattr(audio, "_lock") and hasattr(audio, "_oneshots"):
            try:
                with audio._lock:
                    audio._oneshots = [v for v in audio._oneshots if getattr(v, "strip_id", "") != "sfx"]
            except Exception:
                pass

    def _list_audio_assets(self) -> list[Any]:
        vault = getattr(self.ctx, "vault", None)
        if vault is None:
            return []
        assets = vault.list_assets()
        return [a for a in assets if a.kind == "audio" or a.has_audio]

    def _add_asset_to_timeline(self, asset: Any, preferred_track_id: str = "a3") -> None:
        store = getattr(self.ctx, "store", None)
        if store is None or asset is None:
            return
        proj = store.project
        track = store.get_track(preferred_track_id)
        if track is None or track.kind != "audio":
            audio_tracks = [t for t in proj.tracks if t.kind == "audio"]
            track = audio_tracks[-1] if audio_tracks else store.add_track(name="A3 SFX / Foley", kind="audio")
        start_s = max(0.0, float(getattr(proj, "playhead_s", 0.0)))
        store.add_clip(track.id, asset.id, start_s=start_s)
        self._notify(f"Bounced '{asset.name}' to Vault & {track.name}", "success")

    # ------------------------------------------------------------------
    # Top-Level Layout (4 Clean Sub-Tabs)
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        self.subtabs = QTabWidget()
        self.subtabs.setDocumentMode(True)
        self.subtabs.setStyleSheet(
            f"""
            QTabWidget::pane {{
                border: 1px solid {_c('border', '#243042')};
                border-radius: 8px;
                background: {_c('bg_panel', '#0f141c')};
                padding: 4px;
            }}
            QTabBar::tab {{
                background: {_c('bg_card', '#141b25')};
                color: {_c('text_secondary', '#9fb0c3')};
                border: 1px solid {_c('border', '#243042')};
                border-bottom: none;
                border-top-left-radius: 7px;
                border-top-right-radius: 7px;
                padding: 8px 16px;
                margin-right: 4px;
                font-weight: 600;
                font-size: 12px;
            }}
            QTabBar::tab:selected {{
                background: {_c('bg_panel', '#0f141c')};
                color: #38d9c0;
                border-color: #38d9c0;
            }}
            QTabBar::tab:hover:!selected {{
                color: {_c('text_primary', '#eef7f8')};
            }}
            """
        )

        self.subtabs.addTab(self._build_tab_foley_conditioning(), "1. Foley Synth && Conditioning")
        self.subtabs.addTab(self._build_tab_vehicle(), "2. Vehicle (Phantom A10-D)")
        self.subtabs.addTab(self._build_tab_scene(), "3. Scene Ambience Builder")
        self.subtabs.addTab(self._build_tab_takes_prompts(), "4. Takes, Pitch Lab && Prompts")

        root.addWidget(self.subtabs, 1)

    # ==================================================================
    # SUB-TAB 1: FOLEY & FX SYNTH + AUDIO CONDITIONING
    # ==================================================================
    def _build_tab_foley_conditioning(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(8, 8, 8, 8)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(6)

        # ---- LEFT: 17 Procedural Presets ----
        left_card = SectionCard("Procedural Foley & FX Synth (17 Presets)", accent="#38d9c0")

        # Category Filter Pills
        cat_row = QHBoxLayout()
        cat_row.setSpacing(6)
        self._cat_buttons: dict[str, QPushButton] = {}
        for cat in ("All", "Foley", "Ambience", "Vehicle", "Tonal"):
            btn = QPushButton(cat)
            _style_pill(btn, accent="#38d9c0")
            btn.setChecked(cat == "All")
            btn.clicked.connect(lambda checked, c=cat: self._select_category(c))
            self._cat_buttons[cat] = btn
            cat_row.addWidget(btn)
        cat_row.addStretch(1)
        left_card.add_layout(cat_row)

        # Preset List
        self.preset_list = QListWidget()
        self.preset_list.setAlternatingRowColors(True)
        self.preset_list.setStyleSheet(
            f"""
            QListWidget {{
                background: #0c1017;
                color: {_c('text_primary', '#eef7f8')};
                border: 1px solid {_c('border', '#243042')};
                border-radius: 6px;
                padding: 4px;
                font-size: 13px;
            }}
            QListWidget::item {{
                padding: 7px 10px;
                border-radius: 5px;
                margin: 1px 0px;
            }}
            QListWidget::item:selected {{
                background: #1a3338;
                color: #38d9c0;
                border: 1px solid #38d9c0;
            }}
            """
        )
        self.preset_list.currentItemChanged.connect(self._on_preset_selected)
        self.preset_list.itemDoubleClicked.connect(lambda _: self._audition_preset())
        left_card.add_widget(self.preset_list)

        # Synth Controls Row
        params_row = QHBoxLayout()
        params_row.setSpacing(10)

        col_spin = QGridLayout()
        col_spin.setSpacing(6)
        col_spin.addWidget(QLabel("Duration (s):"), 0, 0)
        self.spn_synth_dur = QDoubleSpinBox()
        self.spn_synth_dur.setRange(0.1, 60.0)
        self.spn_synth_dur.setSingleStep(0.25)
        self.spn_synth_dur.setDecimals(2)
        self.spn_synth_dur.setValue(3.2)
        col_spin.addWidget(self.spn_synth_dur, 0, 1)

        col_spin.addWidget(QLabel("Seed:"), 1, 0)
        seed_row = QHBoxLayout()
        seed_row.setSpacing(4)
        self.spn_synth_seed = QSpinBox()
        self.spn_synth_seed.setRange(0, 999999)
        self.spn_synth_seed.setValue(4242)
        seed_row.addWidget(self.spn_synth_seed, 1)
        btn_reroll_seed = QPushButton("Dice")
        _style_action_btn(btn_reroll_seed, accent="#5aa9ff")
        btn_reroll_seed.clicked.connect(
            lambda: self.spn_synth_seed.setValue(int(np.random.default_rng().integers(1, 999999)))
        )
        seed_row.addWidget(btn_reroll_seed)
        col_spin.addLayout(seed_row, 1, 1)
        params_row.addLayout(col_spin, 1)

        self.dial_synth_intensity = RotaryDial(
            label="Intensity",
            min_val=0.0,
            max_val=1.0,
            default_val=0.65,
            decimals=2,
            accent="#38d9c0",
            size=52,
        )
        params_row.addWidget(self.dial_synth_intensity)

        self.dial_synth_tone = RotaryDial(
            label="Tone",
            min_val=0.0,
            max_val=1.0,
            default_val=0.50,
            decimals=2,
            accent="#f0a830",
            size=52,
        )
        params_row.addWidget(self.dial_synth_tone)
        left_card.add_layout(params_row)

        # Synth Action Buttons
        synth_btns = QHBoxLayout()
        synth_btns.setSpacing(6)
        self.btn_synth_audition = QPushButton("Audition")
        _style_action_btn(self.btn_synth_audition, accent="#38d9c0", filled=True)
        self.btn_synth_audition.clicked.connect(self._audition_preset)
        synth_btns.addWidget(self.btn_synth_audition)

        self.btn_synth_stop = QPushButton("Stop")
        _style_action_btn(self.btn_synth_stop, accent="#ff5c72")
        self.btn_synth_stop.clicked.connect(self._stop_sfx_preview)
        synth_btns.addWidget(self.btn_synth_stop)

        self.btn_synth_vault = QPushButton("Bounce -> Vault")
        _style_action_btn(self.btn_synth_vault, accent="#5aa9ff")
        self.btn_synth_vault.clicked.connect(lambda: self._bounce_preset(add_to_timeline=False))
        synth_btns.addWidget(self.btn_synth_vault)

        self.btn_synth_timeline = QPushButton("Bounce -> Vault && Timeline")
        _style_action_btn(self.btn_synth_timeline, accent="#f0a830", filled=True)
        self.btn_synth_timeline.clicked.connect(lambda: self._bounce_preset(add_to_timeline=True))
        synth_btns.addWidget(self.btn_synth_timeline)
        left_card.add_layout(synth_btns)

        splitter.addWidget(left_card)

        # ---- RIGHT: Audio Conditioning Lab (prepare_audio) ----
        right_card = SectionCard("Audio Conditioning Lab (prepare_audio)", accent="#f0a830")

        asset_row = QHBoxLayout()
        asset_row.setSpacing(6)
        asset_row.addWidget(QLabel("Vault Audio:"))
        self.cmb_cond_asset = QComboBox()
        self.cmb_cond_asset.currentIndexChanged.connect(self._on_cond_asset_changed)
        asset_row.addWidget(self.cmb_cond_asset, 1)
        btn_cond_refresh = QPushButton("Refresh")
        _style_action_btn(btn_cond_refresh, accent="#5aa9ff")
        btn_cond_refresh.clicked.connect(self._refresh_asset_combos)
        asset_row.addWidget(btn_cond_refresh)
        right_card.add_layout(asset_row)

        self.lbl_cond_info = QLabel("Select a vaulted audio asset to condition.")
        self.lbl_cond_info.setStyleSheet(f"color: {_c('text_secondary', '#9fb0c3')}; font-size: 12px;")
        right_card.add_widget(self.lbl_cond_info)

        cond_grid = QGridLayout()
        cond_grid.setSpacing(8)

        # Target Level dB
        self.chk_cond_norm = QCheckBox("Target Level (dB):")
        self.chk_cond_norm.setChecked(True)
        cond_grid.addWidget(self.chk_cond_norm, 0, 0)
        self.spn_cond_target_db = QDoubleSpinBox()
        self.spn_cond_target_db.setRange(-36.0, -0.1)
        self.spn_cond_target_db.setSingleStep(0.5)
        self.spn_cond_target_db.setDecimals(1)
        self.spn_cond_target_db.setSuffix(" dB")
        self.spn_cond_target_db.setValue(-1.0)
        cond_grid.addWidget(self.spn_cond_target_db, 0, 1)

        # High-Pass Hz
        cond_grid.addWidget(QLabel("High-Pass Filter:"), 1, 0)
        self.spn_cond_hp_hz = QDoubleSpinBox()
        self.spn_cond_hp_hz.setRange(0.0, 2000.0)
        self.spn_cond_hp_hz.setSingleStep(10.0)
        self.spn_cond_hp_hz.setDecimals(0)
        self.spn_cond_hp_hz.setSuffix(" Hz")
        self.spn_cond_hp_hz.setValue(80.0)
        cond_grid.addWidget(self.spn_cond_hp_hz, 1, 1)

        # Noise Gate dB (STRICTLY clamped -84..-6 dB)
        self.chk_cond_gate = QCheckBox("Noise Gate (-84..-6 dB):")
        self.chk_cond_gate.setChecked(True)
        cond_grid.addWidget(self.chk_cond_gate, 2, 0)
        self.spn_cond_gate_db = QDoubleSpinBox()
        self.spn_cond_gate_db.setRange(-84.0, -6.0)
        self.spn_cond_gate_db.setSingleStep(1.0)
        self.spn_cond_gate_db.setDecimals(1)
        self.spn_cond_gate_db.setSuffix(" dB")
        self.spn_cond_gate_db.setValue(-48.0)
        cond_grid.addWidget(self.spn_cond_gate_db, 2, 1)

        # Trim Silence
        self.chk_cond_trim = QCheckBox("Trim Leading && Trailing Silence")
        self.chk_cond_trim.setChecked(False)
        cond_grid.addWidget(self.chk_cond_trim, 3, 0, 1, 2)

        # Fade In / Out
        cond_grid.addWidget(QLabel("Fade In (s):"), 4, 0)
        self.spn_cond_fade_in = QDoubleSpinBox()
        self.spn_cond_fade_in.setRange(0.0, 5.0)
        self.spn_cond_fade_in.setSingleStep(0.01)
        self.spn_cond_fade_in.setDecimals(3)
        self.spn_cond_fade_in.setSuffix(" s")
        self.spn_cond_fade_in.setValue(0.010)
        cond_grid.addWidget(self.spn_cond_fade_in, 4, 1)

        cond_grid.addWidget(QLabel("Fade Out (s):"), 5, 0)
        self.spn_cond_fade_out = QDoubleSpinBox()
        self.spn_cond_fade_out.setRange(0.0, 5.0)
        self.spn_cond_fade_out.setSingleStep(0.01)
        self.spn_cond_fade_out.setDecimals(3)
        self.spn_cond_fade_out.setSuffix(" s")
        self.spn_cond_fade_out.setValue(0.020)
        cond_grid.addWidget(self.spn_cond_fade_out, 5, 1)

        # Output Name
        cond_grid.addWidget(QLabel("Save Name:"), 6, 0)
        self.edt_cond_name = QLineEdit()
        self.edt_cond_name.setPlaceholderText("Auto (<asset> Conditioned)")
        cond_grid.addWidget(self.edt_cond_name, 6, 1)

        right_card.add_layout(cond_grid)
        right_card.body_layout.addStretch(1)

        self.lbl_cond_result = QLabel("")
        self.lbl_cond_result.setStyleSheet("color: #38d9c0; font-size: 12px; font-weight: 600;")
        right_card.add_widget(self.lbl_cond_result)

        cond_btns = QHBoxLayout()
        cond_btns.setSpacing(6)
        self.btn_cond_preview = QPushButton("Preview Conditioned")
        _style_action_btn(self.btn_cond_preview, accent="#38d9c0", filled=True)
        self.btn_cond_preview.clicked.connect(self._preview_conditioned)
        cond_btns.addWidget(self.btn_cond_preview)

        btn_cond_stop = QPushButton("Stop")
        _style_action_btn(btn_cond_stop, accent="#ff5c72")
        btn_cond_stop.clicked.connect(self._stop_sfx_preview)
        cond_btns.addWidget(btn_cond_stop)

        self.btn_cond_save = QPushButton("Save Conditioned -> Vault && Timeline")
        _style_action_btn(self.btn_cond_save, accent="#f0a830", filled=True)
        self.btn_cond_save.clicked.connect(self._save_conditioned)
        cond_btns.addWidget(self.btn_cond_save)
        right_card.add_layout(cond_btns)

        splitter.addWidget(right_card)
        splitter.setSizes([560, 440])
        layout.addWidget(splitter, 1)
        return page

    def _select_category(self, category: str) -> None:
        self._active_category = category
        for c, b in self._cat_buttons.items():
            b.blockSignals(True)
            b.setChecked(c == category)
            b.blockSignals(False)
        self._populate_preset_list()

    def _populate_preset_list(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        presets = sd.list_presets() if sd is not None else []
        self.preset_list.clear()
        first_item: QListWidgetItem | None = None
        selected_item: QListWidgetItem | None = None
        for p in presets:
            if self._active_category != "All" and p["category"] != self._active_category:
                continue
            item = QListWidgetItem(f"{p['name']}   [{p['category']}]   ({p['duration']:.2f}s)")
            item.setData(Qt.ItemDataRole.UserRole, p)
            self.preset_list.addItem(item)
            if first_item is None:
                first_item = item
            if p["id"] == self._selected_preset_id:
                selected_item = item
        target = selected_item or first_item
        if target is not None:
            self.preset_list.setCurrentItem(target)

    def _on_preset_selected(self, current: QListWidgetItem | None, _prev: QListWidgetItem | None) -> None:
        if current is None:
            return
        data = current.data(Qt.ItemDataRole.UserRole)
        if not isinstance(data, dict):
            return
        self._selected_preset_id = str(data["id"])
        self.spn_synth_dur.setValue(float(data.get("duration", 3.0)))

    def _audition_preset(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is None or not self._selected_preset_id:
            return
        try:
            self._stop_sfx_preview()
            sd.preview_preset(
                self._selected_preset_id,
                duration_s=float(self.spn_synth_dur.value()),
                intensity=float(self.dial_synth_intensity.value()),
                tone=float(self.dial_synth_tone.value()),
                seed=int(self.spn_synth_seed.value()),
            )
        except Exception as exc:
            self._notify(f"Audition failed: {exc}", "error")

    def _bounce_preset(self, add_to_timeline: bool) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is None or not self._selected_preset_id:
            return
        try:
            asset = sd.bounce_to_vault(
                self._selected_preset_id,
                duration_s=float(self.spn_synth_dur.value()),
                intensity=float(self.dial_synth_intensity.value()),
                tone=float(self.dial_synth_tone.value()),
                seed=int(self.spn_synth_seed.value()),
            )
            if add_to_timeline:
                self._add_asset_to_timeline(asset, preferred_track_id="a3")
            else:
                self._notify(f"Bounced '{asset.name}' to Media Vault", "success")
            self._refresh_asset_combos()
        except Exception as exc:
            self._notify(f"Bounce failed: {exc}", "error")

    def _on_cond_asset_changed(self) -> None:
        aid = self.cmb_cond_asset.currentData()
        vault = getattr(self.ctx, "vault", None)
        asset = vault.get_asset(aid) if (vault and aid) else None
        if asset is None:
            self.lbl_cond_info.setText("No vaulted audio asset selected.")
            return
        self.lbl_cond_info.setText(
            f"Duration: {asset.duration:.2f}s  |  {asset.sample_rate or 48000} Hz  |  "
            f"{asset.channels or 2} ch  |  Source: {asset.source}"
        )

    def _run_condition_pcm(self) -> tuple[np.ndarray, Any] | None:
        aid = self.cmb_cond_asset.currentData()
        if not aid:
            self._notify("Select an audio asset from the vault first.", "warning")
            return None
        audio = getattr(self.ctx, "audio", None)
        vault = getattr(self.ctx, "vault", None)
        if audio is None or vault is None:
            return None
        pcm = audio.get_asset_pcm(aid)
        asset = vault.get_asset(aid)
        if pcm is None or pcm.shape[0] == 0:
            self._notify("Selected asset has no decodable audio.", "warning")
            return None
        gate_db = (
            float(clamp(self.spn_cond_gate_db.value(), -84.0, -6.0))
            if self.chk_cond_gate.isChecked()
            else None
        )
        target_db = float(self.spn_cond_target_db.value()) if self.chk_cond_norm.isChecked() else None
        conditioned = prepare_audio(
            pcm,
            sr=int(getattr(audio, "sr", SAMPLE_RATE)),
            target_db=target_db,
            hp_hz=float(self.spn_cond_hp_hz.value()),
            gate_thresh_db=gate_db,
            trim_silence=bool(self.chk_cond_trim.isChecked()),
            fade_in_s=float(self.spn_cond_fade_in.value()),
            fade_out_s=float(self.spn_cond_fade_out.value()),
        )
        peak = float(np.max(np.abs(conditioned))) if conditioned.shape[0] > 0 else 0.0
        peak_db = 20.0 * math.log10(max(peak, 1e-6))
        dur_s = conditioned.shape[0] / float(getattr(audio, "sr", SAMPLE_RATE))
        self.lbl_cond_result.setText(f"Conditioned: {dur_s:.2f}s  |  Peak: {peak_db:.1f} dBFS")
        return conditioned, asset

    def _preview_conditioned(self) -> None:
        res = self._run_condition_pcm()
        if res is None:
            return
        conditioned, _asset = res
        self._stop_sfx_preview()
        self.ctx.audio.queue_oneshot("sfx", conditioned, gain=1.0)

    def _save_conditioned(self) -> None:
        res = self._run_condition_pcm()
        if res is None:
            return
        conditioned, orig = res
        custom_name = self.edt_cond_name.text().strip()
        base = Path(getattr(orig, "name", "Audio")).stem if orig is not None else "Audio"
        out_name = custom_name or f"{base} (Conditioned)"
        sr = int(getattr(self.ctx.audio, "sr", SAMPLE_RATE))
        asset = self.ctx.store.import_audio_array(
            conditioned, sr=sr, name=out_name, source="take", tags=["conditioned"]
        )
        self._add_asset_to_timeline(asset, preferred_track_id="a1")
        self._refresh_asset_combos()

    # ==================================================================
    # SUB-TAB 2: VEHICLE (PHANTOM A10-D)
    # ==================================================================
    def _build_tab_vehicle(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        # Top Bar: 6 Design Presets + Macros + Engine Transport
        top_card = SectionCard("Phantom A10-D Master Deck & 6 Design Presets", accent="#38d9c0")

        # 6 Design Preset Buttons
        preset_row = QHBoxLayout()
        preset_row.setSpacing(6)
        lbl_des = QLabel("Designs:")
        lbl_des.setStyleSheet(f"color: {_c('text_secondary', '#9fb0c3')}; font-weight: 600;")
        preset_row.addWidget(lbl_des)

        self._design_buttons: list[QPushButton] = []
        sd = getattr(self.ctx, "sound_design", None)
        designs = sd.get_vehicle_designs() if sd is not None else []
        for design in designs:
            dname = str(design.get("name", "Design"))
            btn = QPushButton(dname.replace("&", "&&"))
            _style_action_btn(btn, accent="#38d9c0")
            btn.clicked.connect(lambda _c=False, dn=dname: self._apply_vehicle_design_all(dn))
            self._design_buttons.append(btn)
            preset_row.addWidget(btn)
        preset_row.addStretch(1)
        top_card.add_layout(preset_row)

        # Live RPM / Thrust / Master + Cockpit LP + Transport & Bounce
        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(14)

        self.dial_veh_rpm = RotaryDial(
            label="RPM",
            min_val=0.2,
            max_val=1.0,
            default_val=0.7,
            unit="",
            decimals=2,
            accent="#38d9c0",
            size=58,
        )
        self.dial_veh_rpm.valueChanged.connect(lambda v: self._on_veh_macro_changed(rpm=v))
        ctrl_row.addWidget(self.dial_veh_rpm)

        self.dial_veh_thrust = RotaryDial(
            label="Thrust",
            min_val=0.0,
            max_val=1.0,
            default_val=0.7,
            unit="",
            decimals=2,
            accent="#f0a830",
            size=58,
        )
        self.dial_veh_thrust.valueChanged.connect(lambda v: self._on_veh_macro_changed(thrust=v))
        ctrl_row.addWidget(self.dial_veh_thrust)

        self.dial_veh_master = RotaryDial(
            label="Master",
            min_val=0.0,
            max_val=2.5,
            default_val=1.0,
            unit="x",
            decimals=2,
            accent="#5aa9ff",
            size=54,
        )
        self.dial_veh_master.valueChanged.connect(lambda v: self._on_veh_macro_changed(master=v))
        ctrl_row.addWidget(self.dial_veh_master)

        self.btn_cockpit_lp = QPushButton("Cockpit LP (1.4 kHz)")
        _style_pill(self.btn_cockpit_lp, accent="#f0a830")
        self.btn_cockpit_lp.toggled.connect(lambda chk: self._on_veh_macro_changed(cockpit_lp=chk))
        ctrl_row.addWidget(self.btn_cockpit_lp)

        ctrl_row.addStretch(1)

        btn_play_eng = QPushButton("Play Engine")
        _style_action_btn(btn_play_eng, accent="#38d9c0", filled=True)
        btn_play_eng.clicked.connect(self._play_vehicle_engine)
        ctrl_row.addWidget(btn_play_eng)

        btn_stop_eng = QPushButton("Stop")
        _style_action_btn(btn_stop_eng, accent="#ff5c72")
        btn_stop_eng.clicked.connect(self._stop_vehicle_all)
        ctrl_row.addWidget(btn_stop_eng)

        btn_auto_bal = QPushButton("Auto-Balance Loudness")
        _style_action_btn(btn_auto_bal, accent="#5aa9ff")
        btn_auto_bal.clicked.connect(self._auto_balance_vehicle)
        ctrl_row.addWidget(btn_auto_bal)

        btn_bounce_eng = QPushButton("Bounce 48kHz -> Vault && Timeline")
        _style_action_btn(btn_bounce_eng, accent="#f0a830", filled=True)
        btn_bounce_eng.clicked.connect(self._bounce_vehicle_engine)
        ctrl_row.addWidget(btn_bounce_eng)

        top_card.add_layout(ctrl_row)
        layout.addWidget(top_card)

        # Flight Telemetry Replay Card (10 segments at 10 Hz)
        flight_card = SectionCard("10 Hz Flight Telemetry Replay (10 Authentic Segments)", accent="#f0a830")
        f_row = QHBoxLayout()
        f_row.setSpacing(8)
        f_row.addWidget(QLabel("Flight Segment:"))
        self.cmb_flight = QComboBox()
        if sd is not None:
            for key in sd.get_flight_clips():
                rows = sd.flight_data.get(key, [])
                dur_s = len(rows) * 0.1
                pretty = FLIGHT_CLIP_LABELS.get(key, key)
                self.cmb_flight.addItem(f"{pretty} ({key}) — {dur_s:.1f}s @ 10Hz", key)
        f_row.addWidget(self.cmb_flight, 1)

        btn_play_flight = QPushButton("Play Flight Replay")
        _style_action_btn(btn_play_flight, accent="#38d9c0", filled=True)
        btn_play_flight.clicked.connect(self._play_flight_replay)
        f_row.addWidget(btn_play_flight)

        btn_stop_flight = QPushButton("Stop Flight")
        _style_action_btn(btn_stop_flight, accent="#ff5c72")
        btn_stop_flight.clicked.connect(lambda: self.ctx.sound_design.stop_flight())
        f_row.addWidget(btn_stop_flight)

        btn_bounce_flight = QPushButton("Bounce Flight -> Vault && Timeline")
        _style_action_btn(btn_bounce_flight, accent="#f0a830", filled=True)
        btn_bounce_flight.clicked.connect(self._bounce_flight_replay)
        f_row.addWidget(btn_bounce_flight)

        flight_card.add_layout(f_row)
        layout.addWidget(flight_card)

        # 12-Part Tuning Grid (Scrollable)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        grid_host = QWidget()
        self._veh_grid = QGridLayout(grid_host)
        self._veh_grid.setContentsMargins(2, 2, 2, 2)
        self._veh_grid.setSpacing(8)

        parts = sd.get_vehicle_parts() if sd is not None else []
        for idx, part in enumerate(parts):
            pid = str(part["id"])
            params = sd.get_part_params(pid) if sd is not None else {}
            card = _VehiclePartCard(part, params)
            card.paramChanged.connect(self._on_part_param_changed)
            card.testClicked.connect(self._on_part_test_clicked)
            card.bounceClicked.connect(self._on_part_bounce_clicked)
            self._part_cards[pid] = card
            self._veh_grid.addWidget(card, idx // 4, idx % 4)

        scroll.setWidget(grid_host)
        layout.addWidget(scroll, 1)
        return page

    def _apply_vehicle_design_all(self, design_name: str) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is None:
            return
        design = next((d for d in sd.get_vehicle_designs() if d.get("name") == design_name), None)
        if design is None:
            return
        vs = sd._ensure_vehicle_state()
        for part in sd.get_vehicle_parts():
            pid = str(part["id"])
            if pid in vs["parts"]:
                vs["parts"][pid]["rough"] = False
                vs["parts"][pid].update(design)
                if pid in self._part_cards:
                    self._part_cards[pid].sync_params(vs["parts"][pid])
        sd._commit(f"Vehicle design {design_name}", push_undo=True, undo_key=f"veh:design:{design_name}")
        self._notify(f"Applied Phantom A10-D design: {design_name}", "info")

    def _on_veh_macro_changed(
        self,
        rpm: float | None = None,
        thrust: float | None = None,
        master: float | None = None,
        cockpit_lp: bool | None = None,
    ) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is None:
            return
        sd.set_vehicle_macro(rpm=rpm, thrust=thrust, master=master, cockpit_lp=cockpit_lp)
        if cockpit_lp is not None and getattr(self.ctx, "audio", None) is not None:
            self.ctx.audio.sync_from_project()

    def _on_part_param_changed(self, part_id: str, key: str, val: Any) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is not None:
            sd.set_part_param(part_id, key, val)
            if key == "muted" and bool(val):
                sd.stop_part(part_id)

    def _on_part_test_clicked(self, part_id: str) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is None:
            return
        params = sd.get_part_params(part_id)
        if params.get("muted", False):
            self._notify(f"Part '{part_id}' is muted — unmute to audition.", "warning")
            return
        sd.play_part(part_id)

    def _on_part_bounce_clicked(self, part_id: str) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is None:
            return
        try:
            asset = sd.bounce_vehicle_to_vault(part_id=part_id)
            self._add_asset_to_timeline(asset, preferred_track_id="a3")
            self._refresh_asset_combos()
        except Exception as exc:
            self._notify(f"Vehicle bounce failed: {exc}", "error")

    def _play_vehicle_engine(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is None:
            return
        sd.stop_all_vehicle()
        started = 0
        for part in sd.get_vehicle_parts():
            if part.get("kind") == "loop":
                pid = str(part["id"])
                params = sd.get_part_params(pid)
                if not params.get("muted", False) and float(params.get("volume", 1.0)) > 0.01:
                    sd.play_part(pid)
                    started += 1
        if started == 0:
            sd.play_part("fans")

    def _stop_vehicle_all(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is not None:
            sd.stop_all_vehicle()

    def _auto_balance_vehicle(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is None:
            return
        try:
            sd.auto_balance_vehicle()
            for pid, card in self._part_cards.items():
                card.sync_params(sd.get_part_params(pid))
            self._notify("Phantom A10-D 12-part loudness auto-balanced (48 kHz).", "success")
        except Exception as exc:
            self._notify(f"Auto-balance failed: {exc}", "error")

    def _bounce_vehicle_engine(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is None:
            return
        try:
            dur_s = 6.0
            sr = int(getattr(sd, "sr", SAMPLE_RATE))
            loop_parts = [
                p for p in sd.get_vehicle_parts()
                if p.get("kind") == "loop" and not sd.get_part_params(p["id"]).get("muted", False)
            ]
            if not loop_parts:
                asset = sd.bounce_vehicle_to_vault(part_id="fans", duration_s=dur_s)
            else:
                mix: np.ndarray | None = None
                for p in loop_parts:
                    seg = sd.synthesize_vehicle_part(p["id"], duration_s=dur_s)
                    if mix is None:
                        mix = seg.copy()
                    else:
                        n = min(mix.shape[0], seg.shape[0])
                        mix[:n] += seg[:n]
                assert mix is not None
                peak = float(np.max(np.abs(mix))) if mix.shape[0] > 0 else 0.0
                if peak > 0.98:
                    mix *= np.float32(0.95 / peak)
                asset = self.ctx.store.import_audio_array(
                    mix,
                    sr=sr,
                    name="Phantom A10-D Engine Mix (48kHz)",
                    source="vehicle",
                    tags=["vehicle", "engine", "48khz"],
                )
            self._add_asset_to_timeline(asset, preferred_track_id="a3")
            self._refresh_asset_combos()
        except Exception as exc:
            self._notify(f"Engine bounce failed: {exc}", "error")

    def _play_flight_replay(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        key = self.cmb_flight.currentData()
        if sd is None or not key:
            return
        try:
            sd.play_flight_clip(str(key))
        except Exception as exc:
            self._notify(f"Flight replay failed: {exc}", "error")

    def _bounce_flight_replay(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        key = self.cmb_flight.currentData()
        if sd is None or not key:
            return
        try:
            asset = sd.bounce_vehicle_to_vault(flight_clip=str(key))
            self._add_asset_to_timeline(asset, preferred_track_id="a3")
            self._refresh_asset_combos()
        except Exception as exc:
            self._notify(f"Flight bounce failed: {exc}", "error")

    def _sync_vehicle_ui(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is None:
            return
        vs = sd._ensure_vehicle_state()
        self.dial_veh_rpm.setValue(float(vs.get("rpm", 0.7)), block_signal=True)
        self.dial_veh_thrust.setValue(float(vs.get("thrust", 0.7)), block_signal=True)
        self.dial_veh_master.setValue(float(vs.get("master", 1.0)), block_signal=True)
        self.btn_cockpit_lp.blockSignals(True)
        self.btn_cockpit_lp.setChecked(bool(vs.get("cockpit_lp", False)))
        self.btn_cockpit_lp.blockSignals(False)
        for pid, card in self._part_cards.items():
            card.sync_params(sd.get_part_params(pid))

    # ==================================================================
    # SUB-TAB 3: SCENE AMBIENCE BUILDER
    # ==================================================================
    def _build_tab_scene(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        # Top Scene Transport & Global Settings
        top_card = SectionCard("Scene Ambience Builder", accent="#4fd18b")

        r1 = QHBoxLayout()
        r1.setSpacing(8)
        r1.addWidget(QLabel("Scene Name:"))
        self.edt_scene_name = QLineEdit("Hangar Night")
        self.edt_scene_name.editingFinished.connect(lambda: self._on_scene_meta_changed("name"))
        r1.addWidget(self.edt_scene_name, 1)

        r1.addWidget(QLabel("Duration:"))
        self.spn_scene_dur = QDoubleSpinBox()
        self.spn_scene_dur.setRange(1.0, 180.0)
        self.spn_scene_dur.setSingleStep(1.0)
        self.spn_scene_dur.setSuffix(" s")
        self.spn_scene_dur.setValue(12.0)
        self.spn_scene_dur.valueChanged.connect(lambda _v=0.0: self._on_scene_meta_changed("duration_s"))
        r1.addWidget(self.spn_scene_dur)

        r1.addWidget(QLabel("Crossfade:"))
        self.spn_scene_xfade = QDoubleSpinBox()
        self.spn_scene_xfade.setRange(0.0, 10.0)
        self.spn_scene_xfade.setSingleStep(0.25)
        self.spn_scene_xfade.setSuffix(" s")
        self.spn_scene_xfade.setValue(1.5)
        self.spn_scene_xfade.valueChanged.connect(lambda _v=0.0: self._on_scene_meta_changed("crossfade_s"))
        r1.addWidget(self.spn_scene_xfade)

        r1.addWidget(QLabel("Level:"))
        self.spn_scene_level = QDoubleSpinBox()
        self.spn_scene_level.setRange(-36.0, 12.0)
        self.spn_scene_level.setSingleStep(0.5)
        self.spn_scene_level.setSuffix(" dB")
        self.spn_scene_level.setValue(0.0)
        self.spn_scene_level.valueChanged.connect(lambda _v=0.0: self._on_scene_meta_changed("level_db"))
        r1.addWidget(self.spn_scene_level)

        btn_reroll = QPushButton("Reroll Seed")
        _style_action_btn(btn_reroll, accent="#5aa9ff")
        btn_reroll.clicked.connect(self._reroll_scene_seed)
        r1.addWidget(btn_reroll)
        top_card.add_layout(r1)

        # Row 2: Add from Vault / Add Procedural Bed + Transport
        r2 = QHBoxLayout()
        r2.setSpacing(8)

        self.cmb_scene_vault_asset = QComboBox()
        self.cmb_scene_vault_asset.setMinimumWidth(180)
        r2.addWidget(self.cmb_scene_vault_asset, 1)

        btn_add_vault = QPushButton("+ Add Layer from Vault")
        _style_action_btn(btn_add_vault, accent="#4fd18b")
        btn_add_vault.clicked.connect(self._add_scene_layer_from_vault)
        r2.addWidget(btn_add_vault)

        self.cmb_scene_proc = QComboBox()
        sd = getattr(self.ctx, "sound_design", None)
        if sd is not None:
            for p in sd.list_presets():
                if p["category"] in ("Ambience", "Vehicle", "Tonal", "Foley"):
                    self.cmb_scene_proc.addItem(f"{p['name']} ({p['category']})", p["id"])
        r2.addWidget(self.cmb_scene_proc, 1)

        btn_add_proc = QPushButton("+ Add Procedural Bed")
        _style_action_btn(btn_add_proc, accent="#38d9c0")
        btn_add_proc.clicked.connect(self._add_scene_procedural_bed)
        r2.addWidget(btn_add_proc)

        top_card.add_layout(r2)

        r3 = QHBoxLayout()
        r3.setSpacing(8)
        self.lbl_scene_seed = QLabel("Seed: 4242")
        self.lbl_scene_seed.setStyleSheet(f"color: {_c('text_secondary', '#9fb0c3')}; font-size: 12px;")
        r3.addWidget(self.lbl_scene_seed)
        r3.addStretch(1)

        btn_aud_scene = QPushButton("Audition Scene")
        _style_action_btn(btn_aud_scene, accent="#4fd18b", filled=True)
        btn_aud_scene.clicked.connect(self._audition_scene)
        r3.addWidget(btn_aud_scene)

        btn_stop_scene = QPushButton("Stop")
        _style_action_btn(btn_stop_scene, accent="#ff5c72")
        btn_stop_scene.clicked.connect(lambda: self.ctx.sound_design.stop_scene())
        r3.addWidget(btn_stop_scene)

        btn_bounce_scene = QPushButton("Bounce Scene -> Vault && Timeline")
        _style_action_btn(btn_bounce_scene, accent="#f0a830", filled=True)
        btn_bounce_scene.clicked.connect(self._bounce_scene)
        r3.addWidget(btn_bounce_scene)
        top_card.add_layout(r3)

        layout.addWidget(top_card)

        # Scrollable Layer List
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scene_layers_host = QWidget()
        self._scene_layers_layout = QVBoxLayout(self._scene_layers_host)
        self._scene_layers_layout.setContentsMargins(2, 2, 2, 2)
        self._scene_layers_layout.setSpacing(8)
        self._scene_layers_layout.addStretch(1)
        scroll.setWidget(self._scene_layers_host)
        layout.addWidget(scroll, 1)
        return page

    def _on_scene_meta_changed(self, field: str = "meta") -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is None:
            return
        sc = sd._ensure_scene_state()
        sc["name"] = self.edt_scene_name.text().strip() or "Ambience Scene"
        sc["duration_s"] = float(self.spn_scene_dur.value())
        sc["crossfade_s"] = float(self.spn_scene_xfade.value())
        sc["level_db"] = float(self.spn_scene_level.value())
        sd._commit("Update scene settings", push_undo=True, undo_key=f"scene:meta:{field}")

    def _reroll_scene_seed(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is None:
            return
        new_seed = sd.reroll_scene_seed()
        self.lbl_scene_seed.setText(f"Seed: {new_seed}")

    def _add_scene_layer_from_vault(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        aid = self.cmb_scene_vault_asset.currentData()
        if sd is None or not aid:
            self._notify("Import or bounce an audio asset first to add it as a scene layer.", "warning")
            return
        sd.add_scene_layer(str(aid), mode="loop")
        self._rebuild_scene_layers()

    def _add_scene_procedural_bed(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        pid = self.cmb_scene_proc.currentData()
        if sd is None or not pid:
            return
        try:
            asset = sd.bounce_to_vault(str(pid))
            sd.add_scene_layer(asset.id, mode="loop")
            self._refresh_asset_combos()
            self._rebuild_scene_layers()
            self._notify(f"Added procedural bed '{asset.name}' to scene.", "success")
        except Exception as exc:
            self._notify(f"Failed to add procedural bed: {exc}", "error")

    def _rebuild_scene_layers(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is None:
            return
        sc = sd._ensure_scene_state()

        name_txt = str(sc.get("name", "Hangar Night"))
        if not self.edt_scene_name.hasFocus() and self.edt_scene_name.text() != name_txt:
            self.edt_scene_name.blockSignals(True)
            self.edt_scene_name.setText(name_txt)
            self.edt_scene_name.blockSignals(False)

        dur_val = float(sc.get("duration_s", 12.0))
        if abs(self.spn_scene_dur.value() - dur_val) > 1e-4:
            self.spn_scene_dur.blockSignals(True)
            self.spn_scene_dur.setValue(dur_val)
            self.spn_scene_dur.blockSignals(False)

        xf_val = float(sc.get("crossfade_s", 1.5))
        if abs(self.spn_scene_xfade.value() - xf_val) > 1e-4:
            self.spn_scene_xfade.blockSignals(True)
            self.spn_scene_xfade.setValue(xf_val)
            self.spn_scene_xfade.blockSignals(False)

        lvl_val = float(sc.get("level_db", 0.0))
        if abs(self.spn_scene_level.value() - lvl_val) > 1e-4:
            self.spn_scene_level.blockSignals(True)
            self.spn_scene_level.setValue(lvl_val)
            self.spn_scene_level.blockSignals(False)

        self.lbl_scene_seed.setText(f"Seed: {sc.get('seed', 4242)}")

        layers = list(sc.get("layers", []) or [])
        new_ids = [str(l.get("id", "")) for l in layers]
        cur_ids = [c.layer_id for c in self._scene_cards]

        # Fast path: identical layer list -> sync all cards in-place (NEVER destroy active widgets!)
        if new_ids == cur_ids and (bool(layers) == (self._scene_empty_label is None)):
            for layer in layers:
                lid = str(layer.get("id", ""))
                card = self._scene_cards_by_id.get(lid)
                if card is not None:
                    card.sync_from_layer(layer)
            return

        # Structural reconciliation: preserve surviving _SceneLayerCard instances by layer_id
        new_id_set = set(new_ids)
        for old_lid in list(self._scene_cards_by_id.keys()):
            if old_lid not in new_id_set:
                old_card = self._scene_cards_by_id.pop(old_lid)
                old_card.setParent(None)
                old_card.deleteLater()

        # Detach items from layout WITHOUT deleting surviving cards
        while self._scene_layers_layout.count() > 0:
            item = self._scene_layers_layout.takeAt(0)
            w = item.widget()
            if w is not None and w is self._scene_empty_label:
                w.setParent(None)
                w.deleteLater()
                self._scene_empty_label = None

        self._scene_cards.clear()
        if not layers:
            empty = QLabel("No ambience layers yet. Use '+ Add Layer from Vault' or '+ Add Procedural Bed' above.")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setStyleSheet(f"color: {_c('text_secondary', '#9fb0c3')}; padding: 28px; font-size: 13px;")
            self._scene_empty_label = empty
            self._scene_layers_layout.addWidget(empty)
        else:
            for layer in layers:
                lid = str(layer.get("id", ""))
                card = self._scene_cards_by_id.get(lid)
                if card is None:
                    card = _SceneLayerCard(layer)
                    card.layerUpdated.connect(self._on_scene_layer_updated)
                    card.layerRemoved.connect(self._on_scene_layer_removed)
                    self._scene_cards_by_id[lid] = card
                else:
                    card.sync_from_layer(layer)
                self._scene_cards.append(card)
                self._scene_layers_layout.addWidget(card)
        self._scene_layers_layout.addStretch(1)

    def _on_scene_layer_updated(self, layer_id: str, fields: dict[str, Any]) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is not None:
            sd.update_scene_layer(layer_id, **fields)

    def _on_scene_layer_removed(self, layer_id: str) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is not None:
            sd.remove_scene_layer(layer_id)
            self._rebuild_scene_layers()

    def _audition_scene(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is None:
            return
        sc = sd._ensure_scene_state()
        if not sc.get("layers"):
            self._notify("Add at least one layer before auditioning the scene.", "warning")
            return
        sd.play_scene(duration_s=float(self.spn_scene_dur.value()))

    def _bounce_scene(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        if sd is None:
            return
        sc = sd._ensure_scene_state()
        if not sc.get("layers"):
            self._notify("Add at least one layer before bouncing the scene.", "warning")
            return
        try:
            asset = sd.bounce_scene_to_vault(duration_s=float(self.spn_scene_dur.value()))
            self._add_asset_to_timeline(asset, preferred_track_id="a3")
            self._refresh_asset_combos()
        except Exception as exc:
            self._notify(f"Scene bounce failed: {exc}", "error")

    # ==================================================================
    # SUB-TAB 4: TAKES, PITCH LAB & PROMPT NOTEBOOK
    # ==================================================================
    def _build_tab_takes_prompts(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setHandleWidth(6)

        # ---- TOP: Takes & YIN Pitch Lab ----
        takes_card = SectionCard("Takes Editor & YIN Pitch Lab", accent="#d084ff")

        # Selector + Import Take
        sel_row = QHBoxLayout()
        sel_row.setSpacing(8)
        sel_row.addWidget(QLabel("Take / Audio:"))
        self.cmb_take_asset = QComboBox()
        self.cmb_take_asset.currentIndexChanged.connect(self._on_take_asset_changed)
        sel_row.addWidget(self.cmb_take_asset, 1)

        btn_import_take = QPushButton("+ Import Take")
        _style_action_btn(btn_import_take, accent="#d084ff", filled=True)
        btn_import_take.clicked.connect(self._import_take_file)
        sel_row.addWidget(btn_import_take)
        takes_card.add_layout(sel_row)

        # Interactive WaveformCanvas (Trim & Loop Bounds)
        self.take_waveform = WaveformCanvas()
        self.take_waveform.setMinimumHeight(110)
        self.take_waveform.setMaximumHeight(160)
        self.take_waveform.trimChanged.connect(self._on_waveform_trim_changed)
        self.take_waveform.loopChanged.connect(self._on_waveform_loop_changed)
        self.take_waveform.seekRequested.connect(self._on_waveform_seek)
        takes_card.add_widget(self.take_waveform)

        # Trim / Loop Spinboxes + Transport + Normalize + Pitch + Save
        bounds_row = QHBoxLayout()
        bounds_row.setSpacing(8)

        bounds_row.addWidget(QLabel("Trim In:"))
        self.spn_trim_in = QDoubleSpinBox()
        self.spn_trim_in.setRange(0.0, 3600.0)
        self.spn_trim_in.setDecimals(3)
        self.spn_trim_in.setSingleStep(0.05)
        self.spn_trim_in.setSuffix("s")
        self.spn_trim_in.valueChanged.connect(self._on_spin_bounds_changed)
        bounds_row.addWidget(self.spn_trim_in)

        bounds_row.addWidget(QLabel("Trim Out:"))
        self.spn_trim_out = QDoubleSpinBox()
        self.spn_trim_out.setRange(0.02, 3600.0)
        self.spn_trim_out.setDecimals(3)
        self.spn_trim_out.setSingleStep(0.05)
        self.spn_trim_out.setSuffix("s")
        self.spn_trim_out.valueChanged.connect(self._on_spin_bounds_changed)
        bounds_row.addWidget(self.spn_trim_out)

        bounds_row.addWidget(QLabel("Loop In:"))
        self.spn_loop_in = QDoubleSpinBox()
        self.spn_loop_in.setRange(0.0, 3600.0)
        self.spn_loop_in.setDecimals(3)
        self.spn_loop_in.setSingleStep(0.05)
        self.spn_loop_in.setSuffix("s")
        self.spn_loop_in.valueChanged.connect(self._on_spin_bounds_changed)
        bounds_row.addWidget(self.spn_loop_in)

        bounds_row.addWidget(QLabel("Loop Out:"))
        self.spn_loop_out = QDoubleSpinBox()
        self.spn_loop_out.setRange(0.02, 3600.0)
        self.spn_loop_out.setDecimals(3)
        self.spn_loop_out.setSingleStep(0.05)
        self.spn_loop_out.setSuffix("s")
        self.spn_loop_out.valueChanged.connect(self._on_spin_bounds_changed)
        bounds_row.addWidget(self.spn_loop_out)

        self.chk_take_norm = QCheckBox("Normalize (-1 dB)")
        self.chk_take_norm.setChecked(True)
        bounds_row.addWidget(self.chk_take_norm)

        bounds_row.addWidget(QLabel("Range:"))
        self.cmb_take_range = QComboBox()
        self.cmb_take_range.addItem("Trim Range", "trim")
        self.cmb_take_range.addItem("Loop Range", "loop")
        self.cmb_take_range.setToolTip("Choose whether Normalize Preview & Save Edited Take export the Trim or Loop bounds")
        bounds_row.addWidget(self.cmb_take_range)

        bounds_row.addStretch(1)
        takes_card.add_layout(bounds_row)

        act_row = QHBoxLayout()
        act_row.setSpacing(6)

        btn_play_loop = QPushButton("Play Loop")
        _style_action_btn(btn_play_loop, accent="#38d9c0", filled=True)
        btn_play_loop.clicked.connect(lambda: self._play_take(loop=True))
        act_row.addWidget(btn_play_loop)

        btn_play_once = QPushButton("Play Trim")
        _style_action_btn(btn_play_once, accent="#5aa9ff")
        btn_play_once.clicked.connect(lambda: self._play_take(loop=False))
        act_row.addWidget(btn_play_once)

        btn_stop_take = QPushButton("Stop")
        _style_action_btn(btn_stop_take, accent="#ff5c72")
        btn_stop_take.clicked.connect(lambda: self.ctx.sound_design.stop_take())
        act_row.addWidget(btn_stop_take)

        btn_norm_preview = QPushButton("Normalize")
        _style_action_btn(btn_norm_preview, accent="#4fd18b")
        btn_norm_preview.setToolTip("Preview normalized trim range")
        btn_norm_preview.clicked.connect(self._preview_normalized_take)
        act_row.addWidget(btn_norm_preview)

        btn_yin = QPushButton("Analyze YIN Pitch")
        _style_action_btn(btn_yin, accent="#d084ff", filled=True)
        btn_yin.clicked.connect(self._analyze_take_pitch)
        act_row.addWidget(btn_yin)

        act_row.addStretch(1)

        btn_save_take = QPushButton("Save Edited Take -> Vault && Timeline")
        _style_action_btn(btn_save_take, accent="#f0a830", filled=True)
        btn_save_take.clicked.connect(self._save_edited_take)
        act_row.addWidget(btn_save_take)
        takes_card.add_layout(act_row)

        # YIN Pitch Summary + Detected Note Segments Table
        self.lbl_pitch_summary = QLabel("YIN Pitch: click 'Analyze YIN Pitch' to detect dominant note, Hz, cents & segments.")
        self.lbl_pitch_summary.setStyleSheet(
            "color: #d084ff; font-weight: 700; font-size: 12px; padding: 2px 0px;"
        )
        takes_card.add_widget(self.lbl_pitch_summary)

        self.tbl_pitch_notes = QTableWidget(0, 5)
        self.tbl_pitch_notes.setHorizontalHeaderLabels(["Note", "Hz", "Start (s)", "End (s)", "Duration (s)"])
        self.tbl_pitch_notes.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.tbl_pitch_notes.verticalHeader().setVisible(False)
        self.tbl_pitch_notes.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tbl_pitch_notes.setMaximumHeight(130)
        self.tbl_pitch_notes.setStyleSheet(
            f"""
            QTableWidget {{
                background: #0c1017;
                color: {_c('text_primary', '#eef7f8')};
                gridline-color: {_c('border', '#243042')};
                border: 1px solid {_c('border', '#243042')};
                border-radius: 6px;
                font-size: 12px;
            }}
            QHeaderView::section {{
                background: #141b25;
                color: {_c('text_secondary', '#9fb0c3')};
                border: none;
                padding: 4px;
                font-weight: 600;
            }}
            """
        )
        takes_card.add_widget(self.tbl_pitch_notes)

        splitter.addWidget(takes_card)

        # ---- BOTTOM: Firefly / Production Prompt Notebook ----
        prompt_card = SectionCard("Firefly / Production Prompt Notebook", accent="#5aa9ff")

        pr_row = QHBoxLayout()
        pr_row.setSpacing(8)
        pr_row.addWidget(QLabel("Authentic Preset:"))
        self.cmb_prompt_preset = QComboBox()
        sd = getattr(self.ctx, "sound_design", None)
        prompts = getattr(sd, "prompts", []) if sd is not None else []
        for pr in prompts:
            title = str(pr.get("title", pr.get("part", "Prompt")))
            text = str(pr.get("text", ""))
            self.cmb_prompt_preset.addItem(title, text)
        pr_row.addWidget(self.cmb_prompt_preset, 1)

        btn_insert_prompt = QPushButton("Insert Preset")
        _style_action_btn(btn_insert_prompt, accent="#5aa9ff")
        btn_insert_prompt.clicked.connect(self._insert_prompt_preset)
        pr_row.addWidget(btn_insert_prompt)

        btn_copy_prompt = QPushButton("Copy Notes")
        _style_action_btn(btn_copy_prompt, accent="#38d9c0")
        btn_copy_prompt.clicked.connect(self._copy_prompt_notes)
        pr_row.addWidget(btn_copy_prompt)
        prompt_card.add_layout(pr_row)

        self.txt_prompt_notes = QPlainTextEdit()
        self.txt_prompt_notes.setPlaceholderText(
            "Write Firefly sound generation prompts, cue notes, or ADR directions here (persisted automatically in project.prompt_notes)..."
        )
        self.txt_prompt_notes.setMinimumHeight(90)
        self.txt_prompt_notes.setStyleSheet(
            f"""
            QPlainTextEdit {{
                background: #0c1017;
                color: {_c('text_primary', '#eef7f8')};
                border: 1px solid {_c('border', '#243042')};
                border-radius: 6px;
                padding: 8px;
                font-size: 13px;
            }}
            """
        )
        self.txt_prompt_notes.textChanged.connect(self._on_prompt_notes_edited)
        prompt_card.add_widget(self.txt_prompt_notes)

        splitter.addWidget(prompt_card)
        splitter.setSizes([480, 200])
        layout.addWidget(splitter, 1)
        return page

    def _import_take_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Import Audio Take",
            "",
            "Audio Files (*.wav *.mp3 *.flac *.ogg *.m4a *.aac *.opus);;All Files (*.*)",
        )
        if not path:
            return
        try:
            asset = self.ctx.store.import_media_file(path, source="take", tags=["take"])
            proj = self.ctx.store.project
            if asset.id not in proj.takes_asset_ids:
                proj.takes_asset_ids.append(asset.id)
                self.ctx.store.commit("Import take", push_undo=True)
            self._refresh_asset_combos(select_take_id=asset.id)
            self._notify(f"Imported take '{asset.name}' into Vault.", "success")
        except Exception as exc:
            self._notify(f"Import take failed: {exc}", "error")

    def _on_take_asset_changed(self) -> None:
        aid = self.cmb_take_asset.currentData()
        vault = getattr(self.ctx, "vault", None)
        asset = vault.get_asset(aid) if (vault and aid) else None
        if asset is None:
            self._take_duration_s = 0.0
            self.take_waveform.set_peaks([], 0.0)
            return

        dur = max(0.05, float(asset.duration or 0.0))
        peaks = vault.get_peaks(asset.id) if hasattr(vault, "get_peaks") else []
        if not peaks and getattr(self.ctx, "audio", None) is not None:
            pcm = self.ctx.audio.get_asset_pcm(asset.id)
            if pcm is not None and pcm.shape[0] > 0:
                dur = pcm.shape[0] / float(getattr(self.ctx.audio, "sr", SAMPLE_RATE))
                peaks = compute_waveform_peaks(pcm)

        self._take_duration_s = dur
        self._updating_take_bounds = True
        try:
            for spn in (self.spn_trim_in, self.spn_trim_out, self.spn_loop_in, self.spn_loop_out):
                spn.setMaximum(max(0.05, dur))
            self.spn_trim_in.setValue(0.0)
            self.spn_trim_out.setValue(dur)
            self.spn_loop_in.setValue(0.0)
            self.spn_loop_out.setValue(dur)
        finally:
            self._updating_take_bounds = False

        self.take_waveform.set_peaks(peaks, dur)
        self.take_waveform.set_trim(0.0, dur)
        self.take_waveform.set_loop(0.0, dur)
        self.take_waveform.set_playhead(0.0)

    def _on_waveform_trim_changed(self, in_s: float, out_s: float) -> None:
        if self._updating_take_bounds:
            return
        self._updating_take_bounds = True
        try:
            self.spn_trim_in.setValue(max(0.0, in_s))
            self.spn_trim_out.setValue(max(in_s + 0.02, out_s))
        finally:
            self._updating_take_bounds = False

    def _on_waveform_loop_changed(self, in_s: float, out_s: float) -> None:
        if self._updating_take_bounds:
            return
        self._updating_take_bounds = True
        try:
            self.spn_loop_in.setValue(max(0.0, in_s))
            self.spn_loop_out.setValue(max(in_s + 0.02, out_s))
        finally:
            self._updating_take_bounds = False

    def _on_waveform_seek(self, time_s: float) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        actual_s = float(time_s)
        if sd is not None and hasattr(sd, "seek_take"):
            actual_s = float(sd.seek_take(actual_s))
        self.take_waveform.set_playhead(actual_s)

    def _active_take_range(self) -> tuple[float, float]:
        mode = str(self.cmb_take_range.currentData() or "trim") if hasattr(self, "cmb_take_range") else "trim"
        if mode == "loop":
            in_s = float(self.spn_loop_in.value())
            out_s = max(in_s + 0.02, float(self.spn_loop_out.value()))
        else:
            in_s = float(self.spn_trim_in.value())
            out_s = max(in_s + 0.02, float(self.spn_trim_out.value()))
        return in_s, out_s

    def _on_spin_bounds_changed(self) -> None:
        if self._updating_take_bounds:
            return
        ti = float(self.spn_trim_in.value())
        to = max(ti + 0.02, float(self.spn_trim_out.value()))
        li = float(self.spn_loop_in.value())
        lo = max(li + 0.02, float(self.spn_loop_out.value()))
        self._updating_take_bounds = True
        try:
            self.spn_trim_out.setValue(to)
            self.spn_loop_out.setValue(lo)
        finally:
            self._updating_take_bounds = False
        self.take_waveform.set_trim(ti, to)
        self.take_waveform.set_loop(li, lo)

    def _play_take(self, loop: bool) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        aid = self.cmb_take_asset.currentData()
        if sd is None or not aid:
            self._notify("Select or import a take first.", "warning")
            return
        ok = sd.play_take(
            str(aid),
            in_s=float(self.spn_trim_in.value()),
            out_s=float(self.spn_trim_out.value()),
            loop=loop,
            loop_in_s=float(self.spn_loop_in.value()),
            loop_out_s=float(self.spn_loop_out.value()),
        )
        if not ok:
            self._notify("Unable to decode audio for selected take.", "warning")

    def _preview_normalized_take(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        aid = self.cmb_take_asset.currentData()
        if sd is None or not aid:
            return
        in_s, out_s = self._active_take_range()
        pcm = sd.process_take(
            str(aid),
            in_s=in_s,
            out_s=out_s,
            normalize_db=-1.0 if self.chk_take_norm.isChecked() else None,
            hp_hz=self._TAKE_HP_HZ,
            gate_thresh_db=None,
            trim_silence=False,
        )
        if pcm.shape[0] > 0:
            self._stop_sfx_preview()
            self.ctx.audio.queue_oneshot("sfx", pcm, gain=1.0)
            mode_lbl = "loop" if str(self.cmb_take_range.currentData() or "trim") == "loop" else "trim"
            self._notify(f"Previewing conditioned {mode_lbl} range (HP {int(self._TAKE_HP_HZ)} Hz, -1.0 dBFS).", "info")

    def _analyze_take_pitch(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        aid = self.cmb_take_asset.currentData()
        if sd is None or not aid:
            self._notify("Select a take to analyze YIN pitch.", "warning")
            return
        res = sd.analyze_take_pitch(
            str(aid),
            in_s=float(self.spn_trim_in.value()),
            out_s=float(self.spn_trim_out.value()),
        )
        frames = res.get("frames", [])
        notes = res.get("notes", [])
        med_hz = res.get("median_hz")
        dom_note = res.get("dominant_note")

        voiced_cents = [float(f["cents"]) for f in frames if f.get("cents") is not None]
        avg_cents = (sum(voiced_cents) / len(voiced_cents)) if voiced_cents else 0.0
        voiced_n = sum(1 for f in frames if f.get("hz") is not None)

        if dom_note and med_hz is not None:
            sign = "+" if avg_cents >= 0 else ""
            self.lbl_pitch_summary.setText(
                f"Dominant Note: {dom_note}   |   Median: {med_hz:.2f} Hz   |   "
                f"Tuning: {sign}{avg_cents:.1f} cents   |   "
                f"Segments: {len(notes)}   ({voiced_n}/{len(frames)} voiced frames)"
            )
        else:
            self.lbl_pitch_summary.setText("YIN Pitch: No pitched tonal content detected in selected range.")

        self.tbl_pitch_notes.setRowCount(len(notes))
        for r, seg in enumerate(notes):
            self.tbl_pitch_notes.setItem(r, 0, QTableWidgetItem(str(seg.get("note", ""))))
            self.tbl_pitch_notes.setItem(r, 1, QTableWidgetItem(f"{float(seg.get('hz', 0.0)):.2f}"))
            self.tbl_pitch_notes.setItem(r, 2, QTableWidgetItem(f"{float(seg.get('start_s', 0.0)):.3f}"))
            self.tbl_pitch_notes.setItem(r, 3, QTableWidgetItem(f"{float(seg.get('end_s', 0.0)):.3f}"))
            self.tbl_pitch_notes.setItem(r, 4, QTableWidgetItem(f"{float(seg.get('duration_s', 0.0)):.3f}"))

    def _save_edited_take(self) -> None:
        sd = getattr(self.ctx, "sound_design", None)
        aid = self.cmb_take_asset.currentData()
        if sd is None or not aid:
            self._notify("Select a take first.", "warning")
            return
        in_s, out_s = self._active_take_range()
        try:
            asset = sd.save_edited_take_to_vault(
                str(aid),
                in_s=in_s,
                out_s=out_s,
                normalize_db=-1.0 if self.chk_take_norm.isChecked() else None,
                hp_hz=self._TAKE_HP_HZ,
                gate_thresh_db=None,
                trim_silence=False,
            )
            self._add_asset_to_timeline(asset, preferred_track_id="a1")
            self._refresh_asset_combos(select_take_id=asset.id)
        except Exception as exc:
            self._notify(f"Save edited take failed: {exc}", "error")

    def _insert_prompt_preset(self) -> None:
        text = self.cmb_prompt_preset.currentData()
        title = self.cmb_prompt_preset.currentText()
        if not text:
            return
        cur = self.txt_prompt_notes.toPlainText().strip()
        block = f"[{title}]\n{text}"
        new_text = f"{cur}\n\n{block}" if cur else block
        self.txt_prompt_notes.setPlainText(new_text)
        self._persist_prompt_notes()

    def _copy_prompt_notes(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self.txt_prompt_notes.toPlainText())
            self._notify("Copied prompt notes to clipboard.", "info")

    def _on_prompt_notes_edited(self) -> None:
        if self._updating_prompt_ui:
            return
        self._prompt_save_timer.start()

    def _persist_prompt_notes(self) -> None:
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        store = getattr(self.ctx, "store", None)
        if store is None:
            return
        text = self.txt_prompt_notes.toPlainText()
        if store.project.prompt_notes != text:
            store.project.prompt_notes = text
            store.commit("Update prompt notes", push_undo=True, immediate=False, undo_key="prompt_notes")

    def _sync_prompt_notes_ui(self) -> None:
        store = getattr(self.ctx, "store", None)
        if store is None:
            return
        target = str(getattr(store.project, "prompt_notes", "") or "")
        if self.txt_prompt_notes.toPlainText() != target:
            self._updating_prompt_ui = True
            try:
                self.txt_prompt_notes.setPlainText(target)
            finally:
                self._updating_prompt_ui = False

    # ------------------------------------------------------------------
    # State Sync & 25 Hz Refresh Tick
    # ------------------------------------------------------------------
    def _refresh_asset_combos(self, select_take_id: str | None = None) -> None:
        assets = self._list_audio_assets()
        proj = getattr(getattr(self.ctx, "store", None), "project", None)
        take_ids = set(getattr(proj, "takes_asset_ids", []) or [])

        # Conditioning selector
        prev_cond = self.cmb_cond_asset.currentData()
        self.cmb_cond_asset.blockSignals(True)
        self.cmb_cond_asset.clear()
        for a in assets:
            self.cmb_cond_asset.addItem(f"{a.name} ({a.duration:.1f}s)", a.id)
        if prev_cond:
            idx = self.cmb_cond_asset.findData(prev_cond)
            if idx >= 0:
                self.cmb_cond_asset.setCurrentIndex(idx)
        self.cmb_cond_asset.blockSignals(False)
        self._on_cond_asset_changed()

        # Scene vault asset selector
        prev_scene = self.cmb_scene_vault_asset.currentData()
        self.cmb_scene_vault_asset.clear()
        for a in assets:
            self.cmb_scene_vault_asset.addItem(f"{a.name} ({a.duration:.1f}s)", a.id)
        if prev_scene:
            idx = self.cmb_scene_vault_asset.findData(prev_scene)
            if idx >= 0:
                self.cmb_scene_vault_asset.setCurrentIndex(idx)

        # Takes selector (prioritize takes_asset_ids / source == 'take' / 'recording')
        ordered = sorted(
            assets,
            key=lambda a: (0 if (a.id in take_ids or a.source in ("take", "recording")) else 1, a.name.lower()),
        )
        prev_take = select_take_id or self.cmb_take_asset.currentData()
        self.cmb_take_asset.blockSignals(True)
        self.cmb_take_asset.clear()
        for a in ordered:
            tag = "[Take] " if (a.id in take_ids or a.source in ("take", "recording")) else ""
            self.cmb_take_asset.addItem(f"{tag}{a.name} ({a.duration:.1f}s)", a.id)
        if prev_take:
            idx = self.cmb_take_asset.findData(prev_take)
            if idx >= 0:
                self.cmb_take_asset.setCurrentIndex(idx)
        self.cmb_take_asset.blockSignals(False)
        self._on_take_asset_changed()

    def _populate_initial_state(self) -> None:
        self._populate_preset_list()
        self._refresh_asset_combos()
        self._sync_vehicle_ui()
        self._rebuild_scene_layers()
        self._sync_prompt_notes_ui()

    def _on_store_event(self, event: str, _payload: Any) -> None:
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        if not self.isVisible():
            self._dirty_events.add(event)
            return
        if event == "project_loaded":
            self._refresh_asset_combos()
            self._sync_vehicle_ui()
            self._rebuild_scene_layers()
            self._sync_prompt_notes_ui()
        elif event == "vault_changed":
            self._refresh_asset_combos()
        elif event == "project_changed":
            self._sync_vehicle_ui()
            self._rebuild_scene_layers()
            self._sync_prompt_notes_ui()

    def refresh_tick(self) -> None:
        """Called at ~25 Hz by VTXMainWindow; no-op when workspace is hidden."""
        if self._disposed or getattr(self.ctx, "_closed", False) or not self.isVisible():
            return
        if self.subtabs.currentIndex() == 3:
            sd = getattr(self.ctx, "sound_design", None)
            if sd is not None and getattr(sd, "_take_stream", None) is not None:
                pos_s = sd.get_take_playhead_s()
                self.take_waveform.set_playhead(pos_s)
