"""Tests for daily forecast filtering in the coordinator."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from custom_components.nl_weather import coordinator as coordinator_module
from custom_components.nl_weather.coordinator import _filter_daily_forecast


def _mock_local_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set the Home Assistant clock to 00:30 in Amsterdam."""
    monkeypatch.setattr(
        coordinator_module.dt_util,
        "now",
        lambda: datetime(2026, 11, 29, 0, 30, tzinfo=ZoneInfo("Europe/Amsterdam")),
    )


def test_filter_daily_forecast_prunes_previous_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use the local date even while UTC is still on the previous day."""
    _mock_local_time(monkeypatch)
    forecasts = [
        {"date": "2026-11-28T00:00:00Z"},
        {"date": "2026-11-29T00:00:00Z", "uv_index": 0},
        {"date": "2026-11-30T00:00:00Z", "uv_index": 2.5},
    ]

    assert _filter_daily_forecast(forecasts) == forecasts[1:]


def test_filter_daily_forecast_empty_and_invalid_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discard entries without valid date strings and support empty forecasts."""
    _mock_local_time(monkeypatch)
    assert _filter_daily_forecast([]) == []
    assert (
        _filter_daily_forecast(
            [
                {},
                {"date": None},
                {"date": "not-a-date"},
                {"date": "2026-11-28"},
            ]
        )
        == []
    )


@pytest.mark.asyncio
async def test_coordinator_prunes_daily_forecast_before_enrichment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exclude yesterday by local date before enrichment and detail API requests."""
    from custom_components.nl_weather.coordinator import NLWeatherUpdateCoordinator

    _mock_local_time(monkeypatch)
    coordinator = SimpleNamespace(
        _forecast_cell="forecast-cell",
        _region="region",
        _api=AsyncMock(),
    )
    coordinator._api.weather.return_value = {
        "hourly": {"forecast": []},
        "daily": {
            "forecast": [
                {"date": "2026-11-28", "precipitation": {}},
                {"date": "2026-11-29", "precipitation": {}},
                {"date": "2026-11-30", "precipitation": {}},
            ]
        },
    }
    coordinator._api.weather_detail.return_value = {
        "precipitationChance": {"chance": 0},
        "uvIndex": {"value": 0},
        "wind": {},
        "heatIndex": None,
    }

    result = await NLWeatherUpdateCoordinator._async_update_data(coordinator)

    assert [item["date"] for item in result["daily"]["forecast"]] == [
        "2026-11-29",
        "2026-11-30",
    ]
    assert [
        call.args[2] for call in coordinator._api.weather_detail.await_args_list
    ] == ["2026-11-29", "2026-11-30"]
