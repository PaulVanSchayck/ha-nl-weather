"""Tests for daily forecast filtering in the coordinator."""

from datetime import UTC, datetime

import pytest

from custom_components.nl_weather import coordinator as coordinator_module
from custom_components.nl_weather.coordinator import _filter_daily_forecast


class FrozenDateTime(datetime):
    """Provide a fixed current UTC date for forecast filtering tests."""

    @classmethod
    def now(cls, tz: object = None) -> datetime:
        """Return the frozen datetime, respecting the requested timezone."""
        return datetime(2026, 11, 29, tzinfo=UTC)


def test_filter_daily_forecast_prunes_previous_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep today's and future forecast entries, removing older entries."""
    monkeypatch.setattr(coordinator_module, "datetime", FrozenDateTime)
    forecasts = [
        {"date": "2026-11-28T00:00:00Z"},
        {"date": "2026-11-29T00:00:00Z", "uv_index": 0},
        {"date": "2026-11-30T00:00:00Z", "uv_index": 2.5},
    ]

    assert _filter_daily_forecast(forecasts) == forecasts[1:]


def test_filter_daily_forecast_empty_and_invalid_date(monkeypatch: pytest.MonkeyPatch) -> None:
    """Discard entries without valid date strings and support empty forecasts."""
    monkeypatch.setattr(coordinator_module, "datetime", FrozenDateTime)
    assert _filter_daily_forecast([]) == []
    assert _filter_daily_forecast([{}, {"date": None}, {"date": "2026-11-28"}]) == []
