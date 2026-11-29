from collections.abc import Callable
from dataclasses import dataclass, field

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.components.weather.const import (
    ATTR_WEATHER_CLOUD_COVERAGE,
    ATTR_WEATHER_DEW_POINT,
    ATTR_WEATHER_HUMIDITY,
    ATTR_WEATHER_PRESSURE,
    ATTR_WEATHER_TEMPERATURE,
    ATTR_WEATHER_VISIBILITY,
    ATTR_WEATHER_WIND_BEARING,
    ATTR_WEATHER_WIND_GUST_SPEED,
    ATTR_WEATHER_WIND_SPEED,
)
from homeassistant.components.weather.significant_change import (
    VALID_CARDINAL_DIRECTIONS,
)
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import (
    CONF_REGION,
    DEGREE,
    PERCENTAGE,
    EntityCategory,
    UnitOfIrradiance,
    UnitOfLength,
    UnitOfPressure,
    UnitOfSpeed,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    ALERT_REGIONS,
    ATTR_WEATHER_CLOUD_CEILING,
    ATTR_WEATHER_SOLAR_RADIATION,
    ATTR_WEATHER_SUNSHINE,
    ATTR_WEATHER_TEMPERATURE_GRASS,
    ATTR_WEATHER_TEMPERATURE_SOIL,
    DOMAIN,
    PARAMETER_ATTRIBUTE_MAP,
    WIND_DIRECTIONS_ICON_MAP,
    Alert,
)
from .coordinator import (
    EDRObservationData,
    NLWeatherConfigEntry,
    NLWeatherEDRCoordinator,
    NLWeatherUpdateCoordinator,
)
from .KNMI.app import Weather, WeatherDailyForecast
from .local_alerts import LOCAL_ALERT_DESCRIPTIONS, NLWeatherLocalAlertSensor


@dataclass(frozen=True)
class AlertSensorDescription(SensorEntityDescription):
    value_fn: Callable[[Weather], object] | None = field(default=None, repr=False)
    extra_state_attributes_fn: Callable[[Weather], dict[str, object]] | None = field(
        default=None, repr=False
    )


@dataclass(frozen=True)
class ObservationSensorDescription(SensorEntityDescription):
    value_fn: Callable[[EDRObservationData], object] | None = field(
        default=None, repr=False
    )


@dataclass(frozen=True)
class ForecastSensorDescription(SensorEntityDescription):
    value_fn: Callable[[Weather], object] | None = field(default=None, repr=False)


def _get_alerts(data: Weather) -> list[dict[str, str]]:
    alerts = data.get("alerts", [])
    return [
        {
            "code": Alert(alert["level"]).value,
            "description": description.strip(),
        }
        for alert in alerts
        if isinstance(alert, dict)
        and isinstance((description := alert.get("description")), str)
        and description.strip()
    ]


def _get_alert_description(data: Weather) -> str | None:
    alerts = _get_alerts(data)
    if not alerts:
        return "none"
    return alerts[0]["description"]


def _get_alert_count(data: Weather) -> int:
    return len(_get_alerts(data))


def _get_alert_attributes(data: Weather) -> dict[str, object]:
    alerts = _get_alerts(data)
    descriptions = [alert["description"] for alert in alerts]
    return {
        "alert_count": len(alerts),
        "alerts": alerts,
        "description": ". ".join(
            description.removesuffix(".") for description in descriptions
        ),
    }


ALERT_SEVERITY: dict[Alert, int] = {
    Alert.NONE: 0,
    Alert.YELLOW: 1,
    Alert.ORANGE: 2,
    Alert.RED: 3,
}


def _get_alert_level(data: Weather) -> Alert:
    highest_alert = Alert.NONE
    highest_severity = ALERT_SEVERITY[Alert.NONE]

    try:
        forecasts = data["hourly"]["forecast"]
        if not isinstance(forecasts, list):
            return Alert.NONE
    except (KeyError, TypeError, AttributeError):
        return Alert.NONE

    for item in forecasts:
        if not isinstance(item, dict):
            continue
        raw_level = item.get("alertLevel")
        if not isinstance(raw_level, str):
            continue
        try:
            alert = Alert(raw_level)
        except ValueError:
            continue

        severity = ALERT_SEVERITY.get(alert, 0)
        if severity > highest_severity:
            highest_severity = severity
            highest_alert = alert
            if highest_severity == ALERT_SEVERITY[Alert.RED]:
                break

    return highest_alert


