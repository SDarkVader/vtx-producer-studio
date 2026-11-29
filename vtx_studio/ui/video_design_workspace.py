"""Video Design Workspace for VTX Producer Studio (Pure Raster QPainter + CPU Scopes).

Provides:
- Left Stage (60%): Program Monitor with active video clip selector, quick
  "+ Create Test Video Clip" generator, Play/Pause/Frame-step/Scrub transport,
  Safe Zones toggle, A/B Grade Bypass toggle, and live Broadcast Video Scopes
  (RGB Parade, Luma Waveform, Histogram) rendered in pure NumPy.
- Right Design Rack (40%): Clean 3-tab rack (Color Grade, Motion/Blend/Keyframes,
  Titles & Audio-Reactive Visualizer HUD) with zero feedback loops and full
  StudioStore persistence.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

import numpy as np
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from vtx_studio.core.models import Keyframe, VideoGrade, VideoTransform
from vtx_studio.ui.theme import COLORS
from vtx_studio.ui.widgets import (
    ImageDisplayWidget,
    RotaryDial,
    SectionCard,
    TwoTapResetButton,
)
from vtx_studio.video.compositor import LOOK_PRESETS, evaluate_keyframes
from vtx_studio.video.decoder import generate_test_card_video
from vtx_studio.video.scopes import (
    render_histogram,
    render_luma_waveform,
    render_rgb_parade,
)

LOOK_ORDER: tuple[str, ...] = (
    "neutral",
    "amber",
    "clean",
    "teal",
    "noir",
    "warm",
    "crisp",
    "bleach",
    "day-for-night",
    "anamorphic-matte",
)

BLEND_MODES: tuple[str, ...] = (
    "normal",
    "screen",
    "multiply",
    "overlay",
    "lighten",
    "darken",
)

TRANSITION_TYPES: tuple[tuple[str, str], ...] = (
    ("cut", "Cut (None)"),
    ("cross_dissolve", "Cross Dissolve"),
    ("dip_to_black", "Dip to Black"),
    ("wipe_left", "Wipe Left"),
    ("wipe_right", "Wipe Right"),
    ("slide_left", "Slide Left"),
)

KEYFRAME_PROPS: tuple[tuple[str, str, float, float, float], ...] = (
    ("opacity", "Opacity", 0.0, 1.0, 0.05),
    ("scale", "Scale", 0.1, 4.0, 0.05),
    ("x", "Position X", -1.0, 1.0, 0.05),
    ("y", "Position Y", -1.0, 1.0, 0.05),
    ("rotation", "Rotation (°)", -180.0, 180.0, 5.0),
    ("exposure", "Exposure (EV)", -3.0, 3.0, 0.1),
    ("contrast", "Contrast", -1.0, 1.0, 0.05),
    ("saturation", "Saturation", -1.0, 1.0, 0.05),
)

EASING_TYPES: tuple[tuple[str, str], ...] = (
    ("linear", "Linear"),
    ("ease_in", "Ease In"),
    ("ease_out", "Ease Out"),
    ("ease_in_out", "Ease In-Out"),
)

REACTIVE_STYLES: tuple[tuple[str, str], ...] = (
    ("spectrum_bars", "Spectrum Bars"),
    ("waveform_ribbon", "Waveform Ribbon"),
    ("radial_vu", "Radial VU HUD"),
)

REACTIVE_SOURCES: tuple[tuple[str, str], ...] = (
    ("master", "Master Bus"),
    ("radio", "Radio / Music Bus"),
)

REACTIVE_COLOR_PRESETS: tuple[tuple[str, str, str], ...] = (
    ("VTX Teal", "#38d9c0", "#f0a830"),
    ("Amber HUD", "#f0a830", "#ffe082"),
    ("Radar Blue", "#4fa8e8", "#38d9c0"),
    ("Signal Green", "#4ad97b", "#f0a830"),
    ("Alert Red", "#f05a5a", "#f0a830"),
    ("Plasma Violet", "#d084ff", "#38d9c0"),
)


def _format_timecode(seconds: float, fps: float = 30.0) -> str:
    t = max(0.0, float(seconds))
    fps_i = max(1, int(round(fps or 30.0)))
    total_frames = int(round(t * fps_i))
    ff = total_frames % fps_i
    total_sec = total_frames // fps_i
    ss = total_sec % 60
    mm = (total_sec // 60) % 60
    hh = total_sec // 3600
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def _pill_style(active: bool, accent: str = "") -> str:
    acc = accent or COLORS.get("cyan", "#38d9c0")
    bg = COLORS.get("elevated", "#17343f")
    card = COLORS.get("card", "#112832")
    border = COLORS.get("border", "#214654")
    text = COLORS.get("text", "#e6f2f4")
    muted = COLORS.get("muted", "#86aab4")
    if active:
        return (
            f"QPushButton {{ background: {acc}; color: #061015; font-weight: 700; "
            f"border: 1px solid {acc}; border-radius: 5px; padding: 4px 10px; }}"
        )
    return (
        f"QPushButton {{ background: {card}; color: {text}; font-weight: 600; "
        f"border: 1px solid {border}; border-radius: 5px; padding: 4px 10px; }}"
        f"QPushButton:hover {{ background: {bg}; border-color: {acc}; }}"
        f"QPushButton:disabled {{ color: {muted}; border-color: {border}; }}"
    )


class _TestCardWorker(QThread):
    """Background worker to generate a real SMPTE/testsrc2 MP4 clip via FFmpeg."""

    finished_path = Signal(str)
    failed = Signal(str)

    def __init__(self, width: int = 1280, height: int = 720, fps: int = 30, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._width = max(320, int(width))
        self._height = max(180, int(height))
        self._fps = max(15, int(fps))

    def run(self) -> None:
        try:
            tmp_dir = Path(tempfile.gettempdir()) / "vtx_producer_testcards"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            out_path = tmp_dir / f"vtx_test_card_{self._width}x{self._height}_{self._fps}fps.mp4"
            generate_test_card_video(
                out_mp4_path=out_path,
                duration_s=5.0,
                width=self._width,
                height=self._height,
                fps=self._fps,
            )
            self.finished_path.emit(str(out_path))
        except Exception as exc:
            self.failed.emit(str(exc))


class VideoDesignWorkspace(QWidget):
    """Meticulous, tactile pure-raster Video Design, Grading, Motion & Scopes studio."""

    _sig_project_changed = Signal()
    _sig_project_loaded = Signal()
    _sig_selection_changed = Signal()
    _sig_transport_changed = Signal()
    _sig_vault_changed = Signal()
    _sig_frame_ready = Signal(object)

    def __init__(self, ctx: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx

        self._syncing: bool = False
        self._disposed: bool = False
        self._scrubbing: bool = False
        self._safe_zones: bool = False
        self._scope_mode: str = "all"  # 'all' | 'parade' | 'luma' | 'hist'
        self._dirty_events: set[str] = set()
        self._dirty_frame: bool = True
        self._last_render_key: tuple[Any, ...] | None = None
        self._last_frame: np.ndarray | None = None
        self._render_req_seq: int = 0
        self._applied_req_seq: int = 0
        self._scope_tick_div: int = 0
        self._selected_title_id: str = ""
        self._test_worker: _TestCardWorker | None = None
        self._unsubs: list[Any] = []

        self._look_buttons: dict[str, QPushButton] = {}
        self._grade_dials: dict[str, RotaryDial] = {}
        self._tf_dials: dict[str, RotaryDial] = {}
        self._crop_sliders: dict[str, tuple[QSlider, QLabel]] = {}
        self._reactive_color_btns: dict[str, QPushButton] = {}

        self._build_ui()
        self._connect_store()
        self._sync_all_from_store()

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(8)

        self.main_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.main_splitter.setChildrenCollapsible(False)
        self.main_splitter.setHandleWidth(6)

        left_stage = self._build_left_stage()
        right_rack = self._build_right_rack()

        self.main_splitter.addWidget(left_stage)
        self.main_splitter.addWidget(right_rack)
        self.main_splitter.setStretchFactor(0, 58)
        self.main_splitter.setStretchFactor(1, 42)
        self.main_splitter.setSizes([760, 560])

        root.addWidget(self.main_splitter, 1)

    def _build_left_stage(self) -> QWidget:
        panel = QWidget(self)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        # Top Monitor Control Bar
        bar = QFrame(panel)
        bar.setStyleSheet(
            f"QFrame {{ background: {COLORS.get('panel', '#0d2028')}; "
            f"border: 1px solid {COLORS.get('border', '#214654')}; border-radius: 8px; }}"
        )
        bar_l = QHBoxLayout(bar)
        bar_l.setContentsMargins(10, 6, 10, 6)
        bar_l.setSpacing(8)

        lbl_clip = QLabel("ACTIVE CLIP", bar)
        lbl_clip.setStyleSheet(
            f"color: {COLORS.get('muted', '#86aab4')}; font-size: 10px; font-weight: 700; "
            f"letter-spacing: 0.8px; border: none; background: transparent;"
        )
        bar_l.addWidget(lbl_clip)

        self.clip_combo = QComboBox(bar)
        self.clip_combo.setMinimumWidth(120)
        self.clip_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.clip_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.clip_combo.currentIndexChanged.connect(self._on_clip_combo_changed)
        bar_l.addWidget(self.clip_combo, 1)

        self.btn_create_test = QPushButton("+ Test Clip", bar)
        self.btn_create_test.setToolTip("Generate a 5s SMPTE test card MP4 in the Media Vault and add to V1")
        self.btn_create_test.setStyleSheet(_pill_style(False, COLORS.get("cyan", "#38d9c0")))
        self.btn_create_test.clicked.connect(self._on_create_test_video)
        bar_l.addWidget(self.btn_create_test)

        self.btn_safe_zones = QPushButton("Safe Zones", bar)
        self.btn_safe_zones.setCheckable(True)
        self.btn_safe_zones.setStyleSheet(_pill_style(False, COLORS.get("cyan", "#38d9c0")))
        self.btn_safe_zones.toggled.connect(self._on_safe_zones_toggled)
        bar_l.addWidget(self.btn_safe_zones)

        self.btn_bypass_top = QPushButton("A/B Bypass", bar)
        self.btn_bypass_top.setCheckable(True)
        self.btn_bypass_top.setToolTip("Toggle raw vs graded preview (clip.grade.bypass)")
        self.btn_bypass_top.setStyleSheet(_pill_style(False, COLORS.get("amber", "#f0a830")))
        self.btn_bypass_top.toggled.connect(self._on_grade_bypass_toggled)
        bar_l.addWidget(self.btn_bypass_top)

        layout.addWidget(bar)

        # Vertical splitter between Program Monitor and Broadcast Scopes
        vsplit = QSplitter(Qt.Orientation.Vertical, panel)
        vsplit.setChildrenCollapsible(False)
        vsplit.setHandleWidth(5)

        # Program Monitor + Transport Container
        mon_wrap = QFrame(vsplit)
        mon_wrap.setStyleSheet(
            f"QFrame {{ background: {COLORS.get('panel', '#0d2028')}; "
            f"border: 1px solid {COLORS.get('border', '#214654')}; border-radius: 8px; }}"
        )
        mon_l = QVBoxLayout(mon_wrap)
        mon_l.setContentsMargins(8, 8, 8, 8)
        mon_l.setSpacing(6)

        self.monitor = ImageDisplayWidget(
            placeholder="No Video Signal — Select or Create a Test Video Clip",
            aspect_ratio=16.0 / 9.0,
            parent=mon_wrap,
        )
        self.monitor.setMinimumHeight(210)
        mon_l.addWidget(self.monitor, 1)

        # Transport & Scrub Row
        trow = QHBoxLayout()
        trow.setSpacing(6)

        self.btn_play = QPushButton("▶ Play", mon_wrap)
        self.btn_play.setFixedWidth(74)
        self.btn_play.setStyleSheet(_pill_style(False, COLORS.get("cyan", "#38d9c0")))
        self.btn_play.clicked.connect(self._on_play_pause)
        trow.addWidget(self.btn_play)

        self.btn_stop = QPushButton("■", mon_wrap)
        self.btn_stop.setFixedWidth(32)
        self.btn_stop.setToolTip("Stop and rewind playhead")
        self.btn_stop.setStyleSheet(_pill_style(False))
        self.btn_stop.clicked.connect(self._on_stop)
        trow.addWidget(self.btn_stop)

        self.btn_prev_frame = QPushButton("−1F", mon_wrap)
        self.btn_prev_frame.setFixedWidth(40)
        self.btn_prev_frame.setStyleSheet(_pill_style(False))
        self.btn_prev_frame.clicked.connect(lambda: self._step_frame(-1))
        trow.addWidget(self.btn_prev_frame)

        self.btn_next_frame = QPushButton("+1F", mon_wrap)
        self.btn_next_frame.setFixedWidth(40)
        self.btn_next_frame.setStyleSheet(_pill_style(False))
        self.btn_next_frame.clicked.connect(lambda: self._step_frame(1))
        trow.addWidget(self.btn_next_frame)

        self.scrub_slider = QSlider(Qt.Orientation.Horizontal, mon_wrap)
        self.scrub_slider.setRange(0, 10000)
        self.scrub_slider.sliderPressed.connect(self._on_scrub_pressed)
        self.scrub_slider.sliderReleased.connect(self._on_scrub_released)
        self.scrub_slider.valueChanged.connect(self._on_scrub_changed)
        trow.addWidget(self.scrub_slider, 1)

        self.lbl_timecode = QLabel("00:00:00:00", mon_wrap)
        self.lbl_timecode.setStyleSheet(
            f"color: {COLORS.get('amber', '#f0a830')}; font-family: Consolas, monospace; "
            f"font-size: 12px; font-weight: 700; padding: 2px 8px; "
            f"background: {COLORS.get('bg', '#081419')}; border: 1px solid {COLORS.get('border', '#214654')}; "
            f"border-radius: 4px;"
        )
        trow.addWidget(self.lbl_timecode)

        mon_l.addLayout(trow)
        vsplit.addWidget(mon_wrap)

        # Broadcast Video Scopes Card
        self.scopes_card = SectionCard(
            "Broadcast Scopes",
            accent=COLORS.get("cyan", "#38d9c0"),
            collapsible=False,
            parent=vsplit,
        )

        # Mode switcher header widget
        mode_bar = QWidget(self.scopes_card)
        mode_l = QHBoxLayout(mode_bar)
        mode_l.setContentsMargins(0, 0, 0, 0)
        mode_l.setSpacing(4)
        self._scope_mode_group = QButtonGroup(self)
        self._scope_mode_btns: dict[str, QPushButton] = {}
        for key, label in (
            ("all", "All"),
            ("parade", "Parade"),
            ("luma", "Luma"),
            ("hist", "Hist"),
        ):
            btn = QPushButton(label, mode_bar)
            btn.setCheckable(True)
            btn.setChecked(key == "all")
            btn.setStyleSheet(_pill_style(key == "all", COLORS.get("cyan", "#38d9c0")))
            btn.clicked.connect(lambda _checked=False, k=key: self._set_scope_mode(k))
            self._scope_mode_group.addButton(btn)
            self._scope_mode_btns[key] = btn
            mode_l.addWidget(btn)
        self.scopes_card.set_header_widget(mode_bar)

        scopes_row = QHBoxLayout()
        scopes_row.setContentsMargins(0, 0, 0, 0)
        scopes_row.setSpacing(8)

        self._scope_boxes: dict[str, QWidget] = {}
        self.scope_parade = ImageDisplayWidget(placeholder="RGB Parade", aspect_ratio=2.0, parent=self.scopes_card)
        self.scope_luma = ImageDisplayWidget(placeholder="Luma Waveform", aspect_ratio=2.0, parent=self.scopes_card)
        self.scope_hist = ImageDisplayWidget(placeholder="Histogram", aspect_ratio=2.0, parent=self.scopes_card)

        for key, title, disp in (
            ("parade", "RGB PARADE (IRE)", self.scope_parade),
            ("luma", "LUMA WAVEFORM (Rec.709)", self.scope_luma),
            ("hist", "RGB + LUMA HISTOGRAM", self.scope_hist),
        ):
            box = QWidget(self.scopes_card)
            bl = QVBoxLayout(box)
            bl.setContentsMargins(0, 0, 0, 0)
            bl.setSpacing(3)
            lbl = QLabel(title, box)
            lbl.setStyleSheet(
                f"color: {COLORS.get('muted', '#86aab4')}; font-size: 9px; font-weight: 700; "
                f"letter-spacing: 0.7px; background: transparent; border: none;"
            )
            disp.setMinimumHeight(110)
            bl.addWidget(lbl)
            bl.addWidget(disp, 1)
            self._scope_boxes[key] = box
            scopes_row.addWidget(box, 1)

        self.scopes_card.add_layout(scopes_row)
        vsplit.addWidget(self.scopes_card)
        vsplit.setStretchFactor(0, 66)
        vsplit.setStretchFactor(1, 34)
        vsplit.setSizes([420, 210])

        layout.addWidget(vsplit, 1)
        return panel

    def _build_right_rack(self) -> QWidget:
        rack_tabs = QTabWidget(self)
        rack_tabs.setDocumentMode(True)
        rack_tabs.setMinimumWidth(430)

        rack_tabs.addTab(self._wrap_scroll(self._build_grade_tab()), "Color Grade")
        rack_tabs.addTab(self._wrap_scroll(self._build_motion_tab()), "Motion && FX")
        rack_tabs.addTab(self._wrap_scroll(self._build_titles_reactive_tab()), "Titles && HUD")

        self.rack_tabs = rack_tabs
        return rack_tabs

    def _wrap_scroll(self, content: QWidget) -> QScrollArea:
        area = QScrollArea(self)
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        area.setWidget(content)
        return area

    # ------------------------------------------------------------------
    # Sub-tab 1: Color Grade
    # ------------------------------------------------------------------
    def _build_grade_tab(self) -> QWidget:
        page = QWidget(self)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(6, 8, 6, 10)
        layout.setSpacing(10)

        # Clip status + A/B Bypass + Reset bar
        hdr = QFrame(page)
        hdr.setStyleSheet(
            f"QFrame {{ background: {COLORS.get('card', '#112832')}; "
            f"border: 1px solid {COLORS.get('border', '#214654')}; border-radius: 7px; }}"
        )
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(10, 6, 10, 6)
        hl.setSpacing(8)

        self.lbl_grade_target = QLabel("No Video Clip Selected", hdr)
        self.lbl_grade_target.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_grade_target.setStyleSheet(
            f"color: {COLORS.get('text', '#e6f2f4')}; font-weight: 700; font-size: 12px; "
            f"border: none; background: transparent;"
        )
        hl.addWidget(self.lbl_grade_target, 1)

        self.btn_bypass_rack = QPushButton("A/B Bypass", hdr)
        self.btn_bypass_rack.setCheckable(True)
        self.btn_bypass_rack.setStyleSheet(_pill_style(False, COLORS.get("amber", "#f0a830")))
        self.btn_bypass_rack.toggled.connect(self._on_grade_bypass_toggled)
        hl.addWidget(self.btn_bypass_rack)

        self.btn_reset_grade = TwoTapResetButton("Reset Grade", "Confirm Reset?", parent=hdr)
        self.btn_reset_grade.confirmed.connect(self._on_reset_grade)
        hl.addWidget(self.btn_reset_grade)

        layout.addWidget(hdr)

        # 10 Cinematic Look Presets
        looks_card = SectionCard("Cinematic Look Presets", accent=COLORS.get("amber", "#f0a830"), parent=page)
        look_grid = QGridLayout()
        look_grid.setSpacing(6)
        for idx, look_key in enumerate(LOOK_ORDER):
            info = LOOK_PRESETS.get(look_key, {"label": look_key.title()})
            btn = QPushButton(str(info.get("label", look_key)).replace("&", "&&"), looks_card)
            btn.setCheckable(True)
            btn.setMinimumHeight(30)
            btn.setStyleSheet(_pill_style(look_key == "neutral", COLORS.get("amber", "#f0a830")))
            btn.clicked.connect(lambda _c=False, k=look_key: self._on_look_selected(k))
            self._look_buttons[look_key] = btn
            look_grid.addWidget(btn, idx // 2, idx % 2)
        looks_card.add_layout(look_grid)
        layout.addWidget(looks_card)

        # RotaryDial Bank 1: Primary Color
        bank1 = SectionCard("Primary Exposure & Color", accent=COLORS.get("cyan", "#38d9c0"), parent=page)
        b1_grid = QGridLayout()
        b1_grid.setSpacing(6)
        primary_specs = (
            ("exposure", "Exposure", -3.0, 3.0, 0.0, " EV", 2, COLORS.get("amber", "#f0a830")),
            ("contrast", "Contrast", -1.0, 1.0, 0.0, "", 2, COLORS.get("cyan", "#38d9c0")),
            ("saturation", "Saturation", -1.0, 1.0, 0.0, "", 2, COLORS.get("cyan", "#38d9c0")),
            ("temperature", "Temp", -1.0, 1.0, 0.0, "", 2, COLORS.get("amber", "#f0a830")),
            ("tint", "Tint", -1.0, 1.0, 0.0, "", 2, COLORS.get("cyan", "#38d9c0")),
        )
        for col, (key, label, lo, hi, default, unit, dec, acc) in enumerate(primary_specs):
            dial = RotaryDial(
                label=label,
                min_val=lo,
                max_val=hi,
                default_val=default,
                unit=unit,
                decimals=dec,
                accent=acc,
                size=52,
                parent=bank1,
            )
            dial.valueChanged.connect(lambda val, k=key: self._on_grade_dial_changed(k, val))
            self._grade_dials[key] = dial
            b1_grid.addWidget(dial, 0, col, Qt.AlignmentFlag.AlignHCenter)
        bank1.add_layout(b1_grid)
        layout.addWidget(bank1)

        # RotaryDial Bank 2: Tone, Detail & Film Texture
        bank2 = SectionCard("Tone, Detail & Film Texture", accent=COLORS.get("cyan", "#38d9c0"), parent=page)
        b2_grid = QGridLayout()
        b2_grid.setSpacing(6)
        secondary_specs = (
            ("highlights", "Highlights", -1.0, 1.0, 0.0, "", 2, COLORS.get("cyan", "#38d9c0")),
            ("shadows", "Shadows", -1.0, 1.0, 0.0, "", 2, COLORS.get("cyan", "#38d9c0")),
            ("vignette", "Vignette", 0.0, 1.0, 0.0, "", 2, COLORS.get("amber", "#f0a830")),
            ("sharpness", "Sharpness", 0.0, 1.0, 0.0, "", 2, COLORS.get("cyan", "#38d9c0")),
            ("grain", "Film Grain", 0.0, 1.0, 0.0, "", 2, COLORS.get("amber", "#f0a830")),
        )
        for col, (key, label, lo, hi, default, unit, dec, acc) in enumerate(secondary_specs):
            dial = RotaryDial(
                label=label,
                min_val=lo,
                max_val=hi,
                default_val=default,
                unit=unit,
                decimals=dec,
                accent=acc,
                size=52,
                parent=bank2,
            )
            dial.valueChanged.connect(lambda val, k=key: self._on_grade_dial_changed(k, val))
            self._grade_dials[key] = dial
            b2_grid.addWidget(dial, 0, col, Qt.AlignmentFlag.AlignHCenter)
        bank2.add_layout(b2_grid)
        layout.addWidget(bank2)

        layout.addStretch(1)
        return page

    # ------------------------------------------------------------------
    # Sub-tab 2: Motion, Blend, Transitions & Keyframes
    # ------------------------------------------------------------------
    def _build_motion_tab(self) -> QWidget:
        page = QWidget(self)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(6, 8, 6, 10)
        layout.setSpacing(10)

        # Transform & Blend Card
        tf_card = SectionCard("Transform, Crop & Blend", accent=COLORS.get("video", "#4fa8e8"), parent=page)
        self.btn_reset_tf = TwoTapResetButton("Reset Motion", "Confirm?", parent=tf_card)
        self.btn_reset_tf.confirmed.connect(self._on_reset_transform)
        tf_card.set_header_widget(self.btn_reset_tf)

        tf_grid = QGridLayout()
        tf_grid.setSpacing(6)
        tf_specs = (
            ("x", "Pos X", -1.0, 1.0, 0.0, "", 2, COLORS.get("video", "#4fa8e8")),
            ("y", "Pos Y", -1.0, 1.0, 0.0, "", 2, COLORS.get("video", "#4fa8e8")),
            ("scale", "Scale", 0.1, 4.0, 1.0, "x", 2, COLORS.get("cyan", "#38d9c0")),
            ("rotation", "Rotate", -180.0, 180.0, 0.0, "°", 1, COLORS.get("amber", "#f0a830")),
            ("opacity", "Opacity", 0.0, 1.0, 1.0, "", 2, COLORS.get("cyan", "#38d9c0")),
        )
        for col, (key, label, lo, hi, default, unit, dec, acc) in enumerate(tf_specs):
            dial = RotaryDial(
                label=label,
                min_val=lo,
                max_val=hi,
                default_val=default,
                unit=unit,
                decimals=dec,
                accent=acc,
                size=52,
                parent=tf_card,
            )
            dial.valueChanged.connect(lambda val, k=key: self._on_transform_changed(k, val))
            self._tf_dials[key] = dial
            tf_grid.addWidget(dial, 0, col, Qt.AlignmentFlag.AlignHCenter)
        tf_card.add_layout(tf_grid)

        # Flip + Blend Mode row
        opts_row = QHBoxLayout()
        opts_row.setSpacing(10)
        self.chk_flip_h = QCheckBox("Flip H", tf_card)
        self.chk_flip_h.toggled.connect(lambda c: self._on_transform_changed("flip_h", bool(c), push_undo=True))
        self.chk_flip_v = QCheckBox("Flip V", tf_card)
        self.chk_flip_v.toggled.connect(lambda c: self._on_transform_changed("flip_v", bool(c), push_undo=True))
        opts_row.addWidget(self.chk_flip_h)
        opts_row.addWidget(self.chk_flip_v)
        opts_row.addStretch(1)

        lbl_blend = QLabel("Blend:", tf_card)
        lbl_blend.setStyleSheet(f"color: {COLORS.get('muted', '#86aab4')}; font-weight: 600;")
        self.combo_blend = QComboBox(tf_card)
        for mode in BLEND_MODES:
            self.combo_blend.addItem(mode.title(), mode)
        self.combo_blend.currentIndexChanged.connect(self._on_blend_changed)
        opts_row.addWidget(lbl_blend)
        opts_row.addWidget(self.combo_blend)
        tf_card.add_layout(opts_row)

        # Crop L / R / T / B sliders
        crop_grid = QGridLayout()
        crop_grid.setSpacing(6)
        for row, (key, label) in enumerate(
            (("crop_l", "Crop Left"), ("crop_r", "Crop Right"), ("crop_t", "Crop Top"), ("crop_b", "Crop Bottom"))
        ):
            lbl = QLabel(label, tf_card)
            lbl.setStyleSheet(f"color: {COLORS.get('muted', '#86aab4')}; font-size: 11px;")
            sl = QSlider(Qt.Orientation.Horizontal, tf_card)
            sl.setRange(0, 49)
            sl.valueChanged.connect(lambda iv, k=key: self._on_crop_changed(k, iv))
            val_lbl = QLabel("0%", tf_card)
            val_lbl.setFixedWidth(34)
            val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            val_lbl.setStyleSheet(f"color: {COLORS.get('text', '#e6f2f4')}; font-family: Consolas, monospace; font-size: 11px;")
            self._crop_sliders[key] = (sl, val_lbl)
            crop_grid.addWidget(lbl, row, 0)
            crop_grid.addWidget(sl, row, 1)
            crop_grid.addWidget(val_lbl, row, 2)
        tf_card.add_layout(crop_grid)
        layout.addWidget(tf_card)

        # Transitions Card
        tr_card = SectionCard("Clip Transitions", accent=COLORS.get("cyan", "#38d9c0"), parent=page)
        tr_grid = QGridLayout()
        tr_grid.setSpacing(8)

        lbl_in = QLabel("Transition In", tr_card)
        self.combo_trans_in = QComboBox(tr_card)
        for tid, tlabel in TRANSITION_TYPES:
            self.combo_trans_in.addItem(tlabel, tid)
        self.combo_trans_in.currentIndexChanged.connect(self._on_transitions_changed)

        self.spin_trans_in = QDoubleSpinBox(tr_card)
        self.spin_trans_in.setRange(0.0, 5.0)
        self.spin_trans_in.setSingleStep(0.1)
        self.spin_trans_in.setSuffix(" s")
        self.spin_trans_in.setDecimals(2)
        self.spin_trans_in.valueChanged.connect(self._on_transitions_changed)

        lbl_out = QLabel("Transition Out", tr_card)
        self.combo_trans_out = QComboBox(tr_card)
        for tid, tlabel in TRANSITION_TYPES:
            self.combo_trans_out.addItem(tlabel, tid)
        self.combo_trans_out.currentIndexChanged.connect(self._on_transitions_changed)

        self.spin_trans_out = QDoubleSpinBox(tr_card)
        self.spin_trans_out.setRange(0.0, 5.0)
        self.spin_trans_out.setSingleStep(0.1)
        self.spin_trans_out.setSuffix(" s")
        self.spin_trans_out.setDecimals(2)
        self.spin_trans_out.valueChanged.connect(self._on_transitions_changed)

        tr_grid.addWidget(lbl_in, 0, 0)
        tr_grid.addWidget(self.combo_trans_in, 0, 1)
        tr_grid.addWidget(self.spin_trans_in, 0, 2)
        tr_grid.addWidget(lbl_out, 1, 0)
        tr_grid.addWidget(self.combo_trans_out, 1, 1)
        tr_grid.addWidget(self.spin_trans_out, 1, 2)
        tr_grid.setColumnStretch(1, 1)
        tr_card.add_layout(tr_grid)
        layout.addWidget(tr_card)

        # Keyframe Editor Card
        kf_card = SectionCard("Keyframe Editor", accent=COLORS.get("amber", "#f0a830"), parent=page)
        kf_form = QGridLayout()
        kf_form.setSpacing(6)

        self.combo_kf_prop = QComboBox(kf_card)
        for pid, plabel, _lo, _hi, _step in KEYFRAME_PROPS:
            self.combo_kf_prop.addItem(plabel, pid)
        self.combo_kf_prop.currentIndexChanged.connect(self._on_kf_prop_changed)

        self.combo_kf_easing = QComboBox(kf_card)
        for eid, elabel in EASING_TYPES:
            self.combo_kf_easing.addItem(elabel, eid)

        self.spin_kf_value = QDoubleSpinBox(kf_card)
        self.spin_kf_value.setRange(-180.0, 180.0)
        self.spin_kf_value.setDecimals(2)
        self.spin_kf_value.setSingleStep(0.05)

        kf_form.addWidget(QLabel("Property", kf_card), 0, 0)
        kf_form.addWidget(self.combo_kf_prop, 0, 1)
        kf_form.addWidget(QLabel("Easing", kf_card), 0, 2)
        kf_form.addWidget(self.combo_kf_easing, 0, 3)
        kf_form.addWidget(QLabel("Value", kf_card), 1, 0)
        kf_form.addWidget(self.spin_kf_value, 1, 1)

        self.lbl_kf_time = QLabel("Local t: 0.00s", kf_card)
        self.lbl_kf_time.setStyleSheet(
            f"color: {COLORS.get('amber', '#f0a830')}; font-family: Consolas, monospace; font-size: 11px;"
        )
        kf_form.addWidget(self.lbl_kf_time, 1, 2, 1, 2)
        kf_card.add_layout(kf_form)

        kf_btns = QHBoxLayout()
        kf_btns.setSpacing(6)
        self.btn_kf_add = QPushButton("+ Add / Update Keyframe at Playhead", kf_card)
        self.btn_kf_add.setStyleSheet(_pill_style(False, COLORS.get("amber", "#f0a830")))
        self.btn_kf_add.clicked.connect(self._on_add_update_keyframe)

        self.btn_kf_del = QPushButton("− Delete Selected", kf_card)
        self.btn_kf_del.setStyleSheet(_pill_style(False, COLORS.get("danger", "#f05a5a")))
        self.btn_kf_del.clicked.connect(self._on_delete_keyframe)
        kf_btns.addWidget(self.btn_kf_add, 1)
        kf_btns.addWidget(self.btn_kf_del)
        kf_card.add_layout(kf_btns)

        self.list_keyframes = QListWidget(kf_card)
        self.list_keyframes.setMinimumHeight(110)
        self.list_keyframes.setMaximumHeight(180)
        self.list_keyframes.itemClicked.connect(self._on_keyframe_clicked)
        kf_card.add_widget(self.list_keyframes)

        layout.addWidget(kf_card)
        layout.addStretch(1)
        return page

    # ------------------------------------------------------------------
    # Sub-tab 3: Titles & Audio-Reactive HUD
    # ------------------------------------------------------------------
    def _build_titles_reactive_tab(self) -> QWidget:
        page = QWidget(self)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(6, 8, 6, 10)
        layout.setSpacing(10)

        # Titles & Lower-Thirds Card
        ttl_card = SectionCard("Titles & Lower-Thirds", accent=COLORS.get("amber", "#f0a830"), parent=page)

        ttl_hdr = QWidget(ttl_card)
        thl = QHBoxLayout(ttl_hdr)
        thl.setContentsMargins(0, 0, 0, 0)
        thl.setSpacing(6)
        self.btn_add_title = QPushButton("+ Add Title", ttl_hdr)
        self.btn_add_title.setStyleSheet(_pill_style(False, COLORS.get("amber", "#f0a830")))
        self.btn_add_title.clicked.connect(self._on_add_title)
        self.btn_del_title = QPushButton("− Delete", ttl_hdr)
        self.btn_del_title.setStyleSheet(_pill_style(False, COLORS.get("danger", "#f05a5a")))
        self.btn_del_title.clicked.connect(self._on_delete_title)
        thl.addWidget(self.btn_add_title)
        thl.addWidget(self.btn_del_title)
        ttl_card.set_header_widget(ttl_hdr)

        self.list_titles = QListWidget(ttl_card)
        self.list_titles.setMinimumHeight(86)
        self.list_titles.setMaximumHeight(130)
        self.list_titles.currentItemChanged.connect(self._on_title_selection_changed)
        ttl_card.add_widget(self.list_titles)

        tform = QGridLayout()
        tform.setSpacing(6)

        self.chk_title_enabled = QCheckBox("Enabled", ttl_card)
        self.chk_title_enabled.toggled.connect(lambda _c=False: self._on_title_field_edited("enabled"))
        tform.addWidget(self.chk_title_enabled, 0, 0, 1, 2)

        self.edit_title_text = QLineEdit(ttl_card)
        self.edit_title_text.setPlaceholderText("Main title text...")
        self.edit_title_text.textEdited.connect(lambda _t="": self._on_title_field_edited("text"))
        tform.addWidget(QLabel("Title", ttl_card), 1, 0)
        tform.addWidget(self.edit_title_text, 1, 1, 1, 3)

        self.edit_title_sub = QLineEdit(ttl_card)
        self.edit_title_sub.setPlaceholderText("Optional lower-third subtitle...")
        self.edit_title_sub.textEdited.connect(lambda _t="": self._on_title_field_edited("subtitle"))
        tform.addWidget(QLabel("Subtitle", ttl_card), 2, 0)
        tform.addWidget(self.edit_title_sub, 2, 1, 1, 3)

        self.slider_title_x = QSlider(Qt.Orientation.Horizontal, ttl_card)
        self.slider_title_x.setRange(5, 95)
        self.slider_title_x.valueChanged.connect(lambda _v=0: self._on_title_field_edited("x"))
        self.lbl_title_x = QLabel("50%", ttl_card)
        self.lbl_title_x.setFixedWidth(34)

        self.slider_title_y = QSlider(Qt.Orientation.Horizontal, ttl_card)
        self.slider_title_y.setRange(5, 95)
        self.slider_title_y.valueChanged.connect(lambda _v=0: self._on_title_field_edited("y"))
        self.lbl_title_y = QLabel("85%", ttl_card)
        self.lbl_title_y.setFixedWidth(34)

        tform.addWidget(QLabel("X Pos", ttl_card), 3, 0)
        tform.addWidget(self.slider_title_x, 3, 1, 1, 2)
        tform.addWidget(self.lbl_title_x, 3, 3)

        tform.addWidget(QLabel("Y Pos", ttl_card), 4, 0)
        tform.addWidget(self.slider_title_y, 4, 1, 1, 2)
        tform.addWidget(self.lbl_title_y, 4, 3)

        self.spin_title_size = QSpinBox(ttl_card)
        self.spin_title_size.setRange(12, 120)
        self.spin_title_size.setSuffix(" px")
        self.spin_title_size.valueChanged.connect(lambda _v=0: self._on_title_field_edited("font_size"))

        self.spin_title_start = QDoubleSpinBox(ttl_card)
        self.spin_title_start.setRange(0.0, 3600.0)
        self.spin_title_start.setSingleStep(0.25)
        self.spin_title_start.setSuffix(" s")
        self.spin_title_start.valueChanged.connect(lambda _v=0.0: self._on_title_field_edited("start_s"))

        self.spin_title_dur = QDoubleSpinBox(ttl_card)
        self.spin_title_dur.setRange(0.1, 3600.0)
        self.spin_title_dur.setSingleStep(0.5)
        self.spin_title_dur.setSuffix(" s")
        self.spin_title_dur.valueChanged.connect(lambda _v=0.0: self._on_title_field_edited("duration_s"))

        self.spin_title_fade = QDoubleSpinBox(ttl_card)
        self.spin_title_fade.setRange(0.0, 10.0)
        self.spin_title_fade.setSingleStep(0.1)
        self.spin_title_fade.setSuffix(" s")
        self.spin_title_fade.valueChanged.connect(lambda _v=0.0: self._on_title_field_edited("fade_s"))

        tform.addWidget(QLabel("Font Size", ttl_card), 5, 0)
        tform.addWidget(self.spin_title_size, 5, 1)
        tform.addWidget(QLabel("Start", ttl_card), 5, 2)
        tform.addWidget(self.spin_title_start, 5, 3)

        tform.addWidget(QLabel("Duration", ttl_card), 6, 0)
        tform.addWidget(self.spin_title_dur, 6, 1)
        tform.addWidget(QLabel("Fade", ttl_card), 6, 2)
        tform.addWidget(self.spin_title_fade, 6, 3)

        ttl_card.add_layout(tform)
        layout.addWidget(ttl_card)

        # Audio-Reactive Visualizer Layer Card
        ar_card = SectionCard("Audio-Reactive Visualizer Layer", accent=COLORS.get("cyan", "#38d9c0"), parent=page)

        self.chk_ar_enabled = QCheckBox("Enable Live Audio-Reactive Overlay", ar_card)
        self.chk_ar_enabled.toggled.connect(lambda _c=False: self._on_ar_changed("enabled"))
        ar_card.add_widget(self.chk_ar_enabled)

        ar_top = QGridLayout()
        ar_top.setSpacing(6)
        self.combo_ar_style = QComboBox(ar_card)
        for sid, slabel in REACTIVE_STYLES:
            self.combo_ar_style.addItem(slabel, sid)
        self.combo_ar_style.currentIndexChanged.connect(lambda _i=0: self._on_ar_changed("style"))

        self.combo_ar_source = QComboBox(ar_card)
        for sid, slabel in REACTIVE_SOURCES:
            self.combo_ar_source.addItem(slabel, sid)
        self.combo_ar_source.currentIndexChanged.connect(lambda _i=0: self._on_ar_changed("source"))

        ar_top.addWidget(QLabel("Style", ar_card), 0, 0)
        ar_top.addWidget(self.combo_ar_style, 0, 1)
        ar_top.addWidget(QLabel("Source", ar_card), 0, 2)
        ar_top.addWidget(self.combo_ar_source, 0, 3)
        ar_card.add_layout(ar_top)

        # Dials: Sensitivity & Opacity
        ar_dials = QHBoxLayout()
        ar_dials.setSpacing(16)
        self.dial_ar_sens = RotaryDial(
            label="Sensitivity",
            min_val=0.2,
            max_val=3.0,
            default_val=1.0,
            decimals=2,
            accent=COLORS.get("cyan", "#38d9c0"),
            size=58,
            parent=ar_card,
        )
        self.dial_ar_sens.valueChanged.connect(lambda _v=0.0: self._on_ar_changed("sensitivity"))

        self.dial_ar_opacity = RotaryDial(
            label="Opacity",
            min_val=0.0,
            max_val=1.0,
            default_val=0.75,
            decimals=2,
            accent=COLORS.get("amber", "#f0a830"),
            size=58,
            parent=ar_card,
        )
        self.dial_ar_opacity.valueChanged.connect(lambda _v=0.0: self._on_ar_changed("opacity"))

        ar_dials.addStretch(1)
        ar_dials.addWidget(self.dial_ar_sens)
        ar_dials.addWidget(self.dial_ar_opacity)
        ar_dials.addStretch(1)
        ar_card.add_layout(ar_dials)

        # Y-Offset slider
        yoff_row = QHBoxLayout()
        yoff_row.setSpacing(6)
        yoff_row.addWidget(QLabel("Y-Offset", ar_card))
        self.slider_ar_yoff = QSlider(Qt.Orientation.Horizontal, ar_card)
        self.slider_ar_yoff.setRange(-50, 50)
        self.slider_ar_yoff.valueChanged.connect(lambda _v=0: self._on_ar_changed("y_offset"))
        self.lbl_ar_yoff = QLabel("0.00", ar_card)
        self.lbl_ar_yoff.setFixedWidth(42)
        self.lbl_ar_yoff.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.lbl_ar_yoff.setStyleSheet("font-family: Consolas, monospace; font-size: 11px;")
        yoff_row.addWidget(self.slider_ar_yoff, 1)
        yoff_row.addWidget(self.lbl_ar_yoff)
        ar_card.add_layout(yoff_row)

        # Accent Color Presets
        col_lbl = QLabel("HUD Color Preset", ar_card)
        col_lbl.setStyleSheet(f"color: {COLORS.get('muted', '#86aab4')}; font-size: 11px; font-weight: 600;")
        ar_card.add_widget(col_lbl)

        col_grid = QGridLayout()
        col_grid.setSpacing(6)
        for idx, (cname, primary, accent) in enumerate(REACTIVE_COLOR_PRESETS):
            btn = QPushButton(cname, ar_card)
            btn.setCheckable(True)
            btn.setMinimumHeight(26)
            btn.setStyleSheet(_pill_style(False, primary))
            btn.clicked.connect(lambda _c=False, p=primary, a=accent: self._on_ar_color_preset(p, a))
            self._reactive_color_btns[primary.lower()] = btn
            col_grid.addWidget(btn, idx // 3, idx % 3)
        ar_card.add_layout(col_grid)

        layout.addWidget(ar_card)
        layout.addStretch(1)
        return page

    # ------------------------------------------------------------------
    # Store Wiring (Thread-Safe via Qt Signals)
    # ------------------------------------------------------------------
    def _is_inactive(self) -> bool:
        return self._disposed or bool(getattr(self.ctx, "_closed", False))

    def _connect_store(self) -> None:
        self._sig_project_changed.connect(self._on_store_project_changed, Qt.ConnectionType.QueuedConnection)
        self._sig_project_loaded.connect(self._on_store_project_loaded, Qt.ConnectionType.QueuedConnection)
        self._sig_selection_changed.connect(self._on_store_selection_changed, Qt.ConnectionType.QueuedConnection)
        self._sig_transport_changed.connect(self._on_store_transport_changed, Qt.ConnectionType.QueuedConnection)
        self._sig_vault_changed.connect(self._on_store_vault_changed, Qt.ConnectionType.QueuedConnection)
        self._sig_frame_ready.connect(self._on_async_frame_ready, Qt.ConnectionType.QueuedConnection)

        store = getattr(self.ctx, "store", None)
        if store is not None:
            self._unsubs.append(
                store.subscribe("project_changed", lambda _p=None: None if self._is_inactive() else self._sig_project_changed.emit())
            )
            self._unsubs.append(
                store.subscribe("project_loaded", lambda _p=None: None if self._is_inactive() else self._sig_project_loaded.emit())
            )
            self._unsubs.append(
                store.subscribe("selection_changed", lambda _p=None: None if self._is_inactive() else self._sig_selection_changed.emit())
            )
            self._unsubs.append(
                store.subscribe("transport_changed", lambda _p=None: None if self._is_inactive() else self._sig_transport_changed.emit())
            )
            self._unsubs.append(
                store.subscribe("vault_changed", lambda _p=None: None if self._is_inactive() else self._sig_vault_changed.emit())
            )

    def cleanup(self) -> None:
        """Unsubscribe store listeners and stop any background worker cleanly before shutdown."""
        self._disposed = True
        for unsub in self._unsubs:
            try:
                unsub()
            except Exception:
                pass
        self._unsubs.clear()
        worker = self._test_worker
        if worker is not None:
            try:
                if worker.isRunning():
                    worker.requestInterruption()
                    worker.quit()
                    worker.wait(1500)
            except Exception:
                pass
            self._test_worker = None

    def closeEvent(self, event: Any) -> None:
        self.cleanup()
        super().closeEvent(event)

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if self._is_inactive():
            return
        dirty = set(self._dirty_events)
        self._dirty_events.clear()
        if "project_loaded" in dirty:
            self._selected_title_id = ""
            self._last_render_key = None
            self._last_frame = None
        self._dirty_frame = True
        if dirty or self._last_render_key is None:
            self._sync_all_from_store()
        else:
            self._sync_transport_controls()
        self.refresh_tick()

    # ------------------------------------------------------------------
    # Active Video Clip Helpers
    # ------------------------------------------------------------------
    def _video_clips(self) -> list[Any]:
        proj = self.ctx.store.project
        video_track_ids = {t.id for t in proj.tracks if t.kind == "video"}
        clips = [c for c in proj.clips if c.kind in ("video", "image") or c.track_id in video_track_ids]
        clips.sort(key=lambda c: (c.start_s, c.track_id))
        return clips

    def _active_video_clip(self) -> Any | None:
        proj = self.ctx.store.project
        sel_id = proj.selected_clip_id
        vclips = self._video_clips()
        if not vclips:
            return None
        if sel_id:
            for c in vclips:
                if c.id == sel_id:
                    return c
        # Fall back to clip under playhead, else first video clip
        t = self._current_playhead_s()
        for c in vclips:
            if c.start_s <= t < c.end_s:
                return c
        return vclips[0]

    def _current_playhead_s(self) -> float:
        audio = getattr(self.ctx, "audio", None)
        if audio is not None and getattr(audio, "playing", False):
            return float(getattr(audio, "playhead_s", 0.0))
        return float(getattr(self.ctx.store.project, "playhead_s", 0.0))

    def _timeline_duration_s(self) -> float:
        dur = float(self.ctx.store.project.duration_s())
        return max(4.0, dur)

    # ------------------------------------------------------------------
    # Store -> UI Synchronization (Visibility-Gated, Guarded Against Loops)
    # ------------------------------------------------------------------
    def _on_store_project_loaded(self) -> None:
        if self._is_inactive():
            return
        self._selected_title_id = ""
        self._last_render_key = None
        self._last_frame = None
        self._dirty_frame = True
        if not self.isVisible():
            self._dirty_events.add("project_loaded")
            return
        self._sync_all_from_store()
        self.refresh_tick()

    def _on_store_project_changed(self) -> None:
        if self._is_inactive():
            return
        self._dirty_frame = True
        if not self.isVisible():
            self._dirty_events.add("project_changed")
            return
        self._sync_all_from_store()

    def _on_store_vault_changed(self) -> None:
        if self._is_inactive():
            return
        self._dirty_frame = True
        if not self.isVisible():
            self._dirty_events.add("vault_changed")
            return
        self._sync_all_from_store()

    def _on_store_selection_changed(self) -> None:
        if self._is_inactive():
            return
        self._dirty_frame = True
        if not self.isVisible():
            self._dirty_events.add("selection_changed")
            return
        self._sync_clip_selector_and_controls()

    def _on_store_transport_changed(self) -> None:
        if self._is_inactive():
            return
        self._dirty_frame = True
        if not self.isVisible():
            self._dirty_events.add("transport_changed")
            return
        self._sync_transport_controls()
        self._sync_keyframe_time_label()

    def _sync_all_from_store(self) -> None:
        if self._is_inactive():
            return
        self._sync_clip_selector_and_controls()
        self._sync_titles_controls()
        self._sync_ar_controls()
        self._sync_transport_controls()

    def _sync_clip_selector_and_controls(self) -> None:
        self._syncing = True
        try:
            proj = self.ctx.store.project
            vclips = self._video_clips()
            active = self._active_video_clip()
            track_names = {t.id: t.name.split(" ")[0] for t in proj.tracks}

            self.clip_combo.blockSignals(True)
            self.clip_combo.clear()
            if not vclips:
                self.clip_combo.addItem("No Video Clips on Timeline", "")
                self.btn_create_test.setStyleSheet(_pill_style(True, COLORS.get("amber", "#f0a830")))
            else:
                self.btn_create_test.setStyleSheet(_pill_style(False, COLORS.get("cyan", "#38d9c0")))
                sel_idx = 0
                for idx, c in enumerate(vclips):
                    tprefix = track_names.get(c.track_id, c.track_id.upper())
                    label = f"{tprefix} • {c.name} ({c.start_s:.1f}s–{c.end_s:.1f}s)"
                    self.clip_combo.addItem(label, c.id)
                    if active is not None and c.id == active.id:
                        sel_idx = idx
                self.clip_combo.setCurrentIndex(sel_idx)
            self.clip_combo.blockSignals(False)

            has_clip = active is not None
            self._set_clip_controls_enabled(has_clip)

            if not has_clip:
                self.lbl_grade_target.setText("No Video Clip Selected")
                self._update_bypass_buttons(False)
                self.list_keyframes.clear()
                return

            tprefix = track_names.get(active.track_id, active.track_id.upper())
            self.lbl_grade_target.setText(f"{tprefix} • {active.name}")

            # Sync Color Grade
            g = active.grade
            self._update_bypass_buttons(bool(g.bypass))
            cur_look = str(g.look or "neutral").lower()
            for lk, btn in self._look_buttons.items():
                is_act = lk == cur_look
                btn.setChecked(is_act)
                btn.setStyleSheet(_pill_style(is_act, COLORS.get("amber", "#f0a830")))

            for key, dial in self._grade_dials.items():
                dial.setValue(float(getattr(g, key, 0.0)), block_signal=True)

            # Sync Motion / Transform / Crop / Blend
            tf = active.transform
            for key, dial in self._tf_dials.items():
                dial.setValue(float(getattr(tf, key, 0.0 if key != "scale" and key != "opacity" else 1.0)), block_signal=True)

            self.chk_flip_h.setChecked(bool(tf.flip_h))
            self.chk_flip_v.setChecked(bool(tf.flip_v))

            b_idx = self.combo_blend.findData(str(tf.blend_mode or "normal").lower())
            if b_idx >= 0:
                self.combo_blend.setCurrentIndex(b_idx)

            for key, (sl, lbl) in self._crop_sliders.items():
                pct = int(round(max(0.0, min(0.49, float(getattr(tf, key, 0.0)))) * 100.0))
                sl.setValue(pct)
                lbl.setText(f"{pct}%")

            # Sync Transitions
            ti_idx = self.combo_trans_in.findData(str(active.transition_in or "cut").lower())
            if ti_idx >= 0:
                self.combo_trans_in.setCurrentIndex(ti_idx)
            self.spin_trans_in.setValue(float(active.transition_in_s))

            to_idx = self.combo_trans_out.findData(str(active.transition_out or "cut").lower())
            if to_idx >= 0:
                self.combo_trans_out.setCurrentIndex(to_idx)
            self.spin_trans_out.setValue(float(active.transition_out_s))

            # Sync Keyframe List
            self._sync_keyframes_list(active)
            self._sync_kf_value_for_current_prop(active)
            self._sync_keyframe_time_label()
        finally:
            self._syncing = False

    def _set_clip_controls_enabled(self, enabled: bool) -> None:
        self.btn_bypass_top.setEnabled(enabled)
        self.btn_bypass_rack.setEnabled(enabled)
        self.btn_reset_grade.setEnabled(enabled)
        self.btn_reset_tf.setEnabled(enabled)
        for btn in self._look_buttons.values():
            btn.setEnabled(enabled)
        for dial in self._grade_dials.values():
            dial.setEnabled(enabled)
        for dial in self._tf_dials.values():
            dial.setEnabled(enabled)
        self.chk_flip_h.setEnabled(enabled)
        self.chk_flip_v.setEnabled(enabled)
        self.combo_blend.setEnabled(enabled)
        for sl, _lbl in self._crop_sliders.values():
            sl.setEnabled(enabled)
        self.combo_trans_in.setEnabled(enabled)
        self.spin_trans_in.setEnabled(enabled)
        self.combo_trans_out.setEnabled(enabled)
        self.spin_trans_out.setEnabled(enabled)
        self.combo_kf_prop.setEnabled(enabled)
        self.combo_kf_easing.setEnabled(enabled)
        self.spin_kf_value.setEnabled(enabled)
        self.btn_kf_add.setEnabled(enabled)
        self.btn_kf_del.setEnabled(enabled)
        self.list_keyframes.setEnabled(enabled)

    def _update_bypass_buttons(self, bypassed: bool) -> None:
        for btn in (self.btn_bypass_top, self.btn_bypass_rack):
            btn.blockSignals(True)
            btn.setChecked(bypassed)
            btn.setText("A/B: RAW" if bypassed else "A/B Bypass")
            btn.setStyleSheet(_pill_style(bypassed, COLORS.get("amber", "#f0a830")))
            btn.blockSignals(False)

    def _sync_keyframes_list(self, clip: Any) -> None:
        self.list_keyframes.clear()
        sorted_kfs = sorted(clip.keyframes, key=lambda k: (float(k.time_s), str(k.prop)))
        for idx, kf in enumerate(sorted_kfs):
            text = f"t={kf.time_s:05.2f}s  |  {kf.prop} = {kf.value:.2f}  ({kf.easing})"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, (float(kf.time_s), str(kf.prop), float(kf.value), str(kf.easing)))
            self.list_keyframes.addItem(item)

    def _sync_keyframe_time_label(self) -> None:
        clip = self._active_video_clip()
        if clip is None:
            self.lbl_kf_time.setText("Local t: —")
            return
        local_t = max(0.0, min(clip.duration_s, self._current_playhead_s() - clip.start_s))
        self.lbl_kf_time.setText(f"Local t: {local_t:.2f}s")

    def _sync_kf_value_for_current_prop(self, clip: Any | None = None) -> None:
        c = clip if clip is not None else self._active_video_clip()
        prop = str(self.combo_kf_prop.currentData() or "opacity")
        for pid, _plabel, lo, hi, step in KEYFRAME_PROPS:
            if pid == prop:
                self.spin_kf_value.blockSignals(True)
                self.spin_kf_value.setRange(lo, hi)
                self.spin_kf_value.setSingleStep(step)
                if c is not None:
                    local_t = max(0.0, min(c.duration_s, self._current_playhead_s() - c.start_s))
                    ev = evaluate_keyframes(c, local_t)
                    if prop in ev:
                        val = float(ev[prop])
                    elif hasattr(c.transform, prop):
                        val = float(getattr(c.transform, prop))
                    elif hasattr(c.grade, prop):
                        val = float(getattr(c.grade, prop))
                    else:
                        val = 0.0
                    self.spin_kf_value.setValue(val)
                self.spin_kf_value.blockSignals(False)
                break

    def _sync_titles_controls(self) -> None:
        self._syncing = True
        try:
            titles = list(self.ctx.store.project.titles)
            self.list_titles.blockSignals(True)
            self.list_titles.clear()
            selected_row = -1
            for idx, ttl in enumerate(titles):
                flag = "ON" if ttl.enabled else "OFF"
                label = f"[{flag}] {ttl.text or '(Untitled)'}  ({ttl.start_s:.1f}s–{ttl.start_s + ttl.duration_s:.1f}s)"
                item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, ttl.id)
                self.list_titles.addItem(item)
                if ttl.id == self._selected_title_id:
                    selected_row = idx
            if selected_row < 0 and titles:
                selected_row = 0
                self._selected_title_id = titles[0].id
            if selected_row >= 0:
                self.list_titles.setCurrentRow(selected_row)
            else:
                self._selected_title_id = ""
            self.list_titles.blockSignals(False)

            ttl = self.ctx.store.get_title(self._selected_title_id) if self._selected_title_id else None
            has_t = ttl is not None
            for w in (
                self.btn_del_title,
                self.chk_title_enabled,
                self.edit_title_text,
                self.edit_title_sub,
                self.slider_title_x,
                self.slider_title_y,
                self.spin_title_size,
                self.spin_title_start,
                self.spin_title_dur,
                self.spin_title_fade,
            ):
                w.setEnabled(has_t)

            if ttl is not None:
                self.chk_title_enabled.setChecked(bool(ttl.enabled))
                if self.edit_title_text.text() != ttl.text:
                    self.edit_title_text.setText(ttl.text)
                if self.edit_title_sub.text() != ttl.subtitle:
                    self.edit_title_sub.setText(ttl.subtitle)
                xp = int(round(max(0.05, min(0.95, float(ttl.x))) * 100))
                yp = int(round(max(0.05, min(0.95, float(ttl.y))) * 100))
                self.slider_title_x.setValue(xp)
                self.lbl_title_x.setText(f"{xp}%")
                self.slider_title_y.setValue(yp)
                self.lbl_title_y.setText(f"{yp}%")
                self.spin_title_size.setValue(int(ttl.font_size))
                self.spin_title_start.setValue(float(ttl.start_s))
                self.spin_title_dur.setValue(float(ttl.duration_s))
                self.spin_title_fade.setValue(float(ttl.fade_s))
        finally:
            self._syncing = False

    def _sync_ar_controls(self) -> None:
        self._syncing = True
        try:
            ar = self.ctx.store.project.audio_reactive
            self.chk_ar_enabled.setChecked(bool(ar.enabled))

            st_idx = self.combo_ar_style.findData(str(ar.style or "spectrum_bars").lower())
            if st_idx >= 0:
                self.combo_ar_style.setCurrentIndex(st_idx)

            src_idx = self.combo_ar_source.findData(str(ar.source or "master").lower())
            if src_idx >= 0:
                self.combo_ar_source.setCurrentIndex(src_idx)

            self.dial_ar_sens.setValue(float(ar.sensitivity), block_signal=True)
            self.dial_ar_opacity.setValue(float(ar.opacity), block_signal=True)

            yoff_int = int(round(max(-0.5, min(0.5, float(ar.y_offset))) * 100.0))
            self.slider_ar_yoff.setValue(yoff_int)
            self.lbl_ar_yoff.setText(f"{yoff_int / 100.0:+.2f}")

            cur_col = str(ar.color or "#38d9c0").lower()
            for col_hex, btn in self._reactive_color_btns.items():
                active = col_hex == cur_col
                btn.setChecked(active)
                btn.setStyleSheet(_pill_style(active, col_hex))
        finally:
            self._syncing = False

    def _sync_transport_controls(self) -> None:
        playing = bool(getattr(self.ctx.audio, "playing", False))
        self.btn_play.setText("❚❚ Pause" if playing else "▶ Play")
        self.btn_play.setStyleSheet(_pill_style(playing, COLORS.get("cyan", "#38d9c0")))

        t = self._current_playhead_s()
        fps = float(getattr(self.ctx.store.project, "fps", 30.0) or 30.0)
        self.lbl_timecode.setText(_format_timecode(t, fps))

        if not self._scrubbing:
            dur = self._timeline_duration_s()
            pos = int(round(max(0.0, min(1.0, t / max(0.01, dur))) * 10000))
            self.scrub_slider.blockSignals(True)
            self.scrub_slider.setValue(pos)
            self.scrub_slider.blockSignals(False)

    # ------------------------------------------------------------------
    # UI Event Handlers -> StudioStore
    # ------------------------------------------------------------------
    def _on_clip_combo_changed(self, idx: int) -> None:
        if self._syncing or idx < 0:
            return
        clip_id = str(self.clip_combo.itemData(idx) or "")
        if not clip_id:
            return
        clip = self.ctx.store.get_clip(clip_id)
        if clip is None:
            return
        self.ctx.store.select_clip(clip_id)
        # If playhead is outside the selected clip, jump just inside so the user sees it immediately
        t = self._current_playhead_s()
        if t < clip.start_s or t >= clip.end_s:
            target = clip.start_s + min(0.25, clip.duration_s * 0.2)
            self.ctx.audio.seek(target)
            self.ctx.store.set_playhead(target, persist=False)
        self._dirty_frame = True

    def _on_create_test_video(self) -> None:
        if self._test_worker is not None and self._test_worker.isRunning():
            return
        proj = self.ctx.store.project
        self.btn_create_test.setEnabled(False)
        self.btn_create_test.setText("Generating...")
        worker = _TestCardWorker(
            width=min(1280, int(proj.width or 1280)),
            height=min(720, int(proj.height or 720)),
            fps=int(round(proj.fps or 30)),
            parent=self,
        )
        worker.finished_path.connect(self._on_test_video_ready)
        worker.failed.connect(self._on_test_video_failed)
        self._test_worker = worker
        worker.start()

    def _on_test_video_ready(self, mp4_path: str) -> None:
        if self._is_inactive():
            return
        self.btn_create_test.setEnabled(True)
        self.btn_create_test.setText("+ Test Clip")
        try:
            asset = self.ctx.store.import_media_file(
                mp4_path,
                source="testcard",
                tags=["testcard", "video"],
                display_name="VTX SMPTE Test Card",
            )
            vtracks = [t for t in self.ctx.store.project.tracks if t.kind == "video"]
            target_track = vtracks[0] if vtracks else self.ctx.store.add_track(name="V1 Main Video", kind="video")
            clip = self.ctx.store.add_clip(
                track_id=target_track.id,
                asset_id=asset.id,
                start_s=0.0,
                name="SMPTE Test Card",
                kind="video",
            )
            self.ctx.store.select_clip(clip.id)
            self.ctx.audio.seek(0.2)
            self.ctx.store.set_playhead(0.2, persist=True)
            self.ctx.store.notify_toast("Created & vaulted SMPTE Test Video Clip on V1.", level="ok")
            self._dirty_frame = True
        except Exception as exc:
            self.ctx.store.notify_toast(f"Test video import failed: {exc}", level="error")

    def _on_test_video_failed(self, err: str) -> None:
        if self._is_inactive():
            return
        self.btn_create_test.setEnabled(True)
        self.btn_create_test.setText("+ Test Clip")
        self.ctx.store.notify_toast(f"Test video generation failed: {err}", level="error")

    def _on_safe_zones_toggled(self, checked: bool) -> None:
        self._safe_zones = bool(checked)
        self.btn_safe_zones.setStyleSheet(_pill_style(self._safe_zones, COLORS.get("cyan", "#38d9c0")))
        self._dirty_frame = True

    def _set_scope_mode(self, mode: str) -> None:
        self._scope_mode = mode
        for key, btn in self._scope_mode_btns.items():
            active = key == mode
            btn.setChecked(active)
            btn.setStyleSheet(_pill_style(active, COLORS.get("cyan", "#38d9c0")))
        for key, box in self._scope_boxes.items():
            box.setVisible(mode == "all" or key == mode)
        self._dirty_frame = True
        if self.isVisible():
            if getattr(self.ctx, "async_renderer", None) is not None:
                self.refresh_tick()
            elif self._last_frame is not None:
                self._update_scopes(self._last_frame)

    def _on_play_pause(self) -> None:
        self.ctx.audio.toggle()
        self._dirty_frame = True
        self._sync_transport_controls()

    def _on_stop(self) -> None:
        self.ctx.audio.stop(rewind=True)
        self.ctx.store.set_playhead(self.ctx.audio.playhead_s, persist=True)
        self._dirty_frame = True
        self._sync_transport_controls()

    def _step_frame(self, delta_frames: int) -> None:
        if getattr(self.ctx.audio, "playing", False):
            self.ctx.audio.pause()
        fps = max(1.0, float(getattr(self.ctx.store.project, "fps", 30.0) or 30.0))
        t = max(0.0, self._current_playhead_s() + delta_frames / fps)
        self.ctx.audio.seek(t)
        self.ctx.store.set_playhead(t, persist=False)
        self._dirty_frame = True

    def _on_scrub_pressed(self) -> None:
        self._scrubbing = True

    def _on_scrub_released(self) -> None:
        self._scrubbing = False
        t = self._current_playhead_s()
        self.ctx.store.set_playhead(t, persist=True)
        self._dirty_frame = True

    def _on_scrub_changed(self, value: int) -> None:
        if not self._scrubbing:
            return
        dur = self._timeline_duration_s()
        t = (value / 10000.0) * dur
        self.ctx.audio.seek(t)
        self.ctx.store.set_playhead(t, persist=False)
        self._dirty_frame = True

    # Color Grade Handlers (Gesture-Coalesced Undo)
    def _on_grade_bypass_toggled(self, checked: bool) -> None:
        if self._syncing:
            return
        clip = self._active_video_clip()
        if clip is None:
            return
        self._update_bypass_buttons(bool(checked))
        self.ctx.store.update_clip(
            clip.id,
            push_undo=True,
            undo_key=f"grade:{clip.id}:bypass",
            grade={"bypass": bool(checked)},
        )
        self._dirty_frame = True

    def _on_look_selected(self, look_key: str) -> None:
        if self._syncing:
            return
        clip = self._active_video_clip()
        if clip is None:
            return
        self.ctx.store.update_clip(
            clip.id,
            push_undo=True,
            undo_key=f"grade:{clip.id}:look",
            grade={"look": look_key, "bypass": False},
        )
        self._dirty_frame = True

    def _on_grade_dial_changed(self, key: str, value: float) -> None:
        if self._syncing:
            return
        clip = self._active_video_clip()
        if clip is None:
            return
        self.ctx.store.update_clip(
            clip.id,
            push_undo=True,
            undo_key=f"grade:{clip.id}:{key}",
            grade={key: float(value)},
        )
        self._dirty_frame = True

    def _on_reset_grade(self) -> None:
        clip = self._active_video_clip()
        if clip is None:
            return
        self.ctx.store.update_clip(clip.id, push_undo=True, grade=VideoGrade())
        self.ctx.store.notify_toast(f"Reset color grade for '{clip.name}'.")
        self._dirty_frame = True

    # Motion / Transform / Transitions Handlers (Gesture-Coalesced Undo)
    def _on_transform_changed(self, key: str, value: Any, push_undo: bool = True) -> None:
        if self._syncing:
            return
        clip = self._active_video_clip()
        if clip is None:
            return
        self.ctx.store.update_clip(
            clip.id,
            push_undo=bool(push_undo),
            undo_key=f"tf:{clip.id}:{key}",
            transform={key: value},
        )
        self._dirty_frame = True

    def _on_blend_changed(self, _idx: int) -> None:
        if self._syncing:
            return
        mode = str(self.combo_blend.currentData() or "normal")
        self._on_transform_changed("blend_mode", mode, push_undo=True)

    def _on_crop_changed(self, key: str, pct: int) -> None:
        if key in self._crop_sliders:
            self._crop_sliders[key][1].setText(f"{int(pct)}%")
        if self._syncing:
            return
        self._on_transform_changed(key, float(pct) / 100.0, push_undo=True)

    def _on_reset_transform(self) -> None:
        clip = self._active_video_clip()
        if clip is None:
            return
        self.ctx.store.update_clip(clip.id, push_undo=True, transform=VideoTransform())
        self.ctx.store.notify_toast(f"Reset transform for '{clip.name}'.")
        self._dirty_frame = True

    def _on_transitions_changed(self) -> None:
        if self._syncing:
            return
        clip = self._active_video_clip()
        if clip is None:
            return
        self.ctx.store.update_clip(
            clip.id,
            push_undo=True,
            undo_key=f"trans:{clip.id}",
            transition_in=str(self.combo_trans_in.currentData() or "cut"),
            transition_in_s=float(self.spin_trans_in.value()),
            transition_out=str(self.combo_trans_out.currentData() or "cut"),
            transition_out_s=float(self.spin_trans_out.value()),
        )
        self._dirty_frame = True

    # Keyframe Handlers
    def _on_kf_prop_changed(self, _idx: int) -> None:
        if self._syncing:
            return
        self._sync_kf_value_for_current_prop()

    def _on_add_update_keyframe(self) -> None:
        clip = self._active_video_clip()
        if clip is None:
            return
        local_t = round(max(0.0, min(clip.duration_s, self._current_playhead_s() - clip.start_s)), 3)
        prop = str(self.combo_kf_prop.currentData() or "opacity")
        easing = str(self.combo_kf_easing.currentData() or "linear")
        val = float(self.spin_kf_value.value())

        new_kfs = [
            kf
            for kf in clip.keyframes
            if not (str(kf.prop) == prop and abs(float(kf.time_s) - local_t) <= 0.04)
        ]
        new_kfs.append(Keyframe(time_s=local_t, prop=prop, value=val, easing=easing))
        new_kfs.sort(key=lambda k: (float(k.time_s), str(k.prop)))
        self.ctx.store.update_clip(clip.id, push_undo=True, keyframes=new_kfs)
        self._dirty_frame = True

    def _on_delete_keyframe(self) -> None:
        clip = self._active_video_clip()
        item = self.list_keyframes.currentItem()
        if clip is None or item is None:
            return
        data = item.data(Qt.ItemDataRole.UserRole)
        if not data:
            return
        t_sel, prop_sel, _v, _e = data
        new_kfs = [
            kf
            for kf in clip.keyframes
            if not (str(kf.prop) == prop_sel and abs(float(kf.time_s) - float(t_sel)) <= 0.005)
        ]
        self.ctx.store.update_clip(clip.id, push_undo=True, keyframes=new_kfs)
        self._dirty_frame = True

    def _on_keyframe_clicked(self, item: QListWidgetItem) -> None:
        clip = self._active_video_clip()
        data = item.data(Qt.ItemDataRole.UserRole)
        if clip is None or not data:
            return
        t_local, prop, val, easing = data
        target_t = clip.start_s + float(t_local)
        self.ctx.audio.seek(target_t)
        self.ctx.store.set_playhead(target_t, persist=False)

        self._syncing = True
        try:
            pidx = self.combo_kf_prop.findData(prop)
            if pidx >= 0:
                self.combo_kf_prop.setCurrentIndex(pidx)
            eidx = self.combo_kf_easing.findData(easing)
            if eidx >= 0:
                self.combo_kf_easing.setCurrentIndex(eidx)
            self.spin_kf_value.setValue(float(val))
        finally:
            self._syncing = False
        self._dirty_frame = True

    # Title Overlay Handlers
    def _on_add_title(self) -> None:
        t = self._current_playhead_s()
        ttl = self.ctx.store.add_title(
            text="VTX PRODUCER",
            subtitle="BROADCAST EDITION",
            start_s=round(t, 2),
            duration_s=5.0,
        )
        self._selected_title_id = ttl.id
        self._sync_titles_controls()
        self._dirty_frame = True

    def _on_delete_title(self) -> None:
        if not self._selected_title_id:
            return
        self.ctx.store.delete_title(self._selected_title_id)
        self._selected_title_id = ""
        self._sync_titles_controls()
        self._dirty_frame = True

    def _on_title_selection_changed(self, current: QListWidgetItem | None, _prev: QListWidgetItem | None) -> None:
        if self._syncing or current is None:
            return
        self._selected_title_id = str(current.data(Qt.ItemDataRole.UserRole) or "")
        self._sync_titles_controls()

    def _on_title_field_edited(self, field: str = "edit") -> None:
        if self._syncing or not self._selected_title_id:
            return
        xp = self.slider_title_x.value()
        yp = self.slider_title_y.value()
        self.lbl_title_x.setText(f"{xp}%")
        self.lbl_title_y.setText(f"{yp}%")
        self.ctx.store.update_title(
            self._selected_title_id,
            push_undo=True,
            undo_key=f"title:{self._selected_title_id}:{field}",
            enabled=bool(self.chk_title_enabled.isChecked()),
            text=self.edit_title_text.text(),
            subtitle=self.edit_title_sub.text(),
            x=xp / 100.0,
            y=yp / 100.0,
            font_size=int(self.spin_title_size.value()),
            start_s=float(self.spin_title_start.value()),
            duration_s=float(self.spin_title_dur.value()),
            fade_s=float(self.spin_title_fade.value()),
        )
        self._dirty_frame = True

    # Audio-Reactive HUD Handlers
    def _on_ar_changed(self, field: str = "edit") -> None:
        if self._syncing:
            return
        yoff = self.slider_ar_yoff.value() / 100.0
        self.lbl_ar_yoff.setText(f"{yoff:+.2f}")
        self.ctx.store.update_audio_reactive(
            push_undo=True,
            undo_key=f"ar:{field}",
            enabled=bool(self.chk_ar_enabled.isChecked()),
            style=str(self.combo_ar_style.currentData() or "spectrum_bars"),
            source=str(self.combo_ar_source.currentData() or "master"),
            sensitivity=float(self.dial_ar_sens.value()),
            opacity=float(self.dial_ar_opacity.value()),
            y_offset=float(yoff),
        )
        self._dirty_frame = True

    def _on_ar_color_preset(self, primary: str, accent: str) -> None:
        if self._syncing:
            return
        self.ctx.store.update_audio_reactive(
            push_undo=True,
            undo_key="ar:color",
            color=primary,
            accent=accent,
        )
        self._dirty_frame = True

    # ------------------------------------------------------------------
    # Live Refresh Tick (~28 Hz from VTXMainWindow; <5 ms async dispatch)
    # ------------------------------------------------------------------
    def _get_live_reactive_snapshot(self) -> dict[str, Any] | None:
        ar = self.ctx.store.project.audio_reactive
        source = str(ar.source or "master").lower()
        if source == "radio":
            radio = getattr(self.ctx, "radio", None)
            if radio is not None and hasattr(radio, "get_reactive_snapshot"):
                try:
                    return radio.get_reactive_snapshot()
                except Exception:
                    return None
        audio = getattr(self.ctx, "audio", None)
        if audio is None or not hasattr(audio, "get_reactive_snapshot"):
            return None
        try:
            return audio.get_reactive_snapshot()
        except Exception:
            return None

    def _update_scopes(self, frame_rgb: np.ndarray) -> None:
        single = self._scope_mode != "all"
        sw = 460 if single else 300
        sh = 180 if single else 140
        if self._scope_mode in ("all", "parade"):
            self.scope_parade.set_frame(render_rgb_parade(frame_rgb, width=sw, height=sh))
        if self._scope_mode in ("all", "luma"):
            self.scope_luma.set_frame(render_luma_waveform(frame_rgb, width=sw, height=sh))
        if self._scope_mode in ("all", "hist"):
            self.scope_hist.set_frame(render_histogram(frame_rgb, width=sw, height=sh))

    def _on_async_frame_ready(self, result: Any) -> None:
        if self._is_inactive() or not self.isVisible() or not isinstance(result, dict):
            return
        req_id = int(result.get("request_id", 0) or 0)
        if req_id < self._applied_req_seq:
            return
        self._applied_req_seq = req_id

        frame = result.get("frame")
        t = float(result.get("time_s", self._current_playhead_s()))
        proj = self.ctx.store.project
        fps = float(getattr(proj, "fps", 30.0) or 30.0)
        tc = _format_timecode(t, fps)
        clip = self._active_video_clip()
        badge = ""
        if clip is not None:
            badge = "RAW • BYPASS" if clip.grade.bypass else f"LOOK: {clip.grade.look.upper()}"

        self.monitor.set_overlay(safe_zones=self._safe_zones, timecode=tc, badge=badge)
        self.monitor.set_frame(frame)
        if frame is not None:
            self._last_frame = frame

        scopes = result.get("scopes")
        if isinstance(scopes, dict):
            parade = scopes.get("parade")
            luma = scopes.get("luma")
            hist = scopes.get("histogram")
            if parade is not None and self._scope_mode in ("all", "parade"):
                self.scope_parade.set_frame(parade)
            if luma is not None and self._scope_mode in ("all", "luma"):
                self.scope_luma.set_frame(luma)
            if hist is not None and self._scope_mode in ("all", "hist"):
                self.scope_hist.set_frame(hist)

    def refresh_tick(self) -> None:
        """Called at ~28 Hz by VTXMainWindow. Non-blocking (<5 ms); strict no-op when hidden."""
        if self._is_inactive() or not self.isVisible():
            return

        proj = self.ctx.store.project
        t = self._current_playhead_s()
        playing = bool(getattr(self.ctx.audio, "playing", False))
        radio_playing = bool(getattr(getattr(self.ctx, "radio", None), "playing", False))
        ar_enabled = bool(proj.audio_reactive.enabled)

        self._sync_transport_controls()
        if playing:
            self._sync_keyframe_time_label()

        clip = self._active_video_clip()
        clip_id = clip.id if clip is not None else ""
        interactive = playing or self._scrubbing
        render_key = (round(t, 3), clip_id, self._safe_zones, ar_enabled, self._scope_mode, interactive)

        need_render = (
            self._dirty_frame
            or playing
            or (ar_enabled and (playing or radio_playing))
            or (render_key != self._last_render_key)
        )
        if not need_render:
            return

        self._dirty_frame = False
        self._last_render_key = render_key
        snap = self._get_live_reactive_snapshot() if ar_enabled else None

        if interactive:
            out_w, out_h = 640, 360
        else:
            out_w = max(320, int(proj.width or 1280))
            out_h = max(180, int(proj.height or 720))

        self._scope_tick_div += 1
        compute_scopes = (not interactive) or (self._scope_tick_div % 2 == 0)

        async_renderer = getattr(self.ctx, "async_renderer", None)
        if async_renderer is not None:
            self._render_req_seq += 1
            req_id = self._render_req_seq
            proj_snap = proj.to_dict() if hasattr(proj, "to_dict") else proj
            async_renderer.request_frame(
                request_id=req_id,
                project_snapshot=proj_snap,
                vault=self.ctx.vault,
                time_s=t,
                out_w=out_w,
                out_h=out_h,
                reactive_snapshot=snap,
                compute_scopes=compute_scopes,
                scope_mode=self._scope_mode,
                callback=lambda res: None if self._is_inactive() else self._sig_frame_ready.emit(res),
                selected_clip_id=clip_id,
            )
            if playing and hasattr(async_renderer, "prefetch"):
                fps = max(1.0, float(getattr(proj, "fps", 30.0) or 30.0))
                async_renderer.prefetch(proj_snap, self.ctx.vault, t + 1.0 / fps, out_w, out_h)
            return

        # Graceful fallback when async_renderer is absent
        try:
            frame = self.ctx.compositor.render_frame(
                proj,
                self.ctx.vault,
                t,
                out_w=out_w,
                out_h=out_h,
                reactive_snapshot=snap,
                selected_clip_id=clip_id,
            )
        except Exception:
            frame = None

        fps = float(getattr(proj, "fps", 30.0) or 30.0)
        tc = _format_timecode(t, fps)
        badge = ""
        if clip is not None:
            badge = "RAW • BYPASS" if clip.grade.bypass else f"LOOK: {clip.grade.look.upper()}"

        self.monitor.set_overlay(safe_zones=self._safe_zones, timecode=tc, badge=badge)
        self.monitor.set_frame(frame)

        if frame is not None:
            self._last_frame = frame
            if compute_scopes:
                self._update_scopes(frame)


__all__ = ["VideoDesignWorkspace"]
