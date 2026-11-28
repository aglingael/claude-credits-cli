"""Run the Agent SDK's bundled Claude MCP manager.

Using Claude's native configuration keeps OAuth tokens in its credential store and
makes user-scoped servers available to the SDK in every project.
"""

from __future__ import annotations

import argparse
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


def command(argv: list[str]) -> int:
    """Pass every native MCP command through, including arbitrary add-json and OAuth."""
    if not BUNDLED_CLI.is_file():
        print("The Claude Agent SDK MCP manager is missing. Reinstall claude-credits-cli.", file=sys.stderr)
        return 1
    if argv[:1] == ["preset"]:
        parser = argparse.ArgumentParser(prog="claude-credits mcp preset")
        parser.add_argument("name", choices=tuple(PRESETS))
        args = parser.parse_args(argv[1:])
        argv = PRESETS[args.name]
        print(f"Adding {args.name} to your user MCP configuration.")
    elif argv[:1] == ["add"] and "--scope" not in argv and "-s" not in argv:
        argv = ["add", "--scope", "user", *argv[1:]]
    elif argv[:1] == ["add-json"] and "--scope" not in argv and "-s" not in argv:
        argv = ["add-json", "--scope", "user", *argv[1:]]
    try:
        return subprocess.call([str(BUNDLED_CLI), "mcp", *argv])
    except KeyboardInterrupt:
        return 130
    except OSError as error:
        print(f"Cannot start MCP manager: {error}", file=sys.stderr)
        return 1
