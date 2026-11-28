#!/usr/bin/env python3
"""Full-screen Textual interface for Claude Credits CLI."""

from __future__ import annotations

from collections import deque
import argparse
import base64
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import threading
import time
from uuid import uuid4
from urllib.parse import unquote, urlsplit

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.theme import Theme
from textual.widgets import (Button, Collapsible, DataTable, Header, Input, Label, Link, Markdown,
                             OptionList, Static, TextArea)
from textual.widgets.option_list import Option
from textual.widgets._markdown import MarkdownFence
from platformdirs import user_data_path
from rich.text import Text

from claude_agent_sdk import (fork_session, get_session_info, list_sessions,
                              rename_session, tag_session)

from . import core
from .auth import BILLING_URL
from .workspace_views import (FINISHED_TASK_STATES, FilePanel, TaskPanel, WorkspaceSidebar,
                              load_saved_tasks, save_task_cache, task_kind)
from .integration_views import McpPanel, SkillsPanel, TerminalPanel
from .transcript import (ToolLine, history_items, rewind_points, todo_lines, tool_details, tool_label,
                         tool_name)
from .transcript import result_summary as transcript_summary


IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".webp": "image/webp"}
# The API accepts images up to 5 MB once base64-encoded (4/3 of the file size).
MAX_IMAGE_BYTES = 3_750_000
IMAGE_PLACEHOLDER = re.compile(r"\[Image #(\d+)\]")
IMAGE_DIR = user_data_path("claude-credits-cli") / "images"
EFFORT_HELP = {"low": "Fastest answers, minimal thinking", "medium": "Balanced speed and depth",
               "high": "Deep reasoning", "xhigh": "Extended reasoning depth",
               "max": "Maximum reasoning, slowest"}
# Commands whose arguments have suggestions: the menu stays open after them.
VALUE_COMMANDS = ("/model", "/effort", "/mode", "/awake", "/auth", "/resume", "/fork", "/cwd",
                  "/mcp", "/skills", "/output-style")
STYLE_HELP = {"default": "Claude Code's standard replies", "Explanatory": "Explains its choices as it works",
              "Learning": "Teaches and leaves small tasks for you", "Concise": "Short, to-the-point replies",
              "Proactive": "Takes initiative on next steps"}
MCP_SUBCOMMANDS = (("list", "Show connectors and their status"), ("add", "Add a server"),
                   ("add-json", "Add a server from JSON"), ("remove", "Remove a server"),
                   ("login", "Authenticate a server"), ("logout", "Sign out of a server"),
                   ("reconnect", "Reconnect a server"), ("enable", "Enable a server"),
                   ("disable", "Disable a server"), ("tools", "Describe a server's tools"),
                   ("get", "Show a server's configuration"))
SPINNER = "·✢✳✶✻✽✻✶✳✢"
MODE_BADGES = {"acceptEdits": "⏵⏵ accept edits on", "plan": "⏸ plan mode on",
               "auto": "⏵⏵ auto mode on", "dontAsk": "⏵⏵ don't ask mode on",
               "bypassPermissions": "⏵⏵ bypass permissions on"}


@dataclass
class BackgroundRun:
    """A Claude process that keeps working while another session is shown."""

    process: subprocess.Popen
    session_id: str | None
    title: str
    cwd: Path
    model: str | None
    effort: str | None
    permission_mode: str
    busy: bool
    started_at: float
    previous_process_total: float | None
    has_results: bool
    resumed: bool
    tasks: dict
    active_model: str | None
    queued: list = field(default_factory=list)
    todos: list = field(default_factory=list)
    output_style: str | None = None
    restart_after_turn: bool = False


def apply_task_event(tasks: dict, event: dict) -> bool:
    """Record a background task or agent event; return whether one changed."""
    task_id = event.get("task_id")
    if not task_id:
        return False
    kind = event.get("type")
    task = tasks.setdefault(task_id, {"task_id": task_id})
    now = time.time()
    if kind == "task_started":
        task["started_at"] = now
        task.pop("finished_at", None)
        task["status"] = "running"
    else:
        task.setdefault("started_at", now)
    task.update({key: value for key, value in event.items()
                 if key not in {"type", "task_id", "patch"} and value is not None})
    task.update(event.get("patch") or {})
    task["updated_at"] = now
    if kind == "task_notification":
        task["status"] = event.get("status", "completed")
    if task.get("status") in FINISHED_TASK_STATES:
        task.setdefault("finished_at", now)
    return True


def turn_cost(previous_total: float | None, cost: float, resumed: bool) -> float | None:
    """Cost of the latest turn from the process's cumulative total."""
    if previous_total is None:
        # A resumed session without recorded costs has no reliable baseline.
        return None if resumed else cost
    return cost - previous_total if cost >= previous_total else None


