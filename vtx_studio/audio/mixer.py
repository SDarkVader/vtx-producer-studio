"""Unified real-time WASAPI and identical offline multi-track audio mixer.

Provides:
- `ChannelStrip`: Trim -> Cockpit LP -> HP -> 3-band EQ -> Compressor (auto-makeup cancel)
  -> Makeup -> Duck gain -> dB-taper Fader -> Constant-Power Pan -> Space & Echo Sends.
- `MasterBus`: Sum + Idle-Bypassed Sends -> Trim -> 4-band EQ -> Glue Compressor + Makeup
  -> M/S Width -> Optional Target LUFS Loudness Match -> Brickwall Limiter -> Hard Clipper
  -> `BroadcastMeter`.
- `UnifiedAudioEngine`: Single 48 kHz stereo `sounddevice.OutputStream` (WASAPI with
  automatic headless/no-device fallback) with reactive `StudioStore` subscriptions, lock-free
  background clip preparation, true FIFO ring monitor buffer, automatic live & offline
  sidechain ducking, exact A/V sync math, and identical block-by-block Offline Rendering,
  Stems ZIP, isolated Radio offline render, and Seamless Loop export.
"""

from __future__ import annotations

import math
import re
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable

import numpy as np
from scipy.signal import lfilter

from vtx_studio.audio.dsp import (
    SAMPLE_RATE,
    BiquadFilter,
    BrickwallLimiter,
    Compressor,
    ConvolverReverb,
    StereoEcho,
    apply_foley_fx,
    clamp,
    constant_power_pan,
    db_to_lin,
    encode_wav_bytes,
    ensure_stereo_f32,
    hard_clip,
    lin_to_db,
    make_zip_bytes,
    ms_width,
    pitch_shift_preserve_duration,
    resample_stereo,
)
from vtx_studio.audio.metering import BroadcastMeter, _energy_to_lufs, _k_weighting_coeffs

try:
    import sounddevice as sd
except Exception:  # pragma: no cover - optional headless fallback
    sd = None

try:
    from vtx_studio.core.ffmpeg_utils import decode_audio_pcm
except Exception:  # pragma: no cover
    decode_audio_pcm = None

FIXED_STRIP_IDS = ("music", "veh", "sfx", "amb")
_SILENCE_THRESH = 1e-5  # -100 dBFS
_DUCK_KEY_THRESH_DB = -30.0


