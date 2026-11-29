"""Broadcast loudness, true-peak, correlation, spectrum & audio-reactive metering.

Implements ITU-R BS.1770 K-weighted loudness (Momentary 400 ms, Short-Term 3 s,
Gated Integrated), 4x Catmull-Rom oversampled True Peak (dBTP), Phase Correlation,
and 4096-point Hanning log-frequency spectrum (64 display bands + 32/14 reactive
bands) consumed directly by the Video Engine's Audio-Reactive Visualizer Layer.
"""

from __future__ import annotations

import math
import threading
from collections import deque
from typing import Any

import numpy as np
from scipy.signal import lfilter

from vtx_studio.audio.dsp import SAMPLE_RATE, clamp, ensure_stereo_f32, lin_to_db

ABS_GATE_ENERGY = 10.0 ** ((-70.0 + 0.691) / 10.0)


def _k_weighting_coeffs(fs: int) -> tuple[tuple[np.ndarray, np.ndarray], tuple[np.ndarray, np.ndarray]]:
    """ITU-R BS.1770 K-weighting two-stage IIR filter coefficients for arbitrary sample rate."""
    g_db = 3.999843853973347
    q1 = 0.7071752369554196
    fc1 = 1681.974450955533
    k1 = math.tan(math.pi * fc1 / fs)
    vh = 10.0 ** (g_db / 20.0)
    vb = vh ** 0.4996667741545416
    a01 = 1.0 + k1 / q1 + k1 * k1
    b1 = np.array(
        [
            (vh + vb * k1 / q1 + k1 * k1) / a01,
            2.0 * (k1 * k1 - vh) / a01,
            (vh - vb * k1 / q1 + k1 * k1) / a01,
        ],
        dtype=np.float64,
    )
    a1 = np.array(
        [
            1.0,
            2.0 * (k1 * k1 - 1.0) / a01,
            (1.0 - k1 / q1 + k1 * k1) / a01,
        ],
        dtype=np.float64,
    )

    q2 = 0.5003270373238773
    fc2 = 38.13547087602444
    k2 = math.tan(math.pi * fc2 / fs)
    a02 = 1.0 + k2 / q2 + k2 * k2
    b2 = np.array([1.0, -2.0, 1.0], dtype=np.float64)
    a2 = np.array(
        [
            1.0,
            2.0 * (k2 * k2 - 1.0) / a02,
            (1.0 - k2 / q2 + k2 * k2) / a02,
        ],
        dtype=np.float64,
    )
    return (b1, a1), (b2, a2)


def _energy_to_lufs(mean_sq: float) -> float:
    if mean_sq <= 1e-12:
        return -120.0
    return float(-0.691 + 10.0 * math.log10(mean_sq))


def catmull_rom_true_peak(stereo: np.ndarray) -> float:
    """4x Catmull-Rom cubic oversampled True Peak linear magnitude."""
    x = ensure_stereo_f32(stereo)
    n = x.shape[0]
    if n == 0:
        return 0.0
    peak = float(np.max(np.abs(x)))
    if n < 4 or peak < 0.002:
        return peak

    p0 = x[:-3]
    p1 = x[1:-2]
    p2 = x[2:-1]
    p3 = x[3:]

    c0 = 2.0 * p1
    c1 = -p0 + p2
    c2 = 2.0 * p0 - 5.0 * p1 + 4.0 * p2 - p3
    c3 = -p0 + 3.0 * p1 - 3.0 * p2 + p3

    for t in (0.25, 0.5, 0.75):
        t2 = t * t
        t3 = t2 * t
        val = 0.5 * (c0 + c1 * t + c2 * t2 + c3 * t3)
        sub_peak = float(np.max(np.abs(val)))
        if sub_peak > peak:
            peak = sub_peak
    return peak


def _build_log_band_edges(fft_size: int, sr: int, n_bands: int, f_lo: float = 20.0, f_hi: float = 20000.0) -> list[tuple[int, int]]:
    freqs = np.fft.rfftfreq(fft_size, 1.0 / sr)
    edges_hz = np.geomspace(f_lo, min(f_hi, sr * 0.49), n_bands + 1)
    bands: list[tuple[int, int]] = []
    max_bin = len(freqs) - 1
    for i in range(n_bands):
        lo = int(np.searchsorted(freqs, edges_hz[i], side="left"))
        hi = int(np.searchsorted(freqs, edges_hz[i + 1], side="right"))
        lo = max(1, min(max_bin, lo))
        hi = max(lo + 1, min(max_bin + 1, hi))
        bands.append((lo, hi))
    return bands


_STATIC_FFT_CACHE: dict[tuple[int, int], tuple[np.ndarray, float, list[tuple[int, int]], list[tuple[int, int]]]] = {}


