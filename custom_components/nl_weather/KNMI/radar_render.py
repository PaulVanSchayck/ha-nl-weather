"""Draw a KNMI radar frame for a map view in one of several looks.

The WMS frame is a ~1 km grid of discrete colour classes, so scaling it up for
a zoomed-in view shows blocky pixels. Except for the classic look, every look
first maps the class colours back to rain rates, blurs that field on the
coarse grid and resamples it bicubically to the view, so edges follow the data
smoothly at any zoom.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from typing import Final

import numpy as np
from PIL import Image

from ..const import RadarRendering

BBox = tuple[float, float, float, float]
Color = tuple[int, int, int]

# log10(mm/h) given to dry (transparent) pixels, and where visible rain starts
DRY: Final = -1.6
DRY_THRESHOLD: Final = math.log10(0.07)


@dataclass(frozen=True)
class RainPalette:
    """WMS style classes: colour, representative rate and class edges (mm/h)."""

    colors: tuple[Color, ...]
    rates: tuple[float, ...]
    thresholds: tuple[float, ...]


# rainrate-blue-to-purple; the three heaviest colours come from its legend
LIGHT_RAIN_PALETTE: Final = RainPalette(
    colors=(
        (152, 216, 250),
        (29, 169, 244),
        (49, 183, 254),
        (7, 129, 242),
        (2, 104, 198),
        (255, 212, 109),
        (252, 172, 48),
        (220, 80, 68),
        (184, 72, 238),
    ),
    rates=(0.1, 0.32, 0.71, 1.41, 3.16, 7.07, 14.1, 28.3, 60.0),
    thresholds=(0.2, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 40.0),
)
# radar style
DARK_RAIN_PALETTE: Final = RainPalette(
    colors=(
        (255, 255, 255),
        (170, 170, 170),
        (85, 85, 85),
        (255, 128, 128),
        (255, 0, 0),
        (0, 0, 0),
    ),
    rates=(0.3, 1.2, 3.2, 7.0, 22.0, 70.0),
    thresholds=(0.7, 2.0, 5.0, 10.0, 50.0),
)

# Gaussian blur on the radar grid, in cells, per look
_SIGMA: Final = {
    RadarRendering.SMOOTH: 0.9,
    RadarRendering.ISOBANDS: 0.8,
    RadarRendering.WEATHER_MAP: 0.8,
    RadarRendering.SOFT_3D: 1.3,
    RadarRendering.CARTOON: 1.2,
}
_RAMP_MAX: Final = 2.0  # log10(100 mm/h)
_RAMP_SIZE: Final = 1024
_RAMP_FEATHER: Final = 0.12  # decades of soft edge around DRY_THRESHOLD


def palette_for_style(radar_style_key: str) -> RainPalette:
    """Return the class palette of a RADAR_STYLES key ("light" or "dark")."""
    return DARK_RAIN_PALETTE if radar_style_key == "dark" else LIGHT_RAIN_PALETTE


def decode_rain_field(frame: Image.Image, palette: RainPalette) -> np.ndarray:
    """Map class colours to log10(mm/h); transparent pixels become DRY.

    Opaque colours that are not in the palette snap to the nearest one, so a
    small palette change on the KNMI side degrades gently instead of going dry.
    """
    rgba = np.asarray(frame.convert("RGBA"))
    key = (
        (rgba[..., 0].astype(np.int32) << 16)
        | (rgba[..., 1].astype(np.int32) << 8)
        | rgba[..., 2]
    )
    colors = np.array(palette.colors, np.int32)
    keys = (colors[:, 0] << 16) | (colors[:, 1] << 8) | colors[:, 2]
    order = np.argsort(keys)
    keys = keys[order]
    values = np.log10(np.array(palette.rates, np.float32))[order]

    idx = np.clip(np.searchsorted(keys, key), 0, len(keys) - 1)
    opaque = rgba[..., 3] > 0
    unknown = opaque & (keys[idx] != key)
    if unknown.any():
        bad, inverse = np.unique(key[unknown], return_inverse=True)
        bad_rgb = np.stack([(bad >> 16) & 255, (bad >> 8) & 255, bad & 255], -1)
        dist = ((bad_rgb[:, None, :] - colors[order][None, :, :]) ** 2).sum(-1)
        idx[unknown] = np.argmin(dist, axis=1)[inverse]
    return np.where(opaque, values[idx], np.float32(DRY)).astype(np.float32)


def render_radar_layer(
    frame: Image.Image,
    rendering: RadarRendering,
    palette: RainPalette,
    frame_bbox: BBox,
    view_bbox: BBox,
    size: tuple[int, int],
    phase: float = 0.0,
) -> Image.Image:
    """Draw the part of frame (covering frame_bbox) inside view_bbox at size.

    Returns an RGBA layer that is transparent where it is dry and outside the
    radar extent. phase (0..1) animates the cartoon look.
    """
    if rendering == RadarRendering.CLASSIC:
        return frame.transform(
            size,
            Image.Transform.EXTENT,
            _extent(frame.size, frame_bbox, view_bbox),
            resample=Image.Resampling.NEAREST,
        )
    v = _rain_field(frame, palette, frame_bbox, view_bbox, size, _SIGMA[rendering])
    layer = _RENDERERS[rendering](v, palette, phase)
    return _clip_to_frame(layer, frame.size, _extent(frame.size, frame_bbox, view_bbox))


# ---------------------------------------------------------------- pipeline
def _extent(
    frame_size: tuple[int, int], frame_bbox: BBox, view_bbox: BBox
) -> tuple[float, float, float, float]:
    """view_bbox in frame pixel coordinates (left, top, right, bottom)."""
    width, height = frame_size
    fx0, fy0, fx1, fy1 = frame_bbox
    vx0, vy0, vx1, vy1 = view_bbox
    sx = width / (fx1 - fx0)
    sy = height / (fy1 - fy0)
    return ((vx0 - fx0) * sx, (fy1 - vy1) * sy, (vx1 - fx0) * sx, (fy1 - vy0) * sy)


def _rain_field(
    frame: Image.Image,
    palette: RainPalette,
    frame_bbox: BBox,
    view_bbox: BBox,
    size: tuple[int, int],
    sigma: float,
) -> np.ndarray:
    """Smooth log10 rain-rate field for the view, as float32 (height, width).

    Only the view window (plus a blur margin) is decoded and blurred, then one
    bicubic resample brings it to the output size. Outside the frame is DRY.
    """
    left, top, right, bottom = _extent(frame.size, frame_bbox, view_bbox)
    margin = math.ceil(3 * sigma) + 3
    c0 = min(frame.width, max(0, math.floor(left) - margin))
    r0 = min(frame.height, max(0, math.floor(top) - margin))
    c1 = max(c0, min(frame.width, math.ceil(right) + margin))
    r1 = max(r0, min(frame.height, math.ceil(bottom) + margin))
    if c1 - c0 < 2 or r1 - r0 < 2:
        return np.full((size[1], size[0]), DRY, np.float32)

    window = decode_rain_field(frame.crop((c0, r0, c1, r1)), palette)
    # Keep the frame edge dry, so the bicubic kernel does not smear edge rain
    # outside the radar extent
    window = np.pad(_blur(window, sigma), 2, constant_values=DRY)
    field = Image.fromarray(window, mode="F").transform(
        size,
        Image.Transform.EXTENT,
        (left - c0 + 2, top - r0 + 2, right - c0 + 2, bottom - r0 + 2),
        resample=Image.Resampling.BICUBIC,
        fillcolor=DRY,
    )
    return np.asarray(field, dtype=np.float32)


def _clip_to_frame(
    layer: Image.Image,
    frame_size: tuple[int, int],
    extent: tuple[float, float, float, float],
) -> Image.Image:
    """Make the layer transparent outside the radar extent (hard edge).

    Antialiasing would otherwise spill about a pixel of rain past the edge of
    the data.
    """
    left, top, right, bottom = extent
    width, height = layer.size
    xs = left + (np.arange(width) + 0.5) * (right - left) / width
    ys = top + (np.arange(height) + 0.5) * (bottom - top) / height
    outside_x = (xs < 0) | (xs >= frame_size[0])
    outside_y = (ys < 0) | (ys >= frame_size[1])
    if not (outside_x.any() or outside_y.any()):
        return layer
    rgba = np.array(layer)
    rgba[:, outside_x, 3] = 0
    rgba[outside_y, :, 3] = 0
    return Image.fromarray(rgba, "RGBA")


def _blur(field: np.ndarray, sigma: float) -> np.ndarray:
    """Separable Gaussian blur with edge padding."""
    radius = max(1, math.ceil(3 * sigma))
    x = np.arange(-radius, radius + 1, dtype=np.float32)
    kernel = np.exp(-(x * x) / (2 * sigma * sigma))
    kernel /= kernel.sum()
    height, width = field.shape
    padded = np.pad(field, radius, mode="edge")
    rows = np.zeros((height + 2 * radius, width), np.float32)
    for i, k in enumerate(kernel):
        rows += k * padded[:, i : i + width]
    out = np.zeros((height, width), np.float32)
    for i, k in enumerate(kernel):
        out += k * rows[i : i + height]
    return out


def _fwidth(field: np.ndarray) -> np.ndarray:
    """Per-pixel change of field (|d/dx| + |d/dy|), for 1 px antialiasing."""
    gx = np.empty_like(field)
    gy = np.empty_like(field)
    gx[:, 1:] = np.abs(field[:, 1:] - field[:, :-1])
    gx[:, 0] = gx[:, 1]
    gy[1:] = np.abs(field[1:] - field[:-1])
    gy[0] = gy[1]
    return np.maximum(gx + gy, np.float32(1e-5))


def _to_image(rgba: np.ndarray) -> Image.Image:
    return Image.fromarray(np.clip(rgba + 0.5, 0, 255).astype(np.uint8), "RGBA")


# ---------------------------------------------------------------- smooth
@cache
def _ramp_lut(palette: RainPalette) -> np.ndarray:
    """RGBA colour ramp over log10(mm/h), with a smoothstep alpha edge."""
    x = np.linspace(DRY, _RAMP_MAX, _RAMP_SIZE, dtype=np.float32)
    rates = np.log10(np.array(palette.rates, np.float32))
    colors = np.array(palette.colors, np.float32)
    lut = np.empty((_RAMP_SIZE, 4), np.float32)
    for c in range(3):
        lut[:, c] = np.interp(x, rates, colors[:, c])
    t = np.clip((x - (DRY_THRESHOLD - _RAMP_FEATHER)) / (2 * _RAMP_FEATHER), 0, 1)
    lut[:, 3] = t * t * (3 - 2 * t) * 255
    return np.clip(lut + 0.5, 0, 255).astype(np.uint8)


def _render_smooth(v: np.ndarray, palette: RainPalette, phase: float) -> Image.Image:
    index = (v - DRY) * ((_RAMP_SIZE - 1) / (_RAMP_MAX - DRY))
    index = np.clip(index, 0, _RAMP_SIZE - 1).astype(np.int16)
    return Image.fromarray(_ramp_lut(palette)[index], "RGBA")


# ---------------------------------------------------------------- isobands
@cache
def _band_tables(palette: RainPalette) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Edges in log10, the matching band coordinates, and the band colours.

    Band colour 0 is transparent (with the first class colour, so blending into
    it leaves no dark fringe); band colour k is class k-1.
    """
    edges = np.concatenate(
        [[DRY_THRESHOLD], np.log10(np.array(palette.thresholds))]
    ).astype(np.float32)
    xp = np.concatenate([[DRY - 1.0], edges, [edges[-1] + 1.0]]).astype(np.float32)
    fp = np.arange(len(xp), dtype=np.float32)
    lut = np.zeros((len(palette.colors) + 1, 4), np.float32)
    lut[1:, :3] = palette.colors
    lut[1:, 3] = 255
    lut[0, :3] = palette.colors[0]
    return xp, fp, lut


