"""End-to-end headless PySide6 GUI integration test for VTX Producer Studio."""

from __future__ import annotations

import math
import os
import sys
from pathlib import Path

# Enforce pure software raster offscreen rendering BEFORE importing PySide6
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_OPENGL", "software")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

import numpy as np
import soundfile as sf
from PySide6.QtWidgets import QApplication

from vtx_studio.audio.dsp import SAMPLE_RATE
from vtx_studio.core.models import VideoGrade
from vtx_studio.main import create_studio_context
from vtx_studio.ui.main_window import TAB_DEFS, VTXMainWindow
from vtx_studio.ui.theme import build_stylesheet
from vtx_studio.video.decoder import generate_test_card_video


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([sys.argv[0], "-platform", "offscreen"])
        app.setStyleSheet(build_stylesheet())
    assert isinstance(app, QApplication)
    return app


def _write_wav(path: Path, freq_hz: float, duration_s: float = 1.0) -> Path:
    t = np.arange(int(round(duration_s * SAMPLE_RATE)), dtype=np.float32) / float(SAMPLE_RATE)
    s = (0.35 * np.sin(2.0 * math.pi * freq_hz * t)).astype(np.float32)
    sf.write(str(path), np.column_stack((s, s)), SAMPLE_RATE, subtype="PCM_16")
    return path


def test_gui_full_lifecycle_tabs_persistence_and_independent_radio(tmp_path: Path) -> None:
    app = _ensure_qapp()
    data_dir = tmp_path / "gui_studio_data"
    src_dir = tmp_path / "gui_sources"
    src_dir.mkdir()

    mp4_path = generate_test_card_video(src_dir / "smpte_main.mp4", duration_s=1.5, width=320, height=180, fps=24)
    a1_wav = _write_wav(src_dir / "dialogue_a1.wav", 392.0, duration_s=1.5)
    radio_wav = _write_wav(src_dir / "radio_track.wav", 523.25, duration_s=1.5)

    # --- Session 1: Boot real StudioContext + VTXMainWindow ---
    ctx1 = create_studio_context(data_dir=data_dir, start_audio=False)
    win1 = VTXMainWindow(ctx1)
    try:
        win1.resize(1280, 800)
        win1.show()
        app.processEvents()

        # Verify all 5 workspaces are permanently mounted in QStackedWidget
        assert win1._stack.count() == 5
        mounted_instances = {tid: win1._workspaces[tid] for tid, _ in TAB_DEFS}
        assert len(mounted_instances) == 5

        # Populate real media into Vault, Timeline & Radio Playlist
        a_vid = ctx1.store.import_media_file(mp4_path, source="testcard", tags=["video"])
        a_a1 = ctx1.store.import_media_file(a1_wav, source="upload", tags=["dialogue"])
        a_rad = ctx1.store.import_media_file(radio_wav, source="upload", tags=["radio"], add_to_radio=True)

        # Delete source files to ensure GUI & vault operate strictly from vaulted copies
        mp4_path.unlink()
        a1_wav.unlink()
        radio_wav.unlink()

        c_vid = ctx1.store.add_clip(
            "v1",
            a_vid.id,
            start_s=0.0,
            duration_s=1.5,
            grade=VideoGrade(look="amber", exposure=0.25, contrast=0.15),
        )
        c_a1 = ctx1.store.add_clip("a1", a_a1.id, start_s=0.0, duration_s=1.5)
        ctx1.store.add_title("VTX STUDIO LIVE", subtitle="Native PySide6 Raster", start_s=0.0, duration_s=1.5)
        ctx1.store.update_audio_reactive(enabled=True, style="spectrum_bars", sensitivity=1.2, opacity=0.8)

        # Verify audio_muted toggle works cleanly on BOTH video and audio clips
        ctx1.store.update_clip(c_vid.id, audio_muted=True)
        ctx1.store.update_clip(c_a1.id, audio_muted=True)
        assert ctx1.store.get_clip(c_vid.id).audio_muted is True
        assert ctx1.store.get_clip(c_a1.id).audio_muted is True
        ctx1.store.update_clip(c_a1.id, audio_muted=False)
        assert ctx1.store.get_clip(c_a1.id).audio_muted is False

        # Independent Radio transport vs Timeline transport
        assert ctx1.audio.playing is False
        ctx1.radio.play()
        assert ctx1.radio.playing is True
        assert ctx1.audio.playing is False
        ctx1.radio.pause()
        assert ctx1.radio.playing is False

        ctx1.audio.play(from_s=0.0)
        assert ctx1.audio.playing is True
        assert ctx1.radio.playing is False
        ctx1.audio.pause()
        assert ctx1.audio.playing is False

        # Switch through ALL 5 tabs twice, invoking refresh_tick() on each
        tab_ids = [tid for tid, _ in TAB_DEFS]
        for _cycle in range(2):
            for tid in tab_ids:
                win1.switch_tab(tid)
                app.processEvents()
                ws = win1._workspaces[tid]
                if hasattr(ws, "refresh_tick"):
                    ws.refresh_tick()
                win1._on_refresh_tick()
                app.processEvents()

                # Never unmounted or recreated
                assert win1._stack.count() == 5
                assert win1._workspaces[tid] is mounted_instances[tid]
                assert win1.current_tab_id() == tid
                # Zero uploaded tracks forgotten
                assert len(ctx1.vault.list_assets()) == 3
                assert a_rad.id in ctx1.store.project.radio.playlist_asset_ids

        # Leave active tab on 'video' before closing
        win1.switch_tab("video")
        app.processEvents()

        expected_project_id = ctx1.store.project.id
        expected_asset_ids = {a_vid.id, a_a1.id, a_rad.id}
        expected_track_ids = [t.id for t in ctx1.store.project.tracks]
    finally:
        win1.close()
        app.processEvents()
        ctx1.shutdown()

    # --- Session 2: Reopen fresh StudioContext + VTXMainWindow on the exact same data_dir ---
    ctx2 = create_studio_context(data_dir=data_dir, start_audio=False)
    win2 = VTXMainWindow(ctx2)
    try:
        win2.show()
        app.processEvents()

        assert ctx2.store.project.id == expected_project_id
        assert {a.id for a in ctx2.vault.list_assets()} == expected_asset_ids
        assert [t.id for t in ctx2.store.project.tracks] == expected_track_ids
        assert len(ctx2.store.project.clips) == 2

        restored_vid = ctx2.store.get_clip(c_vid.id)
        restored_a1 = ctx2.store.get_clip(c_a1.id)
        assert restored_vid is not None and restored_vid.grade.look == "amber"
        assert restored_vid.audio_muted is True
        assert restored_a1 is not None and restored_a1.audio_muted is False

        assert ctx2.store.project.radio.playlist_asset_ids == [a_rad.id]
        assert len(ctx2.store.project.titles) == 1
        assert ctx2.store.project.audio_reactive.enabled is True
        assert win2.current_tab_id() == "video"
        assert ctx2.store.project.active_tab == "video"
        assert win2._stack.count() == 5
    finally:
        win2.close()
        app.processEvents()
        ctx2.shutdown()
