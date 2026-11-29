"""VTXMainWindow: Clean 5-tab studio shell, global drag-and-drop, shortcuts, header meters & panic.

100% pure raster PySide6 — ZERO WebGL / OpenGL.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QDragEnterEvent, QDropEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QDoubleSpinBox,
    QStackedWidget,
    QStatusBar,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from vtx_studio.core.ffmpeg_utils import AUDIO_EXTENSIONS, IMAGE_EXTENSIONS, VIDEO_EXTENSIONS
from vtx_studio.ui.edit_workspace import EditWorkspace
from vtx_studio.ui.theme import COLORS, toast_color_for_level
from vtx_studio.ui.widgets import MiniSpectrumWidget

ALL_MEDIA_EXTS = AUDIO_EXTENSIONS | VIDEO_EXTENSIONS | IMAGE_EXTENSIONS

TAB_DEFS: tuple[tuple[str, str], ...] = (
    ("edit", "1 Edit && Record"),
    ("video", "2 Video Design"),
    ("radio", "3 Radio && Music"),
    ("sound", "4 Sound Design"),
    ("mix", "5 Mix && Export"),
)


def _import_workspace_class(module_name: str, class_name: str):
    """Import sibling workspace class cleanly, returning a lightweight fallback only if unavailable."""
    try:
        mod = __import__(module_name, fromlist=[class_name])
        return getattr(mod, class_name)
    except Exception as exc:
        err_msg = str(exc)

        class _FallbackWorkspace(QWidget):
            def __init__(self, _ctx: Any, parent: QWidget | None = None) -> None:
                super().__init__(parent)
                lay = QVBoxLayout(self)
                lbl = QLabel(f"{class_name} unavailable:\n{err_msg}")
                lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                lbl.setProperty("muted", True)
                lay.addWidget(lbl)

            def refresh_tick(self) -> None:
                pass

        return _FallbackWorkspace


class VTXMainWindow(QMainWindow):
    """Main VTX Producer Studio desktop window hosting all 5 permanently mounted workspaces."""

    _toastSignal = Signal(str, str)
    _tabSignal = Signal(str)
    _projectSignal = Signal()
    _projectLoadedSignal = Signal()

    def __init__(self, ctx: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._syncing_header = False
        self._tab_order: list[str] = [tid for tid, _ in TAB_DEFS]
        self._tab_buttons: dict[str, QPushButton] = {}
        self._workspaces: dict[str, QWidget] = {}
        self._unsubs: list[Any] = []
        self._shutting_down = False

        self.setWindowTitle("VTX Producer Studio")
        self.setMinimumSize(1120, 720)
        self.setAcceptDrops(True)

        self._toastSignal.connect(self._show_toast_ui)
        self._tabSignal.connect(self._apply_active_tab_ui)
        self._projectSignal.connect(self._refresh_header_project_ui)
        self._projectLoadedSignal.connect(self._on_project_loaded_ui)

        self._build_ui()
        self._setup_shortcuts()
        self._connect_store()
        self._restore_window_state()

        # 28 Hz refresh loop for live meters, spectrum, playhead & active workspace
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(35)
        self._tick_timer.timeout.connect(self._on_refresh_tick)
        self._tick_timer.start()

        self._toast_clear_timer = QTimer(self)
        self._toast_clear_timer.setSingleShot(True)
        self._toast_clear_timer.setInterval(4500)
        self._toast_clear_timer.timeout.connect(self._clear_toast)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        root.addWidget(self._build_header_bar())

        # Permanently mounted 5-workspace stack (NEVER unmounted on tab switch!)
        self._stack = QStackedWidget(central)
        VideoDesignWorkspace = _import_workspace_class("vtx_studio.ui.video_design_workspace", "VideoDesignWorkspace")
        RadioWorkspace = _import_workspace_class("vtx_studio.ui.radio_workspace", "RadioWorkspace")
        SoundDesignWorkspace = _import_workspace_class("vtx_studio.ui.sound_design_workspace", "SoundDesignWorkspace")
        MixExportWorkspace = _import_workspace_class("vtx_studio.ui.mix_export_workspace", "MixExportWorkspace")

        creators = {
            "edit": EditWorkspace,
            "video": VideoDesignWorkspace,
            "radio": RadioWorkspace,
            "sound": SoundDesignWorkspace,
            "mix": MixExportWorkspace,
        }
        for tid in self._tab_order:
            ws = creators[tid](self.ctx, self._stack)
            self._workspaces[tid] = ws
            self._stack.addWidget(ws)

        root.addWidget(self._stack, 1)

        # Status Bar with Toast + Vault Path
        sb = QStatusBar(self)
        self.setStatusBar(sb)
        self._toast_lbl = QLabel("Ready — Pure Native Raster Engine (ZERO WebGL)")
        sb.addWidget(self._toast_lbl, 1)

        vault_lbl = QLabel(f"Vault: {self.ctx.vault.data_dir}")
        vault_lbl.setProperty("muted", True)
        vault_lbl.setStyleSheet("padding-right: 8px; font-size: 11px;")
        sb.addPermanentWidget(vault_lbl)

    def _build_header_bar(self) -> QWidget:
        bar = QFrame(self)
        bar.setObjectName("StudioHeader")
        bar.setFixedHeight(52)
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(6)

        # Brand title
        brand = QLabel("VTX")
        brand.setStyleSheet(f"font-size: 16px; font-weight: 900; color: {COLORS['amber']}; letter-spacing: 1px;")
        sub = QLabel("STUDIO")
        sub.setStyleSheet(f"font-size: 11px; font-weight: 700; color: {COLORS['cyan']}; letter-spacing: 1px;")
        lay.addWidget(brand)
        lay.addWidget(sub)

        # Project selector + New / Save Point / Import Legacy JSON / Undo / Redo
        self._proj_combo = QComboBox()
        self._proj_combo.setMinimumWidth(115)
        self._proj_combo.setMaximumWidth(155)
        self._proj_combo.currentIndexChanged.connect(self._on_project_combo_changed)
        lay.addWidget(self._proj_combo)

        btn_new = QPushButton("+ New")
        btn_new.setToolTip("Create a new studio project (keeps all vaulted media)")
        btn_new.clicked.connect(self._on_new_project)
        lay.addWidget(btn_new)

        self._btn_save_pt = QPushButton("Save Pt")
        self._btn_save_pt.setToolTip("Create or restore a named project snapshot")
        self._btn_save_pt.clicked.connect(self._on_save_point_menu)
        lay.addWidget(self._btn_save_pt)

        btn_imp_json = QPushButton("Import")
        btn_imp_json.setToolTip("Import a legacy VTX Producer / Sound Studio JSON project")
        btn_imp_json.clicked.connect(self._on_import_legacy_json)
        lay.addWidget(btn_imp_json)

        self._btn_undo = QPushButton("Undo")
        self._btn_undo.setToolTip("Undo (Ctrl+Z)")
        self._btn_undo.clicked.connect(self._on_undo)
        lay.addWidget(self._btn_undo)

        self._btn_redo = QPushButton("Redo")
        self._btn_redo.setToolTip("Redo (Ctrl+Y)")
        self._btn_redo.clicked.connect(self._on_redo)
        lay.addWidget(self._btn_redo)

        lay.addSpacing(4)

        # 5 Prominent Navigation Tabs
        for tid, label in TAB_DEFS:
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setProperty("navTab", True)
            btn.clicked.connect(lambda _c, t=tid: self.switch_tab(t))
            self._tab_buttons[tid] = btn
            lay.addWidget(btn)

        lay.addStretch(1)

        # Live Mini Spectrum + Compact LUFS Badge + Solo Pill + Red PANIC button
        self._mini_spec = MiniSpectrumWidget(bar)
        self._mini_spec.setFixedSize(116, 28)
        self._mini_spec.clipClicked.connect(self._on_clear_clip)
        lay.addWidget(self._mini_spec)

        self._lufs_badge = QLabel("-∞ LUFS")
        self._lufs_badge.setProperty("role", "mono")
        self._lufs_badge.setFixedWidth(72)
        self._lufs_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._lufs_badge.setStyleSheet(
            f"background-color: {COLORS['bg']}; border: 1px solid {COLORS['border']}; "
            f"border-radius: 6px; padding: 3px 6px; color: {COLORS['cyan']}; font-size: 11px;"
        )
        lay.addWidget(self._lufs_badge)

        self._solo_pill = QPushButton("SOLO")
        self._solo_pill.setProperty("accent", "amber")
        self._solo_pill.setToolTip("Solo active — click to clear all solos")
        self._solo_pill.setVisible(False)
        self._solo_pill.clicked.connect(self._on_clear_all_solos)
        lay.addWidget(self._solo_pill)

        btn_panic = QPushButton("PANIC")
        btn_panic.setProperty("danger", True)
        btn_panic.setToolTip("Stop ALL audio, timeline, radio, synths & recording immediately (Esc)")
        btn_panic.clicked.connect(self._on_panic)
        lay.addWidget(btn_panic)

        return bar

    # ------------------------------------------------------------------
    # Shortcuts
    # ------------------------------------------------------------------
    def _setup_shortcuts(self) -> None:
        sc_space = QShortcut(QKeySequence(Qt.Key.Key_Space), self)
        sc_space.activated.connect(self._on_space_shortcut)

        sc_undo = QShortcut(QKeySequence("Ctrl+Z"), self)
        sc_undo.activated.connect(self._on_undo)

        sc_redo = QShortcut(QKeySequence("Ctrl+Y"), self)
        sc_redo.activated.connect(self._on_redo)

        sc_redo2 = QShortcut(QKeySequence("Ctrl+Shift+Z"), self)
        sc_redo2.activated.connect(self._on_redo)

        sc_esc = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        sc_esc.activated.connect(self._on_panic)

        for idx, tid in enumerate(self._tab_order, start=1):
            sc = QShortcut(QKeySequence(f"Ctrl+{idx}"), self)
            sc.activated.connect(lambda t=tid: self.switch_tab(t))

    def _toggle_timeline_play(self) -> None:
        fn = getattr(self.ctx.audio, "toggle_play", None)
        if callable(fn):
            fn()
        else:
            self.ctx.audio.toggle()

    def _on_space_shortcut(self) -> None:
        fw = QApplication.focusWidget()
        if isinstance(fw, (QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox)):
            return
        tab = self.current_tab_id()
        if tab == "radio":
            if hasattr(self.ctx, "radio") and hasattr(self.ctx.radio, "toggle"):
                self.ctx.radio.toggle()
            return
        if tab == "sound":
            sound_ws = self._workspaces.get("sound")
            toggle_fn = getattr(sound_ws, "toggle_space_audition", None) if sound_ws is not None else None
            if callable(toggle_fn):
                toggle_fn()
                return
        self._toggle_timeline_play()

    # ------------------------------------------------------------------
    # Store Integration & State Restoration
    # ------------------------------------------------------------------
    def _connect_store(self) -> None:
        self._unsubs = [
            self.ctx.store.subscribe("toast", self._on_store_toast),
            self.ctx.store.subscribe("tab_changed", self._on_store_tab_changed),
            self.ctx.store.subscribe("project_changed", self._on_store_project_changed),
            self.ctx.store.subscribe("mix_changed", self._on_store_project_changed),
            self.ctx.store.subscribe("radio_changed", self._on_store_project_changed),
            self.ctx.store.subscribe("project_loaded", self._on_store_project_loaded),
        ]
        self._refresh_header_project_ui(reload_projects=True)

    def _on_store_toast(self, payload: Any) -> None:
        if self._shutting_down or getattr(self.ctx, "_closed", False):
            return
        if isinstance(payload, dict):
            msg = str(payload.get("message", ""))
            lvl = str(payload.get("level", "info"))
        else:
            msg = str(payload or "")
            lvl = "info"
        if msg:
            self._toastSignal.emit(msg, lvl)

    def _on_store_tab_changed(self, payload: Any) -> None:
        if self._shutting_down or getattr(self.ctx, "_closed", False):
            return
        tab_id = str(payload.get("tab", "")) if isinstance(payload, dict) else ""
        if tab_id in self._workspaces:
            self._tabSignal.emit(tab_id)

    def _on_store_project_changed(self, _payload: Any = None) -> None:
        if self._shutting_down or getattr(self.ctx, "_closed", False):
            return
        self._projectSignal.emit()

    def _on_store_project_loaded(self, _payload: Any = None) -> None:
        if self._shutting_down or getattr(self.ctx, "_closed", False):
            return
        self._projectLoadedSignal.emit()

    def _restore_window_state(self) -> None:
        geom = self.ctx.store.project_store.get_meta("window_geometry")
        if isinstance(geom, dict):
            w = max(1120, int(geom.get("width", 1440)))
            h = max(720, int(geom.get("height", 900)))
            self.resize(w, h)
            if "x" in geom and "y" in geom:
                try:
                    self.move(int(geom["x"]), int(geom["y"]))
                except Exception:
                    pass
            if geom.get("maximized"):
                self.setWindowState(self.windowState() | Qt.WindowState.WindowMaximized)
        else:
            self.resize(1440, 900)

        saved_tab = self.ctx.store.project_store.get_meta(
            "active_tab",
            self.ctx.store.project.active_tab or "edit",
        )
        if saved_tab not in self._workspaces:
            saved_tab = "edit"
        self._apply_active_tab_ui(saved_tab)

    def _save_window_state(self) -> None:
        try:
            is_max = bool(self.windowState() & Qt.WindowState.WindowMaximized)
            normal = self.normalGeometry() if is_max else self.geometry()
            self.ctx.store.project_store.set_meta(
                "window_geometry",
                {
                    "x": int(normal.x()),
                    "y": int(normal.y()),
                    "width": int(normal.width()),
                    "height": int(normal.height()),
                    "maximized": is_max,
                },
            )
            self.ctx.store.project_store.set_meta("active_tab", self.current_tab_id())
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Tab Switching
    # ------------------------------------------------------------------
    def current_tab_id(self) -> str:
        idx = self._stack.currentIndex()
        if 0 <= idx < len(self._tab_order):
            return self._tab_order[idx]
        return "edit"

    def switch_tab(self, tab_id: str) -> None:
        if tab_id not in self._workspaces:
            return
        self._apply_active_tab_ui(tab_id)
        self.ctx.store.set_active_tab(tab_id)
        try:
            self.ctx.store.project_store.set_meta("active_tab", tab_id)
        except Exception:
            pass

    def _apply_active_tab_ui(self, tab_id: str) -> None:
        if self._shutting_down or getattr(self.ctx, "_closed", False):
            return
        if tab_id not in self._workspaces:
            return
        idx = self._tab_order.index(tab_id)
        self._stack.setCurrentIndex(idx)
        for tid, btn in self._tab_buttons.items():
            btn.setChecked(tid == tab_id)
        ws = self._workspaces[tab_id]
        if hasattr(ws, "refresh_tick"):
            try:
                ws.refresh_tick()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Header Project Actions
    # ------------------------------------------------------------------
    def _refresh_header_project_ui(self, reload_projects: bool = False) -> None:
        if self._shutting_down or getattr(self.ctx, "_closed", False):
            return
        self._syncing_header = True
        try:
            proj = self.ctx.store.project
            self.setWindowTitle(f"VTX Producer Studio — {proj.name}")

            cur_idx = self._proj_combo.findData(proj.id)
            if reload_projects or cur_idx < 0 or self._proj_combo.count() == 0:
                projects = self.ctx.store.project_store.list_projects()
                self._proj_combo.clear()
                sel_idx = 0
                for i, p in enumerate(projects):
                    self._proj_combo.addItem(str(p["name"]), str(p["id"]))
                    if p["id"] == proj.id:
                        sel_idx = i
                if self._proj_combo.count() > 0:
                    self._proj_combo.setCurrentIndex(sel_idx)
            else:
                if self._proj_combo.currentIndex() != cur_idx:
                    self._proj_combo.setCurrentIndex(cur_idx)
                if self._proj_combo.itemText(cur_idx) != proj.name:
                    self._proj_combo.setItemText(cur_idx, proj.name)

            self._btn_undo.setEnabled(self.ctx.store.undo_stack.can_undo())
            self._btn_redo.setEnabled(self.ctx.store.undo_stack.can_redo())
            u_lbl = self.ctx.store.undo_stack.undo_label()
            r_lbl = self.ctx.store.undo_stack.redo_label()
            self._btn_undo.setToolTip(f"Undo: {u_lbl} (Ctrl+Z)" if u_lbl else "Undo (Ctrl+Z)")
            self._btn_redo.setToolTip(f"Redo: {r_lbl} (Ctrl+Y)" if r_lbl else "Redo (Ctrl+Y)")
        finally:
            self._syncing_header = False

    def _on_project_loaded_ui(self) -> None:
        if self._shutting_down or getattr(self.ctx, "_closed", False):
            return
        self._refresh_header_project_ui(reload_projects=True)
        proj = self.ctx.store.project
        target_tab = str(getattr(proj, "active_tab", "") or "")
        if target_tab in self._workspaces and target_tab != self.current_tab_id():
            self._apply_active_tab_ui(target_tab)
        else:
            ws = self._stack.currentWidget()
            if ws is not None and hasattr(ws, "refresh_tick"):
                try:
                    ws.refresh_tick()
                except Exception:
                    pass
        any_solo = any(s.solo for s in proj.strips.values()) or any(t.solo for t in proj.tracks)
        self._solo_pill.setVisible(any_solo)

    def _on_project_combo_changed(self, idx: int) -> None:
        if self._syncing_header or idx < 0:
            return
        pid = str(self._proj_combo.itemData(idx) or "")
        if pid and pid != self.ctx.store.project.id:
            self.ctx.store.switch_project(pid)
            self.ctx.store.notify_toast(f"Switched project to '{self.ctx.store.project.name}'.")

    def _on_new_project(self) -> None:
        name, ok = QInputDialog.getText(self, "New Project", "Project Name:", text="New VTX Session")
        if ok and name.strip():
            self.ctx.store.new_project(name.strip())
            self.ctx.store.notify_toast(f"Created new project '{name.strip()}'.")

    def _on_save_point_menu(self) -> None:
        menu = QMenu(self)
        act_create = menu.addAction("+ Create Save Point...")
        act_create.triggered.connect(self._create_save_point_prompt)

        sps = self.ctx.store.project_store.list_save_points(self.ctx.store.project.id)
        if sps:
            menu.addSeparator()
            restore_menu = menu.addMenu(f"Restore Save Point ({len(sps)})")
            for sp in sps[:12]:
                lbl = f"{sp['label']}  ({sp['created_at']})"
                act = restore_menu.addAction(lbl)
                act.triggered.connect(lambda _c, sid=sp["id"], sl=sp["label"]: self._restore_save_point(sid, sl))
        menu.exec(self._btn_save_pt.mapToGlobal(self._btn_save_pt.rect().bottomLeft()))

    def _create_save_point_prompt(self) -> None:
        label, ok = QInputDialog.getText(self, "Create Save Point", "Snapshot label:", text="Checkpoint")
        if ok:
            self.ctx.store.create_save_point(label.strip() or "Checkpoint")

    def _restore_save_point(self, sp_id: str, label: str) -> None:
        if self.ctx.store.restore_save_point(sp_id):
            self.ctx.store.notify_toast(f"Restored save point: {label}")

    def _on_import_legacy_json(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Import VTX Project JSON (Legacy or Native)",
            "",
            "JSON Project (*.json);;All Files (*.*)",
        )
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            proj = self.ctx.store.import_project_dict(data)
            self.ctx.store.notify_toast(f"Imported project '{proj.name}' successfully.")
        except Exception as exc:
            self.ctx.store.notify_toast(f"JSON import failed: {exc}", level="error")

    def _on_undo(self) -> None:
        if self.ctx.store.undo():
            self.ctx.store.notify_toast("Undone.")

    def _on_redo(self) -> None:
        if self.ctx.store.redo():
            self.ctx.store.notify_toast("Redone.")

    def _on_clear_clip(self) -> None:
        try:
            self.ctx.audio.master.meter.clear_clip()
        except Exception:
            pass

    def _on_clear_all_solos(self) -> None:
        proj = self.ctx.store.project
        for sid, st in list(proj.strips.items()):
            if st.solo:
                self.ctx.store.update_strip(sid, push_undo=True, undo_key="clear_solos", solo=False)
        for trk in list(proj.tracks):
            if trk.solo:
                self.ctx.store.update_track(trk.id, push_undo=True, undo_key="clear_solos", solo=False)
        self.ctx.store.notify_toast("Cleared all track/strip solos.", level="ok")

    def _on_panic(self) -> None:
        try:
            self.ctx.audio.panic()
        except Exception:
            pass
        self.ctx.store.notify_toast("PANIC — All audio, transport, synths & recording stopped.", level="warn")

    # ------------------------------------------------------------------
    # Global Drag & Drop (Anywhere on Window -> MediaVault)
    # ------------------------------------------------------------------
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    event.acceptProposedAction()
                    return
        event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        if not event.mimeData().hasUrls():
            event.ignore()
            return
        files: list[Path] = []
        for url in event.mimeData().urls():
            if not url.isLocalFile():
                continue
            p = Path(url.toLocalFile())
            if p.is_dir():
                for fp in sorted(p.rglob("*")):
                    if fp.is_file() and fp.suffix.lower() in ALL_MEDIA_EXTS:
                        files.append(fp)
            elif p.is_file() and p.suffix.lower() in ALL_MEDIA_EXTS:
                files.append(p)

        if not files:
            self.ctx.store.notify_toast("No supported audio/video/image files found in drop.", level="warn")
            event.ignore()
            return

        imported = 0
        last_id = ""
        for fp in files:
            try:
                asset = self.ctx.store.import_media_file(fp, source="upload")
                last_id = asset.id
                imported += 1
            except Exception as exc:
                self.ctx.store.notify_toast(f"Drop import failed for {fp.name}: {exc}", level="error")
        if last_id:
            self.ctx.store.select_asset(last_id)
        if imported:
            self.ctx.store.notify_toast(f"Vaulted {imported} dropped file(s) permanently.")
        event.acceptProposedAction()

    # ------------------------------------------------------------------
    # Toast & Periodic 28 Hz Refresh Tick
    # ------------------------------------------------------------------
    def _show_toast_ui(self, message: str, level: str) -> None:
        if self._shutting_down or getattr(self.ctx, "_closed", False):
            return
        col = toast_color_for_level(level)
        self._toast_lbl.setStyleSheet(f"color: {col}; font-weight: 600;")
        self._toast_lbl.setText(message)
        self._toast_clear_timer.start()

    def _clear_toast(self) -> None:
        if self._shutting_down:
            return
        self._toast_lbl.setStyleSheet(f"color: {COLORS['muted']};")
        self._toast_lbl.setText("Ready")

    def _on_refresh_tick(self) -> None:
        if self._shutting_down or getattr(self.ctx, "_closed", False):
            return

        # Safely sync playhead from atomic audio clock on GUI thread when playing
        proj = self.ctx.store.project
        if bool(getattr(self.ctx.audio, "playing", False)):
            try:
                clock_t = float(getattr(self.ctx.audio, "playhead_s", proj.playhead_s))
                proj.playhead_s = max(0.0, clock_t)
            except Exception:
                pass

        try:
            snap = self.ctx.audio.get_reactive_snapshot()
            self._mini_spec.set_snapshot(snap)
            lufs_s = float(snap.get("lufs_s", -120.0))
            lufs_m = float(snap.get("lufs_m", -120.0))
            disp = lufs_s if lufs_s > -70.0 else lufs_m
            self._lufs_badge.setText("-∞ LUFS" if disp <= -70.0 else f"{disp:.1f} LUFS")
        except Exception:
            pass

        # Solo-active pill check
        any_solo = any(s.solo for s in proj.strips.values()) or any(t.solo for t in proj.tracks)
        if self._solo_pill.isVisible() != any_solo:
            self._solo_pill.setVisible(any_solo)

        # Refresh ONLY the currently visible workspace
        ws = self._stack.currentWidget()
        if ws is not None and hasattr(ws, "refresh_tick"):
            try:
                ws.refresh_tick()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Clean Shutdown (Never Lose Data, Zero Closed-DB Races)
    # ------------------------------------------------------------------
    def closeEvent(self, event: QCloseEvent) -> None:
        self._shutting_down = True
        try:
            self._tick_timer.stop()
        except Exception:
            pass
        try:
            self._toast_clear_timer.stop()
        except Exception:
            pass

        # Unsubscribe main window before triggering panic/store shutdown
        for unsub in list(self._unsubs):
            try:
                unsub()
            except Exception:
                pass
        self._unsubs.clear()

        # Persist window state while SQLite store is still open
        self._save_window_state()

        # Cleanly dispose & close all 5 mounted child workspaces BEFORE ctx.shutdown()
        for ws in list(self._workspaces.values()):
            try:
                if hasattr(ws, "cleanup") and callable(ws.cleanup):
                    ws.cleanup()
            except Exception:
                pass
            try:
                ws.close()
            except Exception:
                pass

        try:
            if hasattr(self.ctx, "shutdown"):
                self.ctx.shutdown()
        except Exception:
            pass
        event.accept()
