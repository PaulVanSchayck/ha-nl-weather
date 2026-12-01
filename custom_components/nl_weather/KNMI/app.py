import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiohttp

from .alerts import mock_time_delta, shift_snapshot_times

BASE_URL = "https://api.app.knmi.cloud"
_LOGGER = logging.getLogger(__name__)

# Development only: filename in <repo>/mock_alerts (or an absolute path) of a
# snapshot to use instead of the KNMI alerts API. resolve() follows symlinks
# of a development install back to the repository.
ENV_MOCK_ALERTS = "NL_WEATHER_MOCK_ALERTS"
MOCK_ALERTS_DIR = Path(__file__).resolve().parents[3] / "mock_alerts"


class App:
    _session: aiohttp.ClientSession
    _area_definition: dict

    def __init__(self, aiohttp_session):
        self._session = aiohttp_session
        self._mock_deltas: dict[Path, timedelta] = {}

    async def get(self, endpoint: str, params=None):
        _LOGGER.debug(f"Calling KNMI App API endpoint {endpoint} with {params}")
        async with self._session.get(f"{BASE_URL}/{endpoint}", params=params) as resp:
            body = await resp.text()
            try:
                resp.raise_for_status()
            except aiohttp.ClientResponseError as e:
                if e.status == 400:
                    raise InvalidRequest(json.loads(body)) from None
                if e.status == 404:
                    raise NotFoundError("No data found for query") from None
                elif e.status >= 500:
                    raise ServerError(f"Status code: {e.status}: {body}") from None
                raise
            return json.loads(body)

    async def weather(self, cell_id):
        params = {"location": cell_id}
        return await self.get("weather", params)

    async def weather_detail(self, cell_id, date):
        params = {"location": cell_id, "date": date}
        return await self.get("weather/detail", params)

    async def alerts_nationwide(self):
        if mock := os.environ.get(ENV_MOCK_ALERTS):
            return await self._mock_alerts(MOCK_ALERTS_DIR / mock)
        return await self.get("alerts/nationwide")

    async def _mock_alerts(self, path: Path) -> dict:
        _LOGGER.warning("MOCK ALERTS ACTIVE, using %s instead of KNMI API", path)
        try:
            snapshot = await asyncio.get_running_loop().run_in_executor(
                None, self._read_json, path
            )
            # Fixed on first load, so mocked alerts don't slide on every refresh
            if path not in self._mock_deltas:
                self._mock_deltas[path] = mock_time_delta(snapshot, datetime.now(UTC))
            return shift_snapshot_times(snapshot, self._mock_deltas[path])
        except (OSError, ValueError, KeyError) as err:
            raise AppException(f"Error loading mock alerts {path}: {err}") from err

    @staticmethod
    def _read_json(path: Path) -> dict:
        with path.open(encoding="utf-8") as f:
            return json.load(f)

    async def precipitation_graph(self, radar_cell_id, date):
        params = {"location": radar_cell_id, "time": date}
        return await self.get("precipitation/graph", params)


class AppException(Exception):
    """Base App Exception"""


class NotFoundError(AppException):
    """Exception class for no result found"""


class TokenInvalid(AppException):
    """Exception class when token is not accepted"""


class ServerError(AppException):
    """Exception class for server error"""


class InvalidRequest(AppException):
    """Exception class for invalid request"""
