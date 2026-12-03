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
from PIL import Image, ImageFilter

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
    dark: bool = False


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
    dark=True,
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

WEATHER_MAP_FILL_ALPHA: Final = 150
WEATHER_MAP_LINE_LIGHT: Final = (40, 60, 110)
WEATHER_MAP_LINE_DARK: Final = (235, 235, 240)
WEATHER_MAP_HATCH_LIGHT: Final = (120, 30, 60)
WEATHER_MAP_HATCH_DARK: Final = (255, 255, 255)
WEATHER_MAP_HATCH_RATE: Final = 5.0  # mm/h

CARTOON_PUFF_PX: Final = 18.0
CARTOON_DRIFT_PX: Final = 3  # puff drift per frame
CARTOON_FALL_PX: Final = 6  # rain streak fall per frame (less than half the period)
CARTOON_DASH_PERIOD: Final = 26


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
    frame_index: int = 0,
) -> Image.Image:
    """Draw the part of frame (covering frame_bbox) inside view_bbox at size.

    Returns an RGBA layer that is transparent where it is dry and outside the
    radar extent. frame_index (one step per 10 minutes) animates the cartoon
    look: consecutive frames move a little further.
    """
    if rendering == RadarRendering.CLASSIC:
        return frame.transform(
            size,
            Image.Transform.EXTENT,
            _extent(frame.size, frame_bbox, view_bbox),
            resample=Image.Resampling.NEAREST,
        )
    extent = _extent(frame.size, frame_bbox, view_bbox)
    cell_px = size[0] / max(1e-9, extent[2] - extent[0])
    v = _rain_field(frame, palette, frame_bbox, view_bbox, size, _SIGMA[rendering])
    layer = _RENDERERS[rendering](v, palette, frame_index, cell_px)
    return _clip_to_frame(layer, frame.size, extent)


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


def _render_smooth(
    v: np.ndarray, palette: RainPalette, frame_index: int, cell_px: float
) -> Image.Image:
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
    xp, _, _ = _band_tables(palette)
    # Piecewise-linear map in float32 (np.interp would compute in float64)
    seg = np.searchsorted(xp, v, side="right") - 1
    np.clip(seg, 0, len(xp) - 2, out=seg)
    lo = xp[seg]
    u = seg.astype(np.float32) + (v - lo) / (xp[seg + 1] - lo)
    np.clip(u, np.float32(0), np.float32(len(xp) - 1), out=u)
    fu = _fwidth(u)
    k = np.rint(u).astype(np.intp)
    np.clip(k, 1, len(xp) - 2, out=k)
    t = (u - k.astype(np.float32)) / fu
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


def _render_isobands(
    v: np.ndarray, palette: RainPalette, frame_index: int, cell_px: float
) -> Image.Image:
    lower, upper, t, _, _ = _bands(v, palette)
    return Image.fromarray(_band_rgba(palette, lower, upper, t), "RGBA")


# ---------------------------------------------------------------- weather map
def _render_weather_map(
    v: np.ndarray, palette: RainPalette, frame_index: int, cell_px: float
) -> Image.Image:
    """Translucent bands, contour lines at class edges, hatched heavy rain."""
    lower, upper, t, u, fu = _bands(v, palette)
    out = _band_rgba(palette, lower, upper, t)
    alpha = out[..., 3].astype(np.uint16) * WEATHER_MAP_FILL_ALPHA // 255
    out[..., 3] = alpha.astype(np.uint8)

    height, width = v.shape
    ys, xs = _grid(height, width)
    stripes = ((xs + ys) % 9) < 2
    hatch = stripes & (v >= np.float32(math.log10(WEATHER_MAP_HATCH_RATE)))
    hatch_color = WEATHER_MAP_HATCH_DARK if palette.dark else WEATHER_MAP_HATCH_LIGHT
    out[hatch] = (*hatch_color, 255)

    # ~1.6 px antialiased line on every class edge (u near an integer >= 1)
    line = np.float32(1.3) - np.abs(u - np.rint(u)) / fu
    on_line = (line > 0) & (u > 0.5)
    if on_line.any():
        strength = np.minimum(line[on_line], np.float32(1))[:, None]
        color = np.array(
            WEATHER_MAP_LINE_DARK if palette.dark else WEATHER_MAP_LINE_LIGHT,
            np.float32,
        )
        px = out[on_line].astype(np.float32)
        px[:, :3] = px[:, :3] * (1 - strength) + color * strength
        px[:, 3:] = np.maximum(px[:, 3:], strength * 230)
        out[on_line] = (px + 0.5).astype(np.uint8)
    return Image.fromarray(out, "RGBA")


