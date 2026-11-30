"""Render OpenMapTiles-schema vector tiles (OpenFreeMap) into map layers.

The map is split into a terrain layer (drawn below the radar) and a
transparent label layer (drawn above it), so place names stay readable
under precipitation.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from .helpers import EARTH_RADIUS_METERS
from .mvt import GEOM_LINESTRING, GEOM_POLYGON, Feature, Layer

WORLD_CIRCUMFERENCE: float = 2.0 * math.pi * EARTH_RADIUS_METERS
SUPERSAMPLE: int = 2
ATTRIBUTION: str = "© OpenFreeMap © OpenMapTiles © OpenStreetMap"
FONT_PATH: str = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "fonts", "NotoSans-Regular-subset.ttf"
)

TileKey = tuple[int, int]
BBox = tuple[float, float, float, float]
Color = tuple[int, int, int]


@dataclass(frozen=True)
class Palette:
    background: Color
    water: Color
    urban: Color
    green: Color
    road_minor: Color
    road_major: Color
    road_motorway: Color
    rail: Color
    boundary: Color
    label: Color
    label_halo: Color


LIGHT = Palette(
    background=(242, 243, 240),
    water=(194, 205, 212),
    urban=(234, 234, 230),
    green=(225, 232, 222),
    road_minor=(255, 255, 255),
    road_major=(255, 255, 255),
    road_motorway=(250, 236, 214),
    rail=(215, 215, 215),
    boundary=(170, 170, 185),
    label=(85, 85, 90),
    label_halo=(250, 250, 250),
)
DARK = Palette(
    background=(22, 23, 26),
    water=(36, 44, 56),
    urban=(28, 29, 32),
    green=(26, 31, 28),
    road_minor=(48, 49, 54),
    road_major=(62, 63, 70),
    road_motorway=(86, 80, 70),
    rail=(45, 45, 50),
    boundary=(95, 95, 110),
    label=(185, 185, 190),
    label_halo=(18, 18, 20),
)

GREEN_CLASSES = frozenset(
    {"wood", "forest", "grass", "park", "nature_reserve", "meadow", "scrub", "wetland"}
)
URBAN_CLASSES = frozenset(
    {"residential", "suburb", "neighbourhood", "industrial", "commercial", "retail"}
)

# class -> (minimum view zoom, base width in px at zoom 12, palette attribute)
# Ordered from top to bottom of the drawing stack.
ROAD_CLASSES: dict[str, tuple[float, float, str]] = {
    "motorway": (5, 3.2, "road_motorway"),
    "trunk": (6, 2.6, "road_major"),
    "primary": (8, 2.2, "road_major"),
    "secondary": (9, 1.8, "road_major"),
    "tertiary": (10, 1.4, "road_minor"),
    "minor": (12, 1.0, "road_minor"),
    "service": (14, 0.6, "road_minor"),
}

# place class -> (minimum view zoom, font size at 1024 px)
PLACE_CLASSES: dict[str, tuple[float, int]] = {
    "city": (0, 16),
    "town": (8, 14),
    "village": (11, 12),
    "suburb": (12, 12),
    "hamlet": (13, 11),
}


@dataclass
class MapLayers:
    """Terrain to draw below the radar, labels to draw above it."""

    terrain: Image.Image  # RGB
    labels: Image.Image  # RGBA, transparent except text


@lru_cache(maxsize=16)
def _font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(FONT_PATH, size)


def render_layers(
    tiles: dict[TileKey, dict[str, Layer]],
    tile_zoom: int,
    view_zoom: float,
    bbox: BBox,
    size: tuple[int, int],
    dark: bool,
) -> MapLayers:
    """Render decoded tiles covering bbox (EPSG:3857) into terrain and labels."""
    palette = DARK if dark else LIGHT
    projector = _Projector(tile_zoom, bbox, size)
    terrain = _render_terrain(tiles, projector, view_zoom, palette)
    labels = _render_labels(tiles, projector, view_zoom, size, palette)
    return MapLayers(terrain, labels)


class _Projector:
    """Map tile coordinates to supersampled output pixels."""

    def __init__(self, tile_zoom: int, bbox: BBox, size: tuple[int, int]) -> None:
        self.tile_meters = WORLD_CIRCUMFERENCE / (2**tile_zoom)
        self.bbox = bbox
        self.width = size[0] * SUPERSAMPLE
        self.height = size[1] * SUPERSAMPLE
        self.sx = self.width / (bbox[2] - bbox[0])
        self.sy = self.height / (bbox[3] - bbox[1])

    def for_tile(
        self, key: TileKey, extent: int
    ) -> Callable[[tuple[int, int]], tuple[float, float]]:
        tx, ty = key
        origin_x = tx * self.tile_meters - WORLD_CIRCUMFERENCE / 2.0
        origin_y = WORLD_CIRCUMFERENCE / 2.0 - ty * self.tile_meters
        k = self.tile_meters / extent
        xmin, _, _, ymax = self.bbox
        sx, sy = self.sx, self.sy

        def project(point: tuple[int, int]) -> tuple[float, float]:
            return (
                (origin_x + point[0] * k - xmin) * sx,
                (ymax - (origin_y - point[1] * k)) * sy,
            )

        return project


def _features(
    tiles: dict[TileKey, dict[str, Layer]],
    projector: _Projector,
    layer_name: str,
    geom_type: int,
    predicate: Callable[[dict[str, Any]], bool],
) -> Iterator[tuple[Feature, Callable]]:
    for key, layers in tiles.items():
        layer = layers.get(layer_name)
        if layer is None:
            continue
        project = projector.for_tile(key, layer.extent)
        for feature in layer.features:
            if feature.type == geom_type and predicate(feature.props):
                yield feature, project


def _render_terrain(
    tiles: dict[TileKey, dict[str, Layer]],
    projector: _Projector,
    view_zoom: float,
    palette: Palette,
) -> Image.Image:
    width, height = projector.width, projector.height
    img = Image.new("RGB", (width, height), palette.background)
    draw = ImageDraw.Draw(img)
    # Roads get thicker when zooming in
    width_scale = SUPERSAMPLE * max(0.35, min(2.5, 2 ** ((view_zoom - 12) * 0.5)))

    def fill(layer: str, color: Color, predicate) -> None:
        mask = Image.new("L", (width, height), 0)
        mask_draw = ImageDraw.Draw(mask)
        for feature, project in _features(
            tiles, projector, layer, GEOM_POLYGON, predicate
        ):
            for ring in feature.geometry():
                if len(ring) < 3:
                    continue
                # Exterior rings have positive area in tile coordinates (y down),
                # holes negative; clear holes so the layer below shows through.
                area = sum(
                    ring[i][0] * ring[i + 1][1] - ring[i + 1][0] * ring[i][1]
                    for i in range(len(ring) - 1)
                )
                mask_draw.polygon(
                    [project(p) for p in ring], fill=255 if area > 0 else 0
                )
        img.paste(color, mask=mask)

    def lines(layer: str, predicate, color: Color, base_width: float) -> None:
        line_width = max(1, round(base_width * width_scale))
        for feature, project in _features(
            tiles, projector, layer, GEOM_LINESTRING, predicate
        ):
            for part in feature.geometry():
                if len(part) > 1:
                    draw.line(
                        [project(p) for p in part],
                        fill=color,
                        width=line_width,
                        joint="curve",
                    )

    def not_tunnel(props: dict[str, Any]) -> bool:
        return props.get("brunnel") != "tunnel"

    fill("landuse", palette.urban, lambda p: p.get("class") in URBAN_CLASSES)
    fill("landcover", palette.green, lambda p: p.get("class") in GREEN_CLASSES)
    fill("park", palette.green, lambda p: True)
    fill("water", palette.water, not_tunnel)
    lines(
        "waterway",
        lambda p: p.get("class") in ("river", "canal") and not_tunnel(p),
        palette.water,
        1.6,
    )
    lines(
        "boundary",
        lambda p: (p.get("admin_level") or 99) <= 2 and not p.get("maritime"),
        palette.boundary,
        1.0,
    )
    lines(
        "boundary",
        lambda p: 2 < (p.get("admin_level") or 99) <= 4 and not p.get("maritime"),
        palette.boundary,
        0.6,
    )
    if view_zoom >= 9:
        lines(
            "transportation",
            lambda p: p.get("class") == "rail" and not_tunnel(p),
            palette.rail,
            0.8,
        )
    # Minor roads first, motorways on top
    for road_class, (min_zoom, base_width, color_attr) in reversed(
        ROAD_CLASSES.items()
    ):
        if view_zoom >= min_zoom:
            lines(
                "transportation",
                lambda p, c=road_class: p.get("class") == c and not_tunnel(p),
                getattr(palette, color_attr),
                base_width,
            )

    return img.resize(
        (width // SUPERSAMPLE, height // SUPERSAMPLE), Image.Resampling.LANCZOS
    )


def _render_labels(
    tiles: dict[TileKey, dict[str, Layer]],
    projector: _Projector,
    view_zoom: float,
    size: tuple[int, int],
    palette: Palette,
) -> Image.Image:
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    text_scale = size[0] / 1024
    halo = (*palette.label_halo, 255)
    color = (*palette.label, 255)

    # Collect candidate labels, highest priority first
    candidates: list[tuple[tuple[int, int], str, str, float, float]] = []
    seen: set[str] = set()
    class_order = list(PLACE_CLASSES)
    for key, layers in tiles.items():
        layer = layers.get("place")
        if layer is None:
            continue
        project = projector.for_tile(key, layer.extent)
        for feature in layer.features:
            place_class = feature.props.get("class")
            name = feature.props.get("name:latin") or feature.props.get("name")
            if (
                place_class not in PLACE_CLASSES
                or view_zoom < PLACE_CLASSES[place_class][0]
                or not name
                or name in seen
            ):
                continue
            geometry = feature.geometry()
            if not geometry:
                continue
            x, y = project(geometry[0][0])
            seen.add(name)
            rank = feature.props.get("rank") or 99
            candidates.append(
                (
                    (class_order.index(place_class), rank),
                    place_class,
                    name,
                    x / SUPERSAMPLE,
                    y / SUPERSAMPLE,
                )
            )
    candidates.sort()

    attribution_font = _font(max(9, round(10 * text_scale)))
    attr_box = draw.textbbox(
        (size[0] - 6, size[1] - 4),
        ATTRIBUTION,
        font=attribution_font,
        anchor="rd",
        stroke_width=2,
    )
    taken: list[tuple[float, float, float, float]] = [attr_box]

    for _priority, place_class, name, x, y in candidates:
        font = _font(round(PLACE_CLASSES[place_class][1] * text_scale))
        left, top, right, bottom = draw.textbbox(
            (x, y), name, font=font, anchor="mm", stroke_width=2
        )
        box = (left - 4, top - 4, right + 4, bottom + 4)
        if box[0] < 0 or box[1] < 0 or box[2] > size[0] or box[3] > size[1]:
            continue
        if any(_overlaps(box, other) for other in taken):
            continue
        taken.append(box)
        draw.text(
            (x, y),
            name,
            font=font,
            anchor="mm",
            fill=color,
            stroke_width=2,
            stroke_fill=halo,
        )

    draw.text(
        (size[0] - 6, size[1] - 4),
        ATTRIBUTION,
        font=attribution_font,
        anchor="rd",
        fill=color,
        stroke_width=2,
        stroke_fill=halo,
    )
    return img


def _overlaps(a: tuple[float, ...], b: tuple[float, ...]) -> bool:
    return not (a[2] < b[0] or a[0] > b[2] or a[3] < b[1] or a[1] > b[3])
