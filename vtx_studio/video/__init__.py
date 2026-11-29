"""VTX Producer Studio — Pure CPU Video Engine (FFmpeg 9.1 + NumPy + Pillow, ZERO WebGL)."""

from __future__ import annotations

from vtx_studio.video.compositor import (
    LOOK_PRESETS,
    AsyncVideoRenderer,
    VideoCompositor,
    apply_color_grade,
    evaluate_keyframes,
    resolve_look_preset,
)
from vtx_studio.video.decoder import (
    FrameDecoder,
    find_ffmpeg_executable,
    generate_test_card_video,
)
from vtx_studio.video.exporter import (
    ExportCancelledError,
    UnifiedExporter,
    compute_reactive_snapshots_from_audio,
)
from vtx_studio.video.scopes import (
    render_histogram,
    render_luma_waveform,
    render_rgb_parade,
)

__all__ = [
    "FrameDecoder",
    "find_ffmpeg_executable",
    "generate_test_card_video",
    "VideoCompositor",
    "AsyncVideoRenderer",
    "LOOK_PRESETS",
    "resolve_look_preset",
    "evaluate_keyframes",
    "apply_color_grade",
    "render_rgb_parade",
    "render_luma_waveform",
    "render_histogram",
    "UnifiedExporter",
    "ExportCancelledError",
    "compute_reactive_snapshots_from_audio",
]