def format_tokens(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    return f"{count / 1000:.1f}k" if count >= 1000 else str(count)


def process_alive(process) -> bool:
    poll = getattr(process, "poll", None)
    return poll is not None and poll() is None


def shell_command(code: str) -> str:
    """Remove common terminal prompt markers from pasted command snippets."""
    return "\n".join(re.sub(r"^\s*(?:\$|❯)\s+", "", line)
                     for line in code.strip().splitlines())


class ActionFence(MarkdownFence):
    """Code block with copy and optional shell run controls."""

    DEFAULT_CSS = """
    ActionFence { border: solid #4b403a; background: #1e1d1b; margin: 1 0; }
    ActionFence .code-actions { height: 3; background: #302a26; }
    ActionFence .code-language { width: 1fr; min-width: 0; }
    ActionFence .code-actions Button { min-width: 9; margin-right: 1; }
    ActionFence #code-content { padding: 1 2; }
    """

    def compose(self) -> ComposeResult:
        language = (self.lexer or "text").strip().lower()
        shell = language in {"text", "bash", "sh", "zsh", "shell", "console",
                             "terminal", "powershell", "pwsh", "cmd"}
        with Horizontal(classes="code-actions"):
            yield Static(language.upper(), classes="code-language")
            yield Button("Copy", id="code-copy")
            if shell:
                yield Button("Run", id="code-run")
        yield Label(self._highlighted_code, id="code-content", expand=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "code-copy":
            self.app.copy_selected(self.code)
            self.app.notify("Code copied")
        elif event.button.id == "code-run":
            self.app.open_terminal(shell_command(self.code), auto_run=True)
        event.stop()


class CopyButton(Button):
    """Copies one reply; shown under each of Claude's answers."""

    def __init__(self, text: str) -> None:
        super().__init__("⧉ Copy", classes="copy-reply", tooltip="Copy this answer")
        self.text = text


class ChatMarkdown(Markdown):
    BLOCKS = {**Markdown.BLOCKS, "fence": ActionFence, "code_block": ActionFence}

    def set_text(self, text: str) -> None:
        """Show text, even while mounting: Markdown's mount would overwrite an update."""
        if not self.is_mounted and getattr(self, "_initial_markdown", None) is not None:
            self._initial_markdown = text
            self._markdown = text  # Keep .source current until the mount renders it.
        else:
            self.update(text)


def local_link_path(href: str, cwd: Path) -> Path | None:
    """Resolve a Markdown link to an existing local file, if it names one."""
    if href.rsplit(":", 1)[-1].isdigit() and "://" not in href:
        href = href.rsplit(":", 1)[0]
    parsed = urlsplit(href)
    if parsed.scheme == "file":
        if parsed.netloc not in ("", "localhost"):
            return None
        name = unquote(parsed.path)
        if os.name == "nt" and len(name) > 3 and name[0] == "/" and name[2:4] == ":/":
            name = name[1:]
    elif parsed.scheme and not (os.name == "nt" and len(parsed.scheme) == 1):
        return None
    else:
        name = unquote(parsed.path)
    candidate = Path(name).expanduser()
    if not candidate.is_absolute():
        candidate = cwd / candidate
    return candidate.resolve() if candidate.is_file() else None


def pasted_image_paths(text: str) -> list[Path]:
    """Return image files when a paste consists only of their paths.

    Terminals paste dropped files as shell-escaped or quoted paths, sometimes
    as file:// URLs. Any other text is left to the normal paste.
    """
    text = text.strip()
    if not text or "\n" in text or len(text) > 4096:
        return []
    try:
        tokens = shlex.split(text, posix=os.name != "nt")
    except ValueError:
        return []
    paths = []
    for token in tokens:
        token = token.strip("'\"")
        if token.startswith("file://"):
            token = unquote(urlsplit(token).path)
            if os.name == "nt" and re.match(r"^/[A-Za-z]:", token):
                token = token[1:]  # file:///C:/… names a drive path.
        path = Path(token).expanduser()
        if path.suffix.lower() not in IMAGE_TYPES or not path.is_file():
            return []
        paths.append(path.resolve())
    return paths


def image_block(path: Path) -> dict:
    """Read an image as an API content block, shrinking it on macOS if needed."""
    data = path.read_bytes()
    media_type = IMAGE_TYPES[path.suffix.lower()]
    if len(data) > MAX_IMAGE_BYTES and shutil.which("sips"):
        smaller = IMAGE_DIR / f"{uuid4().hex}.jpg"
        IMAGE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            for size in (2048, 1568, 1024):
                subprocess.run(["sips", "-Z", str(size), "-s", "format", "jpeg", str(path),
                                "--out", str(smaller)], check=True, timeout=30,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                data, media_type = smaller.read_bytes(), "image/jpeg"
                if len(data) <= MAX_IMAGE_BYTES:
                    break
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            smaller.unlink(missing_ok=True)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(f"{path.name} is larger than {MAX_IMAGE_BYTES // 1_000_000} MB")
    return {"type": "image", "source": {"type": "base64", "media_type": media_type,
                                        "data": base64.b64encode(data).decode("ascii")}}


class Composer(TextArea):
    """Enter sends; Shift+Enter (or Ctrl+O) inserts a newline."""

    BINDINGS = [
        Binding("shift+tab", "cycle_mode", "Cycle permission mode", show=False),
        Binding("alt+c,ctrl+shift+c,f8", "copy", "Copy selected prompt", show=False),
        Binding("ctrl+shift+a", "select_all", "Select entire prompt", show=False),
    ]

    last_escape = 0.0

    class Submitted(Message):
        pass

    class Previous(Message):
        pass

    class Next(Message):
        pass

    def _on_paste(self, event: events.Paste) -> None:
        # Dropping a file on most terminals pastes its path: attach images.
        paths = pasted_image_paths(event.text)
        if paths:
            for path in paths:
                self.app.attach_image(path)
            event.prevent_default()
            event.stop()

    def action_cycle_mode(self) -> None:
        self.app.cycle_permission_mode()

    def action_paste(self) -> None:
        # Ctrl+V: the terminal itself cannot paste a clipboard image as text.
        if not self.app.paste_clipboard_image():
            super().action_paste()

    def _on_key(self, event: events.Key) -> None:
        if event.character == "?" and not self.text:
            self.app.push_screen(HelpScreen())  # As in Claude Code: ? shows shortcuts.
            event.prevent_default()
            event.stop()
        elif self.app.slash_visible and event.key in ("up", "down", "tab", "enter", "escape"):
            if event.key == "up":
                self.app.move_slash(-1)
            elif event.key == "down":
                self.app.move_slash(1)
            elif event.key == "escape":
                self.app.hide_slash()
            elif event.key == "enter" and self.app.highlighted_slash() == self.text.strip():
                # Fully typed already: nothing to complete, so send it.
                self.app.hide_slash()
                self.post_message(self.Submitted())
            else:
                self.app.choose_slash()
            event.prevent_default()
            event.stop()
        elif event.key == "enter":
            self.post_message(self.Submitted())
            event.prevent_default()
            event.stop()
        elif event.key == "escape" and self.app.busy:
            self.app.escape_interrupt()  # As in Claude Code: Esc interrupts.
            event.prevent_default()
            event.stop()
        elif event.key == "escape":
            # As in Claude Code: Esc twice opens the rewind picker.
            now = time.monotonic()
            if now - self.last_escape < 0.8:
                self.last_escape = 0.0
                self.app.action_rewind()
            else:
                self.last_escape = now
            event.prevent_default()
            event.stop()
        elif event.key in ("shift+enter", "ctrl+o", "alt+enter"):
            self.insert("\n")
            event.prevent_default()
            event.stop()
        elif event.key == "up" and "\n" not in self.text:
            self.post_message(self.Previous())
            event.prevent_default()
            event.stop()
        elif event.key == "down" and self.app.history_index is not None:
            self.post_message(self.Next())
            event.prevent_default()
            event.stop()

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if self.selected_text:
            self.app.copy_selected(self.selected_text)

    def action_copy(self) -> None:
        if self.selected_text:
            self.app.copy_selected(self.selected_text)


class ConversationScroll(VerticalScroll):
    """Follow incoming messages until the reader scrolls away from the bottom."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.follow_tail = True

    def on_mount(self) -> None:
        # Markdown may finish layout after the first refresh. Keep catching up
        # while following, even if no further stream event arrives.
        self.set_interval(0.1, self._keep_tail)

    def _keep_tail(self) -> None:
        if self.follow_tail and self.scroll_y < self.max_scroll_y:
            self.scroll_end(animate=False, immediate=True, x_axis=False)

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if new_value < old_value and new_value < self.max_scroll_y:
            self.follow_tail = False
        elif round(new_value) >= self.max_scroll_y:
            self.follow_tail = True
            self.unseen = False

    unseen = False  # New output arrived while the reader was scrolled up.

    def watch_virtual_size(self, old_size, new_size) -> None:
        if new_size.height > old_size.height:
            if not self.follow_tail:
                self.unseen = True
            self.follow_end()

    def follow_end(self) -> None:
        if self.follow_tail:
            self.call_after_refresh(self._scroll_if_following)

    def _scroll_if_following(self) -> None:
        if self.follow_tail:
            self.scroll_end(animate=False, immediate=True, x_axis=False)

    def reset_follow(self) -> None:
        self.follow_tail = True
        self.unseen = False
        self.call_after_refresh(self._resume_at_end)

    def _resume_at_end(self) -> None:
        self.follow_tail = True
        self._scroll_if_following()

    def on_resize(self, event: events.Resize) -> None:
        self.follow_end()


def history(session_id: str, limit: int = 500) -> list[tuple[str, str]]:
    path = core.session_file(session_id)
    if not path:
        return []
    messages: deque[tuple[str, str]] = deque(maxlen=limit)
    seen: set[str] = set()
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                role = item.get("type")
                if role not in ("user", "assistant") or item.get("isSidechain"):
                    continue
                message = item.get("message") or {}
                message_id = message.get("id") if role == "assistant" else None
                content = message.get("content", [])
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    text = "\n".join(block.get("text", "") for block in content
                                     if isinstance(block, dict) and block.get("type") == "text")
                else:
                    text = ""
                if (text.strip() and not text.lstrip().startswith(
                        ("<local-command", "<task-notification>", "<system-reminder>",
                         "<command-name>"))):
                    if message_id:
                        if message_id in seen:
                            continue
                        seen.add(message_id)
                    if role == "assistant" and messages and messages[-1][0] == "assistant":
                        _, previous = messages.pop()
                        messages.append((role, previous + "\n\n" + text))
                    else:
                        messages.append((role, text))
    except OSError:
        return []
    return list(messages)


def middle_ellipsis(value: str, width: int) -> str:
    if len(value) <= width:
        return value
    if width < 5:
        return value[:width]
    left = (width - 1) // 2
    return value[:left] + "…" + value[-(width - left - 1):]


class ActionHub(ModalScreen[str | None]):
    """Every important action, grouped by purpose, with its shortcut."""

    CSS = """
    ActionHub { align: center middle; background: #10100fcc; }
    #action-card { width: 86%; max-width: 116; height: 86%; max-height: 40;
                   border: round #d97757; background: #242320; padding: 1 2; }
    #action-title { height: 1; color: #f4eee8; text-style: bold; }
    #action-search { height: 1; margin: 1 0; padding: 0 1; border: none;
                     background: #34312e; color: #f4eee8; }
    #action-search:focus { background: #3d3834; }
    #action-list { height: 1fr; background: #242320; border: none; scrollbar-size: 1 0; }
    #action-list:focus { border: none; }
    #action-list > .option-list--option-highlighted {
        background: #704b3e; color: #fff4eb; text-style: bold;
    }
    #action-list > .option-list--option-disabled { color: #d9a28c; text-style: bold; }
    #action-footer { height: 1; color: #a99e96; }
    """
    # (action, category, title, description, shortcut)
    ACTIONS = (
        ("new", "Conversation", "New conversation", "Start fresh in this project", "/new"),
        ("new-elsewhere", "Conversation", "New in another project", "Choose the directory Claude works in", "/cwd"),
        ("rewind", "Conversation", "Rewind", "Go back to an earlier message, optionally undoing edits", "Esc Esc"),
        ("fork-current", "Conversation", "Fork", "Branch this conversation and continue in the fork", "/fork"),
        ("copy", "Conversation", "Copy last answer", "Copy Claude's most recent answer", "/copy"),
        ("export", "Conversation", "Export", "Save the conversation as Markdown and copy it", "/export"),
        ("context", "Conversation", "Context usage", "See what fills the context window", "/context"),
        ("compact", "Conversation", "Compact", "Summarize the conversation to free context", "/compact"),
        ("sessions-all", "Sessions", "Browse all projects", "Search and resume any saved session", "F2"),
        ("sessions-project", "Sessions", "Current project", "Search this project and its worktrees", ""),
        ("sessions-worktrees", "Sessions", "Worktrees", "Search sessions in worktrees", "/worktrees"),
        ("session-current", "Sessions", "Current status", "Title, branch, directory, ID, and cost", "/session"),
        ("session-inspect", "Sessions", "Inspect another", "View any session's details", ""),
        ("fork-choose", "Sessions", "Fork another", "Choose a saved session to branch", ""),
        ("rename", "Sessions", "Rename", "Give this conversation a useful title", ""),
        ("tag", "Sessions", "Tag", "Organize this conversation with a label", ""),
        ("untag", "Sessions", "Remove tag", "Clear this conversation's label", ""),
        ("copy-id", "Sessions", "Copy ID", "Copy the session identifier", ""),
        ("model", "Settings", "Model", "Choose the Claude model", "/model"),
        ("effort", "Settings", "Reasoning effort", "Choose how deeply Claude thinks", "/effort"),
        ("mode", "Settings", "Permissions", "Ask, accept edits, plan, or allow all", "Shift+Tab"),
        ("cwd", "Settings", "Working directory", "Change the project with /cwd", "/cwd"),
        ("output-style", "Settings", "Output style", "How Claude writes: explanatory, concise…", "/output-style"),
        ("awake", "Settings", "Keep awake", "Toggle idle-sleep prevention during work", "/awake"),
        ("tasks", "Workspace", "Tasks and plan", "Claude's plan, background tasks and agents", "F3"),
        ("files", "Workspace", "Files", "Browse and preview project files", "F4"),
        ("terminal", "Workspace", "Terminal", "Run commands in an integrated terminal", "/terminal"),
        ("mcp", "Workspace", "Connectors (MCP)", "Connection status and available tools", "/mcp"),
        ("skills", "Workspace", "Skills", "Browse, install, and remove skills", "/skills"),
        ("slash", "Workspace", "All commands", "Browse Claude and local slash commands", "/"),
        ("refresh-commands", "Workspace", "Reload Claude", "Reload commands, connectors, and skills", ""),
        ("cost", "Credits", "Spending", "Tracked spending and balance estimate", "/cost"),
        ("billing", "Credits", "Open Console", "Check actual credits in Claude Console", ""),
        ("auth-status", "Credits", "API key status", "Where the API key comes from", "/auth"),
        ("auth-login", "Credits", "Set API key", "Save or replace the API key", ""),
        ("auth-logout", "Credits", "Remove saved key", "Remove the key from the system keyring", ""),
        ("help", "Help", "Keyboard shortcuts", "Every shortcut and prompt prefix", "?"),
        ("docs", "Help", "Documentation", "Setup and usage guidance", ""),
    )

    def compose(self) -> ComposeResult:
        with Vertical(id="action-card"):
            yield Label("Actions", id="action-title")
            yield Input(placeholder="⌕  Type to search actions…", id="action-search")
            yield OptionList(id="action-list")
            yield Static(id="action-footer")

    def on_mount(self) -> None:
        self.matches = list(self.ACTIONS)
        self.refresh_options("")
        self.query_one("#action-search", Input).focus()

    def refresh_options(self, query: str) -> None:
        needle = query.casefold()
        self.matches = [item for item in self.ACTIONS
                        if needle in f"{item[1]} · {item[2]} {item[3]} {item[4]}".casefold()]
        options = self.query_one("#action-list", OptionList)
        options.clear_options()
        category = None
        for key, group, title, description, shortcut in self.matches:
            if group != category:
                category = group
                options.add_option(Option(Text(group.upper(), style="bold #d9a28c"), disabled=True))
            room = max(10, min(116, int(self.app.size.width * 0.86)) - 6 - 2 - 25 - 11 - 2)
            row = Text.assemble(("  " + title.ljust(25), "#f4eee8"), (shortcut.ljust(11), "#d9a28c"),
                                (description if len(description) <= room else description[:room - 1] + "…",
                                 "#a99e96"))
            options.add_option(Option(row, id=key))
        first = next((index for index in range(options.option_count)
                      if not options.get_option_at_index(index).disabled), None)
        options.highlighted = first
        self.query_one("#action-footer", Static).update(
            f"{len(self.matches)} actions  ·  ↑↓ select  ·  Enter open  ·  Esc close")

    def selected_action(self) -> str | None:
        options = self.query_one("#action-list", OptionList)
        if options.highlighted is None:
            return None
        return options.get_option_at_index(options.highlighted).id

    def on_input_changed(self, event: Input.Changed) -> None:
        self.refresh_options(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        action = self.selected_action()
        if action:
            self.dismiss(action)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option.id:
            self.dismiss(event.option.id)

    def on_key(self, event: events.Key) -> None:
        if self.focused and self.focused.id == "action-search" and event.key in ("up", "down", "pageup", "pagedown"):
            options = self.query_one("#action-list", OptionList)
            action = {"up": "cursor_up", "down": "cursor_down", "pageup": "page_up", "pagedown": "page_down"}
            getattr(options, "action_" + action[event.key])()
            event.stop()

    def key_escape(self) -> None:
        self.dismiss(None)


class StartupResumeCard(Vertical):
    def __init__(self, session) -> None:
        super().__init__(id="startup-resume")
        self.session = session

    def compose(self) -> ComposeResult:
        title = " ".join((getattr(self.session, "custom_title", None)
                          or self.session.summary or "Untitled session").split())
        yield Static("CONTINUE WHERE YOU LEFT OFF", classes="startup-resume-heading")
        yield Static(title[:100], classes="startup-resume-title")
        yield Static(middle_ellipsis(self.session.cwd or "Unknown project", 82),
                     classes="startup-resume-path")
        with Horizontal(classes="startup-resume-actions"):
            yield Button("↶ Resume last", id="startup-resume-button", variant="primary")
            yield Button("Browse sessions", id="startup-browse-button")
        yield Static("Or type below to start a new conversation.",
                     classes="startup-resume-hint")


class SessionPicker(ModalScreen[str | None]):
    CSS = """
    SessionPicker { align: center middle; background: #10100fcc; }
    #picker { width: 90%; max-width: 140; height: 92%; max-height: 43;
              border: round #d97757; background: #242320; padding: 1 2; }
    #picker-title { height: 1; color: #f4eee8; text-style: bold; }
    #picker-subtitle { height: 1; color: #a9a09a; }
    #scope-row { height: 3; }
    #scope-row Button { width: auto; min-width: 16; height: 3; margin-right: 1;
                        border: none; background: #34312e; color: #bcb1a9; }
    #scope-row Button.active { background: #704b3e; color: #fff4eb; text-style: bold; }
    #filter { height: 2; margin-top: 1; padding: 0 1;
              border: none; border-bottom: solid #6b4c40;
              background: #34312e; color: #f4eee8; }
    #filter:focus { border-bottom: solid #d97757; background: #3d3834; }
    #session-list { height: 1fr; background: #242320; scrollbar-size: 1 0; }
    #session-list > .datatable--header { background: #302d2a; color: #b7aaa1; text-style: bold; }
    #session-list > .datatable--cursor { background: #704b3e; color: #fff4eb; text-style: bold; }
    #session-list > .datatable--even-row { background: #292724; }
    #session-list > .datatable--odd-row { background: #242320; }
    #session-preview { height: 3; padding: 0 1;
                       background: #302d2a; color: #d6cbc3; overflow: hidden; }
    #picker-footer { height: 1; color: #a99e96; }
    """

    def __init__(self, scope: str = "all", purpose: str = "resume", query: str = "") -> None:
        super().__init__()
        self.scope = scope
        self.purpose = purpose
        self.initial_query = query

    def compose(self) -> ComposeResult:
        with Vertical(id="picker"):
            yield Label("Find a session", id="picker-title")
            yield Static(f"{self.purpose.title()} · Search by title, project, branch, worktree, or ID",
                         id="picker-subtitle")
            with Horizontal(id="scope-row"):
                yield Button("All projects", id="scope-all")
                yield Button("This project", id="scope-project")
                yield Button("Worktrees", id="scope-worktrees")
            yield Input(value=self.initial_query, placeholder="⌕  Search sessions…", id="filter")
            yield DataTable(id="session-list", cursor_type="row", zebra_stripes=True,
                            show_row_labels=False, cell_padding=1,
                            cursor_foreground_priority="css", cursor_background_priority="css")
            yield Static(id="session-preview")
            yield Static(id="picker-footer")

    def on_mount(self) -> None:
        self.all_sessions = list_sessions(include_worktrees=True)
        self.project_sessions = list_sessions(directory=str(self.app.state.cwd), include_worktrees=True)
        self.update_scope_label()
        self.setup_columns()
        self.refresh_options(self.initial_query)
        self.query_one("#filter", Input).focus()

    def update_scope_label(self) -> None:
        for scope in ("all", "project", "worktrees"):
            self.query_one(f"#scope-{scope}", Button).set_class(scope == self.scope, "active")

    def setup_columns(self) -> None:
        table = self.query_one("#session-list", DataTable)
        available = min(140, max(48, int(self.app.size.width * .9))) - 16
        location_width = max(20, int((available - 14) * .34))
        title_width = max(20, available - 14 - location_width)
        self.title_width = title_width
        self.location_width = location_width
        table.add_column("UPDATED", width=12)
        table.add_column("SESSION", width=title_width)
        table.add_column("PROJECT / WORKTREE", width=location_width)

    @staticmethod
    def is_worktree(cwd: str) -> bool:
        return "/.claude/worktrees/" in cwd.replace("\\", "/") or (Path(cwd) / ".git").is_file()

    def refresh_options(self, query: str) -> None:
        table = self.query_one("#session-list", DataTable)
        table.clear()
        self.sessions = []
        source = self.project_sessions if self.scope == "project" else self.all_sessions
        working = self.app.working_session_ids() if hasattr(self.app, "working_session_ids") else set()
        for session in source:
            cwd = session.cwd or "?"
            if self.scope == "worktrees" and not self.is_worktree(cwd):
                continue
            path = Path(cwd)
            normalized = cwd.replace("\\", "/")
            inside_claude_worktree = "/.claude/worktrees/" in normalized
            project = (normalized.split("/.claude/worktrees/", 1)[0].rsplit("/", 1)[-1]
                       if inside_claude_worktree else path.name)
            custom_title = getattr(session, "custom_title", None)
            title = " ".join((custom_title or session.summary or "(untitled)").split())
            location = f"{project} / {path.name}" if self.is_worktree(cwd) else project
            searchable = f"{title} {project} {cwd} {session.git_branch or ''} {getattr(session, 'tag', '') or ''} {session.session_id}"
            if query.casefold() in searchable.casefold():
                self.sessions.append(session)
                date = datetime.fromtimestamp(session.last_modified / 1000).strftime("%d %b %H:%M")
                if session.session_id in working:
                    title = "▶ working · " + title
                visible_title = title if len(title) < self.title_width else title[:self.title_width - 2] + "…"
                title_cell = Text(visible_title, style="bold #e0b875" if session.session_id in working
                                  else "bold" if custom_title else "")
                location_cell = Text(("◆ " if self.is_worktree(cwd) else "• ") +
                                     middle_ellipsis(location, self.location_width - 3),
                                     style="#d9a28c" if self.is_worktree(cwd) else "#b6aea7")
                table.add_row(date, title_cell, location_cell, key=session.session_id)
        # Keep short result sets compact while leaving room to scroll through long ones.
        self.query_one("#picker", Vertical).styles.height = min(
            43, max(20, len(self.sessions) + 17), max(12, self.app.size.height - 2)
        )
        if self.sessions:
            table.move_cursor(row=0)
            self.update_preview(0)
        else:
            self.query_one("#session-preview", Static).update("No matching sessions. Try another search or scope.")
        self.query_one("#picker-footer", Static).update(
            f"{len(self.sessions)} sessions  ·  ↑↓ select  ·  Enter {self.purpose}  ·  Tab controls  ·  Esc close")

    def update_preview(self, index: int) -> None:
        if not 0 <= index < len(self.sessions):
            return
        session = self.sessions[index]
        title = getattr(session, "custom_title", None) or session.summary or "(untitled)"
        first = f"{title[:100]}  ·  {session.git_branch or 'no branch'}  ·  {session.session_id[:8]}"
        second = session.cwd or "Unknown directory"
        try:
            second = "~" + second[len(str(Path.home())):] if second.startswith(str(Path.home())) else second
        except OSError:
            pass
        max_path = min(132, max(40, int(self.app.size.width * .9) - 12))
        second = middle_ellipsis(second, max_path)
        self.query_one("#session-preview", Static).update(first + "\n" + second)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id and event.button.id.startswith("scope-"):
            self.scope = event.button.id.removeprefix("scope-")
            self.update_scope_label()
            self.refresh_options(self.query_one("#filter", Input).value)
            self.query_one("#filter", Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        self.refresh_options(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self.sessions:
            self.dismiss(self.sessions[self.query_one("#session-list", DataTable).cursor_row].session_id)

    def on_key(self, event: events.Key) -> None:
        if self.focused and self.focused.id == "filter" and event.key in ("up", "down"):
            table = self.query_one("#session-list", DataTable)
            if table.row_count:
                table.move_cursor(row=max(0, min(table.row_count - 1,
                                                 table.cursor_row + (-1 if event.key == "up" else 1))))
            event.stop()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self.update_preview(event.cursor_row)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.dismiss(self.sessions[event.cursor_row].session_id)

    def key_escape(self) -> None:
        self.dismiss(None)


class SessionDetails(ModalScreen[str | None]):
    CSS = """
    SessionDetails { align: center middle; background: #10100fcc; }
    #details-card { width: 82%; max-width: 112; height: auto; max-height: 78%; border: round #d97757;
                    background: #242320; padding: 1 2; }
    #details-text { height: auto; margin: 1 0; }
    #details-actions { height: 3; }
    #details-actions Button { margin-right: 1; }
    """

    def __init__(self, session, state: str = "Saved") -> None:
        super().__init__()
        self.session = session
        self.session_state = state

    def compose(self) -> ComposeResult:
        session = self.session
        lines = [f"Title: {session.custom_title or session.summary or '(untitled)'}",
                 f"State: {self.session_state}",
                 f"Session ID: {session.session_id}",
                 f"Directory: {session.cwd or '?'}",
                 f"Branch: {session.git_branch or '—'}",
                 f"Tag: {session.tag or '—'}",
                 f"Worktree: {'yes' if SessionPicker.is_worktree(session.cwd or '') else 'no'}",
                 f"Updated: {datetime.fromtimestamp(session.last_modified / 1000).strftime('%Y-%m-%d %H:%M')}"]
        cost = core.session_cost_total(session.session_id)
        if cost is not None:
            lines.append(f"Recorded cost: ${cost:.4f}")
        with VerticalScroll(id="details-card"):
            yield Label("Session details · ← → then Enter · Esc to close")
            yield Static("\n".join(lines), id="details-text")
            with Horizontal(id="details-actions"):
                yield Button("Resume", id="resume", variant="primary")
                yield Button("Fork", id="fork")
                yield Button("Close", id="close")

    def on_mount(self) -> None:
        self.query_one("#resume", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id)

    def on_key(self, event: events.Key) -> None:
        if event.key in ("left", "right"):
            ids = ("resume", "fork", "close")
            current = self.focused.id if self.focused else "resume"
            index = ids.index(current) if current in ids else 0
            self.query_one(f"#{ids[(index + (-1 if event.key == 'left' else 1)) % len(ids)]}", Button).focus()
            event.stop()

    def key_escape(self) -> None:
        self.dismiss(None)


class TextPrompt(ModalScreen[str | None]):
    CSS = """
    TextPrompt { align: center middle; background: #10100fcc; }
    #text-prompt-card { width: 70%; max-width: 100; height: 9; border: round #d97757;
                        background: #242320; padding: 1 2; }
    #text-prompt-input { margin-top: 1; }
    """

    def __init__(self, title: str, initial: str = "") -> None:
        super().__init__()
        self.title = title
        self.initial = initial

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="text-prompt-card"):
            yield Label(self.title + " · Enter to save · Esc to cancel")
            yield Input(value=self.initial, id="text-prompt-input")

    def on_mount(self) -> None:
        self.query_one("#text-prompt-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        value = event.value.strip()
        if value:
            self.dismiss(value)

    def key_escape(self) -> None:
        self.dismiss(None)


class ApprovalScreen(ModalScreen[str]):
    """Claude Code-style permission prompt: a readable preview and 1/2/3 answers.

    Dismisses with "allow", "always", "deny", or "deny" plus a newline and the
    instructions Claude should follow instead.
    """

    CSS = """
    ApprovalScreen { align: center middle; background: #10100fcc; }
    #approval { width: 84%; max-width: 116; height: auto; max-height: 90%; border: round #d4a66a;
                background: #242320; padding: 1 2; }
    #approval-title { color: #f4eee8; text-style: bold; }
    #approval-detail { height: auto; max-height: 18; overflow-y: auto; margin: 1 0;
                       padding: 0 1; background: #1c1b19; }
    .approval-context, .question-context { color: #d9a28c; text-style: bold; }
    #approval-question { color: #e8e2dc; }
    #approval-buttons { height: 1; margin-top: 1; }
    #approval-buttons Button { width: auto; min-width: 8; height: 1; margin-right: 1; }
    #approval-buttons Button:focus { background: #704b3e; color: #fff4eb; text-style: bold; }
    #approval-feedback { margin-top: 1; }
    #approval-hint { height: 1; color: #a99e96; }
    """

    def __init__(self, tool: str, tool_input: dict, context: str = "", cwd: Path | None = None) -> None:
        super().__init__()
        self.tool = tool
        self.tool_input = tool_input
        self.context = context
        self.cwd = cwd or Path.cwd()

    def preview(self) -> Text:
        block = {"name": self.tool, "input": self.tool_input}
        if self.tool == "Bash" and isinstance(self.tool_input.get("command"), str):
            text = Text(self.tool_input["command"], style="bold #e8e2dc")
            if self.tool_input.get("description"):
                text.append("\n" + str(self.tool_input["description"]), style="italic #a99e96")
            return text
        rows = tool_details(block, None)
        if rows:
            return Text("\n").join(rows)
        return Text("\n".join(f"{key}: {value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}"
                              for key, value in self.tool_input.items()), style="#d6cbc3")

    def compose(self) -> ComposeResult:
        block = {"name": self.tool, "input": self.tool_input}
        with VerticalScroll(id="approval"):
            if self.context:
                yield Label(self.context, classes="approval-context")
            yield Label(tool_label(block, self.cwd), id="approval-title")
            yield Static(self.preview(), id="approval-detail")
            yield Label("Do you want to proceed?", id="approval-question")
            with Horizontal(id="approval-buttons"):
                yield Button("1 Yes", id="allow", variant="success")
                yield Button(f"2 Yes, always allow {self.tool} in this project", id="always")
                yield Button("3 No", id="deny", variant="error")
            yield Input(placeholder="Or tell Claude what to do instead, then Enter…", id="approval-feedback")
            yield Static("1/2/3 or ←→ Enter · Esc denies", id="approval-hint")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        feedback = event.value.strip()
        self.dismiss("deny\n" + feedback if feedback else "deny")

    def on_mount(self) -> None:
        self.query_one("#allow", Button).focus()

    def on_key(self, event: events.Key) -> None:
        typing = isinstance(self.focused, Input)
        if not typing and event.key in ("1", "2", "3"):
            self.dismiss({"1": "allow", "2": "always", "3": "deny"}[event.key])
            event.stop()
        elif not typing and event.key in ("left", "right"):
            ids = ("deny", "allow", "always")
            current = self.focused.id if self.focused else "deny"
            index = ids.index(current) if current in ids else 0
            target = ids[(index + (-1 if event.key == "left" else 1)) % len(ids)]
            self.query_one(f"#{target}", Button).focus()
            event.stop()

    def key_escape(self) -> None:
        self.dismiss("deny")


class ModePicker(ModalScreen[str | None]):
    CSS = """
    ModePicker { align: center middle; background: #10100fcc; }
    #mode-card { width: 80%; max-width: 94; height: 17;
                 border: round #d97757; background: #242320; padding: 1 2; }
    #mode-title { height: 1; color: #f4eee8; text-style: bold; }
    #mode-subtitle { height: 1; color: #a99e96; }
    #mode-list { height: 1fr; margin-top: 1; background: #242320; }
    #mode-list > .option-list--option-highlighted {
        background: #704b3e; color: #fff4eb; text-style: bold;
    }
    #mode-footer { height: 1; color: #a99e96; }
    """
    MODES = (
        ("manual", "Ask before actions", "Confirm tools that need permission"),
        ("acceptEdits", "Accept edits", "Allow file edits; ask for other tools"),
        ("auto", "Auto", "Let Claude classify each tool request"),
        ("dontAsk", "Don't ask", "Deny tools without an allow rule"),
        ("plan", "Plan", "Plan without executing changes"),
        ("bypassPermissions", "Allow all tools", "Skip permission prompts for this run"),
    )

    def __init__(self, current: str) -> None:
        super().__init__()
        self.current = current

    def compose(self) -> ComposeResult:
        with Vertical(id="mode-card"):
            yield Label("Permission mode", id="mode-title")
            yield Static("Choose how Claude handles tool requests", id="mode-subtitle")
            yield OptionList(id="mode-list")
            yield Static("↑↓ select  ·  Enter apply  ·  Esc close", id="mode-footer")

    def on_mount(self) -> None:
        options = self.query_one("#mode-list", OptionList)
        for mode, title, description in self.MODES:
            marker = "●" if mode == self.current else " "
            options.add_option(Option(f"{marker} {title:<20} {description}", id=mode))
        options.highlighted = next((index for index, item in enumerate(self.MODES)
                                    if item[0] == self.current), 0)
        options.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.MODES[event.option_index][0])

    def key_escape(self) -> None:
        self.dismiss(None)


class ChoicePicker(ModalScreen[str | None]):
    """Pick one value from a short list, such as a model or an effort level."""

    CSS = """
    ChoicePicker { align: center middle; background: #10100fcc; }
    #choice-card { width: 84%; max-width: 112; height: auto; max-height: 80%;
                   border: round #d97757; background: #242320; padding: 1 2; }
    #choice-title { height: 1; color: #f4eee8; text-style: bold; }
    #choice-subtitle { height: auto; color: #a99e96; }
    #choice-list { height: auto; max-height: 16; margin-top: 1; background: #242320; }
    #choice-list > .option-list--option-highlighted {
        background: #704b3e; color: #fff4eb; text-style: bold;
    }
    #choice-footer { height: 1; color: #a99e96; }
    """

    def __init__(self, title: str, subtitle: str,
                 choices: list[tuple[str, str, str]], current: str | None) -> None:
        super().__init__()
        self.picker_title = title
        self.subtitle = subtitle
        self.choices = choices
        self.current = current

    def compose(self) -> ComposeResult:
        with Vertical(id="choice-card"):
            yield Label(self.picker_title, id="choice-title")
            yield Static(self.subtitle, id="choice-subtitle")
            yield OptionList(id="choice-list")
            yield Static("↑↓ select  ·  Enter apply  ·  Esc close", id="choice-footer")

    def on_mount(self) -> None:
        options = self.query_one("#choice-list", OptionList)
        width = max((len(title) for _, title, _ in self.choices), default=10) + 2
        for value, title, description in self.choices:
            marker = "●" if value == self.current else " "
            options.add_option(Option(f"{marker} {title:<{width}} {description}"))
        options.highlighted = next((index for index, item in enumerate(self.choices)
                                    if item[0] == self.current), 0)
        options.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.choices[event.option_index][0])

    def key_escape(self) -> None:
        self.dismiss(None)


class QuestionScreen(ModalScreen[str | None]):
    """A question from Claude: pick options, or type a free answer.

    Single choice: Enter, a click, or 1–9 answers at once. Multiple choice:
    Space, Enter, or 1–9 toggles; "Submit" (or Enter in the text box) sends.
    """

    CSS = """
    QuestionScreen { align: center middle; background: #10100fcc; }
    #question-card { width: 84%; max-width: 116; height: auto; max-height: 90%; border: round #d97757;
                     background: #242320; padding: 1 2; }
    #question-meta { height: 1; color: #a99e96; }
    #question-text { color: #f4eee8; text-style: bold; margin: 1 0; }
    #question-choices { height: auto; max-height: 14; background: #242320; }
    #question-choices > .option-list--option-highlighted { background: #704b3e; color: #fff4eb; }
    #question-preview { display: none; height: auto; max-height: 10; margin-top: 1; padding: 0 1;
                        background: #1c1b19; color: #d6cbc3; }
    #answer { margin-top: 1; }
    #question-buttons { height: 1; margin-top: 1; }
    #question-buttons Button { width: auto; min-width: 0; height: 1; padding: 0; margin-right: 2; }
    #question-hint { height: 1; color: #8f857e; margin-top: 1; }
    """

    def __init__(self, question: dict, context: str = "", position: str = "") -> None:
        super().__init__()
        self.question = question
        self.context = context
        self.position = position
        self.options = [option for option in question.get("options") or [] if isinstance(option, dict)]
        self.multiple = bool(question.get("multiSelect")) and bool(self.options)
        self.selected: set[int] = set()

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="question-card"):
            if self.context:
                yield Label(self.context, classes="question-context")
            meta = Text()
            if self.question.get("header"):
                meta.append(f" {self.question['header']} ", style="bold #171716 on #d9a28c")
                meta.append("  ")
            meta.append("Claude asks" + (f" · {self.position}" if self.position else "")
                        + (" · choose any" if self.multiple else ""), style="#a99e96")
            yield Static(meta, id="question-meta")
            yield Label(self.question.get("question", "Question from Claude"), id="question-text")
            if self.options:
                yield OptionList(id="question-choices")
                yield Static(id="question-preview")
            number = self.question.get("kind") == "number"
            yield Input(placeholder=("Type a number…" if number else
                                     "Or type your own answer, then Enter…" if self.options else
                                     "Type your answer, then Enter…"),
                        type="number" if number else "text", id="answer")
            with Horizontal(id="question-buttons"):
                yield Button("Submit" if self.multiple else "Answer", id="answer-button", variant="primary")
                yield Button("Skip question", id="cancel-question")
            yield Static("↑↓ choose · " + ("Space toggles · 1–9 toggle" if self.multiple else
                                           "Enter or 1–9 answers") + " · Tab to type · Esc skip",
                         id="question-hint")

    def on_mount(self) -> None:
        if self.options:
            self.refresh_choices()
            self.query_one("#question-choices", OptionList).focus()
        else:
            self.query_one("#answer", Input).focus()

    def refresh_choices(self, highlighted: int | None = None) -> None:
        choices = self.query_one("#question-choices", OptionList)
        choices.clear_options()
        for index, option in enumerate(self.options):
            row = Text(f"{index + 1}. ", style="#a99e96")
            if self.multiple:
                row.append("☑ " if index in self.selected else "☐ ",
                           style="#8ba98b" if index in self.selected else "#a99e96")
            row.append(str(option.get("label", "")), style="bold #f4eee8")
            if option.get("description"):
                row.append("  " + " ".join(str(option["description"]).split()), style="#a99e96")
            choices.add_option(Option(row))
        choices.highlighted = highlighted if highlighted is not None else 0
        self.show_preview()

    def show_preview(self) -> None:
        index = self.query_one("#question-choices", OptionList).highlighted
        preview = self.query_one("#question-preview", Static)
        text = self.options[index].get("preview") if index is not None and index < len(self.options) else None
        preview.display = bool(text)
        if text:
            preview.update(str(text))

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self.show_preview()

    def choose(self, index: int) -> None:
        if not 0 <= index < len(self.options):
            return
        if self.multiple:
            self.selected ^= {index}
            self.refresh_choices(index)
        else:
            self.dismiss(str(self.options[index].get("label", "")))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.choose(event.option_index)

    def answer(self) -> str:
        labels = [str(self.options[index].get("label", "")) for index in sorted(self.selected)]
        typed = self.query_one("#answer", Input).value.strip()
        if typed and self.options and typed not in {str(option.get("label")) for option in self.options}:
            typed = core.parse_question_answer(typed, self.options)  # "2" or "1, 3" pick options.
        return ", ".join(filter(None, [*labels, typed]))

    def submit_answer(self) -> None:
        value = self.answer()
        if value:
            self.dismiss(value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.submit_answer()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel-question":
            self.dismiss(None)
        else:
            self.submit_answer()

    def on_key(self, event: events.Key) -> None:
        if isinstance(self.focused, Input) or not self.options:
            return
        if event.character and event.character.isdigit() and event.character != "0":
            self.choose(int(event.character) - 1)
            event.stop()
        elif event.key == "space" and self.multiple:
            highlighted = self.query_one("#question-choices", OptionList).highlighted
            if highlighted is not None:
                self.choose(highlighted)
            event.stop()

    def key_escape(self) -> None:
        self.dismiss(None)
class HistorySearch(ModalScreen[str | None]):
    """Search this project's previous prompts (Ctrl+R)."""

    CSS = """
    HistorySearch { align: center middle; background: #10100fcc; }
    #history-card { width: 84%; max-width: 116; height: 70%; max-height: 30;
                    border: round #d97757; background: #242320; padding: 1 2; }
    #history-search { height: 1; margin-bottom: 1; padding: 0 1; border: none; background: #34312e; }
    #history-list { height: 1fr; background: #242320; }
    #history-list > .option-list--option-highlighted { background: #704b3e; color: #fff4eb; }
    #history-footer { height: 1; color: #8f857e; }
    """

    def __init__(self, prompts: list[str]) -> None:
        super().__init__()
        self.prompts = prompts
        self.matches = prompts

    def compose(self) -> ComposeResult:
        with Vertical(id="history-card"):
            yield Input(placeholder="⌕  Search previous prompts…", id="history-search")
            yield OptionList(id="history-list")
            yield Static("↑↓ select · Enter put in the prompt · Esc close", id="history-footer")

    def on_mount(self) -> None:
        self.refresh_matches("")
        self.query_one("#history-search", Input).focus()

    def refresh_matches(self, query: str) -> None:
        needle = query.casefold()
        self.matches = [prompt for prompt in self.prompts if needle in prompt.casefold()][:200]
        options = self.query_one("#history-list", OptionList)
        options.clear_options()
        for prompt in self.matches:
            options.add_option(Option(" ".join(prompt.split())[:140]))
        options.highlighted = 0 if self.matches else None

    def on_input_changed(self, event: Input.Changed) -> None:
        self.refresh_matches(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        index = self.query_one("#history-list", OptionList).highlighted
        if index is not None and self.matches:
            self.dismiss(self.matches[index])

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.matches[event.option_index])

    def on_key(self, event: events.Key) -> None:
        if isinstance(self.focused, Input) and event.key in ("up", "down"):
            options = self.query_one("#history-list", OptionList)
            (options.action_cursor_up if event.key == "up" else options.action_cursor_down)()
            event.stop()

    def key_escape(self) -> None:
        self.dismiss(None)


class HelpScreen(ModalScreen[None]):
    """Keyboard shortcuts and prompt prefixes, like Claude Code's ? overlay."""

    CSS = """
    HelpScreen { align: center middle; background: #10100fcc; }
    #help-card { width: 86%; max-width: 110; height: auto; max-height: 90%;
                 border: round #d97757; background: #242320; padding: 1 2; }
    #help-title { color: #f4eee8; text-style: bold; margin-bottom: 1; }
    #help-columns { height: auto; }
    .help-column { width: 1fr; height: auto; }
    #help-footer { color: #a99e96; margin-top: 1; }
    """
    LEFT = (("Prompt", None), ("Enter", "Send (or send now)"), ("Shift+Enter", "New line (or Ctrl+O)"),
            ("Ctrl+T", "Queue for after"), ("↑ ↓", "Prompt history"), ("Ctrl+R", "Search prompts"),
            ("Esc", "Interrupt Claude"),
            ("Esc Esc", "Rewind"), ("Ctrl+V", "Paste an image (macOS)"),
            ("Prefixes", None), ("/", "Commands and values"), ("@", "Mention a file"),
            ("!", "Run shell, share output"), ("Drop a file", "Attach an image"))
    RIGHT = (("Navigation", None), ("Ctrl+K", "Actions menu"), ("F2", "Sessions"),
             ("F3", "Tasks and plan"), ("F4", "Files"), ("Shift+Tab", "Permission mode"),
             ("PgUp PgDn", "Scroll"), ("Ctrl+End", "Jump to latest"), ("Click a tool", "Output or diff"),
             ("Text", None), ("Mouse select", "Copies it"), ("Alt+C · F8", "Copy prompt text"),
             ("Ctrl+C", "Interrupt, or quit"), ("Ctrl+Q", "Quit"))

    @staticmethod
    def column(rows) -> Text:
        text = Text(no_wrap=True, overflow="ellipsis")
        for key, description in rows:
            if description is None:
                text.append(("\n" if text else "") + key.upper() + "\n", style="bold #d9a28c")
            else:
                text.append(f"  {key:<14}", style="bold #f4eee8")
                text.append(description + "\n", style="#b7aaa1")
        return text

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="help-card"):
            yield Label("Keyboard shortcuts", id="help-title")
            with Horizontal(id="help-columns"):
                yield Static(self.column(self.LEFT), classes="help-column")
                yield Static(self.column(self.RIGHT), classes="help-column")
            yield Static("Esc close · Ctrl+K opens every action", id="help-footer")

    def on_key(self, event: events.Key) -> None:
        if event.key in ("escape", "question_mark", "enter", "q"):
            self.dismiss(None)
            event.stop()


class ContextScreen(ModalScreen[None]):
    """What fills the context window, like Claude Code's /context."""

    CSS = """
    ContextScreen { align: center middle; background: #10100fcc; }
    #context-card { width: 80%; max-width: 96; height: auto; max-height: 90%;
                    border: round #d97757; background: #242320; padding: 1 2; }
    #context-footer { color: #a99e96; margin-top: 1; }
    """
    COLORS = ("#d97757", "#e0b875", "#8ba98b", "#7aa2c7", "#b48ead", "#d9a28c", "#a99e96")

    def __init__(self, usage: dict) -> None:
        super().__init__()
        self.usage = usage

    def render_usage(self) -> Text:
        total, limit = self.usage.get("totalTokens") or 0, self.usage.get("maxTokens") or 0
        text = Text.assemble(("Context window", "bold #f4eee8"),
                             (f"  {core.pretty_model(self.usage.get('model')) or ''}\n", "#a99e96"),
                             (f"{format_tokens(total)} of {format_tokens(limit)} tokens · "
                              f"{self.usage.get('percentage') or 0:.0f}% used\n\n", "#d6cbc3"))
        width = 50
        for index, item in enumerate(sorted(self.usage.get("categories") or [],
                                            key=lambda entry: -(entry.get("tokens") or 0))):
            tokens = item.get("tokens") or 0
            share = tokens / limit if limit else 0
            filled = max(1 if tokens else 0, round(share * width))
            text.append("█" * filled, style=self.COLORS[index % len(self.COLORS)])
            text.append("░" * (width - filled), style="#3a3633")
            text.append(f"  {str(item.get('name') or '?'):<22}{format_tokens(tokens):>7}  {share:5.1%}\n",
                        style="#d6cbc3")
        if self.usage.get("autoCompactThreshold"):
            text.append(f"\nAuto-compact at {format_tokens(self.usage['autoCompactThreshold'])} tokens · "
                        "/compact summarizes now", style="#a99e96")
        return text

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="context-card"):
            yield Static(self.render_usage())
            yield Static("Esc close", id="context-footer")

    def key_escape(self) -> None:
        self.dismiss(None)


class ClaudeChatApp(App):
    TITLE = "Claude Credits CLI"
    THEME = Theme(
        name="claude-credits",
        primary="#d97757", secondary="#b96d51", accent="#d9a28c",
        warning="#d4a66a", error="#c76d65", success="#8ba98b",
        foreground="#e8e2dc", background="#171716", surface="#242320",
        panel="#302d2a",
        variables={
            "footer-key-foreground": "#d9a28c",
            "block-cursor-background": "#d9a28c",
            "block-cursor-foreground": "#171716",
            "input-selection-background": "#704b3e",
        },
    )
    CSS = """
    Screen { layout: vertical; background: #171716; color: #e8e2dc; }
    Header { background: #302d2a; color: #f4eee8; }
    Button { background: #34312e; color: #e8e2dc; border: none; }
    Button:hover, Button:focus { background: #704b3e; color: #fff4eb; }
    Button.-primary { background: #b96d51; color: #171716; text-style: bold; }
    Button.-primary:hover, Button.-primary:focus { background: #d97757; color: #171716; }
    Link { color: #d9a28c; }
    Link:hover, Link:focus { color: #f0bb9f; }
    #status-row { height: 1; padding: 0 1; background: #242320; }
    #status { width: 1fr; height: 1; color: #a99e96; overflow: hidden; }
    #mode-switch { width: auto; min-width: 0; height: 1; padding: 0 1; margin-right: 1;
                   background: #34312e; color: #e0b875; }
    #mode-switch:hover, #mode-switch:focus { background: #704b3e; color: #fff4eb; }
    #tasks-switch { width: auto; min-width: 0; height: 1; padding: 0 1; margin-right: 1;
                    background: #34312e; color: #d9a28c; }
    #tasks-switch:hover, #tasks-switch:focus { background: #704b3e; color: #fff4eb; }
    #model-switch, #effort-switch { width: auto; min-width: 0; max-width: 36; height: 1;
                    padding: 0 1; margin-right: 1; background: #34312e; color: #d6cbc3; }
    #model-switch:hover, #model-switch:focus, #effort-switch:hover, #effort-switch:focus {
        background: #704b3e; color: #fff4eb; }
    #billing-status { width: auto; height: 1; }
    #main-body { height: 1fr; }
    #conversation { width: 1fr; height: 1fr; scrollbar-size: 1 1; padding: 1 2; align: center top; }
    #startup-resume { width: 100%; max-width: 94; height: auto; margin: 1 0 0 0;
                      padding: 0 2; border: round #6b4c40; background: #242320; }
    .startup-resume-heading { height: 1; color: #d9a28c; text-style: bold; }
    .startup-resume-title { height: auto; color: #f4eee8; text-style: bold; }
    .startup-resume-path { height: auto; color: #a99e96; }
    .startup-resume-actions { height: 1; margin: 1 0 0 0; }
    .startup-resume-actions Button { width: auto; min-width: 0; height: 1; padding: 0 1; margin-right: 1; }
    .startup-resume-hint { height: 1; color: #8f857e; }
    #slash-wrap { display: none; height: 12; max-height: 40%; align: center top; }
    #slash-wrap.visible { display: block; }
    #slash-heading { width: 88%; max-width: 132; height: 1; padding: 0 1;
                     background: #302d2a; color: #b7aaa1; text-style: bold; }
    #slash-menu { width: 88%; max-width: 132; height: 1fr;
                  border: round #6b4c40; background: #242320; scrollbar-size: 1 0; }
    #slash-menu > .option-list--option-highlighted {
        background: #704b3e; color: #fff4eb; text-style: bold;
    }
    .speaker { width: 100%; max-width: 132; height: 1; margin-top: 1; text-style: bold; }
    .user-label { color: #e0b875; }
    .assistant-label { color: #e58a6b; }
    .message { width: 100%; max-width: 132; height: auto; padding: 0 1; }
    .user-message { background: #302d2a; padding: 0 1; }
    .user-message MarkdownParagraph { margin: 0; }
    .assistant-message { background: transparent; }
    .assistant-message.after-tools { margin-top: 1; }
    .message { link-color: #d9a28c; link-style: underline; }
    .tool { width: 100%; max-width: 132; color: #a99e96; padding-left: 1; height: auto; }
    .cost { width: 100%; max-width: 132; color: #d4a66a; padding-left: 1; height: auto; }
    .billing-note { width: 100%; max-width: 132; height: auto; padding-left: 1; }
    .billing-note Static { width: auto; height: auto; }
    .billing-note Link { width: auto; height: auto; }
    #activity { display: none; height: auto; max-height: 12; padding: 0 2; background: #171716; }
    #jump-latest { display: none; height: 1; padding: 0 2; background: #3d3430; color: #fff4eb; }
    #jump-latest.visible { display: block; }
    #jump-latest:hover { background: #704b3e; }
    .turn-footer { width: 100%; max-width: 132; height: 1; }
    .turn-footer Static { width: auto; }
    .copy-reply { width: auto; min-width: 0; height: 1; padding: 0; margin-left: 2;
                  background: #171716; color: #8f857e; }
    .copy-reply:hover, .copy-reply:focus { background: #34312e; color: #f4eee8; }
    .qa { margin-top: 0; }
    #activity.visible { display: block; }
    .thinking { width: 100%; max-width: 132; height: auto; margin: 0; padding: 0; border: none;
                background: transparent; }
    .thinking CollapsibleTitle { color: #a99e96; text-style: italic; padding: 0 1; }
    .thinking-text { color: #8f857e; text-style: italic; padding: 0 2; }
    #composer-row { height: auto; max-height: 12; border: round #6c4b3f; background: #242320;
                    align: left top; }
    #composer-row:focus-within { border: round #d97757; }
    #composer-row { border-title-color: #a99e96; border-title-align: left; }
    #composer-row.shell-mode, #composer-row.shell-mode:focus-within { border: round #d87fa6; }
    #prompt-mark { width: 3; height: 1; padding-left: 1; color: #d97757; text-style: bold; }
    #composer { width: 1fr; height: auto; max-height: 10; border: none; padding: 0;
                background: #242320; }
    #composer-buttons { width: auto; height: 1; }
    #composer-buttons Button { width: auto; min-width: 0; height: 1; padding: 0; margin-left: 1; }
    #status-row Button { padding: 0; }
    #queue { display: none; }
    #footer-row { height: 1; padding: 0 1; }
    #hint { width: 1fr; height: 1; color: #8f857e; overflow: hidden; }
    #mode-hint { width: auto; height: 1; padding-left: 2; color: #8f857e; }
    #mode-hint.active { color: #e0b875; }
    #welcome { width: 100%; max-width: 94; height: auto; margin: 0; padding: 0 2;
               border: round #845b4c; background: #1f1e1c; }
    #welcome .billing-note { padding-left: 0; }
    OptionList, OptionList:focus { border: none; }
    """
    BINDINGS = [
        Binding("ctrl+s", "send", "Send", show=False, priority=True),
        Binding("ctrl+c", "cancel", "Interrupt", priority=True),
        Binding("ctrl+q", "quit", "Quit", priority=True),
        Binding("ctrl+k", "command_menu", "Commands", priority=True),
        Binding("ctrl+t", "queue", "Queue prompt", show=False, priority=True),
        Binding("ctrl+r", "history_search", "Search prompts", show=False, priority=True),
        Binding("ctrl+end", "jump_latest", "Jump to latest", show=False, priority=True),
        Binding("f2", "sessions", "Sessions"),
        Binding("f3", "tasks", "Tasks"),
        Binding("f4", "files", "Files"),
        Binding("pageup", "older", "Scroll up"),
        Binding("pagedown", "newer", "Scroll down"),
    ]

    def __init__(self, args) -> None:
        super().__init__()
        self.register_theme(self.THEME)
        self.theme = self.THEME.name
        self.state = core.ChatState(
            cwd=Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd(),
            ui_enabled=True,
            keep_awake=not getattr(args, "no_keep_awake", False),
            model=args.model, effort=args.effort,
            default_model=args.model, default_effort=args.effort,
            model_override=args.model is not None, effort_override=args.effort is not None,
            permission_mode=args.permission_mode or "manual",
            default_permission_mode=args.permission_mode or "manual",
            permission_mode_override=args.permission_mode is not None,
            max_budget_usd=args.max_budget_usd,
        )
        self.initial_session = args.resume
        self.preload_commands = getattr(args, "preload_commands", True)
        self.pick_at_start = args.sessions
        self.starting_balance = args.starting_balance_usd
        self.tool_spend = 0.0  # Spent in this window since it opened.
        self.spent_today, self.spent_today_by_session = core.spend_today()
        self.spend_day = time.strftime("%Y-%m-%d")
        self.previous_process_total: float | None = None
        self.current_process_has_results = False
        self.busy = False
        self.current_reply: Markdown | None = None
        self.reply_text = ""
        self.last_response = ""
        self._reader: threading.Thread | None = None
        self._generation = 0
        self._started_at = 0.0
        self._streamed = False
        self._tools: dict[str, str] = {}
        # Up/Down recall, kept per project across runs.
        self.prompt_history: list[str] = core.load_prompt_history(self.state.cwd)
        self.history_index: int | None = None
        self.history_draft = ""
        self.slash_visible = False
        self.slash_dismissed = False
        self.slash_dismissed_text = ""
        self.slash_matches: list[str] = []
        self.slash_choices: list[tuple[str, bool]] = []
        self.file_index: tuple[Path | None, float, list[str]] = (None, 0.0, [])
        self.session_cache: tuple[float, list[tuple[str, str, str]]] = (-60.0, [])
        self.output_styles: list[str] = []
        self.sdk_commands: set[str] = set()
        self.sdk_descriptions: dict[str, str] = {}
        self.terminal_commands: set[str] = set()
        self.command_catalog_ready = False
        self.background_tasks: dict[str, dict] = {}
        self.terminal_runs: dict[str, dict] = {}
        self.terminal_selected: str | None = None
        self.last_session_id: str | None = None
        self.mcp_servers: list[dict] = []
        self.model_catalog: list[dict] = core.load_model_catalog()
        # Model reported by the running Claude process; the ground truth.
        self.active_model: str | None = None
        # Settings changed during a response apply once that response ends.
        self.restart_after_turn = False
        # Sessions that keep working while another conversation is shown.
        self.background_runs: list[BackgroundRun] = []
        self.quit_requested_at = 0.0
        # Images referenced in the prompt as [Image #N].
        self.attachments: dict[int, Path] = {}
        # Prompts to send once the current response ends: (text, content, note).
        self.queued_prompts: list[tuple[str, str | list, str]] = []
        # A prompt was sent mid-response and Claude has not answered it yet.
        self.injection_pending = False
        self.interrupt_requested_at: float | None = None
        # The reply is shown in order: text segments, tool lines, and thinking.
        self.turn_text = ""
        self.segment_is_placeholder = False
        self._tool_lines: dict[str, ToolLine] = {}
        self.thinking: tuple[Collapsible, Static] | None = None
        self.thinking_text = ""
        self.thinking_started = 0.0
        self.todos: list = []
        self.turn_tokens = 0
        self.message_tokens = 0
        self.running_tools: dict[str, str] = {}
        self.context_usage: dict | None = None
        self._title_cache: tuple[str | None, float, str] = (None, 0.0, "")
        # Output of !commands, sent to Claude with the next prompt.
        self.shell_context: list[str] = []
        self.pending_rewind: tuple[dict, str] | None = None
        # Re-attached mid-message: the first full message replaces the partial text.
        self.reattached_mid_turn = False
        # Changes whenever another conversation is shown (see reset_session_view).
        self.view_token = 0

    COMMAND_HELP = {
        "/help": "Show keyboard shortcuts and commands", "/sessions": "Browse sessions across projects and worktrees",
        "/resume": "Resume a session by ID", "/new": "Start a new conversation",
        "/clear": "Clear the conversation", "/model": "Choose a Claude model",
        "/effort": "Set thinking effort", "/mode": "Set permission mode",
        "/awake": "Set idle-sleep prevention: on, off, or status",
        "/cwd": "Change working directory", "/cost": "Show spending: this session, today, this window",
        "/balance": "Set a starting balance estimate", "/copy": "Copy the last answer",
        "/exit": "Quit Claude Credits CLI", "/menu": "Open the actions window",
        "/fork": "Fork the active session", "/session": "Inspect the active session",
        "/worktrees": "Browse sessions in worktrees",
        "/tasks": "Inspect background tasks and agents",
        "/agents": "Inspect background agents",
        "/files": "Explore local project files and generated outputs",
        "/artifact-help": "Explain Claude.ai publishing and local HTML previews",
        "/mcp": "Add, inspect, authenticate, and manage MCP connectors",
        "/skills": "Install, list, and remove Claude Code skills",
        "/terminal": "Open the integrated command terminal",
        "/auth": "Check, add, or remove the API key",
        "/rewind": "Go back to an earlier message (Esc Esc), optionally undoing file edits",
        "/export": "Save the conversation as Markdown and copy it",
        "/context": "Show what fills the context window",
        "/shortcuts": "Show keyboard shortcuts (?)",
        "/output-style": "Choose how Claude writes (explanatory, concise…)",
    }
    CLAUDE_HELP = {
        "/compact": "Summarize the conversation to free context",
        "/context": "Show context window usage",
        "/init": "Create project guidance for Claude",
        "/review": "Review code changes",
        "/memory": "Edit Claude memory files",
        "/permissions": "Manage tool permissions",
        "/plan": "Enter planning mode",
        "/status": "Show Claude session status",
        "/usage": "Show Claude usage",
        "/doctor": "Check Claude installation",
    }
    DEFAULT_HINT = "? shortcuts · / commands · @ files · ! shell · Esc Esc rewind"
    BUSY_HINT = ("Esc interrupts · Enter sends now (read at Claude's next step) · Ctrl+T queues for after"
                 " · settings and sessions stay available")

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="status-row"):
            yield Static(id="status")
            yield Button("Tasks: 0 · Agents: 0", id="tasks-switch")
            yield Button("Model ▾", id="model-switch")
            yield Button("Effort ▾", id="effort-switch")
            yield Button("manual ▾", id="mode-switch")
            yield Link("Actual balance: Console ↗", url=BILLING_URL, id="billing-status")
        with Horizontal(id="main-body"):
            yield ConversationScroll(id="conversation")
            yield WorkspaceSidebar(self.state.cwd, self.background_tasks, id="workspace-sidebar")
        with Vertical(id="slash-wrap"):
            yield Static("SLASH COMMANDS  ·  type to filter", id="slash-heading")
            yield OptionList(id="slash-menu")
        yield Static("↓ New output below · click or Ctrl+End to jump to the latest", id="jump-latest")
        yield Static(id="activity")
        with Horizontal(id="composer-row"):
            yield Static("❯", id="prompt-mark")
            yield Composer(placeholder="Message Claude…", id="composer", soft_wrap=True)
            with Horizontal(id="composer-buttons"):
                yield Button("☰ Menu", id="commands", tooltip="All actions (Ctrl+K)")
                yield Button("Queue", id="queue", tooltip="Send after the current response (Ctrl+T)")
                yield Button("Send", id="send", variant="primary", tooltip="Send (Enter)")
        with Horizontal(id="footer-row"):
            yield Static(self.DEFAULT_HINT, id="hint")
            yield Static(id="mode-hint")

    def on_mount(self) -> None:
        self.update_status()
        self.set_interval(1, self.refresh_task_timers)
        self.set_interval(0.25, self.refresh_activity)
        self.query_one("#composer", TextArea).focus()
        if self.initial_session:
            self.open_session(self.initial_session)
        elif self.pick_at_start:
            self.action_sessions()
        else:
            self.show_start_note()
            self.offer_last_session()
            if self.preload_commands:
                self.start_process(self._generation)

    def show_start_note(self) -> None:
        """A compact welcome card, in the spirit of Claude Code's."""
        card = Vertical(id="welcome")
        self.query_one("#conversation", VerticalScroll).mount(card)
        card.mount(Static(Text.assemble(
            ("✻ ", "bold #d97757"), ("Claude Credits", "bold #f4eee8"),
            ("  ·  Claude works in ", "#a99e96"), (core.display_path(self.state.cwd), "#d6cbc3"),
            ("\n/ commands · @ files · ! shell · ? shortcuts · Ctrl+K actions · F2 sessions\n"
             "Drop an image or press Ctrl+V to attach it", "#8f857e"))))
        if self.starting_balance is None:
            row = Horizontal(classes="billing-note tool")
            card.mount(row)
            row.mount(Static("Spending is tracked here; /balance USD estimates what is left · actual balance: "),
                      Link("Console ↗", url=BILLING_URL))

    def offer_last_session(self) -> None:
        session_id = core.load_last_session()
        info = get_session_info(session_id) if session_id else None
        if info is None and not core.LAST_SESSION.exists():
            try:
                info = next((session for session in list_sessions(
                    limit=20, include_worktrees=True)
                    if core.session_file(session.session_id) and session.cwd
                    and Path(session.cwd).is_dir()), None)
            except (OSError, ValueError, RuntimeError):
                info = None
            if info:
                session_id = info.session_id
        if info and info.cwd and not Path(info.cwd).is_dir():
            info = None
        self.last_session_id = session_id if info else None
        if info and self.state.session_id is None:
            self.query_one("#conversation", ConversationScroll).mount(StartupResumeCard(info))

    def clear_last_session_offer(self) -> None:
        self.last_session_id = None
        for card in self.query("#startup-resume"):
            card.remove()

    def update_status(self) -> None:
        cwd = self.state.cwd
        normalized = str(cwd).replace("\\", "/")
        if "/.claude/worktrees/" in normalized:
            project = normalized.split("/.claude/worktrees/", 1)[0].rsplit("/", 1)[-1]
            location = f"{project} › {cwd.name}"
        else:
            location = cwd.name or str(cwd)
            if self.size.width >= 190:
                location = middle_ellipsis(core.display_path(cwd), 56)
        balance = (f"estimated balance ${self.starting_balance - self.tool_spend:.4f}"
                   if self.starting_balance is not None else "")
        working = sum(run.busy for run in self.background_runs)
        background = f"  ·  ▶ {working} working in background" if working else ""
        if self.context_usage:
            percent = round(self.context_usage["percentage"])
            context = f"{'⚠ ' if percent >= 80 else ''}ctx {percent}%"
            background = f"  ·  {context}" + background
        if time.strftime("%Y-%m-%d") != self.spend_day:  # Past midnight: a new day starts.
            self.refresh_spend_today()
        # The session's title is in the header and its ID in this tooltip: keep room for money.
        if self.size.width < 120:
            status = (f"📁 {middle_ellipsis(cwd.name or str(cwd), 12 if self.size.width < 100 else 18)} · "
                      f"${self.tool_spend:.2f} here · ${self.spent_today:.2f} today"
                      + (f" · ▶ {working} bg" if working else ""))
        else:
            status = (f"📁 {location}  ·  spent here ${self.tool_spend:.4f}"
                      f"  ·  today ${self.spent_today:.4f}"
                      + (f"  ·  {balance}" if balance else "") + background)
        # The project stays visible where the prompt is typed, even when narrow.
        self.query_one("#composer-row", Horizontal).border_title = (
            "📁 " + middle_ellipsis(core.display_path(cwd), max(20, self.size.width - 12)))
        self.sub_title = self.current_title()
        status_widget = self.query_one("#status", Static)
        status_widget.update(status)
        status_widget.tooltip = (f"Claude works in: {cwd}\nSession: {self.state.session_id or 'new'}"
                                 f"\nSpent here (this window): ${self.tool_spend:.4f}"
                                 f"\nSpent today (all sessions in this tool): ${self.spent_today:.4f}"
                                 + (f"\n{working} other session(s) working in the background"
                                    if working else ""))
        self.query_one("#mode-switch", Button).label = f"{self.state.permission_mode} ▾"
        model = core.model_label(self.state.model, self.model_catalog, self.active_model)
        effort = core.effort_label(self.state.effort)
        wide = self.size.width >= 150
        model_switch = self.query_one("#model-switch", Button)
        # Narrow terminals keep every control visible by dropping the prefixes.
        model_switch.label = (f"Model: {model} ▾" if wide else
                              f"{model.removesuffix(' (default)')} ▾")
        model_switch.tooltip = f"Model: {model}\nClick or type /model to change"
        effort_switch = self.query_one("#effort-switch", Button)
        effort_switch.label = (f"Effort: {effort} ▾" if wide else
                               f"effort {effort.removesuffix(' (default)')} ▾")
        effort_switch.tooltip = f"Reasoning effort: {effort}\nClick or type /effort to change"
        self.query_one("#billing-status", Link).text = (
            "Actual balance: Console ↗" if wide else "Console ↗")
        badge = MODE_BADGES.get(self.state.permission_mode)
        mode_hint = self.query_one("#mode-hint", Static)
        mode_hint.update(f"{badge or 'ask before actions'} · shift+tab")
        mode_hint.set_class(bool(badge), "active")
        self.query_one("#send", Button).label = "Send now" if self.busy else "Send"
        self.query_one("#queue", Button).display = self.busy
        queued = len(self.queued_prompts)
        self.query_one("#queue", Button).label = f"Queue {queued}" if queued else "Queue"
        if not self.slash_visible:
            self.query_one("#hint", Static).update(self.idle_hint())
        active_tasks = [task for task in self.background_tasks.values()
                        if task.get("status") not in FINISHED_TASK_STATES]
        task_count = sum(task_kind(task) == "Task" for task in active_tasks)
        agent_count = len(active_tasks) - task_count
        tasks_switch = self.query_one("#tasks-switch", Button)
        tasks_switch.label = f"Tasks: {task_count} · Agents: {agent_count}"
        todos = [todo for todo in self.todos if isinstance(todo, dict)]
        if todos:
            done = sum(todo.get("status") == "completed" for todo in todos)
            tasks_switch.label = f"Plan {done}/{len(todos)} · " + str(tasks_switch.label)
        # Only take room in the status bar when there is background work to see.
        tasks_switch.display = bool(active_tasks or self.todos)
        self.refresh_activity()

    def current_title(self) -> str:
        """The session's title for the header; Claude names sessions after a few turns."""
        session_id = self.state.session_id
        if not session_id:
            return "New conversation"
        cached_id, checked_at, title = self._title_cache
        if cached_id != session_id or time.monotonic() - checked_at > 30:
            try:
                title = self.session_title(session_id)
            except (OSError, ValueError, RuntimeError):
                title = f"session {session_id[:8]}"
            self._title_cache = (session_id, time.monotonic(), title)
        return title

    def refresh_task_timers(self) -> None:
        if not any(task.get("status") not in FINISHED_TASK_STATES for task in self.background_tasks.values()):
            return
        sidebar = self.query_one("#workspace-sidebar", WorkspaceSidebar)
        if sidebar.mode == "tasks" and sidebar.has_class("visible"):
            sidebar.refresh_tasks()
        if isinstance(self.screen, TaskPanel) and self.screen.query("#task-list"):
            self.screen.refresh_tasks()

    def on_resize(self, event: events.Resize) -> None:
        if self.is_mounted:
            self.update_status()

    def add_note(self, value: str, style: str = "tool") -> None:
        self.query_one("#conversation", VerticalScroll).mount(Static(value, classes=style))
        self.scroll_if_following()

    def add_billing_note(self, prefix: str, style: str = "tool") -> None:
        row = Horizontal(classes=f"billing-note {style}")
        self.query_one("#conversation", VerticalScroll).mount(row)
        row.mount(Static(f"{prefix} · actual balance: "))
        row.mount(Link("Console ↗", url=BILLING_URL))
        self.scroll_if_following()

    def add_message(self, role: str, value: str, label: str | None = None) -> Markdown:
        area = self.query_one("#conversation", VerticalScroll)
        classes = "user" if role == "user" else "assistant"
        area.mount(Static(label or ("You" if role == "user" else "Claude"),
                          classes=f"speaker {classes}-label"))
        widget = ChatMarkdown(value or " ", classes=f"message {classes}-message", open_links=False)
        area.mount(widget)
        self.scroll_if_following()
        return widget

    async def on_markdown_link_clicked(self, event: Markdown.LinkClicked) -> None:
        path = local_link_path(event.href, self.state.cwd)
        if path:
            await self.query_one("#workspace-sidebar", WorkspaceSidebar).reveal_file(path)
        elif urlsplit(event.href).scheme in {"http", "https", "mailto"}:
            self.open_url(event.href)
        else:
            self.notify("Linked local file not found.")

    def on_markdown_table_of_contents_updated(self, event: Markdown.TableOfContentsUpdated) -> None:
        for table in event.markdown.query("MarkdownTableContent"):
            columns = len(table.headers)
            if columns > 1:
                table.styles.grid_columns = " ".join("1fr" for _ in range(columns))

    def scroll_if_following(self) -> None:
        self.query_one("#conversation", ConversationScroll).follow_end()

    def action_older(self) -> None:
        if self.slash_visible:
            self.move_slash(-8)
            return
        self.query_one("#conversation", VerticalScroll).scroll_page_up()

    def action_newer(self) -> None:
        if self.slash_visible:
            self.move_slash(8)
            return
        self.query_one("#conversation", VerticalScroll).scroll_page_down()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if isinstance(event.button, CopyButton):
            self.copy_selected(event.button.text)
            self.notify("Answer copied", timeout=2)
        elif event.button.id in ("send", "queue"):
            self.screen.clear_selection()
            self.action_send(queue=event.button.id == "queue")
            self.query_one("#composer", Composer).focus()
        elif event.button.id == "commands":
            self.action_command_menu()
        elif event.button.id == "mode-switch":
            self.push_screen(ModePicker(self.state.permission_mode), self.set_permission_mode)
        elif event.button.id == "model-switch":
            self.choose_model()
        elif event.button.id == "effort-switch":
            self.choose_effort()
        elif event.button.id == "tasks-switch":
            self.action_tasks()
        elif event.button.id == "startup-resume-button" and self.last_session_id:
            self.open_session(self.last_session_id)
        elif event.button.id == "startup-browse-button":
            self.action_sessions()

    def action_command_menu(self) -> None:
        self.push_screen(ActionHub(), self.action_chosen)

    def action_slash_commands(self) -> None:
        composer = self.query_one("#composer", Composer)
        composer.load_text("/")
        self.slash_dismissed = False
        self.refresh_slash()
        composer.focus()

    def action_chosen(self, action: str | None) -> None:
        if action is None:
            self.query_one("#composer", Composer).focus()
        elif action.startswith("sessions-"):
            self.show_sessions(action.removeprefix("sessions-"))
        elif action == "session-current":
            if self.state.session_id:
                self.show_session_details(self.state.session_id)
            else:
                self.add_note("No active session yet. Send a message or browse saved sessions.")
        elif action == "session-inspect":
            self.show_sessions("all", "inspect")
        elif action == "fork-current":
            if self.state.session_id:
                self.fork_selected_session(self.state.session_id)
            else:
                self.add_note("No active session to fork yet.")
        elif action == "fork-choose":
            self.show_sessions("all", "fork")
        elif action in ("rename", "tag"):
            self.prompt_session_metadata(action)
        elif action == "untag":
            self.save_session_metadata("tag", None)
        elif action == "copy-id":
            if self.state.session_id:
                self.copy_selected(self.state.session_id)
                self.add_note("Session ID copied.")
            else:
                self.add_note("No active session yet.")
        elif action == "new":
            self.command("/new")
        elif action == "rewind":
            self.action_rewind()
        elif action == "export":
            self.export_conversation()
        elif action == "context":
            self.show_context()
        elif action == "compact":
            self.submit_prompt("/compact", "/compact")
        elif action == "new-elsewhere":
            self.push_screen(TextPrompt("Project directory for the new session",
                                        core.display_path(self.state.cwd)),
                             lambda value: self.command(f"/cwd {value}") if value else None)
        elif action == "slash":
            self.action_slash_commands()
        elif action == "tasks":
            self.action_tasks()
        elif action == "files":
            self.action_files()
        elif action == "mcp":
            self.action_mcp()
        elif action == "skills":
            self.action_skills()
        elif action == "terminal":
            self.open_terminal()
        elif action == "refresh-commands":
            if self.busy or self.has_running_work():
                self.restart_worker("Refreshing Claude commands")
            else:
                self.close_process()
                self.reload_command_catalog()
                self.add_note("Refreshing Claude commands for this project.")
        elif action in ("cost", "copy"):
            self.command("/" + action)
        elif action == "mode":
            self.push_screen(ModePicker(self.state.permission_mode), self.set_permission_mode)
        elif action == "awake":
            self.command("/awake off" if self.state.keep_awake else "/awake on")
        elif action == "model":
            self.choose_model()
        elif action == "effort":
            self.choose_effort()
        elif action == "output-style":
            self.choose_output_style()
        elif action == "cwd":
            composer = self.query_one("#composer", Composer)
            composer.load_text("/cwd ")
            composer.focus()
        elif action == "billing":
            self.open_url(BILLING_URL)
        elif action == "auth-status":
            from .auth import source
            _, key_source = source()
            self.add_note(f"API key source: {key_source or 'not configured'}")
        elif action in {"auth-login", "auth-logout"}:
            self.command("/auth " + action.removeprefix("auth-"))
        elif action == "docs":
            self.open_url("https://aglingael.github.io/claude-credits-cli/")
        elif action == "help":
            self.push_screen(HelpScreen())
        elif action == "help-note":
            self.add_note("Shortcuts: Enter send · Shift+Enter newline · Ctrl+K actions · "
                          "/ commands · Tab controls · F2 sessions · Page Up/Down scroll · "
                          "Mouse selection copies automatically · Shift+arrows select prompt text · "
                          "Alt+C or F8 copies it · Ctrl+Shift+A selects all · "
                          "Drop an image file or Ctrl+V (macOS) attaches an image · "
                          "While Claude works: Enter sends now, Ctrl+T queues for after · "
                          "Shift+Tab cycles permission modes · @ mentions files · !cmd runs a shell command · "
                          "Esc interrupts · "
                          "Ctrl+C interrupt (twice to force) or quit when idle · Ctrl+Q quit")

    def set_permission_mode(self, mode: str | None) -> None:
        if mode is not None:
            self.apply_setting("permission_mode", mode)
        self.query_one("#composer", Composer).focus()

    def model_entry(self) -> dict:
        return next((item for item in self.model_catalog
                     if item.get("value") == (self.state.model or "default")), {})

    def model_choices(self) -> list[tuple[str, str, str]]:
        choices = [(item["value"], item.get("displayName") or core.pretty_model(item["value"]),
                    " ".join(str(item.get("description") or "").split())[:90])
                   for item in self.model_catalog]
        current = self.state.model or "default"
        if current not in {value for value, _, _ in choices}:
            choices.append((current, core.model_label(current, self.model_catalog),
                            "Currently selected custom model"))
        return choices

    def effort_choices(self) -> list[tuple[str, str, str]]:
        levels = self.model_entry().get("supportedEffortLevels") or core.EFFORT_LEVELS
        return [("default", f"Default ({core.default_effort()})", "Let Claude Code decide")] + [
            (level, level, EFFORT_HELP.get(level, "")) for level in levels]

    def choose_model(self) -> None:
        choices = self.model_choices() + [
            ("__custom__", "Other model ID…", "Type a full ID, such as claude-sonnet-4-5")]
        in_use = core.model_label(self.state.model, self.model_catalog, self.active_model)
        note = "" if self.command_catalog_ready else " · refreshing Claude's model list…"
        self.push_screen(ChoicePicker("Model", f"In use: {in_use}{note}", choices,
                                      self.state.model or "default"), self.model_chosen)

    def model_chosen(self, value: str | None) -> None:
        if value == "__custom__":
            self.push_screen(TextPrompt("Model ID", self.state.model or ""),
                             lambda model: self.model_chosen(model) if model else None)
            return
        if value is not None:
            self.apply_setting("model", None if value == "default" else value)
        self.query_one("#composer", Composer).focus()

    def choose_effort(self) -> None:
        model = core.model_label(self.state.model, self.model_catalog, self.active_model)
        subtitle = f"In use: {core.effort_label(self.state.effort)} · model {model}"
        if self.model_entry().get("supportsEffort") is False:
            subtitle += " · this model ignores effort"
        self.push_screen(ChoicePicker("Reasoning effort", subtitle, self.effort_choices(),
                                      self.state.effort or "default"), self.effort_chosen)

    def effort_chosen(self, value: str | None) -> None:
        if value is not None:
            self.apply_setting("effort", None if value == "default" else value)
        self.query_one("#composer", Composer).focus()

    def apply_setting(self, field: str, value: str | None, quiet: bool = False) -> None:
        """Change model, effort, or permissions without cutting off any work."""
        if getattr(self.state, field) == value:
            return
        setattr(self.state, field, value)
        if field == "model":
            self.active_model = None
        self.save_current_settings()
        label = {"model": "Model", "effort": "Effort", "permission_mode": "Permission mode",
                 "output_style": "Output style"}[field]
        shown = (core.model_label(value, self.model_catalog) if field == "model" else
                 core.effort_label(value) if field == "effort" else value or "default")
        live = ({"type": "set_model", "model": value} if field == "model" else
                {"type": "set_permission_mode", "mode": value} if field == "permission_mode" else None)
        if live is not None and self.worker_request(live):
            # Claude Code switches these on the running session, even mid-response.
            if not quiet:
                self.add_note(f"{label}: {shown} · applied now")
        else:
            self.restart_worker(f"{label}: {shown}")
        self.update_status()

    def restart_worker(self, reason: str) -> None:
        """Reload Claude for a change, waiting for any work in progress to end."""
        if self.busy or self.has_running_work():
            self.restart_after_turn = True
            self.add_note(f"{reason} · applies when the current work ends")
        else:
            self.close_process()
            self.add_note(f"{reason} · applies from the next request")

    def save_current_settings(self) -> None:
        core.save_session_settings(self.state.session_id,
                                   permission_mode=self.state.permission_mode,
                                   model=self.state.model, effort=self.state.effort,
                                   output_style=self.state.output_style)

    def style_choices(self) -> list[tuple[str, str, str]]:
        styles = self.output_styles or ["default", *[name for name in STYLE_HELP if name != "default"]]
        return [(name, name, STYLE_HELP.get(name, "Custom output style")) for name in styles]

    def choose_output_style(self) -> None:
        current = self.state.output_style or "default"
        self.push_screen(ChoicePicker("Output style", f"In use: {current} · applies once current work ends",
                                      self.style_choices(), current),
                         lambda value: self.output_style_chosen(value) if value else None)

    def output_style_chosen(self, value: str) -> None:
        known = {name.casefold(): name for name, _, _ in self.style_choices()}
        name = known.get(value.casefold())
        if name is None:
            self.add_note("Output styles: " + ", ".join(known.values()))
            return
        self.apply_setting("output_style", None if name == "default" else name)

    def action_tasks(self) -> None:
        self.query_one("#workspace-sidebar", WorkspaceSidebar).show_mode("tasks")

    def action_files(self) -> None:
        sidebar = self.query_one("#workspace-sidebar", WorkspaceSidebar)
        if sidebar.mode == "files" and sidebar.has_class("visible"):
            sidebar.hide()
        else:
            sidebar.set_root(self.state.cwd)
            sidebar.clear_link()
            sidebar.show_mode("files", toggle=False)

    def open_terminal(self, command: str = "", auto_run: bool = False) -> None:
        if isinstance(self.screen, TerminalPanel):
            if command:
                self.screen.query_one("#terminal-command", TextArea).load_text(command)
            if auto_run:
                self.screen.run_command()
            return
        self.push_screen(TerminalPanel(self.state.cwd, command, auto_run))

    def new_terminal_tab(self, command: str, *, origin: str = "user",
                         status: str = "starting") -> str:
        run_id = uuid4().hex
        self.terminal_runs[run_id] = {"command": command, "origin": origin,
                                      "status": status, "chunks": [], "exit_code": None}
        self.terminal_selected = run_id
        return run_id

    def terminal_request(self, request: dict) -> bool:
        try:
            if self.state.process is None or self.state.process.poll() is not None:
                self.start_process(self._generation)
            self.state.process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
            self.state.process.stdin.flush()
            return True
        except (OSError, AttributeError) as error:
            self.add_note(f"Terminal worker unavailable: {error}", "cost")
            return False

    def run_terminal_command(self, command: str) -> str:
        run_id = self.new_terminal_tab(command)
        if not self.terminal_request({"type": "terminal_run", "run_id": run_id,
                                      "command": command}):
            self.terminal_runs[run_id]["status"] = "failed"
        return run_id

    def receive_terminal_event(self, event: dict, owner=None) -> None:
        run_id = str(event.get("run_id", ""))
        if not run_id:
            return
        kind = event.get("type")
        if kind == "terminal_started":
            run = self.terminal_runs.setdefault(run_id, {
                "command": event.get("command", ""), "origin": event.get("origin", "user"),
                "status": "starting", "chunks": [], "exit_code": None})
            run["status"] = "running"
            if owner is not None:
                run["owner"] = owner  # The Claude process whose worker runs this job.
            if event.get("origin") == "claude":
                self.terminal_selected = run_id
                self.open_terminal()
        else:
            run = self.terminal_runs.get(run_id)
            if run is None:
                return
            if kind == "terminal_output":
                run["chunks"].append(str(event.get("text", "")))
                if len(run["chunks"]) > 2000:
                    del run["chunks"][:len(run["chunks"]) - 2000]
            elif kind == "terminal_finished":
                run["exit_code"] = event.get("exit_code")
                run["status"] = "completed" if event.get("exit_code") == 0 else "failed"
                if event.get("error"):
                    run["chunks"].append(str(event["error"]))
        if isinstance(self.screen, TerminalPanel):
            self.screen.receive_event(event)

    def request_mcp_status(self, detail: str | None = None) -> None:
        try:
            if self.state.process is None or self.state.process.poll() is not None:
                self.start_process(self._generation)
            self.state.process.stdin.write(json.dumps({"type": "mcp_status", "tool_detail": detail}) + "\n")
            self.state.process.stdin.flush()
        except (OSError, AttributeError) as error:
            self.add_note(f"Could not check MCP servers: {error}", "cost")

    def action_mcp(self) -> None:
        self.push_screen(McpPanel(self.mcp_servers), self.mcp_panel_action)
        self.request_mcp_status()

    def mcp_panel_action(self, choice: tuple[str, str | None] | None) -> None:
        if choice is None:
            self.query_one("#composer", Composer).focus()
            return
        action, name = choice
        if action == "terminal":
            self.open_terminal()
        elif action == "add-url":
            self.push_screen(TextPrompt("Connector name"),
                             lambda value: self.push_screen(TextPrompt("MCP server URL"),
                                 lambda url: self.mcp_capture(["add", "--transport", "http", value, url])
                                 if value and url else None) if value else None)
        elif action == "add-command":
            self.push_screen(TextPrompt("Connector name"),
                             lambda value: self.push_screen(TextPrompt("Server command and arguments"),
                                 lambda command: self.mcp_add_command(value, command)
                                 if value and command else None) if value else None)
        elif action == "refresh":
            self.action_mcp()
        elif name and action == "login":
            self.command(f"/mcp login {name}")
            self.action_mcp()
        elif name and action in {"reconnect", "toggle"}:
            item = next((entry for entry in self.mcp_servers if entry.get("name") == name), {})
            command = ("reconnect" if action == "reconnect" else
                       "enable" if item.get("status") == "disabled" else "disable")
            self.command(f"/mcp {command} {name}")
            self.action_mcp()
        elif name and action in {"logout", "remove"}:
            self.mcp_capture([action, name])

    def mcp_capture(self, arguments: list[str]) -> None:
        from .mcp_config import capture, command as mcp_command
        try:
            if "--client-secret" in arguments:
                with self.suspend():
                    status = mcp_command(arguments)
                output = "MCP command completed." if status == 0 else "MCP command failed."
            else:
                status, output = capture(arguments, self.state.cwd)
            self.add_note(output or f"MCP command exited with status {status}.",
                          "tool" if status == 0 else "cost")
            if status != 0:
                self.notify((output or "MCP command failed.")[:240], severity="error")
            if status == 0 and arguments[0] not in {"list", "get", "help"}:
                self.restart_worker("Connector change")
        except (OSError, ValueError) as error:
            self.add_note(f"MCP: {error}", "cost")
        self.action_mcp()

    def mcp_add_command(self, name: str, command: str) -> None:
        try:
            arguments = shlex.split(command)
            if not arguments:
                raise ValueError("A server command is required.")
            self.mcp_capture(["add", name, "--", *arguments])
        except ValueError as error:
            self.add_note(f"MCP command: {error}", "cost")

    def skills_command(self, value: str) -> None:
        from .skills import install, remove
        try:
            parts = shlex.split(value)
            if not parts or parts[0] == "list":
                self.action_skills()
                return
            if parts[0] in {"help", "--help"}:
                self.add_note("Skills: /skills list · /skills install SOURCE [--scope project] "
                              "[--subdir PATH] [--name NAME] · /skills remove NAME "
                              "[--scope project].")
                return
            if parts[0] == "install":
                if len(parts) == 1:
                    self.push_screen(TextPrompt("Skill directory or Git repository URL"),
                                     lambda source: self.skills_install(source) if source else None)
                    return
                source, rest = parts[1], parts[2:]
                options = {"scope": "user", "subdir": "", "name": None}
                while rest:
                    flag = rest.pop(0)
                    if flag not in {"--scope", "--subdir", "--name"} or not rest:
                        raise ValueError("Use --scope user|project, --subdir PATH, or --name NAME.")
                    options[flag[2:]] = rest.pop(0)
                if options["scope"] not in {"user", "project"}:
                    raise ValueError("Skill scope must be user or project.")
                path = install(source, cwd=self.state.cwd, **options)
                self.restart_worker(f"Installed skill {path.name}")
                return
            if parts[0] == "remove":
                if len(parts) == 1:
                    self.push_screen(TextPrompt("Installed skill name to remove"),
                                     lambda name: self.skills_command("remove " + shlex.quote(name))
                                     if name else None)
                    return
                if len(parts) not in (2, 4) or (len(parts) == 4 and parts[2] != "--scope"):
                    raise ValueError("Usage: /skills remove NAME [--scope user|project].")
                scope = parts[3] if len(parts) == 4 else "user"
                if scope not in {"user", "project"}:
                    raise ValueError("Skill scope must be user or project.")
                remove(parts[1], scope, self.state.cwd)
                self.restart_worker(f"Removed skill {parts[1]}")
                return
            raise ValueError("Usage: /skills [list|install SOURCE|remove NAME].")
        except (OSError, ValueError) as error:
            self.add_note(f"Skills: {error}", "cost")

    def skills_install(self, source: str) -> None:
        self.skills_command("install " + shlex.quote(source))

    def action_skills(self) -> None:
        from .skills import list_skills
        self.push_screen(SkillsPanel(list_skills(self.state.cwd)), self.skills_panel_action)

    def skills_panel_action(self, choice: tuple[str, str, str] | None) -> None:
        if choice is None:
            return
        action, name, scope = choice
        if action == "install":
            self.push_screen(TextPrompt("Skill directory or Git repository URL"),
                             lambda source: self.install_skill_from_panel(source, scope) if source else None)
        elif action == "remove":
            self.skills_command(f"remove {shlex.quote(name)} --scope {scope}")
            self.action_skills()
        elif action == "preview":
            from .skills import list_skills
            item = next((item for item in list_skills(self.state.cwd)
                         if item[0] == name and item[1] == scope), None)
            if item:
                self.open_project_file(item[3] / "SKILL.md")

    def install_skill_from_panel(self, source: str, scope: str) -> None:
        self.skills_command(f"install {shlex.quote(source)} --scope {scope}")
        self.action_skills()

    def open_project_file(self, path: Path) -> None:
        root = self.state.cwd if path.resolve().is_relative_to(self.state.cwd.resolve()) else path.parent
        self.push_screen(FilePanel(root, path))

    def stop_background_task(self, task_id: str) -> None:
        process = self.state.process
        if process is None or process.poll() is not None:
            self.notify("The Claude process is no longer running.")
            return
        try:
            process.stdin.write(json.dumps({"type": "stop_task", "task_id": task_id}) + "\n")
            process.stdin.flush()
            self.add_note(f"Stopping background task {task_id}…")
        except (BrokenPipeError, OSError, AttributeError):
            self.notify("Could not stop the task.")

    def prompt_session_metadata(self, kind: str) -> None:
        if not self.state.session_id:
            self.add_note("No active session yet.")
            return
        session = get_session_info(self.state.session_id)
        initial = ((session.custom_title if kind == "rename" else session.tag) or "") if session else ""
        title = "Rename current session" if kind == "rename" else "Tag current session"
        self.push_screen(TextPrompt(title, initial),
                         lambda value: self.save_session_metadata(kind, value) if value else None)

    def save_session_metadata(self, kind: str, value: str | None) -> None:
        session_id = self.state.session_id
        if not session_id:
            self.add_note("No active session yet.")
            return
        info = get_session_info(session_id)
        if info is None:
            self.add_note("Session metadata is unavailable.")
            return
        try:
            if kind == "rename":
                rename_session(session_id, value, directory=info.cwd or None)
            else:
                tag_session(session_id, value, directory=info.cwd or None)
        except (OSError, ValueError, RuntimeError) as error:
            self.add_note(f"Could not update session: {error}", "cost")
            return
        self.add_note("Session renamed." if kind == "rename" else
                      ("Session tag updated." if value else "Session tag removed."))

    def show_sessions(self, scope: str = "all", purpose: str = "resume", query: str = "") -> None:
        self.push_screen(SessionPicker(scope, purpose, query),
                         lambda session_id: self.session_action_chosen(session_id, purpose))

    def session_action_chosen(self, session_id: str | None, purpose: str) -> None:
        if not session_id:
            return
        if purpose == "resume":
            self.open_session(session_id)
        elif purpose == "inspect":
            self.show_session_details(session_id)
        elif purpose == "fork":
            self.fork_selected_session(session_id)

    def show_session_details(self, session_id: str) -> None:
        session = get_session_info(session_id)
        if session is None:
            self.add_note("Session metadata is unavailable.")
            return
        state = (("Responding" if self.busy else "Ready") if session_id == self.state.session_id else
                 "Working in the background" if session_id in self.working_session_ids() else "Saved")
        self.push_screen(SessionDetails(session, state),
                         lambda action: self.session_details_chosen(action, session_id))

    def session_details_chosen(self, action: str | None, session_id: str) -> None:
        if action == "resume":
            self.open_session(session_id)
        elif action == "fork":
            self.fork_selected_session(session_id)

    def fork_selected_session(self, session_id: str) -> None:
        if session_id in self.working_session_ids():
            self.notify("Wait for this session's response to finish before forking it.")
            return
        session = get_session_info(session_id)
        if session is None:
            self.add_note("Session metadata is unavailable; cannot fork.")
            return
        try:
            result = fork_session(session_id, directory=session.cwd or None)
        except (OSError, ValueError, RuntimeError) as error:
            self.add_note(f"Could not fork session: {error}", "cost")
            return
        source_settings = ({"permission_mode": self.state.permission_mode,
                            "model": self.state.model, "effort": self.state.effort}
                           if session_id == self.state.session_id else
                           core.load_session_settings(session_id))
        core.save_session_settings(result.session_id, **source_settings)
        self.open_session(result.session_id)
        self.add_note(f"Forked from {session_id[:8]} · original session preserved.")

    def reload_command_catalog(self) -> None:
        self.sdk_commands.clear()
        self.sdk_descriptions.clear()
        self.terminal_commands.clear()
        self.command_catalog_ready = False
        if self.preload_commands:
            self.start_process(self._generation)

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if event.text_area.id == "composer":
            self.refresh_slash()

    def slash_suggestions(self, prompt: str) -> list[tuple[str, str, str, bool]]:
        """Completions as (shown, description, replacement text, keep the menu open).

        Commands matching a partial command, values for /model, /effort, /mode,
        or project files after @.
        """
        mention = re.search(r"(?:^|\s)@([^\s@]*)$", prompt)
        if mention and not (prompt.startswith("/") and " " not in prompt):
            return self.mention_suggestions(prompt, mention.group(1))
        if "\n" in prompt or not prompt.startswith("/"):
            return []
        command, space, value = prompt.partition(" ")
        if space:
            return self.argument_suggestions(command, value)
        commands = set(self.COMMAND_HELP) | set(self.CLAUDE_HELP) | (self.sdk_commands - {"/artifacts"})
        matches = sorted(
            (command for command in commands
             if command.startswith(prompt) and not command.startswith("/_")),
            key=lambda command: (0 if command in self.COMMAND_HELP else
                                 1 if command in self.CLAUDE_HELP else 2,
                                 command.casefold()),
        )
        suggestions = []
        for command in matches:
            description = (self.COMMAND_HELP.get(command) or self.sdk_descriptions.get(command)
                           or self.CLAUDE_HELP.get(command) or "Claude command")
            if command in self.terminal_commands and command not in self.COMMAND_HELP:
                description = "Claude terminal command · may require Claude CLI"
            # /model, /effort, and /mode stay open to list their values.
            suggestions.append((command, description, command + " ", command in VALUE_COMMANDS))
        return suggestions

    def argument_suggestions(self, command: str, value: str) -> list[tuple[str, str, str, bool]]:
        """Known values for a command's arguments, like Claude Code's completions."""
        def options(choices, prefix: str = "") -> list[tuple[str, str, str, bool]]:
            # choices: (value, title, description); filtered by what was typed.
            typed = value[len(prefix):]
            return [(f"{command} {prefix}{choice}", f"{title} · {description}" if description else title,
                     f"{command} {prefix}{choice}", False)
                    for choice, title, description in choices
                    if choice.casefold().startswith(typed.casefold())
                    or typed and typed.casefold() in title.casefold()]

        words = value.split(" ")
        if command == "/model" and len(words) == 1:
            return options(self.model_choices())
        if command == "/effort" and len(words) == 1:
            return options(self.effort_choices())
        if command == "/mode" and len(words) == 1:
            return options(ModePicker.MODES)
        if command == "/output-style" and len(words) == 1:
            return options(self.style_choices())
        if command == "/awake" and len(words) == 1:
            return options([("on", "on", "Prevent idle sleep while Claude works"),
                            ("off", "off", "Allow idle sleep"), ("status", "status", "Show the setting")])
        if command == "/auth" and len(words) == 1:
            return options([("status", "status", "Where the API key comes from"),
                            ("login", "login", "Save or replace the API key"),
                            ("logout", "logout", "Remove the saved key")])
        if command in ("/resume", "/fork") and len(words) == 1:
            # Show titles, insert IDs.
            return [(title, description, f"{command} {session_id}", False)
                    for session_id, title, description in self.session_choices()
                    if not value or session_id.startswith(value)
                    or value.casefold() in f"{title} {description}".casefold()]
        if command == "/cwd" and len(words) == 1:
            return self.directory_suggestions(command, value)
        if command == "/mcp":
            servers = [(item.get("name", ""), item.get("name", ""), item.get("status", ""))
                       for item in self.mcp_servers if item.get("name")]
            if len(words) == 1:
                return options([(name, name, description) for name, description in MCP_SUBCOMMANDS])
            if len(words) == 2 and words[0] in {"reconnect", "enable", "disable", "tools", "remove",
                                                "login", "logout", "get"}:
                return options(servers, words[0] + " ")
        if command == "/skills":
            if len(words) == 1:
                return options([("list", "list", "Browse installed skills"),
                                ("install", "install", "Install from a folder or Git URL"),
                                ("remove", "remove", "Remove an installed skill")])
            if len(words) == 2 and words[0] == "remove":
                from .skills import list_skills
                return options([(name, name, f"{scope} · {description}")
                                for name, scope, description, _ in list_skills(self.state.cwd)], "remove ")
        return []

    def session_choices(self) -> list[tuple[str, str, str]]:
        """Recent sessions for /resume and /fork, cached briefly (it reads disk)."""
        cached_at, choices = self.session_cache
        if time.monotonic() - cached_at > 30:
            try:
                sessions = list_sessions(limit=40, include_worktrees=True)
            except (OSError, ValueError, RuntimeError):
                sessions = []
            choices = []
            for session in sessions:
                title = " ".join((getattr(session, "custom_title", None) or session.summary
                                  or "(untitled)").split())[:48]
                when = datetime.fromtimestamp(session.last_modified / 1000).strftime("%d %b %H:%M")
                choices.append((session.session_id, title,
                                f"{when} · {Path(session.cwd or '?').name}"))
            self.session_cache = (time.monotonic(), choices)
        return choices

    def directory_suggestions(self, command: str, value: str) -> list[tuple[str, str, str, bool]]:
        """Folders for /cwd: recent projects first, then the typed path's subfolders."""
        if not value:
            seen, results = set(), []
            try:
                recent = list_sessions(limit=60, include_worktrees=False)
            except (OSError, ValueError, RuntimeError):
                recent = []
            for session in recent:
                cwd = session.cwd
                if cwd and cwd not in seen and Path(cwd).is_dir():
                    seen.add(cwd)
                    shown = core.display_path(cwd)
                    results.append((shown, "recent project", f"{command} {shown}", False))
            return results[:15] + [("~/", "home folder", f"{command} ~/", True)]
        base = Path(value).expanduser()
        parent, stem = (base, "") if value.endswith(("/", os.sep)) else (base.parent, base.name)
        try:
            folders = sorted(child for child in parent.iterdir()
                             if child.is_dir() and child.name.casefold().startswith(stem.casefold())
                             and (stem.startswith(".") or not child.name.startswith(".")))[:40]
        except OSError:
            return []
        typed_parent = value[:len(value) - len(stem)]
        return [(typed_parent + folder.name + "/", "folder", f"{command} {typed_parent}{folder.name}/", True)
                for folder in folders]

    def project_files(self) -> list[str]:
        """Project files and folders for @ mentions, refreshed every 30 seconds."""
        cwd, cached_at, files = self.file_index
        if cwd == self.state.cwd and time.monotonic() - cached_at < 30:
            return files
        names: list[str] = []
        try:
            listing = subprocess.run(
                ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                cwd=self.state.cwd, capture_output=True, text=True, timeout=3)
            if listing.returncode == 0:
                names = listing.stdout.splitlines()[:50_000]
        except (OSError, subprocess.SubprocessError):
            pass
        if not names:  # Not a Git repository: walk it, skipping bulky folders.
            skip = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next"}
            for root, folders, filenames in os.walk(self.state.cwd):
                folders[:] = sorted(folder for folder in folders if folder not in skip)
                base = Path(root).relative_to(self.state.cwd)
                names += [(base / name).as_posix() for name in sorted(filenames)]
                if len(names) > 20_000:
                    break
        folders = {parent.as_posix() + "/" for name in names for parent in Path(name).parents
                   if parent != Path(".")}
        files = sorted(folders) + names
        self.file_index = (self.state.cwd, time.monotonic(), files)
        return files

    def mention_suggestions(self, prompt: str, query: str) -> list[tuple[str, str, str, bool]]:
        needle = query.casefold()
        ranked = sorted(
            (path for path in self.project_files() if needle in path.casefold()),
            key=lambda path: (not Path(path.rstrip("/")).name.casefold().startswith(needle),
                              path.count("/"), len(path)))[:60]
        before = prompt[:len(prompt) - len(query) - 1]
        return [("@" + path, "folder" if path.endswith("/") else "file",
                 f"{before}@{path}" + ("" if path.endswith("/") else " "), path.endswith("/"))
                for path in ranked]

    def refresh_slash(self) -> None:
        prompt = self.query_one("#composer", Composer).text
        self.query_one("#composer-row", Horizontal).set_class(prompt.startswith("!"), "shell-mode")
        if self.slash_dismissed and prompt != self.slash_dismissed_text:
            self.slash_dismissed = False
        suggestions = [] if self.slash_dismissed else self.slash_suggestions(prompt)
        menu = self.query_one("#slash-menu", OptionList)
        menu.clear_options()
        self.slash_matches = [shown for shown, _, _, _ in suggestions]
        self.slash_choices = [(replacement, keep_open) for _, _, replacement, keep_open in suggestions]
        width = max(20, min(60, max((len(text) for text in self.slash_matches), default=0) + 1))
        for shown, description, _, _ in suggestions:
            menu.add_option(Option(f"{middle_ellipsis(shown, width):<{width}} {description[:95]}"))
        self.slash_visible = bool(suggestions)
        self.query_one("#slash-wrap", Vertical).set_class(self.slash_visible, "visible")
        if suggestions:
            menu.highlighted = 0
            kind = ("files" if suggestions[0][0].startswith("@") else
                    "values" if " " in prompt else "commands")
            status = (f"{len(suggestions)} {kind} · ↑↓ navigate · Page Up/Down scroll · "
                      "Enter/Tab insert into the prompt"
                      + (" · loading Claude commands…" if not self.command_catalog_ready
                         and kind == "commands" else ""))
            self.query_one("#hint", Static).update(status)
        else:
            self.query_one("#hint", Static).update(self.idle_hint())

    def hide_slash(self) -> None:
        self.slash_visible = False
        self.slash_dismissed = True
        self.slash_dismissed_text = self.query_one("#composer", Composer).text
        self.query_one("#slash-wrap", Vertical).remove_class("visible")
        self.query_one("#hint", Static).update(self.idle_hint())

    def move_slash(self, offset: int) -> None:
        menu = self.query_one("#slash-menu", OptionList)
        if self.slash_matches:
            menu.highlighted = (menu.highlighted + offset) % len(self.slash_matches)

    def action_slash_next_page(self) -> None:
        if self.slash_visible:
            self.move_slash(8)

    def action_slash_previous_page(self) -> None:
        if self.slash_visible:
            self.move_slash(-8)

    def idle_hint(self) -> str:
        composer = next(iter(self.query("#composer")), None)
        if composer is not None and composer.text.startswith("!"):
            return "! shell command · Enter runs it in the integrated terminal"
        if not self.busy:
            return self.DEFAULT_HINT
        queued = len(self.queued_prompts)
        return self.BUSY_HINT + (f" · {queued} queued" if queued else "")

    def cycle_permission_mode(self) -> None:
        """Shift+Tab, as in Claude Code: manual → accept edits → plan → manual."""
        order = ("manual", "acceptEdits", "plan")
        current = self.state.permission_mode
        target = order[(order.index(current) + 1) % len(order)] if current in order else "manual"
        self.apply_setting("permission_mode", target, quiet=True)
        self.notify(f"Permission mode: {MODE_BADGES.get(target) or 'manual approval'}", timeout=2)

    def highlighted_slash(self) -> str | None:
        """The text the highlighted completion would produce, without trailing space."""
        selected = self.query_one("#slash-menu", OptionList).highlighted
        return self.slash_choices[selected][0].rstrip() if selected is not None and \
            0 <= selected < len(self.slash_choices) else None

    def choose_slash(self, index: int | None = None) -> None:
        menu = self.query_one("#slash-menu", OptionList)
        selected = menu.highlighted if index is None else index
        if selected is None or not 0 <= selected < len(self.slash_choices):
            return
        text, keep_open = self.slash_choices[selected]
        self.hide_slash()
        composer = self.query_one("#composer", Composer)
        # Insert, never run: the user may still add arguments before sending.
        composer.load_text(text)
        composer.move_cursor(composer.document.end)
        if not keep_open:
            # Keep the menu closed for this text; /model etc. and folders list more.
            self.slash_dismissed_text = text
        composer.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "slash-menu":
            self.choose_slash(event.option_index)

    def on_composer_submitted(self, event: Composer.Submitted) -> None:
        self.action_send()

    def on_composer_previous(self, event: Composer.Previous) -> None:
        composer = self.query_one("#composer", Composer)
        if not self.prompt_history:
            return
        if self.history_index is None:
            self.history_draft = composer.text
            self.history_index = len(self.prompt_history)
        self.history_index = max(0, self.history_index - 1)
        composer.load_text(self.prompt_history[self.history_index])
        self.hide_slash()

    def on_composer_next(self, event: Composer.Next) -> None:
        if self.history_index is None:
            return
        composer = self.query_one("#composer", Composer)
        self.history_index += 1
        if self.history_index == len(self.prompt_history):
            composer.load_text(self.history_draft)
            self.history_index = None
        else:
            composer.load_text(self.prompt_history[self.history_index])

    def copy_selected(self, value: str) -> None:
        if not value:
            return
        self.copy_to_clipboard(value)
        command = None
        if shutil.which("pbcopy"):
            command = ["pbcopy"]
        elif os.name == "nt" and shutil.which("clip.exe"):
            command = ["clip.exe"]
        elif os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
            command = ["wl-copy"]
        elif os.environ.get("DISPLAY"):
            if shutil.which("xclip"):
                command = ["xclip", "-selection", "clipboard"]
            elif shutil.which("xsel"):
                command = ["xsel", "--clipboard", "--input"]
        if command:
            try:
                subprocess.run(command, input=value, text=True, check=False,
                               timeout=2, stderr=subprocess.DEVNULL)
            except (OSError, subprocess.TimeoutExpired):
                pass

    def on_text_selected(self, event: events.TextSelected) -> None:
        value = self.screen.get_selected_text()
        if value:
            self.copy_selected(value)

    def action_send(self, queue: bool = False) -> None:
        """Send the prompt; during a response, send it now or queue it for after."""
        composer = self.query_one("#composer", TextArea)
        prompt = composer.text.strip()
        if not prompt:
            return
        # Whatever the reader was looking at, a sent message shows the latest.
        self.query_one("#conversation", ConversationScroll).reset_follow()
        if "\n" not in prompt and prompt.startswith("/") and not IMAGE_PLACEHOLDER.search(prompt):
            content: str | list = prompt
        else:
            try:
                content = self.prompt_content(prompt)
            except (OSError, ValueError) as error:
                self.add_note(f"Image not sent: {error}", "cost")
                return
        if not self.prompt_history or self.prompt_history[-1] != prompt:
            self.prompt_history.append(prompt)
            core.save_prompt_history(self.state.cwd, prompt)
        self.history_index = None
        self.history_draft = ""
        composer.clear()
        self.hide_slash()
        if prompt.startswith("!") and prompt[1:].strip():
            # As in Claude Code: !command runs now; Claude sees it with the next prompt.
            self.run_shell(prompt[1:].strip())
            return
        # Local commands (sessions, settings, panels…) work even while Claude answers.
        if isinstance(content, str) and "\n" not in prompt and prompt.startswith("/") \
                and self.command(prompt):
            return
        attached = ""
        if isinstance(content, list):
            attached = "🖼 Attached: " + ", ".join(
                f"#{number} {self.attachments[number].name}" for number in self.referenced_images(prompt))
        self.attachments.clear()
        if self.busy and queue:
            self.queued_prompts.append((prompt, content, attached))
            self.add_note(f"⏳ Queued for after this response ({len(self.queued_prompts)}): "
                          f"{' '.join(prompt.split())[:100]}")
            self.update_status()
            return
        self.submit_prompt(prompt, content, attached)

    def action_queue(self) -> None:
        self.action_send(queue=True)

    def submit_prompt(self, prompt: str, content: str | list, attached: str = "") -> None:
        self.clear_last_session_offer()
        if self.shell_context:
            context = "\n\n".join(self.shell_context)
            content = (f"{context}\n\n{content}" if isinstance(content, str) else
                       [{"type": "text", "text": context}, *content])
            count = len(self.shell_context)
            self.shell_context = []
            attached = "\n".join(filter(None, (attached, f"↳ includes the output of {count} shell "
                                                         f"command{'s' * (count != 1)}")))
        injected = self.busy
        self.add_message("user", prompt, "You · sent while Claude works" if injected else "You")
        if attached:
            self.add_note(attached)
        if injected:
            # Claude Code reads it at its next step, or answers it in a follow-up turn.
            self.finish_thinking()
            self.close_segment()
            self.current_reply = self.add_message("assistant", "⠋ Claude will read this at its next step…")
            self.reply_text = ""
            self.segment_is_placeholder = True
            self.injection_pending = True
        else:
            self.start_reply("⠋ Thinking…")
            self.busy = True
            self._generation += 1
        if self.state.process is None or self.state.process.poll() is not None:
            self.start_process(self._generation)
        request = {"type": "user", "message": {"role": "user", "content": content}}
        try:
            self.state.process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
            self.state.process.stdin.flush()
        except (BrokenPipeError, OSError, AttributeError):
            self.finish_error("Claude stopped before receiving the message.")
        self.update_status()

    def run_shell(self, command: str) -> None:
        """Run a !command in the project and show its output inline."""
        line = ToolLine({"name": "Shell", "input": {"command": command}}, self.state.cwd)
        self.query_one("#conversation", VerticalScroll).mount(line)
        self.scroll_if_following()
        cwd = self.state.cwd
        token = self.view_token

        def work() -> None:
            try:
                done = subprocess.run(command, shell=True, cwd=cwd, capture_output=True, text=True,
                                      stdin=subprocess.DEVNULL, timeout=300, errors="replace")
                stdout, stderr, code = done.stdout, done.stderr, done.returncode
            except subprocess.TimeoutExpired as error:
                stdout, stderr, code = str(error.stdout or ""), "Stopped after 5 minutes.", 124
            except OSError as error:
                stdout, stderr, code = "", str(error), 127
            try:
                self.call_from_thread(self.shell_finished, line, command, stdout, stderr, code, token)
            except RuntimeError:
                pass  # The interface closed meanwhile.

        threading.Thread(target=work, daemon=True).start()

    def shell_finished(self, line: ToolLine, command: str, stdout: str, stderr: str, code: int,
                       token: int | None = None) -> None:
        output = (stdout + ("\n" if stdout and stderr else "") + stderr).rstrip()
        line.finish({"content": output or f"exit code {code}", "is_error": code != 0,
                     "line_count": len(output.splitlines())})
        if token is not None and token != self.view_token:
            self.notify(f"`{command}` finished after you switched conversations; "
                        "its output was not shared with Claude.", timeout=5)
            return
        limit = 20_000
        self.shell_context.append(
            f"<bash-input>{command}</bash-input>\n<bash-stdout>{stdout[-limit:]}</bash-stdout>"
            f"<bash-stderr>{stderr[-limit:]}</bash-stderr>")
        self.update_status()

    def show_context(self) -> None:
        if not process_alive(self.state.process):
            self.start_process(self._generation)
        if not self.worker_request({"type": "context_usage", "detail": True}):
            self.notify("Could not reach Claude to measure the context.")

    def export_conversation(self, target: str | None = None) -> None:
        """Save the visible conversation as Markdown in the project and copy it."""
        if not self.state.session_id:
            self.notify("Nothing to export yet.")
            return
        lines = [f"# {self.current_title()}", "",
                 f"Session `{self.state.session_id}` · {self.state.cwd}", ""]
        for item in history_items(self.state.session_id, limit=100_000):
            if item[0] == "user":
                lines += ["## You", "", item[1], ""]
            elif item[0] == "assistant":
                lines += [item[1], ""]
            else:
                summary = transcript_summary(item[1], item[2]) if item[2] else ""
                lines.append(f"- `{tool_label(item[1], self.state.cwd)}`" + (f" → {summary}" if summary else ""))
        text = "\n".join(lines).rstrip() + "\n"
        path = Path(target).expanduser() if target else self.state.cwd / (
            f"conversation-{datetime.now():%Y%m%d-%H%M}.md")
        if not path.is_absolute():
            path = self.state.cwd / path
        try:
            path.write_text(text, encoding="utf-8")
        except OSError as error:
            self.add_note(f"Could not export: {error}", "cost")
            return
        self.copy_selected(text)
        self.add_note(f"Exported to [{path.name}]({path}) and copied to the clipboard.", "tool")

    def action_rewind(self) -> None:
        """Esc Esc or /rewind: go back to an earlier prompt, as in Claude Code."""
        if self.busy:
            self.notify("Claude is working. Press Esc to interrupt it before rewinding.")
            return
        points = rewind_points(self.state.session_id) if self.state.session_id else []
        if not points:
            self.notify("Nothing to rewind yet in this conversation.")
            return
        choices = []
        for point in points:
            stamp = point["timestamp"]
            try:
                stamp = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone().strftime("%d %b %H:%M")
            except ValueError:
                stamp = stamp[:16]
            choices.append((point["uuid"], stamp, " ".join(point["text"].split())[:96]))
        self.push_screen(ChoicePicker(
            "Rewind", "Choose the message to go back to. Its text returns to the prompt for editing.",
            choices, None), lambda uuid: self.rewind_mode(next(
                (point for point in points if point["uuid"] == uuid), None)))

    def rewind_mode(self, point: dict | None) -> None:
        if point is None:
            return
        self.push_screen(ChoicePicker("Rewind", " ".join(point["text"].split())[:100], [
            ("conversation", "Restore conversation", "Go back to before this message; files stay as they are"),
            ("both", "Restore code and conversation", "Also undo Claude's file edits made since then"),
            ("code", "Restore code only", "Undo Claude's file edits since then; keep the conversation"),
        ], "conversation"), lambda mode: self.rewind(point, mode) if mode else None)

    def rewind(self, point: dict, mode: str) -> None:
        if mode in ("code", "both"):
            if not process_alive(self.state.process):
                self.start_process(self._generation)
            if self.worker_request({"type": "rewind_files", "message_id": point["uuid"]}):
                self.pending_rewind = (point, mode)
                self.add_note("Restoring files…")
            else:
                self.add_note("Could not reach Claude to restore files.", "cost")
            return
        self.rewind_conversation(point)

    def finish_file_rewind(self, ok: bool, error: str) -> None:
        pending, self.pending_rewind = self.pending_rewind, None
        if pending is None:
            return
        point, mode = pending
        if not ok:
            self.add_note(f"Files not restored: {error or 'no checkpoint for this message'}. "
                          "Checkpoints exist only for edits made since version 0.1.43.", "cost")
            return
        self.add_note("✓ Files restored to their state before that message.")
        if mode == "both":
            self.rewind_conversation(point)

    def rewind_conversation(self, point: dict) -> None:
        """Branch the session just before the prompt; the original stays intact."""
        source = self.state.session_id
        if point.get("parent") and source:
            info = get_session_info(source)
            try:
                result = fork_session(source, directory=(info.cwd if info else None) or None,
                                      up_to_message_id=point["parent"])
            except (OSError, ValueError, RuntimeError) as error:
                self.add_note(f"Could not rewind: {error}", "cost")
                return
            core.save_session_settings(result.session_id, permission_mode=self.state.permission_mode,
                                       model=self.state.model, effort=self.state.effort)
            self.open_session(result.session_id)
        else:
            self.start_new_conversation()
        composer = self.query_one("#composer", Composer)
        composer.load_text(point["text"])
        composer.move_cursor(composer.document.end)
        self.add_note("↶ Rewound · edit the message and send it again. The original session is kept.")

    def send_next_queued(self) -> None:
        if self.queued_prompts and not self.busy:
            prompt, content, attached = self.queued_prompts.pop(0)
            self.submit_prompt(prompt, content, attached)

    def worker_request(self, request: dict) -> bool:
        """Send a control message to the running Claude process, if any."""
        process = self.state.process
        if not process_alive(process):
            return False
        try:
            process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()
            return True
        except (BrokenPipeError, OSError, AttributeError, ValueError):
            return False

    def referenced_images(self, prompt: str) -> list[int]:
        numbers = []
        for match in IMAGE_PLACEHOLDER.finditer(prompt):
            number = int(match.group(1))
            if number in self.attachments and number not in numbers:
                numbers.append(number)
        return numbers

    def prompt_content(self, prompt: str) -> str | list:
        """Plain text, or image blocks followed by the text that refers to them."""
        numbers = self.referenced_images(prompt)
        if not numbers:
            return prompt
        return [image_block(self.attachments[number]) for number in numbers] + [
            {"type": "text", "text": prompt}]

    def attach_image(self, path: Path) -> None:
        number = max(self.attachments, default=0) + 1
        self.attachments[number] = path
        composer = self.query_one("#composer", Composer)
        before = composer.get_text_range((0, 0), composer.cursor_location)
        spacer = "" if not before or before[-1].isspace() else " "
        composer.insert(f"{spacer}[Image #{number}] ")
        composer.focus()
        self.notify(f"Image #{number} attached: {path.name}")

    def paste_clipboard_image(self) -> bool:
        """Attach the clipboard image on macOS; return False to paste text instead."""
        if not shutil.which("osascript"):
            return False
        try:
            info = subprocess.run(["osascript", "-e", "clipboard info"], capture_output=True,
                                  text=True, timeout=3).stdout
            if "PNGf" not in info and "TIFF" not in info:
                return False
            IMAGE_DIR.mkdir(parents=True, exist_ok=True)
            target = IMAGE_DIR / f"clipboard-{datetime.now():%Y%m%d-%H%M%S}-{uuid4().hex[:6]}.png"
            script = ('set png to (the clipboard as «class PNGf»)\n'
                      f'set target to open for access (POSIX file {json.dumps(str(target))}) '
                      'with write permission\n'
                      'write png to target\nclose access target')
            subprocess.run(["osascript", "-e", script], check=True, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return False
        if not target.is_file() or not target.stat().st_size:
            return False
        self.attach_image(target)
        return True

    def start_process(self, generation: int) -> None:
        command = core.worker_command(self.state)
        self.previous_process_total = core.session_cost_total(self.state.session_id) if self.state.session_id else None
        self.current_process_has_results = False
        self.state.process = subprocess.Popen(
            command, cwd=self.state.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1,
            start_new_session=(os.name == "posix"))
        process = self.state.process
        self._reader = threading.Thread(target=self.read_events, args=(process,), daemon=True)
        self._reader.start()
        threading.Thread(target=self.read_errors, args=(process,), daemon=True).start()

    def read_events(self, process: subprocess.Popen) -> None:
        try:
            for line in process.stdout:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                self.call_from_thread(self.receive_event, process, event)
            self.call_from_thread(self.process_ended, process)
        except (RuntimeError, ValueError):
            pass  # The interface is already closed.

    def worker_stderr(self, process: subprocess.Popen, line: str) -> None:
        if process is self.state.process:  # Background sessions must not write here.
            self.add_note(line, "tool")

    def read_errors(self, process: subprocess.Popen) -> None:
        try:
            for line in process.stderr:
                if line.strip():
                    self.call_from_thread(self.worker_stderr, process, line.strip())
        except (RuntimeError, ValueError):
            pass

    def receive_event(self, process: subprocess.Popen, event: dict) -> None:
        if process is not self.state.process:
            run = self.background_run(process)
            if run is not None:
                self.receive_background_event(run, event)
            return
        if event.get("session_id"):
            if self.state.session_id != event["session_id"]:
                core.save_session_settings(event["session_id"],
                                           permission_mode=self.state.permission_mode,
                                           model=self.state.model, effort=self.state.effort)
            self.state.session_id = event["session_id"]
            core.save_last_session(self.state.session_id)
            self.clear_last_session_offer()
            self.update_status()
        kind = event.get("type")
        if kind == "ui_action":
            self.show_agent_requested_view(event)
        elif kind in {"terminal_started", "terminal_output", "terminal_finished"}:
            self.receive_terminal_event(event, process)
        elif kind == "command_catalog":
            self.command_catalog_ready = True
            if event.get("models"):
                self.model_catalog = core.save_model_catalog(event["models"])
                self.update_status()
            if event.get("output_styles"):
                self.output_styles = [str(name) for name in event["output_styles"]]
            for item in event.get("commands", []):
                if isinstance(item, str):
                    name, description = item, ""
                elif isinstance(item, dict):
                    name, description = item.get("name", ""), item.get("description", "")
                else:
                    continue
                if name:
                    command = "/" + name.lstrip("/")
                    self.sdk_commands.add(command)
                    if description:
                        self.sdk_descriptions[command] = " ".join(description.split())
            self.refresh_slash()
        elif kind == "system":
            self.sdk_commands.update("/" + command.lstrip("/") for command in event.get("slash_commands", []))
            self.terminal_commands = {"/" + command.lstrip("/") for command in event.get("terminal_slash_commands", [])}
            if event.get("model"):
                self.active_model = event["model"]
                self.update_status()
            self.refresh_slash()
        elif kind in {"task_started", "task_progress", "task_notification", "task_updated"}:
            if apply_task_event(self.background_tasks, event):
                save_task_cache(self.state.session_id, self.background_tasks)
                self.update_status()
                self.query_one("#workspace-sidebar", WorkspaceSidebar).refresh_tasks()
                if isinstance(self.screen, TaskPanel) and self.screen.query("#task-list"):
                    self.screen.refresh_tasks()
        elif kind == "context_usage":
            if event.get("detail"):
                self.push_screen(ContextScreen(event))
            if isinstance(event.get("percentage"), (int, float)):
                self.context_usage = event
            if event.get("model"):
                self.active_model = event["model"]
            self.update_status()
        elif kind in {"control_done", "control_error"} and event.get("request") == "rewind_files":
            self.finish_file_rewind(kind == "control_done", event.get("error", ""))
        elif kind == "control_error":
            self.add_note(f"Could not apply {event.get('request', 'the change')} live: "
                          f"{event.get('error', 'unknown error')}", "cost")
        elif kind == "task_error":
            self.add_note(f"Task {event.get('task_id', '?')}: {event.get('error', 'unknown error')}", "cost")
        elif kind == "mcp_error":
            self.add_note(f"MCP: {event.get('error', 'unknown error')}", "cost")
            self.notify(str(event.get("error", "MCP connection failed"))[:240], severity="error")
        elif kind == "mcp_status":
            servers = event.get("servers", [])
            self.mcp_servers = servers
            if isinstance(self.screen, McpPanel):
                self.screen.set_servers(servers)
                if not event.get("tool_detail"):
                    return
            detail = event.get("tool_detail")
            lines = ["## MCP connectors"]
            if not servers:
                lines.append("No servers connected. Add one with `claude-credits mcp add --help`.")
            for item in servers:
                name, status = item.get("name", "?"), item.get("status", "unknown")
                icon = "●" if status in ("connected", "ready") else "○"
                lines.append(f"### {icon} {name} · {status}")
                if item.get("error"):
                    lines.append(str(item["error"]))
                tools = item.get("tools", [])
                if status in ("connected", "ready"):
                    lines.append(f"{len(tools)} tools available")
                if tools and detail == name:
                    lines.extend(f"- `{tool.get('name', '?')}` — {tool.get('description', '')}"
                                 for tool in tools)
            lines.append("`/mcp tools NAME` shows descriptions. "
                         "`/mcp reconnect NAME`, `/mcp enable NAME`, `/mcp disable NAME`. "
                         "Use `claude-credits mcp --help` in your terminal to add, remove, and authenticate servers.")
            self.add_message("assistant", "\n\n".join(lines))
        elif kind == "permission_request":
            if event.get("tool") == "AskUserQuestion":
                self.ask_questions(process, event)
            else:
                self.request_approval(process, event)
        elif kind == "stream_event":
            stream = event.get("event") or {}
            delta = stream.get("delta") or {}
            if stream.get("type") == "message_start":
                self.turn_tokens += self.message_tokens
                self.message_tokens = 0
                # A new response after a mid-turn message means Claude has read it.
                self.injection_pending = False
                self.reattached_mid_turn = False
            elif stream.get("type") == "message_delta":
                tokens = (stream.get("usage") or {}).get("output_tokens")
                if isinstance(tokens, int):
                    self.message_tokens = tokens
            if delta.get("type") == "text_delta":
                if not self.busy:
                    self.begin_autonomous_reply()
                self.append_text(delta.get("text", ""))
            elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
                if not self.busy:
                    self.begin_autonomous_reply()
                self.append_thinking(delta["thinking"])
        elif kind == "assistant":
            if not self.busy:
                self.begin_autonomous_reply()
            blocks = [block for block in event.get("message", {}).get("content", []) if isinstance(block, dict)]
            full = "".join(block.get("text", "") for block in blocks if block.get("type") == "text")
            if self.reattached_mid_turn and full and self.current_reply is not None \
                    and not self.segment_is_placeholder and full.endswith(self.reply_text.strip()):
                # Re-attached mid-message: show the whole message, not just its tail.
                self.turn_text = self.turn_text[:len(self.turn_text) - len(self.reply_text)] + full
                self.show_reply_text(full)
                self.reattached_mid_turn = False
            for block in blocks:
                if block.get("type") == "tool_use":
                    self.add_tool_line(block)
        elif kind == "user":
            for block in event.get("message", {}).get("content", []):
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    tool_id = block.get("tool_use_id")
                    self._tools.pop(tool_id, None)
                    self.running_tools.pop(tool_id, None)
                    line = self._tool_lines.pop(tool_id, None)
                    if line is not None:
                        line.finish(block)
        elif kind == "result":
            if not self.busy:
                if event.get("is_error"):
                    self.add_note(f"Claude initialization failed: {event.get('result', 'unknown error')}", "cost")
                    return
                if event.get("result") and self.current_process_has_results:
                    self.begin_autonomous_reply()
                else:
                    return
            interrupted = self.interrupt_requested_at is not None
            self.interrupt_requested_at = None
            self.finish_thinking()
            # A message sent mid-response that Claude has not answered yet: the
            # turn ended first, so Claude answers it in a follow-up turn.
            unanswered = self.injection_pending and not interrupted
            self.injection_pending = False
            if unanswered:
                self.show_reply_text("↳ Claude finished its current step first; "
                                     "it answers this message next.")
            elif interrupted:
                self.close_segment()  # Drop an empty placeholder; the note says why.
            elif event.get("result") and (not self._streamed or event.get("is_error")):
                self.show_reply_text(event["result"])
                self.turn_text = event["result"]
            elif self.segment_is_placeholder:
                self.close_segment()
            self.last_response = self.turn_text
            for line in self._tool_lines.values():
                if line.state == "running":
                    line.finish({"is_error": interrupted, "content": "Interrupted" if interrupted else ""})
            self._tool_lines.clear()
            self.running_tools.clear()
            if interrupted:
                self.add_note("⏹ Interrupted · the session stays ready; background agents keep running.")
            elif event.get("is_error"):
                self.add_note("Claude error", "cost")
            parts = [f"{time.monotonic() - self._started_at:.1f}s"]
            tokens = self.turn_tokens + self.message_tokens
            if tokens:
                parts.append(f"↓ {format_tokens(tokens)} tokens")
            cost = event.get("total_cost_usd")
            if isinstance(cost, (int, float)) and cost >= 0:
                delta = turn_cost(self.previous_process_total, cost, bool(self.initial_session))
                self.previous_process_total = cost
                self.current_process_has_results = True
                # Claude Code's total is cumulative since the session began, across resumes.
                if delta is not None:
                    self.count_spend(self.state.session_id, delta)
                    session_today = self.spent_today_by_session.get(self.state.session_id or "", delta)
                    parts.append(f"${delta:.4f} · ${cost:.4f} in this session · ${session_today:.4f} today")
                    if self.starting_balance is not None:
                        parts.append(f"~${self.starting_balance - self.tool_spend:.4f} left")
                else:
                    parts.append(f"${cost:.4f} in this session")
            # One quiet line per response, with a copy button for that answer.
            self.add_turn_footer("◈ " + "  ·  ".join(parts), self.turn_text)
            self.worker_request({"type": "context_usage"})
            if time.monotonic() - self._started_at > 30 and not interrupted:
                self.bell()  # Long work finished: tell the user, who may be elsewhere.
            self.busy = False
            if self.restart_after_turn and not self.has_running_work():
                # Settings that need a fresh Claude process (effort, connectors…).
                self.restart_after_turn = False
                self.close_process()
            self.update_status()
            self.query_one("#composer", TextArea).focus()
            if self.queued_prompts and not unanswered:
                self.call_after_refresh(self.send_next_queued)

    # Sessions running in the background -------------------------------------

    def has_running_work(self) -> bool:
        return (any(task.get("status") not in FINISHED_TASK_STATES
                    for task in self.background_tasks.values())
                or any(run.get("status") in {"starting", "running"}
                       and run.get("owner", self.state.process) is self.state.process
                       for run in self.terminal_runs.values()))

    def session_title(self, session_id: str | None) -> str:
        info = get_session_info(session_id) if session_id else None
        title = info and (getattr(info, "custom_title", None) or info.summary)
        return " ".join(title.split())[:60] if title else (
            f"session {session_id[:8]}" if session_id else "new conversation")

    def background_run(self, process) -> BackgroundRun | None:
        return next((run for run in self.background_runs if run.process is process), None)

    def working_session_ids(self) -> set[str]:
        working = {run.session_id for run in self.background_runs if run.busy and run.session_id}
        if self.busy and self.state.session_id:
            working.add(self.state.session_id)
        return working

    def detach_current(self) -> None:
        """Leave the shown session: keep it running if it is working, else stop it."""
        process = self.state.process
        if not process_alive(process) or not (self.busy or self.has_running_work()):
            self.close_process()
            return
        self.save_current_settings()
        run = BackgroundRun(
            process=process, session_id=self.state.session_id,
            title=self.session_title(self.state.session_id), cwd=self.state.cwd,
            model=self.state.model, effort=self.state.effort,
            permission_mode=self.state.permission_mode, busy=self.busy,
            started_at=self._started_at, previous_process_total=self.previous_process_total,
            has_results=self.current_process_has_results, resumed=bool(self.initial_session),
            tasks=self.background_tasks, active_model=self.active_model,
            queued=self.queued_prompts, todos=self.todos, output_style=self.state.output_style,
            restart_after_turn=self.restart_after_turn)
        self.background_runs.append(run)
        self.queued_prompts = []
        self._generation += 1  # Timers armed for this session must not touch the next.
        self.state.process = None
        self.busy = False
        self.current_reply = None
        self.active_model = None
        self.background_tasks = {}
        sidebar = self.query_one("#workspace-sidebar", WorkspaceSidebar)
        sidebar.tasks = self.background_tasks
        sidebar.refresh_tasks()
        self.notify(f"“{run.title}” keeps working in the background. "
                    "Reopen it from Sessions (F2) at any time.")

    def receive_background_event(self, run: BackgroundRun, event: dict) -> None:
        kind = event.get("type")
        if event.get("session_id") and run.session_id != event["session_id"]:
            if run.session_id is None:
                core.save_session_settings(event["session_id"], permission_mode=run.permission_mode,
                                           model=run.model, effort=run.effort)
            run.session_id = event["session_id"]
        if kind == "system" and event.get("model"):
            run.active_model = event["model"]
        elif kind == "permission_request":
            context = f"Background session · {run.title}"
            self.notify(f"“{run.title}” needs your answer.", severity="warning")
            if event.get("tool") == "AskUserQuestion":
                self.ask_questions(run.process, event, context=context)
            else:
                self.request_approval(run.process, event, context, run.cwd)
        elif kind in {"task_started", "task_progress", "task_notification", "task_updated"}:
            if apply_task_event(run.tasks, event):
                save_task_cache(run.session_id, run.tasks)
        elif kind in {"terminal_started", "terminal_output", "terminal_finished"}:
            self.receive_terminal_event(event, run.process)
        elif kind in {"stream_event", "assistant"} and not run.busy:
            run.busy = True  # A follow-up turn after background work.
            run.started_at = time.monotonic()
        elif kind == "result" and (run.busy or event.get("result") and run.has_results):
            run.busy = False
            cost = event.get("total_cost_usd")
            if isinstance(cost, (int, float)) and cost >= 0:
                delta = turn_cost(run.previous_process_total, cost, run.resumed)
                run.previous_process_total = cost
                run.has_results = True
                if delta is not None:
                    self.count_spend(run.session_id, delta)
            if event.get("is_error"):
                self.notify(f"“{run.title}” stopped with an error. Open it to see details.",
                            severity="error", timeout=10)
            elif not run.queued:
                self.notify(f"“{run.title}” finished in the background.", timeout=10)
            if run.queued:
                # Messages queued before leaving the session go out in order.
                _, content, _ = run.queued.pop(0)
                try:
                    run.process.stdin.write(json.dumps({"type": "user", "message": {
                        "role": "user", "content": content}}, ensure_ascii=False) + "\n")
                    run.process.stdin.flush()
                    run.busy = True
                    run.started_at = time.monotonic()
                except (BrokenPipeError, OSError, AttributeError):
                    run.queued.clear()
            elif not any(task.get("status") not in FINISHED_TASK_STATES for task in run.tasks.values()):
                self.background_runs.remove(run)
                self.stop_process(run.process)
        self.update_status()

    def close_background_runs(self) -> None:
        runs, self.background_runs = self.background_runs, []
        for run in runs:
            core.save_session_settings(run.session_id, permission_mode=run.permission_mode,
                                       model=run.model, effort=run.effort)
            self.stop_process(run.process, force=True)

    def count_spend(self, session_id: str | None, usd: float) -> None:
        self.tool_spend += usd
        core.record_spend(session_id, usd)
        self.refresh_spend_today()

    def refresh_spend_today(self) -> None:
        self.spent_today, self.spent_today_by_session = core.spend_today()
        self.spend_day = time.strftime("%Y-%m-%d")

    def add_turn_footer(self, summary: str, reply: str) -> None:
        row = Horizontal(classes="turn-footer")
        self.query_one("#conversation", VerticalScroll).mount(row)
        row.mount(*filter(None, (Static(summary, classes="cost") if summary else None,
                                 CopyButton(reply) if reply.strip() else None)))
        self.scroll_if_following()

    def render_history(self, items: list[tuple]) -> None:
        """Replay a saved session in order, grouping each Claude turn under one label."""
        area = self.query_one("#conversation", VerticalScroll)
        in_claude_turn = False
        texts: list[str] = []
        for item in [*items, ("end", "")]:
            if item[0] in ("user", "end"):
                if in_claude_turn and texts:
                    self.add_turn_footer("", "\n\n".join(texts))
                texts = []
                if item[0] == "user":
                    self.add_message("user", item[1])
                in_claude_turn = False
                continue
            if item[0] == "assistant":
                texts.append(item[1])
            if not in_claude_turn:
                area.mount(Static("Claude", classes="speaker assistant-label"))
                in_claude_turn = True
            previous = area.children[-1] if area.children else None
            if item[0] == "tool":
                line = ToolLine(item[1], self.state.cwd)
                line.set_class(isinstance(previous, ChatMarkdown), "after-text")
                if item[2] is not None:
                    line.finish(item[2])
                area.mount(line)
            else:
                area.mount(ChatMarkdown(item[1], classes="message assistant-message"
                                        + (" after-tools" if isinstance(previous, ToolLine) else ""),
                                        open_links=False))
        self.scroll_if_following()

    def action_jump_latest(self) -> None:
        self.query_one("#conversation", ConversationScroll).reset_follow()

    def on_click(self, event: events.Click) -> None:
        if getattr(event.widget, "id", None) == "jump-latest":
            self.action_jump_latest()

    def action_history_search(self) -> None:
        """Ctrl+R, as in Claude Code: find a previous prompt of this project."""
        prompts = list(dict.fromkeys(reversed(self.prompt_history)))
        if not prompts:
            self.notify("No previous prompts in this project yet.")
            return

        def chosen(text: str | None) -> None:
            composer = self.query_one("#composer", Composer)
            if text is not None:
                composer.load_text(text)
                composer.move_cursor(composer.document.end)
            composer.focus()

        self.push_screen(HistorySearch(prompts), chosen)

    def refresh_activity(self) -> None:
        """Claude Code-style live line: what Claude does, for how long, and the plan."""
        jump = next(iter(self.query("#jump-latest")), None)
        if jump is not None:
            area = self.query_one("#conversation", ConversationScroll)
            jump.set_class(area.unseen and not area.follow_tail, "visible")
        activity = next(iter(self.query("#activity")), None)
        if activity is None:  # Screen still mounting or already closing.
            return
        for line in self._tool_lines.values():
            line.tick()
        if not self.busy:
            if activity.has_class("visible"):
                activity.remove_class("visible")
            return
        frame = SPINNER[int(time.monotonic() * 4) % len(SPINNER)]
        if self.interrupt_requested_at is not None:
            verb = "Interrupting"
        elif self.running_tools:
            verb = "Running " + tool_name(list(self.running_tools.values())[-1])
        elif self.thinking is not None:
            verb = "Thinking"
        elif self._streamed and self.current_reply is not None:
            verb = "Writing"
        else:
            verb = "Working"
        details = [f"{int(time.monotonic() - self._started_at)}s"]
        tokens = self.turn_tokens + self.message_tokens
        if tokens:
            details.append(f"↓ {format_tokens(tokens)} tokens")
        if self.queued_prompts:
            details.append(f"{len(self.queued_prompts)} queued")
        details.append("esc to interrupt")
        line = Text.assemble((frame + " ", "bold #d97757"), (verb + "…", "bold #e8e2dc"),
                             ("  (" + " · ".join(details) + ")", "#a99e96"))
        sidebar = self.query_one("#workspace-sidebar", WorkspaceSidebar)
        plan_shown = sidebar.has_class("visible") and sidebar.mode == "tasks"
        todos = todo_lines(self.todos) if not plan_shown and any(
            isinstance(todo, dict) and todo.get("status") != "completed" for todo in self.todos) else []
        activity.update(Text("\n").join([line, *todos]))
        activity.add_class("visible")

    def begin_autonomous_reply(self) -> None:
        """Display a follow-up turn triggered by a completed background task."""
        self.start_reply("⠋ Continuing…")
        self._generation += 1  # A new turn: stale interrupt timers must not stop it.
        self.busy = True
        self.update_status()

    # Chronological reply rendering ---------------------------------------------

    def start_reply(self, placeholder: str) -> None:
        """Open a Claude turn: a speaker label and a placeholder until output arrives."""
        self.current_reply = self.add_message("assistant", placeholder)
        self.segment_is_placeholder = True
        self.reply_text = ""
        self.turn_text = ""
        self._streamed = False
        self._tools.clear()
        self._tool_lines.clear()
        self.running_tools.clear()
        self.thinking = None
        self.turn_tokens = self.message_tokens = 0
        self._started_at = time.monotonic()

    def close_segment(self) -> None:
        """End the current text block so later text appears below what follows."""
        if self.current_reply is not None and self.segment_is_placeholder and self.current_reply.is_mounted:
            self.current_reply.remove()
        self.current_reply = None
        self.segment_is_placeholder = False
        self.reply_text = ""

    def text_segment(self) -> ChatMarkdown:
        if self.current_reply is None:
            area = self.query_one("#conversation", VerticalScroll)
            after_tools = bool(area.children) and isinstance(area.children[-1], ToolLine)
            self.current_reply = ChatMarkdown(" ", classes="message assistant-message"
                                              + (" after-tools" if after_tools else ""), open_links=False)
            area.mount(self.current_reply)
            self.reply_text = ""
        return self.current_reply

    def show_reply_text(self, text: str) -> None:
        """Replace the current text block, e.g. with the final result text."""
        self.finish_thinking()
        segment = self.text_segment()
        self.segment_is_placeholder = False
        self.reply_text = text
        segment.set_text(text)
        self.scroll_if_following()

    def append_text(self, chunk: str) -> None:
        self.finish_thinking()
        if self.current_reply is None and self.turn_text:
            self.turn_text += "\n\n"  # A new block after tools: keep copies readable.
        segment = self.text_segment()
        self.segment_is_placeholder = False
        self.reply_text += chunk
        self.turn_text += chunk
        self._streamed = True
        segment.set_text(self.reply_text)
        self.scroll_if_following()

    def append_thinking(self, chunk: str) -> None:
        if self.thinking is None:
            self.close_segment()
            body = Static("", classes="thinking-text")
            block = Collapsible(body, title="✻ Thinking…", collapsed=True, classes="thinking")
            self.query_one("#conversation", VerticalScroll).mount(block)
            self.thinking = (block, body)
            self.thinking_text = ""
            self.thinking_started = time.monotonic()
        self.thinking_text += chunk
        self.thinking[1].update(self.thinking_text)
        self.scroll_if_following()

    def finish_thinking(self) -> None:
        if self.thinking is not None:
            block, _ = self.thinking
            block.title = f"✻ Thought for {max(1, round(time.monotonic() - self.thinking_started))}s"
            self.thinking = None

    def add_tool_line(self, block: dict) -> None:
        tool_id = block.get("id")
        if tool_id and tool_id in self._tool_lines:
            return
        self.finish_thinking()
        after_text = (self.current_reply is not None and not self.segment_is_placeholder
                      and bool(self.reply_text.strip()))
        self.close_segment()
        if tool_id:
            self._tools[tool_id] = block.get("name", "tool")
            self.running_tools[tool_id] = block.get("name", "tool")
        if block.get("name") == "TodoWrite":
            self.todos = (block.get("input") or {}).get("todos") or []
            self.query_one("#workspace-sidebar", WorkspaceSidebar).refresh_tasks()
            self.update_status()
        line = ToolLine(block, self.state.cwd)
        line.set_class(after_text, "after-text")  # A breath between prose and tool calls.
        self.query_one("#conversation", VerticalScroll).mount(line)
        if tool_id:
            self._tool_lines[tool_id] = line
        self.scroll_if_following()
        self.refresh_activity()

    def show_agent_requested_view(self, event: dict) -> None:
        """Open a view without pausing the worker or waiting for the view to close."""
        if event.get("action") == "show_file":
            path = Path(event.get("path", "")).expanduser().resolve()
            if path.is_file():
                self.open_project_file(path)
            else:
                self.add_note(f"File is no longer available: {path}")
            return
        if event.get("action") != "show_panel":
            return
        panel = event.get("panel")
        if panel == "files":
            self.query_one("#workspace-sidebar", WorkspaceSidebar).show_mode("files", toggle=False)
        elif panel == "tasks":
            self.query_one("#workspace-sidebar", WorkspaceSidebar).show_mode("tasks", toggle=False)
        elif panel == "sessions":
            scope = event.get("scope", "all")
            self.show_sessions(scope if scope in {"all", "project", "worktrees"} else "all", "inspect")
        elif panel == "connectors":
            self.action_mcp()
        elif panel == "skills":
            self.action_skills()
        elif panel == "terminal":
            self.open_terminal(str(event.get("command") or ""))
        elif panel == "actions":
            self.action_command_menu()
        elif panel == "permissions":
            self.push_screen(ModePicker(self.state.permission_mode), self.set_permission_mode)
        elif panel == "session_details" and self.state.session_id:
            self.show_session_details(self.state.session_id)

    def ask_questions(self, process: subprocess.Popen, event: dict, index: int = 0,
                      answers: dict | None = None, context: str = "") -> None:
        questions = (event.get("input") or {}).get("questions", [])
        answers = {} if answers is None else answers
        if index >= len(questions):
            self.answer_permission(process, event["request_id"], bool(questions), answers)
            return
        question = questions[index]

        def chosen(value: str | None) -> None:
            if value is None:
                self.answer_permission(process, event["request_id"], False)
                if process is self.state.process:
                    self.add_qa_note(question, None)
                return
            answer = value  # The dialog already returns labels or the typed text.
            answers[question["question"]] = answer
            if process is self.state.process:
                self.add_qa_note(question, answer)
            self.ask_questions(process, event, index + 1, answers, context)

        position = f"question {index + 1} of {len(questions)}" if len(questions) > 1 else ""
        self.push_screen(QuestionScreen(question, context, position), chosen)

    def add_qa_note(self, question: dict, answer: str | None) -> None:
        """Keep each question and its answer in the conversation, in order."""
        self.finish_thinking()
        self.close_segment()
        note = Text.assemble(("? ", "bold #d9a28c"), (str(question.get("question", "")), "bold #d6cbc3"),
                             ("\n  ⎿  ", "#6f6660"),
                             (answer, "#e0b875") if answer else ("Skipped · Claude continues without it",
                                                                 "italic #a99e96"))
        self.query_one("#conversation", VerticalScroll).mount(Static(note, classes="tool qa"))
        self.scroll_if_following()

    def request_approval(self, process: subprocess.Popen, event: dict, context: str = "",
                         cwd: Path | None = None) -> None:
        tool = event.get("tool", "tool")

        def chosen(choice: str | None) -> None:
            decision, _, feedback = (choice or "deny").partition("\n")
            self.answer_permission(process, event["request_id"], decision in ("allow", "always"),
                                   always_tool=tool if decision == "always" else None,
                                   message=feedback.strip() or None)

        self.push_screen(ApprovalScreen(tool, event.get("input") or {}, context,
                                        cwd or self.state.cwd), chosen)

    def answer_permission(self, process: subprocess.Popen, request_id: int, allowed: bool,
                          answers: dict | None = None, always_tool: str | None = None,
                          message: str | None = None) -> None:
        shown = process is self.state.process
        if not shown and self.background_run(process) is None or process.poll() is not None:
            return
        response = {"type": "permission_response", "request_id": request_id, "allow": allowed}
        if answers is not None:
            response["answers"] = answers
        if allowed and always_tool:
            response["always_tool"] = always_tool
        if not allowed and message:
            response["message"] = message  # Claude continues with these instructions.
        try:
            process.stdin.write(json.dumps(response) + "\n")
            process.stdin.flush()
        except (BrokenPipeError, OSError, AttributeError):
            if shown:
                self.finish_error("Could not respond to the permission request.")
            else:
                self.notify("Could not answer the background session.", severity="error")
            return
        if shown:  # Notes belong to the conversation on screen.
            if answers is not None:
                return  # Each answer is already shown beside its question.
            if allowed and not always_tool:
                return  # The tool line itself shows what happened next.
            self.add_note((f"✓ Always allow {always_tool} in this project" if always_tool else
                           "✓ Action allowed" if allowed else
                           f"✗ Denied · told Claude: {message}" if message else "✗ Action denied"))

    def process_ended(self, process: subprocess.Popen) -> None:
        if process is self.state.process:
            if self.busy:
                self.finish_error("Claude stopped before completing the response.")
            else:
                self.close_process()
            return
        run = self.background_run(process)
        if run is not None:
            self.background_runs.remove(run)
            if run.busy:
                self.notify(f"“{run.title}” stopped before completing its response.",
                            severity="error", timeout=10)
            self.update_status()

    def finish_error(self, message: str) -> None:
        self.return_queue_to_prompt()
        self.busy = False
        self.injection_pending = False
        self.interrupt_requested_at = None
        self.add_note(message, "cost")
        self.close_process(force=True)
        self.update_status()

    def close_process(self, force: bool = False) -> None:
        self.save_current_settings()
        process = self.state.process
        self.state.process = None
        if process is None:
            return
        now = time.time()
        changed = False
        for task in self.background_tasks.values():
            if task.get("status") not in FINISHED_TASK_STATES:
                task["status"] = "interrupted"
                task["finished_at"] = now
                changed = True
        for run in self.terminal_runs.values():
            if run.get("status") in {"starting", "running"} and run.get("owner", process) is process:
                run["status"] = "interrupted"
        terminal_panel = next(iter(self.query(TerminalPanel)), None)
        if terminal_panel is not None and terminal_panel.is_mounted:
            terminal_panel.refresh_tabs()
        if changed:
            save_task_cache(self.state.session_id, self.background_tasks)
            sidebar = next(iter(self.query(WorkspaceSidebar)), None)
            if sidebar is not None:
                sidebar.refresh_tasks()
            if next(iter(self.query("#status")), None) is not None:
                self.update_status()
        self.stop_process(process, force)

    @staticmethod
    def stop_process(process: subprocess.Popen, force: bool = False) -> None:
        try:
            if process.poll() is None:
                if not force:
                    try:
                        process.stdin.close()
                        process.wait(timeout=1)
                    except (OSError, subprocess.TimeoutExpired):
                        force = True
                if force and process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
        finally:
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream and not stream.closed:
                    stream.close()

    def return_queue_to_prompt(self) -> None:
        """Stopping means "let me redirect": hand queued text back for editing."""
        if not self.queued_prompts:
            return
        composer = self.query_one("#composer", Composer)
        restored = "\n\n".join(prompt for prompt, _, _ in self.queued_prompts)
        composer.load_text("\n\n".join(part for part in (restored, composer.text) if part))
        self.queued_prompts.clear()
        self.add_note("Queued messages returned to the prompt.")

    def escape_interrupt(self) -> None:
        """Esc interrupts cleanly but never escalates; Ctrl+C does that."""
        if self.interrupt_requested_at is not None:
            self.notify("Interrupting… press Ctrl+C to force-stop Claude.", timeout=3)
        else:
            self.action_cancel()

    def action_cancel(self) -> None:
        if not self.busy:
            self.action_quit()
            return
        self.return_queue_to_prompt()
        process = self.state.process
        if self.interrupt_requested_at is None and self.worker_request({"type": "interrupt"}):
            # A clean stop keeps the process, its background agents, and jobs alive.
            self.interrupt_requested_at = time.monotonic()
            self.add_note("Interrupting… press Ctrl+C again to force-stop Claude.")
            generation = self._generation
            self.set_timer(5, lambda: self.force_interrupt(generation, process))
        else:
            self.force_interrupt(self._generation, process)

    def force_interrupt(self, generation: int, process=None) -> None:
        """Stop the Claude process when a clean interrupt did not end the turn."""
        if not self.busy or generation != self._generation:
            return
        if process is not None and process is not self.state.process:
            return  # Another session is shown now; never stop it by mistake.
        self.return_queue_to_prompt()
        self._generation += 1
        self.interrupt_requested_at = None
        self.injection_pending = False
        self.close_process(force=True)
        self.busy = False
        self.add_note("Response stopped · the session will resume with the next message.")
        self.update_status()

    def action_quit(self) -> None:
        working = [run for run in self.background_runs if run.busy]
        if working and time.monotonic() - self.quit_requested_at > 5:
            self.quit_requested_at = time.monotonic()
            self.notify(f"{len(working)} background session(s) still working. "
                        "Quit again within 5 seconds to stop them and exit.",
                        severity="warning", timeout=5)
            return
        self.close_process()
        self.close_background_runs()
        self.exit()

    def on_unmount(self) -> None:
        self.close_process(force=True)
        self.close_background_runs()

    def command(self, prompt: str) -> bool:
        command, _, value = prompt.partition(" ")
        value = value.strip()
        if command == "/menu":
            self.action_command_menu()
            return True
        if command == "/help":
            self.push_screen(HelpScreen())
            return True
        elif command == "/sessions":
            self.show_sessions(query=value)
        elif command == "/worktrees":
            self.show_sessions("worktrees", query=value)
        elif command in ("/tasks", "/agents"):
            self.action_tasks()
        elif command == "/files":
            self.action_files()
        elif command == "/terminal":
            self.open_terminal(value, auto_run=bool(value))
        elif command == "/auth":
            from . import auth
            if value in ("", "status"):
                _, key_source = auth.source()
                self.add_note(f"API key source: {key_source or 'not configured'}")
            elif value in ("login", "logout"):
                if self.busy:
                    self.notify("Wait for the current response before changing the API key.")
                    return True
                with self.suspend():
                    result = auth.command([value])
                self.add_note(f"API key {value} exited with status {result}.")
                self.close_process()
            else:
                self.add_note("Auth: /auth status · /auth login · /auth logout")
            return True
        elif command == "/mcp":
            try:
                parts = shlex.split(value)
            except ValueError as error:
                self.add_note(f"MCP arguments: {error}", "cost")
                return True
            if parts and parts[0] == "login" and len(parts) >= 2:
                from .mcp_config import command as mcp_command
                with self.suspend():
                    result = mcp_command(parts)
                self.add_note("MCP authentication completed."
                              if result == 0 else f"MCP login exited with status {result}.")
                self.restart_worker("Connector sign-in")
            elif parts and parts[0] in ("reconnect", "enable", "disable") and len(parts) == 2:
                if self.state.process is None or self.state.process.poll() is not None:
                    self.start_process(self._generation)
                request = ({"type": "mcp_reconnect", "name": parts[1]} if parts[0] == "reconnect"
                           else {"type": "mcp_toggle", "name": parts[1],
                                 "enabled": parts[0] == "enable"})
                self.state.process.stdin.write(json.dumps(request) + "\n")
                self.state.process.stdin.flush()
            elif not parts or parts[0] == "list":
                self.action_mcp()
            elif parts[0] == "tools" and len(parts) == 2:
                self.request_mcp_status(parts[1])
            elif parts[0] in {"add", "add-json", "preset", "remove", "logout", "get",
                              "help", "reset-project-choices"}:
                self.mcp_capture(parts)
            elif parts[0] == "add-from-claude-desktop":
                from .mcp_config import command as mcp_command
                with self.suspend():
                    result = mcp_command(parts)
                self.add_note(f"MCP import exited with status {result}.")
                self.restart_worker("Connector import")
                self.action_mcp()
            else:
                self.add_note("MCP: /mcp, /mcp add, /mcp add-json, /mcp remove, "
                              "/mcp login, /mcp logout, /mcp reconnect, "
                              "/mcp enable, /mcp disable, /mcp tools NAME.")
            return True
        elif command == "/skills":
            self.skills_command(value)
            return True
        elif command in ("/artifact-help", "/artifacts"):
            self.add_note("Claude.ai Artifact publishing requires a claude.ai-signed-in Claude Code session; "
                          "API-key sessions cannot publish, and the Agent SDK has Artifacts off by default. "
                          "Use /files to preview local HTML and Markdown, or publish them through your own "
                          "hosting. Existing Claude.ai artifact links can be opened in a browser.")
        elif command == "/awake":
            if value not in ("", "status", "on", "off"):
                self.add_note("Usage: /awake on · /awake off · /awake status")
                return True
            if value in ("on", "off"):
                self.state.keep_awake = value == "on"
                process = self.state.process
                if process is not None and process.poll() is None:
                    try:
                        process.stdin.write(json.dumps({"type": "keep_awake",
                                                        "enabled": self.state.keep_awake}) + "\n")
                        process.stdin.flush()
                    except (BrokenPipeError, OSError, AttributeError):
                        pass
            self.add_note(f"Keep awake during active work: {'on' if self.state.keep_awake else 'off'} "
                          "· prevents idle sleep; a closed MacBook lid can still put it to sleep.")
        elif command in ("/rewind", "/undo"):
            self.action_rewind()
        elif command == "/output-style":
            if not value:
                self.choose_output_style()
            else:
                self.output_style_chosen(value)
        elif command == "/export":
            self.export_conversation(value or None)
        elif command == "/context":
            self.show_context()
        elif command in ("/shortcuts", "/keys"):
            self.push_screen(HelpScreen())
        elif command == "/session":
            self.action_chosen("session-current")
        elif command == "/fork":
            if value:
                self.fork_selected_session(value)
            else:
                self.action_chosen("fork-current")
        elif command == "/resume":
            if value:
                self.open_session(value)
            else:
                self.action_sessions()
        elif command in ("/new", "/clear"):
            self.start_new_conversation()
        elif command == "/model":
            if not value:
                self.choose_model()
            else:
                self.apply_setting("model", None if value == "default" else value)
        elif command == "/effort":
            if not value:
                self.choose_effort()
            elif value == "default" or value in core.EFFORT_LEVELS:
                self.apply_setting("effort", None if value == "default" else value)
            else:
                self.add_note("Effort: default, " + ", ".join(core.EFFORT_LEVELS))
        elif command == "/mode":
            if not value:
                self.push_screen(ModePicker(self.state.permission_mode), self.set_permission_mode)
            elif value in core.PERMISSION_MODES:
                self.apply_setting("permission_mode", value)
            else:
                self.add_note("Mode: manual, acceptEdits, auto, dontAsk, plan, bypassPermissions")
        elif command == "/cwd":
            if not value:
                self.add_note(f"Working directory: {self.state.cwd} · /cwd DIRECTORY starts "
                              "a new session there.")
                return True
            path = Path(value).expanduser().resolve()
            if not path.is_dir():
                self.add_note("Directory not found.")
                return True
            self.start_new_conversation(path)
        elif command == "/cost":
            session_id = self.state.session_id or ""
            session_today = self.spent_today_by_session.get(session_id, 0.0)
            session_total = (self.previous_process_total if self.previous_process_total is not None else
                             core.session_cost_total(session_id) if session_id else None) or 0.0
            prefix = (f"This session: ${session_total:.4f} in total, ${session_today:.4f} today · "
                      f"all sessions today: ${self.spent_today:.4f} · this window: ${self.tool_spend:.4f}")
            if self.starting_balance is not None:
                self.add_note(prefix +
                              f" · estimated remaining: ${self.starting_balance - self.tool_spend:.4f}")
            else:
                self.add_billing_note(prefix)
        elif command == "/balance":
            try:
                amount = float(value)
                if amount < 0: raise ValueError
            except ValueError:
                self.add_note("Usage: /balance 42.50 (starting amount in USD)")
                return True
            self.starting_balance = amount
            self.add_note("Estimated balance enabled · other usage and expired credits are not included.")
            self.update_status()
        elif command == "/copy":
            if self.last_response:
                self.copy_selected(self.last_response)
                self.add_note("Last response copied.")
            else:
                self.add_note("No response to copy.")
        elif command == "/exit":
            self.action_quit()
        else:
            return False
        return True

    def reset_session_view(self) -> None:
        """Forget per-session state when another conversation is shown."""
        self.return_queue_to_prompt()
        self.shell_context = []
        self.todos = []
        self.pending_rewind = None
        self.injection_pending = False
        self.reattached_mid_turn = False
        self.interrupt_requested_at = None
        self.restart_after_turn = False
        self.context_usage = None
        self.active_model = None
        self.view_token += 1

    def start_new_conversation(self, cwd: Path | None = None) -> None:
        """Start fresh, leaving a working session running in the background."""
        self.detach_current()
        self.state.session_id = None
        self.state.permission_mode = self.state.default_permission_mode
        self.state.model = self.state.default_model
        self.state.effort = self.state.default_effort
        self.state.output_style = None
        self.initial_session = None
        self.reset_session_view()
        self.background_tasks = {}
        sidebar = self.query_one("#workspace-sidebar", WorkspaceSidebar)
        sidebar.tasks = self.background_tasks
        sidebar.refresh_tasks()
        if cwd is not None and cwd != self.state.cwd:
            self.state.cwd = cwd
            sidebar.set_root(cwd)
            self.prompt_history = core.load_prompt_history(cwd)
            self.reload_command_catalog()
        area = self.query_one("#conversation", ConversationScroll)
        area.remove_children()
        area.reset_follow()
        self.add_note(f"New conversation ready · Claude works in {self.state.cwd}"
                      " · /cwd DIRECTORY or “Session · New in another project” to change.")
        self.update_status()

    def action_sessions(self) -> None:
        self.show_sessions()

    def session_chosen(self, session_id: str | None) -> None:
        if session_id:
            self.open_session(session_id)

    def open_session(self, session_id: str) -> None:
        if session_id == self.state.session_id and self.busy:
            self.notify("This session is already open and working.")
            return
        self.detach_current()
        run = next((item for item in self.background_runs if item.session_id == session_id), None)
        self.reset_session_view()
        if run is not None:
            self.background_runs.remove(run)
            self.queued_prompts = run.queued
            self.todos = run.todos
            self.restart_after_turn = run.restart_after_turn
        self.state.session_id = session_id
        self.clear_last_session_offer()
        if core.session_file(session_id):
            core.save_last_session(session_id)
        saved = ({"permission_mode": run.permission_mode, "model": run.model, "effort": run.effort}
                 if run else core.load_session_settings(session_id))
        self.state.permission_mode = (
            self.state.default_permission_mode if self.state.permission_mode_override and not run else
            saved.get("permission_mode") or self.state.default_permission_mode
        )
        self.state.model = (self.state.default_model if self.state.model_override and not run else
                            saved.get("model", self.state.default_model))
        self.state.effort = (self.state.default_effort if self.state.effort_override and not run else
                             saved.get("effort", self.state.default_effort))
        self.state.output_style = run.output_style if run else saved.get("output_style")
        self.save_current_settings()
        # A re-attached run keeps its own cost baseline rule.
        self.initial_session = session_id if run is None or run.resumed else None
        self.active_model = run.active_model if run else None
        self.background_tasks = run.tasks if run else load_saved_tasks(core.session_file(session_id))
        sidebar = self.query_one("#workspace-sidebar", WorkspaceSidebar)
        sidebar.tasks = self.background_tasks
        sidebar.refresh_tasks()
        info = get_session_info(session_id)
        if run:
            self.state.cwd = run.cwd
        elif info and info.cwd and Path(info.cwd).is_dir():
            self.state.cwd = Path(info.cwd)
        sidebar.set_root(self.state.cwd)
        self.prompt_history = core.load_prompt_history(self.state.cwd)
        if run:
            # Reattach to the process that kept working in the background.
            self.state.process = run.process
            self.previous_process_total = run.previous_process_total
            self.current_process_has_results = run.has_results
        else:
            self.reload_command_catalog()
        area = self.query_one("#conversation", ConversationScroll)
        area.remove_children()
        area.reset_follow()
        previous = history_items(session_id)
        if previous:
            self.render_history(previous)
            count = sum(item[0] != "tool" for item in previous)
            self.add_note(f"{count} previous messages loaded · session {session_id}"
                          f" · {self.state.cwd}")
        else:
            self.add_note(f"Session {session_id} · local history unavailable · {self.state.cwd}")
        if run and run.busy:
            self.start_reply("⠋ Still working…")
            self._started_at = run.started_at
            self.reattached_mid_turn = True
            self.busy = True
        self.update_status()
        self.query_one("#composer", TextArea).focus()


def run(args) -> int:
    from .auth import ensure_interactive
    if not ensure_interactive():
        raise RuntimeError("No API key found. Run `claude-credits auth login` or set ANTHROPIC_API_KEY.")
    app = ClaudeChatApp(args)
    if not app.state.cwd.is_dir():
        raise RuntimeError(f"Directory not found: {app.state.cwd}")
    app.run()
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--classic", action="store_true")
    parser.add_argument("--resume")
    parser.add_argument("--sessions", action="store_true")
    parser.add_argument("--cwd")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--permission-mode")
    parser.add_argument("--max-budget-usd", type=float)
    parser.add_argument("--starting-balance-usd", type=float)
    args = parser.parse_args()
    try:
        raise SystemExit(run(args))
    except RuntimeError as error:
        parser.exit(1, f"Erreur : {error}\n")
