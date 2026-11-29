"""Core JSON-serializable data models for VTX Producer Studio."""

from __future__ import annotations

import copy
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from .ffmpeg_utils import load_classic_data

VALID_ASSET_SOURCES = (
    "upload",
    "recording",
    "radio",
    "synth",
    "vehicle",
    "scene",
    "take",
    "testcard",
)

FIXED_STRIP_IDS: tuple[str, ...] = ("music", "veh", "sfx", "amb")
FIXED_STRIP_DEFAULTS: dict[str, tuple[str, bool]] = {
    "music": ("Music", True),
    "veh": ("Vehicle", False),
    "sfx": ("SFX and takes", False),
    "amb": ("Ambience", True),
}

DEFAULT_RADIO_PARAMS: dict[str, Any] = {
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


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str = "") -> str:
    raw = uuid.uuid4().hex[:12]
    return f"{prefix}_{raw}" if prefix else raw


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _safe_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    return bool(val)


@dataclass
class MediaAsset:
    id: str
    sha256: str
    name: str
    kind: str  # 'video' | 'audio' | 'image'
    original_path: str
    vault_path: str
    mime_type: str
    size_bytes: int
    duration: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    sample_rate: int = 0
    channels: int = 0
    has_audio: bool = False
    has_video: bool = False
    source: str = "upload"
    thumbnail_path: str = ""
    peaks_path: str = ""
    tags: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MediaAsset:
        return cls(
            id=str(data.get("id") or new_id("ast")),
            sha256=str(data.get("sha256", "")),
            name=str(data.get("name", "Untitled")),
            kind=str(data.get("kind", "audio")),
            original_path=str(data.get("original_path", "")),
            vault_path=str(data.get("vault_path", "")),
            mime_type=str(data.get("mime_type", "application/octet-stream")),
            size_bytes=_safe_int(data.get("size_bytes"), 0),
            duration=_safe_float(data.get("duration"), 0.0),
            width=_safe_int(data.get("width"), 0),
            height=_safe_int(data.get("height"), 0),
            fps=_safe_float(data.get("fps"), 0.0),
            sample_rate=_safe_int(data.get("sample_rate"), 0),
            channels=_safe_int(data.get("channels"), 0),
            has_audio=_safe_bool(data.get("has_audio"), False),
            has_video=_safe_bool(data.get("has_video"), False),
            source=str(data.get("source", "upload")),
            thumbnail_path=str(data.get("thumbnail_path", "")),
            peaks_path=str(data.get("peaks_path", "")),
            tags=[str(t) for t in (data.get("tags") or [])],
            created_at=str(data.get("created_at") or utc_now_iso()),
        )


@dataclass
class VideoGrade:
    look: str = "neutral"
    exposure: float = 0.0
    contrast: float = 0.0
    saturation: float = 0.0
    temperature: float = 0.0
    tint: float = 0.0
    highlights: float = 0.0
    shadows: float = 0.0
    vignette: float = 0.0
    sharpness: float = 0.0
    grain: float = 0.0
    bypass: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> VideoGrade:
        if not data:
            return cls()
        return cls(
            look=str(data.get("look", "neutral")),
            exposure=_safe_float(data.get("exposure"), 0.0),
            contrast=_safe_float(data.get("contrast"), 0.0),
            saturation=_safe_float(data.get("saturation"), 0.0),
            temperature=_safe_float(data.get("temperature"), 0.0),
            tint=_safe_float(data.get("tint"), 0.0),
            highlights=_safe_float(data.get("highlights"), 0.0),
            shadows=_safe_float(data.get("shadows"), 0.0),
            vignette=_safe_float(data.get("vignette"), 0.0),
            sharpness=_safe_float(data.get("sharpness"), 0.0),
            grain=_safe_float(data.get("grain"), 0.0),
            bypass=_safe_bool(data.get("bypass"), False),
        )


@dataclass
class VideoTransform:
    x: float = 0.0
    y: float = 0.0
    scale: float = 1.0
    rotation: float = 0.0
    opacity: float = 1.0
    flip_h: bool = False
    flip_v: bool = False
    crop_l: float = 0.0
    crop_r: float = 0.0
    crop_t: float = 0.0
    crop_b: float = 0.0
    blend_mode: str = "normal"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> VideoTransform:
        if not data:
            return cls()
        return cls(
            x=_safe_float(data.get("x"), 0.0),
            y=_safe_float(data.get("y"), 0.0),
            scale=_safe_float(data.get("scale"), 1.0),
            rotation=_safe_float(data.get("rotation"), 0.0),
            opacity=_safe_float(data.get("opacity"), 1.0),
            flip_h=_safe_bool(data.get("flip_h"), False),
            flip_v=_safe_bool(data.get("flip_v"), False),
            crop_l=_safe_float(data.get("crop_l"), 0.0),
            crop_r=_safe_float(data.get("crop_r"), 0.0),
            crop_t=_safe_float(data.get("crop_t"), 0.0),
            crop_b=_safe_float(data.get("crop_b"), 0.0),
            blend_mode=str(data.get("blend_mode", "normal")),
        )


@dataclass
class Keyframe:
    time_s: float
    prop: str
    value: float
    easing: str = "linear"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Keyframe:
        return cls(
            time_s=_safe_float(data.get("time_s"), 0.0),
            prop=str(data.get("prop", "opacity")),
            value=_safe_float(data.get("value"), 1.0),
            easing=str(data.get("easing", "linear")),
        )


