"""Matter Camera PTZ integration."""

from __future__ import annotations

from pathlib import Path

import voluptuous as vol

from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, entity_registry as er

from .api import MatterCameraPTZ
from .positions import MatterPositionsCoordinator
from .privacy import MatterPrivacyCoordinator
from .const import (
    CONF_COOLDOWN,
    CONF_ENDPOINT_ID,
    CONF_NODE_ID,
    CONF_URL,
    DEFAULT_COOLDOWN,
    DIRECTIONS,
    DOMAIN,
)

PLATFORMS = [
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.BINARY_SENSOR,
    Platform.SELECT,
    Platform.SWITCH,
]

MOVE_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): cv.entity_id,
        vol.Required("direction"): vol.In(DIRECTIONS),
        vol.Required("delta"): vol.All(vol.Coerce(int), vol.Range(min=1, max=180)),
    }
)

POSITION_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): cv.entity_id,
        vol.Required("name"): cv.string,
    }
)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register custom action once for the whole integration."""
    hass.data.setdefault(DOMAIN, {})
    await hass.http.async_register_static_paths(
        [StaticPathConfig(
            "/matter_camera_ptz/matter-camera-ptz-card.js",
            str(Path(__file__).parent / "frontend" / "matter-camera-ptz-card.js"),
            False,
        )]
    )

    def entry_id_of(call: ServiceCall) -> str:
        entity = er.async_get(hass).async_get(call.data["entity_id"])
        if entity is None or entity.config_entry_id not in hass.data[DOMAIN]:
            raise HomeAssistantError("Select an entity from Matter Camera PTZ")
        return entity.config_entry_id

    def positions_of(call: ServiceCall) -> MatterPositionsCoordinator:
        return hass.data[f"{DOMAIN}_positions"][entry_id_of(call)]

    async def handle_save_position(call: ServiceCall) -> None:
        await positions_of(call).async_save(call.data["name"])

    async def handle_remove_position(call: ServiceCall) -> None:
        await positions_of(call).async_remove(call.data["name"])

    async def handle_move(call: ServiceCall) -> None:
        ptz = hass.data[DOMAIN][entry_id_of(call)]
        await ptz.async_move(call.data["direction"], call.data["delta"])

    hass.services.async_register(DOMAIN, "move", handle_move, schema=MOVE_SCHEMA)
    hass.services.async_register(
        DOMAIN, "save_position", handle_save_position, schema=POSITION_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, "remove_position", handle_remove_position, schema=POSITION_SCHEMA
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Load a configured Matter camera."""
    ptz = MatterCameraPTZ(
        hass,
        entry.data[CONF_URL],
        entry.data[CONF_NODE_ID],
        entry.data[CONF_ENDPOINT_ID],
        float(entry.options.get(CONF_COOLDOWN, DEFAULT_COOLDOWN)),
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = ptz

    # One coordinator shared by read-only privacy sensors and writable switch.
    # Privacy probing is optional and must never block PTZ/video setup.
    coordinator = MatterPrivacyCoordinator(hass, entry)
    await coordinator.async_refresh()
    hass.data.setdefault(f"{DOMAIN}_privacy", {})[entry.entry_id] = coordinator

    positions = MatterPositionsCoordinator(hass, entry, ptz)
    await positions.async_refresh()
    hass.data.setdefault(f"{DOMAIN}_positions", {})[entry.entry_id] = positions

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(async_update_options))
    return True


async def async_update_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Apply options after user changes step lengths."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a configured camera."""
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id, None)
        hass.data.get(f"{DOMAIN}_privacy", {}).pop(entry.entry_id, None)
        hass.data.get(f"{DOMAIN}_positions", {}).pop(entry.entry_id, None)
        return True
    return False
