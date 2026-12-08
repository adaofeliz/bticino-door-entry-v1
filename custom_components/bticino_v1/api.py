from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp

from .auth import AuthHandler
from .const import API_BASE, APIM_SUBSCRIPTION_KEY

_LOGGER = logging.getLogger(__name__)

_CATALOG_V3 = f"{API_BASE}/servicecatalog/api/v3.0"
_DEVMGMT_V2 = f"{API_BASE}/devicemanagement/api/v2.0"

_MAX_RETRIES = 2
_RETRY_DELAY = 1.0


class ApiError(Exception):
    def __init__(self, status: int, body: Any = None, endpoint: str | None = None) -> None:
        super().__init__(f"[{status}] {body}")
        self.status = status
        self.body = body
        self.endpoint = endpoint


class LegrandApiClientV1:
    def __init__(
        self,
        auth: AuthHandler,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self._auth = auth
        self._session = session
        self._owns_session = session is None
        self._client_session: aiohttp.ClientSession | None = None

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is not None:
            return self._session
        if self._client_session is None or self._client_session.closed:
            self._client_session = aiohttp.ClientSession()
        return self._client_session

    async def _headers(self) -> dict[str, str]:
        token = await self._auth.get_access_token()
        return {
            "Authorization": f"Bearer {token}",
            "UserToken": token,
            "Ocp-Apim-Subscription-Key": APIM_SUBSCRIPTION_KEY,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _get(self, url: str) -> Any:
        for attempt in range(_MAX_RETRIES + 1):
            headers = await self._headers()
            session = self._get_session()
            async with session.get(url, headers=headers) as resp:
                if resp.status == 401:
                    await self._auth.authenticate()
                    continue
                if resp.status >= 500:
                    if attempt < _MAX_RETRIES:
                        await asyncio.sleep(_RETRY_DELAY * (2**attempt))
                        continue
                    body = await resp.json(content_type=None)
                    raise ApiError(resp.status, body, url)
                if resp.status >= 400:
                    body = await resp.json(content_type=None)
                    raise ApiError(resp.status, body, url)
                return await resp.json(content_type=None)
        raise ApiError(401, "Max retries exceeded after reauth", url)

    async def _post(self, url: str, payload: dict) -> Any:
        for attempt in range(_MAX_RETRIES + 1):
            headers = await self._headers()
            session = self._get_session()
            async with session.post(url, headers=headers, json=payload) as resp:
                if resp.status == 401:
                    await self._auth.authenticate()
                    continue
                if resp.status >= 500:
                    if attempt < _MAX_RETRIES:
                        await asyncio.sleep(_RETRY_DELAY * (2**attempt))
                        continue
                    body = await resp.json(content_type=None)
                    raise ApiError(resp.status, body, url)
                if resp.status >= 400:
                    body = await resp.json(content_type=None)
                    raise ApiError(resp.status, body, url)
                if resp.status == 204:
                    return {}
                return await resp.json(content_type=None)
        raise ApiError(401, "Max retries exceeded after reauth", url)

    async def get_plants(self) -> list[dict]:
        data = await self._get(f"{_CATALOG_V3}/plants")
        return data if isinstance(data, list) else data.get("plants", data.get("value", []))

    async def get_modules(self, plant_id: str) -> list[dict]:
        data = await self._get(f"{_CATALOG_V3}/plants/{plant_id}/modules")
        return data if isinstance(data, list) else data.get("modules", data.get("value", []))

    async def get_plant(self, plant_id: str) -> dict:
        data = await self._get(f"{_CATALOG_V3}/plants/{plant_id}")
        return data.get("plant", data) if isinstance(data, dict) else {}

    async def get_sip_accounts(self, gateway_id: str) -> list[dict]:
        data = await self._get(f"{API_BASE}/vde/sip/v1.0/devices/{gateway_id}/sipaccounts")
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            accounts = data.get("sipAccounts", data.get("accounts", data.get("value", [])))
            if isinstance(accounts, list):
                return accounts
            raise ValueError("Legrand returned an invalid SIP accounts response")
        raise ValueError("Legrand returned an invalid SIP accounts response")

    async def register_sip_account(
        self,
        gateway_id: str,
        client_id: str,
        client_name: str,
        owner_id: str,
    ) -> dict:
        sip_uri = f"{owner_id}_{client_id}@{gateway_id}.bs.iotleg.com"
        url = f"{API_BASE}/vde/sip/v1.0/devices/{gateway_id}/sipaccount"
        return await self._post(
            url,
            {"clientId": client_id, "clientName": client_name, "sipUri": sip_uri},
        )

    async def provision_client_certificate(self, request: dict) -> dict:
        url = f"{API_BASE}/certificate/api/v1.0/ca/information/clientCerts"
        return await self._post(url, request)

    async def get_ca_certificates(self) -> Any:
        url = f"{API_BASE}/certificate/api/v1.0/ca/information/CACerts"
        return await self._get(url)

    async def set_light(self, gateway_id: str, light_module_id: str, on: bool) -> dict:
        url = f"{_DEVMGMT_V2}/modules/{gateway_id}/commands"
        name = "on" if on else "off"
        return await self._post(url, {"command": {"name": name, "moduleId": light_module_id}})

    async def close(self) -> None:
        if self._owns_session and self._client_session and not self._client_session.closed:
            await self._client_session.close()
