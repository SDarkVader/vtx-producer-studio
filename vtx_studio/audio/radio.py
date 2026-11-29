"""Independent Radio Deck + 18-Parameter Character Rack for VTX Producer Studio.

Completely decoupled from Timeline play/pause transport while feeding directly
into `mixer.get_strip('music')` AND updating its own isolated `BroadcastMeter`
for Audio-Reactive HUD `source='radio'`.

All heavy work (`keepPitch` WSOLA time-stretching and next-track FFmpeg decoding)
runs on a dedicated background worker so the PortAudio callback NEVER blocks.
"""

from __future__ import annotations

import copy
import math
import random
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

import numpy as np

from vtx_studio.audio.dsp import (
    SAMPLE_RATE,
    BiquadFilter,
    ConvolverReverb,
    LfoWobble,
    StereoEcho,
    TanhDrive,
    clamp,
    constant_power_pan,
    ensure_stereo_f32,
    ms_width,
    resample_stereo,
    time_stretch_wsola,
)
from vtx_studio.audio.metering import BroadcastMeter

try:
    from vtx_studio.core.ffmpeg_utils import AUDIO_EXTENSIONS, load_classic_data
except Exception:  # pragma: no cover
    AUDIO_EXTENSIONS = {".wav", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".aif", ".aiff"}
    load_classic_data = None

try:
    from vtx_studio.core.models import DEFAULT_RADIO_PARAMS
except Exception:  # pragma: no cover
    DEFAULT_RADIO_PARAMS = {
        "hp": 10.0,
        "lp": 20000.0,
        "bass": 0.0,
        "mid": 0.0,
        "midFreq": 1000.0,
        "treble": 0.0,
        "drive": 0.0,
        "driveMix": 0.5,
        "wobble": 0.0,
        "wobbleRate": 3.0,
        "width": 1.0,
        "pan": 0.0,
        "echo": 0.0,
        "echoTime": 0.25,
        "space": 0.0,
        "hiss": 0.0,
        "speed": 1.0,
        "keepPitch": True,
    }

_SILENCE_THRESH = 1e-5  # -100 dBFS


def load_radio_presets() -> dict[str, dict[str, Any]]:
    """Load all 9 authentic VTX Radio Character Rack presets from `classic_data.json`."""
    raw_presets: dict[str, dict[str, Any]] = {}
    low_hz = [10, 40, 60, 80, 120, 180, 250, 350, 500, 800, 1200, 2000]
    high_hz = [20000, 12000, 9000, 7000, 5500, 4000, 3400, 2500, 1800, 1200, 800, 500]
    rate_hz = [0.5, 1, 2, 3, 5, 7, 10]
    times_ms = [60, 90, 120, 160, 200, 250, 300, 375, 450, 500, 600, 750, 900, 1000]

    if load_classic_data is not None:
        try:
            data = load_classic_data()
            raw_presets = data.get("PRESETS", {}) or {}
            low_hz = data.get("RADIO_LOW_HZ", low_hz)
            high_hz = data.get("RADIO_HIGH_HZ", high_hz)
            rate_hz = data.get("RADIO_RATE_HZ", rate_hz)
            times_ms = data.get("TIMES", times_ms)
        except Exception:
            raw_presets = {}

    if not raw_presets:
        raw_presets = {
            "Flat": {},
            "Cabin": {"low": 5, "high": 4, "drive": 0.1, "bass": -1},
            "Telephone": {"low": 7, "high": 6, "drive": 0.35, "treble": 2, "width": 0},
            "Underwater": {"high": 10, "wobble": 0.45, "rate": 2, "reverb": 0.35, "room": 2, "bass": 3},
            "Tape": {"high": 3, "bass": 2, "wobble": 0.25, "rate": 3, "static": 0.25, "drive": 0.2},
            "Hall": {"reverb": 0.45, "room": 2, "echo": 0.15, "time": 7, "fb": 0.3, "treble": 1},
            "Bunker": {"low": 3, "high": 5, "reverb": 0.5, "room": 3, "echo": 0.25, "time": 9, "fb": 0.5, "drive": 0.15},
            "Slowed and wet": {"speed": 0.8, "reverb": 0.4, "room": 3, "bass": 3, "lock": False},
            "Chipmunk": {"speed": 1.5, "treble": 3, "lock": False},
        }

    resolved: dict[str, dict[str, Any]] = {}
    for name, cfg in raw_presets.items():
        p = copy.deepcopy(DEFAULT_RADIO_PARAMS)
        if "low" in cfg:
            idx = max(0, min(len(low_hz) - 1, int(cfg["low"])))
            p["hp"] = float(low_hz[idx])
        if "high" in cfg:
            idx = max(0, min(len(high_hz) - 1, int(cfg["high"])))
            p["lp"] = float(high_hz[idx])
        if "bass" in cfg:
            p["bass"] = float(cfg["bass"])
        if "mid" in cfg:
            p["mid"] = float(cfg["mid"])
        if "midFreq" in cfg:
            p["midFreq"] = float(cfg["midFreq"])
        if "treble" in cfg:
            p["treble"] = float(cfg["treble"])
        if "drive" in cfg:
            p["drive"] = float(cfg["drive"])
            p["driveMix"] = float(cfg.get("driveMix", min(1.0, max(0.35, float(cfg["drive"]) * 1.4))))
        if "wobble" in cfg:
            p["wobble"] = float(cfg["wobble"])
        if "rate" in cfg:
            idx = max(0, min(len(rate_hz) - 1, int(cfg["rate"])))
            p["wobbleRate"] = float(rate_hz[idx])
        if "width" in cfg:
            p["width"] = float(cfg["width"])
        if "pan" in cfg:
            p["pan"] = float(cfg["pan"])
        if "echo" in cfg:
            p["echo"] = float(cfg["echo"])
        if "time" in cfg:
            idx = max(0, min(len(times_ms) - 1, int(cfg["time"])))
            p["echoTime"] = float(times_ms[idx]) / 1000.0
        if "fb" in cfg:
            p["_echoFb"] = float(cfg["fb"])
        if "reverb" in cfg:
            p["space"] = float(cfg["reverb"])
        if "room" in cfg:
            p["_roomIdx"] = int(cfg["room"])
        if "static" in cfg:
            p["hiss"] = float(cfg["static"])
        if "speed" in cfg:
            p["speed"] = float(cfg["speed"])
        if "lock" in cfg:
            p["keepPitch"] = bool(cfg["lock"])
        resolved[name] = p
    return resolved


