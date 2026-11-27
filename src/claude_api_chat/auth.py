"""Gestion d'une clé API dans le coffre de l'OS, sans fichier en clair."""

from __future__ import annotations

import getpass
import os
import sys

import keyring
from keyring.errors import KeyringError, PasswordDeleteError


SERVICE = "claude-credits-cli"
LEGACY_SERVICE = "claude-api-chat"
ACCOUNT = "anthropic-api-key"


def source() -> tuple[str | None, str | None]:
    value = os.environ.get("ANTHROPIC_API_KEY")
    if value:
        return value, "variable d'environnement"
    for service in (SERVICE, LEGACY_SERVICE):
        try:
            value = keyring.get_password(service, ACCOUNT)
        except KeyringError:
            value = None
        if value:
            return value, "coffre du système"
    return None, None


def activate() -> bool:
    value, _ = source()
    if not value:
        return False
    os.environ["ANTHROPIC_API_KEY"] = value
    return True


def ensure_interactive() -> bool:
    if activate():
        return True
    if not sys.stdin.isatty():
        return False
    print("Aucune clé API configurée. Crée-en une dans https://platform.claude.com/settings/keys")
    value = getpass.getpass("Clé API Anthropic (saisie masquée) : ").strip()
    if not value:
        return False
    os.environ["ANTHROPIC_API_KEY"] = value
    try:
        keyring.set_password(SERVICE, ACCOUNT, value)
    except KeyringError:
        print("Coffre système indisponible : clé utilisée pour cette session seulement.")
    else:
        print("Clé enregistrée dans le coffre du système.")
    return True


def command(arguments: list[str]) -> int:
    action = arguments[0] if arguments else "status"
    if action == "status":
        _, origin = source()
        print(f"Clé API disponible ({origin})." if origin else
              "Aucune clé API. Lance `claude-credits auth login` ou définis ANTHROPIC_API_KEY.")
        return 0
    if action == "login":
        value = getpass.getpass("Clé API Anthropic (saisie masquée) : ").strip()
        if not value:
            print("Clé vide ; aucune modification.", file=sys.stderr)
            return 1
        try:
            keyring.set_password(SERVICE, ACCOUNT, value)
        except KeyringError as error:
            print(f"Coffre système indisponible : {error}. Utilise ANTHROPIC_API_KEY.", file=sys.stderr)
            return 1
        print("Clé enregistrée dans le coffre du système.")
        return 0
    if action == "logout":
        deleted = False
        for service in (SERVICE, LEGACY_SERVICE):
            try:
                keyring.delete_password(service, ACCOUNT)
                deleted = True
            except PasswordDeleteError:
                pass
            except KeyringError as error:
                print(f"Coffre système indisponible : {error}", file=sys.stderr)
                return 1
        print("Clé supprimée du coffre du système." if deleted else
              "Aucune clé enregistrée dans le coffre du système.")
        if os.environ.get("ANTHROPIC_API_KEY"):
            print("ANTHROPIC_API_KEY reste défini dans cet environnement.")
        return 0
    print("Usage : claude-credits auth [login|status|logout]", file=sys.stderr)
    return 2
