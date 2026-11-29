"""Comprehensive tests for DSP primitives, BroadcastMeter, UnifiedAudioEngine, RadioEngine, SoundDesignEngine & MultiTrackRecorder."""

from __future__ import annotations

import io
import math
import time
import zipfile
from pathlib import Path

import numpy as np
import soundfile as sf

from vtx_studio.audio.dsp import (
    SAMPLE_RATE,
    BiquadFilter,
    ConvolverReverb,
    prepare_audio,
)
from vtx_studio.audio.metering import BroadcastMeter
from vtx_studio.audio.mixer import UnifiedAudioEngine
from vtx_studio.audio.radio import RadioEngine
from vtx_studio.audio.recorder import (
    SYNTHETIC_AUDIO_ID,
    SYNTHETIC_VIDEO_ID,
    MultiTrackRecorder,
)
from vtx_studio.audio.sound_design import PROCEDURAL_RECIPES, SoundDesignEngine
from vtx_studio.core.models import DEFAULT_RADIO_PARAMS
from vtx_studio.core.state_bus import StudioStore


def _make_stereo_sine(freq_hz: float = 440.0, duration_s: float = 1.0, amp: float = 0.5, sr: int = SAMPLE_RATE) -> np.ndarray:
    t = np.arange(int(round(duration_s * sr)), dtype=np.float32) / float(sr)
    sig = (amp * np.sin(2.0 * math.pi * freq_hz * t)).astype(np.float32)
    return np.column_stack((sig, sig)).astype(np.float32)


def test_biquad_and_convolver_continuity_across_arbitrary_block_splits() -> None:
    rng = np.random.default_rng(2026)
    signal = rng.uniform(-0.5, 0.5, (5000, 2)).astype(np.float32)
    splits = [17, 113, 256, 509, 1024, 1500, 1581]
    assert sum(splits) == signal.shape[0]

    # Stateful BiquadFilter continuity
    bq_full = BiquadFilter("peaking", freq_hz=1200.0, sr=SAMPLE_RATE, q=1.1, gain_db=6.0)
    ref_bq = bq_full.process(signal)

    bq_blk = BiquadFilter("peaking", freq_hz=1200.0, sr=SAMPLE_RATE, q=1.1, gain_db=6.0)
    chunks_bq = []
    pos = 0
    for sz in splits:
        chunks_bq.append(bq_blk.process(signal[pos : pos + sz]))
        pos += sz
    got_bq = np.vstack(chunks_bq)
    assert np.allclose(ref_bq, got_bq, atol=1e-5)

    # Stateful ConvolverReverb continuity across arbitrary block sizes
    rev_full = ConvolverReverb(sr=SAMPLE_RATE, decay=1.2, damp_hz=4000.0, seed=77)
    ref_rev = rev_full.process(signal)

    rev_blk = ConvolverReverb(sr=SAMPLE_RATE, decay=1.2, damp_hz=4000.0, seed=77)
    chunks_rev = []
    pos = 0
    for sz in splits:
        chunks_rev.append(rev_blk.process(signal[pos : pos + sz]))
        pos += sz
    got_rev = np.vstack(chunks_rev)
    assert np.allclose(ref_rev, got_rev, atol=1e-4)


def test_prepare_audio_extreme_gate_clamping_zero_errors() -> None:
    sig = _make_stereo_sine(440.0, duration_s=0.5, amp=0.35)
    for extreme_gate in (-120.0, -90.0, -2.0, 5.0):
        out = prepare_audio(sig, sr=SAMPLE_RATE, gate_thresh_db=extreme_gate, target_db=-1.0)
        assert out.shape == sig.shape
        assert out.dtype == np.float32
        assert np.all(np.isfinite(out))
        assert float(np.max(np.abs(out))) <= 1.0 + 1e-6


