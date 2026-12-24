"""Thin, stateless WebSocket client for the Open Home Foundation Matter Server.

Tested protocol: matterjs-server 1.5.0, schema version 14, Aqara G350.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from time import monotonic
from uuid import uuid4

from aiohttp import ClientError, WSMsgType
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    DIRECTION_ARGUMENT,
    MOVE_TO_PRESET_COMMAND,
    PTZ_CLUSTER_ID,
    PTZ_COMMAND,
    REMOVE_PRESET_COMMAND,
    SAVE_PRESET_COMMAND,
)

_LOGGER = logging.getLogger(__name__)

# The camera answers Busy (Matter status 156) while its motor is still moving,
# also when another app turns it. Together this waits about 10 seconds.
BUSY_RETRIES = 14
BUSY_RETRY_DELAY = 0.7
# Largest movement collected from presses made while the camera is moving.
MAX_QUEUED = {"panDelta": 180, "tiltDelta": 40, "zoomDelta": 81}


class MatterBusyError(HomeAssistantError):
    """The camera is still carrying out the previous command."""


async def async_matter_request(hass: HomeAssistant, url: str, command: str, args: dict | None = None):
    """Execute one OHF Matter WebSocket API request; ignore server push messages."""
    message_id = uuid4().hex
    request = {"message_id": message_id, "command": command, "args": args or {}}
    session = async_get_clientsession(hass)
    try:
        async with asyncio.timeout(25):
            async with session.ws_connect(url, heartbeat=15) as ws:
                await ws.send_json(request)
                while True:
                    message = await ws.receive()
                    if message.type == WSMsgType.TEXT:
                        payload = json.loads(message.data)
                        if not isinstance(payload, dict) or payload.get("message_id") != message_id:
                            continue
                        if "error_code" in payload:
                            details = str(payload.get("details", ""))
                            busy = payload["error_code"] == "busy" or "(code 156)" in details
                            raise (MatterBusyError if busy else HomeAssistantError)(
                                f"Matter Server rejected {command}: "
                                f"{payload.get('details', payload.get('error_code'))}"
                            )
                        if "result" not in payload:
                            raise HomeAssistantError(f"Matter Server: invalid {command} response")
                        return payload["result"]
                    if message.type in (WSMsgType.CLOSED, WSMsgType.CLOSE, WSMsgType.ERROR):
                        raise HomeAssistantError("Matter Server closed the WebSocket connection")
    except (asyncio.TimeoutError, ClientError, OSError, ValueError) as exc:
        raise HomeAssistantError(f"Cannot communicate with Matter Server: {exc}") from exc


async def async_discover_cameras(hass: HomeAssistant, url: str) -> list[dict]:
    """Discover commissioned Matter nodes with the MPTZ cluster on a camera endpoint."""
    nodes = await async_matter_request(hass, url, "get_nodes", {"only_available": False})
    if not isinstance(nodes, list):
        raise HomeAssistantError("Unexpected get_nodes response from Matter Server")

    found = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        attributes = node.get("attributes") or {}
        if not isinstance(attributes, dict):
            continue
        node_id = node.get("node_id")
        if node_id is None:
            continue
        endpoints = set()
        for path in attributes:
            match = re.fullmatch(r"(\d+)/1362/\d+", str(path))
            if match:
                endpoints.add(int(match.group(1)))

        node_name = (
            attributes.get("0/40/5")  # NodeLabel, when available
            or attributes.get("0/40/3")  # ProductName
            or f"Matter camera {node_id}"
        )
        for endpoint in sorted(endpoints):
            found.append(
                {
                    "node_id": int(node_id),
                    "endpoint_id": endpoint,
                    "name": str(node_name),
                    "available": bool(node.get("available", False)),
                }
            )
    return found


class MatterCameraPTZ:
    """Send rate-limited PTZ commands to one Matter camera."""

    def __init__(self, hass: HomeAssistant, url: str, node_id: int, endpoint_id: int, cooldown: float):
        self.hass = hass
        self.url = url
        self.node_id = node_id
        self.endpoint_id = endpoint_id
        self.cooldown = cooldown
        self._lock = asyncio.Lock()
        self._last_completed = -10_000.0
        self._queued: dict[str, int] = {}

    async def async_move(self, direction: str, delta: int) -> None:
        """Issue one relative movement.

        Presses made while the camera is moving are added up and sent as one
        movement afterwards, so quick presses are neither lost nor an error.
        """
        if direction not in DIRECTION_ARGUMENT:
            raise HomeAssistantError(f"Unsupported PTZ direction: {direction}")
        if isinstance(delta, bool) or not isinstance(delta, int) or not 1 <= delta <= 180:
            raise HomeAssistantError("PTZ movement must be an integer from 1 to 180")

        field, sign = DIRECTION_ARGUMENT[direction]
        limit = MAX_QUEUED[field]
        total = self._queued.get(field, 0) + sign * delta
        self._queued[field] = max(-limit, min(limit, total))
        if self._lock.locked():
            return

        async with self._lock:
            await self._async_drain()

    async def async_move_to_preset(self, preset_id: int) -> None:
        """Turn to a saved position; it replaces presses that still wait."""
        self._queued.clear()
        await self._async_exclusive(MOVE_TO_PRESET_COMMAND, {"presetId": preset_id})

    async def async_save_preset(self, name: str, preset_id: int | None = None) -> None:
        """Save where the camera looks now, as a new or an existing preset."""
        payload: dict[str, int | str] = {"name": name}
        if preset_id is not None:
            payload["presetId"] = preset_id
        await self._async_exclusive(SAVE_PRESET_COMMAND, payload)

    async def async_remove_preset(self, preset_id: int) -> None:
        """Delete a saved position."""
        await self._async_exclusive(REMOVE_PRESET_COMMAND, {"presetId": preset_id})

    async def _async_exclusive(self, command: str, payload: dict) -> None:
        """Run a command after the current movement, then the presses made meanwhile."""
        async with self._lock:
            try:
                await self._async_wait_cooldown()
                await self._async_send(command, payload)
            except BaseException:
                self._queued.clear()
                raise
            await self._async_drain()

    async def _async_wait_cooldown(self) -> None:
        remaining = self.cooldown - (monotonic() - self._last_completed)
        if remaining > 0:
            await asyncio.sleep(remaining)

    async def _async_drain(self) -> None:
        """Send the collected presses. The lock must be held."""
        try:
            while self._queued:
                await self._async_wait_cooldown()
                if not self._queued:
                    return  # A saved position was chosen during the wait.
                # Taken only now, so presses made during the wait are included.
                field = next(iter(self._queued))
                amount = self._queued.pop(field)
                if amount:
                    await self._async_send(PTZ_COMMAND, {field: amount})
        finally:
            self._queued.clear()

    async def _async_send(self, command: str, payload: dict) -> None:
        """Send one PTZ command and wait while the camera reports Busy."""
        for attempt in range(BUSY_RETRIES + 1):
            try:
                await async_matter_request(
                    self.hass,
                    self.url,
                    "device_command",
                    {
                        "node_id": self.node_id,
                        "endpoint_id": self.endpoint_id,
                        "cluster_id": PTZ_CLUSTER_ID,
                        "command_name": command,
                        "payload": payload,
                    },
                )
            except MatterBusyError:
                if attempt == BUSY_RETRIES:
                    raise
                await asyncio.sleep(BUSY_RETRY_DELAY)
            else:
                self._last_completed = monotonic()
                _LOGGER.debug(
                    "%s sent to node %s, endpoint %s", command, self.node_id, self.endpoint_id
                )
                return
