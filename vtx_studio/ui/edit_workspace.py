"""Edit & Record Workspace: Media Vault, Program/Source Monitor, Inspector & Multi-Track A/V Timeline.

100% pure raster PySide6 QPainter — ZERO WebGL / OpenGL.
"""

from __future__ import annotations

import copy
import math
import shutil
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QThread, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QIcon,
    QImage,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
    QPolygonF,
    QResizeEvent,
    QShowEvent,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QScrollBar,
    QSizePolicy,
    QSlider,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from vtx_studio.audio.dsp import FOLEY_FX_NAMES
from vtx_studio.audio.recorder import (
    RADIO_TAP_ID,
    SYNTHETIC_AUDIO_ID,
    SYNTHETIC_VIDEO_ID,
    canonicalize_device_id,
)
from vtx_studio.core.ffmpeg_utils import AUDIO_EXTENSIONS, IMAGE_EXTENSIONS, VIDEO_EXTENSIONS
from vtx_studio.core.models import Clip, MediaAsset, Track, VideoGrade, VideoTransform
from vtx_studio.ui.theme import COLORS
from vtx_studio.ui.widgets import (
    ImageDisplayWidget,
    LevelMeterBar,
    SectionCard,
    TwoTapResetButton,
)
from vtx_studio.video.compositor import LOOK_PRESETS
from vtx_studio.video.decoder import generate_test_card_video

ALL_MEDIA_EXTS = AUDIO_EXTENSIONS | VIDEO_EXTENSIONS | IMAGE_EXTENSIONS


def _make_render_project_snapshot(proj: Any) -> Any:
    """Create a fast, thread-safe lightweight snapshot of ProjectState for AsyncVideoRenderer."""
    tracks = [
        SimpleNamespace(
            id=t.id,
            kind=t.kind,
            index=t.index,
            solo=bool(t.solo),
            muted=bool(t.muted),
        )
        for t in (getattr(proj, "tracks", None) or ())
    ]
    clips = []
    for c in (getattr(proj, "clips", None) or ()):
        c_copy = copy.copy(c)
        if getattr(c, "grade", None) is not None:
            c_copy.grade = copy.copy(c.grade)
        if getattr(c, "transform", None) is not None:
            c_copy.transform = copy.copy(c.transform)
        if getattr(c, "keyframes", None) is not None:
            c_copy.keyframes = [copy.copy(kf) for kf in c.keyframes]
        clips.append(c_copy)
    titles = [copy.copy(t) for t in (getattr(proj, "titles", None) or ())]
    ar = getattr(proj, "audio_reactive", None)
    return SimpleNamespace(
        width=int(getattr(proj, "width", 1280) or 1280),
        height=int(getattr(proj, "height", 720) or 720),
        fps=float(getattr(proj, "fps", 30.0) or 30.0),
        tracks=tracks,
        clips=clips,
        titles=titles,
        audio_reactive=copy.copy(ar) if ar is not None else None,
    )


def _make_source_proxy_project(asset: MediaAsset, width: int, height: int, fps: float) -> Any:
    """Construct a single-clip duck-typed project snapshot for async Source Monitor video decoding."""
    dur = max(1.0, float(getattr(asset, "duration", 0.0) or 5.0))
    trk = SimpleNamespace(id="src_v", kind="video", index=0, solo=False, muted=False)
    clp = SimpleNamespace(
        id="src_clip",
        track_id="src_v",
        asset_id=asset.id,
        kind=asset.kind,
        start_s=0.0,
        duration_s=dur,
        offset_s=0.0,
        speed=1.0,
        reverse=False,
        muted=False,
        grade=VideoGrade(bypass=True),
        transform=VideoTransform(),
        keyframes=[],
    )
    return SimpleNamespace(
        width=int(width or 640),
        height=int(height or 360),
        fps=float(fps or 30.0),
        tracks=[trk],
        clips=[clp],
        titles=[],
        audio_reactive=None,
    )