@dataclass
class TitleOverlay:
    id: str
    text: str
    subtitle: str = ""
    x: float = 0.5
    y: float = 0.85
    font_size: int = 36
    color: str = "#eef7f8"
    accent: str = "#f0a830"
    bg_alpha: float = 0.65
    start_s: float = 0.0
    duration_s: float = 5.0
    fade_s: float = 0.4
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TitleOverlay:
        return cls(
            id=str(data.get("id") or new_id("ttl")),
            text=str(data.get("text", "")),
            subtitle=str(data.get("subtitle", "")),
            x=_safe_float(data.get("x"), 0.5),
            y=_safe_float(data.get("y"), 0.85),
            font_size=_safe_int(data.get("font_size"), 36),
            color=str(data.get("color", "#eef7f8")),
            accent=str(data.get("accent", "#f0a830")),
            bg_alpha=_safe_float(data.get("bg_alpha"), 0.65),
            start_s=_safe_float(data.get("start_s"), 0.0),
            duration_s=_safe_float(data.get("duration_s"), 5.0),
            fade_s=_safe_float(data.get("fade_s"), 0.4),
            enabled=_safe_bool(data.get("enabled"), True),
        )


@dataclass
class AudioReactiveConfig:
    enabled: bool = False
    style: str = "spectrum_bars"
    source: str = "master"
    sensitivity: float = 1.0
    opacity: float = 0.75
    color: str = "#38d9c0"
    accent: str = "#f0a830"
    y_offset: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> AudioReactiveConfig:
        if not data:
            return cls()
        src = str(data.get("source") or "master").strip().lower()
        if src not in ("master", "radio"):
            src = "master"
        return cls(
            enabled=_safe_bool(data.get("enabled"), False),
            style=str(data.get("style", "spectrum_bars")),
            source=src,
            sensitivity=_safe_float(data.get("sensitivity"), 1.0),
            opacity=_safe_float(data.get("opacity"), 0.75),
            color=str(data.get("color", "#38d9c0")),
            accent=str(data.get("accent", "#f0a830")),
            y_offset=_safe_float(data.get("y_offset"), 0.0),
        )


@dataclass
class Clip:
    id: str
    track_id: str
    asset_id: str
    name: str
    kind: str  # 'video' | 'audio' | 'image'
    start_s: float
    duration_s: float
    offset_s: float = 0.0
    gain_db: float = 0.0
    pitch_st: float = 0.0
    fade_in_s: float = 0.0
    fade_out_s: float = 0.0
    reverse: bool = False
    muted: bool = False
    audio_muted: bool = False
    speed: float = 1.0
    transition_in: str = "cut"
    transition_in_s: float = 0.5
    transition_out: str = "cut"
    transition_out_s: float = 0.5
    grade: VideoGrade = field(default_factory=VideoGrade)
    transform: VideoTransform = field(default_factory=VideoTransform)
    keyframes: list[Keyframe] = field(default_factory=list)
    foley_fx: str = "none"
    color: str = ""

    @property
    def end_s(self) -> float:
        return self.start_s + self.duration_s

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Clip:
        raw_grade = data.get("grade")
        grade = (
            raw_grade
            if isinstance(raw_grade, VideoGrade)
            else VideoGrade.from_dict(raw_grade)
        )
        raw_tf = data.get("transform")
        transform = (
            raw_tf
            if isinstance(raw_tf, VideoTransform)
            else VideoTransform.from_dict(raw_tf)
        )
        raw_kfs = data.get("keyframes") or []
        keyframes = [
            kf if isinstance(kf, Keyframe) else Keyframe.from_dict(kf) for kf in raw_kfs
        ]
        return cls(
            id=str(data.get("id") or new_id("clp")),
            track_id=str(data.get("track_id", "")),
            asset_id=str(data.get("asset_id", "")),
            name=str(data.get("name", "Clip")),
            kind=str(data.get("kind", "audio")),
            start_s=max(0.0, _safe_float(data.get("start_s"), 0.0)),
            duration_s=max(0.05, _safe_float(data.get("duration_s"), 1.0)),
            offset_s=max(0.0, _safe_float(data.get("offset_s"), 0.0)),
            gain_db=_safe_float(data.get("gain_db"), 0.0),
            pitch_st=_safe_float(data.get("pitch_st"), 0.0),
            fade_in_s=max(0.0, _safe_float(data.get("fade_in_s"), 0.0)),
            fade_out_s=max(0.0, _safe_float(data.get("fade_out_s"), 0.0)),
            reverse=_safe_bool(data.get("reverse"), False),
            muted=_safe_bool(data.get("muted"), False),
            audio_muted=_safe_bool(data.get("audio_muted"), False),
            speed=max(0.1, min(8.0, _safe_float(data.get("speed"), 1.0))),
            transition_in=str(data.get("transition_in", "cut")),
            transition_in_s=max(0.0, _safe_float(data.get("transition_in_s"), 0.5)),
            transition_out=str(data.get("transition_out", "cut")),
            transition_out_s=max(0.0, _safe_float(data.get("transition_out_s"), 0.5)),
            grade=grade,
            transform=transform,
            keyframes=keyframes,
            foley_fx=str(data.get("foley_fx", "none")),
            color=str(data.get("color", "")),
        )


