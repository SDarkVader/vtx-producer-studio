"""VTX Producer Studio — Pure Native Desktop Entry Point (Python 3.12 + PySide6 Raster).

Forces software Qt rendering (`QT_OPENGL=software`, `QT_QUICK_BACKEND=software`)
BEFORE importing PySide6 — ZERO WebGL / OpenGL anywhere.
"""

from __future__ import annotations

import os
import sys

# Enforce pure raster software rendering BEFORE importing PySide6
os.environ.setdefault("QT_OPENGL", "software")
os.environ.setdefault("QT_QUICK_BACKEND", "software")
if sys.platform == "win32" and os.path.isdir(r"C:\Windows\Fonts"):
    os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

import argparse
import inspect
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from vtx_studio.audio.mixer import UnifiedAudioEngine
from vtx_studio.audio.radio import RadioEngine
from vtx_studio.audio.recorder import MultiTrackRecorder
from vtx_studio.audio.sound_design import SoundDesignEngine
from vtx_studio.core.state_bus import StudioStore
from vtx_studio.core.vault import MediaVault
from vtx_studio.ui.main_window import TAB_DEFS, VTXMainWindow
from vtx_studio.ui.theme import build_stylesheet
from vtx_studio.video.compositor import VideoCompositor
from vtx_studio.video.decoder import FrameDecoder
from vtx_studio.video.exporter import UnifiedExporter

_logger = logging.getLogger("vtx_studio.main")


def _safe_call(obj: Any, method_name: str, *args: Any) -> None:
    if obj is None:
        return
    fn = getattr(obj, method_name, None)
    if not callable(fn):
        return
    try:
        fn(*args)
    except Exception:
        _logger.debug("Ignoring error in %s.%s during lifecycle", type(obj).__name__, method_name, exc_info=True)


def _try_attach_store(engine: Any, store: StudioStore) -> None:
    """Invoke `engine.attach_store()` or `engine.attach_store(store)` when supported."""
    if engine is None:
        return
    fn = getattr(engine, "attach_store", None)
    if not callable(fn):
        return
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
        if len(pos_params) >= 1:
            fn(store)
        else:
            fn()
    except Exception:
        _logger.exception("Failed to attach store to %s", type(engine).__name__)


def _create_async_renderer(compositor: VideoCompositor) -> Any:
    """Instantiate AsyncVideoRenderer(compositor) when available in vtx_studio.video."""
    try:
        import vtx_studio.video as video_pkg

        cls = getattr(video_pkg, "AsyncVideoRenderer", None)
        if cls is None:
            from vtx_studio.video import compositor as compositor_mod

            cls = getattr(compositor_mod, "AsyncVideoRenderer", None)
        if cls is not None:
            return cls(compositor)
    except Exception:
        _logger.exception("Failed to instantiate AsyncVideoRenderer")
    return None


@dataclass
class StudioContext:
    """Shared container bundling all persistent stores and real-time audio/video engines."""

    store: StudioStore
    vault: MediaVault
    audio: UnifiedAudioEngine
    radio: RadioEngine
    sound_design: SoundDesignEngine
    recorder: MultiTrackRecorder
    decoder: FrameDecoder
    compositor: VideoCompositor
    exporter: UnifiedExporter
    async_renderer: Any = None
    _closed: bool = False

    def shutdown(self) -> None:
        """Gracefully detach, stop, and close async video, recording, audio, decoder, and store."""
        if self._closed:
            return
        self._closed = True

        # 1. Stop async video renderer first so no background thread touches compositor/decoder
        _safe_call(self.async_renderer, "detach_store")
        _safe_call(self.async_renderer, "close")

        # 2. Abort active recording & close recorder
        try:
            if getattr(self.recorder, "recording", False) or getattr(self.recorder, "counting_in", False):
                self.recorder.abort_recording()
        except Exception:
            _logger.debug("Ignoring error aborting recorder during shutdown", exc_info=True)
        _safe_call(self.recorder, "detach_store")
        _safe_call(self.recorder, "close")

        # 3. Stop & detach SoundDesignEngine and RadioEngine
        _safe_call(self.sound_design, "stop_all")
        _safe_call(self.sound_design, "detach_store")
        _safe_call(self.sound_design, "close")

        _safe_call(self.radio, "stop")
        _safe_call(self.radio, "detach_store")
        _safe_call(self.radio, "close")

        # 4. Panic, detach, and close UnifiedAudioEngine
        _safe_call(self.audio, "panic")
        _safe_call(self.audio, "detach_store")
        _safe_call(self.audio, "close")

        # 5. Detach and close FrameDecoder
        _safe_call(self.decoder, "detach_store")
        _safe_call(self.decoder, "close")

        # 6. Flush and close persistent StudioStore / SQLite vault
        _safe_call(self.store, "close")


