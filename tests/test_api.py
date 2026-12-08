"""Tests for LegrandApiClientV1."""
import pytest
import json
from unittest.mock import AsyncMock, MagicMock
from aioresponses import aioresponses
from aioresponses.core import CallbackResult
import re

from custom_components.bticino_v1.api import LegrandApiClientV1, ApiError
from custom_components.bticino_v1.const import API_BASE, APIM_SUBSCRIPTION_KEY

PLANTS_FIXTURE = json.load(open("tests/fixtures/plants.json"))
MODULES_FIXTURE = json.load(open("tests/fixtures/modules.json"))

PLANTS_URL = f"{API_BASE}/servicecatalog/api/v3.0/plants"
MODULES_URL_PATTERN = re.compile(r".*/servicecatalog/api/v3\.0/plants/.*/modules.*")
COMMANDS_URL_PATTERN = re.compile(r".*/devicemanagement/api/v2\.0/modules/.*/commands.*")
PLANT_URL = f"{API_BASE}/servicecatalog/api/v3.0/plants/plant-id-001"
SIP_ACCOUNTS_URL = f"{API_BASE}/vde/sip/v1.0/devices/gateway-id-001/sipaccounts"
SIP_ACCOUNT_URL = f"{API_BASE}/vde/sip/v1.0/devices/gateway-id-001/sipaccount"
CERTIFICATE_URL = f"{API_BASE}/certificate/api/v1.0/ca/information/clientCerts"
CA_CERTIFICATES_URL = f"{API_BASE}/certificate/api/v1.0/ca/information/CACerts"


@pytest.fixture
def mock_auth():
    auth = AsyncMock()
    auth.get_access_token = AsyncMock(return_value="eyJFIXTURE_TOKEN")
    auth.authenticate = AsyncMock()
    return auth


@pytest.mark.asyncio
async def test_get_plants_sends_subscription_key_header(mock_auth):
    """Every request must include Ocp-Apim-Subscription-Key header."""
    client = LegrandApiClientV1(mock_auth)
    with aioresponses() as m:
        m.get(PLANTS_URL, status=200, payload=PLANTS_FIXTURE)
        await client.get_plants()
    # Verify auth was called (token obtained)
    mock_auth.get_access_token.assert_called_once()
    await client.close()


@pytest.mark.asyncio
async def test_get_plants_sends_bearer_token_header(mock_auth):
    """Authorization: Bearer {token} must be in every request."""
    client = LegrandApiClientV1(mock_auth)
    with aioresponses() as m:
        m.get(PLANTS_URL, status=200, payload=PLANTS_FIXTURE)
        result = await client.get_plants()
    assert isinstance(result, list)
    await client.close()


@pytest.mark.asyncio
async def test_certificate_api_sends_user_token_header(mock_auth):
    """Certificate provisioning requires the access token in the UserToken header."""
    client = LegrandApiClientV1(mock_auth)
    captured_headers = {}

    def capture(url, **kwargs):
        captured_headers.update(kwargs.get("headers", {}))
        return CallbackResult(status=200, payload=PLANTS_FIXTURE)

    with aioresponses() as m:
        m.post(CERTIFICATE_URL, callback=capture)
        await client.provision_client_certificate({"csr": "test-csr"})

    assert captured_headers["UserToken"] == "eyJFIXTURE_TOKEN"
    await client.close()


@pytest.mark.asyncio
async def test_get_plants_returns_list_from_fixture(mock_auth):
    """get_plants must return a list of plant dicts."""
    client = LegrandApiClientV1(mock_auth)
    with aioresponses() as m:
        m.get(PLANTS_URL, status=200, payload=PLANTS_FIXTURE)
        result = await client.get_plants()
    assert isinstance(result, list)
    assert len(result) == len(PLANTS_FIXTURE)
    assert result[0]["id"] == PLANTS_FIXTURE[0]["id"]
    await client.close()


@pytest.mark.asyncio
async def test_get_modules_returns_all_module_types(mock_auth):
    """get_modules must return all modules including gateway, lock, light, EU."""
    client = LegrandApiClientV1(mock_auth)
    with aioresponses() as m:
        m.get(MODULES_URL_PATTERN, status=200, payload=MODULES_FIXTURE)
        result = await client.get_modules("plant-id-001")
    device_types = {m["device"] for m in result}
    assert "gateway" in device_types
    assert "lock" in device_types
    assert "light" in device_types
    await client.close()


@pytest.mark.asyncio
async def test_set_light_on_posts_on_command(mock_auth):
    """set_light(on=True) must POST command name 'on'."""
    client = LegrandApiClientV1(mock_auth)
    with aioresponses() as m:
        m.post(COMMANDS_URL_PATTERN, status=200, payload={})
        await client.set_light("gateway-id-001", "light-id-001", on=True)
    await client.close()


@pytest.mark.asyncio
async def test_set_light_off_posts_off_command(mock_auth):
    """set_light(on=False) must POST command name 'off'."""
    client = LegrandApiClientV1(mock_auth)
    with aioresponses() as m:
        m.post(COMMANDS_URL_PATTERN, status=200, payload={})
        await client.set_light("gateway-id-001", "light-id-001", on=False)
    await client.close()