@dataclass
class Track:
    id: str
    name: str
    kind: str  # 'video' | 'audio'
    index: int
    muted: bool = False
    solo: bool = False
    locked: bool = False
    record_armed: bool = False
    monitor_input: bool = False
    input_device: str = ""
    volume_db: float = 0.0
    pan: float = 0.0
    height: int = 72
    color: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Track:
        kind = str(data.get("kind", "audio"))
        if kind not in ("video", "audio"):
            kind = "audio"
        return cls(
            id=str(data.get("id") or new_id("trk")),
            name=str(data.get("name", "Track")),
            kind=kind,
            index=_safe_int(data.get("index"), 0),
            muted=_safe_bool(data.get("muted"), False),
            solo=_safe_bool(data.get("solo"), False),
            locked=_safe_bool(data.get("locked"), False),
            record_armed=_safe_bool(data.get("record_armed"), False),
            monitor_input=_safe_bool(data.get("monitor_input"), False),
            input_device=str(data.get("input_device", "")),
            volume_db=_safe_float(data.get("volume_db"), 0.0),
            pan=max(-1.0, min(1.0, _safe_float(data.get("pan"), 0.0))),
            height=max(40, _safe_int(data.get("height"), 72)),
            color=str(data.get("color", "")),
        )


@dataclass
class StripState:
    id: str
    name: str
    trim_db: float = 0.0
    cockpit_lp: bool = False
    hp_hz: float = 20.0
    eq_low_db: float = 0.0
    eq_mid_db: float = 0.0
    eq_mid_hz: float = 1000.0
    eq_high_db: float = 0.0
    comp_thresh: float = -18.0
    comp_ratio: float = 3.0
    comp_attack: float = 0.01
    comp_release: float = 0.12
    makeup_db: float = 0.0
    fader_db: float = 0.0
    pan: float = 0.0
    send_space: float = 0.0
    send_echo: float = 0.0
    mute: bool = False
    solo: bool = False
    duck_receive: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StripState:
        return cls(
            id=str(data.get("id") or new_id("str")),
            name=str(data.get("name", "Strip")),
            trim_db=_safe_float(data.get("trim_db"), 0.0),
            cockpit_lp=_safe_bool(data.get("cockpit_lp"), False),
            hp_hz=_safe_float(data.get("hp_hz"), 20.0),
            eq_low_db=_safe_float(data.get("eq_low_db"), 0.0),
            eq_mid_db=_safe_float(data.get("eq_mid_db"), 0.0),
            eq_mid_hz=_safe_float(data.get("eq_mid_hz"), 1000.0),
            eq_high_db=_safe_float(data.get("eq_high_db"), 0.0),
            comp_thresh=_safe_float(data.get("comp_thresh"), -18.0),
            comp_ratio=max(1.0, _safe_float(data.get("comp_ratio"), 3.0)),
            comp_attack=max(0.0005, _safe_float(data.get("comp_attack"), 0.01)),
            comp_release=max(0.005, _safe_float(data.get("comp_release"), 0.12)),
            makeup_db=_safe_float(data.get("makeup_db"), 0.0),
            fader_db=_safe_float(data.get("fader_db"), 0.0),
            pan=max(-1.0, min(1.0, _safe_float(data.get("pan"), 0.0))),
            send_space=max(0.0, min(1.0, _safe_float(data.get("send_space"), 0.0))),
            send_echo=max(0.0, min(1.0, _safe_float(data.get("send_echo"), 0.0))),
            mute=_safe_bool(data.get("mute"), False),
            solo=_safe_bool(data.get("solo"), False),
            duck_receive=_safe_bool(data.get("duck_receive"), False),
        )


@dataclass
class MasterMixState:
    trim_db: float = 0.0
    eq_sub_db: float = 0.0
    eq_low_db: float = 0.0
    eq_mid_db: float = 0.0
    eq_high_db: float = 0.0
    glue_thresh: float = -12.0
    glue_ratio: float = 2.5
    glue_makeup_db: float = 0.0
    width: float = 1.0
    limiter_ceil_db: float = -1.0
    target_lufs: float = -16.0
    loudness_match: bool = False
    space_decay: float = 1.8
    space_damp: float = 4500.0
    echo_time_s: float = 0.32
    echo_feedback: float = 0.35
    echo_tone_hz: float = 3200.0
    duck_depth_db: float = -9.0
    duck_attack_s: float = 0.02
    duck_hold_s: float = 0.15
    duck_release_s: float = 0.35
    wav_bit_depth: int = 24

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> MasterMixState:
        if not data:
            return cls()
        bits = _safe_int(data.get("wav_bit_depth"), 24)
        if bits not in (16, 24, 32):
            bits = 24
        return cls(
            trim_db=_safe_float(data.get("trim_db"), 0.0),
            eq_sub_db=_safe_float(data.get("eq_sub_db"), 0.0),
            eq_low_db=_safe_float(data.get("eq_low_db"), 0.0),
            eq_mid_db=_safe_float(data.get("eq_mid_db"), 0.0),
            eq_high_db=_safe_float(data.get("eq_high_db"), 0.0),
            glue_thresh=_safe_float(data.get("glue_thresh"), -12.0),
            glue_ratio=max(1.0, _safe_float(data.get("glue_ratio"), 2.5)),
            glue_makeup_db=_safe_float(data.get("glue_makeup_db"), 0.0),
            width=max(0.0, min(2.0, _safe_float(data.get("width"), 1.0))),
            limiter_ceil_db=_safe_float(data.get("limiter_ceil_db"), -1.0),
            target_lufs=_safe_float(data.get("target_lufs"), -16.0),
            loudness_match=_safe_bool(data.get("loudness_match"), False),
            space_decay=max(0.1, _safe_float(data.get("space_decay"), 1.8)),
            space_damp=max(200.0, _safe_float(data.get("space_damp"), 4500.0)),
            echo_time_s=max(0.02, _safe_float(data.get("echo_time_s"), 0.32)),
            echo_feedback=max(0.0, min(0.92, _safe_float(data.get("echo_feedback"), 0.35))),
            echo_tone_hz=max(200.0, _safe_float(data.get("echo_tone_hz"), 3200.0)),
            duck_depth_db=_safe_float(data.get("duck_depth_db"), -9.0),
            duck_attack_s=max(0.001, _safe_float(data.get("duck_attack_s"), 0.02)),
            duck_hold_s=max(0.0, _safe_float(data.get("duck_hold_s"), 0.15)),
            duck_release_s=max(0.01, _safe_float(data.get("duck_release_s"), 0.35)),
            wav_bit_depth=bits,
        )