def create_studio_context(
    data_dir: str | Path | None = None,
    start_audio: bool = True,
) -> StudioContext:
    """Instantiate and wire all VTX Producer Studio core, audio, and video engines."""
    store = StudioStore(data_dir=data_dir)
    vault = store.vault
    audio = UnifiedAudioEngine(store, auto_start=False)
    radio = RadioEngine(store, audio)
    audio.attach_radio_engine(radio)
    sound_design = SoundDesignEngine(store, audio)
    recorder = MultiTrackRecorder(store, audio, radio_engine=radio)
    decoder = FrameDecoder()
    compositor = VideoCompositor(decoder)
    async_renderer = _create_async_renderer(compositor)
    exporter = UnifiedExporter(compositor=compositor, audio_engine=audio)

    # Wire reactive StudioStore subscriptions across all engines
    for engine in (audio, radio, sound_design, recorder, decoder, async_renderer):
        _try_attach_store(engine, store)

    # Non-blocking background audio/video capture device discovery so Track Inspector never stalls
    _safe_call(recorder, "warm_device_cache_async")

    if start_audio:
        audio.start()

    return StudioContext(
        store=store,
        vault=vault,
        audio=audio,
        radio=radio,
        sound_design=sound_design,
        recorder=recorder,
        decoder=decoder,
        compositor=compositor,
        exporter=exporter,
        async_renderer=async_renderer,
    )


def _run_smoke_screenshots(app: QApplication, window: VTXMainWindow, out_dir: Path) -> int:
    """Switch through all 5 tabs, capture raster PNG screenshots, and exit cleanly."""
    out_dir.mkdir(parents=True, exist_ok=True)
    window.resize(1440, 900)
    window.show()
    app.processEvents()

    for tab_id, _label in TAB_DEFS:
        window.switch_tab(tab_id)
        for _ in range(4):
            app.processEvents()
        target = out_dir / f"tab_{tab_id}.png"
        pix = window.grab()
        pix.save(str(target), "PNG")

    window.close()
    app.processEvents()
    return 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="vtx-studio",
        description="VTX Producer Studio — Pure Native Desktop Audio & Video Suite",
    )
    parser.add_argument(
        "--data-dir",
        type=str,
        default=None,
        help="Override persistent data vault & SQLite directory",
    )
    parser.add_argument(
        "--smoke-screenshot",
        type=str,
        default=None,
        metavar="OUTPUT_DIR",
        help="Render all 5 tabs to PNG files in OUTPUT_DIR and exit with code 0",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("VTX Producer Studio")
    app.setOrganizationName("VTXStudio")
    app.setStyleSheet(build_stylesheet())

    ctx = create_studio_context(data_dir=args.data_dir, start_audio=True)
    window = VTXMainWindow(ctx)

    try:
        if args.smoke_screenshot:
            return _run_smoke_screenshots(app, window, Path(args.smoke_screenshot))
        window.show()
        return int(app.exec())
    finally:
        ctx.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
