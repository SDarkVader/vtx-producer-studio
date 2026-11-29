"""Pure NumPy/SciPy float32 48 kHz stateful block DSP primitives for VTX Producer Studio.

Both live WASAPI playback and offline rendering use these exact stateful primitives
so live audition and exported masters/stems produce identical audio with zero
discontinuities across block boundaries.
"""

from __future__ import annotations

import io
import math
import struct
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy.signal import lfilter

SAMPLE_RATE = 48000
_EPS = 1e-12
_SILENCE_THRESH = 1e-5  # -100 dBFS
_NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")

_IR_EXECUTOR_LOCK = threading.Lock()
_IR_EXECUTOR: ThreadPoolExecutor | None = None


def _get_ir_executor() -> ThreadPoolExecutor:
    global _IR_EXECUTOR
    with _IR_EXECUTOR_LOCK:
        if _IR_EXECUTOR is None:
            _IR_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vtx-ir-rebuild")
        return _IR_EXECUTOR


@dataclass(frozen=True)
class _ReverbIRData:
    ir_fft_l: np.ndarray
    ir_fft_r: np.ndarray
    n_parts: int
    ir_len: int
    decay: float
    damp_hz: float
    room_idx: int | None


def clamp(value: float, lo: float, hi: float) -> float:
    return lo if value < lo else hi if value > hi else value


def db_to_lin(db: float) -> float:
    if db <= -120.0:
        return 0.0
    return float(10.0 ** (db / 20.0))


def lin_to_db(lin: float) -> float:
    if lin <= 1e-9:
        return -120.0
    return float(20.0 * math.log10(lin))


def comp_cancel_db(threshold_db: float, ratio: float) -> float:
    """VTX auto-makeup cancel formula matching classic.html `compCancelDb`."""
    if ratio <= 1.0 or threshold_db >= 0.0:
        return 0.0
    return float(0.6 * threshold_db * (1.0 - 1.0 / ratio))


def ensure_stereo_f32(audio: np.ndarray) -> np.ndarray:
    """Normalize input array to contiguous float32 shape `(N, 2)`."""
    arr = np.asarray(audio, dtype=np.float32)
    if arr.ndim == 0:
        return np.zeros((0, 2), dtype=np.float32)
    if arr.ndim == 1:
        return np.column_stack((arr, arr)).astype(np.float32, copy=False)
    if arr.ndim == 2:
        if arr.shape[1] == 2:
            return np.ascontiguousarray(arr, dtype=np.float32)
        if arr.shape[1] == 1:
            return np.repeat(arr, 2, axis=1).astype(np.float32, copy=False)
        if arr.shape[0] == 2 and arr.shape[1] > 2:
            return np.ascontiguousarray(arr.T, dtype=np.float32)
        return np.ascontiguousarray(arr[:, :2], dtype=np.float32)
    raise ValueError(f"Expected 1D or 2D audio array, got shape {arr.shape}")


def hard_clip(block: np.ndarray, ceiling: float = 1.0) -> np.ndarray:
    """Hard clipper clamped strictly to `[-ceiling, +ceiling]`."""
    c = float(max(1e-4, ceiling))
    return np.clip(np.asarray(block, dtype=np.float32), -c, c).astype(np.float32, copy=False)


def ms_width(stereo: np.ndarray, width: float = 1.0) -> np.ndarray:
    """Mid/Side stereo width matrix (0=mono, 1=normal, 2=double sides)."""
    x = ensure_stereo_f32(stereo)
    if x.shape[0] == 0 or abs(width - 1.0) < 1e-6:
        return x.copy()
    w = clamp(float(width), 0.0, 2.0)
    a = 0.5 * (1.0 + w)
    b = 0.5 * (1.0 - w)
    left = x[:, 0]
    right = x[:, 1]
    out = np.empty_like(x)
    out[:, 0] = a * left + b * right
    out[:, 1] = b * left + a * right
    return out


def constant_power_pan(stereo: np.ndarray, pan: float = 0.0) -> np.ndarray:
    """Constant-power stereo pan (`-1.0`..`+1.0`): center is unity, hard side is +3 dB."""
    x = ensure_stereo_f32(stereo)
    if x.shape[0] == 0 or abs(pan) < 1e-6:
        return x.copy()
    p = clamp(float(pan), -1.0, 1.0)
    theta = (p + 1.0) * math.pi * 0.25
    gl = math.sqrt(2.0) * math.cos(theta)
    gr = math.sqrt(2.0) * math.sin(theta)
    out = np.empty_like(x)
    out[:, 0] = x[:, 0] * gl
    out[:, 1] = x[:, 1] * gr
    return out


class BiquadFilter:
    """Robert Bristow-Johnson Audio EQ Cookbook stateful stereo biquad filter."""

    def __init__(
        self,
        filter_type: str = "peaking",
        freq_hz: float = 1000.0,
        sr: int = SAMPLE_RATE,
        q: float = 0.70710678,
        gain_db: float = 0.0,
    ) -> None:
        self.sr = int(sr)
        self.filter_type = filter_type.lower()
        self.freq_hz = float(freq_hz)
        self.q = float(q)
        self.gain_db = float(gain_db)
        self.b = np.array([1.0, 0.0, 0.0], dtype=np.float64)
        self.a = np.array([1.0, 0.0, 0.0], dtype=np.float64)
        self._zi = np.zeros((2, 2), dtype=np.float64)
        self._bypass = False
        self._compute_coeffs()

    def reset(self) -> None:
        self._zi.fill(0.0)

    def update(
        self,
        freq_hz: float | None = None,
        q: float | None = None,
        gain_db: float | None = None,
        filter_type: str | None = None,
    ) -> None:
        changed = False
        if filter_type is not None and filter_type.lower() != self.filter_type:
            self.filter_type = filter_type.lower()
            changed = True
        if freq_hz is not None and abs(float(freq_hz) - self.freq_hz) > 1e-4:
            self.freq_hz = float(freq_hz)
            changed = True
        if q is not None and abs(float(q) - self.q) > 1e-4:
            self.q = float(q)
            changed = True
        if gain_db is not None and abs(float(gain_db) - self.gain_db) > 1e-4:
            self.gain_db = float(gain_db)
            changed = True
        if changed:
            self._compute_coeffs()

    def _compute_coeffs(self) -> None:
        nyq = 0.5 * self.sr
        ft = self.filter_type
        freq = clamp(self.freq_hz, 5.0, nyq * 0.96)
        q = max(0.05, self.q)
        gain_db = self.gain_db

        # Fast-path bypass when filter is effectively transparent
        if ft in ("peaking", "lowshelf", "highshelf") and abs(gain_db) < 1e-3:
            self.b = np.array([1.0, 0.0, 0.0], dtype=np.float64)
            self.a = np.array([1.0, 0.0, 0.0], dtype=np.float64)
            self._bypass = True
            return
        if ft == "highpass" and self.freq_hz <= 12.0:
            self.b = np.array([1.0, 0.0, 0.0], dtype=np.float64)
            self.a = np.array([1.0, 0.0, 0.0], dtype=np.float64)
            self._bypass = True
            return
        if ft == "lowpass" and self.freq_hz >= nyq * 0.83 and self.freq_hz >= 19500.0:
            self.b = np.array([1.0, 0.0, 0.0], dtype=np.float64)
            self.a = np.array([1.0, 0.0, 0.0], dtype=np.float64)
            self._bypass = True
            return

        self._bypass = False
        w0 = 2.0 * math.pi * freq / self.sr
        cos_w0 = math.cos(w0)
        sin_w0 = math.sin(w0)
        alpha = sin_w0 / (2.0 * q)

        if ft == "lowpass":
            b0 = (1.0 - cos_w0) * 0.5
            b1 = 1.0 - cos_w0
            b2 = (1.0 - cos_w0) * 0.5
            a0 = 1.0 + alpha
            a1 = -2.0 * cos_w0
            a2 = 1.0 - alpha
        elif ft == "highpass":
            b0 = (1.0 + cos_w0) * 0.5
            b1 = -(1.0 + cos_w0)
            b2 = (1.0 + cos_w0) * 0.5
            a0 = 1.0 + alpha
            a1 = -2.0 * cos_w0
            a2 = 1.0 - alpha
        elif ft == "bandpass":
            b0 = alpha
            b1 = 0.0
            b2 = -alpha
            a0 = 1.0 + alpha
            a1 = -2.0 * cos_w0
            a2 = 1.0 - alpha
        elif ft == "peaking":
            A = 10.0 ** (gain_db / 40.0)
            b0 = 1.0 + alpha * A
            b1 = -2.0 * cos_w0
            b2 = 1.0 - alpha * A
            a0 = 1.0 + alpha / A
            a1 = -2.0 * cos_w0
            a2 = 1.0 - alpha / A
        elif ft == "lowshelf":
            A = 10.0 ** (gain_db / 40.0)
            sqrt_a = math.sqrt(A)
            s = max(0.1, q)
            alpha_s = sin_w0 * 0.5 * math.sqrt(max(1e-6, (A + 1.0 / A) * (1.0 / s - 1.0) + 2.0))
            two_sq_alpha = 2.0 * sqrt_a * alpha_s
            b0 = A * ((A + 1.0) - (A - 1.0) * cos_w0 + two_sq_alpha)
            b1 = 2.0 * A * ((A - 1.0) - (A + 1.0) * cos_w0)
            b2 = A * ((A + 1.0) - (A - 1.0) * cos_w0 - two_sq_alpha)
            a0 = (A + 1.0) + (A - 1.0) * cos_w0 + two_sq_alpha
            a1 = -2.0 * ((A - 1.0) + (A + 1.0) * cos_w0)
            a2 = (A + 1.0) + (A - 1.0) * cos_w0 - two_sq_alpha
        elif ft == "highshelf":
            A = 10.0 ** (gain_db / 40.0)
            sqrt_a = math.sqrt(A)
            s = max(0.1, q)
            alpha_s = sin_w0 * 0.5 * math.sqrt(max(1e-6, (A + 1.0 / A) * (1.0 / s - 1.0) + 2.0))
            two_sq_alpha = 2.0 * sqrt_a * alpha_s
            b0 = A * ((A + 1.0) + (A - 1.0) * cos_w0 + two_sq_alpha)
            b1 = -2.0 * A * ((A - 1.0) + (A + 1.0) * cos_w0)
            b2 = A * ((A + 1.0) + (A - 1.0) * cos_w0 - two_sq_alpha)
            a0 = (A + 1.0) - (A - 1.0) * cos_w0 + two_sq_alpha
            a1 = 2.0 * ((A - 1.0) - (A + 1.0) * cos_w0)
            a2 = (A + 1.0) - (A - 1.0) * cos_w0 - two_sq_alpha
        else:
            raise ValueError(f"Unsupported BiquadFilter type: {ft}")

        inv_a0 = 1.0 / a0
        self.b = np.array([b0 * inv_a0, b1 * inv_a0, b2 * inv_a0], dtype=np.float64)
        self.a = np.array([1.0, a1 * inv_a0, a2 * inv_a0], dtype=np.float64)

    def process(self, stereo: np.ndarray) -> np.ndarray:
        x = ensure_stereo_f32(stereo)
        if x.shape[0] == 0 or self._bypass:
            return x
        y, zf = lfilter(self.b, self.a, x.astype(np.float64), axis=0, zi=self._zi)
        self._zi = zf
        return y.astype(np.float32)


