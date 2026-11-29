"""Simultaneous Multi-Track Audio & Video Recorder for VTX Producer Studio.

Records all armed Audio tracks (`track.record_armed`) and optional armed Video
tracks synchronized with timeline playback (`punch_in_s`), provides live input
peak metering + YIN pitch monitoring + glitch-free FIFO ring monitoring, caches
hardware device probes off the GUI thread (60 s TTL), runs non-blocking cancellable
count-in, opens streams before timeline playback for sample-exact punch-in, and
never fabricates fake sine waves for real hardware inputs.
"""

from __future__ import annotations

import math
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np

from vtx_studio.audio.dsp import SAMPLE_RATE, clamp, ensure_stereo_f32, lin_to_db, yin_pitch

try:
    import sounddevice as sd
except Exception:  # pragma: no cover
    sd = None

try:
    from vtx_studio.core.ffmpeg_utils import find_ffmpeg, subprocess_creation_flags
except Exception:  # pragma: no cover
    find_ffmpeg = None
    subprocess_creation_flags = lambda: 0

SYNTHETIC_AUDIO_ID = "synthetic_tone"
SYNTHETIC_AUDIO_NAME = "Synthetic Test Tone (440 Hz + Pulse)"
RADIO_TAP_ID = "radio_tap"
RADIO_TAP_NAME = "Radio Deck Live Output"
SYNTHETIC_VIDEO_ID = "synthetic_video"
SYNTHETIC_VIDEO_NAME = "Synthetic SMPTE Test Card (Video)"

_DEVICE_CACHE_TTL_S = 60.0


def canonicalize_device_id(spec: str | None, kind: str = "audio") -> str:
    """Normalize legacy device display names and canonical IDs to canonical IDs."""
    s = (spec or "").strip()
    low = s.lower()
    if kind == "video":
        if not s or low in (SYNTHETIC_VIDEO_ID, SYNTHETIC_VIDEO_NAME.lower()):
            return SYNTHETIC_VIDEO_ID
        return s
    if not s or low in (SYNTHETIC_AUDIO_ID, SYNTHETIC_AUDIO_NAME.lower()):
        return SYNTHETIC_AUDIO_ID
    if low in (RADIO_TAP_ID, RADIO_TAP_NAME.lower()):
        return RADIO_TAP_ID
    return s


def _generate_synthetic_tone_block(start_sample: int, frames: int, sr: int = SAMPLE_RATE) -> np.ndarray:
    """440 Hz (A4) pure tone with crisp 2 Hz amplitude pulse for deterministic pitch & meter testing."""
    idx = np.arange(start_sample, start_sample + frames, dtype=np.float64)
    t = idx / float(sr)
    pulse = 0.55 + 0.45 * np.power(np.maximum(0.0, np.sin(2.0 * math.pi * 2.0 * t)), 2.0)
    tone = (np.sin(2.0 * math.pi * 440.0 * t) * 0.42 * pulse).astype(np.float32)
    return np.column_stack((tone, tone)).astype(np.float32)


