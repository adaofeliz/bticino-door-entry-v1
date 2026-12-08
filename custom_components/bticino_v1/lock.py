"""Lock platform for BTicino Door Entry v1."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from homeassistant.components.lock import LockEntity, LockEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .const import (
    COORDINATOR_KEY,
    DEVICE_TYPE_LIGHT,
    DEVICE_TYPE_LOCK,
    DOMAIN,
    LIGHT_ENTITY_NAME,
    LOCK_RELOCK_DELAY,
)
from .coordinator import BticinoV1Coordinator
from .entity import BticinoV1Entity

_LOGGER = logging.getLogger(__name__)

_LOCK_ENTITY_NAMES = ("Serrure", "Portail")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: BticinoV1Coordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]
    lock_modules = [
        (module_id, module)
        for module_id, module in coordinator.data.get("modules", {}).items()
        if module.get("device") == DEVICE_TYPE_LOCK
    ]
    entities = [
        BticinoV1Lock(
            coordinator,
            entry,
            module_id,
            name=_LOCK_ENTITY_NAMES[index] if index < len(_LOCK_ENTITY_NAMES) else None,
        )
        for index, (module_id, _) in enumerate(lock_modules)
    ]
    if entry.options.get("light_as_lock", False):
        light_modules = [
            module_id
            for module_id, module in coordinator.data.get("modules", {}).items()
            if module.get("device") == DEVICE_TYPE_LIGHT
        ]
        entities.extend(
            BticinoV1LightAsLock(
                coordinator,
                entry,
                module_id,
                name=LIGHT_ENTITY_NAME if index == 0 else None,
            )
            for index, module_id in enumerate(light_modules)
        )
    async_add_entities(entities)


class BticinoV1Lock(BticinoV1Entity, LockEntity):
    _attr_supported_features = LockEntityFeature.OPEN

    def __init__(
        self,
        coordinator: BticinoV1Coordinator,
        entry: ConfigEntry,
        module_id: str,
        name: str | None = None,
    ) -> None:
        super().__init__(coordinator, entry, module_id)
        self._attr_unique_id = f"{entry.entry_id}_lock_{module_id}"
        module = coordinator.data.get("modules", {}).get(module_id, {})
        self._attr_name = name or module.get("name") or "Lock"
        self._attr_icon = "mdi:gate" if self._attr_name == "Portail" else "mdi:lock"
        self._is_locked = True
        self._relock_cancel: Callable | None = None

    @property
    def is_locked(self) -> bool:
        return self._is_locked

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success

    async def async_unlock(self, **kwargs: Any) -> None:
        if self._relock_cancel:
            self._relock_cancel()
            self._relock_cancel = None
        self._is_locked = False
        self.async_write_ha_state()
        self._relock_cancel = async_call_later(self.hass, LOCK_RELOCK_DELAY, self._relock_cb)
        try:
            await self.coordinator.async_open_lock(self._module_id)
        except Exception as err:
            _LOGGER.error("Failed to unlock %s: %s", self._module_id, err)
            if self._relock_cancel:
                self._relock_cancel()
                self._relock_cancel = None
            self._is_locked = True
            self.async_write_ha_state()
            raise HomeAssistantError(f"Failed to unlock {self._attr_name}") from err

    async def async_open(self, **kwargs: Any) -> None:
        """Handle Home Assistant's lock.open service like lock.unlock."""
        await self.async_unlock(**kwargs)

    @callback
    def _relock_cb(self, *args: Any) -> None:
        self._relock_cancel = None
        self._is_locked = True
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        if self._relock_cancel is None:
            module = self.coordinator.data.get("modules", {}).get(self._module_id, {})
            self._is_locked = bool(module.get("lock", True))
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        if self._relock_cancel:
            self._relock_cancel()
            self._relock_cancel = None
        await super().async_will_remove_from_hass()


class BticinoV1LightAsLock(BticinoV1Lock):
    def __init__(
        self,
        coordinator: BticinoV1Coordinator,
        entry: ConfigEntry,
        module_id: str,
        name: str | None = None,
    ) -> None:
        super().__init__(coordinator, entry, module_id, name=name)
        self._attr_unique_id = f"{entry.entry_id}_light_lock_{module_id}"
        module = coordinator.data.get("modules", {}).get(module_id, {})
        self._attr_name = name or f"{module.get('name') or 'Light'} Lock"
        self._attr_icon = "mdi:lightbulb"

    async def async_unlock(self, **kwargs: Any) -> None:
        if self._relock_cancel:
            self._relock_cancel()
            self._relock_cancel = None
        self._is_locked = False
        self.async_write_ha_state()
        self._relock_cancel = async_call_later(self.hass, LOCK_RELOCK_DELAY, self._relock_cb)
        try:
            await self.coordinator.async_set_light(self._module_id, True)
        except Exception as err:
            _LOGGER.error("Failed to unlock light %s: %s", self._module_id, err)
            if self._relock_cancel:
                self._relock_cancel()
                self._relock_cancel = None
            self._is_locked = True
            self.async_write_ha_state()
            raise HomeAssistantError(f"Failed to activate light relay {self._module_id}") from err
