from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from math import floor
from random import randint
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE, CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import utcnow

from .const import (
    APP_ALERTS_API_SCAN_INTERVAL,
    APP_FORECAST_API_SCAN_INTERVAL,
    APP_NOWCAST_API_SCAN_INTERVAL,
    CONF_STATION,
    PARAMETER_ATTRIBUTE_MAP,
)
from .KNMI.alerts import Alert, parse_alerts
from .KNMI.app import App, AppException
from .KNMI.edr import EDR, NotFoundError, ServerError
from .KNMI.grid_definitions import GridDefinitions, GridManager
from .KNMI.helpers import (
    Coordinate,
    coverage_distance,
    format_dt,
    sort_coverages_on_distance,
    unique_items_sorted_by_frequency,
)
from .KNMI.notification_service import NotificationService
from .KNMI.wms import WMS

_LOGGER = logging.getLogger(__name__)


@dataclass
class RuntimeData:
    notification_service: NotificationService
    wms: WMS
    app: App
    edr: EDR
    app_coordinators: dict[str, NLWeatherUpdateCoordinator]
    nowcast_coordinators: dict[str, NLWeatherNowcastCoordinator]
    edr_coordinators: dict[str, NLWeatherEDRCoordinator]
    alerts_coordinator: NLWeatherAlertsCoordinator | None = None


type NLWeatherConfigEntry = ConfigEntry[RuntimeData]


class NLWeatherUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator for NL Weather forecast data."""

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: NLWeatherConfigEntry, subentry: ConfigSubentry
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"NL Weather KNMI App API data coordinator for {entry.title} ({subentry.data[CONF_NAME]})",
            always_update=False,
            update_interval=APP_FORECAST_API_SCAN_INTERVAL,
        )
        self._api = entry.runtime_data.app
        self._location = Coordinate(
            subentry.data[CONF_LATITUDE],
            subentry.data[CONF_LONGITUDE],
        )

    async def _async_setup(self) -> None:
        # Calculate grid cells for this location
        grid_manager = GridManager.default()
        self._forecast_cell = grid_manager.cell(
            GridDefinitions.FORECAST, self._location
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Obtain the latest data from KNMI App API."""
        try:
            summary = await self._api.weather(self._forecast_cell)

            # Fetch all individual days
            for daily_forecast in summary["daily"]["forecast"]:
                day_detail = await self._api.weather_detail(
                    self._forecast_cell, daily_forecast["date"]
                )
                # Augment the summary data with daily data
                daily_forecast["precipitation"]["chance"] = day_detail[
                    "precipitationChance"
                ]["chance"]
                daily_forecast["uv_index"] = (
                    day_detail["uvIndex"]["value"] if "uvIndex" in day_detail else None
                )
                daily_forecast["sunshine_hours"] = day_detail.get("sunshine", {}).get(
                    "hours"
                )
                daily_forecast["wind"] = day_detail["wind"]
                daily_forecast["heatIndex"] = day_detail.get("heatIndex", None)
        except AppException as err:
            # TODO: Improve error handling
            raise UpdateFailed(f"Error while retrieving data: {err}") from err

        # Prune hours that already passed from the data, this is way more convenient to do here already
        current_hour = utcnow().replace(minute=0, second=0, microsecond=0)
        summary["hourly"]["forecast"] = [
            h
            for h in summary["hourly"]["forecast"]
            if datetime.fromisoformat(h["dateTime"]) >= current_hour
        ]

        return summary


class NLWeatherNowcastCoordinator(DataUpdateCoordinator[list[dict[str, Any]]]):
    """Coordinator for NL Weather precipitation nowcast data."""

    def __init__(
        self, hass: HomeAssistant, entry: NLWeatherConfigEntry, subentry: ConfigSubentry
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"NL Weather KNMI App API precipitation nowcast coordinator for {entry.title} ({subentry.data[CONF_NAME]})",
            always_update=False,
            update_interval=APP_NOWCAST_API_SCAN_INTERVAL,
        )
        self._api = entry.runtime_data.app
        self._location = Coordinate(
            subentry.data[CONF_LATITUDE],
            subentry.data[CONF_LONGITUDE],
        )

    async def _async_setup(self) -> None:
        grid_manager = GridManager.default()
        self._radar_cell = grid_manager.cell(GridDefinitions.RADAR, self._location)

    def _get_precipitation_nowcast(self, precipitation_graph):
        """Get 5 minute weather data from the forecast."""
        return [
            {
                "datetime": datetime.fromisoformat(time),
                "precipitation": precipitation_graph["precipitation"]["amounts"][idx],
            }
            for idx, time in enumerate(precipitation_graph["precipitation"]["times"])
        ]

    async def _async_update_data(self) -> list[dict[str, Any]]:
        now = utcnow()
        latest_5_minutes = now.replace(
            minute=floor(now.minute / 5) * 5, second=0, microsecond=0
        )
        try:
            precipitation_graph = await self._api.precipitation_graph(
                self._radar_cell, format_dt(latest_5_minutes)
            )
            return self._get_precipitation_nowcast(precipitation_graph)
        except AppException as err:
            # Nowcast is non-critical for the forecast entity
            raise UpdateFailed(
                f"Error while retrieving precipitation nowcast: {err}"
            ) from err


