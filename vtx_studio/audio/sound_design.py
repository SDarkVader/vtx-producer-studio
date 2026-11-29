"""Sound Design Engine: 17 Procedural Generators, Live Reactive Phantom A10-D Vehicle Designer,
Live Reactive Scene Ambience Builder, and Takes Lab for VTX Producer Studio.

All synthesis and bounces run at fixed 48 kHz float32 stereo, route live previews
through `UnifiedAudioEngine` (`sfx`, `veh`, `amb` strips), respond dynamically on
every audio block to live dials/macros, subscribe reactively to `StudioStore`, and
persist bounced assets straight into `MediaVault`.
"""

from __future__ import annotations

import copy
import math
import threading
import uuid
from pathlib import Path
from typing import Any, Callable

import numpy as np
from scipy.signal import lfilter

from vtx_studio.audio.dsp import (
    SAMPLE_RATE,
    BiquadFilter,
    ConvolverReverb,
    analyze_clip_pitch,
    clamp,
    constant_power_pan,
    db_to_lin,
    ensure_stereo_f32,
    prepare_audio,
    resample_stereo,
    segment_pitch_notes,
)

try:
    from vtx_studio.core.ffmpeg_utils import load_classic_data
except Exception:  # pragma: no cover
    load_classic_data = None

# 17 authentic procedural sound recipes ported from src/production-audio.mjs
PROCEDURAL_RECIPES: dict[str, dict[str, Any]] = {
    "stone-steps": {"name": "Footsteps on stone", "category": "Foley", "duration": 3.2, "strike": (2.15, 0.075, 105, 720, 0.76, 0.68)},
    "gravel-steps": {"name": "Footsteps on gravel", "category": "Foley", "duration": 3.2, "strike": (2.05, 0.094, 86, 2540, 0.98, 0.40)},
    "cloth": {"name": "Cloth movement", "category": "Foley", "duration": 2.5, "strike": (3.0, 0.115, 48, 1400, 0.45, 0.035)},
    "paper": {"name": "Paper handling", "category": "Foley", "duration": 2.6, "strike": (4.2, 0.055, 95, 4200, 0.73, 0.055)},
    "small-metal": {"name": "Keys and small metal", "category": "Foley", "duration": 2.2, "strike": (4.6, 0.073, 385, 5800, 0.22, 0.56)},
    "wood-knock": {"name": "Wooden contact", "category": "Foley", "duration": 0.75, "strike": (0.04, 0.091, 145, 2440, 0.55, 0.72)},
    "room-tone": {"name": "Interior room tone", "category": "Ambience", "duration": 12.0, "bed": (82, 680, 0.22, 0.04, 0.08, 52, 0.035)},
    "canyon-wind": {"name": "Canyon wind", "category": "Ambience", "duration": 18.0, "bed": (148, 710, 0.85, 0.12, 0.30, 43, 0.024)},
    "rain-glass": {"name": "Rain on glass", "category": "Ambience", "duration": 14.0, "bed": (360, 4100, 0.20, 0.58, 0.04, 93, 0.01), "strike": (17, 0.014, 620, 6210, 0.19, 0.07)},
    "street-bed": {"name": "Distant street bed", "category": "Ambience", "duration": 16.0, "bed": (112, 1160, 0.73, 0.23, 0.14, 62, 0.11)},
    "cockpit-air": {"name": "Cockpit airflow", "category": "Vehicle", "duration": 12.0, "bed": (186, 2300, 0.65, 0.32, 0.12, 64, 0.055)},
    "road-rumble": {"name": "Tyre and road rumble", "category": "Vehicle", "duration": 10.0, "bed": (92, 690, 0.65, 0.21, 0.18, 72, 0.17)},
    "turbine-bed": {"name": "Engine turbine bed", "category": "Vehicle", "duration": 10.0, "bed": (148, 1260, 0.45, 0.16, 0.15, 112, 0.32)},
    "servo-motion": {"name": "Electric servo motion", "category": "Vehicle", "duration": 2.9, "tonal": (89, 0.36, 1.9, 30), "strike": (0.5, 0.043, 231, 2250, 0.18, 0.22)},
    "dark-drone": {"name": "Dark tonal bed", "category": "Tonal", "duration": 12.0, "bed": (105, 510, 0.22, 0.025, 0.12, 46, 0.11), "tonal": (46, 0.26, 0.08, 9)},
    "tension-pulse": {"name": "Tension pulse", "category": "Tonal", "duration": 8.0, "tonal": (55, 0.46, 0.25, 20), "strike": (1.85, 0.092, 52, 260, 0.1, 0.40)},
    "reverse-swell": {"name": "Reverse tonal swell", "category": "Tonal", "duration": 4.5, "bed": (155, 1500, 0.60, 0.24, 0.09, 58, 0.10), "tonal": (67, 0.38, 0.5, 12)},
}

# Target loudness per Phantom A10-D part for offline auto-balancing (classic.html TARGET)
VEHICLE_BALANCE_TARGET_DB: dict[str, float] = {
    "boosters": -13.0,
    "fans": -15.0,
    "touchdown": -13.0,
    "wings": -17.0,
    "latch": -17.0,
    "pods": -20.0,
    "airbrake": -20.0,
    "flaps": -22.0,
    "legs": -22.0,
    "wind": -21.0,
    "tyres": -23.0,
    "hum": -33.0,
}


def _one_pole_lp(signal: np.ndarray, cutoff_hz: float, sr: int = SAMPLE_RATE) -> np.ndarray:
    alpha = 1.0 - math.exp(-2.0 * math.pi * clamp(cutoff_hz, 5.0, sr * 0.45) / sr)
    return lfilter([alpha], [1.0, -(1.0 - alpha)], signal).astype(np.float32)


def _seed_to_int(seed: int | str | None) -> int:
    if seed is None or seed == "":
        return int(np.random.default_rng().integers(1, 0x7FFFFFFF))
    if isinstance(seed, int):
        return int(seed) & 0xFFFFFFFF
    h = 2166136261
    for ch in str(seed):
        h = ((h ^ ord(ch)) * 16777619) & 0xFFFFFFFF
    return h or 0x6D2B79F5