def _generate_smpte_video_mp4(
    out_path: Path,
    duration_s: float,
    width: int = 640,
    height: int = 360,
    fps: float = 30.0,
) -> Path:
    """Generate a real MP4 SMPTE color-bar test video clip using FFmpeg 9.1."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    dur = max(0.25, float(duration_s))
    ffmpeg = find_ffmpeg() if find_ffmpeg is not None else "ffmpeg"
    cmd = [
        ffmpeg,
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"smptebars=duration={dur:.3f}:size={int(width)}x{int(height)}:rate={fps:.2f}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        "ultrafast",
        "-movflags",
        "+faststart",
        str(out_path),
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        timeout=30,
        creationflags=subprocess_creation_flags(),
    )
    if res.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        raise RuntimeError(f"FFmpeg synthetic video generation failed: {res.stderr.decode('utf-8', 'replace')}")
    return out_path


class MultiTrackRecorder:
    """Synchronized multi-track audio + video recorder with cached devices, async count-in & FIFO monitoring."""

    def __init__(
        self,
        store: Any,
        mixer: Any,
        radio_engine: Any = None,
        sr: int = SAMPLE_RATE,
        blocksize: int = 1024,
    ) -> None:
        self.store = store
        self.mixer = mixer
        self.radio_engine = radio_engine
        self.sr = int(sr)
        self.blocksize = int(blocksize)
        self._lock = threading.RLock()

        self.recording: bool = False
        self.counting_in: bool = False
        self.punch_in_s: float = 0.0
        self._start_monotonic: float = 0.0
        self._stop_event = threading.Event()
        self._capture_gate = threading.Event()
        self._count_in_thread: threading.Thread | None = None

        # Cached device enumeration (TTL 60s + background warm)
        self._device_lock = threading.Lock()
        self._audio_devices_cache: list[dict[str, Any]] | None = None
        self._audio_devices_ts: float = 0.0
        self._video_devices_cache: list[dict[str, Any]] | None = None
        self._video_devices_ts: float = 0.0
        self._warming_devices: bool = False

        # Per-track active recording state
        self._audio_buffers: dict[str, list[np.ndarray]] = {}
        self._track_sources: dict[str, str] = {}  # track_id -> 'synthetic' | 'radio_tap' | 'hardware'
        self._audio_streams: list[Any] = []
        self._threads: list[threading.Thread] = []
        self._radio_tap_listeners: list[Any] = []
        self._video_jobs: list[dict[str, Any]] = []
        self._temp_dir: tempfile.TemporaryDirectory | None = None

        # Live input metering & YIN pitch monitor
        self._track_meters: dict[str, dict[str, float]] = {}
        self._monitor_peak_db: float = -120.0
        self._monitor_rms_db: float = -120.0
        self._pitch_ring = np.zeros(int(0.08 * self.sr), dtype=np.float32)
        self._live_pitch: dict[str, Any] = {
            "hz": None,
            "confidence": 0.0,
            "note": None,
            "cents": None,
            "midi": None,
        }
        self._last_pitch_t: float = 0.0

        self._unsubs: list[Callable[[], None]] = []

        if self.mixer is not None and hasattr(self.mixer, "register_panic_hook"):
            self.mixer.register_panic_hook(self.abort_recording)
        if self.store is not None:
            self.attach_store(self.store)

    # ------------------------------------------------------------------
    # Reactive Store Wiring & Lifecycle
    # ------------------------------------------------------------------
    def attach_store(self, store: Any = None) -> None:
        if store is not None:
            self.store = store
        self.detach_store()
        if self.store is None or not hasattr(self.store, "subscribe"):
            return
        self._unsubs = [
            self.store.subscribe("project_loaded", lambda _p=None: self.abort_recording()),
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
        self.abort_recording()

    # ------------------------------------------------------------------
    # Cached Device Enumeration (TTL 60 s + Non-Blocking Background Warm)
    # ------------------------------------------------------------------
    def warm_device_cache_async(self) -> None:
        """Probe audio & DirectShow video devices off the GUI thread so Track Inspector never blocks."""
        with self._device_lock:
            if self._warming_devices:
                return
            self._warming_devices = True

        def _warm() -> None:
            try:
                self.list_input_devices(refresh=True)
            except Exception:
                pass
            try:
                self.list_video_devices(refresh=True)
            except Exception:
                pass
            finally:
                with self._device_lock:
                    self._warming_devices = False

        th = threading.Thread(target=_warm, name="vtx-device-warm", daemon=True)
        th.start()

    def _virtual_audio_devices(self) -> list[dict[str, Any]]:
        return [
            {
                "id": SYNTHETIC_AUDIO_ID,
                "name": SYNTHETIC_AUDIO_NAME,
                "channels": 2,
                "default_sr": self.sr,
                "device_index": None,
                "virtual": True,
            },
            {
                "id": RADIO_TAP_ID,
                "name": RADIO_TAP_NAME,
                "channels": 2,
                "default_sr": self.sr,
                "device_index": None,
                "virtual": True,
            },
        ]

    def _virtual_video_devices(self) -> list[dict[str, Any]]:
        return [
            {
                "id": SYNTHETIC_VIDEO_ID,
                "name": SYNTHETIC_VIDEO_NAME,
                "virtual": True,
            }
        ]

    def list_input_devices(self, refresh: bool = False) -> list[dict[str, Any]]:
        """Return cached WASAPI/system audio inputs + virtual test tone & Radio live tap (60 s TTL)."""
        now = time.monotonic()
        with self._device_lock:
            if (
                not refresh
                and self._audio_devices_cache is not None
                and (now - self._audio_devices_ts) < _DEVICE_CACHE_TTL_S
            ):
                return [dict(d) for d in self._audio_devices_cache]

        devices = self._virtual_audio_devices()
        if sd is not None:
            try:
                hostapis = sd.query_hostapis()
                wasapi_idx = next(
                    (i for i, api in enumerate(hostapis) if "wasapi" in str(api.get("name", "")).lower()),
                    None,
                )
                raw_devs = sd.query_devices()
                seen_names: set[str] = set()
                for idx, d in enumerate(raw_devs):
                    ch = int(d.get("max_input_channels", 0) or 0)
                    if ch <= 0:
                        continue
                    if wasapi_idx is not None and d.get("hostapi") != wasapi_idx:
                        continue
                    name = str(d.get("name", f"Input {idx}")).strip()
                    if not name or name in seen_names:
                        continue
                    seen_names.add(name)
                    devices.append(
                        {
                            "id": f"wasapi:{idx}",
                            "name": name,
                            "channels": min(2, ch),
                            "default_sr": int(d.get("default_samplerate", self.sr) or self.sr),
                            "device_index": idx,
                            "virtual": False,
                        }
                    )
                if len(devices) == 2:
                    for idx, d in enumerate(raw_devs):
                        ch = int(d.get("max_input_channels", 0) or 0)
                        if ch <= 0:
                            continue
                        name = str(d.get("name", f"Input {idx}")).strip()
                        if not name or name in seen_names:
                            continue
                        seen_names.add(name)
                        devices.append(
                            {
                                "id": f"audio:{idx}",
                                "name": name,
                                "channels": min(2, ch),
                                "default_sr": int(d.get("default_samplerate", self.sr) or self.sr),
                                "device_index": idx,
                                "virtual": False,
                            }
                        )
            except Exception:
                pass

        with self._device_lock:
            self._audio_devices_cache = [dict(d) for d in devices]
            self._audio_devices_ts = time.monotonic()
        return devices

    def list_video_devices(self, refresh: bool = False) -> list[dict[str, Any]]:
        """Return cached DirectShow cameras + virtual SMPTE camera (60 s TTL, ZERO GUI-thread FFmpeg stall)."""
        now = time.monotonic()
        with self._device_lock:
            if (
                not refresh
                and self._video_devices_cache is not None
                and (now - self._video_devices_ts) < _DEVICE_CACHE_TTL_S
            ):
                return [dict(d) for d in self._video_devices_cache]
            if not refresh and self._warming_devices and self._video_devices_cache is None:
                # Background probe already in flight; return virtual camera immediately without blocking GUI
                return self._virtual_video_devices()

        devices = self._virtual_video_devices()
        if find_ffmpeg is not None:
            try:
                ffmpeg = find_ffmpeg()
                res = subprocess.run(
                    [ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5,
                    creationflags=subprocess_creation_flags(),
                )
                text = (res.stderr or "") + "\n" + (res.stdout or "")
                in_video_section = False
                seen: set[str] = set()
                for line in text.splitlines():
                    low = line.lower()
                    if "directshow video devices" in low:
                        in_video_section = True
                        continue
                    if "directshow audio devices" in low:
                        in_video_section = False
                        continue
                    m = re.search(r'"([^"]+)"\s*\(video\)', line)
                    if m:
                        cam = m.group(1).strip()
                        if cam and cam not in seen:
                            seen.add(cam)
                            devices.append({"id": f"dshow:{cam}", "name": cam, "virtual": False})
                    elif in_video_section and "alternative name" not in low:
                        m2 = re.search(r'"([^"]+)"', line)
                        if m2:
                            cam = m2.group(1).strip()
                            if cam and cam not in seen:
                                seen.add(cam)
                                devices.append({"id": f"dshow:{cam}", "name": cam, "virtual": False})
            except Exception:
                pass

        with self._device_lock:
            self._video_devices_cache = [dict(d) for d in devices]
            self._video_devices_ts = time.monotonic()
        return devices

    # ------------------------------------------------------------------
    # Multi-Track Recording Control (Non-Blocking Count-In & Sample-Exact Sync)
    # ------------------------------------------------------------------
    def _resolve_device_index(self, device_spec: str) -> int | None:
        canon = canonicalize_device_id(device_spec, kind="audio")
        if canon in (SYNTHETIC_AUDIO_ID, RADIO_TAP_ID):
            return None
        if canon.startswith(("wasapi:", "audio:")):
            try:
                return int(canon.split(":", 1)[1])
            except ValueError:
                return None
        low = canon.lower()
        for dev in self.list_input_devices(refresh=False):
            if not dev["virtual"] and (dev["id"].lower() == low or dev["name"].lower() == low):
                return dev["device_index"]
        return None

    def _ingest_audio_chunk(self, track_id: str, stereo_f32: np.ndarray, monitor: bool = False) -> None:
        if not self._capture_gate.is_set():
            return
        blk = ensure_stereo_f32(stereo_f32)
        if blk.shape[0] == 0:
            return
        pk = float(np.max(np.abs(blk)))
        rms = math.sqrt(float(np.mean(blk * blk)) + 1e-18)
        pk_db = lin_to_db(pk)
        rms_db = lin_to_db(rms)

        with self._lock:
            if not self.recording:
                return
            buf_list = self._audio_buffers.get(track_id)
            if buf_list is not None:
                buf_list.append(blk.copy())
            self._track_meters[track_id] = {"peak_db": pk_db, "rms_db": rms_db}
            self._monitor_peak_db = max(pk_db, self._monitor_peak_db * 0.85 + pk_db * 0.15)
            self._monitor_rms_db = rms_db

            mono = 0.5 * (blk[:, 0] + blk[:, 1])
            n = mono.shape[0]
            if n >= self._pitch_ring.shape[0]:
                self._pitch_ring[:] = mono[-self._pitch_ring.shape[0] :]
            else:
                self._pitch_ring[:-n] = self._pitch_ring[n:]
                self._pitch_ring[-n:] = mono

            now = time.monotonic()
            if now - self._last_pitch_t >= 0.08:
                self._last_pitch_t = now
                self._live_pitch = yin_pitch(self._pitch_ring, sr=self.sr)

        # True FIFO Ring Buffer monitoring (ZERO overlapping _OneShotVoice pileup!)
        if monitor and self.mixer is not None:
            if hasattr(self.mixer, "push_monitor_audio"):
                self.mixer.push_monitor_audio(blk, strip_id=track_id, gain=0.85)
            else:
                self.mixer.queue_oneshot(track_id, blk, gain=0.85)

    def _run_count_in(
        self,
        count_in_beats: int,
        bpm: float,
        on_count_in_beat: Callable[[int, int], None] | None = None,
    ) -> bool:
        """Run count-in clicks on background thread; returns True if completed, False if cancelled."""
        total = int(count_in_beats)
        if total <= 0:
            return True
        spb = 60.0 / clamp(bpm, 30.0, 300.0)
        click_n = int(0.03 * self.sr)
        t = np.arange(click_n, dtype=np.float32) / float(self.sr)
        for i in range(total):
            if self._stop_event.is_set():
                return False
            if on_count_in_beat is not None:
                try:
                    on_count_in_beat(i + 1, total)
                except Exception:
                    pass
            if self.mixer is not None:
                freq = 1320.0 if i == 0 else 880.0
                c = (np.sin(2.0 * math.pi * freq * t) * np.exp(-t * 140.0) * 0.35).astype(np.float32)
                self.mixer.queue_oneshot("sfx", np.column_stack((c, c)))
            if self._stop_event.wait(min(spb, 1.5)):
                return False
        return not self._stop_event.is_set()

    def _begin_capture_now(
        self,
        proj: Any,
        armed_audio: list[Any],
        armed_video: list[Any],
        punch_in_s: float | None,
        play_timeline: bool,
    ) -> dict[str, Any]:
        """Open all input streams BEFORE starting timeline playback, then snap punch_in_s cleanly."""
        target_punch = float(proj.playhead_s if punch_in_s is None else max(0.0, punch_in_s))
        if play_timeline and getattr(proj, "loop_enabled", False):
            li = float(getattr(proj, "loop_in_s", 0.0))
            lo = float(getattr(proj, "loop_out_s", 8.0))
            if lo > li + 0.05 and (target_punch < li or target_punch >= lo):
                target_punch = li

        self._capture_gate.clear()

        with self._lock:
            self.punch_in_s = target_punch
            self.recording = True
            self._audio_buffers = {t.id: [] for t in armed_audio}
            self._track_sources = {}
            self._track_meters = {t.id: {"peak_db": -120.0, "rms_db": -120.0} for t in armed_audio}
            self._audio_streams = []
            self._threads = []
            self._radio_tap_listeners = []
            self._video_jobs = []
            self._temp_dir = tempfile.TemporaryDirectory(prefix="vtx_rec_")

        # 1. Open all audio capture streams BEFORE starting timeline playback!
        for trk in armed_audio:
            canon = canonicalize_device_id(getattr(trk, "input_device", ""), kind="audio")
            monitor = bool(getattr(trk, "monitor_input", False))

            if canon == RADIO_TAP_ID and self.radio_engine is not None:
                self._track_sources[trk.id] = "radio_tap"

                def _make_tap(tid: str):
                    def _on_blk(blk: np.ndarray) -> None:
                        self._ingest_audio_chunk(tid, blk, monitor=False)
                    return _on_blk

                cb = _make_tap(trk.id)
                self.radio_engine.add_tap_listener(cb)
                self._radio_tap_listeners.append(cb)
                continue

            want_synthetic = (canon == SYNTHETIC_AUDIO_ID) or (sd is None and not getattr(trk, "input_device", ""))
            dev_idx = None if want_synthetic else self._resolve_device_index(canon)

            if not want_synthetic and dev_idx is not None and sd is not None:
                self._track_sources[trk.id] = "hardware"
                try:
                    def _make_hw_cb(tid: str, mon: bool):
                        def _cb(indata: np.ndarray, frames: int, _t: Any, _st: Any) -> None:
                            self._ingest_audio_chunk(tid, indata, monitor=mon)
                        return _cb

                    dev_info = sd.query_devices(dev_idx)
                    ch = min(2, max(1, int(dev_info.get("max_input_channels", 1))))
                    stream = sd.InputStream(
                        device=dev_idx,
                        samplerate=self.sr,
                        channels=ch,
                        dtype="float32",
                        blocksize=self.blocksize,
                        callback=_make_hw_cb(trk.id, monitor),
                    )
                    stream.start()
                    self._audio_streams.append(stream)
                    continue
                except Exception:
                    # Hardware device failed to open -> do NOT silently fabricate a fake 440 Hz sine wave!
                    continue

            if not want_synthetic and canon != SYNTHETIC_AUDIO_ID:
                # Explicit hardware device ID could not be resolved -> keep as hardware (no fake 440 Hz)
                self._track_sources[trk.id] = "hardware"
                continue

            # Deterministic Synthetic Test Tone (440 Hz + Pulse) capture thread
            self._track_sources[trk.id] = "synthetic"

            def _synth_loop(tid: str, mon: bool) -> None:
                sample_pos = 0
                interval = self.blocksize / float(self.sr)
                # Wait until capture gate releases so sample 0 aligns with mixer.play()
                while not self._capture_gate.is_set():
                    if self._stop_event.wait(0.002):
                        return
                next_t = time.monotonic()
                while not self._stop_event.is_set():
                    blk = _generate_synthetic_tone_block(sample_pos, self.blocksize, self.sr)
                    sample_pos += self.blocksize
                    self._ingest_audio_chunk(tid, blk, monitor=mon)
                    next_t += interval
                    wait_s = next_t - time.monotonic()
                    if wait_s > 0.0:
                        self._stop_event.wait(min(wait_s, 0.05))
                    else:
                        next_t = time.monotonic()

            th = threading.Thread(
                target=_synth_loop,
                args=(trk.id, monitor),
                name=f"vtx-rec-synth-{trk.id}",
                daemon=True,
            )
            th.start()
            self._threads.append(th)

        # 2. Open all video capture streams BEFORE starting timeline playback!
        for vtrk in armed_video:
            vdev = canonicalize_device_id(getattr(vtrk, "input_device", ""), kind="video")
            out_mp4 = Path(self._temp_dir.name) / f"rec_{vtrk.id}.mp4"
            job: dict[str, Any] = {
                "track": vtrk,
                "out_path": out_mp4,
                "proc": None,
                "virtual": True,
            }
            if vdev.startswith("dshow:") and find_ffmpeg is not None:
                cam_name = vdev.split(":", 1)[1].strip()
                try:
                    ffmpeg = find_ffmpeg()
                    proc = subprocess.Popen(
                        [
                            ffmpeg,
                            "-y",
                            "-v",
                            "error",
                            "-f",
                            "dshow",
                            "-i",
                            f"video={cam_name}",
                            "-c:v",
                            "libx264",
                            "-pix_fmt",
                            "yuv420p",
                            "-preset",
                            "ultrafast",
                            "-movflags",
                            "+faststart",
                            str(out_mp4),
                        ],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        creationflags=subprocess_creation_flags(),
                    )
                    job["proc"] = proc
                    job["virtual"] = False
                except Exception:
                    job["proc"] = None
                    job["virtual"] = True
            self._video_jobs.append(job)

        # 3. Start synchronized timeline playback AFTER streams are open, then snap punch_in_s to exact playhead!
        if play_timeline and self.mixer is not None:
            self.mixer.play(from_s=target_punch)
            with self._lock:
                self.punch_in_s = float(getattr(self.mixer, "playhead_s", target_punch))

        with self._lock:
            self._start_monotonic = time.monotonic()
        self._capture_gate.set()

        return {
            "recording": True,
            "counting_in": False,
            "punch_in_s": float(self.punch_in_s),
            "armed_audio_ids": [t.id for t in armed_audio],
            "armed_video_ids": [t.id for t in armed_video],
        }

    def start_recording(
        self,
        punch_in_s: float | None = None,
        count_in_beats: int = 0,
        play_timeline: bool = True,
        on_count_in_beat: Callable[[int, int], None] | None = None,
        on_started: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Start simultaneous recording on all armed audio & video tracks.

        When `count_in_beats > 0`, runs count-in on a background daemon thread so the
        calling GUI thread NEVER blocks, and can be cancelled instantly via `stop_recording()` / `abort_recording()`.
        """
        if self.recording:
            return {"recording": True, "counting_in": False, "punch_in_s": self.punch_in_s}
        if self.counting_in:
            return {"recording": False, "counting_in": True, "punch_in_s": self.punch_in_s}

        proj = getattr(self.store, "project", None) if self.store is not None else None
        if proj is None:
            raise RuntimeError("No active project to record into.")

        armed_audio = [t for t in proj.tracks if t.kind == "audio" and t.record_armed]
        armed_video = [t for t in proj.tracks if t.kind == "video" and t.record_armed]
        if not armed_audio and not armed_video:
            first_audio = next((t for t in proj.tracks if t.kind == "audio"), None)
            if first_audio is not None:
                armed_audio = [first_audio]
            else:
                raise RuntimeError("Arm at least one Audio or Video track before recording.")

        self._stop_event.clear()

        if int(count_in_beats) > 0:
            bpm = float(getattr(proj, "bpm", 120.0))
            with self._lock:
                self.counting_in = True

            def _bg_count_in() -> None:
                completed = self._run_count_in(int(count_in_beats), bpm, on_count_in_beat=on_count_in_beat)
                with self._lock:
                    self.counting_in = False
                if not completed or self._stop_event.is_set():
                    return
                info = self._begin_capture_now(proj, armed_audio, armed_video, punch_in_s, play_timeline)
                if on_started is not None:
                    try:
                        on_started(info)
                    except Exception:
                        pass

            th = threading.Thread(target=_bg_count_in, name="vtx-rec-countin", daemon=True)
            self._count_in_thread = th
            th.start()
            return {
                "recording": False,
                "counting_in": True,
                "count_in_beats": int(count_in_beats),
                "armed_audio_ids": [t.id for t in armed_audio],
                "armed_video_ids": [t.id for t in armed_video],
            }

        info = self._begin_capture_now(proj, armed_audio, armed_video, punch_in_s, play_timeline)
        if on_started is not None:
            try:
                on_started(info)
            except Exception:
                pass
        return info

    def abort_recording(self) -> None:
        """Stop recording or cancel count-in immediately without committing partial takes (used by Panic)."""
        with self._lock:
            was_active = self.recording or self.counting_in
            self.counting_in = False
            self._stop_event.set()
            self._capture_gate.clear()
        ct = self._count_in_thread
        if ct is not None and ct.is_alive() and ct is not threading.current_thread():
            ct.join(timeout=0.5)
        self._count_in_thread = None
        if not was_active:
            return
        self._stop_capture_hardware()
        with self._lock:
            self._audio_buffers.clear()
            self._track_sources.clear()
            self._video_jobs.clear()
            if self._temp_dir is not None:
                try:
                    self._temp_dir.cleanup()
                except Exception:
                    pass
                self._temp_dir = None

    def _stop_capture_hardware(self) -> float:
        with self._lock:
            elapsed_s = max(0.05, time.monotonic() - self._start_monotonic) if self.recording else 0.0
            self.recording = False
            self.counting_in = False
            self._stop_event.set()
            self._capture_gate.clear()
            streams = list(self._audio_streams)
            self._audio_streams.clear()
            threads = list(self._threads)
            self._threads.clear()
            taps = list(self._radio_tap_listeners)
            self._radio_tap_listeners.clear()

        for cb in taps:
            if self.radio_engine is not None and hasattr(self.radio_engine, "remove_tap_listener"):
                try:
                    self.radio_engine.remove_tap_listener(cb)
                except Exception:
                    pass

        for st in streams:
            try:
                st.stop()
                st.close()
            except Exception:
                pass

        for th in threads:
            if th.is_alive() and th is not threading.current_thread():
                th.join(timeout=1.0)

        for job in self._video_jobs:
            proc = job.get("proc")
            if proc is not None and proc.poll() is None:
                try:
                    if proc.stdin:
                        proc.stdin.write(b"q\n")
                        proc.stdin.flush()
                    proc.wait(timeout=3.0)
                except Exception:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass

        if self.mixer is not None and getattr(self.mixer, "playing", False):
            self.mixer.pause()
        return elapsed_s

    def stop_recording(self) -> list[dict[str, Any]]:
        """Stop recording (or cancel count-in), vault takes into MediaVault, and place Clips at `punch_in_s`."""
        if self.counting_in and not self.recording:
            self.abort_recording()
            return []
        if not self.recording:
            return []

        elapsed_s = self._stop_capture_hardware()
        proj = getattr(self.store, "project", None) if self.store is not None else None
        results: list[dict[str, Any]] = []
        punch = float(self.punch_in_s)
        stamp = time.strftime("%H%M%S")

        try:
            with self._lock:
                audio_map = dict(self._audio_buffers)
                source_map = dict(self._track_sources)
                self._audio_buffers.clear()
                self._track_sources.clear()
                video_jobs = list(self._video_jobs)
                self._video_jobs.clear()

            # 1. Commit recorded audio tracks
            for tid, chunks in audio_map.items():
                src_kind = source_map.get(tid, "synthetic")
                if not chunks:
                    if src_kind == "synthetic":
                        n_min = max(self.blocksize, int(round(max(0.2, elapsed_s) * self.sr)))
                        pcm = _generate_synthetic_tone_block(0, n_min, self.sr)
                    elif src_kind == "radio_tap":
                        # Radio paused -> record silence cleanly (never fabricate a 440 Hz tone!)
                        n_min = max(self.blocksize, int(round(max(0.1, elapsed_s) * self.sr)))
                        pcm = np.zeros((n_min, 2), dtype=np.float32)
                    else:
                        # Real hardware mic delivered zero chunks -> NEVER fabricate a fake 440 Hz sine wave!
                        continue
                else:
                    pcm = np.vstack(chunks).astype(np.float32)

                dur_s = pcm.shape[0] / float(self.sr)
                trk = self.store.get_track(tid) if hasattr(self.store, "get_track") else None
                tname = getattr(trk, "name", tid) if trk is not None else tid
                take_name = f"Rec {tname} {stamp}"

                asset = self.store.import_audio_array(
                    pcm,
                    sr=self.sr,
                    name=take_name,
                    source="recording",
                    tags=["recording", tname],
                )
                clip = self.store.add_clip(
                    track_id=tid,
                    asset_id=asset.id,
                    start_s=punch,
                    duration_s=dur_s,
                    name=take_name,
                    kind="audio",
                )
                results.append({"track_id": tid, "asset": asset, "clip": clip, "duration_s": dur_s})

            # 2. Commit recorded video tracks
            for job in video_jobs:
                vtrk = job["track"]
                out_mp4: Path = job["out_path"]
                if job.get("virtual", True) or not out_mp4.is_file() or out_mp4.stat().st_size == 0:
                    w = int(getattr(proj, "width", 640) if proj is not None else 640)
                    h = int(getattr(proj, "height", 360) if proj is not None else 360)
                    fps = float(getattr(proj, "fps", 30.0) if proj is not None else 30.0)
                    scale = min(1.0, 640.0 / max(1, w))
                    gen_w = max(160, (int(round(w * scale)) // 2) * 2)
                    gen_h = max(90, (int(round(h * scale)) // 2) * 2)
                    _generate_smpte_video_mp4(out_mp4, duration_s=max(0.5, elapsed_s), width=gen_w, height=gen_h, fps=fps)

                take_name = f"Rec {vtrk.name} {stamp}"
                asset = self.store.import_media_file(
                    out_mp4,
                    source="recording",
                    tags=["recording", "video", vtrk.name],
                    display_name=take_name,
                )
                dur_s = float(getattr(asset, "duration", 0.0)) or max(0.5, elapsed_s)
                clip = self.store.add_clip(
                    track_id=vtrk.id,
                    asset_id=asset.id,
                    start_s=punch,
                    duration_s=dur_s,
                    name=take_name,
                    kind="video",
                )
                results.append({"track_id": vtrk.id, "asset": asset, "clip": clip, "duration_s": dur_s})
        finally:
            if self._temp_dir is not None:
                try:
                    self._temp_dir.cleanup()
                except Exception:
                    pass
                self._temp_dir = None

        return results

    def stop_recording_async(
        self,
        on_finished: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> threading.Thread:
        """Finalize recording and vault commits on a background thread so GUI never blocks."""
        def _run() -> None:
            res = self.stop_recording()
            if on_finished is not None:
                try:
                    on_finished(res)
                except Exception:
                    pass

        th = threading.Thread(target=_run, name="vtx-rec-stop", daemon=True)
        th.start()
        return th

    def get_live_monitor(self) -> dict[str, Any]:
        """Thread-safe snapshot of live input peak/RMS meters, count-in status, and YIN pitch monitor."""
        with self._lock:
            elapsed = (time.monotonic() - self._start_monotonic) if self.recording else 0.0
            return {
                "recording": bool(self.recording),
                "counting_in": bool(self.counting_in),
                "elapsed_s": float(elapsed),
                "punch_in_s": float(self.punch_in_s),
                "peak_db": float(self._monitor_peak_db),
                "rms_db": float(self._monitor_rms_db),
                "pitch": dict(self._live_pitch),
                "tracks": {tid: dict(m) for tid, m in self._track_meters.items()},
            }
