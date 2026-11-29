"""KNMI MQTT notification service."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
import uuid
from collections.abc import Awaitable, Callable
from enum import StrEnum

import aiomqtt
import paho.mqtt.client as mqtt
from aiomqtt import MqttError, ProtocolVersion
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.ssl import get_default_context
from paho.mqtt.properties import Properties

_LOGGER = logging.getLogger(__name__)

BROKER_DOMAIN = "mqtt.dataplatform.knmi.nl"
BROKER_PORT = 443
KEEPALIVE = 60

CONNECT_TIMEOUT = 10.0
RECONNECT_DELAY = 30.0

TOPICS = (
    "dataplatform/file/v1/10-minute-in-situ-meteorological-observations/1.0/#",
    "dataplatform/file/v1/radar_forecast/2.0/#",
)

DATASET_OBSERVATIONS = "10-minute-in-situ-meteorological-observations"
DATASET_RADAR = "radar_forecast"

Callback = Callable[[dict[str, object]], Awaitable[None]]


class ConnectionState(StrEnum):
    """Represent the Paho MQTT connection state."""

    CONNECTING = "connecting"
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""


class TokenInvalid(Exception):
    """Raised when the KNMI MQTT token is rejected."""


class NotificationService:
    """Provide KNMI MQTT notifications on all supported platforms."""

    def __init__(self, token: str) -> None:
        """Initialize the KNMI MQTT notification service."""
        self._token = token
        self._loop = asyncio.get_running_loop()
        self._windows = sys.platform == "win32"

        self._stopping = asyncio.Event()
        self._connection_ready = asyncio.Event()
        self._connection_lost = asyncio.Event()

        self._client: aiomqtt.Client | mqtt.Client | None = None
        self._paho_client: mqtt.Client | None = None
        self._paho_state = ConnectionState.DISCONNECTED

        self._callbacks: dict[str, dict[str, Callback]] = {
            DATASET_OBSERVATIONS: {},
            DATASET_RADAR: {},
        }

        self._connection_error: Exception | None = None
        self._message_tasks: set[asyncio.Task[None]] = set()
        self._message_processing_paused = False

        _LOGGER.debug(
            "KNMI MQTT notification service initialized: windows=%s",
            self._windows,
        )

    def set_callback(
        self,
        dataset: str,
        identifier: str,
        callback: Callback,
    ) -> None:
        """Register a callback for a KNMI MQTT dataset."""
        if dataset not in self._callbacks:
            raise ValueError(f"Unsupported KNMI MQTT dataset: {dataset}")

        self._callbacks[dataset][identifier] = callback

        _LOGGER.debug(
            "KNMI MQTT callback registered: dataset=%s identifier=%s",
            dataset,
            identifier,
        )

    async def run(self) -> None:
        """Run the MQTT notification service until stopped."""
        _LOGGER.debug("KNMI MQTT notification service started")

        while not self._stopping.is_set():
            try:
                if self._windows:
                    await self._run_paho()
                else:
                    await self._run_aiomqtt()

            except TokenInvalid:
                _LOGGER.error("KNMI MQTT token was rejected")
                return

            except MqttError as err:
                _LOGGER.warning(
                    "KNMI MQTT connection lost: %s",
                    err,
                )

            except asyncio.CancelledError:
                raise

            except Exception:
                _LOGGER.exception(
                    "Unexpected exception in KNMI MQTT notification service"
                )

            finally:
                await self._disconnect()

            if self._stopping.is_set():
                break

            _LOGGER.debug(
                "KNMI MQTT reconnecting in %d seconds",
                RECONNECT_DELAY,
            )

            try:
                await asyncio.wait_for(
                    self._stopping.wait(),
                    timeout=RECONNECT_DELAY,
                )
            except TimeoutError:
                pass

        _LOGGER.debug("KNMI MQTT notification service stopped")

    async def test_connection(self) -> None:
        """Test the KNMI MQTT connection and validate the token."""
        _LOGGER.debug("KNMI MQTT testing connection")

        self._connection_ready.clear()
        self._connection_error = None

        try:
            if self._windows:
                await self._test_paho_connection()
            else:
                await self._test_aiomqtt_connection()
        finally:
            await self._disconnect()

    async def _test_aiomqtt_connection(self) -> None:
        """Test the MQTT connection using aiomqtt."""
        _LOGGER.debug("KNMI MQTT testing connection using aiomqtt")

        try:
            async with self._create_aiomqtt_client():
                _LOGGER.debug("KNMI MQTT aiomqtt connection test succeeded")
        except MqttError as err:
            if self._is_token_rejection(err):
                raise TokenInvalid(
                    "KNMI MQTT token was rejected by the broker"
                ) from err

            raise

    async def _test_paho_connection(self) -> None:
        """Test the MQTT connection using Paho on Windows."""
        _LOGGER.debug("KNMI MQTT testing connection using Paho")

        self._connection_ready.clear()
        self._connection_lost.clear()
        self._connection_error = None
        self._paho_state = ConnectionState.CONNECTING

        client = self._create_paho_client()
        self._paho_client = client
        self._client = client

        try:
            client.connect(
                BROKER_DOMAIN,
                BROKER_PORT,
                keepalive=KEEPALIVE,
            )

            client.loop_start()

            await self._wait_for_paho_connection()

            _LOGGER.debug("KNMI MQTT Paho connection test succeeded")

        finally:
            self._paho_state = ConnectionState.DISCONNECTED

            with contextlib.suppress(Exception):
                client.disconnect()

            client.loop_stop()

    async def _run_aiomqtt(self) -> None:
        """Run the asyncio-native MQTT implementation."""
        _LOGGER.debug("KNMI MQTT using aiomqtt transport")

        try:
            async with self._create_aiomqtt_client() as client:
                self._client = client

                _LOGGER.debug("KNMI MQTT connected using aiomqtt")

                for topic in TOPICS:
                    await client.subscribe(topic)

                    _LOGGER.debug(
                        "KNMI MQTT subscribed: topic=%s",
                        topic,
                    )

                self._connection_ready.set()

                async for message in client.messages:
                    if self._stopping.is_set():
                        break

                    await self._handle_message(
                        bytes(message.payload),
                    )

        except MqttError as err:
            if self._is_token_rejection(err):
                raise TokenInvalid(
                    "KNMI MQTT token was rejected by the broker"
                ) from err

            raise

        finally:
            self._client = None

    def _create_aiomqtt_client(self) -> aiomqtt.Client:
        """Create the asyncio-native MQTT client."""
        client_id = str(uuid.uuid4())

        _LOGGER.debug(
            "KNMI MQTT creating aiomqtt client: "
            "broker=%s port=%d transport=websockets protocol=MQTTv5 "
            "client_id=%s",
            BROKER_DOMAIN,
            BROKER_PORT,
            client_id,
        )

        return aiomqtt.Client(
            BROKER_DOMAIN,
            port=BROKER_PORT,
            username="token",
            password=self._token,
            protocol=ProtocolVersion.V5,
            transport="websockets",
            identifier=client_id,
            tls_context=get_default_context(),
            timeout=CONNECT_TIMEOUT,
        )

    async def _run_paho(self) -> None:
        """Run the Windows Paho MQTT implementation."""
        _LOGGER.debug("KNMI MQTT using Paho transport")

        self._connection_ready.clear()
        self._connection_lost.clear()
        self._connection_error = None
        self._paho_state = ConnectionState.CONNECTING

        client = self._create_paho_client()
        self._paho_client = client
        self._client = client

        try:
            client.connect(
                BROKER_DOMAIN,
                BROKER_PORT,
                keepalive=KEEPALIVE,
            )

            # Paho owns the network thread on Windows.
            client.loop_start()

            await self._wait_for_paho_connection()

            _LOGGER.debug("KNMI MQTT Paho connection established")

            stop_task = asyncio.create_task(
                self._stopping.wait(),
                name="knmi_mqtt_paho_stop",
            )
            connection_lost_task = asyncio.create_task(
                self._connection_lost.wait(),
                name="knmi_mqtt_paho_connection_lost",
            )

            try:
                done, _ = await asyncio.wait(
                    (stop_task, connection_lost_task),
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if connection_lost_task in done and not self._stopping.is_set():
                    raise MqttError("KNMI MQTT Paho connection was lost")

            finally:
                stop_task.cancel()
                connection_lost_task.cancel()

                await asyncio.gather(
                    stop_task,
                    connection_lost_task,
                    return_exceptions=True,
                )

        finally:
            self._paho_state = ConnectionState.DISCONNECTED
            client.loop_stop()

    def _create_paho_client(self) -> mqtt.Client:
        """Create the Windows Paho MQTT client."""
        client_id = str(uuid.uuid4())

        client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id,
            protocol=mqtt.MQTTv5,
            transport="websockets",
            reconnect_on_failure=False,
        )

        client.username_pw_set(
            username="token",
            password=self._token,
        )

        client.tls_set_context(
            get_default_context(),
        )

        client.on_connect = self._on_paho_connect
        client.on_disconnect = self._on_paho_disconnect
        client.on_message = self._on_paho_message

        _LOGGER.debug(
            "KNMI MQTT Paho client created: "
            "broker=%s port=%d transport=websockets "
            "protocol=MQTTv5 client_id=%s",
            BROKER_DOMAIN,
            BROKER_PORT,
            client_id,
        )

        return client

    async def _wait_for_paho_connection(self) -> None:
        """Wait for Paho to establish an MQTT connection."""
        try:
            await asyncio.wait_for(
                self._connection_ready.wait(),
                timeout=CONNECT_TIMEOUT,
            )
        except TimeoutError as err:
            if self._connection_error is not None:
                raise self._connection_error from err

            raise MqttError(
                "KNMI MQTT connection timed out waiting for CONNACK"
            ) from err

        if self._connection_error is not None:
            raise self._connection_error

    def _set_connection_success(self) -> None:
        """Mark the current MQTT connection as established."""
        self._paho_state = ConnectionState.CONNECTED
        self._connection_ready.set()

    def _set_connection_error(
        self,
        error: Exception,
    ) -> None:
        """Mark the current MQTT connection attempt as failed."""
        self._connection_error = error
        self._connection_ready.set()

    def _on_paho_connect(
        self,
        client: mqtt.Client,
        userdata: object,
        flags: mqtt.ConnectFlags,
        reason_code: mqtt.ReasonCode,
        properties: Properties | None,
    ) -> None:
        """Handle a Paho CONNACK callback."""
        _LOGGER.debug(
            "KNMI MQTT Paho on_connect: reason_code=%s flags=%s",
            reason_code,
            flags,
        )

        if reason_code.is_failure:
            if reason_code == 135:
                error: Exception = TokenInvalid(
                    "KNMI MQTT token was rejected by the broker"
                )
            else:
                error = MqttError(f"KNMI MQTT connection rejected: {reason_code}")

            self._loop.call_soon_threadsafe(
                self._set_connection_error,
                error,
            )
            return

        for topic in TOPICS:
            try:
                result, _mid = client.subscribe(topic)
            except Exception as err:
                _LOGGER.warning(
                    "KNMI MQTT Paho subscribe raised an exception for topic %s",
                    topic,
                    exc_info=err,
                )
                self._loop.call_soon_threadsafe(
                    self._set_connection_error,
                    MqttError(
                        "KNMI MQTT subscribe failed for topic "
                        f"{topic}: {type(err).__name__}"
                    ),
                )
                return

            if result != mqtt.MQTT_ERR_SUCCESS:
                self._loop.call_soon_threadsafe(
                    self._set_connection_error,
                    MqttError(
                        f"KNMI MQTT subscribe failed for topic {topic}: result={result}"
                    ),
                )
                return

            _LOGGER.debug(
                "KNMI MQTT Paho subscribed: topic=%s",
                topic,
            )

        self._loop.call_soon_threadsafe(
            self._set_connection_success,
        )

    def _handle_paho_disconnect(self) -> None:
        """Handle a Paho disconnect on the asyncio event loop."""
        previous_state = self._paho_state
        self._paho_state = ConnectionState.DISCONNECTED

        if previous_state is ConnectionState.CONNECTED:
            self._connection_lost.set()
        elif previous_state is ConnectionState.CONNECTING:
            self._set_connection_error(
                MqttError("KNMI MQTT connection was lost during connection attempt")
            )

    def _on_paho_disconnect(
        self,
        client: mqtt.Client,
        userdata: object,
        disconnect_flags: mqtt.DisconnectFlags,
        reason_code: mqtt.ReasonCode,
        properties: Properties | None,
    ) -> None:
        """Handle a Paho MQTT disconnect callback."""
        _LOGGER.debug(
            "KNMI MQTT Paho on_disconnect: reason_code=%s",
            reason_code,
        )

        self._loop.call_soon_threadsafe(
            self._handle_paho_disconnect,
        )

    def _on_paho_message(
        self,
        client: mqtt.Client,
        userdata: object,
        message: mqtt.MQTTMessage,
    ) -> None:
        """Handle a Paho MQTT message."""
        payload = bytes(message.payload)

        self._loop.call_soon_threadsafe(
            self._schedule_message,
            payload,
        )

    def _schedule_message(self, payload: bytes) -> None:
        """Schedule MQTT message processing on the asyncio event loop."""
        if self._stopping.is_set() or self._message_processing_paused:
            return

        task = self._loop.create_task(
            self._handle_message(payload),
        )
        self._message_tasks.add(task)
        task.add_done_callback(self._message_task_done)

    async def pause_message_processing(self) -> None:
        """Pause Paho callbacks and await all currently dispatched messages."""
        self._message_processing_paused = True
        await self._cancel_message_tasks()

    def resume_message_processing(self) -> None:
        """Resume message processing after a config-entry unload failure."""
        if not self._stopping.is_set():
            self._message_processing_paused = False

    async def _cancel_message_tasks(self) -> None:
        """Cancel and await every message task owned by this service."""
        message_tasks = tuple(self._message_tasks)
        for task in message_tasks:
            task.cancel()

        if message_tasks:
            await asyncio.gather(*message_tasks, return_exceptions=True)

    def _message_task_done(
        self,
        task: asyncio.Task[None],
    ) -> None:
        """Release a completed message task and report unexpected failures."""
        self._message_tasks.discard(task)

        with contextlib.suppress(asyncio.CancelledError):
            exception = task.exception()

            if exception is not None:
                _LOGGER.error(
                    "KNMI MQTT message handling failed",
                    exc_info=exception,
                )

    async def _execute_callback(
        self,
        dataset: str,
        identifier: str,
        callback: Callback,
        event: dict[str, object],
    ) -> None:
        """Execute one KNMI MQTT callback and log its execution."""
        _LOGGER.debug(
            "KNMI MQTT callback executing: dataset=%s identifier=%s",
            dataset,
            identifier,
        )

        await callback(event)

        _LOGGER.debug(
            "KNMI MQTT callback completed: dataset=%s identifier=%s",
            dataset,
            identifier,
        )

    async def _handle_message(
        self,
        payload: bytes,
    ) -> None:
        """Decode and dispatch an MQTT notification."""
        if self._stopping.is_set() or self._message_processing_paused:
            return

        try:
            event = json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError) as err:
            _LOGGER.warning(
                "KNMI MQTT received invalid JSON payload (%s)",
                type(err).__name__,
            )
            return

        if not isinstance(event, dict):
            _LOGGER.warning(
                "KNMI MQTT received unexpected payload type: %s",
                type(event).__name__,
            )
            return

        data = event.get("data")

        if not isinstance(data, dict):
            _LOGGER.warning("KNMI MQTT event does not contain valid data")
            return

        dataset = data.get("datasetName")

        if not isinstance(dataset, str):
            _LOGGER.warning("KNMI MQTT event does not contain datasetName")
            return

        callbacks = self._callbacks.get(dataset)

        if not callbacks:
            _LOGGER.debug(
                "KNMI MQTT event has no registered callbacks: dataset=%s",
                dataset,
            )
            return

        _LOGGER.debug(
            "KNMI MQTT event received: dataset=%s callbacks=%d",
            dataset,
            len(callbacks),
        )

        results = await asyncio.gather(
            *(
                self._execute_callback(
                    dataset,
                    identifier,
                    callback,
                    event,
                )
                for identifier, callback in callbacks.items()
            ),
            return_exceptions=True,
        )

        for result in results:
            if isinstance(result, Exception):
                _LOGGER.error(
                    "KNMI MQTT callback failed: dataset=%s error=%s",
                    dataset,
                    result,
                    exc_info=result,
                )

    @staticmethod
    def _is_token_rejection(error: MqttError) -> bool:
        """Return whether an aiomqtt error represents token rejection."""
        return "135" in str(error)

    async def _disconnect(self, *, cancel_message_tasks: bool = False) -> None:
        """Disconnect the active MQTT client."""
        if self._windows:
            await self._disconnect_paho(
                cancel_message_tasks=cancel_message_tasks,
            )
        else:
            self._client = None

    async def _disconnect_paho(
        self,
        *,
        cancel_message_tasks: bool = False,
    ) -> None:
        """Disconnect the Windows Paho MQTT client."""
        client = self._paho_client
        self._paho_client = None
        self._client = None
        self._paho_state = ConnectionState.DISCONNECTED

        if client is not None:
            _LOGGER.debug("KNMI MQTT Paho disconnecting")

            with contextlib.suppress(Exception):
                client.disconnect()

        if cancel_message_tasks:
            await self._cancel_message_tasks()

    async def disconnect(self) -> None:
        """Stop the MQTT notification service."""
        _LOGGER.debug("KNMI MQTT notification service stopping")

        self._stopping.set()

        await self._disconnect(cancel_message_tasks=True)
