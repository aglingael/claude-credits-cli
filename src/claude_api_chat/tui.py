#!/usr/bin/env python3
"""Full-screen Textual interface for Claude Credits CLI."""

from __future__ import annotations

from collections import deque
import argparse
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
from textual.widgets import Button, DataTable, Header, Input, Label, Link, Markdown, OptionList, Static, TextArea
from textual.widgets.option_list import Option
from textual.widgets._markdown import MarkdownFence
from rich.text import Text

from claude_agent_sdk import (fork_session, get_session_info, list_sessions,
                              rename_session, tag_session)

from . import core
from .auth import BILLING_URL
from .workspace_views import (FINISHED_TASK_STATES, FilePanel, TaskPanel, WorkspaceSidebar,
                              load_saved_tasks, save_task_cache, task_kind)
from .integration_views import McpPanel, SkillsPanel, TerminalPanel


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


class ChatMarkdown(Markdown):
    BLOCKS = {**Markdown.BLOCKS, "fence": ActionFence, "code_block": ActionFence}


class FilePreviewButton(Button):
    def __init__(self, path: Path) -> None:
        super().__init__("Preview file")
        self.path = path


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


class Composer(TextArea):
    """Enter sends; Shift+Enter (or Ctrl+O) inserts a newline."""

    BINDINGS = [
        Binding("alt+c,ctrl+shift+c,f8", "copy", "Copy selected prompt", show=False),
        Binding("ctrl+shift+a", "select_all", "Select entire prompt", show=False),
    ]

    class Submitted(Message):
        pass

    class Previous(Message):
        pass

    class Next(Message):
        pass

    def _on_key(self, event: events.Key) -> None:
        if event.key == "enter" and self.text.strip() in ("/menu", "/help"):
            self.post_message(self.Submitted())
            event.prevent_default()
            event.stop()
        elif self.app.slash_visible and event.key in ("up", "down", "tab", "enter", "escape"):
            if event.key == "up":
                self.app.move_slash(-1)
            elif event.key == "down":
                self.app.move_slash(1)
            elif event.key == "escape":
                self.app.hide_slash()
            else:
                self.app.choose_slash()
            event.prevent_default()
            event.stop()
        elif event.key == "enter":
            self.post_message(self.Submitted())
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

    def watch_virtual_size(self, old_size, new_size) -> None:
        if new_size.height > old_size.height:
            self.follow_end()

    def follow_end(self) -> None:
        if self.follow_tail:
            self.call_after_refresh(self._scroll_if_following)

    def _scroll_if_following(self) -> None:
        if self.follow_tail:
            self.scroll_end(animate=False, immediate=True, x_axis=False)

    def reset_follow(self) -> None:
        self.follow_tail = True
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
    CSS = """
    ActionHub { align: center middle; background: #10100fcc; }
    #action-card { width: 84%; max-width: 112; height: 70%; max-height: 32;
                   border: round #d97757; background: #242320; padding: 1 2; }
    #action-title { height: 1; color: #f4eee8; text-style: bold; }
    #action-subtitle { height: 1; color: #a99e96; }
    #action-search { height: 2; margin-top: 1; padding: 0 1;
                     border: none; border-bottom: solid #6b4c40;
                     background: #34312e; color: #f4eee8; }
    #action-search:focus { border-bottom: solid #d97757; background: #3d3834; }
    #action-list { height: 1fr; background: #242320; scrollbar-size: 1 0; }
    #action-list > .option-list--option-highlighted {
        background: #704b3e; color: #fff4eb; text-style: bold;
    }
    #action-footer { height: 1; color: #a99e96; }
    """
    ACTIONS = (
        ("sessions-all", "Sessions · Browse all projects", "Search and resume any saved session"),
        ("sessions-project", "Sessions · Current project", "Search this project and its worktrees"),
        ("sessions-worktrees", "Sessions · Worktrees", "Search sessions in worktrees"),
        ("session-current", "Session · Current status", "See title, branch, directory, ID, and cost"),
        ("session-inspect", "Session · Inspect another", "Choose any session to view its details"),
        ("fork-current", "Session · Fork current", "Branch this conversation and continue in the fork"),
        ("fork-choose", "Session · Fork another", "Choose a saved session to branch"),
        ("rename", "Session · Rename current", "Give this conversation a useful title"),
        ("tag", "Session · Tag current", "Organize this conversation with a label"),
        ("untag", "Session · Remove tag", "Clear the current session's label"),
        ("copy-id", "Session · Copy ID", "Copy the current session identifier"),
        ("new", "Session · Start new", "Start a new conversation in this directory"),
        ("slash", "Commands · Browse all", "Browse Claude and local slash commands"),
        ("tasks", "Tasks · Background work", "Inspect running tasks and agents"),
        ("files", "Files · Project explorer", "Browse local files and preview source code"),
        ("mcp", "Connectors · MCP servers", "Show connection status and available tools"),
        ("skills", "Skills · Installed", "Browse available user and project skills"),
        ("terminal", "Terminal · Run commands", "Run setup commands inside this project"),
        ("refresh-commands", "Commands · Refresh", "Reload commands for this project"),
        ("cost", "Usage · Cost and balance", "Show tracked spending and balance estimate"),
        ("model", "Settings · Model", "Set the model with /model"),
        ("mode", "Settings · Permissions", "Choose manual approval or allow-all mode"),
        ("awake", "Settings · Keep awake", "Toggle idle-sleep prevention during active work"),
        ("cwd", "Settings · Working directory", "Change the project with /cwd"),
        ("copy", "Answer · Copy last", "Copy Claude's most recent answer"),
        ("billing", "Credits · Open Console", "Check actual credits in Claude Console"),
        ("auth-status", "Credits · API key status", "Show where the API key comes from"),
        ("auth-login", "Credits · Set API key", "Save or replace the API key"),
        ("auth-logout", "Credits · Remove saved key", "Remove an API key from the system keyring"),
        ("docs", "Help · Open documentation", "Read setup and usage guidance"),
        ("help", "Help · Shortcuts", "Show keyboard shortcuts and help"),
    )

    def compose(self) -> ComposeResult:
        with Vertical(id="action-card"):
            yield Label("Actions", id="action-title")
            yield Static("Search sessions, settings, credits, and help", id="action-subtitle")
            yield Input(placeholder="⌕  Search actions…", id="action-search")
            yield OptionList(id="action-list")
            yield Static(id="action-footer")

    def on_mount(self) -> None:
        self.matches = list(self.ACTIONS)
        self.refresh_options("")
        self.query_one("#action-search", Input).focus()

    def refresh_options(self, query: str) -> None:
        self.matches = [item for item in self.ACTIONS
                        if query.casefold() in " ".join(item).casefold()]
        options = self.query_one("#action-list", OptionList)
        options.clear_options()
        for key, title, description in self.matches:
            options.add_option(Option(f"{title:<34} {description[:62]}", id=key))
        if self.matches:
            options.highlighted = 0
        self.query_one("#action-footer", Static).update(
            f"{len(self.matches)} actions  ·  ↑↓ select  ·  PgUp/PgDn scroll  ·  Enter open  ·  Esc close")

    def on_input_changed(self, event: Input.Changed) -> None:
        self.refresh_options(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        options = self.query_one("#action-list", OptionList)
        if self.matches:
            self.dismiss(self.matches[options.highlighted or 0][0])

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.matches[event.option_index][0])

    def on_key(self, event: events.Key) -> None:
        if self.focused and self.focused.id == "action-search" and event.key in ("up", "down", "pageup", "pagedown"):
            options = self.query_one("#action-list", OptionList)
            if options.option_count:
                step = {"up": -1, "down": 1, "pageup": -8, "pagedown": 8}[event.key]
                options.highlighted = max(0, min(options.option_count - 1,
                                                  (options.highlighted or 0) + step))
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
                visible_title = title if len(title) < self.title_width else title[:self.title_width - 2] + "…"
                title_cell = Text(visible_title, style="bold" if custom_title else "")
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
    CSS = """
    ApprovalScreen { align: center middle; background: #10100fcc; }
    #approval { width: 80%; max-width: 100; height: auto; max-height: 24; border: round #d4a66a;
                background: #242320; padding: 1 2; }
    #approval-detail { height: auto; max-height: 12; overflow-y: auto; }
    #approval-hint { height: 2; color: #a99e96; margin-top: 1; }
    #approval-buttons { height: 1; margin-top: 1; }
    #approval-buttons Button { width: auto; min-width: 14; height: 1; margin-right: 1; }
    #approval-buttons Button:focus { background: #704b3e; color: #fff4eb; text-style: bold; }
    """

    def __init__(self, tool: str, tool_input: dict) -> None:
        super().__init__()
        self.tool = tool
        self.tool_input = tool_input

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="approval"):
            yield Label(f"Allow Claude to use {self.tool}?")
            yield Static(json.dumps(self.tool_input, ensure_ascii=False, indent=2), id="approval-detail")
            yield Static("Always allow remembers this tool for this project.\n"
                         "Use Settings → Permissions for an allow-all mode.", id="approval-hint")
            with Horizontal(id="approval-buttons"):
                yield Button("Allow once", id="allow", variant="success")
                yield Button("Always allow tool", id="always")
                yield Button("Deny", id="deny", variant="error")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id)

    def on_mount(self) -> None:
        self.query_one("#allow", Button).focus()

    def on_key(self, event: events.Key) -> None:
        if event.key in ("left", "right"):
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


