"""SIP/TLS lock control for BTicino v1 installations."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import re
import secrets
import ssl
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from .api import ApiError, LegrandApiClientV1
from .const import (
    DOMAIN,
    SIP_PORT,
    SIP_ROUTE_DOMAIN,
    SIP_SERVER,
    SIP_STORAGE_VERSION,
)

_SIP_TIMEOUT = 20
_CERT_RENEWAL_BUFFER = timedelta(days=30)
_CLIENT_NAME = "Home Assistant"


@dataclass(frozen=True)
class _Credentials:
    sip_uri: str
    username: str
    password: str
    certificate: str
    private_key: str


class BticinoV1SipController:
    """Provision and use the per-installation SIP account and client certificate."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api: LegrandApiClientV1,
    ) -> None:
        self._api = api
        self._entry = entry
        self._plant_id = entry.data["home_id"]
        self._store = Store(
            hass,
            SIP_STORAGE_VERSION,
            f"{DOMAIN}.sip_credentials.{entry.entry_id}",
        )
        self._state: dict[str, Any] | None = None
        self._lock = asyncio.Lock()

    async def async_open_lock(self, gateway_id: str, module_id: str) -> None:
        try:
            credentials = await self._async_get_credentials(gateway_id)
            ca_response = await self._api.get_ca_certificates()
            ca_certificates = _extract_ca_certificates(ca_response)
        except HomeAssistantError:
            raise
        except ApiError as err:
            endpoint = urlsplit(err.endpoint).path if err.endpoint else "unknown endpoint"
            raise HomeAssistantError(
                f"Legrand CA certificate request failed at {endpoint} (HTTP {err.status})"
            ) from err
        except (aiohttp.ClientError, OSError, ssl.SSLError, asyncio.TimeoutError) as err:
            raise HomeAssistantError(
                f"Legrand provisioning API connection failed "
                f"({type(err).__name__}: {err})"
            ) from err

        try:
            await _async_send_open_command(
                module_id,
                credentials,
                ca_certificates,
            )
        except HomeAssistantError:
            raise
        except (aiohttp.ClientError, OSError, ssl.SSLError, asyncio.TimeoutError) as err:
            raise HomeAssistantError(
                f"BTicino SIP/TLS connection failed ({type(err).__name__}: {err})"
            ) from err

    async def _async_get_credentials(self, gateway_id: str) -> _Credentials:
        async with self._lock:
            if self._state is None:
                self._state = await self._store.async_load() or {"gateways": {}}
                if not isinstance(self._state, dict) or not isinstance(
                    self._state.get("gateways"), dict
                ):
                    raise HomeAssistantError("Stored BTicino SIP credentials are invalid")

            gateway_data = self._state["gateways"].get(gateway_id)
            if not isinstance(gateway_data, dict):
                gateway_data = {"client_id": secrets.token_hex(16)}
                self._state["gateways"][gateway_id] = gateway_data
                await self._store.async_save(self._state)
            if not isinstance(gateway_data.get("client_id"), str) or not gateway_data["client_id"]:
                raise HomeAssistantError("Stored BTicino SIP client ID is invalid")

            certificate = gateway_data.get("certificate")
            private_key = gateway_data.get("private_key")
            sip_uri = gateway_data.get("sip_uri")
            username = gateway_data.get("username")
            password = gateway_data.get("sip_password")
            if (
                isinstance(certificate, str)
                and isinstance(private_key, str)
                and isinstance(sip_uri, str)
                and bool(sip_uri)
                and isinstance(username, str)
                and bool(username)
                and isinstance(password, str)
                and bool(password)
                and _stored_credentials_are_valid(certificate, private_key)
            ):
                uri_username = _sip_username_from_uri(sip_uri)
                if username != uri_username:
                    username = uri_username
                    gateway_data["username"] = username
                    await self._store.async_save(self._state)
                return _Credentials(sip_uri, username, password, certificate, private_key)

            try:
                await self._async_provision_account(gateway_id, gateway_data)
                certificate, private_key = await self._async_provision_certificate(
                    gateway_id,
                    gateway_data,
                )
            except ApiError as err:
                endpoint = urlsplit(err.endpoint).path if err.endpoint else "unknown endpoint"
                raise HomeAssistantError(
                    f"BTicino SIP provisioning failed at {endpoint} (HTTP {err.status})"
                ) from err
            except ValueError as err:
                raise HomeAssistantError("Legrand returned invalid SIP provisioning data") from err

            gateway_data["certificate"] = certificate
            gateway_data["private_key"] = private_key
            await self._store.async_save(self._state)
            return _Credentials(
                gateway_data["sip_uri"],
                gateway_data["username"],
                gateway_data["sip_password"],
                certificate,
                private_key,
            )

    async def _async_provision_account(
        self,
        gateway_id: str,
        gateway_data: dict[str, Any],
    ) -> None:
        client_id = gateway_data["client_id"]
        plant = await self._api.get_plant(self._plant_id)
        owner_id = plant.get("ownerId")
        if not isinstance(owner_id, str) or not owner_id:
            raise HomeAssistantError("Legrand plant details do not include an owner ID")

        saved_password = gateway_data.get("sip_password")
        saved_uri = gateway_data.get("sip_uri")
        if (
            isinstance(saved_password, str)
            and saved_password
            and isinstance(saved_uri, str)
            and saved_uri
        ):
            gateway_data["username"] = _sip_username_from_uri(saved_uri)
            return

        sip_accounts = await self._api.get_sip_accounts(gateway_id)
        account = next(
            (
                item
                for item in sip_accounts
                if isinstance(item, dict) and item.get("clientId") == client_id
            ),
            {},
        )
        sip_username = _sip_username(account, owner_id, client_id)
        sip_uri = account.get("sipUri") or (
            f"{sip_username}@{gateway_id}.bs.iotleg.com"
        )
        password = account.get("sipPassword") or account.get("password")
        if not isinstance(password, str) or not password:
            account = await self._api.register_sip_account(
                gateway_id,
                client_id,
                _CLIENT_NAME,
                owner_id,
            )
            if not isinstance(account, dict):
                raise HomeAssistantError("Legrand returned an invalid SIP account response")
            if isinstance(account.get("sipAccount"), dict):
                account = account["sipAccount"]
            sip_username = _sip_username(account, owner_id, client_id)
            sip_uri = account.get("sipUri") or sip_uri
            password = account.get("sipPassword") or account.get("password")

        if not isinstance(password, str) or not password:
            raise HomeAssistantError("Legrand did not return a SIP account password")

        gateway_data.update(
            {
                "sip_uri": sip_uri,
                "username": sip_username,
                "sip_password": password,
            }
        )
        await self._store.async_save(self._state)

    async def _async_provision_certificate(
        self,
        gateway_id: str,
        gateway_data: dict[str, Any],
    ) -> tuple[str, str]:
        plant = await self._api.get_plant(self._plant_id)
        owner_id = plant.get("ownerId")
        if not isinstance(owner_id, str) or not owner_id:
            raise HomeAssistantError("Legrand plant details do not include an owner ID")

        client_id = gateway_data["client_id"]
        registered_sip_uri = gateway_data.get("sip_uri")
        if isinstance(registered_sip_uri, str) and "@" in registered_sip_uri:
            sip_uri = (
                registered_sip_uri
                if registered_sip_uri.startswith("sip:")
                else f"sip:{registered_sip_uri}"
            )
        else:
            sip_uri = f"sip:{owner_id}_{client_id}@{gateway_id}.bs.iotleg.com"
        private_key = ec.generate_private_key(ec.SECP256R1())
        private_key_pem = private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        csr = (
            x509.CertificateSigningRequestBuilder()
            .subject_name(
                x509.Name(
                    [
                        x509.NameAttribute(NameOID.COMMON_NAME, client_id),
                        x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "DIY"),
                        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "LEGRAND"),
                        x509.NameAttribute(NameOID.LOCALITY_NAME, "Paris"),
                        x509.NameAttribute(NameOID.STATE_OR_PROVINCE_NAME, "France"),
                        x509.NameAttribute(NameOID.COUNTRY_NAME, "FR"),
                        x509.NameAttribute(
                            NameOID.EMAIL_ADDRESS,
                            plant.get("ownerEmail") or self._entry.data.get("username", ""),
                        ),
                    ]
                )
            )
            .add_extension(
                x509.SubjectAlternativeName([x509.UniformResourceIdentifier(sip_uri)]),
                critical=False,
            )
            .sign(private_key, hashes.SHA256())
        )
        csr_base64 = base64.b64encode(csr.public_bytes(serialization.Encoding.DER)).decode()
        response = await self._api.provision_client_certificate(
            {
                "csr": csr_base64,
                "sender": {
                    "addressType": "addressLocation",
                    "plant": {
                        "_gatewayDbIdx": -1,
                        "country": plant.get("country"),
                        "dbIdx": -1,
                        "id": self._plant_id,
                        "name": plant.get("name"),
                        "ownerEmail": plant.get("ownerEmail")
                        or self._entry.data.get("username"),
                        "ownerId": owner_id,
                        "type": plant.get("type"),
                    },
                    "system": "information",
                },
                "template": "sipuser-DIY",
            }
        )

        if not isinstance(response, dict):
            raise HomeAssistantError("Legrand returned an invalid certificate response")
        certificate = _certificate_to_pem(response.get("cert"))
        _validate_certificate_key(certificate, private_key)
        return certificate, private_key_pem


