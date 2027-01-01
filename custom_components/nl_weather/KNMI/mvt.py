"""Minimal Mapbox Vector Tile (MVT) decoder.

Decodes the protobuf wire format directly, so no protobuf, shapely or other
geometry dependency is needed. See https://github.com/mapbox/vector-tile-spec
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

GEOM_POINT = 1
GEOM_LINESTRING = 2
GEOM_POLYGON = 3

_CMD_MOVE_TO = 1
_CMD_LINE_TO = 2
_CMD_CLOSE_PATH = 7

# Protobuf field numbers from vector_tile.proto
_TILE_LAYER = 3
_LAYER_NAME, _LAYER_FEATURE, _LAYER_KEY, _LAYER_VALUE, _LAYER_EXTENT = 1, 2, 3, 4, 5
_FEATURE_TAGS, _FEATURE_TYPE, _FEATURE_GEOMETRY = 2, 3, 4


class MVTDecodeError(ValueError):
    """Raised when a vector tile cannot be decoded."""


Point = tuple[int, int]


@dataclass
class Feature:
    """A single feature; geometry is decoded lazily, only for drawn features."""

    type: int
    props: dict[str, Any]
    _geometry: bytes = field(repr=False)

    def geometry(self) -> list[list[Point]]:
        """Return parts (points, lines or rings) in tile coordinates.

        Polygon rings are closed by repeating their first point.
        """
        try:
            return _decode_geometry(_packed_varints(self._geometry))
        except IndexError as err:
            raise MVTDecodeError("Truncated feature geometry") from err


@dataclass
class Layer:
    """A named layer of features with its coordinate extent."""

    name: str
    extent: int
    features: list[Feature]


def decode_tile(data: bytes) -> dict[str, Layer]:
    """Decode a vector tile into its layers, keyed by layer name."""
    try:
        return {
            layer.name: layer
            for fn, value in _fields(data)
            if fn == _TILE_LAYER
            for layer in (_decode_layer(value),)
        }
    except (IndexError, UnicodeDecodeError, struct.error) as err:
        raise MVTDecodeError(f"Malformed vector tile: {err}") from err


def _decode_layer(data: bytes) -> Layer:
    name = ""
    extent = 4096
    keys: list[str] = []
    values: list[Any] = []
    raw_features: list[bytes] = []

    for fn, value in _fields(data):
        if fn == _LAYER_NAME:
            name = value.decode()
        elif fn == _LAYER_FEATURE:
            raw_features.append(value)
        elif fn == _LAYER_KEY:
            keys.append(value.decode())
        elif fn == _LAYER_VALUE:
            values.append(_decode_value(value))
        elif fn == _LAYER_EXTENT:
            extent = value

    features = []
    for raw in raw_features:
        tags: list[int] = []
        geom_type = 0
        geometry = b""
        for fn, value in _fields(raw):
            if fn == _FEATURE_TAGS:
                tags = _packed_varints(value)
            elif fn == _FEATURE_TYPE:
                geom_type = value
            elif fn == _FEATURE_GEOMETRY:
                geometry = value
        props = {keys[tags[i]]: values[tags[i + 1]] for i in range(0, len(tags), 2)}
        features.append(Feature(geom_type, props, geometry))

    return Layer(name, extent, features)


def _decode_value(data: bytes) -> Any:
    for fn, value in _fields(data):
        if fn == 1:
            return value.decode()
        if fn == 2:
            return struct.unpack("<f", value)[0]
        if fn == 3:
            return struct.unpack("<d", value)[0]
        if fn in (4, 5):
            return value
        if fn == 6:
            return _zigzag(value)
        if fn == 7:
            return bool(value)
    return None


def _decode_geometry(commands: list[int]) -> list[list[Point]]:
    parts: list[list[Point]] = []
    current: list[Point] = []
    x = y = 0
    i = 0
    while i < len(commands):
        command, count = commands[i] & 0x7, commands[i] >> 3
        i += 1
        if command == _CMD_CLOSE_PATH:
            if current:
                current.append(current[0])
            continue
        if command not in (_CMD_MOVE_TO, _CMD_LINE_TO):
            raise MVTDecodeError(f"Unknown geometry command {command}")
        for _ in range(count):
            x += _zigzag(commands[i])
            y += _zigzag(commands[i + 1])
            i += 2
            if command == _CMD_MOVE_TO:
                if current:
                    parts.append(current)
                current = [(x, y)]
            else:
                current.append((x, y))
    if current:
        parts.append(current)
    return parts


def _zigzag(n: int) -> int:
    return (n >> 1) ^ -(n & 1)


def _varint(data: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, pos
        shift += 7


def _packed_varints(data: bytes) -> list[int]:
    out = []
    pos = 0
    while pos < len(data):
        value, pos = _varint(data, pos)
        out.append(value)
    return out


def _fields(data: bytes) -> Iterator[tuple[int, Any]]:
    """Yield (field number, value) pairs of a protobuf message."""
    pos = 0
    end = len(data)
    while pos < end:
        key, pos = _varint(data, pos)
        wire_type = key & 0x7
        if wire_type == 0:
            value, pos = _varint(data, pos)
        elif wire_type == 2:
            length, pos = _varint(data, pos)
            if pos + length > end:
                raise MVTDecodeError("Length-delimited field exceeds buffer")
            value = data[pos : pos + length]
            pos += length
        elif wire_type == 1:
            value = data[pos : pos + 8]
            pos += 8
        elif wire_type == 5:
            value = data[pos : pos + 4]
            pos += 4
        else:
            raise MVTDecodeError(f"Unsupported wire type {wire_type}")
        if pos > end:
            raise MVTDecodeError("Field exceeds buffer")
        yield key >> 3, value
