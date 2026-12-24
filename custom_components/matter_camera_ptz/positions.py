"""Saved camera positions (Matter MPTZ presets), read from the Matter Server."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import MatterCameraPTZ, async_matter_request
from .const import CONF_ENDPOINT_ID, CONF_NODE_ID, CONF_URL, PTZ_CLUSTER_ID

_LOGGER = logging.getLogger(__name__)

POSITION_ATTRIBUTE = 0
MAX_PRESETS_ATTRIBUTE = 1
PRESETS_ATTRIBUTE = 2
MAX_NAME_BYTES = 32
# The camera may stop a degree away from the saved position.
TOLERANCE = 1
# Time given to the Matter Server to receive the changed preset list.
SETTLE_SECONDS = 1.0


@dataclass(frozen=True)
class Positions:
    """Saved positions as {shown name: preset id} and the one in use."""

    supported: bool
    presets: dict[str, int]
    current: str | None
    maximum: int | None


def _axes(value: object) -> tuple[int, int, int] | None:
    """Return pan, tilt and zoom of a Matter MPTZStruct, or None if incomplete."""
    if not isinstance(value, dict):
        return None
    axes = tuple(value.get(key) for key in ("0", "1", "2"))
    return axes if all(isinstance(axis, int) for axis in axes) else None


def parse_positions(attributes: dict, endpoint_id: int) -> Positions:
    """Read the presets from the attributes of a Matter node."""
    prefix = f"{endpoint_id}/{PTZ_CLUSTER_ID}/"
    raw = attributes.get(f"{prefix}{PRESETS_ATTRIBUTE}")
    if not isinstance(raw, list):
        return Positions(False, {}, None, None)

    here = _axes(attributes.get(f"{prefix}{POSITION_ATTRIBUTE}"))
    presets: dict[str, int] = {}
    current = None
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("0"), int):
            continue
        preset_id = item["0"]
        name = str(item.get("1") or f"Position {preset_id}")
        if name in presets:
            name = f"{name} ({preset_id})"
        presets[name] = preset_id
        saved = _axes(item.get("2"))
        if (
            current is None
            and here
            and saved
            and all(abs(a - b) <= TOLERANCE for a, b in zip(here, saved))
        ):
            current = name

    maximum = attributes.get(f"{prefix}{MAX_PRESETS_ATTRIBUTE}")
    return Positions(True, presets, current, maximum if isinstance(maximum, int) else None)


class MatterPositionsCoordinator(DataUpdateCoordinator[Positions]):
    """Poll the values that the Matter Server already holds for the camera."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, ptz: MatterCameraPTZ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"Matter camera positions {entry.entry_id}",
            update_interval=timedelta(seconds=15),
        )
        self._entry = entry
        self._ptz = ptz

    async def _async_update_data(self) -> Positions:
        try:
            node = await async_matter_request(
                self.hass,
                self._entry.data[CONF_URL],
                "get_node",
                {"node_id": self._entry.data[CONF_NODE_ID]},
            )
        except HomeAssistantError as exc:
            raise UpdateFailed(f"Cannot read camera positions: {exc}") from exc
        if not isinstance(node, dict) or not isinstance(node.get("attributes"), dict):
            raise UpdateFailed("Matter Server omitted the camera attributes")
        return parse_positions(node["attributes"], self._entry.data[CONF_ENDPOINT_ID])

    async def _async_latest(self) -> Positions:
        await self.async_refresh()
        if not self.last_update_success or not self.data.supported:
            raise HomeAssistantError("The camera does not report saved positions now")
        return self.data

    async def async_go_to(self, name: str) -> None:
        """Turn the camera to a saved position and wait until it should be there."""
        presets = (await self._async_latest()).presets
        if name not in presets:
            raise HomeAssistantError(f"There is no saved position named {name}")
        await self._ptz.async_move_to_preset(presets[name])
        await asyncio.sleep(max(self._ptz.cooldown, SETTLE_SECONDS))
        await self.async_refresh()

    async def async_save(self, name: str) -> None:
        """Save the present view; an existing name is overwritten."""
        name = name.strip()
        if not name or len(name.encode()) > MAX_NAME_BYTES:
            raise HomeAssistantError(
                f"The name must be 1 to {MAX_NAME_BYTES} bytes (a Cyrillic letter takes 2)"
            )
        data = await self._async_latest()
        preset_id = data.presets.get(name)
        if preset_id is None and data.maximum is not None and len(data.presets) >= data.maximum:
            raise HomeAssistantError(
                f"The camera keeps at most {data.maximum} positions; remove one first"
            )
        await self._ptz.async_save_preset(name, preset_id)
        await asyncio.sleep(SETTLE_SECONDS)
        await self.async_refresh()

    async def async_remove(self, name: str) -> None:
        """Delete a saved position."""
        presets = (await self._async_latest()).presets
        if name not in presets:
            raise HomeAssistantError(f"There is no saved position named {name}")
        await self._ptz.async_remove_preset(presets[name])
        await asyncio.sleep(SETTLE_SECONDS)
        await self.async_refresh()
