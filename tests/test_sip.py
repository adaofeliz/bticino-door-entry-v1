"""Tests for BTicino SIP command construction."""

import asyncio
import base64
import hashlib
import json
import re
import ssl
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import aiohttp
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from homeassistant.exceptions import HomeAssistantError

from custom_components.bticino_v1.sip import (
    BticinoV1SipController,
    _Credentials,
    _async_send_message,
    _async_read_response,
    _build_digest_authorization,
    _build_open_payload,
    _extract_ca_certificates,
    _sip_username,
    _sip_username_from_uri,
)


def test_open_payload_targets_lock_module():
    payload = json.loads(_build_open_payload("lock-module-id"))

    assert payload["jsonrpc"] == "2.0"
    assert payload["method"] == "lock.setStatus"
    assert payload["params"] == [
        {
            "receiver": {
                "plant": {
                    "coal": {"id": "lock-module-id"},
                    "id": None,
                }
            },
            "status": "open",
        }
    ]


@pytest.mark.parametrize(
    ("account", "expected"),
    [
        ({"username": "api-user"}, "api-user"),
        ({"user": "api-user"}, "api-user"),
        (
            {"userOid": "account-owner", "username": "different-api-name"},
            "account-owner_client-id",
        ),
        ({}, "plant-owner_client-id"),
    ],
)
def test_sip_username_prefers_registered_account_identity(account, expected):
    assert _sip_username(account, "plant-owner", "client-id") == expected


@pytest.mark.parametrize(
    ("sip_uri", "expected"),
    [
        ("user-id_client-id@gateway.bs.iotleg.com", "user-id_client-id"),
        ("sip:user-id_client-id@gateway.bs.iotleg.com", "user-id_client-id"),
    ],
)
def test_sip_username_is_migrated_from_registered_uri(sip_uri, expected):
    assert _sip_username_from_uri(sip_uri) == expected


