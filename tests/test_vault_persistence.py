"""Persistence, MediaVault deduplication, zero-forgotten-tracks, Undo/Redo, Save Points & Legacy JSON tests."""

from __future__ import annotations

import math
import subprocess
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from PIL import Image

from vtx_studio.core.ffmpeg_utils import find_ffmpeg, subprocess_creation_flags
from vtx_studio.core.models import Keyframe, VideoGrade, VideoTransform
from vtx_studio.core.state_bus import StudioStore
from vtx_studio.core.vault import MediaVault
from vtx_studio.video.decoder import generate_test_card_video


def _make_wav(path: Path, freq_hz: float = 440.0, duration_s: float = 1.0, sr: int = 48000) -> Path:
    t = np.arange(int(sr * duration_s), dtype=np.float32) / float(sr)
    wave = (0.35 * np.sin(2.0 * math.pi * freq_hz * t)).astype(np.float32)
    stereo = np.column_stack((wave, wave * 0.85))
    sf.write(str(path), stereo, sr, subtype="PCM_16")
    return path


def _make_mp3(wav_path: Path, mp3_path: Path) -> Path:
    ffmpeg = find_ffmpeg()
    res = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-i",
            str(wav_path),
            "-c:a",
            "libmp3lame",
            "-b:a",
            "128k",
            str(mp3_path),
        ],
        capture_output=True,
        timeout=30,
        creationflags=subprocess_creation_flags(),
    )
    assert res.returncode == 0, f"FFmpeg MP3 encode failed: {res.stderr.decode('utf-8', 'replace')}"
    assert mp3_path.is_file() and mp3_path.stat().st_size > 0
    return mp3_path


def _make_png(path: Path, size: tuple[int, int] = (320, 180)) -> Path:
    img = Image.new("RGBA", size, (18, 28, 36, 255))
    for x in range(40, 280):
        for y in range(40, 140):
            img.putpixel((x, y), (56, 217, 192, 220))
    img.save(path, format="PNG")
    return path


def test_vault_import_dedup_and_derived_caches(tmp_path: Path) -> None:
    src_dir = tmp_path / "sources"
    src_dir.mkdir()
    data_dir = tmp_path / "vault_data"

    wav_src = _make_wav(src_dir / "voice_take.wav", freq_hz=440.0, duration_s=1.0)
    mp3_src = _make_mp3(wav_src, src_dir / "radio_track.mp3")
    mp4_src = generate_test_card_video(src_dir / "smpte_clip.mp4", duration_s=1.2, width=320, height=180, fps=24)
    png_src = _make_png(src_dir / "overlay_badge.png")

    vault = MediaVault(data_dir=data_dir)
    try:
        a_wav = vault.import_file(wav_src, source="upload", tags=["dialogue"])
        a_mp3 = vault.import_file(mp3_src, source="upload", tags=["radio"])
        a_mp4 = vault.import_file(mp4_src, source="upload", tags=["video"])
        a_png = vault.import_file(png_src, source="upload", tags=["graphic"])

        # Physical copies in media_vault/
        for asset in (a_wav, a_mp3, a_mp4, a_png):
            vp = Path(asset.vault_path)
            assert vp.is_file()
            assert vp.parent == vault.media_dir
            assert asset.sha256 in vp.name
            assert asset.size_bytes == vp.stat().st_size

        # Kinds & stream metadata
        assert a_wav.kind == "audio" and a_wav.has_audio and a_wav.duration > 0.9
        assert a_mp3.kind == "audio" and a_mp3.has_audio and a_mp3.duration > 0.9
        assert a_mp4.kind == "video" and a_mp4.has_video and a_mp4.has_audio
        assert a_mp4.width == 320 and a_mp4.height == 180
        assert a_png.kind == "image" and a_png.has_video and not a_png.has_audio

        # Cached waveform peaks for audio & video-with-audio
        for asset in (a_wav, a_mp3, a_mp4):
            assert asset.peaks_path and Path(asset.peaks_path).is_file()
            peaks = vault.get_peaks(asset.id, bins=128)
            assert len(peaks) == 128
            assert max(peaks) > 0.01

        # Cached PNG thumbnails for video & image
        for asset in (a_mp4, a_png):
            assert asset.thumbnail_path and Path(asset.thumbnail_path).is_file()
            with Image.open(asset.thumbnail_path) as thumb:
                assert thumb.width > 0 and thumb.height > 0

        # SHA-256 deduplication: copying identical bytes to a second filename returns the SAME asset ID
        wav_clone = src_dir / "voice_take_duplicate.wav"
        wav_clone.write_bytes(wav_src.read_bytes())
        a_wav_dup = vault.import_file(wav_clone, source="upload", tags=["extra_tag"])
        assert a_wav_dup.id == a_wav.id
        assert a_wav_dup.sha256 == a_wav.sha256
        assert "dialogue" in a_wav_dup.tags and "extra_tag" in a_wav_dup.tags
        assert len(vault.list_assets()) == 4
    finally:
        vault.close()