@dataclass
class RadioState:
    playlist_asset_ids: list[str] = field(default_factory=list)
    current_index: int = 0
    position_s: float = 0.0
    playing: bool = False
    shuffle: bool = False
    repeat: str = "all"
    volume: float = 0.85
    tuning_static: bool = True
    rack_bypass: bool = False
    preset: str = "Studio Clean"
    params: dict[str, Any] = field(default_factory=lambda: copy.deepcopy(DEFAULT_RADIO_PARAMS))
    linked_folders: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> RadioState:
        if not data:
            return cls()
        merged_params = copy.deepcopy(DEFAULT_RADIO_PARAMS)
        raw_params = data.get("params")
        if isinstance(raw_params, dict):
            merged_params.update(raw_params)
        rep = str(data.get("repeat", "all"))
        if rep not in ("all", "one", "off"):
            rep = "all"
        return cls(
            playlist_asset_ids=[str(x) for x in (data.get("playlist_asset_ids") or [])],
            current_index=max(0, _safe_int(data.get("current_index"), 0)),
            position_s=max(0.0, _safe_float(data.get("position_s"), 0.0)),
            playing=_safe_bool(data.get("playing"), False),
            shuffle=_safe_bool(data.get("shuffle"), False),
            repeat=rep,
            volume=max(0.0, min(2.0, _safe_float(data.get("volume"), 0.85))),
            tuning_static=_safe_bool(data.get("tuning_static"), True),
            rack_bypass=_safe_bool(data.get("rack_bypass"), False),
            preset=str(data.get("preset", "Studio Clean")),
            params=merged_params,
            linked_folders=[str(p) for p in (data.get("linked_folders") or [])],
        )


