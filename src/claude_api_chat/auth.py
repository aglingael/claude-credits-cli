"""Gestion d'une clé API dans le coffre de l'OS, sans fichier en clair."""

from __future__ import annotations

import getpass
import os
import sys

import keyring
from keyring.errors import KeyringError, PasswordDeleteError


SERVICE = "claude-api-chat"
ACCOUNT = "anthropic-api-key"


def source() -> tuple[str | None, str | None]:
    value = os.environ.get("ANTHROPIC_API_KEY")
    if value:
        return value, "variable d'environnement"
    try:
        value = keyring.get_password(SERVICE, ACCOUNT)
    except KeyringError:
        value = None
    return (value, "coffre du système") if value else (None, None)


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
              "Aucune clé API. Lance `claude-chat auth login` ou définis ANTHROPIC_API_KEY.")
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
        try:
            keyring.delete_password(SERVICE, ACCOUNT)
        except PasswordDeleteError:
            print("Aucune clé enregistrée dans le coffre du système.")
            return 0
        except KeyringError as error:
            print(f"Coffre système indisponible : {error}", file=sys.stderr)
            return 1
        print("Clé supprimée du coffre du système.")
        if os.environ.get("ANTHROPIC_API_KEY"):
            print("ANTHROPIC_API_KEY reste défini dans cet environnement.")
        return 0
    print("Usage : claude-chat auth [login|status|logout]", file=sys.stderr)
    return 2
