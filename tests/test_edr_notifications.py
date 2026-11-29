"""Tests for serialized and debounced KNMI EDR notifications."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.nl_weather import coordinator as coordinator_module
from custom_components.nl_weather.coordinator import (
    NLWeatherAutoEDRCoordinator,
    NLWeatherEDRCoordinator,
    NLWeatherManualEDRCoordinator,
)
from custom_components.nl_weather.KNMI.edr import NotFoundError


@pytest.fixture
def coordinator_factory():
    """Create lightweight EDR coordinators without running Home Assistant setup."""

    def create(coordinator_type):
        coordinator = object.__new__(coordinator_type)
        coordinator._notification_lock = asyncio.Lock()
        coordinator._latest_filename_datetime = datetime(2026, 1, 1, tzinfo=UTC)
        coordinator._pending_filename_datetime = coordinator._latest_filename_datetime
        coordinator._edr = MagicMock()
        coordinator._edr.get_cube_coverages = AsyncMock(return_value=[])
        coordinator._edr.get_location_coverage = AsyncMock(return_value={})
        coordinator._station = "station-test"
        coordinator._prepare_data = MagicMock(
            return_value={
                "params": {},
                "datetime": None,
                "station_name": "Test station",
            }
        )
        coordinator.async_set_updated_data = MagicMock()
        return coordinator

    return create


@pytest.mark.asyncio
async def test_event_driven_coordinator_update_returns_setup_data(
    coordinator_factory,
) -> None:
    """Return data initialized during setup for the required first refresh."""
    coordinator = coordinator_factory(NLWeatherAutoEDRCoordinator)
    coordinator.data = {
        "params": {},
        "datetime": None,
        "station_name": "Test station",
    }

    assert (
        await NLWeatherEDRCoordinator._async_update_data(coordinator)
        is coordinator.data
    )


def _event(timestamp: datetime) -> dict[str, object]:
    """Build a KNMI observation notification for the supplied UTC timestamp."""
    return {
        "data": {
            "filename": timestamp.strftime("KMDS__OPER_P___10M_OBS_L2_%Y%m%d%H%M.nc")
        }
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "coordinator_type",
    [NLWeatherAutoEDRCoordinator, NLWeatherManualEDRCoordinator],
)
async def test_duplicate_notifications_trigger_one_edr_fetch(
    coordinator_factory,
    coordinator_type,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Coalesce concurrent notifications for the same observation timestamp."""
    coordinator = coordinator_factory(coordinator_type)
    sleep_started = asyncio.Event()
    release_sleep = asyncio.Event()

    async def delayed_sleep(_delay: float) -> None:
        sleep_started.set()
        await release_sleep.wait()

    monkeypatch.setattr(coordinator_module.asyncio, "sleep", delayed_sleep)
    monkeypatch.setattr(coordinator_module, "randint", lambda _start, _end: 0)
    timestamp = datetime(2026, 1, 1, 0, 10, tzinfo=UTC)

    first = asyncio.create_task(coordinator.get_coverage_datetime(_event(timestamp)))
    await sleep_started.wait()
    duplicate = asyncio.create_task(
        coordinator.get_coverage_datetime(_event(timestamp))
    )
    await asyncio.wait({duplicate}, timeout=0.01)
    release_sleep.set()
    await asyncio.gather(first, duplicate)

    if coordinator_type is NLWeatherAutoEDRCoordinator:
        coordinator._edr.get_cube_coverages.assert_awaited_once()
    else:
        coordinator._edr.get_location_coverage.assert_awaited_once()
    assert coordinator._latest_filename_datetime == timestamp


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "coordinator_type",
    [NLWeatherAutoEDRCoordinator, NLWeatherManualEDRCoordinator],
)
async def test_newer_notification_supersedes_pending_older_timestamp(
    coordinator_factory,
    coordinator_type,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fetch only the newest timestamp when it arrives during the debounce delay."""
    coordinator = coordinator_factory(coordinator_type)
    sleep_started = asyncio.Event()
    release_sleep = asyncio.Event()

    async def delayed_sleep(_delay: float) -> None:
        sleep_started.set()
        await release_sleep.wait()

    monkeypatch.setattr(coordinator_module.asyncio, "sleep", delayed_sleep)
    monkeypatch.setattr(coordinator_module, "randint", lambda _start, _end: 0)
    older = datetime(2026, 1, 1, 0, 10, tzinfo=UTC)
    newer = datetime(2026, 1, 1, 0, 20, tzinfo=UTC)

    first = asyncio.create_task(coordinator.get_coverage_datetime(_event(older)))
    await sleep_started.wait()
    second = asyncio.create_task(coordinator.get_coverage_datetime(_event(newer)))
    await asyncio.wait({second}, timeout=0.01)
    release_sleep.set()
    await asyncio.gather(first, second)

    if coordinator_type is NLWeatherAutoEDRCoordinator:
        fetch = coordinator._edr.get_cube_coverages
        assert fetch.await_args.args[0] == newer
    else:
        fetch = coordinator._edr.get_location_coverage
        assert fetch.await_args.args[1] == newer

    fetch.assert_awaited_once()
    assert coordinator._latest_filename_datetime == newer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "coordinator_type",
    [NLWeatherAutoEDRCoordinator, NLWeatherManualEDRCoordinator],
)
async def test_newer_notification_during_edr_fetch_discards_stale_result(
    coordinator_factory,
    coordinator_type,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discard a fetched result when a newer notification arrives in flight."""
    coordinator = coordinator_factory(coordinator_type)
    fetch_started = asyncio.Event()
    release_fetch = asyncio.Event()
    requested_timestamps: list[datetime] = []
    older = datetime(2026, 1, 1, 0, 10, tzinfo=UTC)
    newer = datetime(2026, 1, 1, 0, 20, tzinfo=UTC)

    async def delayed_fetch(
        *args: object,
    ) -> list[dict[str, object]] | dict[str, object]:
        timestamp = (
            args[0]
            if coordinator_type is NLWeatherAutoEDRCoordinator
            else args[1]
        )
        assert isinstance(timestamp, datetime)
        requested_timestamps.append(timestamp)
        if timestamp == older:
            fetch_started.set()
            await release_fetch.wait()
        return [] if coordinator_type is NLWeatherAutoEDRCoordinator else {}

    if coordinator_type is NLWeatherAutoEDRCoordinator:
        coordinator._edr.get_cube_coverages = AsyncMock(side_effect=delayed_fetch)
    else:
        coordinator._edr.get_location_coverage = AsyncMock(side_effect=delayed_fetch)

    monkeypatch.setattr(coordinator_module.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(coordinator_module, "randint", lambda _start, _end: 0)

    older_task = asyncio.create_task(
        coordinator.get_coverage_datetime(_event(older))
    )
    await fetch_started.wait()
    newer_task = asyncio.create_task(
        coordinator.get_coverage_datetime(_event(newer))
    )
    await asyncio.wait({newer_task}, timeout=0.01)
    release_fetch.set()
    await asyncio.gather(older_task, newer_task)

    assert requested_timestamps == [older, newer]
    assert coordinator._latest_filename_datetime == newer
    coordinator.async_set_updated_data.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "coordinator_type",
    [NLWeatherAutoEDRCoordinator, NLWeatherManualEDRCoordinator],
)
async def test_processed_or_older_notifications_are_ignored(
    coordinator_factory,
    coordinator_type,
) -> None:
    """Ignore notifications at or before the latest successfully processed time."""
    coordinator = coordinator_factory(coordinator_type)
    latest = datetime(2026, 1, 1, 0, 20, tzinfo=UTC)
    coordinator._latest_filename_datetime = latest
    coordinator._pending_filename_datetime = latest

    await coordinator.get_coverage_datetime(
        _event(datetime(2026, 1, 1, 0, 10, tzinfo=UTC))
    )
    await coordinator.get_coverage_datetime(_event(latest))

    coordinator._edr.get_cube_coverages.assert_not_awaited()
    coordinator._edr.get_location_coverage.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "coordinator_type",
    [NLWeatherAutoEDRCoordinator, NLWeatherManualEDRCoordinator],
)
async def test_edr_not_found_retries_without_advancing_processed_timestamp(
    coordinator_factory,
    coordinator_type,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retry a not-yet-published EDR timestamp and advance state only on success."""
    coordinator = coordinator_factory(coordinator_type)
    timestamp = datetime(2026, 1, 1, 0, 10, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(coordinator_module, "randint", lambda _start, _end: 0)

    if coordinator_type is NLWeatherAutoEDRCoordinator:
        coordinator._edr.get_cube_coverages = AsyncMock(
            side_effect=[NotFoundError("not published yet"), []]
        )
        fetch = coordinator._edr.get_cube_coverages
    else:
        coordinator._edr.get_location_coverage = AsyncMock(
            side_effect=[NotFoundError("not published yet"), {}]
        )
        fetch = coordinator._edr.get_location_coverage

    await coordinator.get_coverage_datetime(_event(timestamp))

    assert fetch.await_count == 2
    assert coordinator._latest_filename_datetime == timestamp
    coordinator.async_set_updated_data.assert_called_once()