@dataclass
class ProjectState:
    id: str
    name: str
    fps: float = 30.0
    width: int = 1280
    height: int = 720
    bpm: float = 120.0
    snap_mode: str = "beat"
    loop_enabled: bool = False
    loop_in_s: float = 0.0
    loop_out_s: float = 8.0
    playhead_s: float = 0.0
    active_tab: str = "edit"
    selected_clip_id: str = ""
    selected_track_id: str = ""
    selected_asset_id: str = ""
    tracks: list[Track] = field(default_factory=list)
    clips: list[Clip] = field(default_factory=list)
    titles: list[TitleOverlay] = field(default_factory=list)
    audio_reactive: AudioReactiveConfig = field(default_factory=AudioReactiveConfig)
    radio: RadioState = field(default_factory=RadioState)
    strips: dict[str, StripState] = field(default_factory=dict)
    master: MasterMixState = field(default_factory=MasterMixState)
    cue_markers: list[dict[str, Any]] = field(default_factory=list)
    prompt_notes: str = ""
    vehicle_state: dict[str, Any] = field(default_factory=dict)
    scene_state: dict[str, Any] = field(default_factory=dict)
    takes_asset_ids: list[str] = field(default_factory=list)
    updated_at: str = field(default_factory=utc_now_iso)

    def duration_s(self) -> float:
        end = 0.0
        for c in self.clips:
            end = max(end, c.start_s + c.duration_s)
        for t in self.titles:
            if t.enabled:
                end = max(end, t.start_s + t.duration_s)
        return max(end, self.loop_out_s if self.loop_enabled else 0.0)

    def sync_track_strips(self, source: str = "track") -> None:
        """Enforce single-source-of-truth parity between `tracks` (audio & video) and `strips`.

        - Ensures fixed strips (`music`, `veh`, `sfx`, `amb`) exist.
        - Ensures EVERY track in `self.tracks` (both `audio` and `video`) has a synced
          `StripState` in `self.strips[track.id]`.
        - Syncs `name`, `fader_db`/`volume_db`, `pan`, `mute`/`muted`, and `solo`
          from tracks -> strips when `source="track"` (default), or strips -> tracks
          when `source="strip"`.
        - Prunes any non-fixed orphan strip whose ID is no longer in `self.tracks`.
        """
        for sid, (sname, duck) in FIXED_STRIP_DEFAULTS.items():
            if sid not in self.strips:
                self.strips[sid] = StripState(id=sid, name=sname, duck_receive=duck)

        valid_ids = set(FIXED_STRIP_IDS) | {trk.id for trk in self.tracks}
        orphan_ids = [sid for sid in list(self.strips.keys()) if sid not in valid_ids]
        for oid in orphan_ids:
            self.strips.pop(oid, None)

        for trk in self.tracks:
            strip = self.strips.get(trk.id)
            if strip is None:
                self.strips[trk.id] = StripState(
                    id=trk.id,
                    name=trk.name,
                    fader_db=trk.volume_db,
                    pan=trk.pan,
                    mute=trk.muted,
                    solo=trk.solo,
                    duck_receive=(trk.id == "a2"),
                )
            elif source == "strip":
                trk.name = strip.name
                trk.volume_db = strip.fader_db
                trk.pan = strip.pan
                trk.muted = strip.mute
                trk.solo = strip.solo
            else:
                strip.name = trk.name
                strip.fader_db = trk.volume_db
                strip.pan = trk.pan
                strip.mute = trk.muted
                strip.solo = trk.solo

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "fps": self.fps,
            "width": self.width,
            "height": self.height,
            "bpm": self.bpm,
            "snap_mode": self.snap_mode,
            "loop_enabled": self.loop_enabled,
            "loop_in_s": self.loop_in_s,
            "loop_out_s": self.loop_out_s,
            "playhead_s": self.playhead_s,
            "active_tab": self.active_tab,
            "selected_clip_id": self.selected_clip_id,
            "selected_track_id": self.selected_track_id,
            "selected_asset_id": self.selected_asset_id,
            "tracks": [t.to_dict() for t in self.tracks],
            "clips": [c.to_dict() for c in self.clips],
            "titles": [t.to_dict() for t in self.titles],
            "audio_reactive": self.audio_reactive.to_dict(),
            "radio": self.radio.to_dict(),
            "strips": {k: v.to_dict() for k, v in self.strips.items()},
            "master": self.master.to_dict(),
            "cue_markers": copy.deepcopy(self.cue_markers),
            "prompt_notes": self.prompt_notes,
            "vehicle_state": copy.deepcopy(self.vehicle_state),
            "scene_state": copy.deepcopy(self.scene_state),
            "takes_asset_ids": list(self.takes_asset_ids),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProjectState:
        tracks = [
            t if isinstance(t, Track) else Track.from_dict(t)
            for t in (data.get("tracks") or [])
        ]
        clips = [
            c if isinstance(c, Clip) else Clip.from_dict(c)
            for c in (data.get("clips") or [])
        ]
        titles = [
            t if isinstance(t, TitleOverlay) else TitleOverlay.from_dict(t)
            for t in (data.get("titles") or [])
        ]
        raw_strips = data.get("strips") or {}
        strips: dict[str, StripState] = {}
        if isinstance(raw_strips, dict):
            for sid, sdata in raw_strips.items():
                if isinstance(sdata, StripState):
                    strips[str(sid)] = sdata
                elif isinstance(sdata, dict):
                    sdict = dict(sdata)
                    sdict.setdefault("id", str(sid))
                    strips[str(sid)] = StripState.from_dict(sdict)

        raw_ar = data.get("audio_reactive")
        audio_reactive = (
            raw_ar
            if isinstance(raw_ar, AudioReactiveConfig)
            else AudioReactiveConfig.from_dict(raw_ar)
        )
        raw_radio = data.get("radio")
        radio = (
            raw_radio
            if isinstance(raw_radio, RadioState)
            else RadioState.from_dict(raw_radio)
        )
        raw_master = data.get("master")
        master = (
            raw_master
            if isinstance(raw_master, MasterMixState)
            else MasterMixState.from_dict(raw_master)
        )

        proj = cls(
            id=str(data.get("id") or new_id("prj")),
            name=str(data.get("name", "Untitled VTX Studio")),
            fps=max(1.0, _safe_float(data.get("fps"), 30.0)),
            width=max(64, _safe_int(data.get("width"), 1280)),
            height=max(64, _safe_int(data.get("height"), 720)),
            bpm=max(20.0, min(300.0, _safe_float(data.get("bpm"), 120.0))),
            snap_mode=str(data.get("snap_mode", "beat")),
            loop_enabled=_safe_bool(data.get("loop_enabled"), False),
            loop_in_s=max(0.0, _safe_float(data.get("loop_in_s"), 0.0)),
            loop_out_s=max(0.1, _safe_float(data.get("loop_out_s"), 8.0)),
            playhead_s=max(0.0, _safe_float(data.get("playhead_s"), 0.0)),
            active_tab=str(data.get("active_tab", "edit")),
            selected_clip_id=str(data.get("selected_clip_id", "")),
            selected_track_id=str(data.get("selected_track_id", "")),
            selected_asset_id=str(data.get("selected_asset_id", "")),
            tracks=tracks,
            clips=clips,
            titles=titles,
            audio_reactive=audio_reactive,
            radio=radio,
            strips=strips,
            master=master,
            cue_markers=copy.deepcopy(data.get("cue_markers") or []),
            prompt_notes=str(data.get("prompt_notes", "")),
            vehicle_state=copy.deepcopy(data.get("vehicle_state") or {}),
            scene_state=copy.deepcopy(data.get("scene_state") or {}),
            takes_asset_ids=[str(x) for x in (data.get("takes_asset_ids") or [])],
            updated_at=str(data.get("updated_at") or utc_now_iso()),
        )
        proj.sync_track_strips(source="track")
        return proj


