"""Pure CPU NumPy + Pillow multi-track video compositor, color grader, transitions, titles,
audio-reactive HUD & non-blocking AsyncVideoRenderer.

ZERO WebGL, ZERO OpenGL, ZERO browser APIs.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from vtx_studio.video.decoder import FrameDecoder
from vtx_studio.video.scopes import (
    render_histogram,
    render_luma_waveform,
    render_rgb_parade,
)

_log = logging.getLogger("vtx_studio.video.compositor")


def _get(obj: Any, attr: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(attr, default)
    return getattr(obj, attr, default)


def _ov_get(ov: dict[str, float], prop: str, fallback: Any, prefix: str = "") -> float:
    """Resolve a keyframe override supporting bare prop names and optional dotted/alias names."""
    if ov:
        if prop in ov:
            return float(ov[prop])
        if prefix:
            prefixed = f"{prefix}.{prop}"
            if prefixed in ov:
                return float(ov[prefixed])
        # Common position aliases
        if prop == "x" and "position_x" in ov:
            return float(ov["position_x"])
        if prop == "y" and "position_y" in ov:
            return float(ov["position_y"])
    return float(fallback if fallback is not None else 0.0)


def _norm_unit(value: float, threshold: float = 2.5) -> float:
    """Accept normalized [-1..1] values natively, or percentage [-100..100] values gracefully."""
    v = float(value)
    if abs(v) > threshold:
        return v / 100.0
    return v


def _parse_hex_color(hex_str: str, default: tuple[int, int, int] = (56, 217, 192)) -> tuple[int, int, int]:
    if not isinstance(hex_str, str):
        return default
    s = hex_str.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        return default
    try:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# Cinematic Look Presets (10 primary looks + legacy aliases)
# ---------------------------------------------------------------------------
LOOK_PRESETS: dict[str, dict[str, Any]] = {
    "neutral": {
        "label": "Neutral",
        "gain": (1.0, 1.0, 1.0),
        "lift": (0.0, 0.0, 0.0),
        "contrast": 0.0,
        "saturation": 0.0,
        "shadow_tint": (0.0, 0.0, 0.0),
        "highlight_tint": (0.0, 0.0, 0.0),
        "vignette": 0.0,
    },
    "amber": {
        "label": "VTX Amber",
        "gain": (1.08, 1.01, 0.90),
        "lift": (0.015, 0.005, -0.015),
        "contrast": 0.14,
        "saturation": 0.10,
        "shadow_tint": (-0.02, 0.01, 0.04),
        "highlight_tint": (0.09, 0.04, -0.05),
        "vignette": 0.22,
    },
    "clean": {
        "label": "Studio Clean",
        "gain": (1.01, 1.02, 1.02),
        "lift": (0.005, 0.005, 0.008),
        "contrast": 0.08,
        "saturation": 0.06,
        "shadow_tint": (0.0, 0.005, 0.01),
        "highlight_tint": (0.01, 0.01, 0.0),
        "vignette": 0.06,
    },
    "teal": {
        "label": "Teal & Orange",
        "gain": (1.05, 1.01, 0.98),
        "lift": (-0.02, 0.015, 0.03),
        "contrast": 0.18,
        "saturation": 0.16,
        "shadow_tint": (-0.07, 0.04, 0.08),
        "highlight_tint": (0.10, 0.04, -0.07),
        "vignette": 0.30,
    },
    "noir": {
        "label": "Film Noir",
        "gain": (0.98, 0.98, 0.98),
        "lift": (-0.02, -0.02, -0.02),
        "contrast": 0.42,
        "saturation": -1.0,
        "shadow_tint": (0.0, 0.0, 0.01),
        "highlight_tint": (0.01, 0.01, 0.0),
        "vignette": 0.55,
    },
    "warm": {
        "label": "Golden Warm",
        "gain": (1.10, 1.03, 0.88),
        "lift": (0.02, 0.008, -0.01),
        "contrast": 0.08,
        "saturation": 0.15,
        "shadow_tint": (0.03, 0.01, -0.02),
        "highlight_tint": (0.09, 0.05, -0.04),
        "vignette": 0.18,
    },
    "crisp": {
        "label": "Cold Crisp",
        "gain": (0.94, 1.00, 1.08),
        "lift": (-0.01, 0.0, 0.025),
        "contrast": 0.20,
        "saturation": -0.18,
        "shadow_tint": (-0.03, 0.01, 0.06),
        "highlight_tint": (-0.02, 0.02, 0.05),
        "vignette": 0.24,
    },
    "bleach": {
        "label": "Bleach Bypass",
        "gain": (1.02, 1.02, 1.00),
        "lift": (-0.02, -0.015, -0.01),
        "contrast": 0.45,
        "saturation": -0.56,
        "shadow_tint": (-0.02, 0.01, 0.03),
        "highlight_tint": (0.03, 0.02, -0.01),
        "vignette": 0.32,
    },
    "day-for-night": {
        "label": "Day for Night",
        "gain": (0.58, 0.72, 1.02),
        "lift": (-0.03, -0.01, 0.03),
        "contrast": 0.16,
        "saturation": -0.28,
        "shadow_tint": (-0.04, 0.0, 0.08),
        "highlight_tint": (-0.03, 0.01, 0.07),
        "vignette": 0.46,
    },
    "anamorphic-matte": {
        "label": "Anamorphic Matte",
        "gain": (1.02, 1.01, 0.99),
        "lift": (0.0, 0.0, 0.005),
        "contrast": 0.12,
        "saturation": 0.04,
        "shadow_tint": (-0.01, 0.005, 0.02),
        "highlight_tint": (0.02, 0.01, -0.01),
        "vignette": 0.15,
        "cinema_bars": True,
    },
}

_LOOK_ALIASES: dict[str, str] = {
    "original": "neutral",
    "none": "neutral",
    "teal-orange": "teal",
    "cold-steel": "crisp",
    "golden-hour": "warm",
    "bleach-bypass": "bleach",
}


def resolve_look_preset(name: str | None) -> dict[str, Any]:
    key = str(name or "neutral").strip().lower()
    key = _LOOK_ALIASES.get(key, key)
    return LOOK_PRESETS.get(key, LOOK_PRESETS["neutral"])


# ---------------------------------------------------------------------------
# Keyframe Interpolation
# ---------------------------------------------------------------------------
def _apply_easing(t: float, easing: str) -> float:
    u = max(0.0, min(1.0, float(t)))
    e = str(easing or "linear").strip().lower()
    if e == "ease_in":
        return u * u
    if e == "ease_out":
        return 1.0 - (1.0 - u) * (1.0 - u)
    if e == "ease_in_out":
        return u * u * (3.0 - 2.0 * u)
    return u


def evaluate_keyframes(clip: Any, local_time_s: float) -> dict[str, float]:
    """Evaluate all keyframed properties at local_time_s (seconds since clip start)."""
    kfs = _get(clip, "keyframes", None)
    if not kfs:
        return {}

    by_prop: dict[str, list[tuple[float, float, str]]] = {}
    for kf in kfs:
        prop = str(_get(kf, "prop", "") or "").strip()
        if not prop:
            continue
        t_val = float(_get(kf, "time_s", 0.0) or 0.0)
        val = float(_get(kf, "value", 0.0) or 0.0)
        easing = str(_get(kf, "easing", "linear") or "linear")
        by_prop.setdefault(prop, []).append((t_val, val, easing))

    result: dict[str, float] = {}
    t = float(local_time_s)
    for prop, pts in by_prop.items():
        pts.sort(key=lambda item: item[0])
        if len(pts) == 1 or t <= pts[0][0]:
            result[prop] = pts[0][1]
            continue
        if t >= pts[-1][0]:
            result[prop] = pts[-1][1]
            continue
        for i in range(len(pts) - 1):
            t0, v0, e0 = pts[i]
            t1, v1, e1 = pts[i + 1]
            if t0 <= t <= t1:
                span = t1 - t0
                if span <= 1e-9:
                    result[prop] = v1
                else:
                    frac = _apply_easing((t - t0) / span, e1 if e1 != "linear" else e0)
                    result[prop] = v0 + (v1 - v0) * frac
                break
    return result


# ---------------------------------------------------------------------------
# Color Grading (Fused Single-Luma Planar Float32 + Cached Noise Tiles)
# ---------------------------------------------------------------------------
_U8_RAMP = np.arange(256, dtype=np.float32)

_GRAIN_TILE_LOCK = threading.Lock()
_GRAIN_TILE_LARGE: np.ndarray | None = None
_GRAIN_TILE_SMALL: np.ndarray | None = None


def _get_grain_slice(h: int, w: int, frame_seed: int) -> np.ndarray:
    """Return a deterministic (h, w) float32 Gaussian film-grain slice without per-frame RNG."""
    global _GRAIN_TILE_LARGE, _GRAIN_TILE_SMALL
    if _GRAIN_TILE_LARGE is None:
        with _GRAIN_TILE_LOCK:
            if _GRAIN_TILE_LARGE is None:
                rng = np.random.default_rng(0x56545847)  # 'VTXG'
                # 1024 x 1536 covers up to 720p+ with zero-copy slicing & huge offset variety
                tile_lg = rng.standard_normal((1024, 1536), dtype=np.float32)
                tile_lg.setflags(write=False)
                tile_sm = tile_lg[:256, :256].copy()
                tile_sm.setflags(write=False)
                _GRAIN_TILE_SMALL = tile_sm
                _GRAIN_TILE_LARGE = tile_lg

    seed_u = (int(frame_seed) * 2654435761) & 0xFFFFFFFF
    lg = _GRAIN_TILE_LARGE
    assert lg is not None
    th, tw = lg.shape
    if h <= th and w <= tw:
        max_oy = th - h
        max_ox = tw - w
        oy = (seed_u % (max_oy + 1)) if max_oy > 0 else 0
        ox = ((seed_u >> 11) % (max_ox + 1)) if max_ox > 0 else 0
        sub = lg[oy : oy + h, ox : ox + w]
        # Flip axes from high seed bits for 4x extra pattern diversity (still zero-copy view)
        if seed_u & 0x10000000:
            sub = sub[::-1, :]
        if seed_u & 0x20000000:
            sub = sub[:, ::-1]
        return sub

    # For 1080p/4K frames larger than large tile, wrap-tile from cached 256x256 tile
    sm = _GRAIN_TILE_SMALL
    assert sm is not None
    oy = seed_u & 255
    ox = (seed_u >> 8) & 255
    ys = (np.arange(h, dtype=np.int32) + oy) & 255
    xs = (np.arange(w, dtype=np.int32) + ox) & 255
    return sm[np.ix_(ys, xs)]


@lru_cache(maxsize=16)
def _radial_vignette_grid(h: int, w: int) -> np.ndarray:
    yy = np.linspace(-1.0, 1.0, h, dtype=np.float32)[:, None]
    xx = np.linspace(-1.0, 1.0, w, dtype=np.float32)[None, :]
    r2 = xx * xx + yy * yy
    out = np.clip(r2 * np.float32(0.55), 0.0, 1.4).astype(np.float32)
    out.setflags(write=False)
    return out


def apply_color_grade(
    frame_rgb: np.ndarray,
    grade: Any,
    frame_seed: int = 0,
    overrides: dict[str, float] | None = None,
) -> np.ndarray:
    """Apply cinematic look and primary/secondary color grading in fused single-luma float32.

    Returns uint8 (H, W, 3) array. Respects `grade.bypass` and neutral defaults immediately
    with ZERO float32 allocations.
    """
    if grade is None and not overrides:
        return frame_rgb
    if bool(_get(grade, "bypass", False)):
        return frame_rgb

    ov = overrides or {}
    look_name = str(_get(grade, "look", "neutral") or "neutral")
    preset = resolve_look_preset(look_name)

    exposure = _ov_get(ov, "exposure", _get(grade, "exposure", 0.0), "grade")
    contrast = _norm_unit(_ov_get(ov, "contrast", _get(grade, "contrast", 0.0), "grade"))
    saturation = _norm_unit(_ov_get(ov, "saturation", _get(grade, "saturation", 0.0), "grade"))
    temperature = _norm_unit(_ov_get(ov, "temperature", _get(grade, "temperature", 0.0), "grade"))
    tint = _norm_unit(_ov_get(ov, "tint", _get(grade, "tint", 0.0), "grade"))
    highlights = _norm_unit(_ov_get(ov, "highlights", _get(grade, "highlights", 0.0), "grade"))
    shadows = _norm_unit(_ov_get(ov, "shadows", _get(grade, "shadows", 0.0), "grade"))
    vignette = max(0.0, _norm_unit(_ov_get(ov, "vignette", _get(grade, "vignette", 0.0), "grade")))
    sharpness = _norm_unit(_ov_get(ov, "sharpness", _get(grade, "sharpness", 0.0), "grade"))
    grain = max(0.0, _norm_unit(_ov_get(ov, "grain", _get(grade, "grain", 0.0), "grade")))

    is_neutral_look = preset is LOOK_PRESETS["neutral"]
    if (
        is_neutral_look
        and abs(exposure) < 1e-4
        and abs(contrast) < 1e-4
        and abs(saturation) < 1e-4
        and abs(temperature) < 1e-4
        and abs(tint) < 1e-4
        and abs(highlights) < 1e-4
        and abs(shadows) < 1e-4
        and vignette < 1e-4
        and sharpness <= 0.001
        and grain < 1e-4
    ):
        return frame_rgb

    # Combine exposure + temperature + tint + look gain/lift into per-channel pre-scale & lift
    exp_mul = (2.0 ** max(-4.0, min(4.0, exposure))) if abs(exposure) > 1e-4 else 1.0
    if abs(temperature) > 1e-4 or abs(tint) > 1e-4:
        temp = max(-1.0, min(1.0, temperature))
        tnt = max(-1.0, min(1.0, tint))
        wb_r = 1.0 + temp * 0.22 + tnt * 0.10
        wb_g = 1.0 + temp * 0.03 - tnt * 0.16
        wb_b = 1.0 - temp * 0.22 + tnt * 0.10
    else:
        wb_r = wb_g = wb_b = 1.0

    p_gain = preset["gain"]
    p_lift = preset["lift"]
    s_tint = preset.get("shadow_tint", (0.0, 0.0, 0.0))
    h_tint = preset.get("highlight_tint", (0.0, 0.0, 0.0))
    cinema_bars = bool(preset.get("cinema_bars", False))

    scale_r = exp_mul * wb_r * float(p_gain[0]) / 255.0
    scale_g = exp_mul * wb_g * float(p_gain[1]) / 255.0
    scale_b = exp_mul * wb_b * float(p_gain[2]) / 255.0
    lift_r = float(p_lift[0])
    lift_g = float(p_lift[1])
    lift_b = float(p_lift[2])

    total_contrast = max(-0.9, min(1.5, contrast + float(preset.get("contrast", 0.0))))
    total_sat = max(-1.0, min(2.0, saturation + float(preset.get("saturation", 0.0))))
    total_vig = max(0.0, min(1.2, vignette + float(preset.get("vignette", 0.0))))

    need_tonal = (abs(highlights) > 1e-4) or (abs(shadows) > 1e-4)
    need_split = (not is_neutral_look) and (
        any(abs(v) > 1e-4 for v in s_tint) or any(abs(v) > 1e-4 for v in h_tint)
    )
    need_sat = abs(total_sat) > 1e-4
    need_sharp = sharpness > 0.001
    need_vig = total_vig > 1e-4
    need_grain = grain > 1e-4

    # Ultra-fast 256-entry uint8 LUT path when only affine ops (exposure/WB/contrast/gain/lift) are active
    if not (need_tonal or need_split or need_sat or need_sharp or need_vig or need_grain):
        c_fac = 1.0 + total_contrast
        c_bias = 0.5 * (1.0 - c_fac)
        lut_r_u8 = np.clip(((_U8_RAMP * scale_r + lift_r) * c_fac + c_bias) * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
        lut_g_u8 = np.clip(((_U8_RAMP * scale_g + lift_g) * c_fac + c_bias) * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
        lut_b_u8 = np.clip(((_U8_RAMP * scale_b + lift_b) * c_fac + c_bias) * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
        out = np.empty_like(frame_rgb)
        out[:, :, 0] = lut_r_u8[frame_rgb[:, :, 0]]
        out[:, :, 1] = lut_g_u8[frame_rgb[:, :, 1]]
        out[:, :, 2] = lut_b_u8[frame_rgb[:, :, 2]]
        if cinema_bars:
            bar = max(1, int(round(out.shape[0] * 0.12)))
            out[:bar, :, :] = 0
            out[-bar:, :, :] = 0
        return out

    h, w = frame_rgb.shape[:2]

    # Single-pass LUT decode from uint8 -> planar float32 (r, g, b) with exposure + WB + gain + lift fused
    lut_r = (_U8_RAMP * np.float32(scale_r) + np.float32(lift_r)).astype(np.float32)
    lut_g = (_U8_RAMP * np.float32(scale_g) + np.float32(lift_g)).astype(np.float32)
    lut_b = (_U8_RAMP * np.float32(scale_b) + np.float32(lift_b)).astype(np.float32)

    r = lut_r[frame_rgb[:, :, 0]]
    g = lut_g[frame_rgb[:, :, 1]]
    b = lut_b[frame_rgb[:, :, 2]]

    # Reusable 2D scratch buffers (allocated only as needed)
    tmp = np.empty((h, w), dtype=np.float32)
    need_luma = need_tonal or need_split or need_sat or need_sharp or need_grain
    luma: np.ndarray | None = None
    lc: np.ndarray | None = None

    if need_luma:
        # Compute Rec.709 luma ONCE!
        luma = np.empty((h, w), dtype=np.float32)
        np.multiply(r, np.float32(0.2126), out=luma)
        np.multiply(g, np.float32(0.7152), out=tmp)
        luma += tmp
        np.multiply(b, np.float32(0.0722), out=tmp)
        luma += tmp

    # Fused Highlights + Shadows + Look Split-Tone (reusing luma, zero np.power!)
    if need_tonal or need_split:
        assert luma is not None
        lc = np.empty((h, w), dtype=np.float32)
        np.clip(luma, 0.0, 1.0, out=lc)

        sh_scalar = max(-1.0, min(1.0, shadows)) * 0.35 if abs(shadows) > 1e-4 else 0.0
        hi_scalar = max(-1.0, min(1.0, highlights)) * 0.35 if abs(highlights) > 1e-4 else 0.0

        sr = sh_scalar + (float(s_tint[0]) if need_split else 0.0)
        sg = sh_scalar + (float(s_tint[1]) if need_split else 0.0)
        sb = sh_scalar + (float(s_tint[2]) if need_split else 0.0)
        hr = hi_scalar + (float(h_tint[0]) if need_split else 0.0)
        hg = hi_scalar + (float(h_tint[1]) if need_split else 0.0)
        hb = hi_scalar + (float(h_tint[2]) if need_split else 0.0)

        # Shadow weights: (1 - luma_c)^2
        if abs(sr) > 1e-5 or abs(sg) > 1e-5 or abs(sb) > 1e-5:
            np.subtract(np.float32(1.0), lc, out=tmp)
            tmp *= tmp
            if abs(sr) > 1e-5:
                r += tmp * np.float32(sr)
            if abs(sg) > 1e-5:
                g += tmp * np.float32(sg)
            if abs(sb) > 1e-5:
                b += tmp * np.float32(sb)
            s_luma_d = 0.2126 * sr + 0.7152 * sg + 0.0722 * sb
            if abs(s_luma_d) > 1e-5:
                luma += tmp * np.float32(s_luma_d)

        # Highlight weights: luma_c^2
        if abs(hr) > 1e-5 or abs(hg) > 1e-5 or abs(hb) > 1e-5:
            np.multiply(lc, lc, out=tmp)
            if abs(hr) > 1e-5:
                r += tmp * np.float32(hr)
            if abs(hg) > 1e-5:
                g += tmp * np.float32(hg)
            if abs(hb) > 1e-5:
                b += tmp * np.float32(hb)
            h_luma_d = 0.2126 * hr + 0.7152 * hg + 0.0722 * hb
            if abs(h_luma_d) > 1e-5:
                luma += tmp * np.float32(h_luma_d)

    # Fused Contrast + Saturation in ONE pass (exact linear-luma identity!)
    c_fac = np.float32(1.0 + total_contrast)
    c_bias = np.float32(0.5 * (1.0 - float(c_fac)))
    sat_mul = np.float32(max(0.0, 1.0 + total_sat))

    if need_sat:
        assert luma is not None
        ch_mul = np.float32(float(c_fac) * float(sat_mul))
        luma_mul = np.float32(float(c_fac) * (1.0 - float(sat_mul)))
        np.multiply(luma, luma_mul, out=tmp)
        if abs(float(c_bias)) > 1e-5:
            tmp += c_bias
        if abs(float(ch_mul) - 1.0) > 1e-5:
            r *= ch_mul
            g *= ch_mul
            b *= ch_mul
        r += tmp
        g += tmp
        b += tmp
        if (need_sharp or need_grain) and abs(total_contrast) > 1e-4:
            luma *= c_fac
            luma += c_bias
    elif abs(total_contrast) > 1e-4:
        r *= c_fac
        r += c_bias
        g *= c_fac
        g += c_bias
        b *= c_fac
        b += c_bias
        if luma is not None and (need_sharp or need_grain):
            luma *= c_fac
            luma += c_bias

    # Luma-only 3x3 unsharp mask — ONLY when sharpness > 0.001 (3x fewer ops & cleaner chroma!)
    if need_sharp:
        assert luma is not None
        if lc is None:
            lc = np.empty((h, w), dtype=np.float32)
        if h >= 3 and w >= 3:
            # Horizontal 3-tap box sum into tmp
            np.add(luma[:, :-2], luma[:, 1:-1], out=tmp[:, 1:-1])
            tmp[:, 1:-1] += luma[:, 2:]
            tmp[:, 0] = luma[:, 0] * np.float32(2.0) + luma[:, 1]
            tmp[:, -1] = luma[:, -1] * np.float32(2.0) + luma[:, -2]
            # Vertical 3-tap box sum into lc
            np.add(tmp[:-2, :], tmp[1:-1, :], out=lc[1:-1, :])
            lc[1:-1, :] += tmp[2:, :]
            lc[0, :] = tmp[0, :] * np.float32(2.0) + tmp[1, :]
            lc[-1, :] = tmp[-1, :] * np.float32(2.0) + tmp[-2, :]
            lc *= np.float32(1.0 / 9.0)
            # Detail = (luma - blurred) * amount
            amount = np.float32(min(2.0, sharpness) * 1.35)
            np.subtract(luma, lc, out=tmp)
            tmp *= amount
            r += tmp
            g += tmp
            b += tmp

    # Vignette (combined look + user)
    if need_vig:
        r2 = _radial_vignette_grid(h, w)
        np.multiply(r2, np.float32(-total_vig * 0.65), out=tmp)
        tmp += np.float32(1.0)
        np.clip(tmp, 0.08, 1.0, out=tmp)
        r *= tmp
        g *= tmp
        b *= tmp

    # Deterministic Film Grain from cached pre-generated noise tile (zero RNG allocation!)
    if need_grain:
        assert luma is not None
        if lc is None:
            lc = np.empty((h, w), dtype=np.float32)
        noise = _get_grain_slice(h, w, frame_seed)
        # Midtone-weighted grain mask: 0.35 + 0.65 * (1 - |2*luma - 1|) = 1.0 - 0.65 * |2*luma - 1|
        np.clip(luma, 0.0, 1.0, out=lc)
        lc *= np.float32(2.0)
        lc -= np.float32(1.0)
        np.abs(lc, out=lc)
        lc *= np.float32(-0.65)
        lc += np.float32(1.0)
        np.multiply(noise, lc, out=tmp)
        tmp *= np.float32(min(1.0, grain) * 0.085)
        r += tmp
        g += tmp
        b += tmp

    # Pack planar float32 back to contiguous uint8 (H, W, 3)
    out = np.empty((h, w, 3), dtype=np.uint8)
    for idx, ch in ((0, r), (1, g), (2, b)):
        np.clip(ch, 0.0, 1.0, out=ch)
        ch *= np.float32(255.0)
        ch += np.float32(0.5)
        out[:, :, idx] = ch

    # Optional anamorphic 2.39:1 cinema matte bars
    if cinema_bars:
        bar = max(1, int(round(h * 0.12)))
        out[:bar, :, :] = 0
        out[-bar:, :, :] = 0

    return out


# ---------------------------------------------------------------------------
# Motion, Crop, Transform & Blend Modes (Single-Pass Pillow AFFINE Warp)
# ---------------------------------------------------------------------------
def _extract_transform_params(
    transform: Any, overrides: dict[str, float] | None
) -> tuple[float, float, float, float, float, bool, bool, float, float, float, float]:
    ov = overrides or {}
    x_pos = _ov_get(ov, "x", _get(transform, "x", 0.0), "transform")
    y_pos = _ov_get(ov, "y", _get(transform, "y", 0.0), "transform")
    scale = max(0.05, min(8.0, _ov_get(ov, "scale", _get(transform, "scale", 1.0) or 1.0, "transform")))
    rotation = _ov_get(ov, "rotation", _get(transform, "rotation", 0.0), "transform")
    raw_op = _get(transform, "opacity", None)
    opacity = max(0.0, min(1.0, _ov_get(ov, "opacity", 1.0 if raw_op is None else raw_op, "transform")))
    flip_h = bool(_get(transform, "flip_h", False))
    flip_v = bool(_get(transform, "flip_v", False))
    crop_l = max(0.0, min(0.49, _norm_unit(_ov_get(ov, "crop_l", _get(transform, "crop_l", 0.0), "transform"), threshold=1.0)))
    crop_r = max(0.0, min(0.49, _norm_unit(_ov_get(ov, "crop_r", _get(transform, "crop_r", 0.0), "transform"), threshold=1.0)))
    crop_t = max(0.0, min(0.49, _norm_unit(_ov_get(ov, "crop_t", _get(transform, "crop_t", 0.0), "transform"), threshold=1.0)))
    crop_b = max(0.0, min(0.49, _norm_unit(_ov_get(ov, "crop_b", _get(transform, "crop_b", 0.0), "transform"), threshold=1.0)))
    return x_pos, y_pos, scale, rotation, opacity, flip_h, flip_v, crop_l, crop_r, crop_t, crop_b


def _compute_affine_coeffs(
    src_w: int,
    src_h: int,
    out_w: int,
    out_h: int,
    x_pos: float,
    y_pos: float,
    scale: float,
    rotation: float,
    flip_h: bool,
    flip_v: bool,
) -> tuple[float, float, float, float, float, float]:
    """Inverse affine mapping (dest -> src) for single-pass Pillow AFFINE warp."""
    dx = x_pos if abs(x_pos) > 2.0 else x_pos * out_w
    dy = y_pos if abs(y_pos) > 2.0 else y_pos * out_h
    cx_s = src_w * 0.5
    cy_s = src_h * 0.5
    cx_d = out_w * 0.5 + dx
    cy_d = out_h * 0.5 + dy

    inv_s = 1.0 / max(1e-4, scale)
    rad = math.radians(rotation)
    cos_t = math.cos(rad)
    sin_t = math.sin(rad)
    sx = -1.0 if flip_h else 1.0
    sy = -1.0 if flip_v else 1.0

    a = sx * inv_s * cos_t
    b = sx * inv_s * sin_t
    c = cx_s - a * cx_d - b * cy_d
    d = sy * inv_s * (-sin_t)
    e = sy * inv_s * cos_t
    f = cy_s - d * cx_d - e * cy_d
    return (a, b, c, d, e, f)


def _apply_transform_rgb_opaque(
    frame_rgb: np.ndarray,
    transform: Any,
    out_w: int,
    out_h: int,
    overrides: dict[str, float] | None = None,
) -> np.ndarray:
    """Fast uint8 RGB single-pass AFFINE transform for an opaque bottom layer over black."""
    x_pos, y_pos, scale, rotation, _, flip_h, flip_v, crop_l, crop_r, crop_t, crop_b = _extract_transform_params(
        transform, overrides
    )
    h, w = frame_rgb.shape[:2]
    is_identity = (
        w == out_w
        and h == out_h
        and abs(x_pos) < 1e-4
        and abs(y_pos) < 1e-4
        and abs(scale - 1.0) < 1e-4
        and abs(rotation) < 1e-3
        and not flip_h
        and not flip_v
        and crop_l < 1e-4
        and crop_r < 1e-4
        and crop_t < 1e-4
        and crop_b < 1e-4
    )
    if is_identity:
        return frame_rgb

    src = frame_rgb
    if crop_l > 1e-4 or crop_r > 1e-4 or crop_t > 1e-4 or crop_b > 1e-4:
        src = frame_rgb.copy()
        x0 = int(round(w * crop_l))
        x1 = max(x0 + 1, int(round(w * (1.0 - crop_r))))
        y0 = int(round(h * crop_t))
        y1 = max(y0 + 1, int(round(h * (1.0 - crop_b))))
        if y0 > 0:
            src[:y0, :, :] = 0
        if y1 < h:
            src[y1:, :, :] = 0
        if x0 > 0:
            src[:, :x0, :] = 0
        if x1 < w:
            src[:, x1:, :] = 0

    coeffs = _compute_affine_coeffs(w, h, out_w, out_h, x_pos, y_pos, scale, rotation, flip_h, flip_v)
    im = Image.fromarray(src, mode="RGB")
    warped = im.transform((out_w, out_h), Image.Transform.AFFINE, coeffs, resample=Image.Resampling.BILINEAR)
    return np.asarray(warped, dtype=np.uint8)


def _apply_transform_to_canvas(
    frame_rgb: np.ndarray,
    alpha_u8: np.ndarray | None,
    transform: Any,
    out_w: int,
    out_h: int,
    overrides: dict[str, float] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Apply crop, flip, scale, rotation, and position X/Y onto an (out_h, out_w) canvas.

    Uses a single C-level Pillow AFFINE transform instead of separate resize+rotate+paste.
    Returns (layer_rgb_f32 [H,W,3], layer_alpha_f32 [H,W]) in [0.0, 1.0].
    """
    x_pos, y_pos, scale, rotation, opacity, flip_h, flip_v, crop_l, crop_r, crop_t, crop_b = _extract_transform_params(
        transform, overrides
    )
    h, w = frame_rgb.shape[:2]

    # Identity fast path
    is_identity = (
        w == out_w
        and h == out_h
        and abs(x_pos) < 1e-4
        and abs(y_pos) < 1e-4
        and abs(scale - 1.0) < 1e-4
        and abs(rotation) < 1e-3
        and not flip_h
        and not flip_v
        and crop_l < 1e-4
        and crop_r < 1e-4
        and crop_t < 1e-4
        and crop_b < 1e-4
    )
    if is_identity:
        rgb_f = frame_rgb.astype(np.float32) * np.float32(1.0 / 255.0)
        if alpha_u8 is not None:
            a_f = alpha_u8.astype(np.float32) * np.float32(opacity / 255.0)
        else:
            a_f = np.full((out_h, out_w), np.float32(opacity), dtype=np.float32)
        return rgb_f, a_f

    # Build working RGBA array once
    rgba = np.empty((h, w, 4), dtype=np.uint8)
    rgba[:, :, :3] = frame_rgb
    if alpha_u8 is not None:
        rgba[:, :, 3] = alpha_u8
    else:
        rgba[:, :, 3] = 255

    # Fractional crop via alpha masking
    if crop_l > 1e-4 or crop_r > 1e-4 or crop_t > 1e-4 or crop_b > 1e-4:
        x0 = int(round(w * crop_l))
        x1 = max(x0 + 1, int(round(w * (1.0 - crop_r))))
        y0 = int(round(h * crop_t))
        y1 = max(y0 + 1, int(round(h * (1.0 - crop_b))))
        if y0 > 0:
            rgba[:y0, :, 3] = 0
        if y1 < h:
            rgba[y1:, :, 3] = 0
        if x0 > 0:
            rgba[:, :x0, 3] = 0
        if x1 < w:
            rgba[:, x1:, 3] = 0

    coeffs = _compute_affine_coeffs(w, h, out_w, out_h, x_pos, y_pos, scale, rotation, flip_h, flip_v)
    im = Image.fromarray(rgba, mode="RGBA")
    warped = im.transform((out_w, out_h), Image.Transform.AFFINE, coeffs, resample=Image.Resampling.BILINEAR)
    out_u8 = np.asarray(warped, dtype=np.uint8)

    inv255 = np.float32(1.0 / 255.0)
    rgb_f = out_u8[:, :, :3].astype(np.float32) * inv255
    a_f = out_u8[:, :, 3].astype(np.float32) * np.float32(opacity / 255.0)
    return rgb_f, a_f


