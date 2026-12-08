"""Light platform for BTicino Door Entry v1."""

# pyright: reportMissingImports=false, reportExplicitAny=false
from __future__ import annotations

from typing import Any

from homeassistant.components.light import LightEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import COORDINATOR_KEY, DEVICE_TYPE_LIGHT, DOMAIN, LIGHT_ENTITY_NAME
from .coordinator import BticinoV1Coordinator
from .entity import BticinoV1Entity

async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: BticinoV1Coordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]
    light_as_lock = entry.options.get("light_as_lock", False)
    light_modules = [
        (module_id, module)
        for module_id, module in coordinator.data.get("modules", {}).items()
        if module.get("device") == DEVICE_TYPE_LIGHT
    ]
    entities = []
    for index, (module_id, _) in enumerate(light_modules):
        if not light_as_lock:
            entities.append(
                BticinoV1Light(
                    coordinator,
                    entry,
                    module_id,
                    name=LIGHT_ENTITY_NAME if index == 0 else None,
                )
            )
    async_add_entities(entities)


class BticinoV1Light(BticinoV1Entity, LightEntity):
    def __init__(
        self,
        coordinator: BticinoV1Coordinator,
        entry: ConfigEntry,
        module_id: str,
        name: str | None = None,
    ) -> None:
        super().__init__(coordinator, entry, module_id)
        self._attr_unique_id = f"{entry.entry_id}_light_{module_id}"
        module = coordinator.data.get("modules", {}).get(module_id, {})
        self._attr_name = name or module.get("name") or "Light"
        self._attr_icon = "mdi:lightbulb"

    @property
    def is_on(self) -> bool:
        module = self.coordinator.data.get("modules", {}).get(self._module_id, {})
        return module.get("status") == "on"

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_light(self._module_id, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_light(self._module_id, False)
        self.async_write_ha_state()
