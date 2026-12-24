"""List of the positions saved in the camera; choosing one turns the camera."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_CAMERA_NAME, DOMAIN
from .positions import MatterPositionsCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Skip the list only when the camera is known to have no presets."""
    coordinator: MatterPositionsCoordinator = hass.data[f"{DOMAIN}_positions"][entry.entry_id]
    if coordinator.data is None or coordinator.data.supported:
        async_add_entities([MatterPositionSelect(coordinator, entry)])


class MatterPositionSelect(CoordinatorEntity[MatterPositionsCoordinator], SelectEntity):
    """Saved positions. Unknown means that the camera looks somewhere else."""

    _attr_has_entity_name = True
    _attr_name = "Position"
    _attr_icon = "mdi:cctv"

    def __init__(self, coordinator: MatterPositionsCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.unique_id}_position"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.unique_id)},
            "name": entry.data[CONF_CAMERA_NAME],
            "manufacturer": "Matter",
            "model": "Camera PTZ",
        }

    @property
    def available(self) -> bool:
        data = self.coordinator.data
        return super().available and data is not None and data.supported

    @property
    def options(self) -> list[str]:
        data = self.coordinator.data
        return list(data.presets) if data else []

    @property
    def current_option(self) -> str | None:
        data = self.coordinator.data
        return data.current if data else None

    async def async_select_option(self, option: str) -> None:
        """Turn the camera to the chosen position."""
        await self.coordinator.async_go_to(option)