def _blend_rgb(base: np.ndarray, top: np.ndarray, mode: str) -> np.ndarray:
    m = str(mode or "normal").strip().lower()
    if m == "screen":
        return 1.0 - (1.0 - base) * (1.0 - top)
    if m == "multiply":
        return base * top
    if m == "overlay":
        return np.where(base < 0.5, 2.0 * base * top, 1.0 - 2.0 * (1.0 - base) * (1.0 - top))
    if m == "lighten":
        return np.maximum(base, top)
    if m == "darken":
        return np.minimum(base, top)
    return top


def _apply_transition(
    base_rgb: np.ndarray,
    layer_rgb: np.ndarray,
    layer_alpha: np.ndarray,
    trans_type: str,
    progress: float,
    is_out: bool,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Apply transition effect for progress in [0.0, 1.0] (0 = hidden, 1 = fully visible)."""
    t_type = str(trans_type or "cut").strip().lower()
    p = max(0.0, min(1.0, float(progress)))
    if t_type == "cut" or p >= 0.9999:
        return base_rgb, layer_rgb, layer_alpha

    smooth_p = p * p * (3.0 - 2.0 * p)
    _, w = layer_rgb.shape[:2]

    if t_type == "cross_dissolve":
        return base_rgb, layer_rgb, layer_alpha * np.float32(smooth_p)

    if t_type == "dip_to_black":
        cov = np.clip(layer_alpha, 0.0, 1.0)[:, :, None]
        if smooth_p < 0.5:
            dip = np.float32(smooth_p * 2.0)
            return base_rgb * (1.0 - cov * dip), layer_rgb, layer_alpha * np.float32(0.0)
        reveal = np.float32((smooth_p - 0.5) * 2.0)
        return base_rgb * (1.0 - cov), layer_rgb * reveal, layer_alpha

    if t_type == "wipe_left":
        x_norm = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]
        edge = 1.0 - smooth_p
        feather = 0.025
        if is_out:
            mask = np.clip((smooth_p - x_norm) / feather + 0.5, 0.0, 1.0)
        else:
            mask = np.clip((x_norm - edge) / feather + 0.5, 0.0, 1.0)
        return base_rgb, layer_rgb, layer_alpha * mask

    if t_type == "wipe_right":
        x_norm = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]
        feather = 0.025
        if not is_out:
            mask = np.clip((smooth_p - x_norm) / feather + 0.5, 0.0, 1.0)
        else:
            mask = np.clip((x_norm - (1.0 - smooth_p)) / feather + 0.5, 0.0, 1.0)
        return base_rgb, layer_rgb, layer_alpha * mask

    if t_type == "slide_left":
        shift = int(round((1.0 - smooth_p) * w)) if not is_out else -int(round((1.0 - smooth_p) * w))
        if shift == 0:
            return base_rgb, layer_rgb, layer_alpha
        new_rgb = np.zeros_like(layer_rgb)
        new_a = np.zeros_like(layer_alpha)
        if 0 < shift < w:
            new_rgb[:, shift:, :] = layer_rgb[:, : w - shift, :]
            new_a[:, shift:] = layer_alpha[:, : w - shift]
        elif shift < 0 and (-shift) < w:
            s = -shift
            new_rgb[:, : w - s, :] = layer_rgb[:, s:, :]
            new_a[:, : w - s] = layer_alpha[:, s:]
        return base_rgb, new_rgb, new_a

    # Default fallback: cross dissolve
    return base_rgb, layer_rgb, layer_alpha * np.float32(smooth_p)


# ---------------------------------------------------------------------------
# Typography & Titles / Lower-Thirds
# ---------------------------------------------------------------------------
@lru_cache(maxsize=32)
def _load_font(size: int, bold: bool = False, mono: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    px = max(8, int(round(size)))
    candidates: list[str] = []
    if mono:
        candidates.extend([
            r"C:\Windows\Fonts\consolab.ttf" if bold else r"C:\Windows\Fonts\consola.ttf",
            r"C:\Windows\Fonts\lucon.ttf",
        ])
    else:
        candidates.extend([
            r"C:\Windows\Fonts\segoeuib.ttf" if bold else r"C:\Windows\Fonts\segoeui.ttf",
            r"C:\Windows\Fonts\arialbd.ttf" if bold else r"C:\Windows\Fonts\arial.ttf",
            r"C:\Windows\Fonts\calibri.ttf",
        ])
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, px)
            except Exception:
                pass
    return ImageFont.load_default()


def _collect_active_titles(titles: list[Any] | None, time_s: float) -> list[tuple[Any, float]]:
    active: list[tuple[Any, float]] = []
    for title in titles or []:
        if not bool(_get(title, "enabled", True)):
            continue
        start_s = float(_get(title, "start_s", 0.0) or 0.0)
        dur_s = float(_get(title, "duration_s", 5.0) or 0.0)
        if dur_s <= 0.0 or time_s < start_s or time_s > start_s + dur_s:
            continue
        fade_s = max(0.0, float(_get(title, "fade_s", 0.4) or 0.0))
        local = time_s - start_s
        alpha = 1.0
        if fade_s > 1e-4:
            if local < fade_s:
                alpha = min(alpha, local / fade_s)
            rem = dur_s - local
            if rem < fade_s:
                alpha = min(alpha, rem / fade_s)
        alpha = max(0.0, min(1.0, alpha))
        if alpha > 0.005:
            active.append((title, alpha))
    return active


def _draw_titles_on(
    draw: ImageDraw.ImageDraw,
    active: list[tuple[Any, float]],
    out_w: int,
    out_h: int,
) -> None:
    scale = out_h / 720.0
    for title, fade_alpha in active:
        text = str(_get(title, "text", "") or "").strip()
        subtitle = str(_get(title, "subtitle", "") or "").strip()
        if not text and not subtitle:
            continue

        nx = max(0.05, min(0.95, float(_get(title, "x", 0.5) or 0.5)))
        ny = max(0.05, min(0.95, float(_get(title, "y", 0.85) or 0.85)))
        font_sz = max(12, int(round(float(_get(title, "font_size", 36) or 36) * scale)))
        sub_sz = max(10, int(round(font_sz * 0.56)))

        fg_rgb = _parse_hex_color(_get(title, "color", "#eef7f8"), (238, 247, 248))
        acc_rgb = _parse_hex_color(_get(title, "accent", "#f0a830"), (240, 168, 48))
        bg_alpha = max(0.0, min(1.0, float(_get(title, "bg_alpha", 0.65) or 0.65))) * fade_alpha

        font_main = _load_font(font_sz, bold=True)
        font_sub = _load_font(sub_sz, bold=False)

        main_box = draw.textbbox((0, 0), text, font=font_main) if text else (0, 0, 0, 0)
        main_w = main_box[2] - main_box[0]
        main_h = main_box[3] - main_box[1]

        sub_box = draw.textbbox((0, 0), subtitle, font=font_sub) if subtitle else (0, 0, 0, 0)
        sub_w = sub_box[2] - sub_box[0]
        sub_h = sub_box[3] - sub_box[1]

        pad_x = max(12, int(round(20 * scale)))
        pad_y = max(8, int(round(12 * scale)))
        bar_w = max(3, int(round(5 * scale)))
        bar_gap = max(8, int(round(12 * scale)))
        line_gap = max(4, int(round(6 * scale))) if (text and subtitle) else 0

        content_w = max(main_w, sub_w)
        content_h = main_h + line_gap + sub_h
        box_w = pad_x * 2 + bar_w + bar_gap + content_w
        box_h = pad_y * 2 + content_h

        cx = int(round(nx * out_w))
        cy = int(round(ny * out_h))
        x0 = max(6, min(out_w - box_w - 6, cx - box_w // 2))
        y0 = max(6, min(out_h - box_h - 6, cy - box_h // 2))
        x1 = x0 + box_w
        y1 = y0 + box_h

        radius = max(4, int(round(10 * scale)))
        if bg_alpha > 0.01:
            bg_fill = (10, 16, 22, int(round(bg_alpha * 255)))
            border_col = (*acc_rgb, int(round(fade_alpha * 110)))
            draw.rounded_rectangle(
                [x0, y0, x1, y1],
                radius=radius,
                fill=bg_fill,
                outline=border_col,
                width=max(1, int(round(scale))),
            )

        bx0 = x0 + pad_x
        by0 = y0 + pad_y
        by1 = y1 - pad_y
        draw.rounded_rectangle(
            [bx0, by0, bx0 + bar_w, by1],
            radius=max(1, bar_w // 2),
            fill=(*acc_rgb, int(round(fade_alpha * 255))),
        )

        tx = bx0 + bar_w + bar_gap
        ty = y0 + pad_y
        fg_a = int(round(fade_alpha * 255))
        shadow_a = int(round(fade_alpha * 160))
        sh_off = max(1, int(round(1.5 * scale)))

        if text:
            draw.text((tx + sh_off, ty - main_box[1] + sh_off), text, font=font_main, fill=(0, 0, 0, shadow_a))
            draw.text((tx, ty - main_box[1]), text, font=font_main, fill=(*fg_rgb, fg_a))
            ty += main_h + line_gap

        if subtitle:
            sub_col = (
                int(fg_rgb[0] * 0.78 + acc_rgb[0] * 0.22),
                int(fg_rgb[1] * 0.78 + acc_rgb[1] * 0.22),
                int(fg_rgb[2] * 0.78 + acc_rgb[2] * 0.22),
                int(round(fade_alpha * 230)),
            )
            draw.text((tx + sh_off, ty - sub_box[1] + sh_off), subtitle, font=font_sub, fill=(0, 0, 0, shadow_a))
            draw.text((tx, ty - sub_box[1]), subtitle, font=font_sub, fill=sub_col)


def _render_titles(
    canvas_rgb_u8: np.ndarray,
    titles: list[Any],
    time_s: float,
    out_w: int,
    out_h: int,
) -> np.ndarray:
    active = _collect_active_titles(titles, time_s)
    if not active:
        return canvas_rgb_u8
    base_im = Image.fromarray(canvas_rgb_u8, mode="RGB")
    overlay = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
    _draw_titles_on(ImageDraw.Draw(overlay), active, out_w, out_h)
    base_im.paste(overlay, (0, 0), overlay)
    return np.asarray(base_im, dtype=np.uint8)


# ---------------------------------------------------------------------------
# Audio-Reactive Cockpit Visualizer Layer
# ---------------------------------------------------------------------------
def _extract_reactive_values(
    snapshot: dict[str, Any] | None, sensitivity: float
) -> tuple[np.ndarray, float, float, float, float, float]:
    sens = max(0.1, min(4.0, float(sensitivity)))
    if not snapshot:
        bands = np.full(32, 0.03, dtype=np.float32)
        return bands, 0.02, 0.03, 0.02, 0.02, 0.02

    raw_bands = snapshot.get("bands_32") or snapshot.get("bands_14")
    if raw_bands is not None and len(raw_bands) > 0:
        arr = np.asarray(raw_bands, dtype=np.float32)
        if arr.size != 32:
            arr = np.interp(
                np.linspace(0.0, max(1, arr.size - 1), 32),
                np.arange(arr.size, dtype=np.float32),
                arr,
            ).astype(np.float32)
        bands = np.clip(arr * sens, 0.0, 1.0)
    else:
        rms_v = float(snapshot.get("rms", 0.0) or 0.0) * sens
        bands = np.full(32, min(1.0, rms_v), dtype=np.float32)

    rms = float(np.clip(float(snapshot.get("rms", float(np.mean(bands))) or 0.0) * sens, 0.0, 1.0))
    peak = float(np.clip(float(snapshot.get("peak", float(np.max(bands))) or 0.0) * sens, 0.0, 1.0))
    bass = float(np.clip(float(snapshot.get("bass", float(np.mean(bands[:7]))) or 0.0) * sens, 0.0, 1.0))
    mid = float(np.clip(float(snapshot.get("mid", float(np.mean(bands[7:21]))) or 0.0) * sens, 0.0, 1.0))
    treble = float(np.clip(float(snapshot.get("treble", float(np.mean(bands[21:]))) or 0.0) * sens, 0.0, 1.0))
    return bands, rms, peak, bass, mid, treble


def _draw_audio_reactive_on(
    draw: ImageDraw.ImageDraw,
    cfg: Any,
    snapshot: dict[str, Any] | None,
    time_s: float,
    out_w: int,
    out_h: int,
) -> bool:
    if cfg is None or not bool(_get(cfg, "enabled", False)):
        return False

    style = str(_get(cfg, "style", "spectrum_bars") or "spectrum_bars").strip().lower()
    sensitivity = float(_get(cfg, "sensitivity", 1.0) or 1.0)
    opacity = max(0.0, min(1.0, float(_get(cfg, "opacity", 0.75) or 0.75)))
    if opacity < 0.01:
        return False

    prim = _parse_hex_color(_get(cfg, "color", "#38d9c0"), (56, 217, 192))
    acc = _parse_hex_color(_get(cfg, "accent", "#f0a830"), (240, 168, 48))
    y_off_norm = float(_get(cfg, "y_offset", 0.0) or 0.0)
    y_shift = int(round(y_off_norm * out_h)) if abs(y_off_norm) <= 2.0 else int(round(y_off_norm))

    bands, rms, peak, bass, _, _ = _extract_reactive_values(snapshot, sensitivity)
    scale = out_h / 720.0

    if style == "waveform_ribbon":
        cy = max(int(out_h * 0.12), min(int(out_h * 0.88), int(out_h * 0.56) + y_shift))
        max_amp = max(12.0, out_h * 0.20)
        n_pts = 96
        xs = np.linspace(int(out_w * 0.06), int(out_w * 0.94), n_pts)
        env = np.interp(np.linspace(0, 31, n_pts), np.arange(32), bands)
        window = np.sin(np.linspace(0.0, math.pi, n_pts)) ** 0.75
        ripple = 0.72 + 0.28 * np.sin(np.linspace(0.0, 6.0 * math.pi, n_pts) + time_s * (4.0 + bass * 8.0))
        heights = np.maximum(3.0 * scale, (env * 0.78 + rms * 0.22) * window * ripple * max_amp)

        top_pts = [(float(xs[i]), float(cy - heights[i])) for i in range(n_pts)]
        bot_pts = [(float(xs[i]), float(cy + heights[i])) for i in range(n_pts - 1, -1, -1)]
        draw.polygon(top_pts + bot_pts, fill=(*prim, int(round(opacity * 95))))
        inner_top = [(float(xs[i]), float(cy - heights[i] * 0.45)) for i in range(n_pts)]
        inner_bot = [(float(xs[i]), float(cy + heights[i] * 0.45)) for i in range(n_pts - 1, -1, -1)]
        draw.polygon(inner_top + inner_bot, fill=(*acc, int(round(opacity * (70 + peak * 90)))))
        lw = max(2, int(round(2.5 * scale)))
        draw.line(top_pts, fill=(*prim, int(round(opacity * 245))), width=lw)
        draw.line(list(reversed(bot_pts)), fill=(*prim, int(round(opacity * 210))), width=lw)
        draw.line(
            [(float(xs[0]), float(cy)), (float(xs[-1]), float(cy))],
            fill=(*acc, int(round(opacity * 165))),
            width=max(1, int(round(1.5 * scale))),
        )

    elif style == "radial_vu":
        cx = out_w // 2
        cy = max(int(out_h * 0.18), min(int(out_h * 0.82), out_h // 2 + y_shift))
        base_r = max(28.0, min(out_w, out_h) * 0.17)
        pulse_r = base_r * (1.0 + bass * 0.22)
        max_spoke = base_r * 0.85

        ring_pad = base_r * 0.20
        draw.ellipse(
            [cx - pulse_r - ring_pad, cy - pulse_r - ring_pad, cx + pulse_r + ring_pad, cy + pulse_r + ring_pad],
            fill=(8, 16, 22, int(round(opacity * 75))),
            outline=(*prim, int(round(opacity * 120))),
            width=max(1, int(round(1.5 * scale))),
        )
        inner_r = base_r * (0.62 + rms * 0.18)
        draw.ellipse(
            [cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r],
            outline=(*acc, int(round(opacity * (140 + peak * 115)))),
            width=max(2, int(round(2.5 * scale))),
        )

        spoke_w = max(2, int(round(4.0 * scale)))
        for i in range(32):
            ang = (i / 32.0) * 2.0 * math.pi - math.pi * 0.5
            mag = float(bands[i])
            r0 = pulse_r * 0.92
            r1 = pulse_r + max(4.0 * scale, mag * max_spoke)
            ca = math.cos(ang)
            sa = math.sin(ang)
            x0 = cx + ca * r0
            y0 = cy + sa * r0
            x1 = cx + ca * r1
            y1 = cy + sa * r1
            mix = min(1.0, max(0.0, (mag - 0.35) * 1.6))
            col = (
                int(prim[0] * (1.0 - mix) + acc[0] * mix),
                int(prim[1] * (1.0 - mix) + acc[1] * mix),
                int(prim[2] * (1.0 - mix) + acc[2] * mix),
                int(round(opacity * (165 + mag * 90))),
            )
            draw.line([(x0, y0), (x1, y1)], fill=col, width=spoke_w)
            cap_r = max(1.5, 2.5 * scale)
            cap_x = cx + ca * (r1 + 4.0 * scale)
            cap_y = cy + sa * (r1 + 4.0 * scale)
            draw.ellipse(
                [cap_x - cap_r, cap_y - cap_r, cap_x + cap_r, cap_y + cap_r],
                fill=(*acc, int(round(opacity * 230))),
            )

        arc_r = pulse_r + max_spoke * 0.35
        sweep = max(10.0, min(355.0, peak * 340.0))
        draw.arc(
            [cx - arc_r, cy - arc_r, cx + arc_r, cy + arc_r],
            start=-90,
            end=-90 + sweep,
            fill=(*acc, int(round(opacity * 210))),
            width=max(2, int(round(2.5 * scale))),
        )

    else:
        n_bars = 32
        margin_x = int(round(out_w * 0.08))
        avail_w = max(64, out_w - margin_x * 2)
        gap = max(2, int(round(avail_w * 0.008)))
        bar_w = max(3, (avail_w - gap * (n_bars - 1)) // n_bars)
        total_w = bar_w * n_bars + gap * (n_bars - 1)
        start_x = (out_w - total_w) // 2

        base_y = max(int(out_h * 0.25), min(int(out_h * 0.96), int(out_h * 0.90) + y_shift))
        max_h = max(24, int(round(out_h * 0.28)))

        draw.line(
            [(start_x - 6, base_y + 2), (start_x + total_w + 6, base_y + 2)],
            fill=(*prim, int(round(opacity * 125))),
            width=max(1, int(round(1.5 * scale))),
        )

        cap_h = max(2, int(round(3.5 * scale)))
        glow_pad = max(1, int(round(2 * scale)))
        glow_col = (*prim, int(round(opacity * 42)))
        cap_col = (*acc, int(round(opacity * 245)))
        refl_col = (*prim, int(round(opacity * 55)))
        min_bh = int(round(3 * scale))
        bar_rad = max(1, bar_w // 4)
        cap_gap = max(2, int(round(3 * scale)))

        for i in range(n_bars):
            mag = float(bands[i])
            bh = max(min_bh, int(round(mag * max_h)))
            bx0 = start_x + i * (bar_w + gap)
            bx1 = bx0 + bar_w
            by0 = base_y - bh
            by1 = base_y

            draw.rectangle([bx0 - glow_pad, by0 - glow_pad, bx1 + glow_pad, by1], fill=glow_col)

            mix = min(1.0, max(0.0, (mag - 0.45) * 1.85))
            bar_col = (
                int(prim[0] * (1.0 - mix) + acc[0] * mix),
                int(prim[1] * (1.0 - mix) + acc[1] * mix),
                int(prim[2] * (1.0 - mix) + acc[2] * mix),
                int(round(opacity * 225)),
            )
            draw.rounded_rectangle([bx0, by0, bx1, by1], radius=bar_rad, fill=bar_col)

            cap_y1 = max(2, by0 - cap_gap)
            cap_y0 = max(0, cap_y1 - cap_h)
            draw.rectangle([bx0, cap_y0, bx1, cap_y1], fill=cap_col)

            refl_h = max(2, bh // 5)
            draw.rectangle(
                [bx0, base_y + 4, bx1, min(out_h - 1, base_y + 4 + refl_h)],
                fill=refl_col,
            )

    return True


def _render_audio_reactive(
    canvas_rgb_u8: np.ndarray,
    cfg: Any,
    snapshot: dict[str, Any] | None,
    time_s: float,
    out_w: int,
    out_h: int,
) -> np.ndarray:
    if cfg is None or not bool(_get(cfg, "enabled", False)):
        return canvas_rgb_u8
    base_im = Image.fromarray(canvas_rgb_u8, mode="RGB")
    overlay = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
    if not _draw_audio_reactive_on(ImageDraw.Draw(overlay), cfg, snapshot, time_s, out_w, out_h):
        return canvas_rgb_u8
    base_im.paste(overlay, (0, 0), overlay)
    return np.asarray(base_im, dtype=np.uint8)


# ---------------------------------------------------------------------------
# Main VideoCompositor
# ---------------------------------------------------------------------------
class VideoCompositor:
    """Multi-track CPU video compositor powered by FrameDecoder + NumPy + Pillow."""

    def __init__(self, decoder: FrameDecoder | None = None) -> None:
        self.decoder = decoder or FrameDecoder()

    def _lookup_asset(self, vault: Any, asset_id: str) -> Any:
        if not asset_id or vault is None:
            return None
        if isinstance(vault, dict):
            return vault.get(asset_id)
        getter = getattr(vault, "get_asset", None)
        if callable(getter):
            return getter(asset_id)
        return None

    def _active_video_layers(self, project: Any, time_s: float) -> list[tuple[Any, float]]:
        """Return ordered list of (clip, local_t) active at `time_s` (bottom V1 -> top Vn)."""
        tracks = list(_get(project, "tracks", []) or [])
        video_tracks = [tr for tr in tracks if str(_get(tr, "kind", "")).lower() == "video"]
        any_solo = any(bool(_get(tr, "solo", False)) for tr in video_tracks)
        visible_tracks = [
            tr
            for tr in video_tracks
            if (bool(_get(tr, "solo", False)) if any_solo else not bool(_get(tr, "muted", False)))
        ]
        visible_tracks.sort(key=lambda tr: int(_get(tr, "index", 0) or 0))
        track_order = {str(_get(tr, "id", "")): idx for idx, tr in enumerate(visible_tracks)}

        clips = list(_get(project, "clips", []) or [])
        active_by_track: dict[str, list[Any]] = {tid: [] for tid in track_order}
        for clip in clips:
            tid = str(_get(clip, "track_id", "") or "")
            if tid not in track_order or bool(_get(clip, "muted", False)):
                continue
            start_s = float(_get(clip, "start_s", 0.0) or 0.0)
            dur_s = float(_get(clip, "duration_s", 0.0) or 0.0)
            if dur_s <= 0.0:
                continue
            if start_s <= time_s < start_s + dur_s:
                active_by_track[tid].append(clip)

        ordered: list[tuple[Any, float]] = []
        for tr in visible_tracks:
            tid = str(_get(tr, "id", ""))
            tr_clips = active_by_track.get(tid, [])
            if len(tr_clips) > 1:
                tr_clips.sort(key=lambda c: float(_get(c, "start_s", 0.0) or 0.0))
            for clip in tr_clips:
                start_s = float(_get(clip, "start_s", 0.0) or 0.0)
                ordered.append((clip, max(0.0, time_s - start_s)))
        return ordered

    def prefetch_frame_assets(
        self,
        project: Any,
        vault: Any,
        time_s: float,
        out_w: int,
        out_h: int,
    ) -> None:
        """Decode active clip source frames at `time_s` into FrameDecoder LRU cache."""
        t = max(0.0, float(time_s))
        w = max(16, (int(out_w) // 2) * 2)
        h = max(16, (int(out_h) // 2) * 2)
        for clip, local_t in self._active_video_layers(project, t):
            asset = self._lookup_asset(vault, str(_get(clip, "asset_id", "") or ""))
            if asset is None:
                continue
            dur_s = float(_get(clip, "duration_s", 0.0) or 0.0)
            offset_s = float(_get(clip, "offset_s", 0.0) or 0.0)
            speed = max(0.05, float(_get(clip, "speed", 1.0) or 1.0))
            reverse = bool(_get(clip, "reverse", False))
            src_t = (offset_s + max(0.0, dur_s - local_t) * speed) if reverse else (offset_s + local_t * speed)
            self.decoder.get_frame(asset, src_t, w, h)

    def render_frame(
        self,
        project: Any,
        vault: Any,
        time_s: float,
        out_w: int | None = None,
        out_h: int | None = None,
        reactive_snapshot: dict[str, Any] | None = None,
        selected_clip_id: str | None = None,
        preview_scale: float = 1.0,
    ) -> np.ndarray:
        """Render the complete composited frame at `time_s` as contiguous uint8 RGB (H, W, 3)."""
        base_w = int(out_w or _get(project, "width", 1280) or 1280)
        base_h = int(out_h or _get(project, "height", 720) or 720)
        ps = max(0.1, min(2.0, float(preview_scale)))
        w = max(16, (int(round(base_w * ps)) // 2) * 2)
        h = max(16, (int(round(base_h * ps)) // 2) * 2)
        fps = max(1.0, float(_get(project, "fps", 30.0) or 30.0))
        t = max(0.0, float(time_s))
        frame_seed = int(round(t * fps))

        layers = self._active_video_layers(project, t)

        canvas_u8: np.ndarray | None = None
        canvas_f: np.ndarray | None = None
        borrowed_raw = False

        for clip, local_t in layers:
            asset_id = str(_get(clip, "asset_id", "") or "")
            asset = self._lookup_asset(vault, asset_id)
            if asset is None:
                continue

            dur_s = float(_get(clip, "duration_s", 0.0) or 0.0)
            offset_s = float(_get(clip, "offset_s", 0.0) or 0.0)
            speed = max(0.05, float(_get(clip, "speed", 1.0) or 1.0))
            reverse = bool(_get(clip, "reverse", False))

            # Exact A/V sync math matching UnifiedAudioEngine ([offset_s, offset_s + dur_s * speed] reversed)
            if reverse:
                src_t = offset_s + max(0.0, dur_s - local_t) * speed
            else:
                src_t = offset_s + local_t * speed

            # Decode RGB frame (and optional alpha for transparent PNG/WebP)
            rgba_img = self.decoder.get_image_rgba(asset, w, h)
            if rgba_img is not None:
                raw_rgb = rgba_img[:, :, :3]
                alpha_u8: np.ndarray | None = rgba_img[:, :, 3]
            else:
                raw_rgb = self.decoder.get_frame(asset, src_t, w, h)
                alpha_u8 = None

            # Evaluate ALL keyframed clip properties
            kf_vals = evaluate_keyframes(clip, local_t)

            # Color grade (deterministic seed incorporates clip id + frame index)
            clip_seed = (frame_seed * 2654435761 + abs(hash(str(_get(clip, "id", ""))))) & 0xFFFFFFFF
            grade = _get(clip, "grade", None)
            graded_rgb = apply_color_grade(raw_rgb, grade, frame_seed=clip_seed, overrides=kf_vals)

            transform = _get(clip, "transform", None)
            raw_op = _get(transform, "opacity", None)
            opacity = max(0.0, min(1.0, _ov_get(kf_vals, "opacity", 1.0 if raw_op is None else raw_op, "transform")))

            trans_in = str(_get(clip, "transition_in", "cut") or "cut")
            trans_in_s = max(0.0, min(dur_s * 0.5, float(_get(clip, "transition_in_s", 0.5) or 0.0)))
            in_active = trans_in != "cut" and trans_in_s > 1e-4 and local_t < trans_in_s

            trans_out = str(_get(clip, "transition_out", "cut") or "cut")
            trans_out_s = max(0.0, min(dur_s * 0.5, float(_get(clip, "transition_out_s", 0.5) or 0.0)))
            rem_t = dur_s - local_t
            out_active = trans_out != "cut" and trans_out_s > 1e-4 and rem_t < trans_out_s

            # Fast uint8 path for opaque bottom layer (ZERO float32 canvas allocations!)
            if (
                canvas_f is None
                and canvas_u8 is None
                and alpha_u8 is None
                and opacity >= 0.999
                and not in_active
                and not out_active
            ):
                canvas_u8 = _apply_transform_rgb_opaque(graded_rgb, transform, w, h, overrides=kf_vals)
                borrowed_raw = canvas_u8 is raw_rgb
                continue

            # Lazily promote canvas to float32 only when blending/alpha/transitions are required
            if canvas_f is None:
                if canvas_u8 is not None:
                    canvas_f = canvas_u8.astype(np.float32) * np.float32(1.0 / 255.0)
                    canvas_u8 = None
                    borrowed_raw = False
                else:
                    canvas_f = np.zeros((h, w, 3), dtype=np.float32)

            layer_rgb, layer_alpha = _apply_transform_to_canvas(
                graded_rgb, alpha_u8, transform, w, h, overrides=kf_vals
            )

            if in_active:
                canvas_f, layer_rgb, layer_alpha = _apply_transition(
                    canvas_f, layer_rgb, layer_alpha, trans_in, local_t / trans_in_s, is_out=False
                )
            if out_active:
                canvas_f, layer_rgb, layer_alpha = _apply_transition(
                    canvas_f, layer_rgb, layer_alpha, trans_out, rem_t / trans_out_s, is_out=True
                )

            blend_mode = str(_get(transform, "blend_mode", "normal") or "normal")
            blended = _blend_rgb(canvas_f, layer_rgb, blend_mode)
            np.clip(layer_alpha, 0.0, 1.0, out=layer_alpha)
            a3 = layer_alpha[:, :, None]
            # In-place alpha blend: canvas_f = canvas_f * (1 - a3) + blended * a3
            canvas_f *= (np.float32(1.0) - a3)
            canvas_f += blended * a3

        if canvas_f is not None:
            np.clip(canvas_f, 0.0, 1.0, out=canvas_f)
            canvas_f *= np.float32(255.0)
            canvas_f += np.float32(0.5)
            out_u8 = canvas_f.astype(np.uint8)
        elif canvas_u8 is not None:
            out_u8 = canvas_u8
        else:
            out_u8 = np.zeros((h, w, 3), dtype=np.uint8)

        # Single combined RGBA overlay pass for Titles + Audio-Reactive HUD (eliminates double RGBA round-trip!)
        active_titles = _collect_active_titles(_get(project, "titles", None), t)
        reactive_cfg = _get(project, "audio_reactive", None)
        ar_enabled = (
            reactive_cfg is not None
            and bool(_get(reactive_cfg, "enabled", False))
            and float(_get(reactive_cfg, "opacity", 0.75) or 0.0) >= 0.01
        )

        if active_titles or ar_enabled:
            base_im = Image.fromarray(out_u8, mode="RGB")
            overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(overlay)
            if active_titles:
                _draw_titles_on(draw, active_titles, w, h)
            if ar_enabled:
                _draw_audio_reactive_on(draw, reactive_cfg, reactive_snapshot, t, w, h)
            base_im.paste(overlay, (0, 0), overlay)
            out_u8 = np.asarray(base_im, dtype=np.uint8)
            borrowed_raw = False

        if borrowed_raw:
            return np.ascontiguousarray(out_u8.copy(), dtype=np.uint8)
        return np.ascontiguousarray(out_u8, dtype=np.uint8)


# ---------------------------------------------------------------------------
# Asynchronous Non-Blocking Video & Scopes Render Pipeline
# ---------------------------------------------------------------------------
@dataclass
class _RenderRequest:
    request_id: Any
    project_snapshot: Any
    vault: Any
    time_s: float
    out_w: int
    out_h: int
    reactive_snapshot: dict[str, Any] | None
    compute_scopes: bool
    scope_mode: str
    callback: Callable[[dict[str, Any]], None] | None
    selected_clip_id: str | None
    preview_scale: float
    scope_w: int | None
    scope_h: int | None
    generation: int


@dataclass
class _PrefetchRequest:
    project_snapshot: Any
    vault: Any
    next_time_s: float
    out_w: int
    out_h: int
    generation: int


class AsyncVideoRenderer:
    """Dedicated background worker thread with a 'latest-request-wins' coalescing slot.

    - `request_frame()` returns in <0.2 ms on the calling GUI thread.
    - Superseded intermediate requests during rapid scrubbing or 30 FPS playback are
      cleanly dropped so the worker ALWAYS renders the latest audio-clock timestamp.
    - Optionally computes CPU broadcast scopes (RGB Parade, Luma Waveform, Histogram)
      off the GUI thread and delivers everything via `callback(result_dict)`.
    - Supports sequential next-frame lookahead prefetch when idle, plus `invalidate()` & `close()`.
    """

    def __init__(self, compositor: VideoCompositor | None = None) -> None:
        self.compositor = compositor or VideoCompositor()
        self._cond = threading.Condition(threading.Lock())
        self._pending: _RenderRequest | None = None
        self._prefetch: _PrefetchRequest | None = None
        self._generation: int = 0
        self._closed: bool = False

        self._rendered_count: int = 0
        self._dropped_count: int = 0
        self._prefetched_count: int = 0
        self._last_render_ms: float = 0.0
        self._last_result: dict[str, Any] | None = None
        self._store: Any = None
        self._store_unsubs: list[Callable[[], None]] = []

        self._thread = threading.Thread(
            target=self._worker_loop,
            name="vtx-async-video-renderer",
            daemon=True,
        )
        self._thread.start()

    def attach_store(self, store: Any) -> None:
        """Subscribe to StudioStore lifecycle events to invalidate stale in-flight frames."""
        self.detach_store()
        if store is None or not callable(getattr(store, "subscribe", None)):
            return
        self._store = store

        def _on_vault_changed(payload: Any = None) -> None:
            if isinstance(payload, dict) and payload.get("action") == "delete":
                self.invalidate()

        def _on_project_loaded(payload: Any = None) -> None:
            self.invalidate()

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

    @property
    def stats(self) -> dict[str, Any]:
        with self._cond:
            return {
                "rendered_count": self._rendered_count,
                "dropped_count": self._dropped_count,
                "prefetched_count": self._prefetched_count,
                "last_render_ms": self._last_render_ms,
                "closed": self._closed,
            }

    @property
    def last_result(self) -> dict[str, Any] | None:
        with self._cond:
            return self._last_result

    def request_frame(
        self,
        request_id: Any,
        project_snapshot: Any,
        vault: Any,
        time_s: float,
        out_w: int,
        out_h: int,
        reactive_snapshot: dict[str, Any] | None = None,
        compute_scopes: bool = False,
        scope_mode: str = "all",
        callback: Callable[[dict[str, Any]], None] | None = None,
        selected_clip_id: str | None = None,
        preview_scale: float = 1.0,
        scope_w: int | None = None,
        scope_h: int | None = None,
    ) -> None:
        """Enqueue a render request in <0.2 ms; overwrites any pending unstarted request."""
        with self._cond:
            if self._closed:
                return
            if self._pending is not None:
                self._dropped_count += 1
            self._pending = _RenderRequest(
                request_id=request_id,
                project_snapshot=project_snapshot,
                vault=vault,
                time_s=float(time_s),
                out_w=int(out_w),
                out_h=int(out_h),
                reactive_snapshot=reactive_snapshot,
                compute_scopes=bool(compute_scopes),
                scope_mode=str(scope_mode or "all"),
                callback=callback,
                selected_clip_id=selected_clip_id,
                preview_scale=float(preview_scale),
                scope_w=scope_w,
                scope_h=scope_h,
                generation=self._generation,
            )
            self._cond.notify()

    def prefetch(
        self,
        project_snapshot: Any,
        vault: Any,
        next_time_s: float,
        out_w: int,
        out_h: int,
    ) -> None:
        """Schedule a low-priority lookahead decode for `next_time_s` when the worker is idle."""
        with self._cond:
            if self._closed:
                return
            self._prefetch = _PrefetchRequest(
                project_snapshot=project_snapshot,
                vault=vault,
                next_time_s=float(next_time_s),
                out_w=int(out_w),
                out_h=int(out_h),
                generation=self._generation,
            )
            self._cond.notify()

    def invalidate(self) -> None:
        """Drop any queued requests/prefetch and suppress callbacks from in-flight stale renders."""
        with self._cond:
            self._generation += 1
            if self._pending is not None:
                self._dropped_count += 1
                self._pending = None
            self._prefetch = None

    def close(self, timeout: float = 2.0) -> None:
        """Gracefully stop the background render thread and detach store subscriptions."""
        self.detach_store()
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._generation += 1
            self._pending = None
            self._prefetch = None
            self._cond.notify_all()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=max(0.1, float(timeout)))

    def _compute_scopes(
        self,
        frame: np.ndarray,
        scope_mode: str,
        scope_w: int | None,
        scope_h: int | None,
    ) -> dict[str, np.ndarray | None]:
        mode = str(scope_mode or "all").strip().lower()
        single = mode != "all"
        sw = int(scope_w) if scope_w is not None else (460 if single else 300)
        sh = int(scope_h) if scope_h is not None else (180 if single else 140)

        parade = render_rgb_parade(frame, width=sw, height=sh) if mode in ("all", "parade") else None
        luma = render_luma_waveform(frame, width=sw, height=sh) if mode in ("all", "luma") else None
        hist = render_histogram(frame, width=sw, height=sh) if mode in ("all", "hist", "histogram") else None
        return {
            "parade": parade,
            "luma": luma,
            "histogram": hist,
        }

    def _worker_loop(self) -> None:
        while True:
            req: _RenderRequest | None = None
            pref: _PrefetchRequest | None = None
            with self._cond:
                while not self._closed and self._pending is None and self._prefetch is None:
                    self._cond.wait()
                if self._closed:
                    return
                if self._pending is not None:
                    req = self._pending
                    self._pending = None
                elif self._prefetch is not None:
                    pref = self._prefetch
                    self._prefetch = None

            if req is not None:
                t0 = time.perf_counter()
                try:
                    frame = self.compositor.render_frame(
                        req.project_snapshot,
                        req.vault,
                        req.time_s,
                        out_w=req.out_w,
                        out_h=req.out_h,
                        reactive_snapshot=req.reactive_snapshot,
                        selected_clip_id=req.selected_clip_id,
                        preview_scale=req.preview_scale,
                    )
                    scopes_dict: dict[str, np.ndarray | None] | None = None
                    if req.compute_scopes:
                        # Skip scopes if invalidated mid-render
                        with self._cond:
                            still_valid = (not self._closed) and (self._generation == req.generation)
                        if still_valid:
                            scopes_dict = self._compute_scopes(frame, req.scope_mode, req.scope_w, req.scope_h)
                except Exception:
                    _log.exception("AsyncVideoRenderer failed to render frame at %.3fs", req.time_s)
                    continue

                render_ms = (time.perf_counter() - t0) * 1000.0
                result: dict[str, Any] = {
                    "request_id": req.request_id,
                    "time_s": req.time_s,
                    "frame": frame,
                    "scopes": scopes_dict,
                    "render_ms": render_ms,
                }
                with self._cond:
                    if self._closed or self._generation != req.generation:
                        continue
                    self._rendered_count += 1
                    self._last_render_ms = render_ms
                    self._last_result = result

                if req.callback is not None:
                    try:
                        req.callback(result)
                    except Exception:
                        _log.exception("AsyncVideoRenderer callback raised an exception")
                continue

            if pref is not None:
                try:
                    with self._cond:
                        if self._closed or self._generation != pref.generation or self._pending is not None:
                            continue
                    self.compositor.prefetch_frame_assets(
                        pref.project_snapshot,
                        pref.vault,
                        pref.next_time_s,
                        pref.out_w,
                        pref.out_h,
                    )
                    with self._cond:
                        self._prefetched_count += 1
                except Exception:
                    _log.debug("AsyncVideoRenderer prefetch skipped at %.3fs", pref.next_time_s, exc_info=True)

    def __enter__(self) -> AsyncVideoRenderer:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close(timeout=0.5)
        except Exception:
            pass