class NLWeatherAlertsCoordinator(DataUpdateCoordinator[list[Alert]]):
    """Coordinator for nationwide weather alerts."""

    def __init__(self, hass: HomeAssistant, entry: NLWeatherConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"NL Weather KNMI App API nationwide alerts coordinator for {entry.title}",
            always_update=True,
            update_interval=APP_ALERTS_API_SCAN_INTERVAL,
        )
        self._api = entry.runtime_data.app

    async def _async_update_data(self) -> list[Alert]:
        try:
            snapshot = await self._api.alerts_nationwide()
        except AppException as err:
            raise UpdateFailed(f"Error while retrieving alerts: {err}") from err
        return parse_alerts(snapshot)


class NLWeatherEDRCoordinator(DataUpdateCoordinator):
    """Base EDR Coordinator"""

    _DEBOUNCE_SECONDS = 60
    _JITTER_SECONDS = 60
    _FILENAME_FORMAT = "KMDS__OPER_P___10M_OBS_L2_%Y%m%d%H%M.nc"

    _latest_filename_datetime = datetime(
        year=1970, month=1, day=1, hour=0, minute=0, second=0, tzinfo=UTC
    )
    _station_names: dict

    def __init__(
        self, hass, entry: NLWeatherConfigEntry, subentry: ConfigSubentry, ns, edr
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"NL Weather EDR API data coordinator for {subentry.data[CONF_NAME]}",
            update_interval=None,  # no polling
        )
        self._ns = ns
        self._edr = edr
        self._config = subentry.data
        self._subentry = subentry
        self._station_names = {}

        self._location = Coordinate(
            self._config[CONF_LATITUDE],
            self._config[CONF_LONGITUDE],
        )
        self._hass = hass
        self._entry = entry
        self._pending_filename_datetime: datetime | None = None
        self._debounce_cancel = None
        self._fetch_task: asyncio.Task | None = None

    def _async_shutdown(self) -> None:
        self._ns.remove_callback(
            "10-minute-in-situ-meteorological-observations",
            self._subentry.subentry_id,
        )
        if self._debounce_cancel is not None:
            self._debounce_cancel()
            self._debounce_cancel = None
        if self._fetch_task is not None:
            self._fetch_task.cancel()
            self._fetch_task = None
        self._pending_filename_datetime = None

    async def get_coverage_datetime(self, event) -> None:
        filename_datetime = datetime.strptime(
            event["data"]["filename"], self._FILENAME_FORMAT
        ).replace(tzinfo=UTC)

        if filename_datetime < self._latest_filename_datetime:
            _LOGGER.debug(
                "Already got coverage later than datetime: %s",
                filename_datetime,
            )
            return

        if (
            self._pending_filename_datetime is not None
            and filename_datetime < self._pending_filename_datetime
        ):
            _LOGGER.debug(
                "Ignoring older pending EDR datetime: %s; latest pending datetime is %s",
                filename_datetime,
                self._pending_filename_datetime,
            )
            return

        self._pending_filename_datetime = filename_datetime

        if self._debounce_cancel is not None:
            self._debounce_cancel()
        if self._fetch_task is not None:
            self._fetch_task.cancel()
            self._fetch_task = None

        self._debounce_cancel = async_call_later(
            self._hass,
            self._DEBOUNCE_SECONDS,
            self._async_debounce_finished,
        )
        _LOGGER.debug(
            "EDR notification received for %s; waiting %s seconds of quiet time",
            filename_datetime,
            self._DEBOUNCE_SECONDS,
        )

    async def _async_debounce_finished(self, _now) -> None:
        self._debounce_cancel = None
        if self._pending_filename_datetime is None:
            return

        self._fetch_task = self._hass.async_create_task(
            self._async_fetch_pending_coverage(),
            f"NL Weather EDR fetch for {self._subentry.data[CONF_NAME]}",
        )

    async def _async_fetch_pending_coverage(self) -> None:
        filename_datetime = self._pending_filename_datetime
        if filename_datetime is None:
            return

        _LOGGER.debug("Fetch EDR coverage for datetime: %s", filename_datetime)
        for _ in range(3):
            await asyncio.sleep(randint(0, self._JITTER_SECONDS))

            try:
                await self._fetch_coverage_datetime(filename_datetime)
                self._latest_filename_datetime = filename_datetime
                self._pending_filename_datetime = None
                self._fetch_task = None
                return
            except (NotFoundError, ServerError) as err:
                _LOGGER.debug(
                    "Retrying fetching EDR coverage due to error: %s",
                    err,
                )
                continue

        _LOGGER.warning(
            "Could not retrieve latest EDR coverage at %s after 3 attempts",
            filename_datetime,
        )
        self._fetch_task = None

    async def _fetch_coverage_datetime(self, filename_datetime: datetime) -> None:
        raise NotImplementedError

    async def _async_update_data(self):
        """No polling. Just return the already available data."""
        return self.data

    async def _async_setup(self):
        self._latest_filename_datetime = await self._edr.get_latest_datetime()

        self._ns.set_callback(
            "10-minute-in-situ-meteorological-observations",
            self._subentry.subentry_id,
            self.get_coverage_datetime,
        )
        self._entry.async_on_unload(self._async_shutdown)

        # Cache all station names
        stations = await self._edr.locations()
        for feature in stations["features"]:
            self._station_names[feature["id"]] = feature["properties"]["name"]


