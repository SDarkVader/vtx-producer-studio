"""End-to-End 'What Happens Next?' Cascading Workflow & Performance Regression Suite.

Tests real multi-workspace interactions, async video/audio pipelines, DSP parity,
undo/redo coalescing, recording, export, persistence, and zero-GUI-freeze budgets
under pure native software raster PySide6 (offscreen).
"""

from __future__ import annotations

import io
import json
import math
import os
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Callable

# Enforce pure software raster offscreen rendering BEFORE importing PySide6
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_OPENGL", "software")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

import numpy as np
import pytest
import soundfile as sf
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

from vtx_studio.audio.dsp import SAMPLE_RATE
from vtx_studio.audio.metering import BroadcastMeter
from vtx_studio.audio.recorder import RADIO_TAP_ID, SYNTHETIC_VIDEO_ID
from vtx_studio.core.ffmpeg_utils import decode_audio_pcm, find_ffprobe
from vtx_studio.core.models import VideoGrade, VideoTransform
from vtx_studio.main import create_studio_context
from vtx_studio.ui.main_window import VTXMainWindow
from vtx_studio.ui.theme import COLORS, build_stylesheet, toast_color_for_level
from vtx_studio.video.decoder import generate_test_card_video
from vtx_studio.video.exporter import UnifiedExporter


# ---------------------------------------------------------------------------
# Shared Helpers
# ---------------------------------------------------------------------------
def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([sys.argv[0], "-platform", "offscreen"])
        app.setStyleSheet(build_stylesheet())
    assert isinstance(app, QApplication)
    return app


def _pump(app: QApplication, rounds: int = 3, sleep_s: float = 0.0) -> None:
    for _ in range(rounds):
        app.processEvents()
        if sleep_s > 0.0:
            time.sleep(sleep_s)


def _wait_until(
    app: QApplication,
    predicate: Callable[[], bool],
    timeout_s: float = 5.0,
    step_s: float = 0.015,
) -> bool:
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(step_s)
    app.processEvents()
    return bool(predicate())


def _make_stereo_sine(
    freq_hz: float,
    duration_s: float,
    amp: float = 0.4,
    sr: int = SAMPLE_RATE,
) -> np.ndarray:
    n = max(1, int(round(duration_s * sr)))
    t = np.arange(n, dtype=np.float32) / float(sr)
    s = (amp * np.sin(2.0 * math.pi * freq_hz * t)).astype(np.float32)
    return np.column_stack((s, s)).astype(np.float32)


def _write_wav(path: Path, pcm: np.ndarray, sr: int = SAMPLE_RATE) -> Path:
    sf.write(str(path), pcm, sr, subtype="PCM_16")
    return path


def _dominant_freq_hz(pcm: np.ndarray, sr: int = SAMPLE_RATE) -> float:
    mono = pcm.mean(axis=1) if pcm.ndim == 2 else pcm
    if mono.shape[0] < 256:
        return 0.0
    win = np.hanning(mono.shape[0]).astype(np.float64)
    spec = np.abs(np.fft.rfft(mono.astype(np.float64) * win))
    freqs = np.fft.rfftfreq(mono.shape[0], d=1.0 / float(sr))
    # Ignore DC bin
    spec[0] = 0.0
    idx = int(np.argmax(spec))
    return float(freqs[idx])


def _rms(pcm: np.ndarray) -> float:
    if pcm.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(pcm.astype(np.float64)))))


def _measure_lufs_i(pcm: np.ndarray, sr: int = SAMPLE_RATE) -> float:
    m = BroadcastMeter(sr=sr)
    for pos in range(0, pcm.shape[0], 1024):
        m.process(pcm[pos : pos + 1024])
    return float(m.get_reactive_snapshot()["lufs_i"])


def _probe_streams(media_path: Path) -> dict[str, Any]:
    ffprobe = find_ffprobe()
    assert ffprobe, "ffprobe executable must be available for export verification"
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    return json.loads(proc.stdout)


def _send_timeline_mouse(
    widget: Any,
    ev_type: QEvent.Type,
    x: float,
    y: float,
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    buttons: Qt.MouseButton | None = None,
) -> None:
    if buttons is None:
        buttons = button if ev_type != QEvent.Type.MouseButtonRelease else Qt.MouseButton.NoButton
    pt = QPointF(float(x), float(y))
    ev = QMouseEvent(ev_type, pt, pt, button, buttons, Qt.KeyboardModifier.NoModifier)
    if ev_type == QEvent.Type.MouseButtonPress:
        widget.mousePressEvent(ev)
    elif ev_type == QEvent.Type.MouseMove:
        widget.mouseMoveEvent(ev)
    elif ev_type == QEvent.Type.MouseButtonRelease:
        widget.mouseReleaseEvent(ev)


# ---------------------------------------------------------------------------
# Chain 1: Zero GUI Freeze & Real-Time Performance Budgets
# ---------------------------------------------------------------------------
def test_chain_zero_gui_freeze_and_realtime_budgets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _ensure_qapp()
    data_dir = tmp_path / "chain1_data"
    src_dir = tmp_path / "chain1_src"
    src_dir.mkdir()

    # 720p SMPTE video (2.0s @ 24 fps) + radio audio track
    mp4_720 = generate_test_card_video(src_dir / "smpte_720p.mp4", duration_s=2.0, width=1280, height=720, fps=24)
    rad_wav = _write_wav(src_dir / "radio_720.wav", _make_stereo_sine(330.0, duration_s=2.0, amp=0.35))

    ctx = create_studio_context(data_dir=data_dir, start_audio=False)
    win = VTXMainWindow(ctx)
    try:
        win.resize(1280, 800)
        win.show()
        _pump(app, 4)

        a_vid = ctx.store.import_media_file(mp4_720, source="testcard", tags=["video"])
        a_rad = ctx.store.import_media_file(rad_wav, source="upload", tags=["radio"], add_to_radio=True)
        assert a_rad.id in ctx.store.project.radio.playlist_asset_ids

        # Heavy 720p stack: V1 + V2 (screen blend) + full Teal Color Grade + Rotation + Title + HUD + 3 Scopes
        full_teal_grade = VideoGrade(
            look="teal",
            exposure=0.35,
            contrast=0.28,
            saturation=0.22,
            temperature=-0.25,
            tint=0.12,
            highlights=0.18,
            shadows=-0.15,
            vignette=0.35,
            sharpness=0.45,
            grain=0.25,
            bypass=False,
        )
        ctx.store.add_clip(
            "v1",
            a_vid.id,
            start_s=0.0,
            duration_s=2.0,
            grade=full_teal_grade,
            transform=VideoTransform(rotation=12.0, scale=1.08),
        )
        ctx.store.add_clip(
            "v2",
            a_vid.id,
            start_s=0.0,
            duration_s=2.0,
            grade=full_teal_grade,
            transform=VideoTransform(rotation=-8.0, scale=0.95, opacity=0.75, blend_mode="screen"),
        )
        ctx.store.add_title("BUDGET BENCHMARK", subtitle="720p + Teal + Rotation + HUD", start_s=0.0, duration_s=2.0)
        ctx.store.update_audio_reactive(enabled=True, style="spectrum_bars", sensitivity=1.3, opacity=0.85)
        ctx.store.select_track("v1")
        _pump(app, 4)

        # 1a. Drag Mix fader 10 ticks while Edit is hidden (v1 selected): <15 ms/tick & ZERO hidden FFmpeg dshow spawns
        win.switch_tab("mix")
        _pump(app, 4)
        edit_ws = win._workspaces["edit"]
        mix_ws = win._workspaces["mix"]
        assert not edit_ws.isVisible()

        dshow_spawns: list[Any] = []
        orig_run = subprocess.run
        orig_popen = subprocess.Popen

        def _spy_run(*args: Any, **kwargs: Any) -> Any:
            cmd = args[0] if args else kwargs.get("args", [])
            if "dshow" in str(cmd).lower():
                dshow_spawns.append(cmd)
            return orig_run(*args, **kwargs)

        def _spy_popen(*args: Any, **kwargs: Any) -> Any:
            cmd = args[0] if args else kwargs.get("args", [])
            if "dshow" in str(cmd).lower():
                dshow_spawns.append(cmd)
            return orig_popen(*args, **kwargs)

        monkeypatch.setattr(subprocess, "run", _spy_run)
        monkeypatch.setattr(subprocess, "Popen", _spy_popen)

        card_a1 = mix_ws._strip_cards["a1"]
        fader_times_ms: list[float] = []
        for i in range(10):
            t0 = time.perf_counter()
            card_a1.fader.setValue(-10.0 + i * 1.2)
            app.processEvents()
            fader_times_ms.append((time.perf_counter() - t0) * 1000.0)

        avg_fader_ms = sum(fader_times_ms) / len(fader_times_ms)
        assert len(dshow_spawns) == 0, f"Hidden FFmpeg dshow spawns detected: {dshow_spawns}"
        assert avg_fader_ms < 15.0, f"Mix fader drag too slow while Edit hidden: {avg_fader_ms:.2f} ms/tick"

        # 1b. 20 refresh_tick() calls on Edit (<15 ms/tick)
        win.switch_tab("edit")
        _pump(app, 4)
        ctx.audio.play(from_s=0.0)
        edit_tick_ms: list[float] = []
        for i in range(20):
            ctx.store.project.playhead_s = (i * 0.05) % 1.8
            t0 = time.perf_counter()
            edit_ws.refresh_tick()
            app.processEvents()
            edit_tick_ms.append((time.perf_counter() - t0) * 1000.0)
        ctx.audio.pause()
        avg_edit_ms = sum(edit_tick_ms) / len(edit_tick_ms)
        assert avg_edit_ms < 15.0, f"Edit refresh_tick avg exceeded 15 ms: {avg_edit_ms:.2f} ms"

        # Wait briefly for async renderer to deliver at least one frame to Edit monitor
        assert _wait_until(app, lambda: not edit_ws._monitor._image.isNull(), timeout_s=4.0)

        # 1c. 20 refresh_tick() calls on Video Design with ALL 3 Broadcast Scopes (<15 ms/tick)
        win.switch_tab("video")
        video_ws = win._workspaces["video"]
        video_ws._set_scope_mode("all")
        _pump(app, 4)

        ctx.audio.play(from_s=0.0)
        video_tick_ms: list[float] = []
        for i in range(20):
            ctx.store.project.playhead_s = (i * 0.05) % 1.8
            t0 = time.perf_counter()
            video_ws.refresh_tick()
            app.processEvents()
            video_tick_ms.append((time.perf_counter() - t0) * 1000.0)
        ctx.audio.pause()
        avg_video_ms = sum(video_tick_ms) / len(video_tick_ms)
        assert avg_video_ms < 15.0, f"Video Design refresh_tick avg exceeded 15 ms: {avg_video_ms:.2f} ms"

        # Verify async renderer actually delivered a frame AND all 3 broadcast scopes
        assert _wait_until(
            app,
            lambda: (
                not video_ws.monitor._image.isNull()
                and not video_ws.scope_parade._image.isNull()
                and not video_ws.scope_luma._image.isNull()
                and not video_ws.scope_hist._image.isNull()
            ),
            timeout_s=5.0,
        ), "Video Design async renderer did not deliver frame + 3 broadcast scopes"

        # 1d. Rapid timeline scrubbing (<15 ms/move)
        win.switch_tab("edit")
        _pump(app, 3)
        scrub_ms: list[float] = []
        for i in range(20):
            pos_val = int((i * 47) % 950)
            t0 = time.perf_counter()
            edit_ws._on_scrub_moved(pos_val)
            app.processEvents()
            scrub_ms.append((time.perf_counter() - t0) * 1000.0)
        avg_scrub_ms = sum(scrub_ms) / len(scrub_ms)
        assert avg_scrub_ms < 15.0, f"Rapid timeline scrub avg exceeded 15 ms: {avg_scrub_ms:.2f} ms"

        # 1e. Idle UnifiedAudioEngine realtime block (<3 ms)
        ctx.audio.panic()
        # Warm-up a few blocks so buffers/caches settle
        for _ in range(5):
            ctx.audio._render_realtime_block(512)
        idle_ms: list[float] = []
        for _ in range(40):
            t0 = time.perf_counter()
            ctx.audio._render_realtime_block(512)
            idle_ms.append((time.perf_counter() - t0) * 1000.0)
        avg_idle_ms = sum(idle_ms) / len(idle_ms)
        assert avg_idle_ms < 3.0, f"Idle realtime audio block avg exceeded 3 ms: {avg_idle_ms:.3f} ms"

        # 1f. RadioEngine speed=0.5, keepPitch=True callback stays <10 ms
        ctx.radio.play()
        ctx.radio.set_param("speed", 0.5)
        ctx.radio.set_param("keepPitch", True)
        rad_ms: list[float] = []
        for _ in range(20):
            t0 = time.perf_counter()
            blk = ctx.radio._render_block(1024, SAMPLE_RATE)
            rad_ms.append((time.perf_counter() - t0) * 1000.0)
            assert blk.shape == (1024, 2)
        ctx.radio.pause()
        avg_rad_ms = sum(rad_ms) / len(rad_ms)
        max_rad_ms = max(rad_ms)
        assert avg_rad_ms < 10.0, f"Radio speed=0.5 keepPitch=True avg exceeded 10 ms: {avg_rad_ms:.2f} ms"
        assert max_rad_ms < 25.0, f"Radio callback spiked excessively: {max_rad_ms:.2f} ms"
    finally:
        win.close()
        _pump(app, 3)
        ctx.shutdown()