class Compressor:
    """Stateful RMS/peak stereo dynamics compressor with VTX auto-makeup cancel.

    Unlike browser `DynamicsCompressorNode` (which silently injects positive makeup
    gain that classic.html had to cancel with `compCancelDb`), this native compressor
    applies clean downward gain reduction (gain <= 0 dB) and exposes `comp_cancel_db`
    and `gain_reduction_db` for exact VTX metering and UI compatibility.
    """

    def __init__(
        self,
        sr: int = SAMPLE_RATE,
        threshold_db: float = -18.0,
        ratio: float = 3.0,
        attack_s: float = 0.01,
        release_s: float = 0.12,
        detector: str = "rms",
        auto_cancel: bool = True,
    ) -> None:
        self.sr = int(sr)
        self.threshold_db = float(threshold_db)
        self.ratio = float(max(1.0, ratio))
        self.attack_s = float(max(0.0005, attack_s))
        self.release_s = float(max(0.005, release_s))
        self.detector = detector.lower()
        self.auto_cancel = bool(auto_cancel)
        self._env = 0.0
        self.gain_reduction_db = 0.0

    def reset(self) -> None:
        self._env = 0.0
        self.gain_reduction_db = 0.0

    def update(
        self,
        threshold_db: float | None = None,
        ratio: float | None = None,
        attack_s: float | None = None,
        release_s: float | None = None,
    ) -> None:
        if threshold_db is not None:
            self.threshold_db = float(threshold_db)
        if ratio is not None:
            self.ratio = float(max(1.0, ratio))
        if attack_s is not None:
            self.attack_s = float(max(0.0005, attack_s))
        if release_s is not None:
            self.release_s = float(max(0.005, release_s))

    @property
    def auto_makeup_cancel_db(self) -> float:
        return comp_cancel_db(self.threshold_db, self.ratio)

    def process(self, stereo: np.ndarray) -> np.ndarray:
        out, _ = self.process_with_gr(stereo)
        return out

    def process_with_gr(self, stereo: np.ndarray) -> tuple[np.ndarray, float]:
        x = ensure_stereo_f32(stereo)
        n = x.shape[0]
        if n == 0:
            return x, self.gain_reduction_db
        if self.ratio <= 1.001 or self.threshold_db >= -0.01:
            self._env *= math.exp(-n / max(1.0, self.release_s * self.sr))
            self.gain_reduction_db = 0.0
            return x, 0.0

        # Sub-block envelope follower (32 samples = 0.67 ms at 48 kHz)
        hop = 32
        n_hops = (n + hop - 1) // hop
        att_coeff = math.exp(-hop / max(1.0, self.attack_s * self.sr))
        rel_coeff = math.exp(-hop / max(1.0, self.release_s * self.sr))

        # Compute linked stereo detector level per sub-block
        if self.detector == "peak":
            abs_mono = np.maximum(np.abs(x[:, 0]), np.abs(x[:, 1]))
            pad = n_hops * hop - n
            if pad:
                abs_mono = np.pad(abs_mono, (0, pad))
            levels = abs_mono.reshape(n_hops, hop).max(axis=1)
        else:
            sq = 0.5 * (x[:, 0] * x[:, 0] + x[:, 1] * x[:, 1])
            pad = n_hops * hop - n
            if pad:
                sq = np.pad(sq, (0, pad))
            levels = np.sqrt(sq.reshape(n_hops, hop).mean(axis=1) + _EPS)

        env = self._env
        envs = np.empty(n_hops, dtype=np.float64)
        for i in range(n_hops):
            lvl = float(levels[i])
            coeff = att_coeff if lvl > env else rel_coeff
            env = lvl + (env - lvl) * coeff
            envs[i] = env
        self._env = env

        env_db = 20.0 * np.log10(np.maximum(envs, 1e-9))
        over_db = np.maximum(0.0, env_db - self.threshold_db)
        gr_db = -over_db * (1.0 - 1.0 / self.ratio)
        if not self.auto_cancel:
            # Optional positive auto-makeup if explicitly requested
            gr_db = gr_db - comp_cancel_db(self.threshold_db, self.ratio)
        gains_hop = np.power(10.0, gr_db / 20.0).astype(np.float32)

        # Interpolate per-sample gain smoothly across sub-blocks
        if n_hops == 1:
            gain_curve = np.full(n, gains_hop[0], dtype=np.float32)
        else:
            centers = (np.arange(n_hops, dtype=np.float32) + 0.5) * hop
            sample_idx = np.arange(n, dtype=np.float32)
            gain_curve = np.interp(sample_idx, centers, gains_hop).astype(np.float32)

        self.gain_reduction_db = float(np.min(gr_db)) if gr_db.size else 0.0
        out = x * gain_curve[:, np.newaxis]
        return out.astype(np.float32, copy=False), self.gain_reduction_db