def _default_vehicle_state() -> dict[str, Any]:
    try:
        classic = load_classic_data()
        tuning = copy.deepcopy(classic.get("TUNING", {}))
    except Exception:
        tuning = {}
    return {
        "parts": tuning,
        "master": 1.0,
        "rpm": 0.7,
        "thrust": 0.7,
        "cockpit_lp": False,
        "flight_clip": "wings",
    }


def _default_scene_state() -> dict[str, Any]:
    return {
        "name": "Hangar Night",
        "duration_s": 12.0,
        "crossfade_s": 1.5,
        "layers": [],
    }


def create_default_project(name: str = "Untitled VTX Studio") -> ProjectState:
    """Create a fresh VTX Producer Studio project with canonical tracks and mix strips."""
    tracks = [
        Track(id="v1", name="V1 Main Video", kind="video", index=0, height=76, color="#38d9c0"),
        Track(id="v2", name="V2 Overlay", kind="video", index=1, height=72, color="#5aa9ff"),
        Track(id="a1", name="A1 Dialogue / Mic", kind="audio", index=2, height=72, color="#f0a830"),
        Track(id="a2", name="A2 Music / Radio", kind="audio", index=3, height=72, color="#4fd18b"),
        Track(id="a3", name="A3 SFX / Foley", kind="audio", index=4, height=72, color="#d084ff"),
    ]
    strips: dict[str, StripState] = {
        sid: StripState(id=sid, name=sname, duck_receive=duck)
        for sid, (sname, duck) in FIXED_STRIP_DEFAULTS.items()
    }
    proj = ProjectState(
        id=new_id("prj"),
        name=name,
        tracks=tracks,
        strips=strips,
        selected_track_id="v1",
        vehicle_state=_default_vehicle_state(),
        scene_state=_default_scene_state(),
    )
    proj.sync_track_strips(source="track")
    return proj


