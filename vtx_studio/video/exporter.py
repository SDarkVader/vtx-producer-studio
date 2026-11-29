"""Unified offline Video + Master Audio + Stems + Loop + Project/Cue/Pitch/Descript exporter.

Pipes pure CPU composited RGB24 frames alongside the offline-rendered 48 kHz Unified Master
Audio WAV into FFmpeg 9.1 (ZERO WebGL/OpenGL), with 100% live-vs-export parity for
Audio-Reactive HUD (`master` & isolated `radio`), BroadcastMeter FFT analysis, processed
clip pitch reporting, and Target LUFS loudness matching.
"""

from __future__ import annotations

import csv
import inspect
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import wave
from pathlib import Path
from typing import Any, Callable

import numpy as np

from vtx_studio.video.compositor import VideoCompositor
from vtx_studio.video.decoder import find_ffmpeg_executable

_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
DEFAULT_SR = 48000


class ExportCancelledError(RuntimeError):
    """Raised when an export operation is cancelled via cancel_event."""


def _get(obj: Any, attr: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(attr, default)
    return getattr(obj, attr, default)


def _format_timecode(seconds: float) -> str:
    ms = max(0, int(round(max(0.0, float(seconds)) * 1000.0)))
    hrs = ms // 3_600_000
    mins = (ms // 60_000) % 60
    secs = (ms // 1000) % 60
    rem = ms % 1000
    return f"{hrs:02d}:{mins:02d}:{secs:02d}.{rem:03d}"


def _safe_csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value) if math.isfinite(float(value)) else ""
    text = str(value)
    stripped = text.lstrip(" \ufeff")
    if stripped and stripped[0] in ("=", "+", "-", "@"):
        text = "'" + text
    elif text and text[0] in ("\t", "\r", "\n"):
        text = "'" + text
    return text


def _ensure_stereo(arr: np.ndarray) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float32)
    if a.ndim == 0:
        return np.zeros((0, 2), dtype=np.float32)
    if a.ndim == 1:
        return np.column_stack((a, a)).astype(np.float32, copy=False)
    if a.shape[1] == 1:
        return np.repeat(a, 2, axis=1).astype(np.float32, copy=False)
    if a.shape[1] > 2:
        return np.ascontiguousarray(a[:, :2], dtype=np.float32)
    return np.ascontiguousarray(a, dtype=np.float32)


def _encode_wav_fallback(stereo_f32: np.ndarray, sr: int = DEFAULT_SR, bit_depth: int = 24) -> bytes:
    """Use vtx_studio.audio.dsp.encode_wav_bytes when available, with stdlib fallback."""
    try:
        from vtx_studio.audio.dsp import encode_wav_bytes  # type: ignore

        return encode_wav_bytes(stereo_f32, sr=sr, bit_depth=bit_depth)
    except Exception:
        pass

    arr = _ensure_stereo(stereo_f32)
    clipped = np.clip(arr, -1.0, 1.0)
    pcm16 = np.round(clipped * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(int(sr))
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def _project_duration_s(project: Any, min_duration_s: float = 1.0) -> float:
    max_end = 0.0
    for clip in _get(project, "clips", []) or []:
        if bool(_get(clip, "muted", False)):
            continue
        end = float(_get(clip, "start_s", 0.0) or 0.0) + float(_get(clip, "duration_s", 0.0) or 0.0)
        if end > max_end:
            max_end = end
    for title in _get(project, "titles", []) or []:
        if not bool(_get(title, "enabled", True)):
            continue
        end = float(_get(title, "start_s", 0.0) or 0.0) + float(_get(title, "duration_s", 0.0) or 0.0)
        if end > max_end:
            max_end = end
    if max_end <= 0.0:
        loop_out = float(_get(project, "loop_out_s", 0.0) or 0.0)
        if loop_out > 0.0:
            max_end = loop_out
    return max(min_duration_s, max_end)


def _resample_linear(pcm: np.ndarray, out_len: int) -> np.ndarray:
    """Fast linear resampling of (N, 2) float32 PCM to exact `out_len` samples."""
    n = pcm.shape[0]
    m = max(1, int(out_len))
    if n == 0 or m == n:
        return pcm.copy()
    idx = np.linspace(0.0, float(n - 1), m, dtype=np.float64)
    i0 = np.floor(idx).astype(np.int64)
    i1 = np.minimum(i0 + 1, n - 1)
    frac = (idx - i0).astype(np.float32)[:, None]
    return (pcm[i0] * (1.0 - frac) + pcm[i1] * frac).astype(np.float32)


def _ola_time_stretch(pcm: np.ndarray, target_len: int, win_size: int = 2048) -> np.ndarray:
    """Overlap-add time stretch fallback to preserve duration after pitch resampling."""
    n = pcm.shape[0]
    out_n = max(1, int(target_len))
    if n == 0 or abs(out_n - n) <= 2:
        return _resample_linear(pcm, out_n)
    w_len = min(win_size, max(64, n // 2))
    hop_out = max(16, w_len // 4)
    hop_in = hop_out * (n / float(out_n))
    win = np.hanning(w_len).astype(np.float32)[:, None]

    out = np.zeros((out_n + w_len, 2), dtype=np.float32)
    norm = np.zeros((out_n + w_len, 1), dtype=np.float32)

    in_pos = 0.0
    out_pos = 0
    while out_pos < out_n:
        i0 = int(round(in_pos))
        if i0 >= n:
            break
        i1 = min(n, i0 + w_len)
        seg = pcm[i0:i1]
        seg_n = seg.shape[0]
        if seg_n < w_len:
            pad = np.zeros((w_len, 2), dtype=np.float32)
            pad[:seg_n] = seg
            seg = pad
        out[out_pos : out_pos + w_len] += seg * win
        norm[out_pos : out_pos + w_len] += win * win
        in_pos += hop_in
        out_pos += hop_out

    result = out[:out_n] / np.maximum(norm[:out_n], np.float32(1e-6))
    return result.astype(np.float32)


def _apply_lufs_match_fallback(stereo_f32: np.ndarray, sr: int, target_lufs: float, ceil_db: float = -1.0) -> np.ndarray:
    """Apply ITU-R BS.1770 integrated LUFS makeup trim + ceiling clamp if engine lacked native support."""
    arr = _ensure_stereo(stereo_f32)
    if arr.shape[0] == 0:
        return arr
    try:
        from vtx_studio.audio.metering import BroadcastMeter  # type: ignore

        meter = BroadcastMeter(sr=sr)
        blk = 4096
        for pos in range(0, arr.shape[0], blk):
            meter.process(arr[pos : pos + blk])
        measured = float(meter.lufs_i)
        if measured <= -70.0:
            measured = float(meter.lufs_m)
        if measured <= -70.0:
            return arr
        delta_db = max(-24.0, min(24.0, float(target_lufs) - measured))
        gain = np.float32(10.0 ** (delta_db / 20.0))
        ceil_lin = np.float32(10.0 ** (min(0.0, float(ceil_db)) / 20.0))
        out = arr * gain
        np.clip(out, -ceil_lin, ceil_lin, out=out)
        return out
    except Exception:
        return arr


def compute_reactive_snapshots_from_audio(
    stereo_f32: np.ndarray,
    sr: int,
    fps: float,
    total_frames: int,
    fft_size: int = 4096,
    cancel_event: threading.Event | None = None,
) -> list[dict[str, Any]]:
    """Compute frame-accurate audio-reactive FFT/RMS snapshots per video frame.

    Uses `BroadcastMeter.analyze_frame_snapshot()` (4096-pt Hanning, -90 dB floor,
    identical log-band mapping) for 100% live-vs-export parity.
    """
    arr = _ensure_stereo(stereo_f32)
    n_frames = max(1, int(total_frames))
    sr_i = max(8000, int(sr))
    fps_f = max(1.0, float(fps))
    n_fft = max(512, int(fft_size))

    analyze_fn = None
    try:
        from vtx_studio.audio.metering import BroadcastMeter  # type: ignore

        if callable(getattr(BroadcastMeter, "analyze_frame_snapshot", None)):
            analyze_fn = BroadcastMeter.analyze_frame_snapshot
    except Exception:
        analyze_fn = None

    snapshots: list[dict[str, Any]] = []

    if analyze_fn is not None:
        for fi in range(n_frames):
            if cancel_event is not None and cancel_event.is_set():
                raise ExportCancelledError("Export cancelled during audio analysis.")
            center = int(round((fi / fps_f) * sr_i))
            snap = analyze_fn(arr, center, sr=sr_i, fft_size=n_fft)
            snapshots.append(snap)
        return snapshots

    # Exact BroadcastMeter.analyze_frame_snapshot fallback if metering module unavailable
    n_samples = arr.shape[0]
    win = np.hanning(n_fft).astype(np.float32)
    win_scale = max(1.0, float(np.sum(win) * 0.5))
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr_i)
    max_bin = len(freqs) - 1

    def _edges(n_bands: int) -> list[tuple[int, int]]:
        hz = np.geomspace(20.0, min(20000.0, sr_i * 0.49), n_bands + 1)
        out: list[tuple[int, int]] = []
        for i in range(n_bands):
            lo = int(np.searchsorted(freqs, hz[i], side="left"))
            hi = int(np.searchsorted(freqs, hz[i + 1], side="right"))
            lo = max(1, min(max_bin, lo))
            hi = max(lo + 1, min(max_bin + 1, hi))
            out.append((lo, hi))
        return out

    edges_32 = _edges(32)
    edges_14 = _edges(14)
    half = n_fft // 2

    for fi in range(n_frames):
        if cancel_event is not None and cancel_event.is_set():
            raise ExportCancelledError("Export cancelled during audio analysis.")
        center = int(round((fi / fps_f) * sr_i))
        start = center - half
        end = start + n_fft
        seg = np.zeros((n_fft, 2), dtype=np.float32)
        src_lo = max(0, start)
        src_hi = min(n_samples, end)
        if src_hi > src_lo:
            dst_lo = src_lo - start
            seg[dst_lo : dst_lo + (src_hi - src_lo)] = arr[src_lo:src_hi, :2]

        mono = 0.5 * (seg[:, 0] + seg[:, 1])
        mag = np.abs(np.fft.rfft(mono * win)) / win_scale
        norm = np.clip((20.0 * np.log10(np.maximum(mag, 1e-6)) + 90.0) / 90.0, 0.0, 1.0)

        b32 = [float(np.max(norm[lo:hi])) for lo, hi in edges_32]
        b14 = [float(np.max(norm[lo:hi])) for lo, hi in edges_14]
        rms = float(np.sqrt(np.mean(seg * seg)))
        peak = float(np.max(np.abs(seg)))

        snapshots.append(
            {
                "rms": rms,
                "peak": peak,
                "bass": float(np.mean(b32[:7])),
                "mid": float(np.mean(b32[7:21])),
                "treble": float(np.mean(b32[21:])),
                "bands_14": b14,
                "bands_32": b32,
            }
        )

    return snapshots


class UnifiedExporter:
    """Offline Video + Unified Audio + Stems + Loop + Project/Cue/Pitch/Descript exporter."""

    def __init__(
        self,
        compositor: VideoCompositor | None = None,
        audio_engine: Any = None,
        ffmpeg_path: str | None = None,
    ) -> None:
        self.compositor = compositor or VideoCompositor()
        self.audio_engine = audio_engine
        self.ffmpeg_exe = ffmpeg_path or find_ffmpeg_executable()

    def _report(self, cb: Callable[[float], None] | None, progress: float) -> None:
        if cb is not None:
            try:
                cb(max(0.0, min(1.0, float(progress))))
            except Exception:
                pass

    def _render_master_audio(
        self,
        project: Any,
        vault: Any,
        duration_s: float,
        include_radio: bool = True,
        progress_cb: Callable[[float], None] | None = None,
        normalize_to_target_lufs: bool | None = None,
    ) -> tuple[np.ndarray, int]:
        sr = int(getattr(self.audio_engine, "sr", DEFAULT_SR) or DEFAULT_SR)
        master_st = _get(project, "master", None)
        loudness_match = (
            bool(normalize_to_target_lufs)
            if normalize_to_target_lufs is not None
            else bool(_get(master_st, "loudness_match", False))
        )
        target_lufs = _get(master_st, "target_lufs", None)
        ceil_db = float(_get(master_st, "limiter_ceil_db", -1.0) or -1.0)

        render_fn = getattr(self.audio_engine, "render_offline", None) if self.audio_engine is not None else None
        if callable(render_fn):
            kwargs: dict[str, Any] = {
                "duration_s": duration_s,
                "include_radio": include_radio,
                "progress_cb": progress_cb,
            }
            engine_handles_lufs = False
            try:
                sig = inspect.signature(render_fn)
                params = sig.parameters
                if "normalize_to_target_lufs" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                ):
                    kwargs["normalize_to_target_lufs"] = loudness_match
                    engine_handles_lufs = True
            except (TypeError, ValueError):
                pass

            audio = render_fn(project, vault, **kwargs)
            arr = _ensure_stereo(audio)
            if loudness_match and (not engine_handles_lufs) and target_lufs is not None:
                arr = _apply_lufs_match_fallback(arr, sr=sr, target_lufs=float(target_lufs), ceil_db=ceil_db)
            return arr, sr

        n_samples = max(1, int(round(duration_s * sr)))
        return np.zeros((n_samples, 2), dtype=np.float32), sr

    def _render_radio_audio(
        self,
        project: Any,
        vault: Any,
        duration_s: float,
        sr: int,
    ) -> np.ndarray | None:
        """Render isolated Radio audio for `audio_reactive.source == 'radio'` HUD parity.

        Returns `(N, 2)` float32 array when radio offline rendering is available, or `None`
        to allow graceful fallback to master audio.
        """
        if self.audio_engine is None:
            return None

        render_radio = getattr(self.audio_engine, "render_radio_offline", None)
        if callable(render_radio):
            try:
                arr = render_radio(project, vault, duration_s=duration_s)
                if arr is not None:
                    return _ensure_stereo(arr)
            except TypeError:
                try:
                    arr = render_radio(project, vault, duration_s)
                    if arr is not None:
                        return _ensure_stereo(arr)
                except Exception:
                    pass
            except Exception:
                pass

        # Secondary fallback: query attached _radio_engine directly if present
        radio_eng = getattr(self.audio_engine, "_radio_engine", None)
        render_track = getattr(radio_eng, "render_offline_track", None) if radio_eng is not None else None
        if callable(render_track):
            try:
                radio_state = _get(project, "radio", None)
                playlist = _get(radio_state, "playlist_asset_ids", None) or []
                n_samples = max(1, int(round(duration_s * sr)))
                if not playlist:
                    return np.zeros((n_samples, 2), dtype=np.float32)
                apply_rack = not bool(_get(radio_state, "rack_bypass", False))
                pcm = render_track(apply_rack=apply_rack, max_duration_s=duration_s)
                arr = _ensure_stereo(pcm)
                if arr.shape[0] < n_samples:
                    padded = np.zeros((n_samples, 2), dtype=np.float32)
                    padded[: arr.shape[0]] = arr
                    arr = padded
                elif arr.shape[0] > n_samples:
                    arr = arr[:n_samples]
                return arr
            except Exception:
                pass

        return None

    def export_video(
        self,
        project: Any,
        vault: Any,
        out_path: str | Path,
        format: str = "mp4",
        width: int | None = None,
        height: int | None = None,
        fps: float | None = None,
        crf: int = 18,
        progress_cb: Callable[[float], None] | None = None,
        cancel_event: threading.Event | None = None,
        normalize_to_target_lufs: bool | None = None,
    ) -> Path:
        """Render complete composited video + Unified Master Audio to MP4 or WebM via FFmpeg 9.1."""
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)

        fmt = str(format or "mp4").strip().lower().lstrip(".")
        if fmt == "auto":
            fmt = "webm" if dest.suffix.lower() == ".webm" else "mp4"
        if fmt not in ("mp4", "webm"):
            fmt = "mp4"

        w = max(32, (int(width or _get(project, "width", 1280) or 1280) // 2) * 2)
        h = max(32, (int(height or _get(project, "height", 720) or 720) // 2) * 2)
        fps_f = max(1.0, min(120.0, float(fps or _get(project, "fps", 30.0) or 30.0)))
        crf_i = max(0, min(51, int(crf)))
        duration_s = _project_duration_s(project)
        total_frames = max(1, int(round(duration_s * fps_f)))

        if cancel_event is not None and cancel_event.is_set():
            raise ExportCancelledError("Export cancelled before start.")

        self._report(progress_cb, 0.01)

        # 1. Offline-render complete Unified Master Audio (honoring target_lufs / loudness_match)
        def _audio_prog(p: float) -> None:
            self._report(progress_cb, 0.01 + max(0.0, min(1.0, p)) * 0.19)

        master_audio, sr = self._render_master_audio(
            project,
            vault,
            duration_s=duration_s,
            include_radio=True,
            progress_cb=_audio_prog,
            normalize_to_target_lufs=normalize_to_target_lufs,
        )
        if cancel_event is not None and cancel_event.is_set():
            raise ExportCancelledError("Export cancelled after audio render.")

        self._report(progress_cb, 0.20)

        # 2. Compute frame-accurate audio-reactive snapshots (honoring source == "radio" vs "master")
        reactive_cfg = _get(project, "audio_reactive", None)
        snapshots: list[dict[str, Any]] | None = None
        if reactive_cfg is not None and bool(_get(reactive_cfg, "enabled", False)):
            reactive_source = str(_get(reactive_cfg, "source", "master") or "master").strip().lower()
            analysis_audio = master_audio
            if reactive_source == "radio":
                radio_audio = self._render_radio_audio(project, vault, duration_s=duration_s, sr=sr)
                if radio_audio is not None:
                    analysis_audio = radio_audio
            snapshots = compute_reactive_snapshots_from_audio(
                analysis_audio,
                sr=sr,
                fps=fps_f,
                total_frames=total_frames,
                fft_size=4096,
                cancel_event=cancel_event,
            )
        self._report(progress_cb, 0.25)

        # 3. Write temporary 48 kHz WAV and pipe RGB24 frames into FFmpeg 9.1
        tmp_wav_fd, tmp_wav_name = tempfile.mkstemp(prefix="vtx_master_", suffix=".wav")
        os.close(tmp_wav_fd)
        tmp_wav = Path(tmp_wav_name)
        proc: subprocess.Popen[bytes] | None = None
        try:
            wav_bytes = _encode_wav_fallback(master_audio, sr=sr, bit_depth=24)
            tmp_wav.write_bytes(wav_bytes)

            cmd = [
                self.ffmpeg_exe,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-s",
                f"{w}x{h}",
                "-r",
                f"{fps_f:.6f}",
                "-i",
                "pipe:0",
                "-i",
                str(tmp_wav),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
            ]
            if fmt == "webm":
                cmd.extend(
                    [
                        "-c:v",
                        "libvpx",
                        "-crf",
                        str(crf_i),
                        "-b:v",
                        "2500k",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "libopus",
                        "-b:a",
                        "160k",
                        "-shortest",
                        str(dest),
                    ]
                )
            else:
                cmd.extend(
                    [
                        "-c:v",
                        "libx264",
                        "-preset",
                        "medium",
                        "-crf",
                        str(crf_i),
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "192k",
                        "-movflags",
                        "+faststart",
                        "-shortest",
                        str(dest),
                    ]
                )

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=_SUBPROCESS_FLAGS,
            )
            assert proc.stdin is not None

            for fi in range(total_frames):
                if cancel_event is not None and cancel_event.is_set():
                    raise ExportCancelledError("Video export cancelled by user.")

                t_s = fi / fps_f
                snap = snapshots[fi] if snapshots is not None else None
                frame = self.compositor.render_frame(
                    project,
                    vault,
                    time_s=t_s,
                    out_w=w,
                    out_h=h,
                    reactive_snapshot=snap,
                    selected_clip_id=None,
                    preview_scale=1.0,
                )
                if frame.shape != (h, w, 3):
                    frame = np.resize(frame, (h, w, 3)).astype(np.uint8)
                try:
                    proc.stdin.write(frame.tobytes())
                except BrokenPipeError as exc:
                    stderr_text = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                    raise RuntimeError(f"FFmpeg pipe closed early: {stderr_text}") from exc

                self._report(progress_cb, 0.25 + ((fi + 1) / total_frames) * 0.72)

            proc.stdin.close()
            stderr_bytes = proc.stderr.read() if proc.stderr else b""
            proc.wait()
            if proc.returncode != 0:
                err_msg = stderr_bytes.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"FFmpeg export failed (exit {proc.returncode}): {err_msg}")
            if not dest.is_file() or dest.stat().st_size == 0:
                raise RuntimeError("FFmpeg finished without writing a valid output video.")

            self._report(progress_cb, 1.0)
            return dest

        except ExportCancelledError:
            if proc is not None and proc.poll() is None:
                try:
                    if proc.stdin:
                        proc.stdin.close()
                except Exception:
                    pass
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    proc.kill()
            try:
                if dest.is_file():
                    dest.unlink()
            except Exception:
                pass
            raise
        finally:
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                if tmp_wav.is_file():
                    tmp_wav.unlink()
            except Exception:
                pass

    def export_master_wav(
        self,
        project: Any,
        vault: Any,
        out_path: str | Path,
        bit_depth: int = 24,
        progress_cb: Callable[[float], None] | None = None,
        normalize_to_target_lufs: bool | None = None,
    ) -> Path:
        """Offline-render the complete Unified Master Audio bus to a WAV file."""
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        duration_s = _project_duration_s(project)
        self._report(progress_cb, 0.05)

        def _prog(p: float) -> None:
            self._report(progress_cb, 0.05 + max(0.0, min(1.0, p)) * 0.85)

        audio, sr = self._render_master_audio(
            project,
            vault,
            duration_s=duration_s,
            include_radio=True,
            progress_cb=_prog,
            normalize_to_target_lufs=normalize_to_target_lufs,
        )
        wav_bytes = _encode_wav_fallback(audio, sr=sr, bit_depth=int(bit_depth))
        dest.write_bytes(wav_bytes)
        self._report(progress_cb, 1.0)
        return dest

    def export_stems_zip(
        self,
        project: Any,
        vault: Any,
        out_path: str | Path,
        bit_depth: int = 24,
        progress_cb: Callable[[float], None] | None = None,
    ) -> Path:
        """Export per-track stems + master WAV packed in a ZIP archive."""
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        self._report(progress_cb, 0.10)

        if self.audio_engine is not None and callable(getattr(self.audio_engine, "render_stems_zip", None)):
            zip_bytes = self.audio_engine.render_stems_zip(project, vault, bit_depth=int(bit_depth))
        else:
            import zipfile

            audio, sr = self._render_master_audio(project, vault, duration_s=_project_duration_s(project))
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("master.wav", _encode_wav_fallback(audio, sr=sr, bit_depth=int(bit_depth)))
            zip_bytes = buf.getvalue()

        dest.write_bytes(zip_bytes)
        self._report(progress_cb, 1.0)
        return dest

    def export_seamless_loop(
        self,
        project: Any,
        vault: Any,
        out_path: str | Path,
        bit_depth: int = 24,
    ) -> Path:
        """Export a tail-folded seamless audio loop WAV for the project's loop region."""
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        loop_in = float(_get(project, "loop_in_s", 0.0) or 0.0)
        loop_out = float(_get(project, "loop_out_s", 0.0) or 0.0)
        if loop_out <= loop_in + 0.05:
            loop_in = 0.0
            loop_out = _project_duration_s(project)

        if self.audio_engine is not None and callable(getattr(self.audio_engine, "render_seamless_loop_wav", None)):
            wav_bytes = self.audio_engine.render_seamless_loop_wav(
                project, vault, loop_in, loop_out, bit_depth=int(bit_depth)
            )
        else:
            audio, sr = self._render_master_audio(project, vault, duration_s=max(0.25, loop_out - loop_in))
            wav_bytes = _encode_wav_fallback(audio, sr=sr, bit_depth=int(bit_depth))

        dest.write_bytes(wav_bytes)
        return dest

    def export_project_json(self, project: Any, out_path: str | Path) -> Path:
        """Export full ProjectState as formatted VTX Studio JSON."""
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        proj_dict = project.to_dict() if callable(getattr(project, "to_dict", None)) else dict(project)
        payload = {
            "format": "vtx-studio",
            "version": 2,
            "project": proj_dict,
        }
        dest.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return dest

    def export_cue_sheet_csv(self, project: Any, out_path: str | Path, vault: Any = None) -> Path:
        """Export UTF-8 BOM RFC-4180 cue sheet CSV covering markers and timeline clips."""
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)

        tracks_by_id = {str(_get(t, "id", "")): t for t in (_get(project, "tracks", []) or [])}

        def _asset_name(asset_id: str) -> str:
            if not asset_id or vault is None:
                return asset_id
            asset = vault.get(asset_id) if isinstance(vault, dict) else (
                vault.get_asset(asset_id) if callable(getattr(vault, "get_asset", None)) else None
            )
            return str(_get(asset, "name", "") or asset_id)

        entries: list[tuple[float, list[Any]]] = []

        for marker in _get(project, "cue_markers", []) or []:
            t_s = float(_get(marker, "time_s", _get(marker, "time", 0.0)) or 0.0)
            label = str(_get(marker, "label", _get(marker, "name", "Cue")) or "Cue")
            notes = str(_get(marker, "notes", _get(marker, "note", "")) or "")
            entries.append(
                (
                    t_s,
                    [
                        "Cue",
                        _format_timecode(t_s),
                        "",
                        round(t_s, 3),
                        "",
                        "",
                        "",
                        label,
                        "",
                        "",
                        "",
                        "",
                        "",
                        "",
                        "",
                        notes,
                    ],
                )
            )

        for clip in _get(project, "clips", []) or []:
            start_s = float(_get(clip, "start_s", 0.0) or 0.0)
            dur_s = float(_get(clip, "duration_s", 0.0) or 0.0)
            end_s = start_s + dur_s
            offset_s = float(_get(clip, "offset_s", 0.0) or 0.0)
            src_out = offset_s + dur_s * max(0.05, float(_get(clip, "speed", 1.0) or 1.0))
            tr = tracks_by_id.get(str(_get(clip, "track_id", "")))
            tr_name = str(_get(tr, "name", "") or "")
            asset_id = str(_get(clip, "asset_id", "") or "")
            grade = _get(clip, "grade", None)
            look = str(_get(grade, "look", "neutral") or "neutral")
            foley = str(_get(clip, "foley_fx", "none") or "none")
            entries.append(
                (
                    start_s,
                    [
                        "Clip",
                        _format_timecode(start_s),
                        _format_timecode(end_s),
                        round(start_s, 3),
                        round(end_s, 3),
                        round(dur_s, 3),
                        tr_name,
                        str(_get(clip, "name", "") or _asset_name(asset_id)),
                        _asset_name(asset_id),
                        round(offset_s, 3),
                        round(src_out, 3),
                        round(float(_get(clip, "fade_in_s", 0.0) or 0.0), 3),
                        round(float(_get(clip, "fade_out_s", 0.0) or 0.0), 3),
                        look,
                        foley,
                        "Muted" if bool(_get(clip, "muted", False)) else "",
                    ],
                )
            )

        entries.sort(key=lambda item: item[0])

        headers = [
            "Type",
            "Start timecode",
            "End timecode",
            "Start seconds",
            "End seconds",
            "Duration seconds",
            "Track",
            "Label",
            "Asset",
            "Source in seconds",
            "Source out seconds",
            "Fade in seconds",
            "Fade out seconds",
            "Cinematic look",
            "Foley effect",
            "Notes",
        ]

        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        writer.writerow(headers)
        for _, row in entries:
            writer.writerow([_safe_csv_cell(v) for v in row])

        dest.write_bytes(("\ufeff" + buf.getvalue()).encode("utf-8"))
        return dest

    def _extract_processed_clip_pcm(
        self,
        clip: Any,
        asset: Any,
        vault: Any,
        decode_audio_pcm: Callable[..., Any] | None,
        pitch_shift_fn: Callable[..., Any] | None,
        foley_fn: Callable[..., Any] | None,
    ) -> tuple[np.ndarray | None, int]:
        """Return processed stereo float32 PCM for a clip matching UnifiedAudioEngine math.

        Canonical order: slice `[offset_s, offset_s + duration_s * speed]` -> apply `speed`
        -> apply `pitch_st` (duration-preserving) -> apply `reverse` -> apply `foley_fx`.
        """
        sr = int(getattr(self.audio_engine, "sr", DEFAULT_SR) or DEFAULT_SR)

        # Prefer UnifiedAudioEngine's exact processed clip PCM helper when available
        if self.audio_engine is not None:
            for attr in ("get_processed_clip_pcm", "_get_processed_clip_pcm"):
                fn = getattr(self.audio_engine, attr, None)
                if callable(fn):
                    try:
                        proc = fn(clip, vault=vault)
                        if proc is not None and np.asarray(proc).shape[0] > 0:
                            return _ensure_stereo(proc), sr
                    except Exception:
                        pass

        # Decode raw source PCM
        pcm: np.ndarray | None = None
        asset_id = str(_get(clip, "asset_id", "") or "")
        if self.audio_engine is not None and callable(getattr(self.audio_engine, "get_asset_pcm", None)):
            try:
                raw = self.audio_engine.get_asset_pcm(asset_id, vault=vault)
                if raw is not None and np.asarray(raw).shape[0] > 0:
                    pcm = _ensure_stereo(raw)
            except Exception:
                pcm = None

        if pcm is None:
            path = str(_get(asset, "vault_path", "") or _get(asset, "original_path", ""))
            if not path or not os.path.isfile(path) or decode_audio_pcm is None:
                return None, sr
            raw, sr = decode_audio_pcm(path, target_sr=DEFAULT_SR)
            pcm = _ensure_stereo(raw)

        if pcm.shape[0] == 0:
            return None, sr

        offset_s = max(0.0, float(_get(clip, "offset_s", 0.0) or 0.0))
        dur_s = float(_get(clip, "duration_s", 0.0) or 0.0)
        speed = max(0.05, min(8.0, float(_get(clip, "speed", 1.0) or 1.0)))
        pitch_st = float(_get(clip, "pitch_st", 0.0) or 0.0)
        reverse = bool(_get(clip, "reverse", False))
        foley_fx = str(_get(clip, "foley_fx", "none") or "none").strip().lower()

        # 1. Slice [offset_s, offset_s + dur_s * speed]
        s0 = max(0, int(round(offset_s * sr)))
        if dur_s > 0.0:
            s1 = min(pcm.shape[0], s0 + max(1, int(round(dur_s * speed * sr))))
        else:
            s1 = pcm.shape[0]
        if s0 >= pcm.shape[0] or s1 <= s0:
            return None, sr
        seg = pcm[s0:s1].copy()

        # 2. Apply playback speed (resampling changes tempo & pitch naturally)
        if abs(speed - 1.0) > 1e-4:
            target_len = max(1, int(round(seg.shape[0] / speed)))
            seg = _resample_linear(seg, target_len)

        # 3. Apply pitch_st preserving duration
        if abs(pitch_st) > 1e-4:
            if pitch_shift_fn is not None:
                try:
                    seg = _ensure_stereo(pitch_shift_fn(seg, sr=sr, semitones=pitch_st))
                except TypeError:
                    try:
                        seg = _ensure_stereo(pitch_shift_fn(seg, sr, pitch_st))
                    except Exception:
                        pitch_ratio = 2.0 ** (pitch_st / 12.0)
                        orig_len = seg.shape[0]
                        pitched = _resample_linear(seg, max(1, int(round(orig_len / pitch_ratio))))
                        seg = _ola_time_stretch(pitched, orig_len)
            else:
                pitch_ratio = 2.0 ** (pitch_st / 12.0)
                orig_len = seg.shape[0]
                pitched = _resample_linear(seg, max(1, int(round(orig_len / pitch_ratio))))
                seg = _ola_time_stretch(pitched, orig_len)

        # 4. Reverse slice after slicing [offset_s, offset_s + dur_s * speed]
        if reverse:
            seg = seg[::-1].copy()

        # 5. Foley FX (when enabled)
        if foley_fn is not None and foley_fx not in ("none", "dry", ""):
            try:
                seg = _ensure_stereo(foley_fn(seg, sr=sr, fx_name=foley_fx))
            except Exception:
                pass

        return seg, sr

    def export_pitch_report_json(
        self,
        project: Any,
        vault: Any,
        out_path: str | Path,
    ) -> Path:
        """Analyze YIN pitch contours across active, unmuted processed audio clips and write JSON."""
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)

        analyze_clip_pitch = None
        segment_pitch_notes = None
        pitch_shift_fn = None
        foley_fn = None
        decode_audio_pcm = None
        try:
            from vtx_studio.audio.dsp import analyze_clip_pitch as _acp  # type: ignore
            from vtx_studio.audio.dsp import segment_pitch_notes as _spn  # type: ignore

            analyze_clip_pitch = _acp
            segment_pitch_notes = _spn
        except Exception:
            pass
        try:
            from vtx_studio.audio.dsp import pitch_shift_preserve_duration as _pspd  # type: ignore

            pitch_shift_fn = _pspd
        except Exception:
            pass
        try:
            from vtx_studio.audio.dsp import apply_foley_fx as _afx  # type: ignore

            foley_fn = _afx
        except Exception:
            pass
        try:
            from vtx_studio.core.ffmpeg_utils import decode_audio_pcm as _dap  # type: ignore

            decode_audio_pcm = _dap
        except Exception:
            pass

        def _analyze_pcm(pcm: np.ndarray, sr: int) -> dict[str, Any]:
            if analyze_clip_pitch is not None:
                frames = analyze_clip_pitch(pcm, sr=sr)
                notes = segment_pitch_notes(frames) if segment_pitch_notes is not None else []
            else:
                frames = []
                notes = []
            voiced = [f["hz"] for f in frames if f.get("hz") is not None]
            median_hz = round(float(np.median(voiced)), 2) if voiced else None
            return {
                "sample_rate": int(sr),
                "duration_s": round(float(pcm.shape[0]) / max(1, sr), 3),
                "voiced_frames": len(voiced),
                "total_frames": len(frames),
                "median_hz": median_hz,
                "notes": notes,
                "frames": frames,
            }

        tracks_by_id = {str(_get(t, "id", "")): t for t in (_get(project, "tracks", []) or [])}
        strips_by_id = _get(project, "strips", {}) or {}
        clips = list(_get(project, "clips", []) or [])

        # Determine audio track solo state (only counting tracks that can produce audio)
        audio_clip_tracks = {
            str(_get(c, "track_id", ""))
            for c in clips
            if str(_get(c, "kind", "audio")).lower() != "image"
            and not bool(_get(c, "muted", False))
            and not bool(_get(c, "audio_muted", False))
        }
        any_audio_solo = False
        for tid, tr in tracks_by_id.items():
            st = strips_by_id.get(tid) if isinstance(strips_by_id, dict) else None
            is_audio_trk = str(_get(tr, "kind", "audio")).lower() == "audio" or tid in audio_clip_tracks
            if is_audio_trk and (bool(_get(tr, "solo", False)) or bool(_get(st, "solo", False))):
                any_audio_solo = True
                break

        clip_reports: list[dict[str, Any]] = []
        for clip in clips:
            # Skip muted / audio-muted / image clips
            if bool(_get(clip, "muted", False)) or bool(_get(clip, "audio_muted", False)):
                continue
            if str(_get(clip, "kind", "audio")).lower() == "image":
                continue

            tid = str(_get(clip, "track_id", "") or "")
            tr = tracks_by_id.get(tid)
            st = strips_by_id.get(tid) if isinstance(strips_by_id, dict) else None
            # Respect track/strip mute & solo
            if bool(_get(tr, "muted", False)) or bool(_get(st, "mute", False)):
                continue
            if any_audio_solo and not (bool(_get(tr, "solo", False)) or bool(_get(st, "solo", False))):
                continue

            asset_id = str(_get(clip, "asset_id", "") or "")
            asset = None
            if asset_id and vault is not None:
                asset = vault.get(asset_id) if isinstance(vault, dict) else (
                    vault.get_asset(asset_id) if callable(getattr(vault, "get_asset", None)) else None
                )
            if asset is None or not bool(_get(asset, "has_audio", _get(asset, "kind", "") == "audio")):
                continue

            try:
                segment, sr = self._extract_processed_clip_pcm(
                    clip, asset, vault, decode_audio_pcm, pitch_shift_fn, foley_fn
                )
                if segment is None or segment.shape[0] == 0:
                    continue
                analysis = _analyze_pcm(segment, sr)
                clip_reports.append(
                    {
                        "clip_id": str(_get(clip, "id", "")),
                        "clip_name": str(_get(clip, "name", "") or _get(asset, "name", "")),
                        "asset_id": asset_id,
                        "start_s": round(float(_get(clip, "start_s", 0.0) or 0.0), 3),
                        "speed": round(float(_get(clip, "speed", 1.0) or 1.0), 4),
                        "pitch_st": round(float(_get(clip, "pitch_st", 0.0) or 0.0), 3),
                        "reverse": bool(_get(clip, "reverse", False)),
                        **analysis,
                    }
                )
            except Exception:
                continue

        # Fallback: analyze offline master mix if no individual active clips decoded
        master_summary = None
        if not clip_reports:
            audio, sr = self._render_master_audio(project, vault, duration_s=_project_duration_s(project))
            master_summary = _analyze_pcm(audio, sr)

        report = {
            "format": "vtx-pitch-report",
            "version": 1,
            "project_id": str(_get(project, "id", "")),
            "project_name": str(_get(project, "name", "Untitled VTX Studio")),
            "clips": clip_reports,
            "master": master_summary,
        }
        dest.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        return dest

    def export_descript_handoff(
        self,
        project: Any,
        vault: Any,
        out_path: str | Path,
    ) -> Path:
        """Export a clean Descript editing brief with timecodes, effects, and source references."""
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)

        title = " ".join(str(_get(project, "name", "") or "Untitled production").split())
        tracks_by_id = {str(_get(t, "id", "")): t for t in (_get(project, "tracks", []) or [])}

        def _get_asset(asset_id: str) -> Any:
            if not asset_id or vault is None:
                return None
            return vault.get(asset_id) if isinstance(vault, dict) else (
                vault.get_asset(asset_id) if callable(getattr(vault, "get_asset", None)) else None
            )

        lines: list[str] = [
            "VTX Producer editing brief",
            title,
            "",
            "Use this brief with Descript. Use the listed timings as editing references. "
            "Keep the project private and wait for instructions before publishing.",
        ]

        notes = str(_get(project, "prompt_notes", "") or _get(project, "notes", "") or "").strip()
        if notes:
            lines.extend(["", "Project notes", notes])

        markers = list(_get(project, "cue_markers", []) or [])
        if markers:
            lines.extend(["", "Cues"])
            markers.sort(key=lambda m: float(_get(m, "time_s", _get(m, "time", 0.0)) or 0.0))
            for marker in markers:
                t_s = float(_get(marker, "time_s", _get(marker, "time", 0.0)) or 0.0)
                lbl = " ".join(str(_get(marker, "label", "Cue") or "Cue").split())
                note = " ".join(str(_get(marker, "notes", _get(marker, "note", "")) or "").split())
                lines.append(f"- {_format_timecode(t_s)} {lbl}" + (f" — {note}" if note else ""))

        clips = sorted(
            list(_get(project, "clips", []) or []),
            key=lambda c: float(_get(c, "start_s", 0.0) or 0.0),
        )
        seen_assets: dict[str, Any] = {}
        if clips:
            lines.extend(["", "Timeline"])
            for clip in clips:
                start_s = float(_get(clip, "start_s", 0.0) or 0.0)
                dur_s = float(_get(clip, "duration_s", 0.0) or 0.0)
                end_s = start_s + dur_s
                offset_s = float(_get(clip, "offset_s", 0.0) or 0.0)
                src_out = offset_s + dur_s * max(0.05, float(_get(clip, "speed", 1.0) or 1.0))
                tr = tracks_by_id.get(str(_get(clip, "track_id", "")))
                tr_name = " ".join(str(_get(tr, "name", "Track") or "Track").split())
                asset_id = str(_get(clip, "asset_id", "") or "")
                asset = _get_asset(asset_id)
                if asset is not None and asset_id:
                    seen_assets[asset_id] = asset
                clip_name = " ".join(str(_get(clip, "name", "") or _get(asset, "name", "Clip")).split())

                grade = _get(clip, "grade", None)
                look = str(_get(grade, "look", "neutral") or "neutral")
                foley = str(_get(clip, "foley_fx", "none") or "none")
                effects = [e for e in (look, foley) if e and e not in ("neutral", "original", "none", "dry")]

                line = (
                    f"- {_format_timecode(start_s)}–{_format_timecode(end_s)} | "
                    f"{tr_name} | {clip_name} | Source {_format_timecode(offset_s)}–{_format_timecode(src_out)}"
                )
                if effects:
                    line += " | VTX effects " + ", ".join(effects)
                if bool(_get(clip, "muted", False)) or bool(_get(tr, "muted", False)):
                    line += " | Muted in VTX"
                lines.append(line)

        if seen_assets:
            lines.extend(["", "Source media"])
            for asset in seen_assets.values():
                aname = " ".join(str(_get(asset, "name", "Media") or "Media").split())
                vpath = str(_get(asset, "vault_path", "") or _get(asset, "original_path", ""))
                lines.append(
                    f"- {aname} — stored in VTX Studio Vault ({vpath})"
                    if vpath
                    else f"- {aname} — stored in VTX Studio"
                )

        dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return dest