# ---------------------------------------------------------------- soft 3D
def _box_blur(field: np.ndarray, radius: int, passes: int = 2) -> np.ndarray:
    """Separable box blur via cumulative sums; cost does not grow with radius."""
    size = 2 * radius + 1
    for _ in range(passes):
        for axis in (0, 1):
            pad = [(0, 0), (0, 0)]
            pad[axis] = (radius + 1, radius)
            padded = np.pad(field, pad, mode="edge")
            csum = np.cumsum(padded, axis=axis, dtype=np.float32)
            n = field.shape[axis]
            if axis == 0:
                field = (csum[size : size + n] - csum[:n]) / size
            else:
                field = (csum[:, size : size + n] - csum[:, :n]) / size
    return field


def _render_soft_3d(
    v: np.ndarray, palette: RainPalette, frame_index: int, cell_px: float
) -> Image.Image:
    """Colour ramp clouds lit from the top-left, with a soft drop shadow."""
    index = (v - DRY) * ((_RAMP_SIZE - 1) / (_RAMP_MAX - DRY))
    ramp = _ramp_lut(palette)[np.clip(index, 0, _RAMP_SIZE - 1).astype(np.int16)]
    cover = ramp[..., 3].astype(np.float32) / 255

    # Lighting from a height map smoothed at output resolution, so the 1 km
    # grid never shows through as facets
    height = _box_blur(np.maximum(v - DRY, 0) * cover, max(2, int(cell_px * 0.8)))
    gx = np.zeros_like(height)
    gy = np.zeros_like(height)
    gx[:, 1:-1] = height[:, 2:] - height[:, :-2]
    gy[1:-1] = height[2:] - height[:-2]
    gain = np.float32(2.5 * max(1.0, cell_px) ** 0.5)
    shade = np.clip((-gx - gy) * gain, -0.3, 0.3)
    rgb = ramp[..., :3].astype(np.float32)
    lit = np.maximum(shade, 0)[..., None] * np.float32(0.9)
    shadowed = np.maximum(-shade, 0)[..., None] * np.float32(0.9)
    rgb = rgb * (1 - shadowed) + (255 - rgb) * lit
    cloud = np.concatenate([rgb, (cover * 235)[..., None]], axis=-1)
    cloud = Image.fromarray(np.clip(cloud + 0.5, 0, 255).astype(np.uint8), "RGBA")

    shadow_mask = Image.fromarray(
        (cover * (150 if palette.dark else 100)).astype(np.uint8), "L"
    ).filter(ImageFilter.GaussianBlur(7))
    shadow_color = (0, 0, 0, 255) if palette.dark else (20, 30, 60, 255)
    layer = Image.new("RGBA", cloud.size, (0, 0, 0, 0))
    layer.paste(shadow_color, (10, 14), shadow_mask)
    layer.alpha_composite(cloud)
    return layer


# ---------------------------------------------------------------- cartoon
@cache
def _grid(height: int, width: int) -> tuple[np.ndarray, np.ndarray]:
    ys, xs = np.mgrid[0:height, 0:width].astype(np.int32)
    return ys, xs


