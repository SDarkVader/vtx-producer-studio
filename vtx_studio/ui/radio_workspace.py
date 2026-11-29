"""Independent VTX Radio Deck & 18-Parameter Character Rack Workspace.

Completely decoupled from the video/timeline transport:
- Left Column: Now Playing display, Independent Radio Transport (Prev, Play/Pause,
  Next, Shuffle, Repeat off/one/all, Tuning Static toggle, Static Burst), Tactile
  Deck Dials (Endless Tuning, Endless Jog, Volume), Direct Studio Binding card
  (Send Raw -> Timeline, Bounce Rack FX -> Vault & Timeline, Toggle Live Radio
  Record Tap), and Persistent MediaVault Radio Library (Search, Import Files,
  Import Folder, double-click to play, remove without deleting from vault).
- Right Column: 9 authentic Character Rack presets, A/B Bypass, Two-Tap Reset,
  and 3 clean RotaryDial banks covering all 18 Character Rack parameters persisted
  live through StudioStore.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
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
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from vtx_studio.audio.radio import load_radio_presets
from vtx_studio.audio.recorder import RADIO_TAP_ID, RADIO_TAP_NAME, canonicalize_device_id
from vtx_studio.core.models import DEFAULT_RADIO_PARAMS
from vtx_studio.ui.theme import COLORS
from vtx_studio.ui.widgets import (
    RotaryDial,
    SectionCard,
    TwoTapResetButton,
)

AUDIO_FILE_FILTER = (
    "Audio Files (*.wav *.mp3 *.flac *.ogg *.opus *.m4a *.aac *.aif *.aiff);;All Files (*.*)"
)


def _fmt_mmss(seconds: float) -> str:
    s = max(0, int(round(float(seconds))))
    return f"{s // 60:02d}:{s % 60:02d}"


def _pill_style(active: bool, accent: str = "") -> str:
    acc = accent or COLORS.get("amber", "#f0a830")
    bg = COLORS.get("elevated", "#17343f")
    card = COLORS.get("card", "#112832")
    border = COLORS.get("border", "#214654")
    text = COLORS.get("text", "#e6f2f4")
    muted = COLORS.get("muted", "#86aab4")
    if active:
        return (
            f"QPushButton {{ background: {acc}; color: #061015; font-weight: 700; "
            f"border: 1px solid {acc}; border-radius: 5px; padding: 5px 10px; }}"
        )
    return (
        f"QPushButton {{ background: {card}; color: {text}; font-weight: 600; "
        f"border: 1px solid {border}; border-radius: 5px; padding: 5px 10px; }}"
        f"QPushButton:hover {{ background: {bg}; border-color: {acc}; }}"
        f"QPushButton:disabled {{ color: {muted}; border-color: {border}; }}"
    )


class _RadioBounceWorker(QThread):
    """Background worker to offline-render active Radio track + 18-param Character Rack to MediaVault."""

    completed = Signal(object)  # MediaAsset
    failed = Signal(str)

    def __init__(self, radio_engine: Any, apply_rack: bool = True, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._radio = radio_engine
        self._apply_rack = bool(apply_rack)

    def run(self) -> None:
        try:
            asset = self._radio.render_current_to_vault(apply_rack=self._apply_rack)
            self.completed.emit(asset)
        except Exception as exc:
            self.failed.emit(str(exc))


class RadioWorkspace(QWidget):
    """Faithful, tactile VTX Radio Deck + 18-Parameter Character Rack."""

    _sig_radio_changed = Signal()
    _sig_project_changed = Signal()
    _sig_project_loaded = Signal()
    _sig_vault_changed = Signal()

    def __init__(self, ctx: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx

        self._syncing: bool = False
        self._disposed: bool = False
        self._seeking: bool = False
        self._dirty_events: set[str] = set()
        self._tune_accum: float = 0.0
        self._static_flash_until: float = 0.0
        self._bounce_worker: _RadioBounceWorker | None = None
        self._unsubs: list[Any] = []

        self._presets: dict[str, dict[str, Any]] = self._resolve_presets()
        self._preset_buttons: dict[str, QPushButton] = {}
        self._rack_dials: dict[str, RotaryDial] = {}
        self._playlist_cache_sig: tuple[Any, ...] | None = None

        self._build_ui()
        self._connect_store()
        self._sync_all_from_store()

    def _resolve_presets(self) -> dict[str, dict[str, Any]]:
        radio = getattr(self.ctx, "radio", None)
        if radio is not None:
            loader = getattr(radio, "load_presets", None)
            if callable(loader):
                try:
                    data = loader()
                    if isinstance(data, dict) and data:
                        return data
                except Exception:
                    pass
            existing = getattr(radio, "presets", None)
            if isinstance(existing, dict) and existing:
                return existing
        return load_radio_presets()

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

        left_col = self._build_left_column()
        right_col = self._build_right_column()

        self.main_splitter.addWidget(left_col)
        self.main_splitter.addWidget(right_col)
        self.main_splitter.setStretchFactor(0, 44)
        self.main_splitter.setStretchFactor(1, 56)
        self.main_splitter.setSizes([540, 760])

        root.addWidget(self.main_splitter, 1)

    def _build_left_column(self) -> QWidget:
        panel = QWidget(self)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        # 1. Now Playing + Transport + Tactile Dials Card
        deck_card = SectionCard("VTX Radio Deck", accent=COLORS.get("amber", "#f0a830"), parent=panel)

        # Header live status + tuning static indicator
        hdr_w = QWidget(deck_card)
        hl = QHBoxLayout(hdr_w)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(6)

        self.lbl_static_indicator = QLabel("STATIC ARMED", hdr_w)
        self.lbl_static_indicator.setStyleSheet(
            f"color: {COLORS.get('amber', '#f0a830')}; background: {COLORS.get('bg', '#081419')}; "
            f"border: 1px solid {COLORS.get('border', '#214654')}; border-radius: 4px; "
            f"padding: 2px 7px; font-size: 10px; font-weight: 700; letter-spacing: 0.6px;"
        )
        hl.addWidget(self.lbl_static_indicator)

        self.lbl_on_air = QLabel("STANDBY", hdr_w)
        self.lbl_on_air.setStyleSheet(
            f"color: {COLORS.get('muted', '#86aab4')}; background: {COLORS.get('bg', '#081419')}; "
            f"border: 1px solid {COLORS.get('border', '#214654')}; border-radius: 4px; "
            f"padding: 2px 8px; font-size: 10px; font-weight: 700; letter-spacing: 0.8px;"
        )
        hl.addWidget(self.lbl_on_air)
        deck_card.set_header_widget(hdr_w)

        # Now Playing Display Screen
        screen = QFrame(deck_card)
        screen.setStyleSheet(
            f"QFrame {{ background: {COLORS.get('bg', '#081419')}; "
            f"border: 1px solid {COLORS.get('border', '#214654')}; border-radius: 8px; }}"
        )
        sl = QVBoxLayout(screen)
        sl.setContentsMargins(12, 10, 12, 10)
        sl.setSpacing(6)

        self.lbl_track_title = QLabel("No Track Loaded — Import Audio Files or Folder", screen)
        self.lbl_track_title.setWordWrap(True)
        self.lbl_track_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_track_title.setStyleSheet(
            f"color: {COLORS.get('text', '#e6f2f4')}; font-size: 15px; font-weight: 700; "
            f"border: none; background: transparent;"
        )
        sl.addWidget(self.lbl_track_title)

        self.lbl_track_meta = QLabel("Independent Deck • Feeds Music / Radio Strip", screen)
        self.lbl_track_meta.setWordWrap(True)
        self.lbl_track_meta.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_track_meta.setStyleSheet(
            f"color: {COLORS.get('muted', '#86aab4')}; font-family: Consolas, monospace; "
            f"font-size: 11px; border: none; background: transparent;"
        )
        sl.addWidget(self.lbl_track_meta)

        # Seek Slider + Elapsed / Total Readout
        seek_row = QHBoxLayout()
        seek_row.setSpacing(8)
        self.lbl_elapsed = QLabel("00:00", screen)
        self.lbl_elapsed.setStyleSheet(
            f"color: {COLORS.get('amber', '#f0a830')}; font-family: Consolas, monospace; "
            f"font-size: 11px; font-weight: 700; border: none; background: transparent;"
        )
        self.seek_slider = QSlider(Qt.Orientation.Horizontal, screen)
        self.seek_slider.setRange(0, 1000)
        self.seek_slider.sliderPressed.connect(self._on_seek_pressed)
        self.seek_slider.sliderReleased.connect(self._on_seek_released)
        self.seek_slider.valueChanged.connect(self._on_seek_changed)

        self.lbl_total = QLabel("00:00", screen)
        self.lbl_total.setStyleSheet(
            f"color: {COLORS.get('muted', '#86aab4')}; font-family: Consolas, monospace; "
            f"font-size: 11px; border: none; background: transparent;"
        )
        seek_row.addWidget(self.lbl_elapsed)
        seek_row.addWidget(self.seek_slider, 1)
        seek_row.addWidget(self.lbl_total)
        sl.addLayout(seek_row)
        deck_card.add_widget(screen)

        # Independent Radio Transport Bar
        trans_row1 = QHBoxLayout()
        trans_row1.setSpacing(6)

        self.btn_prev = QPushButton("⏮ Prev", deck_card)
        self.btn_prev.setStyleSheet(_pill_style(False, COLORS.get("amber", "#f0a830")))
        self.btn_prev.clicked.connect(self._on_prev_track)

        self.btn_play_pause = QPushButton("▶ Play Radio", deck_card)
        self.btn_play_pause.setMinimumHeight(32)
        self.btn_play_pause.setStyleSheet(_pill_style(False, COLORS.get("amber", "#f0a830")))
        self.btn_play_pause.clicked.connect(self._on_toggle_play)

        self.btn_next = QPushButton("Next ⏭", deck_card)
        self.btn_next.setStyleSheet(_pill_style(False, COLORS.get("amber", "#f0a830")))
        self.btn_next.clicked.connect(self._on_next_track)

        trans_row1.addWidget(self.btn_prev)
        trans_row1.addWidget(self.btn_play_pause, 1)
        trans_row1.addWidget(self.btn_next)
        deck_card.add_layout(trans_row1)

        trans_row2 = QHBoxLayout()
        trans_row2.setSpacing(6)

        self.btn_shuffle = QPushButton("Shuffle", deck_card)
        self.btn_shuffle.setCheckable(True)
        self.btn_shuffle.setStyleSheet(_pill_style(False, COLORS.get("cyan", "#38d9c0")))
        self.btn_shuffle.toggled.connect(self._on_shuffle_toggled)

        self.btn_repeat = QPushButton("Repeat: ALL", deck_card)
        self.btn_repeat.setStyleSheet(_pill_style(True, COLORS.get("cyan", "#38d9c0")))
        self.btn_repeat.clicked.connect(self._on_repeat_cycle)

        self.btn_tuning_static = QPushButton("Tuning Static", deck_card)
        self.btn_tuning_static.setCheckable(True)
        self.btn_tuning_static.setStyleSheet(_pill_style(True, COLORS.get("amber", "#f0a830")))
        self.btn_tuning_static.toggled.connect(self._on_tuning_static_toggled)

        self.btn_static_burst = QPushButton("Static Burst", deck_card)
        self.btn_static_burst.setToolTip("Trigger classic 2400 Hz radio tuning static burst")
        self.btn_static_burst.setStyleSheet(_pill_style(False, COLORS.get("amber", "#f0a830")))
        self.btn_static_burst.clicked.connect(self._on_static_burst)

        trans_row2.addWidget(self.btn_shuffle)
        trans_row2.addWidget(self.btn_repeat)
        trans_row2.addWidget(self.btn_tuning_static)
        trans_row2.addWidget(self.btn_static_burst)
        deck_card.add_layout(trans_row2)

        # Tactile Deck Dials (Endless Tuning, Endless Jog, Volume)
        dials_row = QHBoxLayout()
        dials_row.setSpacing(14)

        self.dial_tuning = RotaryDial(
            label="TUNING",
            min_val=0.0,
            max_val=1.0,
            default_val=0.5,
            endless=True,
            accent=COLORS.get("amber", "#f0a830"),
            size=64,
            parent=deck_card,
        )
        self.dial_tuning.setToolTip("Endless station tuner — drags & wheels switch stations with static burst")
        self.dial_tuning.deltaMoved.connect(self._on_tuning_dial_delta)

        self.dial_jog = RotaryDial(
            label="JOG",
            min_val=0.0,
            max_val=1.0,
            default_val=0.5,
            endless=True,
            accent=COLORS.get("cyan", "#38d9c0"),
            size=64,
            parent=deck_card,
        )
        self.dial_jog.setToolTip("Endless fine-seek jog wheel")
        self.dial_jog.deltaMoved.connect(self._on_jog_dial_delta)

        self.dial_volume = RotaryDial(
            label="VOLUME",
            min_val=0.0,
            max_val=1.0,
            default_val=0.85,
            decimals=2,
            accent=COLORS.get("amber", "#f0a830"),
            size=64,
            parent=deck_card,
        )
        self.dial_volume.valueChanged.connect(self._on_volume_changed)

        dials_row.addStretch(1)
        dials_row.addWidget(self.dial_tuning)
        dials_row.addWidget(self.dial_jog)
        dials_row.addWidget(self.dial_volume)
        dials_row.addStretch(1)
        deck_card.add_layout(dials_row)

        layout.addWidget(deck_card)

        # 2. Direct Studio Binding Card
        bind_card = SectionCard("Bind to Multi-Track Studio", accent=COLORS.get("amber", "#f0a830"), parent=panel)
        bind_grid = QGridLayout()
        bind_grid.setSpacing(6)

        self.btn_send_raw = QPushButton("Send Raw → Timeline", bind_card)
        self.btn_send_raw.setToolTip("Place active Radio asset directly onto the Music/Radio track at the playhead")
        self.btn_send_raw.setStyleSheet(_pill_style(False, COLORS.get("cyan", "#38d9c0")))
        self.btn_send_raw.clicked.connect(self._on_send_raw_to_timeline)

        self.btn_bounce_rack = QPushButton("Bounce Rack FX → Timeline", bind_card)
        self.btn_bounce_rack.setToolTip("Offline-render active track through the 18-param Character Rack to MediaVault & Timeline")
        self.btn_bounce_rack.setStyleSheet(_pill_style(False, COLORS.get("amber", "#f0a830")))
        self.btn_bounce_rack.clicked.connect(self._on_bounce_rack_to_timeline)

        self.btn_live_tap = QPushButton("Toggle Live Radio Record Tap", bind_card)
        self.btn_live_tap.setCheckable(True)
        self.btn_live_tap.setToolTip("Arm the Music/Radio timeline track with 'Radio Deck Live Output' for live dial/rack capture")
        self.btn_live_tap.setStyleSheet(_pill_style(False, COLORS.get("danger", "#f05a5a")))
        self.btn_live_tap.clicked.connect(self._on_toggle_live_record_tap)

        bind_grid.addWidget(self.btn_send_raw, 0, 0)
        bind_grid.addWidget(self.btn_bounce_rack, 0, 1)
        bind_grid.addWidget(self.btn_live_tap, 1, 0, 1, 2)
        bind_card.add_layout(bind_grid)

        self.lbl_bind_status = QLabel("Ready to route Radio audio into Multi-Track Studio.", bind_card)
        self.lbl_bind_status.setWordWrap(True)
        self.lbl_bind_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_bind_status.setStyleSheet(
            f"color: {COLORS.get('muted', '#86aab4')}; font-size: 11px;"
        )
        bind_card.add_widget(self.lbl_bind_status)
        layout.addWidget(bind_card)

        # 3. Persistent Radio Playlist Card
        lib_card = SectionCard("Persistent Radio Playlist", accent=COLORS.get("cyan", "#38d9c0"), parent=panel)

        self.lbl_playlist_count = QLabel("0 tracks", lib_card)
        self.lbl_playlist_count.setStyleSheet(
            f"color: {COLORS.get('muted', '#86aab4')}; font-size: 11px; font-family: Consolas, monospace;"
        )
        lib_card.set_header_widget(self.lbl_playlist_count)

        lib_bar = QHBoxLayout()
        lib_bar.setSpacing(6)
        self.edit_search = QLineEdit(lib_card)
        self.edit_search.setPlaceholderText("Filter vaulted radio tracks...")
        self.edit_search.textChanged.connect(self._refresh_playlist_widget)
        lib_bar.addWidget(self.edit_search, 1)

        self.btn_import_files = QPushButton("+ Files", lib_card)
        self.btn_import_files.setToolTip("Import Audio Files into persistent MediaVault & Radio Playlist")
        self.btn_import_files.setStyleSheet(_pill_style(False, COLORS.get("cyan", "#38d9c0")))
        self.btn_import_files.clicked.connect(self._on_import_files)
        lib_bar.addWidget(self.btn_import_files)

        self.btn_import_folder = QPushButton("+ Folder", lib_card)
        self.btn_import_folder.setToolTip("Import entire Audio Folder into persistent MediaVault & Radio Playlist")
        self.btn_import_folder.setStyleSheet(_pill_style(False, COLORS.get("amber", "#f0a830")))
        self.btn_import_folder.clicked.connect(self._on_import_folder)
        lib_bar.addWidget(self.btn_import_folder)
        lib_card.add_layout(lib_bar)

        self.list_playlist = QListWidget(lib_card)
        self.list_playlist.setMinimumHeight(140)
        self.list_playlist.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.list_playlist.itemDoubleClicked.connect(self._on_playlist_item_activated)
        lib_card.add_widget(self.list_playlist, 1)

        lib_foot = QHBoxLayout()
        lib_foot.setSpacing(6)
        self.btn_play_selected = QPushButton("▶ Play Selected", lib_card)
        self.btn_play_selected.setStyleSheet(_pill_style(False, COLORS.get("cyan", "#38d9c0")))
        self.btn_play_selected.clicked.connect(self._on_play_selected_item)

        self.btn_remove_from_pl = QPushButton("Remove from Playlist", lib_card)
        self.btn_remove_from_pl.setToolTip("Removes from Radio playlist only — file remains safely in MediaVault")
        self.btn_remove_from_pl.setStyleSheet(_pill_style(False, COLORS.get("danger", "#f05a5a")))
        self.btn_remove_from_pl.clicked.connect(self._on_remove_selected_from_playlist)

        self.lbl_linked_folders = QLabel("", lib_card)
        self.lbl_linked_folders.setStyleSheet(
            f"color: {COLORS.get('muted', '#86aab4')}; font-size: 10px;"
        )
        lib_foot.addWidget(self.btn_play_selected)
        lib_foot.addWidget(self.btn_remove_from_pl)
        lib_foot.addStretch(1)
        lib_foot.addWidget(self.lbl_linked_folders)
        lib_card.add_layout(lib_foot)

        layout.addWidget(lib_card, 1)
        return panel

    def _build_right_column(self) -> QWidget:
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setMinimumWidth(480)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        page = QWidget(scroll)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(4, 0, 4, 8)
        layout.setSpacing(10)

        # Top Bar: 9 Authentic Presets + A/B Bypass + Reset Rack
        preset_card = SectionCard(
            "18-Parameter Character Rack — Presets",
            accent=COLORS.get("amber", "#f0a830"),
            parent=page,
        )

        hdr_controls = QWidget(preset_card)
        hcl = QHBoxLayout(hdr_controls)
        hcl.setContentsMargins(0, 0, 0, 0)
        hcl.setSpacing(6)

        self.btn_rack_bypass = QPushButton("A/B Bypass", hdr_controls)
        self.btn_rack_bypass.setCheckable(True)
        self.btn_rack_bypass.setToolTip("Bypass all 18 Character Rack DSP stages for instant A/B comparison")
        self.btn_rack_bypass.setStyleSheet(_pill_style(False, COLORS.get("amber", "#f0a830")))
        self.btn_rack_bypass.toggled.connect(self._on_rack_bypass_toggled)
        hcl.addWidget(self.btn_rack_bypass)

        self.btn_reset_rack = TwoTapResetButton("Reset Rack", "Confirm Reset?", parent=hdr_controls)
        self.btn_reset_rack.confirmed.connect(self._on_reset_rack)
        hcl.addWidget(self.btn_reset_rack)
        preset_card.set_header_widget(hdr_controls)

        pgrid = QGridLayout()
        pgrid.setSpacing(6)
        preset_names = list(self._presets.keys())
        for idx, pname in enumerate(preset_names):
            btn = QPushButton(pname.replace("&", "&&"), preset_card)
            btn.setCheckable(True)
            btn.setMinimumHeight(30)
            btn.setStyleSheet(_pill_style(False, COLORS.get("amber", "#f0a830")))
            btn.clicked.connect(lambda _c=False, name=pname: self._on_preset_clicked(name))
            self._preset_buttons[pname] = btn
            pgrid.addWidget(btn, idx // 3, idx % 3)
        preset_card.add_layout(pgrid)
        layout.addWidget(preset_card)

        # Group 1: Tone & Filter (6 parameters: hp, lp, bass, mid, midFreq, treble)
        tone_card = SectionCard("Tone & Filter", accent=COLORS.get("cyan", "#38d9c0"), parent=page)
        tone_grid = QGridLayout()
        tone_grid.setSpacing(8)
        tone_specs = (
            ("hp", "High-Pass", 10.0, 2000.0, 10.0, " Hz", 0, COLORS.get("cyan", "#38d9c0")),
            ("lp", "Low-Pass", 500.0, 20000.0, 20000.0, " Hz", 0, COLORS.get("cyan", "#38d9c0")),
            ("bass", "Bass", -12.0, 12.0, 0.0, " dB", 1, COLORS.get("amber", "#f0a830")),
            ("mid", "Mid", -12.0, 12.0, 0.0, " dB", 1, COLORS.get("amber", "#f0a830")),
            ("midFreq", "Mid Freq", 200.0, 6000.0, 1000.0, " Hz", 0, COLORS.get("cyan", "#38d9c0")),
            ("treble", "Treble", -12.0, 12.0, 0.0, " dB", 1, COLORS.get("amber", "#f0a830")),
        )
        for idx, (key, label, lo, hi, default, unit, dec, acc) in enumerate(tone_specs):
            dial = RotaryDial(
                label=label,
                min_val=lo,
                max_val=hi,
                default_val=default,
                unit=unit,
                decimals=dec,
                accent=acc,
                size=52,
                parent=tone_card,
            )
            dial.valueChanged.connect(lambda val, k=key: self._on_rack_param_changed(k, val))
            self._rack_dials[key] = dial
            tone_grid.addWidget(dial, 0, idx, Qt.AlignmentFlag.AlignHCenter)
        tone_card.add_layout(tone_grid)
        layout.addWidget(tone_card)

        # Group 2: Character & Space (10 parameters: drive, driveMix, wobble, wobbleRate, width, pan, echo, echoTime, space, hiss)
        char_card = SectionCard("Character & Space", accent=COLORS.get("amber", "#f0a830"), parent=page)
        char_grid = QGridLayout()
        char_grid.setSpacing(6)
        char_specs = (
            ("drive", "Drive", 0.0, 1.0, 0.0, "", 2, COLORS.get("amber", "#f0a830")),
            ("driveMix", "Drive Mix", 0.0, 1.0, 0.5, "", 2, COLORS.get("amber", "#f0a830")),
            ("wobble", "Wobble", 0.0, 1.0, 0.0, "", 2, COLORS.get("cyan", "#38d9c0")),
            ("wobbleRate", "Wobble Hz", 0.5, 10.0, 3.0, " Hz", 1, COLORS.get("cyan", "#38d9c0")),
            ("width", "Width", 0.0, 2.0, 1.0, "", 2, COLORS.get("cyan", "#38d9c0")),
            ("pan", "Pan", -1.0, 1.0, 0.0, "", 2, COLORS.get("cyan", "#38d9c0")),
            ("echo", "Echo", 0.0, 1.0, 0.0, "", 2, COLORS.get("amber", "#f0a830")),
            ("echoTime", "Echo Time", 0.06, 1.0, 0.25, " s", 2, COLORS.get("amber", "#f0a830")),
            ("space", "Space", 0.0, 1.0, 0.0, "", 2, COLORS.get("cyan", "#38d9c0")),
            ("hiss", "Tape Hiss", 0.0, 1.0, 0.0, "", 2, COLORS.get("amber", "#f0a830")),
        )
        for idx, (key, label, lo, hi, default, unit, dec, acc) in enumerate(char_specs):
            dial = RotaryDial(
                label=label,
                min_val=lo,
                max_val=hi,
                default_val=default,
                unit=unit,
                decimals=dec,
                accent=acc,
                size=52,
                parent=char_card,
            )
            dial.valueChanged.connect(lambda val, k=key: self._on_rack_param_changed(k, val))
            self._rack_dials[key] = dial
            char_grid.addWidget(dial, idx // 5, idx % 5, Qt.AlignmentFlag.AlignHCenter)
        char_card.add_layout(char_grid)
        layout.addWidget(char_card)

        # Group 3: Tape Speed (2 parameters: speed + keepPitch)
        speed_card = SectionCard("Tape Speed & Pitch Lock", accent=COLORS.get("cyan", "#38d9c0"), parent=page)
        speed_row = QHBoxLayout()
        speed_row.setSpacing(14)

        self.dial_speed = RotaryDial(
            label="Speed",
            min_val=0.5,
            max_val=2.0,
            default_val=1.0,
            unit="x",
            decimals=2,
            accent=COLORS.get("amber", "#f0a830"),
            size=60,
            parent=speed_card,
        )
        self.dial_speed.valueChanged.connect(lambda val: self._on_rack_param_changed("speed", val))
        self._rack_dials["speed"] = self.dial_speed
        speed_row.addWidget(self.dial_speed)

        right_speed = QVBoxLayout()
        right_speed.setSpacing(8)
        self.chk_keep_pitch = QCheckBox("Keep Pitch (OLA Time-Stretch)", speed_card)
        self.chk_keep_pitch.setChecked(True)
        self.chk_keep_pitch.toggled.connect(self._on_keep_pitch_toggled)
        right_speed.addWidget(self.chk_keep_pitch)

        quick_row = QHBoxLayout()
        quick_row.setSpacing(6)
        for label, spd in (("0.75×", 0.75), ("0.85×", 0.85), ("1.00×", 1.0), ("1.25×", 1.25), ("1.50×", 1.5)):
            btn = QPushButton(label, speed_card)
            btn.setStyleSheet(_pill_style(False, COLORS.get("cyan", "#38d9c0")))
            btn.clicked.connect(lambda _c=False, v=spd: self._set_quick_speed(v))
            quick_row.addWidget(btn)
        right_speed.addLayout(quick_row)
        speed_row.addLayout(right_speed, 1)

        speed_card.add_layout(speed_row)
        layout.addWidget(speed_card)

        layout.addStretch(1)
        scroll.setWidget(page)
        return scroll

    # ------------------------------------------------------------------
    # Store Wiring (Thread-Safe via Qt Signals)
    # ------------------------------------------------------------------
    def _is_inactive(self) -> bool:
        return self._disposed or bool(getattr(self.ctx, "_closed", False))

    def _connect_store(self) -> None:
        self._sig_radio_changed.connect(self._on_store_radio_changed, Qt.ConnectionType.QueuedConnection)
        self._sig_project_changed.connect(self._on_store_project_changed, Qt.ConnectionType.QueuedConnection)
        self._sig_project_loaded.connect(self._on_store_project_loaded, Qt.ConnectionType.QueuedConnection)
        self._sig_vault_changed.connect(self._on_store_vault_changed, Qt.ConnectionType.QueuedConnection)

        store = getattr(self.ctx, "store", None)
        if store is not None:
            self._unsubs.append(
                store.subscribe("radio_changed", lambda _p=None: None if self._is_inactive() else self._sig_radio_changed.emit())
            )
            self._unsubs.append(
                store.subscribe("project_changed", lambda _p=None: None if self._is_inactive() else self._sig_project_changed.emit())
            )
            self._unsubs.append(
                store.subscribe("project_loaded", lambda _p=None: None if self._is_inactive() else self._sig_project_loaded.emit())
            )
            self._unsubs.append(
                store.subscribe("vault_changed", lambda _p=None: None if self._is_inactive() else self._sig_vault_changed.emit())
            )

    def _on_store_radio_changed(self) -> None:
        if self._is_inactive():
            return
        if not self.isVisible():
            self._dirty_events.add("radio_changed")
            return
        self._sync_all_from_store()

    def _on_store_project_changed(self) -> None:
        if self._is_inactive():
            return
        if not self.isVisible():
            self._dirty_events.add("project_changed")
            return
        self._sync_all_from_store()

    def _on_store_project_loaded(self) -> None:
        if self._is_inactive():
            return
        self._playlist_cache_sig = None
        if not self.isVisible():
            self._dirty_events.add("project_loaded")
            return
        self._sync_all_from_store()
        self.refresh_tick()

    def _on_store_vault_changed(self) -> None:
        if self._is_inactive():
            return
        self._playlist_cache_sig = None
        if not self.isVisible():
            self._dirty_events.add("vault_changed")
            return
        self._sync_all_from_store()

    def cleanup(self) -> None:
        """Unsubscribe store listeners and stop any background bounce worker cleanly before shutdown."""
        self._disposed = True
        for unsub in self._unsubs:
            try:
                unsub()
            except Exception:
                pass
        self._unsubs.clear()
        worker = self._bounce_worker
        if worker is not None:
            try:
                if worker.isRunning():
                    worker.requestInterruption()
                    worker.quit()
                    worker.wait(1500)
            except Exception:
                pass
            self._bounce_worker = None

    def closeEvent(self, event: Any) -> None:
        self.cleanup()
        super().closeEvent(event)

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if self._is_inactive():
            return
        dirty = set(self._dirty_events)
        self._dirty_events.clear()
        if "project_loaded" in dirty or "vault_changed" in dirty:
            self._playlist_cache_sig = None
        self._sync_all_from_store()
        self.refresh_tick()

    # ------------------------------------------------------------------
    # Store -> UI Synchronization (Guarded Against Feedback Loops)
    # ------------------------------------------------------------------
    def _music_radio_track(self) -> Any | None:
        tracks = self.ctx.store.project.tracks
        # Prefer canonical A2 Music / Radio track, else any track named music/radio, else first audio track
        for t in tracks:
            if t.kind == "audio" and t.id == "a2":
                return t
        for t in tracks:
            if t.kind == "audio" and ("radio" in t.name.lower() or "music" in t.name.lower()):
                return t
        for t in tracks:
            if t.kind == "audio":
                return t
        return None

    def _sync_all_from_store(self) -> None:
        if self._is_inactive():
            return
        self._syncing = True
        try:
            rs = self.ctx.store.project.radio

            # Transport & toggles
            playing = bool(getattr(self.ctx.radio, "playing", False))
            self._update_play_state_ui(playing)

            self.btn_shuffle.setChecked(bool(rs.shuffle))
            self.btn_shuffle.setStyleSheet(_pill_style(bool(rs.shuffle), COLORS.get("cyan", "#38d9c0")))

            rep = str(rs.repeat or "all").lower()
            rep_labels = {"all": "Repeat: ALL", "one": "Repeat: ONE", "off": "Repeat: OFF"}
            self.btn_repeat.setText(rep_labels.get(rep, "Repeat: ALL"))
            self.btn_repeat.setStyleSheet(_pill_style(rep != "off", COLORS.get("cyan", "#38d9c0")))

            self.btn_tuning_static.setChecked(bool(rs.tuning_static))
            self.btn_tuning_static.setStyleSheet(_pill_style(bool(rs.tuning_static), COLORS.get("amber", "#f0a830")))
            self._update_static_indicator()

            # Volume dial
            self.dial_volume.setValue(float(max(0.0, min(1.0, rs.volume))), block_signal=True)

            # Rack A/B Bypass & Preset highlight
            bypass = bool(rs.rack_bypass)
            self.btn_rack_bypass.setChecked(bypass)
            self.btn_rack_bypass.setText("A/B: DRY" if bypass else "A/B Bypass")
            self.btn_rack_bypass.setStyleSheet(_pill_style(bypass, COLORS.get("amber", "#f0a830")))

            active_preset = str(rs.preset or "")
            for pname, btn in self._preset_buttons.items():
                is_act = (pname == active_preset) or (active_preset == "Studio Clean" and pname == "Flat")
                btn.setChecked(is_act)
                btn.setStyleSheet(_pill_style(is_act, COLORS.get("amber", "#f0a830")))

            # 18 Character Rack Parameters
            params = rs.params if isinstance(rs.params, dict) else DEFAULT_RADIO_PARAMS
            for key, dial in self._rack_dials.items():
                default = float(DEFAULT_RADIO_PARAMS.get(key, 0.0))
                dial.setValue(float(params.get(key, default)), block_signal=True)
            self.chk_keep_pitch.setChecked(bool(params.get("keepPitch", True)))

            # Live Radio Record Tap button state (canonical ID check)
            mtrk = self._music_radio_track()
            tap_armed = bool(
                mtrk is not None
                and mtrk.record_armed
                and canonicalize_device_id(mtrk.input_device, kind="audio") == RADIO_TAP_ID
            )
            self.btn_live_tap.setChecked(tap_armed)
            if tap_armed and mtrk is not None:
                self.btn_live_tap.setText(f"● Live Radio Record Tap ARMED ({mtrk.name})")
                self.btn_live_tap.setStyleSheet(_pill_style(True, COLORS.get("danger", "#f05a5a")))
            else:
                self.btn_live_tap.setText("Toggle Live Radio Record Tap")
                self.btn_live_tap.setStyleSheet(_pill_style(False, COLORS.get("danger", "#f05a5a")))

            # Linked folders badge
            n_folders = len(rs.linked_folders)
            self.lbl_linked_folders.setText(f"{n_folders} linked folder{'s' if n_folders != 1 else ''}" if n_folders else "")
            if n_folders:
                self.lbl_linked_folders.setToolTip("\n".join(rs.linked_folders))

            # Playlist & Now Playing
            self._sync_now_playing_header()
            self._refresh_playlist_widget()
        finally:
            self._syncing = False

    def _update_play_state_ui(self, playing: bool) -> None:
        self.btn_play_pause.setText("❚❚ Pause Radio" if playing else "▶ Play Radio")
        self.btn_play_pause.setStyleSheet(_pill_style(playing, COLORS.get("amber", "#f0a830")))
        if playing:
            self.lbl_on_air.setText("● ON AIR")
            self.lbl_on_air.setStyleSheet(
                f"color: #061015; background: {COLORS.get('amber', '#f0a830')}; "
                f"border: 1px solid {COLORS.get('amber', '#f0a830')}; border-radius: 4px; "
                f"padding: 2px 8px; font-size: 10px; font-weight: 800; letter-spacing: 0.8px;"
            )
        else:
            self.lbl_on_air.setText("STANDBY")
            self.lbl_on_air.setStyleSheet(
                f"color: {COLORS.get('muted', '#86aab4')}; background: {COLORS.get('bg', '#081419')}; "
                f"border: 1px solid {COLORS.get('border', '#214654')}; border-radius: 4px; "
                f"padding: 2px 8px; font-size: 10px; font-weight: 700; letter-spacing: 0.8px;"
            )

    def _update_static_indicator(self) -> None:
        rs = self.ctx.store.project.radio
        flashing = time.monotonic() < self._static_flash_until
        if flashing:
            self.lbl_static_indicator.setText("⚡ TUNING STATIC")
            self.lbl_static_indicator.setStyleSheet(
                f"color: #061015; background: {COLORS.get('amber', '#f0a830')}; "
                f"border: 1px solid {COLORS.get('amber', '#f0a830')}; border-radius: 4px; "
                f"padding: 2px 7px; font-size: 10px; font-weight: 800;"
            )
        elif rs.tuning_static:
            self.lbl_static_indicator.setText("STATIC: ON")
            self.lbl_static_indicator.setStyleSheet(
                f"color: {COLORS.get('amber', '#f0a830')}; background: {COLORS.get('bg', '#081419')}; "
                f"border: 1px solid {COLORS.get('border', '#214654')}; border-radius: 4px; "
                f"padding: 2px 7px; font-size: 10px; font-weight: 700;"
            )
        else:
            self.lbl_static_indicator.setText("STATIC: OFF")
            self.lbl_static_indicator.setStyleSheet(
                f"color: {COLORS.get('muted', '#86aab4')}; background: {COLORS.get('bg', '#081419')}; "
                f"border: 1px solid {COLORS.get('border', '#214654')}; border-radius: 4px; "
                f"padding: 2px 7px; font-size: 10px; font-weight: 600;"
            )

    def _sync_now_playing_header(self) -> None:
        status = self.ctx.radio.get_status()
        asset = self.ctx.radio.get_current_asset()
        total_tracks = int(status.get("playlist_count", 0))
        cur_idx = int(status.get("current_index", 0))
        dur = float(
            self.ctx.radio.current_track_duration_s()
            if hasattr(self.ctx.radio, "current_track_duration_s")
            else status.get("duration_s", 0.0)
        )
        pos = float(
            self.ctx.radio.current_position_s()
            if hasattr(self.ctx.radio, "current_position_s")
            else status.get("position_s", 0.0)
        )
        if dur > 0.0:
            pos = max(0.0, min(dur, pos))
        else:
            pos = 0.0

        if asset is None:
            self.lbl_track_title.setText("No Track Loaded — Import Audio Files or Folder")
            self.lbl_track_meta.setText("Independent Radio Transport • Persistent MediaVault Library")
            self.lbl_elapsed.setText("00:00")
            self.lbl_total.setText("00:00")
            if not self._seeking:
                self.seek_slider.blockSignals(True)
                self.seek_slider.setValue(0)
                self.seek_slider.blockSignals(False)
            return

        self.lbl_track_title.setText(str(asset.name))
        ext = Path(str(asset.vault_path or asset.original_path or "")).suffix.lstrip(".").upper() or "AUDIO"
        sr_khz = f"{asset.sample_rate / 1000.0:.1f} kHz" if asset.sample_rate else "48.0 kHz"
        ch_lbl = "Stereo" if asset.channels >= 2 else "Mono"
        self.lbl_track_meta.setText(
            f"Track {cur_idx + 1}/{max(1, total_tracks)}  •  {ext}  •  {sr_khz} {ch_lbl}  •  {_fmt_mmss(dur)}  •  VAULTED"
        )
        self.lbl_elapsed.setText(_fmt_mmss(pos))
        self.lbl_total.setText(_fmt_mmss(dur))

        if not self._seeking:
            frac = max(0.0, min(1.0, pos / dur)) if dur > 1e-3 else 0.0
            self.seek_slider.blockSignals(True)
            self.seek_slider.setValue(int(round(frac * 1000)))
            self.seek_slider.blockSignals(False)

    def _refresh_playlist_widget(self) -> None:
        query = self.edit_search.text().strip().lower()
        assets = self.ctx.radio.list_playlist_assets()
        rs = self.ctx.store.project.radio
        cur_idx = int(rs.current_index) if assets else -1
        playing = bool(getattr(self.ctx.radio, "playing", False))

        sig = (query, cur_idx, playing, tuple((a.id, a.name, round(float(a.duration), 1)) for a in assets))
        if sig == self._playlist_cache_sig:
            return
        self._playlist_cache_sig = sig

        prev_sel_id = ""
        cur_item = self.list_playlist.currentItem()
        if cur_item is not None:
            data = cur_item.data(Qt.ItemDataRole.UserRole)
            if isinstance(data, tuple) and len(data) >= 2:
                prev_sel_id = str(data[1])

        self.lbl_playlist_count.setText(f"{len(assets)} vaulted track{'s' if len(assets) != 1 else ''}")

        self.list_playlist.blockSignals(True)
        self.list_playlist.clear()
        restore_row = -1
        for orig_idx, asset in enumerate(assets):
            if query and query not in str(asset.name).lower():
                continue
            is_cur = orig_idx == cur_idx
            prefix = "▶ " if (is_cur and playing) else ("● " if is_cur else f"{orig_idx + 1:02d} ")
            label = f"{prefix}{asset.name}   [{_fmt_mmss(asset.duration)}]"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, (orig_idx, asset.id))
            if is_cur:
                font = item.font()
                font.setBold(True)
                item.setFont(font)
            self.list_playlist.addItem(item)
            if asset.id == prev_sel_id:
                restore_row = self.list_playlist.count() - 1
            elif restore_row < 0 and is_cur:
                restore_row = self.list_playlist.count() - 1

        if restore_row >= 0:
            self.list_playlist.setCurrentRow(restore_row)
        self.list_playlist.blockSignals(False)

    # ------------------------------------------------------------------
    # Independent Radio Transport & Deck Dial Handlers
    # ------------------------------------------------------------------
    def _on_prev_track(self) -> None:
        if self.ctx.store.project.radio.tuning_static:
            self._static_flash_until = time.monotonic() + 0.42
        self.ctx.radio.prev_track(manual=True)
        self._sync_all_from_store()

    def _on_next_track(self) -> None:
        if self.ctx.store.project.radio.tuning_static:
            self._static_flash_until = time.monotonic() + 0.42
        self.ctx.radio.next_track(manual=True)
        self._sync_all_from_store()

    def _on_toggle_play(self) -> None:
        self.ctx.radio.toggle()
        self._sync_all_from_store()

    def _on_shuffle_toggled(self, checked: bool) -> None:
        if self._syncing:
            return
        self.ctx.store.update_radio(push_undo=True, undo_key="radio:shuffle", shuffle=bool(checked))

    def _on_repeat_cycle(self) -> None:
        order = ("all", "one", "off")
        cur = str(self.ctx.store.project.radio.repeat or "all").lower()
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else "all"
        self.ctx.store.update_radio(push_undo=True, undo_key="radio:repeat", repeat=nxt)

    def _on_tuning_static_toggled(self, checked: bool) -> None:
        if self._syncing:
            return
        self.ctx.store.update_radio(push_undo=True, undo_key="radio:tuning_static", tuning_static=bool(checked))

    def _on_static_burst(self) -> None:
        self._static_flash_until = time.monotonic() + 0.42
        self.ctx.radio.trigger_tuning_burst()
        self._update_static_indicator()

    def _on_tuning_dial_delta(self, delta: float) -> None:
        self._tune_accum += float(delta)
        step = 0.22
        if abs(self._tune_accum) >= step:
            direction = 1 if self._tune_accum > 0 else -1
            self._tune_accum = 0.0
            if self.ctx.store.project.radio.tuning_static:
                self._static_flash_until = time.monotonic() + 0.42
            self.ctx.radio.tune_dial(direction, manual=True)
            self._update_static_indicator()

    def _on_jog_dial_delta(self, delta: float) -> None:
        # Fine seek proportional to endless jog rotation
        self.ctx.radio.jog(float(delta) * 5.0)
        self._sync_now_playing_header()

    def _on_volume_changed(self, value: float) -> None:
        if self._syncing:
            return
        self.ctx.store.update_radio(push_undo=True, undo_key="radio:volume", volume=float(value))

    def _on_seek_pressed(self) -> None:
        self._seeking = True

    def _on_seek_released(self) -> None:
        self._seeking = False
        dur = self.ctx.radio.current_track_duration_s()
        if dur > 0.0:
            self.ctx.radio.seek((self.seek_slider.value() / 1000.0) * dur)

    def _on_seek_changed(self, val: int) -> None:
        if not self._seeking:
            return
        dur = self.ctx.radio.current_track_duration_s()
        pos = (val / 1000.0) * dur
        self.lbl_elapsed.setText(_fmt_mmss(pos))
        self.ctx.radio.seek(pos)

    # ------------------------------------------------------------------
    # Direct Studio Binding Handlers
    # ------------------------------------------------------------------
    def _on_send_raw_to_timeline(self) -> None:
        asset = self.ctx.radio.get_current_asset()
        if asset is None:
            self.ctx.store.notify_toast("Load a Radio track first before sending to timeline.", level="warn")
            return
        trk = self._music_radio_track()
        if trk is None:
            trk = self.ctx.store.add_track(name="A2 Music / Radio", kind="audio")
        start_s = float(self.ctx.store.project.playhead_s)
        self.ctx.store.add_clip(
            track_id=trk.id,
            asset_id=asset.id,
            start_s=start_s,
            name=asset.name,
            kind="audio",
        )
        msg = f"Placed raw '{asset.name}' on {trk.name} @ {start_s:.2f}s"
        self.lbl_bind_status.setText(msg)
        self.ctx.store.notify_toast(msg, level="ok")

    def _on_bounce_rack_to_timeline(self) -> None:
        if self._bounce_worker is not None and self._bounce_worker.isRunning():
            return
        asset = self.ctx.radio.get_current_asset()
        if asset is None:
            self.ctx.store.notify_toast("Load a Radio track first before bouncing Rack FX.", level="warn")
            return
        self.btn_bounce_rack.setEnabled(False)
        self.btn_bounce_rack.setText("Bouncing Rack FX...")
        self.lbl_bind_status.setText(f"Offline-rendering '{asset.name}' through 18-param Character Rack...")

        worker = _RadioBounceWorker(self.ctx.radio, apply_rack=True, parent=self)
        worker.completed.connect(self._on_bounce_completed)
        worker.failed.connect(self._on_bounce_failed)
        self._bounce_worker = worker
        worker.start()

    def _on_bounce_completed(self, new_asset: Any) -> None:
        if self._is_inactive():
            return
        self.btn_bounce_rack.setEnabled(True)
        self.btn_bounce_rack.setText("Bounce Rack FX → Timeline")
        if new_asset is None:
            return
        trk = self._music_radio_track()
        if trk is None:
            trk = self.ctx.store.add_track(name="A2 Music / Radio", kind="audio")
        start_s = float(self.ctx.store.project.playhead_s)
        self.ctx.store.add_clip(
            track_id=trk.id,
            asset_id=new_asset.id,
            start_s=start_s,
            name=new_asset.name,
            kind="audio",
        )
        msg = f"Bounced '{new_asset.name}' to Vault & {trk.name} @ {start_s:.2f}s"
        self.lbl_bind_status.setText(msg)
        self.ctx.store.notify_toast(msg, level="ok")

    def _on_bounce_failed(self, err: str) -> None:
        if self._is_inactive():
            return
        self.btn_bounce_rack.setEnabled(True)
        self.btn_bounce_rack.setText("Bounce Rack FX → Timeline")
        self.lbl_bind_status.setText(f"Bounce failed: {err}")
        self.ctx.store.notify_toast(f"Radio bounce failed: {err}", level="error")

    def _on_toggle_live_record_tap(self, checked: bool) -> None:
        trk = self._music_radio_track()
        if trk is None:
            trk = self.ctx.store.add_track(name="A2 Music / Radio", kind="audio")
        if checked:
            self.ctx.store.update_track(
                trk.id,
                push_undo=True,
                record_armed=True,
                input_device=RADIO_TAP_ID,
            )
            msg = f"Armed {trk.name} with '{RADIO_TAP_NAME}' — press Record on Edit tab to capture live dial/rack sweeps."
            self.lbl_bind_status.setText(msg)
            self.ctx.store.notify_toast(msg, level="ok")
        else:
            self.ctx.store.update_track(
                trk.id,
                push_undo=True,
                record_armed=False,
            )
            self.lbl_bind_status.setText(f"Disarmed live Radio Record Tap on {trk.name}.")

    # ------------------------------------------------------------------
    # Persistent Playlist Handlers
    # ------------------------------------------------------------------
    def _on_import_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "Import Audio Files into VTX Radio Vault",
            "",
            AUDIO_FILE_FILTER,
        )
        if not paths:
            return
        added = self.ctx.radio.import_files(paths)
        if added:
            self.ctx.store.notify_toast(f"Vaulted & added {len(added)} track(s) to Radio Playlist.", level="ok")
        else:
            self.ctx.store.notify_toast("No supported audio files were imported.", level="warn")

    def _on_import_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self,
            "Import Audio Folder into VTX Radio Vault",
            "",
        )
        if not folder:
            return
        added = self.ctx.radio.import_folder(folder, recursive=True)
        # Persist linked_folders in app_meta so even new projects remember linked music folders
        try:
            self.ctx.store.project_store.set_meta(
                "linked_folders", list(self.ctx.store.project.radio.linked_folders)
            )
        except Exception:
            pass
        if added:
            self.ctx.store.notify_toast(
                f"Vaulted {len(added)} audio file(s) from '{Path(folder).name}'.", level="ok"
            )
        else:
            self.ctx.store.notify_toast(f"No supported audio files found in '{Path(folder).name}'.", level="warn")

    def _on_playlist_item_activated(self, item: QListWidgetItem) -> None:
        data = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(data, tuple) or len(data) < 2:
            return
        orig_idx = int(data[0])
        if self.ctx.store.project.radio.tuning_static:
            self._static_flash_until = time.monotonic() + 0.42
        self.ctx.radio.select_track(orig_idx, autoplay=True, manual=True)
        self._sync_all_from_store()

    def _on_play_selected_item(self) -> None:
        item = self.list_playlist.currentItem()
        if item is not None:
            self._on_playlist_item_activated(item)

    def _on_remove_selected_from_playlist(self) -> None:
        item = self.list_playlist.currentItem()
        if item is None:
            return
        data = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(data, tuple) or len(data) < 2:
            return
        asset_id = str(data[1])
        self.ctx.radio.remove_asset(asset_id)
        self.ctx.store.notify_toast("Removed track from Radio Playlist (kept safely in MediaVault).")

    # ------------------------------------------------------------------
    # 18-Parameter Character Rack Handlers (Single Commit + Gesture Undo)
    # ------------------------------------------------------------------
    def _on_preset_clicked(self, preset_name: str) -> None:
        if self._syncing:
            return
        rs = self.ctx.store.project.radio
        rs.rack_bypass = False
        self.ctx.radio.apply_preset(preset_name)
        self.ctx.store.notify_toast(f"Applied Radio Character preset: {preset_name}")

    def _on_rack_bypass_toggled(self, checked: bool) -> None:
        if self._syncing:
            return
        self.ctx.store.update_radio(push_undo=True, undo_key="radio:rack_bypass", rack_bypass=bool(checked))

    def _on_reset_rack(self) -> None:
        self.ctx.radio.reset_rack()
        self.ctx.store.notify_toast("Reset Radio 18-Parameter Character Rack to Flat.")

    def _on_rack_param_changed(self, key: str, value: float) -> None:
        if self._syncing:
            return
        self.ctx.store.update_radio(
            push_undo=True,
            undo_key=f"radio:{key}",
            params={key: float(value)},
        )

    def _on_keep_pitch_toggled(self, checked: bool) -> None:
        if self._syncing:
            return
        self.ctx.store.update_radio(
            push_undo=True,
            undo_key="radio:keepPitch",
            params={"keepPitch": bool(checked)},
        )

    def _set_quick_speed(self, speed_val: float) -> None:
        self.dial_speed.setValue(float(speed_val), block_signal=False)

    # ------------------------------------------------------------------
    # Live Refresh Tick (~25 Hz from VTXMainWindow; no-op when hidden)
    # ------------------------------------------------------------------
    def refresh_tick(self) -> None:
        """Called at ~25 Hz by VTXMainWindow. Strict no-op when tab is hidden."""
        if self._is_inactive() or not self.isVisible():
            return
        playing = bool(getattr(self.ctx.radio, "playing", False))
        self._update_play_state_ui(playing)
        self._update_static_indicator()
        self._sync_now_playing_header()
        self._refresh_playlist_widget()


__all__ = ["RadioWorkspace"]