def _certificate_to_pem(certificate_data: Any) -> str:
    if not isinstance(certificate_data, str) or not certificate_data:
        raise HomeAssistantError("Legrand certificate response did not contain a certificate")
    try:
        if "-----BEGIN CERTIFICATE-----" in certificate_data:
            certificate = x509.load_pem_x509_certificate(certificate_data.encode())
        else:
            certificate = x509.load_der_x509_certificate(base64.b64decode(certificate_data))
    except (ValueError, TypeError, UnsupportedAlgorithm) as err:
        raise HomeAssistantError("Legrand returned an invalid client certificate") from err
    return certificate.public_bytes(serialization.Encoding.PEM).decode()


def _sip_username(account: dict[str, Any], owner_id: str, client_id: str) -> str:
    user_oid = account.get("userOid")
    if isinstance(user_oid, str) and user_oid:
        return f"{user_oid}_{client_id}"
    username = account.get("username") or account.get("user")
    if isinstance(username, str) and username:
        return username
    return f"{owner_id}_{client_id}"


def _sip_username_from_uri(sip_uri: str) -> str:
    username, separator, _domain = sip_uri.removeprefix("sip:").partition("@")
    if not separator or not username:
        raise HomeAssistantError("Stored BTicino SIP URI is invalid")
    return username


