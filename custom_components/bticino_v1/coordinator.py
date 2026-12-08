from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import ApiError, LegrandApiClientV1
from .auth import AuthError, AuthHandler
from .const import DEVICE_TYPE_GATEWAY, DOMAIN, UPDATE_INTERVAL
from .sip import BticinoV1SipController

_LOGGER = logging.getLogger(__name__)


class BticinoV1Coordinator(DataUpdateCoordinator[dict[str, Any]]):
    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        auth: AuthHandler,
        api: LegrandApiClientV1,
        sip_controller: BticinoV1SipController | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} coordinator - {entry.entry_id}",
            update_interval=timedelta(minutes=UPDATE_INTERVAL),
        )
        self._entry = entry
        self._auth = auth
        self._api = api
        self._sip_controller = sip_controller
        self._plant_id: str = entry.data["home_id"]
        self._gateway_id: str | None = entry.data.get("gateway_id")

    @property
    def gateway_id(self) -> str | None:
        return self._gateway_id

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            modules_list = await self._api.get_modules(self._plant_id)
        except AuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except ApiError as err:
            if self.data:
                _LOGGER.warning("Transient API error (%s), keeping last data", err)
                return self.data
            raise UpdateFailed(str(err)) from err

        modules_dict = {m["id"]: m for m in modules_list}

        for module in modules_list:
            if module.get("device") == DEVICE_TYPE_GATEWAY:
                self._gateway_id = module["id"]
                break

        return {
            "modules": modules_dict,
            "gateway_id": self._gateway_id,
            "plant_id": self._plant_id,
        }

    async def async_open_lock(self, module_id: str) -> None:
        module = (self.data or {}).get("modules", {}).get(module_id, {})
        gateway_id = module.get("gatewayId") or self._gateway_id
        if not gateway_id:
            raise HomeAssistantError("Cannot open lock: gateway_id is not known")
        if self._sip_controller is None:
            raise HomeAssistantError("Cannot open lock: SIP controller is not configured")
        _LOGGER.info("Sending SIP/TLS open command to lock module %s via gateway %s", module_id, gateway_id)
        await self._sip_controller.async_open_lock(gateway_id, module_id)
        _LOGGER.info("SIP/TLS service accepted open command for lock module %s", module_id)

    async def async_set_light(self, module_id: str, on: bool) -> None:
        module = (self.data or {}).get("modules", {}).get(module_id, {})
        gateway_id = module.get("gatewayId") or self._gateway_id
        if not gateway_id:
            raise HomeAssistantError("Cannot set light: gateway_id is not known")
        command = "on" if on else "off"
        _LOGGER.info("Sending Legrand %s command to light module %s via gateway %s", command, module_id, gateway_id)
        await self._api.set_light(gateway_id, module_id, on)
        _LOGGER.info("Legrand API accepted %s command for light module %s via gateway %s", command, module_id, gateway_id)
