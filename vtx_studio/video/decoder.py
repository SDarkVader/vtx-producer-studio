"""Pure CPU video & image frame decoding via FFmpeg 9.1 and Pillow (zero WebGL/OpenGL)."""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
import sys
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageOps

IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif"})

_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
_MAX_SEQ_SKIP = 24
_REV_DETECT_MAX_STEP = 36


def _get(obj: Any, attr: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(attr, default)
    return getattr(obj, attr, default)


def find_ffmpeg_executable() -> str:
    """Locate ffmpeg executable via core.ffmpeg_utils or local Windows/PATH fallbacks."""
    try:
        from vtx_studio.core.ffmpeg_utils import find_ffmpeg  # type: ignore

        found = find_ffmpeg()
        if found:
            return str(found)
    except Exception:
        pass

    which = shutil.which("ffmpeg")
    if which:
        return which

    if sys.platform == "win32":
        # Check Windows User PATH registry entry
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
                user_path, _ = winreg.QueryValueEx(key, "Path")
                for entry in str(user_path).split(os.pathsep):
                    candidate = Path(entry.strip().strip('"')) / "ffmpeg.exe"
                    if candidate.is_file():
                        return str(candidate)
        except Exception:
            pass

        # Check WinGet Gyan.FFmpeg package directory
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            pattern = os.path.join(
                local_app, "Microsoft", "WinGet", "Packages", "Gyan.FFmpeg*", "*", "bin", "ffmpeg.exe"
            )
            matches = sorted(glob.glob(pattern), reverse=True)
            if matches:
                return matches[0]

    return "ffmpeg"


def _make_slate_frame(width: int, height: int, seed: int = 0) -> np.ndarray:
    """Create a dark VTX cockpit diagnostic slate frame when source media is unavailable."""
    w = max(16, int(width))
    h = max(16, int(height))
    frame = np.zeros((h, w, 3), dtype=np.uint8)
    frame[:, :, 0] = 14
    frame[:, :, 1] = 20
    frame[:, :, 2] = 28
    # Subtle grid lines
    step = max(16, min(w, h) // 8)
    frame[::step, :, :] = (24, 38, 48)
    frame[:, ::step, :] = (24, 38, 48)
    # Border accent in VTX teal
    frame[0:2, :, :] = (56, 217, 192)
    frame[-2:, :, :] = (56, 217, 192)
    frame[:, 0:2, :] = (56, 217, 192)
    frame[:, -2:, :] = (56, 217, 192)
    return frame


def _build_scale_pad_filter(target_w: int, target_h: int) -> str:
    return (
        f"scale={target_w}:{target_h}:flags=bilinear:force_original_aspect_ratio=decrease,"
        f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:color=black"
    )


class _SeqReader:
    """Streaming FFmpeg rawvideo rgb24 pipe for smooth zero-copy sequential playback."""

    def __init__(
        self,
        ffmpeg_exe: str,
        path: str,
        start_frame_idx: int,
        fps: float,
        target_w: int,
        target_h: int,
    ) -> None:
        self.path = path
        self.fps = float(fps)
        self.target_w = int(target_w)
        self.target_h = int(target_h)
        self.next_frame_idx = int(start_frame_idx)
        self.frame_bytes = self.target_w * self.target_h * 3
        self.eof = False
        self._proc: subprocess.Popen[bytes] | None = None

        start_s = max(0.0, start_frame_idx / self.fps)
        vf = f"fps={self.fps:.6f},{_build_scale_pad_filter(self.target_w, self.target_h)}"
        cmd = [
            ffmpeg_exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{start_s:.6f}",
            "-i",
            path,
            "-an",
            "-sn",
            "-dn",
            "-vf",
            vf,
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=self.frame_bytes * 4,
            creationflags=_SUBPROCESS_FLAGS,
        )

    def read_next(self) -> np.ndarray | None:
        if self.eof or self._proc is None or self._proc.stdout is None:
            return None
        stdout = self._proc.stdout
        arr = np.empty((self.target_h, self.target_w, 3), dtype=np.uint8)
        mv = memoryview(arr).cast("B")
        pos = 0
        total = self.frame_bytes
        readinto = getattr(stdout, "readinto", None)
        if readinto is not None:
            while pos < total:
                n = readinto(mv[pos:])
                if not n:
                    self.eof = True
                    return None
                pos += n
        else:
            chunks: list[bytes] = []
            remaining = total
            while remaining > 0:
                chunk = stdout.read(remaining)
                if not chunk:
                    self.eof = True
                    return None
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = chunks[0] if len(chunks) == 1 else b"".join(chunks)
            arr = np.frombuffer(raw, dtype=np.uint8).reshape((self.target_h, self.target_w, 3)).copy()
        self.next_frame_idx += 1
        return arr

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        self.eof = True
        if proc is not None:
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def generate_test_card_video(
    out_mp4_path: str | Path,
    duration_s: float = 4.0,
    width: int = 640,
    height: int = 360,
    fps: int = 30,
    ffmpeg_path: str | None = None,
) -> Path:
    """Generate a real MP4 test card video (SMPTE/testsrc2 + 440 Hz stereo sine) via FFmpeg 9.1."""
    out_path = Path(out_mp4_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg_exe = ffmpeg_path or find_ffmpeg_executable()

    w = max(64, (int(width) // 2) * 2)
    h = max(64, (int(height) // 2) * 2)
    fps_i = max(1, int(round(fps)))
    dur = max(0.2, float(duration_s))

    cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={w}x{h}:rate={fps_i}:duration={dur:.3f}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=48000:duration={dur:.3f}",
        "-af",
        "volume=0.18,pan=stereo|c0=c0|c1=c0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        "-shortest",
        str(out_path),
    ]
    res = subprocess.run(cmd, capture_output=True, creationflags=_SUBPROCESS_FLAGS)
    if res.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
        return out_path

    # Pure NumPy fallback piped into FFmpeg if lavfi testsrc2 is unavailable
    total_frames = max(1, int(round(dur * fps_i)))
    pipe_cmd = [
        ffmpeg_exe,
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
        str(fps_i),
        "-i",
        "pipe:0",
        "-f",
        "lavfi",
        "-i",
        f"anullsrc=r=48000:cl=stereo:d={dur:.3f}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        "-shortest",
        str(out_path),
    ]
    proc = subprocess.Popen(
        pipe_cmd,
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_SUBPROCESS_FLAGS,
    )
    bars = np.array(
        [
            [235, 235, 235],
            [235, 235, 16],
            [16, 235, 235],
            [16, 235, 16],
            [235, 16, 235],
            [235, 16, 16],
            [16, 16, 235],
            [24, 28, 36],
        ],
        dtype=np.uint8,
    )
    x_idx = (np.arange(w) * len(bars)) // w
    base = np.broadcast_to(bars[x_idx][None, :, :], (h, w, 3)).copy()
    try:
        assert proc.stdin is not None
        for fi in range(total_frames):
            frame = base.copy()
            # Moving VTX amber scanner bar
            bx = int((fi / max(1, total_frames)) * (w - 16))
            frame[h // 2 - 12 : h // 2 + 12, bx : bx + 16] = (240, 168, 48)
            proc.stdin.write(frame.tobytes())
        proc.stdin.close()
        stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        proc.wait(timeout=30)
        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg test card generation failed: {stderr}")
    finally:
        if proc.poll() is None:
            proc.kill()
    return out_path


class FrameDecoder:
    """CPU video & image frame decoder with LRU cache, immediate sequential stream readers,
    reverse-playback chunk decoding, and reactive StudioStore invalidation.
    """

    def __init__(
        self,
        max_cache_frames: int = 120,
        max_seq_readers: int = 4,
        ffmpeg_path: str | None = None,
        store: Any = None,
    ) -> None:
        self.max_cache_frames = max(8, int(max_cache_frames))
        self.max_seq_readers = max(1, int(max_seq_readers))
        self.ffmpeg_exe = ffmpeg_path or find_ffmpeg_executable()

        self._lock = threading.RLock()
        self._frame_cache: OrderedDict[tuple[str, int, int, int], np.ndarray] = OrderedDict()
        self._image_rgb_cache: OrderedDict[tuple[str, int, int], np.ndarray] = OrderedDict()
        self._image_rgba_cache: OrderedDict[tuple[str, int, int], np.ndarray | None] = OrderedDict()
        self._seq_readers: OrderedDict[tuple[str, int, int, int], _SeqReader] = OrderedDict()
        self._last_req_idx: dict[tuple[str, int, int], int] = {}

        self._store: Any = None
        self._store_unsubs: list[Callable[[], None]] = []
        if store is not None:
            self.attach_store(store)

    def attach_store(self, store: Any) -> None:
        """Subscribe to StudioStore `vault_changed` (delete) and `project_loaded` events."""
        self.detach_store()
        if store is None or not callable(getattr(store, "subscribe", None)):
            return
        self._store = store

        def _on_vault_changed(payload: Any = None) -> None:
            if isinstance(payload, dict) and payload.get("action") == "delete":
                aid = payload.get("asset_id")
                if aid:
                    self.invalidate_asset(str(aid))

        def _on_project_loaded(payload: Any = None) -> None:
            self.clear_cache()

        self._store_unsubs.append(store.subscribe("vault_changed", _on_vault_changed))
        self._store_unsubs.append(store.subscribe("project_loaded", _on_project_loaded))

    def detach_store(self) -> None:
        unsubs = list(self._store_unsubs)
        self._store_unsubs.clear()
        self._store = None
        for unsub in unsubs:
            try:
                unsub()
            except Exception:
                pass

    def invalidate_asset(self, asset_id: str) -> None:
        """Evict all cached frames, images, and open stream readers belonging to `asset_id`."""
        aid = str(asset_id or "")
        if not aid:
            return
        readers_to_close: list[_SeqReader] = []
        with self._lock:
            for k in [k for k in self._frame_cache if k[0] == aid]:
                self._frame_cache.pop(k, None)
            for k in [k for k in self._image_rgb_cache if k[0] == aid]:
                self._image_rgb_cache.pop(k, None)
            for k in [k for k in self._image_rgba_cache if k[0] == aid]:
                self._image_rgba_cache.pop(k, None)
            for k in [k for k in self._last_req_idx if k[0] == aid]:
                self._last_req_idx.pop(k, None)
            for k in [k for k in self._seq_readers if k[0] == aid]:
                rdr = self._seq_readers.pop(k, None)
                if rdr is not None:
                    readers_to_close.append(rdr)
        for rdr in readers_to_close:
            rdr.close()

    @staticmethod
    def generate_test_card_video(
        out_mp4_path: str | Path,
        duration_s: float = 4.0,
        width: int = 640,
        height: int = 360,
        fps: int = 30,
    ) -> Path:
        return generate_test_card_video(
            out_mp4_path=out_mp4_path,
            duration_s=duration_s,
            width=width,
            height=height,
            fps=fps,
        )

    def _resolve_asset(self, asset: Any) -> tuple[str, str, str, float, float]:
        """Return (asset_id, file_path, kind, fps, duration)."""
        if isinstance(asset, (str, Path)):
            p = str(asset)
            ext = Path(p).suffix.lower()
            kind = "image" if ext in IMAGE_EXTENSIONS else "video"
            return (p, p, kind, 30.0, 0.0)

        asset_id = str(_get(asset, "id", "") or _get(asset, "vault_path", "") or _get(asset, "original_path", ""))
        vault_path = str(_get(asset, "vault_path", "") or "")
        orig_path = str(_get(asset, "original_path", "") or "")
        file_path = vault_path if (vault_path and os.path.isfile(vault_path)) else orig_path
        ext = Path(file_path).suffix.lower() if file_path else ""
        kind = str(_get(asset, "kind", "") or ("image" if ext in IMAGE_EXTENSIONS else "video")).lower()
        if ext in IMAGE_EXTENSIONS:
            kind = "image"
        fps_raw = _get(asset, "fps", 30.0)
        try:
            fps = float(fps_raw) if fps_raw else 30.0
        except (TypeError, ValueError):
            fps = 30.0
        fps = max(1.0, min(120.0, fps))
        dur_raw = _get(asset, "duration", 0.0)
        try:
            duration = max(0.0, float(dur_raw) if dur_raw else 0.0)
        except (TypeError, ValueError):
            duration = 0.0
        return (asset_id or file_path, file_path, kind, fps, duration)

    def _cache_put(self, key: tuple[str, int, int, int], frame: np.ndarray) -> None:
        self._frame_cache[key] = frame
        self._frame_cache.move_to_end(key)
        while len(self._frame_cache) > self.max_cache_frames:
            self._frame_cache.popitem(last=False)

    def _decode_image_rgb_and_rgba(
        self, file_path: str, target_w: int, target_h: int
    ) -> tuple[np.ndarray, np.ndarray | None]:
        with Image.open(file_path) as im:
            im = ImageOps.exif_transpose(im)
            has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
            src = im.convert("RGBA" if has_alpha else "RGB")
            fitted = ImageOps.contain(src, (target_w, target_h), method=Image.Resampling.LANCZOS)
            offset_x = (target_w - fitted.width) // 2
            offset_y = (target_h - fitted.height) // 2

            if has_alpha:
                rgba_canvas = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
                rgba_canvas.paste(fitted, (offset_x, offset_y), fitted)
                rgba_arr = np.asarray(rgba_canvas, dtype=np.uint8).copy()

                rgb_canvas = Image.new("RGB", (target_w, target_h), (0, 0, 0))
                rgb_canvas.paste(fitted, (offset_x, offset_y), fitted)
                rgb_arr = np.asarray(rgb_canvas, dtype=np.uint8).copy()
                return rgb_arr, rgba_arr
            else:
                rgb_canvas = Image.new("RGB", (target_w, target_h), (0, 0, 0))
                rgb_canvas.paste(fitted, (offset_x, offset_y))
                rgb_arr = np.asarray(rgb_canvas, dtype=np.uint8).copy()
                return rgb_arr, None

    def get_image_rgba(self, asset: Any, target_w: int, target_h: int) -> np.ndarray | None:
        """Return cached (H, W, 4) uint8 RGBA array if asset is a static image with alpha, else None."""
        tw = max(16, int(target_w))
        th = max(16, int(target_h))
        asset_id, file_path, kind, _, _ = self._resolve_asset(asset)
        if kind != "image" or not file_path or not os.path.isfile(file_path):
            return None
        key = (asset_id, tw, th)
        with self._lock:
            if key in self._image_rgba_cache:
                self._image_rgba_cache.move_to_end(key)
                return self._image_rgba_cache[key]
        try:
            rgb_arr, rgba_arr = self._decode_image_rgb_and_rgba(file_path, tw, th)
        except Exception:
            return None
        with self._lock:
            self._image_rgb_cache[key] = rgb_arr
            self._image_rgb_cache.move_to_end(key)
            self._image_rgba_cache[key] = rgba_arr
            self._image_rgba_cache.move_to_end(key)
            while len(self._image_rgb_cache) > max(32, self.max_cache_frames // 2):
                self._image_rgb_cache.popitem(last=False)
            while len(self._image_rgba_cache) > max(32, self.max_cache_frames // 2):
                self._image_rgba_cache.popitem(last=False)
        return rgba_arr

    def _decode_single_video_frame(
        self, file_path: str, time_s: float, target_w: int, target_h: int
    ) -> np.ndarray | None:
        expected = target_w * target_h * 3
        vf = _build_scale_pad_filter(target_w, target_h)
        cmd = [
            self.ffmpeg_exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{max(0.0, time_s):.6f}",
            "-i",
            file_path,
            "-frames:v",
            "1",
            "-an",
            "-sn",
            "-dn",
            "-vf",
            vf,
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ]
        res = subprocess.run(cmd, capture_output=True, creationflags=_SUBPROCESS_FLAGS)
        if res.returncode == 0 and len(res.stdout) >= expected:
            return np.frombuffer(res.stdout[:expected], dtype=np.uint8).reshape((target_h, target_w, 3)).copy()

        # Fallback: seek near end if timestamp was slightly past last keyframe/frame
        if time_s > 0.1:
            cmd[5] = f"{max(0.0, time_s - 0.25):.6f}"
            res2 = subprocess.run(cmd, capture_output=True, creationflags=_SUBPROCESS_FLAGS)
            if res2.returncode == 0 and len(res2.stdout) >= expected:
                return np.frombuffer(res2.stdout[:expected], dtype=np.uint8).reshape((target_h, target_w, 3)).copy()
        return None

    def _decode_video_chunk(
        self,
        file_path: str,
        start_frame_idx: int,
        count: int,
        fps: float,
        target_w: int,
        target_h: int,
    ) -> list[tuple[int, np.ndarray]]:
        """Decode `count` sequential frames starting at `start_frame_idx` in a single FFmpeg run.

        Used for reverse-playback chunk caching so backwards playback amortizes to <2 ms/frame.
        """
        n_req = max(1, int(count))
        start_s = max(0.0, start_frame_idx / float(fps))
        frame_bytes = target_w * target_h * 3
        vf = f"fps={float(fps):.6f},{_build_scale_pad_filter(target_w, target_h)}"
        cmd = [
            self.ffmpeg_exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{start_s:.6f}",
            "-i",
            file_path,
            "-frames:v",
            str(n_req),
            "-an",
            "-sn",
            "-dn",
            "-vf",
            vf,
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ]
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=frame_bytes * 2,
            creationflags=_SUBPROCESS_FLAGS,
        )
        frames: list[tuple[int, np.ndarray]] = []
        try:
            stdout = proc.stdout
            if stdout is None:
                return []
            readinto = getattr(stdout, "readinto", None)
            for i in range(n_req):
                arr = np.empty((target_h, target_w, 3), dtype=np.uint8)
                if readinto is not None:
                    mv = memoryview(arr).cast("B")
                    pos = 0
                    while pos < frame_bytes:
                        n_read = readinto(mv[pos:])
                        if not n_read:
                            break
                        pos += n_read
                    if pos < frame_bytes:
                        break
                else:
                    raw = stdout.read(frame_bytes)
                    if len(raw) < frame_bytes:
                        break
                    arr = np.frombuffer(raw, dtype=np.uint8).reshape((target_h, target_w, 3)).copy()
                frames.append((start_frame_idx + i, arr))
        finally:
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                else:
                    proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        return frames

    def _evict_old_readers(self) -> list[_SeqReader]:
        evicted: list[_SeqReader] = []
        while len(self._seq_readers) > self.max_seq_readers:
            _, reader = self._seq_readers.popitem(last=False)
            evicted.append(reader)
        return evicted

    def get_frame(self, asset: Any, time_s: float, target_w: int, target_h: int) -> np.ndarray:
        """Decode a video or image frame at time_s as contiguous uint8 RGB (target_h, target_w, 3)."""
        tw = max(16, int(target_w))
        th = max(16, int(target_h))
        asset_id, file_path, kind, fps, duration = self._resolve_asset(asset)

        if not file_path or not os.path.isfile(file_path):
            return _make_slate_frame(tw, th)

        if kind == "image":
            img_key = (asset_id, tw, th)
            with self._lock:
                cached = self._image_rgb_cache.get(img_key)
                if cached is not None:
                    self._image_rgb_cache.move_to_end(img_key)
                    return cached
            try:
                rgb_arr, rgba_arr = self._decode_image_rgb_and_rgba(file_path, tw, th)
            except Exception:
                return _make_slate_frame(tw, th)
            with self._lock:
                self._image_rgb_cache[img_key] = rgb_arr
                self._image_rgb_cache.move_to_end(img_key)
                self._image_rgba_cache[img_key] = rgba_arr
                self._image_rgba_cache.move_to_end(img_key)
                while len(self._image_rgb_cache) > max(32, self.max_cache_frames // 2):
                    self._image_rgb_cache.popitem(last=False)
                while len(self._image_rgba_cache) > max(32, self.max_cache_frames // 2):
                    self._image_rgba_cache.popitem(last=False)
            return rgb_arr

        t = max(0.0, float(time_s))
        if duration > 0.0:
            max_t = max(0.0, duration - (1.0 / fps))
            t = min(t, max_t)

        frame_idx = max(0, int(round(t * fps)))
        cache_key = (asset_id, frame_idx, tw, th)
        req_key = (asset_id, tw, th)
        reader_key = (asset_id, tw, th, int(round(fps * 100)))

        stale_reader: _SeqReader | None = None
        is_reverse_step = False

        with self._lock:
            cached = self._frame_cache.get(cache_key)
            if cached is not None:
                self._frame_cache.move_to_end(cache_key)
                self._last_req_idx[req_key] = frame_idx
                return cached

            prev_idx = self._last_req_idx.get(req_key, -999)
            self._last_req_idx[req_key] = frame_idx
            is_reverse_step = prev_idx >= 0 and (-_REV_DETECT_MAX_STEP <= (frame_idx - prev_idx) < 0)

            # 1. Check existing sequential reader (raised tolerance: up to _MAX_SEQ_SKIP = 24 frames)
            reader = self._seq_readers.get(reader_key)
            if reader is not None:
                delta = frame_idx - reader.next_frame_idx
                if not reader.eof and 0 <= delta <= _MAX_SEQ_SKIP:
                    self._seq_readers.move_to_end(reader_key)
                    frame: np.ndarray | None = None
                    for _ in range(delta + 1):
                        cur_idx = reader.next_frame_idx
                        frame = reader.read_next()
                        if frame is None:
                            break
                        self._cache_put((asset_id, cur_idx, tw, th), frame)
                    if frame is not None:
                        return frame
                # Reader is out of range or exhausted — pop and close outside lock
                stale_reader = self._seq_readers.pop(reader_key, None)

        if stale_reader is not None:
            stale_reader.close()

        # 2. Reverse-playback chunk decoding: decode a ~1s forward chunk into LRU so next ~30 reverse frames are <0.1ms!
        if is_reverse_step and frame_idx > 0:
            max_chunk = max(8, min(36, int(round(fps)), self.max_cache_frames // 2))
            chunk_start = max(0, frame_idx - max_chunk + 1)
            chunk_count = frame_idx - chunk_start + 1
            decoded_chunk = self._decode_video_chunk(file_path, chunk_start, chunk_count, fps, tw, th)
            if decoded_chunk:
                target_frame: np.ndarray | None = None
                with self._lock:
                    for idx_i, frm_i in decoded_chunk:
                        self._cache_put((asset_id, idx_i, tw, th), frm_i)
                        if idx_i == frame_idx:
                            target_frame = frm_i
                    if target_frame is None:
                        target_frame = decoded_chunk[-1][1]
                        self._cache_put(cache_key, target_frame)
                return target_frame

        # 3. Immediate streaming _SeqReader open on cold seek/play — eliminates double FFmpeg spawn on f0 & f1!
        new_reader: _SeqReader | None = None
        first_frame: np.ndarray | None = None
        try:
            new_reader = _SeqReader(self.ffmpeg_exe, file_path, frame_idx, fps, tw, th)
            first_frame = new_reader.read_next()
        except Exception:
            if new_reader is not None:
                new_reader.close()
                new_reader = None
            first_frame = None

        if first_frame is not None and new_reader is not None:
            to_close: list[_SeqReader] = []
            with self._lock:
                existing = self._seq_readers.pop(reader_key, None)
                if existing is not None:
                    to_close.append(existing)
                self._seq_readers[reader_key] = new_reader
                self._seq_readers.move_to_end(reader_key)
                to_close.extend(self._evict_old_readers())
                self._cache_put(cache_key, first_frame)
            for rdr in to_close:
                rdr.close()
            return first_frame

        if new_reader is not None:
            new_reader.close()

        # 4. Fallback single-frame decode (e.g., timestamp right at EOF where -ss needs slight back-off)
        frame = self._decode_single_video_frame(file_path, frame_idx / fps, tw, th)
        if frame is None:
            return _make_slate_frame(tw, th)
        with self._lock:
            self._cache_put(cache_key, frame)
        return frame

    def generate_filmstrip(
        self,
        asset: Any,
        count: int = 8,
        thumb_w: int = 96,
        thumb_h: int = 54,
    ) -> list[np.ndarray]:
        """Generate evenly-spaced video/image thumbnail frames without disturbing playback readers."""
        n = max(1, int(count))
        tw = max(16, int(thumb_w))
        th = max(16, int(thumb_h))
        _, file_path, kind, fps, duration = self._resolve_asset(asset)

        if kind == "image":
            frame = self.get_frame(asset, 0.0, tw, th)
            return [frame.copy() for _ in range(n)]

        if not file_path or not os.path.isfile(file_path):
            slate = _make_slate_frame(tw, th)
            return [slate.copy() for _ in range(n)]

        # Fast single-process FFmpeg thumbnail extraction when duration is known
        if n > 1 and duration > 0.2:
            rate = max(0.05, n / duration)
            frame_bytes = tw * th * 3
            vf = f"fps={rate:.6f},{_build_scale_pad_filter(tw, th)}"
            cmd = [
                self.ffmpeg_exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                file_path,
                "-frames:v",
                str(n),
                "-an",
                "-sn",
                "-dn",
                "-vf",
                vf,
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-",
            ]
            try:
                res = subprocess.run(cmd, capture_output=True, creationflags=_SUBPROCESS_FLAGS)
                if res.returncode == 0 and len(res.stdout) >= frame_bytes:
                    n_got = min(n, len(res.stdout) // frame_bytes)
                    thumbs = [
                        np.frombuffer(res.stdout, dtype=np.uint8, count=frame_bytes, offset=i * frame_bytes)
                        .reshape((th, tw, 3))
                        .copy()
                        for i in range(n_got)
                    ]
                    while len(thumbs) < n:
                        thumbs.append(thumbs[-1].copy())
                    return thumbs
            except Exception:
                pass

        span = max(0.0, duration - (1.0 / fps)) if duration > 0.0 else 0.0
        thumbs = []
        for i in range(n):
            frac = 0.0 if n == 1 else i / (n - 1)
            t = span * frac if span > 0.0 else i * 0.5
            frm = self._decode_single_video_frame(file_path, t, tw, th)
            thumbs.append(frm if frm is not None else _make_slate_frame(tw, th))
        return thumbs

    def clear_cache(self) -> None:
        readers_to_close: list[_SeqReader] = []
        with self._lock:
            self._frame_cache.clear()
            self._image_rgb_cache.clear()
            self._image_rgba_cache.clear()
            self._last_req_idx.clear()
            readers_to_close = list(self._seq_readers.values())
            self._seq_readers.clear()
        for reader in readers_to_close:
            reader.close()

    def close(self) -> None:
        self.detach_store()
        self.clear_cache()

    def __enter__(self) -> FrameDecoder:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass
