from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import utcnow

from . import DOMAIN
from .coordinator import (
    NLWeatherAlertsCoordinator,
    NLWeatherConfigEntry,
    NLWeatherNowcastCoordinator,
)
from .KNMI.alerts import Alert, get_alerts_for_location


@dataclass(frozen=True)
class AlertBinarySensorDescription(BinarySensorEntityDescription):
    is_on_fn: Callable[[Alert, datetime], bool] = field(
        default=lambda alert, now: False, repr=False
    )


ALERT_BINARY_SENSOR_DESCRIPTIONS: list[AlertBinarySensorDescription] = [
    AlertBinarySensorDescription(
        key="alert_active",
        icon="mdi:alert-box-outline",
        translation_key="weather_alert_active",
        is_on_fn=lambda alert, now: alert.is_active(now),
    ),
    AlertBinarySensorDescription(
        key="alert_expected",
        icon="mdi:alert-outline",
        translation_key="weather_alert_expected",
        is_on_fn=lambda alert, now: alert.onset > now,
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: NLWeatherConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    for subentry_id, subentry in config_entry.subentries.items():
        alerts_coordinator = config_entry.runtime_data.alerts_coordinator
        nowcast_coordinator = config_entry.runtime_data.nowcast_coordinators[
            subentry_id
        ]
        async_add_entities(
            [
                *[
                    NLWeatherAlertSensor(
                        alerts_coordinator, config_entry, subentry, desc
                    )
                    for desc in ALERT_BINARY_SENSOR_DESCRIPTIONS
                ],
                NLWeatherPrecipitationNowcastSensor(
                    nowcast_coordinator, config_entry, subentry
                ),
            ],
            config_subentry_id=subentry_id,
        )


class NLWeatherAlertSensor(
    CoordinatorEntity[NLWeatherAlertsCoordinator], BinarySensorEntity
):
    entity_description: AlertBinarySensorDescription

    def __init__(
        self,
        coordinator: NLWeatherAlertsCoordinator,
        config_entry: NLWeatherConfigEntry,
        subentry: ConfigSubentry,
        desc: AlertBinarySensorDescription,
    ) -> None:
        super().__init__(coordinator)

        self._lat = subentry.data[CONF_LATITUDE]
        self._lon = subentry.data[CONF_LONGITUDE]

        self.entity_description = desc
        self._attr_unique_id = (
            f"{config_entry.entry_id}_{subentry.subentry_id}_{desc.key}"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{config_entry.entry_id}_{subentry.subentry_id}")},
        )
        self._attr_has_entity_name = True

    @property
    def is_on(self):
        # Only re-evaluated on coordinator updates, so an alert can start or
        # expire up to one polling interval late.
        now = utcnow()
        return any(
            self.entity_description.is_on_fn(alert, now)
            for alert in get_alerts_for_location(
                self.coordinator.data, self._lat, self._lon
            )
        )


class NLWeatherPrecipitationNowcastSensor(
    CoordinatorEntity[NLWeatherNowcastCoordinator], BinarySensorEntity
):
    def __init__(
        self,
        coordinator: NLWeatherNowcastCoordinator,
        config_entry: NLWeatherConfigEntry,
        subentry: ConfigSubentry,
    ) -> None:
        super().__init__(coordinator)

        self._attr_unique_id = (
            f"{config_entry.entry_id}_{subentry.subentry_id}_precipitation_nowcast"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{config_entry.entry_id}_{subentry.subentry_id}")},
        )
        self._attr_has_entity_name = True
        self.entity_description = BinarySensorEntityDescription(
            key="precipitation_nowcast",
            icon="mdi:weather-pouring",
            translation_key="precipitation_nowcast",
        )

    @property
    def extra_state_attributes(self):
        if self.coordinator.data is None:
            return {"forecast": []}
        return {"forecast": self.coordinator.data}

    @property
    def is_on(self):
        if self.coordinator.data is None:
            return False

        now = utcnow()
        return any(
            p["datetime"] > now and p["precipitation"] > 0
            for p in self.coordinator.data
        )