def _bands(v: np.ndarray, palette: RainPalette):
    """Antialiased class bands of the smooth field.

    Returns (lower, upper, t, u, fu): blend band colours lower -> upper by t.
    u is the band coordinate (integer k exactly on edge k) and fu its
    per-pixel change.
    """
    xp, fp, _ = _band_tables(palette)
    u = np.interp(v, xp, fp).astype(np.float32)
    fu = _fwidth(u)
    k = np.rint(u).astype(np.intp)
    np.clip(k, 1, len(xp) - 2, out=k)
    t = (u - k) / fu
    t += np.float32(0.5)
    np.clip(t, np.float32(0), np.float32(1), out=t)
    return k - 1, k, t, u, fu


def _band_rgba(palette: RainPalette, lower, upper, t) -> np.ndarray:
    """uint8 RGBA of the bands; only edge pixels (0 < t < 1) are blended."""
    lut = _band_tables(palette)[2]
    out = lut.astype(np.uint8)[np.where(t >= 0.5, upper, lower)]
    edge = (t > 0) & (t < 1)
    if edge.any():
        te = t[edge][:, None]
        blend = lut[lower[edge]] * (1 - te) + lut[upper[edge]] * te
        out[edge] = (blend + 0.5).astype(np.uint8)
    return out


def _render_isobands(v: np.ndarray, palette: RainPalette, phase: float) -> Image.Image:
    lower, upper, t, _, _ = _bands(v, palette)
    return Image.fromarray(_band_rgba(palette, lower, upper, t), "RGBA")


def _not_implemented(v: np.ndarray, palette: RainPalette, phase: float) -> Image.Image:
    raise NotImplementedError


_RENDERERS: Final[
    dict[RadarRendering, Callable[[np.ndarray, RainPalette, float], Image.Image]]
] = {
    RadarRendering.SMOOTH: _render_smooth,
    RadarRendering.ISOBANDS: _render_isobands,
    RadarRendering.WEATHER_MAP: _not_implemented,
    RadarRendering.SOFT_3D: _not_implemented,
    RadarRendering.CARTOON: _not_implemented,
}