def _time_stretch_keep_pitch(stereo: np.ndarray, speed: float, sr: int = SAMPLE_RATE) -> np.ndarray:
    """Phase-aligned WSOLA time-stretch preserving pitch when `keepPitch=True`."""
    return time_stretch_wsola(stereo, clamp(float(speed), 0.5, 2.0), sr=sr)


class _RadioRackProcessor:
    """Stateful 18-parameter Character Rack processor with zero-CPU idle bypass."""

    def __init__(self, sr: int = SAMPLE_RATE, offline: bool = False) -> None:
        self.sr = int(sr)
        self.offline = bool(offline)
        self.hp = BiquadFilter("highpass", 10.0, sr=self.sr, q=0.707)
        self.lp = BiquadFilter("lowpass", 20000.0, sr=self.sr, q=0.707)
        self.bass = BiquadFilter("lowshelf", 110.0, sr=self.sr, q=0.707, gain_db=0.0)
        self.mid = BiquadFilter("peaking", 1000.0, sr=self.sr, q=0.9, gain_db=0.0)
        self.treble = BiquadFilter("highshelf", 4500.0, sr=self.sr, q=0.707, gain_db=0.0)
        self.drive = TanhDrive(0.0, mix=0.5)
        self.wobble = LfoWobble(sr=self.sr, depth=0.0, rate_hz=3.0)
        self.echo = StereoEcho(sr=self.sr, delay_s=0.25, feedback=0.35, tone_hz=4200.0)
        self.reverb = ConvolverReverb(
            sr=self.sr,
            decay=2.2,
            damp_hz=4500.0,
            room_idx=2,
            async_rebuild=not self.offline,
        )
        self.hiss_hp = BiquadFilter("highpass", 1800.0, sr=self.sr, q=0.707)
        self._rng = np.random.default_rng(0x524144)

    def reset(self) -> None:
        self.hp.reset()
        self.lp.reset()
        self.bass.reset()
        self.mid.reset()
        self.treble.reset()
        self.wobble.reset()
        self.echo.reset()
        self.reverb.reset()
        self.hiss_hp.reset()

    def _make_hiss(self, frames: int) -> np.ndarray:
        w = self._rng.uniform(-1.0, 1.0, frames).astype(np.float32)
        mono = 0.5 * w
        stereo = np.column_stack((mono, self._rng.uniform(-0.5, 0.5, frames).astype(np.float32)))
        return self.hiss_hp.process(stereo)

    def process(
        self,
        stereo: np.ndarray,
        params: dict[str, Any],
        bypass: bool = False,
        volume: float = 0.85,
        is_playing_audio: bool = True,
    ) -> np.ndarray:
        x = ensure_stereo_f32(stereo)
        n = x.shape[0]
        if n == 0:
            return x

        in_peak = float(np.max(np.abs(x)))
        # Complete 0% CPU bypass when Radio is paused/silent and all tails have decayed below -100 dB
        if not is_playing_audio and in_peak <= _SILENCE_THRESH and self.echo.is_idle and self.reverb.is_idle:
            return np.zeros((n, 2), dtype=np.float32)

        if bypass:
            return (x * np.float32(clamp(volume, 0.0, 2.0))).astype(np.float32, copy=False)

        self.hp.update(freq_hz=float(params.get("hp", 10.0)))
        self.lp.update(freq_hz=float(params.get("lp", 20000.0)))
        self.bass.update(gain_db=float(params.get("bass", 0.0)))
        self.mid.update(
            freq_hz=float(params.get("midFreq", 1000.0)),
            gain_db=float(params.get("mid", 0.0)),
        )
        self.treble.update(gain_db=float(params.get("treble", 0.0)))
        self.drive.update(
            drive=float(params.get("drive", 0.0)),
            mix=float(params.get("driveMix", 0.5)),
        )
        self.wobble.update(
            depth=float(params.get("wobble", 0.0)),
            rate_hz=float(params.get("wobbleRate", 3.0)),
        )
        echo_amt = clamp(float(params.get("echo", 0.0)), 0.0, 1.0)
        echo_fb = clamp(float(params.get("_echoFb", 0.35)), 0.0, 0.85)
        self.echo.update(delay_s=float(params.get("echoTime", 0.25)), feedback=echo_fb)
        space_amt = clamp(float(params.get("space", 0.0)), 0.0, 1.0)
        room_idx = params.get("_roomIdx", 2)
        if isinstance(room_idx, int) and 0 <= room_idx < 4:
            self.reverb.update(room_idx=room_idx, sync=self.offline)

        if in_peak > _SILENCE_THRESH:
            y = self.hp.process(x)
            y = self.lp.process(y)
            y = self.bass.process(y)
            y = self.mid.process(y)
            y = self.treble.process(y)
            y = self.drive.process(y)
            y = self.wobble.process(y)
            y = ms_width(y, float(params.get("width", 1.0)))
            y = constant_power_pan(y, float(params.get("pan", 0.0)))
            y_peak = float(np.max(np.abs(y)))
        else:
            y = np.zeros((n, 2), dtype=np.float32)
            y_peak = 0.0

        out = y.copy()
        # Bypass Echo when input energy AND echo tail are below -100 dB
        if echo_amt > 1e-4 and y_peak > _SILENCE_THRESH:
            out += self.echo.process(y * np.float32(echo_amt))
        elif not self.echo.is_idle:
            out += self.echo.process(np.zeros((n, 2), dtype=np.float32))

        # Bypass Reverb when input energy AND reverb tail are below -100 dB
        if space_amt > 1e-4 and y_peak > _SILENCE_THRESH:
            out += self.reverb.process(y * np.float32(space_amt * 1.2))
        elif not self.reverb.is_idle:
            out += self.reverb.process(np.zeros((n, 2), dtype=np.float32))

        # Playback-gated radio hiss: ONLY plays while a song is actively sounding
        hiss_amt = clamp(float(params.get("hiss", 0.0)), 0.0, 1.0)
        if is_playing_audio and hiss_amt > 1e-4:
            out += self._make_hiss(n) * np.float32(hiss_amt * 0.07)

        out *= np.float32(clamp(volume, 0.0, 2.0))
        return out.astype(np.float32, copy=False)