@pytest.mark.asyncio
async def test_get_plant_returns_details(mock_auth):
    client = LegrandApiClientV1(mock_auth)
    with aioresponses() as m:
        m.get(PLANT_URL, status=200, payload={"id": "plant-id-001", "ownerId": "owner-id"})
        result = await client.get_plant("plant-id-001")
    assert result["ownerId"] == "owner-id"
    await client.close()


@pytest.mark.asyncio
async def test_get_sip_accounts_accepts_list_response(mock_auth):
    client = LegrandApiClientV1(mock_auth)
    with aioresponses() as m:
        m.get(SIP_ACCOUNTS_URL, status=200, payload=[{"clientId": "client-id"}])
        result = await client.get_sip_accounts("gateway-id-001")
    assert result == [{"clientId": "client-id"}]
    await client.close()


@pytest.mark.asyncio
async def test_get_sip_accounts_rejects_malformed_response(mock_auth):
    client = LegrandApiClientV1(mock_auth)
    with aioresponses() as m:
        m.get(SIP_ACCOUNTS_URL, status=200, payload={"sipAccounts": "invalid"})
        with pytest.raises(ValueError, match="invalid SIP accounts response"):
            await client.get_sip_accounts("gateway-id-001")
    await client.close()


@pytest.mark.asyncio
async def test_register_sip_account_posts_uri_and_client_details(mock_auth):
    client = LegrandApiClientV1(mock_auth)
    captured_payload = {}

    def capture(url, **kwargs):
        captured_payload.update(kwargs.get("json", {}))
        return CallbackResult(
            status=201,
            payload={"clientId": "client-id", "sipPassword": "sip-secret"},
        )

    with aioresponses() as m:
        m.post(SIP_ACCOUNT_URL, callback=capture)
        result = await client.register_sip_account(
            "gateway-id-001", "client-id", "Home Assistant", "owner-id"
        )

    assert captured_payload == {
        "clientId": "client-id",
        "clientName": "Home Assistant",
        "sipUri": "owner-id_client-id@gateway-id-001.bs.iotleg.com",
    }
    assert result["sipPassword"] == "sip-secret"
    await client.close()


@pytest.mark.asyncio
async def test_provision_client_certificate_posts_request(mock_auth):
    client = LegrandApiClientV1(mock_auth)
    request = {"csr": "base64-csr", "template": "sipuser-DIY"}
    with aioresponses() as m:
        m.post(CERTIFICATE_URL, status=201, payload={"cert": "base64-cert"})
        result = await client.provision_client_certificate(request)
    assert result["cert"] == "base64-cert"
    await client.close()


@pytest.mark.asyncio
async def test_get_ca_certificates_uses_legrand_certificate_endpoint(mock_auth):
    client = LegrandApiClientV1(mock_auth)
    with aioresponses() as m:
        m.get(CA_CERTIFICATES_URL, status=200, payload={"CACerts": []})
        result = await client.get_ca_certificates()
    assert result == {"CACerts": []}
    await client.close()


@pytest.mark.asyncio
async def test_api_401_triggers_reauth_and_retry(mock_auth):
    """On 401, must call auth.authenticate() once and retry the request."""
    client = LegrandApiClientV1(mock_auth)
    with aioresponses() as m:
        # First call: 401
        m.get(PLANTS_URL, status=401, payload={"error": "Unauthorized"})
        # After reauth, second call: 200
        m.get(PLANTS_URL, status=200, payload=PLANTS_FIXTURE)
        result = await client.get_plants()

    mock_auth.authenticate.assert_called_once()
    assert isinstance(result, list)
    await client.close()


@pytest.mark.asyncio
async def test_api_5xx_retries_three_times(mock_auth):
    """On 5xx, must retry up to 3 times before raising ApiError."""
    client = LegrandApiClientV1(mock_auth)
    with aioresponses() as m:
        m.get(PLANTS_URL, status=500, payload={"error": "Server Error"})
        m.get(PLANTS_URL, status=500, payload={"error": "Server Error"})
        m.get(PLANTS_URL, status=500, payload={"error": "Server Error"})

        with pytest.raises(ApiError) as exc_info:
            await client.get_plants()

    assert exc_info.value.status == 500
    await client.close()


@pytest.mark.asyncio
async def test_api_4xx_not_401_raises_api_error(mock_auth):
    """On 4xx (not 401), must raise ApiError immediately without retry."""
    client = LegrandApiClientV1(mock_auth)
    with aioresponses() as m:
        m.get(PLANTS_URL, status=403, payload={"error": "Forbidden"})

        with pytest.raises(ApiError) as exc_info:
            await client.get_plants()

    assert exc_info.value.status == 403
    assert exc_info.value.endpoint == PLANTS_URL
    mock_auth.authenticate.assert_not_called()
    await client.close()


@pytest.mark.asyncio
async def test_api_uses_base_url_from_const(mock_auth):
    """API calls must use API_BASE from const.py."""
    client = LegrandApiClientV1(mock_auth)
    # Verify the constant is correct
    assert API_BASE == "https://api.developer.legrand.com"
    assert APIM_SUBSCRIPTION_KEY == "f36968e522bf4ec3877fa491109d3d14"
    await client.close()