def _extract_ca_certificates(data: Any) -> list[str]:
    certificates: dict[str, str] = {}
    scanned_strings = 0
    parsed_certificates = 0

    def visit(value: Any) -> None:
        nonlocal scanned_strings, parsed_certificates
        if isinstance(value, dict):
            for child in value.values():
                visit(child)
            return
        if isinstance(value, list):
            for child in value:
                visit(child)
            return
        if not isinstance(value, str):
            return

        scanned_strings += 1
        value = value.replace("\\r\\n", "\n").replace("\\n", "\n")
        pem_certificates = re.findall(
            r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
            value,
            flags=re.DOTALL,
        )
        try:
            if pem_certificates:
                parsed = [x509.load_pem_x509_certificate(cert.encode()) for cert in pem_certificates]
            else:
                der = base64.b64decode(re.sub(r"\s+", "", value), validate=True)
                parsed = [x509.load_der_x509_certificate(der)]
        except (ValueError, binascii.Error, UnsupportedAlgorithm):
            return

        parsed_certificates += len(parsed)
        for certificate in parsed:
            try:
                is_ca = certificate.extensions.get_extension_for_class(
                    x509.BasicConstraints
                ).value.ca
            except x509.ExtensionNotFound:
                continue
            if is_ca:
                fingerprint = certificate.fingerprint(hashes.SHA256()).hex()
                certificates[fingerprint] = certificate.public_bytes(
                    serialization.Encoding.PEM
                ).decode()

    visit(data)
    if not certificates:
        raise HomeAssistantError(
            "Legrand CA certificate response contained no valid CA certificates "
            f"(scanned strings: {scanned_strings}, parsed X.509: {parsed_certificates}; "
            f"response shape: {_describe_ca_response(data)})"
        )
    return list(certificates.values())