def test_broadcast_meter_lufs_true_peak_clip_correlation_and_spectrum() -> None:
    meter = BroadcastMeter(sr=SAMPLE_RATE, fft_size=4096)

    # 1.2s stereo 1 kHz sine at -12 dBFS (~0.2512 peak)
    amp = 10.0 ** (-12.0 / 20.0)
    tone = _make_stereo_sine(1000.0, duration_s=1.2, amp=amp)
    for pos in range(0, tone.shape[0], 1024):
        meter.process(tone[pos : pos + 1024])

    snap = meter.get_reactive_snapshot()
    # ITU-R BS.1770 1 kHz stereo sine at -12 dBFS -> ~ -12.7..-10.5 LUFS (K-weighting + 2ch sum)
    assert -15.0 < snap["lufs_m"] < -8.0
    assert -15.0 < snap["lufs_s"] < -8.0
    assert -15.0 < snap["lufs_i"] < -8.0
    assert -13.0 < snap["true_peak_db"] < -11.0
    assert snap["clip"] is False
    assert snap["correlation"] > 0.95
    assert len(snap["bands_64"]) == 64
    assert len(snap["bands_32"]) == 32
    assert len(snap["bands_14"]) == 14
    assert snap["mid"] > snap["bass"]

    # Out-of-phase signal drives phase correlation negative
    inv = np.column_stack((tone[:, 0], -tone[:, 0])).astype(np.float32)
    for pos in range(0, inv.shape[0], 1024):
        meter.process(inv[pos : pos + 1024])
    assert meter.get_reactive_snapshot()["correlation"] < -0.5

    # Clip LED latch and explicit clear
    hot = _make_stereo_sine(440.0, duration_s=0.1, amp=1.05)
    meter.process(hot)
    assert meter.get_reactive_snapshot()["clip"] is True
    meter.clear_clip()
    assert meter.get_reactive_snapshot()["clip"] is False


def test_unified_audio_engine_offline_stems_loop_and_panic(tmp_path: Path) -> None:
    store = StudioStore(data_dir=tmp_path / "mixer_vault")
    engine = UnifiedAudioEngine(store, auto_start=False)
    try:
        a1 = store.import_audio_array(_make_stereo_sine(440.0, 1.0, 0.35), SAMPLE_RATE, name="ToneA1", source="upload")
        a2 = store.import_audio_array(_make_stereo_sine(660.0, 1.0, 0.25), SAMPLE_RATE, name="ToneA2", source="upload")
        store.add_clip("a1", a1.id, start_s=0.0, duration_s=1.0)
        store.add_clip("a2", a2.id, start_s=0.0, duration_s=1.0)

        # Offline render
        rendered = engine.render_offline(duration_s=1.2, tail_s=0.0)
        assert rendered.shape == (int(round(1.2 * SAMPLE_RATE)), 2)
        assert float(np.max(np.abs(rendered))) > 0.1

        # Stems ZIP contains Master + per-track WAV stems
        zbytes = engine.render_stems_zip(bit_depth=24)
        with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
            names = zf.namelist()
            assert any("00_Master.wav" in n for n in names)
            assert len(names) >= 3
            for n in names:
                assert zf.read(n)[:4] == b"RIFF"

        # Seamless loop WAV
        loop_bytes = engine.render_seamless_loop_wav(loop_in_s=0.0, loop_out_s=1.0, bit_depth=16)
        assert loop_bytes[:4] == b"RIFF"
        data, sr = sf.read(io.BytesIO(loop_bytes), dtype="float32")
        assert sr == SAMPLE_RATE
        assert data.shape[0] == SAMPLE_RATE

        # Panic stops playback & clears active one-shots
        engine.play(from_s=0.0)
        engine.queue_oneshot("sfx", _make_stereo_sine(880.0, 0.5, 0.3))
        assert engine.playing is True
        engine.panic()
        assert engine.playing is False
        blk = engine._render_realtime_block(512)
        assert float(np.max(np.abs(blk))) < 1e-4
    finally:
        engine.close()
        store.close()