def test_zero_forgotten_tracks_across_deletions_tabs_and_restart(tmp_path: Path) -> None:
    src_dir = tmp_path / "ephemeral_uploads"
    src_dir.mkdir()
    data_dir = tmp_path / "persistent_studio"

    wav1 = _make_wav(src_dir / "dialogue_a1.wav", freq_hz=330.0, duration_s=1.5)
    wav2 = _make_wav(src_dir / "music_radio.wav", freq_hz=523.25, duration_s=1.5)
    mp4 = generate_test_card_video(src_dir / "scene_v1.mp4", duration_s=1.5, width=320, height=180, fps=24)
    png = _make_png(src_dir / "logo_v2.png")

    store = StudioStore(data_dir=data_dir)
    try:
        # Vault all 4 uploads (add wav2 to Radio playlist)
        a_dlg = store.import_media_file(wav1, source="upload", tags=["voice"])
        a_rad = store.import_media_file(wav2, source="upload", tags=["music"], add_to_radio=True)
        a_vid = store.import_media_file(mp4, source="upload", tags=["broll"])
        a_img = store.import_media_file(png, source="upload", tags=["overlay"])

        # Delete ALL original source files from disk immediately to prove vault independence!
        for orig in (wav1, wav2, mp4, png):
            orig.unlink()
            assert not orig.exists()

        # Place clips with grades, transforms, keyframes, titles, reactive HUD, mix & master settings
        c_vid = store.add_clip(
            "v1",
            a_vid.id,
            start_s=0.0,
            duration_s=1.5,
            grade=VideoGrade(look="amber", exposure=0.35, contrast=0.2, vignette=0.3),
            transform=VideoTransform(scale=1.1, opacity=0.95, blend_mode="normal"),
            keyframes=[Keyframe(time_s=0.0, prop="scale", value=1.0, easing="ease_in_out"), Keyframe(time_s=1.5, prop="scale", value=1.2, easing="ease_out")],
        )
        c_img = store.add_clip("v2", a_img.id, start_s=0.2, duration_s=1.0, transform=VideoTransform(opacity=0.8, blend_mode="screen"))
        c_aud = store.add_clip("a1", a_dlg.id, start_s=0.1, duration_s=1.4, gain_db=-2.5, audio_muted=False)

        ttl = store.add_title("VTX FLIGHT DECK", subtitle="Take 04 — Master", start_s=0.0, duration_s=1.5, accent="#f0a830")
        store.update_audio_reactive(enabled=True, style="radial_vu", sensitivity=1.35, opacity=0.82)
        store.update_strip("a1", fader_db=-3.0, pan=-0.25, eq_low_db=2.0, send_space=0.2)
        store.update_strip("music", fader_db=-4.5, duck_receive=True)
        store.update_master(target_lufs=-14.0, limiter_ceil_db=-0.8, width=1.15, wav_bit_depth=24)
        store.update_radio(preset="Tape", volume=0.72, shuffle=True, params={"drive": 0.28, "hiss": 0.2})
        store.project.prompt_notes = "Keep dialogue crisp above cockpit turbine bed."
        store.commit("Update prompt notes", push_undo=True)

        # Cycle through all 5 tabs & switch selections repeatedly
        for tab in ("edit", "video", "radio", "sound", "mix", "edit", "video"):
            store.set_active_tab(tab)
            store.select_asset(a_rad.id if tab == "radio" else a_vid.id)
            store.select_clip(c_aud.id if tab == "mix" else c_vid.id)
        store.set_active_tab("radio")
        store.select_clip(c_vid.id)
        store.select_asset(a_rad.id)

        project_id = store.project.id
        expected_asset_ids = {a_dlg.id, a_rad.id, a_vid.id, a_img.id}
    finally:
        store.close()

    # Reopen a brand-new StudioStore against the exact same data_dir
    reopened = StudioStore(data_dir=data_dir)
    try:
        assert reopened.project.id == project_id

        # 100% of uploaded tracks & vaulted files survive intact even though originals were deleted
        assets = reopened.vault.list_assets()
        assert {a.id for a in assets} == expected_asset_ids
        for a in assets:
            assert Path(a.vault_path).is_file()

        # Radio playlist & rack settings survived
        assert reopened.project.radio.playlist_asset_ids == [a_rad.id]
        assert reopened.project.radio.preset == "Tape"
        assert math.isclose(reopened.project.radio.volume, 0.72, abs_tol=1e-4)
        assert reopened.project.radio.shuffle is True
        assert math.isclose(reopened.project.radio.params["drive"], 0.28, abs_tol=1e-4)

        # Clips, grades, transforms, keyframes survived
        assert len(reopened.project.clips) == 3
        r_vid = reopened.get_clip(c_vid.id)
        assert r_vid is not None
        assert r_vid.grade.look == "amber"
        assert math.isclose(r_vid.grade.exposure, 0.35, abs_tol=1e-4)
        assert len(r_vid.keyframes) == 2
        assert reopened.get_clip(c_img.id) is not None
        assert reopened.get_clip(c_img.id).transform.blend_mode == "screen"
        assert reopened.get_clip(c_aud.id) is not None
        assert math.isclose(reopened.get_clip(c_aud.id).gain_db, -2.5, abs_tol=1e-4)

        # Titles & audio-reactive HUD config survived
        assert len(reopened.project.titles) == 1
        assert reopened.project.titles[0].id == ttl.id
        assert reopened.project.titles[0].text == "VTX FLIGHT DECK"
        assert reopened.project.audio_reactive.enabled is True
        assert reopened.project.audio_reactive.style == "radial_vu"
        assert math.isclose(reopened.project.audio_reactive.sensitivity, 1.35, abs_tol=1e-4)

        # Mix strips & Master settings survived
        assert math.isclose(reopened.project.strips["a1"].fader_db, -3.0, abs_tol=1e-4)
        assert math.isclose(reopened.project.strips["a1"].pan, -0.25, abs_tol=1e-4)
        assert math.isclose(reopened.project.strips["music"].fader_db, -4.5, abs_tol=1e-4)
        assert math.isclose(reopened.project.master.target_lufs, -14.0, abs_tol=1e-4)
        assert math.isclose(reopened.project.master.limiter_ceil_db, -0.8, abs_tol=1e-4)
        assert math.isclose(reopened.project.master.width, 1.15, abs_tol=1e-4)

        # Active tab, selections & prompt notes survived
        assert reopened.project.active_tab == "radio"
        assert reopened.project.selected_asset_id == a_rad.id
        assert reopened.project.selected_clip_id == c_vid.id
        assert reopened.project.prompt_notes == "Keep dialogue crisp above cockpit turbine bed."
    finally:
        reopened.close()


