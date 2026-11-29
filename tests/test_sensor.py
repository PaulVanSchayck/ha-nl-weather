"""Tests for NL Weather sensor platform and helper functions."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from custom_components.nl_weather import sensor as sensor_module
from custom_components.nl_weather.const import Alert
from custom_components.nl_weather.KNMI.alerts import Alert as NationwideAlert
from custom_components.nl_weather.KNMI.alerts import AlertLevel
from custom_components.nl_weather.local_alerts import (
    LOCAL_ALERT_DESCRIPTIONS,
    NLWeatherLocalAlertSensor,
)
from custom_components.nl_weather.sensor import (
    _get_alert_level,
    _get_cloud_coverage,
    _get_heat_force_index,
    _get_heat_force_index_today,
    _get_uv_index_today,
    _get_wind_direction_cardinal,
    safe_int,
    wind_direction_icon,
)


def _local_alert() -> NationwideAlert:
    """Create an active warning polygon covering the configured test location."""
    now = datetime.now(UTC)
    return NationwideAlert(
        warning_id="test-warning",
        weather_type=1368,
        headline="Heavy rain",
        level=AlertLevel.ORANGE,
        onset=now - timedelta(minutes=5),
        expires=now + timedelta(minutes=30),
        polygons=[
            [
                [
                    (4.0, 51.0),
                    (6.0, 51.0),
                    (6.0, 53.0),
                    (4.0, 53.0),
                ]
            ]
        ],
        description="Heavy rainfall expected",
        details="Local warning details",
    )


def _local_alert_sensor(
    coordinator: MagicMock,
    description_key: str,
) -> NLWeatherLocalAlertSensor:
    """Build a location-specific warning sensor for the test location."""
    config_entry = MagicMock()
    config_entry.entry_id = "test_entry"
    subentry = MagicMock()
    subentry.subentry_id = "test_subentry"
    subentry.data = {"latitude": 52.0, "longitude": 5.0}
    description = next(
        item for item in LOCAL_ALERT_DESCRIPTIONS if item.key == description_key
    )
    return NLWeatherLocalAlertSensor(coordinator, config_entry, subentry, description)


def test_wind_direction_icon_cardinals_and_intercardinals() -> None:
    """Test wind_direction_icon maps cardinal and intercardinal angles correctly."""
    assert wind_direction_icon(0) == "mdi:arrow-down"
    assert wind_direction_icon(45) == "mdi:arrow-bottom-left"
    assert wind_direction_icon(90) == "mdi:arrow-left"
    assert wind_direction_icon(135) == "mdi:arrow-top-left"
    assert wind_direction_icon(180) == "mdi:arrow-up"
    assert wind_direction_icon(225) == "mdi:arrow-top-right"
    assert wind_direction_icon(270) == "mdi:arrow-right"
    assert wind_direction_icon(315) == "mdi:arrow-bottom-right"


def test_wind_direction_icon_north_wraparound() -> None:
    """Test wind_direction_icon handles angles close to North (360°)."""
    assert wind_direction_icon(360) == "mdi:arrow-down"
    assert wind_direction_icon(355) == "mdi:arrow-down"
    assert wind_direction_icon(350) == "mdi:arrow-down"
    assert wind_direction_icon(338) == "mdi:arrow-down"


def test_wind_direction_icon_negative_and_overflow_angles() -> None:
    """Test wind_direction_icon with negative or angles > 360."""
    assert wind_direction_icon(-45) == "mdi:arrow-bottom-right"
    assert wind_direction_icon(-90) == "mdi:arrow-right"
    assert wind_direction_icon(720) == "mdi:arrow-down"
    assert wind_direction_icon(405) == "mdi:arrow-bottom-left"


def test_safe_int() -> None:
    """Test safe_int conversion helper."""
    assert safe_int(10) == 10
    assert safe_int(10.8) == 10
    assert safe_int("25") == 25
    assert safe_int("invalid") is None
    assert safe_int(None) is None


def test_get_wind_direction_cardinal() -> None:
    """Test cardinal direction extraction from EDR observation data."""
    assert _get_wind_direction_cardinal({"params": {"dd": 0}}) == "n"
    assert _get_wind_direction_cardinal({"params": {"dd": 360}}) == "n"
    assert _get_wind_direction_cardinal({"params": {"dd": 355}}) == "n"
    assert _get_wind_direction_cardinal({"params": {"dd": 90}}) == "e"
    assert _get_wind_direction_cardinal({"params": {"dd": 180}}) == "s"
    assert _get_wind_direction_cardinal({"params": {"dd": 270}}) == "w"
    assert _get_wind_direction_cardinal({"params": {"dd": -90}}) == "w"
    assert _get_wind_direction_cardinal({"params": {}}) is None


def test_get_cloud_coverage() -> None:
    """Test cloud coverage conversion from oktas to percentage."""
    assert _get_cloud_coverage({"params": {"nhc": 0}}) == 0.0
    assert _get_cloud_coverage({"params": {"nhc": 4}}) == 50.0
    assert _get_cloud_coverage({"params": {"nhc": 8}}) == 100.0
    assert _get_cloud_coverage({"params": {"nhc": 9}}) == 100
    assert _get_cloud_coverage({"params": {}}) is None


def test_get_heat_force_index() -> None:
    """Test heat force index extraction from hourly forecast data."""
    # Valid heat index
    assert (
        _get_heat_force_index({"hourly": {"forecast": [{"heatIndex": 24.5}]}}) == 24.5
    )

    # Missing heatIndex key in forecast item
    assert _get_heat_force_index({"hourly": {"forecast": [{}]}}) is None

    # Non-mapping forecast item (e.g. None)
    assert _get_heat_force_index({"hourly": {"forecast": [None]}}) is None

    # Empty forecast list
    assert _get_heat_force_index({"hourly": {"forecast": []}}) is None

    # Missing hourly or forecast structure
    assert _get_heat_force_index({"hourly": {}}) is None
    assert _get_heat_force_index({}) is None


def test_get_heat_force_index_today(monkeypatch: pytest.MonkeyPatch) -> None:
    """Return the heat force index only when the first forecast is for today."""
    monkeypatch.setattr(
        sensor_module.dt_util,
        "now",
        lambda: datetime(2026, 11, 29, tzinfo=UTC),
    )
    assert (
        _get_heat_force_index_today(
            {"daily": {"forecast": [{"date": "2026-11-29", "heatIndex": 21.0}]}}
        )
        == 21.0
    )
    assert (
        _get_heat_force_index_today(
            {"daily": {"forecast": [{"date": "2026-11-30", "heatIndex": 25.0}]}}
        )
        is None
    )
    assert (
        _get_heat_force_index_today(
            {"daily": {"forecast": [{"date": "2026-11-29", "heatIndex": "bad"}]}}
        )
        is None
    )
    assert _get_heat_force_index_today({"daily": {"forecast": [{}]}}) is None
    assert _get_heat_force_index_today({"daily": {"forecast": [None]}}) is None
    assert _get_heat_force_index_today({"daily": {"forecast": []}}) is None
    assert _get_heat_force_index_today({"daily": {}}) is None
    assert _get_heat_force_index_today({}) is None


def test_get_uv_index_today(monkeypatch: pytest.MonkeyPatch) -> None:
    """Return the UV index only when the first forecast is for today."""
    monkeypatch.setattr(
        sensor_module.dt_util,
        "now",
        lambda: datetime(2026, 11, 29, tzinfo=UTC),
    )
    assert (
        _get_uv_index_today(
            {"daily": {"forecast": [{"date": "2026-11-29", "uv_index": 0}]}}
        )
        == 0.0
    )
    assert (
        _get_uv_index_today(
            {"daily": {"forecast": [{"date": "2026-11-29", "uv_index": 4.5}]}}
        )
        == 4.5
    )
    assert (
        _get_uv_index_today(
            {"daily": {"forecast": [{"date": "2026-11-30", "uv_index": 5.0}]}}
        )
        is None
    )
    assert (
        _get_uv_index_today(
            {"daily": {"forecast": [{"date": "2026-11-29", "uv_index": None}]}}
        )
        is None
    )
    assert (
        _get_uv_index_today(
            {"daily": {"forecast": [{"date": "2026-11-29", "uv_index": "bad"}]}}
        )
        is None
    )
    assert _get_uv_index_today({"daily": {"forecast": []}}) is None
    assert _get_uv_index_today({"daily": {}}) is None
    assert _get_uv_index_today({}) is None


def test_get_alert_level() -> None:
    """Test extraction of highest alert level from hourly forecast data."""
    # First item is "none", later item is "orange" -> should return Alert.ORANGE
    data = {
        "hourly": {
            "forecast": [
                {"alertLevel": "none"},
                {"alertLevel": "yellow"},
                {"alertLevel": "orange"},
                {"alertLevel": "yellow"},
            ]
        }
    }
    assert _get_alert_level(data) == Alert.ORANGE

    # Contains "red" alert -> should return Alert.RED
    data_red = {
        "hourly": {
            "forecast": [
                {"alertLevel": "yellow"},
                {"alertLevel": "red"},
                {"alertLevel": "orange"},
            ]
        }
    }
    assert _get_alert_level(data_red) == Alert.RED

    # All "none" -> should return Alert.NONE
    data_none = {
        "hourly": {
            "forecast": [
                {"alertLevel": "none"},
                {"alertLevel": "none"},
            ]
        }
    }
    assert _get_alert_level(data_none) == Alert.NONE

    # Handles empty, invalid, or missing data structures gracefully
    assert _get_alert_level({"hourly": {"forecast": []}}) == Alert.NONE
    assert _get_alert_level({"hourly": {"forecast": None}}) == Alert.NONE
    assert _get_alert_level({"hourly": {}}) == Alert.NONE
    assert _get_alert_level({}) == Alert.NONE
    assert (
        _get_alert_level({"hourly": {"forecast": [{"alertLevel": "invalid_level"}]}})
        == Alert.NONE
    )


def test_local_alert_sensor_values_and_attributes() -> None:
    """Expose location-specific warning severity, count, headline and metadata."""
    coordinator = MagicMock()
    coordinator.data = [_local_alert()]

    headline_sensor = _local_alert_sensor(coordinator, "local_alert")
    count_sensor = _local_alert_sensor(coordinator, "local_alert_count")
    level_sensor = _local_alert_sensor(coordinator, "local_alert_level")

    assert headline_sensor.native_value == "Heavy rain"
    assert count_sensor.native_value == 1
    assert level_sensor.native_value == AlertLevel.ORANGE.value
    assert headline_sensor.extra_state_attributes == {
        "alert_count": 1,
        "alerts": [
            {
                "code": "orange",
                "condition": "lightning",
                "headline": "Heavy rain",
                "description": "Heavy rainfall expected",
                "details": "Local warning details",
                "onset": coordinator.data[0].onset.isoformat(),
                "expires": coordinator.data[0].expires.isoformat(),
            }
        ],
        "description": "Heavy rainfall expected",
    }


def test_local_alert_sensors_report_no_active_warning() -> None:
    """Return neutral local warning values when no warning covers the location."""
    coordinator = MagicMock()
    coordinator.data = []

    assert _local_alert_sensor(coordinator, "local_alert").native_value == "none"
    assert _local_alert_sensor(coordinator, "local_alert_count").native_value == 0
    assert (
        _local_alert_sensor(coordinator, "local_alert_level").native_value
        == AlertLevel.NONE.value
    )


def test_local_alert_sensors_are_unavailable_without_coordinator_data() -> None:
    """Return unavailable values and no attributes before the coordinator has data."""
    coordinator = MagicMock()
    coordinator.data = None

    sensor = _local_alert_sensor(coordinator, "local_alert")

    assert sensor.native_value is None
    assert sensor.extra_state_attributes is None


@pytest.mark.parametrize("coordinator_data", [{}, [None]])
def test_local_alert_sensors_handle_malformed_coordinator_data(
    coordinator_data: object,
) -> None:
    """Return neutral values rather than raising for malformed warning data."""
    coordinator = MagicMock()
    coordinator.data = coordinator_data

    headline_sensor = _local_alert_sensor(coordinator, "local_alert")
    count_sensor = _local_alert_sensor(coordinator, "local_alert_count")
    level_sensor = _local_alert_sensor(coordinator, "local_alert_level")

    assert headline_sensor.native_value == "none"
    assert headline_sensor.extra_state_attributes == {
        "alert_count": 0,
        "alerts": [],
        "description": "",
    }
    assert count_sensor.native_value == 0
    assert level_sensor.native_value == AlertLevel.NONE.value