@cache
def _puff_texture(size: int = 512, cell: int = 40, seed: int = 7) -> np.ndarray:
    """Tileable Worley hemispheres: 1 at a feature point, 0 between puffs."""
    cells = size // cell
    jitter = np.random.default_rng(seed).random((cells, cells, 2)) * 0.6 + 0.2
    ys, xs = np.mgrid[0:size, 0:size].astype(np.float32)
    cy, cx = (ys // cell).astype(int), (xs // cell).astype(int)
    nearest = np.full((size, size), np.inf, np.float32)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            ny, nx = (cy + dy) % cells, (cx + dx) % cells
            py = (cy + dy + jitter[ny, nx, 0]) * cell
            px = (cx + dx + jitter[ny, nx, 1]) * cell
            nearest = np.minimum(nearest, np.hypot(ys - py, xs - px))
    domes = np.sqrt(np.clip(1 - (nearest / (cell * 0.62)) ** 2, 0, 1))
    return domes.astype(np.float32)


def _shift(field: np.ndarray, dy: int, dx: int, fill: float) -> np.ndarray:
    """field moved by (dy, dx) pixels, filling the uncovered border."""
    out = np.full_like(field, fill)
    h, w = field.shape
    out[max(dy, 0) : h + min(dy, 0), max(dx, 0) : w + min(dx, 0)] = field[
        max(-dy, 0) : h + min(-dy, 0), max(-dx, 0) : w + min(-dx, 0)
    ]
    return out


def _render_cartoon(
    v: np.ndarray, palette: RainPalette, frame_index: int, cell_px: float
) -> Image.Image:
    """Cel-shaded puffy clouds with ink outlines and falling rain streaks.

    The silhouette is a pixel-space signed distance pushed out by tileable
    puffs, so puffs keep the same on-screen size at every zoom. Each frame
    drifts the puffs a few pixels and lets the rain streaks fall a few pixels;
    the texture tiles, so the drift never snaps back.
    """
    height, width = v.shape
    texture = _puff_texture()
    n = texture.shape[0]
    rows = (np.arange(height) + frame_index * CARTOON_DRIFT_PX // 2) % n
    cols = (np.arange(width) + frame_index * CARTOON_DRIFT_PX) % n
    bumps = texture[np.ix_(rows, cols)]

    # Signed distance (px, > 0 inside) from a wide smooth ramp around the edge
    radius = int(CARTOON_PUFF_PX * 1.2)
    soft = _box_blur((v > DRY_THRESHOLD).astype(np.float32), radius)
    gy, gx = np.gradient(soft)
    slope = np.maximum(np.sqrt(gx * gx + gy * gy), np.float32(1 / (4 * radius)))
    sd = np.clip((soft - 0.5) / slope, -2 * radius, 2 * radius)
    sd += CARTOON_PUFF_PX * (bumps - np.float32(0.4))
    inner = v + np.float32(0.15) * (bumps - np.float32(0.5))

    if palette.dark:
        fills = np.array([(96, 106, 130), (66, 74, 96), (40, 42, 58)], np.float32)
        outline = np.array((205, 215, 240), np.float32)
        drop = np.array((150, 200, 255), np.float32)
        rim_light, rim_shadow, opacity = 34.0, -26.0, 0.85
    else:
        fills = np.array(
            [(228, 235, 248), (186, 198, 222), (122, 132, 160)], np.float32
        )
        outline = np.array((50, 62, 92), np.float32)
        drop = np.array((30, 100, 220), np.float32)
        rim_light, rim_shadow, opacity = 0.0, -46.0, 0.9

    medium = np.float32(0.0)  # 1 mm/h
    heavy = np.float32(math.log10(5.0))
    fi = _fwidth(inner)
    t1 = np.clip((inner - medium) / fi + 0.5, 0, 1)[..., None]
    t2 = np.clip((inner - heavy) / fi + 0.5, 0, 1)[..., None]
    rgb = fills[0] + (fills[1] - fills[0]) * t1
    rgb += (fills[2] - rgb) * t2
    cover = np.clip(sd + 0.5, 0, 1)

    # Rim light on the top-left, shadow on the bottom-right
    lit = np.clip(0.5 - _shift(sd, 5, 5, -1.0), 0, 1) * cover
    shaded = np.clip(0.5 - _shift(sd, -5, -5, -1.0), 0, 1) * cover
    rgb += (lit * rim_light + shaded * rim_shadow)[..., None]

    # Thick ink on the silhouette, thinner on the inner levels
    ink = np.clip(1.8 - np.abs(sd - 1.0), 0, 1)
    medium_ink = np.clip(1.2 - np.abs(inner - medium) / fi, 0, 1) * 0.5 * cover
    heavy_ink = np.clip(1.2 - np.abs(inner - heavy) / fi, 0, 1) * 0.7 * cover
    ink = np.maximum(np.maximum(ink, medium_ink), heavy_ink)

    ys, xs = _grid(height, width)
    lane = (xs + (ys * 0.35).astype(np.int32)) % 16
    fall = frame_index * CARTOON_FALL_PX % CARTOON_DASH_PERIOD
    dash = ((ys - fall + (xs // 16) * 7) % CARTOON_DASH_PERIOD) < 10
    streak = dash & (
        ((inner > medium) & (lane < 2)) | ((inner > heavy) & (lane % 8 < 2))
    )
    rain = (streak * cover * 0.9).astype(np.float32)[..., None]
    rgb = rgb * (1 - rain) + drop * rain
    rgb = rgb * (1 - ink[..., None]) + outline * ink[..., None]
    alpha = np.maximum(np.maximum(cover * opacity, ink), rain[..., 0])
    rgba = np.concatenate([rgb, alpha[..., None] * 255], axis=-1)
    return Image.fromarray(np.clip(rgba + 0.5, 0, 255).astype(np.uint8), "RGBA")


_RENDERERS: Final[
    dict[
        RadarRendering,
        Callable[[np.ndarray, RainPalette, float, float], Image.Image],
    ]
] = {
    RadarRendering.SMOOTH: _render_smooth,
    RadarRendering.ISOBANDS: _render_isobands,
    RadarRendering.WEATHER_MAP: _render_weather_map,
    RadarRendering.SOFT_3D: _render_soft_3d,
    RadarRendering.CARTOON: _render_cartoon,
}