def _get_observation_param(
    data: EDRObservationData,
    weather_attribute: str,
) -> float | None:
    return data.get("params", {}).get(PARAMETER_ATTRIBUTE_MAP[weather_attribute])


def _get_cloud_coverage(data: EDRObservationData) -> float | int | None:
    okta = _get_observation_param(data, ATTR_WEATHER_CLOUD_COVERAGE)
    if okta is None:
        return None
    if okta == 9:
        return 100
    return round(okta / 8 * 100, 1)


def _get_wind_direction_cardinal(data: EDRObservationData) -> str | None:
    degrees = _get_observation_param(data, ATTR_WEATHER_WIND_BEARING)
    if degrees is None:
        return None
    index = int(((float(degrees) % 360) + 11.25) / 22.5) % 16
    return VALID_CARDINAL_DIRECTIONS[index]


def _get_forecast_temperature(
    day_index: int, temp_key: str
) -> Callable[[Weather], float | None]:
    """Return a value_fn that extracts a forecast temperature.

    The returned callable accepts the full coordinator data dict.
    """

    def _fn(data: Weather) -> float | None:
        try:
            return data["daily"]["forecast"][day_index]["temperature"][temp_key]  # type: ignore[literal-required]
        except (KeyError, IndexError, TypeError, AttributeError):
            return None

    return _fn


def _get_heat_force_index(data: Weather) -> float | None:
    """Return current hourly heat force index from forecast data."""
    try:
        forecast = data["hourly"]["forecast"]
        if isinstance(forecast, list) and forecast and isinstance(forecast[0], dict):
            return forecast[0].get("heatIndex")
    except (KeyError, IndexError, TypeError, AttributeError):
        pass
    return None


def _get_today_forecast(data: Weather) -> WeatherDailyForecast | None:
    """Return the first daily forecast only when it is for the local current date."""
    try:
        forecast = data["daily"]["forecast"]
        if not isinstance(forecast, list) or not forecast:
            return None

        today_forecast = forecast[0]
        if (
            not isinstance(today_forecast, dict)
            or not isinstance(today_forecast.get("date"), str)
            or today_forecast["date"][:10] != dt_util.now().date().isoformat()
        ):
            return None

        return today_forecast
    except (KeyError, IndexError, TypeError, AttributeError):
        return None


def _get_uv_index_today(data: Weather) -> float | None:
    """Return today's UV index from the daily forecast data."""
    today_forecast = _get_today_forecast(data)
    if today_forecast is None:
        return None

    value = today_forecast.get("uv_index")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _get_heat_force_index_today(data: Weather) -> float | None:
    """Return today's daily heat force index from forecast data."""
    today_forecast = _get_today_forecast(data)
    if today_forecast is None:
        return None

    value = today_forecast.get("heatIndex")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


ALERT_SENSOR_DESCRIPTIONS: list[AlertSensorDescription] = [
    AlertSensorDescription(
        key="alert",
        translation_key="weather_alert",
        icon="mdi:weather-cloudy-alert",
        value_fn=_get_alert_description,
        extra_state_attributes_fn=_get_alert_attributes,
    ),
    AlertSensorDescription(
        key="alert_count",
        translation_key="weather_alert_count",
        icon="mdi:counter",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_get_alert_count,
    ),
    AlertSensorDescription(
        key="alert_level",
        translation_key="weather_alert_level",
        icon="mdi:alert-box",
        device_class=SensorDeviceClass.ENUM,
        options=[a.value for a in Alert],
        value_fn=_get_alert_level,
    ),
]