class BrickwallLimiter:
    """Fast 20:1 peak brickwall limiter (1 ms attack, ceiling dB, GR readout)."""

    def __init__(
        self,
        sr: int = SAMPLE_RATE,
        ceiling_db: float = -1.0,
        attack_s: float = 0.001,
        release_s: float = 0.12,
        ratio: float = 20.0,
        enabled: bool = True,
    ) -> None:
        self.sr = int(sr)
        self.ceiling_db = float(ceiling_db)
        self.attack_s = float(max(0.0002, attack_s))
        self.release_s = float(max(0.01, release_s))
        self.ratio = float(max(1.0, ratio))
        self.enabled = bool(enabled)
        self._gain = 1.0
        self.gain_reduction_db = 0.0

    def reset(self) -> None:
        self._gain = 1.0
        self.gain_reduction_db = 0.0

    def update(
        self,
        ceiling_db: float | None = None,
        enabled: bool | None = None,
        release_s: float | None = None,
    ) -> None:
        if ceiling_db is not None:
            self.ceiling_db = float(ceiling_db)
        if enabled is not None:
            self.enabled = bool(enabled)
        if release_s is not None:
            self.release_s = float(max(0.01, release_s))

    @property
    def auto_makeup_cancel_db(self) -> float:
        return comp_cancel_db(self.ceiling_db, self.ratio) if self.enabled else 0.0

    def process(self, stereo: np.ndarray) -> np.ndarray:
        out, _ = self.process_with_gr(stereo)
        return out

    def process_with_gr(self, stereo: np.ndarray) -> tuple[np.ndarray, float]:
        x = ensure_stereo_f32(stereo)
        n = x.shape[0]
        if n == 0 or not self.enabled:
            self.gain_reduction_db = 0.0
            return x, 0.0

        ceil_lin = db_to_lin(self.ceiling_db)
        if ceil_lin <= 1e-6:
            self.gain_reduction_db = -120.0
            return np.zeros_like(x), -120.0

        hop = 8  # 0.167 ms resolution for brickwall limiting
        n_hops = (n + hop - 1) // hop
        att = math.exp(-hop / max(1.0, self.attack_s * self.sr))
        rel = math.exp(-hop / max(1.0, self.release_s * self.sr))

        peaks = np.maximum(np.abs(x[:, 0]), np.abs(x[:, 1]))
        pad = n_hops * hop - n
        if pad:
            peaks = np.pad(peaks, (0, pad))
        hop_peaks = peaks.reshape(n_hops, hop).max(axis=1)

        g = self._gain
        gains = np.empty(n_hops, dtype=np.float32)
        inv_ratio = 1.0 / self.ratio
        for i in range(n_hops):
            pk = float(hop_peaks[i])
            if pk > ceil_lin:
                over = pk / ceil_lin
                target_g = (over ** (inv_ratio - 1.0))
                # Ensure brickwall ceiling safety
                target_g = min(target_g, ceil_lin / pk)
            else:
                target_g = 1.0
            coeff = att if target_g < g else rel
            g = target_g + (g - target_g) * coeff
            if pk * g > ceil_lin:
                g = ceil_lin / pk
            gains[i] = g
        self._gain = g

        if n_hops == 1:
            g_curve = np.full(n, gains[0], dtype=np.float32)
        else:
            centers = (np.arange(n_hops, dtype=np.float32) + 0.5) * hop
            g_curve = np.interp(np.arange(n, dtype=np.float32), centers, gains).astype(np.float32)

        out = x * g_curve[:, np.newaxis]
        # Safety micro-clamp to ceiling so inter-hop spikes never escape
        np.clip(out, -ceil_lin, ceil_lin, out=out)
        min_g = float(np.min(gains)) if gains.size else 1.0
        self.gain_reduction_db = lin_to_db(min_g) if min_g < 0.9999 else 0.0
        return out.astype(np.float32, copy=False), self.gain_reduction_db


