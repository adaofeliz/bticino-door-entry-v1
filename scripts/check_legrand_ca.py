"""Check Legrand CA API authentication and certificate response locally."""

from __future__ import annotations

import asyncio
import getpass
import os
from urllib.parse import urlsplit

import aiohttp
from homeassistant.exceptions import HomeAssistantError

from custom_components.bticino_v1.api import ApiError, LegrandApiClientV1
from custom_components.bticino_v1.auth import AuthError, AuthHandler
from custom_components.bticino_v1.sip import _extract_ca_certificates


def _safe_auth_error(err: AuthError) -> str:
    message = str(err)
    if message.startswith("invalid_credentials:"):
        return "Legrand a refuse les identifiants (invalid_credentials)."
    if message in {"csrf_not_found", "transId_not_found", "tenant_not_found"}:
        return f"La page de connexion Legrand a change ({message})."
    if message.startswith("auth_code_not_found"):
        return "La connexion Legrand n'a pas renvoye le code OAuth attendu."
    return f"Erreur d'authentification ({type(err).__name__})."


async def _check(username: str, password: str) -> int:
    auth = AuthHandler(username, password)
    api = LegrandApiClientV1(auth)
    try:
        await auth.get_access_token()
        response = await api.get_ca_certificates()
        certificates = _extract_ca_certificates(response)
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
    except HomeAssistantError as err:
        print(f"Reponse CA non exploitable : {err}")
        return 1
    finally:
        await api.close()
        await auth.close()

    print(f"Authentification reussie ; {len(certificates)} certificat(s) CA valide(s) recu(s).")
    return 0


def main() -> int:
    username = os.environ.get("BTIcino_USER") or getpass.getpass(
        "Compte e-mail Legrand (saisie masquée) : "
    ).strip()
    password = os.environ.get("BTIcino_PASS") or getpass.getpass(
        "Mot de passe Legrand (saisie masquée) : "
    )
    if not username or not password:
        print("L'adresse e-mail et le mot de passe sont requis.")
        return 2
    return asyncio.run(_check(username, password))


if __name__ == "__main__":
    raise SystemExit(main())
