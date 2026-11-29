"""Tests for the NL Weather config-entry lifecycle."""

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.const import Platform

from custom_components.nl_weather import async_unload_entry
from custom_components.nl_weather.KNMI.notification_service import (
    DATASET_OBSERVATIONS,
    NotificationService,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("unload_success", [True, False])
async def test_unload_stops_notification_callbacks_before_unloading_platforms(
    unload_success: bool,
) -> None:
    """Stop and await MQTT callbacks before attempting to unload platforms."""
    with patch(
        "custom_components.nl_weather.KNMI.notification_service.sys.platform",
        "win32",
    ):
        service = NotificationService("test-token")

    callback_started = asyncio.Event()
    callback_cancelled = asyncio.Event()

    async def pending_callback(_event: dict[str, object]) -> None:
        """Wait until config-entry shutdown cancels this callback."""
        callback_started.set()
        try:
            await asyncio.Future()
        finally:
            callback_cancelled.set()

    service.set_callback(DATASET_OBSERVATIONS, "pending", pending_callback)
    service._schedule_message(
        b'{"data":{"datasetName":"10-minute-in-situ-meteorological-observations"}}'
    )
    await callback_started.wait()

    async def unload_platforms(
        _entry: object,
        _platforms: list[Platform],
    ) -> bool:
        """Verify callbacks have stopped before platform removal starts."""
        assert service._message_processing_paused
        assert callback_cancelled.is_set()
        assert not service._message_tasks
        service._schedule_message(
            b'{"data":{"datasetName":"10-minute-in-situ-meteorological-observations"}}'
        )
        await asyncio.sleep(0)
        assert not service._message_tasks
        return unload_success

    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_unload_platforms=unload_platforms)
    )
    entry = SimpleNamespace(runtime_data=SimpleNamespace(notification_service=service))

    result = await async_unload_entry(hass, entry)

    assert result is unload_success
    assert not service._message_tasks
    if unload_success:
        assert service._stopping.is_set()
        assert service._message_processing_paused
    else:
        assert not service._stopping.is_set()
        assert not service._message_processing_paused

        callback_resumed = asyncio.Event()

        async def resumed_callback(_event: dict[str, object]) -> None:
            """Signal that callback dispatch resumed after the unload failure."""
            callback_resumed.set()

        service.set_callback(
            DATASET_OBSERVATIONS,
            "pending",
            resumed_callback,
        )
        service._schedule_message(
            b'{"data":{"datasetName":"10-minute-in-situ-meteorological-observations"}}'
        )
        await asyncio.wait_for(callback_resumed.wait(), timeout=1)
        await asyncio.gather(*tuple(service._message_tasks))
