"""Store an API key in the OS keyring without writing a plaintext file."""

from __future__ import annotations

import getpass
import os
import sys
import webbrowser

import keyring
from keyring.errors import KeyringError, PasswordDeleteError


SERVICE = "claude-credits-cli"
LEGACY_SERVICE = "claude-api-chat"
ACCOUNT = "anthropic-api-key"
KEYS_URL = "https://platform.claude.com/settings/keys"
BILLING_URL = "https://platform.claude.com/settings/billing"


def prompt_key() -> str:
    """Guide users to Console if needed, then request the key securely."""
    print("Use an API key from the Claude Console organization linked to your credits.")
    print("  1. I already have an API key")
    print("  2. Open Claude Console to create an API key")
    try:
        choice = input("Choice [1]: ").strip()
    except EOFError:
        return ""
    if choice == "2":
        print(f"First, check your organization's credits: {BILLING_URL}")
        print(f"Then create a key in that organization: {KEYS_URL}")
        if not webbrowser.open(KEYS_URL):
            print("Could not open a browser; use the link above.")
    elif choice not in ("", "1"):
        print("Unknown choice; enter an existing API key.")
    return getpass.getpass("Anthropic API key (hidden input): ").strip()


def source() -> tuple[str | None, str | None]:
    value = os.environ.get("ANTHROPIC_API_KEY")
    if value:
        return value, "environment variable"
    for service in (SERVICE, LEGACY_SERVICE):
        try:
            value = keyring.get_password(service, ACCOUNT)
        except KeyringError:
            value = None
        if value:
            return value, "system keyring"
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
    print("No API key configured.")
    print("The full-screen interface will open after API key setup.")
    value = prompt_key()
    if not value:
        return False
    os.environ["ANTHROPIC_API_KEY"] = value
    try:
        keyring.set_password(SERVICE, ACCOUNT, value)
    except KeyringError:
        print("System keyring unavailable: the key will be used for this session only.")
    else:
        print("API key saved in the system keyring.")
    return True


def command(arguments: list[str]) -> int:
    action = arguments[0] if arguments else "status"
    if action in ("--help", "-h", "help"):
        print("Usage: claude-credits auth [login|status|logout]")
        print("  login   Save an API key in the system keyring")
        print("  status  Show the key source without revealing the key")
        print("  logout  Remove the key from the system keyring")
        return 0
    if action == "status":
        _, origin = source()
        print(f"API key available ({origin})." if origin else
              "No API key found. Run `claude-credits auth login` or set ANTHROPIC_API_KEY.")
        return 0
    if action == "login":
        value = prompt_key()
        if not value:
            print("Empty key; no changes made.", file=sys.stderr)
            return 1
        try:
            keyring.set_password(SERVICE, ACCOUNT, value)
        except KeyringError as error:
            print(f"System keyring unavailable: {error}. Use ANTHROPIC_API_KEY.", file=sys.stderr)
            return 1
        print("API key saved in the system keyring.")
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
                print(f"System keyring unavailable: {error}", file=sys.stderr)
                return 1
        print("API key removed from the system keyring." if deleted else
              "No API key stored in the system keyring.")
        if os.environ.get("ANTHROPIC_API_KEY"):
            print("ANTHROPIC_API_KEY is still set in this environment.")
        return 0
    print("Usage: claude-credits auth [login|status|logout]", file=sys.stderr)
    return 2
