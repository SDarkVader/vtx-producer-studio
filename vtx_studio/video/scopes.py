"""Pure NumPy CPU broadcast video scopes (RGB Parade, Luma Waveform, Histogram).

ZERO WebGL, ZERO OpenGL — returns contiguous uint8 RGB (H, W, 3) arrays ready for QImage.
"""

from __future__ import annotations

from functools import lru_cache

import numpy as np

_BG_RGB = np.array([10, 15, 21], dtype=np.uint8)
_GRID_MAJOR = np.array([34, 52, 64], dtype=np.uint8)
_GRID_MINOR = np.array([22, 34, 44], dtype=np.uint8)
_DIVIDER = np.array([44, 68, 82], dtype=np.uint8)


def _normalize_frame_u8(frame_rgb: np.ndarray | None) -> np.ndarray | None:
    if frame_rgb is None:
        return None
    arr = np.asarray(frame_rgb)
    if arr.ndim != 3 or arr.shape[2] < 3 or arr.shape[0] == 0 or arr.shape[1] == 0:
        return None
    if arr.dtype != np.uint8:
        if np.issubdtype(arr.dtype, np.floating) and float(np.max(arr)) <= 1.5:
            arr = np.clip(arr[:, :, :3] * 255.0 + 0.5, 0, 255).astype(np.uint8)
        else:
            arr = np.clip(arr[:, :, :3], 0, 255).astype(np.uint8)
    else:
        arr = arr[:, :, :3]
    return arr


