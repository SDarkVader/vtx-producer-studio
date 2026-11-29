"""Tests for zero-WebGL compliance, FrameDecoder, VideoCompositor, VideoScopes & UnifiedExporter."""

from __future__ import annotations

import csv
import io
import json
import math
import re
import subprocess
import zipfile
from pathlib import Path

import numpy as np
import soundfile as sf
from PIL import Image

from vtx_studio.audio.dsp import SAMPLE_RATE
from vtx_studio.audio.mixer import UnifiedAudioEngine
from vtx_studio.audio.radio import RadioEngine
from vtx_studio.core.ffmpeg_utils import find_ffprobe, subprocess_creation_flags
from vtx_studio.core.models import Keyframe, VideoGrade, VideoTransform
from vtx_studio.core.state_bus import StudioStore
from vtx_studio.video.compositor import (
    LOOK_PRESETS,
    VideoCompositor,
    apply_color_grade,
    evaluate_keyframes,
)
from vtx_studio.video.decoder import FrameDecoder, generate_test_card_video
from vtx_studio.video.exporter import UnifiedExporter
from vtx_studio.video.scopes import (
    render_histogram,
    render_luma_waveform,
    render_rgb_parade,
)

FORBIDDEN_IMPORT_PATTERN = re.compile(
    r"^\s*(?:from|import)\s+[^\n#]*(?:WebGL|QOpenGL|QtOpenGL|QtWebEngine|moderngl)",
    re.IGNORECASE | re.MULTILINE,
)