# ---------------------------------------------------------------------------
# Chain 2: Track <-> Strip Parity, Drawer Persistence, Solo Safety & Delete
# ---------------------------------------------------------------------------
def test_chain_track_strip_parity_solo_safety_and_delete(tmp_path: Path) -> None:
    app = _ensure_qapp()
    data_dir = tmp_path / "chain2_data"
    ctx = create_studio_context(data_dir=data_dir, start_audio=False)
    win = VTXMainWindow(ctx)
    try:
        win.resize(1280, 800)
        win.show()
        _pump(app, 4)

        edit_ws = win._workspaces["edit"]
        mix_ws = win._workspaces["mix"]
        proj = ctx.store.project

        # 2a. Verify V1/V2 & A1/A2/A3 all have canonical synced StripStates and Mix cards
        win.switch_tab("mix")
        _pump(app, 4)
        for tid in ("v1", "v2", "a1", "a2", "a3"):
            trk = ctx.store.get_track(tid)
            assert trk is not None, f"Missing default track {tid}"
            assert tid in proj.strips, f"Track {tid} missing canonical StripState in proj.strips"
            assert tid in mix_ws._strip_cards, f"Track {tid} missing ChannelStripCard in Mix workspace"
            card = mix_ws._strip_cards[tid]
            expected_tag = "VIDEO AUDIO" if trk.kind == "video" else "AUDIO TRACK"
            assert card.lbl_tag.text() == expected_tag

        # 2b. Mutate Volume/Pan/Mute/Solo/Name in Edit -> verify Mix & AudioEngine match
        win.switch_tab("edit")
        _pump(app, 3)
        ctx.store.select_track("a1")
        ctx.store.select_clip("")
        edit_ws._set_inspector_tab(1)
        _pump(app, 3)

        edit_ws._trk_name_edit.setText("Lead Dialogue")
        edit_ws._trk_name_edit.editingFinished.emit()
        edit_ws._trk_vol_spin.setValue(-4.5)
        edit_ws._trk_pan_spin.setValue(0.35)
        ctx.store.update_track("a1", muted=True, solo=True)
        _pump(app, 3)

        win.switch_tab("mix")
        _pump(app, 4)
        st_a1 = ctx.store.project.strips["a1"]
        eng_a1 = ctx.audio.get_strip("a1")
        card_a1 = mix_ws._strip_cards["a1"]
        assert st_a1.name == "Lead Dialogue"
        assert math.isclose(st_a1.fader_db, -4.5, abs_tol=1e-2)
        assert math.isclose(st_a1.pan, 0.35, abs_tol=1e-2)
        assert st_a1.mute is True and st_a1.solo is True
        assert card_a1.lbl_title.text() == "Lead Dialogue"
        assert math.isclose(card_a1.fader.value(), -4.5, abs_tol=1e-1)
        assert math.isclose(card_a1.dial_pan.value(), 0.35, abs_tol=1e-2)
        assert card_a1.btn_mute.isChecked() is True
        assert card_a1.btn_solo.isChecked() is True
        assert eng_a1.mute is True and eng_a1.solo is True
        assert math.isclose(eng_a1.fader_db, -4.5, abs_tol=1e-2)

        # 2c. Mutate in Mix -> verify Edit & Track match
        card_a1.fader.setValue(-1.5)
        card_a1.dial_pan.setValue(-0.4)
        card_a1.btn_mute.setChecked(False)
        card_a1.btn_solo.setChecked(False)
        _pump(app, 3)

        win.switch_tab("edit")
        _pump(app, 4)
        trk_a1 = ctx.store.get_track("a1")
        assert trk_a1 is not None
        assert math.isclose(trk_a1.volume_db, -1.5, abs_tol=1e-1)
        assert math.isclose(trk_a1.pan, -0.4, abs_tol=1e-2)
        assert trk_a1.muted is False and trk_a1.solo is False
        assert math.isclose(edit_ws._trk_vol_spin.value(), -1.5, abs_tol=1e-1)
        assert math.isclose(edit_ws._trk_pan_spin.value(), -0.4, abs_tol=1e-2)

        # 2d. Open a1 "Tone && Dynamics" drawer in Mix, add a track, rename it, delete it -> drawer stays open!
        win.switch_tab("mix")
        _pump(app, 4)
        card_a1 = mix_ws._strip_cards["a1"]
        card_a1.btn_tone_toggle.setChecked(True)
        _pump(app, 2)
        assert card_a1.btn_tone_toggle.isChecked() is True
        assert card_a1.tone_panel.isVisible() is True

        temp_trk = ctx.store.add_track(name="Temp Bus", kind="audio")
        _pump(app, 3)
        assert temp_trk.id in mix_ws._strip_cards
        ctx.store.update_track(temp_trk.id, name="Temp Renamed")
        _pump(app, 3)
        assert mix_ws._strip_cards[temp_trk.id].lbl_title.text() == "Temp Renamed"
        ctx.store.remove_track(temp_trk.id)
        _pump(app, 3)
        assert temp_trk.id not in mix_ws._strip_cards
        assert mix_ws._strip_cards["a1"] is card_a1
        assert card_a1.btn_tone_toggle.isChecked() is True
        assert card_a1.tone_panel.isVisible() is True

        # 2e. Solo a track, then DELETE that soloed track -> NO orphaned solo strip & a1 still outputs non-silent audio!
        tone_asset = ctx.store.import_audio_array(
            _make_stereo_sine(440.0, duration_s=1.0, amp=0.45),
            SAMPLE_RATE,
            name="A1Tone",
            source="upload",
        )
        ctx.store.add_clip("a1", tone_asset.id, start_s=0.0, duration_s=1.0)
        solo_trk = ctx.store.add_track(name="SoloVictim", kind="audio")
        ctx.store.update_track(solo_trk.id, solo=True)
        _pump(app, 3)
        assert ctx.store.project.strips[solo_trk.id].solo is True

        # Delete the soloed track
        ctx.store.remove_track(solo_trk.id)
        _pump(app, 3)
        assert solo_trk.id not in ctx.store.project.strips
        assert not any(s.solo for s in ctx.store.project.strips.values())
        assert not any(t.solo for t in ctx.store.project.tracks)

        rendered_after_del = ctx.audio.render_offline(duration_s=0.6, tail_s=0.0, include_radio=False)
        assert _rms(rendered_after_del) > 0.08, "a1 audio was silenced by orphaned solo strip after track delete!"

        # 2f. Solo visual-only Video track (v2 with NO audio clips) -> audio tracks are NOT silenced!
        ctx.store.update_track("v2", solo=True)
        _pump(app, 3)
        assert ctx.store.get_track("v2").solo is True

        rendered_v2_solo = ctx.audio.render_offline(duration_s=0.6, tail_s=0.0, include_radio=False)
        assert _rms(rendered_v2_solo) > 0.08, "Soloing visual-only V2 silenced audio track A1 in offline render!"

        # Also check live realtime block with V2 soloed
        ctx.audio.play(from_s=0.0)
        live_blocks = [ctx.audio._render_realtime_block(1024) for _ in range(10)]
        ctx.audio.pause()
        live_pcm = np.vstack(live_blocks)
        assert _rms(live_pcm) > 0.05, "Soloing visual-only V2 silenced audio track A1 in live playback!"
    finally:
        win.close()
        _pump(app, 3)
        ctx.shutdown()