def test_undo_redo_80_steps_save_points_and_legacy_json_import(tmp_path: Path) -> None:
    store = StudioStore(data_dir=tmp_path / "undo_data", max_undo=80)
    try:
        # Push 90 distinct undoable mutations -> stack caps cleanly at 80 steps
        for i in range(1, 91):
            store.project.bpm = 100.0 + float(i)
            store.commit(f"Set BPM {i}", push_undo=True)

        assert store.project.bpm == 190.0
        undo_count = 0
        while store.undo():
            undo_count += 1
        assert undo_count == 80
        assert store.project.bpm == 110.0

        # Redo all 80 steps back to 190.0
        redo_count = 0
        while store.redo():
            redo_count += 1
        assert redo_count == 80
        assert store.project.bpm == 190.0

        # Save Points create & restore
        store.add_title("Before Checkpoint", start_s=0.0, duration_s=3.0)
        sp = store.create_save_point("Mix V1 Checkpoint")
        sps = store.project_store.list_save_points(store.project.id)
        assert any(item["id"] == sp["id"] and item["label"] == "Mix V1 Checkpoint" for item in sps)

        # Mutate after save point
        store.project.bpm = 142.0
        store.add_title("Temporary Extra Title", start_s=2.0, duration_s=2.0)
        assert len(store.project.titles) == 2

        # Restore save point -> reverts cleanly to snapshot
        assert store.restore_save_point(sp["id"]) is True
        assert store.project.bpm == 190.0
        assert len(store.project.titles) == 1
        assert store.project.titles[0].text == "Before Checkpoint"

        # Legacy VTX Producer JSON import
        legacy_payload = {
            "app": "VTX Producer",
            "name": "Phantom Mission Legacy",
            "prefs": {"shuffle": True, "repeat": "one", "tuneStatic": False, "bypass": False, "lock": False, "bits16": True},
            "rack": {"low": 5, "high": 4, "bass": 3.0, "drive": 0.25, "wobble": 0.15, "rate": 3, "volume": 0.9},
            "mix": {
                "target": -14.0,
                "duck": {"amount": -8.0, "attack": 20, "hold": 200, "release": 400, "music": True},
                "sends": {"room": 2, "time": 5, "fb": 0.4},
                "master": {"trim": 1.0, "ceil": -1.5, "width": 1.1},
                "strips": {
                    "music": {"fader": -3.5, "pan": 0.1, "low": 1.5, "mute": False, "solo": False},
                },
            },
            "arr": {
                "bpm": 128,
                "loop": True,
                "loopA": 2.0,
                "loopB": 10.0,
                "tracks": [
                    {
                        "id": "legacy_a1",
                        "name": "Voice Over",
                        "clips": [{"id": "lc1", "name": "Intro Line", "at": 1.0, "len": 3.5, "gain": -1.0}],
                    }
                ],
                "markers": [{"time_s": 4.0, "label": "Drop"}],
            },
            "notebook": [{"title": "Brief", "text": "Keep engines punchy."}],
        }
        imported = store.import_project_dict(legacy_payload)
        assert imported.name == "Phantom Mission Legacy"
        assert imported.bpm == 128.0
        assert imported.loop_enabled is True
        assert imported.loop_in_s == 2.0 and imported.loop_out_s == 10.0
        assert imported.master.wav_bit_depth == 16
        assert imported.master.target_lufs == -14.0
        assert imported.radio.shuffle is True
        assert imported.radio.repeat == "one"
        assert imported.radio.params["keepPitch"] is False
        assert math.isclose(imported.radio.params["drive"], 0.25, abs_tol=1e-4)
        assert math.isclose(imported.strips["music"].fader_db, -3.5, abs_tol=1e-4)
        assert any(t.id == "legacy_a1" for t in imported.tracks)
        assert any(c.id == "lc1" and math.isclose(c.start_s, 1.0) for c in imported.clips)
        assert "Keep engines punchy." in imported.prompt_notes
    finally:
        store.close()