def _probe_streams(media_path: Path) -> dict:
    ffprobe = find_ffprobe()
    res = subprocess.run(
        [
            ffprobe,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        creationflags=subprocess_creation_flags(),
    )
    assert res.returncode == 0, f"ffprobe failed for {media_path}: {res.stderr}"
    return json.loads(res.stdout)


def test_zero_webgl_opengl_qtwebengine_imports_in_vtx_studio() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    pkg_dir = repo_root / "vtx_studio"
    py_files = sorted(pkg_dir.rglob("*.py"))
    assert len(py_files) >= 15

    violations: list[str] = []
    for py_file in py_files:
        text = py_file.read_text(encoding="utf-8")
        for match in FORBIDDEN_IMPORT_PATTERN.finditer(text):
            violations.append(f"{py_file.relative_to(repo_root)}: {match.group(0).strip()}")
        # Also verify no direct QOpenGLWidget / QWebEngineView instantiation anywhere in code
        for bad_tok in ("QOpenGLWidget", "QOpenGLContext", "QWebEngineView", "QWebEnginePage", "moderngl."):
            if bad_tok in text:
                violations.append(f"{py_file.relative_to(repo_root)}: forbidden token {bad_tok}")

    assert not violations, "Forbidden GPU/WebGL/WebEngine references found:\n" + "\n".join(violations)


def test_frame_decoder_compositor_all_looks_easings_blends_transitions_titles_and_hud(tmp_path: Path) -> None:
    store = StudioStore(data_dir=tmp_path / "video_vault")
    decoder = FrameDecoder()
    comp = VideoCompositor(decoder)
    try:
        # Generate SMPTE video & RGBA overlay PNG
        mp4 = generate_test_card_video(tmp_path / "smpte.mp4", duration_s=2.0, width=320, height=180, fps=24)
        png = tmp_path / "overlay.png"
        im = Image.new("RGBA", (320, 180), (0, 0, 0, 0))
        for x in range(80, 240):
            for y in range(40, 140):
                im.putpixel((x, y), (240, 168, 48, 200))
        im.save(png, format="PNG")

        a_vid = store.import_media_file(mp4, source="testcard")
        a_png = store.import_media_file(png, source="upload")

        # FrameDecoder returns valid RGB frames + filmstrip
        raw = decoder.get_frame(a_vid, 0.5, 320, 180)
        assert raw.shape == (180, 320, 3) and raw.dtype == np.uint8
        assert int(raw.max()) > 100
        strip = decoder.generate_filmstrip(a_vid, count=4, thumb_w=96, thumb_h=54)
        assert len(strip) == 4 and all(f.shape == (54, 96, 3) for f in strip)

        # All 10 cinematic looks + A/B bypass
        assert len(LOOK_PRESETS) == 10
        for look_key in LOOK_PRESETS:
            graded = apply_color_grade(raw, VideoGrade(look=look_key, exposure=0.2, contrast=0.1, vignette=0.15), frame_seed=1)
            assert graded.shape == raw.shape and graded.dtype == np.uint8
            if look_key != "neutral":
                assert not np.array_equal(graded, raw)

        bypassed = apply_color_grade(raw, VideoGrade(look="noir", exposure=1.5, bypass=True), frame_seed=1)
        assert np.array_equal(bypassed, raw)

        # Keyframes with all 4 easings
        for easing in ("linear", "ease_in", "ease_out", "ease_in_out"):
            kfs = [
                Keyframe(time_s=0.0, prop="scale", value=1.0, easing=easing),
                Keyframe(time_s=2.0, prop="scale", value=2.0, easing=easing),
            ]
            mid_v = evaluate_keyframes({"keyframes": kfs}, 1.0)["scale"]
            if easing == "ease_in":
                assert math.isclose(mid_v, 1.25, abs_tol=1e-4)
            elif easing == "ease_out":
                assert math.isclose(mid_v, 1.75, abs_tol=1e-4)
            else:
                assert math.isclose(mid_v, 1.5, abs_tol=1e-4)

        # Place base clip on V1 and overlay clip on V2
        c1 = store.add_clip("v1", a_vid.id, start_s=0.0, duration_s=2.0)
        c2 = store.add_clip("v2", a_png.id, start_s=0.0, duration_s=2.0)

        # All 6 blend modes
        for mode in ("normal", "screen", "multiply", "overlay", "lighten", "darken"):
            store.update_clip(c2.id, push_undo=False, transform={"blend_mode": mode, "opacity": 0.75})
            out = comp.render_frame(store.project, store.vault, time_s=1.0, out_w=320, out_h=180)
            assert out.shape == (180, 320, 3) and out.dtype == np.uint8

        # All 6 transitions
        for trans in ("cut", "cross_dissolve", "dip_to_black", "wipe_left", "wipe_right", "slide_left"):
            store.update_clip(
                c1.id,
                push_undo=False,
                transition_in=trans,
                transition_in_s=0.5,
                transition_out=trans,
                transition_out_s=0.5,
            )
            f_in = comp.render_frame(store.project, store.vault, time_s=0.25, out_w=320, out_h=180)
            f_out = comp.render_frame(store.project, store.vault, time_s=1.75, out_w=320, out_h=180)
            assert f_in.shape == (180, 320, 3) and f_out.shape == (180, 320, 3)

        # Titles + all 3 audio-reactive HUD styles
        store.add_title("TEST HUD TITLE", subtitle="Subtitle Line", start_s=0.0, duration_s=2.0)
        base_no_hud = comp.render_frame(store.project, store.vault, time_s=1.0, out_w=320, out_h=180)

        fake_snap = {
            "rms": 0.45,
            "peak": 0.82,
            "bass": 0.7,
            "mid": 0.55,
            "treble": 0.4,
            "bands_32": [0.2 + 0.6 * ((i % 7) / 6.0) for i in range(32)],
        }
        for style in ("spectrum_bars", "waveform_ribbon", "radial_vu"):
            store.update_audio_reactive(push_undo=False, enabled=True, style=style, sensitivity=1.2, opacity=0.85)
            with_hud = comp.render_frame(
                store.project,
                store.vault,
                time_s=1.0,
                out_w=320,
                out_h=180,
                reactive_snapshot=fake_snap,
            )
            assert with_hud.shape == (180, 320, 3)
            assert not np.array_equal(with_hud, base_no_hud)
    finally:
        decoder.close()
        store.close()


def test_video_scopes_rgb_parade_luma_waveform_and_histogram() -> None:
    # Synthetic color bars image
    frame = np.zeros((180, 320, 3), dtype=np.uint8)
    frame[:, :106] = (230, 40, 40)
    frame[:, 106:212] = (40, 230, 80)
    frame[:, 212:] = (40, 90, 240)

    parade = render_rgb_parade(frame, width=360, height=180)
    luma = render_luma_waveform(frame, width=360, height=180)
    hist = render_histogram(frame, width=360, height=180)

    for scope in (parade, luma, hist):
        assert scope.shape == (180, 360, 3)
        assert scope.dtype == np.uint8
        assert scope.flags["C_CONTIGUOUS"]
        # Scope must actually contain bright trace pixels well above dark background
        assert int(scope.max()) > 160

    # Empty/None input still yields clean graticule canvas without crashing
    empty_parade = render_rgb_parade(None, width=240, height=120)
    assert empty_parade.shape == (120, 240, 3)


def test_unified_exporter_mp4_webm_wav_stems_loop_json_csv_pitch_descript(tmp_path: Path) -> None:
    store = StudioStore(data_dir=tmp_path / "export_vault")
    mixer = UnifiedAudioEngine(store, auto_start=False)
    radio = RadioEngine(store, mixer)
    decoder = FrameDecoder()
    comp = VideoCompositor(decoder)
    exporter = UnifiedExporter(compositor=comp, audio_engine=mixer)
    try:
        store.project.name = "VTX Export Verification"
        store.project.width = 320
        store.project.height = 180
        store.project.fps = 15.0
        store.project.loop_in_s = 0.0
        store.project.loop_out_s = 1.0
        store.project.prompt_notes = "Verify unified video+audio muxing."

        # Vault real SMPTE video + loud 440 Hz stereo audio track
        mp4_src = generate_test_card_video(tmp_path / "src_card.mp4", duration_s=1.0, width=320, height=180, fps=15)
        a_vid = store.import_media_file(mp4_src, source="testcard")

        t = np.arange(SAMPLE_RATE, dtype=np.float32) / float(SAMPLE_RATE)
        tone = (0.4 * np.sin(2.0 * math.pi * 440.0 * t)).astype(np.float32)
        a_aud = store.import_audio_array(np.column_stack((tone, tone)), SAMPLE_RATE, name="Lead440", source="upload")

        store.add_clip("v1", a_vid.id, start_s=0.0, duration_s=1.0, grade=VideoGrade(look="amber"))
        store.add_clip("a1", a_aud.id, start_s=0.0, duration_s=1.0)
        store.add_title("EXPORT CHECK", subtitle="48 kHz + H.264", start_s=0.0, duration_s=1.0)
        store.update_audio_reactive(enabled=True, style="spectrum_bars")
        store.add_cue_marker(0.5, label="Midpoint Cue")

        out_dir = tmp_path / "exports"

        # 1. Real FFmpeg MP4 export -> ffprobe verifies valid video + 48 kHz non-silent audio
        mp4_out = exporter.export_video(store.project, store.vault, out_dir / "master.mp4", format="mp4", width=320, height=180, fps=15)
        assert mp4_out.is_file() and mp4_out.stat().st_size > 1000
        info_mp4 = _probe_streams(mp4_out)
        v_streams = [s for s in info_mp4["streams"] if s["codec_type"] == "video"]
        a_streams = [s for s in info_mp4["streams"] if s["codec_type"] == "audio"]
        assert len(v_streams) == 1 and int(v_streams[0]["width"]) == 320
        assert len(a_streams) == 1 and int(a_streams[0]["sample_rate"]) == 48000

        # Decode exported MP4 audio to verify it is genuinely non-silent!
        from vtx_studio.core.ffmpeg_utils import decode_audio_pcm
        mp4_pcm, mp4_sr = decode_audio_pcm(mp4_out, target_sr=48000)
        assert mp4_sr == 48000 and mp4_pcm.shape[0] > 20000
        assert float(np.max(np.abs(mp4_pcm))) > 0.05

        # 2. Real FFmpeg WebM export -> ffprobe verifies valid video + 48 kHz audio
        webm_out = exporter.export_video(store.project, store.vault, out_dir / "master.webm", format="webm", width=320, height=180, fps=15)
        assert webm_out.is_file() and webm_out.stat().st_size > 1000
        info_webm = _probe_streams(webm_out)
        assert any(s["codec_type"] == "video" for s in info_webm["streams"])
        assert any(s["codec_type"] == "audio" and int(s["sample_rate"]) == 48000 for s in info_webm["streams"])

        # 3. Master WAV in 16-bit, 24-bit, and 32-bit float
        for bits, expected_sub in ((16, "PCM_16"), (24, "PCM_24"), (32, "FLOAT")):
            wav_p = exporter.export_master_wav(store.project, store.vault, out_dir / f"master_{bits}.wav", bit_depth=bits)
            assert wav_p.is_file()
            si = sf.info(str(wav_p))
            assert si.samplerate == 48000 and si.channels == 2 and si.subtype == expected_sub

        # 4. Stems ZIP
        stems_p = exporter.export_stems_zip(store.project, store.vault, out_dir / "stems.zip", bit_depth=24)
        with zipfile.ZipFile(stems_p, "r") as zf:
            assert any("Master.wav" in n for n in zf.namelist())
            assert len(zf.namelist()) >= 2

        # 5. Seamless Loop WAV
        loop_p = exporter.export_seamless_loop(store.project, store.vault, out_dir / "loop.wav", bit_depth=24)
        assert loop_p.is_file() and sf.info(str(loop_p)).frames == SAMPLE_RATE

        # 6. Project JSON
        json_p = exporter.export_project_json(store.project, out_dir / "project.json")
        parsed = json.loads(json_p.read_text(encoding="utf-8"))
        assert parsed["format"] == "vtx-studio" and parsed["project"]["name"] == "VTX Export Verification"

        # 7. Cue Sheet CSV (UTF-8 BOM + header + entries)
        csv_p = exporter.export_cue_sheet_csv(store.project, out_dir / "cues.csv", vault=store.vault)
        raw_csv = csv_p.read_bytes()
        assert raw_csv.startswith(b"\xef\xbb\xbf")
        rows = list(csv.reader(io.StringIO(raw_csv.decode("utf-8-sig"))))
        assert rows[0][0] == "Type"
        assert any(r[0] == "Cue" and "Midpoint Cue" in r for r in rows[1:])
        assert any(r[0] == "Clip" for r in rows[1:])

        # 8. Pitch Report JSON (detects ~440 Hz on Lead440)
        pitch_p = exporter.export_pitch_report_json(store.project, store.vault, out_dir / "pitch.json")
        pitch_doc = json.loads(pitch_p.read_text(encoding="utf-8"))
        assert pitch_doc["format"] == "vtx-pitch-report"
        assert len(pitch_doc["clips"]) >= 1
        lead_rep = next(c for c in pitch_doc["clips"] if "Lead440" in c["clip_name"])
        assert lead_rep["median_hz"] is not None and abs(lead_rep["median_hz"] - 440.0) < 10.0

        # 9. Descript Editing Brief
        desc_p = exporter.export_descript_handoff(store.project, store.vault, out_dir / "descript.txt")
        desc_txt = desc_p.read_text(encoding="utf-8")
        assert "VTX Producer editing brief" in desc_txt
        assert "VTX Export Verification" in desc_txt
        assert "Midpoint Cue" in desc_txt
    finally:
        decoder.close()
        mixer.close()
        store.close()