def test_radio_engine_independent_transport_presets_rack_bypass_and_vault_render(tmp_path: Path) -> None:
    store = StudioStore(data_dir=tmp_path / "radio_vault")
    mixer = UnifiedAudioEngine(store, auto_start=False)
    radio = RadioEngine(store, mixer)
    try:
        # Import two audio files into Radio playlist
        f1 = tmp_path / "song1.wav"
        f2 = tmp_path / "song2.wav"
        sf.write(str(f1), _make_stereo_sine(330.0, 0.8, 0.4), SAMPLE_RATE)
        sf.write(str(f2), _make_stereo_sine(554.37, 0.8, 0.4), SAMPLE_RATE)
        added = radio.import_files([f1, f2])
        assert len(added) == 2

        # Independent transport: Radio playing while Timeline paused
        assert mixer.playing is False
        radio.play()
        assert radio.playing is True
        assert mixer.playing is False
        blk_radio = radio._render_block(1024, SAMPLE_RATE)
        assert float(np.max(np.abs(blk_radio))) > 0.05

        # Timeline playing while Radio paused (zero hijacked transport!)
        radio.pause()
        mixer.play(from_s=0.0)
        assert mixer.playing is True
        assert radio.playing is False
        mixer.pause()
        assert mixer.playing is False

        # All 9 Radio Character Rack presets exist and apply cleanly
        assert len(radio.presets) == 9
        for preset_name in list(radio.presets.keys()):
            vals = radio.apply_preset(preset_name)
            assert isinstance(vals, dict)
            assert store.project.radio.preset == preset_name
            out = radio.render_offline_track(apply_rack=True, max_duration_s=0.3)
            assert out.shape[0] > 0 and np.all(np.isfinite(out))

        # All 18 Character Rack parameters can be configured & processed
        assert len(DEFAULT_RADIO_PARAMS) == 18
        test_params = {
            "hp": 180.0,
            "lp": 5500.0,
            "bass": 3.0,
            "mid": -2.0,
            "midFreq": 1400.0,
            "treble": 2.5,
            "drive": 0.4,
            "driveMix": 0.7,
            "wobble": 0.3,
            "wobbleRate": 4.0,
            "width": 0.5,
            "pan": -0.2,
            "echo": 0.25,
            "echoTime": 0.18,
            "space": 0.3,
            "hiss": 0.15,
            "speed": 1.15,
            "keepPitch": True,
        }
        assert set(test_params.keys()) == set(DEFAULT_RADIO_PARAMS.keys())
        for k, v in test_params.items():
            radio.set_param(k, v)
            assert store.project.radio.params[k] == v

        # A/B Rack Bypass alters signal cleanly
        radio.set_param("speed", 1.0)
        wet = radio.render_offline_track(apply_rack=True, max_duration_s=0.4)
        dry = radio.render_offline_track(apply_rack=False, max_duration_s=0.4)
        min_n = min(wet.shape[0], dry.shape[0])
        assert not np.allclose(wet[:min_n], dry[:min_n], atol=1e-3)

        radio.set_bypass(True)
        assert store.project.radio.rack_bypass is True
        radio.set_bypass(False)

        # Render current Radio track with rack directly to MediaVault
        vaulted = radio.render_current_to_vault(apply_rack=True)
        assert vaulted.source == "radio"
        assert vaulted.sample_rate == SAMPLE_RATE
        assert Path(vaulted.vault_path).is_file()
        assert store.vault.get_asset(vaulted.id) is not None
    finally:
        mixer.close()
        store.close()


