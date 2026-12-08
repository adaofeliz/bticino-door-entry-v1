"""Provision a local SIP client and optionally send a real door-open command."""

from __future__ import annotations

import asyncio
import getpass
import os
import uuid
from types import SimpleNamespace
from urllib.parse import urlsplit

import aiohttp
from homeassistant.exceptions import HomeAssistantError

from custom_components.bticino_v1.api import ApiError, LegrandApiClientV1
from custom_components.bticino_v1.auth import AuthError, AuthHandler
from custom_components.bticino_v1.sip import (
    BticinoV1SipController,
    _Credentials,
    _async_send_open_command,
    _extract_ca_certificates,
    _sip_username,
)

_LOCAL_CLIENT_NAMESPACE = uuid.UUID("cc6d465a-feb4-461c-adbc-b00e4488b43f")


def _safe_auth_error(err: AuthError) -> str:
    message = str(err)
    if message.startswith("invalid_credentials:"):
        return "Legrand a refuse les identifiants (invalid_credentials)."
    if message in {"csrf_not_found", "transId_not_found", "tenant_not_found"}:
        return f"La page de connexion Legrand a change ({message})."
    if message.startswith("auth_code_not_found"):
        return "La connexion Legrand n'a pas renvoye le code OAuth attendu."
    return f"Erreur d'authentification ({type(err).__name__})."


def _choose_item(label: str, items: list[dict]) -> dict:
    if not items:
        raise HomeAssistantError(f"Aucun {label} trouvé dans cette installation")

    for index, item in enumerate(items, start=1):
        name = item.get("name") or label
        print(f"{index}. {name} - {item['id']}")

    while True:
        selection = input(f"Choisis le numéro du {label} : ").strip()
        try:
            return items[int(selection) - 1]
        except (ValueError, IndexError):
            print("Numéro invalide.")


async def _run(username: str, password: str) -> int:
    auth = AuthHandler(username, password)
    api = LegrandApiClientV1(auth)
    try:
        await auth.get_access_token()
        plants = await api.get_plants()
        plant = _choose_item("foyer", plants)
        modules = await api.get_modules(plant["id"])
        locks = [module for module in modules if module.get("device") == "lock"]
        lock = _choose_item("portail/serrure", locks)

        gateway_id = lock.get("gatewayId") or next(
            (
                module["id"]
                for module in modules
                if module.get("device") == "gateway"
            ),
            None,
        )
        if not gateway_id:
            raise HomeAssistantError("Aucune passerelle associée à cette serrure")

        ca_certificates = _extract_ca_certificates(await api.get_ca_certificates())
        plant_details = await api.get_plant(plant["id"])
        owner_id = plant_details.get("ownerId")
        if not isinstance(owner_id, str) or not owner_id:
            raise HomeAssistantError("Legrand n'a pas fourni l'identifiant du propriétaire")

        client_id = uuid.uuid5(
            _LOCAL_CLIENT_NAMESPACE,
            f"{username.casefold()}:{gateway_id}",
        ).hex
        accounts = await api.get_sip_accounts(gateway_id)
        account = next(
            (
                item
                for item in accounts
                if isinstance(item, dict) and item.get("clientId") == client_id
            ),
            {},
        )
        account_found = bool(account)
        sip_username = _sip_username(account, owner_id, client_id)
        sip_uri = account.get("sipUri") or (
            f"{sip_username}@{gateway_id}.bs.iotleg.com"
        )
        sip_password = account.get("sipPassword") or account.get("password")
        if not isinstance(sip_password, str) or not sip_password:
            account = await api.register_sip_account(
                gateway_id,
                client_id,
                "Home Assistant local SIP test",
                owner_id,
            )
            if not isinstance(account, dict):
                raise HomeAssistantError("Legrand a renvoyé un compte SIP invalide")
            if isinstance(account.get("sipAccount"), dict):
                account = account["sipAccount"]
            sip_username = _sip_username(account, owner_id, client_id)
            sip_uri = account.get("sipUri") or sip_uri
            sip_password = account.get("sipPassword") or account.get("password")
        if not isinstance(sip_password, str) or not sip_password:
            raise HomeAssistantError("Legrand n'a pas renvoyé le mot de passe SIP")

        certificate_controller = object.__new__(BticinoV1SipController)
        certificate_controller._api = api
        certificate_controller._plant_id = plant["id"]
        certificate_controller._entry = SimpleNamespace(data={"username": username})
        certificate, private_key = await certificate_controller._async_provision_certificate(
            gateway_id,
            {"client_id": client_id, "sip_uri": sip_uri},
        )
        credentials = _Credentials(
            sip_uri=sip_uri,
            username=sip_username,
            password=sip_password,
            certificate=certificate,
            private_key=private_key,
        )

        print(f"Provisionnement termine ; {len(ca_certificates)} CA valide(s) chargee(s).")
        print(f"Cible selectionnee : {lock.get('name') or 'Portail/serrure'} ({lock['id']}).")
        print(
            f"Compte SIP {'existant reutilise' if account_found else 'nouvellement cree'}; "
            f"champs recus: {', '.join(sorted(account)) or 'aucun'}; "
            f"nom SIP coherent avec l'URI: {sip_username == sip_uri.split('@', 1)[0]}."
        )
        confirmation = input(
            "Cette action peut ouvrir physiquement le portail. "
            "Tape OPEN pour envoyer la commande : "
        )
        if confirmation != "OPEN":
            print("Test annulé ; aucune commande d'ouverture envoyée.")
            return 2

        await _async_send_open_command(lock["id"], credentials, ca_certificates)
        print("Le service SIP a accepté la commande. Vérifie physiquement le portail.")
        return 0
    except AuthError as err:
        print(_safe_auth_error(err))
        return 1
    except ApiError as err:
        endpoint = urlsplit(err.endpoint).path if err.endpoint else "inconnu"
        print(f"Echec API HTTP {err.status} sur {endpoint}.")
        return 1
    except aiohttp.ClientError as err:
        print(f"Erreur reseau API ({type(err).__name__}): {err}")
        return 1
    except (OSError, asyncio.TimeoutError) as err:
        print(f"Erreur reseau SIP/TLS ({type(err).__name__}): {err}")
        return 1
    except HomeAssistantError as err:
        print(f"Test impossible : {err}")
        return 1
    finally:
        await api.close()
        await auth.close()


def main() -> int:
    username = os.environ.get("BTIcino_USER") or getpass.getpass(
        "Compte e-mail Legrand (saisie masquee) : "
    ).strip()
    password = os.environ.get("BTIcino_PASS") or getpass.getpass(
        "Mot de passe Legrand (saisie masquee) : "
    )
    if not username or not password:
        print("L'adresse e-mail et le mot de passe sont requis.")
        return 2
    return asyncio.run(_run(username, password))


if __name__ == "__main__":
    raise SystemExit(main())
