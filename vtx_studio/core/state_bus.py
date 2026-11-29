"""Centralized StudioStore state bus with 80-step gesture-coalesced Undo/Redo and auto-persistence."""

from __future__ import annotations

import copy
import inspect
import logging
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

import numpy as np

from .models import (
    AudioReactiveConfig,
    Clip,
    Keyframe,
    MasterMixState,
    MediaAsset,
    ProjectState,
    RadioState,
    StripState,
    TitleOverlay,
    Track,
    VideoGrade,
    VideoTransform,
    create_default_project,
    import_legacy_json,
    new_id,
)
from .vault import MediaVault, ProjectStore

_logger = logging.getLogger("vtx_studio.store")

UNDO_COALESCE_WINDOW_S: float = 0.65

VALID_EVENTS = (
    "project_loaded",
    "project_changed",
    "vault_changed",
    "selection_changed",
    "tab_changed",
    "transport_changed",
    "radio_changed",
    "mix_changed",
    "meters_updated",
    "toast",
)

TRACK_PALETTE_VIDEO = ("#38d9c0", "#5aa9ff", "#60e6a8", "#7cc6fe")
TRACK_PALETTE_AUDIO = ("#f0a830", "#4fd18b", "#d084ff", "#ff8a65", "#ffd54f")


class UndoStack:
    """Bounded deep-copy snapshot stack with time-windowed gesture coalescing."""

    def __init__(
        self,
        max_steps: int = 80,
        coalesce_window_s: float = UNDO_COALESCE_WINDOW_S,
    ) -> None:
        self.max_steps = max(1, int(max_steps))
        self.coalesce_window_s = max(0.0, float(coalesce_window_s))
        self._undo: list[tuple[str, dict[str, Any]]] = []
        self._redo: list[tuple[str, dict[str, Any]]] = []
        self._last_undo_key: str | None = None
        self._last_undo_time: float = 0.0

    def push(
        self,
        snapshot: dict[str, Any],
        reason: str = "",
        undo_key: str | None = None,
        now: float | None = None,
    ) -> bool:
        """Push a pre-mutation snapshot, coalescing continuous gestures with the same `undo_key`.

        Returns True if a new undo entry was pushed, or False if coalesced into the
        existing top entry (preserving the pre-gesture snapshot).
        """
        ts = time.monotonic() if now is None else float(now)
        if (
            undo_key is not None
            and self._undo
            and self._last_undo_key == undo_key
            and (ts - self._last_undo_time) <= self.coalesce_window_s
        ):
            # Keep the pre-gesture snapshot on top so one Ctrl+Z reverts the entire gesture
            if reason:
                self._undo[-1] = (reason, self._undo[-1][1])
            self._last_undo_time = ts
            self._redo.clear()
            return False

        self._undo.append((reason, copy.deepcopy(snapshot)))
        if len(self._undo) > self.max_steps:
            self._undo.pop(0)
        self._redo.clear()
        self._last_undo_key = undo_key
        self._last_undo_time = ts
        return True

    def break_coalesce(self) -> None:
        """Force the next push to create a fresh undo step even if `undo_key` matches."""
        self._last_undo_key = None
        self._last_undo_time = 0.0

    def can_undo(self) -> bool:
        return bool(self._undo)

    def can_redo(self) -> bool:
        return bool(self._redo)

    def depth(self) -> int:
        return len(self._undo)

    def undo_label(self) -> str:
        return self._undo[-1][0] if self._undo else ""

    def redo_label(self) -> str:
        return self._redo[-1][0] if self._redo else ""

    def undo(self, current_snapshot: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
        if not self._undo:
            return None
        reason, prev = self._undo.pop()
        self._redo.append((reason, copy.deepcopy(current_snapshot)))
        if len(self._redo) > self.max_steps:
            self._redo.pop(0)
        self._last_undo_key = None
        self._last_undo_time = 0.0
        return reason, copy.deepcopy(prev)

    def redo(self, current_snapshot: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
        if not self._redo:
            return None
        reason, nxt = self._redo.pop()
        self._undo.append((reason, copy.deepcopy(current_snapshot)))
        if len(self._undo) > self.max_steps:
            self._undo.pop(0)
        self._last_undo_key = None
        self._last_undo_time = 0.0
        return reason, copy.deepcopy(nxt)

    def clear(self) -> None:
        self._undo.clear()
        self._redo.clear()
        self._last_undo_key = None
        self._last_undo_time = 0.0


class StudioStore:
    """Single source of truth for VTX Producer Studio with persistent SQLite backing."""

    def __init__(
        self,
        data_dir: Path | str | None = None,
        vault: MediaVault | None = None,
        project_store: ProjectStore | None = None,
        max_undo: int = 80,
    ) -> None:
        self.vault = vault if vault is not None else MediaVault(data_dir=data_dir)
        self.project_store = (
            project_store if project_store is not None else ProjectStore(self.vault)
        )
        self.undo_stack = UndoStack(max_steps=max_undo)
        self._subscribers: dict[str, list[Callable[..., Any]]] = defaultdict(list)
        self._lock = threading.RLock()
        self._debounce_timer: threading.Timer | None = None
        self._dirty = False
        self._closed = False

        # Restore last project automatically so restarts NEVER lose work
        loaded: ProjectState | None = None
        last_id = self.project_store.get_last_project_id()
        if last_id:
            loaded = self.project_store.load_project(last_id)
        if loaded is None:
            loaded = create_default_project()
            saved_folders = self.project_store.get_meta("linked_folders", [])
            if isinstance(saved_folders, list) and saved_folders:
                loaded.radio.linked_folders = [str(f) for f in saved_folders]
            self.project_store.save_project(loaded)

        self.project: ProjectState = loaded
        self._last_snapshot: dict[str, Any] = self.project.to_dict()

    # ------------------------------------------------------------------
    # Observer Event Bus
    # ------------------------------------------------------------------
    def subscribe(self, event: str, fn: Callable[..., Any]) -> Callable[[], None]:
        """Subscribe `fn` to a studio event. Returns an unsubscribe callable."""
        with self._lock:
            if fn not in self._subscribers[event]:
                self._subscribers[event].append(fn)

        def _unsub() -> None:
            self.unsubscribe(event, fn)

        return _unsub

    def unsubscribe(self, event: str, fn: Callable[..., Any]) -> None:
        with self._lock:
            lst = self._subscribers.get(event)
            if lst and fn in lst:
                lst.remove(fn)

    def emit(self, event: str, payload: Any = None) -> None:
        with self._lock:
            if self._closed:
                return
            callbacks = list(self._subscribers.get(event, ()))
        for fn in callbacks:
            try:
                sig_known = True
                takes_payload = True
                try:
                    sig = inspect.signature(fn)
                    pos_params = [
                        p
                        for p in sig.parameters.values()
                        if p.kind
                        in (
                            inspect.Parameter.POSITIONAL_ONLY,
                            inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        )
                    ]
                    has_varargs = any(
                        p.kind == inspect.Parameter.VAR_POSITIONAL
                        for p in sig.parameters.values()
                    )
                    takes_payload = has_varargs or len(pos_params) >= 1
                except (ValueError, TypeError):
                    sig_known = False

                if takes_payload:
                    try:
                        fn(payload)
                    except TypeError:
                        if not sig_known:
                            fn()
                        else:
                            raise
                else:
                    fn()
            except Exception:
                _logger.exception("StudioStore subscriber %r raised on event %r", fn, event)

    def notify_toast(self, message: str, level: str = "info") -> None:
        self.emit("toast", {"message": str(message), "level": str(level)})

    # ------------------------------------------------------------------
    # Persistence & Commit
    # ------------------------------------------------------------------
    def _schedule_save(self, delay_s: float = 0.25) -> None:
        with self._lock:
            if self._closed:
                return
            self._dirty = True
            if self._debounce_timer is not None:
                self._debounce_timer.cancel()
            timer = threading.Timer(delay_s, self.flush)
            timer.daemon = True
            self._debounce_timer = timer
            timer.start()

    def flush(self) -> None:
        """Immediately write any pending debounced state to SQLite."""
        with self._lock:
            if self._debounce_timer is not None:
                self._debounce_timer.cancel()
                self._debounce_timer = None
            if self._dirty and not self._closed:
                self.project_store.save_project(self.project)
                self._dirty = False

    def close(self) -> None:
        """Flush all pending state and close database cleanly."""
        with self._lock:
            if self._closed:
                return
            if self._debounce_timer is not None:
                self._debounce_timer.cancel()
                self._debounce_timer = None
            try:
                self.project_store.save_project(self.project)
            except Exception:
                pass
            self._dirty = False
            self._closed = True
            self._subscribers.clear()
            self.vault.close()

    def begin_mutation(self) -> dict[str, Any]:
        """Return the current pre-mutation snapshot (synced with `_last_snapshot`)."""
        with self._lock:
            return copy.deepcopy(self._last_snapshot)

    def commit(
        self,
        reason: str = "",
        push_undo: bool = True,
        events: tuple[str, ...] | list[str] | None = None,
        immediate: bool = True,
        undo_key: str | None = None,
        emit_events: tuple[str, ...] | list[str] | None = None,
    ) -> None:
        """Persist current `project` state, push gesture-coalesced undo snapshot, and emit events.

        Both `events` and `emit_events` are accepted for compatibility; `emit_events`
        takes precedence if supplied. When `push_undo=True` and `undo_key` matches the
        previous undo push within `0.65 s`, the pre-gesture snapshot on top of the
        `UndoStack` is preserved so a single Undo reverts the entire drag/edit gesture.
        """
        resolved_events = (
            emit_events
            if emit_events is not None
            else (events if events is not None else ("project_changed",))
        )
        with self._lock:
            if self._closed:
                return
            new_snap = self.project.to_dict()
            if push_undo and new_snap != self._last_snapshot:
                self.undo_stack.push(
                    self._last_snapshot,
                    reason=reason,
                    undo_key=undo_key,
                )
            self._last_snapshot = new_snap
            if immediate:
                if self._debounce_timer is not None:
                    self._debounce_timer.cancel()
                    self._debounce_timer = None
                self.project_store.save_project(self.project)
                self._dirty = False
            else:
                self._schedule_save()

        for ev in resolved_events:
            self.emit(ev, {"reason": reason, "project": self.project})

    # ------------------------------------------------------------------
    # Undo / Redo
    # ------------------------------------------------------------------
    def undo(self) -> bool:
        with self._lock:
            res = self.undo_stack.undo(self.project.to_dict())
            if res is None:
                return False
            reason, prev_dict = res
            self.project = ProjectState.from_dict(prev_dict)
            self._last_snapshot = self.project.to_dict()
            self.project_store.save_project(self.project)
            self._dirty = False
        self.emit("project_changed", {"reason": f"undo:{reason}", "project": self.project})
        self.emit("mix_changed", {"project": self.project})
        self.emit("radio_changed", {"radio": self.project.radio})
        self.emit(
            "transport_changed",
            {"playhead_s": self.project.playhead_s, "source": "undo"},
        )
        self.emit("selection_changed", self._selection_payload())
        return True

    def redo(self) -> bool:
        with self._lock:
            res = self.undo_stack.redo(self.project.to_dict())
            if res is None:
                return False
            reason, nxt_dict = res
            self.project = ProjectState.from_dict(nxt_dict)
            self._last_snapshot = self.project.to_dict()
            self.project_store.save_project(self.project)
            self._dirty = False
        self.emit("project_changed", {"reason": f"redo:{reason}", "project": self.project})
        self.emit("mix_changed", {"project": self.project})
        self.emit("radio_changed", {"radio": self.project.radio})
        self.emit(
            "transport_changed",
            {"playhead_s": self.project.playhead_s, "source": "redo"},
        )
        self.emit("selection_changed", self._selection_payload())
        return True

    # ------------------------------------------------------------------
    # Lookups
    # ------------------------------------------------------------------
    def get_track(self, track_id: str) -> Track | None:
        for t in self.project.tracks:
            if t.id == track_id:
                return t
        return None

    def get_clip(self, clip_id: str) -> Clip | None:
        for c in self.project.clips:
            if c.id == clip_id:
                return c
        return None

    def get_title(self, title_id: str) -> TitleOverlay | None:
        for t in self.project.titles:
            if t.id == title_id:
                return t
        return None

    def get_strip(self, strip_id: str) -> StripState | None:
        return self.project.strips.get(strip_id)

    def _selection_payload(self) -> dict[str, str]:
        return {
            "clip_id": self.project.selected_clip_id,
            "track_id": self.project.selected_track_id,
            "asset_id": self.project.selected_asset_id,
        }

    # ------------------------------------------------------------------
    # Vault Helpers
    # ------------------------------------------------------------------
    def import_media_file(
        self,
        path: str | Path,
        source: str = "upload",
        tags: list[str] | None = None,
        display_name: str | None = None,
        add_to_radio: bool = False,
    ) -> MediaAsset:
        asset = self.vault.import_file(
            path, source=source, tags=tags, display_name=display_name
        )
        self.emit("vault_changed", {"action": "import", "asset": asset})
        if add_to_radio and (asset.kind == "audio" or asset.has_audio):
            if asset.id not in self.project.radio.playlist_asset_ids:
                self.project.radio.playlist_asset_ids.append(asset.id)
                self.commit(
                    "Add song to radio playlist",
                    push_undo=False,
                    events=("radio_changed", "project_changed"),
                )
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
        asset = self.vault.import_audio_array(
            samples,
            sr=sr,
            name=name,
            source=source,
            tags=tags,
            allow_duplicate_name=allow_duplicate_name,
        )
        self.emit("vault_changed", {"action": "import_audio", "asset": asset})
        return asset

    def get_asset_references(self, asset_id: str) -> dict[str, Any]:
        """Inspect all active project references to `asset_id` across timeline, radio, scenes, and takes."""
        clip_ids = [c.id for c in self.project.clips if c.asset_id == asset_id]
        in_radio = asset_id in self.project.radio.playlist_asset_ids
        scene_layer_ids: list[str] = []
        if isinstance(self.project.scene_state, dict):
            raw_layers = self.project.scene_state.get("layers")
            if isinstance(raw_layers, list):
                scene_layer_ids = [
                    str(layer.get("id", ""))
                    for layer in raw_layers
                    if isinstance(layer, dict) and layer.get("asset_id") == asset_id
                ]
        in_takes = asset_id in self.project.takes_asset_ids
        total = len(clip_ids) + (1 if in_radio else 0) + len(scene_layer_ids) + (1 if in_takes else 0)
        return {
            "clips": clip_ids,
            "radio": in_radio,
            "scene_layers": scene_layer_ids,
            "takes": in_takes,
            "total": total,
        }

    def delete_media_asset(self, asset_id: str) -> bool:
        """Delete asset from MediaVault and cascade-remove all project references cleanly."""
        deleted = self.vault.delete_asset(asset_id)
        if not deleted:
            return False

        removed_clip_ids = {c.id for c in self.project.clips if c.asset_id == asset_id}
        if removed_clip_ids:
            self.project.clips = [c for c in self.project.clips if c.asset_id != asset_id]

        if isinstance(self.project.scene_state, dict) and isinstance(
            self.project.scene_state.get("layers"), list
        ):
            self.project.scene_state["layers"] = [
                layer
                for layer in self.project.scene_state["layers"]
                if not (isinstance(layer, dict) and layer.get("asset_id") == asset_id)
            ]

        if asset_id in self.project.radio.playlist_asset_ids:
            cur_idx = self.project.radio.current_index
            removed_before = sum(
                1
                for idx, aid in enumerate(self.project.radio.playlist_asset_ids)
                if aid == asset_id and idx < cur_idx
            )
            new_playlist = [
                aid for aid in self.project.radio.playlist_asset_ids if aid != asset_id
            ]
            self.project.radio.playlist_asset_ids = new_playlist
            if not new_playlist:
                self.project.radio.current_index = 0
                self.project.radio.position_s = 0.0
                self.project.radio.playing = False
            else:
                self.project.radio.current_index = max(
                    0, min(cur_idx - removed_before, len(new_playlist) - 1)
                )

        if asset_id in self.project.takes_asset_ids:
            self.project.takes_asset_ids = [
                aid for aid in self.project.takes_asset_ids if aid != asset_id
            ]

        if self.project.selected_clip_id and (
            self.project.selected_clip_id in removed_clip_ids
            or self.get_clip(self.project.selected_clip_id) is None
        ):
            self.project.selected_clip_id = ""

        if self.project.selected_asset_id == asset_id:
            self.project.selected_asset_id = ""

        self.commit(
            "Clean deleted asset references",
            push_undo=False,
            events=(),
            immediate=True,
        )
        self.emit("vault_changed", {"action": "delete", "asset_id": asset_id})
        self.emit(
            "project_changed",
            {"reason": "delete_media_asset", "project": self.project, "asset_id": asset_id},
        )
        self.emit("radio_changed", {"radio": self.project.radio, "asset_id": asset_id})
        self.emit("selection_changed", self._selection_payload())
        return True

    # ------------------------------------------------------------------
    # Track Mutations
    # ------------------------------------------------------------------
    def add_track(
        self,
        name: str | None = None,
        kind: str = "audio",
        color: str = "",
    ) -> Track:
        kind = "video" if kind == "video" else "audio"
        same_kind = [t for t in self.project.tracks if t.kind == kind]
        prefix = "V" if kind == "video" else "A"
        track_num = len(same_kind) + 1
        track_id = new_id(prefix.lower())
        palette = TRACK_PALETTE_VIDEO if kind == "video" else TRACK_PALETTE_AUDIO
        track = Track(
            id=track_id,
            name=name or f"{prefix}{track_num} {'Video' if kind == 'video' else 'Audio'}",
            kind=kind,
            index=len(self.project.tracks),
            color=color or palette[(track_num - 1) % len(palette)],
        )
        self.project.tracks.append(track)
        self.project.sync_track_strips(source="track")
        self.project.selected_track_id = track.id
        self.commit(
            f"Add track {track.name}",
            push_undo=True,
            events=("project_changed", "mix_changed", "selection_changed"),
        )
        return track

    def remove_track(self, track_id: str) -> bool:
        trk = self.get_track(track_id)
        if trk is None:
            return False
        self.project.tracks = [t for t in self.project.tracks if t.id != track_id]
        for idx, t in enumerate(self.project.tracks):
            t.index = idx
        self.project.clips = [c for c in self.project.clips if c.track_id != track_id]
        self.project.sync_track_strips(source="track")
        if self.project.selected_track_id == track_id:
            self.project.selected_track_id = (
                self.project.tracks[0].id if self.project.tracks else ""
            )
        if self.project.selected_clip_id and self.get_clip(self.project.selected_clip_id) is None:
            self.project.selected_clip_id = ""
        self.commit(
            f"Remove track {trk.name}",
            push_undo=True,
            events=("project_changed", "mix_changed", "selection_changed"),
        )
        return True

    def update_track(
        self,
        track_id: str,
        push_undo: bool = True,
        undo_key: str | None = None,
        **fields: Any,
    ) -> Track | None:
        trk = self.get_track(track_id)
        if trk is None:
            return None
        for k, v in fields.items():
            if hasattr(trk, k):
                setattr(trk, k, v)
        # Keep matching strip (audio or video) synchronized as single source of truth
        self.project.sync_track_strips(source="track")
        self.commit(
            f"Update track {trk.name}",
            push_undo=push_undo,
            events=("project_changed", "mix_changed"),
            undo_key=undo_key,
        )
        return trk

    # ------------------------------------------------------------------
    # Clip Mutations
    # ------------------------------------------------------------------
    def add_clip(
        self,
        track_id: str,
        asset_id: str,
        start_s: float = 0.0,
        duration_s: float | None = None,
        offset_s: float = 0.0,
        name: str | None = None,
        kind: str | None = None,
        **extra: Any,
    ) -> Clip:
        asset = self.vault.get_asset(asset_id) if asset_id else None
        trk = self.get_track(track_id)
        if trk is None:
            # Auto-pick compatible track if caller passed invalid/empty track_id
            wanted_kind = "video" if (asset and asset.kind in ("video", "image")) else "audio"
            compat = [t for t in self.project.tracks if t.kind == wanted_kind]
            trk = compat[0] if compat else self.add_track(kind=wanted_kind)
            track_id = trk.id

        resolved_kind = kind or (asset.kind if asset else trk.kind)
        resolved_dur = duration_s
        if resolved_dur is None:
            if asset and asset.duration > 0:
                resolved_dur = asset.duration
            else:
                resolved_dur = 5.0 if resolved_kind == "image" else 4.0
        resolved_name = name or (asset.name if asset else "Clip")
        clip_kwargs = dict(extra)
        if "grade" in clip_kwargs and isinstance(clip_kwargs["grade"], dict):
            clip_kwargs["grade"] = VideoGrade.from_dict(clip_kwargs["grade"])
        if "transform" in clip_kwargs and isinstance(clip_kwargs["transform"], dict):
            clip_kwargs["transform"] = VideoTransform.from_dict(clip_kwargs["transform"])
        if "keyframes" in clip_kwargs and isinstance(clip_kwargs["keyframes"], list):
            clip_kwargs["keyframes"] = [
                kf if isinstance(kf, Keyframe) else Keyframe.from_dict(kf)
                for kf in clip_kwargs["keyframes"]
            ]

        clip = Clip(
            id=clip_kwargs.pop("id", new_id("clp")),
            track_id=track_id,
            asset_id=asset_id,
            name=resolved_name,
            kind=resolved_kind,
            start_s=max(0.0, float(start_s)),
            duration_s=max(0.05, float(resolved_dur)),
            offset_s=max(0.0, float(offset_s)),
            color=clip_kwargs.pop("color", trk.color),
            **clip_kwargs,
        )
        self.project.clips.append(clip)
        self.project.selected_clip_id = clip.id
        self.project.selected_track_id = track_id
        self.commit(
            f"Add clip {clip.name}",
            push_undo=True,
            events=("project_changed", "selection_changed"),
        )
        return clip

    def move_clip(
        self,
        clip_id: str,
        start_s: float,
        track_id: str | None = None,
        push_undo: bool = True,
        undo_key: str | None = None,
    ) -> Clip | None:
        clip = self.get_clip(clip_id)
        if clip is None:
            return None
        trk = self.get_track(clip.track_id)
        if trk and trk.locked:
            return clip
        clip.start_s = max(0.0, float(start_s))
        if track_id is not None and track_id != clip.track_id:
            target = self.get_track(track_id)
            if target is not None and not target.locked:
                clip.track_id = target.id
        self.commit(f"Move clip {clip.name}", push_undo=push_undo, undo_key=undo_key)
        return clip

    def trim_clip(
        self,
        clip_id: str,
        start_s: float | None = None,
        duration_s: float | None = None,
        offset_s: float | None = None,
        push_undo: bool = True,
        undo_key: str | None = None,
    ) -> Clip | None:
        clip = self.get_clip(clip_id)
        if clip is None:
            return None
        trk = self.get_track(clip.track_id)
        if trk and trk.locked:
            return clip
        if start_s is not None:
            clip.start_s = max(0.0, float(start_s))
        if duration_s is not None:
            clip.duration_s = max(0.05, float(duration_s))
        if offset_s is not None:
            clip.offset_s = max(0.0, float(offset_s))
        self.commit(f"Trim clip {clip.name}", push_undo=push_undo, undo_key=undo_key)
        return clip

    def split_clip(
        self, clip_id: str, split_time_s: float
    ) -> tuple[Clip, Clip] | None:
        clip = self.get_clip(clip_id)
        if clip is None:
            return None
        trk = self.get_track(clip.track_id)
        if trk and trk.locked:
            return None
        rel = float(split_time_s) - clip.start_s
        if rel <= 0.05 or rel >= clip.duration_s - 0.05:
            return None

        orig_dur = clip.duration_s
        orig_offset = clip.offset_s
        orig_fade_out = clip.fade_out_s
        left_dur = rel
        right_dur = orig_dur - rel

        right_data = clip.to_dict()
        right_data["id"] = new_id("clp")
        right_data["start_s"] = clip.start_s + left_dur
        right_data["duration_s"] = right_dur
        if clip.reverse:
            # Reversed playback sweeps backwards from [offset + dur*speed -> offset]:
            # left plays later source half, right plays earlier source half.
            clip.offset_s = orig_offset + right_dur * clip.speed
            right_data["offset_s"] = orig_offset
        else:
            right_data["offset_s"] = orig_offset + left_dur * clip.speed
        right_data["fade_in_s"] = 0.0
        right_data["fade_out_s"] = min(orig_fade_out, right_dur)
        right_data["keyframes"] = [
            {**kf, "time_s": max(0.0, kf["time_s"] - left_dur)}
            for kf in right_data.get("keyframes", [])
            if kf["time_s"] >= left_dur
        ]

        clip.duration_s = left_dur
        clip.fade_out_s = 0.0
        clip.fade_in_s = min(clip.fade_in_s, left_dur)
        clip.keyframes = [kf for kf in clip.keyframes if kf.time_s <= left_dur]

        right_clip = Clip.from_dict(right_data)
        self.project.clips.append(right_clip)
        self.project.selected_clip_id = right_clip.id
        self.commit(
            f"Split clip {clip.name}",
            push_undo=True,
            events=("project_changed", "selection_changed"),
        )
        return clip, right_clip

    def duplicate_clip(
        self, clip_id: str, offset_gap_s: float = 0.0
    ) -> Clip | None:
        clip = self.get_clip(clip_id)
        if clip is None:
            return None
        dup_data = clip.to_dict()
        dup_data["id"] = new_id("clp")
        dup_data["start_s"] = clip.start_s + clip.duration_s + max(0.0, float(offset_gap_s))
        dup = Clip.from_dict(dup_data)
        self.project.clips.append(dup)
        self.project.selected_clip_id = dup.id
        self.commit(
            f"Duplicate clip {clip.name}",
            push_undo=True,
            events=("project_changed", "selection_changed"),
        )
        return dup

    def delete_clip(self, clip_id: str) -> bool:
        clip = self.get_clip(clip_id)
        if clip is None:
            return False
        trk = self.get_track(clip.track_id)
        if trk and trk.locked:
            return False
        self.project.clips = [c for c in self.project.clips if c.id != clip_id]
        if self.project.selected_clip_id == clip_id:
            self.project.selected_clip_id = ""
        self.commit(
            f"Delete clip {clip.name}",
            push_undo=True,
            events=("project_changed", "selection_changed"),
        )
        return True

    def update_clip(
        self,
        clip_id: str,
        push_undo: bool = True,
        undo_key: str | None = None,
        **fields: Any,
    ) -> Clip | None:
        clip = self.get_clip(clip_id)
        if clip is None:
            return None
        for k, v in fields.items():
            if k == "grade":
                if isinstance(v, VideoGrade):
                    clip.grade = v
                elif isinstance(v, dict):
                    for gk, gv in v.items():
                        if hasattr(clip.grade, gk):
                            setattr(clip.grade, gk, gv)
            elif k == "transform":
                if isinstance(v, VideoTransform):
                    clip.transform = v
                elif isinstance(v, dict):
                    for tk, tv in v.items():
                        if hasattr(clip.transform, tk):
                            setattr(clip.transform, tk, tv)
            elif k == "keyframes" and isinstance(v, list):
                clip.keyframes = [
                    kf if isinstance(kf, Keyframe) else Keyframe.from_dict(kf) for kf in v
                ]
            elif hasattr(clip, k):
                setattr(clip, k, v)
        self.commit(f"Update clip {clip.name}", push_undo=push_undo, undo_key=undo_key)
        return clip

    # ------------------------------------------------------------------
    # Mixer & Radio Mutations
    # ------------------------------------------------------------------
    def update_strip(
        self,
        strip_id: str,
        push_undo: bool = True,
        undo_key: str | None = None,
        **fields: Any,
    ) -> StripState | None:
        strip = self.project.strips.get(strip_id)
        if strip is None:
            trk = self.get_track(strip_id)
            if trk is None:
                return None
            self.project.sync_track_strips(source="track")
            strip = self.project.strips.get(strip_id)
            if strip is None:
                return None

        for k, v in fields.items():
            if hasattr(strip, k):
                setattr(strip, k, v)

        # Keep corresponding track (audio or video) in bidirectional sync, including name
        trk = self.get_track(strip_id)
        if trk is not None:
            if "name" in fields:
                trk.name = strip.name
            if "mute" in fields:
                trk.muted = strip.mute
            if "solo" in fields:
                trk.solo = strip.solo
            if "fader_db" in fields:
                trk.volume_db = strip.fader_db
            if "pan" in fields:
                trk.pan = strip.pan
        self.project.sync_track_strips(source="track")

        self.commit(
            f"Update strip {strip.name}",
            push_undo=push_undo,
            events=("mix_changed", "project_changed"),
            undo_key=undo_key,
        )
        return strip

    def update_master(
        self,
        push_undo: bool = True,
        undo_key: str | None = None,
        **fields: Any,
    ) -> MasterMixState:
        for k, v in fields.items():
            if hasattr(self.project.master, k):
                setattr(self.project.master, k, v)
        self.commit(
            "Update master mix",
            push_undo=push_undo,
            events=("mix_changed", "project_changed"),
            undo_key=undo_key,
        )
        return self.project.master

    def update_radio(
        self,
        push_undo: bool = True,
        params: dict[str, Any] | None = None,
        undo_key: str | None = None,
        **fields: Any,
    ) -> RadioState:
        for k, v in fields.items():
            if hasattr(self.project.radio, k):
                setattr(self.project.radio, k, v)
        if isinstance(params, dict):
            self.project.radio.params.update(params)
        self.commit(
            "Update radio state",
            push_undo=push_undo,
            events=("radio_changed", "project_changed"),
            undo_key=undo_key,
        )
        return self.project.radio

    # ------------------------------------------------------------------
    # Title Overlays, Audio Reactive, Vehicle & Scene Mutations
    # ------------------------------------------------------------------
    def add_title(
        self,
        text: str,
        subtitle: str = "",
        start_s: float = 0.0,
        duration_s: float = 5.0,
        **fields: Any,
    ) -> TitleOverlay:
        title = TitleOverlay(
            id=fields.pop("id", new_id("ttl")),
            text=text,
            subtitle=subtitle,
            start_s=max(0.0, float(start_s)),
            duration_s=max(0.1, float(duration_s)),
            **fields,
        )
        self.project.titles.append(title)
        self.commit(f"Add title {title.text}", push_undo=True)
        return title

    def update_title(
        self,
        title_id: str,
        push_undo: bool = True,
        undo_key: str | None = None,
        **fields: Any,
    ) -> TitleOverlay | None:
        title = self.get_title(title_id)
        if title is None:
            return None
        for k, v in fields.items():
            if hasattr(title, k):
                setattr(title, k, v)
        self.commit(f"Update title {title.text}", push_undo=push_undo, undo_key=undo_key)
        return title

    def delete_title(self, title_id: str) -> bool:
        title = self.get_title(title_id)
        if title is None:
            return False
        self.project.titles = [t for t in self.project.titles if t.id != title_id]
        self.commit(f"Delete title {title.text}", push_undo=True)
        return True

    def update_audio_reactive(
        self,
        push_undo: bool = True,
        undo_key: str | None = None,
        **fields: Any,
    ) -> AudioReactiveConfig:
        for k, v in fields.items():
            if hasattr(self.project.audio_reactive, k):
                setattr(self.project.audio_reactive, k, v)
        self.commit("Update audio reactive overlay", push_undo=push_undo, undo_key=undo_key)
        return self.project.audio_reactive

    def update_vehicle(
        self,
        push_undo: bool = True,
        undo_key: str | None = None,
        parts: dict[str, Any] | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        if not isinstance(self.project.vehicle_state, dict):
            self.project.vehicle_state = {}
        vs = self.project.vehicle_state
        for k, v in fields.items():
            vs[k] = v
        if isinstance(parts, dict):
            parts_map = vs.setdefault("parts", {})
            if isinstance(parts_map, dict):
                for pid, pval in parts.items():
                    if isinstance(pval, dict) and isinstance(parts_map.get(pid), dict):
                        parts_map[pid].update(pval)
                    else:
                        parts_map[pid] = copy.deepcopy(pval)
        events: tuple[str, ...] = ("project_changed",)
        if "cockpit_lp" in fields and "veh" in self.project.strips:
            self.project.strips["veh"].cockpit_lp = bool(fields["cockpit_lp"])
            events = ("project_changed", "mix_changed")
        self.commit(
            "Update vehicle synth",
            push_undo=push_undo,
            events=events,
            undo_key=undo_key,
        )
        return vs

    def update_scene(
        self,
        push_undo: bool = True,
        undo_key: str | None = None,
        layer_id: str | None = None,
        layer_fields: dict[str, Any] | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        if not isinstance(self.project.scene_state, dict):
            self.project.scene_state = {}
        sc = self.project.scene_state
        for k, v in fields.items():
            sc[k] = v
        if layer_id and isinstance(layer_fields, dict) and isinstance(sc.get("layers"), list):
            for layer in sc["layers"]:
                if isinstance(layer, dict) and layer.get("id") == layer_id:
                    layer.update(layer_fields)
                    break
        self.commit(
            "Update scene ambience",
            push_undo=push_undo,
            events=("project_changed",),
            undo_key=undo_key,
        )
        return sc

    def add_cue_marker(
        self, time_s: float, label: str = "Marker", color: str = "#f0a830"
    ) -> dict[str, Any]:
        marker = {
            "id": new_id("mrk"),
            "time_s": max(0.0, float(time_s)),
            "label": str(label),
            "color": str(color),
        }
        self.project.cue_markers.append(marker)
        self.project.cue_markers.sort(key=lambda m: float(m.get("time_s", 0.0)))
        self.commit(f"Add cue marker {label}", push_undo=True)
        return marker

    # ------------------------------------------------------------------
    # Project Lifecycle
    # ------------------------------------------------------------------
    def _emit_project_loaded(self, reason: str) -> None:
        self.emit("project_loaded", {"reason": reason, "project": self.project})
        self.emit("project_changed", {"reason": reason, "project": self.project})
        self.emit("mix_changed", {"project": self.project})
        self.emit("radio_changed", {"radio": self.project.radio})
        self.emit(
            "transport_changed",
            {"playhead_s": self.project.playhead_s, "source": reason},
        )
        self.emit("selection_changed", self._selection_payload())
        self.emit("tab_changed", {"tab": self.project.active_tab})

    def new_project(self, name: str = "Untitled VTX Studio") -> ProjectState:
        self.flush()
        proj = create_default_project(name=name)
        # Keep linked folders from app_meta so user never has to re-link folders.
        saved_folders = self.project_store.get_meta("linked_folders", [])
        if isinstance(saved_folders, list) and saved_folders:
            proj.radio.linked_folders = [str(f) for f in saved_folders]
        proj.sync_track_strips(source="track")
        self.project = proj
        self.undo_stack.clear()
        self._last_snapshot = self.project.to_dict()
        self.project_store.save_project(self.project)
        self._emit_project_loaded("new_project")
        return self.project

    def switch_project(self, project_id: str) -> ProjectState | None:
        self.flush()
        loaded = self.project_store.load_project(project_id)
        if loaded is None:
            return None
        loaded.sync_track_strips(source="track")
        self.project = loaded
        self.undo_stack.clear()
        self._last_snapshot = self.project.to_dict()
        self.project_store.save_project(self.project)
        self._emit_project_loaded("switch_project")
        return self.project

    def import_project_dict(self, data: dict[str, Any]) -> ProjectState:
        self.flush()
        imported = import_legacy_json(data)
        imported.sync_track_strips(source="track")
        self.project = imported
        self.undo_stack.clear()
        self._last_snapshot = self.project.to_dict()
        self.project_store.save_project(self.project)
        self._emit_project_loaded("import_project")
        return self.project

    def create_save_point(self, label: str = "Manual Save") -> dict[str, Any]:
        self.flush()
        sp = self.project_store.create_save_point(self.project, label=label)
        self.notify_toast(f"Save point created: {sp['label']}")
        return sp

    def restore_save_point(self, save_point_id: str) -> bool:
        restored = self.project_store.load_save_point(save_point_id)
        if restored is None:
            return False
        restored.sync_track_strips(source="track")
        self.undo_stack.push(self.project.to_dict(), reason="Before restore save point")
        self.project = restored
        self._last_snapshot = self.project.to_dict()
        self.project_store.save_project(self.project)
        self._emit_project_loaded("restore_save_point")
        return True

    # ------------------------------------------------------------------
    # Navigation, Selection & Transport
    # ------------------------------------------------------------------
    def set_active_tab(self, tab_id: str) -> None:
        if not tab_id or self.project.active_tab == tab_id:
            return
        self.project.active_tab = str(tab_id)
        self.commit(
            f"Switch tab to {tab_id}",
            push_undo=False,
            events=("tab_changed",),
            immediate=True,
        )

    def select_asset(self, asset_id: str) -> None:
        self.project.selected_asset_id = str(asset_id or "")
        self.commit(
            "Select asset",
            push_undo=False,
            events=("selection_changed",),
            immediate=True,
        )

    def select_clip(self, clip_id: str) -> None:
        self.project.selected_clip_id = str(clip_id or "")
        clip = self.get_clip(self.project.selected_clip_id)
        if clip is not None:
            self.project.selected_track_id = clip.track_id
            if clip.asset_id:
                self.project.selected_asset_id = clip.asset_id
        self.commit(
            "Select clip",
            push_undo=False,
            events=("selection_changed",),
            immediate=True,
        )

    def select_track(self, track_id: str) -> None:
        self.project.selected_track_id = str(track_id or "")
        self.commit(
            "Select track",
            push_undo=False,
            events=("selection_changed",),
            immediate=True,
        )

    def set_playhead(
        self,
        time_s: float,
        persist: bool = False,
        source: str = "ui",
    ) -> None:
        t = max(0.0, float(time_s))
        with self._lock:
            if self._closed:
                return
            self.project.playhead_s = t
            self._last_snapshot["playhead_s"] = t
            if persist:
                self._schedule_save()
        self.emit(
            "transport_changed",
            {"playhead_s": t, "source": str(source)},
        )


__all__ = [
    "StudioStore",
    "UNDO_COALESCE_WINDOW_S",
    "UndoStack",
    "VALID_EVENTS",
]