def _get_static_fft_tables(
    fft_size: int, sr: int
) -> tuple[np.ndarray, float, list[tuple[int, int]], list[tuple[int, int]]]:
    key = (int(fft_size), int(sr))
    cached = _STATIC_FFT_CACHE.get(key)
    if cached is not None:
        return cached
    win = np.hanning(fft_size).astype(np.float32)
    win_norm = max(1.0, float(np.sum(win) * 0.5))
    edges_32 = _build_log_band_edges(fft_size, sr, 32)
    edges_14 = _build_log_band_edges(fft_size, sr, 14)
    val = (win, win_norm, edges_32, edges_14)
    _STATIC_FFT_CACHE[key] = val
    return val


class BroadcastMeter:
    """Real-time and offline ITU-R BS.1770 + True Peak + Spectrum + Reactive Bus meter."""

    def __init__(self, sr: int = SAMPLE_RATE, fft_size: int = 4096) -> None:
        self.sr = int(sr)
        self.fft_size = int(fft_size)
        self._lock = threading.RLock()

        (self._b1, self._a1), (self._b2, self._a2) = _k_weighting_coeffs(self.sr)
        self._zi1 = np.zeros((2, 2), dtype=np.float64)
        self._zi2 = np.zeros((2, 2), dtype=np.float64)

        # 100 ms sub-blocks for ITU-R BS.1770 gating (400 ms = 4 blocks, 3 s = 30 blocks)
        self._block_samples = max(1, int(round(self.sr * 0.1)))
        self._acc_energy = 0.0
        self._acc_count = 0
        self._recent_100ms: deque[float] = deque(maxlen=30)
        self._gated_windows: list[float] = []

        # Loudness & dynamics state
        self.lufs_m: float = -120.0
        self.lufs_s: float = -120.0
        self.lufs_i: float = -120.0
        self.peak_db: float = -120.0
        self.peak_hold_db: float = -120.0
        self.peak_max_db: float = -120.0
        self.true_peak_db: float = -120.0
        self.true_peak_max_db: float = -120.0
        self.rms_lin: float = 0.0
        self.peak_lin: float = 0.0
        self.correlation: float = 1.0
        self.clip: bool = False
        self.limiter_gr_db: float = 0.0

        # 4096-pt Hanning ring buffer & log bands
        self._ring = np.zeros(self.fft_size, dtype=np.float32)
        self._window = np.hanning(self.fft_size).astype(np.float32)
        self._win_norm = float(np.sum(self._window) * 0.5)
        self._edges_64 = _build_log_band_edges(self.fft_size, self.sr, 64)
        self._edges_32 = _build_log_band_edges(self.fft_size, self.sr, 32)
        self._edges_14 = _build_log_band_edges(self.fft_size, self.sr, 14)

        self.bands_64 = np.zeros(64, dtype=np.float32)
        self.bands_64_peaks = np.zeros(64, dtype=np.float32)
        self.bands_32 = np.zeros(32, dtype=np.float32)
        self.bands_14 = np.zeros(14, dtype=np.float32)
        self.bass: float = 0.0
        self.mid: float = 0.0
        self.treble: float = 0.0
        self._silent_samples: int = self.fft_size * 2

    def reset_integrated(self) -> None:
        with self._lock:
            self._gated_windows.clear()
            self._recent_100ms.clear()
            self._acc_energy = 0.0
            self._acc_count = 0
            self.lufs_m = -120.0
            self.lufs_s = -120.0
            self.lufs_i = -120.0
            self.peak_max_db = -120.0
            self.true_peak_max_db = -120.0
            self.peak_hold_db = -120.0
            self.clip = False

    def clear_clip(self) -> None:
        with self._lock:
            self.clip = False

    def reset_all(self) -> None:
        with self._lock:
            self._zi1.fill(0.0)
            self._zi2.fill(0.0)
            self._ring.fill(0.0)
            self.bands_64.fill(0.0)
            self.bands_64_peaks.fill(0.0)
            self.bands_32.fill(0.0)
            self.bands_14.fill(0.0)
            self.rms_lin = 0.0
            self.peak_lin = 0.0
            self.peak_db = -120.0
            self.true_peak_db = -120.0
            self.correlation = 1.0
            self.limiter_gr_db = 0.0
            self.bass = 0.0
            self.mid = 0.0
            self.treble = 0.0
            self._silent_samples = self.fft_size * 2
            self.reset_integrated()

    def _compute_integrated(self) -> float:
        if not self._gated_windows:
            return -120.0
        arr = np.asarray(self._gated_windows, dtype=np.float64)
        mean_all = float(np.mean(arr))
        if mean_all <= 1e-12:
            return -120.0
        rel_gate_lufs = _energy_to_lufs(mean_all) - 10.0
        rel_gate = 10.0 ** ((rel_gate_lufs + 0.691) / 10.0)
        above = arr[arr > rel_gate]
        if above.size == 0:
            return -120.0
        return _energy_to_lufs(float(np.mean(above)))

    def process(self, stereo: np.ndarray, limiter_gr_db: float | None = None) -> None:
        """Feed a stereo float32 block into all broadcast meters."""
        x = ensure_stereo_f32(stereo)
        n = x.shape[0]
        if n == 0:
            return
        dt = n / float(self.sr)

        pk_lin = float(np.max(np.abs(x)))
        # Zero-CPU idle fast-path once input, FFT ring, and display bars have decayed to silence
        if pk_lin < 1e-7:
            with self._lock:
                self._silent_samples += n
                if limiter_gr_db is not None:
                    self.limiter_gr_db = float(limiter_gr_db)
                if (
                    self._silent_samples > self.fft_size * 2
                    and self.peak_hold_db <= -119.5
                    and float(np.max(self.bands_64_peaks)) < 1e-4
                ):
                    self.rms_lin = 0.0
                    self.peak_lin = 0.0
                    self.peak_db = -120.0
                    self.true_peak_db = -120.0
                    self.lufs_m = -120.0
                    self.bass = 0.0
                    self.mid = 0.0
                    self.treble = 0.0
                    return
        else:
            with self._lock:
                self._silent_samples = 0

        # K-weighting two-stage IIR filter
        x64 = x.astype(np.float64)
        k1, zf1 = lfilter(self._b1, self._a1, x64, axis=0, zi=self._zi1)
        k2, zf2 = lfilter(self._b2, self._a2, k1, axis=0, zi=self._zi2)

        # Summed channel energy per sample (ITU-R BS.1770 weights L=1.0, R=1.0)
        k_energy = k2[:, 0] * k2[:, 0] + k2[:, 1] * k2[:, 1]

        # Sample peak, RMS, true peak, phase correlation
        left = x[:, 0]
        right = x[:, 1]
        ll = float(np.dot(left, left))
        rr = float(np.dot(right, right))
        lr = float(np.dot(left, right))
        rms_lin = math.sqrt((ll + rr) / (2.0 * n))
        pk_db = lin_to_db(pk_lin)
        tp_lin = catmull_rom_true_peak(x)
        tp_db = lin_to_db(tp_lin)

        # Mono feed into 4096-pt Hanning FFT ring buffer
        mono = 0.5 * (left + right)

        with self._lock:
            self._zi1 = zf1
            self._zi2 = zf2
            if limiter_gr_db is not None:
                self.limiter_gr_db = float(limiter_gr_db)

            # Accumulate into 100 ms blocks
            pos = 0
            while pos < n:
                need = self._block_samples - self._acc_count
                take = min(need, n - pos)
                self._acc_energy += float(np.sum(k_energy[pos : pos + take]))
                self._acc_count += take
                pos += take
                if self._acc_count >= self._block_samples:
                    blk_ms = self._acc_energy / self._acc_count
                    self._recent_100ms.append(blk_ms)
                    self._acc_energy = 0.0
                    self._acc_count = 0
                    if len(self._recent_100ms) >= 4:
                        w4 = sum(list(self._recent_100ms)[-4:]) * 0.25
                        if w4 > ABS_GATE_ENERGY:
                            self._gated_windows.append(w4)
                            if len(self._gated_windows) > 36000:
                                del self._gated_windows[:6000]

            # Update Momentary (400 ms), Short-Term (3 s), Integrated LUFS
            if self._recent_100ms:
                recent = list(self._recent_100ms)
                m_slice = recent[-4:]
                self.lufs_m = _energy_to_lufs(sum(m_slice) / len(m_slice))
                self.lufs_s = _energy_to_lufs(sum(recent) / len(recent))
                self.lufs_i = self._compute_integrated()
            else:
                inst_ms = float(np.mean(k_energy))
                self.lufs_m = _energy_to_lufs(inst_ms)

            self.rms_lin = rms_lin
            self.peak_lin = pk_lin
            self.peak_db = pk_db
            self.peak_hold_db = max(pk_db, self.peak_hold_db - 12.0 * dt)
            self.peak_max_db = max(self.peak_max_db, pk_db)
            self.true_peak_db = tp_db
            self.true_peak_max_db = max(self.true_peak_max_db, tp_db)
            if pk_lin >= 0.999 or tp_lin >= 0.999:
                self.clip = True
            if ll > 1e-8 and rr > 1e-8:
                corr = clamp(lr / math.sqrt(ll * rr), -1.0, 1.0)
                self.correlation = self.correlation * 0.85 + 0.15 * corr

            # Update FFT ring buffer & log spectrum
            if n >= self.fft_size:
                self._ring[:] = mono[-self.fft_size :]
            else:
                self._ring[:-n] = self._ring[n:]
                self._ring[-n:] = mono

            mag = np.abs(np.fft.rfft(self._ring * self._window)) / max(1.0, self._win_norm)
            mag_db = 20.0 * np.log10(np.maximum(mag, 1e-6))
            # Normalize -90..0 dBFS to 0..1 for display/visualizers
            norm = np.clip((mag_db + 90.0) / 90.0, 0.0, 1.0).astype(np.float32)

            smooth = 0.55
            decay = float(0.45 * dt)
            for idx, (lo, hi) in enumerate(self._edges_64):
                v = float(np.max(norm[lo:hi]))
                self.bands_64[idx] = self.bands_64[idx] * smooth + v * (1.0 - smooth)
                self.bands_64_peaks[idx] = max(self.bands_64[idx], self.bands_64_peaks[idx] - decay)

            for idx, (lo, hi) in enumerate(self._edges_32):
                v = float(np.max(norm[lo:hi]))
                self.bands_32[idx] = self.bands_32[idx] * smooth + v * (1.0 - smooth)

            for idx, (lo, hi) in enumerate(self._edges_14):
                v = float(np.max(norm[lo:hi]))
                self.bands_14[idx] = self.bands_14[idx] * smooth + v * (1.0 - smooth)

            # Audio-reactive frequency energy bands (bass 20-250 Hz, mid 250-4000 Hz, treble 4-20 kHz)
            self.bass = float(np.mean(self.bands_32[:7]))
            self.mid = float(np.mean(self.bands_32[7:21]))
            self.treble = float(np.mean(self.bands_32[21:]))

    def get_reactive_snapshot(self) -> dict[str, Any]:
        """Thread-safe snapshot for Mix meters, Header mini-spectrum, and Video Visualizer."""
        with self._lock:
            return {
                "rms": float(self.rms_lin),
                "peak": float(self.peak_lin),
                "peak_db": float(self.peak_db),
                "peak_hold_db": float(self.peak_hold_db),
                "peak_max_db": float(self.peak_max_db),
                "bass": float(self.bass),
                "mid": float(self.mid),
                "treble": float(self.treble),
                "bands_14": self.bands_14.tolist(),
                "bands_32": self.bands_32.tolist(),
                "bands_64": self.bands_64.tolist(),
                "bands_64_peaks": self.bands_64_peaks.tolist(),
                "lufs_m": float(self.lufs_m),
                "lufs_s": float(self.lufs_s),
                "lufs_i": float(self.lufs_i),
                "true_peak_db": float(self.true_peak_db),
                "true_peak_max_db": float(self.true_peak_max_db),
                "correlation": float(self.correlation),
                "clip": bool(self.clip),
                "limiter_gr_db": float(self.limiter_gr_db),
            }

    @classmethod
    def analyze_frame_snapshot(
        cls,
        stereo_audio: np.ndarray,
        center_sample: int,
        sr: int = SAMPLE_RATE,
        fft_size: int = 4096,
    ) -> dict[str, Any]:
        """Stateless frame-accurate reactive snapshot helper for offline video export."""
        x = ensure_stereo_f32(stereo_audio)
        n = x.shape[0]
        half = fft_size // 2
        start = center_sample - half
        end = start + fft_size
        seg = np.zeros((fft_size, 2), dtype=np.float32)
        src_lo = max(0, start)
        src_hi = min(n, end)
        if src_hi > src_lo:
            dst_lo = src_lo - start
            seg[dst_lo : dst_lo + (src_hi - src_lo)] = x[src_lo:src_hi]

        mono = 0.5 * (seg[:, 0] + seg[:, 1])
        win, win_norm, edges_32, edges_14 = _get_static_fft_tables(fft_size, sr)
        mag = np.abs(np.fft.rfft(mono * win)) / win_norm
        norm = np.clip((20.0 * np.log10(np.maximum(mag, 1e-6)) + 90.0) / 90.0, 0.0, 1.0)

        b32 = [float(np.max(norm[lo:hi])) for lo, hi in edges_32]
        b14 = [float(np.max(norm[lo:hi])) for lo, hi in edges_14]

        rms = float(np.sqrt(np.mean(seg * seg)))
        peak = float(np.max(np.abs(seg)))
        return {
            "rms": rms,
            "peak": peak,
            "bass": float(np.mean(b32[:7])),
            "mid": float(np.mean(b32[7:21])),
            "treble": float(np.mean(b32[21:])),
            "bands_14": b14,
            "bands_32": b32,
            "lufs_m": lin_to_db(rms),
            "lufs_s": lin_to_db(rms),
            "lufs_i": lin_to_db(rms),
            "true_peak_db": lin_to_db(peak),
            "correlation": 1.0,
            "clip": peak >= 0.999,
        }