class RadioEngine:
    """Dedicated independent Radio Deck & 18-param Character Rack feeding `mixer.get_strip('music')`."""

    def __init__(
        self,
        store: Any,
        mixer: Any,
        sr: int = SAMPLE_RATE,
        attach_mixer: bool = True,
        attach_store_events: bool = True,
    ) -> None:
        self.store = store
        self.mixer = mixer
        self.sr = int(sr)
        self._lock = threading.RLock()

        self.presets: dict[str, dict[str, Any]] = load_radio_presets()
        self._rack = _RadioRackProcessor(sr=self.sr, offline=False)
        self.meter = BroadcastMeter(sr=self.sr)

        # Background worker for keepPitch WSOLA stretching & next-track PCM preloading (ZERO callback blocking!)
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vtx-radio-worker")
        self._stretch_gen = 0
        self._stretch_future: Future[Any] | None = None
        self._load_gen = 0
        self._pending_load_asset_id: str = ""

        # Playback state (normalized [0..1] progress guarantees pos <= dur & zero jumps on speed/keepPitch change!)
        self.playing: bool = False
        self._pcm: np.ndarray | None = None
        self._pcm_asset_id: str = ""
        self._pcm_stretched: np.ndarray | None = None
        self._pcm_stretch_key: tuple[str, float] = ("", 1.0)
        self._norm_pos: float = 0.0
        self._current_index: int = 0
        self._history: list[int] = []

        # Atomic config snapshot read by PortAudio thread (NEVER mutates RadioState from audio thread!)
        self._rt_params: dict[str, Any] = copy.deepcopy(DEFAULT_RADIO_PARAMS)
        self._rt_bypass: bool = False
        self._rt_volume: float = 0.85
        self._rt_repeat: str = "all"
        self._rt_shuffle: bool = False
        self._rt_playlist: list[str] = []

        # Tuning static burst queue
        self._burst_buf: np.ndarray | None = None
        self._burst_pos: int = 0

        # Live performance tap
        self._tap_active: bool = False
        self._tap_chunks: list[np.ndarray] = []
        self._tap_listeners: list[Callable[[np.ndarray], None]] = []

        self._unsubs: list[Callable[[], None]] = []

        if attach_mixer and self.mixer is not None:
            self.mixer.register_source("music", self._render_block)
            self.mixer.register_panic_hook(self.pause)
            self.mixer.attach_radio_engine(self)

        self._sync_rt_snapshot()
        self._load_active_track_buffer(reset_pos=False)

        if attach_store_events and self.store is not None:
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
            self.store.subscribe("radio_changed", self._on_radio_changed),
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
        with self._lock:
            self.playing = False
            self._pcm = None
            self._pcm_asset_id = ""
            self._pcm_stretched = None
            self._burst_buf = None
            self._rack.reset()
            self.meter.reset_all()
        if self.mixer is not None and hasattr(self.mixer, "unregister_source"):
            try:
                self.mixer.unregister_source(self._render_block)
            except Exception:
                pass
        try:
            self._worker.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    def _on_project_loaded(self, payload: Any = None) -> None:
        with self._lock:
            self.playing = False
            self._pcm = None
            self._pcm_asset_id = ""
            self._pcm_stretched = None
            self._pcm_stretch_key = ("", 1.0)
            self._norm_pos = 0.0
            self._burst_buf = None
            self._burst_pos = 0
            self._history.clear()
            self._stretch_gen += 1
            self._load_gen += 1
            self._pending_load_asset_id = ""
            self._rack.reset()
            self.meter.reset_all()
            rs = self._radio_state()
            if rs is not None:
                rs.playing = False
        self._sync_rt_snapshot()
        self._load_active_track_buffer(reset_pos=False)

    def _on_project_changed(self, payload: Any = None) -> None:
        reason = str(payload.get("reason", "")) if isinstance(payload, dict) else ""
        if reason in ("new_project", "switch_project", "import_project", "restore_save_point"):
            self._on_project_loaded(payload)
            return
        self._sync_rt_snapshot()

    def _on_vault_changed(self, payload: Any = None) -> None:
        if not isinstance(payload, dict) or payload.get("action") != "delete":
            return
        aid = str(payload.get("asset_id") or "")
        if not aid:
            return
        stop_needed = False
        with self._lock:
            if self._pcm_stretch_key[0] == aid:
                self._pcm_stretched = None
                self._pcm_stretch_key = ("", 1.0)
            if self._pcm_asset_id == aid:
                stop_needed = True
                self.playing = False
                self._pcm = None
                self._pcm_asset_id = ""
                self._pcm_stretched = None
                self._norm_pos = 0.0
                self._stretch_gen += 1
                self._rack.reset()
                self.meter.reset_all()
                rs = self._radio_state()
                if rs is not None:
                    rs.playing = False
                    rs.position_s = 0.0
        self._sync_rt_snapshot()
        if stop_needed:
            self._load_active_track_buffer(reset_pos=True)

    def _on_radio_changed(self, payload: Any = None) -> None:
        self._sync_rt_snapshot()
        rs = self._radio_state()
        if rs is None:
            return
        if not rs.playlist_asset_ids:
            with self._lock:
                self.playing = False
                self._pcm = None
                self._pcm_asset_id = ""
                self._pcm_stretched = None
                self._norm_pos = 0.0
                self._rack.reset()
                self.meter.reset_all()
            return
        # If current asset ID no longer matches active playlist slot, reload cleanly
        idx = int(clamp(rs.current_index, 0, len(rs.playlist_asset_ids) - 1))
        if rs.playlist_asset_ids[idx] != self._pcm_asset_id:
            self._load_active_track_buffer(reset_pos=False)
        else:
            self._maybe_schedule_stretch()

    # ------------------------------------------------------------------
    # State Helpers
    # ------------------------------------------------------------------
    def _radio_state(self) -> Any:
        proj = getattr(self.store, "project", None) if self.store is not None else None
        return getattr(proj, "radio", None) if proj is not None else None

    def _vault(self) -> Any:
        return getattr(self.store, "vault", None) if self.store is not None else None

    def _sync_rt_snapshot(self) -> None:
        rs = self._radio_state()
        if rs is None:
            return
        with self._lock:
            self._rt_params = dict(rs.params)
            self._rt_bypass = bool(rs.rack_bypass)
            self._rt_volume = float(rs.volume)
            self._rt_repeat = str(rs.repeat)
            self._rt_shuffle = bool(rs.shuffle)
            self._rt_playlist = list(rs.playlist_asset_ids)
            if self._rt_playlist:
                self._current_index = int(clamp(rs.current_index, 0, len(self._rt_playlist) - 1))
            else:
                self._current_index = 0

    def _commit_radio(self, push_undo: bool = False, undo_key: str | None = None) -> None:
        self._sync_rt_snapshot()
        if self.store is None:
            return
        if hasattr(self.store, "commit"):
            try:
                self.store.commit("radio_update", push_undo=push_undo, undo_key=undo_key)
            except TypeError:
                try:
                    self.store.commit("radio_update", push_undo=push_undo)
                except Exception:
                    pass
            except Exception:
                pass
        if hasattr(self.store, "emit"):
            try:
                self.store.emit("radio_changed", self.get_status())
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Background WSOLA Time-Stretch & Track Preload (Zero Callback Blocking!)
    # ------------------------------------------------------------------
    def _maybe_schedule_stretch(self) -> None:
        with self._lock:
            pcm = self._pcm
            aid = self._pcm_asset_id
            params = dict(self._rt_params)
            speed = clamp(float(params.get("speed", 1.0)), 0.5, 2.0)
            keep_pitch = bool(params.get("keepPitch", True))
            if pcm is None or pcm.shape[0] == 0 or not keep_pitch or abs(speed - 1.0) <= 1e-3:
                return
            key = (aid, round(speed, 3))
            if self._pcm_stretched is not None and self._pcm_stretch_key == key:
                return
            self._stretch_gen += 1
            gen = self._stretch_gen

        def _job() -> None:
            if gen != self._stretch_gen:
                return
            stretched = _time_stretch_keep_pitch(pcm, speed, sr=self.sr)
            with self._lock:
                if gen == self._stretch_gen and self._pcm_asset_id == aid:
                    self._pcm_stretched = stretched
                    self._pcm_stretch_key = key

        try:
            self._stretch_future = self._worker.submit(_job)
        except Exception:
            pass

    def wait_background_work(self, timeout: float = 5.0) -> None:
        """Wait for any pending background WSOLA stretch to finish (useful in tests)."""
        fut = self._stretch_future
        if fut is not None:
            try:
                fut.result(timeout=timeout)
            except Exception:
                pass

    def _prewarm_next_track_async(self) -> None:
        with self._lock:
            playlist = list(self._rt_playlist)
            if len(playlist) <= 1:
                return
            next_idx = (self._current_index + 1) % len(playlist)
            next_aid = playlist[next_idx]
        if self.mixer is None or not next_aid:
            return
        if hasattr(self.mixer, "get_cached_asset_pcm") and self.mixer.get_cached_asset_pcm(next_aid) is not None:
            return

        def _warm() -> None:
            try:
                self.mixer.get_asset_pcm(next_aid)
            except Exception:
                pass

        try:
            self._worker.submit(_warm)
        except Exception:
            pass

    def _schedule_track_load_async(self, target_idx: int, target_aid: str) -> None:
        with self._lock:
            if self._pending_load_asset_id == target_aid:
                return
            self._load_gen += 1
            gen = self._load_gen
            self._pending_load_asset_id = target_aid

        def _load() -> None:
            pcm = self.mixer.get_asset_pcm(target_aid) if self.mixer is not None else None
            with self._lock:
                if gen != self._load_gen:
                    return
                self._pending_load_asset_id = ""
                if pcm is not None and pcm.shape[0] > 0:
                    self._pcm = pcm
                    self._pcm_asset_id = target_aid
                    self._pcm_stretched = None
                    self._pcm_stretch_key = ("", 1.0)
                    self._current_index = target_idx
                    self._norm_pos = 0.0
                else:
                    self.playing = False
            self._maybe_schedule_stretch()
            self._prewarm_next_track_async()

        try:
            self._worker.submit(_load)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Persistent Playlist Management (backed by MediaVault)
    # ------------------------------------------------------------------
    def import_files(self, paths: list[str | Path]) -> list[Any]:
        """Vault audio files and append them to the persistent Radio playlist."""
        vault = self._vault()
        rs = self._radio_state()
        if vault is None or rs is None:
            return []
        added: list[Any] = []
        existing = set(rs.playlist_asset_ids)
        for p in paths:
            fp = Path(p)
            if not fp.is_file() or fp.suffix.lower() not in AUDIO_EXTENSIONS:
                continue
            try:
                asset = vault.import_file(fp, source="upload", tags=["radio"])
                if asset.id not in existing:
                    rs.playlist_asset_ids.append(asset.id)
                    existing.add(asset.id)
                added.append(asset)
            except Exception:
                continue
        if added:
            if rs.current_index >= len(rs.playlist_asset_ids):
                rs.current_index = 0
            self._sync_rt_snapshot()
            self._load_active_track_buffer(reset_pos=False)
            if self.store is not None and hasattr(self.store, "emit"):
                try:
                    self.store.emit(
                        "vault_changed",
                        {
                            "action": "import",
                            "asset": added[-1],
                            "asset_id": added[-1].id,
                            "asset_ids": [a.id for a in added],
                            "count": len(added),
                        },
                    )
                except Exception:
                    pass
            self._commit_radio(push_undo=True)
        return added

    def import_folder(self, folder_path: str | Path, recursive: bool = True) -> list[Any]:
        """Vault every audio file inside a folder and remember the folder in project state."""
        folder = Path(folder_path)
        if not folder.is_dir():
            return []
        rs = self._radio_state()
        if rs is not None:
            fstr = str(folder.resolve())
            if fstr not in rs.linked_folders:
                rs.linked_folders.append(fstr)
        it = folder.rglob("*") if recursive else folder.glob("*")
        files = sorted(p for p in it if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS)
        return self.import_files(files)

    def add_asset(self, asset_id: str, select: bool = False) -> None:
        rs = self._radio_state()
        if rs is None or not asset_id:
            return
        if asset_id not in rs.playlist_asset_ids:
            rs.playlist_asset_ids.append(asset_id)
        if select:
            rs.current_index = rs.playlist_asset_ids.index(asset_id)
            self._sync_rt_snapshot()
            self._load_active_track_buffer(reset_pos=True)
        self._commit_radio(push_undo=True)

    def remove_asset(self, asset_id: str) -> None:
        rs = self._radio_state()
        if rs is None or asset_id not in rs.playlist_asset_ids:
            return
        idx = rs.playlist_asset_ids.index(asset_id)
        rs.playlist_asset_ids.remove(asset_id)
        if not rs.playlist_asset_ids:
            self.pause()
            rs.current_index = 0
            with self._lock:
                self._pcm = None
                self._pcm_asset_id = ""
                self._pcm_stretched = None
                self._norm_pos = 0.0
        elif idx <= rs.current_index:
            rs.current_index = max(0, min(rs.current_index, len(rs.playlist_asset_ids) - 1))
            self._sync_rt_snapshot()
            self._load_active_track_buffer(reset_pos=True)
        self._commit_radio(push_undo=True)

    def clear_playlist(self) -> None:
        rs = self._radio_state()
        if rs is None:
            return
        self.pause()
        rs.playlist_asset_ids.clear()
        rs.current_index = 0
        rs.position_s = 0.0
        with self._lock:
            self._pcm = None
            self._pcm_asset_id = ""
            self._pcm_stretched = None
            self._norm_pos = 0.0
            self._current_index = 0
        self._commit_radio(push_undo=True)

    def list_playlist_assets(self) -> list[Any]:
        rs = self._radio_state()
        vault = self._vault()
        if rs is None or vault is None:
            return []
        out = []
        for aid in rs.playlist_asset_ids:
            a = vault.get_asset(aid)
            if a is not None:
                out.append(a)
        return out

    def get_current_asset(self) -> Any | None:
        rs = self._radio_state()
        vault = self._vault()
        if rs is None or vault is None or not rs.playlist_asset_ids:
            return None
        with self._lock:
            idx = int(clamp(self._current_index, 0, len(rs.playlist_asset_ids) - 1))
        return vault.get_asset(rs.playlist_asset_ids[idx])

    def _raw_track_duration_s(self) -> float:
        with self._lock:
            if self._pcm is not None and self._pcm.shape[0] > 0:
                return self._pcm.shape[0] / float(self.sr)
        asset = self.get_current_asset()
        return float(getattr(asset, "duration", 0.0)) if asset is not None else 0.0

    def current_track_duration_s(self) -> float:
        """Consistent playback duration in wall-clock playback seconds (`raw_dur / speed`)."""
        raw_dur = self._raw_track_duration_s()
        if raw_dur <= 0.0:
            return 0.0
        with self._lock:
            speed = clamp(float(self._rt_params.get("speed", 1.0)), 0.5, 2.0)
        return float(raw_dur / speed)

    def current_position_s(self) -> float:
        """Consistent playback position in wall-clock playback seconds (strictly in `[0, duration_s]`)."""
        dur = self.current_track_duration_s()
        with self._lock:
            return float(clamp(self._norm_pos, 0.0, 1.0) * dur)

    @property
    def _cursor(self) -> float:
        return self.current_position_s() * float(self.sr)

    @_cursor.setter
    def _cursor(self, val: float) -> None:
        dur = self.current_track_duration_s()
        if dur > 1e-6:
            self._norm_pos = float(clamp((float(val) / float(self.sr)) / dur, 0.0, 1.0))
        else:
            self._norm_pos = 0.0

    def _load_active_track_buffer(self, reset_pos: bool = False) -> bool:
        rs = self._radio_state()
        if rs is None or not rs.playlist_asset_ids:
            with self._lock:
                self._pcm = None
                self._pcm_asset_id = ""
                self._pcm_stretched = None
                self._pcm_stretch_key = ("", 1.0)
                self._norm_pos = 0.0
                self._current_index = 0
            return False
        idx = int(clamp(rs.current_index, 0, len(rs.playlist_asset_ids) - 1))
        rs.current_index = idx
        aid = rs.playlist_asset_ids[idx]
        if aid == self._pcm_asset_id and self._pcm is not None:
            with self._lock:
                self._current_index = idx
                if reset_pos:
                    self._norm_pos = 0.0
                    rs.position_s = 0.0
            self._maybe_schedule_stretch()
            return True

        pcm = self.mixer.get_asset_pcm(aid) if self.mixer is not None else None
        if pcm is None or pcm.shape[0] == 0:
            with self._lock:
                self._pcm = None
                self._pcm_asset_id = ""
                self._pcm_stretched = None
                self._norm_pos = 0.0
            return False

        with self._lock:
            self._pcm = pcm
            self._pcm_asset_id = aid
            self._pcm_stretched = None
            self._pcm_stretch_key = ("", 1.0)
            self._current_index = idx
            speed = clamp(float(rs.params.get("speed", 1.0)), 0.5, 2.0)
            play_dur_s = (pcm.shape[0] / float(self.sr)) / speed
            if reset_pos or play_dur_s <= 1e-6:
                self._norm_pos = 0.0
                rs.position_s = 0.0
            else:
                self._norm_pos = float(clamp(rs.position_s / play_dur_s, 0.0, 1.0))
        self._sync_rt_snapshot()
        self._maybe_schedule_stretch()
        self._prewarm_next_track_async()
        return True

    # ------------------------------------------------------------------
    # Independent Radio Transport Controls
    # ------------------------------------------------------------------
    def select_track(self, index: int, autoplay: bool = True, manual: bool = False) -> bool:
        rs = self._radio_state()
        if rs is None or not rs.playlist_asset_ids:
            return False
        n = len(rs.playlist_asset_ids)
        target = int(index) % n
        if target != rs.current_index:
            self._history.append(rs.current_index)
        rs.current_index = target
        ok = self._load_active_track_buffer(reset_pos=True)
        if manual and rs.tuning_static:
            self.trigger_tuning_burst()
        if autoplay and ok:
            self.play()
        else:
            self._commit_radio(push_undo=False)
        return ok

    def play(self) -> None:
        rs = self._radio_state()
        if rs is None:
            return
        if not self._load_active_track_buffer(reset_pos=False):
            return
        with self._lock:
            self.playing = True
            rs.playing = True
            rs.current_index = self._current_index
        self._sync_rt_snapshot()
        self._maybe_schedule_stretch()
        self._prewarm_next_track_async()
        self._commit_radio(push_undo=False)

    def pause(self) -> None:
        rs = self._radio_state()
        with self._lock:
            self.playing = False
            pos_s = self.current_position_s()
            if rs is not None:
                rs.playing = False
                rs.current_index = self._current_index
                rs.position_s = pos_s
        self._commit_radio(push_undo=False)

    def toggle(self) -> bool:
        if self.playing:
            self.pause()
        else:
            self.play()
        return self.playing

    def next_track(self, manual: bool = True) -> bool:
        return self.tune_dial(1, manual=manual)

    def prev_track(self, manual: bool = True) -> bool:
        return self.tune_dial(-1, manual=manual)

    def tune_dial(self, delta: int, manual: bool = True) -> bool:
        rs = self._radio_state()
        if rs is None or not rs.playlist_asset_ids:
            return False
        n = len(rs.playlist_asset_ids)
        cur_idx = self._current_index
        if rs.shuffle and n > 1:
            if delta < 0 and self._history:
                return self.select_track(self._history.pop(), autoplay=True, manual=manual)
            choices = [i for i in range(n) if i != cur_idx]
            return self.select_track(random.choice(choices), autoplay=True, manual=manual)
        target = (cur_idx + int(delta)) % n
        return self.select_track(target, autoplay=True, manual=manual)

    def seek(self, seconds: float) -> None:
        rs = self._radio_state()
        dur = self.current_track_duration_s()
        pos_s = clamp(float(seconds), 0.0, max(0.0, dur))
        with self._lock:
            self._norm_pos = float(clamp(pos_s / dur, 0.0, 1.0)) if dur > 1e-6 else 0.0
            if rs is not None:
                rs.position_s = pos_s
        self._commit_radio(push_undo=False)

    def jog(self, delta_s: float) -> None:
        self.seek(self.current_position_s() + float(delta_s))

    # ------------------------------------------------------------------
    # 18-Parameter Character Rack, Presets, Bypass & Tuning Burst
    # ------------------------------------------------------------------
    def set_param(self, key: str, value: Any) -> None:
        rs = self._radio_state()
        if rs is None:
            return
        need_stretch = False
        with self._lock:
            if key == "volume":
                rs.volume = float(clamp(value, 0.0, 2.0))
            elif key == "rack_bypass":
                rs.rack_bypass = bool(value)
            elif key == "tuning_static":
                rs.tuning_static = bool(value)
            elif key == "shuffle":
                rs.shuffle = bool(value)
            elif key == "repeat" and str(value) in ("all", "one", "off"):
                rs.repeat = str(value)
            else:
                rs.params[key] = value
                if key in ("keepPitch", "speed"):
                    need_stretch = True
        self._sync_rt_snapshot()
        if need_stretch:
            self._maybe_schedule_stretch()
        self._commit_radio(push_undo=True, undo_key=f"radio:{key}")

    def set_bypass(self, bypass: bool) -> None:
        self.set_param("rack_bypass", bool(bypass))

    def apply_preset(self, preset_name: str) -> dict[str, Any]:
        rs = self._radio_state()
        if preset_name == "Studio Clean" and "Flat" in self.presets:
            vals = copy.deepcopy(self.presets["Flat"])
        else:
            vals = copy.deepcopy(self.presets.get(preset_name, DEFAULT_RADIO_PARAMS))
        if rs is not None:
            with self._lock:
                rs.preset = preset_name
                rs.params = copy.deepcopy(DEFAULT_RADIO_PARAMS)
                rs.params.update(vals)
            self._sync_rt_snapshot()
            self._maybe_schedule_stretch()
            self._commit_radio(push_undo=True)
        return vals

    def reset_rack(self) -> None:
        rs = self._radio_state()
        if rs is not None:
            with self._lock:
                rs.preset = "Flat"
                rs.rack_bypass = False
                rs.params = copy.deepcopy(DEFAULT_RADIO_PARAMS)
                self._pcm_stretched = None
                self._pcm_stretch_key = ("", 1.0)
                self._rack.reset()
            self._sync_rt_snapshot()
            self._commit_radio(push_undo=True)

    def trigger_tuning_burst(self) -> None:
        """Queue classic 0.38s bandpass 2400 Hz radio tuning static burst."""
        n = int(0.38 * self.sr)
        rng = np.random.default_rng()
        noise = rng.uniform(-1.0, 1.0, (n, 2)).astype(np.float32)
        bp = BiquadFilter("bandpass", 2400.0, sr=self.sr, q=0.6)
        filtered = bp.process(noise)
        t = np.arange(n, dtype=np.float32) / float(self.sr)
        att_n = max(1, int(0.03 * self.sr))
        env = np.empty(n, dtype=np.float32)
        env[:att_n] = np.linspace(0.0, 0.5, att_n, dtype=np.float32)
        env[att_n:] = 0.5 * np.exp(-(t[att_n:] - 0.03) * 14.0)
        burst = filtered * env[:, np.newaxis]
        with self._lock:
            self._burst_buf = burst
            self._burst_pos = 0

    # ------------------------------------------------------------------
    # Live Performance Tap (for Recording Live Radio onto Armed Track)
    # ------------------------------------------------------------------
    def start_performance_tap(self) -> None:
        with self._lock:
            self._tap_chunks = []
            self._tap_active = True

    def stop_performance_tap(self) -> np.ndarray:
        with self._lock:
            self._tap_active = False
            if not self._tap_chunks:
                return np.zeros((0, 2), dtype=np.float32)
            audio = np.vstack(self._tap_chunks).astype(np.float32)
            self._tap_chunks = []
            return audio

    def add_tap_listener(self, fn: Callable[[np.ndarray], None]) -> None:
        with self._lock:
            if fn not in self._tap_listeners:
                self._tap_listeners.append(fn)

    def remove_tap_listener(self, fn: Callable[[np.ndarray], None]) -> None:
        with self._lock:
            self._tap_listeners = [f for f in self._tap_listeners if f is not fn]

    # ------------------------------------------------------------------
    # Real-Time Block Generator (ZERO FFmpeg, ZERO WSOLA, ZERO Store Mutations!)
    # ------------------------------------------------------------------
    def _select_rt_buffer(self, speed: float, keep_pitch: bool) -> tuple[np.ndarray | None, float]:
        if self._pcm is None or self._pcm.shape[0] == 0:
            return None, 1.0
        if keep_pitch and abs(speed - 1.0) > 1e-3:
            key = (self._pcm_asset_id, round(speed, 3))
            if self._pcm_stretched is not None and self._pcm_stretch_key == key:
                return self._pcm_stretched, 1.0
            # Background worker is computing WSOLA — seamlessly use raw buffer until atomic swap!
            return self._pcm, speed
        return self._pcm, speed

    def _render_block(self, frames: int, sr: int) -> np.ndarray:
        schedule_load: tuple[int, str] | None = None
        with self._lock:
            params = dict(self._rt_params)
            bypass = bool(self._rt_bypass)
            volume = float(self._rt_volume)
            speed = clamp(float(params.get("speed", 1.0)), 0.5, 2.0)
            keep_pitch = bool(params.get("keepPitch", True))

            dry = np.zeros((frames, 2), dtype=np.float32)
            sounding = False

            if self.playing and self._pcm is not None and self._pcm.shape[0] > 0:
                buf, step_rate = self._select_rt_buffer(speed, keep_pitch)
                if buf is not None and buf.shape[0] > 1:
                    sounding = True
                    n_buf = buf.shape[0]
                    cursor_samples = clamp(self._norm_pos, 0.0, 1.0) * float(n_buf)
                    positions = cursor_samples + np.arange(frames, dtype=np.float64) * step_rate
                    valid = positions < (n_buf - 1)
                    if np.all(valid):
                        i0 = np.floor(positions).astype(np.int64)
                        frac = (positions - i0).astype(np.float32)[:, np.newaxis]
                        dry = buf[i0] * (1.0 - frac) + buf[i0 + 1] * frac
                        next_cursor = float(positions[-1] + step_rate)
                        self._norm_pos = float(clamp(next_cursor / float(n_buf), 0.0, 1.0))
                    else:
                        cnt = int(np.sum(valid))
                        if cnt > 0:
                            p_v = positions[:cnt]
                            i0 = np.floor(p_v).astype(np.int64)
                            frac = (p_v - i0).astype(np.float32)[:, np.newaxis]
                            dry[:cnt] = buf[i0] * (1.0 - frac) + buf[i0 + 1] * frac
                        schedule_load = self._handle_track_ended_rt()

            out = self._rack.process(
                dry,
                params=params,
                bypass=bypass,
                volume=volume,
                is_playing_audio=sounding,
            )

            # Mix any active tuning static burst
            if self._burst_buf is not None:
                rem = self._burst_buf.shape[0] - self._burst_pos
                take = min(frames, rem)
                if take > 0:
                    out[:take] += self._burst_buf[self._burst_pos : self._burst_pos + take] * np.float32(volume)
                    self._burst_pos += take
                if self._burst_pos >= self._burst_buf.shape[0]:
                    self._burst_buf = None
                    self._burst_pos = 0

            # Update dedicated isolated Radio BroadcastMeter (zero-CPU when silent!)
            self.meter.process(out)

            if self._tap_active:
                self._tap_chunks.append(out.copy())
            listeners = list(self._tap_listeners)

        if schedule_load is not None:
            self._schedule_track_load_async(schedule_load[0], schedule_load[1])

        for fn in listeners:
            try:
                fn(out)
            except Exception:
                pass
        return out

    def _handle_track_ended_rt(self) -> tuple[int, str] | None:
        """Non-blocking track rollover inside audio thread (returns `(idx, aid)` if async decode needed)."""
        if self._rt_repeat == "one":
            self._norm_pos = 0.0
            return None
        playlist = self._rt_playlist
        n = len(playlist)
        if n == 0 or (self._rt_repeat == "off" and not self._rt_shuffle and self._current_index >= n - 1):
            self.playing = False
            self._norm_pos = 0.0
            return None

        next_idx = (
            random.choice([i for i in range(n) if i != self._current_index])
            if (self._rt_shuffle and n > 1)
            else (self._current_index + 1) % n
        )
        next_aid = playlist[next_idx]
        self._current_index = next_idx
        self._norm_pos = 0.0

        # Non-blocking cache-only lookup (NEVER spawns FFmpeg in PortAudio callback!)
        cached = self.mixer.get_cached_asset_pcm(next_aid) if (self.mixer is not None and hasattr(self.mixer, "get_cached_asset_pcm")) else None
        if cached is not None and cached.shape[0] > 0:
            self._pcm = cached
            self._pcm_asset_id = next_aid
            self._pcm_stretched = None
            self._pcm_stretch_key = ("", 1.0)
            self._maybe_schedule_stretch()
            self._prewarm_next_track_async()
            return None

        # Clear current buffer and offload decode to background worker
        self._pcm = None
        self._pcm_asset_id = ""
        self._pcm_stretched = None
        return (next_idx, next_aid)

    # ------------------------------------------------------------------
    # Offline Radio Render, Isolated Segment Render & Render-to-Vault
    # ------------------------------------------------------------------
    def _prepare_track_for_speed(self, base: np.ndarray, speed: float, keep_pitch: bool) -> np.ndarray:
        if abs(speed - 1.0) <= 1e-3:
            return base
        if keep_pitch:
            return _time_stretch_keep_pitch(base, speed, sr=self.sr)
        return resample_stereo(base, rate=speed)

    def render_offline_track(
        self,
        apply_rack: bool = True,
        max_duration_s: float | None = None,
    ) -> np.ndarray:
        """Offline-render the active Radio track.

        When `apply_rack=False` ("Dry"), outputs truly unmodified audio (no speed/keepPitch/rack).
        """
        rs = self._radio_state()
        if rs is None or not self._load_active_track_buffer(reset_pos=False):
            return np.zeros((0, 2), dtype=np.float32)

        with self._lock:
            base = self._pcm.copy() if self._pcm is not None else np.zeros((0, 2), dtype=np.float32)
            params = dict(rs.params)
            volume = float(rs.volume)

        if base.shape[0] == 0:
            return base

        # "Dry" (`apply_rack=False`) outputs truly unmodified source audio!
        if not apply_rack:
            src = base
            if max_duration_s is not None:
                cap = max(1, int(round(max_duration_s * self.sr)))
                src = src[:cap]
            return np.clip(src * np.float32(clamp(volume, 0.0, 2.0)), -1.0, 1.0).astype(np.float32, copy=False)

        speed = clamp(float(params.get("speed", 1.0)), 0.5, 2.0)
        keep_pitch = bool(params.get("keepPitch", True))
        src = self._prepare_track_for_speed(base, speed, keep_pitch)

        if max_duration_s is not None:
            cap = max(1, int(round(max_duration_s * self.sr)))
            src = src[:cap]

        has_tail = float(params.get("echo", 0.0)) > 1e-4 or float(params.get("space", 0.0)) > 1e-4
        tail_n = int(2.5 * self.sr) if has_tail else 0
        if max_duration_s is not None:
            tail_n = min(tail_n, max(0, int(round(max_duration_s * self.sr)) - src.shape[0]))

        total_n = src.shape[0] + tail_n
        out = np.zeros((total_n, 2), dtype=np.float32)
        rack = _RadioRackProcessor(sr=self.sr, offline=True)
        blk = 1024
        for pos in range(0, total_n, blk):
            n = min(blk, total_n - pos)
            if pos < src.shape[0]:
                take = min(n, src.shape[0] - pos)
                chunk = np.zeros((n, 2), dtype=np.float32)
                chunk[:take] = src[pos : pos + take]
                is_audio = True
            else:
                chunk = np.zeros((n, 2), dtype=np.float32)
                is_audio = False
            out[pos : pos + n] = rack.process(
                chunk,
                params=params,
                bypass=False,
                volume=volume,
                is_playing_audio=is_audio,
            )
        return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)

    def render_offline_segment(
        self,
        duration_s: float,
        start_s: float = 0.0,
        project: Any = None,
        vault: Any = None,
    ) -> np.ndarray:
        """Render exact `duration_s` of Radio playlist audio starting at `radio.position_s + start_s` with looping."""
        total_n = max(1, int(math.ceil(max(0.0, float(duration_s)) * self.sr)))
        proj = project if project is not None else (getattr(self.store, "project", None) if self.store else None)
        rs = getattr(proj, "radio", None) if proj is not None else self._radio_state()
        if rs is None or not rs.playlist_asset_ids or self.mixer is None:
            return np.zeros((total_n, 2), dtype=np.float32)

        playlist = list(rs.playlist_asset_ids)
        params = dict(rs.params)
        bypass = bool(rs.rack_bypass)
        volume = float(rs.volume)
        speed = 1.0 if bypass else clamp(float(params.get("speed", 1.0)), 0.5, 2.0)
        keep_pitch = bool(params.get("keepPitch", True))
        repeat = str(getattr(rs, "repeat", "all"))
        idx = int(clamp(getattr(rs, "current_index", 0), 0, len(playlist) - 1))

        # Offset by persisted position_s + requested start_s
        base_pos_s = max(0.0, float(getattr(rs, "position_s", 0.0))) + max(0.0, float(start_s))

        # Build continuous dry source stream of length `total_n` (honoring repeat/playlist advance)
        dry_stream = np.zeros((total_n, 2), dtype=np.float32)
        sounding_end = 0
        written = 0
        skip_s = base_pos_s
        guard = 0
        prepared_cache: dict[str, np.ndarray] = {}

        while written < total_n and guard < 64:
            guard += 1
            aid = playlist[idx]
            track_pcm = prepared_cache.get(aid)
            if track_pcm is None:
                raw = self.mixer.get_asset_pcm(aid, vault=vault)
                if raw is None or raw.shape[0] == 0:
                    if len(playlist) <= 1:
                        break
                    idx = (idx + 1) % len(playlist)
                    continue
                track_pcm = self._prepare_track_for_speed(raw, speed, keep_pitch)
                prepared_cache[aid] = track_pcm

            t_len = track_pcm.shape[0]
            t_dur = t_len / float(self.sr)
            if skip_s >= t_dur:
                skip_s -= t_dur
                if repeat == "one":
                    continue
                if repeat == "off" and idx >= len(playlist) - 1:
                    break
                idx = (idx + 1) % len(playlist)
                continue

            src_i0 = int(round(skip_s * self.sr))
            skip_s = 0.0
            take = min(total_n - written, t_len - src_i0)
            if take > 0:
                dry_stream[written : written + take] = track_pcm[src_i0 : src_i0 + take]
                written += take
                sounding_end = written

            if written < total_n:
                if repeat == "one":
                    continue
                if repeat == "off" and idx >= len(playlist) - 1:
                    break
                idx = (idx + 1) % len(playlist)

        out = np.zeros((total_n, 2), dtype=np.float32)
        rack = _RadioRackProcessor(sr=self.sr, offline=True)
        blk = 1024
        for pos in range(0, total_n, blk):
            n = min(blk, total_n - pos)
            out[pos : pos + n] = rack.process(
                dry_stream[pos : pos + n],
                params=params,
                bypass=bypass,
                volume=volume,
                is_playing_audio=(pos < sounding_end),
            )
        return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)

    def render_current_to_vault(self, apply_rack: bool = True, name: str | None = None) -> Any:
        """Offline-render the active Radio track directly into MediaVault for Timeline drop."""
        vault = self._vault()
        if vault is None:
            raise RuntimeError("MediaVault is not available.")
        cur_asset = self.get_current_asset()
        if cur_asset is None:
            raise ValueError("No active Radio track loaded to render.")
        pcm = self.render_offline_track(apply_rack=apply_rack)
        if pcm.shape[0] == 0:
            raise ValueError("Active Radio track has no decodable audio.")
        rs = self._radio_state()
        preset_tag = (rs.preset if rs is not None else "Rack") if apply_rack else "Dry"
        base = Path(getattr(cur_asset, "name", "radio_track")).stem
        out_name = name or f"{base} ({preset_tag})"
        asset = vault.import_audio_array(pcm, self.sr, out_name, source="radio", tags=["radio", preset_tag])
        if self.store is not None and hasattr(self.store, "emit"):
            try:
                self.store.emit(
                    "vault_changed",
                    {"action": "import_audio", "asset": asset, "asset_id": asset.id},
                )
            except Exception:
                pass
        return asset

    def get_reactive_snapshot(self) -> dict[str, Any]:
        """Thread-safe isolated Radio spectrum/RMS/LUFS snapshot for Audio-Reactive HUD `source='radio'`."""
        snap = self.meter.get_reactive_snapshot()
        snap["playing"] = bool(self.playing)
        snap["position_s"] = float(self.current_position_s())
        snap["duration_s"] = float(self.current_track_duration_s())
        return snap

    def get_status(self) -> dict[str, Any]:
        rs = self._radio_state()
        cur = self.get_current_asset()
        pos_s = self.current_position_s()
        dur_s = self.current_track_duration_s()
        with self._lock:
            cur_idx = int(self._current_index)
            if rs is not None and rs.playlist_asset_ids:
                rs.current_index = int(clamp(cur_idx, 0, len(rs.playlist_asset_ids) - 1))
                rs.position_s = pos_s
                rs.playing = bool(self.playing)
        return {
            "playing": bool(self.playing),
            "current_index": cur_idx,
            "playlist_count": len(rs.playlist_asset_ids) if rs is not None else 0,
            "current_asset_id": cur.id if cur is not None else "",
            "current_title": getattr(cur, "name", "") if cur is not None else "",
            "position_s": float(pos_s),
            "duration_s": float(dur_s),
            "preset": str(rs.preset) if rs is not None else "Flat",
            "rack_bypass": bool(rs.rack_bypass) if rs is not None else False,
            "volume": float(rs.volume) if rs is not None else 0.85,
        }