def _describe_ca_response(data: Any) -> str:
    def describe(value: Any, depth: int) -> str:
        if isinstance(value, dict):
            keys = list(value)[:6]
            children = ", ".join(
                f"{key}={describe(value[key], depth + 1)}"
                for key in keys
                if depth < 2
            )
            suffix = ", ..." if len(value) > len(keys) else ""
            return f"object(keys=[{', '.join(map(str, keys))}]{suffix}{'; ' + children if children else ''})"
        if isinstance(value, list):
            item_types = sorted({type(item).__name__ for item in value})
            return f"list(len={len(value)}, item_types={item_types})"
        if isinstance(value, str):
            return f"string(len={len(value)}, pem={'BEGIN CERTIFICATE' in value})"
        return type(value).__name__

    return describe(data, 0)[:500]


def _validate_certificate_key(certificate_pem: str, private_key: ec.EllipticCurvePrivateKey) -> None:
    certificate = x509.load_pem_x509_certificate(certificate_pem.encode())
    cert_public_key = certificate.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    private_public_key = private_key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    if cert_public_key != private_public_key:
        raise HomeAssistantError("Legrand client certificate does not match its private key")


def _stored_credentials_are_valid(certificate_pem: str, private_key_pem: str) -> bool:
    try:
        certificate = x509.load_pem_x509_certificate(certificate_pem.encode())
        private_key = serialization.load_pem_private_key(
            private_key_pem.encode(),
            password=None,
        )
        if not isinstance(private_key, ec.EllipticCurvePrivateKey):
            return False
        certificate_public_key = certificate.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        private_public_key = private_key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        if certificate_public_key != private_public_key:
            return False

        starts_at = getattr(certificate, "not_valid_before_utc", None)
        if starts_at is None:
            starts_at = certificate.not_valid_before.replace(tzinfo=timezone.utc)
        expires_at = getattr(certificate, "not_valid_after_utc", None)
        if expires_at is None:
            expires_at = certificate.not_valid_after.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, UnsupportedAlgorithm):
        return False
    now = datetime.now(timezone.utc)
    return starts_at <= now and expires_at > now + _CERT_RENEWAL_BUFFER