OBSERVATION_SENSOR_DESCRIPTIONS: list[ObservationSensorDescription] = [
    ObservationSensorDescription(
        key="temperature",
        translation_key="observations_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
        value_fn=lambda data: _get_observation_param(data, ATTR_WEATHER_TEMPERATURE),
    ),
    ObservationSensorDescription(
        key="humidity",
        translation_key="observations_humidity",
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=0,
        value_fn=lambda data: _get_observation_param(data, ATTR_WEATHER_HUMIDITY),
    ),
    ObservationSensorDescription(
        key="visibility",
        translation_key="observations_visibility",
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfLength.METERS,
        suggested_display_precision=0,
        value_fn=lambda data: _get_observation_param(data, ATTR_WEATHER_VISIBILITY),
    ),
    ObservationSensorDescription(
        key="pressure",
        translation_key="observations_pressure",
        device_class=SensorDeviceClass.ATMOSPHERIC_PRESSURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPressure.HPA,
        suggested_display_precision=0,
        value_fn=lambda data: _get_observation_param(data, ATTR_WEATHER_PRESSURE),
    ),
    ObservationSensorDescription(
        key="wind_speed",
        translation_key="observations_wind_speed",
        device_class=SensorDeviceClass.WIND_SPEED,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfSpeed.METERS_PER_SECOND,
        suggested_display_precision=1,
        value_fn=lambda data: _get_observation_param(data, ATTR_WEATHER_WIND_SPEED),
    ),
    ObservationSensorDescription(
        key="wind_gust",
        translation_key="observations_wind_gust",
        device_class=SensorDeviceClass.WIND_SPEED,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfSpeed.METERS_PER_SECOND,
        suggested_display_precision=1,
        value_fn=lambda data: _get_observation_param(
            data, ATTR_WEATHER_WIND_GUST_SPEED
        ),
    ),
    ObservationSensorDescription(
        key="dewpoint",
        translation_key="observations_dewpoint",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
        value_fn=lambda data: _get_observation_param(data, ATTR_WEATHER_DEW_POINT),
    ),
    ObservationSensorDescription(
        key="wind_direction",
        translation_key="observations_wind_direction",
        icon="mdi:compass-outline",
        device_class=SensorDeviceClass.WIND_DIRECTION,
        state_class=SensorStateClass.MEASUREMENT_ANGLE,
        native_unit_of_measurement=DEGREE,
        suggested_display_precision=0,
        value_fn=lambda data: _get_observation_param(data, ATTR_WEATHER_WIND_BEARING),
    ),
    ObservationSensorDescription(
        key="cloud_coverage",
        translation_key="observations_cloud_coverage",
        icon="mdi:cloud-percent",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=0,
        value_fn=_get_cloud_coverage,
    ),
    ObservationSensorDescription(
        key="solar_radiation",
        translation_key="observations_solar_radiation",
        device_class=SensorDeviceClass.IRRADIANCE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfIrradiance.WATTS_PER_SQUARE_METER,
        suggested_display_precision=0,
        value_fn=lambda data: _get_observation_param(
            data, ATTR_WEATHER_SOLAR_RADIATION
        ),
    ),
    ObservationSensorDescription(
        key="sunshine",
        translation_key="observations_sunshine",
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=0,
        value_fn=lambda data: _get_observation_param(data, ATTR_WEATHER_SUNSHINE),
    ),
    ObservationSensorDescription(
        key="temperature_grass",
        translation_key="observations_temperature_grass",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
        value_fn=lambda data: _get_observation_param(
            data, ATTR_WEATHER_TEMPERATURE_GRASS
        ),
    ),
    ObservationSensorDescription(
        key="cloud_ceiling",
        translation_key="observations_cloud_ceiling",
        icon="mdi:cloud-arrow-up",
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfLength.FEET,
        suggested_display_precision=0,
        value_fn=lambda data: _get_observation_param(data, ATTR_WEATHER_CLOUD_CEILING),
    ),
    ObservationSensorDescription(
        key="temperature_soil",
        translation_key="observations_temperature_soil",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
        value_fn=lambda data: _get_observation_param(
            data, ATTR_WEATHER_TEMPERATURE_SOIL
        ),
    ),
    ObservationSensorDescription(
        key="wind_direction_cardinal",
        translation_key="observations_wind_direction_cardinal",
        device_class=SensorDeviceClass.ENUM,
        options=VALID_CARDINAL_DIRECTIONS,
        value_fn=_get_wind_direction_cardinal,
    ),
    ObservationSensorDescription(
        key="station_distance",
        translation_key="observations_station_distance",
        device_class=SensorDeviceClass.DISTANCE,
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=1,
        value_fn=lambda data: data.get("distance"),
    ),
    ObservationSensorDescription(
        key="station_name",
        translation_key="observations_station_name",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.get("station_name"),
    ),
    ObservationSensorDescription(
        key="observation_time",
        translation_key="observations_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.get("datetime"),
    ),
]


