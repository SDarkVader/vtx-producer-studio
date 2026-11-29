"""FFmpeg / FFprobe discovery, media probing, PCM audio decoding, and thumbnailing."""

from __future__ import annotations

import functools
import glob
import json
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf
from PIL import Image, ImageOps
from scipy.signal import resample_poly

IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
    ".gif",
}
AUDIO_EXTENSIONS = {
    ".wav",
    ".mp3",
    ".m4a",
    ".aac",
    ".ogg",
    ".opus",
    ".flac",
    ".aif",
    ".aiff",
    ".wma",
    ".mka",
}
VIDEO_EXTENSIONS = {
    ".mp4",
    ".mov",
    ".mkv",
    ".webm",
    ".avi",
    ".m4v",
    ".mts",
    ".m2ts",
    ".wmv",
    ".ts",
    ".mpg",
    ".mpeg",
}
SOUNDFILE_FAST_EXTS = {".wav", ".flac", ".ogg", ".aif", ".aiff", ".au", ".caf"}


def subprocess_creation_flags() -> int:
    """Return CREATE_NO_WINDOW on Windows so subprocesses never flash consoles."""
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def _iter_registry_path_dirs() -> list[Path]:
    if sys.platform != "win32":
        return []
    dirs: list[Path] = []
    try:
        import winreg

        locations = [
            (winreg.HKEY_CURRENT_USER, r"Environment"),
            (
                winreg.HKEY_LOCAL_MACHINE,
                r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
            ),
        ]
        for root, subkey in locations:
            try:
                with winreg.OpenKey(root, subkey) as key:
                    val, _ = winreg.QueryValueEx(key, "Path")
                    for entry in str(val).split(os.pathsep):
                        expanded = os.path.expandvars(entry.strip().strip('"'))
                        if expanded:
                            dirs.append(Path(expanded))
            except OSError:
                continue
    except Exception:
        return []
    return dirs


def _find_binary(name: str, env_override: str) -> str:
    exe = f"{name}.exe" if sys.platform == "win32" else name

    # 1. Explicit env override
    override = os.environ.get(env_override)
    if override and Path(override).is_file():
        return str(Path(override).resolve())

    # 2. Current process PATH
    found = shutil.which(name) or shutil.which(exe)
    if found:
        return str(Path(found).resolve())

    # 3. Windows User & Machine PATH from registry
    for d in _iter_registry_path_dirs():
        candidate = d / exe
        if candidate.is_file():
            return str(candidate.resolve())

    # 4. WinGet Gyan.FFmpeg packages & common install locations
    candidates: list[str] = []
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        pattern = str(
            Path(local_app)
            / "Microsoft"
            / "WinGet"
            / "Packages"
            / "Gyan.FFmpeg*"
            / "*"
            / "bin"
            / exe
        )
        candidates.extend(sorted(glob.glob(pattern), reverse=True))
        # Also check WinGet Links shim folder
        winget_link = Path(local_app) / "Microsoft" / "WinGet" / "Links" / exe
        if winget_link.is_file():
            candidates.append(str(winget_link))

    for fallback_dir in (
        Path(r"C:\ffmpeg\bin"),
        Path(r"C:\Program Files\ffmpeg\bin"),
        Path(os.environ.get("USERPROFILE", "")) / "scoop" / "shims",
        Path(r"C:\ProgramData\chocolatey\bin"),
    ):
        cand = fallback_dir / exe
        if cand.is_file():
            candidates.append(str(cand))

    for cand_str in candidates:
        p = Path(cand_str)
        if p.is_file():
            return str(p.resolve())

    raise FileNotFoundError(
        f"Could not locate {exe}. Install FFmpeg (e.g. `winget install Gyan.FFmpeg`) "
        f"or set {env_override}."
    )


@functools.lru_cache(maxsize=2)
def find_ffmpeg() -> str:
    """Locate the FFmpeg executable on Windows (PATH, Registry User PATH, WinGet)."""
    return _find_binary("ffmpeg", "VTX_FFMPEG")