class NLWeatherAutoEDRCoordinator(NLWeatherEDRCoordinator):
    """Coordinator that gets the closest values for a specific location from a mix of weather stations"""

    def _prepare_data(self, coverages):
        sorted_coverages = sort_coverages_on_distance(coverages, self._location)

        data = {"params": {}, "datetime": None, "station_name": ""}
        stations, distances, datetimes = [], [], []

        for param in PARAMETER_ATTRIBUTE_MAP.values():
            for coverage, distance in sorted_coverages:
                # Not all stations have all sensors
                if param not in coverage["ranges"]:
                    continue
                data["params"][param] = coverage["ranges"][param]["values"][-1]
                # The value may be null for this station
                if data["params"][param] is None:
                    continue
                stations.append(coverage["eumetnet:locationId"])
                distances.append(distance)
                datetimes.append(coverage["domain"]["axes"]["t"]["values"][-1])
                break
            if param not in data["params"]:
                _LOGGER.warning(f"Did not find {param} in any coverage")

        if len(data["params"]) == 0:
            _LOGGER.warning("Did not find a single parameter in the coverages")
            return data

        # Prepare for display
        data["datetime"] = datetime.fromisoformat(
            unique_items_sorted_by_frequency(datetimes)[0]
        )
        data["station_name"] = ", ".join(
            self._station_names[s] for s in unique_items_sorted_by_frequency(stations)
        )
        data["distance"] = unique_items_sorted_by_frequency(distances)[0]

        return data

    async def _fetch_coverage_datetime(self, filename_datetime: datetime) -> None:
        coverages = await self._edr.get_cube_coverages(
            filename_datetime, PARAMETER_ATTRIBUTE_MAP.values()
        )
        self.async_set_updated_data(self._prepare_data(coverages))

    async def _async_setup(self):
        await super()._async_setup()

        # Get some initial observation data
        coverages = await self._edr.get_cube_coverages(
            self._latest_filename_datetime, PARAMETER_ATTRIBUTE_MAP.values()
        )

        self.async_set_updated_data(self._prepare_data(coverages))


class NLWeatherManualEDRCoordinator(NLWeatherEDRCoordinator):
    """Coordinator that gets data for specific weather station"""

    def __init__(
        self, hass, entry: NLWeatherConfigEntry, subentry: ConfigSubentry, ns, edr
    ) -> None:
        super().__init__(hass, entry, subentry, ns, edr)
        self._station = self._config[CONF_STATION]

    def _prepare_data(self, coverage):
        return {
            "datetime": datetime.fromisoformat(
                coverage["domain"]["axes"]["t"]["values"][-1]
            ),
            "station_name": self._station_names[coverage["eumetnet:locationId"]],
            "distance": coverage_distance(coverage, self._location),
            "params": {p: i["values"][-1] for p, i in coverage["ranges"].items()},
        }

    async def _fetch_coverage_datetime(self, filename_datetime: datetime) -> None:
        coverage = await self._edr.get_location_coverage(
            self._station, filename_datetime, PARAMETER_ATTRIBUTE_MAP.values()
        )
        self.async_set_updated_data(self._prepare_data(coverage))

    async def _async_setup(self):
        await super()._async_setup()

        # Get some initial observation data
        try:
            coverage = await self._edr.get_location_coverage(
                self._station,
                self._latest_filename_datetime,
                PARAMETER_ATTRIBUTE_MAP.values(),
            )
            self.async_set_updated_data(self._prepare_data(coverage))
        except NotFoundError:
            _LOGGER.debug(
                f"Could not fill initial data from {self._station} at {self._latest_filename_datetime}"
            )
            # TODO: This doesn't help yet
            self.async_set_updated_data(None)