# ---------------------------------------------------------------------------
# Chain 3: A/V Sync Math (Reverse, Pitch, Split, Trim Clamps & Live Edit)
# ---------------------------------------------------------------------------
def test_chain_av_sync_reverse_pitch_split_trim_and_live_edit(tmp_path: Path) -> None:
    app = _ensure_qapp()
    data_dir = tmp_path / "chain3_data"
    ctx = create_studio_context(data_dir=data_dir, start_audio=False)
    win = VTXMainWindow(ctx)
    try:
        win.resize(1280, 800)
        win.show()
        _pump(app, 4)

        # Dual-frequency test clip: 0..2s = 220 Hz, 2..4s = 880 Hz
        seg_lo = _make_stereo_sine(220.0, duration_s=2.0, amp=0.45)
        seg_hi = _make_stereo_sine(880.0, duration_s=2.0, amp=0.45)
        dual_pcm = np.vstack([seg_lo, seg_hi]).astype(np.float32)
        dual_asset = ctx.store.import_audio_array(dual_pcm, SAMPLE_RATE, name="Dual220_880", source="upload")
        assert math.isclose(dual_asset.duration, 4.0, abs_tol=0.02)

        # 3a. reverse=True with offset_s=0.5, duration_s=1.5 plays the 220 Hz zone [0.5..2.0], NOT 880 Hz tail!
        c_rev = ctx.store.add_clip(
            "a1",
            dual_asset.id,
            start_s=0.0,
            duration_s=1.5,
            offset_s=0.5,
            reverse=True,
        )
        out_rev = ctx.audio.render_offline(duration_s=1.5, tail_s=0.0, include_radio=False)
        mid_rev = out_rev[int(0.25 * SAMPLE_RATE) : int(1.25 * SAMPLE_RATE)]
        freq_rev = _dominant_freq_hz(mid_rev)
        assert abs(freq_rev - 220.0) < 15.0, f"Reversed clip played wrong zone: {freq_rev:.1f} Hz (expected ~220 Hz)"

        # 3b. pitch_st=+12 preserves exact clip duration (no 2x A/V drift!) while shifting pitch up an octave!
        ctx.store.update_clip(c_rev.id, reverse=False, offset_s=0.0, duration_s=2.0, pitch_st=12.0)
        proc_pcm = ctx.audio.get_processed_clip_pcm(ctx.store.get_clip(c_rev.id))
        expected_frames = int(round(2.0 * SAMPLE_RATE))
        assert abs(proc_pcm.shape[0] - expected_frames) <= 128, (
            f"pitch_st=+12 drifted duration: got {proc_pcm.shape[0]} vs expected {expected_frames}"
        )
        # Analyze second half (t=1.2..1.8s) to ensure it hasn't ended prematurely at 1.0s!
        late_slice = proc_pcm[int(1.2 * SAMPLE_RATE) : int(1.8 * SAMPLE_RATE)]
        assert _rms(late_slice) > 0.08, "pitch_st=+12 clip ended prematurely (2x A/V drift)!"
        freq_pitch = _dominant_freq_hz(late_slice)
        assert abs(freq_pitch - 440.0) < 25.0, f"pitch_st=+12 expected ~440 Hz, got {freq_pitch:.1f} Hz"

        # 3c. split_clip on a reversed clip yields mathematically seamless left/right offset_s bounds!
        ctx.store.update_clip(
            c_rev.id,
            start_s=1.0,
            duration_s=2.0,
            offset_s=0.4,
            speed=1.25,
            reverse=True,
            pitch_st=0.0,
        )
        res = ctx.store.split_clip(c_rev.id, split_time_s=1.8)
        assert res is not None
        left_c, right_c = res
        assert math.isclose(left_c.duration_s, 0.8, abs_tol=1e-4)
        assert math.isclose(right_c.duration_s, 1.2, abs_tol=1e-4)
        # Seamless reversed invariant: left plays [orig_offset + right_dur*speed .. orig_offset + orig_dur*speed] reversed,
        # right plays [orig_offset .. orig_offset + right_dur*speed] reversed.
        assert math.isclose(right_c.offset_s, 0.4, abs_tol=1e-4)
        assert math.isclose(left_c.offset_s, 0.4 + 1.2 * 1.25, abs_tol=1e-4)

        # Clean up split clips before testing trim clamps & live edits
        ctx.store.delete_clip(left_c.id)
        ctx.store.delete_clip(right_c.id)

        # 3d. TimelineWidget left-trim clamp when offset_s == 0.0 & right-trim clamp against asset.duration
        win.switch_tab("edit")
        edit_ws = win._workspaces["edit"]
        tl = edit_ws._timeline
        tl.resize(900, 320)
        tl.px_per_sec = 80.0
        tl.scroll_x_s = 0.0
        tl.scroll_y_px = 0
        ctx.store.project.snap_enabled = False

        c_trim = ctx.store.add_clip("a1", dual_asset.id, start_s=2.0, duration_s=3.5, offset_s=0.0, speed=1.0)
        _pump(app, 3)
        tl.repaint()
        _pump(app, 2)

        row_a1 = next(r for r in tl._track_rows if r[0].id == "a1")
        clip_rect = tl._clip_rect(ctx.store.get_clip(c_trim.id), row_a1[1], row_a1[2])
        cy = float(clip_rect.center().y())

        # Attempt to drag left edge 1.5s EARLIER while offset_s == 0.0 -> must clamp so start_s stays 2.0!
        left_x = float(clip_rect.left()) + 2.0
        _send_timeline_mouse(tl, QEvent.Type.MouseButtonPress, left_x, cy)
        assert tl._drag_mode == "trim_l"
        _send_timeline_mouse(tl, QEvent.Type.MouseMove, left_x - 120.0, cy)
        _send_timeline_mouse(tl, QEvent.Type.MouseButtonRelease, left_x - 120.0, cy)
        _pump(app, 2)

        after_l = ctx.store.get_clip(c_trim.id)
        assert math.isclose(after_l.start_s, 2.0, abs_tol=1e-3), f"Left trim shifted start_s past offset 0: {after_l.start_s}"
        assert math.isclose(after_l.offset_s, 0.0, abs_tol=1e-3)
        assert math.isclose(after_l.duration_s, 3.5, abs_tol=1e-3)

        # Attempt to drag right edge +3.0s past asset.duration (4.0s) -> must clamp to <= 4.0s!
        clip_rect2 = tl._clip_rect(after_l, row_a1[1], row_a1[2])
        right_x = float(clip_rect2.right()) - 2.0
        _send_timeline_mouse(tl, QEvent.Type.MouseButtonPress, right_x, cy)
        assert tl._drag_mode == "trim_r"
        _send_timeline_mouse(tl, QEvent.Type.MouseMove, right_x + 240.0, cy)
        _send_timeline_mouse(tl, QEvent.Type.MouseButtonRelease, right_x + 240.0, cy)
        _pump(app, 2)

        after_r = ctx.store.get_clip(c_trim.id)
        assert after_r.duration_s <= dual_asset.duration + 1e-3, (
            f"Right trim stretched past asset.duration ({dual_asset.duration}s): {after_r.duration_s}s"
        )
        assert math.isclose(after_r.duration_s, 4.0, abs_tol=0.05)

        # 3e. Editing reverse / speed / foley_fx WHILE timeline is playing triggers background clip prep & audibly updates!
        ctx.store.update_clip(c_trim.id, start_s=0.0, offset_s=0.0, duration_s=4.0, reverse=False, speed=1.0, foley_fx="none")
        ctx.audio.play(from_s=0.3)
        ctx.audio.wait_clip_prep(timeout=3.0)
        # Normal playback at t=0.3s -> 220 Hz zone
        blk_norm = np.vstack([ctx.audio._render_realtime_block(1024) for _ in range(12)])
        f_norm = _dominant_freq_hz(blk_norm)
        assert abs(f_norm - 220.0) < 20.0, f"Expected ~220 Hz before live reverse, got {f_norm:.1f} Hz"

        # Toggle reverse=True WHILE playing -> background prep updates buffer -> t~0.5s is now 880 Hz!
        ctx.store.update_clip(c_trim.id, reverse=True)
        ctx.audio.wait_clip_prep(timeout=3.0)
        blk_live_rev = np.vstack([ctx.audio._render_realtime_block(1024) for _ in range(12)])
        f_live_rev = _dominant_freq_hz(blk_live_rev)
        assert abs(f_live_rev - 880.0) < 25.0, f"Live reverse edit did not update playback: got {f_live_rev:.1f} Hz"

        # Change speed=2.0 & foley_fx='radio_band' WHILE playing -> wait_clip_prep completes & audio changes
        ctx.store.update_clip(c_trim.id, reverse=False, speed=2.0, duration_s=2.0, foley_fx="radio_band")
        ctx.audio.seek(0.2)
        ctx.audio.wait_clip_prep(timeout=3.0)
        blk_live_spd = np.vstack([ctx.audio._render_realtime_block(1024) for _ in range(12)])
        f_live_spd = _dominant_freq_hz(blk_live_spd)
        assert abs(f_live_spd - 440.0) < 30.0, f"Live speed=2.0 edit expected ~440 Hz, got {f_live_spd:.1f} Hz"
        ctx.audio.pause()
    finally:
        win.close()
        _pump(app, 3)
        ctx.shutdown()