@functools.lru_cache(maxsize=2)
def find_ffprobe() -> str:
    """Locate the FFprobe executable on Windows (PATH, Registry User PATH, WinGet)."""
    try:
        return _find_binary("ffprobe", "VTX_FFPROBE")
    except FileNotFoundError:
        # Check sibling of ffmpeg
        ffmpeg_path = Path(find_ffmpeg())
        exe = "ffprobe.exe" if sys.platform == "win32" else "ffprobe"
        sibling = ffmpeg_path.parent / exe
        if sibling.is_file():
            return str(sibling.resolve())
        raise


def has_ffmpeg() -> bool:
    """Return True if FFmpeg is available on this system."""
    try:
        find_ffmpeg()
        return True
    except FileNotFoundError:
        return False


def _parse_fps(rate_str: str | None) -> float:
    if not rate_str or rate_str in ("0/0", "N/A"):
        return 0.0
    if "/" in rate_str:
        num_s, den_s = rate_str.split("/", 1)
        try:
            num, den = float(num_s), float(den_s)
            if den > 0:
                val = num / den
                if 0.1 <= val <= 1000.0:
                    return round(val, 4)
        except ValueError:
            return 0.0
        return 0.0
    try:
        val = float(rate_str)
        return round(val, 4) if 0.1 <= val <= 1000.0 else 0.0
    except ValueError:
        return 0.0