def test_sound_design_17_generators_vehicle_scene_and_takes_loop_invariant(tmp_path: Path) -> None:
    store = StudioStore(data_dir=tmp_path / "sd_vault")
    mixer = UnifiedAudioEngine(store, auto_start=False)
    sd_eng = SoundDesignEngine(store, mixer)
    try:
        # 1. All 17 procedural generators synthesize valid stereo 48 kHz audio
        presets = sd_eng.list_presets()
        assert len(presets) == 17
        assert len(PROCEDURAL_RECIPES) == 17
        for rec in presets:
            pcm = sd_eng.generate_sound(rec["id"], duration_s=0.35, intensity=0.7, tone=0.5, seed=1234)
            assert pcm.ndim == 2 and pcm.shape[1] == 2
            assert pcm.shape[0] == int(round(0.35 * SAMPLE_RATE))
            assert np.all(np.isfinite(pcm))
            assert float(np.max(np.abs(pcm))) > 0.01

        synth_asset = sd_eng.bounce_to_vault("stone-steps", duration_s=0.5, seed=42)
        assert synth_asset.source == "synth" and synth_asset.sample_rate == SAMPLE_RATE

        # 2. Phantom A10-D 12-part Vehicle Designer + 10 Hz FLIGHT telemetry bounce at 48 kHz
        parts = sd_eng.get_vehicle_parts()
        assert len(parts) == 12
        for part in parts:
            p_pcm = sd_eng.synthesize_vehicle_part(part["id"], duration_s=0.3, apply_echo=False)
            assert p_pcm.ndim == 2 and p_pcm.shape[1] == 2 and p_pcm.shape[0] > 0
            assert float(np.max(np.abs(p_pcm))) > 1e-4

        flight_clips = sd_eng.get_flight_clips()
        assert len(flight_clips) >= 1
        flight_asset = sd_eng.bounce_vehicle_to_vault(flight_clip=flight_clips[0], duration_s=1.5)
        assert flight_asset.source == "vehicle"
        assert flight_asset.sample_rate == SAMPLE_RATE
        assert Path(flight_asset.vault_path).is_file()

        # 3. Scene Ambience Builder bounce
        sd_eng.add_scene_layer(synth_asset.id, mode="loop", level_db=-4.0)
        sd_eng.add_scene_layer(synth_asset.id, mode="random", level_db=-6.0, gap_min_s=0.3, gap_max_s=0.6)
        scene_asset = sd_eng.bounce_scene_to_vault(duration_s=1.2, name="Hangar Test")
        assert scene_asset.source == "scene"
        assert scene_asset.sample_rate == SAMPLE_RATE
        assert Path(scene_asset.vault_path).is_file()

        # 4. Takes Lab strict [loop_in, loop_out] playhead invariant
        take_pcm = _make_stereo_sine(440.0, duration_s=2.0, amp=0.4)
        take_asset = store.import_audio_array(take_pcm, SAMPLE_RATE, name="VocalTake", source="take")
        loop_in_s, loop_out_s = 0.4, 0.9
        assert sd_eng.play_take(take_asset.id, in_s=0.0, out_s=2.0, loop=True, loop_in_s=loop_in_s, loop_out_s=loop_out_s) is True

        # Render many blocks (well past loop_out_s and total duration) and verify playhead NEVER escapes [loop_in, loop_out]
        for _ in range(150):
            blk = sd_eng._render_take_block(1024, SAMPLE_RATE)
            assert blk.shape == (1024, 2)
            ph = sd_eng.get_take_playhead_s()
            assert loop_in_s - 1e-4 <= ph <= loop_out_s + 1e-4, f"Playhead {ph} escaped [{loop_in_s}, {loop_out_s}]"

        sd_eng.stop_take()
    finally:
        mixer.close()
        store.close()


def test_multitrack_recorder_simultaneous_audio_and_video_commit(tmp_path: Path) -> None:
    store = StudioStore(data_dir=tmp_path / "rec_vault")
    mixer = UnifiedAudioEngine(store, auto_start=False)
    radio = RadioEngine(store, mixer)
    recorder = MultiTrackRecorder(store, mixer, radio_engine=radio)
    try:
        # Arm both Audio track A1 (Synthetic Test Tone) and Video track V1 (Synthetic SMPTE Test Card)
        store.update_track("a1", record_armed=True, input_device=SYNTHETIC_AUDIO_ID)
        store.update_track("v1", record_armed=True, input_device=SYNTHETIC_VIDEO_ID)

        punch_in = 2.5
        info = recorder.start_recording(punch_in_s=punch_in, count_in_beats=0, play_timeline=False)
        assert info["recording"] is True
        assert "a1" in info["armed_audio_ids"]
        assert "v1" in info["armed_video_ids"]

        time.sleep(0.45)
        mon = recorder.get_live_monitor()
        assert mon["recording"] is True
        assert mon["peak_db"] > -40.0

        committed = recorder.stop_recording()
        assert recorder.recording is False
        assert len(committed) == 2

        by_track = {item["track_id"]: item for item in committed}
        assert "a1" in by_track and "v1" in by_track

        # Verify permanent MediaVault commits & exact punch_in_s timeline placement
        aud_item = by_track["a1"]
        vid_item = by_track["v1"]
        assert Path(aud_item["asset"].vault_path).is_file()
        assert Path(vid_item["asset"].vault_path).is_file()
        assert store.vault.get_asset(aud_item["asset"].id) is not None
        assert store.vault.get_asset(vid_item["asset"].id) is not None
        assert aud_item["asset"].kind == "audio"
        assert vid_item["asset"].kind == "video"

        aud_clip = store.get_clip(aud_item["clip"].id)
        vid_clip = store.get_clip(vid_item["clip"].id)
        assert aud_clip is not None and math.isclose(aud_clip.start_s, punch_in, abs_tol=1e-4)
        assert vid_clip is not None and math.isclose(vid_clip.start_s, punch_in, abs_tol=1e-4)
    finally:
        mixer.close()
        store.close()