@lru_cache(maxsize=32)
def _cached_scope_template(kind: str, width: int, height: int) -> tuple[np.ndarray, int, int]:
    """Build and cache the static broadcast graticule background canvas for a scope kind & size."""
    w = max(48, int(width))
    h = max(32, int(height))
    canvas = np.empty((h, w, 3), dtype=np.uint8)
    canvas[:, :] = _BG_RGB

    pad_top = max(4, int(round(h * 0.05)))
    pad_bot = max(4, int(round(h * 0.05)))
    plot_h = max(8, h - pad_top - pad_bot)

    # Horizontal IRE lines at 0, 25, 50, 75, 100%
    for ire in (0.0, 0.25, 0.50, 0.75, 1.0):
        y = pad_top + int(round((1.0 - ire) * (plot_h - 1)))
        y = max(0, min(h - 1, y))
        col = _GRID_MAJOR if ire in (0.0, 0.50, 1.0) else _GRID_MINOR
        canvas[y, :, :] = col

    # Subtle border
    canvas[0, :, :] = _GRID_MINOR
    canvas[-1, :, :] = _GRID_MINOR
    canvas[:, 0, :] = _GRID_MINOR
    canvas[:, -1, :] = _GRID_MINOR

    if kind == "parade":
        gap = 4
        inner_w = max(12, w - 8 - gap * 2)
        col_w = max(4, inner_w // 3)
        x_starts = (4, 4 + col_w + gap, 4 + (col_w + gap) * 2)
        for sep_x in (x_starts[1] - gap // 2, x_starts[2] - gap // 2):
            if 0 <= sep_x < w:
                canvas[pad_top : pad_top + plot_h, sep_x, :] = _DIVIDER
    elif kind == "luma":
        for q in (0.25, 0.5, 0.75):
            vx = int(round(w * q))
            if 0 <= vx < w:
                canvas[pad_top : pad_top + plot_h : 3, vx, :] = _GRID_MINOR
    elif kind == "hist":
        x0 = 4
        pw = max(16, w - 8)
        for frac in (0.25, 0.50, 0.75):
            vx = x0 + int(round(frac * (pw - 1)))
            if 0 <= vx < w:
                canvas[pad_top : pad_top + plot_h, vx, :] = _GRID_MINOR

    canvas.setflags(write=False)
    return canvas, pad_top, plot_h


def _make_scope_canvas(width: int, height: int, kind: str = "base") -> tuple[np.ndarray, int, int]:
    tmpl, pad_top, plot_h = _cached_scope_template(kind, max(48, int(width)), max(32, int(height)))
    return tmpl.copy(), pad_top, plot_h


@lru_cache(maxsize=64)
def _col_indices_cache(src_w: int, plot_w: int) -> np.ndarray:
    arr = np.linspace(0, src_w - 1, plot_w).astype(np.int32)
    arr.setflags(write=False)
    return arr


@lru_cache(maxsize=64)
def _y_bin_lut(plot_h: int) -> np.ndarray:
    lut = np.clip(((255 - np.arange(256, dtype=np.int32)) * (plot_h - 1)) // 255, 0, plot_h - 1)
    lut.setflags(write=False)
    return lut


@lru_cache(maxsize=64)
def _trace_blend_luts(
    n_rows: int,
    base_color: tuple[float, float, float],
    hot_color: tuple[float, float, float],
) -> tuple[np.ndarray, np.ndarray]:
    """Precompute per-count (bg_keep_f32, trace_rgb_f32) LUTs for integer scatter counts 0..n_rows."""
    c = np.arange(n_rows + 1, dtype=np.float32)
    scale = max(1.0, n_rows * 0.14)
    d = np.clip(np.log1p(c * np.float32(6.0 / scale)) / np.float32(np.log1p(6.0)), 0.0, 1.0)
    bg_keep = (1.0 - d * np.float32(0.75)).astype(np.float32)
    hot = np.clip((d - np.float32(0.65)) / np.float32(0.35), 0.0, 1.0)[:, None]
    bc = np.array(base_color, dtype=np.float32)[None, :]
    hc = np.array(hot_color, dtype=np.float32)[None, :]
    trace_rgb = (bc * (1.0 - hot * np.float32(0.65)) + hc * (hot * np.float32(0.65))) * np.sqrt(d)[:, None]
    bg_keep.setflags(write=False)
    trace_rgb.setflags(write=False)
    return bg_keep, trace_rgb


def _accumulate_and_blend_counts(
    cols_u8: np.ndarray,
    canvas: np.ndarray,
    y0: int,
    x0: int,
    plot_h: int,
    base_color: tuple[float, float, float],
    hot_color: tuple[float, float, float] = (245.0, 252.0, 255.0),
) -> None:
    """Accumulate scatter counts from pre-subsampled (n_rows, plot_w) uint8 array & blend onto canvas."""
    n_rows, plot_w = cols_u8.shape
    y_bins = _y_bin_lut(plot_h)[cols_u8]
    x_row = np.arange(plot_w, dtype=np.int32)[None, :]
    flat_idx = (y_bins * plot_w + x_row).ravel()
    counts = np.bincount(flat_idx, minlength=plot_h * plot_w).reshape((plot_h, plot_w))

    nz_y, nz_x = np.nonzero(counts)
    if nz_y.size == 0:
        return

    nz_c = counts[nz_y, nz_x]
    bg_keep_lut, trace_rgb_lut = _trace_blend_luts(n_rows, base_color, hot_color)
    # Clamp indices defensively in case counts ever exceed n_rows
    np.minimum(nz_c, n_rows, out=nz_c)

    roi = canvas[y0 : y0 + plot_h, x0 : x0 + plot_w, :]
    bg_px = roi[nz_y, nz_x, :].astype(np.float32)
    blended = bg_px * bg_keep_lut[nz_c, None] + trace_rgb_lut[nz_c]
    np.clip(blended, 0.0, 255.0, out=blended)
    roi[nz_y, nz_x, :] = (blended + np.float32(0.5)).astype(np.uint8)


def render_rgb_parade(frame_rgb: np.ndarray | None, width: int = 360, height: int = 180) -> np.ndarray:
    """Render side-by-side R, G, B column parade scope with 0/25/50/75/100% IRE graticule."""
    canvas, pad_top, plot_h = _make_scope_canvas(width, height, kind="parade")
    _, w = canvas.shape[:2]

    arr = _normalize_frame_u8(frame_rgb)
    if arr is None:
        return np.ascontiguousarray(canvas, dtype=np.uint8)

    gap = 4
    inner_w = max(12, w - 8 - gap * 2)
    col_w = max(4, inner_w // 3)
    x_starts = (4, 4 + col_w + gap, 4 + (col_w + gap) * 2)

    src_h, src_w = arr.shape[:2]
    row_step = max(1, src_h // 144)
    sampled_rows = arr[::row_step, :, :]

    colors = (
        ((255.0, 74.0, 74.0), (255.0, 210.0, 200.0)),   # Red
        ((64.0, 232.0, 132.0), (215.0, 255.0, 228.0)),  # Green
        ((72.0, 168.0, 255.0), (215.0, 238.0, 255.0)),  # Blue
    )

    for ch_idx in range(3):
        x0 = x_starts[ch_idx]
        pw = min(col_w, w - x0 - 2)
        if pw < 2:
            continue
        col_idx = _col_indices_cache(src_w, pw)
        cols_u8 = sampled_rows[:, col_idx, ch_idx]
        _accumulate_and_blend_counts(cols_u8, canvas, pad_top, x0, plot_h, colors[ch_idx][0], colors[ch_idx][1])

    return np.ascontiguousarray(canvas, dtype=np.uint8)


def render_luma_waveform(frame_rgb: np.ndarray | None, width: int = 360, height: int = 180) -> np.ndarray:
    """Render Rec.709 Luma waveform trace in VTX cyan over 0/25/50/75/100% IRE graticule."""
    canvas, pad_top, plot_h = _make_scope_canvas(width, height, kind="luma")
    _, w = canvas.shape[:2]

    arr = _normalize_frame_u8(frame_rgb)
    if arr is None:
        return np.ascontiguousarray(canvas, dtype=np.uint8)

    x0 = 4
    pw = max(4, w - 8)
    src_h, src_w = arr.shape[:2]
    row_step = max(1, src_h // 144)
    col_idx = _col_indices_cache(src_w, pw)

    # Subsample FIRST, then compute integer Rec.709 Luma (54*R + 183*G + 19*B + 128) >> 8
    sub = arr[::row_step, col_idx, :]
    luma_u8 = (
        (
            sub[:, :, 0].astype(np.uint16) * np.uint16(54)
            + sub[:, :, 1].astype(np.uint16) * np.uint16(183)
            + sub[:, :, 2].astype(np.uint16) * np.uint16(19)
            + np.uint16(128)
        )
        >> np.uint16(8)
    ).astype(np.uint8)

    _accumulate_and_blend_counts(luma_u8, canvas, pad_top, x0, plot_h, (56.0, 217.0, 192.0), (226.0, 255.0, 250.0))
    return np.ascontiguousarray(canvas, dtype=np.uint8)


def render_histogram(frame_rgb: np.ndarray | None, width: int = 360, height: int = 180) -> np.ndarray:
    """Render 256-bin R/G/B + Rec.709 Luma distribution curves."""
    canvas, pad_top, plot_h = _make_scope_canvas(width, height, kind="hist")
    _, w = canvas.shape[:2]

    x0 = 4
    pw = max(16, w - 8)
    arr = _normalize_frame_u8(frame_rgb)
    if arr is None:
        return np.ascontiguousarray(canvas, dtype=np.uint8)

    # Subsample for ultra-fast histogram even on 1080p/4K frames
    step_y = max(1, arr.shape[0] // 180)
    step_x = max(1, arr.shape[1] // 240)
    sub = arr[::step_y, ::step_x, :]

    r = sub[:, :, 0]
    g = sub[:, :, 1]
    b = sub[:, :, 2]

    h_r = np.bincount(r.ravel(), minlength=256).astype(np.float32)
    h_g = np.bincount(g.ravel(), minlength=256).astype(np.float32)
    h_b = np.bincount(b.ravel(), minlength=256).astype(np.float32)
    luma = (
        (
            r.astype(np.uint16) * np.uint16(54)
            + g.astype(np.uint16) * np.uint16(183)
            + b.astype(np.uint16) * np.uint16(19)
            + np.uint16(128)
        )
        >> np.uint16(8)
    ).astype(np.uint8)
    h_y = np.bincount(luma.ravel(), minlength=256).astype(np.float32)

    # Soften single-bin spikes using 99.2nd-percentile normalization + gentle lift
    peak = max(
        float(np.percentile(h_r, 99.2)),
        float(np.percentile(h_g, 99.2)),
        float(np.percentile(h_b, 99.2)),
        float(np.percentile(h_y, 99.2)),
        1.0,
    )
    inv_peak = np.float32(1.0 / peak)

    xs_src = np.arange(256, dtype=np.float32)
    xs_dst = np.linspace(0.0, 255.0, pw, dtype=np.float32)

    def _curve_heights(hist: np.ndarray) -> np.ndarray:
        norm = np.clip(hist * inv_peak, 0.0, 1.0)
        lifted = np.power(norm, np.float32(0.72))
        interp = np.interp(xs_dst, xs_src, lifted)
        return np.clip((interp * (plot_h - 1) + 0.5).astype(np.int32), 0, plot_h - 1)

    hr = _curve_heights(h_r)
    hg = _curve_heights(h_g)
    hb = _curve_heights(h_b)
    hy = _curve_heights(h_y)

    # Vectorized integer fill under R, G, B curves
    roi = canvas[pad_top : pad_top + plot_h, x0 : x0 + pw, :].astype(np.uint16)
    y_from_bot = (plot_h - 1) - np.arange(plot_h, dtype=np.int32)[:, None]

    roi[:, :, 0] += (y_from_bot <= hr[None, :]).astype(np.uint16) * np.uint16(135)
    roi[:, :, 1] += (y_from_bot <= hg[None, :]).astype(np.uint16) * np.uint16(135)
    roi[:, :, 2] += (y_from_bot <= hb[None, :]).astype(np.uint16) * np.uint16(155)
    np.minimum(roi, 255, out=roi)

    roi_u8 = roi.astype(np.uint8)
    x_idx = np.arange(pw, dtype=np.int32)
    for curve, col in (
        (hr, (255, 96, 96)),
        (hg, (92, 240, 148)),
        (hb, (96, 182, 255)),
        (hy, (218, 250, 246)),
    ):
        ys = (plot_h - 1) - curve
        roi_u8[ys, x_idx, 0] = np.maximum(roi_u8[ys, x_idx, 0], col[0])
        roi_u8[ys, x_idx, 1] = np.maximum(roi_u8[ys, x_idx, 1], col[1])
        roi_u8[ys, x_idx, 2] = np.maximum(roi_u8[ys, x_idx, 2], col[2])

    canvas[pad_top : pad_top + plot_h, x0 : x0 + pw, :] = roi_u8
    return np.ascontiguousarray(canvas, dtype=np.uint8)