class QuestionScreen(ModalScreen[str | None]):
    CSS = """
    QuestionScreen { align: center middle; background: #10100fcc; }
    #question-card { width: 80%; max-width: 112; max-height: 80%; border: round #d97757;
                     background: #242320; padding: 1 2; }
    #question-options { height: auto; max-height: 14; overflow-y: auto; }
    """

    def __init__(self, question: dict) -> None:
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="question-card"):
            yield Label(self.question.get("question", "Question from Claude"))
            options = self.question.get("options", [])
            lines = [f"{index}. {option.get('label', '')} — {option.get('description', '')}"
                     for index, option in enumerate(options, 1)]
            yield Static("\n".join(lines), id="question-options")
            yield Input(placeholder="Number, comma-separated numbers, or free text", id="answer")
            yield Button("Answer", id="answer-button", variant="primary")
            yield Button("Cancel", id="cancel-question")

    def on_mount(self) -> None:
        self.query_one("#answer", Input).focus()

    def submit_answer(self) -> None:
        value = self.query_one("#answer", Input).value.strip()
        if value:
            self.dismiss(value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.submit_answer()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel-question":
            self.dismiss(None)
        else:
            self.submit_answer()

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
    #model-status { width: auto; max-width: 42; height: 1; padding: 0 1;
                    margin-right: 1; background: #302d2a; color: #d6cbc3; overflow: hidden; }
    #billing-status { width: auto; height: 1; }
    #main-body { height: 1fr; }
    #conversation { width: 1fr; height: 1fr; scrollbar-size: 1 1; padding: 1 2; align: center top; }
    #startup-resume { width: 100%; max-width: 94; height: auto; margin: 1 0;
                      padding: 1 2; border: round #845b4c; background: #242320; }
    .startup-resume-heading { height: 1; color: #d9a28c; text-style: bold; }
    .startup-resume-title { height: auto; color: #f4eee8; text-style: bold; margin-top: 1; }
    .startup-resume-path { height: auto; color: #a99e96; }
    .startup-resume-actions { height: 3; margin-top: 1; }
    .startup-resume-actions Button { width: auto; min-width: 17; margin-right: 1; }
    .startup-resume-hint { height: 1; color: #a99e96; }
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
    .user-message { background: #302d2a; padding: 1 1; margin-bottom: 1; }
    .user-message MarkdownParagraph { margin: 0; }
    .assistant-message { background: transparent; }
    .message { link-color: #d9a28c; link-style: underline; }
    .tool { width: 100%; max-width: 132; color: #a99e96; padding-left: 1; height: auto; }
    .tool-file { width: 100%; max-width: 132; height: 3; padding-left: 1; align: left middle; }
    .tool-file Static { width: 1fr; color: #a99e96; }
    .tool-file Button { width: auto; min-width: 15; height: 3; margin-right: 1; }
    .cost { width: 100%; max-width: 132; color: #d4a66a; padding-left: 1; height: auto; }
    .billing-note { width: 100%; max-width: 132; height: auto; padding-left: 1; }
    .billing-note Static { width: auto; height: auto; }
    .billing-note Link { width: auto; height: auto; }
    #composer-row { height: 5; border: round #6c4b3f; background: #242320; align: left middle; }
    #composer-row:focus-within { border: round #d97757; }
    #composer { width: 1fr; height: 100%; border: none; background: #242320; }
    #send { width: 12; height: 3; margin: 0 1; }
    #commands { width: 18; height: 3; margin: 0; }
    #hint { height: 1; padding: 0 1; background: #242320; color: #a99e96; }
    """
    BINDINGS = [
        Binding("ctrl+s", "send", "Send", show=False, priority=True),
        Binding("ctrl+c", "cancel", "Interrupt", priority=True),
        Binding("ctrl+q", "quit", "Quit", priority=True),
        Binding("ctrl+k", "command_menu", "Commands", priority=True),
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
        self.tool_spend = 0.0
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
        self.prompt_history: list[str] = []
        self.history_index: int | None = None
        self.history_draft = ""
        self.slash_visible = False
        self.slash_dismissed = False
        self.slash_dismissed_text = ""
        self.slash_matches: list[str] = []
        self.sdk_commands: set[str] = set()
        self.sdk_descriptions: dict[str, str] = {}
        self.terminal_commands: set[str] = set()
        self.command_catalog_ready = False
        self.background_tasks: dict[str, dict] = {}
        self.terminal_runs: dict[str, dict] = {}
        self.terminal_selected: str | None = None
        self.last_session_id: str | None = None
        self.mcp_servers: list[dict] = []

    COMMAND_HELP = {
        "/help": "Open the actions window", "/sessions": "Browse sessions across projects and worktrees",
        "/resume": "Resume a session by ID", "/new": "Start a new conversation",
        "/clear": "Clear the conversation", "/model": "Choose a Claude model",
        "/effort": "Set thinking effort", "/mode": "Set permission mode",
        "/awake": "Set idle-sleep prevention: on, off, or status",
        "/cwd": "Change working directory", "/cost": "Show spending in this tool",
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
    DEFAULT_HINT = "Select text: auto-copy · Alt+C/F8: copy · Ctrl+Shift+A: select all · /menu: actions · Ctrl+C: interrupt"

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="status-row"):
            yield Static(id="status")
            yield Button("Tasks: 0 · Agents: 0", id="tasks-switch")
            yield Static("Model: default · Effort: default", id="model-status")
            yield Button("manual ▾", id="mode-switch")
            yield Link("Actual balance: Console ↗", url=BILLING_URL, id="billing-status")
        with Horizontal(id="main-body"):
            yield ConversationScroll(id="conversation")
            yield WorkspaceSidebar(self.state.cwd, self.background_tasks, id="workspace-sidebar")
        with Vertical(id="slash-wrap"):
            yield Static("SLASH COMMANDS  ·  type to filter", id="slash-heading")
            yield OptionList(id="slash-menu")
        with Horizontal(id="composer-row"):
            yield Composer(placeholder="Message Claude · Enter send · Shift+Enter newline",
                           id="composer", soft_wrap=True)
            yield Button("Menu · /menu", id="commands")
            yield Button("Send", id="send", variant="primary")
        yield Static(self.DEFAULT_HINT, id="hint")

    def on_mount(self) -> None:
        self.update_status()
        self.set_interval(1, self.refresh_task_timers)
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
        self.add_note("Ready to chat. Type /menu (or press Ctrl+K) to open the action menu."
                      " Previous shell commands remain in your terminal.")
        if self.starting_balance is None:
            self.add_billing_note("Use /balance USD for a local estimate")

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
        session = (self.state.session_id or "new")[:8]
        cwd = self.state.cwd
        normalized = str(cwd).replace("\\", "/")
        if "/.claude/worktrees/" in normalized:
            project = normalized.split("/.claude/worktrees/", 1)[0].rsplit("/", 1)[-1]
            location = f"{project} › {cwd.name}"
        else:
            location = cwd.name or str(cwd)
        balance = (f"estimated balance ${self.starting_balance - self.tool_spend:.4f}"
                   if self.starting_balance is not None else "")
        if self.size.width < 120:
            status = f"{cwd.name[:28]}  ·  session {session}  ·  ${self.tool_spend:.4f} spent"
        else:
            status = (f"{location}  ·  session {session}  ·  spent here ${self.tool_spend:.4f}"
                      + (f"  ·  {balance}" if balance else ""))
        self.query_one("#status", Static).update(
            status)
        self.query_one("#mode-switch", Button).label = f"{self.state.permission_mode} ▾"
        model_status = self.query_one("#model-status", Static)
        model_status.update(f"Model: {self.state.model or 'default'} · Effort: {self.state.effort or 'default'}")
        model_status.tooltip = (f"Model: {self.state.model or 'default'}\n"
                                f"Reasoning effort: {self.state.effort or 'default'}")
        active_tasks = [task for task in self.background_tasks.values()
                        if task.get("status") not in FINISHED_TASK_STATES]
        task_count = sum(task_kind(task) == "Task" for task in active_tasks)
        agent_count = len(active_tasks) - task_count
        self.query_one("#tasks-switch", Button).label = (
            f"Tasks: {task_count} · Agents: {agent_count}")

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

    def add_file_tool_note(self, value: str, path: Path) -> None:
        row = Horizontal(classes="tool-file")
        self.query_one("#conversation", VerticalScroll).mount(row)
        row.mount(Static(value), FilePreviewButton(path))
        self.scroll_if_following()

    def add_billing_note(self, prefix: str, style: str = "tool") -> None:
        row = Horizontal(classes=f"billing-note {style}")
        self.query_one("#conversation", VerticalScroll).mount(row)
        row.mount(Static(f"{prefix} · actual balance: "))
        row.mount(Link("Console ↗", url=BILLING_URL))
        self.scroll_if_following()

    def add_message(self, role: str, value: str) -> Markdown:
        area = self.query_one("#conversation", VerticalScroll)
        classes = "user" if role == "user" else "assistant"
        area.mount(Static("You" if role == "user" else "Claude", classes=f"speaker {classes}-label"))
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
        if isinstance(event.button, FilePreviewButton):
            if event.button.path.is_file():
                self.open_project_file(event.button.path)
            else:
                self.notify("This file is not available yet.")
        elif event.button.id == "send":
            self.screen.clear_selection()
            self.action_send()
            self.query_one("#composer", Composer).focus()
        elif event.button.id == "commands":
            self.action_command_menu()
        elif event.button.id == "mode-switch":
            self.push_screen(ModePicker(self.state.permission_mode), self.set_permission_mode)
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
        if self.busy and action in ("new", "refresh-commands"):
            self.notify("Wait for the response to finish or press Ctrl+C to interrupt.")
            return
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
            self.close_process()
            self.reload_command_catalog()
            self.add_note("Refreshing Claude commands for this project.")
        elif action in ("cost", "copy"):
            self.command("/" + action)
        elif action == "mode":
            self.push_screen(ModePicker(self.state.permission_mode), self.set_permission_mode)
        elif action == "awake":
            self.command("/awake off" if self.state.keep_awake else "/awake on")
        elif action in ("model", "cwd"):
            composer = self.query_one("#composer", Composer)
            composer.load_text("/" + action + " ")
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
            self.add_note("Shortcuts: Enter send · Shift+Enter newline · Ctrl+K actions · "
                          "/ commands · Tab controls · F2 sessions · Page Up/Down scroll · "
                          "Mouse selection copies automatically · Shift+arrows select prompt text · "
                          "Alt+C or F8 copies it · Ctrl+Shift+A selects all · "
                          "Ctrl+C interrupt/quit · Ctrl+Q quit")

    def set_permission_mode(self, mode: str | None) -> None:
        if mode is None:
            return
        if self.busy:
            self.notify("Wait for the response to finish before changing permissions.")
            return
        if mode != self.state.permission_mode:
            self.close_process()
            self.state.permission_mode = mode
            self.save_current_settings()
            self.add_note(f"Permission mode: {mode} · applies from the next request")
            self.update_status()
        self.query_one("#composer", Composer).focus()

    def save_current_settings(self) -> None:
        core.save_session_settings(self.state.session_id,
                                   permission_mode=self.state.permission_mode,
                                   model=self.state.model, effort=self.state.effort)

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

    def receive_terminal_event(self, event: dict) -> None:
        run_id = str(event.get("run_id", ""))
        if not run_id:
            return
        kind = event.get("type")
        if kind == "terminal_started":
            run = self.terminal_runs.setdefault(run_id, {
                "command": event.get("command", ""), "origin": event.get("origin", "user"),
                "status": "starting", "chunks": [], "exit_code": None})
            run["status"] = "running"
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
        if self.busy and action not in {"refresh", "terminal"}:
            self.notify("Wait for the current response before changing connectors.")
            self.action_mcp()
            return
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
        if self.busy and arguments[0] not in {"list", "get", "help"}:
            self.notify("Wait for the current response before changing connectors.")
            return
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
            if status == 0 and arguments[0] not in {"list", "get"}:
                self.close_process()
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
                if self.busy:
                    self.notify("Wait for the current response before installing a skill.")
                    return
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
                self.close_process()
                self.add_note(f"Installed skill {path.name}. It loads with the next Claude connection.")
                return
            if parts[0] == "remove":
                if self.busy:
                    self.notify("Wait for the current response before removing a skill.")
                    return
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
                self.close_process()
                self.add_note(f"Removed skill {parts[1]}. Restarting Claude on the next message.")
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
        if self.busy and purpose != "inspect":
            self.notify("Wait for the response to finish.")
            return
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
        state = ("Responding" if self.busy else "Ready") if session_id == self.state.session_id else "Saved"
        self.push_screen(SessionDetails(session, state),
                         lambda action: self.session_details_chosen(action, session_id))

    def session_details_chosen(self, action: str | None, session_id: str) -> None:
        if action == "resume":
            if self.busy:
                self.notify("Wait for the response to finish.")
                return
            self.open_session(session_id)
        elif action == "fork":
            self.fork_selected_session(session_id)

    def fork_selected_session(self, session_id: str) -> None:
        if self.busy:
            self.notify("Wait for the response to finish.")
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

    def refresh_slash(self) -> None:
        prompt = self.query_one("#composer", Composer).text
        if self.slash_dismissed and prompt != self.slash_dismissed_text:
            self.slash_dismissed = False
        if not prompt.startswith("/") or " " in prompt or "\n" in prompt or self.slash_dismissed:
            self.hide_slash()
            if not prompt.startswith("/") or " " in prompt:
                self.slash_dismissed = False
            return
        commands = set(self.COMMAND_HELP) | set(self.CLAUDE_HELP) | (self.sdk_commands - {"/artifacts"})
        matches = sorted(
            (command for command in commands
             if command.startswith(prompt) and not command.startswith("/_")),
            key=lambda command: (0 if command in self.COMMAND_HELP else
                                 1 if command in self.CLAUDE_HELP else 2,
                                 command.casefold()),
        )
        menu = self.query_one("#slash-menu", OptionList)
        menu.clear_options()
        self.slash_matches = matches
        for command in matches:
            description = (self.COMMAND_HELP.get(command) or self.sdk_descriptions.get(command)
                           or self.CLAUDE_HELP.get(command) or "Claude command")
            if command in self.terminal_commands and command not in self.COMMAND_HELP:
                description = "Claude terminal command · may require Claude CLI"
            menu.add_option(Option(f"{command:<20} {description[:95]}", id=command))
        self.slash_visible = bool(matches)
        self.query_one("#slash-wrap", Vertical).set_class(self.slash_visible, "visible")
        if matches:
            menu.highlighted = 0
            status = (f"{len(matches)} commands · ↑↓ navigate · Page Up/Down scroll · Enter/Tab select"
                      + (" · loading Claude commands…" if not self.command_catalog_ready else ""))
            self.query_one("#hint", Static).update(status)
        else:
            self.query_one("#hint", Static).update(self.DEFAULT_HINT)

    def hide_slash(self) -> None:
        self.slash_visible = False
        self.slash_dismissed = True
        self.slash_dismissed_text = self.query_one("#composer", Composer).text
        self.query_one("#slash-wrap", Vertical).remove_class("visible")
        self.query_one("#hint", Static).update(self.DEFAULT_HINT)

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

    def choose_slash(self, index: int | None = None) -> None:
        menu = self.query_one("#slash-menu", OptionList)
        selected = menu.highlighted if index is None else index
        if selected is None or not 0 <= selected < len(self.slash_matches):
            return
        command = self.slash_matches[selected]
        self.hide_slash()
        composer = self.query_one("#composer", Composer)
        composer.load_text(command + " ")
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

    def action_send(self) -> None:
        if self.busy:
            self.notify("A response is in progress. Press Ctrl+C to interrupt.", severity="warning")
            return
        composer = self.query_one("#composer", TextArea)
        prompt = composer.text.strip()
        if not prompt:
            return
        if not self.prompt_history or self.prompt_history[-1] != prompt:
            self.prompt_history.append(prompt)
        self.history_index = None
        self.history_draft = ""
        composer.clear()
        self.hide_slash()
        if "\n" not in prompt and prompt.startswith("/") and self.command(prompt):
            return
        self.clear_last_session_offer()
        self.add_message("user", prompt)
        self.current_reply = self.add_message("assistant", "⠋ Thinking…")
        self.reply_text = ""
        self._streamed = False
        self._tools.clear()
        self._started_at = time.monotonic()
        self.busy = True
        self._generation += 1
        generation = self._generation
        if self.state.process is None or self.state.process.poll() is not None:
            self.start_process(generation)
        request = {"type": "user", "message": {"role": "user", "content": prompt}}
        try:
            self.state.process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
            self.state.process.stdin.flush()
        except (BrokenPipeError, OSError, AttributeError):
            self.finish_error("Claude stopped before receiving the message.")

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

    def read_errors(self, process: subprocess.Popen) -> None:
        try:
            for line in process.stderr:
                if line.strip():
                    self.call_from_thread(self.add_note, line.strip(), "tool")
        except (RuntimeError, ValueError):
            pass

    def receive_event(self, process: subprocess.Popen, event: dict) -> None:
        if process is not self.state.process:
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
            self.receive_terminal_event(event)
        elif kind == "command_catalog":
            self.command_catalog_ready = True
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
            self.refresh_slash()
        elif kind in {"task_started", "task_progress", "task_notification", "task_updated"}:
            task_id = event.get("task_id")
            if task_id:
                task = self.background_tasks.setdefault(task_id, {"task_id": task_id})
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
                save_task_cache(self.state.session_id, self.background_tasks)
                self.update_status()
                self.query_one("#workspace-sidebar", WorkspaceSidebar).refresh_tasks()
                if isinstance(self.screen, TaskPanel) and self.screen.query("#task-list"):
                    self.screen.refresh_tasks()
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
                self.push_screen(ApprovalScreen(event.get("tool", "tool"), event.get("input") or {}),
                                 lambda choice: self.answer_permission(
                                     process, event["request_id"], choice != "deny",
                                     always_tool=event.get("tool") if choice == "always" else None))
        elif kind == "stream_event":
            delta = event.get("event", {}).get("delta", {})
            if delta.get("type") == "text_delta":
                if not self.busy:
                    self.begin_autonomous_reply()
                chunk = delta.get("text", "")
                self.reply_text += chunk
                self._streamed = True
                self.current_reply.update(self.reply_text)
                self.scroll_if_following()
        elif kind == "assistant":
            if not self.busy:
                self.begin_autonomous_reply()
            for block in event.get("message", {}).get("content", []):
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    name = block.get("name", "tool")
                    if block.get("id"):
                        self._tools[block["id"]] = name
                    detail = core.tool_summary(block)
                    label = f"⚙ {name}" + (f"  {detail}" if detail else "")
                    tool_input = block.get("input") or {}
                    file_name = (tool_input.get("file_path") or tool_input.get("notebook_path")
                                 if isinstance(tool_input, dict) else None)
                    if name in {"Read", "Edit", "Write", "NotebookEdit"} and isinstance(file_name, str):
                        path = Path(file_name).expanduser()
                        self.add_file_tool_note(label, path if path.is_absolute() else self.state.cwd / path)
                    else:
                        self.add_note(label)
        elif kind == "user":
            for block in event.get("message", {}).get("content", []):
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    name = self._tools.pop(block.get("tool_use_id"), "tool")
                    self.add_note(f"{'✗' if block.get('is_error') else '✓'} {name} completed")
        elif kind == "result":
            if not self.busy:
                if event.get("is_error"):
                    self.add_note(f"Claude initialization failed: {event.get('result', 'unknown error')}", "cost")
                    return
                if event.get("result") and self.current_process_has_results:
                    self.begin_autonomous_reply()
                else:
                    return
            if not self._streamed or event.get("is_error"):
                text = event.get("result", "")
                if text:
                    self.reply_text = text
                    self.current_reply.update(text)
            self.last_response = self.reply_text
            if event.get("is_error"):
                self.add_note("Claude error", "cost")
            cost = event.get("total_cost_usd")
            if isinstance(cost, (int, float)) and cost >= 0:
                if self.previous_process_total is None:
                    # A resumed session without recorded costs has no reliable baseline.
                    delta = cost if not self.initial_session else None
                else:
                    delta = cost - self.previous_process_total if cost >= self.previous_process_total else None
                self.previous_process_total = cost
                self.current_process_has_results = True
                if delta is not None:
                    self.tool_spend += delta
                    prefix = f"◈ Response ${delta:.4f}  ·  total in this tool ${self.tool_spend:.4f}"
                    if self.starting_balance is not None:
                        self.add_note(prefix +
                                      f"  ·  estimated remaining ${self.starting_balance - self.tool_spend:.4f}", "cost")
                    else:
                        self.add_billing_note(prefix, "cost")
                else:
                    self.add_note(f"◈ Claude total ${cost:.4f} · turn cost unavailable after resuming", "cost")
            self.add_note(f"{time.monotonic() - self._started_at:.1f}s  ·  session {self.state.session_id or '?'}")
            self.busy = False
            self.update_status()
            self.query_one("#composer", TextArea).focus()

    def begin_autonomous_reply(self) -> None:
        """Display a follow-up turn triggered by a completed background task."""
        self.current_reply = self.add_message("assistant", "⠋ Continuing after background work…")
        self.reply_text = ""
        self._streamed = False
        self._tools.clear()
        self._started_at = time.monotonic()
        self.busy = True
        self.update_status()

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
                      answers: dict | None = None) -> None:
        questions = (event.get("input") or {}).get("questions", [])
        answers = {} if answers is None else answers
        if index >= len(questions):
            self.answer_permission(process, event["request_id"], bool(questions), answers)
            return
        question = questions[index]

        def chosen(value: str | None) -> None:
            if value is None:
                self.answer_permission(process, event["request_id"], False)
                return
            answers[question["question"]] = core.parse_question_answer(value, question.get("options", []))
            self.ask_questions(process, event, index + 1, answers)

        self.push_screen(QuestionScreen(question), chosen)

    def answer_permission(self, process: subprocess.Popen, request_id: int, allowed: bool,
                          answers: dict | None = None, always_tool: str | None = None) -> None:
        if process is not self.state.process or process.poll() is not None:
            return
        response = {"type": "permission_response", "request_id": request_id, "allow": allowed}
        if answers is not None:
            response["answers"] = answers
        if allowed and always_tool:
            response["always_tool"] = always_tool
        try:
            process.stdin.write(json.dumps(response) + "\n")
            process.stdin.flush()
            self.add_note("✓ Answer sent" if answers is not None else
                          (f"✓ Always allow {always_tool} in this project" if always_tool else
                           "✓ Action allowed" if allowed else "✗ Action denied"))
        except (BrokenPipeError, OSError, AttributeError):
            self.finish_error("Could not respond to the permission request.")

    def process_ended(self, process: subprocess.Popen) -> None:
        if process is self.state.process:
            if self.busy:
                self.finish_error("Claude stopped before completing the response.")
            else:
                self.close_process()

    def finish_error(self, message: str) -> None:
        self.busy = False
        self.add_note(message, "cost")
        self.close_process(force=True)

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
            if run.get("status") in {"starting", "running"}:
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

    def action_cancel(self) -> None:
        if self.busy:
            self._generation += 1
            self.close_process(force=True)
            self.busy = False
            self.add_note("Response interrupted · the session will resume with the next message.")
        else:
            self.action_quit()

    def action_quit(self) -> None:
        self.close_process()
        self.exit()

    def on_unmount(self) -> None:
        self.close_process(force=True)

    def command(self, prompt: str) -> bool:
        command, _, value = prompt.partition(" ")
        value = value.strip()
        if command in ("/menu", "/help"):
            self.action_command_menu()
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
                self.add_note("MCP authentication completed. Restart this chat's connection to load it."
                              if result == 0 else f"MCP login exited with status {result}.")
                self.close_process()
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
                self.close_process()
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
            self.close_process()
            self.state.session_id = None
            self.state.permission_mode = self.state.default_permission_mode
            self.state.model = self.state.default_model
            self.state.effort = self.state.default_effort
            self.initial_session = None
            self.background_tasks.clear()
            self.query_one("#workspace-sidebar", WorkspaceSidebar).refresh_tasks()
            area = self.query_one("#conversation", ConversationScroll)
            area.remove_children()
            area.reset_follow()
            self.add_note("New conversation ready.")
            self.update_status()
        elif command in ("/model", "/effort", "/mode", "/cwd"):
            if not value:
                if command == "/mode":
                    self.push_screen(ModePicker(self.state.permission_mode), self.set_permission_mode)
                    return True
                self.add_note(f"A value is required for {command}.")
                return True
            if command == "/effort" and value not in ("low", "medium", "high", "xhigh", "max"):
                self.add_note("Effort: low, medium, high, xhigh, max")
                return True
            if command == "/mode" and value not in ("manual", "acceptEdits", "auto", "dontAsk", "plan", "bypassPermissions"):
                self.add_note("Mode: manual, acceptEdits, auto, dontAsk, plan, bypassPermissions")
                return True
            if command == "/cwd":
                path = Path(value).expanduser().resolve()
                if not path.is_dir():
                    self.add_note("Directory not found.")
                    return True
            self.close_process()
            if command == "/model": self.state.model = value
            if command == "/effort": self.state.effort = value
            if command == "/mode":
                self.state.permission_mode = value
            if command == "/cwd":
                self.state.cwd = path
                self.query_one("#workspace-sidebar", WorkspaceSidebar).set_root(path)
                self.state.session_id = None
                self.state.permission_mode = self.state.default_permission_mode
                self.state.model = self.state.default_model
                self.state.effort = self.state.default_effort
                self.initial_session = None
                self.reload_command_catalog()
            else:
                self.save_current_settings()
            self.add_note(f"{command[1:]}: {value}")
            self.update_status()
        elif command == "/cost":
            prefix = f"Spent in this tool: ${self.tool_spend:.4f}"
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

    def action_sessions(self) -> None:
        self.show_sessions()

    def session_chosen(self, session_id: str | None) -> None:
        if session_id:
            self.open_session(session_id)

    def open_session(self, session_id: str) -> None:
        self.close_process()
        self.state.session_id = session_id
        self.clear_last_session_offer()
        if core.session_file(session_id):
            core.save_last_session(session_id)
        saved = core.load_session_settings(session_id)
        self.state.permission_mode = (
            self.state.default_permission_mode if self.state.permission_mode_override else
            saved.get("permission_mode") or self.state.default_permission_mode
        )
        self.state.model = (self.state.default_model if self.state.model_override else
                            saved.get("model", self.state.default_model))
        self.state.effort = (self.state.default_effort if self.state.effort_override else
                             saved.get("effort", self.state.default_effort))
        self.save_current_settings()
        self.initial_session = session_id
        self.background_tasks = load_saved_tasks(core.session_file(session_id))
        sidebar = self.query_one("#workspace-sidebar", WorkspaceSidebar)
        sidebar.tasks = self.background_tasks
        sidebar.refresh_tasks()
        info = get_session_info(session_id)
        if info and info.cwd and Path(info.cwd).is_dir():
            self.state.cwd = Path(info.cwd)
        sidebar.set_root(self.state.cwd)
        self.reload_command_catalog()
        area = self.query_one("#conversation", ConversationScroll)
        area.remove_children()
        area.reset_follow()
        previous = history(session_id)
        if previous:
            for role, content in previous:
                self.add_message(role, content)
            self.add_note(f"{len(previous)} previous messages loaded · session {session_id}")
        else:
            self.add_note(f"Session {session_id} · local history unavailable")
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
