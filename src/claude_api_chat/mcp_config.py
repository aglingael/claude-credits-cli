"""Run the Agent SDK's bundled Claude MCP manager.

Using Claude's native configuration keeps OAuth tokens in its credential store and
makes user-scoped servers available to the SDK in every project.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import claude_agent_sdk


BUNDLED_CLI = Path(claude_agent_sdk.__file__).parent / "_bundled" / ("claude.exe" if os.name == "nt" else "claude")
PRESETS = {
    "railway": ["add", "--scope", "user", "railway", "--", "railway", "mcp"],
    "elevenlabs": ["add", "--scope", "user", "--transport", "http", "elevenlabs", "https://api.elevenlabs.io/v1/mcp"],
    "gmail": ["add", "--scope", "user", "--transport", "http", "gmail", "https://gmailmcp.googleapis.com/mcp/v1"],
}


def normalize(argv: list[str]) -> list[str]:
    """Make newly added servers available in every project by default."""
    if argv[:1] == ["preset"]:
        if len(argv) != 2 or argv[1] not in PRESETS:
            raise ValueError("Preset: railway, elevenlabs, or gmail.")
        return PRESETS[argv[1]]
    if argv[:1] in (["add"], ["add-json"]) and "--scope" not in argv and "-s" not in argv:
        return [argv[0], "--scope", "user", *argv[1:]]
    return argv


def capture(argv: list[str], cwd: Path | None = None) -> tuple[int, str]:
    """Run a non-interactive manager operation for the Textual interface."""
    if not BUNDLED_CLI.is_file():
        return 1, "The Claude Agent SDK MCP manager is missing."
    try:
        result = subprocess.run([str(BUNDLED_CLI), "mcp", *normalize(argv)],
                                cwd=cwd, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=30)
    except subprocess.TimeoutExpired:
        return 124, "MCP manager did not finish within 30 seconds."
    return result.returncode, result.stdout.strip()


def command(argv: list[str]) -> int:
    """Pass every native MCP command through, including arbitrary add-json and OAuth."""
    if not BUNDLED_CLI.is_file():
        print("The Claude Agent SDK MCP manager is missing. Reinstall claude-credits-cli.", file=sys.stderr)
        return 1
    try:
        return subprocess.call([str(BUNDLED_CLI), "mcp", *normalize(argv)])
    except KeyboardInterrupt:
        return 130
    except OSError as error:
        print(f"Cannot start MCP manager: {error}", file=sys.stderr)
        return 1
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