# ---------------------------------------------------------------------------
# Chain 4: Radio -> Edit Overdub -> Video HUD -> Mix Duck/LUFS -> Export -> Restart
# ---------------------------------------------------------------------------
def test_chain_radio_to_edit_overdub_video_hud_mix_duck_export_restart(tmp_path: Path) -> None:
    app = _ensure_qapp()
    data_dir = tmp_path / "chain4_data"
    src_dir = tmp_path / "chain4_src"
    src_dir.mkdir()
    export_dir = tmp_path / "chain4_exports"
    export_dir.mkdir()

    radio_src = _write_wav(src_dir / "radio_jam.wav", _make_stereo_sine(523.25, duration_s=3.0, amp=0.45))
    loud_a1_src = _write_wav(src_dir / "loud_voice.wav", _make_stereo_sine(310.0, duration_s=2.0, amp=0.55))

    # --- Session 1 ---
    ctx1 = create_studio_context(data_dir=data_dir, start_audio=False)
    win1 = VTXMainWindow(ctx1)
    try:
        win1.resize(1280, 800)
        win1.show()
        _pump(app, 4)

        edit_ws = win1._workspaces["edit"]
        video_ws = win1._workspaces["video"]
        radio_ws = win1._workspaces["radio"]
        mix_ws = win1._workspaces["mix"]

        # 4a. Import track in Radio: verify SINGLE vault_changed -> appears immediately in Edit Vault
        win1.switch_tab("radio")
        _pump(app, 3)
        vault_events: list[Any] = []
        unsub_v = ctx1.store.subscribe("vault_changed", lambda p: vault_events.append(p))
        try:
            added = ctx1.radio.import_files([radio_src])
            _pump(app, 3)
        finally:
            unsub_v()
        assert len(added) == 1
        assert len(vault_events) == 1, f"Expected single vault_changed on radio import, got {len(vault_events)}"
        radio_asset = added[0]

        # Play Radio & toggle Live Radio Record Tap (radio_tap)
        ctx1.radio.play()
        assert ctx1.radio.playing is True
        radio_ws.btn_live_tap.click()
        _pump(app, 3)
        assert ctx1.store.get_track("a2").input_device == RADIO_TAP_ID
        assert ctx1.store.get_track("a2").record_armed is True

        # Switch to Edit -> verify imported radio track appears immediately in Edit Vault
        win1.switch_tab("edit")
        _pump(app, 4)
        vault_ids_in_ui = [
            edit_ws._vault_list.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(edit_ws._vault_list.count())
        ]
        assert radio_asset.id in vault_ids_in_ui

        # Select A2 in Edit Track Inspector, edit Volume/Name -> a2.input_device MUST stay "radio_tap"!
        ctx1.store.select_track("a2")
        ctx1.store.select_clip("")
        edit_ws._set_inspector_tab(1)
        _pump(app, 3)
        assert edit_ws._insp_stack.currentIndex() == 1

        edit_ws._trk_name_edit.setText("Radio Overdub A2")
        edit_ws._trk_name_edit.editingFinished.emit()
        edit_ws._trk_vol_spin.setValue(-2.0)
        _pump(app, 3)
        assert ctx1.store.get_track("a2").input_device == RADIO_TAP_ID, (
            f"Editing A2 overwrote input_device: {ctx1.store.get_track('a2').input_device}"
        )

        # Verify clicking Arm / Monitor does NOT yank Edit Inspector back to Clip tab!
        # First add a clip on A1 so a clip exists and could tempt auto-yank
        a1_voice = ctx1.store.import_media_file(loud_a1_src, source="upload")
        c_a1 = ctx1.store.add_clip("a1", a1_voice.id, start_s=0.0, duration_s=2.0)
        ctx1.store.select_clip(c_a1.id)
        ctx1.store.select_track("a2")
        edit_ws._set_inspector_tab(1)
        _pump(app, 2)
        assert edit_ws._insp_stack.currentIndex() == 1

        edit_ws._trk_mon_btn.click()
        _pump(app, 2)
        assert edit_ws._insp_stack.currentIndex() == 1, "Monitor click yanked Edit Inspector back to Clip tab!"
        edit_ws._trk_arm_btn.click()  # disarm
        _pump(app, 2)
        assert edit_ws._insp_stack.currentIndex() == 1, "Arm click yanked Edit Inspector back to Clip tab!"
        edit_ws._trk_arm_btn.click()  # re-arm
        _pump(app, 2)
        assert edit_ws._insp_stack.currentIndex() == 1
        assert ctx1.store.get_track("a2").input_device == RADIO_TAP_ID

        # 4b. Arm A2 (radio_tap) + V2 (synthetic_video), loop-snapped punch_in, non-blocking count_in_beats=2, stop async
        ctx1.store.update_track("a2", record_armed=True, input_device=RADIO_TAP_ID)
        ctx1.store.update_track("v2", record_armed=True, input_device=SYNTHETIC_VIDEO_ID)
        ctx1.store.project.bpm = 300.0  # fast 2-beat count-in (~0.4s)
        ctx1.store.project.loop_enabled = True
        ctx1.store.project.loop_in_s = 1.0
        ctx1.store.project.loop_out_s = 3.0
        ctx1.store.set_playhead(0.25)

        beats_seen: list[tuple[int, int]] = []
        started_info: list[dict[str, Any]] = []
        t_rec0 = time.perf_counter()
        rec_ret = ctx1.recorder.start_recording(
            count_in_beats=2,
            play_timeline=True,
            on_count_in_beat=lambda b, tot: beats_seen.append((b, tot)),
            on_started=lambda info: started_info.append(info),
        )
        rec_start_ms = (time.perf_counter() - t_rec0) * 1000.0
        assert rec_start_ms < 50.0, f"start_recording(count_in_beats=2) blocked GUI for {rec_start_ms:.2f} ms!"
        assert rec_ret.get("counting_in") is True or rec_ret.get("recording") is True

        # Wait for count-in to finish and recording to actually engage
        assert _wait_until(app, lambda: ctx1.recorder.recording and len(started_info) == 1, timeout_s=4.0), (
            "Count-in recording failed to transition into active recording"
        )
        assert len(beats_seen) >= 1
        # Verify loop-snapped punch_in_s (playhead was 0.25 outside [1.0, 3.0] -> snapped to loop_in_s=1.0)
        assert math.isclose(float(started_info[0]["punch_in_s"]), 1.0, abs_tol=1e-3), (
            f"Expected loop-snapped punch_in_s=1.0, got {started_info[0]['punch_in_s']}"
        )

        # Feed radio blocks while recording so radio_tap receives real live radio audio
        for _ in range(18):
            ctx1.audio._render_realtime_block(1024)
            time.sleep(0.025)
            app.processEvents()

        # Async stop recording
        stopped_results: list[list[dict[str, Any]]] = []
        t_stop0 = time.perf_counter()
        ctx1.recorder.stop_recording_async(on_finished=lambda res: stopped_results.append(res))
        stop_ret_ms = (time.perf_counter() - t_stop0) * 1000.0
        assert stop_ret_ms < 50.0, f"stop_recording_async blocked for {stop_ret_ms:.2f} ms"

        assert _wait_until(app, lambda: len(stopped_results) == 1, timeout_s=6.0), (
            "stop_recording_async did not complete"
        )
        committed = stopped_results[0]
        by_track = {item["track_id"]: item for item in committed}
        assert "a2" in by_track and "v2" in by_track, f"Expected both A2 & V2 takes, got {list(by_track.keys())}"
        for tid_k in ("a2", "v2"):
            assert Path(by_track[tid_k]["asset"].vault_path).is_file()
            assert ctx1.store.vault.get_asset(by_track[tid_k]["asset"].id) is not None
            c_rec = ctx1.store.get_clip(by_track[tid_k]["clip"].id)
            assert c_rec is not None and math.isclose(c_rec.start_s, 1.0, abs_tol=1e-3)

        rec_v2_clip_id = by_track["v2"]["clip"].id

        # 4c. Switch to Video Design -> enable Audio-Reactive HUD (source="radio"), Grade + Title
        win1.switch_tab("video")
        _pump(app, 4)
        ctx1.store.select_clip(rec_v2_clip_id)
        ctx1.store.update_clip(rec_v2_clip_id, grade=VideoGrade(look="amber", exposure=0.2, contrast=0.18))
        ctx1.store.add_title("OVERDUB HUD", subtitle="Live Radio Reactive", start_s=0.0, duration_s=5.0)
        ctx1.store.update_audio_reactive(enabled=True, source="radio", style="spectrum_bars", sensitivity=1.4, opacity=0.9)
        _pump(app, 3)

        # Verify Edit Monitor animates Radio HUD even when timeline is paused!
        win1.switch_tab("edit")
        _pump(app, 4)
        ctx1.audio.pause()
        ctx1.store.set_playhead(1.1)
        assert ctx1.audio.playing is False
        assert ctx1.radio.playing is True
        # Pump radio audio through radio meter so reactive snapshot has non-zero energy
        for _ in range(6):
            ctx1.radio._render_block(1024, SAMPLE_RATE)
        rad_snap = ctx1.radio.get_reactive_snapshot()
        assert float(rad_snap.get("rms", 0.0)) > 0.01

        seq_before = edit_ws._render_req_seq
        edit_ws.refresh_tick()
        _pump(app, 2)
        assert edit_ws._render_req_seq > seq_before, (
            "Edit Monitor did not dispatch live Radio HUD refresh while timeline was paused!"
        )
        assert _wait_until(
            app,
            lambda: edit_ws._latest_applied_req_id >= edit_ws._render_req_seq and not edit_ws._monitor._image.isNull(),
            timeout_s=4.0,
        )

        # 4d. Switch to Mix -> enable a2 duck_receive=True, play loud a1 -> live & offline ducking + DUCK ACTIVE + target_lufs
        win1.switch_tab("mix")
        _pump(app, 4)
        # Put an overlapping steady clip on a2 at [0..2s] so ducking measurement is crystal-clear
        a2_bed = ctx1.store.import_audio_array(
            _make_stereo_sine(660.0, duration_s=2.0, amp=0.35),
            SAMPLE_RATE,
            name="A2DuckBed",
            source="upload",
        )
        c_a2_bed = ctx1.store.add_clip("a2", a2_bed.id, start_s=0.0, duration_s=2.0)

        # Measure a2 offline without ducking vs with ducking triggered by loud a1
        ctx1.store.update_strip("a2", duck_receive=False, fader_db=0.0, mute=False)
        ctx1.store.update_strip("a1", duck_receive=False, fader_db=0.0, mute=False)
        ctx1.store.update_master(duck_depth_db=-15.0, duck_attack_s=0.005, duck_release_s=0.08, loudness_match=False)
        _pump(app, 2)

        off_no_duck = ctx1.audio.render_offline(
            duration_s=1.2,
            tail_s=0.0,
            include_radio=False,
            only_track_id=None,
        )
        # Measure A2 alone by muting A1? No, to compare ducking on A2 cleanly, compare mixed signal with duck_receive=False vs True
        # Better: inspect offline ducking directly by putting A1 at 310 Hz & A2 at 660 Hz and checking 660 Hz bin energy!
        ctx1.store.update_strip("a2", duck_receive=True)
        _pump(app, 2)
        off_with_duck = ctx1.audio.render_offline(
            duration_s=1.2,
            tail_s=0.0,
            include_radio=False,
        )

        def _tone_bin_amp(buf: np.ndarray, target_hz: float) -> float:
            seg = buf[int(0.3 * SAMPLE_RATE) : int(1.0 * SAMPLE_RATE), 0]
            spec = np.abs(np.fft.rfft(seg * np.hanning(seg.shape[0])))
            freqs = np.fft.rfftfreq(seg.shape[0], d=1.0 / SAMPLE_RATE)
            mask = np.abs(freqs - target_hz) < 12.0
            return float(np.max(spec[mask]))

        a2_unducked = _tone_bin_amp(off_no_duck, 660.0)
        a2_ducked = _tone_bin_amp(off_with_duck, 660.0)
        duck_drop_db = 20.0 * math.log10(max(1e-9, a2_ducked) / max(1e-9, a2_unducked))
        assert duck_drop_db < -6.0, f"Offline auto-ducking did not attenuate A2 sufficiently: {duck_drop_db:.2f} dB"

        # Live auto-ducking & Mix UI DUCK ACTIVE pill
        ctx1.audio.play(from_s=0.0)
        for _ in range(18):
            ctx1.audio._render_realtime_block(1024)
        duck_state = ctx1.audio.get_ducking_state()
        assert duck_state["active"] is True and float(duck_state["gain_db"]) < -3.0, (
            f"Live auto-ducking did not activate: {duck_state}"
        )
        mix_ws.refresh_tick()
        _pump(app, 2)
        assert "DUCK ACTIVE" in mix_ws.lbl_duck_indicator.text(), (
            f"Mix DUCK ACTIVE pill did not trigger: {mix_ws.lbl_duck_indicator.text()}"
        )
        ctx1.audio.pause()

        # Verify target_lufs + loudness_match=True shifts loudness accurately
        ctx1.store.update_master(target_lufs=-23.0, loudness_match=True)
        buf_23 = ctx1.audio.render_offline(duration_s=1.5, tail_s=0.0, include_radio=False, normalize_to_target_lufs=True)
        lufs_23 = _measure_lufs_i(buf_23)
        ctx1.store.update_master(target_lufs=-14.0, loudness_match=True)
        buf_14 = ctx1.audio.render_offline(duration_s=1.5, tail_s=0.0, include_radio=False, normalize_to_target_lufs=True)
        lufs_14 = _measure_lufs_i(buf_14)
        assert abs(lufs_23 - (-23.0)) < 1.5, f"target_lufs=-23.0 missed: {lufs_23:.2f} LUFS"
        assert abs(lufs_14 - (-14.0)) < 1.5, f"target_lufs=-14.0 missed: {lufs_14:.2f} LUFS"
        assert (lufs_14 - lufs_23) > 7.5, f"Expected ~9 dB shift between -23 & -14 LUFS, got {lufs_14 - lufs_23:.2f}"

        # 4e. Export MP4 (with audio_reactive.source="radio") + Stems ZIP
        # Ensure video clip covers 0..1.2s for fast export
        ctx1.store.update_clip(rec_v2_clip_id, start_s=0.0, duration_s=1.0)
        ctx1.store.project.loop_enabled = False
        exporter = UnifiedExporter(compositor=ctx1.compositor, audio_engine=ctx1.audio)

        mp4_path = exporter.export_video(
            ctx1.store.project,
            ctx1.vault,
            export_dir / "chain4_master.mp4",
            format="mp4",
            width=320,
            height=180,
            fps=15,
        )
        assert mp4_path.is_file() and mp4_path.stat().st_size > 2000
        probe = _probe_streams(mp4_path)
        v_streams = [s for s in probe["streams"] if s.get("codec_type") == "video"]
        a_streams = [s for s in probe["streams"] if s.get("codec_type") == "audio"]
        assert len(v_streams) == 1 and v_streams[0].get("codec_name") == "h264"
        assert len(a_streams) == 1 and a_streams[0].get("codec_name") == "aac"
        assert int(a_streams[0].get("sample_rate", 0)) == 48000

        mp4_pcm, mp4_sr = decode_audio_pcm(mp4_path, target_sr=48000)
        assert mp4_sr == 48000 and _rms(mp4_pcm) > 0.02, "Exported MP4 audio is silent!"

        # Stems ZIP: mute a1 so Stems ZIP respects mute/solo AND includes audible Radio stem ('music')!
        ctx1.store.update_strip("a1", mute=True)
        ctx1.store.update_strip("a2", mute=False)
        ctx1.store.update_strip("music", mute=False, fader_db=0.0)
        stems_zip_path = exporter.export_stems_zip(ctx1.store.project, ctx1.vault, export_dir / "chain4_stems.zip", bit_depth=24)
        assert stems_zip_path.is_file()
        with zipfile.ZipFile(stems_zip_path, "r") as zf:
            names = zf.namelist()
            assert any("Master.wav" in n for n in names), f"Missing Master stem: {names}"
            assert any("music" in n.lower() or "radio" in n.lower() for n in names), (
                f"Radio stem missing from Stems ZIP: {names}"
            )
            assert not any("a1_" in n.lower() or "_a1" in n.lower() or "dialogue" in n.lower() for n in names), (
                f"Muted A1 stem should have been excluded from Stems ZIP: {names}"
            )
            for n in names:
                assert zf.read(n)[:4] == b"RIFF"

        # Restore a1 unmuted, record expected state, leave active tab on 'mix'
        ctx1.store.update_strip("a1", mute=False)
        ctx1.store.update_master(target_lufs=-16.0, loudness_match=True)
        win1.switch_tab("mix")
        _pump(app, 3)

        expected_proj_id = ctx1.store.project.id
        expected_asset_ids = {a.id for a in ctx1.vault.list_assets()}
        expected_clip_ids = {c.id for c in ctx1.store.project.clips}
        expected_playlist = list(ctx1.store.project.radio.playlist_asset_ids)
        assert c_a2_bed.id in expected_clip_ids

        # 4f. Close window cleanly WHILE Radio + Timeline are actively playing (zero sqlite3.ProgrammingError!)
        ctx1.radio.play()
        ctx1.audio.play(from_s=0.1)
        assert ctx1.radio.playing is True and ctx1.audio.playing is True
        win1.close()
        _pump(app, 4)
        ctx1.shutdown()
    except Exception:
        win1.close()
        _pump(app, 2)
        ctx1.shutdown()
        raise

    # --- Session 2: Reopen fresh StudioContext + VTXMainWindow ---
    ctx2 = create_studio_context(data_dir=data_dir, start_audio=False)
    win2 = VTXMainWindow(ctx2)
    try:
        win2.show()
        _pump(app, 4)

        assert ctx2.store.project.id == expected_proj_id
        assert {a.id for a in ctx2.vault.list_assets()} == expected_asset_ids
        assert {c.id for c in ctx2.store.project.clips} == expected_clip_ids
        assert ctx2.store.project.radio.playlist_asset_ids == expected_playlist
        assert ctx2.store.get_track("a2").input_device == RADIO_TAP_ID
        assert ctx2.store.get_clip(rec_v2_clip_id).grade.look == "amber"
        assert any(t.text == "OVERDUB HUD" for t in ctx2.store.project.titles)
        assert ctx2.store.project.audio_reactive.enabled is True
        assert ctx2.store.project.audio_reactive.source == "radio"
        assert ctx2.store.project.strips["a2"].duck_receive is True
        assert math.isclose(ctx2.store.project.master.target_lufs, -16.0, abs_tol=1e-2)
        assert ctx2.store.project.master.loudness_match is True
        assert win2.current_tab_id() == "mix"
        assert ctx2.store.project.active_tab == "mix"
    finally:
        win2.close()
        _pump(app, 3)
        ctx2.shutdown()


