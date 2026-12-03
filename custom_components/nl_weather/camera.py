"""Provide animated GIF loops of KNMI radar images fetched from WMS."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import time
from datetime import UTC, datetime, timedelta
from random import randint

from homeassistant.components.camera import Camera
from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util
from PIL import Image, ImageChops, ImageDraw
from PIL.ImageFile import ImageFile

from .const import (
    CONF_CENTER_LATITUDE,
    CONF_CENTER_LONGITUDE,
    CONF_CENTER_MODE,
    CONF_MAP_PROVIDER,
    CONF_MAP_STYLE,
    CONF_MARK_LOCATIONS,
    CONF_RADAR_RENDERING,
    CONF_RADAR_STYLE,
    CONF_ZOOM_LEVEL,
    DARK_RADAR_SCREEN_STRENGTH,
    DEFAULT_CENTER_MODE,
    DEFAULT_MAP_PROVIDER,
    DEFAULT_OSM_MAP_STYLE,
    DEFAULT_RADAR_RENDERING,
    DEFAULT_RADAR_STYLE,
    DEFAULT_ZOOM_LEVEL,
    DOMAIN,
    OSM_CACHE_TTL_SECONDS,
    RADAR_STYLES,
    CenterMode,
    MapProvider,
    OSMMapStyle,
    RadarRendering,
    RadarStyle,
)
from .coordinator import NLWeatherConfigEntry
from .KNMI.helpers import Coordinate, add_location_markers
from .KNMI.osm import (
    OSMTileManager,
    calculate_auto_zoom_and_bbox,
    calculate_bbox_for_zoom,
    calculate_weighted_center,
    fit_view_to_radar_extent,
    get_known_zones,
)
from .KNMI.radar_render import palette_for_style, render_radar_layer
from .KNMI.wms import WMSException

_LOGGER = logging.getLogger(__name__)

# BBOX in EPSG:3857 (Web Mercator). This is (49.14, 0.0, 54,68, 8.98) in EPSG:4326
BACKGROUND_IMAGE_BBOX = (0.0, 6300000, 1000000, 7300000)
BACKGROUND_IMAGE_BBOX_PARAM = ",".join(map(str, BACKGROUND_IMAGE_BBOX))
# Radar frames rendered at the same time. More threads only fight over the GIL
# and stall the event loop; two keep it responsive and finish fastest.
FRAME_PROCESSING_CONCURRENCY = 2


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: NLWeatherConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([PrecipitationRadarCam(config_entry)])


class PrecipitationRadarCam(Camera):
    """A camera component producing animated radar-imagery GIFs.

    Rain radar imagery camera based on image URL taken from [0].

    [0]: https://dataplatform.knmi.nl/dataset/radar-forecast-2-0
    """

    _radar_style: RadarStyle
    _background_image: ImageFile
    # Drawn above the radar (vector map style only): place names and markers
    _label_layer: Image.Image | None = None
    _last_image: bytes | None = None
    _last_image_dt: datetime | None = None
    _last_modified: datetime | None = None
    _loading = False
    _mark_locations = True
    _locations: list[Coordinate]
    # Extent (EPSG:3857) shown by the background image. Radar frames are always
    # requested for BACKGROUND_IMAGE_BBOX at _wms_size (so all users share the
    # Adaguc cache) and then cropped/scaled locally to this extent.
    _view_bbox: tuple[float, float, float, float]
    _wms_size: tuple[int, int]

    def __init__(self, config_entry: NLWeatherConfigEntry) -> None:
        super().__init__()

        # Condition that guards the loading indicator.
        # Ensures that only one reader can cause an http request at the same
        # time, and that all readers are notified after this request completes.
        self._condition = asyncio.Condition()

        self._attr_unique_id = f"{config_entry.entry_id}_precipitation_radar"

        self._attr_device_info = DeviceInfo(
            name="Neerslagradar",
            entry_type=DeviceEntryType.SERVICE,
            identifiers={(DOMAIN, f"{config_entry.entry_id}_precipitation_radar")},
            manufacturer="KNMI.nl",
            configuration_url="https://www.knmi.nl",
        )
        self._attr_translation_key = "precipitation_radar"

        self._ns = config_entry.runtime_data.notification_service
        self._wms = config_entry.runtime_data.wms
        self._config_entry = config_entry

        self._map_provider = config_entry.options.get(
            CONF_MAP_PROVIDER, DEFAULT_MAP_PROVIDER
        )
        self._map_style = OSMMapStyle(
            config_entry.options.get(CONF_MAP_STYLE, DEFAULT_OSM_MAP_STYLE)
        )
        self._radar_style_key = config_entry.options.get(
            CONF_RADAR_STYLE, DEFAULT_RADAR_STYLE
        )
        self._radar_style = RADAR_STYLES[self._radar_style_key]
        self._radar_rendering = RadarRendering(
            config_entry.options.get(CONF_RADAR_RENDERING, DEFAULT_RADAR_RENDERING)
        )
        self._rain_palette = palette_for_style(self._radar_style_key)

        self._zoom_level = config_entry.options.get(CONF_ZOOM_LEVEL, DEFAULT_ZOOM_LEVEL)
        self._center_mode = config_entry.options.get(
            CONF_CENTER_MODE, DEFAULT_CENTER_MODE
        )
        self._center_latitude = config_entry.options.get(CONF_CENTER_LATITUDE)
        self._center_longitude = config_entry.options.get(CONF_CENTER_LONGITUDE)

        self._mark_locations = config_entry.options.get(CONF_MARK_LOCATIONS, True)

        self._view_bbox = BACKGROUND_IMAGE_BBOX
        self._background_mtime: float | None = None

        # Subentry locations
        self._locations = []
        for s in config_entry.subentries.values():
            self._locations.append(
                Coordinate(s.data[CONF_LATITUDE], s.data[CONF_LONGITUDE])
            )

    def _add_locations_markers(
        self, img: Image.Image, bbox: tuple[float, float, float, float]
    ) -> Image.Image:
        return add_location_markers(
            img, self._locations, self._radar_style.marker_color, bbox
        )

    def _load_static_background(self) -> Image.Image:
        self._label_layer = None
        path = os.path.join(
            os.path.dirname(__file__), self._radar_style.background_image
        )

        with open(path, "rb") as f:
            img = Image.open(f, formats=["PNG"]).convert("RGBA")

        if self._mark_locations:
            img = self._add_locations_markers(img, BACKGROUND_IMAGE_BBOX)

        return img

    def _static_background_size(self) -> tuple[int, int]:
        path = os.path.join(
            os.path.dirname(__file__), self._radar_style.background_image
        )
        with Image.open(path, formats=["PNG"]) as img:
            return img.size

    async def async_load_background(self) -> None:
        self._wms_size = await self.hass.async_add_executor_job(
            self._static_background_size
        )

        if self._map_provider == MapProvider.STATIC:
            self._view_bbox = BACKGROUND_IMAGE_BBOX
            self._background_image = await self.hass.async_add_executor_job(
                self._load_static_background
            )
            return

        # OSM Provider
        session = async_get_clientsession(self.hass)
        cache_dir = self.hass.config.path(".storage", "ha_nl_weather")
        tile_manager = OSMTileManager(session, cache_dir)

        zones = get_known_zones(self.hass, self._config_entry)
        for lat, lon, _ in zones:
            coord = Coordinate(lat, lon)
            if coord not in self._locations:
                self._locations.append(coord)

        if (
            self._center_mode == CenterMode.CUSTOM
            and self._center_latitude is not None
            and self._center_longitude is not None
        ):
            center = Coordinate(
                lat=float(self._center_latitude),
                lon=float(self._center_longitude),
            )
        else:
            center = calculate_weighted_center(zones)

        osm_size = (1024, 1024)
        if str(self._zoom_level).lower() == DEFAULT_ZOOM_LEVEL:
            zoom, bbox = calculate_auto_zoom_and_bbox(
                zones, center, image_size=osm_size, padding=0.50
            )
        else:
            zoom = int(self._zoom_level)
            bbox = calculate_bbox_for_zoom(center, zoom, image_size=osm_size)

        # Zooming out beyond the radar extent shows no extra data, so fall back to
        # the default extent instead of recentering on the zones.
        zoom, bbox, osm_size = fit_view_to_radar_extent(
            zoom, bbox, osm_size, BACKGROUND_IMAGE_BBOX, self._wms_size
        )
        self._view_bbox = bbox

        is_dark = self._radar_style_key == "dark"
        if self._map_style == OSMMapStyle.MINIMALIST:
            layers = await tile_manager.async_get_vector_layers(
                self.hass, bbox, osm_size, is_dark
            )
            img = layers.terrain.convert("RGBA")
            label_layer: Image.Image | None = layers.labels
            bg_cache_path = tile_manager.vector_cache_path(bbox, osm_size, is_dark)
        else:
            img = await tile_manager.async_get_osm_background(
                self.hass, bbox, osm_size, zoom, is_dark
            )
            label_layer = None
            bg_cache_path = tile_manager._get_background_cache_path(
                bbox, osm_size, zoom, "standard", is_dark
            )

        if self._mark_locations:
            # Markers go above the radar when there is a label layer
            if label_layer is not None:
                label_layer = await self.hass.async_add_executor_job(
                    self._add_locations_markers, label_layer, bbox
                )
            else:
                img = await self.hass.async_add_executor_job(
                    self._add_locations_markers, img, bbox
                )

        self._background_image = img
        self._label_layer = label_layer
        try:
            self._background_mtime = await asyncio.to_thread(
                os.path.getmtime, bg_cache_path
            )
        except OSError:
            self._background_mtime = time.time()

    def __needs_refresh(self) -> bool:
        if self._last_modified is None or self._last_image_dt is None:
            return True

        return self._last_modified > self._last_image_dt

    async def __retrieve_radar_image(self, ref_time) -> bool:
        """Retrieve new radar image and return whether this succeeded."""
        if self._map_provider == MapProvider.OSM:
            now = time.time()
            if (
                self._background_image is None
                or self._background_mtime is None
                or (now - self._background_mtime) >= OSM_CACHE_TTL_SECONDS
            ):
                await self.async_load_background()

        time_to_image = await self._fetch_radar_frames(ref_time)

        if not time_to_image:
            _LOGGER.warning("No radar images were successfully retrieved")
            return self._error_image()

        _LOGGER.debug("Done retrieving radar images, now converting to gif")
        self._assemble_radar_gif(time_to_image)
        return True

    async def _fetch_radar_frames(self, ref_time) -> dict[datetime, Image.Image]:
        async def fetch_forecast_with_time(r, t):
            return t, await self._wms.radar_forecast_image(
                r,
                t,
                self._wms_size,
                BACKGROUND_IMAGE_BBOX_PARAM,
                self._radar_style.wms_style,
            )

        async def fetch_realtime_with_time(t):
            return t, await self._wms.radar_real_time_image(
                t,
                self._wms_size,
                BACKGROUND_IMAGE_BBOX_PARAM,
                self._radar_style.wms_style,
            )

        pending_tasks: dict[asyncio.Task[tuple[datetime, io.BytesIO]], datetime] = {}
        # Fetch images from previous hour
        time = ref_time - timedelta(minutes=60)
        while time < ref_time:
            task = asyncio.create_task(fetch_realtime_with_time(time))
            pending_tasks[task] = time
            time += timedelta(minutes=10)

        # Fetch prediction for next two hour
        time = ref_time
        while time <= ref_time + timedelta(minutes=120):
            task = asyncio.create_task(fetch_forecast_with_time(ref_time, time))
            pending_tasks[task] = time
            time += timedelta(minutes=10)

        time_to_image: dict[datetime, Image.Image] = {}
        # Downloaded frames wait here; workers render the earliest one first in
        # the executor, so downloading and rendering overlap, the event loop is
        # never blocked, and a timeout drops the far end of the forecast rather
        # than random frames.
        ready: dict[datetime, io.BytesIO] = {}
        downloads_done = False
        wake = asyncio.Event()

        async def worker() -> None:
            while True:
                if not ready:
                    if downloads_done:
                        return
                    wake.clear()
                    await wake.wait()
                    continue
                img_time = min(ready)
                buf = ready.pop(img_time)
                try:
                    time_to_image[img_time] = await self.hass.async_add_executor_job(
                        self._process_radar_frame, buf, img_time, ref_time
                    )
                except Exception:
                    _LOGGER.exception("Error processing radar image")

        workers = [
            asyncio.create_task(worker()) for _ in range(FRAME_PROCESSING_CONCURRENCY)
        ]

        _LOGGER.debug(f"Fetching {len(pending_tasks)} radar images")

        try:
            # We seem to have 10 seconds to assemble the image. Wait for 7 seconds and allow for some time to assemble the gif
            async with asyncio.timeout(7):
                for completed_task in asyncio.as_completed(pending_tasks.keys()):
                    try:
                        img_time, buf = await completed_task
                    except (TimeoutError, WMSException) as e:
                        _LOGGER.warning("Error processing radar image: %s", e)
                        continue
                    except Exception:
                        _LOGGER.exception("Error processing radar image")
                        break
                    ready[img_time] = buf
                    wake.set()
                downloads_done = True
                wake.set()
                await asyncio.gather(*workers)
        except TimeoutError:
            _LOGGER.warning(
                f"Retrieving radar images timed out after 7 seconds and {len(time_to_image)} radar frames"
            )
        finally:
            for task in (*pending_tasks, *workers):
                task.cancel()

        _LOGGER.debug(f"Retrieved and processed {len(time_to_image)} radar frames")
        return time_to_image

    def _process_radar_frame(
        self, buf: io.BytesIO, img_time: datetime, ref_time: datetime
    ) -> Image.Image:
        img = Image.open(buf, formats=["PNG"]).convert("RGBA")
        del buf

        if self._label_layer is not None:
            # Vector map: terrain, then the radar in the chosen rendering, then
            # labels and markers
            radar = render_radar_layer(
                img,
                self._radar_rendering,
                self._rain_palette,
                BACKGROUND_IMAGE_BBOX,
                self._view_bbox,
                self._background_image.size,
                frame_index=int(img_time.timestamp() // 600),
            )
            img.close()
            img = self._background_image.copy()
            img.alpha_composite(radar)
            img.alpha_composite(self._label_layer)
        else:
            if self._view_bbox != BACKGROUND_IMAGE_BBOX:
                img = self._crop_radar_to_view(img)
            if self._map_provider == MapProvider.OSM:
                img = self._tint_map_with_radar(img)

        draw = ImageDraw.Draw(img)
        draw.text(
            (28, 28),
            dt_util.as_local(img_time).strftime("%a %H:%M"),
            fill=self._radar_style.time_past_color
            if img_time <= ref_time
            else self._radar_style.time_future_color,
            font_size=45,
            stroke_width=0.8,
        )

        composite = Image.composite(img, self._background_image, img)
        img.close()
        return composite

    def _crop_radar_to_view(self, img: Image.Image) -> Image.Image:
        """Crop the default-extent radar frame to the view extent.

        Nearest-neighbour scaling keeps the radar pixels sharp; areas outside the
        radar extent become transparent.
        """
        bxmin, bymin, bxmax, bymax = BACKGROUND_IMAGE_BBOX
        vxmin, vymin, vxmax, vymax = self._view_bbox
        width, height = img.size
        scale_x = width / (bxmax - bxmin)
        scale_y = height / (bymax - bymin)
        extent = (
            (vxmin - bxmin) * scale_x,
            (bymax - vymax) * scale_y,
            (vxmax - bxmin) * scale_x,
            (bymax - vymin) * scale_y,
        )
        cropped = img.transform(
            self._background_image.size,
            Image.Transform.EXTENT,
            extent,
            resample=Image.Resampling.NEAREST,
        )
        img.close()
        return cropped

    def _tint_map_with_radar(self, img: Image.Image) -> Image.Image:
        """Blend radar into the map so roads and labels stay visible underneath.

        Multiply darkens a light map with the radar colours; screen lightens a dark
        map with the dimmed radar. Done before drawing the timestamp, so the text
        is not blended.
        """
        background = self._background_image.convert("RGB")
        radar = img.convert("RGB")
        if self._radar_style_key == "dark":
            radar = radar.point(lambda v: round(v * DARK_RADAR_SCREEN_STRENGTH))
            tinted = ImageChops.screen(background, radar)
        else:
            tinted = ImageChops.multiply(background, radar)
        tinted = tinted.convert("RGBA")
        tinted.putalpha(img.getchannel("A"))
        img.close()
        return tinted

    def _error_image(self) -> bool:
        with io.BytesIO() as output:
            img = self._background_image.copy()
            draw = ImageDraw.Draw(img)
            draw.text(
                (28, 28),
                "No radar images were successfully retrieved (check log)",
                fill="red",
                font_size=40,
                stroke_width=0.8,
            )
            img.save(output, format="GIF")
            self._last_image = output.getvalue()

        return True

    def _assemble_radar_gif(self, time_to_image: dict[datetime, Image.Image]) -> None:
        sorted_times = sorted(time_to_image.keys())
        images = [time_to_image[t] for t in sorted_times]

        with io.BytesIO() as output:
            images[0].save(
                output,
                format="GIF",
                save_all=True,
                append_images=images[1:],
                optimize=False,
                duration=300,
                loop=1,
                disposal=2,
            )
            self._last_image = output.getvalue()

        for img in images:
            img.close()

        _LOGGER.debug("Stored image")

    async def __latest_image_datetime(self):
        # Get the latest available image from a GetCapabilities call
        try:
            tree = await self._wms.get_capabilities_radar()
        except WMSException as e:
            _LOGGER.warning("Cannot GetCapabilities from WMS: %s", e)
            return None

        root = tree.getroot()

        for dim in root.findall(".//{*}Dimension[@name='time']"):
            _, end, _ = dim.text.strip().split("/")
            return datetime.fromisoformat(end)
        return None

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        if not self.__needs_refresh():
            return self._last_image

        if self._last_modified is None:
            # No event received yet
            self._last_modified = await self.__latest_image_datetime()
            if self._last_modified is None:
                return None

        # get lock, check if loading, await notification if loading
        async with self._condition:
            # Check in loop. wait() method may return spuriously
            while self._loading:
                _LOGGER.debug("already loading - waiting for notification")
                await self._condition.wait()

            if not self.__needs_refresh():
                return self._last_image
            else:
                # Set loading status **while holding lock**, makes other tasks wait
                self._loading = True

        try:
            was_updated = await self.__retrieve_radar_image(self._last_modified)

            if was_updated:
                self._last_image_dt = self._last_modified

            return self._last_image
        finally:
            # get lock, unset loading status, notify all waiting tasks
            async with self._condition:
                self._loading = False
                self._condition.notify_all()

    async def _set_latest(self, event):
        # Allowing for some time for the image to be available in WMS, plus some jitter time to allow to hit the cache more often
        await asyncio.sleep(15 + randint(0, 10))
        self._last_modified = datetime.strptime(
            event["data"]["filename"], "RAD_NL25_RAC_FM_%Y%m%d%H%M.h5"
        ).replace(tzinfo=UTC)

    async def async_added_to_hass(self):
        self._ns.set_callback("radar_forecast", self._attr_unique_id, self._set_latest)

        await self.async_load_background()