async def _async_send_open_command(
    module_id: str,
    credentials: _Credentials,
    ca_certificates: list[str],
) -> None:
    if "@" not in credentials.sip_uri:
        raise HomeAssistantError("Stored BTicino SIP URI is invalid")
    sip_domain = credentials.sip_uri.rsplit("@", 1)[-1]
    if not sip_domain:
        raise HomeAssistantError("Stored BTicino SIP URI is invalid")
    request_uri = f"sip:diy@{sip_domain}"
    payload = _build_open_payload(module_id)

    tls_context = ssl.create_default_context()
    tls_context.load_verify_locations(cadata="\n".join(ca_certificates))
    with tempfile.TemporaryDirectory(prefix="bticino-sip-") as directory:
        cert_path = Path(directory) / "client.pem"
        key_path = Path(directory) / "client.key"
        cert_path.write_text(credentials.certificate, encoding="ascii")
        key_path.write_text(credentials.private_key, encoding="ascii")
        tls_context.load_cert_chain(cert_path, key_path)

        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    SIP_SERVER,
                    SIP_PORT,
                    ssl=tls_context,
                    server_hostname=SIP_SERVER,
                ),
                timeout=_SIP_TIMEOUT,
            )
        except asyncio.TimeoutError as err:
            raise HomeAssistantError(
                f"Timed out connecting to SIP server {SIP_SERVER}:{SIP_PORT} "
                "during DNS/TCP/TLS handshake"
            ) from err
        try:
            local = writer.get_extra_info("sockname")
            local_host = local[0]
            local_host = f"[{local_host}]" if ":" in local_host else local_host
            local_port = local[1]
            call_id = secrets.token_hex(16)
            from_tag = secrets.token_hex(8)
            response = await _async_send_message(
                reader,
                writer,
                credentials,
                request_uri,
                sip_domain,
                payload,
                local_host,
                local_port,
                call_id,
                from_tag,
                1,
                "initial SIP MESSAGE",
            )
            if response["status"] == 407:
                challenge = response["headers"].get("proxy-authenticate")
                if not challenge:
                    raise HomeAssistantError("BTicino SIP service returned an invalid auth challenge")
                authorization = _build_digest_authorization(
                    challenge,
                    credentials.username,
                    credentials.password,
                    "MESSAGE",
                    request_uri,
                )
                response = await _async_send_message(
                    reader,
                    writer,
                    credentials,
                    request_uri,
                    sip_domain,
                    payload,
                    local_host,
                    local_port,
                    call_id,
                    from_tag,
                    2,
                    authorization,
                    "authenticated SIP MESSAGE",
                )

            if not 200 <= response["status"] < 300:
                reason = response.get("reason")
                reason_text = f" {reason}" if reason else ""
                raise HomeAssistantError(
                    f"BTicino SIP service rejected the open command "
                    f"(SIP {response['status']}{reason_text})"
                )
        finally:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=2)
            except (OSError, ssl.SSLError, asyncio.TimeoutError):
                pass


async def _async_send_message(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    credentials: _Credentials,
    request_uri: str,
    sip_domain: str,
    body: str,
    local_host: str,
    local_port: int,
    call_id: str,
    from_tag: str,
    cseq: int,
    authorization: str | None = None,
    response_stage: str = "SIP MESSAGE",
) -> dict[str, Any]:
    branch = f"z9hG4bK{secrets.token_hex(8)}"
    headers = [
        f"MESSAGE {request_uri} SIP/2.0",
        f"Via: SIP/2.0/TLS {local_host}:{local_port};branch={branch};rport",
        f"From: <sip:{credentials.username}@{sip_domain}>;tag={from_tag}",
        f"To: <{request_uri}>",
        f"CSeq: {cseq} MESSAGE",
        f"Call-ID: {call_id}",
        "Max-Forwards: 70",
        f"Route: <sip:{SIP_ROUTE_DOMAIN};transport=tls;lr>",
        "Supported: replaces, outbound, gruu, path",
        f"Date: {format_datetime(datetime.now(timezone.utc), usegmt=True)}",
        "Content-Type: text/plain",
        f"Content-Length: {len(body.encode('utf-8'))}",
        "User-Agent: Home Assistant BTicino v1",
    ]
    if authorization:
        headers.append(f"Proxy-Authorization: {authorization}")
    writer.write(("\r\n".join(headers) + "\r\n\r\n" + body).encode("utf-8"))
    await writer.drain()
    try:
        return await _async_read_response(reader)
    except asyncio.TimeoutError as err:
        raise HomeAssistantError(
            f"Timed out waiting for SIP server response to {response_stage}; "
            "TCP/TLS connected but SIP did not respond"
        ) from err
    except HomeAssistantError as err:
        raise HomeAssistantError(
            f"{err} while waiting for {response_stage}; TCP/TLS connected"
        ) from err