# ---------------------------------------------------------------------------
# Chain 5: Sound Design Live Dials, Scene Identity & Edit Source Monitor
# ---------------------------------------------------------------------------
def test_chain_sound_design_live_dials_scene_identity_and_source_monitor(tmp_path: Path) -> None:
    app = _ensure_qapp()
    data_dir = tmp_path / "chain5_data"
    ctx = create_studio_context(data_dir=data_dir, start_audio=False)
    win = VTXMainWindow(ctx)
    try:
        win.resize(1280, 800)
        win.show()
        _pump(app, 4)

        sd = ctx.sound_design
        sound_ws = win._workspaces["sound"]
        edit_ws = win._workspaces["edit"]

        # 5a. Vehicle live playback responds IMMEDIATELY to set_vehicle_macro(master=0.0) & cockpit_lp syncs via mix_changed
        sd.set_vehicle_macro(rpm=0.8, thrust=0.7, master=1.0)
        sd.play_engine()
        blk_on = np.vstack([sd._render_veh_block(1024, SAMPLE_RATE) for _ in range(6)])
        assert float(np.max(np.abs(blk_on))) > 0.02, "Live vehicle engine produced silence at master=1.0"

        sd.set_vehicle_macro(master=0.0)
        blk_zero = np.vstack([sd._render_veh_block(1024, SAMPLE_RATE) for _ in range(4)])
        assert float(np.max(np.abs(blk_zero))) < 1e-4, (
            f"Live vehicle engine did not drop to ~0.0 immediately on master=0.0: peak={np.max(np.abs(blk_zero))}"
        )

        # Verify cockpit_lp emits mix_changed, updates proj.strips["veh"].cockpit_lp, and flight clip has no double-LP
        mix_events: list[Any] = []
        unsub_m = ctx.store.subscribe("mix_changed", lambda p: mix_events.append(p))
        try:
            sd.set_vehicle_macro(master=1.0, cockpit_lp=True)
        finally:
            unsub_m()
        assert len(mix_events) >= 1, "set_vehicle_macro(cockpit_lp=True) did not emit mix_changed!"
        assert ctx.store.project.strips["veh"].cockpit_lp is True
        assert ctx.audio.get_strip("veh").cockpit_enabled is True

        # Verify play_flight_clip does not apply a redundant second 1400 Hz LP inside sound_design
        clips = sd.get_flight_clips()
        assert len(clips) >= 1
        sd.play_flight_clip(clips[0])
        buf_lp_on = sd._veh_streams["__flight__"]["buf"].copy()
        sd.set_vehicle_macro(cockpit_lp=False)
        sd.play_flight_clip(clips[0])
        buf_lp_off = sd._veh_streams["__flight__"]["buf"].copy()
        # play_flight_clip output is pre-strip (veh strip applies cockpit_lp once), so raw buffers match (zero double LP)!
        assert np.allclose(buf_lp_on, buf_lp_off, atol=1e-4), (
            "play_flight_clip double-filtered cockpit_lp outside the veh strip!"
        )
        sd.stop_all_vehicle()

        # 5b. Scene Ambience loop fold has ZERO silence dip AND editing _SceneLayerCard spinbox keeps SAME WIDGET == True!
        steady_asset = ctx.store.import_audio_array(
            _make_stereo_sine(300.0, duration_s=2.0, amp=0.45),
            SAMPLE_RATE,
            name="SteadyDrone",
            source="upload",
        )
        win.switch_tab("sound")
        sound_ws.subtabs.setCurrentIndex(2)  # Scene Ambience tab
        _pump(app, 4)

        layer = sd.add_scene_layer(steady_asset.id, mode="loop", level_db=-2.0)
        _pump(app, 4)
        lid = str(layer["id"])
        assert lid in sound_ws._scene_cards_by_id
        card_before = sound_ws._scene_cards_by_id[lid]

        # Edit spinbox directly on _SceneLayerCard -> must NOT destroy/recreate card mid-drag!
        card_before.spn_gain.setValue(-5.5)
        _pump(app, 4)
        card_after = sound_ws._scene_cards_by_id[lid]
        assert card_after is card_before, "_SceneLayerCard was destroyed & recreated on spinbox edit!"

        # Check loop fold RMS continuity (start, middle, end must all be steady with zero silence dip!)
        ctx.store.project.scene_state["duration_s"] = 2.0
        ctx.store.project.scene_state["crossfade_s"] = 0.5
        scene_pcm = sd.render_scene(duration_s=2.0)
        seg_n = int(0.15 * SAMPLE_RATE)
        rms_start = _rms(scene_pcm[:seg_n])
        rms_mid = _rms(scene_pcm[scene_pcm.shape[0] // 2 : scene_pcm.shape[0] // 2 + seg_n])
        rms_end = _rms(scene_pcm[-seg_n:])
        assert rms_mid > 0.05
        assert rms_start > rms_mid * 0.65, f"Scene loop fold dipped at start: start={rms_start:.4f}, mid={rms_mid:.4f}"
        assert rms_end > rms_mid * 0.65, f"Scene loop fold dipped at end: end={rms_end:.4f}, mid={rms_mid:.4f}"

        # 5c. Takes Lab WaveformCanvas.seekRequested updates live take playback cursor
        sound_ws.subtabs.setCurrentIndex(3)  # Takes Lab tab
        _pump(app, 4)
        assert sd.play_take(steady_asset.id, in_s=0.0, out_s=2.0, loop=True, loop_in_s=0.0, loop_out_s=2.0) is True
        sound_ws.take_waveform.seekRequested.emit(1.35)
        _pump(app, 2)
        assert math.isclose(sd.get_take_playhead_s(), 1.35, abs_tol=0.05), (
            f"seekRequested did not move take playhead: got {sd.get_take_playhead_s():.3f}s"
        )
        sd.stop_take()

        # 5d. Edit Source Monitor displays non-null audio waveform QImage, Mark In/Out independent of proj.loop, Insert trims!
        win.switch_tab("edit")
        _pump(app, 4)

        # Set timeline loop to distinctive bounds so we can prove Source Mark In/Out NEVER touch them
        ctx.store.project.loop_enabled = True
        ctx.store.project.loop_in_s = 5.0
        ctx.store.project.loop_out_s = 9.0

        # Select steady_asset in Edit vault list & load in Source Monitor
        for i in range(edit_ws._vault_list.count()):
            if edit_ws._vault_list.item(i).data(Qt.ItemDataRole.UserRole) == steady_asset.id:
                edit_ws._vault_list.setCurrentRow(i)
                break
        _pump(app, 2)
        edit_ws._on_load_in_source()
        _pump(app, 3)

        assert edit_ws._monitor_mode == "source"
        assert not edit_ws._monitor._image.isNull(), "Source Monitor did not render audio waveform QImage!"
        assert edit_ws._monitor._image.width() > 100 and edit_ws._monitor._image.height() > 50

        # Set Mark In = 0.40s, Mark Out = 1.25s
        edit_ws._source_playhead_s = 0.40
        edit_ws._on_mark_in()
        edit_ws._source_playhead_s = 1.25
        edit_ws._on_mark_out()
        _pump(app, 2)

        # Verify Timeline loop bounds are completely untouched!
        assert math.isclose(ctx.store.project.loop_in_s, 5.0, abs_tol=1e-4)
        assert math.isclose(ctx.store.project.loop_out_s, 9.0, abs_tol=1e-4)

        # Insert onto timeline at playhead=0.5s -> exact [0.40, 1.25] trimmed slice (duration=0.85s, offset_s=0.40s)!
        ctx1_clips_before = {c.id for c in ctx.store.project.clips}
        ctx.store.set_playhead(0.5)
        edit_ws._on_insert_source_to_timeline()
        _pump(app, 2)

        new_clips = [c for c in ctx.store.project.clips if c.id not in ctx1_clips_before]
        assert len(new_clips) == 1
        ins = new_clips[0]
        assert ins.asset_id == steady_asset.id
        assert math.isclose(ins.start_s, 0.5, abs_tol=1e-3)
        assert math.isclose(ins.offset_s, 0.40, abs_tol=1e-3)
        assert math.isclose(ins.duration_s, 0.85, abs_tol=1e-3)
    finally:
        win.close()
        _pump(app, 3)
        ctx.shutdown()


# ---------------------------------------------------------------------------
# Chain 6: Gesture-Coalesced Undo / Redo Across ALL Workspaces
# ---------------------------------------------------------------------------
def test_chain_gesture_coalesced_undo_redo_all_workspaces(tmp_path: Path) -> None:
    app = _ensure_qapp()
    data_dir = tmp_path / "chain6_data"
    src_dir = tmp_path / "chain6_src"
    src_dir.mkdir()

    mp4_path = generate_test_card_video(src_dir / "undo_vid.mp4", duration_s=1.5, width=320, height=180, fps=24)
    aud_path = _write_wav(src_dir / "undo_aud.wav", _make_stereo_sine(440.0, duration_s=1.5, amp=0.35))

    ctx = create_studio_context(data_dir=data_dir, start_audio=False)
    win = VTXMainWindow(ctx)
    try:
        win.resize(1280, 800)
        win.show()
        _pump(app, 4)

        a_vid = ctx.store.import_media_file(mp4_path, source="testcard")
        a_aud = ctx.store.import_media_file(aud_path, source="upload", add_to_radio=True)
        c_vid = ctx.store.add_clip("v1", a_vid.id, start_s=0.0, duration_s=1.5)
        c_aud = ctx.store.add_clip("a1", a_aud.id, start_s=0.0, duration_s=1.5)
        t_ov = ctx.store.add_title("Initial Title", subtitle="Sub", start_s=0.0, duration_s=1.5)
        _pump(app, 3)

        edit_ws = win._workspaces["edit"]
        video_ws = win._workspaces["video"]
        radio_ws = win._workspaces["radio"]
        sound_ws = win._workspaces["sound"]
        mix_ws = win._workspaces["mix"]

        def _assert_single_undo_redo(
            label: str,
            gesture_fn: Callable[[], None],
            read_fn: Callable[[], Any],
            expected_before: Any,
            expected_after: Any,
        ) -> None:
            ctx.store.undo_stack.break_coalesce()
            depth_before = ctx.store.undo_stack.depth()
            assert read_fn() == expected_before, f"{label}: unexpected initial value {read_fn()}"
            gesture_fn()
            _pump(app, 2)
            assert read_fn() == expected_after, f"{label}: gesture did not apply ({read_fn()} != {expected_after})"
            # Multiple rapid ticks must coalesce into exactly ONE undo step!
            assert ctx.store.undo_stack.depth() == depth_before + 1, (
                f"{label}: expected 1 coalesced undo entry, got {ctx.store.undo_stack.depth() - depth_before}"
            )
            # Single Ctrl+Z reverts the entire continuous gesture
            win._on_undo()
            _pump(app, 2)
            assert read_fn() == expected_before, f"{label}: single Undo failed ({read_fn()} != {expected_before})"
            # Single Ctrl+Y restores the final gesture value
            win._on_redo()
            _pump(app, 2)
            assert read_fn() == expected_after, f"{label}: single Redo failed ({read_fn()} != {expected_after})"

        # 1. Video Grade continuous dial drag
        win.switch_tab("video")
        ctx.store.select_clip(c_vid.id)
        _pump(app, 3)
        _assert_single_undo_redo(
            "Video Grade exposure",
            lambda: [video_ws._grade_dials["exposure"].setValue(v) for v in (0.1, 0.2, 0.3, 0.4, 0.5)],
            lambda: round(ctx.store.get_clip(c_vid.id).grade.exposure, 2),
            0.0,
            0.5,
        )

        # 2. Video Transform continuous dial drag
        _assert_single_undo_redo(
            "Video Transform rotation",
            lambda: [video_ws._tf_dials["rotation"].setValue(v) for v in (5.0, 10.0, 15.0, 22.0)],
            lambda: round(ctx.store.get_clip(c_vid.id).transform.rotation, 1),
            0.0,
            22.0,
        )

        # 3. Video Title continuous text typing
        video_ws._selected_title_id = t_ov.id
        video_ws._sync_titles_controls()
        _pump(app, 2)

        def _type_title() -> None:
            for s in ("N", "Ne", "New", "New Title"):
                video_ws.edit_title_text.setText(s)
                video_ws.edit_title_text.textEdited.emit(s)

        _assert_single_undo_redo(
            "Video Title text",
            _type_title,
            lambda: next(t.text for t in ctx.store.project.titles if t.id == t_ov.id),
            "Initial Title",
            "New Title",
        )

        # 4. Video Audio-Reactive HUD continuous dial drag
        _assert_single_undo_redo(
            "Video HUD sensitivity",
            lambda: [video_ws.dial_ar_sens.setValue(v) for v in (1.1, 1.3, 1.5, 1.8)],
            lambda: round(ctx.store.project.audio_reactive.sensitivity, 2),
            round(ctx.store.project.audio_reactive.sensitivity, 2),
            1.8,
        )

        # 5. Mix Strip continuous fader drag
        win.switch_tab("mix")
        _pump(app, 4)
        card_a1 = mix_ws._strip_cards["a1"]
        _assert_single_undo_redo(
            "Mix Strip a1 fader",
            lambda: [card_a1.fader.setValue(v) for v in (-2.0, -4.0, -6.0, -8.0)],
            lambda: round(ctx.store.project.strips["a1"].fader_db, 1),
            0.0,
            -8.0,
        )

        # 6. Mix Master continuous dial drag
        _assert_single_undo_redo(
            "Mix Master trim",
            lambda: [mix_ws.dial_m_trim.setValue(v) for v in (0.5, 1.0, 1.5, 2.5)],
            lambda: round(ctx.store.project.master.trim_db, 1),
            0.0,
            2.5,
        )

        # 7. Edit Clip & Track continuous edits
        win.switch_tab("edit")
        ctx.store.select_clip(c_aud.id)
        _pump(app, 3)
        _assert_single_undo_redo(
            "Edit Clip gain_db",
            lambda: [edit_ws._clip_gain_spin.setValue(v) for v in (1.0, 2.0, 3.0, 4.5)],
            lambda: round(ctx.store.get_clip(c_aud.id).gain_db, 1),
            0.0,
            4.5,
        )
        ctx.store.select_track("a1")
        ctx.store.select_clip("")
        edit_ws._set_inspector_tab(1)
        _pump(app, 3)
        orig_a1_name = ctx.store.get_track("a1").name
        def _edit_trk_name() -> None:
            for s in ("V", "Vo", "Vox", "Vox Main"):
                edit_ws._trk_name_edit.setText(s)
                edit_ws._trk_name_edit.editingFinished.emit()

        _assert_single_undo_redo(
            "Edit Track name",
            _edit_trk_name,
            lambda: ctx.store.get_track("a1").name,
            orig_a1_name,
            "Vox Main",
        )

        # 8. Radio Rack continuous dial drag
        win.switch_tab("radio")
        _pump(app, 4)
        orig_drive = round(float(ctx.store.project.radio.params.get("drive", 0.0)), 2)
        _assert_single_undo_redo(
            "Radio Rack drive",
            lambda: [radio_ws._rack_dials["drive"].setValue(v) for v in (0.2, 0.4, 0.6, 0.75)],
            lambda: round(float(ctx.store.project.radio.params["drive"]), 2),
            orig_drive,
            0.75,
        )

        # 9. Sound Design continuous Vehicle dial & Scene meta spinbox
        win.switch_tab("sound")
        sound_ws.subtabs.setCurrentIndex(1)  # Vehicle
        _pump(app, 4)
        orig_rpm = round(float(ctx.store.project.vehicle_state.get("rpm", 0.5)), 2)
        _assert_single_undo_redo(
            "Sound Design Vehicle RPM",
            lambda: [sound_ws.dial_veh_rpm.setValue(v) for v in (0.6, 0.7, 0.8, 0.92)],
            lambda: round(float(ctx.store.project.vehicle_state["rpm"]), 2),
            orig_rpm,
            0.92,
        )

        sound_ws.subtabs.setCurrentIndex(2)  # Scene
        _pump(app, 3)
        orig_dur = round(float(ctx.store.project.scene_state.get("duration_s", 12.0)), 1)
        _assert_single_undo_redo(
            "Sound Design Scene duration",
            lambda: [sound_ws.spn_scene_dur.setValue(v) for v in (14.0, 16.0, 18.0, 20.0)],
            lambda: round(float(ctx.store.project.scene_state["duration_s"]), 1),
            orig_dur,
            20.0,
        )
    finally:
        win.close()
        _pump(app, 3)
        ctx.shutdown()


# ---------------------------------------------------------------------------
# Chain 7: Project Switch Isolation & Asset Delete Cascade
# ---------------------------------------------------------------------------
def test_chain_project_switch_and_asset_delete_cascade(tmp_path: Path) -> None:
    app = _ensure_qapp()
    data_dir = tmp_path / "chain7_data"
    src_dir = tmp_path / "chain7_src"
    src_dir.mkdir()

    vid_path = generate_test_card_video(src_dir / "cascade_vid.mp4", duration_s=1.2, width=320, height=180, fps=24)

    ctx = create_studio_context(data_dir=data_dir, start_audio=False)
    win = VTXMainWindow(ctx)
    try:
        win.resize(1280, 800)
        win.show()
        _pump(app, 4)

        proj1_id = ctx.store.project.id
        aud_wav = _write_wav(src_dir / "cascade_tone.wav", _make_stereo_sine(440.0, duration_s=1.5, amp=0.4))
        a_aud = ctx.store.import_media_file(aud_wav, source="upload", add_to_radio=True)
        a_vid = ctx.store.import_media_file(vid_path, source="testcard")

        # Put solo strip + start Timeline + Radio + Vehicle in Project 1
        ctx.store.add_clip("a1", a_aud.id, start_s=0.0, duration_s=1.5)
        ctx.store.add_clip("v1", a_vid.id, start_s=0.0, duration_s=1.2)
        ctx.store.update_track("a1", solo=True)
        ctx.audio.play(from_s=0.75)
        ctx.radio.play()
        ctx.sound_design.play_engine()
        _pump(app, 3)
        assert ctx.audio.playing is True
        assert ctx.radio.playing is True
        assert bool(ctx.sound_design._veh_streams)

        # 7a. Switch to brand-new Project 2 -> EVERYTHING stops & resets cleanly with ZERO leaked solo strips!
        ctx.store.new_project("Project 2")
        _pump(app, 4)
        assert ctx.audio.playing is False
        assert math.isclose(ctx.audio.playhead_s, 0.0, abs_tol=1e-4)
        assert ctx.radio.playing is False
        assert ctx.store.project.radio.playlist_asset_ids == []
        assert not bool(ctx.sound_design._veh_streams)
        assert not any(s.solo for s in ctx.store.project.strips.values())
        assert not any(t.solo for t in ctx.store.project.tracks)
        assert not any(s.solo for s in ctx.audio.strips.values())

        # 7b. Switch back to Project 1 -> reference audio asset in Timeline, Radio, and Scene Ambience
        ctx.store.switch_project(proj1_id)
        _pump(app, 4)
        ctx.store.update_track("a1", solo=False)
        ctx.sound_design.add_scene_layer(a_aud.id, mode="loop", level_db=-4.0)
        ctx.radio.play()
        # Prime both audio._pcm_cache and decoder._frame_cache so we can verify eviction!
        assert ctx.audio.get_asset_pcm(a_aud.id) is not None
        assert a_aud.id in ctx.audio._pcm_cache
        frame_v = ctx.decoder.get_frame(a_vid, 0.1, 320, 180)
        assert frame_v is not None
        assert any(k[0] == a_vid.id for k in ctx.decoder._frame_cache)

        # Verify get_asset_references counts accurately
        refs = ctx.store.get_asset_references(a_aud.id)
        assert len(refs["clips"]) == 1
        assert refs["radio"] is True
        assert len(refs["scene_layers"]) == 1
        assert refs["total"] >= 3

        # Delete audio asset -> verify full cascade across Timeline, Scene, Radio & audio._pcm_cache!
        assert ctx.store.delete_media_asset(a_aud.id) is True
        _pump(app, 4)
        assert ctx.vault.get_asset(a_aud.id) is None
        assert not any(c.asset_id == a_aud.id for c in ctx.store.project.clips)
        assert not any(
            str(l.get("asset_id", "")) == a_aud.id
            for l in ctx.store.project.scene_state.get("layers", [])
        )
        assert a_aud.id not in ctx.store.project.radio.playlist_asset_ids
        assert ctx.radio.playing is False
        assert a_aud.id not in ctx.audio._pcm_cache

        # Delete video asset -> verify decoder cache & open readers evicted + clip removed!
        assert ctx.store.delete_media_asset(a_vid.id) is True
        _pump(app, 3)
        assert not any(c.asset_id == a_vid.id for c in ctx.store.project.clips)
        assert not any(k[0] == a_vid.id for k in ctx.decoder._frame_cache)
        assert not any(k[0] == a_vid.id for k in ctx.decoder._seq_readers)
    finally:
        win.close()
        _pump(app, 3)
        ctx.shutdown()


# ---------------------------------------------------------------------------
# Chain 8: Context-Aware Space Shortcut & Toast Severity Normalization
# ---------------------------------------------------------------------------
def test_chain_context_space_and_toast_severities(tmp_path: Path) -> None:
    app = _ensure_qapp()
    data_dir = tmp_path / "chain8_data"
    ctx = create_studio_context(data_dir=data_dir, start_audio=False)
    win = VTXMainWindow(ctx)
    try:
        win.resize(1280, 800)
        win.show()
        win.activateWindow()
        _pump(app, 4)

        # 8a. Toast severity normalization across all aliases
        assert toast_color_for_level("danger") == COLORS["danger"]
        assert toast_color_for_level("error") == COLORS["danger"]
        assert toast_color_for_level("warn") == COLORS["amber"]
        assert toast_color_for_level("warning") == COLORS["amber"]
        assert toast_color_for_level("amber") == COLORS["amber"]
        assert toast_color_for_level("ok") == COLORS["ok"]
        assert toast_color_for_level("success") == COLORS["ok"]
        assert toast_color_for_level("info") == COLORS["cyan"]
        assert toast_color_for_level(None) == COLORS["cyan"]

        for lvl, expected_col in (
            ("danger", COLORS["danger"]),
            ("error", COLORS["danger"]),
            ("warn", COLORS["amber"]),
            ("warning", COLORS["amber"]),
            ("ok", COLORS["ok"]),
            ("success", COLORS["ok"]),
            ("info", COLORS["cyan"]),
        ):
            win._show_toast_ui(f"Toast {lvl}", lvl)
            assert expected_col in win._toast_lbl.styleSheet()
            assert win._toast_lbl.text() == f"Toast {lvl}"

        # Load a track in Radio so Radio can toggle play/pause cleanly
        rad_wav = _write_wav(tmp_path / "space_radio.wav", _make_stereo_sine(440.0, duration_s=1.5, amp=0.35))
        a_rad = ctx.store.import_media_file(rad_wav, source="upload", add_to_radio=True)
        assert a_rad.id in ctx.store.project.radio.playlist_asset_ids

        # Helper to clear focus off any text input before testing Space
        def _clear_text_focus() -> None:
            win.setFocus()
            _pump(app, 2)

        # 8b. Space on Radio tab -> toggles Radio ONLY (Timeline stays paused)
        win.switch_tab("radio")
        _clear_text_focus()
        assert ctx.radio.playing is False and ctx.audio.playing is False
        win._on_space_shortcut()
        assert ctx.radio.playing is True and ctx.audio.playing is False
        win._on_space_shortcut()
        assert ctx.radio.playing is False and ctx.audio.playing is False

        # 8c. Space on Edit, Video Design, and Mix tabs -> toggles Timeline ONLY (Radio stays paused)
        for tab_id in ("edit", "video", "mix"):
            win.switch_tab(tab_id)
            _clear_text_focus()
            assert ctx.audio.playing is False and ctx.radio.playing is False
            win._on_space_shortcut()
            assert ctx.audio.playing is True and ctx.radio.playing is False, f"Space failed to start timeline on {tab_id}"
            win._on_space_shortcut()
            assert ctx.audio.playing is False and ctx.radio.playing is False, f"Space failed to stop timeline on {tab_id}"

        # 8d. Space on Sound Design tab -> toggles Sound Design audition (Vehicle subtab), NOT timeline
        win.switch_tab("sound")
        sound_ws = win._workspaces["sound"]
        sound_ws.subtabs.setCurrentIndex(1)  # Vehicle Designer
        _clear_text_focus()
        assert not bool(ctx.sound_design._veh_streams)
        win._on_space_shortcut()
        assert bool(ctx.sound_design._veh_streams) and ctx.audio.playing is False
        win._on_space_shortcut()
        assert not bool(ctx.sound_design._veh_streams) and ctx.audio.playing is False

        # 8e. Space MUST be ignored when a text input / spinbox has focus!
        win.switch_tab("edit")
        edit_ws = win._workspaces["edit"]
        _pump(app, 2)
        edit_ws._search_edit.setFocus()
        _pump(app, 2)
        if QApplication.focusWidget() is edit_ws._search_edit:
            win._on_space_shortcut()
            assert ctx.audio.playing is False, "Space triggered playback while QLineEdit had focus!"

        edit_ws._bpm_spin.setFocus()
        _pump(app, 2)
        if QApplication.focusWidget() is edit_ws._bpm_spin:
            win._on_space_shortcut()
            assert ctx.audio.playing is False, "Space triggered playback while QDoubleSpinBox had focus!"
    finally:
        win.close()
        _pump(app, 3)
        ctx.shutdown()