def _seamless_fold(stereo: np.ndarray, fade_s: float = 0.15, sr: int = SAMPLE_RATE) -> np.ndarray:
    x = ensure_stereo_f32(stereo)
    n_in = x.shape[0]
    fade = min(int(round(fade_s * sr)), n_in // 3)
    if fade < 8:
        return x
    n_out = n_in - fade
    out = x[:n_out].copy()
    ang = np.linspace(0.0, math.pi * 0.5, fade, dtype=np.float32)[:, np.newaxis]
    out[:fade] = x[:fade] * np.sin(ang) + x[n_out : n_out + fade] * np.cos(ang)
    return out


def _resample_linear(stereo: np.ndarray, rate: float) -> np.ndarray:
    return resample_stereo(stereo, clamp(float(rate), 0.2, 4.0))


class _LiveVehicleVoice:
    """Stateful real-time per-block Phantom A10-D part synthesizer reading live dials on every block."""

    def __init__(self, part: dict[str, Any], sr: int = SAMPLE_RATE) -> None:
        self.part = dict(part)
        self.part_id = str(part.get("id", "fans"))
        self.sr = int(sr)
        self._osc_phase = 0.0
        self._harm_phase = 0.0
        self._rng = np.random.default_rng((abs(hash(self.part_id)) + 17) % (2**31))
        self._bp = BiquadFilter("bandpass", 600.0, sr=self.sr, q=0.8)
        self._weight = BiquadFilter("lowshelf", 220.0, sr=self.sr, q=0.707, gain_db=0.0)
        self._edge = BiquadFilter("highshelf", 2600.0, sr=self.sr, q=0.707, gain_db=0.0)
        self._reverb = ConvolverReverb(sr=self.sr, room_idx=1, async_rebuild=True)

    def render(
        self,
        frames: int,
        part_params: dict[str, Any],
        rpm: float,
        thrust: float,
        master: float,
    ) -> np.ndarray:
        if frames <= 0:
            return np.zeros((0, 2), dtype=np.float32)

        muted = bool(part_params.get("muted", False)) or (not bool(part_params.get("enabled", True)))
        master_gain = max(0.0, float(master))
        part_vol = max(0.0, float(part_params.get("volume", 1.0)))
        if master_gain <= 1e-6:
            # Master volume sits at the Vehicle output stage -> immediate silence!
            if not self._reverb.is_idle:
                self._reverb.reset()
            return np.zeros((frames, 2), dtype=np.float32)
        if muted or part_vol <= 1e-6:
            if not self._reverb.is_idle:
                tail = self._reverb.process(np.zeros((frames, 2), dtype=np.float32)) * np.float32(master_gain)
                return np.clip(tail, -1.0, 1.0).astype(np.float32, copy=False)
            return np.zeros((frames, 2), dtype=np.float32)

        rate_mult = 1.0
        if self.part_id == "fans":
            rate_mult = 0.55 + 0.75 * clamp(rpm, 0.2, 1.0)
        elif self.part_id == "boosters":
            rate_mult = 0.75 + 0.45 * clamp(thrust, 0.0, 1.0)
        elif self.part_id == "hum":
            rate_mult = 0.80 + 0.35 * clamp(rpm, 0.2, 1.0)
        elif self.part_id == "wind":
            rate_mult = 0.70 + 0.50 * clamp(thrust, 0.0, 1.0)

        hum_hz, air_hz = self.part.get("tone", [110, 600])
        pitch = clamp(float(part_params.get("pitch", 1.0)) * rate_mult, 0.25, 4.0)
        rough = bool(part_params.get("rough", False))
        layer = clamp(float(part_params.get("layer", 0.0)), 0.0, 1.5)

        mono = np.zeros(frames, dtype=np.float32)
        if hum_hz > 0:
            f0 = hum_hz * pitch
            phase_inc = f0 / float(self.sr)
            phases = (self._osc_phase + np.arange(frames, dtype=np.float64) * phase_inc) % 1.0
            self._osc_phase = float((self._osc_phase + frames * phase_inc) % 1.0)
            if rough:
                osc = (2.0 * phases - 1.0).astype(np.float32)
            else:
                osc = (4.0 * np.abs(phases - 0.5) - 1.0).astype(np.float32)
            gain = 0.12 if self.part.get("kind") == "loop" else 0.16
            mono += osc * np.float32(gain)
            if layer > 1e-3:
                h_inc = 2.0 * math.pi * f0 * 3.02 / float(self.sr)
                h_phases = self._harm_phase + np.arange(frames, dtype=np.float64) * h_inc
                self._harm_phase = float((self._harm_phase + frames * h_inc) % (2.0 * math.pi))
                mono += (np.sin(h_phases) * (0.07 * layer)).astype(np.float32)

        noise = self._rng.uniform(-1.0, 1.0, (frames, 2)).astype(np.float32)
        self._bp.update(
            freq_hz=clamp(float(air_hz) * pitch, 60.0, 16000.0),
            q=2.5 if rough else 0.8,
        )
        air = self._bp.process(noise) * np.float32(0.55)
        sig = (air + mono[:, np.newaxis]) * np.float32(0.8)

        # Dynamic Weight (220 Hz lowshelf) & Edge (2600 Hz highshelf) EQ
        self._weight.update(gain_db=float(part_params.get("weight", 0.0)))
        self._edge.update(gain_db=float(part_params.get("edge", 0.0)))
        sig = self._weight.process(sig)
        sig = self._edge.process(sig)

        sig *= np.float32(part_vol)

        echo_send = clamp(float(part_params.get("echo", 0.0)), 0.0, 1.0)
        if echo_send > 1e-3:
            sig = sig + self._reverb.process(sig * np.float32(echo_send))
        elif not self._reverb.is_idle:
            sig = sig + self._reverb.process(np.zeros((frames, 2), dtype=np.float32))

        sig *= np.float32(master_gain)
        return np.clip(sig, -1.0, 1.0).astype(np.float32, copy=False)


class SoundDesignEngine:
    """Unified engine for 17 Procedural Generators, Live Phantom A10-D Vehicle, Live Scene Ambience & Takes Lab."""

    def __init__(self, store: Any, mixer: Any, sr: int = SAMPLE_RATE) -> None:
        self.store = store
        self.mixer = mixer
        self.sr = int(sr)
        self._lock = threading.RLock()

        # Load authentic Phantom A10-D tables from classic_data.json
        classic: dict[str, Any] = {}
        if load_classic_data is not None:
            try:
                classic = load_classic_data()
            except Exception:
                classic = {}
        self.parts: list[dict[str, Any]] = copy.deepcopy(classic.get("PARTS", []))
        self.designs: list[dict[str, Any]] = copy.deepcopy(classic.get("DESIGNS", []))
        self.default_tuning: dict[str, dict[str, Any]] = copy.deepcopy(classic.get("TUNING", {}))
        self.flight_data: dict[str, list[list[Any]]] = classic.get("FLIGHT", {}) or {}
        self.prompts: list[dict[str, Any]] = copy.deepcopy(classic.get("PROMPTS", []))

        # Live streaming playback state (fed into mixer strips)
        self._veh_streams: dict[str, dict[str, Any]] = {}
        self._scene_active: bool = False
        self._scene_pcm_cache: dict[str, np.ndarray] = {}
        self._scene_voices: dict[str, dict[str, Any]] = {}
        self._scene_rng = np.random.default_rng(4242)
        self._take_stream: dict[str, Any] | None = None

        self._unsubs: list[Callable[[], None]] = []

        if self.mixer is not None:
            self.mixer.register_source("veh", self._render_veh_block)
            self.mixer.register_source("amb", self._render_scene_block)
            self.mixer.register_source("sfx", self._render_take_block)
            self.mixer.register_panic_hook(self.stop_all)

        self._ensure_vehicle_state()
        self._ensure_scene_state()
        if self.store is not None:
            self.attach_store(self.store)

    # ------------------------------------------------------------------
    # Reactive StudioStore Wiring & Lifecycle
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
            self.store.subscribe("project_changed", self._on_project_changed),
        ]

    def detach_store(self) -> None:
        unsubs = list(self._unsubs)
        self._unsubs.clear()
        for fn in unsubs:
            try:
                fn()
            except Exception:
                pass

    def close(self) -> None:
        self.detach_store()
        self.stop_all()
        if self.mixer is not None and hasattr(self.mixer, "unregister_source"):
            for fn in (self._render_veh_block, self._render_scene_block, self._render_take_block):
                try:
                    self.mixer.unregister_source(fn)
                except Exception:
                    pass

    def _on_project_loaded(self, payload: Any = None) -> None:
        self.stop_all()
        with self._lock:
            self._scene_pcm_cache.clear()
        self._ensure_vehicle_state()
        self._ensure_scene_state()

    def _on_project_changed(self, payload: Any = None) -> None:
        reason = str(payload.get("reason", "")) if isinstance(payload, dict) else ""
        if reason in ("new_project", "switch_project", "import_project", "restore_save_point"):
            self._on_project_loaded(payload)

    def _on_vault_changed(self, payload: Any = None) -> None:
        if not isinstance(payload, dict) or payload.get("action") != "delete":
            return
        aid = str(payload.get("asset_id") or "")
        if not aid:
            return
        with self._lock:
            if self._take_stream is not None and self._take_stream.get("asset_id") == aid:
                self._take_stream = None
            self._scene_pcm_cache.pop(aid, None)
            # Evict any live scene voices pointing at the deleted asset
            drop_ids = [lid for lid, v in self._scene_voices.items() if v.get("asset_id") == aid]
            for lid in drop_ids:
                self._scene_voices.pop(lid, None)
            if self._scene_active:
                sc = self._ensure_scene_state()
                remaining = [l for l in sc.get("layers", []) if str(l.get("asset_id", "")) != aid]
                if not remaining:
                    self._scene_active = False

    def _project(self) -> Any:
        return getattr(self.store, "project", None) if self.store is not None else None

    def _vault(self) -> Any:
        return getattr(self.store, "vault", None) if self.store is not None else None

    def _commit(
        self,
        reason: str,
        push_undo: bool = False,
        events: tuple[str, ...] = ("project_changed",),
        undo_key: str | None = None,
    ) -> None:
        if self.store is not None and hasattr(self.store, "commit"):
            try:
                self.store.commit(reason, push_undo=push_undo, events=events, undo_key=undo_key)
            except TypeError:
                try:
                    self.store.commit(reason, push_undo=push_undo, events=events)
                except Exception:
                    pass
            except Exception:
                pass

    def stop_all(self) -> None:
        with self._lock:
            self._veh_streams.clear()
            self._scene_active = False
            self._scene_voices.clear()
            self._take_stream = None

    # ==================================================================
    # 1. 17 PROCEDURAL FOLEY / AMBIENCE / VEHICLE / TONAL GENERATORS
    # ==================================================================
    def list_presets(self) -> list[dict[str, Any]]:
        return [
            {
                "id": pid,
                "name": rec["name"],
                "category": rec["category"],
                "duration": rec["duration"],
            }
            for pid, rec in PROCEDURAL_RECIPES.items()
        ]

    def generate_sound(
        self,
        preset_id: str,
        duration_s: float | None = None,
        intensity: float = 0.65,
        tone: float = 0.5,
        seed: int | str | None = None,
    ) -> np.ndarray:
        """Synthesize one of the 17 procedural Foley/Ambience/Vehicle/Tonal presets at 48 kHz."""
        if preset_id not in PROCEDURAL_RECIPES:
            raise ValueError(f"Unknown sound preset: {preset_id!r}")
        recipe = PROCEDURAL_RECIPES[preset_id]
        dur = clamp(float(recipe["duration"] if duration_s is None else duration_s), 0.1, 60.0)
        force = clamp(float(intensity), 0.0, 1.0)
        color = clamp(float(tone), 0.0, 1.0)
        seed_int = _seed_to_int(seed)

        frames = max(64, int(round(dur * self.sr)))
        out = np.zeros((frames, 2), dtype=np.float32)
        idx = np.arange(frames, dtype=np.float64)

        if "bed" in recipe:
            low_cut, high_cut, low_w, high_w, contour, base, motor = recipe["bed"]
            rng = np.random.default_rng(seed_int ^ 0x85EBCA6B)
            w1 = rng.uniform(-1.0, 1.0, frames).astype(np.float32)
            w2 = rng.uniform(-1.0, 1.0, frames).astype(np.float32)
            low = _one_pole_lp(w1, low_cut * (0.75 + 0.6 * color), self.sr)
            mid = _one_pole_lp(w1, high_cut * (0.68 + 0.72 * color), self.sr)
            side = _one_pole_lp(w2, high_cut * (0.68 + 0.72 * color) * 0.75, self.sr)

            move = 2.0 * math.pi * contour / self.sr
            hum = 2.0 * math.pi * base * (0.88 + color * 0.24) / self.sr
            gust = (0.53 + np.sin(idx * move) * 0.18 + np.sin(idx * move * 0.391 + 0.8) * 0.15).astype(np.float32)
            flutter = (0.72 + 0.23 * np.sin(idx * move * 2.19 + 0.5)).astype(np.float32)
            ring = (
                np.sin(idx * hum) * 0.67
                + np.sin(idx * hum * 2.03) * 0.24
                + np.sin(idx * hum * 3.11) * 0.09
            ).astype(np.float32)
            core = (low * (low_w * 2.8) + (mid - low) * (high_w * 1.42)) * gust + (motor * ring * flutter)
            width = side * np.float32((0.02 + high_w * 0.135) * (0.55 + force * 0.45))
            out[:, 0] += core - width
            out[:, 1] += core + width

        if "tonal" in recipe:
            base, level, glide, mod = recipe["tonal"]
            rng = np.random.default_rng(seed_int ^ 0xC2B2AE35)
            phase0 = float(rng.uniform(0.0, 2.0 * math.pi))
            frac = idx / float(frames)
            secs = idx / float(self.sr)
            rise = np.power(frac, 2.2) if preset_id == "reverse-swell" else (0.59 + 0.41 * np.sin(math.pi * frac))
            move = np.power(np.sin(math.pi * frac), 1.75) if preset_id == "servo-motion" else frac
            freq = base * (0.76 + color * 0.48) * (1.0 + move * glide)
            angle = phase0 + np.cumsum(freq * (2.0 * math.pi / self.sr))
            if preset_id == "tension-pulse":
                beat = 0.19 + 0.81 * np.power(np.maximum(0.0, np.cos(secs * 2.0 * math.pi * 1.85)), 1.6)
            else:
                beat = 1.0
            harm = np.sin(angle) * 0.61 + np.sin(angle * 2.0 + np.sin(secs * 2.1)) * 0.27
            third_mult = 3.025 if preset_id == "servo-motion" else 1.498
            third = np.sin(angle * third_mult) * 0.12
            mod_lvl = 0.7 + 0.3 * np.sin(secs * mod)
            sample = ((harm + third) * level * rise * beat * mod_lvl * (0.55 + force * 0.45)).astype(np.float32)
            width = (np.sin(angle * 1.006 + 0.83) * level * rise * beat * 0.12).astype(np.float32)
            out[:, 0] += sample + width
            out[:, 1] += sample - width

        if "strike" in recipe:
            pace, decay, fundamental, grit_cut, grit, impact = recipe["strike"]
            rng = np.random.default_rng(seed_int ^ 0x9E3779B9)
            is_step = preset_id in ("stone-steps", "gravel-steps")
            at = float(rng.random() / 30.0) if preset_id == "rain-glass" else min(0.085, dur * 0.13)
            ev = 0
            while at < dur:
                start = int(at * self.sr)
                if start >= frames:
                    break
                tail = decay * (0.72 + float(rng.random()) * 0.53)
                span = min(frames - start, max(16, int(math.ceil(tail * 6.0 * self.sr))))
                pitch = fundamental * (0.78 + color * 0.47) * (0.83 + float(rng.random()) * 0.36)
                cut_hz = grit_cut * (0.74 + color * 0.58) * (0.72 + float(rng.random()) * 0.46)
                weight = (0.59 + float(rng.random()) * 0.40) * (0.42 + 0.58 * force)
                pan = (0.60 if ev % 2 else 1.14) if is_step else (0.63 + float(rng.random()) * 0.50)
                phase = float(rng.random()) * 2.0 * math.pi

                k = np.arange(span, dtype=np.float64)
                white = rng.uniform(-1.0, 1.0, span).astype(np.float32)
                sound = _one_pole_lp(white, cut_hz, self.sr)
                att_div = 200.0 if is_step else 82.0
                attack = np.minimum(1.0, k / att_div)
                scrape = (0.69 + 0.31 * np.sin(k * 0.0019)) if is_step else (0.72 + 0.28 * np.sin(k * 0.005 + phase))
                angle_k = (pitch * 2.0 * math.pi / self.sr) * k
                knock = np.sin(angle_k + phase) * 0.68 + np.sin(angle_k * 2.661) * 0.32
                env = np.exp(-k / max(1.0, tail * self.sr))
                trans = ((sound * grit * scrape + knock * impact * env) * env * attack * weight).astype(np.float32)
                out[start : start + span, 0] += trans * np.float32(pan)
                out[start : start + span, 1] += trans * np.float32(1.8 - pan)

                variation = (0.90 + float(rng.random()) * 0.20) if is_step else (0.45 + float(rng.random()) * 1.1)
                at += variation / max(0.01, pace * (0.70 + force * 0.6))
                ev += 1

        peak = float(np.max(np.abs(out))) if frames > 0 else 0.0
        wanted = 0.54 + force * 0.37
        master = min(0.74 + force * 0.38, wanted / max(1e-4, peak))
        out *= np.float32(master)

        fade_s = 0.006 if ("strike" in recipe and "bed" not in recipe) else min(0.12, dur * 0.12)
        fade_n = min(frames // 2, max(1, int(round(fade_s * self.sr))))
        if fade_n > 1:
            ramp = np.linspace(0.0, 1.0, fade_n, dtype=np.float32)[:, np.newaxis]
            out[:fade_n] *= ramp
            out[-fade_n:] *= ramp[::-1]

        return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)

    def preview_preset(
        self,
        preset_id: str,
        duration_s: float | None = None,
        intensity: float = 0.65,
        tone: float = 0.5,
        seed: int | str | None = None,
    ) -> np.ndarray:
        pcm = self.generate_sound(preset_id, duration_s=duration_s, intensity=intensity, tone=tone, seed=seed)
        if self.mixer is not None:
            self.mixer.queue_oneshot("sfx", pcm, gain=1.0)
        return pcm

    def bounce_to_vault(
        self,
        preset_id: str,
        duration_s: float | None = None,
        intensity: float = 0.65,
        tone: float = 0.5,
        seed: int | str | None = None,
        name: str | None = None,
    ) -> Any:
        vault = self._vault()
        if vault is None:
            raise RuntimeError("MediaVault is not available.")
        pcm = self.generate_sound(preset_id, duration_s=duration_s, intensity=intensity, tone=tone, seed=seed)
        rec = PROCEDURAL_RECIPES[preset_id]
        out_name = name or rec["name"]
        asset = vault.import_audio_array(
            pcm, self.sr, out_name, source="synth", tags=["synth", rec["category"].lower(), preset_id]
        )
        if self.store is not None and hasattr(self.store, "emit"):
            try:
                self.store.emit(
                    "vault_changed",
                    {"action": "import_audio", "asset": asset, "asset_id": asset.id},
                )
            except Exception:
                pass
        return asset

    # ==================================================================
    # 2. PHANTOM A10-D 12-PART LIVE VEHICLE DESIGNER & 10 Hz FLIGHT REPLAY
    # ==================================================================
    def _ensure_vehicle_state(self) -> dict[str, Any]:
        proj = self._project()
        if proj is None:
            return {
                "parts": copy.deepcopy(self.default_tuning),
                "master": 1.0,
                "rpm": 0.7,
                "thrust": 0.7,
                "cockpit_lp": False,
                "flight_clip": "wings",
            }
        vs = proj.vehicle_state
        if not isinstance(vs, dict):
            vs = {}
            proj.vehicle_state = vs
        parts_map = vs.setdefault("parts", {})
        for part in self.parts:
            pid = part["id"]
            if pid not in parts_map:
                base = {
                    "name": "A. Grounded",
                    "pitch": 1.0,
                    "weight": 0.0,
                    "edge": 0.0,
                    "clunk": 0.15,
                    "echo": 0.0,
                    "layer": 0.0,
                    "volume": 1.0,
                    "length": float(part.get("len", 0.0)),
                    "source": "",
                    "rough": False,
                    "muted": False,
                }
                base.update(self.default_tuning.get(pid, {}))
                parts_map[pid] = base
        vs.setdefault("master", 1.0)
        vs.setdefault("rpm", 0.7)
        vs.setdefault("thrust", 0.7)
        vs.setdefault("cockpit_lp", False)
        vs.setdefault("flight_clip", "wings")
        return vs

    def get_vehicle_parts(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self.parts)

    def get_vehicle_designs(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self.designs)

    def get_flight_clips(self) -> list[str]:
        return list(self.flight_data.keys())

    def get_part_params(self, part_id: str) -> dict[str, Any]:
        vs = self._ensure_vehicle_state()
        return copy.deepcopy(vs["parts"].get(part_id, {}))

    def set_part_param(self, part_id: str, key: str, value: Any) -> None:
        vs = self._ensure_vehicle_state()
        if part_id in vs["parts"]:
            vs["parts"][part_id][key] = value
            self._commit(
                f"Vehicle {part_id}.{key}",
                push_undo=True,
                undo_key=f"veh:{part_id}:{key}",
            )

    def apply_vehicle_design(self, part_id: str, design_name: str) -> dict[str, Any]:
        vs = self._ensure_vehicle_state()
        design = next((d for d in self.designs if d["name"] == design_name), None)
        if design and part_id in vs["parts"]:
            vs["parts"][part_id]["rough"] = False
            vs["parts"][part_id].update(design)
            self._commit(f"Vehicle design {design_name}", push_undo=True)
        return copy.deepcopy(vs["parts"].get(part_id, {}))

    def set_vehicle_macro(
        self,
        rpm: float | None = None,
        thrust: float | None = None,
        master: float | None = None,
        cockpit_lp: bool | None = None,
    ) -> None:
        vs = self._ensure_vehicle_state()
        changed_keys: list[str] = []
        emit_mix = False
        if rpm is not None:
            vs["rpm"] = float(clamp(rpm, 0.2, 1.0))
            changed_keys.append("rpm")
        if thrust is not None:
            vs["thrust"] = float(clamp(thrust, 0.0, 1.0))
            changed_keys.append("thrust")
        if master is not None:
            vs["master"] = float(clamp(master, 0.0, 3.0))
            changed_keys.append("master")
        if cockpit_lp is not None:
            flag = bool(cockpit_lp)
            vs["cockpit_lp"] = flag
            proj = self._project()
            if proj is not None and "veh" in proj.strips:
                proj.strips["veh"].cockpit_lp = flag
            changed_keys.append("cockpit_lp")
            emit_mix = True

        events = ("project_changed", "mix_changed") if emit_mix else ("project_changed",)
        ukey = f"veh:macro:{','.join(changed_keys)}" if changed_keys else "veh:macro"
        self._commit("Vehicle macro update", push_undo=True, events=events, undo_key=ukey)

    def _stand_in_synth(self, part: dict[str, Any], s: dict[str, Any], frames: int, rate_mult: float = 1.0) -> np.ndarray:
        """Synthesize Phantom A10-D part stand-in (triangle/sawtooth hum + harmonic + bandpass air)."""
        hum_hz, air_hz = part.get("tone", [110, 600])
        pitch = clamp(float(s.get("pitch", 1.0)) * rate_mult, 0.25, 4.0)
        rough = bool(s.get("rough", False))
        layer = clamp(float(s.get("layer", 0.0)), 0.0, 1.5)
        t = np.arange(frames, dtype=np.float64) / float(self.sr)

        mono = np.zeros(frames, dtype=np.float32)
        if hum_hz > 0:
            f0 = hum_hz * pitch
            phase = (t * f0) % 1.0
            if rough:
                osc = (2.0 * phase - 1.0).astype(np.float32)
            else:
                osc = (4.0 * np.abs(phase - 0.5) - 1.0).astype(np.float32)
            gain = 0.12 if part.get("kind") == "loop" else 0.16
            mono += osc * np.float32(gain)
            if layer > 1e-3:
                mono += (np.sin(2.0 * math.pi * f0 * 3.02 * t) * (0.07 * layer)).astype(np.float32)

        rng = np.random.default_rng(abs(hash(part["id"])) % (2**31))
        noise = rng.uniform(-1.0, 1.0, (frames, 2)).astype(np.float32)
        bp = BiquadFilter("bandpass", clamp(air_hz * pitch, 60.0, 16000.0), sr=self.sr, q=2.5 if rough else 0.8)
        air = bp.process(noise) * np.float32(0.55)
        stereo = air + mono[:, np.newaxis]
        return stereo.astype(np.float32)

    def _clunk_synth(self, part: dict[str, Any], amount: float) -> np.ndarray:
        """Synthesize mechanical lock/impact clunk (pitch-dropping body + bandpass click)."""
        if amount <= 1e-4:
            return np.zeros((0, 2), dtype=np.float32)
        n = int(0.34 * self.sr)
        t = np.arange(n, dtype=np.float64) / float(self.sr)
        base = clamp(float(part.get("tone", [70, 800])[0] or 70), 45.0, 120.0)
        freq = base * 2.0 * np.power(0.3, np.minimum(1.0, t / 0.18))
        phase = np.cumsum(2.0 * math.pi * freq / float(self.sr))
        body = (np.sin(phase) * (0.5 * amount) * np.exp(-t * 18.0)).astype(np.float32)

        n_clk = int(0.10 * self.sr)
        rng = np.random.default_rng(abs(hash(part["id"] + "_clunk")) % (2**31))
        noise = rng.uniform(-1.0, 1.0, (n_clk, 2)).astype(np.float32)
        bp = BiquadFilter("bandpass", clamp(float(part.get("tone", [70, 1000])[1]) * 1.6, 120.0, 16000.0), sr=self.sr, q=1.4)
        clk = bp.process(noise) * (0.7 * amount * np.exp(-t[:n_clk] * 60.0)).astype(np.float32)[:, np.newaxis]

        out = np.column_stack((body, body)).astype(np.float32)
        out[:n_clk] += clk
        return out

    def synthesize_vehicle_part(
        self,
        part_id: str,
        duration_s: float | None = None,
        params: dict[str, Any] | None = None,
        rpm: float | None = None,
        thrust: float | None = None,
        apply_echo: bool = True,
        apply_master: bool = True,
    ) -> np.ndarray:
        """Render a single Phantom A10-D part at fixed 48 kHz stereo float32."""
        part = next((p for p in self.parts if p["id"] == part_id), None)
        if part is None:
            raise ValueError(f"Unknown Phantom A10-D part: {part_id!r}")
        vs = self._ensure_vehicle_state()
        s = copy.deepcopy(params if params is not None else vs["parts"][part_id])
        kind = part.get("kind", "loop")
        rpm_val = float(vs.get("rpm", 0.7) if rpm is None else rpm)
        thrust_val = float(vs.get("thrust", 0.7) if thrust is None else thrust)

        rate_mult = 1.0
        if part_id == "fans":
            rate_mult = 0.55 + 0.75 * rpm_val
        elif part_id == "boosters":
            rate_mult = 0.75 + 0.45 * thrust_val

        if duration_s is None:
            if kind == "loop":
                dur = 4.0
            elif kind == "hit":
                dur = 1.4
            else:
                dur = max(0.5, float(s.get("length", part.get("len", 2.0)))) + 1.2
        else:
            dur = max(0.2, float(duration_s))

        frames = int(round(dur * self.sr))
        raw = np.zeros((frames, 2), dtype=np.float32)

        if kind == "loop":
            sig = self._stand_in_synth(part, s, frames, rate_mult=rate_mult) * np.float32(0.8)
            raw += sig
        elif kind == "hit":
            h_n = min(frames, int(0.45 * self.sr))
            sig = self._stand_in_synth(part, s, h_n, rate_mult=rate_mult)
            env = np.exp(-np.arange(h_n, dtype=np.float32) / (0.14 * self.sr))[:, np.newaxis]
            raw[:h_n] += sig * env
            c1 = self._clunk_synth(part, max(0.35, float(s.get("clunk", 0.15))))
            take = min(frames, c1.shape[0])
            raw[:take] += c1[:take]
            if float(s.get("layer", 0.0)) > 0.4:
                c2 = self._clunk_synth(part, float(s["layer"]) * 0.5)
                off = int(0.09 * self.sr)
                t2 = min(frames - off, c2.shape[0])
                if t2 > 0:
                    raw[off : off + t2] += c2[:t2]
        else:
            move_len = max(0.4, float(s.get("length", part.get("len", 2.0))))
            m_n = min(frames, int(round(move_len * self.sr)))
            sig = self._stand_in_synth(part, s, m_n, rate_mult=rate_mult)
            fade = min(m_n // 3, int(0.15 * self.sr))
            if fade > 1:
                ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)[:, np.newaxis]
                sig[:fade] *= ramp
                sig[-fade:] *= ramp[::-1]
            raw[:m_n] += sig
            c_start = self._clunk_synth(part, float(s.get("clunk", 0.15)) * 0.6)
            raw[: min(frames, c_start.shape[0])] += c_start[: min(frames, c_start.shape[0])]
            c_end = self._clunk_synth(part, float(s.get("clunk", 0.15)))
            end_off = max(0, m_n - int(0.02 * self.sr))
            t_end = min(frames - end_off, c_end.shape[0])
            if t_end > 0:
                raw[end_off : end_off + t_end] += c_end[:t_end]

        weight_db = float(s.get("weight", 0.0))
        edge_db = float(s.get("edge", 0.0))
        if abs(weight_db) > 0.05:
            raw = BiquadFilter("lowshelf", 220.0, sr=self.sr, q=0.707, gain_db=weight_db).process(raw)
        if abs(edge_db) > 0.05:
            raw = BiquadFilter("highshelf", 2600.0, sr=self.sr, q=0.707, gain_db=edge_db).process(raw)

        vol = float(s.get("volume", 1.0)) * (float(vs.get("master", 1.0)) if apply_master else 1.0)
        raw *= np.float32(vol)

        echo_send = clamp(float(s.get("echo", 0.0)), 0.0, 1.0)
        if apply_echo and echo_send > 1e-3:
            rev = ConvolverReverb(sr=self.sr, room_idx=1, async_rebuild=False)
            raw = raw + rev.process(raw * np.float32(echo_send))

        if kind == "loop":
            raw = _seamless_fold(raw, fade_s=0.15, sr=self.sr)

        return np.clip(raw, -1.0, 1.0).astype(np.float32, copy=False)

    def play_part(self, part_id: str) -> None:
        part = next((p for p in self.parts if p["id"] == part_id), None)
        if part is None:
            return
        kind = part.get("kind", "loop")
        if kind == "loop":
            # Real-time live reactive per-block voice (reads rpm, thrust, master, part params every block!)
            voice = _LiveVehicleVoice(part, sr=self.sr)
            with self._lock:
                self._veh_streams[part_id] = {"mode": "live", "voice": voice, "part_id": part_id}
        else:
            # Render unscaled by master/volume so live dials still modulate playback dynamically
            vs = self._ensure_vehicle_state()
            base_params = copy.deepcopy(vs["parts"][part_id])
            base_params["volume"] = 1.0
            pcm = self.synthesize_vehicle_part(part_id, params=base_params, apply_master=False)
            with self._lock:
                self._veh_streams[part_id] = {
                    "mode": "buffer",
                    "buf": pcm,
                    "pos": 0,
                    "loop": False,
                    "part_id": part_id,
                }
        if kind == "hit" and self.mixer is not None:
            self.mixer.trigger_duck()

    def play_engine(self) -> None:
        """Start real-time reactive continuous engine beds (fans, boosters, hum, wind)."""
        for pid in ("hum", "fans", "boosters", "wind"):
            if any(p["id"] == pid for p in self.parts):
                self.play_part(pid)

    def stop_engine(self) -> None:
        self.stop_all_vehicle()

    def stop_part(self, part_id: str) -> None:
        with self._lock:
            self._veh_streams.pop(part_id, None)

    def stop_all_vehicle(self) -> None:
        with self._lock:
            self._veh_streams.clear()

    def render_flight_clip(
        self,
        clip_key: str = "wings",
        max_duration_s: float | None = None,
        apply_cockpit_lp: bool = True,
        apply_master: bool = True,
    ) -> np.ndarray:
        """Offline-synthesize 10 Hz Phantom A10-D flight telemetry replay at fixed 48 kHz."""
        rows = self.flight_data.get(clip_key)
        if not rows:
            raise ValueError(f"Unknown flight clip: {clip_key!r}")
        dur = len(rows) * 0.1
        if max_duration_s is not None:
            dur = min(dur, max(0.2, float(max_duration_s)))
            rows = rows[: max(1, int(round(dur * 10)))]
        total_frames = max(1, int(round(dur * self.sr)))
        out = np.zeros((total_frames, 2), dtype=np.float32)

        vs = self._ensure_vehicle_state()
        part_by_id = {p["id"]: p for p in self.parts}

        bed_ids = ("hum", "fans", "boosters", "wind", "tyres")
        beds: dict[str, np.ndarray] = {}
        for bid in bed_ids:
            if bid in part_by_id:
                s = vs["parts"][bid]
                beds[bid] = self._stand_in_synth(part_by_id[bid], s, total_frames) * np.float32(float(s.get("volume", 1.0)))

        n_rows = len(rows)
        env_t = np.linspace(0.0, total_frames - 1, n_rows, dtype=np.float64)
        sample_t = np.arange(total_frames, dtype=np.float64)

        fan_env = np.zeros(n_rows, dtype=np.float64)
        jet_env = np.zeros(n_rows, dtype=np.float64)
        wind_env = np.zeros(n_rows, dtype=np.float64)
        tyre_env = np.zeros(n_rows, dtype=np.float64)
        wing_env = np.zeros(n_rows, dtype=np.float64)

        airborne = rows[0][8] == 0
        latched = False
        hit_events: list[tuple[int, str]] = []

        for i, row in enumerate(rows):
            before = rows[max(0, i - 3)]
            _t_v, speed, _h, rpm, _tilt, thrust, _flap, _leg, support, wing = row
            fan = clamp(float(rpm) / 4500.0, 0.0, 1.0)
            jet = clamp(float(thrust) / 6000.0, 0.0, 1.0)
            grounded = float(support) > 0.0
            fan_env[i] = fan ** 1.7
            jet_env[i] = jet ** 0.8
            wind_env[i] = clamp(float(speed) / 80.0, 0.0, 1.0) ** 1.4
            tyre_env[i] = clamp(float(speed) / 50.0, 0.0, 1.0) if (grounded and float(speed) > 0.5) else 0.0
            wing_env[i] = 1.0 if str(wing) not in ("stowed", "locked") else 0.0
            if str(wing) != str(before[9]) and str(wing) == "locked" and not latched:
                latched = True
                hit_events.append((int(i * 0.1 * self.sr), "latch"))
            if not grounded:
                airborne = True
            elif airborne:
                airborne = False
                hit_events.append((int(i * 0.1 * self.sr), "touchdown"))

        if "hum" in beds:
            out += beds["hum"] * np.float32(0.25)
        for bid, env_arr in (("fans", fan_env), ("boosters", jet_env), ("wind", wind_env), ("tyres", tyre_env)):
            if bid in beds:
                curve = np.interp(sample_t, env_t, env_arr).astype(np.float32)[:, np.newaxis]
                out += beds[bid] * curve

        if "wings" in part_by_id and float(np.max(wing_env)) > 0.1:
            w_sig = self._stand_in_synth(part_by_id["wings"], vs["parts"]["wings"], total_frames)
            w_curve = np.interp(sample_t, env_t, wing_env).astype(np.float32)[:, np.newaxis]
            out += w_sig * w_curve * np.float32(float(vs["parts"]["wings"].get("volume", 0.55)))

        for pos_samp, hid in hit_events:
            if hid in part_by_id and pos_samp < total_frames:
                h_pcm = self.synthesize_vehicle_part(hid, duration_s=1.0, apply_echo=False, apply_master=False)
                take = min(total_frames - pos_samp, h_pcm.shape[0])
                out[pos_samp : pos_samp + take] += h_pcm[:take]

        if apply_master:
            out *= np.float32(float(vs.get("master", 1.0)))
        if apply_cockpit_lp and bool(vs.get("cockpit_lp", False)):
            out = BiquadFilter("lowpass", 1400.0, sr=self.sr, q=0.707).process(out)
        return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)

    def play_flight_clip(self, clip_key: str = "wings") -> None:
        # Avoid double 1400 Hz LP: live playback routes through `veh` strip which applies cockpit_lp!
        pcm = self.render_flight_clip(clip_key, apply_cockpit_lp=False, apply_master=False)
        with self._lock:
            self._veh_streams["__flight__"] = {
                "mode": "buffer",
                "buf": pcm,
                "pos": 0,
                "loop": False,
                "part_id": "__flight__",
            }

    def stop_flight(self) -> None:
        with self._lock:
            self._veh_streams.pop("__flight__", None)

    def auto_balance_vehicle(self) -> dict[str, float]:
        """Offline loudness auto-balancer matching classic.html `balance()` at 48 kHz."""
        vs = self._ensure_vehicle_state()
        new_vols: dict[str, float] = {}
        win_n = int(0.4 * self.sr)
        hop_n = max(1, win_n // 4)
        for part in self.parts:
            pid = part["id"]
            s = copy.deepcopy(vs["parts"][pid])
            s["volume"] = 1.0
            s["echo"] = 0.0
            pcm = self.synthesize_vehicle_part(pid, duration_s=3.0, params=s, apply_echo=False)
            w = BiquadFilter("highpass", 100.0, sr=self.sr).process(pcm)
            w = BiquadFilter("highshelf", 2000.0, sr=self.sr, gain_db=4.0).process(w)
            mono = w[:, 0]
            loudest = 1e-5
            if mono.shape[0] >= win_n:
                for i in range(0, mono.shape[0] - win_n + 1, hop_n):
                    seg = mono[i : i + win_n]
                    rms = math.sqrt(float(np.mean(seg * seg)) + 1e-12)
                    if rms > loudest:
                        loudest = rms
            else:
                loudest = max(1e-5, math.sqrt(float(np.mean(mono * mono)) + 1e-12))
            measured_db = 20.0 * math.log10(loudest)
            target_db = VEHICLE_BALANCE_TARGET_DB.get(pid, -18.0)
            vol = round(clamp(db_to_lin(target_db - measured_db), 0.05, 4.0) * 20.0) / 20.0
            vs["parts"][pid]["volume"] = vol
            new_vols[pid] = vol
        self._commit("Auto-balance Phantom A10-D", push_undo=True)
        return new_vols

    def bounce_vehicle_to_vault(
        self,
        part_id: str | None = None,
        flight_clip: str | None = None,
        duration_s: float | None = None,
        name: str | None = None,
    ) -> Any:
        """Bounce a Phantom A10-D part or 10 Hz flight replay at fixed 48 kHz into MediaVault."""
        vault = self._vault()
        if vault is None:
            raise RuntimeError("MediaVault is not available.")
        if flight_clip:
            pcm = self.render_flight_clip(flight_clip, max_duration_s=duration_s, apply_cockpit_lp=True, apply_master=True)
            out_name = name or f"Phantom A10-D Flight ({flight_clip})"
            tags = ["vehicle", "flight", flight_clip]
        else:
            pid = part_id or (self.parts[0]["id"] if self.parts else "fans")
            pcm = self.synthesize_vehicle_part(pid, duration_s=duration_s)
            part = next((p for p in self.parts if p["id"] == pid), {"name": pid})
            out_name = name or f"Phantom A10-D {part['name']}"
            tags = ["vehicle", pid]
        asset = vault.import_audio_array(pcm, self.sr, out_name, source="vehicle", tags=tags)
        if self.store is not None and hasattr(self.store, "emit"):
            try:
                self.store.emit(
                    "vault_changed",
                    {"action": "import_audio", "asset": asset, "asset_id": asset.id},
                )
            except Exception:
                pass
        return asset

    def _render_veh_block(self, frames: int, sr: int) -> np.ndarray:
        out = np.zeros((frames, 2), dtype=np.float32)
        with self._lock:
            if not self._veh_streams:
                return out
            vs = self._ensure_vehicle_state()
            rpm = float(vs.get("rpm", 0.7))
            thrust = float(vs.get("thrust", 0.7))
            master = float(vs.get("master", 1.0))
            parts_state = vs.get("parts", {}) or {}

            done_keys: list[str] = []
            for key, st in list(self._veh_streams.items()):
                if st.get("mode") == "live":
                    voice: _LiveVehicleVoice = st["voice"]
                    pid = st["part_id"]
                    pp = parts_state.get(pid, {})
                    out += voice.render(frames, pp, rpm=rpm, thrust=thrust, master=master)
                    continue

                buf = st["buf"]
                n_buf = buf.shape[0]
                if n_buf == 0:
                    done_keys.append(key)
                    continue
                pos = st["pos"]
                pid = st.get("part_id", "")
                p_vol = float(parts_state.get(pid, {}).get("volume", 1.0)) if pid in parts_state else 1.0
                scale = np.float32(max(0.0, master * p_vol))
                if st.get("loop", False):
                    written = 0
                    while written < frames:
                        take = min(frames - written, n_buf - pos)
                        out[written : written + take] += buf[pos : pos + take] * scale
                        pos = (pos + take) % n_buf
                        written += take
                    st["pos"] = pos
                else:
                    take = min(frames, n_buf - pos)
                    if take > 0:
                        out[:take] += buf[pos : pos + take] * scale
                        st["pos"] = pos + take
                    if st["pos"] >= n_buf:
                        done_keys.append(key)
            for k in done_keys:
                self._veh_streams.pop(k, None)
        return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)

    # ==================================================================
    # 3. LIVE REACTIVE SCENE AMBIENCE BUILDER
    # ==================================================================
    def _ensure_scene_state(self) -> dict[str, Any]:
        proj = self._project()
        if proj is None:
            return {"name": "Hangar Night", "duration_s": 12.0, "crossfade_s": 1.5, "level_db": 0.0, "seed": 4242, "layers": []}
        sc = proj.scene_state
        if not isinstance(sc, dict):
            sc = {}
            proj.scene_state = sc
        sc.setdefault("name", "Hangar Night")
        sc.setdefault("duration_s", 12.0)
        sc.setdefault("crossfade_s", 1.5)
        sc.setdefault("level_db", 0.0)
        sc.setdefault("seed", 4242)
        sc.setdefault("layers", [])
        return sc

    def _preload_scene_layer_pcm(self, asset_id: str) -> np.ndarray | None:
        if not asset_id:
            return None
        with self._lock:
            cached = self._scene_pcm_cache.get(asset_id)
            if cached is not None:
                return cached
        pcm = self.mixer.get_asset_pcm(asset_id) if self.mixer is not None else None
        if pcm is not None and pcm.shape[0] > 0:
            with self._lock:
                self._scene_pcm_cache[asset_id] = pcm
            return pcm
        return None

    def add_scene_layer(
        self,
        asset_id: str,
        mode: str = "loop",
        level_db: float = -6.0,
        pitch: float = 1.0,
        pan: float = 0.0,
        gap_min_s: float = 2.0,
        gap_max_s: float = 6.0,
        pitch_rand: float = 10.0,
        level_rand: float = 3.0,
        spread: float = 0.6,
        smooth: bool = True,
    ) -> dict[str, Any]:
        sc = self._ensure_scene_state()
        vault = self._vault()
        asset = vault.get_asset(asset_id) if (vault and asset_id) else None
        layer = {
            "id": f"lay_{uuid.uuid4().hex[:8]}",
            "asset_id": str(asset_id),
            "name": getattr(asset, "name", "Layer") if asset is not None else "Layer",
            "mode": "random" if mode == "random" else "loop",
            "enabled": True,
            "level_db": float(level_db),
            "pitch": float(clamp(pitch, 0.5, 2.0)),
            "pan": float(clamp(pan, -1.0, 1.0)),
            "smooth": bool(smooth),
            "gap_min_s": float(max(0.2, gap_min_s)),
            "gap_max_s": float(max(gap_min_s, gap_max_s)),
            "pitch_rand": float(clamp(pitch_rand, 0.0, 50.0)),
            "level_rand": float(clamp(level_rand, 0.0, 12.0)),
            "spread": float(clamp(spread, 0.0, 1.0)),
        }
        sc["layers"].append(layer)
        if self._scene_active and asset_id:
            self._preload_scene_layer_pcm(str(asset_id))
        self._commit("Add scene ambience layer", push_undo=True)
        return copy.deepcopy(layer)

    def remove_scene_layer(self, layer_id: str) -> None:
        sc = self._ensure_scene_state()
        sc["layers"] = [l for l in sc["layers"] if l.get("id") != layer_id]
        with self._lock:
            self._scene_voices.pop(layer_id, None)
        self._commit("Remove scene ambience layer", push_undo=True)

    def update_scene_layer(self, layer_id: str, **fields: Any) -> None:
        sc = self._ensure_scene_state()
        for layer in sc["layers"]:
            if layer.get("id") == layer_id:
                layer.update(fields)
                ukey = f"scene:{layer_id}:{','.join(sorted(fields.keys()))}"
                self._commit("Update scene ambience layer", push_undo=True, undo_key=ukey)
                break

    def reroll_scene_seed(self) -> int:
        sc = self._ensure_scene_state()
        sc["seed"] = int(np.random.default_rng().integers(1, 0x7FFFFFFF))
        with self._lock:
            self._scene_rng = np.random.default_rng(int(sc["seed"]) & 0xFFFFFFFF)
        self._commit("Reroll scene seed", push_undo=True)
        return int(sc["seed"])

    def render_scene(self, duration_s: float | None = None) -> np.ndarray:
        """Render all enabled looping + deterministic-random scene ambience layers with true overlap-add loop fold."""
        sc = self._ensure_scene_state()
        dur = clamp(float(sc.get("duration_s", 12.0) if duration_s is None else duration_s), 0.5, 180.0)
        total_frames = max(64, int(round(dur * self.sr)))
        xfade_s = clamp(float(sc.get("crossfade_s", 1.5)), 0.0, dur * 0.4)
        xf_n = min(total_frames // 2, int(round(xfade_s * self.sr)))
        render_frames = total_frames + xf_n
        render_dur = render_frames / float(self.sr)

        buf = np.zeros((render_frames, 2), dtype=np.float32)
        rng = np.random.default_rng(int(sc.get("seed", 4242)) & 0xFFFFFFFF)

        for layer in sc.get("layers", []):
            if not layer.get("enabled", True):
                continue
            aid = str(layer.get("asset_id", ""))
            pcm = self.mixer.get_asset_pcm(aid) if (self.mixer is not None and aid) else None
            if pcm is None or pcm.shape[0] == 0:
                continue

            lvl = db_to_lin(float(layer.get("level_db", -6.0)))
            pitch = clamp(float(layer.get("pitch", 1.0)), 0.5, 2.0)
            pan = clamp(float(layer.get("pan", 0.0)), -1.0, 1.0)
            mode = str(layer.get("mode", "loop"))

            if mode == "loop":
                src = _resample_linear(pcm, pitch)
                if layer.get("smooth", True) and src.shape[0] > int(0.4 * self.sr):
                    src = _seamless_fold(src, fade_s=0.15, sr=self.sr)
                src = constant_power_pan(src * np.float32(lvl), pan)
                n_src = src.shape[0]
                if n_src > 0:
                    reps = (render_frames + n_src - 1) // n_src
                    tiled = np.tile(src, (reps, 1))[:render_frames]
                    buf += tiled
            else:
                g_min = max(0.15, float(layer.get("gap_min_s", 2.0)))
                g_max = max(g_min, float(layer.get("gap_max_s", 6.0)))
                p_rand = float(layer.get("pitch_rand", 10.0)) / 100.0
                l_rand = float(layer.get("level_rand", 3.0))
                spread = clamp(float(layer.get("spread", 0.6)), 0.0, 1.0)

                t_cur = float(rng.uniform(0.0, min(1.0, g_min)))
                while t_cur < render_dur:
                    r_p = float(rng.uniform(-1.0, 1.0))
                    r_l = float(rng.uniform(-1.0, 1.0))
                    r_pan = float(rng.uniform(-1.0, 1.0))
                    ev_rate = clamp(pitch * (1.0 + r_p * p_rand), 0.35, 3.0)
                    ev_gain = lvl * db_to_lin(r_l * l_rand)
                    ev_pan = clamp(pan + r_pan * spread, -1.0, 1.0)
                    ev_pcm = constant_power_pan(_resample_linear(pcm, ev_rate) * np.float32(ev_gain), ev_pan)
                    start = int(round(t_cur * self.sr))
                    take = min(render_frames - start, ev_pcm.shape[0])
                    if take > 0:
                        buf[start : start + take] += ev_pcm[:take]
                    t_cur += float(rng.uniform(g_min, g_max))

        buf *= np.float32(db_to_lin(float(sc.get("level_db", 0.0))))

        # True equal-power overlap-add loop fold at wrap boundary (ZERO silence dip!)
        if xf_n > 1:
            out = buf[:total_frames].copy()
            ang = np.linspace(0.0, math.pi * 0.5, xf_n, dtype=np.float32)[:, np.newaxis]
            out[:xf_n] = buf[:xf_n] * np.sin(ang) + buf[total_frames : total_frames + xf_n] * np.cos(ang)
        else:
            out = buf[:total_frames]
        return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)

    def play_scene(self, duration_s: float | None = None) -> None:
        """Start real-time live reactive Scene Ambience playback reading layer gains/pans/pitches per block."""
        sc = self._ensure_scene_state()
        for layer in sc.get("layers", []):
            aid = str(layer.get("asset_id", ""))
            if aid:
                self._preload_scene_layer_pcm(aid)
        with self._lock:
            self._scene_rng = np.random.default_rng(int(sc.get("seed", 4242)) & 0xFFFFFFFF)
            self._scene_voices.clear()
            self._scene_active = True

    def stop_scene(self) -> None:
        with self._lock:
            self._scene_active = False
            self._scene_voices.clear()

    def bounce_scene_to_vault(self, duration_s: float | None = None, name: str | None = None) -> Any:
        vault = self._vault()
        if vault is None:
            raise RuntimeError("MediaVault is not available.")
        sc = self._ensure_scene_state()
        pcm = self.render_scene(duration_s=duration_s)
        out_name = name or f"Scene - {sc.get('name', 'Ambience')}"
        asset = vault.import_audio_array(pcm, self.sr, out_name, source="scene", tags=["scene", "ambience"])
        if self.store is not None and hasattr(self.store, "emit"):
            try:
                self.store.emit(
                    "vault_changed",
                    {"action": "import_audio", "asset": asset, "asset_id": asset.id},
                )
            except Exception:
                pass
        return asset

    def _render_scene_block(self, frames: int, sr: int) -> np.ndarray:
        out = np.zeros((frames, 2), dtype=np.float32)
        with self._lock:
            if not self._scene_active:
                return out
            sc = self._ensure_scene_state()
            layers = sc.get("layers", []) or []
            if not layers:
                return out

            scene_gain = db_to_lin(float(sc.get("level_db", 0.0)))
            if scene_gain <= 1e-6:
                return out

            active_ids: set[str] = set()
            for layer in layers:
                lid = str(layer.get("id", ""))
                aid = str(layer.get("asset_id", ""))
                if not lid or not aid:
                    continue
                active_ids.add(lid)
                if not layer.get("enabled", True):
                    continue

                pcm = self._scene_pcm_cache.get(aid)
                if pcm is None and self.mixer is not None and hasattr(self.mixer, "get_cached_asset_pcm"):
                    pcm = self.mixer.get_cached_asset_pcm(aid)
                    if pcm is not None and pcm.shape[0] > 0:
                        self._scene_pcm_cache[aid] = pcm
                if pcm is None or pcm.shape[0] <= 1:
                    continue

                lvl = db_to_lin(float(layer.get("level_db", -6.0)))
                if lvl <= 1e-6:
                    continue
                pitch = clamp(float(layer.get("pitch", 1.0)), 0.5, 2.0)
                pan = clamp(float(layer.get("pan", 0.0)), -1.0, 1.0)
                mode = str(layer.get("mode", "loop"))

                v = self._scene_voices.get(lid)
                if v is None or v.get("asset_id") != aid:
                    v = {
                        "asset_id": aid,
                        "cursor": 0.0,
                        "cooldown": 0,
                        "grains": [],
                    }
                    self._scene_voices[lid] = v

                n_pcm = pcm.shape[0]
                if mode == "loop":
                    # Variable-rate continuous wrap-around read honoring live pitch, level_db, and pan!
                    cur = float(v["cursor"])
                    positions = (cur + np.arange(frames, dtype=np.float64) * pitch) % n_pcm
                    i0 = np.floor(positions).astype(np.int64)
                    i1 = (i0 + 1) % n_pcm
                    frac = (positions - i0).astype(np.float32)[:, np.newaxis]
                    seg = (pcm[i0] * (1.0 - frac) + pcm[i1] * frac) * np.float32(lvl)
                    if abs(pan) > 1e-4:
                        seg = constant_power_pan(seg, pan)
                    out += seg
                    v["cursor"] = float((cur + frames * pitch) % n_pcm)
                else:
                    # Live randomized scatter grains honoring live level, pitch, pan, spread & gaps
                    v["cooldown"] = int(v["cooldown"]) - frames
                    if v["cooldown"] <= 0:
                        g_min = max(0.15, float(layer.get("gap_min_s", 2.0)))
                        g_max = max(g_min, float(layer.get("gap_max_s", 6.0)))
                        p_rand = float(layer.get("pitch_rand", 10.0)) / 100.0
                        l_rand = float(layer.get("level_rand", 3.0))
                        spread = clamp(float(layer.get("spread", 0.6)), 0.0, 1.0)
                        ev_rate = clamp(pitch * (1.0 + float(self._scene_rng.uniform(-1.0, 1.0)) * p_rand), 0.35, 3.0)
                        ev_gain_rel = db_to_lin(float(self._scene_rng.uniform(-1.0, 1.0)) * l_rand)
                        ev_pan = clamp(pan + float(self._scene_rng.uniform(-1.0, 1.0)) * spread, -1.0, 1.0)
                        v["grains"].append({"pos": 0.0, "rate": ev_rate, "gain_rel": ev_gain_rel, "pan": ev_pan})
                        v["cooldown"] = max(64, int(round(float(self._scene_rng.uniform(g_min, g_max)) * self.sr)))

                    alive_grains: list[dict[str, Any]] = []
                    for g in v["grains"]:
                        gpos = float(g["pos"])
                        grate = float(g["rate"])
                        positions = gpos + np.arange(frames, dtype=np.float64) * grate
                        valid = positions < (n_pcm - 1)
                        cnt = int(np.sum(valid))
                        if cnt > 0:
                            pv = positions[:cnt]
                            i0 = np.floor(pv).astype(np.int64)
                            frac = (pv - i0).astype(np.float32)[:, np.newaxis]
                            seg = (pcm[i0] * (1.0 - frac) + pcm[i0 + 1] * frac) * np.float32(lvl * float(g["gain_rel"]))
                            if abs(float(g["pan"])) > 1e-4:
                                seg = constant_power_pan(seg, float(g["pan"]))
                            out[:cnt] += seg
                        g["pos"] = gpos + frames * grate
                        if g["pos"] < n_pcm - 1:
                            alive_grains.append(g)
                    v["grains"] = alive_grains

            # Prune voices for removed layers
            for old_lid in list(self._scene_voices.keys()):
                if old_lid not in active_ids:
                    self._scene_voices.pop(old_lid, None)

            out *= np.float32(scene_gain)
        return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)

    # ==================================================================
    # 4. TAKES LAB (Trim, Strict-Bounded Loop Playhead, Live Seek, Conditioning, YIN Pitch)
    # ==================================================================
    def play_take(
        self,
        asset_id: str,
        in_s: float = 0.0,
        out_s: float | None = None,
        loop: bool = False,
        loop_in_s: float | None = None,
        loop_out_s: float | None = None,
    ) -> bool:
        pcm = self.mixer.get_asset_pcm(asset_id) if self.mixer is not None else None
        if pcm is None or pcm.shape[0] == 0:
            return False
        dur = pcm.shape[0] / float(self.sr)
        start_s = clamp(float(in_s), 0.0, max(0.0, dur - 0.02))
        end_s = clamp(float(dur if out_s is None else out_s), start_s + 0.02, dur)

        if loop:
            li = clamp(float(start_s if loop_in_s is None else loop_in_s), 0.0, max(0.0, dur - 0.02))
            lo = clamp(float(end_s if loop_out_s is None else loop_out_s), li + 0.02, dur)
            pos_s = li
        else:
            li = start_s
            lo = end_s
            pos_s = start_s

        with self._lock:
            self._take_stream = {
                "asset_id": asset_id,
                "buf": pcm,
                "pos": int(round(pos_s * self.sr)),
                "loop": bool(loop),
                "loop_in": int(round(li * self.sr)),
                "loop_out": max(int(round(li * self.sr)) + 1, int(round(lo * self.sr))),
                "end": max(int(round(start_s * self.sr)) + 1, int(round(end_s * self.sr))),
            }
        return True

    def seek_take(self, time_s: float) -> float:
        """Seek live Takes Lab audition playhead cleanly (honoring loop bounds when looping)."""
        with self._lock:
            st = self._take_stream
            if st is None:
                return max(0.0, float(time_s))
            n_buf = st["buf"].shape[0]
            if n_buf <= 0:
                return 0.0
            req = int(round(max(0.0, float(time_s)) * self.sr))
            if st["loop"]:
                li = int(clamp(st["loop_in"], 0, n_buf - 1))
                lo = int(clamp(st["loop_out"], li + 1, n_buf))
                target = int(clamp(req, li, max(li, lo - 1)))
            else:
                end = min(n_buf, int(st["end"]))
                target = int(clamp(req, 0, max(0, end - 1)))
            st["pos"] = target
            return float(target / float(self.sr))

    def stop_take(self) -> None:
        with self._lock:
            self._take_stream = None

    def get_take_playhead_s(self) -> float:
        """Return active Takes Lab playhead, strictly bounded inside `[loop_in, loop_out]` when looping."""
        with self._lock:
            st = self._take_stream
            if st is None:
                return 0.0
            pos = st["pos"]
            if st["loop"]:
                li, lo = st["loop_in"], st["loop_out"]
                span = max(1, lo - li)
                pos = li + ((pos - li) % span)
            return float(pos / float(self.sr))

    def _render_take_block(self, frames: int, sr: int) -> np.ndarray:
        out = np.zeros((frames, 2), dtype=np.float32)
        with self._lock:
            st = self._take_stream
            if st is None:
                return out
            buf = st["buf"]
            n_buf = buf.shape[0]
            if n_buf == 0:
                self._take_stream = None
                return out

            if st["loop"]:
                li = int(clamp(st["loop_in"], 0, n_buf - 1))
                lo = int(clamp(st["loop_out"], li + 1, n_buf))
                span = lo - li
                pos = st["pos"]
                if pos < li or pos >= lo:
                    pos = li
                written = 0
                while written < frames:
                    take = min(frames - written, lo - pos)
                    out[written : written + take] += buf[pos : pos + take]
                    pos += take
                    if pos >= lo:
                        pos = li
                    written += take
                st["pos"] = li + ((pos - li) % span)
            else:
                end = min(n_buf, st["end"])
                pos = st["pos"]
                take = min(frames, max(0, end - pos))
                if take > 0:
                    out[:take] += buf[pos : pos + take]
                    st["pos"] = pos + take
                if st["pos"] >= end:
                    self._take_stream = None
        return out

    def analyze_take_pitch(
        self,
        asset_id: str,
        in_s: float = 0.0,
        out_s: float | None = None,
    ) -> dict[str, Any]:
        """Run YIN pitch contour + note segmentation on a take or trimmed range."""
        pcm = self.mixer.get_asset_pcm(asset_id) if self.mixer is not None else None
        if pcm is None or pcm.shape[0] == 0:
            return {"frames": [], "notes": [], "median_hz": None, "dominant_note": None}
        n = pcm.shape[0]
        i0 = int(clamp(round(in_s * self.sr), 0, max(0, n - 1)))
        i1 = int(clamp(round((n / float(self.sr) if out_s is None else out_s) * self.sr), i0 + 1, n))
        frames = analyze_clip_pitch(pcm[i0:i1], sr=self.sr)
        notes = segment_pitch_notes(frames)
        hz_vals = sorted(f["hz"] for f in frames if f.get("hz") is not None)
        med_hz = hz_vals[len(hz_vals) // 2] if hz_vals else None
        dom_note = notes[0]["note"] if notes else (next((f["note"] for f in frames if f.get("note")), None))
        return {
            "frames": frames,
            "notes": notes,
            "median_hz": med_hz,
            "dominant_note": dom_note,
        }

    def process_take(
        self,
        asset_id: str,
        in_s: float = 0.0,
        out_s: float | None = None,
        normalize_db: float | None = -1.0,
        hp_hz: float = 80.0,
        lp_hz: float = 0.0,
        gate_thresh_db: float | None = -48.0,
        trim_silence: bool = False,
        fade_in_s: float = 0.01,
        fade_out_s: float = 0.02,
        gain_db: float = 0.0,
        reverse: bool = False,
    ) -> np.ndarray:
        """Trim, condition (`prepare_audio` with safe gate clamp), and normalize a take."""
        pcm = self.mixer.get_asset_pcm(asset_id) if self.mixer is not None else None
        if pcm is None or pcm.shape[0] == 0:
            return np.zeros((0, 2), dtype=np.float32)
        n = pcm.shape[0]
        i0 = int(clamp(round(in_s * self.sr), 0, max(0, n - 1)))
        i1 = int(clamp(round((n / float(self.sr) if out_s is None else out_s) * self.sr), i0 + 1, n))
        trimmed = pcm[i0:i1].copy()
        return prepare_audio(
            trimmed,
            sr=self.sr,
            target_db=normalize_db,
            hp_hz=hp_hz,
            lp_hz=lp_hz,
            gate_thresh_db=gate_thresh_db,
            trim_silence=trim_silence,
            fade_in_s=fade_in_s,
            fade_out_s=fade_out_s,
            gain_db=gain_db,
            reverse=reverse,
        )

    def save_edited_take_to_vault(
        self,
        asset_id: str,
        in_s: float = 0.0,
        out_s: float | None = None,
        normalize_db: float | None = -1.0,
        hp_hz: float = 80.0,
        lp_hz: float = 0.0,
        gate_thresh_db: float | None = -48.0,
        trim_silence: bool = False,
        fade_in_s: float = 0.01,
        fade_out_s: float = 0.02,
        gain_db: float = 0.0,
        reverse: bool = False,
        name: str | None = None,
    ) -> Any:
        vault = self._vault()
        if vault is None:
            raise RuntimeError("MediaVault is not available.")
        pcm = self.process_take(
            asset_id,
            in_s=in_s,
            out_s=out_s,
            normalize_db=normalize_db,
            hp_hz=hp_hz,
            lp_hz=lp_hz,
            gate_thresh_db=gate_thresh_db,
            trim_silence=trim_silence,
            fade_in_s=fade_in_s,
            fade_out_s=fade_out_s,
            gain_db=gain_db,
            reverse=reverse,
        )
        if pcm.shape[0] == 0:
            raise ValueError("Selected take range contains no audio.")
        orig = vault.get_asset(asset_id)
        base = Path(getattr(orig, "name", "Take")).stem if orig is not None else "Take"
        out_name = name or f"{base} (Edited)"
        asset = vault.import_audio_array(pcm, self.sr, out_name, source="take", tags=["take", "edited"])
        proj = self._project()
        if proj is not None and asset.id not in proj.takes_asset_ids:
            proj.takes_asset_ids.append(asset.id)
            self._commit("Save edited take", push_undo=True)
        if self.store is not None and hasattr(self.store, "emit"):
            try:
                self.store.emit(
                    "vault_changed",
                    {"action": "import_audio", "asset": asset, "asset_id": asset.id},
                )
            except Exception:
                pass
        return asset