def test_extract_ca_certificates_accepts_authenticated_ca_response():
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Legrand CA test")])
    ca_certificate = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(1)
        .not_valid_before(datetime.now(timezone.utc) - timedelta(days=1))
        .not_valid_after(datetime.now(timezone.utc) + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    encoded_certificate = base64.b64encode(
        ca_certificate.public_bytes(serialization.Encoding.DER)
    ).decode()

    result = _extract_ca_certificates({"CACerts": [{"certificate": encoded_certificate}]})

    assert len(result) == 1
    assert x509.load_pem_x509_certificate(result[0].encode()).subject == ca_name
    context = ssl.create_default_context()
    context.load_verify_locations(cadata="\n".join(result))
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname


def test_extract_ca_certificates_accepts_certificate_under_unknown_api_wrapper():
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Wrapped CA")])
    ca_certificate = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(2)
        .not_valid_before(datetime.now(timezone.utc) - timedelta(days=1))
        .not_valid_after(datetime.now(timezone.utc) + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    encoded_certificate = base64.b64encode(
        ca_certificate.public_bytes(serialization.Encoding.DER)
    ).decode()

    result = _extract_ca_certificates({"result": [{"value": encoded_certificate}]})

    assert len(result) == 1
    assert x509.load_pem_x509_certificate(result[0].encode()).subject == ca_name


def test_extract_ca_certificates_rejects_non_ca_certificates():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Not a CA")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(datetime.now(timezone.utc) - timedelta(days=1))
        .not_valid_after(datetime.now(timezone.utc) + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    encoded_certificate = base64.b64encode(
        certificate.public_bytes(serialization.Encoding.DER)
    ).decode()

    with pytest.raises(HomeAssistantError, match="no valid CA certificates.*CACerts"):
        _extract_ca_certificates({"CACerts": [encoded_certificate]})


def test_digest_authorization_uses_server_challenge():
    header = _build_digest_authorization(
        'Digest realm="sip.example", nonce="nonce-value", algorithm=MD5, qop=auth',
        "sip-user",
        "sip-password",
        "MESSAGE",
        "sip:diy@sip.example",
    )
    fields = dict(
        (key, quoted or token)
        for key, quoted, token in re.findall(
            r'([A-Za-z][A-Za-z0-9_-]*)=(?:"([^"]*)"|([^,\s]+))',
            header.removeprefix("Digest "),
        )
    )
    ha1 = hashlib.md5(b"sip-user:sip.example:sip-password").hexdigest()
    ha2 = hashlib.md5(b"MESSAGE:sip:diy@sip.example").hexdigest()
    expected = hashlib.md5(
        (
            f"{ha1}:nonce-value:{fields['nc']}:{fields['cnonce']}:"
            f"auth:{ha2}"
        ).encode()
    ).hexdigest()

    assert fields["response"] == expected
    assert fields["qop"] == "auth"
    assert fields["algorithm"] == "MD5"


def test_digest_rejects_unsupported_qop():
    with pytest.raises(HomeAssistantError, match="unsupported digest quality"):
        _build_digest_authorization(
            'Digest realm="sip.example", nonce="n", qop="auth-int"',
            "sip-user",
            "sip-password",
            "MESSAGE",
            "sip:diy@sip.example",
        )


@pytest.mark.asyncio
async def test_sip_response_includes_status_reason():
    reader = asyncio.StreamReader()
    reader.feed_data(b"SIP/2.0 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
    response = await _async_read_response(reader)

    assert response["status"] == 403
    assert response["reason"] == "Forbidden"


@pytest.mark.asyncio
async def test_authenticated_message_reuses_original_to_uri():
    class FakeWriter:
        message = b""

        def write(self, data):
            self.message = data

        async def drain(self):
            pass

    reader = asyncio.StreamReader()
    reader.feed_data(b"SIP/2.0 200 OK\r\nContent-Length: 0\r\n\r\n")
    writer = FakeWriter()
    credentials = _Credentials(
        "owner_client@gateway.bs.iotleg.com",
        "sip-user",
        "sip-password",
        "certificate",
        "private-key",
    )

    await _async_send_message(
        reader,
        writer,
        credentials,
        "sip:diy@gateway.bs.iotleg.com",
        "gateway.bs.iotleg.com",
        "{}",
        "127.0.0.1",
        5060,
        "call-id",
        "from-tag",
        2,
        'Digest username="sip-user"',
        response_stage="authenticated SIP MESSAGE",
    )

    assert b"To: <sip:diy@gateway.bs.iotleg.com>\r\n" in writer.message
    assert b'Proxy-Authorization: Digest username="sip-user"\r\n' in writer.message


@pytest.mark.asyncio
async def test_sip_response_timeout_identifies_connected_transport(monkeypatch):
    class FakeWriter:
        def write(self, data):
            pass

        async def drain(self):
            pass

    async def timeout_response(reader):
        raise asyncio.TimeoutError

    monkeypatch.setattr(
        "custom_components.bticino_v1.sip._async_read_response",
        timeout_response,
    )
    credentials = _Credentials(
        "owner_client@gateway.bs.iotleg.com",
        "sip-user",
        "sip-password",
        "certificate",
        "private-key",
    )

    with pytest.raises(
        HomeAssistantError,
        match="Timed out waiting for SIP server response to SIP MESSAGE",
    ):
        await _async_send_message(
            asyncio.StreamReader(),
            FakeWriter(),
            credentials,
            "sip:diy@gateway.bs.iotleg.com",
            "gateway.bs.iotleg.com",
            "{}",
            "127.0.0.1",
            5060,
            "call-id",
            "from-tag",
            1,
        )


@pytest.mark.asyncio
async def test_controller_identifies_provisioning_network_failure(monkeypatch):
    controller = object.__new__(BticinoV1SipController)
    monkeypatch.setattr(
        controller,
        "_async_get_credentials",
        AsyncMock(side_effect=aiohttp.ClientError("connection refused")),
    )

    with pytest.raises(HomeAssistantError, match="provisioning API connection failed"):
        await controller.async_open_lock("gateway-id", "lock-id")


@pytest.mark.asyncio
async def test_controller_identifies_sip_network_failure(monkeypatch):
    controller = object.__new__(BticinoV1SipController)
    controller._api = AsyncMock()
    controller._api.get_ca_certificates = AsyncMock(return_value={})
    credentials = _Credentials(
        "owner_client@gateway.bs.iotleg.com",
        "sip-user",
        "sip-password",
        "certificate",
        "private-key",
    )
    monkeypatch.setattr(
        controller,
        "_async_get_credentials",
        AsyncMock(return_value=credentials),
    )
    monkeypatch.setattr(
        "custom_components.bticino_v1.sip._async_send_open_command",
        AsyncMock(side_effect=ConnectionRefusedError("connection refused")),
    )
    monkeypatch.setattr(
        "custom_components.bticino_v1.sip._extract_ca_certificates",
        lambda response: ["test-ca"],
    )

    with pytest.raises(HomeAssistantError, match="SIP/TLS connection failed"):
        await controller.async_open_lock("gateway-id", "lock-id")