def import_legacy_json(data: dict[str, Any]) -> ProjectState:
    """Import a legacy VTX Producer / VTX Sound Studio JSON or native ProjectState JSON."""
    if not isinstance(data, dict):
        raise ValueError("Project JSON root must be an object.")

    # Already a native VTX Producer Studio v2 ProjectState dict
    if (
        "tracks" in data
        and "master" in data
        and "radio" in data
        and isinstance(data.get("tracks"), list)
    ):
        proj = ProjectState.from_dict(data)
        _ensure_canonical_strips(proj)
        return proj

    app_name = data.get("app")
    if app_name is not None and app_name not in (
        "VTX Producer",
        "VTX Sound Studio",
        "VTX Producer Studio",
    ):
        raise ValueError(f"Unsupported project app identifier: {app_name!r}")

    classic = load_classic_data()
    radio_low_hz = classic.get("RADIO_LOW_HZ", [10, 40, 60, 80, 120, 180, 250, 350, 500, 800, 1200, 2000])
    radio_high_hz = classic.get("RADIO_HIGH_HZ", [20000, 12000, 9000, 7000, 5500, 4000, 3400, 2500, 1800, 1200, 800, 500])
    radio_rate_hz = classic.get("RADIO_RATE_HZ", [0.5, 1, 2, 3, 5, 7, 10])
    times_ms = classic.get("TIMES", [60, 90, 120, 160, 200, 250, 300, 375, 450, 500, 600, 750, 900, 1000])
    rooms = classic.get("ROOMS", [[0.5, 9], [1.0, 6], [2.2, 3.2], [4.0, 1.9]])
    hp_list = classic.get("HP_LIST", [10, 20, 30, 40, 60, 80, 120, 200])
    ratios = [1, 1.5, 2, 3, 4, 6, 8, 12, 20]
    attacks = [1, 3, 10, 30, 100]
    releases = [50, 100, 200, 400, 800]
    gratios = [1, 1.5, 2, 3, 4]

    proj = create_default_project(name=str(data.get("name") or "Imported VTX Project"))

    prefs = data.get("prefs") or {}
    if isinstance(prefs, dict):
        proj.radio.shuffle = _safe_bool(prefs.get("shuffle"), proj.radio.shuffle)
        rep = str(prefs.get("repeat", proj.radio.repeat))
        if rep in ("all", "one", "off"):
            proj.radio.repeat = rep
        proj.radio.tuning_static = _safe_bool(prefs.get("tuneStatic"), True)
        proj.radio.rack_bypass = _safe_bool(prefs.get("bypass"), False)
        proj.radio.params["keepPitch"] = _safe_bool(prefs.get("lock"), True)
        if _safe_bool(prefs.get("bits16"), False):
            proj.master.wav_bit_depth = 16

    # Map legacy radio rack parameters
    rack = data.get("rack") or {}
    if isinstance(rack, dict):
        if "low" in rack:
            idx = max(0, min(len(radio_low_hz) - 1, _safe_int(rack["low"], 0)))
            proj.radio.params["hp"] = float(radio_low_hz[idx])
        if "high" in rack:
            idx = max(0, min(len(radio_high_hz) - 1, _safe_int(rack["high"], 0)))
            proj.radio.params["lp"] = float(radio_high_hz[idx])
        if "bass" in rack:
            proj.radio.params["bass"] = _safe_float(rack["bass"], 0.0)
        if "mid" in rack:
            proj.radio.params["mid"] = _safe_float(rack["mid"], 0.0)
        if "treble" in rack:
            proj.radio.params["treble"] = _safe_float(rack["treble"], 0.0)
        if "drive" in rack:
            proj.radio.params["drive"] = _safe_float(rack["drive"], 0.0)
        if "wobble" in rack:
            proj.radio.params["wobble"] = _safe_float(rack["wobble"], 0.0)
        if "rate" in rack:
            idx = max(0, min(len(radio_rate_hz) - 1, _safe_int(rack["rate"], 3)))
            proj.radio.params["wobbleRate"] = float(radio_rate_hz[idx])
        if "width" in rack:
            proj.radio.params["width"] = _safe_float(rack["width"], 1.0)
        if "pan" in rack:
            proj.radio.params["pan"] = _safe_float(rack["pan"], 0.0)
        if "echo" in rack:
            proj.radio.params["echo"] = _safe_float(rack["echo"], 0.0)
        if "time" in rack:
            idx = max(0, min(len(times_ms) - 1, _safe_int(rack["time"], 5)))
            proj.radio.params["echoTime"] = float(times_ms[idx]) / 1000.0
        if "reverb" in rack:
            proj.radio.params["space"] = _safe_float(rack["reverb"], 0.0)
        if "static" in rack:
            proj.radio.params["hiss"] = _safe_float(rack["static"], 0.0)
        if "speed" in rack:
            proj.radio.params["speed"] = _safe_float(rack["speed"], 1.0)
        if "volume" in rack:
            proj.radio.volume = max(0.0, min(2.0, _safe_float(rack["volume"], 0.85)))

    # Map legacy mixer state
    mix = data.get("mix") or {}
    if isinstance(mix, dict):
        duck = mix.get("duck") or {}
        if isinstance(duck, dict):
            proj.master.duck_depth_db = _safe_float(duck.get("amount"), -6.0)
            proj.master.duck_attack_s = max(0.001, _safe_float(duck.get("attack"), 30.0) / 1000.0)
            proj.master.duck_hold_s = max(0.0, _safe_float(duck.get("hold"), 500.0) / 1000.0)
            proj.master.duck_release_s = max(0.01, _safe_float(duck.get("release"), 800.0) / 1000.0)

        sends = mix.get("sends") or {}
        if isinstance(sends, dict):
            r_idx = max(0, min(len(rooms) - 1, _safe_int(sends.get("room"), 2)))
            proj.master.space_decay = float(rooms[r_idx][0])
            t_idx = max(0, min(len(times_ms) - 1, _safe_int(sends.get("time"), 5)))
            proj.master.echo_time_s = float(times_ms[t_idx]) / 1000.0
            proj.master.echo_feedback = _safe_float(sends.get("fb"), 0.35)

        lm = mix.get("master") or {}
        if isinstance(lm, dict):
            proj.master.trim_db = _safe_float(lm.get("trim"), 0.0)
            proj.master.limiter_ceil_db = _safe_float(lm.get("ceil"), -2.0)
            proj.master.eq_sub_db = _safe_float(lm.get("eqL"), 0.0)
            proj.master.eq_low_db = _safe_float(lm.get("eqLM"), 0.0)
            proj.master.eq_mid_db = _safe_float(lm.get("eqHM"), 0.0)
            proj.master.eq_high_db = _safe_float(lm.get("eqH"), 0.0)
            proj.master.glue_thresh = _safe_float(lm.get("gthr"), -12.0)
            gr_idx = max(0, min(len(gratios) - 1, _safe_int(lm.get("gratio"), 0)))
            proj.master.glue_ratio = float(gratios[gr_idx])
            proj.master.glue_makeup_db = _safe_float(lm.get("gmk"), 0.0)
            proj.master.width = _safe_float(lm.get("width"), 1.0)

        if "target" in mix:
            proj.master.target_lufs = _safe_float(mix.get("target"), -16.0)

        lstrips = mix.get("strips") or {}
        strip_names = classic.get("STRIP_NAMES", {})
        if isinstance(lstrips, dict):
            for sid, ls in lstrips.items():
                if not isinstance(ls, dict):
                    continue
                hp_idx = max(0, min(len(hp_list) - 1, _safe_int(ls.get("hp"), 0)))
                r_idx = max(0, min(len(ratios) - 1, _safe_int(ls.get("ratio"), 0)))
                a_idx = max(0, min(len(attacks) - 1, _safe_int(ls.get("att"), 2)))
                rel_idx = max(0, min(len(releases) - 1, _safe_int(ls.get("rel"), 2)))
                proj.strips[str(sid)] = StripState(
                    id=str(sid),
                    name=str(strip_names.get(sid, sid)),
                    trim_db=_safe_float(ls.get("trim"), 0.0),
                    hp_hz=float(hp_list[hp_idx]),
                    eq_low_db=_safe_float(ls.get("low"), 0.0),
                    eq_mid_db=_safe_float(ls.get("mid"), 0.0),
                    eq_high_db=_safe_float(ls.get("high"), 0.0),
                    comp_thresh=_safe_float(ls.get("thr"), -18.0),
                    comp_ratio=float(ratios[r_idx]),
                    comp_attack=float(attacks[a_idx]) / 1000.0,
                    comp_release=float(releases[rel_idx]) / 1000.0,
                    makeup_db=_safe_float(ls.get("makeup"), 0.0),
                    fader_db=_safe_float(ls.get("fader"), 0.0),
                    pan=_safe_float(ls.get("pan"), 0.0),
                    send_space=_safe_float(ls.get("sa"), 0.0),
                    send_echo=_safe_float(ls.get("sb"), 0.0),
                    mute=_safe_bool(ls.get("mute"), False),
                    solo=_safe_bool(ls.get("solo"), False),
                    duck_receive=_safe_bool(duck.get(sid), False) if isinstance(duck, dict) else False,
                )

    # Map legacy arrangement timeline (`arr`)
    arr = data.get("arr") or {}
    if isinstance(arr, dict):
        if "bpm" in arr:
            proj.bpm = max(20.0, min(300.0, _safe_float(arr.get("bpm"), 120.0)))
        proj.loop_enabled = _safe_bool(arr.get("loop"), False)
        if "loopA" in arr:
            proj.loop_in_s = max(0.0, _safe_float(arr.get("loopA"), 0.0))
        if "loopB" in arr:
            proj.loop_out_s = max(proj.loop_in_s + 0.25, _safe_float(arr.get("loopB"), 8.0))
        legacy_tracks = arr.get("tracks") or []
        if isinstance(legacy_tracks, list) and legacy_tracks:
            # Keep V1/V2 video tracks and append/replace audio tracks from legacy project
            video_tracks = [t for t in proj.tracks if t.kind == "video"]
            new_tracks = list(video_tracks)
            next_idx = len(new_tracks)
            for lt in legacy_tracks:
                if not isinstance(lt, dict):
                    continue
                tid = str(lt.get("id") or new_id("a"))
                tname = str(lt.get("name") or f"Track {next_idx + 1}")
                existing_strip = proj.strips.get(tid)
                trk = Track(
                    id=tid,
                    name=tname,
                    kind="audio",
                    index=next_idx,
                    muted=_safe_bool(lt.get("mute"), existing_strip.mute if existing_strip else False),
                    solo=_safe_bool(lt.get("solo"), existing_strip.solo if existing_strip else False),
                    volume_db=existing_strip.fader_db if existing_strip else 0.0,
                    pan=existing_strip.pan if existing_strip else 0.0,
                    color=str(lt.get("color", "#4fd18b")),
                )
                new_tracks.append(trk)
                next_idx += 1
                for lc in (lt.get("clips") or []):
                    if not isinstance(lc, dict):
                        continue
                    proj.clips.append(
                        Clip(
                            id=str(lc.get("id") or new_id("clp")),
                            track_id=tid,
                            asset_id=str(lc.get("asset_id") or lc.get("take") or ""),
                            name=str(lc.get("name") or lc.get("take") or "Clip"),
                            kind="audio",
                            start_s=max(0.0, _safe_float(lc.get("at", lc.get("start_s")), 0.0)),
                            duration_s=max(0.05, _safe_float(lc.get("len", lc.get("duration_s")), 2.0)),
                            offset_s=max(0.0, _safe_float(lc.get("off", lc.get("offset_s")), 0.0)),
                            gain_db=_safe_float(lc.get("gain", lc.get("gain_db")), 0.0),
                            fade_in_s=max(0.0, _safe_float(lc.get("fi", lc.get("fade_in_s")), 0.0)),
                            fade_out_s=max(0.0, _safe_float(lc.get("fo", lc.get("fade_out_s")), 0.0)),
                            muted=_safe_bool(lc.get("mute", lc.get("muted")), False),
                        )
                    )
            proj.tracks = new_tracks

        if isinstance(arr.get("markers"), list):
            proj.cue_markers = copy.deepcopy(arr["markers"])

    # Map vehicle, scene, notebook
    if isinstance(data.get("veh"), dict):
        proj.vehicle_state["parts"] = copy.deepcopy(data["veh"])
    if isinstance(data.get("macro"), dict):
        for mk in ("master", "rpm", "thrust"):
            if mk in data["macro"]:
                proj.vehicle_state[mk] = _safe_float(data["macro"][mk], 0.7)
    if isinstance(data.get("scenes"), list):
        proj.scene_state["scenes"] = copy.deepcopy(data["scenes"])
        proj.scene_state["scene_idx"] = _safe_int(data.get("sceneIdx"), 0)
    if isinstance(data.get("notebook"), list):
        lines = []
        for item in data["notebook"]:
            if isinstance(item, dict):
                lines.append(f"[{item.get('title', 'Prompt')}] {item.get('text', '')}")
        proj.prompt_notes = "\n".join(lines)

    _ensure_canonical_strips(proj)
    return proj


def _ensure_canonical_strips(project: ProjectState) -> None:
    project.sync_track_strips(source="track")


__all__ = [
    "AudioReactiveConfig",
    "Clip",
    "DEFAULT_RADIO_PARAMS",
    "FIXED_STRIP_DEFAULTS",
    "FIXED_STRIP_IDS",
    "Keyframe",
    "MasterMixState",
    "MediaAsset",
    "ProjectState",
    "RadioState",
    "StripState",
    "TitleOverlay",
    "Track",
    "VALID_ASSET_SOURCES",
    "VideoGrade",
    "VideoTransform",
    "create_default_project",
    "import_legacy_json",
    "new_id",
    "utc_now_iso",
]