class ConvolverReverb:
    """Algorithmic stereo impulse response builder + stateful overlap-add FFT convolver.

    Features:
    - Zero-CPU idle bypass when input energy AND reverb tail are below -100 dB.
    - Lock-free background IR rebuild + atomic swap when `decay`/`damp_hz`/`room_idx`
      change on live instances so the PortAudio callback NEVER blocks or resets mid-tail.
    """

    ROOMS = ((0.5, 9.0), (1.0, 6.0), (2.2, 3.2), (4.0, 1.9))

    def __init__(
        self,
        sr: int = SAMPLE_RATE,
        decay: float = 1.8,
        damp_hz: float = 4500.0,
        room_idx: int | None = None,
        seed: int = 1337,
        async_rebuild: bool = True,
    ) -> None:
        self.sr = int(sr)
        self.decay = float(clamp(decay, 0.15, 6.0))
        self.damp_hz = float(clamp(damp_hz, 400.0, 18000.0))
        self.room_idx = room_idx
        self.seed = int(seed)
        self.async_rebuild = bool(async_rebuild)

        self._part_size = 1024
        self._fft_size = 2048
        self._ir_gen = 0
        self._ir_lock = threading.Lock()
        self._pending_ir: _ReverbIRData | None = None

        self._ir_fft_l: np.ndarray = np.zeros((1, self._fft_size // 2 + 1), dtype=np.complex128)
        self._ir_fft_r: np.ndarray = np.zeros((1, self._fft_size // 2 + 1), dtype=np.complex128)
        self._n_parts = 1
        self._ir_len = 64
        self._fdl_l: list[np.ndarray] = []
        self._fdl_r: list[np.ndarray] = []
        self._past_out = np.zeros((self._part_size, 2), dtype=np.float32)
        self._prev_tail = np.zeros((self._part_size, 2), dtype=np.float32)
        self._cur_in = np.zeros((self._part_size, 2), dtype=np.float32)
        self._cur_fill = 0
        self._tail_samples_left = 0
        self._silent_tail_blocks = 0

        initial_ir = self._compute_ir_data(self.decay, self.damp_hz, self.room_idx)
        self._install_ir_data(initial_ir, reset_state=True)

    @property
    def is_idle(self) -> bool:
        return self._tail_samples_left <= 0

    def _compute_ir_data(
        self,
        decay: float,
        damp_hz: float,
        room_idx: int | None,
    ) -> _ReverbIRData:
        rng = np.random.default_rng(self.seed)
        if room_idx is not None and 0 <= room_idx < len(self.ROOMS):
            sec, rate = self.ROOMS[room_idx]
        else:
            sec = clamp(decay, 0.25, 4.5)
            rate = 6.9 / max(0.25, sec)  # -60 dB at `sec`

        n = max(64, int(self.sr * sec))
        t = np.arange(n, dtype=np.float64) / self.sr
        env = np.exp(-rate * t) * 0.25
        ir_l = rng.uniform(-1.0, 1.0, n) * env
        ir_r = rng.uniform(-1.0, 1.0, n) * env

        # Apply lowpass damping across IR
        rc = 1.0 / (2.0 * math.pi * damp_hz)
        dt = 1.0 / self.sr
        alpha = dt / (rc + dt)
        b = np.array([alpha], dtype=np.float64)
        a = np.array([1.0, -(1.0 - alpha)], dtype=np.float64)
        ir_l = lfilter(b, a, ir_l)
        ir_r = lfilter(b, a, ir_r)

        # Smooth tiny 4 ms attack fade so impulse never clicks
        att_n = min(n, int(0.004 * self.sr))
        if att_n > 1:
            ramp = np.linspace(0.0, 1.0, att_n)
            ir_l[:att_n] *= ramp
            ir_r[:att_n] *= ramp

        ir = np.column_stack((ir_l, ir_r)).astype(np.float32)
        p = self._part_size
        n_fft = p * 2
        n_parts = max(1, (n + p - 1) // p)
        padded = np.zeros((n_parts * p, 2), dtype=np.float32)
        padded[:n] = ir
        parts_l = padded[:, 0].reshape(n_parts, p)
        parts_r = padded[:, 1].reshape(n_parts, p)
        ir_fft_l = np.fft.rfft(parts_l, n=n_fft, axis=1)
        ir_fft_r = np.fft.rfft(parts_r, n=n_fft, axis=1)
        return _ReverbIRData(
            ir_fft_l=ir_fft_l,
            ir_fft_r=ir_fft_r,
            n_parts=n_parts,
            ir_len=n,
            decay=decay,
            damp_hz=damp_hz,
            room_idx=room_idx,
        )

    def _install_ir_data(self, data: _ReverbIRData, reset_state: bool = False) -> None:
        bins = self._fft_size // 2 + 1
        self._ir_fft_l = data.ir_fft_l
        self._ir_fft_r = data.ir_fft_r
        self._ir_len = data.ir_len
        old_n = self._n_parts
        new_n = data.n_parts
        self._n_parts = new_n
        if reset_state or not self._fdl_l:
            self.reset()
        elif new_n != old_n:
            # Smoothly resize FDL without wiping existing history mid-callback
            if new_n > len(self._fdl_l):
                pad = new_n - len(self._fdl_l)
                self._fdl_l.extend(np.zeros(bins, dtype=np.complex128) for _ in range(pad))
                self._fdl_r.extend(np.zeros(bins, dtype=np.complex128) for _ in range(pad))
            else:
                del self._fdl_l[new_n:]
                del self._fdl_r[new_n:]

    def _consume_pending_ir(self) -> None:
        pending = self._pending_ir
        if pending is not None:
            self._pending_ir = None
            self._install_ir_data(pending, reset_state=False)

    def reset(self) -> None:
        p = self._part_size
        bins = self._fft_size // 2 + 1
        self._fdl_l = [np.zeros(bins, dtype=np.complex128) for _ in range(self._n_parts)]
        self._fdl_r = [np.zeros(bins, dtype=np.complex128) for _ in range(self._n_parts)]
        self._past_out = np.zeros((p, 2), dtype=np.float32)
        self._prev_tail = np.zeros((p, 2), dtype=np.float32)
        self._cur_in = np.zeros((p, 2), dtype=np.float32)
        self._cur_fill = 0
        self._tail_samples_left = 0
        self._silent_tail_blocks = 0

    def _commit_block(self, xl: np.ndarray, xr: np.ndarray, cur_tail_l: np.ndarray, cur_tail_r: np.ndarray) -> None:
        """Advance FDL by one full partition and precompute past contribution for next block."""
        p = self._part_size
        n_fft = self._fft_size
        self._fdl_l.pop()
        self._fdl_l.insert(0, xl)
        self._fdl_r.pop()
        self._fdl_r.insert(0, xr)

        next_past = np.zeros((p, 2), dtype=np.float32)
        next_past[:, 0] = cur_tail_l + self._prev_tail[:, 0]
        next_past[:, 1] = cur_tail_r + self._prev_tail[:, 1]

        if self._n_parts > 1:
            fdl_l_arr = np.asarray(self._fdl_l[:-1])
            fdl_r_arr = np.asarray(self._fdl_r[:-1])
            acc_l = np.sum(fdl_l_arr * self._ir_fft_l[1:], axis=0)
            acc_r = np.sum(fdl_r_arr * self._ir_fft_r[1:], axis=0)
            yl = np.fft.irfft(acc_l, n=n_fft).astype(np.float32)
            yr = np.fft.irfft(acc_r, n=n_fft).astype(np.float32)
            next_past[:, 0] += yl[:p]
            next_past[:, 1] += yr[:p]
            self._prev_tail[:, 0] = yl[p:]
            self._prev_tail[:, 1] = yr[p:]
        else:
            self._prev_tail.fill(0.0)

        self._past_out = next_past

    def update(
        self,
        decay: float | None = None,
        damp_hz: float | None = None,
        room_idx: int | None = None,
        sync: bool | None = None,
    ) -> None:
        changed = False
        new_room = self.room_idx
        new_decay = self.decay
        new_damp = self.damp_hz

        if room_idx is not None and room_idx != self.room_idx:
            new_room = room_idx
            changed = True
        if decay is not None and abs(float(decay) - self.decay) > 0.05:
            new_decay = float(clamp(decay, 0.15, 6.0))
            if room_idx is None:
                new_room = None
            changed = True
        if damp_hz is not None and abs(float(damp_hz) - self.damp_hz) > 25.0:
            new_damp = float(clamp(damp_hz, 400.0, 18000.0))
            changed = True

        if not changed:
            return

        self.room_idx = new_room
        self.decay = new_decay
        self.damp_hz = new_damp

        run_sync = (not self.async_rebuild) if sync is None else bool(sync)
        if run_sync:
            with self._ir_lock:
                self._ir_gen += 1
            data = self._compute_ir_data(new_decay, new_damp, new_room)
            self._pending_ir = None
            self._install_ir_data(data, reset_state=False)
            return

        # Lock-free background rebuild with generation coalescing
        with self._ir_lock:
            self._ir_gen += 1
            gen = self._ir_gen

        def _bg_build() -> None:
            if gen != self._ir_gen:
                return
            data = self._compute_ir_data(new_decay, new_damp, new_room)
            if gen == self._ir_gen:
                self._pending_ir = data

        try:
            _get_ir_executor().submit(_bg_build)
        except Exception:
            data = self._compute_ir_data(new_decay, new_damp, new_room)
            self._pending_ir = data

    def process(self, stereo: np.ndarray) -> np.ndarray:
        """Zero-latency sample-exact partitioned FFT convolution with -100 dB idle bypass."""
        x = ensure_stereo_f32(stereo)
        n = x.shape[0]
        if n == 0:
            return x

        self._consume_pending_ir()

        in_peak = float(np.max(np.abs(x)))
        if in_peak > _SILENCE_THRESH:
            self._tail_samples_left = max(self._tail_samples_left, self._ir_len + self._part_size * 2)
            self._silent_tail_blocks = 0
        elif self._tail_samples_left <= 0:
            # Completely silent input AND tail decayed below -100 dB -> 0% CPU bypass
            return np.zeros((n, 2), dtype=np.float32)

        p = self._part_size
        n_fft = self._fft_size
        out = np.empty((n, 2), dtype=np.float32)
        pos = 0
        while pos < n:
            space = p - self._cur_fill
            take = min(space, n - pos)
            start_i = self._cur_fill
            end_i = start_i + take

            self._cur_in[start_i:end_i] = x[pos : pos + take]
            if end_i < p:
                self._cur_in[end_i:].fill(0.0)

            xl = np.fft.rfft(self._cur_in[:, 0], n=n_fft)
            xr = np.fft.rfft(self._cur_in[:, 1], n=n_fft)
            y0_l = np.fft.irfft(xl * self._ir_fft_l[0], n=n_fft).astype(np.float32)
            y0_r = np.fft.irfft(xr * self._ir_fft_r[0], n=n_fft).astype(np.float32)

            out[pos : pos + take, 0] = y0_l[start_i:end_i] + self._past_out[start_i:end_i, 0]
            out[pos : pos + take, 1] = y0_r[start_i:end_i] + self._past_out[start_i:end_i, 1]

            self._cur_fill = end_i
            if self._cur_fill == p:
                self._commit_block(xl, xr, y0_l[p:], y0_r[p:])
                self._cur_in.fill(0.0)
                self._cur_fill = 0
            pos += take

        if in_peak <= _SILENCE_THRESH:
            self._tail_samples_left = max(0, self._tail_samples_left - n)
            if float(np.max(np.abs(out))) <= _SILENCE_THRESH:
                self._silent_tail_blocks += 1
                if self._silent_tail_blocks >= 4 or self._tail_samples_left <= 0:
                    self.reset()
            else:
                self._silent_tail_blocks = 0
        return out

    def process_exact(self, stereo: np.ndarray) -> np.ndarray:
        """Alias to `process` (now sample-exact for all block sizes)."""
        return self.process(stereo)


class StereoEcho:
    """Stateful stereo delay line with lowpass-filtered feedback and -100 dB idle bypass."""

    def __init__(
        self,
        sr: int = SAMPLE_RATE,
        delay_s: float = 0.32,
        feedback: float = 0.35,
        tone_hz: float = 3200.0,
        max_delay_s: float = 2.0,
    ) -> None:
        self.sr = int(sr)
        self.max_delay_samples = max(64, int(max_delay_s * self.sr))
        self.delay_s = float(clamp(delay_s, 0.01, max_delay_s - 0.01))
        self.feedback = float(clamp(feedback, 0.0, 0.92))
        self.tone_hz = float(clamp(tone_hz, 200.0, 18000.0))
        self._buf = np.zeros((self.max_delay_samples, 2), dtype=np.float32)
        self._write_idx = 0
        self._lp = BiquadFilter("lowpass", self.tone_hz, sr=self.sr, q=0.707)
        self._tail_samples_left = 0

    @property
    def is_idle(self) -> bool:
        return self._tail_samples_left <= 0

    def reset(self) -> None:
        self._buf.fill(0.0)
        self._write_idx = 0
        self._lp.reset()
        self._tail_samples_left = 0

    def update(
        self,
        delay_s: float | None = None,
        feedback: float | None = None,
        tone_hz: float | None = None,
    ) -> None:
        if delay_s is not None:
            max_s = (self.max_delay_samples - 2) / self.sr
            self.delay_s = float(clamp(delay_s, 0.01, max_s))
        if feedback is not None:
            self.feedback = float(clamp(feedback, 0.0, 0.92))
        if tone_hz is not None:
            self.tone_hz = float(clamp(tone_hz, 200.0, 18000.0))
            self._lp.update(freq_hz=self.tone_hz)

    def _estimate_tail_samples(self) -> int:
        delay_samples = max(1, min(self.max_delay_samples - 1, int(round(self.delay_s * self.sr))))
        if self.feedback <= 1e-4:
            return delay_samples + 512
        # Number of repeats for feedback^k <= 1e-5 (-100 dB)
        repeats = min(64, max(1, int(math.ceil(-5.0 / math.log10(max(self.feedback, 1e-3))))))
        return repeats * delay_samples + 512

    def process(self, stereo: np.ndarray) -> np.ndarray:
        """Process stereo input and return the wet delayed+damped signal."""
        x = ensure_stereo_f32(stereo)
        n = x.shape[0]
        if n == 0:
            return x

        in_peak = float(np.max(np.abs(x)))
        if in_peak > _SILENCE_THRESH:
            self._tail_samples_left = max(self._tail_samples_left, self._estimate_tail_samples())
        elif self._tail_samples_left <= 0:
            return np.zeros((n, 2), dtype=np.float32)

        delay_samples = max(1, min(self.max_delay_samples - 1, int(round(self.delay_s * self.sr))))
        out = np.empty((n, 2), dtype=np.float32)
        pos = 0
        while pos < n:
            chunk = min(delay_samples, n - pos)
            w = self._write_idx
            r = (w - delay_samples) % self.max_delay_samples

            if r + chunk <= self.max_delay_samples:
                delayed = self._buf[r : r + chunk].copy()
            else:
                first = self.max_delay_samples - r
                delayed = np.vstack((self._buf[r:], self._buf[: chunk - first]))

            damped = self._lp.process(delayed)
            out[pos : pos + chunk] = damped

            to_write = x[pos : pos + chunk] + damped * self.feedback
            if w + chunk <= self.max_delay_samples:
                self._buf[w : w + chunk] = to_write
            else:
                first = self.max_delay_samples - w
                self._buf[w:] = to_write[:first]
                self._buf[: chunk - first] = to_write[first:]

            self._write_idx = (w + chunk) % self.max_delay_samples
            pos += chunk

        if in_peak <= _SILENCE_THRESH:
            self._tail_samples_left = max(0, self._tail_samples_left - n)
            if self._tail_samples_left <= 0 and float(np.max(np.abs(out))) <= _SILENCE_THRESH:
                self.reset()
        return out


class TanhDrive:
    """Level-compensated wet/dry tanh saturation matching classic.html `setDrive`."""

    def __init__(self, drive: float = 0.0, mix: float | None = None) -> None:
        self.drive = float(clamp(drive, 0.0, 1.0))
        self.mix = None if mix is None else float(clamp(mix, 0.0, 1.0))

    def update(self, drive: float | None = None, mix: float | None = None) -> None:
        if drive is not None:
            self.drive = float(clamp(drive, 0.0, 1.0))
        if mix is not None:
            self.mix = float(clamp(mix, 0.0, 1.0))

    def process(self, stereo: np.ndarray) -> np.ndarray:
        x = ensure_stereo_f32(stereo)
        if x.shape[0] == 0 or self.drive <= 1e-4:
            return x
        v = self.drive
        k = 1.0 + v * 30.0
        norm = 1.0 / math.tanh(k)
        sat = np.tanh(k * x) * norm
        if self.mix is None:
            wet = v / (k ** 0.6)
            dry = 1.0 - v * 0.7
            return (x * dry + sat * wet).astype(np.float32)
        m = self.mix
        wet = m / (k ** 0.45)
        dry = 1.0 - m * 0.65
        return (x * dry + sat * wet).astype(np.float32)


class LfoWobble:
    """Modulated fractional delay line for tape flutter / underwater wobble."""

    def __init__(
        self,
        sr: int = SAMPLE_RATE,
        depth: float = 0.0,
        rate_hz: float = 3.0,
        base_delay_s: float = 0.008,
    ) -> None:
        self.sr = int(sr)
        self.depth = float(clamp(depth, 0.0, 1.0))
        self.rate_hz = float(clamp(rate_hz, 0.1, 20.0))
        self.base_delay_s = float(base_delay_s)
        self._buf_len = max(1024, int(0.06 * self.sr))
        self._buf = np.zeros((self._buf_len, 2), dtype=np.float32)
        self._write_idx = 0
        self._phase = 0.0

    def reset(self) -> None:
        self._buf.fill(0.0)
        self._write_idx = 0
        self._phase = 0.0

    def update(self, depth: float | None = None, rate_hz: float | None = None) -> None:
        if depth is not None:
            self.depth = float(clamp(depth, 0.0, 1.0))
        if rate_hz is not None:
            self.rate_hz = float(clamp(rate_hz, 0.1, 20.0))

    def process(self, stereo: np.ndarray) -> np.ndarray:
        x = ensure_stereo_f32(stereo)
        n = x.shape[0]
        if n == 0 or self.depth <= 1e-4:
            # Still advance phase smoothly
            self._phase = (self._phase + 2.0 * math.pi * self.rate_hz * n / self.sr) % (2.0 * math.pi)
            return x

        buf_len = self._buf_len
        idx = np.arange(n, dtype=np.float64)
        w_positions = (self._write_idx + np.arange(n, dtype=np.int64)) % buf_len

        # Write incoming samples into circular buffer
        if self._write_idx + n <= buf_len:
            self._buf[self._write_idx : self._write_idx + n] = x
        else:
            # Chunked wrap write (handles arbitrary n even > buf_len)
            for start in range(0, n, buf_len):
                end = min(n, start + buf_len)
                seg_n = end - start
                w0 = (self._write_idx + start) % buf_len
                if w0 + seg_n <= buf_len:
                    self._buf[w0 : w0 + seg_n] = x[start:end]
                else:
                    first = buf_len - w0
                    self._buf[w0:] = x[start : start + first]
                    self._buf[: seg_n - first] = x[start + first : end]

        phases = self._phase + (2.0 * math.pi * self.rate_hz / self.sr) * idx
        self._phase = float((self._phase + 2.0 * math.pi * self.rate_hz * n / self.sr) % (2.0 * math.pi))

        # Modulated delay in samples (classic.html: base 8 ms ± depth * 1 ms)
        delay_s = self.base_delay_s + np.sin(phases) * (self.depth * 0.001)
        delay_samp = np.clip(delay_s * self.sr, 1.0, buf_len - 2.0)

        read_pos = (w_positions.astype(np.float64) - delay_samp) % buf_len
        i0 = np.floor(read_pos).astype(np.int64) % buf_len
        i1 = (i0 + 1) % buf_len
        frac = (read_pos - np.floor(read_pos)).astype(np.float32)[:, np.newaxis]

        out = self._buf[i0] * (1.0 - frac) + self._buf[i1] * frac
        self._write_idx = int((self._write_idx + n) % buf_len)
        return out.astype(np.float32, copy=False)


def resample_stereo(stereo: np.ndarray, rate: float, target_len: int | None = None) -> np.ndarray:
    """Resample stereo float32 audio by playback rate (linear interpolation, fast & clean)."""
    x = ensure_stereo_f32(stereo)
    n = x.shape[0]
    if n == 0:
        return x.copy()
    rate = clamp(float(rate), 0.125, 8.0)
    out_n = int(target_len) if target_len is not None else max(1, int(round(n / rate)))
    if out_n == n and abs(rate - 1.0) < 1e-4:
        return x.copy()
    if n == 1:
        return np.repeat(x, out_n, axis=0).astype(np.float32)
    pos = np.linspace(0.0, n - 1, out_n, dtype=np.float64)
    i0 = np.floor(pos).astype(np.int64)
    i1 = np.minimum(i0 + 1, n - 1)
    frac = (pos - i0).astype(np.float32)[:, np.newaxis]
    return (x[i0] * (1.0 - frac) + x[i1] * frac).astype(np.float32)


def time_stretch_wsola(
    stereo: np.ndarray,
    speed: float,
    sr: int = SAMPLE_RATE,
    target_len: int | None = None,
) -> np.ndarray:
    """Fast phase-aligned WSOLA time-stretch preserving pitch across arbitrary speed ratios.

    `speed > 1.0` shortens duration (faster playback); `speed < 1.0` lengthens duration.
    Uses decimated cross-correlation search around each analysis hop to avoid comb filtering.
    """
    x = ensure_stereo_f32(stereo)
    n = x.shape[0]
    speed = clamp(float(speed), 0.2, 4.5)
    out_target = int(target_len) if target_len is not None else max(1, int(round(n / speed)))
    if n == 0:
        return np.zeros((0, 2), dtype=np.float32)
    if abs(speed - 1.0) < 1e-3 and out_target == n:
        return x.copy()
    if n < 128 or out_target < 64:
        return resample_stereo(x, rate=n / max(1.0, float(out_target)), target_len=out_target)

    # Choose grain window scaled to sample rate (~42.7 ms at 48 kHz) and input length
    win_len = min(2048, max(128, (n // 2) & ~3))
    syn_hop = max(32, win_len // 4)  # 75% overlap for smooth Hann OLA
    search = min(192, syn_hop // 2)
    decim = 4 if syn_hop >= 256 else 1

    win = np.hanning(win_len).astype(np.float32)[:, np.newaxis]
    mono = (0.5 * (x[:, 0] + x[:, 1])).astype(np.float32)

    n_frames = max(1, int(math.ceil(max(0, out_target - win_len) / float(syn_hop))) + 1)
    out_len = (n_frames - 1) * syn_hop + win_len
    out = np.zeros((out_len, 2), dtype=np.float32)
    norm = np.zeros((out_len, 1), dtype=np.float32)

    # Frame 0 starts at sample 0
    g0 = x[:win_len]
    if g0.shape[0] < win_len:
        g0 = np.pad(g0, ((0, win_len - g0.shape[0]), (0, 0)))
    out[:win_len] += g0 * win
    norm[:win_len] += win

    prev_a0 = 0
    cmp_len = syn_hop

    for i in range(1, n_frames):
        s0 = i * syn_hop
        nom_a0 = int(round(s0 * speed))

        # Ideal natural continuation starts at prev_a0 + syn_hop
        nat_start = prev_a0 + syn_hop
        best_a0 = min(max(0, nom_a0), max(0, n - win_len))

        if search > 0 and nat_start + cmp_len <= n and n >= win_len + 2 * search:
            lo = max(0, nom_a0 - search)
            hi = min(n - win_len, nom_a0 + search)
            if hi > lo:
                ref = mono[nat_start : nat_start + cmp_len : decim]
                cand = mono[lo : hi + cmp_len : decim]
                ref_n = ref.shape[0]
                if cand.shape[0] >= ref_n and ref_n >= 8:
                    corr = np.correlate(cand, ref, mode="valid")
                    if corr.size > 0:
                        best_idx = int(np.argmax(corr))
                        best_a0 = min(hi, lo + best_idx * decim)

        grain = x[best_a0 : best_a0 + win_len]
        if grain.shape[0] < win_len:
            grain = np.pad(grain, ((0, win_len - grain.shape[0]), (0, 0)))
        out[s0 : s0 + win_len] += grain * win
        norm[s0 : s0 + win_len] += win
        prev_a0 = best_a0

    out /= np.maximum(norm, 1e-4)
    if out.shape[0] >= out_target:
        return out[:out_target].astype(np.float32, copy=False)
    padded = np.zeros((out_target, 2), dtype=np.float32)
    padded[: out.shape[0]] = out
    return padded


def pitch_shift_preserve_duration(
    stereo: np.ndarray,
    sr: int = SAMPLE_RATE,
    semitones: float = 0.0,
) -> np.ndarray:
    """Shift pitch by `semitones` while preserving the EXACT input sample length (A/V sync safe)."""
    x = ensure_stereo_f32(stereo)
    orig_n = x.shape[0]
    if orig_n <= 1 or abs(float(semitones)) < 1e-3:
        return x.copy()
    st = clamp(float(semitones), -24.0, 24.0)
    pitch_ratio = 2.0 ** (st / 12.0)
    # Resample by pitch_ratio to shift pitch, then WSOLA time-stretch back to exact orig_n
    resampled = resample_stereo(x, rate=pitch_ratio)
    shifted = time_stretch_wsola(resampled, speed=1.0 / pitch_ratio, sr=sr, target_len=orig_n)
    return shifted.astype(np.float32, copy=False)


def encode_wav_bytes(
    stereo_f32: np.ndarray,
    sr: int = SAMPLE_RATE,
    bit_depth: int = 24,
    auto_float_on_clip: bool = True,
) -> bytes:
    """Canonical WAV encoder supporting 16-bit TPDF dithered, 24-bit PCM, and 32-bit float."""
    x = ensure_stereo_f32(stereo_f32)
    frames, channels = x.shape
    sr = int(sr)
    bits = int(bit_depth)
    if bits not in (16, 24, 32):
        bits = 24

    peak = float(np.max(np.abs(x))) if frames > 0 else 0.0
    if auto_float_on_clip and peak > 1.0:
        bits = 32

    if bits == 32:
        fmt_tag = 3  # IEEE float
        raw = np.ascontiguousarray(x, dtype="<f4").tobytes()
    elif bits == 16:
        fmt_tag = 1
        # TPDF dither: sum of two uniform [-0.5, 0.5] LSB noise sources
        rng = np.random.default_rng(0x565458)
        dither = (rng.uniform(-0.5, 0.5, x.shape) + rng.uniform(-0.5, 0.5, x.shape)) / 32768.0
        scaled = np.clip(x.astype(np.float64) + dither, -1.0, 1.0)
        pcm16 = np.round(scaled * 32767.0).astype("<i2")
        raw = pcm16.tobytes()
    else:
        fmt_tag = 1
        scaled = np.clip(x.astype(np.float64), -1.0, 1.0)
        pcm32 = np.round(scaled * 8388607.0).astype("<i4")
        # Pack lower 3 bytes of each int32 sample (little-endian 24-bit PCM)
        as_bytes = pcm32.view(np.uint8).reshape(-1, 4)[:, :3]
        raw = np.ascontiguousarray(as_bytes).tobytes()

    block_align = channels * (bits // 8)
    byte_rate = sr * block_align
    data_size = len(raw)
    riff_size = 36 + data_size

    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        riff_size,
        b"WAVE",
        b"fmt ",
        16,
        fmt_tag,
        channels,
        sr,
        byte_rate,
        block_align,
        bits,
        b"data",
        data_size,
    )
    return header + raw


def make_zip_bytes(file_map: dict[str, bytes]) -> bytes:
    """Pack `{filename: bytes}` into an in-memory ZIP archive."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in file_map.items():
            zf.writestr(name, data)
    return buf.getvalue()


def midi_to_note_name(midi: float) -> str:
    n = int(round(midi))
    octave = (n // 12) - 1
    return f"{_NOTE_NAMES[n % 12]}{octave}"


def yin_pitch(
    mono_f32: np.ndarray,
    sr: int = SAMPLE_RATE,
    fmin: float = 60.0,
    fmax: float = 1200.0,
    threshold: float = 0.22,
) -> dict[str, Any]:
    """YIN monophonic pitch detector returning `{hz, confidence, note, cents, midi}`."""
    x = np.asarray(mono_f32, dtype=np.float64)
    if x.ndim == 2:
        x = x[:, 0] if np.sum(x[:, 0] ** 2) >= np.sum(x[:, 1] ** 2) else x[:, 1]
    n = x.shape[0]
    empty = {"hz": None, "confidence": 0.0, "note": None, "cents": None, "midi": None}
    if n < 64:
        return empty

    # Downsample to ~12 kHz for fast, accurate YIN matching production-pitch.mjs
    decim = max(1, int(round(sr / 12000.0)))
    if decim > 1:
        trim_n = (n // decim) * decim
        if trim_n < decim * 32:
            return empty
        x = x[:trim_n].reshape(-1, decim).mean(axis=1)
        eff_sr = sr / decim
    else:
        eff_sr = float(sr)

    x = x - np.mean(x)
    var = float(np.mean(x * x))
    db = 10.0 * math.log10(max(var, 1e-12))
    if db < -64.0:
        return empty

    min_lag = max(2, int(math.floor(eff_sr / max(fmax, 20.0))))
    max_lag = min(x.shape[0] // 2 - 1, int(math.ceil(eff_sr / max(fmin, 20.0))))
    if max_lag <= min_lag + 2:
        return empty

    w_len = x.shape[0] - max_lag
    if w_len < 16:
        return empty

    # Vectorized difference function via FFT autocorrelation
    # d(tau) = sum_{j=0}^{W-1} (x[j] - x[j+tau])^2
    x0 = x[:w_len]
    e0 = float(np.dot(x0, x0))
    csum = np.concatenate(([0.0], np.cumsum(x * x)))
    e_tau = csum[w_len : w_len + max_lag + 1] - csum[: max_lag + 1]

    n_fft = 1 << int(math.ceil(math.log2(x.shape[0] + w_len)))
    X = np.fft.rfft(x, n=n_fft)
    X0 = np.fft.rfft(x0, n=n_fft)
    acf = np.fft.irfft(X * np.conj(X0), n=n_fft)[: max_lag + 1]

    diff = np.maximum(0.0, e0 + e_tau - 2.0 * acf)
    cmndf = np.ones(max_lag + 1, dtype=np.float64)
    running = np.cumsum(diff[1:])
    lags = np.arange(1, max_lag + 1, dtype=np.float64)
    nz = running > 1e-12
    cmndf[1:][nz] = (diff[1:][nz] * lags[nz]) / running[nz]

    # Find first dip below 0.18 or global minimum below threshold
    best = min_lag
    best_val = cmndf[min_lag]
    found_dip = False
    for lag in range(min_lag + 1, max_lag):
        val = cmndf[lag]
        if val < best_val:
            best_val = val
            best = lag
        if val > cmndf[lag - 1] and cmndf[lag - 1] < 0.18:
            best = lag - 1
            best_val = cmndf[best]
            found_dip = True
            break

    if not found_dip and (best <= min_lag or best >= max_lag or best_val > threshold):
        return empty
    if best_val > threshold:
        return empty

    # Parabolic interpolation around best lag
    left = cmndf[best - 1]
    mid = cmndf[best]
    right = cmndf[best + 1]
    curv = left - 2.0 * mid + right
    offset = clamp((left - right) / (2.0 * curv), -0.5, 0.5) if curv > 1e-12 else 0.0
    hz = float(eff_sr / (best + offset))
    if hz < fmin or hz > fmax:
        return empty

    midi = 69.0 + 12.0 * math.log2(hz / 440.0)
    nearest = round(midi)
    cents = (midi - nearest) * 100.0
    conf = clamp(1.0 - float(best_val), 0.0, 1.0)
    return {
        "hz": round(hz, 2),
        "confidence": round(conf, 3),
        "note": midi_to_note_name(nearest),
        "cents": round(cents, 1),
        "midi": round(midi, 2),
    }


def analyze_clip_pitch(
    stereo: np.ndarray,
    sr: int = SAMPLE_RATE,
    fmin: float = 60.0,
    fmax: float = 1200.0,
    hop_s: float = 0.02,
    window_s: float = 0.07,
) -> list[dict[str, Any]]:
    """Analyze monophonic pitch contour across a stereo clip."""
    x = ensure_stereo_f32(stereo)
    if x.shape[0] == 0:
        return []
    # Pick strongest channel to prevent out-of-phase stereo cancellation
    mono = x[:, 0] if float(np.sum(x[:, 0] ** 2)) >= float(np.sum(x[:, 1] ** 2)) else x[:, 1]
    win = max(256, int(round(window_s * sr)))
    hop = max(64, int(round(hop_s * sr)))
    n = mono.shape[0]
    frames: list[dict[str, Any]] = []
    for start in range(0, max(1, n - win + 1), hop):
        seg = mono[start : start + win]
        if seg.shape[0] < win:
            seg = np.pad(seg, (0, win - seg.shape[0]))
        t = (start + 0.5 * win) / sr
        var = float(np.var(seg))
        db = round(10.0 * math.log10(max(var, 1e-12)), 1)
        res = yin_pitch(seg, sr=sr, fmin=fmin, fmax=fmax) if db >= -64.0 else {
            "hz": None, "confidence": 0.0, "note": None, "cents": None, "midi": None
        }
        frames.append({"t": round(t, 3), "db": db, **res})
    return frames


def segment_pitch_notes(frames: list[dict[str, Any]], frame_s: float = 0.02) -> list[dict[str, Any]]:
    """Group pitch frames into stable musical note segments (ported from production-pitch.mjs)."""
    notes: list[dict[str, Any]] = []
    active: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    missing = 0
    centre: float | None = None
    stable_frames = 4
    tolerance = 0.72

    def finish() -> None:
        nonlocal active, centre
        if not active:
            return
        midis = sorted(f["midi"] for f in active if f["midi"] is not None)
        if not midis:
            active = []
            centre = None
            return
        pitch = midis[len(midis) // 2]
        start = max(0.0, active[0]["t"] - frame_s * 0.5)
        end = active[-1]["t"] + frame_s * 0.5
        midi_int = int(round(pitch))
        first_midi = notes[0]["midi"] if notes else midi_int
        step = (midi_int - notes[-1]["midi"]) if notes else None
        notes.append({
            "start_s": round(start, 3),
            "end_s": round(end, 3),
            "duration_s": round(end - start, 3),
            "note": midi_to_note_name(midi_int),
            "midi": midi_int,
            "hz": round(440.0 * (2.0 ** ((pitch - 69.0) / 12.0)), 2),
            "from_first": midi_int - first_midi,
            "step": step,
        })
        active = []
        centre = None

    for frame in frames:
        m = frame.get("midi")
        if m is None:
            pending = []
            missing += 1
            if missing >= 5:
                finish()
            continue
        missing = 0
        if active and centre is not None and abs(m - centre) <= tolerance:
            active.append(frame)
            pending = []
            continue
        if pending and abs(m - pending[0]["midi"]) > tolerance:
            pending = []
        pending.append(frame)
        if len(pending) == stable_frames:
            finish()
            active = pending
            midis = sorted(f["midi"] for f in active)
            centre = midis[len(midis) // 2]
            pending = []
    finish()
    return notes


def _apply_noise_gate(stereo: np.ndarray, sr: int, threshold_db: float) -> np.ndarray:
    """Smooth noise gate ported from production-audio.mjs with safe threshold clamping."""
    safe_db = clamp(float(threshold_db), -84.0, -6.0)
    thresh = db_to_lin(safe_db)
    x = stereo.copy()
    n = x.shape[0]
    if n == 0:
        return x

    hop = 16
    n_hops = (n + hop - 1) // hop
    env_rel = math.exp(-hop / (0.028 * sr))
    g_att = math.exp(-hop / (0.003 * sr))
    g_rel = math.exp(-hop / (0.035 * sr))

    peaks = np.maximum(np.abs(x[:, 0]), np.abs(x[:, 1]))
    pad = n_hops * hop - n
    if pad:
        peaks = np.pad(peaks, (0, pad))
    hop_peaks = peaks.reshape(n_hops, hop).max(axis=1)

    env = 0.0
    gain = 1.0
    gains = np.empty(n_hops, dtype=np.float32)
    for i in range(n_hops):
        pk = float(hop_peaks[i])
        env = max(pk, env * env_rel)
        desired = 1.0 if env >= thresh else 0.045
        factor = g_att if desired > gain else g_rel
        gain = desired + (gain - desired) * factor
        gains[i] = gain

    if n_hops == 1:
        g_curve = np.full(n, gains[0], dtype=np.float32)
    else:
        centers = (np.arange(n_hops, dtype=np.float32) + 0.5) * hop
        g_curve = np.interp(np.arange(n, dtype=np.float32), centers, gains).astype(np.float32)
    x *= g_curve[:, np.newaxis]
    return x


def prepare_audio(
    stereo: np.ndarray,
    sr: int = SAMPLE_RATE,
    target_db: float | None = -1.0,
    hp_hz: float = 80.0,
    gate_thresh_db: float | None = -48.0,
    trim_silence: bool = False,
    fade_in_s: float = 0.01,
    fade_out_s: float = 0.02,
    lp_hz: float = 0.0,
    gain_db: float = 0.0,
    reverse: bool = False,
) -> np.ndarray:
    """Condition and normalize audio cleanly.

    Explicitly clamps `gate_thresh_db` safely to `[-84.0, -6.0]` (fixing the legacy
    `RangeError` crash when callers passed out-of-range gate values like `-90` or `0`).
    """
    out = ensure_stereo_f32(stereo).copy()
    if out.shape[0] == 0:
        return out

    if hp_hz and hp_hz > 12.0:
        hp = BiquadFilter("highpass", clamp(float(hp_hz), 15.0, sr * 0.45), sr=sr, q=0.707)
        out = hp.process(out)
    if lp_hz and lp_hz > 20.0 and (not hp_hz or lp_hz > hp_hz):
        lp = BiquadFilter("lowpass", clamp(float(lp_hz), 40.0, sr * 0.48), sr=sr, q=0.707)
        out = lp.process(out)

    if gate_thresh_db is not None:
        safe_gate = clamp(float(gate_thresh_db), -84.0, -6.0)
        out = _apply_noise_gate(out, sr, safe_gate)

    if trim_silence and out.shape[0] > 64:
        step = max(1, int(sr * 0.02))
        n_win = out.shape[0] // step
        if n_win >= 2:
            trimmed = out[: n_win * step].reshape(n_win, step, 2)
            rms = np.sqrt(np.mean(trimmed * trimmed, axis=(1, 2)))
            top = float(np.max(rms))
            if top > 1e-6:
                above = np.nonzero(rms > top * 0.05)[0]
                if above.size > 0:
                    start_i = max(0, int(above[0]) * step)
                    end_i = min(out.shape[0], int(above[-1] + 1) * step)
                    if end_i - start_i >= 32:
                        out = out[start_i:end_i].copy()

    if reverse:
        out = out[::-1].copy()

    peak = float(np.max(np.abs(out))) if out.shape[0] > 0 else 0.0
    scale = db_to_lin(clamp(float(gain_db), -48.0, 24.0))
    if target_db is not None and peak > 1e-6:
        safe_target = clamp(float(target_db), -36.0, -0.1)
        scale *= db_to_lin(safe_target) / peak
    if peak * scale > 0.989 and peak > 1e-6:
        scale = 0.989 / peak
    out *= np.float32(scale)

    n = out.shape[0]
    fi = min(n // 2, max(0, int(round(max(0.0, fade_in_s) * sr))))
    fo = min(n // 2, max(0, int(round(max(0.0, fade_out_s) * sr))))
    if fi > 1:
        ramp = np.sin(np.linspace(0.0, math.pi * 0.5, fi, dtype=np.float32))
        out[:fi] *= ramp[:, np.newaxis]
    if fo > 1:
        ramp = np.sin(np.linspace(math.pi * 0.5, 0.0, fo, dtype=np.float32))
        out[-fo:] *= ramp[:, np.newaxis]
    return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)


FOLEY_FX_NAMES = (
    "none",
    "telephone",
    "radio",
    "cockpit",
    "cathedral",
    "small_room",
    "slapback",
    "underwater",
    "megaphone",
    "warm_tape",
    "dark_lofi",
    "bright_air",
)


def apply_foley_fx(
    stereo: np.ndarray,
    sr: int = SAMPLE_RATE,
    fx_name: str = "none",
    intensity: float = 1.0,
) -> np.ndarray:
    """Apply one of the 11+ studio Foley effects to a stereo float32 buffer."""
    x = ensure_stereo_f32(stereo)
    if x.shape[0] == 0:
        return x
    fx = (fx_name or "none").strip().lower().replace("-", "_")
    wet_amt = clamp(float(intensity), 0.0, 1.0)
    if fx in ("none", "dry", "") or wet_amt <= 1e-4:
        return x.copy()

    # Alias normalization
    if fx == "megaphon":
        fx = "megaphone"
    elif fx in ("room",):
        fx = "small_room"
    elif fx in ("hall",):
        fx = "cathedral"

    y = x.copy()
    if fx == "telephone":
        y = BiquadFilter("highpass", 420.0, sr=sr, q=0.8).process(y)
        y = BiquadFilter("lowpass", 3100.0, sr=sr, q=0.9).process(y)
        y = BiquadFilter("peaking", 1600.0, sr=sr, q=1.2, gain_db=4.5).process(y)
        y = TanhDrive(0.35).process(y)
        y = ms_width(y, 0.0)
    elif fx == "radio":
        y = BiquadFilter("highpass", 620.0, sr=sr, q=0.8).process(y)
        y = BiquadFilter("lowpass", 2600.0, sr=sr, q=0.9).process(y)
        y = TanhDrive(0.28).process(y)
        rng = np.random.default_rng(701)
        hiss = rng.normal(0.0, 0.008, y.shape).astype(np.float32)
        hiss = BiquadFilter("bandpass", 2200.0, sr=sr, q=0.8).process(hiss)
        y = y + hiss
    elif fx == "cockpit":
        y = BiquadFilter("highpass", 140.0, sr=sr, q=0.75).process(y)
        y = BiquadFilter("lowpass", 1450.0, sr=sr, q=0.85).process(y)
        y = BiquadFilter("lowshelf", 180.0, sr=sr, q=0.7, gain_db=2.5).process(y)
        y = TanhDrive(0.14).process(y)
    elif fx == "cathedral":
        rev = ConvolverReverb(sr=sr, decay=3.6, damp_hz=3600.0, room_idx=3)
        wet = rev.process_exact(BiquadFilter("lowpass", 5200.0, sr=sr).process(y))
        y = y * 0.65 + wet * 0.95
    elif fx == "small_room":
        rev = ConvolverReverb(sr=sr, decay=0.75, damp_hz=6400.0, room_idx=0)
        wet = rev.process_exact(BiquadFilter("lowpass", 7200.0, sr=sr).process(y))
        y = y * 0.78 + wet * 0.65
    elif fx == "slapback":
        echo = StereoEcho(sr=sr, delay_s=0.095, feedback=0.18, tone_hz=5200.0)
        wet = echo.process(y)
        y = y * 0.85 + wet * 0.48
    elif fx == "echo":
        echo = StereoEcho(sr=sr, delay_s=0.31, feedback=0.45, tone_hz=3900.0)
        wet = echo.process(y)
        y = y * 0.8 + constant_power_pan(wet, 0.35) * 0.56
    elif fx == "underwater":
        y = BiquadFilter("lowpass", 360.0, sr=sr, q=1.35).process(y)
        y = BiquadFilter("lowshelf", 110.0, sr=sr, q=0.8, gain_db=5.5).process(y)
        y = LfoWobble(sr=sr, depth=0.45, rate_hz=1.8).process(y)
        rev = ConvolverReverb(sr=sr, decay=1.8, damp_hz=1200.0, room_idx=2)
        y = y * 0.72 + rev.process_exact(y) * 0.55
    elif fx == "megaphone":
        y = BiquadFilter("highpass", 650.0, sr=sr, q=1.1).process(y)
        y = BiquadFilter("lowpass", 3400.0, sr=sr, q=1.2).process(y)
        y = BiquadFilter("peaking", 1900.0, sr=sr, q=1.6, gain_db=7.5).process(y)
        y = TanhDrive(0.65).process(y)
        y = ms_width(y, 0.15)
    elif fx == "warm_tape":
        y = BiquadFilter("lowshelf", 120.0, sr=sr, q=0.7, gain_db=2.8).process(y)
        y = BiquadFilter("highshelf", 6500.0, sr=sr, q=0.7, gain_db=-3.0).process(y)
        y = TanhDrive(0.24).process(y)
        y = LfoWobble(sr=sr, depth=0.18, rate_hz=2.5).process(y)
    elif fx == "dark_lofi":
        y = BiquadFilter("lowpass", 2200.0, sr=sr, q=0.85).process(y)
        y = BiquadFilter("highpass", 90.0, sr=sr, q=0.7).process(y)
        # Subtle bit/rate grit
        step = 1.0 / 64.0
        y = np.round(y / step) * step
        y = TanhDrive(0.18).process(y)
    elif fx == "bright_air":
        y = BiquadFilter("highpass", 75.0, sr=sr, q=0.7).process(y)
        y = BiquadFilter("peaking", 3200.0, sr=sr, q=0.9, gain_db=3.0).process(y)
        y = BiquadFilter("highshelf", 8500.0, sr=sr, q=0.7, gain_db=5.5).process(y)
    elif fx == "foley_focus":
        y = BiquadFilter("highpass", 120.0, sr=sr, q=0.707).process(y)
        y = BiquadFilter("peaking", 2400.0, sr=sr, q=0.9, gain_db=6.0).process(y)
    elif fx == "dialogue_clean":
        y = BiquadFilter("highpass", 115.0, sr=sr, q=0.707).process(y)
        y = BiquadFilter("peaking", 330.0, sr=sr, q=1.1, gain_db=-7.0).process(y)
        y = BiquadFilter("peaking", 2850.0, sr=sr, q=0.85, gain_db=4.5).process(y)
    elif fx == "through_wall":
        y = BiquadFilter("lowpass", 390.0, sr=sr, q=0.8).process(y)
        y = BiquadFilter("lowshelf", 220.0, sr=sr, q=0.7, gain_db=5.0).process(y)
    elif fx == "sub_impact":
        y = BiquadFilter("lowshelf", 115.0, sr=sr, q=0.7, gain_db=10.0).process(y)
        y = BiquadFilter("lowpass", 3400.0, sr=sr, q=0.707).process(y)
    else:
        return x.copy()

    if wet_amt < 0.999:
        y = x * (1.0 - wet_amt) + y * wet_amt
    return np.clip(y, -1.0, 1.0).astype(np.float32, copy=False)
