# VTX Producer Studio — Native Windows Edition

**VTX Producer Studio** is a pure native Windows desktop audio, radio, sound design, and video editing suite built with **Python 3.12**, **PySide6 (Qt6 pure raster)**, **NumPy/SciPy**, and **FFmpeg 9.1** — with **zero WebGL**, **zero OpenGL**, and **zero browser/WebView dependencies**.

## What Is Included

All 5 permanently mounted studio workspaces share a single persistent SQLite + content-addressed disk `MediaVault` and a single unified 48 kHz stereo audio/video engine:

1. **Edit & Record (`edit`)** — Unified multi-track video (`V1`, `V2`, …) and audio (`A1`, `A2`, `A3`, …) timeline with waveform peaks, filmstrip clips, drag-and-drop media vaulting, clip trim/split/duplicate/reverse/mute/audio-mute, synchronized multi-track Audio (WASAPI / Synthetic Test Tone / Radio Live Tap) + Video (DirectShow / SMPTE Test Card) recording with live peak metering and YIN pitch monitor.
2. **Video Design (`video`)** — Pure CPU color grading (10 cinematic looks + A/B bypass, exposure, contrast, saturation, temperature, tint, highlights, shadows, vignette, sharpness, deterministic grain), live broadcast scopes (RGB Parade, Rec.709 Luma Waveform, Histogram), motion/crop/6 blend modes/6 transitions, keyframe animation (4 easings), editable titles/lower-thirds, and a 3-mode live Audio-Reactive Cockpit Visualizer (`spectrum_bars`, `waveform_ribbon`, `radial_vu`).
3. **Radio & Music (`radio`)** — Independent Radio Deck (completely decoupled from Timeline play/pause transport) with persistent playlists, folder linking, tuning static burst, all **9 Character Rack presets**, all **18 real-time Character Rack parameters** with A/B bypass, and one-click **Render to Vault** — routed directly into the unified mixer (`music` strip).
4. **Sound Design (`sound`)** — Unified sound creation bay combining **17 procedural Foley/Ambience/Vehicle/Tonal generators**, the **Phantom A10-D 12-part Vehicle Designer + 10 Hz flight telemetry replay** (fixed 48 kHz), **Scene Ambience Builder**, and **Takes Lab** (trim, strict `[loop_in, loop_out]` looping, safe noise-gated conditioning, and YIN pitch analysis).
5. **Mix & Export (`mix`)** — Full channel strips + Master Bus (4-band EQ, Glue Compressor, M/S Width, Brickwall Limiter, Space/Echo sends, Ducking), ITU-R BS.1770 LUFS (Momentary / Short-Term / Integrated), 4x Catmull-Rom True Peak, Phase Correlation, 4096-pt Spectrum, and unified offline export to **MP4 (H.264 + AAC 48 kHz)**, **WebM (VP8 + Opus 48 kHz)**, **Master WAV (16/24/32-bit float)**, **Stems ZIP**, **Seamless Loop WAV**, **Project JSON**, **Cue Sheet CSV**, **YIN Pitch Report JSON**, and **Descript Brief**.

---

## Quick Start on Windows

### Option 1 — Double-click launcher (recommended)
- Double-click **`launch_vtx_studio.bat`**, or run from PowerShell:
  ```powershell
  .\launch_vtx_studio.ps1
  ```
  Pass `--console` (batch) or `-Console` (PowerShell) to keep a terminal window open for diagnostics. Both launchers automatically sync the Python 3.12 `.venv` via `uv` if needed and force `QT_OPENGL=software` + `QT_QUICK_BACKEND=software`.

### Option 2 — Run via `uv`
```powershell
uv sync --python 3.12 --extra dev
uv run vtx-studio
```

> **FFmpeg requirement**: VTX Producer Studio uses FFmpeg & FFprobe for video decoding, thumbnails, and MP4/WebM export. It automatically discovers FFmpeg on `PATH`, Windows User/Machine Registry `Path`, and WinGet (`Gyan.FFmpeg`). You can also override paths with `VTX_FFMPEG` and `VTX_FFPROBE`.

---

## Persistent Media & Project Storage

Uploaded, dropped, recorded, and bounced media are **physically copied into a SHA-256 deduplicated disk vault** and indexed in SQLite WAL mode — so moving or deleting original files, switching tabs, or restarting the app **never forgets your tracks or state**.

- **Default Windows location**: `%LOCALAPPDATA%\VTXProducerStudio`
  - `studio.db` — SQLite WAL database (projects, save points, asset metadata, window/tab state)
  - `media_vault/` — Content-addressed physical copies of all vaulted audio, video, and image files
  - `peaks/` — Cached waveform peak JSONs
  - `thumbs/` — Cached PNG thumbnails
  - `exports/` — Default export output directory
- **Custom location override**: Set the `VTX_DATA_DIR` environment variable or pass `--data-dir <path>`.

---

## Running Tests & Smoke Screenshots

### Automated `pytest` Suite
```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
Includes persistence, DSP/metering/recording, zero-WebGL video/export, headless GUI lifecycle, and the 8-chain end-to-end cascading workflow & real-time performance regression suite (`tests/test_cascading_workflows.py`).

### Headless Smoke Screenshots (All 5 Tabs)
Capture raster PNGs of all 5 workspaces (`tab_edit.png`, `tab_video.png`, `tab_radio.png`, `tab_sound.png`, `tab_mix.png`) without opening a visible desktop window:
```powershell
$env:QT_QPA_PLATFORM="offscreen"
.\.venv\Scripts\python.exe -m vtx_studio --smoke-screenshot .\smoke_shots
```

---

## Architecture Overview

| Module | Responsibility |
| --- | --- |
| `vtx_studio/main.py` | Pure raster entry point, `StudioContext` wiring, CLI (`--data-dir`, `--smoke-screenshot`) |
| `vtx_studio/core/` | Data models (`models.py`), persistent `MediaVault` & SQLite `ProjectStore` (`vault.py`), 80-step Undo/Redo `StudioStore` (`state_bus.py`), FFmpeg discovery & PCM decoding (`ffmpeg_utils.py`) |
| `vtx_studio/audio/` | Stateful 48 kHz NumPy/SciPy DSP (`dsp.py`), ITU-R BS.1770 metering (`metering.py`), unified live/offline mixer (`mixer.py`), independent Radio Deck (`radio.py`), Sound Design/Vehicle/Scene/Takes (`sound_design.py`), Multi-Track Recorder (`recorder.py`) |
| `vtx_studio/video/` | Pure CPU FFmpeg/Pillow frame decoder (`decoder.py`), multi-track compositor/grader/titles/reactive HUD (`compositor.py`), RGB Parade/Waveform/Histogram scopes (`scopes.py`), unified FFmpeg exporter (`exporter.py`) |
| `vtx_studio/ui/` | `VTXMainWindow` 5-tab permanently mounted shell (`main_window.py`), custom raster widgets (`widgets.py`), cockpit theme (`theme.py`), and all 5 workspaces (`edit_workspace.py`, `video_design_workspace.py`, `radio_workspace.py`, `sound_design_workspace.py`, `mix_export_workspace.py`) |
| `tests/` | Persistence, Audio/DSP/Recorder, Video/Zero-WebGL/Exporter, and headless PySide6 GUI integration tests |

---

## Legacy Web Prototype Files

The legacy Cloudflare Sites / browser prototype files (`src/`, `worker/`, `drizzle/`, `scripts/`, `package.json`) remain untouched in the repository for archival reference and legacy build compatibility (`npm run build`). Active desktop development and execution live in `vtx_studio/`.