def _render_audio_waveform_qimage(
    peaks: list[float],
    duration_s: float,
    playhead_s: float,
    mark_in_s: float | None,
    mark_out_s: float | None,
    title: str,
    width: int = 640,
    height: int = 360,
) -> QImage:
    """Render a crisp pure-raster QImage waveform preview for audio assets in Source Monitor."""
    img = QImage(width, height, QImage.Format.Format_RGB888)
    img.fill(QColor("#061116"))

    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    w = float(width)
    h = float(height)
    pad_x = 28.0
    wave_top = 66.0
    wave_bot = h - 54.0
    wave_h = max(40.0, wave_bot - wave_top)
    mid_y = wave_top + wave_h * 0.5
    inner_w = max(20.0, w - 2.0 * pad_x)
    dur = max(0.05, float(duration_s or 0.0))

    def t_to_x(t_val: float) -> float:
        frac = max(0.0, min(1.0, float(t_val) / dur))
        return pad_x + frac * inner_w

    # Subtle background grid
    p.setPen(QPen(QColor("#102630"), 1.0))
    for frac in (0.25, 0.5, 0.75):
        gy = wave_top + wave_h * frac
        p.drawLine(QPointF(pad_x, gy), QPointF(w - pad_x, gy))
    for i in range(1, 8):
        gx = pad_x + inner_w * (i / 8.0)
        p.drawLine(QPointF(gx, wave_top), QPointF(gx, wave_bot))

    # Header bar inside frame
    p.setFont(QFont("Segoe UI", 11, QFont.Weight.Bold))
    p.setPen(QColor(COLORS["text"]))
    p.drawText(QRectF(pad_x, 34.0, inner_w * 0.72, 24.0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, f"AUDIO SOURCE  •  {title[:42]}")

    p.setFont(QFont("Cascadia Mono", 9))
    p.setPen(QColor(COLORS["muted"]))
    p.drawText(QRectF(pad_x, 34.0, inner_w, 24.0), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f"DUR {format_duration_short(dur)}")

    # Mark In / Mark Out selection highlight
    has_marks = (mark_in_s is not None) or (mark_out_s is not None)
    m_in = max(0.0, float(mark_in_s)) if mark_in_s is not None else 0.0
    m_out = min(dur, float(mark_out_s)) if mark_out_s is not None else dur
    if m_out < m_in:
        m_in, m_out = m_out, m_in
    in_x = t_to_x(m_in)
    out_x = t_to_x(m_out)

    if has_marks and out_x > in_x + 1.0:
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(240, 168, 48, 34))
        p.drawRect(QRectF(in_x, wave_top, out_x - in_x, wave_h))

    # Centerline
    p.setPen(QPen(QColor("#1d404e"), 1.2))
    p.drawLine(QPointF(pad_x, mid_y), QPointF(w - pad_x, mid_y))

    # Waveform bars
    if peaks:
        n = len(peaks)
        step = inner_w / max(1, n)
        bar_w = max(1.5, step * 0.72)
        max_amp = wave_h * 0.44
        p.setPen(Qt.PenStyle.NoPen)
        for i, pk in enumerate(peaks):
            bx = pad_x + i * step
            amp = max(0.0, min(1.0, float(pk)))
            bh = max(2.0, amp * max_amp)
            in_sel = (not has_marks) or (in_x <= bx <= out_x)
            p.setBrush(QColor(COLORS["cyan"] if in_sel else "#265560"))
            p.drawRoundedRect(QRectF(bx, mid_y - bh, bar_w, bh * 2.0), 1.0, 1.0)
    else:
        p.setFont(QFont("Segoe UI", 10))
        p.setPen(QColor(COLORS["muted"]))
        p.drawText(QRectF(pad_x, wave_top, inner_w, wave_h), Qt.AlignmentFlag.AlignCenter, "Audio Waveform (Silent / No Peaks)")

    # Shade outside marks & draw crisp IN / OUT brackets
    if has_marks:
        shade = QColor(4, 10, 14, 145)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(shade)
        if in_x > pad_x:
            p.drawRect(QRectF(pad_x, wave_top, in_x - pad_x, wave_h))
        if out_x < w - pad_x:
            p.drawRect(QRectF(out_x, wave_top, (w - pad_x) - out_x, wave_h))

        p.setPen(QPen(QColor(COLORS["amber"]), 2.0))
        p.drawLine(QPointF(in_x, wave_top), QPointF(in_x, wave_bot))
        p.drawLine(QPointF(out_x, wave_top), QPointF(out_x, wave_bot))
        p.drawLine(QPointF(in_x, wave_top), QPointF(out_x, wave_top))

        p.setFont(QFont("Cascadia Mono", 8, QFont.Weight.Bold))
        p.setPen(QColor(COLORS["amber"]))
        p.drawText(QPointF(in_x + 4.0, wave_top + 13.0), f"IN {m_in:.2f}s")
        p.drawText(QPointF(max(in_x + 56.0, out_x - 68.0), wave_bot - 6.0), f"OUT {m_out:.2f}s")

    # Source Playhead
    ph_x = t_to_x(playhead_s)
    p.setPen(QPen(QColor("#ffffff"), 2.0))
    p.drawLine(QPointF(ph_x, wave_top - 4.0), QPointF(ph_x, wave_bot + 4.0))
    p.setBrush(QColor(COLORS["amber"]))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawPolygon(QPolygonF([QPointF(ph_x - 6.0, wave_top - 10.0), QPointF(ph_x + 6.0, wave_top - 10.0), QPointF(ph_x, wave_top)]))

    # Bottom footer hint
    p.setFont(QFont("Cascadia Mono", 8))
    p.setPen(QColor(COLORS["muted"]))
    if has_marks:
        foot = f"SLICE: {m_in:.2f}s → {m_out:.2f}s  ({max(0.0, m_out - m_in):.2f}s)  •  Click 'Insert' to place trimmed slice"
    else:
        foot = "Scrub slider & click Mark In / Mark Out to trim slice before Insert"
    p.drawText(QRectF(pad_x, wave_bot + 10.0, inner_w, 22.0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, foot)

    p.end()
    return img


class _EditTestVideoWorker(QThread):
    """Background worker generating an SMPTE color-bar MP4 without freezing the Qt GUI thread."""

    finished_ok = Signal(str, str)
    failed = Signal(str)

    def run(self) -> None:
        tmp_dir = ""
        try:
            tmp_dir = tempfile.mkdtemp(prefix="vtx_testvid_")
            out_mp4 = Path(tmp_dir) / "vtx_smpte_testcard.mp4"
            generate_test_card_video(out_mp4, duration_s=5.0, width=640, height=360, fps=30)
            self.finished_ok.emit(str(out_mp4), tmp_dir)
        except Exception as exc:
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            self.failed.emit(str(exc))


class _DeviceScanWorker(QThread):
    """Background capture-device refresh worker so clicking 'Scan' never blocks the GUI thread."""

    finished_ok = Signal()

    def __init__(self, recorder: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._recorder = recorder

    def run(self) -> None:
        try:
            self._recorder.list_input_devices(refresh=True)
        except Exception:
            pass
        try:
            self._recorder.list_video_devices(refresh=True)
        except Exception:
            pass
        self.finished_ok.emit()


def format_timecode(seconds: float, fps: float = 30.0) -> str:
    s = max(0.0, float(seconds))
    fps_i = max(1, int(round(fps or 30.0)))
    total_frames = int(round(s * fps_i))
    ff = total_frames % fps_i
    total_sec = total_frames // fps_i
    ss = total_sec % 60
    mm = (total_sec // 60) % 60
    hh = total_sec // 3600
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def format_duration_short(seconds: float) -> str:
    s = max(0.0, float(seconds))
    if s < 60.0:
        return f"{s:.1f}s"
    mm = int(s // 60)
    rem = s - mm * 60
    return f"{mm}:{rem:04.1f}"


# ---------------------------------------------------------------------------
# Pure Raster Multi-Track A/V Timeline Widget (QPainter)
# ---------------------------------------------------------------------------
class TimelineWidget(QWidget):
    """Unified multi-track Video + Audio timeline rendered with pure raster QPainter."""

    playheadScrubbed = Signal(float)
    clipSelected = Signal(str)
    trackSelected = Signal(str)
    zoomChanged = Signal(float)
    scrollYChanged = Signal(int)
    viewportChanged = Signal()

    HEADER_W = 212
    RULER_H = 30

    def __init__(self, ctx: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.px_per_sec: float = 72.0
        self.scroll_x_s: float = 0.0
        self.scroll_y_px: int = 0
        self._peaks_cache: dict[str, list[float]] = {}

        # Drag state
        self._drag_mode: str = ""  # 'scrub' | 'move' | 'trim_l' | 'trim_r' | 'loop_in' | 'loop_out'
        self._drag_clip_id: str = ""
        self._drag_start_x: float = 0.0
        self._drag_orig_start: float = 0.0
        self._drag_orig_dur: float = 0.0
        self._drag_orig_offset: float = 0.0
        self._drag_orig_speed: float = 1.0
        self._drag_max_asset_dur: float = 0.0
        self._drag_orig_track_id: str = ""
        self._drag_preview_start: float = 0.0
        self._drag_preview_dur: float = 0.0
        self._drag_preview_offset: float = 0.0
        self._drag_preview_track_id: str = ""

        # Cached button rects from last paint: list[(QRectF, track_id, action)]
        self._btn_hits: list[tuple[QRectF, str, str]] = []
        self._track_rows: list[tuple[Track, float, float]] = []  # (track, y0, y1)

        self.setMinimumHeight(200)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)

    def clear_peaks_cache(self, asset_id: str | None = None) -> None:
        if asset_id is None:
            self._peaks_cache.clear()
        else:
            self._peaks_cache.pop(asset_id, None)

    def set_zoom(self, px_per_sec: float) -> None:
        self.px_per_sec = max(16.0, min(320.0, float(px_per_sec)))
        self.update()

    def set_scroll_x(self, sec: float) -> None:
        self.scroll_x_s = max(0.0, float(sec))
        self.update()

    def set_scroll_y(self, px: int) -> None:
        max_y = max(0, self.content_height_px() - max(100, self.height()))
        new_y = max(0, min(max_y, int(px)))
        if new_y != self.scroll_y_px:
            self.scroll_y_px = new_y
            self.update()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        max_y = max(0, self.content_height_px() - max(100, self.height()))
        if self.scroll_y_px > max_y:
            self.scroll_y_px = max_y
        self.viewportChanged.emit()

    def content_duration_s(self) -> float:
        proj = self.ctx.store.project
        return max(30.0, proj.duration_s() + 12.0, proj.playhead_s + 10.0)

    def content_height_px(self) -> int:
        proj = self.ctx.store.project
        total = self.RULER_H + 16
        for t in proj.tracks:
            total += max(56, min(110, int(t.height or 72)))
        return total

    def _t_to_x(self, t: float) -> float:
        return self.HEADER_W + (float(t) - self.scroll_x_s) * self.px_per_sec

    def _x_to_t(self, x: float) -> float:
        return max(0.0, self.scroll_x_s + (float(x) - self.HEADER_W) / max(1.0, self.px_per_sec))

    def _snap_time(self, t: float) -> float:
        proj = self.ctx.store.project
        mode = str(getattr(proj, "snap_mode", "beat") or "off").lower()
        t = max(0.0, float(t))
        if mode == "off":
            return t
        if mode == "beat":
            spb = 60.0 / max(20.0, float(getattr(proj, "bpm", 120.0) or 120.0))
            return round(t / spb) * spb
        if mode == "half":
            return round(t / 0.5) * 0.5
        if mode == "frame":
            fps = max(1.0, float(getattr(proj, "fps", 30.0) or 30.0))
            return round(t * fps) / fps
        return t

    def _ordered_tracks(self) -> list[Track]:
        proj = self.ctx.store.project
        vids = [t for t in proj.tracks if t.kind == "video"]
        auds = [t for t in proj.tracks if t.kind != "video"]
        return vids + auds

    def _get_peaks(self, asset_id: str) -> list[float]:
        if not asset_id:
            return []
        if asset_id in self._peaks_cache:
            return self._peaks_cache[asset_id]
        try:
            peaks = self.ctx.vault.get_peaks(asset_id, bins=128)
        except Exception:
            peaks = []
        self._peaks_cache[asset_id] = peaks
        return peaks

    def _clip_rect(self, clip: Clip, y0: float, y1: float) -> QRectF:
        if self._drag_clip_id == clip.id and self._drag_mode in ("move", "trim_l", "trim_r"):
            st = self._drag_preview_start
            dur = self._drag_preview_dur
        else:
            st = clip.start_s
            dur = clip.duration_s
        x0 = self._t_to_x(st)
        w = max(8.0, dur * self.px_per_sec)
        return QRectF(x0, y0 + 5.0, w, max(20.0, (y1 - y0) - 10.0))

    def _find_track_at_y(self, y: float) -> Track | None:
        for trk, y0, y1 in self._track_rows:
            if y0 <= y <= y1:
                return trk
        return None

    def _find_clip_at(self, x: float, y: float) -> tuple[Clip | None, str]:
        proj = self.ctx.store.project
        trk = self._find_track_at_y(y)
        if trk is None:
            return None, ""
        y0, y1 = next((r[1], r[2]) for r in self._track_rows if r[0].id == trk.id)
        for clip in reversed(proj.clips):
            if clip.track_id != trk.id:
                continue
            rect = self._clip_rect(clip, y0, y1)
            if rect.contains(QPointF(x, y)):
                if abs(x - rect.left()) <= 8.0:
                    return clip, "trim_l"
                if abs(x - rect.right()) <= 8.0:
                    return clip, "trim_r"
                return clip, "move"
        return None, ""

    # ------------------------------------------------------------------
    # Mouse & Wheel Interaction
    # ------------------------------------------------------------------
    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position()
        x, y = pos.x(), pos.y()
        proj = self.ctx.store.project

        # 1. Check track header mini-buttons (R/I/M/S/L)
        if x < self.HEADER_W:
            for rect, tid, act in self._btn_hits:
                if rect.contains(pos):
                    trk = self.ctx.store.get_track(tid)
                    if trk is not None:
                        if act == "R":
                            self.ctx.store.update_track(tid, push_undo=True, undo_key=f"edit:track:{tid}:arm", record_armed=not trk.record_armed)
                        elif act == "I":
                            self.ctx.store.update_track(tid, push_undo=True, undo_key=f"edit:track:{tid}:monitor", monitor_input=not trk.monitor_input)
                        elif act == "M":
                            self.ctx.store.update_track(tid, push_undo=True, undo_key=f"edit:track:{tid}:muted", muted=not trk.muted)
                        elif act == "S":
                            self.ctx.store.update_track(tid, push_undo=True, undo_key=f"edit:track:{tid}:solo", solo=not trk.solo)
                        elif act == "L":
                            self.ctx.store.update_track(tid, push_undo=True, undo_key=f"edit:track:{tid}:locked", locked=not trk.locked)
                        self.update()
                    event.accept()
                    return
            trk = self._find_track_at_y(y)
            if trk is not None:
                self.ctx.store.select_track(trk.id)
                self.ctx.store.select_clip("")
                self.trackSelected.emit(trk.id)
                self.update()
            event.accept()
            return

        # 2. Ruler: check loop handles or scrub playhead
        if y <= self.RULER_H:
            li_x = self._t_to_x(proj.loop_in_s)
            lo_x = self._t_to_x(proj.loop_out_s)
            if proj.loop_enabled and abs(x - li_x) <= 8.0:
                self._drag_mode = "loop_in"
            elif proj.loop_enabled and abs(x - lo_x) <= 8.0:
                self._drag_mode = "loop_out"
            else:
                self._drag_mode = "scrub"
                t = self._x_to_t(x)
                self.playheadScrubbed.emit(t)
            event.accept()
            return

        # 3. Track lanes: clip hit-test
        clip, hit_mode = self._find_clip_at(x, y)
        if clip is not None:
            self.ctx.store.select_clip(clip.id)
            self.clipSelected.emit(clip.id)
            trk = self.ctx.store.get_track(clip.track_id)
            if trk is None or not trk.locked:
                self._drag_mode = hit_mode
                self._drag_clip_id = clip.id
                self._drag_start_x = x
                self._drag_orig_start = clip.start_s
                self._drag_orig_dur = clip.duration_s
                self._drag_orig_offset = clip.offset_s
                self._drag_orig_speed = max(0.05, float(clip.speed or 1.0))
                asset = self.ctx.vault.get_asset(clip.asset_id) if clip.asset_id else None
                if clip.kind in ("audio", "video") and asset is not None and float(getattr(asset, "duration", 0.0) or 0.0) > 0.0:
                    self._drag_max_asset_dur = float(asset.duration)
                else:
                    self._drag_max_asset_dur = 0.0
                self._drag_orig_track_id = clip.track_id
                self._drag_preview_start = clip.start_s
                self._drag_preview_dur = clip.duration_s
                self._drag_preview_offset = clip.offset_s
                self._drag_preview_track_id = clip.track_id
            self.update()
            event.accept()
            return

        # 4. Empty lane click -> select track & seek playhead
        trk = self._find_track_at_y(y)
        if trk is not None:
            self.ctx.store.select_track(trk.id)
            self.ctx.store.select_clip("")
            self.trackSelected.emit(trk.id)
        self._drag_mode = "scrub"
        self.playheadScrubbed.emit(self._x_to_t(x))
        self.update()
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        x, y = pos.x(), pos.y()
        proj = self.ctx.store.project

        if not self._drag_mode:
            if x >= self.HEADER_W and y > self.RULER_H:
                _, mode = self._find_clip_at(x, y)
                if mode in ("trim_l", "trim_r"):
                    self.setCursor(Qt.CursorShape.SizeHorCursor)
                elif mode == "move":
                    self.setCursor(Qt.CursorShape.OpenHandCursor)
                else:
                    self.setCursor(Qt.CursorShape.ArrowCursor)
            else:
                self.setCursor(Qt.CursorShape.ArrowCursor)
            return

        if self._drag_mode == "scrub":
            self.playheadScrubbed.emit(self._x_to_t(x))
            self.update()
        elif self._drag_mode == "loop_in":
            t = self._snap_time(self._x_to_t(x))
            proj.loop_in_s = max(0.0, min(t, proj.loop_out_s - 0.1))
            self.update()
        elif self._drag_mode == "loop_out":
            t = self._snap_time(self._x_to_t(x))
            proj.loop_out_s = max(proj.loop_in_s + 0.1, t)
            self.update()
        elif self._drag_mode == "move" and self._drag_clip_id:
            dt = (x - self._drag_start_x) / max(1.0, self.px_per_sec)
            raw_start = max(0.0, self._drag_orig_start + dt)
            self._drag_preview_start = self._snap_time(raw_start)
            hover_trk = self._find_track_at_y(y)
            orig_trk = self.ctx.store.get_track(self._drag_orig_track_id)
            if hover_trk is not None and orig_trk is not None and hover_trk.kind == orig_trk.kind and not hover_trk.locked:
                self._drag_preview_track_id = hover_trk.id
            self.update()
        elif self._drag_mode == "trim_l" and self._drag_clip_id:
            dt = (x - self._drag_start_x) / max(1.0, self.px_per_sec)
            speed = max(0.05, self._drag_orig_speed)
            cand_start = self._snap_time(max(0.0, self._drag_orig_start + dt))
            delta_s = cand_start - self._drag_orig_start
            # Clamp delta_s so new_offset = orig_offset + delta_s * speed >= 0 AND new_dur >= 0.1
            min_delta = max(-self._drag_orig_start, -self._drag_orig_offset / speed)
            max_delta = max(0.0, self._drag_orig_dur - 0.1)
            delta_s = max(min_delta, min(max_delta, delta_s))
            self._drag_preview_start = max(0.0, self._drag_orig_start + delta_s)
            self._drag_preview_dur = max(0.1, self._drag_orig_dur - delta_s)
            self._drag_preview_offset = max(0.0, self._drag_orig_offset + delta_s * speed)
            self.update()
        elif self._drag_mode == "trim_r" and self._drag_clip_id:
            dt = (x - self._drag_start_x) / max(1.0, self.px_per_sec)
            speed = max(0.05, self._drag_orig_speed)
            end_t = self._snap_time(max(self._drag_orig_start + 0.1, self._drag_orig_start + self._drag_orig_dur + dt))
            new_dur = max(0.1, end_t - self._drag_orig_start)
            if self._drag_max_asset_dur > 0.0:
                max_dur = max(0.1, (self._drag_max_asset_dur - self._drag_orig_offset) / speed)
                new_dur = min(new_dur, max_dur)
            self._drag_preview_dur = new_dur
            self.update()
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        mode = self._drag_mode
        cid = self._drag_clip_id
        self._drag_mode = ""
        self._drag_clip_id = ""

        if mode == "move" and cid:
            if (
                abs(self._drag_preview_start - self._drag_orig_start) > 1e-4
                or self._drag_preview_track_id != self._drag_orig_track_id
            ):
                self.ctx.store.move_clip(cid, self._drag_preview_start, track_id=self._drag_preview_track_id)
        elif mode == "trim_l" and cid:
            if abs(self._drag_preview_start - self._drag_orig_start) > 1e-4:
                self.ctx.store.trim_clip(
                    cid,
                    start_s=self._drag_preview_start,
                    duration_s=self._drag_preview_dur,
                    offset_s=self._drag_preview_offset,
                )
        elif mode == "trim_r" and cid:
            if abs(self._drag_preview_dur - self._drag_orig_dur) > 1e-4:
                self.ctx.store.trim_clip(cid, duration_s=self._drag_preview_dur)
        elif mode in ("loop_in", "loop_out"):
            self.ctx.store.commit("Adjust loop range", push_undo=False)
        self.update()
        event.accept()

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y()
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            factor = 1.15 if delta > 0 else 1.0 / 1.15
            self.set_zoom(self.px_per_sec * factor)
            self.zoomChanged.emit(self.px_per_sec)
            event.accept()
            return
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            step_s = -delta / 120.0 * (80.0 / max(16.0, self.px_per_sec))
            self.set_scroll_x(self.scroll_x_s + step_s)
            event.accept()
            return
        max_y = max(0, self.content_height_px() - max(100, self.height()))
        new_y = max(0, min(max_y, self.scroll_y_px - int(delta * 0.4)))
        if new_y != self.scroll_y_px:
            self.scroll_y_px = new_y
            self.scrollYChanged.emit(self.scroll_y_px)
            self.update()
        event.accept()

    # ------------------------------------------------------------------
    # Pure Raster Painting
    # ------------------------------------------------------------------
    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        proj = self.ctx.store.project
        tracks = self._ordered_tracks()

        # Background
        p.fillRect(QRectF(0, 0, w, h), QColor("#061015"))

        # Compute track vertical layout
        self._track_rows = []
        y = float(self.RULER_H) - float(self.scroll_y_px)
        for trk in tracks:
            th = float(max(56, min(110, int(trk.height or 72))))
            self._track_rows.append((trk, y, y + th))
            y += th

        # Draw grid lines & track lanes
        p.save()
        p.setClipRect(QRectF(self.HEADER_W, self.RULER_H, max(1.0, w - self.HEADER_W), max(1.0, h - self.RULER_H)))

        # Beat / Second vertical grid
        bpm = max(20.0, float(proj.bpm or 120.0))
        spb = 60.0 / bpm
        start_vis = max(0.0, self.scroll_x_s)
        end_vis = self._x_to_t(w) + 1.0

        # Track backgrounds
        for idx, (trk, y0, y1) in enumerate(self._track_rows):
            if y1 < self.RULER_H or y0 > h:
                continue
            bg = QColor("#0a1921" if idx % 2 == 0 else "#08151c")
            if trk.id == proj.selected_track_id:
                bg = QColor("#0e2530")
            p.fillRect(QRectF(self.HEADER_W, y0, w - self.HEADER_W, y1 - y0), bg)
            p.setPen(QPen(QColor("#142d37"), 1.0))
            p.drawLine(QPointF(self.HEADER_W, y1), QPointF(w, y1))

        # Grid vertical lines
        step_t = spb if self.px_per_sec >= 40.0 else (spb * 4.0)
        first_grid = int(math.floor(start_vis / step_t))
        last_grid = int(math.ceil(end_vis / step_t))
        for gi in range(first_grid, last_grid + 1):
            gt = gi * step_t
            gx = self._t_to_x(gt)
            if gx < self.HEADER_W or gx > w:
                continue
            is_bar = (gi % 4 == 0)
            p.setPen(QPen(QColor("#1a3845" if is_bar else "#0f242e"), 1.0))
            p.drawLine(QPointF(gx, self.RULER_H), QPointF(gx, h))

        # Loop region tint across lanes
        if proj.loop_enabled and proj.loop_out_s > proj.loop_in_s + 0.05:
            lx0 = max(float(self.HEADER_W), self._t_to_x(proj.loop_in_s))
            lx1 = min(w, self._t_to_x(proj.loop_out_s))
            if lx1 > lx0:
                p.fillRect(QRectF(lx0, self.RULER_H, lx1 - lx0, h - self.RULER_H), QColor(240, 168, 48, 22))

        # Draw clips
        row_lookup = {trk.id: (trk, y0, y1) for trk, y0, y1 in self._track_rows}
        for clip in proj.clips:
            target_tid = self._drag_preview_track_id if (self._drag_clip_id == clip.id and self._drag_mode == "move") else clip.track_id
            row = row_lookup.get(target_tid)
            if row is None:
                continue
            trk, y0, y1 = row
            if y1 < self.RULER_H or y0 > h:
                continue
            rect = self._clip_rect(clip, y0, y1)
            if rect.right() < self.HEADER_W or rect.left() > w:
                continue
            self._paint_clip(p, clip, trk, rect, selected=(clip.id == proj.selected_clip_id))

        # Live recording red clip preview on armed tracks
        if getattr(self.ctx.recorder, "recording", False):
            mon = self.ctx.recorder.get_live_monitor()
            punch = float(mon.get("punch_in_s", 0.0))
            elapsed = max(0.05, float(mon.get("elapsed_s", 0.0)))
            rx0 = self._t_to_x(punch)
            rw = max(8.0, elapsed * self.px_per_sec)
            for trk, y0, y1 in self._track_rows:
                if trk.record_armed:
                    rrect = QRectF(rx0, y0 + 5.0, rw, max(20.0, (y1 - y0) - 10.0))
                    p.setBrush(QColor(240, 90, 90, 95))
                    p.setPen(QPen(QColor(COLORS["danger"]), 1.6))
                    p.drawRoundedRect(rrect, 5.0, 5.0)
                    p.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
                    p.setPen(QColor("#ffffff"))
                    p.drawText(rrect.adjusted(6, 2, -6, -2), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, f"● REC {elapsed:.1f}s")

        p.restore()

        # Draw Ruler (top right)
        p.fillRect(QRectF(self.HEADER_W, 0, w - self.HEADER_W, self.RULER_H), QColor(COLORS["panel"]))
        p.setPen(QPen(QColor(COLORS["border"]), 1.0))
        p.drawLine(QPointF(self.HEADER_W, self.RULER_H), QPointF(w, self.RULER_H))

        # Ruler time ticks
        sec_step = 1.0 if self.px_per_sec >= 55.0 else (2.0 if self.px_per_sec >= 28.0 else 5.0)
        t0_i = int(math.floor(start_vis / sec_step))
        t1_i = int(math.ceil(end_vis / sec_step))
        p.setFont(QFont("Cascadia Mono", 8))
        for si in range(t0_i, t1_i + 1):
            st = si * sec_step
            sx = self._t_to_x(st)
            if sx < self.HEADER_W - 2 or sx > w:
                continue
            p.setPen(QPen(QColor(COLORS["border"]), 1.0))
            p.drawLine(QPointF(sx, self.RULER_H - 10.0), QPointF(sx, self.RULER_H))
            p.setPen(QColor(COLORS["muted"]))
            mm = int(st // 60)
            ss = st - mm * 60
            lbl = f"{mm}:{ss:04.1f}" if sec_step < 1.0 else f"{mm}:{int(ss):02d}"
            p.drawText(QPointF(sx + 4.0, self.RULER_H - 13.0), lbl)

        # Loop bracket in ruler
        if proj.loop_enabled and proj.loop_out_s > proj.loop_in_s + 0.05:
            lx0 = self._t_to_x(proj.loop_in_s)
            lx1 = self._t_to_x(proj.loop_out_s)
            if lx1 > self.HEADER_W and lx0 < w:
                cl0 = max(float(self.HEADER_W), lx0)
                cl1 = min(w, lx1)
                p.setBrush(QColor(COLORS["amber"]))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawRect(QRectF(cl0, 2.0, max(2.0, cl1 - cl0), 6.0))
                if lx0 >= self.HEADER_W:
                    p.drawRect(QRectF(lx0 - 4.0, 2.0, 8.0, 12.0))
                if lx1 <= w:
                    p.drawRect(QRectF(lx1 - 4.0, 2.0, 8.0, 12.0))

        # Cue Markers in ruler
        for mk in proj.cue_markers:
            mt = float(mk.get("time_s", 0.0))
            mx = self._t_to_x(mt)
            if mx < self.HEADER_W or mx > w:
                continue
            mcol = QColor(str(mk.get("color", COLORS["amber"])))
            p.setPen(QPen(mcol, 1.2, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(mx, self.RULER_H), QPointF(mx, h))
            p.setBrush(mcol)
            p.setPen(Qt.PenStyle.NoPen)
            poly = QPolygonF([QPointF(mx, self.RULER_H - 1), QPointF(mx - 5, self.RULER_H - 9), QPointF(mx + 5, self.RULER_H - 9)])
            p.drawPolygon(poly)
            lbl = str(mk.get("label", ""))[:12]
            if lbl:
                p.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
                p.setPen(mcol)
                p.drawText(QPointF(mx + 6.0, self.RULER_H - 3.0), lbl)

        # Draw Track Header Column (left)
        self._btn_hits = []
        p.fillRect(QRectF(0, 0, self.HEADER_W, h), QColor(COLORS["panel"]))
        p.setPen(QPen(QColor(COLORS["border"]), 1.0))
        p.drawLine(QPointF(self.HEADER_W, 0), QPointF(self.HEADER_W, h))

        # Top-left corner header
        p.fillRect(QRectF(0, 0, self.HEADER_W, self.RULER_H), QColor(COLORS["elevated"]))
        p.setPen(QPen(QColor(COLORS["border"]), 1.0))
        p.drawLine(QPointF(0, self.RULER_H), QPointF(self.HEADER_W, self.RULER_H))
        p.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        p.setPen(QColor(COLORS["muted"]))
        p.drawText(QRectF(10, 0, self.HEADER_W - 14, self.RULER_H), Qt.AlignmentFlag.AlignVCenter, "TRACKS (V / A)")

        p.save()
        p.setClipRect(QRectF(0, self.RULER_H, self.HEADER_W, max(1.0, h - self.RULER_H)))
        for trk, y0, y1 in self._track_rows:
            if y1 < self.RULER_H or y0 > h:
                continue
            self._paint_track_header(p, trk, y0, y1, selected=(trk.id == proj.selected_track_id))
        p.restore()

        # Draw Amber Playhead across ruler & lanes
        ph_x = self._t_to_x(proj.playhead_s)
        if ph_x >= self.HEADER_W - 1.0 and ph_x <= w + 1.0:
            p.setPen(QPen(QColor(COLORS["amber"]), 2.0))
            p.drawLine(QPointF(ph_x, 0.0), QPointF(ph_x, h))
            p.setBrush(QColor(COLORS["amber"]))
            p.setPen(Qt.PenStyle.NoPen)
            tri = QPolygonF([QPointF(ph_x - 6.0, 0.0), QPointF(ph_x + 6.0, 0.0), QPointF(ph_x, 11.0)])
            p.drawPolygon(tri)

        p.end()

    def _paint_track_header(self, p: QPainter, trk: Track, y0: float, y1: float, selected: bool) -> None:
        th = y1 - y0
        bg = QColor("#14303c" if selected else COLORS["card"])
        p.fillRect(QRectF(0, y0, self.HEADER_W - 1, th), bg)
        p.setPen(QPen(QColor(COLORS["border"]), 1.0))
        p.drawLine(QPointF(0, y1), QPointF(self.HEADER_W, y1))

        # Left color accent bar
        accent = QColor(trk.color or (COLORS["video"] if trk.kind == "video" else COLORS["audio"]))
        p.fillRect(QRectF(0, y0, 5.0, th), accent)

        # Track Kind pill + Name
        p.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        p.setPen(QColor(COLORS["text"]))
        kind_tag = "VID" if trk.kind == "video" else "AUD"
        p.drawText(QRectF(12, y0 + 5, self.HEADER_W - 22, 18), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, f"[{kind_tag}] {trk.name}")

        # Mini R / I / M / S / L buttons
        btn_y = y0 + th - 25.0
        bx = 12.0
        specs = [
            ("R", trk.record_armed, COLORS["danger"]),
            ("I", trk.monitor_input, COLORS["cyan"]),
            ("M", trk.muted, COLORS["amber"]),
            ("S", trk.solo, COLORS["ok"]),
            ("L", trk.locked, "#8da3b0"),
        ]
        p.setFont(QFont("Cascadia Mono", 8, QFont.Weight.Bold))
        for code, active, col_hex in specs:
            brect = QRectF(bx, btn_y, 24.0, 19.0)
            self._btn_hits.append((brect, trk.id, code))
            if active:
                p.setBrush(QColor(col_hex))
                p.setPen(QPen(QColor("#ffffff"), 1.0))
                p.drawRoundedRect(brect, 4.0, 4.0)
                p.setPen(QColor("#071418"))
            else:
                p.setBrush(QColor("#0b1c24"))
                p.setPen(QPen(QColor(COLORS["border"]), 1.0))
                p.drawRoundedRect(brect, 4.0, 4.0)
                p.setPen(QColor(COLORS["muted"]))
            p.drawText(brect, Qt.AlignmentFlag.AlignCenter, code)
            bx += 28.0

    def _paint_clip(self, p: QPainter, clip: Clip, trk: Track, rect: QRectF, selected: bool) -> None:
        base_hex = clip.color or trk.color or (COLORS["video"] if clip.kind in ("video", "image") else COLORS["audio"])
        base = QColor(base_hex)
        fill = QColor(base)
        fill.setAlpha(60 if clip.muted else 105)
        border = QColor("#ffffff" if selected else base_hex)

        p.setBrush(fill)
        p.setPen(QPen(border, 2.0 if selected else 1.2))
        p.drawRoundedRect(rect, 6.0, 6.0)

        # Top accent strip
        p.setPen(Qt.PenStyle.NoPen)
        strip_col = QColor(base_hex)
        strip_col.setAlpha(190 if not clip.muted else 90)
        p.setBrush(strip_col)
        p.drawRoundedRect(QRectF(rect.left() + 1, rect.top() + 1, max(2.0, rect.width() - 2), 16.0), 4.0, 4.0)

        # Waveform (for audio or video-with-audio)
        body_rect = QRectF(rect.left() + 3, rect.top() + 19, max(2.0, rect.width() - 6), max(4.0, rect.height() - 22))
        peaks = self._get_peaks(clip.asset_id)
        if peaks and body_rect.width() > 6.0 and body_rect.height() > 6.0:
            wave_col = QColor("#8ea7b2" if (clip.muted or clip.audio_muted) else "#d8f8f3")
            wave_col.setAlpha(110 if (clip.muted or clip.audio_muted) else 195)
            p.setBrush(wave_col)
            n = len(peaks)
            mid_y = body_rect.center().y()
            max_h = body_rect.height() * 0.45
            step = body_rect.width() / n
            bw = max(1.0, step * 0.72)
            for i, pk in enumerate(peaks):
                bh = max(1.0, pk * max_h)
                p.drawRect(QRectF(body_rect.left() + i * step, mid_y - bh, bw, bh * 2.0))
        elif clip.kind in ("video", "image") and body_rect.width() > 10.0:
            # Crisp filmstrip accent bars for video/image clips without audio peaks
            bar_col = QColor(base_hex)
            bar_col.setAlpha(90)
            p.setPen(QPen(bar_col, 1.0, Qt.PenStyle.DotLine))
            p.drawLine(QPointF(body_rect.left(), body_rect.center().y()), QPointF(body_rect.right(), body_rect.center().y()))

        # Clip label
        p.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        p.setPen(QColor("#071418"))
        flags = ""
        if clip.muted:
            flags += " [M]"
        elif clip.audio_muted:
            flags += " [NO AUD]"
        if clip.reverse:
            flags += " [REV]"
        if clip.foley_fx and clip.foley_fx != "none":
            flags += f" [{clip.foley_fx}]"
        txt = f"{clip.name}{flags}"
        p.drawText(QRectF(rect.left() + 6, rect.top() + 1, max(4.0, rect.width() - 10), 16.0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, txt)


# ---------------------------------------------------------------------------
# Edit & Record Workspace
# ---------------------------------------------------------------------------
class EditWorkspace(QWidget):
    """Tab 1: Media Vault, Program/Source Monitor, Context Inspector & Multi-Track A/V Timeline."""

    _storeSignal = Signal(str, object)
    _frameReadySignal = Signal(object)
    _countInBeatSignal = Signal(int, int)
    _recStartedSignal = Signal(object)
    _recStoppedSignal = Signal(object)

    def __init__(self, ctx: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._monitor_mode = "program"  # 'program' | 'source'
        self._safe_zones = False
        self._asset_filter = "all"
        self._last_render_key: tuple[Any, ...] = ()
        self._syncing_ui = False
        self._project_rev = 0
        self._disposed = False
        self._unsubs: list[Any] = []
        self._dirty_events: set[str] = set()

        # Independent Source Monitor state (NEVER mutates proj.loop_in_s / loop_out_s)
        self._source_asset_id: str = ""
        self._source_playhead_s: float = 0.0
        self._source_mark_in_s: float | None = None
        self._source_mark_out_s: float | None = None
        self._source_peaks_cache: dict[str, list[float]] = {}

        # Inspector tab persistence (stops yanking Track & Rec back to Clip!)
        self._inspector_tab: int = 0
        self._last_selected_clip_id: str = ""
        self._last_selected_track_id: str = ""

        # Async video rendering state
        self._render_req_seq: int = 0
        self._latest_applied_req_id: int = 0
        self._req_meta: dict[int, dict[str, Any]] = {}

        # Non-blocking recording / count-in & background workers
        self._count_in_beat: int = 0
        self._count_in_total: int = 0
        self._stopping_rec: bool = False
        self._bg_workers: list[QThread] = []

        self._storeSignal.connect(self._on_store_event_gui)
        self._frameReadySignal.connect(self._on_async_frame_ready)
        self._countInBeatSignal.connect(self._on_count_in_beat_gui)
        self._recStartedSignal.connect(self._on_rec_started_gui)
        self._recStoppedSignal.connect(self._on_rec_stopped_gui)

        self._build_ui()
        self._connect_store()
        self._refresh_vault_list()
        self._refresh_inspector(auto_switch=True)
        self._refresh_transport_ui()
        self._update_timeline_scrollbars()
        self._render_monitor(force=True)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        self._v_split = QSplitter(Qt.Orientation.Vertical, self)

        # Top 3-column splitter: Vault | Monitor | Inspector
        self._h_split = QSplitter(Qt.Orientation.Horizontal, self._v_split)
        self._h_split.addWidget(self._build_vault_panel())
        self._h_split.addWidget(self._build_monitor_panel())
        self._h_split.addWidget(self._build_inspector_panel())
        self._h_split.setSizes([285, 560, 335])

        # Bottom full-width timeline panel
        self._v_split.addWidget(self._h_split)
        self._v_split.addWidget(self._build_timeline_panel())
        self._v_split.setSizes([410, 310])

        root.addWidget(self._v_split, 1)

    def _build_vault_panel(self) -> QWidget:
        card = SectionCard("Media Vault", accent=COLORS["cyan"], parent=self)

        # Vault count badge in header
        self._vault_count_lbl = QLabel("0 vaulted")
        self._vault_count_lbl.setProperty("role", "badge")
        card.set_header_widget(self._vault_count_lbl)

        # Search bar
        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText("Search vaulted media...")
        self._search_edit.textChanged.connect(self._refresh_vault_list)
        card.add_widget(self._search_edit)

        # Filter pills (2 compact rows)
        pill_row = QHBoxLayout()
        pill_row.setSpacing(4)
        self._filter_btns: dict[str, QPushButton] = {}
        for key, label in (
            ("all", "All"),
            ("video", "Video"),
            ("audio", "Audio"),
            ("image", "Images"),
            ("takes", "Takes"),
            ("radio", "Radio"),
        ):
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setChecked(key == "all")
            btn.setProperty("pill", True)
            btn.clicked.connect(lambda _checked, k=key: self._set_filter(k))
            self._filter_btns[key] = btn
            pill_row.addWidget(btn)
        card.add_layout(pill_row)

        # Import buttons row
        imp_row = QHBoxLayout()
        imp_row.setSpacing(5)
        btn_files = QPushButton("+ Import Files")
        btn_files.setProperty("accent", "cyan")
        btn_files.clicked.connect(self._on_import_files)
        btn_folder = QPushButton("+ Folder")
        btn_folder.clicked.connect(self._on_import_folder)
        self._btn_test_video = QPushButton("+ Test Video")
        self._btn_test_video.setProperty("accent", "amber")
        self._btn_test_video.setToolTip("Generate a real SMPTE color-bar test video clip in the background and vault it")
        self._btn_test_video.clicked.connect(self._on_create_test_video)
        imp_row.addWidget(btn_files)
        imp_row.addWidget(btn_folder)
        imp_row.addWidget(self._btn_test_video)
        card.add_layout(imp_row)

        # Asset list
        self._vault_list = QListWidget()
        self._vault_list.setIconSize(QSize(44, 26))
        self._vault_list.setAlternatingRowColors(True)
        self._vault_list.currentItemChanged.connect(self._on_vault_selection_changed)
        self._vault_list.itemDoubleClicked.connect(lambda _it: self._on_add_asset_to_timeline())
        card.add_widget(self._vault_list, 1)

        # Action row
        act_row = QHBoxLayout()
        act_row.setSpacing(5)
        btn_add_tl = QPushButton("+ Timeline")
        btn_add_tl.setProperty("accent", "cyan")
        btn_add_tl.clicked.connect(self._on_add_asset_to_timeline)
        btn_src = QPushButton("Source")
        btn_src.clicked.connect(self._on_load_in_source)
        btn_radio = QPushButton("Radio")
        btn_radio.setProperty("accent", "amber")
        btn_radio.clicked.connect(self._on_send_to_radio)
        self._btn_del_asset = TwoTapResetButton("Delete", "Confirm?")
        self._btn_del_asset.confirmed.connect(self._on_delete_asset)
        act_row.addWidget(btn_add_tl)
        act_row.addWidget(btn_src)
        act_row.addWidget(btn_radio)
        act_row.addWidget(self._btn_del_asset)
        card.add_layout(act_row)

        return card

    def _build_monitor_panel(self) -> QWidget:
        card = SectionCard("Monitor", accent=COLORS["amber"], parent=self)

        # Header controls: Program/Source + Safe Zones + A/B Bypass + Timecode
        hdr = QWidget()
        hdr_l = QHBoxLayout(hdr)
        hdr_l.setContentsMargins(0, 0, 0, 0)
        hdr_l.setSpacing(4)

        self._btn_mode_prog = QPushButton("Program")
        self._btn_mode_prog.setCheckable(True)
        self._btn_mode_prog.setChecked(True)
        self._btn_mode_prog.setProperty("pill", True)
        self._btn_mode_prog.clicked.connect(lambda: self._set_monitor_mode("program"))

        self._btn_mode_src = QPushButton("Source")
        self._btn_mode_src.setCheckable(True)
        self._btn_mode_src.setProperty("pill", True)
        self._btn_mode_src.clicked.connect(lambda: self._set_monitor_mode("source"))

        self._btn_safe = QPushButton("Safe")
        self._btn_safe.setToolTip("Toggle Broadcast Action/Title Safe Zones")
        self._btn_safe.setCheckable(True)
        self._btn_safe.setProperty("pill", True)
        self._btn_safe.toggled.connect(self._on_safe_zones_toggled)

        self._btn_bypass = QPushButton("A/B")
        self._btn_bypass.setToolTip("Toggle Color Grade A/B Bypass")
        self._btn_bypass.setCheckable(True)
        self._btn_bypass.setProperty("pill", True)
        self._btn_bypass.toggled.connect(self._on_grade_bypass_toggled)

        self._tc_lbl = QLabel("00:00:00:00")
        self._tc_lbl.setProperty("role", "mono")
        self._tc_lbl.setStyleSheet(f"color: {COLORS['amber']}; font-size: 13px; padding: 0 4px;")

        hdr_l.addWidget(self._btn_mode_prog)
        hdr_l.addWidget(self._btn_mode_src)
        hdr_l.addWidget(self._btn_safe)
        hdr_l.addWidget(self._btn_bypass)
        hdr_l.addWidget(self._tc_lbl)
        card.set_header_widget(hdr)

        # Pure raster ImageDisplayWidget
        self._monitor = ImageDisplayWidget(
            placeholder="Program Monitor — Import Media or Click '+ Test Video'",
            aspect_ratio=16.0 / 9.0,
        )
        card.add_widget(self._monitor, 1)

        # Scrubber slider
        self._scrub_slider = QSlider(Qt.Orientation.Horizontal)
        self._scrub_slider.setRange(0, 1000)
        self._scrub_slider.sliderMoved.connect(self._on_scrub_moved)
        card.add_widget(self._scrub_slider)

        # Transport & Mark buttons
        tr_row = QHBoxLayout()
        tr_row.setSpacing(5)

        self._btn_play = QPushButton("▶ Play")
        self._btn_play.setProperty("accent", "cyan")
        self._btn_play.clicked.connect(self._on_toggle_play)

        btn_stop = QPushButton("■ Stop")
        btn_stop.clicked.connect(self._on_stop)

        btn_prev = QPushButton("◀ Frame")
        btn_prev.clicked.connect(lambda: self._step_frame(-1))

        btn_next = QPushButton("Frame ▶")
        btn_next.clicked.connect(lambda: self._step_frame(1))

        self._btn_loop = QPushButton("Loop")
        self._btn_loop.setCheckable(True)
        self._btn_loop.toggled.connect(self._on_loop_toggled)

        btn_in = QPushButton("Mark In")
        btn_in.setToolTip("Set Source Mark In point (independent of Timeline Loop)")
        btn_in.clicked.connect(self._on_mark_in)

        btn_out = QPushButton("Mark Out")
        btn_out.setToolTip("Set Source Mark Out point (independent of Timeline Loop)")
        btn_out.clicked.connect(self._on_mark_out)

        btn_ins = QPushButton("Insert")
        btn_ins.setProperty("accent", "amber")
        btn_ins.setToolTip("Insert selected vault asset (or Source Mark In/Out slice) onto timeline at playhead")
        btn_ins.clicked.connect(self._on_insert_source_to_timeline)

        for b in (self._btn_play, btn_stop, btn_prev, btn_next, self._btn_loop, btn_in, btn_out, btn_ins):
            tr_row.addWidget(b)
        card.add_layout(tr_row)

        return card

    def _build_inspector_panel(self) -> QWidget:
        card = SectionCard("Inspector", accent=COLORS["video"], parent=self)

        # Mode switcher pills in header
        sw = QWidget()
        sw_l = QHBoxLayout(sw)
        sw_l.setContentsMargins(0, 0, 0, 0)
        sw_l.setSpacing(4)
        self._btn_insp_clip = QPushButton("Clip")
        self._btn_insp_clip.setCheckable(True)
        self._btn_insp_clip.setProperty("pill", True)
        self._btn_insp_clip.clicked.connect(lambda: self._set_inspector_tab(0))
        self._btn_insp_track = QPushButton("Track && Rec")
        self._btn_insp_track.setCheckable(True)
        self._btn_insp_track.setProperty("pill", True)
        self._btn_insp_track.clicked.connect(lambda: self._set_inspector_tab(1))
        sw_l.addWidget(self._btn_insp_clip)
        sw_l.addWidget(self._btn_insp_track)
        card.set_header_widget(sw)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)

        self._insp_stack = QStackedWidget()
        self._insp_stack.currentChanged.connect(self._on_inspector_tab_changed)
        self._insp_stack.addWidget(self._build_clip_inspector_page())
        self._insp_stack.addWidget(self._build_track_inspector_page())
        scroll.setWidget(self._insp_stack)

        card.add_widget(scroll, 1)
        return card

    def _build_clip_inspector_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.setSpacing(8)

        self._clip_header_lbl = QLabel("No clip selected — click a clip on the timeline.")
        self._clip_header_lbl.setWordWrap(True)
        self._clip_header_lbl.setProperty("muted", True)
        lay.addWidget(self._clip_header_lbl)

        self._clip_form_wrap = QWidget()
        form = QFormLayout(self._clip_form_wrap)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(6)

        self._clip_name_edit = QLineEdit()
        self._clip_name_edit.editingFinished.connect(
            lambda: self._update_selected_clip("name", name=self._clip_name_edit.text().strip() or "Clip")
        )
        form.addRow("Name", self._clip_name_edit)

        self._clip_gain_spin = QDoubleSpinBox()
        self._clip_gain_spin.setRange(-48.0, 24.0)
        self._clip_gain_spin.setSingleStep(0.5)
        self._clip_gain_spin.setSuffix(" dB")
        self._clip_gain_spin.valueChanged.connect(
            lambda v: self._update_selected_clip("gain_db", gain_db=float(v))
        )
        form.addRow("Gain", self._clip_gain_spin)

        self._clip_pitch_spin = QDoubleSpinBox()
        self._clip_pitch_spin.setRange(-12.0, 12.0)
        self._clip_pitch_spin.setSingleStep(0.5)
        self._clip_pitch_spin.setSuffix(" st")
        self._clip_pitch_spin.valueChanged.connect(
            lambda v: self._update_selected_clip("pitch_st", pitch_st=float(v))
        )
        form.addRow("Pitch", self._clip_pitch_spin)

        self._clip_speed_spin = QDoubleSpinBox()
        self._clip_speed_spin.setRange(0.25, 4.0)
        self._clip_speed_spin.setSingleStep(0.05)
        self._clip_speed_spin.setSuffix(" x")
        self._clip_speed_spin.valueChanged.connect(
            lambda v: self._update_selected_clip("speed", speed=float(v))
        )
        form.addRow("Speed", self._clip_speed_spin)

        fade_row = QHBoxLayout()
        self._clip_fade_in_spin = QDoubleSpinBox()
        self._clip_fade_in_spin.setRange(0.0, 10.0)
        self._clip_fade_in_spin.setSingleStep(0.1)
        self._clip_fade_in_spin.setSuffix(" s")
        self._clip_fade_in_spin.valueChanged.connect(
            lambda v: self._update_selected_clip("fade_in_s", fade_in_s=float(v))
        )
        self._clip_fade_out_spin = QDoubleSpinBox()
        self._clip_fade_out_spin.setRange(0.0, 10.0)
        self._clip_fade_out_spin.setSingleStep(0.1)
        self._clip_fade_out_spin.setSuffix(" s")
        self._clip_fade_out_spin.valueChanged.connect(
            lambda v: self._update_selected_clip("fade_out_s", fade_out_s=float(v))
        )
        fade_row.addWidget(QLabel("In:"))
        fade_row.addWidget(self._clip_fade_in_spin)
        fade_row.addWidget(QLabel("Out:"))
        fade_row.addWidget(self._clip_fade_out_spin)
        form.addRow("Fades", fade_row)

        flags_row = QHBoxLayout()
        self._clip_rev_chk = QCheckBox("Reverse")
        self._clip_rev_chk.toggled.connect(
            lambda c: self._update_selected_clip("reverse", reverse=bool(c))
        )
        self._clip_mute_chk = QCheckBox("Mute Clip")
        self._clip_mute_chk.toggled.connect(
            lambda c: self._update_selected_clip("muted", muted=bool(c))
        )
        flags_row.addWidget(self._clip_rev_chk)
        flags_row.addWidget(self._clip_mute_chk)
        form.addRow("Flags", flags_row)

        # Exposed prominently for BOTH video and audio clips!
        self._clip_audio_mute_chk = QCheckBox("Mute Embedded / Clip Audio")
        self._clip_audio_mute_chk.setToolTip("Silences audio for this clip (works for BOTH Video and Audio clips)")
        self._clip_audio_mute_chk.toggled.connect(
            lambda c: self._update_selected_clip("audio_muted", audio_muted=bool(c))
        )
        form.addRow("Audio Mute", self._clip_audio_mute_chk)

        self._clip_fx_combo = QComboBox()
        for fx in FOLEY_FX_NAMES:
            self._clip_fx_combo.addItem(fx.replace("_", " ").title(), fx)
        self._clip_fx_combo.currentIndexChanged.connect(
            lambda _i: self._update_selected_clip("foley_fx", foley_fx=str(self._clip_fx_combo.currentData() or "none"))
        )
        form.addRow("Foley FX", self._clip_fx_combo)

        # Quick Video Look, Opacity, Scale (visible for video/image clips)
        self._clip_video_box = QFrame()
        self._clip_video_box.setObjectName("PanelBox")
        vf = QFormLayout(self._clip_video_box)
        vf.setContentsMargins(8, 8, 8, 8)
        vf.setSpacing(6)

        self._clip_look_combo = QComboBox()
        for key, spec in LOOK_PRESETS.items():
            self._clip_look_combo.addItem(str(spec.get("label", key.title())), key)
        self._clip_look_combo.currentIndexChanged.connect(
            lambda _i: self._update_selected_clip_video("look", grade={"look": str(self._clip_look_combo.currentData() or "neutral")})
        )
        vf.addRow("Quick Look", self._clip_look_combo)

        self._clip_opacity_spin = QDoubleSpinBox()
        self._clip_opacity_spin.setRange(0.0, 1.0)
        self._clip_opacity_spin.setSingleStep(0.05)
        self._clip_opacity_spin.valueChanged.connect(
            lambda v: self._update_selected_clip_video("opacity", transform={"opacity": float(v)})
        )
        vf.addRow("Opacity", self._clip_opacity_spin)

        self._clip_scale_spin = QDoubleSpinBox()
        self._clip_scale_spin.setRange(0.1, 4.0)
        self._clip_scale_spin.setSingleStep(0.05)
        self._clip_scale_spin.valueChanged.connect(
            lambda v: self._update_selected_clip_video("scale", transform={"scale": float(v)})
        )
        vf.addRow("Scale", self._clip_scale_spin)

        btn_vdesign = QPushButton("Open in Video Design →")
        btn_vdesign.setProperty("accent", "cyan")
        btn_vdesign.clicked.connect(lambda: self.ctx.store.set_active_tab("video"))
        vf.addRow(btn_vdesign)

        lay.addWidget(self._clip_form_wrap)
        lay.addWidget(self._clip_video_box)
        lay.addStretch(1)
        return page

    def _build_track_inspector_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.setSpacing(8)

        self._trk_header_lbl = QLabel("Select a track header to configure recording & input.")
        self._trk_header_lbl.setWordWrap(True)
        self._trk_header_lbl.setProperty("muted", True)
        lay.addWidget(self._trk_header_lbl)

        self._trk_form_wrap = QWidget()
        form = QFormLayout(self._trk_form_wrap)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(6)

        self._trk_name_edit = QLineEdit()
        self._trk_name_edit.editingFinished.connect(
            lambda: self._update_selected_track("name", name=self._trk_name_edit.text().strip() or "Track")
        )
        form.addRow("Track Name", self._trk_name_edit)

        dev_row = QHBoxLayout()
        self._trk_device_combo = QComboBox()
        self._trk_device_combo.currentIndexChanged.connect(self._on_track_device_changed)
        self._btn_scan_dev = QPushButton("Scan")
        self._btn_scan_dev.setFixedWidth(48)
        self._btn_scan_dev.setToolTip("Refresh audio/video capture devices in the background")
        self._btn_scan_dev.clicked.connect(self._on_scan_devices)
        dev_row.addWidget(self._trk_device_combo, 1)
        dev_row.addWidget(self._btn_scan_dev)
        form.addRow("Input Device", dev_row)

        arm_row = QHBoxLayout()
        arm_row.setSpacing(5)
        self._trk_arm_btn = QPushButton("● Arm (R)")
        self._trk_arm_btn.setCheckable(True)
        self._trk_arm_btn.setProperty("danger", True)
        self._trk_arm_btn.toggled.connect(
            lambda c: self._update_selected_track("record_armed", record_armed=bool(c))
        )
        self._trk_mon_btn = QPushButton("Monitor (I)")
        self._trk_mon_btn.setCheckable(True)
        self._trk_mon_btn.toggled.connect(
            lambda c: self._update_selected_track("monitor_input", monitor_input=bool(c))
        )
        arm_row.addWidget(self._trk_arm_btn)
        arm_row.addWidget(self._trk_mon_btn)
        form.addRow("Record", arm_row)

        self._trk_vol_spin = QDoubleSpinBox()
        self._trk_vol_spin.setRange(-60.0, 12.0)
        self._trk_vol_spin.setSingleStep(0.5)
        self._trk_vol_spin.setSuffix(" dB")
        self._trk_vol_spin.valueChanged.connect(
            lambda v: self._update_selected_track("volume_db", volume_db=float(v))
        )
        form.addRow("Volume", self._trk_vol_spin)

        self._trk_pan_spin = QDoubleSpinBox()
        self._trk_pan_spin.setRange(-1.0, 1.0)
        self._trk_pan_spin.setSingleStep(0.05)
        self._trk_pan_spin.valueChanged.connect(
            lambda v: self._update_selected_track("pan", pan=float(v))
        )
        form.addRow("Pan", self._trk_pan_spin)

        self._btn_del_track = QPushButton("Delete Track")
        self._btn_del_track.setProperty("danger", True)
        self._btn_del_track.setToolTip("Remove this track and its clips from the timeline")
        self._btn_del_track.clicked.connect(self._on_delete_track)
        form.addRow("", self._btn_del_track)

        lay.addWidget(self._trk_form_wrap)

        # Live Input Peak Meter + YIN Pitch Tuner card
        tuner_box = QFrame()
        tuner_box.setObjectName("PanelBox")
        tl = QVBoxLayout(tuner_box)
        tl.setContentsMargins(8, 8, 8, 8)
        tl.setSpacing(6)

        t_title = QLabel("Live Input Monitor & YIN Pitch Tuner")
        t_title.setStyleSheet(f"font-weight: 700; color: {COLORS['cyan']};")
        tl.addWidget(t_title)

        self._input_meter = LevelMeterBar(orientation="horizontal", show_peak_text=True)
        tl.addWidget(self._input_meter)

        self._pitch_lbl = QLabel("Pitch: --   (0.0 Hz  |  0 cents)")
        self._pitch_lbl.setProperty("role", "mono")
        self._pitch_lbl.setStyleSheet(f"color: {COLORS['amber']}; font-size: 12px;")
        tl.addWidget(self._pitch_lbl)

        lay.addWidget(tuner_box)
        lay.addStretch(1)
        return page

    def _build_timeline_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("PanelBox")
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(6)

        # Crisp timeline toolbar
        tb = QHBoxLayout()
        tb.setSpacing(5)

        btn_v = QPushButton("+ Video Track")
        btn_v.clicked.connect(lambda: self.ctx.store.add_track(kind="video"))
        btn_a = QPushButton("+ Audio Track")
        btn_a.clicked.connect(lambda: self.ctx.store.add_track(kind="audio"))

        btn_split = QPushButton("Split")
        btn_split.clicked.connect(self._on_split_clip)
        btn_dup = QPushButton("Duplicate")
        btn_dup.clicked.connect(self._on_duplicate_clip)
        btn_rev = QPushButton("Reverse")
        btn_rev.clicked.connect(self._on_reverse_clip)
        btn_del = QPushButton("Delete")
        btn_del.clicked.connect(self._on_delete_clip)
        btn_cue = QPushButton("+ Cue")
        btn_cue.clicked.connect(self._on_add_cue_marker)

        self._snap_combo = QComboBox()
        self._snap_combo.addItem("Snap: Beat", "beat")
        self._snap_combo.addItem("Snap: 0.5s", "half")
        self._snap_combo.addItem("Snap: Frame", "frame")
        self._snap_combo.addItem("Snap: Off", "off")
        self._snap_combo.currentIndexChanged.connect(self._on_snap_changed)

        self._bpm_spin = QDoubleSpinBox()
        self._bpm_spin.setRange(40.0, 240.0)
        self._bpm_spin.setDecimals(1)
        self._bpm_spin.setPrefix("BPM ")
        self._bpm_spin.setFixedWidth(96)
        self._bpm_spin.valueChanged.connect(self._on_bpm_changed)

        self._btn_metro = QPushButton("Click")
        self._btn_metro.setCheckable(True)
        self._btn_metro.setToolTip("BPM Metronome Click")
        self._btn_metro.toggled.connect(self._on_metronome_toggled)

        zoom_lbl = QLabel("Zoom")
        zoom_lbl.setProperty("muted", True)
        self._zoom_slider = QSlider(Qt.Orientation.Horizontal)
        self._zoom_slider.setRange(20, 240)
        self._zoom_slider.setValue(72)
        self._zoom_slider.setFixedWidth(90)
        self._zoom_slider.valueChanged.connect(self._on_zoom_slider)

        self._btn_countin = QPushButton("Count-In")
        self._btn_countin.setCheckable(True)
        self._btn_countin.setProperty("pill", True)

        self._countin_badge = QLabel("")
        self._countin_badge.setProperty("role", "mono")
        self._countin_badge.setStyleSheet(
            f"background-color: #4a3412; border: 1px solid {COLORS['amber']}; "
            f"border-radius: 10px; padding: 2px 9px; font-size: 11px; font-weight: 700; color: #fff3d6;"
        )
        self._countin_badge.setVisible(False)

        self._armed_badge = QLabel("0 armed")
        self._armed_badge.setProperty("role", "badge")

        self._btn_rec = QPushButton("● RECORD")
        self._btn_rec.setProperty("danger", True)
        self._btn_rec.setCheckable(True)
        self._btn_rec.clicked.connect(self._on_toggle_record)

        for w in (
            btn_v,
            btn_a,
            btn_split,
            btn_dup,
            btn_rev,
            btn_del,
            btn_cue,
            self._snap_combo,
            self._bpm_spin,
            self._btn_metro,
            zoom_lbl,
            self._zoom_slider,
        ):
            tb.addWidget(w)
        tb.addStretch(1)
        tb.addWidget(self._btn_countin)
        tb.addWidget(self._countin_badge)
        tb.addWidget(self._armed_badge)
        tb.addWidget(self._btn_rec)

        lay.addLayout(tb)

        # Timeline widget + real vertical scrollbar + horizontal scrollbar
        tl_row = QHBoxLayout()
        tl_row.setContentsMargins(0, 0, 0, 0)
        tl_row.setSpacing(2)

        self._timeline = TimelineWidget(self.ctx, self)
        self._timeline.playheadScrubbed.connect(self._on_timeline_scrub)
        self._timeline.clipSelected.connect(self._on_timeline_clip_selected)
        self._timeline.trackSelected.connect(self._on_timeline_track_selected)
        self._timeline.zoomChanged.connect(lambda z: self._zoom_slider.setValue(int(round(z))))
        self._timeline.scrollYChanged.connect(self._on_timeline_scroll_y_changed)
        self._timeline.viewportChanged.connect(self._update_timeline_scrollbars)
        tl_row.addWidget(self._timeline, 1)

        self._tl_vbar = QScrollBar(Qt.Orientation.Vertical)
        self._tl_vbar.setRange(0, 0)
        self._tl_vbar.valueChanged.connect(self._timeline.set_scroll_y)
        tl_row.addWidget(self._tl_vbar)

        lay.addLayout(tl_row, 1)

        self._tl_hbar = QScrollBar(Qt.Orientation.Horizontal)
        self._tl_hbar.setRange(0, 600)
        self._tl_hbar.valueChanged.connect(lambda v: self._timeline.set_scroll_x(v / 10.0))
        lay.addWidget(self._tl_hbar)

        return panel

    # ------------------------------------------------------------------
    # Store Subscriptions (Thread-Safe Qt Signal Bridge + Zero Hidden Work)
    # ------------------------------------------------------------------
    def _connect_store(self) -> None:
        self._unsubs = [
            self.ctx.store.subscribe("vault_changed", lambda p=None: self._emit_store("vault_changed", p)),
            self.ctx.store.subscribe("project_changed", lambda p=None: self._emit_store("project_changed", p)),
            self.ctx.store.subscribe("mix_changed", lambda p=None: self._emit_store("mix_changed", p)),
            self.ctx.store.subscribe("selection_changed", lambda p=None: self._emit_store("selection_changed", p)),
            self.ctx.store.subscribe("transport_changed", lambda p=None: self._emit_store("transport_changed", p)),
            self.ctx.store.subscribe("project_loaded", lambda p=None: self._emit_store("project_loaded", p)),
        ]

    def _emit_store(self, event_name: str, payload: Any = None) -> None:
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        try:
            self._storeSignal.emit(event_name, payload)
        except RuntimeError:
            pass

    def _reset_for_project_loaded(self) -> None:
        """Reset all per-project transient caches, source monitor state & recording indicators."""
        self._project_rev += 1
        self._timeline.clear_peaks_cache()
        self._source_peaks_cache.clear()
        self._source_asset_id = ""
        self._source_playhead_s = 0.0
        self._source_mark_in_s = None
        self._source_mark_out_s = None
        self._last_render_key = ()
        self._last_selected_clip_id = ""
        self._last_selected_track_id = ""
        self._count_in_beat = 0
        self._count_in_total = 0
        self._stopping_rec = False
        self._req_meta.clear()
        self._timeline.set_scroll_x(0.0)
        self._timeline.set_scroll_y(0)

    def _on_store_event_gui(self, event_name: str, payload: Any = None) -> None:
        if self._disposed or getattr(self.ctx, "_closed", False):
            return

        # O(1) cache invalidations & rev increments always run cleanly
        if event_name == "project_loaded":
            self._reset_for_project_loaded()
        elif event_name == "vault_changed" and isinstance(payload, dict) and payload.get("action") == "delete":
            del_aid = str(payload.get("asset_id") or "")
            if del_aid:
                self._timeline.clear_peaks_cache(del_aid)
                self._source_peaks_cache.pop(del_aid, None)
                if self._source_asset_id == del_aid:
                    self._source_asset_id = ""
                    self._source_playhead_s = 0.0
                    self._source_mark_in_s = None
                    self._source_mark_out_s = None
        elif event_name == "project_changed":
            self._project_rev += 1

        # ZERO hidden-tab work: defer all UI/inspector/vault/render updates until showEvent()!
        if not self.isVisible():
            self._dirty_events.add(event_name)
            return

        self._apply_store_events({event_name})

    def _apply_store_events(self, events: set[str]) -> None:
        if not events or self._disposed or getattr(self.ctx, "_closed", False):
            return
        if "project_loaded" in events:
            self._refresh_vault_list()
            self._refresh_inspector(auto_switch=True)
            self._refresh_transport_ui()
            self._update_timeline_scrollbars()
            self._timeline.update()
            self._render_monitor(force=True)
            return

        if "vault_changed" in events:
            self._refresh_vault_list()
        if "project_changed" in events or "selection_changed" in events or "mix_changed" in events:
            self._refresh_inspector(auto_switch=("selection_changed" in events))
            self._update_timeline_scrollbars()
        if "project_changed" in events or "mix_changed" in events:
            self._refresh_transport_ui()
        elif "transport_changed" in events:
            self._refresh_playhead_ui()
        if "project_changed" in events or "selection_changed" in events or "transport_changed" in events or "mix_changed" in events:
            self._timeline.update()
        if "project_changed" in events or "selection_changed" in events or "vault_changed" in events:
            self._render_monitor(force=True)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        if self._dirty_events:
            dirty = set(self._dirty_events)
            self._dirty_events.clear()
            self._apply_store_events(dirty)
        else:
            self._update_timeline_scrollbars()
            self._render_monitor(force=False)

    def cleanup(self) -> None:
        """Unsubscribe from StudioStore, stop background workers, and mark disposed."""
        self._disposed = True
        for unsub in list(self._unsubs):
            try:
                unsub()
            except Exception:
                pass
        self._unsubs.clear()
        for w in list(self._bg_workers):
            try:
                if w.isRunning():
                    w.quit()
                    w.wait(1500)
            except Exception:
                pass
        self._bg_workers.clear()

    def closeEvent(self, event: Any) -> None:
        self.cleanup()
        super().closeEvent(event)

    def _register_bg_worker(self, worker: QThread) -> None:
        self._bg_workers.append(worker)

        def _drop() -> None:
            try:
                if worker in self._bg_workers:
                    self._bg_workers.remove(worker)
            except Exception:
                pass

        worker.finished.connect(_drop)
        worker.finished.connect(worker.deleteLater)

    # ------------------------------------------------------------------
    # Media Vault Actions
    # ------------------------------------------------------------------
    def _set_filter(self, key: str) -> None:
        self._asset_filter = key
        for k, b in self._filter_btns.items():
            b.setChecked(k == key)
        self._refresh_vault_list()

    def _refresh_vault_list(self) -> None:
        search = self._search_edit.text().strip()
        kind = None
        source = None
        if self._asset_filter in ("video", "audio", "image"):
            kind = self._asset_filter
        elif self._asset_filter == "takes":
            source = "recording"
        elif self._asset_filter == "radio":
            source = "radio"

        assets = self.ctx.vault.list_assets(kind=kind, source=source, search=search)
        if self._asset_filter == "takes":
            extra_takes = self.ctx.vault.list_assets(source="take", search=search)
            seen = {a.id for a in assets}
            for a in extra_takes:
                if a.id not in seen:
                    assets.append(a)

        all_count = len(self.ctx.vault.list_assets())
        self._vault_count_lbl.setText(f"{all_count} vaulted")

        selected_id = self.ctx.store.project.selected_asset_id
        self._vault_list.blockSignals(True)
        self._vault_list.clear()
        sel_row = -1
        for idx, asset in enumerate(assets):
            tag = "VID" if asset.kind == "video" else "IMG" if asset.kind == "image" else "AUD"
            dur_str = format_duration_short(asset.duration) if asset.duration > 0 else (f"{asset.width}x{asset.height}" if asset.width else "0.0s")
            text = f"[{tag}] {asset.name}\n{dur_str}  •  {asset.source.upper()}  •  VAULTED"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, asset.id)
            if asset.thumbnail_path and Path(asset.thumbnail_path).is_file():
                pix = QPixmap(asset.thumbnail_path)
                if not pix.isNull():
                    item.setIcon(QIcon(pix.scaled(44, 26, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)))
            self._vault_list.addItem(item)
            if asset.id == selected_id:
                sel_row = idx
        if sel_row >= 0:
            self._vault_list.setCurrentRow(sel_row)
        self._vault_list.blockSignals(False)

    def _current_vault_asset_id(self) -> str:
        item = self._vault_list.currentItem()
        if item is not None:
            return str(item.data(Qt.ItemDataRole.UserRole) or "")
        return self.ctx.store.project.selected_asset_id

    def _sync_source_asset(self, aid: str) -> None:
        if aid and aid != self._source_asset_id:
            self._source_asset_id = aid
            self._source_playhead_s = 0.0
            self._source_mark_in_s = None
            self._source_mark_out_s = None

    def _on_vault_selection_changed(self, current: QListWidgetItem | None, _prev: QListWidgetItem | None) -> None:
        if current is None:
            return
        aid = str(current.data(Qt.ItemDataRole.UserRole) or "")
        if aid:
            self._sync_source_asset(aid)
            self.ctx.store.select_asset(aid)
            if self._monitor_mode == "source":
                self._refresh_transport_ui()
                self._render_monitor(force=True)

    def _on_import_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "Import Media into VTX Vault",
            "",
            "Media Files (*.mp4 *.mov *.mkv *.webm *.avi *.wav *.mp3 *.flac *.ogg *.m4a *.aac *.png *.jpg *.jpeg *.webp);;All Files (*.*)",
        )
        if not paths:
            return
        imported = 0
        for p in paths:
            try:
                asset = self.ctx.store.import_media_file(p, source="upload")
                self.ctx.store.select_asset(asset.id)
                imported += 1
            except Exception as exc:
                self.ctx.store.notify_toast(f"Import failed for {Path(p).name}: {exc}", level="error")
        if imported:
            self.ctx.store.notify_toast(f"Vaulted {imported} media file(s) permanently.")

    def _on_import_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Import Media Folder into Vault")
        if not folder:
            return
        count = 0
        for fp in sorted(Path(folder).rglob("*")):
            if fp.is_file() and fp.suffix.lower() in ALL_MEDIA_EXTS:
                try:
                    self.ctx.store.import_media_file(fp, source="upload")
                    count += 1
                except Exception:
                    pass
        self.ctx.store.notify_toast(f"Vaulted {count} media file(s) from folder.")

    def _on_create_test_video(self) -> None:
        if not self._btn_test_video.isEnabled():
            return
        self._btn_test_video.setEnabled(False)
        self._btn_test_video.setText("Generating...")
        self.ctx.store.notify_toast("Generating SMPTE Test Video in background...", level="info")

        worker = _EditTestVideoWorker(self)
        worker.finished_ok.connect(self._on_test_video_ready)
        worker.failed.connect(self._on_test_video_failed)
        self._register_bg_worker(worker)
        worker.start()

    def _on_test_video_ready(self, mp4_path_str: str, tmp_dir_str: str) -> None:
        self._btn_test_video.setEnabled(True)
        self._btn_test_video.setText("+ Test Video")
        try:
            if self._disposed or getattr(self.ctx, "_closed", False):
                return
            asset = self.ctx.store.import_media_file(
                Path(mp4_path_str),
                source="testcard",
                tags=["testcard", "smpte"],
                display_name="VTX SMPTE Test Card (5s).mp4",
            )
            self._sync_source_asset(asset.id)
            self.ctx.store.select_asset(asset.id)
            vtrk = next((t for t in self.ctx.store.project.tracks if t.kind == "video"), None)
            if vtrk is None:
                vtrk = self.ctx.store.add_track("V1 Main Video", kind="video")
            self.ctx.store.add_clip(
                track_id=vtrk.id,
                asset_id=asset.id,
                start_s=self.ctx.store.project.playhead_s,
                duration_s=asset.duration or 5.0,
            )
            self.ctx.store.notify_toast("Generated & vaulted SMPTE Test Video Clip on timeline.", level="ok")
        except Exception as exc:
            self.ctx.store.notify_toast(f"Test video import failed: {exc}", level="error")
        finally:
            if tmp_dir_str:
                shutil.rmtree(tmp_dir_str, ignore_errors=True)

    def _on_test_video_failed(self, err_msg: str) -> None:
        self._btn_test_video.setEnabled(True)
        self._btn_test_video.setText("+ Test Video")
        if not self._disposed and not getattr(self.ctx, "_closed", False):
            self.ctx.store.notify_toast(f"Test video generation failed: {err_msg}", level="error")

    def _resolve_target_track_id(self, asset: MediaAsset) -> str:
        proj = self.ctx.store.project
        wanted_kind = "video" if asset.kind in ("video", "image") else "audio"
        sel_trk = self.ctx.store.get_track(proj.selected_track_id)
        if sel_trk is not None and sel_trk.kind == wanted_kind and not sel_trk.locked:
            return sel_trk.id
        compat = [t for t in proj.tracks if t.kind == wanted_kind and not t.locked]
        return compat[0].id if compat else self.ctx.store.add_track(kind=wanted_kind).id

    def _on_add_asset_to_timeline(self) -> None:
        aid = self._current_vault_asset_id()
        if not aid:
            self.ctx.store.notify_toast("Select an asset in the Media Vault first.", level="warn")
            return
        asset = self.ctx.vault.get_asset(aid)
        if asset is None:
            return
        proj = self.ctx.store.project
        target_tid = self._resolve_target_track_id(asset)
        self.ctx.store.add_clip(
            track_id=target_tid,
            asset_id=asset.id,
            start_s=proj.playhead_s,
        )
        self.ctx.store.notify_toast(f"Added '{asset.name}' to timeline.", level="ok")

    def _on_insert_source_to_timeline(self) -> None:
        """Insert selected vault asset onto timeline using independent Source [mark_in, mark_out] slice when set."""
        aid = self._current_vault_asset_id()
        if not aid:
            self.ctx.store.notify_toast("Select an asset in the Media Vault first.", level="warn")
            return
        asset = self.ctx.vault.get_asset(aid)
        if asset is None:
            return
        proj = self.ctx.store.project
        target_tid = self._resolve_target_track_id(asset)

        use_marks = (
            (self._source_mark_in_s is not None or self._source_mark_out_s is not None)
            and (not self._source_asset_id or self._source_asset_id == aid)
        )
        if use_marks:
            asset_dur = float(getattr(asset, "duration", 0.0) or 0.0)
            m_in = max(0.0, float(self._source_mark_in_s or 0.0))
            if self._source_mark_out_s is not None:
                m_out = float(self._source_mark_out_s)
            elif asset_dur > 0.0:
                m_out = asset_dur
            else:
                m_out = m_in + (5.0 if asset.kind == "image" else 4.0)
            if m_out < m_in:
                m_in, m_out = m_out, m_in
            if asset_dur > 0.0:
                m_in = min(m_in, max(0.0, asset_dur - 0.1))
                m_out = min(asset_dur, max(m_in + 0.1, m_out))
            dur = max(0.1, m_out - m_in)
            self.ctx.store.add_clip(
                track_id=target_tid,
                asset_id=asset.id,
                start_s=proj.playhead_s,
                duration_s=dur,
                offset_s=m_in,
            )
            self.ctx.store.notify_toast(
                f"Inserted '{asset.name}' slice [{m_in:.2f}s–{m_out:.2f}s] ({dur:.2f}s) onto timeline.",
                level="ok",
            )
        else:
            self.ctx.store.add_clip(
                track_id=target_tid,
                asset_id=asset.id,
                start_s=proj.playhead_s,
            )
            self.ctx.store.notify_toast(f"Inserted '{asset.name}' onto timeline.", level="ok")

    def _on_load_in_source(self) -> None:
        aid = self._current_vault_asset_id()
        if aid:
            self._sync_source_asset(aid)
            self.ctx.store.select_asset(aid)
        self._set_monitor_mode("source")

    def _on_send_to_radio(self) -> None:
        aid = self._current_vault_asset_id()
        if not aid:
            return
        asset = self.ctx.vault.get_asset(aid)
        if asset is None or (asset.kind != "audio" and not asset.has_audio):
            self.ctx.store.notify_toast("Only audio-bearing assets can be sent to Radio.", level="warn")
            return
        self.ctx.radio.add_asset(aid)
        self.ctx.store.notify_toast(f"Added '{asset.name}' to Radio playlist.", level="ok")

    def _on_delete_asset(self, force: bool = False) -> None:
        aid = self._current_vault_asset_id()
        if not aid:
            return
        asset = self.ctx.vault.get_asset(aid)
        refs = self.ctx.store.get_asset_references(aid) if hasattr(self.ctx.store, "get_asset_references") else {"total": 0}
        if not force and int(refs.get("total", 0)) > 0:
            lines: list[str] = []
            clips = refs.get("clips") or []
            if clips:
                lines.append(f"• {len(clips)} timeline clip(s)")
            if refs.get("radio"):
                lines.append("• Radio playlist")
            layers = refs.get("scene_layers") or []
            if layers:
                lines.append(f"• {len(layers)} Scene Ambience layer(s)")
            if refs.get("takes"):
                lines.append("• Takes Lab list")
            detail = "\n".join(lines) if lines else f"• {refs['total']} active reference(s)"
            name_disp = asset.name if asset is not None else aid
            ans = QMessageBox.question(
                self,
                "Delete Referenced Media Asset",
                f"'{name_disp}' is currently referenced by:\n{detail}\n\n"
                "Deleting it from the Media Vault will remove these references from the project. Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        if self.ctx.store.delete_media_asset(aid):
            self.ctx.store.notify_toast(f"Removed '{asset.name if asset else aid}' from vault.", level="ok")

    # ------------------------------------------------------------------
    # Monitor & Transport Actions
    # ------------------------------------------------------------------
    def _set_monitor_mode(self, mode: str) -> None:
        self._monitor_mode = "source" if mode == "source" else "program"
        self._btn_mode_prog.setChecked(self._monitor_mode == "program")
        self._btn_mode_src.setChecked(self._monitor_mode == "source")
        if self._monitor_mode == "source":
            aid = self._current_vault_asset_id()
            if aid:
                self._sync_source_asset(aid)
        self._refresh_transport_ui()
        self._render_monitor(force=True)

    def _on_safe_zones_toggled(self, checked: bool) -> None:
        self._safe_zones = bool(checked)
        self._render_monitor(force=True)

    def _on_grade_bypass_toggled(self, checked: bool) -> None:
        if self._syncing_ui:
            return
        clip = self._active_video_clip()
        if clip is not None:
            self.ctx.store.update_clip(
                clip.id,
                push_undo=True,
                undo_key=f"edit:clip:{clip.id}:grade_bypass",
                grade={"bypass": bool(checked)},
            )
            self._render_monitor(force=True)

    def _active_video_clip(self) -> Clip | None:
        proj = self.ctx.store.project
        sel = self.ctx.store.get_clip(proj.selected_clip_id)
        if sel is not None and sel.kind in ("video", "image"):
            return sel
        t = proj.playhead_s
        for clip in proj.clips:
            if clip.kind in ("video", "image") and clip.start_s <= t <= clip.end_s:
                return clip
        return next((c for c in proj.clips if c.kind in ("video", "image")), None)

    def _active_source_asset(self) -> MediaAsset | None:
        aid = self._current_vault_asset_id() or self._source_asset_id
        if not aid:
            return None
        asset = self.ctx.vault.get_asset(aid)
        if asset is not None:
            self._sync_source_asset(asset.id)
        return asset

    def _on_toggle_play(self) -> None:
        fn = getattr(self.ctx.audio, "toggle_play", None)
        if callable(fn):
            fn()
        else:
            self.ctx.audio.toggle()
        self._refresh_transport_ui()

    def _on_stop(self) -> None:
        if self._monitor_mode == "source":
            self._source_playhead_s = 0.0
            self._refresh_transport_ui()
            self._render_monitor(force=True)
            return
        self.ctx.audio.stop(rewind=True)
        self._refresh_transport_ui()
        self._render_monitor(force=True)

    def _step_frame(self, delta: int) -> None:
        fps = max(1.0, float(self.ctx.store.project.fps or 30.0))
        if self._monitor_mode == "source":
            asset = self._active_source_asset()
            max_dur = max(0.0, float(getattr(asset, "duration", 0.0) or 0.0)) if asset is not None else 0.0
            new_t = max(0.0, self._source_playhead_s + delta / fps)
            if max_dur > 0.0:
                new_t = min(max_dur, new_t)
            self._source_playhead_s = new_t
            self._refresh_transport_ui()
            self._render_monitor(force=True, interactive=False)
            return
        new_t = max(0.0, self.ctx.store.project.playhead_s + delta / fps)
        self.ctx.audio.seek(new_t)
        self.ctx.store.set_playhead(new_t, persist=False)
        self._render_monitor(force=True, interactive=False)

    def _on_loop_toggled(self, checked: bool) -> None:
        if self._syncing_ui:
            return
        self.ctx.store.project.loop_enabled = bool(checked)
        self.ctx.store.commit("Toggle loop", push_undo=True, undo_key="edit:loop_enabled")

    def _on_mark_in(self) -> None:
        """Set independent Source Mark In (NEVER hijacks proj.loop_in_s / proj.loop_out_s)."""
        asset = self._active_source_asset()
        asset_dur = float(getattr(asset, "duration", 0.0) or 0.0) if asset is not None else 0.0
        if self._monitor_mode == "source":
            t = max(0.0, float(self._source_playhead_s))
        else:
            t = max(0.0, float(self.ctx.store.project.playhead_s))
        if asset_dur > 0.0:
            t = min(t, max(0.0, asset_dur - 0.1))
        self._source_mark_in_s = t
        if self._source_mark_out_s is not None and self._source_mark_out_s <= t + 0.05:
            self._source_mark_out_s = min(asset_dur, t + 0.1) if asset_dur > 0.0 else (t + 0.1)
        self.ctx.store.notify_toast(f"Source Mark In set at {t:.2f}s (Timeline Loop unchanged).", level="info")
        if self._monitor_mode == "source":
            self._render_monitor(force=True, interactive=False)

    def _on_mark_out(self) -> None:
        """Set independent Source Mark Out (NEVER hijacks proj.loop_in_s / proj.loop_out_s)."""
        asset = self._active_source_asset()
        asset_dur = float(getattr(asset, "duration", 0.0) or 0.0) if asset is not None else 0.0
        if self._monitor_mode == "source":
            t = max(0.0, float(self._source_playhead_s))
        else:
            t = max(0.0, float(self.ctx.store.project.playhead_s))
        if asset_dur > 0.0:
            t = min(t, asset_dur)
        if self._source_mark_in_s is not None and t <= self._source_mark_in_s + 0.05:
            self._source_mark_in_s = max(0.0, t - 0.1)
        self._source_mark_out_s = max(0.1, t)
        self.ctx.store.notify_toast(f"Source Mark Out set at {self._source_mark_out_s:.2f}s (Timeline Loop unchanged).", level="info")
        if self._monitor_mode == "source":
            self._render_monitor(force=True, interactive=False)

    def _on_scrub_moved(self, val: int) -> None:
        if self._monitor_mode == "source":
            asset = self._active_source_asset()
            dur = max(0.1, float(getattr(asset, "duration", 0.0) or 5.0)) if asset is not None else 5.0
            self._source_playhead_s = (val / 1000.0) * dur
            self._tc_lbl.setText(format_timecode(self._source_playhead_s, self.ctx.store.project.fps))
            self._render_monitor(force=True, interactive=True)
            return
        dur = max(10.0, self.ctx.store.project.duration_s())
        t = (val / 1000.0) * dur
        self.ctx.store.set_playhead(t, persist=False, source="ui")
        self._render_monitor(force=True, interactive=True)

    def _on_timeline_scrub(self, t: float) -> None:
        self.ctx.store.set_playhead(t, persist=False, source="ui")
        self._render_monitor(force=True, interactive=True)

    def _refresh_playhead_ui(self) -> None:
        """Ultra-fast O(1) playhead & play-button sync for high-frequency transport_changed events."""
        proj = self.ctx.store.project
        self._syncing_ui = True
        try:
            playing = bool(getattr(self.ctx.audio, "playing", False))
            play_txt = "⏸ Pause" if playing else "▶ Play"
            if self._btn_play.text() != play_txt:
                self._btn_play.setText(play_txt)
            if self._monitor_mode == "program":
                self._tc_lbl.setText(format_timecode(proj.playhead_s, proj.fps))
                if not self._scrub_slider.isSliderDown():
                    dur = max(10.0, proj.duration_s())
                    self._scrub_slider.setValue(int(round(min(1.0, proj.playhead_s / dur) * 1000.0)))
        finally:
            self._syncing_ui = False

    def _update_timeline_scrollbars(self) -> None:
        max_h = max(0, int((self._timeline.content_duration_s() - 5.0) * 10))
        self._tl_hbar.setRange(0, max_h)
        max_v = max(0, self._timeline.content_height_px() - max(100, self._timeline.height()))
        self._tl_vbar.blockSignals(True)
        self._tl_vbar.setRange(0, max_v)
        self._tl_vbar.setPageStep(max(40, self._timeline.height() - TimelineWidget.RULER_H))
        self._tl_vbar.setValue(min(self._timeline.scroll_y_px, max_v))
        self._tl_vbar.blockSignals(False)

    def _on_timeline_scroll_y_changed(self, y_px: int) -> None:
        self._tl_vbar.blockSignals(True)
        self._tl_vbar.setValue(int(y_px))
        self._tl_vbar.blockSignals(False)

    def _refresh_transport_ui(self) -> None:
        proj = self.ctx.store.project
        self._syncing_ui = True
        try:
            playing = bool(getattr(self.ctx.audio, "playing", False))
            self._btn_play.setText("⏸ Pause" if playing else "▶ Play")
            self._btn_loop.setChecked(bool(proj.loop_enabled))

            if self._monitor_mode == "source":
                asset = self._active_source_asset()
                s_dur = max(0.1, float(getattr(asset, "duration", 0.0) or 5.0)) if asset is not None else 5.0
                self._source_playhead_s = max(0.0, min(self._source_playhead_s, s_dur))
                self._tc_lbl.setText(format_timecode(self._source_playhead_s, proj.fps))
                slider_val = int(round(min(1.0, self._source_playhead_s / s_dur) * 1000.0))
            else:
                self._tc_lbl.setText(format_timecode(proj.playhead_s, proj.fps))
                dur = max(10.0, proj.duration_s())
                slider_val = int(round(min(1.0, proj.playhead_s / dur) * 1000.0))

            if not self._scrub_slider.isSliderDown():
                self._scrub_slider.setValue(slider_val)

            idx = self._snap_combo.findData(proj.snap_mode)
            if idx >= 0:
                self._snap_combo.setCurrentIndex(idx)
            self._bpm_spin.setValue(float(proj.bpm or 120.0))

            armed_n = sum(1 for t in proj.tracks if t.record_armed)
            self._armed_badge.setText(f"{armed_n} armed")

            is_rec = bool(getattr(self.ctx.recorder, "recording", False))
            is_ci = bool(getattr(self.ctx.recorder, "counting_in", False))
            if self._stopping_rec:
                self._btn_rec.setEnabled(False)
                self._btn_rec.setChecked(True)
                self._btn_rec.setText("Saving...")
                self._countin_badge.setVisible(False)
            elif is_ci and not is_rec:
                self._btn_rec.setEnabled(True)
                self._btn_rec.setChecked(True)
                self._btn_rec.setText("✕ CANCEL")
                rem = max(1, (self._count_in_total - self._count_in_beat + 1) if self._count_in_total > 0 else 4)
                self._countin_badge.setText(f"COUNT-IN {rem}...")
                self._countin_badge.setVisible(True)
            elif is_rec:
                self._btn_rec.setEnabled(True)
                self._btn_rec.setChecked(True)
                self._btn_rec.setText("■ STOP REC")
                self._countin_badge.setText("● REC")
                self._countin_badge.setVisible(True)
            else:
                self._count_in_beat = 0
                self._count_in_total = 0
                self._btn_rec.setEnabled(True)
                self._btn_rec.setChecked(False)
                self._btn_rec.setText("● RECORD")
                self._countin_badge.setVisible(False)

            vclip = self._active_video_clip()
            self._btn_bypass.setChecked(bool(vclip.grade.bypass) if vclip is not None else False)

            self._update_timeline_scrollbars()
        finally:
            self._syncing_ui = False

    # ------------------------------------------------------------------
    # Inspector Sync & Mutations (Zero Tab Yanking + Canonical Devices + Undo)
    # ------------------------------------------------------------------
    def _set_inspector_tab(self, idx: int) -> None:
        idx = 1 if int(idx) == 1 else 0
        self._inspector_tab = idx
        self._insp_stack.setCurrentIndex(idx)
        self._on_inspector_tab_changed(idx)

    def _on_inspector_tab_changed(self, idx: int) -> None:
        self._inspector_tab = 1 if int(idx) == 1 else 0
        self._btn_insp_clip.setChecked(self._inspector_tab == 0)
        self._btn_insp_track.setChecked(self._inspector_tab == 1)

    def _on_timeline_clip_selected(self, _cid: str) -> None:
        self._set_inspector_tab(0)
        self._refresh_inspector(auto_switch=False)

    def _on_timeline_track_selected(self, _tid: str) -> None:
        self._set_inspector_tab(1)
        self._refresh_inspector(auto_switch=False)

    def _refresh_inspector(self, auto_switch: bool = False) -> None:
        proj = self.ctx.store.project
        clip = self.ctx.store.get_clip(proj.selected_clip_id)
        trk = self.ctx.store.get_track(proj.selected_track_id)

        self._syncing_ui = True
        try:
            # Only switch tab when selection genuinely changed (NEVER yank Track & Rec back to Clip on Arm/Monitor/edit!)
            if auto_switch:
                clip_changed = proj.selected_clip_id != self._last_selected_clip_id
                track_changed = proj.selected_track_id != self._last_selected_track_id
                if clip_changed and clip is not None:
                    self._inspector_tab = 0
                    self._insp_stack.setCurrentIndex(0)
                elif (clip is None) and (track_changed or clip_changed) and trk is not None:
                    self._inspector_tab = 1
                    self._insp_stack.setCurrentIndex(1)
            self._last_selected_clip_id = proj.selected_clip_id
            self._last_selected_track_id = proj.selected_track_id
            self._on_inspector_tab_changed(self._insp_stack.currentIndex())

            # Populate Clip Inspector
            self._clip_form_wrap.setEnabled(clip is not None)
            if clip is not None:
                self._clip_header_lbl.setText(
                    f"{clip.kind.upper()} Clip  •  Start {clip.start_s:.2f}s  •  Dur {clip.duration_s:.2f}s"
                )
                self._clip_name_edit.setText(clip.name)
                self._clip_gain_spin.setValue(float(clip.gain_db))
                self._clip_pitch_spin.setValue(float(clip.pitch_st))
                self._clip_speed_spin.setValue(float(clip.speed))
                self._clip_fade_in_spin.setValue(float(clip.fade_in_s))
                self._clip_fade_out_spin.setValue(float(clip.fade_out_s))
                self._clip_rev_chk.setChecked(bool(clip.reverse))
                self._clip_mute_chk.setChecked(bool(clip.muted))
                self._clip_audio_mute_chk.setChecked(bool(clip.audio_muted))
                fx_idx = self._clip_fx_combo.findData(clip.foley_fx or "none")
                self._clip_fx_combo.setCurrentIndex(max(0, fx_idx))

                is_vis = clip.kind in ("video", "image")
                self._clip_video_box.setVisible(is_vis)
                if is_vis:
                    lk_idx = self._clip_look_combo.findData(clip.grade.look)
                    self._clip_look_combo.setCurrentIndex(max(0, lk_idx))
                    self._clip_opacity_spin.setValue(float(clip.transform.opacity))
                    self._clip_scale_spin.setValue(float(clip.transform.scale))
            else:
                self._clip_header_lbl.setText("No clip selected — click any clip on the timeline.")
                self._clip_video_box.setVisible(False)

            # Populate Track Inspector (Volume & Pan enabled for ALL tracks including Video V1/V2!)
            self._trk_form_wrap.setEnabled(trk is not None)
            if trk is not None:
                self._trk_header_lbl.setText(f"{trk.kind.upper()} Track ({trk.id})")
                self._trk_name_edit.setText(trk.name)
                self._populate_track_devices(trk)
                self._trk_arm_btn.setChecked(bool(trk.record_armed))
                self._trk_mon_btn.setChecked(bool(trk.monitor_input))
                self._trk_vol_spin.setValue(float(trk.volume_db))
                self._trk_pan_spin.setValue(float(trk.pan))
                self._trk_vol_spin.setEnabled(True)
                self._trk_pan_spin.setEnabled(True)
                self._btn_del_track.setEnabled(len(proj.tracks) > 1)
            else:
                self._trk_header_lbl.setText("Click a track header to configure recording & input.")
                self._btn_del_track.setEnabled(False)
        finally:
            self._syncing_ui = False

    def _populate_track_devices(self, trk: Track | None = None) -> None:
        if trk is None or isinstance(trk, bool):
            trk = self.ctx.store.get_track(self.ctx.store.project.selected_track_id)
        if trk is None:
            return
        self._trk_device_combo.blockSignals(True)
        try:
            self._trk_device_combo.clear()
            devs = (
                self.ctx.recorder.list_video_devices(refresh=False)
                if trk.kind == "video"
                else self.ctx.recorder.list_input_devices(refresh=False)
            )
            for d in devs:
                self._trk_device_combo.addItem(str(d["name"]), str(d["id"]))

            canon_id = canonicalize_device_id(trk.input_device, kind=trk.kind)
            idx = self._trk_device_combo.findData(canon_id)
            if idx < 0 and trk.input_device:
                idx = self._trk_device_combo.findText(trk.input_device, Qt.MatchFlag.MatchFixedString)
            if idx < 0 and canon_id:
                # Preserve unrecognized/offline device ID cleanly instead of clobbering it!
                self._trk_device_combo.addItem(str(trk.input_device or canon_id), canon_id)
                idx = self._trk_device_combo.count() - 1
            if idx >= 0:
                self._trk_device_combo.setCurrentIndex(idx)
            elif self._trk_device_combo.count() > 0:
                self._trk_device_combo.setCurrentIndex(0)
        finally:
            self._trk_device_combo.blockSignals(False)

    def _on_scan_devices(self) -> None:
        if not self._btn_scan_dev.isEnabled():
            return
        self._btn_scan_dev.setEnabled(False)
        self._btn_scan_dev.setText("...")
        worker = _DeviceScanWorker(self.ctx.recorder, self)
        worker.finished_ok.connect(self._on_scan_devices_done)
        self._register_bg_worker(worker)
        worker.start()

    def _on_scan_devices_done(self) -> None:
        self._btn_scan_dev.setEnabled(True)
        self._btn_scan_dev.setText("Scan")
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        self._populate_track_devices()
        self.ctx.store.notify_toast("Capture device list refreshed.", level="ok")

    def _update_selected_clip(self, field_key: str, **fields: Any) -> None:
        if self._syncing_ui:
            return
        cid = self.ctx.store.project.selected_clip_id
        if not cid:
            return
        self.ctx.store.update_clip(
            cid,
            push_undo=True,
            undo_key=f"edit:clip:{cid}:{field_key}",
            **fields,
        )

    def _update_selected_clip_video(self, field_key: str, **fields: Any) -> None:
        if self._syncing_ui:
            return
        cid = self.ctx.store.project.selected_clip_id
        if not cid:
            return
        self.ctx.store.update_clip(
            cid,
            push_undo=True,
            undo_key=f"edit:clip:{cid}:{field_key}",
            **fields,
        )
        self._render_monitor(force=True)

    def _update_selected_track(self, field_key: str, **fields: Any) -> None:
        if self._syncing_ui:
            return
        tid = self.ctx.store.project.selected_track_id
        if not tid:
            return
        self.ctx.store.update_track(
            tid,
            push_undo=True,
            undo_key=f"edit:track:{tid}:{field_key}",
            **fields,
        )

    def _on_track_device_changed(self, _idx: int) -> None:
        if self._syncing_ui:
            return
        tid = self.ctx.store.project.selected_track_id
        trk = self.ctx.store.get_track(tid)
        if trk is None:
            return
        raw_dev = str(self._trk_device_combo.currentData() or "")
        canon = canonicalize_device_id(raw_dev, kind=trk.kind)
        self._update_selected_track("input_device", input_device=canon)

    def _on_clip_field_changed(self, *_args: Any) -> None:
        if self._syncing_ui:
            return
        cid = self.ctx.store.project.selected_clip_id
        if not cid:
            return
        self.ctx.store.update_clip(
            cid,
            push_undo=True,
            undo_key=f"edit:clip:{cid}:fields",
            name=self._clip_name_edit.text().strip() or "Clip",
            gain_db=self._clip_gain_spin.value(),
            pitch_st=self._clip_pitch_spin.value(),
            speed=self._clip_speed_spin.value(),
            fade_in_s=self._clip_fade_in_spin.value(),
            fade_out_s=self._clip_fade_out_spin.value(),
            reverse=self._clip_rev_chk.isChecked(),
            muted=self._clip_mute_chk.isChecked(),
            audio_muted=self._clip_audio_mute_chk.isChecked(),
            foley_fx=str(self._clip_fx_combo.currentData() or "none"),
        )

    def _on_clip_video_changed(self, *_args: Any) -> None:
        if self._syncing_ui:
            return
        cid = self.ctx.store.project.selected_clip_id
        if not cid:
            return
        self.ctx.store.update_clip(
            cid,
            push_undo=True,
            undo_key=f"edit:clip:{cid}:video",
            grade={"look": str(self._clip_look_combo.currentData() or "neutral")},
            transform={
                "opacity": self._clip_opacity_spin.value(),
                "scale": self._clip_scale_spin.value(),
            },
        )
        self._render_monitor(force=True)

    def _on_track_field_changed(self, *_args: Any) -> None:
        if self._syncing_ui:
            return
        tid = self.ctx.store.project.selected_track_id
        trk = self.ctx.store.get_track(tid)
        if trk is None:
            return
        raw_dev = str(self._trk_device_combo.currentData() or "")
        canon = canonicalize_device_id(raw_dev, kind=trk.kind)
        self.ctx.store.update_track(
            tid,
            push_undo=True,
            undo_key=f"edit:track:{tid}:fields",
            name=self._trk_name_edit.text().strip() or "Track",
            input_device=canon,
            record_armed=self._trk_arm_btn.isChecked(),
            monitor_input=self._trk_mon_btn.isChecked(),
            volume_db=self._trk_vol_spin.value(),
            pan=self._trk_pan_spin.value(),
        )

    def _on_delete_track(self, force: bool = False) -> None:
        proj = self.ctx.store.project
        trk = self.ctx.store.get_track(proj.selected_track_id)
        if trk is None:
            return
        if len(proj.tracks) <= 1:
            self.ctx.store.notify_toast("Cannot delete the last remaining track.", level="warn")
            return
        n_clips = sum(1 for c in proj.clips if c.track_id == trk.id)
        if n_clips > 0 and not force:
            ans = QMessageBox.question(
                self,
                "Delete Track",
                f"Delete track '{trk.name}' and its {n_clips} clip(s)?\n\nYou can undo this with Ctrl+Z.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        if self.ctx.store.remove_track(trk.id):
            self.ctx.store.notify_toast(f"Deleted track '{trk.name}'.", level="ok")

    # ------------------------------------------------------------------
    # Timeline Toolbar & Non-Blocking Recording Actions
    # ------------------------------------------------------------------
    def _on_split_clip(self) -> None:
        proj = self.ctx.store.project
        cid = proj.selected_clip_id
        if not cid:
            self.ctx.store.notify_toast("Select a clip to split at the playhead.", level="warn")
            return
        res = self.ctx.store.split_clip(cid, proj.playhead_s)
        if res is None:
            self.ctx.store.notify_toast("Move playhead inside the selected clip to split.", level="warn")

    def _on_duplicate_clip(self) -> None:
        cid = self.ctx.store.project.selected_clip_id
        if cid:
            self.ctx.store.duplicate_clip(cid)

    def _on_reverse_clip(self) -> None:
        cid = self.ctx.store.project.selected_clip_id
        clip = self.ctx.store.get_clip(cid)
        if clip is not None:
            self.ctx.store.update_clip(
                cid,
                push_undo=True,
                undo_key=f"edit:clip:{cid}:reverse",
                reverse=not clip.reverse,
            )

    def _on_delete_clip(self) -> None:
        cid = self.ctx.store.project.selected_clip_id
        if cid:
            self.ctx.store.delete_clip(cid)

    def _on_add_cue_marker(self) -> None:
        label, ok = QInputDialog.getText(self, "Add Cue Marker", "Marker label:", text="Cue")
        if ok and label.strip():
            self.ctx.store.add_cue_marker(self.ctx.store.project.playhead_s, label=label.strip())

    def _on_snap_changed(self, _idx: int) -> None:
        if self._syncing_ui:
            return
        self.ctx.store.project.snap_mode = str(self._snap_combo.currentData() or "beat")
        self.ctx.store.commit("Change snap mode", push_undo=False)

    def _on_bpm_changed(self, val: float) -> None:
        if self._syncing_ui:
            return
        self.ctx.store.project.bpm = float(val)
        self.ctx.store.commit("Change BPM", push_undo=True, immediate=False, undo_key="edit:bpm")

    def _on_metronome_toggled(self, checked: bool) -> None:
        self.ctx.audio.set_metronome(bool(checked))

    def _on_zoom_slider(self, val: int) -> None:
        self._timeline.set_zoom(float(val))

    def _on_toggle_record(self) -> None:
        if self._stopping_rec:
            return
        try:
            is_counting_in = bool(getattr(self.ctx.recorder, "counting_in", False))
            is_recording = bool(getattr(self.ctx.recorder, "recording", False))

            if is_counting_in and not is_recording:
                # Instant count-in cancellation!
                self.ctx.recorder.abort_recording()
                self._count_in_beat = 0
                self._count_in_total = 0
                self.ctx.store.notify_toast("Recording count-in cancelled.", level="warn")
                self._refresh_transport_ui()
                self._timeline.update()
                return

            if is_recording:
                # Non-blocking async finalization & vault commit!
                self._stopping_rec = True
                self._refresh_transport_ui()
                if hasattr(self.ctx.recorder, "stop_recording_async"):
                    self.ctx.recorder.stop_recording_async(
                        on_finished=lambda res: self._emit_rec_stopped(res)
                    )
                else:
                    res = self.ctx.recorder.stop_recording()
                    self._on_rec_stopped_gui(res)
                return

            count_in = 4 if self._btn_countin.isChecked() else 0
            self._count_in_beat = 0
            self._count_in_total = count_in
            info = self.ctx.recorder.start_recording(
                punch_in_s=self.ctx.store.project.playhead_s,
                count_in_beats=count_in,
                play_timeline=True,
                on_count_in_beat=lambda b, tot: self._emit_count_in_beat(b, tot),
                on_started=lambda st: self._emit_rec_started(st),
            )
            if info.get("counting_in"):
                self._count_in_beat = 1
                self._count_in_total = int(info.get("count_in_beats", count_in) or count_in)
                self.ctx.store.notify_toast(
                    f"Count-in ({self._count_in_total} beats)... click CANCEL or press Esc to abort.",
                    level="amber",
                )
        except Exception as exc:
            self._stopping_rec = False
            self._count_in_beat = 0
            self._count_in_total = 0
            self.ctx.store.notify_toast(f"Recording error: {exc}", level="error")
        self._refresh_transport_ui()
        self._timeline.update()

    def _emit_count_in_beat(self, beat: int, total: int) -> None:
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        try:
            self._countInBeatSignal.emit(int(beat), int(total))
        except RuntimeError:
            pass

    def _emit_rec_started(self, info: Any) -> None:
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        try:
            self._recStartedSignal.emit(info)
        except RuntimeError:
            pass

    def _emit_rec_stopped(self, results: Any) -> None:
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        try:
            self._recStoppedSignal.emit(results)
        except RuntimeError:
            pass

    def _on_count_in_beat_gui(self, beat: int, total: int) -> None:
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        self._count_in_beat = int(beat)
        self._count_in_total = int(total)
        rem = max(1, total - beat + 1)
        self._countin_badge.setText(f"COUNT-IN {rem}...")
        self._countin_badge.setVisible(True)
        self._btn_rec.setChecked(True)
        self._btn_rec.setText("✕ CANCEL")

    def _on_rec_started_gui(self, info: Any) -> None:
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        self._count_in_beat = 0
        self._count_in_total = 0
        d = info if isinstance(info, dict) else {}
        n_tracks = len(d.get("armed_audio_ids", [])) + len(d.get("armed_video_ids", []))
        self.ctx.store.notify_toast(f"● REC live on {max(1, n_tracks)} track(s)...", level="amber")
        self._refresh_transport_ui()
        self._timeline.update()

    def _on_rec_stopped_gui(self, results: Any) -> None:
        self._stopping_rec = False
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        res_list = results if isinstance(results, list) else []
        self.ctx.store.notify_toast(
            f"Recording committed: {len(res_list)} take(s) vaulted onto timeline.",
            level="ok" if res_list else "warn",
        )
        self._refresh_transport_ui()
        self._timeline.update()

    # ------------------------------------------------------------------
    # Async Raster Monitor Render, Live Audio-Reactive HUD & ~28 Hz Tick
    # ------------------------------------------------------------------
    def _get_live_reactive_snapshot(self) -> dict[str, Any] | None:
        proj = self.ctx.store.project
        if not bool(getattr(proj.audio_reactive, "enabled", False)):
            return None
        src = str(getattr(proj.audio_reactive, "source", "master") or "master").strip().lower()
        if src == "radio":
            radio_fn = getattr(self.ctx.radio, "get_reactive_snapshot", None) if hasattr(self.ctx, "radio") else None
            if callable(radio_fn):
                return radio_fn()
        return self.ctx.audio.get_reactive_snapshot()

    def _is_reactive_audio_active(self) -> bool:
        proj = self.ctx.store.project
        if not bool(getattr(proj.audio_reactive, "enabled", False)):
            return False
        if bool(getattr(self.ctx.audio, "playing", False)):
            return True
        if hasattr(self.ctx, "radio") and bool(getattr(self.ctx.radio, "playing", False)):
            return True
        sd_eng = getattr(self.ctx, "sound_design", None)
        if sd_eng is not None:
            if bool(getattr(sd_eng, "_veh_streams", None)) or bool(getattr(sd_eng, "_scene_active", False)) or (getattr(sd_eng, "_take_stream", None) is not None):
                return True
        return False

    def _get_source_peaks(self, asset_id: str) -> list[float]:
        if asset_id in self._source_peaks_cache:
            return self._source_peaks_cache[asset_id]
        try:
            peaks = self.ctx.vault.get_peaks(asset_id, bins=192)
        except Exception:
            peaks = []
        self._source_peaks_cache[asset_id] = peaks
        return peaks

    def _on_async_frame_cb(self, result: dict[str, Any]) -> None:
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        try:
            self._frameReadySignal.emit(result)
        except RuntimeError:
            pass

    def _on_async_frame_ready(self, result: Any) -> None:
        if self._disposed or getattr(self.ctx, "_closed", False) or not isinstance(result, dict):
            return
        req_id = int(result.get("request_id", 0) or 0)
        if req_id < self._latest_applied_req_id:
            return
        meta = self._req_meta.pop(req_id, None)
        # Drop stale metadata entries older than this request
        if len(self._req_meta) > 16:
            for k in list(self._req_meta.keys()):
                if k < req_id:
                    self._req_meta.pop(k, None)
        if meta is not None and meta.get("mode") != self._monitor_mode:
            return
        self._latest_applied_req_id = req_id
        frame = result.get("frame")
        self._monitor.set_frame(frame)
        if meta is not None:
            self._monitor.set_overlay(
                safe_zones=bool(meta.get("safe_zones", self._safe_zones)),
                timecode=str(meta.get("timecode", "")),
                badge=str(meta.get("badge", "")),
            )

    def _render_monitor(self, force: bool = False, interactive: bool | None = None) -> None:
        if self._disposed or getattr(self.ctx, "_closed", False):
            return
        proj = self.ctx.store.project
        playing = bool(getattr(self.ctx.audio, "playing", False))
        if interactive is None:
            interactive = (
                playing
                or (self._timeline._drag_mode == "scrub")
                or self._scrub_slider.isSliderDown()
            )

        # ---- SOURCE MONITOR ----
        if self._monitor_mode == "source":
            asset = self._active_source_asset()
            src_t = round(float(self._source_playhead_s), 3)
            src_tc = format_timecode(self._source_playhead_s, proj.fps)
            m_in = self._source_mark_in_s
            m_out = self._source_mark_out_s
            key = (
                "source",
                asset.id if asset is not None else "",
                src_t,
                m_in,
                m_out,
                self._safe_zones,
                bool(interactive),
            )
            if not force and key == self._last_render_key:
                return
            self._last_render_key = key

            if asset is None:
                self._monitor.set_frame(None)
                self._monitor.set_overlay(safe_zones=self._safe_zones, timecode=src_tc, badge="SOURCE")
                return

            mark_tag = ""
            if m_in is not None or m_out is not None:
                mi_s = f"{m_in:.1f}" if m_in is not None else "0.0"
                mo_s = f"{m_out:.1f}" if m_out is not None else f"{asset.duration:.1f}"
                mark_tag = f"  [{mi_s}-{mo_s}s]"
            badge = f"SOURCE: {asset.name[:20]}{mark_tag}"

            if asset.kind == "audio":
                peaks = self._get_source_peaks(asset.id)
                qimg = _render_audio_waveform_qimage(
                    peaks=peaks,
                    duration_s=float(asset.duration or 0.0),
                    playhead_s=self._source_playhead_s,
                    mark_in_s=m_in,
                    mark_out_s=m_out,
                    title=asset.name,
                    width=640,
                    height=360,
                )
                self._monitor.set_qimage(qimg)
                self._monitor.set_overlay(safe_zones=self._safe_zones, timecode=src_tc, badge=badge)
                return

            if asset.kind in ("video", "image"):
                out_w = 640 if interactive else max(640, min(1280, int(getattr(proj, "width", 1280) or 1280)))
                out_h = 360 if interactive else max(360, min(720, int(getattr(proj, "height", 720) or 720)))
                sample_t = min(self._source_playhead_s, max(0.0, float(asset.duration or 5.0) - 0.04))
                proxy_proj = _make_source_proxy_project(asset, out_w, out_h, proj.fps)
                async_r = getattr(self.ctx, "async_renderer", None)
                if async_r is not None:
                    self._render_req_seq += 1
                    req_id = self._render_req_seq
                    self._req_meta[req_id] = {
                        "mode": "source",
                        "safe_zones": self._safe_zones,
                        "timecode": src_tc,
                        "badge": badge,
                    }
                    async_r.request_frame(
                        request_id=req_id,
                        project_snapshot=proxy_proj,
                        vault=self.ctx.vault,
                        time_s=sample_t,
                        out_w=out_w,
                        out_h=out_h,
                        reactive_snapshot=None,
                        compute_scopes=False,
                        callback=self._on_async_frame_cb,
                        preview_scale=1.0,
                    )
                else:
                    try:
                        frame = self.ctx.decoder.get_frame(asset, sample_t, out_w, out_h)
                        self._monitor.set_frame(frame)
                        self._monitor.set_overlay(safe_zones=self._safe_zones, timecode=src_tc, badge=badge)
                    except Exception:
                        self._monitor.set_frame(None)
                        self._monitor.set_overlay(safe_zones=self._safe_zones, timecode=src_tc, badge=badge)
                return

            self._monitor.set_frame(None)
            self._monitor.set_overlay(safe_zones=self._safe_zones, timecode=src_tc, badge=badge)
            return

        # ---- PROGRAM MONITOR ----
        t = round(float(proj.playhead_s), 3)
        reactive_on = self._is_reactive_audio_active()
        is_rec = bool(getattr(self.ctx.recorder, "recording", False))
        is_ci = bool(getattr(self.ctx.recorder, "counting_in", False))
        key = (
            "program",
            t,
            self._safe_zones,
            self._project_rev,
            bool(interactive),
            is_rec,
            is_ci,
            self._count_in_beat if is_ci else 0,
            int(time.monotonic() * 20) if reactive_on else 0,
        )
        if not force and key == self._last_render_key:
            return
        self._last_render_key = key

        tc = format_timecode(proj.playhead_s, proj.fps)
        vclip = self._active_video_clip()
        badge = "PROGRAM • BYPASS" if (vclip and vclip.grade.bypass) else "PROGRAM"
        if is_ci and not is_rec:
            rem = max(1, (self._count_in_total - self._count_in_beat + 1) if self._count_in_total > 0 else 4)
            badge = f"COUNT-IN {rem}...  " + badge
        elif is_rec:
            badge = "● REC  " + badge

        has_visual = (
            any(c.kind in ("video", "image") for c in proj.clips)
            or bool(proj.titles)
            or bool(proj.audio_reactive.enabled)
        )
        if not has_visual:
            self._monitor.set_frame(None)
            self._monitor.set_overlay(safe_zones=self._safe_zones, timecode=tc, badge=badge)
            return

        snap = self._get_live_reactive_snapshot()
        if interactive:
            out_w, out_h = 640, 360
        else:
            out_w = max(320, int(getattr(proj, "width", 1280) or 1280))
            out_h = max(180, int(getattr(proj, "height", 720) or 720))

        async_r = getattr(self.ctx, "async_renderer", None)
        if async_r is not None:
            snap_proj = _make_render_project_snapshot(proj)
            self._render_req_seq += 1
            req_id = self._render_req_seq
            self._req_meta[req_id] = {
                "mode": "program",
                "safe_zones": self._safe_zones,
                "timecode": tc,
                "badge": badge,
            }
            async_r.request_frame(
                request_id=req_id,
                project_snapshot=snap_proj,
                vault=self.ctx.vault,
                time_s=float(proj.playhead_s),
                out_w=out_w,
                out_h=out_h,
                reactive_snapshot=snap,
                compute_scopes=False,
                callback=self._on_async_frame_cb,
                selected_clip_id=proj.selected_clip_id,
                preview_scale=1.0,
            )
            if playing:
                fps = max(1.0, float(getattr(proj, "fps", 30.0) or 30.0))
                async_r.prefetch(
                    snap_proj,
                    self.ctx.vault,
                    float(proj.playhead_s) + 1.0 / fps,
                    out_w,
                    out_h,
                )
            return

        # Fallback if async_renderer unavailable
        try:
            frame = self.ctx.compositor.render_frame(
                proj,
                self.ctx.vault,
                proj.playhead_s,
                out_w=out_w,
                out_h=out_h,
                reactive_snapshot=snap,
                selected_clip_id=proj.selected_clip_id,
                preview_scale=1.0,
            )
            self._monitor.set_frame(frame)
            self._monitor.set_overlay(safe_zones=self._safe_zones, timecode=tc, badge=badge)
        except Exception:
            self._monitor.set_frame(None)
            self._monitor.set_overlay(safe_zones=self._safe_zones, timecode=tc, badge=badge)

    def refresh_tick(self) -> None:
        """Called at ~28 Hz by VTXMainWindow; strict no-op when hidden and <5 ms when visible."""
        if self._disposed or getattr(self.ctx, "_closed", False) or not self.isVisible():
            return
        proj = self.ctx.store.project
        playing = bool(getattr(self.ctx.audio, "playing", False))
        recording = bool(getattr(self.ctx.recorder, "recording", False))
        counting_in = bool(getattr(self.ctx.recorder, "counting_in", False))

        if playing:
            proj.playhead_s = float(getattr(self.ctx.audio, "playhead_s", proj.playhead_s))
            if self._monitor_mode == "program":
                self._tc_lbl.setText(format_timecode(proj.playhead_s, proj.fps))
                dur = max(10.0, proj.duration_s())
                if not self._scrub_slider.isSliderDown():
                    self._scrub_slider.setValue(int(round(min(1.0, proj.playhead_s / dur) * 1000.0)))
            self._timeline.update()
            self._render_monitor(force=False, interactive=True)
        elif self._monitor_mode == "program" and self._is_reactive_audio_active():
            # Keep Audio-Reactive HUD animating live even when Timeline is paused (e.g. Radio / SoundDesign playing)!
            self._render_monitor(force=False, interactive=True)

        # Keep recording / count-in UI synced even if PANIC / Esc aborted externally
        if not counting_in and not recording and not self._stopping_rec:
            if self._countin_badge.isVisible() or self._btn_rec.isChecked():
                self._refresh_transport_ui()

        if recording:
            mon = self.ctx.recorder.get_live_monitor()
            self._input_meter.set_level(mon.get("rms_db", -120.0), mon.get("peak_db", -120.0))
            pitch = mon.get("pitch") or {}
            note = pitch.get("note")
            hz = pitch.get("hz")
            cents = pitch.get("cents")
            if note and hz:
                self._pitch_lbl.setText(f"Pitch: {note}   ({hz:.1f} Hz  |  {cents:+.0f} cents)")
            else:
                self._pitch_lbl.setText("Pitch: --   (Listening...)")
            self._timeline.update()
        else:
            self._input_meter.set_level(-120.0, -120.0)
