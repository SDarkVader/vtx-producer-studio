"""Persistent MediaVault and SQLite ProjectStore — never forgets uploaded media or state."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from .ffmpeg_utils import decode_audio_pcm, extract_thumbnail, probe_media
from .models import MediaAsset, ProjectState, new_id, utc_now_iso

DEFAULT_PEAK_BINS = 256
DISTINCT_TAKE_SOURCES: tuple[str, ...] = (
    "recording",
    "take",
    "synth",
    "vehicle",
    "scene",
)


def _default_data_dir() -> Path:
    env_dir = os.environ.get("VTX_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / "VTXProducerStudio"
    return Path.home() / ".vtx_producer_studio"


def _compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def compute_waveform_peaks(samples: np.ndarray, bins: int = DEFAULT_PEAK_BINS) -> list[float]:
    """Compute normalized peak amplitudes in `[0.0, 1.0]` across `bins` buckets."""
    arr = np.asarray(samples, dtype=np.float32)
    if arr.size == 0 or bins <= 0:
        return [0.0] * max(0, bins)
    if arr.ndim == 2:
        mono = np.max(np.abs(arr), axis=1)
    else:
        mono = np.abs(arr)
    n = mono.shape[0]
    if n < bins:
        idx = np.linspace(0, n - 1, bins)
        vals = np.interp(idx, np.arange(n), mono)
    else:
        edges = np.linspace(0, n, bins + 1, dtype=np.int64)
        vals = np.zeros(bins, dtype=np.float32)
        for i in range(bins):
            s0, s1 = int(edges[i]), int(edges[i + 1])
            if s1 > s0:
                vals[i] = float(np.max(mono[s0:s1]))
    vals = np.clip(vals, 0.0, 1.0)
    return [round(float(v), 4) for v in vals]


def _guess_mime(path: Path, kind: str) -> str:
    mt, _ = mimetypes.guess_type(str(path))
    if mt:
        return mt
    ext = path.suffix.lower()
    table = {
        ".wav": "audio/wav",
        ".mp3": "audio/mpeg",
        ".m4a": "audio/mp4",
        ".aac": "audio/aac",
        ".ogg": "audio/ogg",
        ".opus": "audio/opus",
        ".flac": "audio/flac",
        ".mp4": "video/mp4",
        ".mov": "video/quicktime",
        ".mkv": "video/x-matroska",
        ".webm": "video/webm",
        ".avi": "video/x-msvideo",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
    }
    if ext in table:
        return table[ext]
    return f"{kind}/octet-stream"


class MediaVault:
    """Content-addressed physical disk vault + SQLite WAL metadata store."""

    def __init__(self, data_dir: Path | str | None = None) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve() if data_dir else _default_data_dir()
        self.media_dir = self.data_dir / "media_vault"
        self.thumbs_dir = self.data_dir / "thumbs"
        self.peaks_dir = self.data_dir / "peaks"
        self.exports_dir = self.data_dir / "exports"
        for d in (self.data_dir, self.media_dir, self.thumbs_dir, self.peaks_dir, self.exports_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.db_path = self.data_dir / "studio.db"
        self._lock = threading.RLock()
        self._closed = False
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS assets (
                    id TEXT PRIMARY KEY,
                    sha256 TEXT NOT NULL,
                    name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    original_path TEXT NOT NULL DEFAULT '',
                    vault_path TEXT NOT NULL,
                    mime_type TEXT NOT NULL DEFAULT '',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    duration REAL NOT NULL DEFAULT 0.0,
                    width INTEGER NOT NULL DEFAULT 0,
                    height INTEGER NOT NULL DEFAULT 0,
                    fps REAL NOT NULL DEFAULT 0.0,
                    sample_rate INTEGER NOT NULL DEFAULT 0,
                    channels INTEGER NOT NULL DEFAULT 0,
                    has_audio INTEGER NOT NULL DEFAULT 0,
                    has_video INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT 'upload',
                    thumbnail_path TEXT NOT NULL DEFAULT '',
                    peaks_path TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_assets_kind ON assets(kind);
                CREATE INDEX IF NOT EXISTS idx_assets_source ON assets(source);
                CREATE INDEX IF NOT EXISTS idx_assets_sha ON assets(sha256);

                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS save_points (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_save_points_project ON save_points(project_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS app_meta (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._migrate_assets_sha_unique_locked()
            self.conn.commit()

    def _migrate_assets_sha_unique_locked(self) -> None:
        """Drop legacy UNIQUE constraint on assets.sha256 so distinct takes can share vaulted files."""
        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='assets'"
        ).fetchone()
        if row is None or not row["sql"]:
            return
        ddl = str(row["sql"])
        if not re.search(r"sha256\s+TEXT\s+UNIQUE", ddl, re.IGNORECASE):
            return
        self.conn.executescript(
            """
            CREATE TABLE assets_migrated (
                id TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL,
                name TEXT NOT NULL,
                kind TEXT NOT NULL,
                original_path TEXT NOT NULL DEFAULT '',
                vault_path TEXT NOT NULL,
                mime_type TEXT NOT NULL DEFAULT '',
                size_bytes INTEGER NOT NULL DEFAULT 0,
                duration REAL NOT NULL DEFAULT 0.0,
                width INTEGER NOT NULL DEFAULT 0,
                height INTEGER NOT NULL DEFAULT 0,
                fps REAL NOT NULL DEFAULT 0.0,
                sample_rate INTEGER NOT NULL DEFAULT 0,
                channels INTEGER NOT NULL DEFAULT 0,
                has_audio INTEGER NOT NULL DEFAULT 0,
                has_video INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'upload',
                thumbnail_path TEXT NOT NULL DEFAULT '',
                peaks_path TEXT NOT NULL DEFAULT '',
                tags_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            );
            INSERT INTO assets_migrated SELECT * FROM assets;
            DROP TABLE assets;
            ALTER TABLE assets_migrated RENAME TO assets;
            CREATE INDEX IF NOT EXISTS idx_assets_kind ON assets(kind);
            CREATE INDEX IF NOT EXISTS idx_assets_source ON assets(source);
            CREATE INDEX IF NOT EXISTS idx_assets_sha ON assets(sha256);
            """
        )

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self.conn.close()
            except Exception:
                pass

    def _row_to_asset(self, row: sqlite3.Row) -> MediaAsset:
        try:
            tags = json.loads(row["tags_json"] or "[]")
        except Exception:
            tags = []
        return MediaAsset(
            id=row["id"],
            sha256=row["sha256"],
            name=row["name"],
            kind=row["kind"],
            original_path=row["original_path"],
            vault_path=row["vault_path"],
            mime_type=row["mime_type"],
            size_bytes=int(row["size_bytes"]),
            duration=float(row["duration"]),
            width=int(row["width"]),
            height=int(row["height"]),
            fps=float(row["fps"]),
            sample_rate=int(row["sample_rate"]),
            channels=int(row["channels"]),
            has_audio=bool(row["has_audio"]),
            has_video=bool(row["has_video"]),
            source=row["source"],
            thumbnail_path=row["thumbnail_path"],
            peaks_path=row["peaks_path"],
            tags=[str(t) for t in tags],
            created_at=row["created_at"],
        )

    def _write_peaks_cache(self, sha256: str, peaks: list[float]) -> str:
        peaks_path = self.peaks_dir / f"{sha256}.json"
        tmp = peaks_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(peaks), encoding="utf-8")
        os.replace(tmp, peaks_path)
        return str(peaks_path)

    def _ensure_derived_caches(
        self,
        vault_path: Path,
        sha256: str,
        kind: str,
        has_audio: bool,
        has_video: bool,
        duration: float,
        precomputed_peaks: list[float] | None = None,
    ) -> tuple[str, str]:
        thumb_path_str = ""
        peaks_path_str = ""

        if has_video or kind in ("video", "image"):
            target_thumb = self.thumbs_dir / f"{sha256}.png"
            if target_thumb.is_file() and target_thumb.stat().st_size > 0:
                thumb_path_str = str(target_thumb)
            else:
                seek_t = min(0.5, max(0.0, duration * 0.15)) if duration > 0 else 0.0
                out = extract_thumbnail(vault_path, target_thumb, time_s=seek_t, width=320)
                if out and out.is_file():
                    thumb_path_str = str(out)

        if has_audio or kind == "audio":
            target_peaks = self.peaks_dir / f"{sha256}.json"
            if target_peaks.is_file() and target_peaks.stat().st_size > 0:
                peaks_path_str = str(target_peaks)
            else:
                peaks = precomputed_peaks
                if peaks is None:
                    try:
                        samples, _ = decode_audio_pcm(vault_path, target_sr=48000)
                        peaks = compute_waveform_peaks(samples, DEFAULT_PEAK_BINS)
                    except Exception:
                        peaks = [0.0] * DEFAULT_PEAK_BINS
                peaks_path_str = self._write_peaks_cache(sha256, peaks)

        return thumb_path_str, peaks_path_str

    def import_file(
        self,
        src_path: str | Path,
        source: str = "upload",
        tags: list[str] | None = None,
        display_name: str | None = None,
    ) -> MediaAsset:
        """Vault a media file on disk by SHA-256, probe it, cache thumb/peaks, and commit to SQLite."""
        src = Path(src_path).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Cannot import missing file: {src}")

        sha256 = _compute_sha256(src)
        ext = src.suffix.lower() or ".bin"
        vault_path = self.media_dir / f"{sha256}{ext}"

        with self._lock:
            existing = self.get_asset_by_sha256(sha256)
            if existing is not None:
                # Re-ensure physical copy exists if deleted externally
                existing_vp = Path(existing.vault_path)
                if not existing_vp.is_file():
                    tmp_copy = self.media_dir / f".{sha256}.{os.getpid()}.tmp"
                    shutil.copy2(src, tmp_copy)
                    os.replace(tmp_copy, existing_vp)

                merged_tags = list(dict.fromkeys([*existing.tags, *(tags or [])]))
                new_name = display_name.strip() if display_name and display_name.strip() else existing.name
                thumb_p, peaks_p = self._ensure_derived_caches(
                    existing_vp,
                    sha256,
                    existing.kind,
                    existing.has_audio,
                    existing.has_video,
                    existing.duration,
                )
                self.conn.execute(
                    """
                    UPDATE assets
                    SET name = ?, tags_json = ?, thumbnail_path = ?, peaks_path = ?
                    WHERE id = ?
                    """,
                    (
                        new_name,
                        json.dumps(merged_tags),
                        thumb_p or existing.thumbnail_path,
                        peaks_p or existing.peaks_path,
                        existing.id,
                    ),
                )
                self.conn.commit()
                updated = self.get_asset(existing.id)
                assert updated is not None
                return updated

        # Copy physically into vault (atomic temp file -> replace)
        if not vault_path.is_file():
            fd, tmp_name = tempfile.mkstemp(prefix=f".{sha256}_", suffix=".tmp", dir=str(self.media_dir))
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                shutil.copy2(src, tmp_path)
                os.replace(tmp_path, vault_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

        meta = probe_media(vault_path)
        kind = str(meta["kind"])
        duration = float(meta["duration"])
        has_audio = bool(meta["has_audio"])
        has_video = bool(meta["has_video"])

        thumb_p, peaks_p = self._ensure_derived_caches(
            vault_path, sha256, kind, has_audio, has_video, duration
        )

        clean_name = (display_name.strip() if display_name and display_name.strip() else src.name)
        asset = MediaAsset(
            id=new_id("ast"),
            sha256=sha256,
            name=clean_name,
            kind=kind,
            original_path=str(src),
            vault_path=str(vault_path),
            mime_type=_guess_mime(vault_path, kind),
            size_bytes=int(vault_path.stat().st_size),
            duration=duration,
            width=int(meta["width"]),
            height=int(meta["height"]),
            fps=float(meta["fps"]),
            sample_rate=int(meta["sample_rate"]),
            channels=int(meta["channels"]),
            has_audio=has_audio,
            has_video=has_video,
            source=source,
            thumbnail_path=thumb_p,
            peaks_path=peaks_p,
            tags=list(dict.fromkeys([str(t) for t in (tags or []) if str(t).strip()])),
            created_at=utc_now_iso(),
        )

        with self._lock:
            # Handle race condition if another thread vaulted same sha256 simultaneously
            race = self.get_asset_by_sha256(sha256)
            if race is not None:
                return race
            self._insert_asset_locked(asset)
            self.conn.commit()
        return asset

    def import_audio_array(
        self,
        samples: np.ndarray,
        sr: int = 48000,
        name: str = "Recording",
        source: str = "recording",
        tags: list[str] | None = None,
        allow_duplicate_name: bool = True,
    ) -> MediaAsset:
        """Write stereo float32 PCM samples as a 24-bit WAV into the vault and register it.

        When identical PCM bytes already exist in the vault:
        - Never silently overwrites an earlier take's `name`.
        - For distinct take/synth/vehicle/scene sources with a new name (when
          `allow_duplicate_name=True`), creates a distinct `MediaAsset` row pointing
          to the same physical vaulted WAV & peaks cache (refcounted on delete).
        """
        arr = np.asarray(samples, dtype=np.float32)
        if arr.ndim == 1:
            arr = np.repeat(arr[:, None], 2, axis=1)
        elif arr.ndim == 2 and arr.shape[1] == 1:
            arr = np.repeat(arr, 2, axis=1)
        elif arr.ndim == 2 and arr.shape[1] > 2:
            arr = arr[:, :2]
        arr = np.ascontiguousarray(np.clip(arr, -1.0, 1.0), dtype=np.float32)

        safe_name = name.strip() or "Recording"
        if not safe_name.lower().endswith(".wav"):
            display_name = f"{safe_name}.wav"
        else:
            display_name = safe_name

        fd, tmp_name = tempfile.mkstemp(prefix=".vtx_pcm_", suffix=".wav", dir=str(self.media_dir))
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            sf.write(str(tmp_path), arr, int(sr), subtype="PCM_24", format="WAV")
            sha256 = _compute_sha256(tmp_path)
            vault_path = self.media_dir / f"{sha256}.wav"

            with self._lock:
                existing_rows = self.conn.execute(
                    "SELECT * FROM assets WHERE sha256 = ? ORDER BY created_at ASC",
                    (sha256,),
                ).fetchall()
                existing_assets = [self._row_to_asset(r) for r in existing_rows]

                if existing_assets:
                    # Ensure physical vaulted file is intact on disk
                    if not vault_path.is_file():
                        os.replace(tmp_path, vault_path)
                    else:
                        tmp_path.unlink(missing_ok=True)

                    # Exact match on both SHA-256 and name -> merge tags and return existing
                    same_name = next((a for a in existing_assets if a.name == display_name), None)
                    if same_name is not None:
                        merged_tags = list(dict.fromkeys([*same_name.tags, *(tags or [])]))
                        if merged_tags != same_name.tags:
                            self.conn.execute(
                                "UPDATE assets SET tags_json = ? WHERE id = ?",
                                (json.dumps(merged_tags), same_name.id),
                            )
                            self.conn.commit()
                        updated = self.get_asset(same_name.id)
                        assert updated is not None
                        return updated

                    # Distinct take/synth/vehicle/scene with different name -> new row sharing physical file
                    if allow_duplicate_name and source in DISTINCT_TAKE_SOURCES:
                        base = existing_assets[0]
                        peaks_path = base.peaks_path
                        if not peaks_path or not Path(peaks_path).is_file():
                            peaks = compute_waveform_peaks(arr, DEFAULT_PEAK_BINS)
                            peaks_path = self._write_peaks_cache(sha256, peaks)
                        duration = round(float(arr.shape[0]) / float(sr), 6) if sr > 0 else base.duration
                        distinct_asset = MediaAsset(
                            id=new_id("ast"),
                            sha256=sha256,
                            name=display_name,
                            kind="audio",
                            original_path="",
                            vault_path=str(vault_path),
                            mime_type="audio/wav",
                            size_bytes=int(vault_path.stat().st_size),
                            duration=duration,
                            width=0,
                            height=0,
                            fps=0.0,
                            sample_rate=int(sr),
                            channels=int(arr.shape[1]) if arr.ndim == 2 else 2,
                            has_audio=True,
                            has_video=False,
                            source=source,
                            thumbnail_path="",
                            peaks_path=peaks_path,
                            tags=list(dict.fromkeys([str(t) for t in (tags or []) if str(t).strip()])),
                            created_at=utc_now_iso(),
                        )
                        self._insert_asset_locked(distinct_asset)
                        self.conn.commit()
                        return distinct_asset

                    # Deduplicate without clobbering existing asset's name
                    first = existing_assets[0]
                    merged_tags = list(dict.fromkeys([*first.tags, *(tags or [])]))
                    if merged_tags != first.tags:
                        self.conn.execute(
                            "UPDATE assets SET tags_json = ? WHERE id = ?",
                            (json.dumps(merged_tags), first.id),
                        )
                        self.conn.commit()
                    updated = self.get_asset(first.id)
                    assert updated is not None
                    return updated

            if not vault_path.is_file():
                os.replace(tmp_path, vault_path)
            else:
                tmp_path.unlink(missing_ok=True)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        peaks = compute_waveform_peaks(arr, DEFAULT_PEAK_BINS)
        peaks_path = self._write_peaks_cache(sha256, peaks)
        duration = round(float(arr.shape[0]) / float(sr), 6) if sr > 0 else 0.0

        asset = MediaAsset(
            id=new_id("ast"),
            sha256=sha256,
            name=display_name,
            kind="audio",
            original_path="",
            vault_path=str(vault_path),
            mime_type="audio/wav",
            size_bytes=int(vault_path.stat().st_size),
            duration=duration,
            width=0,
            height=0,
            fps=0.0,
            sample_rate=int(sr),
            channels=int(arr.shape[1]) if arr.ndim == 2 else 2,
            has_audio=True,
            has_video=False,
            source=source,
            thumbnail_path="",
            peaks_path=peaks_path,
            tags=list(dict.fromkeys([str(t) for t in (tags or []) if str(t).strip()])),
            created_at=utc_now_iso(),
        )

        with self._lock:
            if not (allow_duplicate_name and source in DISTINCT_TAKE_SOURCES):
                race = self.get_asset_by_sha256(sha256)
                if race is not None:
                    return race
            self._insert_asset_locked(asset)
            self.conn.commit()
        return asset

    def _insert_asset_locked(self, asset: MediaAsset) -> None:
        self.conn.execute(
            """
            INSERT INTO assets (
                id, sha256, name, kind, original_path, vault_path, mime_type,
                size_bytes, duration, width, height, fps, sample_rate, channels,
                has_audio, has_video, source, thumbnail_path, peaks_path, tags_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                asset.id,
                asset.sha256,
                asset.name,
                asset.kind,
                asset.original_path,
                asset.vault_path,
                asset.mime_type,
                asset.size_bytes,
                asset.duration,
                asset.width,
                asset.height,
                asset.fps,
                asset.sample_rate,
                asset.channels,
                int(asset.has_audio),
                int(asset.has_video),
                asset.source,
                asset.thumbnail_path,
                asset.peaks_path,
                json.dumps(asset.tags),
                asset.created_at,
            ),
        )

    def get_asset(self, asset_id: str) -> MediaAsset | None:
        if not asset_id or self._closed:
            return None
        with self._lock:
            if self._closed:
                return None
            row = self.conn.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()
            return self._row_to_asset(row) if row is not None else None

    def get_asset_by_sha256(self, sha256: str) -> MediaAsset | None:
        if not sha256 or self._closed:
            return None
        with self._lock:
            if self._closed:
                return None
            row = self.conn.execute("SELECT * FROM assets WHERE sha256 = ?", (sha256,)).fetchone()
            return self._row_to_asset(row) if row is not None else None

    def list_assets(
        self,
        kind: str | None = None,
        source: str | None = None,
        search: str = "",
    ) -> list[MediaAsset]:
        if self._closed:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if source:
            clauses.append("source = ?")
            params.append(source)
        if search and search.strip():
            like = f"%{search.strip()}%"
            clauses.append("(name LIKE ? OR tags_json LIKE ? OR source LIKE ?)")
            params.extend([like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM assets {where} ORDER BY created_at DESC"
        with self._lock:
            if self._closed:
                return []
            rows = self.conn.execute(sql, params).fetchall()
            return [self._row_to_asset(r) for r in rows]

    def update_asset(
        self,
        asset_id: str,
        name: str | None = None,
        tags: list[str] | None = None,
        source: str | None = None,
    ) -> MediaAsset | None:
        with self._lock:
            if self._closed:
                return None
            existing = self.get_asset(asset_id)
            if existing is None:
                return None
            new_name = name.strip() if name is not None and name.strip() else existing.name
            new_tags = [str(t) for t in tags] if tags is not None else existing.tags
            new_source = source if source is not None else existing.source
            self.conn.execute(
                "UPDATE assets SET name = ?, tags_json = ?, source = ? WHERE id = ?",
                (new_name, json.dumps(new_tags), new_source, asset_id),
            )
            self.conn.commit()
            return self.get_asset(asset_id)

    def get_sha256_refcount(self, sha256: str) -> int:
        if not sha256 or self._closed:
            return 0
        with self._lock:
            if self._closed:
                return 0
            row = self.conn.execute(
                "SELECT COUNT(*) FROM assets WHERE sha256 = ?", (sha256,)
            ).fetchone()
            return int(row[0]) if row is not None else 0

    def delete_asset(self, asset_id: str, remove_file: bool = True) -> bool:
        """Explicit user-requested deletion of an asset; unlinks physical files only when refcount == 0."""
        with self._lock:
            if self._closed:
                return False
            asset = self.get_asset(asset_id)
            if asset is None:
                return False
            self.conn.execute("DELETE FROM assets WHERE id = ?", (asset_id,))
            self.conn.commit()

            files_to_unlink: list[str] = []
            if remove_file:
                for col, p_str in (
                    ("vault_path", asset.vault_path),
                    ("thumbnail_path", asset.thumbnail_path),
                    ("peaks_path", asset.peaks_path),
                ):
                    if not p_str:
                        continue
                    rem = self.conn.execute(
                        f"SELECT COUNT(*) FROM assets WHERE {col} = ?", (p_str,)
                    ).fetchone()
                    if rem is None or int(rem[0]) == 0:
                        files_to_unlink.append(p_str)

        for p_str in files_to_unlink:
            try:
                Path(p_str).unlink(missing_ok=True)
            except OSError:
                pass
        return True

    def get_peaks(self, asset_id: str, bins: int = DEFAULT_PEAK_BINS) -> list[float]:
        """Return cached waveform peak bins for an audio/video asset."""
        asset = self.get_asset(asset_id)
        if asset is None:
            return []
        peaks: list[float] = []
        if asset.peaks_path and Path(asset.peaks_path).is_file():
            try:
                peaks = json.loads(Path(asset.peaks_path).read_text(encoding="utf-8"))
            except Exception:
                peaks = []
        if not peaks and (asset.has_audio or asset.kind == "audio") and Path(asset.vault_path).is_file():
            try:
                samples, _ = decode_audio_pcm(asset.vault_path, target_sr=48000)
                peaks = compute_waveform_peaks(samples, DEFAULT_PEAK_BINS)
                peaks_path = self._write_peaks_cache(asset.sha256, peaks)
                with self._lock:
                    self.conn.execute(
                        "UPDATE assets SET peaks_path = ? WHERE id = ?",
                        (peaks_path, asset.id),
                    )
                    self.conn.commit()
            except Exception:
                peaks = [0.0] * DEFAULT_PEAK_BINS
        if not peaks:
            return []
        if bins > 0 and len(peaks) != bins:
            x_old = np.linspace(0.0, 1.0, len(peaks))
            x_new = np.linspace(0.0, 1.0, bins)
            arr = np.interp(x_new, x_old, np.asarray(peaks, dtype=np.float32))
            return [round(float(v), 4) for v in arr]
        return [float(v) for v in peaks]


class ProjectStore:
    """SQLite-backed project persistence, save-point snapshots, and app metadata store."""

    def __init__(self, vault: MediaVault) -> None:
        self.vault = vault
        self.conn = vault.conn
        self._lock = vault._lock

    def save_project(self, project: ProjectState) -> None:
        if self.vault._closed:
            return
        now = utc_now_iso()
        project.updated_at = now
        payload = json.dumps(project.to_dict(), ensure_ascii=False)
        with self._lock:
            if self.vault._closed:
                return
            existing = self.conn.execute(
                "SELECT created_at FROM projects WHERE id = ?", (project.id,)
            ).fetchone()
            created_at = existing["created_at"] if existing else now
            self.conn.execute(
                """
                INSERT INTO projects (id, name, data_json, updated_at, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    data_json = excluded.data_json,
                    updated_at = excluded.updated_at
                """,
                (project.id, project.name, payload, now, created_at),
            )
            self._set_meta_locked("last_project_id", project.id, now)
            self._set_meta_locked("active_tab", project.active_tab, now)
            if project.radio.linked_folders:
                self._set_meta_locked("linked_folders", project.radio.linked_folders, now)
            self.conn.commit()

    def load_project(self, project_id: str) -> ProjectState | None:
        if not project_id or self.vault._closed:
            return None
        with self._lock:
            if self.vault._closed:
                return None
            row = self.conn.execute(
                "SELECT data_json FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
        if row is None:
            return None
        data = json.loads(row["data_json"])
        return ProjectState.from_dict(data)

    def list_projects(self) -> list[dict[str, Any]]:
        if self.vault._closed:
            return []
        with self._lock:
            if self.vault._closed:
                return []
            rows = self.conn.execute(
                "SELECT id, name, updated_at, created_at FROM projects ORDER BY updated_at DESC"
            ).fetchall()
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "updated_at": r["updated_at"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def delete_project(self, project_id: str) -> bool:
        if self.vault._closed:
            return False
        with self._lock:
            if self.vault._closed:
                return False
            cur = self.conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            self.conn.execute("DELETE FROM save_points WHERE project_id = ?", (project_id,))
            self.conn.commit()
            return cur.rowcount > 0

    def get_last_project_id(self) -> str | None:
        if self.vault._closed:
            return None
        val = self.get_meta("last_project_id")
        if isinstance(val, str) and val:
            return val
        projects = self.list_projects()
        return projects[0]["id"] if projects else None

    def create_save_point(
        self, project: ProjectState, label: str = "Save Point"
    ) -> dict[str, Any]:
        sp_id = new_id("sp")
        now = utc_now_iso()
        if self.vault._closed:
            return {
                "id": sp_id,
                "project_id": project.id,
                "label": label.strip() or "Save Point",
                "created_at": now,
            }
        payload = json.dumps(project.to_dict(), ensure_ascii=False)
        with self._lock:
            if self.vault._closed:
                return {
                    "id": sp_id,
                    "project_id": project.id,
                    "label": label.strip() or "Save Point",
                    "created_at": now,
                }
            self.conn.execute(
                """
                INSERT INTO save_points (id, project_id, label, data_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (sp_id, project.id, label.strip() or "Save Point", payload, now),
            )
            self.conn.commit()
        return {
            "id": sp_id,
            "project_id": project.id,
            "label": label.strip() or "Save Point",
            "created_at": now,
        }

    def list_save_points(self, project_id: str) -> list[dict[str, Any]]:
        if self.vault._closed:
            return []
        with self._lock:
            if self.vault._closed:
                return []
            rows = self.conn.execute(
                """
                SELECT id, project_id, label, created_at
                FROM save_points
                WHERE project_id = ?
                ORDER BY created_at DESC
                """,
                (project_id,),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "project_id": r["project_id"],
                "label": r["label"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def load_save_point(self, save_point_id: str) -> ProjectState | None:
        if self.vault._closed:
            return None
        with self._lock:
            if self.vault._closed:
                return None
            row = self.conn.execute(
                "SELECT data_json FROM save_points WHERE id = ?", (save_point_id,)
            ).fetchone()
        if row is None:
            return None
        return ProjectState.from_dict(json.loads(row["data_json"]))

    def _set_meta_locked(self, key: str, value: Any, now: str | None = None) -> None:
        if self.vault._closed:
            return
        ts = now or utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO app_meta (key, value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            (key, json.dumps(value, ensure_ascii=False), ts),
        )

    def set_meta(self, key: str, value: Any) -> None:
        if self.vault._closed:
            return
        with self._lock:
            if self.vault._closed:
                return
            self._set_meta_locked(key, value)
            self.conn.commit()

    def get_meta(self, key: str, default: Any = None) -> Any:
        if self.vault._closed:
            return default
        with self._lock:
            if self.vault._closed:
                return default
            row = self.conn.execute(
                "SELECT value_json FROM app_meta WHERE key = ?", (key,)
            ).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value_json"])
        except Exception:
            return default


__all__ = [
    "DEFAULT_PEAK_BINS",
    "DISTINCT_TAKE_SOURCES",
    "MediaVault",
    "ProjectStore",
    "compute_waveform_peaks",
]