FORECAST_SENSOR_DESCRIPTIONS: list[ForecastSensorDescription] = [
    ForecastSensorDescription(
        key="forecast_today_high",
        translation_key="forecast_today_high",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        value_fn=_get_forecast_temperature(0, "max"),
    ),
    ForecastSensorDescription(
        key="forecast_today_low",
        translation_key="forecast_today_low",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        value_fn=_get_forecast_temperature(0, "min"),
    ),
    ForecastSensorDescription(
        key="forecast_tomorrow_high",
        translation_key="forecast_tomorrow_high",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        value_fn=_get_forecast_temperature(1, "max"),
    ),
    ForecastSensorDescription(
        key="forecast_tomorrow_low",
        translation_key="forecast_tomorrow_low",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        value_fn=_get_forecast_temperature(1, "min"),
    ),
    ForecastSensorDescription(
        key="heat_force_index",
        translation_key="heat_force_index",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:sun-thermometer",
        value_fn=_get_heat_force_index,
    ),
    ForecastSensorDescription(
        key="heat_force_index_today",
        translation_key="heat_force_index_today",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:sun-thermometer-outline",
        value_fn=_get_heat_force_index_today,
    ),
    ForecastSensorDescription(
        key="uv_index_today",
        translation_key="uv_index_today",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:sun-wireless",
        value_fn=_get_uv_index_today,
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: NLWeatherConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    for subentry_id, subentry in config_entry.subentries.items():
        entities = []
        app_coordinator = config_entry.runtime_data.app_coordinators[subentry_id]
        edr_coordinator = config_entry.runtime_data.edr_coordinators[subentry_id]

        entities = [
            *[
                NLAlertSensor(app_coordinator, config_entry, subentry, desc)
                for desc in ALERT_SENSOR_DESCRIPTIONS
            ],
            *[
                NLForecastSensor(app_coordinator, config_entry, subentry, desc)
                for desc in FORECAST_SENSOR_DESCRIPTIONS
            ],
            *[
                NLObservationSensor(edr_coordinator, config_entry, subentry, desc)
                for desc in OBSERVATION_SENSOR_DESCRIPTIONS
            ],
            AlertRegionSensor(config_entry, subentry),
            *(
                [
                    NLWeatherLocalAlertSensor(
                        config_entry.runtime_data.alerts_coordinator,
                        config_entry,
                        subentry,
                        description,
                    )
                    for description in LOCAL_ALERT_DESCRIPTIONS
                ]
                if config_entry.runtime_data.alerts_coordinator is not None
                else []
            ),
        ]

        async_add_entities(entities, config_subentry_id=subentry_id)


class NLAlertSensor(CoordinatorEntity[NLWeatherUpdateCoordinator], SensorEntity):
    def __init__(
        self,
        coordinator: NLWeatherUpdateCoordinator,
        config_entry: NLWeatherConfigEntry,
        subentry: ConfigSubentry,
        desc: AlertSensorDescription,
    ) -> None:
        super().__init__(coordinator)

        self.entity_description = desc
        self._attr_unique_id = (
            f"{config_entry.entry_id}_{subentry.subentry_id}_{desc.key}"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{config_entry.entry_id}_{subentry.subentry_id}")},
        )
        self._attr_has_entity_name = True
        self._value_fn = desc.value_fn
        self._extra_state_attributes_fn = desc.extra_state_attributes_fn

    @property
    def native_value(self) -> object:  # type: ignore[override]
        """Return the current sensor value."""
        if self.coordinator.data is None or self._value_fn is None:
            return None

        return self._value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:  # type: ignore[override]
        if (
            self.coordinator.data is None
            or self.entity_description.extra_state_attributes_fn is None
        ):
            return None
        return self.entity_description.extra_state_attributes_fn(self.coordinator.data)


class NLObservationSensor(CoordinatorEntity[NLWeatherEDRCoordinator], SensorEntity):
    """Representation of an observation sensor."""

    def __init__(
        self,
        coordinator: NLWeatherEDRCoordinator,
        config_entry: NLWeatherConfigEntry,
        subentry: ConfigSubentry,
        desc: ObservationSensorDescription,
    ) -> None:
        super().__init__(coordinator)

        self.entity_description = desc
        self._attr_unique_id = (
            f"{config_entry.entry_id}_{subentry.subentry_id}_{desc.key}"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{config_entry.entry_id}_{subentry.subentry_id}")},
        )
        self._attr_has_entity_name = True
        self._subentry_id = subentry.subentry_id
        self._value_fn = desc.value_fn

    @property
    def native_value(self) -> object:  # type: ignore[override]
        """Return the current sensor value."""
        if self.coordinator.data is None or self._value_fn is None:
            return None

        return self._value_fn(self.coordinator.data)

    @property
    def icon(self) -> str:  # type: ignore[override]
        """Return the appropriate icon for the sensor."""
        if (
            self.entity_description.key == "wind_direction"
            and self.coordinator.data is not None
            and self._value_fn is not None
        ):
            value = self._value_fn(self.coordinator.data)
            windrgr_value = safe_int(value)

            if windrgr_value is not None:
                return wind_direction_icon(windrgr_value)

        return self.entity_description.icon or ""


class NLForecastSensor(CoordinatorEntity[NLWeatherUpdateCoordinator], SensorEntity):
    def __init__(
        self,
        coordinator: NLWeatherUpdateCoordinator,
        config_entry: NLWeatherConfigEntry,
        subentry: ConfigSubentry,
        desc: ForecastSensorDescription,
    ) -> None:
        super().__init__(coordinator)

        self.entity_description = desc
        self._attr_unique_id = (
            f"{config_entry.entry_id}_{subentry.subentry_id}_{desc.key}"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{config_entry.entry_id}_{subentry.subentry_id}")},
        )
        self._attr_has_entity_name = True
        self._value_fn = desc.value_fn

    @property
    def native_value(self) -> object:  # type: ignore[override]
        """Return the current sensor value."""
        if self.coordinator.data is None or self._value_fn is None:
            return None

        return self._value_fn(self.coordinator.data)


def safe_int(value: object) -> int | None:
    """
    Safely convert a value to an integer.

    Supports:
    - int
    - float
    - str (if numeric)

    Returns None if conversion fails.
    """
    try:
        if isinstance(value, (int, float)):
            return int(value)
        if isinstance(value, str) and value.isdigit():
            return int(value)
    except (TypeError, ValueError):
        pass
    return None


def wind_direction_icon(wind_direction_degrees: int) -> str:
    """
    Generate the icon name based on wind direction degrees.

    Args:
        wind_direction_degrees (int): Wind direction in degrees.

    Returns:
        str: The icon name in the format 'mdi:icon-name'.
    """
    closest_direction = (round((wind_direction_degrees % 360) / 45) * 45) % 360
    icon_direction = WIND_DIRECTIONS_ICON_MAP.get(closest_direction, "compass-outline")
    return f"mdi:{icon_direction}"


class AlertRegionSensor(SensorEntity):
    def __init__(
        self, config_entry: NLWeatherConfigEntry, subentry: ConfigSubentry
    ) -> None:

        self.entity_description = SensorEntityDescription(
            key="alert_region",
            translation_key="alert_region",
            entity_category=EntityCategory.DIAGNOSTIC,
        )
        self._attr_unique_id = (
            f"{config_entry.entry_id}_{subentry.subentry_id}_alert_region"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{config_entry.entry_id}_{subentry.subentry_id}")},
        )
        self._attr_has_entity_name = True
        self._region_id = subentry.data[CONF_REGION]

    @property
    def native_value(self):
        return ALERT_REGIONS.get(self._region_id, self._region_id)
