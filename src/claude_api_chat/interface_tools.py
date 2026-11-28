"""Presentation tools Claude can call in the full-screen interface."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from claude_agent_sdk import create_sdk_mcp_server, tool


PANELS = ("files", "tasks", "sessions", "connectors", "skills", "terminal",
          "actions", "permissions", "session_details")


def server(cwd: Path, emit: Callable[[dict], None]):
    """Tell the TUI what to display without waiting for its panels to close."""

    @tool("show_file", "Open a local file in the user's Claude Credits file explorer while you keep working. "
          "Use this when the user asks to see a file or when showing the completed result would help.",
          {"path": str})
    async def show_file(args):
        path = Path(args["path"]).expanduser()
        if not path.is_absolute():
            path = cwd / path
        path = path.resolve()
        if not path.is_file():
            return {"content": [{"type": "text", "text": f"File not found: {path}"}],
                    "is_error": True}
        emit({"type": "ui_action", "action": "show_file", "path": str(path)})
        return {"content": [{"type": "text", "text":
                f"The file explorer is opening {path.name}. You can continue working."}]}

    @tool("show_panel", "Open a Claude Credits interface panel for the user while you keep working. "
          "Use this only when the panel helps present your work. Terminal commands are shown for "
          "the user to review and are never executed by this tool.",
          {"type": "object", "properties": {
              "panel": {"type": "string", "enum": list(PANELS)},
              "command": {"type": "string", "description": "Optional command to show in the terminal panel."},
              "scope": {"type": "string", "enum": ["all", "project", "worktrees"],
                        "description": "Optional scope for the sessions panel."},
          }, "required": ["panel"]})
    async def show_panel(args):
        action = args["panel"]
        if action not in PANELS:
            return {"content": [{"type": "text", "text": "Unknown panel"}], "is_error": True}
        emit({"type": "ui_action", "action": "show_panel", "panel": action,
              "command": args.get("command", ""), "scope": args.get("scope", "all")})
        return {"content": [{"type": "text", "text":
                f"The {action} panel is opening. You can continue working."}]}

    return create_sdk_mcp_server("interface", tools=[show_file, show_panel])