def _get_attr(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _safe_filename(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (text or "track").strip()).strip("_")
    return cleaned[:48] or "track"


def _resample_rate(stereo: np.ndarray, rate: float) -> np.ndarray:
    """Resample stereo float32 buffer by playback speed ratio `rate`."""
    return resample_stereo(stereo, rate)


class _StereoRingBuffer:
    """Lock-protected stereo float32 FIFO ring buffer for glitch-free input monitoring."""

    def __init__(self, capacity: int = SAMPLE_RATE, max_buffered: int = int(SAMPLE_RATE * 0.25)) -> None:
        self._cap = max(2048, int(capacity))
        self._max_buffered = min(self._cap - 1, max(1024, int(max_buffered)))
        self._buf = np.zeros((self._cap, 2), dtype=np.float32)
        self._r = 0
        self._w = 0
        self._count = 0
        self._lock = threading.Lock()

    def clear(self) -> None:
        with self._lock:
            self._r = 0
            self._w = 0
            self._count = 0

    def available(self) -> int:
        with self._lock:
            return self._count

    def write(self, stereo: np.ndarray, gain: float = 1.0) -> None:
        x = ensure_stereo_f32(stereo)
        n = x.shape[0]
        if n == 0:
            return
        if abs(gain - 1.0) > 1e-4:
            x = x * np.float32(gain)
        with self._lock:
            if n >= self._max_buffered:
                x = x[-self._max_buffered :]
                n = x.shape[0]
                self._r = 0
                self._w = 0
                self._count = 0
            elif self._count + n > self._max_buffered:
                drop = (self._count + n) - self._max_buffered
                self._r = (self._r + drop) % self._cap
                self._count -= drop

            first = min(n, self._cap - self._w)
            self._buf[self._w : self._w + first] = x[:first]
            rem = n - first
            if rem > 0:
                self._buf[:rem] = x[first:]
            self._w = (self._w + n) % self._cap
            self._count += n

    def read(self, frames: int) -> np.ndarray:
        out = np.zeros((frames, 2), dtype=np.float32)
        if frames <= 0:
            return out
        with self._lock:
            take = min(frames, self._count)
            if take <= 0:
                return out
            first = min(take, self._cap - self._r)
            out[:first] = self._buf[self._r : self._r + first]
            rem = take - first
            if rem > 0:
                out[first:take] = self._buf[:rem]
            self._r = (self._r + take) % self._cap
            self._count -= take
        return out


class ChannelStrip:
    """Stateful studio channel strip used identically in live playback and offline renders."""

    def __init__(self, strip_id: str, name: str = "", sr: int = SAMPLE_RATE) -> None:
        self.id = str(strip_id)
        self.name = name or self.id
        self.sr = int(sr)

        self.cockpit_lp = BiquadFilter("lowpass", 20000.0, sr=self.sr, q=0.707)
        self.hp = BiquadFilter("highpass", 20.0, sr=self.sr, q=0.707)
        self.eq_low = BiquadFilter("lowshelf", 120.0, sr=self.sr, q=0.707, gain_db=0.0)
        self.eq_mid = BiquadFilter("peaking", 1000.0, sr=self.sr, q=1.0, gain_db=0.0)
        self.eq_high = BiquadFilter("highshelf", 6000.0, sr=self.sr, q=0.707, gain_db=0.0)
        self.comp = Compressor(
            sr=self.sr,
            threshold_db=-18.0,
            ratio=1.0,
            attack_s=0.01,
            release_s=0.12,
            auto_cancel=True,
        )

        # Strip parameters
        self.trim_db: float = 0.0
        self.cockpit_enabled: bool = False
        self.makeup_db: float = 0.0
        self.fader_db: float = 0.0
        self.pan: float = 0.0
        self.send_space: float = 0.0
        self.send_echo: float = 0.0
        self.mute: bool = False
        self.solo: bool = False
        self.duck_receive: bool = False

        # Metering state
        self.rms_db: float = -120.0
        self.peak_db: float = -120.0
        self.peak_hold_db: float = -120.0
        self._hold_timer: float = 0.0
        self.gr_db: float = 0.0

    def reset(self) -> None:
        self.cockpit_lp.reset()
        self.hp.reset()
        self.eq_low.reset()
        self.eq_mid.reset()
        self.eq_high.reset()
        self.comp.reset()
        self.rms_db = -120.0
        self.peak_db = -120.0
        self.peak_hold_db = -120.0
        self._hold_timer = 0.0
        self.gr_db = 0.0

    def apply_state(self, state: Any, global_cockpit_lp: bool = False) -> None:
        if state is None:
            return
        self.name = str(_get_attr(state, "name", self.name) or self.name)
        self.trim_db = float(_get_attr(state, "trim_db", 0.0))
        # Only honor explicit StripState.cockpit_lp, or vehicle macro on the `veh` strip itself
        cockpit = bool(_get_attr(state, "cockpit_lp", False)) or (
            global_cockpit_lp and self.id == "veh"
        )
        self.cockpit_enabled = cockpit
        self.cockpit_lp.update(freq_hz=1400.0 if cockpit else 20000.0)
        self.hp.update(freq_hz=float(_get_attr(state, "hp_hz", 20.0)))
        self.eq_low.update(gain_db=float(_get_attr(state, "eq_low_db", 0.0)))
        self.eq_mid.update(
            freq_hz=float(_get_attr(state, "eq_mid_hz", 1000.0)),
            gain_db=float(_get_attr(state, "eq_mid_db", 0.0)),
        )
        self.eq_high.update(gain_db=float(_get_attr(state, "eq_high_db", 0.0)))
        self.comp.update(
            threshold_db=float(_get_attr(state, "comp_thresh", -18.0)),
            ratio=float(_get_attr(state, "comp_ratio", 3.0)),
            attack_s=float(_get_attr(state, "comp_attack", 0.01)),
            release_s=float(_get_attr(state, "comp_release", 0.12)),
        )
        self.makeup_db = float(_get_attr(state, "makeup_db", 0.0))
        self.fader_db = float(_get_attr(state, "fader_db", 0.0))
        self.pan = float(clamp(_get_attr(state, "pan", 0.0), -1.0, 1.0))
        self.send_space = float(clamp(_get_attr(state, "send_space", 0.0), 0.0, 1.0))
        self.send_echo = float(clamp(_get_attr(state, "send_echo", 0.0), 0.0, 1.0))
        self.mute = bool(_get_attr(state, "mute", False))
        self.solo = bool(_get_attr(state, "solo", False))
        self.duck_receive = bool(_get_attr(state, "duck_receive", False))

    def process(
        self,
        stereo: np.ndarray,
        any_solo: bool = False,
        duck_gain: float = 1.0,
        track_muted: bool = False,
        force_audible: bool = False,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Process one stereo block. Returns `(main_out, space_send, echo_send)`."""
        x = ensure_stereo_f32(stereo)
        n = x.shape[0]
        if n == 0:
            z = np.zeros((0, 2), dtype=np.float32)
            return z, z, z

        dt = n / float(self.sr)
        audible = force_audible or (not self.mute and not track_muted and (not any_solo or self.solo))

        # Fast-path silence check when input is silent or strip is muted
        in_peak = float(np.max(np.abs(x)))
        if (in_peak < 1e-8 or not audible or self.fader_db <= -59.9) and self.rms_db < -115.0:
            self.gr_db = 0.0
            self.rms_db = max(-120.0, self.rms_db - 24.0 * dt)
            self.peak_db = max(-120.0, self.peak_db - 30.0 * dt)
            self._hold_timer += dt
            if self._hold_timer > 1.2:
                self.peak_hold_db = max(-120.0, self.peak_hold_db - 14.0 * dt)
            z = np.zeros((n, 2), dtype=np.float32)
            return z, z, z

        # 1. Trim
        y = x * np.float32(db_to_lin(self.trim_db)) if abs(self.trim_db) > 1e-4 else x.copy()
        # 2. Optional Cockpit LP (1400 Hz)
        y = self.cockpit_lp.process(y)
        # 3. High-pass
        y = self.hp.process(y)
        # 4. 3-Band EQ
        y = self.eq_low.process(y)
        y = self.eq_mid.process(y)
        y = self.eq_high.process(y)
        # 5. Compressor (auto-makeup cancel)
        y, gr_db = self.comp.process_with_gr(y)
        self.gr_db = gr_db
        # 6. Makeup * Duck * dB-taper Fader
        fader_lin = db_to_lin(self.fader_db) if (audible and self.fader_db > -59.9) else 0.0
        eff_duck = duck_gain if self.duck_receive else 1.0
        post_gain = db_to_lin(self.makeup_db) * eff_duck * fader_lin
        if post_gain <= 1e-7:
            y = np.zeros((n, 2), dtype=np.float32)
        else:
            y = y * np.float32(post_gain)
            # 7. Constant-power Pan
            y = constant_power_pan(y, self.pan)

        # Update per-strip RMS/Peak/Hold meters
        rms = math.sqrt(float(np.mean(y * y)) + 1e-18)
        pk = float(np.max(np.abs(y)))
        rms_db = lin_to_db(rms)
        pk_db = lin_to_db(pk)
        self.rms_db = max(rms_db, self.rms_db - 24.0 * dt)
        self.peak_db = max(pk_db, self.peak_db - 30.0 * dt)
        if pk_db >= self.peak_hold_db or self._hold_timer > 1.2:
            self.peak_hold_db = pk_db
            self._hold_timer = 0.0
        else:
            self._hold_timer += dt
            self.peak_hold_db = max(-120.0, self.peak_hold_db - 14.0 * dt)

        # 8. Post-fader Space & Echo sends
        sp_send = y * np.float32(self.send_space) if self.send_space > 1e-4 else np.zeros((n, 2), dtype=np.float32)
        ec_send = y * np.float32(self.send_echo) if self.send_echo > 1e-4 else np.zeros((n, 2), dtype=np.float32)
        return y, sp_send, ec_send

    def get_meter(self) -> dict[str, float]:
        return {
            "rms_db": float(self.rms_db),
            "peak_db": float(self.peak_db),
            "peak_hold_db": float(self.peak_hold_db),
            "gr_db": float(self.gr_db),
        }


class MasterBus:
    """Master mix bus: Sum + Sends -> Trim -> 4-band EQ -> Glue -> Width -> LUFS Match -> Limiter -> Clip -> Meter."""

    def __init__(self, sr: int = SAMPLE_RATE, meter_enabled: bool = True) -> None:
        self.sr = int(sr)
        self.meter_enabled = bool(meter_enabled)

        self.trim_db: float = 0.0
        self.eq_sub = BiquadFilter("lowshelf", 100.0, sr=self.sr, q=0.707, gain_db=0.0)
        self.eq_low = BiquadFilter("peaking", 400.0, sr=self.sr, q=0.8, gain_db=0.0)
        self.eq_mid = BiquadFilter("peaking", 2500.0, sr=self.sr, q=0.8, gain_db=0.0)
        self.eq_high = BiquadFilter("highshelf", 9000.0, sr=self.sr, q=0.707, gain_db=0.0)
        self.glue = Compressor(
            sr=self.sr,
            threshold_db=-12.0,
            ratio=2.5,
            attack_s=0.03,
            release_s=0.2,
            auto_cancel=True,
        )
        self.glue_makeup_db: float = 0.0
        self.width: float = 1.0
        self.target_lufs: float = -16.0
        self.loudness_match: bool = False
        self._lufs_makeup_db: float = 0.0
        self._lufs_env_energy: float = 0.0
        (self._kb1, self._ka1), (self._kb2, self._ka2) = _k_weighting_coeffs(self.sr)
        self._kzi1 = np.zeros((2, 2), dtype=np.float64)
        self._kzi2 = np.zeros((2, 2), dtype=np.float64)

        self.limiter = BrickwallLimiter(sr=self.sr, ceiling_db=-1.0, attack_s=0.001, release_s=0.12, ratio=20.0)

        # Shared auxiliary sends (async IR rebuild in live mode, synchronous in offline mode)
        self.space = ConvolverReverb(
            sr=self.sr,
            decay=1.8,
            damp_hz=4500.0,
            async_rebuild=self.meter_enabled,
        )
        self.echo = StereoEcho(sr=self.sr, delay_s=0.32, feedback=0.35, tone_hz=3200.0)
        self.space_return: float = 0.5
        self.echo_return: float = 0.5

        self.meter = BroadcastMeter(sr=self.sr)

    def reset(self) -> None:
        self.eq_sub.reset()
        self.eq_low.reset()
        self.eq_mid.reset()
        self.eq_high.reset()
        self.glue.reset()
        self.limiter.reset()
        self.space.reset()
        self.echo.reset()
        self._lufs_makeup_db = 0.0
        self._lufs_env_energy = 0.0
        self._kzi1.fill(0.0)
        self._kzi2.fill(0.0)

    def apply_state(self, state: Any) -> None:
        if state is None:
            return
        self.trim_db = float(_get_attr(state, "trim_db", 0.0))
        self.eq_sub.update(gain_db=float(_get_attr(state, "eq_sub_db", 0.0)))
        self.eq_low.update(gain_db=float(_get_attr(state, "eq_low_db", 0.0)))
        self.eq_mid.update(gain_db=float(_get_attr(state, "eq_mid_db", 0.0)))
        self.eq_high.update(gain_db=float(_get_attr(state, "eq_high_db", 0.0)))
        self.glue.update(
            threshold_db=float(_get_attr(state, "glue_thresh", -12.0)),
            ratio=float(_get_attr(state, "glue_ratio", 2.5)),
        )
        self.glue_makeup_db = float(_get_attr(state, "glue_makeup_db", 0.0))
        self.width = float(clamp(_get_attr(state, "width", 1.0), 0.0, 2.0))
        self.target_lufs = float(clamp(_get_attr(state, "target_lufs", -16.0), -36.0, -6.0))
        self.loudness_match = bool(_get_attr(state, "loudness_match", False))
        self.limiter.update(ceiling_db=float(_get_attr(state, "limiter_ceil_db", -1.0)), enabled=True)
        self.space.update(
            decay=float(_get_attr(state, "space_decay", 1.8)),
            damp_hz=float(_get_attr(state, "space_damp", 4500.0)),
            sync=not self.meter_enabled,
        )
        self.echo.update(
            delay_s=float(_get_attr(state, "echo_time_s", 0.32)),
            feedback=float(_get_attr(state, "echo_feedback", 0.35)),
            tone_hz=float(_get_attr(state, "echo_tone_hz", 3200.0)),
        )

    def _apply_live_loudness_match(self, y: np.ndarray) -> np.ndarray:
        """Smoothly compute and apply pre-limiter makeup gain toward `self.target_lufs`."""
        n = y.shape[0]
        dt = n / float(self.sr)
        if not self.loudness_match:
            if abs(self._lufs_makeup_db) > 0.01:
                alpha = 1.0 - math.exp(-dt / 0.15)
                self._lufs_makeup_db += (0.0 - self._lufs_makeup_db) * alpha
                return (y * np.float32(db_to_lin(self._lufs_makeup_db))).astype(np.float32, copy=False)
            self._lufs_makeup_db = 0.0
            return y

        x64 = y.astype(np.float64)
        k1, self._kzi1 = lfilter(self._kb1, self._ka1, x64, axis=0, zi=self._kzi1)
        k2, self._kzi2 = lfilter(self._kb2, self._ka2, k1, axis=0, zi=self._kzi2)
        blk_energy = float(np.mean(k2[:, 0] * k2[:, 0] + k2[:, 1] * k2[:, 1]))

        if self._lufs_env_energy <= 1e-12:
            self._lufs_env_energy = blk_energy
        else:
            tau = 0.35 if blk_energy > self._lufs_env_energy else 0.75
            a_e = 1.0 - math.exp(-dt / tau)
            self._lufs_env_energy += (blk_energy - self._lufs_env_energy) * a_e

        pre_lufs = _energy_to_lufs(self._lufs_env_energy)
        if pre_lufs > -60.0:
            desired = clamp(self.target_lufs - pre_lufs, -18.0, 18.0)
            a_g = 1.0 - math.exp(-dt / 0.20)
            self._lufs_makeup_db += (desired - self._lufs_makeup_db) * a_g

        if abs(self._lufs_makeup_db) > 1e-3:
            return (y * np.float32(db_to_lin(self._lufs_makeup_db))).astype(np.float32, copy=False)
        return y

    def process(
        self,
        sum_block: np.ndarray,
        space_send: np.ndarray | None = None,
        echo_send: np.ndarray | None = None,
        bypass_master: bool = False,
    ) -> np.ndarray:
        y = ensure_stereo_f32(sum_block).copy()
        n = y.shape[0]
        if n == 0:
            return y

        # Zero-CPU idle bypass for ConvolverReverb & StereoEcho when input AND tail are below -100 dB
        if space_send is not None and self.space_return > 1e-5:
            sp_peak = float(np.max(np.abs(space_send)))
            if sp_peak > _SILENCE_THRESH or not self.space.is_idle:
                y += self.space.process(space_send) * np.float32(self.space_return)

        if echo_send is not None and self.echo_return > 1e-5:
            ec_peak = float(np.max(np.abs(echo_send)))
            if ec_peak > _SILENCE_THRESH or not self.echo.is_idle:
                y += self.echo.process(echo_send) * np.float32(self.echo_return)

        if bypass_master:
            return y

        # Complete idle fast-path when sum + sends are silent and dynamics have settled
        if (
            float(np.max(np.abs(y))) < 1e-7
            and self.glue._env < 1e-7
            and self.limiter._gain > 0.9999
        ):
            if self.meter_enabled:
                self.meter.process(y, limiter_gr_db=0.0)
            return y

        if abs(self.trim_db) > 1e-4:
            y *= np.float32(db_to_lin(self.trim_db))
        y = self.eq_sub.process(y)
        y = self.eq_low.process(y)
        y = self.eq_mid.process(y)
        y = self.eq_high.process(y)
        y = self.glue.process(y)
        if abs(self.glue_makeup_db) > 1e-4:
            y *= np.float32(db_to_lin(self.glue_makeup_db))
        y = ms_width(y, self.width)
        y = self._apply_live_loudness_match(y)
        y, lim_gr = self.limiter.process_with_gr(y)
        y = hard_clip(y, 1.0)
        if self.meter_enabled:
            self.meter.process(y, limiter_gr_db=lim_gr)
        return y


class _DuckEnvelope:
    """Stateful attack -> hold -> release ducking envelope."""

    def __init__(self, sr: int = SAMPLE_RATE) -> None:
        self.sr = int(sr)
        self._gain: float = 1.0
        self._hold_remaining_s: float = 0.0
        self._active: bool = False
        self._target_gain: float = 1.0

    def reset(self) -> None:
        self._gain = 1.0
        self._hold_remaining_s = 0.0
        self._active = False
        self._target_gain = 1.0

    def trigger(self, depth_db: float, hold_s: float) -> None:
        if depth_db >= -0.05:
            return
        self._target_gain = db_to_lin(depth_db)
        self._hold_remaining_s = max(self._hold_remaining_s, max(0.0, float(hold_s)))
        self._active = True

    def step(self, frames: int, attack_s: float, release_s: float) -> float:
        dt = frames / float(self.sr)
        if self._active:
            att = max(0.002, float(attack_s))
            alpha = 1.0 - math.exp(-dt / (att / 3.0))
            self._gain += (self._target_gain - self._gain) * alpha
            self._hold_remaining_s -= dt
            if self._hold_remaining_s <= 0.0:
                self._active = False
        else:
            if abs(1.0 - self._gain) < 1e-4:
                self._gain = 1.0
            else:
                rel = max(0.01, float(release_s))
                alpha = 1.0 - math.exp(-dt / (rel / 3.0))
                self._gain += (1.0 - self._gain) * alpha
        return float(clamp(self._gain, 0.01, 1.0))

    @property
    def gain(self) -> float:
        return float(self._gain)

    @property
    def active(self) -> bool:
        return bool(self._active or self._gain < 0.99)


class _OneShotVoice:
    def __init__(self, strip_id: str, data: np.ndarray, gain: float = 1.0, pan: float = 0.0) -> None:
        self.strip_id = strip_id
        self.data = ensure_stereo_f32(data)
        self.pos = 0
        self.gain = float(gain)
        self.pan = float(pan)


class UnifiedAudioEngine:
    """Single 48 kHz stereo real-time + identical offline audio engine for VTX Producer Studio."""

    def __init__(
        self,
        store: Any = None,
        sr: int = SAMPLE_RATE,
        blocksize: int = 1024,
        auto_start: bool = True,
    ) -> None:
        self.store = store
        self.sr = int(sr)
        self.blocksize = int(blocksize)
        self._lock = threading.RLock()

        # Channel strips & Master Bus
        self.strips: dict[str, ChannelStrip] = {
            sid: ChannelStrip(sid, sr=self.sr) for sid in FIXED_STRIP_IDS
        }
        self.master = MasterBus(sr=self.sr, meter_enabled=True)
        self._duck = _DuckEnvelope(sr=self.sr)
        self._last_duck_gain: float = 1.0

        # Shared PCM caches
        self._pcm_cache: dict[str, np.ndarray] = {}
        self._clip_cache: dict[tuple[Any, ...], np.ndarray] = {}
        self._prep_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vtx-clip-prep")
        self._prep_gen = 0
        self._prep_future: Future[Any] | None = None

        # Timeline transport state (atomic snapshots safe for cross-thread GUI reads)
        self.playing: bool = False
        self.playhead_s: float = 0.0
        self._clock_playhead_s: float = 0.0
        self.metronome_enabled: bool = False
        self._last_beat_idx: int = -1
        self._last_project_id: str = ""
        self._last_meter_snapshot: dict[str, Any] = {}

        # Real-time track metadata snapshot (updated in sync_from_project)
        self._track_kinds: dict[str, str] = {}
        self._track_muted: dict[str, bool] = {}
        self._track_solo: dict[str, bool] = {}
        self._video_tracks_with_audio: set[str] = set()

        # External real-time generators & FIFO input monitor ring buffers
        self._sources: list[tuple[str, Callable[[int, int], np.ndarray]]] = []
        self._oneshots: list[_OneShotVoice] = []
        self._monitor_rings: dict[str, _StereoRingBuffer] = {}
        self._panic_hooks: list[Callable[[], None]] = []
        self._radio_engine: Any = None

        # Reactive store subscription unsubscribers
        self._unsubs: list[Callable[[], None]] = []

        # Output stream / headless clock
        self._stream: Any = None
        self._headless_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self.headless: bool = False
        self.running: bool = False

        self.sync_from_project(prune=True)
        if self.store is not None:
            self.attach_store(self.store)
        if auto_start:
            self.start()

    # ------------------------------------------------------------------
    # Reactive StudioStore Wiring
    # ------------------------------------------------------------------
    def attach_store(self, store: Any = None) -> None:
        if store is not None:
            self.store = store
        self.detach_store()
        if self.store is None or not hasattr(self.store, "subscribe"):
            return
        self._unsubs = [
            self.store.subscribe("project_loaded", self._on_project_loaded),
            self.store.subscribe("vault_changed", self._on_vault_changed),
            self.store.subscribe("transport_changed", self._on_transport_changed),
            self.store.subscribe("project_changed", self._on_project_changed),
            self.store.subscribe("mix_changed", self._on_mix_changed),
        ]

    def detach_store(self) -> None:
        unsubs = list(self._unsubs)
        self._unsubs.clear()
        for fn in unsubs:
            try:
                fn()
            except Exception:
                pass

    def _on_project_loaded(self, payload: Any = None) -> None:
        proj = payload.get("project") if isinstance(payload, dict) else None
        if proj is None:
            proj = self._get_project()
        self.panic()
        with self._lock:
            target_ph = max(0.0, float(_get_attr(proj, "playhead_s", 0.0))) if proj is not None else 0.0
            self.playhead_s = target_ph
            self._clock_playhead_s = target_ph
            self._last_beat_idx = -1
        self.sync_from_project(proj, prune=True)
        self._schedule_clip_prep()

    def _on_vault_changed(self, payload: Any = None) -> None:
        if isinstance(payload, dict) and payload.get("action") == "delete":
            aid = payload.get("asset_id")
            if aid:
                self.invalidate_cache(str(aid))

    def _on_transport_changed(self, payload: Any = None) -> None:
        if not isinstance(payload, dict):
            return
        if payload.get("source") == "audio_clock":
            return
        if "playhead_s" in payload:
            try:
                target = max(0.0, float(payload["playhead_s"]))
            except (TypeError, ValueError):
                return
            with self._lock:
                self.playhead_s = target
                self._clock_playhead_s = target
                self._last_beat_idx = -1

    def _on_project_changed(self, payload: Any = None) -> None:
        proj = payload.get("project") if isinstance(payload, dict) else None
        reason = str(payload.get("reason", "")) if isinstance(payload, dict) else ""
        # Handle legacy callers/stores that switch projects without emitting `project_loaded`
        if reason in ("new_project", "switch_project", "import_project", "restore_save_point"):
            self._on_project_loaded(payload)
            return
        self.sync_from_project(proj, prune=True)
        self._schedule_clip_prep()

    def _on_mix_changed(self, payload: Any = None) -> None:
        proj = payload.get("project") if isinstance(payload, dict) else None
        self.sync_from_project(proj, prune=True)

    # ------------------------------------------------------------------
    # Lifecycle & Device Stream (WASAPI with graceful headless fallback)
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self.running:
            return
        self._stop_event.clear()
        self.running = True
        if sd is not None:
            try:
                self._stream = sd.OutputStream(
                    samplerate=self.sr,
                    channels=2,
                    dtype="float32",
                    blocksize=self.blocksize,
                    latency="low",
                    callback=self._audio_callback,
                )
                self._stream.start()
                self.headless = False
                return
            except Exception:
                self._stream = None

        # Headless / no-device silent clock fallback
        self.headless = True
        self._headless_thread = threading.Thread(
            target=self._headless_loop,
            name="vtx-audio-headless",
            daemon=True,
        )
        self._headless_thread.start()

    def close(self) -> None:
        self.detach_store()
        self.playing = False
        self.running = False
        self._stop_event.set()
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._headless_thread is not None and self._headless_thread.is_alive():
            self._headless_thread.join(timeout=0.5)
            self._headless_thread = None
        with self._lock:
            for ring in self._monitor_rings.values():
                ring.clear()
            self._monitor_rings.clear()
        try:
            self._prep_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    def _headless_loop(self) -> None:
        interval = self.blocksize / float(self.sr)
        next_t = time.monotonic()
        while not self._stop_event.is_set():
            self._render_realtime_block(self.blocksize)
            next_t += interval
            sleep_s = next_t - time.monotonic()
            if sleep_s > 0.0:
                self._stop_event.wait(min(sleep_s, 0.05))
            else:
                next_t = time.monotonic()

    def _audio_callback(self, outdata: np.ndarray, frames: int, _time_info: Any, _status: Any) -> None:
        try:
            blk = self._render_realtime_block(frames)
            outdata[:] = blk
        except Exception:
            outdata.fill(0.0)

    # ------------------------------------------------------------------
    # Registration, Strip Access, FIFO Monitor & State Sync
    # ------------------------------------------------------------------
    def register_source(self, strip_id: str, fn: Callable[[int, int], np.ndarray]) -> None:
        with self._lock:
            self.get_strip(strip_id)
            self._sources.append((strip_id, fn))

    def unregister_source(self, fn: Callable[[int, int], np.ndarray]) -> None:
        with self._lock:
            self._sources = [(sid, f) for sid, f in self._sources if f is not fn]

    def register_panic_hook(self, fn: Callable[[], None]) -> None:
        with self._lock:
            if fn not in self._panic_hooks:
                self._panic_hooks.append(fn)

    def attach_radio_engine(self, radio_engine: Any) -> None:
        self._radio_engine = radio_engine

    def get_strip(self, strip_id: str) -> ChannelStrip:
        with self._lock:
            sid = str(strip_id)
            if sid not in self.strips:
                self.strips[sid] = ChannelStrip(sid, sr=self.sr)
            return self.strips[sid]

    def queue_oneshot(self, strip_id: str, stereo_f32: np.ndarray, gain: float = 1.0, pan: float = 0.0) -> None:
        arr = ensure_stereo_f32(stereo_f32)
        if arr.shape[0] == 0:
            return
        with self._lock:
            self.get_strip(strip_id)
            self._oneshots.append(_OneShotVoice(strip_id, arr, gain=gain, pan=pan))

    def push_monitor_audio(
        self,
        stereo_block: np.ndarray,
        strip_id: str = "sfx",
        gain: float = 0.85,
    ) -> None:
        """Push live recorder input audio into a lock-protected FIFO ring buffer (zero voice pileup)."""
        arr = ensure_stereo_f32(stereo_block)
        if arr.shape[0] == 0:
            return
        sid = str(strip_id or "sfx")
        with self._lock:
            self.get_strip(sid)
            ring = self._monitor_rings.get(sid)
            if ring is None:
                ring = _StereoRingBuffer(capacity=self.sr, max_buffered=int(self.sr * 0.25))
                self._monitor_rings[sid] = ring
        ring.write(arr, gain=gain)

    def trigger_duck(self, duration_s: float | None = None) -> None:
        proj = self._get_project()
        master_state = _get_attr(proj, "master", None)
        depth_db = float(_get_attr(master_state, "duck_depth_db", -9.0))
        hold_s = float(duration_s) if duration_s is not None else float(_get_attr(master_state, "duck_hold_s", 0.15))
        with self._lock:
            self._duck.trigger(depth_db, hold_s)

    def get_ducking_state(self) -> dict[str, Any]:
        with self._lock:
            g = float(self._last_duck_gain)
            return {
                "active": bool(self._duck.active or g < 0.99),
                "gain_db": float(lin_to_db(g)),
                "gain_lin": g,
            }

    def _get_project(self) -> Any:
        return getattr(self.store, "project", None) if self.store is not None else None

    def _get_vault(self) -> Any:
        return getattr(self.store, "vault", None) if self.store is not None else None

    def _find_video_tracks_with_audio(self, proj: Any, vault: Any = None) -> set[str]:
        tracks = _get_attr(proj, "tracks", []) or []
        clips = _get_attr(proj, "clips", []) or []
        video_ids = {str(_get_attr(t, "id", "")) for t in tracks if _get_attr(t, "kind", "audio") == "video"}
        if not video_ids:
            return set()
        v = vault if vault is not None else self._get_vault()
        active_video_audio: set[str] = set()
        for clip in clips:
            tid = str(_get_attr(clip, "track_id", ""))
            if tid not in video_ids:
                continue
            if _get_attr(clip, "muted", False) or _get_attr(clip, "audio_muted", False):
                continue
            if str(_get_attr(clip, "kind", "video")) == "image":
                continue
            aid = str(_get_attr(clip, "asset_id", ""))
            if not aid:
                continue
            has_audio = True
            if v is not None and hasattr(v, "get_asset"):
                asset = v.get_asset(aid)
                if asset is not None:
                    has_audio = bool(_get_attr(asset, "has_audio", True)) and _get_attr(asset, "kind", "video") != "image"
            if has_audio:
                cached_pcm = self._pcm_cache.get(aid)
                if cached_pcm is not None and cached_pcm.shape[0] == 0:
                    has_audio = False
            if has_audio:
                active_video_audio.add(tid)
        return active_video_audio

    def sync_from_project(self, project: Any = None, prune: bool = True) -> None:
        proj = project if project is not None else self._get_project()
        if proj is None:
            return
        vault = self._get_vault()
        with self._lock:
            proj_id = str(_get_attr(proj, "id", ""))
            if proj_id and proj_id != self._last_project_id:
                self._last_project_id = proj_id
                prune = True

            tracks = _get_attr(proj, "tracks", []) or []
            strips_map = _get_attr(proj, "strips", {}) or {}
            track_ids = {str(_get_attr(t, "id", "")) for t in tracks if _get_attr(t, "id", "")}
            valid_ids = set(FIXED_STRIP_IDS) | track_ids

            # Prune stale/deleted/old-project strips so orphaned solos can NEVER persist
            if prune:
                for sid in list(self.strips.keys()):
                    if sid not in valid_ids:
                        self.strips.pop(sid, None)

            veh_state = _get_attr(proj, "vehicle_state", {}) or {}
            global_cockpit = bool(veh_state.get("cockpit_lp", False)) if isinstance(veh_state, dict) else False

            for sid in FIXED_STRIP_IDS:
                strip = self.get_strip(sid)
                if sid in strips_map:
                    strip.apply_state(strips_map[sid], global_cockpit_lp=global_cockpit)

            new_kinds: dict[str, str] = {}
            new_muted: dict[str, bool] = {}
            new_solo: dict[str, bool] = {}
            for trk in tracks:
                tid = str(_get_attr(trk, "id", ""))
                if not tid:
                    continue
                tkind = str(_get_attr(trk, "kind", "audio"))
                tmute = bool(_get_attr(trk, "muted", False))
                tsolo = bool(_get_attr(trk, "solo", False))
                new_kinds[tid] = tkind
                new_muted[tid] = tmute
                new_solo[tid] = tsolo

                strip = self.get_strip(tid)
                if tid in strips_map:
                    strip.apply_state(strips_map[tid], global_cockpit_lp=global_cockpit)
                    # Keep Track mute/solo authoritative if StripState wasn't updated yet
                    strip.mute = bool(strip.mute or tmute) if tmute != strip.mute and tid not in strips_map else strip.mute
                else:
                    strip.name = str(_get_attr(trk, "name", tid) or tid)
                    strip.fader_db = float(_get_attr(trk, "volume_db", 0.0))
                    strip.pan = float(_get_attr(trk, "pan", 0.0))
                    strip.mute = tmute
                    strip.solo = tsolo

            self._track_kinds = new_kinds
            self._track_muted = new_muted
            self._track_solo = new_solo
            self._video_tracks_with_audio = self._find_video_tracks_with_audio(proj, vault=vault)
            self.master.apply_state(_get_attr(proj, "master", None))

    # ------------------------------------------------------------------
    # PCM Buffer Cache & Exact A/V Sync Clip Processing
    # ------------------------------------------------------------------
    def invalidate_cache(self, asset_id: str | None = None) -> None:
        with self._lock:
            if asset_id is None:
                self._pcm_cache.clear()
                self._clip_cache.clear()
            else:
                self._pcm_cache.pop(asset_id, None)
                self._clip_cache = {k: v for k, v in self._clip_cache.items() if k[0] != asset_id}

    def get_cached_asset_pcm(self, asset_id: str) -> np.ndarray | None:
        """Non-blocking cache-only lookup safe for real-time audio callbacks (ZERO FFmpeg)."""
        if not asset_id:
            return None
        with self._lock:
            return self._pcm_cache.get(asset_id)

    def get_asset_pcm(self, asset_id: str, vault: Any = None) -> np.ndarray | None:
        if not asset_id:
            return None
        with self._lock:
            cached = self._pcm_cache.get(asset_id)
            if cached is not None:
                return cached

        v = vault if vault is not None else self._get_vault()
        if v is None or decode_audio_pcm is None:
            return None
        asset = v.get_asset(asset_id) if hasattr(v, "get_asset") else None
        if asset is None:
            return None
        if not _get_attr(asset, "has_audio", True) and _get_attr(asset, "kind", "audio") == "image":
            return None
        path = _get_attr(asset, "vault_path", "") or _get_attr(asset, "original_path", "")
        if not path:
            return None
        try:
            pcm, _ = decode_audio_pcm(path, target_sr=self.sr)
            pcm = ensure_stereo_f32(pcm)
        except Exception:
            pcm = np.zeros((0, 2), dtype=np.float32)

        with self._lock:
            self._pcm_cache[asset_id] = pcm
        return pcm

    @staticmethod
    def _clip_cache_key(clip: Any) -> tuple[Any, ...]:
        return (
            str(_get_attr(clip, "asset_id", "")),
            round(max(0.0, float(_get_attr(clip, "offset_s", 0.0))), 4),
            round(max(0.0, float(_get_attr(clip, "duration_s", 0.0))), 4),
            round(clamp(float(_get_attr(clip, "speed", 1.0)), 0.125, 8.0), 4),
            round(float(_get_attr(clip, "pitch_st", 0.0)), 3),
            bool(_get_attr(clip, "reverse", False)),
            str(_get_attr(clip, "foley_fx", "none") or "none").lower(),
        )

    def _get_processed_clip_pcm(self, clip: Any, vault: Any = None) -> np.ndarray | None:
        """Compute exact A/V-synced processed stereo PCM for `clip`'s `[offset_s, offset_s + duration_s * speed]` window.

        Order of operations (matches VideoCompositor frame-for-frame):
        1. Slice source `[offset_s, offset_s + duration_s * speed]` FIRST.
        2. Apply playback `speed` resampling (output length = `duration_s * sr`).
        3. Apply `pitch_st` via duration-preserving pitch shift (exact sample length preserved!).
        4. If `reverse=True`, reverse THAT exact slice so Video & Audio sweep backwards identically.
        5. Apply `foley_fx` if enabled.
        """
        asset_id = str(_get_attr(clip, "asset_id", ""))
        if not asset_id:
            return None
        key = self._clip_cache_key(clip)
        with self._lock:
            cached = self._clip_cache.get(key)
            if cached is not None:
                return cached

        base = self.get_asset_pcm(asset_id, vault=vault)
        if base is None or base.shape[0] == 0:
            return None

        offset_s = max(0.0, float(_get_attr(clip, "offset_s", 0.0)))
        duration_s = max(0.0, float(_get_attr(clip, "duration_s", 0.0)))
        speed = clamp(float(_get_attr(clip, "speed", 1.0)), 0.125, 8.0)
        pitch_st = float(_get_attr(clip, "pitch_st", 0.0))
        reverse = bool(_get_attr(clip, "reverse", False))
        foley_fx = str(_get_attr(clip, "foley_fx", "none") or "none").lower()

        # 1. Slice exact source time window [offset_s, offset_s + duration_s * speed]
        i0 = max(0, int(round(offset_s * self.sr)))
        if i0 >= base.shape[0]:
            return np.zeros((0, 2), dtype=np.float32)

        if duration_s > 1e-4:
            src_span_n = max(1, int(round(duration_s * speed * self.sr)))
            i1 = i0 + src_span_n
            if i1 <= base.shape[0]:
                window = base[i0:i1].copy()
            else:
                avail = base[i0:].copy()
                # Preserve exact window length for reversed alignment when clip extends past EOF
                if reverse:
                    window = np.zeros((src_span_n, 2), dtype=np.float32)
                    window[: avail.shape[0]] = avail
                else:
                    window = avail
            target_out_n = max(1, int(round(duration_s * self.sr)))
        else:
            window = base[i0:].copy()
            target_out_n = max(1, int(round(window.shape[0] / speed)))

        # 2. Apply speed resampling (changing duration proportionally to 1/speed)
        if abs(speed - 1.0) > 1e-4:
            buf = resample_stereo(window, rate=speed, target_len=target_out_n if window.shape[0] == int(round(duration_s * speed * self.sr)) else None)
        else:
            buf = window

        # 3. Apply pitch_st WITHOUT changing duration (A/V sync preserved!)
        if abs(pitch_st) > 1e-3:
            buf = pitch_shift_preserve_duration(buf, sr=self.sr, semitones=pitch_st)

        # 4. Reverse the exact sliced & processed window
        if reverse:
            buf = buf[::-1].copy()

        # 5. Apply Foley FX
        if foley_fx not in ("none", "dry", ""):
            buf = apply_foley_fx(buf, sr=self.sr, fx_name=foley_fx)

        with self._lock:
            if len(self._clip_cache) > 192:
                self._clip_cache.clear()
            self._clip_cache[key] = buf
        return buf

    get_processed_clip_pcm = _get_processed_clip_pcm
    _get_clip_buffer = _get_processed_clip_pcm

    def _schedule_clip_prep(self) -> None:
        """Non-blocking background clip preparation so live clip edits update audio seamlessly."""
        proj = self._get_project()
        vault = self._get_vault()
        if proj is None:
            return
        clips = list(_get_attr(proj, "clips", []) or [])
        with self._lock:
            self._prep_gen += 1
            gen = self._prep_gen

        def _worker() -> None:
            for clip in clips:
                if gen != self._prep_gen:
                    return
                if _get_attr(clip, "muted", False) or _get_attr(clip, "audio_muted", False):
                    continue
                if str(_get_attr(clip, "kind", "audio")) == "image":
                    continue
                try:
                    self._get_processed_clip_pcm(clip, vault=vault)
                except Exception:
                    continue
            # Refresh video_tracks_with_audio now that PCM may be cached
            try:
                p = self._get_project()
                if p is not None:
                    vset = self._find_video_tracks_with_audio(p, vault=vault)
                    with self._lock:
                        self._video_tracks_with_audio = vset
            except Exception:
                pass

        try:
            self._prep_future = self._prep_executor.submit(_worker)
        except Exception:
            pass

    def wait_clip_prep(self, timeout: float = 5.0) -> None:
        """Wait for any pending background clip preparation to finish (useful in tests)."""
        fut = self._prep_future
        if fut is not None:
            try:
                fut.result(timeout=timeout)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Timeline Transport Controls
    # ------------------------------------------------------------------
    def play(self, from_s: float | None = None) -> None:
        proj = self._get_project()
        self.sync_from_project(proj, prune=True)
        with self._lock:
            if from_s is not None:
                self.playhead_s = max(0.0, float(from_s))
            elif proj is not None:
                self.playhead_s = max(0.0, float(_get_attr(proj, "playhead_s", self.playhead_s)))
            if proj is not None and _get_attr(proj, "loop_enabled", False):
                li = float(_get_attr(proj, "loop_in_s", 0.0))
                lo = float(_get_attr(proj, "loop_out_s", 8.0))
                if lo > li + 0.05 and (self.playhead_s < li or self.playhead_s >= lo):
                    self.playhead_s = li
            self._clock_playhead_s = self.playhead_s
            self._last_beat_idx = -1
            self.playing = True
        self._preload_timeline_assets()
        self._emit_transport()

    def pause(self) -> None:
        with self._lock:
            self.playing = False
            self.playhead_s = self._clock_playhead_s
            proj = self._get_project()
            if proj is not None:
                proj.playhead_s = self.playhead_s
        self._emit_transport()

    def stop(self, rewind: bool = True) -> None:
        with self._lock:
            self.playing = False
            if rewind:
                proj = self._get_project()
                if proj is not None and _get_attr(proj, "loop_enabled", False):
                    self.playhead_s = float(_get_attr(proj, "loop_in_s", 0.0))
                else:
                    self.playhead_s = 0.0
                self._clock_playhead_s = self.playhead_s
                if proj is not None:
                    proj.playhead_s = self.playhead_s
        self._emit_transport()

    def seek(self, time_s: float) -> None:
        with self._lock:
            self.playhead_s = max(0.0, float(time_s))
            self._clock_playhead_s = self.playhead_s
            self._last_beat_idx = -1
            proj = self._get_project()
            if proj is not None:
                proj.playhead_s = self.playhead_s
        self._emit_transport()

    def toggle(self) -> bool:
        if self.playing:
            self.pause()
        else:
            self.play()
        return self.playing

    def set_metronome(self, enabled: bool) -> None:
        with self._lock:
            self.metronome_enabled = bool(enabled)
            self._last_beat_idx = -1

    def panic(self) -> None:
        """Immediately silence & stop Timeline, Radio, Vehicle, Scene, Takes, monitors, and clear tails."""
        with self._lock:
            self.playing = False
            self._oneshots.clear()
            for ring in self._monitor_rings.values():
                ring.clear()
            hooks = list(self._panic_hooks)
            for strip in self.strips.values():
                strip.reset()
            self.master.reset()
            self._duck.reset()
            self._last_duck_gain = 1.0
        for hook in hooks:
            try:
                hook()
            except Exception:
                pass
        if self._radio_engine is not None and hasattr(self._radio_engine, "pause"):
            try:
                self._radio_engine.pause()
            except Exception:
                pass
        self._emit_transport()

    def _preload_timeline_assets(self) -> None:
        proj = self._get_project()
        if proj is None:
            return
        for clip in (_get_attr(proj, "clips", []) or []):
            if (
                not _get_attr(clip, "muted", False)
                and not _get_attr(clip, "audio_muted", False)
                and str(_get_attr(clip, "kind", "audio")) != "image"
            ):
                self._get_processed_clip_pcm(clip)

    def _emit_transport(self) -> None:
        if self.store is not None and hasattr(self.store, "emit"):
            try:
                self.store.emit(
                    "transport_changed",
                    {
                        "playing": self.playing,
                        "playhead_s": self.playhead_s,
                        "source": "audio_clock",
                    },
                )
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Timeline Block Mixing Helper (shared by Real-Time AND Offline!)
    # ------------------------------------------------------------------
    def _mix_timeline_clips_into(
        self,
        strip_inputs: dict[str, np.ndarray],
        project: Any,
        vault: Any,
        start_s: float,
        frames: int,
        only_track_id: str | None = None,
        allow_decode: bool = False,
    ) -> None:
        tracks = _get_attr(project, "tracks", []) or []
        clips = _get_attr(project, "clips", []) or []
        track_map = {str(_get_attr(t, "id", "")): t for t in tracks}
        block_end_s = start_s + frames / float(self.sr)
        need_bg_prep = False

        for clip in clips:
            if _get_attr(clip, "muted", False) or _get_attr(clip, "audio_muted", False):
                continue
            kind = str(_get_attr(clip, "kind", "audio"))
            if kind == "image":
                continue
            tid = str(_get_attr(clip, "track_id", ""))
            if only_track_id is not None and tid != only_track_id:
                continue
            trk = track_map.get(tid)
            if trk is not None and _get_attr(trk, "muted", False):
                continue

            c_start = float(_get_attr(clip, "start_s", 0.0))
            c_dur = float(_get_attr(clip, "duration_s", 0.0))
            c_end = c_start + c_dur
            if c_end <= start_s or c_start >= block_end_s or c_dur <= 1e-4:
                continue

            seg_start_s = max(start_s, c_start)
            seg_end_s = min(block_end_s, c_end)
            dst_i0 = max(0, int(round((seg_start_s - start_s) * self.sr)))
            dst_i1 = min(frames, int(round((seg_end_s - start_s) * self.sr)))
            seg_n = dst_i1 - dst_i0
            if seg_n <= 0:
                continue

            local_s = seg_start_s - c_start

            if allow_decode:
                buf = self._get_processed_clip_pcm(clip, vault=vault)
                src_i0 = int(round(local_s * self.sr))
            else:
                key = self._clip_cache_key(clip)
                buf = self._clip_cache.get(key)
                if buf is not None:
                    src_i0 = int(round(local_s * self.sr))
                else:
                    need_bg_prep = True
                    # Only fall back to raw PCM if clip has identity processing (never play un-reversed!)
                    speed = float(_get_attr(clip, "speed", 1.0))
                    pitch_st = float(_get_attr(clip, "pitch_st", 0.0))
                    reverse = bool(_get_attr(clip, "reverse", False))
                    foley_fx = str(_get_attr(clip, "foley_fx", "none") or "none").lower()
                    if (
                        not reverse
                        and abs(speed - 1.0) < 1e-4
                        and abs(pitch_st) < 1e-3
                        and foley_fx in ("none", "dry", "")
                    ):
                        buf = self._pcm_cache.get(str(_get_attr(clip, "asset_id", "")))
                        offset_s = max(0.0, float(_get_attr(clip, "offset_s", 0.0)))
                        src_i0 = int(round((offset_s + local_s) * self.sr))
                    else:
                        continue

            if buf is None or buf.shape[0] == 0:
                continue

            if src_i0 < 0:
                shift = -src_i0
                dst_i0 += shift
                seg_n -= shift
                src_i0 = 0
            if src_i0 >= buf.shape[0] or seg_n <= 0:
                continue
            avail = min(seg_n, buf.shape[0] - src_i0)
            if avail <= 0:
                continue

            chunk = buf[src_i0 : src_i0 + avail].copy()

            # Clip gain
            gain_db = float(_get_attr(clip, "gain_db", 0.0))
            if abs(gain_db) > 1e-4:
                chunk *= np.float32(db_to_lin(gain_db))

            # Clip fade-in / fade-out envelopes
            fi = float(_get_attr(clip, "fade_in_s", 0.0))
            fo = float(_get_attr(clip, "fade_out_s", 0.0))
            if fi > 1e-4 or fo > 1e-4:
                t_local = local_s + np.arange(avail, dtype=np.float32) / float(self.sr)
                env = np.ones(avail, dtype=np.float32)
                if fi > 1e-4:
                    env = np.minimum(env, np.clip(t_local / fi, 0.0, 1.0))
                if fo > 1e-4:
                    env = np.minimum(env, np.clip((c_dur - t_local) / fo, 0.0, 1.0))
                chunk *= env[:, np.newaxis]

            dest_strip = tid if tid else "sfx"
            if dest_strip not in strip_inputs:
                strip_inputs[dest_strip] = np.zeros((frames, 2), dtype=np.float32)
            strip_inputs[dest_strip][dst_i0 : dst_i0 + avail] += chunk

        if need_bg_prep and not allow_decode:
            if self._prep_future is None or self._prep_future.done():
                self._schedule_clip_prep()

    def _make_metronome_block(self, start_s: float, frames: int, bpm: float) -> np.ndarray:
        out = np.zeros((frames, 2), dtype=np.float32)
        spb = 60.0 / clamp(bpm, 30.0, 300.0)
        end_s = start_s + frames / float(self.sr)
        first_beat = int(math.floor(start_s / spb))
        last_beat = int(math.floor(end_s / spb))
        for b in range(first_beat, last_beat + 1):
            beat_t = b * spb
            if beat_t < start_s - 1e-6 or beat_t >= end_s:
                continue
            if b == self._last_beat_idx:
                continue
            self._last_beat_idx = b
            offset = max(0, int(round((beat_t - start_s) * self.sr)))
            click_n = min(frames - offset, int(0.03 * self.sr))
            if click_n <= 0:
                continue
            t = np.arange(click_n, dtype=np.float32) / float(self.sr)
            freq = 1280.0 if (b % 4 == 0) else 880.0
            amp = 0.28 if (b % 4 == 0) else 0.16
            click = np.sin(2.0 * math.pi * freq * t) * np.exp(-t * 140.0) * amp
            out[offset : offset + click_n, 0] += click
            out[offset : offset + click_n, 1] += click
        return out

    # ------------------------------------------------------------------
    # Shared Audio-Solo & Sidechain-Ducking Block Mixer (Live & Offline!)
    # ------------------------------------------------------------------
    @staticmethod
    def _compute_any_audio_solo(
        strips: dict[str, ChannelStrip],
        track_kinds: dict[str, str],
        track_solo: dict[str, bool],
        video_tracks_with_audio: set[str],
    ) -> bool:
        for sid, strip in strips.items():
            tkind = track_kinds.get(sid)
            if tkind == "video" and sid not in video_tracks_with_audio:
                # Visual-only video track solo must NEVER silence audio strips
                continue
            if strip.solo or track_solo.get(sid, False):
                return True
        return False

    @staticmethod
    def _mix_strips_with_auto_ducking(
        strips: dict[str, ChannelStrip],
        strip_inputs: dict[str, np.ndarray],
        frames: int,
        any_solo: bool,
        track_muted: dict[str, bool],
        duck_env: _DuckEnvelope,
        depth_db: float,
        attack_s: float,
        hold_s: float,
        release_s: float,
        only_track_id: str | None = None,
        respect_mute_solo: bool = True,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, float]:
        """Process key (non-duck_receive) strips first, auto-trigger sidechain ducking on > -30 dB RMS, then process ducked strips."""
        master_sum = np.zeros((frames, 2), dtype=np.float32)
        space_sum = np.zeros((frames, 2), dtype=np.float32)
        echo_sum = np.zeros((frames, 2), dtype=np.float32)
        zero_blk = np.zeros((frames, 2), dtype=np.float32)

        items = list(strips.items())
        key_items = [(sid, st) for sid, st in items if not st.duck_receive]
        duck_items = [(sid, st) for sid, st in items if st.duck_receive]
        has_duck_receivers = len(duck_items) > 0

        # 1. Process key strips (e.g., A1 Dialogue, veh, sfx, etc.) and sum their post-fader energy
        key_sum = np.zeros((frames, 2), dtype=np.float32)
        for sid, strip in key_items:
            if only_track_id is not None and sid != only_track_id:
                continue
            inp = strip_inputs.get(sid, zero_blk)
            t_muted = track_muted.get(sid, False) if respect_mute_solo else False
            force_aud = (only_track_id == sid) and (not respect_mute_solo)
            y, sp, ec = strip.process(
                inp,
                any_solo=any_solo if respect_mute_solo else False,
                duck_gain=1.0,
                track_muted=t_muted,
                force_audible=force_aud,
            )
            key_sum += y
            master_sum += y
            space_sum += sp
            echo_sum += ec

        # 2. Automatic Sidechain Ducking detector: key RMS > -30 dB triggers ducking envelope
        if has_duck_receivers and depth_db < -0.05:
            key_rms = math.sqrt(float(np.mean(key_sum * key_sum)) + 1e-18)
            key_db = lin_to_db(key_rms)
            if key_db > _DUCK_KEY_THRESH_DB:
                duck_env.trigger(depth_db, hold_s)

        duck_gain = duck_env.step(frames, attack_s=attack_s, release_s=release_s)

        # 3. Process duck_receive strips (e.g., music / A2 / amb) with active duck_gain
        for sid, strip in duck_items:
            if only_track_id is not None and sid != only_track_id:
                continue
            inp = strip_inputs.get(sid, zero_blk)
            t_muted = track_muted.get(sid, False) if respect_mute_solo else False
            force_aud = (only_track_id == sid) and (not respect_mute_solo)
            y, sp, ec = strip.process(
                inp,
                any_solo=any_solo if respect_mute_solo else False,
                duck_gain=duck_gain,
                track_muted=t_muted,
                force_audible=force_aud,
            )
            master_sum += y
            space_sum += sp
            echo_sum += ec

        return master_sum, space_sum, echo_sum, duck_gain

    # ------------------------------------------------------------------
    # Real-Time Master Block Renderer (PortAudio Callback — ZERO Store Mutations / Emits!)
    # ------------------------------------------------------------------
    def _render_realtime_block(self, frames: int) -> np.ndarray:
        proj = self._get_project()
        vault = self._get_vault()
        with self._lock:
            strip_inputs: dict[str, np.ndarray] = {
                sid: np.zeros((frames, 2), dtype=np.float32) for sid in self.strips
            }

            # 1. Timeline playback + BPM Metronome
            if self.playing and proj is not None:
                start_s = self._clock_playhead_s
                self._mix_timeline_clips_into(
                    strip_inputs, proj, vault, start_s, frames, allow_decode=False
                )
                if self.metronome_enabled:
                    bpm = float(_get_attr(proj, "bpm", 120.0))
                    strip_inputs.setdefault("sfx", np.zeros((frames, 2), dtype=np.float32))
                    strip_inputs["sfx"] += self._make_metronome_block(start_s, frames, bpm)

                next_s = start_s + frames / float(self.sr)
                if _get_attr(proj, "loop_enabled", False):
                    li = float(_get_attr(proj, "loop_in_s", 0.0))
                    lo = float(_get_attr(proj, "loop_out_s", 8.0))
                    if lo > li + 0.05 and next_s >= lo:
                        next_s = li + (next_s - lo) % (lo - li)
                        self._last_beat_idx = -1
                # Atomic clock update ONLY — NEVER mutate proj.playhead_s from PortAudio thread!
                self._clock_playhead_s = next_s
                self.playhead_s = next_s

            # 2. External live sources (Radio -> 'music', Vehicle -> 'veh', Scene -> 'amb', Takes -> 'sfx')
            for sid, fn in list(self._sources):
                try:
                    blk = fn(frames, self.sr)
                    if blk is not None and blk.shape[0] > 0:
                        blk_s = ensure_stereo_f32(blk)
                        take = min(frames, blk_s.shape[0])
                        if sid not in strip_inputs:
                            strip_inputs[sid] = np.zeros((frames, 2), dtype=np.float32)
                        strip_inputs[sid][:take] += blk_s[:take]
                except Exception:
                    pass

            # 3. FIFO Ring Buffer Input Monitor drain (sample-by-sample, ZERO overlapping pileup)
            if self._monitor_rings:
                for sid, ring in list(self._monitor_rings.items()):
                    if ring.available() > 0:
                        mon_blk = ring.read(frames)
                        if sid not in strip_inputs:
                            strip_inputs[sid] = np.zeros((frames, 2), dtype=np.float32)
                        strip_inputs[sid] += mon_blk

            # 4. One-shot preview voices
            if self._oneshots:
                alive: list[_OneShotVoice] = []
                for v in self._oneshots:
                    rem = v.data.shape[0] - v.pos
                    take = min(frames, rem)
                    if take > 0:
                        seg = v.data[v.pos : v.pos + take] * np.float32(v.gain)
                        if abs(v.pan) > 1e-4:
                            seg = constant_power_pan(seg, v.pan)
                        if v.strip_id not in strip_inputs:
                            strip_inputs[v.strip_id] = np.zeros((frames, 2), dtype=np.float32)
                        strip_inputs[v.strip_id][:take] += seg
                        v.pos += take
                    if v.pos < v.data.shape[0]:
                        alive.append(v)
                self._oneshots = alive

            # 5. Audio solo resolution (visual-only video track solos excluded!)
            any_solo = self._compute_any_audio_solo(
                self.strips,
                self._track_kinds,
                self._track_solo,
                self._video_tracks_with_audio,
            )

            # 6. Process strips with Automatic Sidechain Ducking & sum into MasterBus
            master_st = _get_attr(proj, "master", None)
            master_sum, space_sum, echo_sum, duck_gain = self._mix_strips_with_auto_ducking(
                strips=self.strips,
                strip_inputs=strip_inputs,
                frames=frames,
                any_solo=any_solo,
                track_muted=self._track_muted,
                duck_env=self._duck,
                depth_db=float(_get_attr(master_st, "duck_depth_db", -9.0)),
                attack_s=float(_get_attr(master_st, "duck_attack_s", 0.02)),
                hold_s=float(_get_attr(master_st, "duck_hold_s", 0.15)),
                release_s=float(_get_attr(master_st, "duck_release_s", 0.35)),
            )
            self._last_duck_gain = duck_gain

            out = self.master.process(master_sum, space_send=space_sum, echo_send=echo_sum)

            # Store atomic meter snapshot for GUI timer (NO store.emit() from PortAudio thread!)
            snap = self.master.meter.get_reactive_snapshot()
            snap["strips"] = {sid: st.get_meter() for sid, st in self.strips.items()}
            snap["playhead_s"] = float(self._clock_playhead_s)
            snap["playing"] = bool(self.playing)
            snap["ducking"] = {
                "active": bool(self._duck.active or duck_gain < 0.99),
                "gain_db": float(lin_to_db(duck_gain)),
                "gain_lin": float(duck_gain),
            }
            self._last_meter_snapshot = snap

        return out

    # ------------------------------------------------------------------
    # Meter Snapshots
    # ------------------------------------------------------------------
    def get_reactive_snapshot(self) -> dict[str, Any]:
        snap = self.master.meter.get_reactive_snapshot()
        with self._lock:
            g = float(self._last_duck_gain)
            snap["strips"] = {sid: st.get_meter() for sid, st in self.strips.items()}
            snap["playhead_s"] = float(self._clock_playhead_s)
            snap["playing"] = bool(self.playing)
            snap["ducking"] = {
                "active": bool(self._duck.active or g < 0.99),
                "gain_db": float(lin_to_db(g)),
                "gain_lin": g,
            }
        return snap

    get_meter_snapshot = get_reactive_snapshot

    # ------------------------------------------------------------------
    # Offline Radio Render Helper (also consumed by UnifiedExporter HUD!)
    # ------------------------------------------------------------------
    def render_radio_offline(
        self,
        project: Any = None,
        vault: Any = None,
        duration_s: float | None = None,
        start_s: float = 0.0,
        force_include: bool = True,
    ) -> np.ndarray:
        """Render isolated Radio Deck output (with 18-param Character Rack) for offline mix & Radio HUD export."""
        proj = project if project is not None else self._get_project()
        v = vault if vault is not None else self._get_vault()
        if proj is None:
            return np.zeros((0, 2), dtype=np.float32)

        radio_state = _get_attr(proj, "radio", None)
        playlist = list(_get_attr(radio_state, "playlist_asset_ids", []) or []) if radio_state is not None else []
        if not playlist:
            n_zero = int(math.ceil(max(0.0, float(duration_s or 0.0)) * self.sr))
            return np.zeros((n_zero, 2), dtype=np.float32)

        is_playing = bool(_get_attr(radio_state, "playing", False)) or bool(
            getattr(self._radio_engine, "playing", False)
        )
        if not force_include and not is_playing:
            n_zero = int(math.ceil(max(0.0, float(duration_s or 0.0)) * self.sr))
            return np.zeros((n_zero, 2), dtype=np.float32)

        if duration_s is None:
            dur_fn = getattr(proj, "duration_s", None)
            base_dur = float(dur_fn()) if callable(dur_fn) else 0.0
            if base_dur <= 0.05 and self._radio_engine is not None:
                base_dur = float(self._radio_engine.current_track_duration_s())
            duration_s = max(0.1, base_dur)

        if self._radio_engine is not None and hasattr(self._radio_engine, "render_offline_segment"):
            try:
                return self._radio_engine.render_offline_segment(
                    duration_s=float(duration_s),
                    start_s=float(start_s),
                    project=proj,
                    vault=v,
                )
            except Exception:
                pass

        # Fallback if no RadioEngine is attached
        from vtx_studio.audio.radio import RadioEngine

        temp_radio = RadioEngine(store=self.store, mixer=self, sr=self.sr, attach_mixer=False, attach_store_events=False)
        try:
            return temp_radio.render_offline_segment(
                duration_s=float(duration_s),
                start_s=float(start_s),
                project=proj,
                vault=v,
            )
        finally:
            temp_radio.close()

    # ------------------------------------------------------------------
    # Identical Offline Renderer (uses EXACT same ChannelStrip, Ducking & MasterBus!)
    # ------------------------------------------------------------------
    def render_offline(
        self,
        project: Any = None,
        vault: Any = None,
        duration_s: float | None = None,
        include_radio: bool = True,
        force_include_radio: bool = False,
        progress_cb: Callable[[float], None] | None = None,
        start_s: float = 0.0,
        tail_s: float = 1.5,
        only_track_id: str | None = None,
        bypass_master: bool = False,
        normalize_to_target_lufs: bool | None = None,
        respect_mute_solo: bool = True,
    ) -> np.ndarray:
        """Render Timeline + Mix strips + Auto Ducking + Radio + Sends + Master Bus offline."""
        proj = project if project is not None else self._get_project()
        v = vault if vault is not None else self._get_vault()
        if proj is None:
            return np.zeros((0, 2), dtype=np.float32)

        # Determine render duration
        if duration_s is None:
            dur_fn = getattr(proj, "duration_s", None)
            base_dur = float(dur_fn()) if callable(dur_fn) else 0.0
            if base_dur <= 0.05 and include_radio and self._radio_engine is not None:
                base_dur = float(self._radio_engine.current_track_duration_s())
            total_s = max(0.1, base_dur - start_s + max(0.0, float(tail_s)))
        else:
            total_s = max(0.05, float(duration_s))

        total_frames = int(math.ceil(total_s * self.sr))
        out = np.zeros((total_frames, 2), dtype=np.float32)

        # Build fresh stateful offline strips & master bus matching live engine exactly
        off_strips: dict[str, ChannelStrip] = {sid: ChannelStrip(sid, sr=self.sr) for sid in FIXED_STRIP_IDS}
        veh_state = _get_attr(proj, "vehicle_state", {}) or {}
        global_cockpit = bool(veh_state.get("cockpit_lp", False)) if isinstance(veh_state, dict) else False
        strips_map = _get_attr(proj, "strips", {}) or {}

        tracks = _get_attr(proj, "tracks", []) or []
        valid_ids = set(FIXED_STRIP_IDS) | {str(_get_attr(t, "id", "")) for t in tracks if _get_attr(t, "id", "")}
        for sid, st in strips_map.items():
            if sid in valid_ids:
                off_strips[sid] = ChannelStrip(sid, sr=self.sr)
                off_strips[sid].apply_state(st, global_cockpit_lp=global_cockpit)

        track_kinds: dict[str, str] = {}
        track_muted: dict[str, bool] = {}
        track_solo: dict[str, bool] = {}
        for trk in tracks:
            tid = str(_get_attr(trk, "id", ""))
            if not tid:
                continue
            track_kinds[tid] = str(_get_attr(trk, "kind", "audio"))
            track_muted[tid] = bool(_get_attr(trk, "muted", False))
            track_solo[tid] = bool(_get_attr(trk, "solo", False))
            if tid not in off_strips:
                st = ChannelStrip(tid, name=str(_get_attr(trk, "name", tid)), sr=self.sr)
                st.fader_db = float(_get_attr(trk, "volume_db", 0.0))
                st.pan = float(_get_attr(trk, "pan", 0.0))
                st.mute = track_muted[tid]
                st.solo = track_solo[tid]
                off_strips[tid] = st

        master_st = _get_attr(proj, "master", None)
        off_master = MasterBus(sr=self.sr, meter_enabled=False)
        off_master.apply_state(master_st)
        # In offline mode, exact post-pass LUFS normalization is cleaner than real-time slew
        want_lufs_norm = (
            bool(_get_attr(master_st, "loudness_match", False))
            if normalize_to_target_lufs is None
            else bool(normalize_to_target_lufs)
        )
        off_master.loudness_match = False

        # Pre-decode timeline clips used in this render
        for clip in (_get_attr(proj, "clips", []) or []):
            if only_track_id and str(_get_attr(clip, "track_id", "")) != only_track_id:
                continue
            if (
                not _get_attr(clip, "muted", False)
                and not _get_attr(clip, "audio_muted", False)
                and str(_get_attr(clip, "kind", "audio")) != "image"
            ):
                self._get_processed_clip_pcm(clip, vault=v)

        video_tracks_with_audio = self._find_video_tracks_with_audio(proj, vault=v)

        # Optional Radio overlay buffer
        radio_pcm: np.ndarray | None = None
        radio_state = _get_attr(proj, "radio", None)
        has_playlist = bool(_get_attr(radio_state, "playlist_asset_ids", [])) if radio_state is not None else False
        radio_playing = bool(_get_attr(radio_state, "playing", False)) or bool(
            getattr(self._radio_engine, "playing", False)
        )
        if (
            include_radio
            and has_playlist
            and (only_track_id is None or only_track_id == "music")
            and (radio_playing or force_include_radio or only_track_id == "music")
        ):
            try:
                radio_pcm = self.render_radio_offline(
                    project=proj,
                    vault=v,
                    duration_s=total_s,
                    start_s=start_s,
                    force_include=True,
                )
            except Exception:
                radio_pcm = None

        any_solo = (
            self._compute_any_audio_solo(off_strips, track_kinds, track_solo, video_tracks_with_audio)
            if respect_mute_solo
            else False
        )
        off_duck = _DuckEnvelope(sr=self.sr)
        duck_depth = float(_get_attr(master_st, "duck_depth_db", -9.0))
        duck_attack = float(_get_attr(master_st, "duck_attack_s", 0.02))
        duck_hold = float(_get_attr(master_st, "duck_hold_s", 0.15))
        duck_release = float(_get_attr(master_st, "duck_release_s", 0.35))

        # Process block-by-block using the exact same blocksize as live playback
        blk = self.blocksize
        pos = 0
        while pos < total_frames:
            n = min(blk, total_frames - pos)
            t_s = start_s + pos / float(self.sr)

            strip_inputs: dict[str, np.ndarray] = {
                sid: np.zeros((n, 2), dtype=np.float32) for sid in off_strips
            }
            if only_track_id != "music":
                self._mix_timeline_clips_into(
                    strip_inputs,
                    proj,
                    v,
                    t_s,
                    n,
                    only_track_id=only_track_id,
                    allow_decode=True,
                )

            if radio_pcm is not None and pos < radio_pcm.shape[0]:
                take = min(n, radio_pcm.shape[0] - pos)
                strip_inputs["music"][:take] += radio_pcm[pos : pos + take]

            master_sum, space_sum, echo_sum, _ = self._mix_strips_with_auto_ducking(
                strips=off_strips,
                strip_inputs=strip_inputs,
                frames=n,
                any_solo=any_solo,
                track_muted=track_muted,
                duck_env=off_duck,
                depth_db=duck_depth,
                attack_s=duck_attack,
                hold_s=duck_hold,
                release_s=duck_release,
                only_track_id=only_track_id,
                respect_mute_solo=respect_mute_solo,
            )

            out[pos : pos + n] = off_master.process(
                master_sum,
                space_send=space_sum,
                echo_send=echo_sum,
                bypass_master=bypass_master,
            )
            pos += n
            if progress_cb is not None:
                try:
                    progress_cb(min(1.0, pos / max(1, total_frames)))
                except Exception:
                    pass

        # Exact target_lufs integrated loudness match ahead of brickwall ceiling
        if want_lufs_norm and not bypass_master and only_track_id is None and total_frames > 0:
            out = self._normalize_buffer_to_target_lufs(
                out,
                target_lufs=off_master.target_lufs,
                ceiling_db=off_master.limiter.ceiling_db,
            )

        return out

    def _normalize_buffer_to_target_lufs(
        self,
        stereo: np.ndarray,
        target_lufs: float,
        ceiling_db: float = -1.0,
    ) -> np.ndarray:
        """Measure ITU-R BS.1770 loudness and apply makeup trim + brickwall ceiling."""
        x = ensure_stereo_f32(stereo)
        if x.shape[0] == 0 or float(np.max(np.abs(x))) < 1e-6:
            return x
        meter = BroadcastMeter(sr=self.sr)
        for pos in range(0, x.shape[0], 4096):
            meter.process(x[pos : pos + 4096])
        measured = meter.lufs_i
        if measured <= -69.0:
            measured = meter.lufs_s if meter.lufs_s > -69.0 else meter.lufs_m
        if measured <= -69.0:
            return x
        delta_db = clamp(float(target_lufs) - float(measured), -24.0, 24.0)
        if abs(delta_db) < 0.05:
            return x
        scaled = x * np.float32(db_to_lin(delta_db))
        lim = BrickwallLimiter(sr=self.sr, ceiling_db=ceiling_db, attack_s=0.001, release_s=0.12, ratio=20.0)
        out = np.empty_like(scaled)
        for pos in range(0, scaled.shape[0], self.blocksize):
            end = min(scaled.shape[0], pos + self.blocksize)
            out[pos:end] = hard_clip(lim.process(scaled[pos:end]), 1.0)
        return out

    def render_stems_zip(
        self,
        project: Any = None,
        vault: Any = None,
        bit_depth: int | None = None,
    ) -> bytes:
        """Render Master WAV + audible per-track & fixed-bus WAV stems (respecting mute/solo) into a ZIP."""
        proj = project if project is not None else self._get_project()
        v = vault if vault is not None else self._get_vault()
        if proj is None:
            return make_zip_bytes({})

        master_st = _get_attr(proj, "master", None)
        bits = int(bit_depth if bit_depth is not None else _get_attr(master_st, "wav_bit_depth", 24))
        base_name = _safe_filename(str(_get_attr(proj, "name", "VTX_Studio")))

        file_map: dict[str, bytes] = {}
        master_pcm = self.render_offline(proj, v, include_radio=True, bypass_master=False)
        file_map[f"{base_name}_00_Master.wav"] = encode_wav_bytes(
            master_pcm, sr=self.sr, bit_depth=bits, auto_float_on_clip=True
        )
        render_dur_s = master_pcm.shape[0] / float(self.sr) if master_pcm.shape[0] > 0 else None

        tracks = _get_attr(proj, "tracks", []) or []
        clips = _get_attr(proj, "clips", []) or []
        strips_map = _get_attr(proj, "strips", {}) or {}
        stem_idx = 1

        # 1. Per-track stems (both audio tracks AND video tracks with embedded audio), respecting mute/solo
        for trk in tracks:
            tid = str(_get_attr(trk, "id", ""))
            tname = _safe_filename(str(_get_attr(trk, "name", tid)))
            has_audio_clips = any(
                str(_get_attr(c, "track_id", "")) == tid
                and _get_attr(c, "kind", "audio") != "image"
                and not _get_attr(c, "muted", False)
                and not _get_attr(c, "audio_muted", False)
                for c in clips
            )
            if not has_audio_clips:
                continue
            stem_pcm = self.render_offline(
                proj,
                v,
                duration_s=render_dur_s,
                tail_s=0.0,
                include_radio=False,
                only_track_id=tid,
                bypass_master=True,
                respect_mute_solo=True,
            )
            if float(np.max(np.abs(stem_pcm))) <= 1e-6:
                continue
            file_map[f"{base_name}_{stem_idx:02d}_{tname}.wav"] = encode_wav_bytes(
                stem_pcm, sr=self.sr, bit_depth=bits, auto_float_on_clip=True
            )
            stem_idx += 1

        # 2. Fixed bus stems (`music` Radio, `veh`, `sfx`, `amb`) whenever non-silent & audible
        for fsid in FIXED_STRIP_IDS:
            st_obj = strips_map.get(fsid)
            sname = _safe_filename(str(_get_attr(st_obj, "name", fsid) if st_obj is not None else fsid))
            stem_pcm = self.render_offline(
                proj,
                v,
                duration_s=render_dur_s,
                tail_s=0.0,
                include_radio=(fsid == "music"),
                only_track_id=fsid,
                bypass_master=True,
                respect_mute_solo=True,
            )
            if float(np.max(np.abs(stem_pcm))) <= 1e-6:
                continue
            file_map[f"{base_name}_{stem_idx:02d}_{sname}.wav"] = encode_wav_bytes(
                stem_pcm, sr=self.sr, bit_depth=bits, auto_float_on_clip=True
            )
            stem_idx += 1

        return make_zip_bytes(file_map)

    def render_seamless_loop_wav(
        self,
        project: Any = None,
        vault: Any = None,
        loop_in_s: float | None = None,
        loop_out_s: float | None = None,
        bit_depth: int | None = None,
    ) -> bytes:
        """Render a tail-folded seamless WAV loop over `[loop_in_s, loop_out_s]` (including active Radio)."""
        proj = project if project is not None else self._get_project()
        v = vault if vault is not None else self._get_vault()
        if proj is None:
            return encode_wav_bytes(np.zeros((self.sr, 2), dtype=np.float32), sr=self.sr, bit_depth=24)

        li = float(_get_attr(proj, "loop_in_s", 0.0) if loop_in_s is None else loop_in_s)
        lo = float(_get_attr(proj, "loop_out_s", 8.0) if loop_out_s is None else loop_out_s)
        if lo <= li + 0.05:
            lo = li + 4.0
        loop_len_s = lo - li
        bpm = float(_get_attr(proj, "bpm", 120.0))
        bar_len = (60.0 / clamp(bpm, 30.0, 300.0)) * 4.0
        tail_s = min(6.0, bar_len * 2.0, loop_len_s)

        rendered = self.render_offline(
            proj,
            v,
            duration_s=loop_len_s + tail_s,
            start_s=li,
            tail_s=0.0,
            include_radio=True,
            bypass_master=False,
        )
        n = max(1, int(round(loop_len_s * self.sr)))
        out = rendered[:n].copy()
        tail = rendered[n:]
        fold_n = min(n, tail.shape[0])
        if fold_n > 0:
            out[:fold_n] += tail[:fold_n]
            np.clip(out, -1.0, 1.0, out=out)

        master_st = _get_attr(proj, "master", None)
        bits = int(bit_depth if bit_depth is not None else _get_attr(master_st, "wav_bit_depth", 24))
        return encode_wav_bytes(out, sr=self.sr, bit_depth=bits, auto_float_on_clip=True)