async def _async_read_response(reader: asyncio.StreamReader) -> dict[str, Any]:
    provisional_statuses: list[int] = []
    while True:
        try:
            header_bytes = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"),
                timeout=_SIP_TIMEOUT,
            )
        except asyncio.TimeoutError as err:
            provisional = (
                f" after provisional SIP response(s) {provisional_statuses}"
                if provisional_statuses
                else " without receiving SIP response headers"
            )
            raise HomeAssistantError(
                f"Timed out waiting for final SIP response{provisional}"
            ) from err
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError) as err:
            raise HomeAssistantError("BTicino SIP service closed an incomplete response") from err
        lines = header_bytes.decode("iso-8859-1").split("\r\n")
        status_match = re.fullmatch(r"SIP/2\.0\s+(\d{3})(?:\s+(.*))?", lines[0])
        if not status_match:
            raise HomeAssistantError("BTicino SIP service returned an invalid response")
        response_headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                response_headers[name.lower()] = value.strip()
        try:
            content_length = int(response_headers.get("content-length", "0"))
        except ValueError as err:
            raise HomeAssistantError("BTicino SIP service returned an invalid response length") from err
        if content_length < 0 or content_length > 1_000_000:
            raise HomeAssistantError("BTicino SIP service returned an invalid response length")
        if content_length:
            try:
                await asyncio.wait_for(reader.readexactly(content_length), timeout=_SIP_TIMEOUT)
            except asyncio.IncompleteReadError as err:
                raise HomeAssistantError("BTicino SIP service closed an incomplete response") from err
        status = int(status_match.group(1))
        if status >= 200:
            return {
                "status": status,
                "reason": (status_match.group(2) or "").strip()[:120],
                "headers": response_headers,
            }
        provisional_statuses.append(status)


def _build_digest_authorization(
    challenge: str,
    username: str,
    password: str,
    method: str,
    uri: str,
) -> str:
    if not challenge.lower().startswith("digest "):
        raise HomeAssistantError("BTicino SIP service returned an unsupported auth challenge")
    parameters = {
        key.lower(): quoted or token
        for key, quoted, token in re.findall(
            r'([A-Za-z][A-Za-z0-9_-]*)\s*=\s*(?:"([^"]*)"|([^,\s]+))',
            challenge[7:],
        )
    }
    realm = parameters.get("realm")
    nonce = parameters.get("nonce")
    if not realm or not nonce:
        raise HomeAssistantError("BTicino SIP service returned an incomplete auth challenge")
    algorithm = (parameters.get("algorithm") or "MD5").upper()
    if algorithm != "MD5":
        raise HomeAssistantError(
            f"BTicino SIP service requested unsupported digest authentication algorithm {algorithm}"
        )
    qop_options = parameters.get("qop", "")
    qop = "auth" if "auth" in {item.strip() for item in qop_options.split(",")} else ""
    if qop_options and not qop:
        raise HomeAssistantError("BTicino SIP service requested unsupported digest quality")

    ha1 = _md5_hex(f"{username}:{realm}:{password}".encode())
    ha2 = _md5_hex(f"{method}:{uri}".encode())
    nonce_count = "00000001"
    client_nonce = secrets.token_hex(8)
    if qop:
        response = _md5_hex(f"{ha1}:{nonce}:{nonce_count}:{client_nonce}:{qop}:{ha2}".encode())
    else:
        response = _md5_hex(f"{ha1}:{nonce}:{ha2}".encode())

    fields = [
        f'username="{_quote_digest(username)}"',
        f'realm="{_quote_digest(realm)}"',
        f'nonce="{_quote_digest(nonce)}"',
        f'uri="{_quote_digest(uri)}"',
        f'response="{response}"',
        "algorithm=MD5",
    ]
    if qop:
        fields.extend(
            [
                f"qop={qop}",
                f"nc={nonce_count}",
                f'cnonce="{client_nonce}"',
            ]
        )
    if "opaque" in parameters:
        fields.append(f'opaque="{_quote_digest(parameters["opaque"])}"')
    return "Digest " + ", ".join(fields)


def _quote_digest(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _md5_hex(value: bytes) -> str:
    return hashlib.md5(value, usedforsecurity=False).hexdigest()


def _build_open_payload(module_id: str) -> str:
    return json.dumps(
        {
            "id": str(secrets.randbelow(100_000_000)),
            "jsonrpc": "2.0",
            "method": "lock.setStatus",
            "params": [
                {
                    "receiver": {
                        "plant": {
                            "coal": {"id": module_id},
                            "id": None,
                        }
                    },
                    "status": "open",
                }
            ],
        },
        separators=(",", ":"),
    )
