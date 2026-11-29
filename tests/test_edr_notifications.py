"""Tests for serialized and debounced KNMI EDR notifications."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientConnectionError, ClientResponseError

from custom_components.nl_weather import coordinator as coordinator_module
from custom_components.nl_weather.coordinator import (
    NLWeatherAutoEDRCoordinator,
    NLWeatherEDRCoordinator,
    NLWeatherManualEDRCoordinator,
)
from custom_components.nl_weather.KNMI.edr import NotFoundError, TokenInvalid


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
            args[0] if coordinator_type is NLWeatherAutoEDRCoordinator else args[1]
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

    older_task = asyncio.create_task(coordinator.get_coverage_datetime(_event(older)))
    await fetch_started.wait()
    newer_task = asyncio.create_task(coordinator.get_coverage_datetime(_event(newer)))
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "coordinator_type",
    [NLWeatherAutoEDRCoordinator, NLWeatherManualEDRCoordinator],
)
@pytest.mark.parametrize(
    "event",
    [
        {},
        {"data": None},
        {"data": {"filename": "invalid-filename"}},
    ],
)
async def test_malformed_notifications_are_ignored(
    coordinator_factory,
    coordinator_type,
    event: dict[str, object],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ignore malformed external notifications without attempting an EDR request."""
    coordinator = coordinator_factory(coordinator_type)

    await coordinator.get_coverage_datetime(event)

    coordinator._edr.get_cube_coverages.assert_not_awaited()
    coordinator._edr.get_location_coverage.assert_not_awaited()
    assert "Ignoring malformed KNMI observation notification" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "coordinator_type",
    [NLWeatherAutoEDRCoordinator, NLWeatherManualEDRCoordinator],
)
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ClientConnectionError("connection reset"), id="connection"),
        pytest.param(TimeoutError("request timed out"), id="timeout"),
        pytest.param(
            ClientResponseError(
                request_info=MagicMock(),
                history=(),
                status=429,
                message="rate limited",
            ),
            id="rate-limited",
        ),
    ],
)
async def test_transient_edr_failures_are_retried(
    coordinator_factory,
    coordinator_type,
    error: Exception,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retry temporary transport, timeout, and rate-limit errors."""
    coordinator = coordinator_factory(coordinator_type)
    timestamp = datetime(2026, 1, 1, 0, 10, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(coordinator_module, "randint", lambda _start, _end: 0)

    if coordinator_type is NLWeatherAutoEDRCoordinator:
        fetch = coordinator._edr.get_cube_coverages
        fetch.side_effect = [error, []]
    else:
        fetch = coordinator._edr.get_location_coverage
        fetch.side_effect = [error, {}]

    await coordinator.get_coverage_datetime(_event(timestamp))

    assert fetch.await_count == 2
    assert coordinator._latest_filename_datetime == timestamp
    coordinator.async_set_updated_data.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "coordinator_type",
    [NLWeatherAutoEDRCoordinator, NLWeatherManualEDRCoordinator],
)
async def test_permanent_edr_authentication_error_is_not_retried(
    coordinator_factory,
    coordinator_type,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Propagate rejected credentials instead of repeatedly retrying them."""
    coordinator = coordinator_factory(coordinator_type)
    timestamp = datetime(2026, 1, 1, 0, 10, tzinfo=UTC)
    error = TokenInvalid("token rejected")
    monkeypatch.setattr(coordinator_module.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(coordinator_module, "randint", lambda _start, _end: 0)

    if coordinator_type is NLWeatherAutoEDRCoordinator:
        fetch = coordinator._edr.get_cube_coverages
    else:
        fetch = coordinator._edr.get_location_coverage
    fetch.side_effect = error

    with pytest.raises(TokenInvalid) as exc_info:
        await coordinator.get_coverage_datetime(_event(timestamp))

    assert exc_info.value is error
    fetch.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "coordinator_type",
    [NLWeatherAutoEDRCoordinator, NLWeatherManualEDRCoordinator],
)
async def test_edr_retry_exhaustion_logs_last_error(
    coordinator_factory,
    coordinator_type,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Include the final exception when all transient EDR retries are exhausted."""
    coordinator = coordinator_factory(coordinator_type)
    timestamp = datetime(2026, 1, 1, 0, 10, tzinfo=UTC)
    error = TimeoutError("request timed out")
    monkeypatch.setattr(coordinator_module.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(coordinator_module, "randint", lambda _start, _end: 0)

    if coordinator_type is NLWeatherAutoEDRCoordinator:
        fetch = coordinator._edr.get_cube_coverages
    else:
        fetch = coordinator._edr.get_location_coverage
    fetch.side_effect = [error, error, error]

    await coordinator.get_coverage_datetime(_event(timestamp))

    assert fetch.await_count == 3
    assert "after 3 attempts" in caplog.text
    assert "request timed out" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "coordinator_type",
    [NLWeatherAutoEDRCoordinator, NLWeatherManualEDRCoordinator],
)
async def test_queued_notification_uses_remaining_publication_delay(
    coordinator_factory,
    coordinator_type,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Count lock wait time toward the newer notification's publication delay."""
    coordinator = coordinator_factory(coordinator_type)
    first_sleep_started = asyncio.Event()
    release_first_sleep = asyncio.Event()
    sleep_delays: list[float] = []
    clock = [0.0]
    real_sleep = asyncio.sleep

    monkeypatch.setattr(
        coordinator_module.asyncio,
        "get_running_loop",
        lambda: MagicMock(time=lambda: clock[0]),
    )

    async def controlled_sleep(delay: float) -> None:
        sleep_delays.append(delay)
        if len(sleep_delays) == 1:
            first_sleep_started.set()
            await release_first_sleep.wait()
        else:
            clock[0] += delay

    monkeypatch.setattr(coordinator_module.asyncio, "sleep", controlled_sleep)
    monkeypatch.setattr(coordinator_module, "randint", lambda _start, _end: 0)
    older = datetime(2026, 1, 1, 0, 10, tzinfo=UTC)
    newer = datetime(2026, 1, 1, 0, 20, tzinfo=UTC)

    first = asyncio.create_task(coordinator.get_coverage_datetime(_event(older)))
    await first_sleep_started.wait()

    clock[0] = 10.0
    second = asyncio.create_task(coordinator.get_coverage_datetime(_event(newer)))
    await real_sleep(0)
    assert coordinator._pending_filename_datetime == newer

    clock[0] = 15.0
    release_first_sleep.set()
    await asyncio.gather(first, second)

    assert sleep_delays == [15, 10]
    assert coordinator._latest_filename_datetime == newer
    if coordinator_type is NLWeatherAutoEDRCoordinator:
        coordinator._edr.get_cube_coverages.assert_awaited_once()
        assert coordinator._edr.get_cube_coverages.await_args.args[0] == newer
    else:
        coordinator._edr.get_location_coverage.assert_awaited_once()
        assert coordinator._edr.get_location_coverage.await_args.args[1] == newer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "coordinator_type",
    [NLWeatherAutoEDRCoordinator, NLWeatherManualEDRCoordinator],
)
async def test_superseded_failed_request_skips_retry_backoff(
    coordinator_factory,
    coordinator_type,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Release the lock after a failed request when a newer notification is pending."""
    coordinator = coordinator_factory(coordinator_type)
    fetch_started = asyncio.Event()
    release_fetch = asyncio.Event()
    requested_timestamps: list[datetime] = []
    sleep_delays: list[float] = []
    real_sleep = asyncio.sleep
    older = datetime(2026, 1, 1, 0, 10, tzinfo=UTC)
    newer = datetime(2026, 1, 1, 0, 20, tzinfo=UTC)

    async def controlled_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    async def delayed_fetch(
        *args: object,
    ) -> list[dict[str, object]] | dict[str, object]:
        timestamp = (
            args[0] if coordinator_type is NLWeatherAutoEDRCoordinator else args[1]
        )
        assert isinstance(timestamp, datetime)
        requested_timestamps.append(timestamp)

        if timestamp == older:
            fetch_started.set()
            await release_fetch.wait()
            raise NotFoundError("older observation is not available")

        return [] if coordinator_type is NLWeatherAutoEDRCoordinator else {}

    if coordinator_type is NLWeatherAutoEDRCoordinator:
        coordinator._edr.get_cube_coverages = AsyncMock(side_effect=delayed_fetch)
    else:
        coordinator._edr.get_location_coverage = AsyncMock(side_effect=delayed_fetch)

    monkeypatch.setattr(coordinator_module.asyncio, "sleep", controlled_sleep)
    monkeypatch.setattr(coordinator_module, "randint", lambda _start, _end: 0)

    older_task = asyncio.create_task(coordinator.get_coverage_datetime(_event(older)))
    await fetch_started.wait()

    newer_task = asyncio.create_task(coordinator.get_coverage_datetime(_event(newer)))
    await real_sleep(0)
    assert coordinator._pending_filename_datetime == newer

    release_fetch.set()
    await asyncio.gather(older_task, newer_task)

    assert requested_timestamps == [older, newer]
    assert len(sleep_delays) == 2
    assert all(14.9 <= delay <= 15 for delay in sleep_delays)
    assert coordinator._latest_filename_datetime == newer
    coordinator.async_set_updated_data.assert_called_once()