def probe_media(path: str | Path) -> dict[str, Any]:
    """Probe an audio, video, or image file and return standardized metadata."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Media file not found: {p}")

    ext = p.suffix.lower()

    # Fast reliable path for still images via Pillow
    if ext in IMAGE_EXTENSIONS and ext != ".gif":
        try:
            with Image.open(p) as im:
                im = ImageOps.exif_transpose(im)
                w, h = im.size
                fmt = (im.format or ext.lstrip(".")).lower()
            return {
                "kind": "image",
                "duration": 5.0,
                "width": int(w),
                "height": int(h),
                "fps": 0.0,
                "sample_rate": 0,
                "channels": 0,
                "codec": fmt,
                "has_audio": False,
                "has_video": True,
            }
        except Exception:
            pass

    # Primary probe via ffprobe
    try:
        ffprobe = find_ffprobe()
        cmd = [
            ffprobe,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(p),
        ]
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=subprocess_creation_flags(),
        )
        if res.returncode == 0 and res.stdout.strip():
            info = json.loads(res.stdout)
            streams = info.get("streams", []) or []
            fmt_info = info.get("format", {}) or {}

            video_stream = None
            audio_stream = None
            for s in streams:
                ctype = s.get("codec_type")
                disp = s.get("disposition", {}) or {}
                if ctype == "video" and not disp.get("attached_pic"):
                    if video_stream is None:
                        video_stream = s
                elif ctype == "audio":
                    if audio_stream is None:
                        audio_stream = s

            duration = 0.0
            for raw_dur in (
                fmt_info.get("duration"),
                video_stream.get("duration") if video_stream else None,
                audio_stream.get("duration") if audio_stream else None,
            ):
                if raw_dur and raw_dur != "N/A":
                    try:
                        duration = max(duration, float(raw_dur))
                    except ValueError:
                        pass

            has_video = video_stream is not None
            has_audio = audio_stream is not None

            # Determine kind cleanly
            image_codecs = {"png", "mjpeg", "webp", "bmp", "tiff", "ppm", "pgm"}
            if ext in IMAGE_EXTENSIONS and not has_audio:
                is_animated_gif = ext == ".gif" and duration > 0.2
                kind = "video" if is_animated_gif else "image"
            elif (
                has_video
                and not has_audio
                and (video_stream.get("codec_name") in image_codecs)
                and duration <= 0.1
            ):
                kind = "image"
            elif has_video:
                kind = "video"
            elif has_audio:
                kind = "audio"
            elif ext in AUDIO_EXTENSIONS:
                kind = "audio"
            elif ext in VIDEO_EXTENSIONS:
                kind = "video"
            else:
                kind = "audio"

            width = int(video_stream.get("width", 0) or 0) if video_stream else 0
            height = int(video_stream.get("height", 0) or 0) if video_stream else 0
            fps = 0.0
            if video_stream and kind == "video":
                fps = _parse_fps(video_stream.get("avg_frame_rate")) or _parse_fps(
                    video_stream.get("r_frame_rate")
                )

            sample_rate = (
                int(audio_stream.get("sample_rate", 0) or 0) if audio_stream else 0
            )
            channels = int(audio_stream.get("channels", 0) or 0) if audio_stream else 0
            codec = ""
            if video_stream and kind in ("video", "image"):
                codec = str(video_stream.get("codec_name", ""))
            elif audio_stream:
                codec = str(audio_stream.get("codec_name", ""))

            if kind == "image" and duration <= 0.0:
                duration = 5.0

            return {
                "kind": kind,
                "duration": round(float(duration), 6),
                "width": width,
                "height": height,
                "fps": fps,
                "sample_rate": sample_rate,
                "channels": channels,
                "codec": codec,
                "has_audio": has_audio,
                "has_video": has_video,
            }
    except Exception:
        pass

    # Fallback via soundfile for audio formats if ffprobe failed
    if ext in SOUNDFILE_FAST_EXTS or ext in AUDIO_EXTENSIONS:
        try:
            si = sf.info(str(p))
            return {
                "kind": "audio",
                "duration": round(float(si.duration), 6),
                "width": 0,
                "height": 0,
                "fps": 0.0,
                "sample_rate": int(si.samplerate),
                "channels": int(si.channels),
                "codec": str(si.subtype or si.format).lower(),
                "has_audio": True,
                "has_video": False,
            }
        except Exception:
            pass

    kind = "video" if ext in VIDEO_EXTENSIONS else ("image" if ext in IMAGE_EXTENSIONS else "audio")
    return {
        "kind": kind,
        "duration": 5.0 if kind == "image" else 0.0,
        "width": 0,
        "height": 0,
        "fps": 0.0,
        "sample_rate": 0,
        "channels": 0,
        "codec": ext.lstrip("."),
        "has_audio": kind == "audio",
        "has_video": kind in ("video", "image"),
    }


def _to_stereo_f32(arr: np.ndarray) -> np.ndarray:
    arr = np.asarray(arr, dtype=np.float32)
    if arr.size == 0:
        return np.zeros((0, 2), dtype=np.float32)
    if arr.ndim == 1:
        arr = arr[:, None]
    ch = arr.shape[1]
    if ch == 1:
        return np.ascontiguousarray(np.repeat(arr, 2, axis=1), dtype=np.float32)
    if ch == 2:
        return np.ascontiguousarray(arr, dtype=np.float32)
    # Fold multichannel (>2) down cleanly to stereo
    left = np.mean(arr[:, 0::2], axis=1, dtype=np.float32)
    right = np.mean(arr[:, 1::2], axis=1, dtype=np.float32)
    return np.ascontiguousarray(np.stack([left, right], axis=1), dtype=np.float32)


def _resample_stereo(samples: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    if src_sr == dst_sr or samples.shape[0] == 0:
        return np.ascontiguousarray(samples, dtype=np.float32)
    g = math.gcd(int(src_sr), int(dst_sr))
    up = int(dst_sr) // g
    down = int(src_sr) // g
    # Keep polyphase factors reasonable for unusual sample rates
    if up > 2000 or down > 2000:
        ratio = dst_sr / float(src_sr)
        n_out = max(1, int(round(samples.shape[0] * ratio)))
        x_old = np.linspace(0.0, 1.0, samples.shape[0], endpoint=False, dtype=np.float64)
        x_new = np.linspace(0.0, 1.0, n_out, endpoint=False, dtype=np.float64)
        out = np.empty((n_out, 2), dtype=np.float32)
        out[:, 0] = np.interp(x_new, x_old, samples[:, 0])
        out[:, 1] = np.interp(x_new, x_old, samples[:, 1])
        return out
    resampled = resample_poly(samples, up, down, axis=0)
    return np.ascontiguousarray(resampled, dtype=np.float32)


def decode_audio_pcm(path: str | Path, target_sr: int = 48000) -> tuple[np.ndarray, int]:
    """Decode any audio or video file into stereo float32 PCM `(N, 2)` at `target_sr`."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Audio source not found: {p}")

    ext = p.suffix.lower()

    # Fast path using soundfile for WAV/FLAC/OGG/AIFF
    if ext in SOUNDFILE_FAST_EXTS:
        try:
            data, sr = sf.read(str(p), dtype="float32", always_2d=True)
            stereo = _to_stereo_f32(data)
            if sr != target_sr:
                stereo = _resample_stereo(stereo, int(sr), int(target_sr))
            return stereo, int(target_sr)
        except Exception:
            pass

    # Universal FFmpeg PCM pipe fallback (handles mp3, m4a, aac, mp4, mov, webm, opus, etc.)
    ffmpeg = find_ffmpeg()
    cmd = [
        ffmpeg,
        "-v",
        "error",
        "-i",
        str(p),
        "-vn",
        "-sn",
        "-dn",
        "-acodec",
        "pcm_f32le",
        "-f",
        "f32le",
        "-ac",
        "2",
        "-ar",
        str(int(target_sr)),
        "pipe:1",
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        timeout=120,
        creationflags=subprocess_creation_flags(),
    )
    if res.returncode != 0 or not res.stdout:
        # Handle video files with no audio track gracefully
        return np.zeros((0, 2), dtype=np.float32), int(target_sr)

    raw = res.stdout
    usable = (len(raw) // 8) * 8  # 2 channels * 4 bytes float32
    if usable == 0:
        return np.zeros((0, 2), dtype=np.float32), int(target_sr)
    arr = np.frombuffer(raw[:usable], dtype="<f4").reshape(-1, 2).copy()
    return np.ascontiguousarray(arr, dtype=np.float32), int(target_sr)


def extract_thumbnail(
    path: str | Path,
    out_png_path: str | Path,
    time_s: float = 0.5,
    width: int = 320,
) -> Path | None:
    """Extract a PNG thumbnail for a video or image asset."""
    src = Path(path)
    out = Path(out_png_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        return None

    ext = src.suffix.lower()

    # Direct Pillow thumbnail for images
    if ext in IMAGE_EXTENSIONS and ext != ".gif":
        try:
            with Image.open(src) as im:
                im = ImageOps.exif_transpose(im).convert("RGBA")
                w, h = im.size
                if w > 0 and h > 0:
                    target_w = max(16, int(width))
                    target_h = max(16, int(round(h * (target_w / w))))
                    im = im.resize((target_w, target_h), Image.Resampling.LANCZOS)
                im.save(out, format="PNG")
                return out
        except Exception:
            return None

    # FFmpeg frame extraction for video / animated gif
    try:
        ffmpeg = find_ffmpeg()
    except FileNotFoundError:
        return None

    for attempt_time in (max(0.0, float(time_s)), 0.0):
        cmd = [
            ffmpeg,
            "-v",
            "error",
            "-ss",
            f"{attempt_time:.3f}",
            "-i",
            str(src),
            "-frames:v",
            "1",
            "-vf",
            f"scale={int(width)}:-2:flags=lanczos",
            "-y",
            str(out),
        ]
        res = subprocess.run(
            cmd,
            capture_output=True,
            timeout=30,
            creationflags=subprocess_creation_flags(),
        )
        if res.returncode == 0 and out.is_file() and out.stat().st_size > 0:
            return out
    return None


@functools.lru_cache(maxsize=1)
def load_classic_data() -> dict[str, Any]:
    """Load the authentic VTX Producer tables from vtx_studio/data/classic_data.json."""
    data_path = Path(__file__).resolve().parent.parent / "data" / "classic_data.json"
    return json.loads(data_path.read_text(encoding="utf-8"))


__all__ = [
    "AUDIO_EXTENSIONS",
    "IMAGE_EXTENSIONS",
    "VIDEO_EXTENSIONS",
    "decode_audio_pcm",
    "extract_thumbnail",
    "find_ffmpeg",
    "find_ffprobe",
    "has_ffmpeg",
    "load_classic_data",
    "probe_media",
    "subprocess_creation_flags",
]
