#!/usr/bin/env python3
"""Full-screen Textual interface for Claude Credits CLI."""

from __future__ import annotations

from collections import deque
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Header, Input, Label, Link, Markdown, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from claude_agent_sdk import get_session_info, list_sessions

from . import core
from .auth import BILLING_URL


class Composer(TextArea):
    """Enter sends; Shift+Enter (or Ctrl+O) inserts a newline."""

    class Submitted(Message):
        pass

    class Previous(Message):
        pass

    class Next(Message):
        pass

    def _on_key(self, event: events.Key) -> None:
        if self.app.slash_visible and event.key in ("up", "down", "tab", "enter", "escape"):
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
                if text.strip() and not text.startswith("<local-command"):
                    if message_id:
                        if message_id in seen:
                            continue
                        seen.add(message_id)
                    messages.append((role, text))
    except OSError:
        return []
    return list(messages)


class SessionPicker(ModalScreen[str | None]):
    CSS = """
    SessionPicker { align: center middle; }
    #picker { width: 85%; height: 80%; border: round $accent; background: $surface; padding: 1 2; }
    #session-list { height: 1fr; }
    """

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="picker"):
            yield Label("Resume a session · all projects and worktrees · Esc to close")
            yield Button("All projects", id="scope")
            yield Input(placeholder="Filter by title or directory", id="filter")
            yield OptionList(id="session-list")

    def on_mount(self) -> None:
        self.current_only = False
        self.all_sessions = list_sessions(limit=150, include_worktrees=True)
        self.project_sessions = None
        self.refresh_options("")
        self.query_one("#filter", Input).focus()

    def refresh_options(self, query: str) -> None:
        options = self.query_one("#session-list", OptionList)
        options.clear_options()
        self.sessions = []
        for session in (self.project_sessions if self.current_only else self.all_sessions):
            cwd = session.cwd or "?"
            path = Path(cwd)
            normalized = cwd.replace("\\", "/")
            inside_claude_worktree = "/.claude/worktrees/" in normalized
            project = (normalized.split("/.claude/worktrees/", 1)[0].rsplit("/", 1)[-1]
                       if inside_claude_worktree else path.name)
            worktree = "  ·  worktree" if inside_claude_worktree or (path / ".git").is_file() else ""
            date = datetime.fromtimestamp(session.last_modified / 1000).strftime("%d/%m %H:%M")
            branch = f"  ·  {session.git_branch}" if session.git_branch else ""
            summary = " ".join((session.summary or "(untitled)").split())[:65]
            label = f"{date}  [{project}] {summary}  ·  {cwd}{branch}{worktree}  ·  {session.session_id[:8]}"
            searchable = f"{label} {session.session_id}"
            if query.casefold() in searchable.casefold():
                self.sessions.append(session)
                options.add_option(label[:220])

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "scope":
            self.current_only = not self.current_only
            event.button.label = "Current project + worktrees" if self.current_only else "All projects"
            if self.current_only and self.project_sessions is None:
                self.project_sessions = list_sessions(directory=str(self.app.state.cwd),
                                                      limit=150, include_worktrees=True)
            self.refresh_options(self.query_one("#filter", Input).value)

    def on_input_changed(self, event: Input.Changed) -> None:
        self.refresh_options(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self.sessions:
            highlighted = self.query_one("#session-list", OptionList).highlighted
            self.dismiss(self.sessions[highlighted if highlighted is not None else 0].session_id)

    def on_key(self, event: events.Key) -> None:
        if self.focused and self.focused.id == "filter" and event.key in ("up", "down"):
            options = self.query_one("#session-list", OptionList)
            if options.option_count:
                current = options.highlighted if options.highlighted is not None else 0
                options.highlighted = max(0, min(options.option_count - 1,
                                                  current + (-1 if event.key == "up" else 1)))
            event.stop()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.sessions[event.option_index].session_id)

    def key_escape(self) -> None:
        self.dismiss(None)


class ApprovalScreen(ModalScreen[bool]):
    CSS = """
    ApprovalScreen { align: center middle; }
    #approval { width: 80%; max-height: 80%; border: round $warning;
                background: $surface; padding: 1 2; }
    #approval-detail { height: auto; max-height: 12; overflow-y: auto; }
    #approval-buttons { height: 3; margin-top: 1; }
    """

    def __init__(self, tool: str, tool_input: dict) -> None:
        super().__init__()
        self.tool = tool
        self.tool_input = tool_input

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="approval"):
            yield Label(f"Allow Claude to use {self.tool}?")
            yield Static(json.dumps(self.tool_input, ensure_ascii=False, indent=2), id="approval-detail")
            with Horizontal(id="approval-buttons"):
                yield Button("Allow once", id="allow", variant="success")
                yield Button("Deny", id="deny", variant="error")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "allow")

    def on_mount(self) -> None:
        self.query_one("#deny", Button).focus()

    def on_key(self, event: events.Key) -> None:
        if event.key in ("left", "right"):
            target = "#allow" if event.key == "left" else "#deny"
            self.query_one(target, Button).focus()
            event.stop()

    def key_escape(self) -> None:
        self.dismiss(False)


class QuestionScreen(ModalScreen[str | None]):
    CSS = """
    QuestionScreen { align: center middle; }
    #question-card { width: 80%; max-height: 80%; border: round $accent;
                     background: $surface; padding: 1 2; }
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
    CSS = """
    Screen { layout: vertical; background: $background; }
    Header { background: $primary-background; }
    #status-row { height: 1; padding: 0 1; background: $surface; }
    #status { width: 1fr; height: 1; color: $text-muted; overflow: hidden; }
    #billing-status { width: auto; height: 1; }
    #conversation { height: 1fr; scrollbar-size: 1 1; padding: 1 2; }
    #slash-menu { display: none; height: 10; max-height: 40%; margin: 0 2;
                  border: round $accent; background: $surface; }
    #slash-menu.visible { display: block; }
    #slash-menu > .option-list--option-highlighted { background: $accent; color: $text; text-style: bold; }
    .speaker { width: 100%; height: 1; margin-top: 1; text-style: bold; }
    .user-label { color: cyan; }
    .assistant-label { color: $success; }
    .message { width: 100%; height: auto; padding: 0 1; }
    .user-message { border-left: thick cyan; background: $surface; }
    .assistant-message { border-left: thick $success; }
    .tool { color: $secondary; padding-left: 2; height: auto; }
    .cost { color: $warning; padding-left: 2; height: auto; }
    .billing-note { height: auto; padding-left: 2; }
    .billing-note Static { width: auto; height: auto; }
    .billing-note Link { width: auto; height: auto; }
    #composer-row { height: 7; border: round $primary; background: $surface; }
    #composer-row:focus-within { border: round $accent; }
    #composer { width: 1fr; height: 100%; border: none; background: $surface; }
    #send { width: 12; height: 3; margin: 1; }
    #commands { width: 18; height: 3; margin: 1 0; }
    #hint { height: 1; padding: 0 1; color: $text-muted; }
    """
    BINDINGS = [
        Binding("ctrl+s", "send", "Send", show=False, priority=True),
        Binding("ctrl+c", "cancel", "Interrupt", priority=True),
        Binding("ctrl+q", "quit", "Quit", priority=True),
        Binding("ctrl+k", "command_menu", "Commands", priority=True),
        Binding("f2", "sessions", "Sessions"),
        Binding("pageup", "older", "Scroll up"),
        Binding("pagedown", "newer", "Scroll down"),
    ]

    def __init__(self, args) -> None:
        super().__init__()
        self.state = core.ChatState(
            cwd=Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd(),
            model=args.model, effort=args.effort,
            permission_mode=args.permission_mode or "manual",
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

    COMMAND_HELP = {
        "/help": "Show local commands", "/sessions": "Browse sessions across projects and worktrees",
        "/resume": "Resume a session by ID", "/new": "Start a new conversation",
        "/clear": "Clear the conversation", "/model": "Choose a Claude model",
        "/effort": "Set thinking effort", "/mode": "Set permission mode",
        "/cwd": "Change working directory", "/cost": "Show spending in this tool",
        "/balance": "Set a starting balance estimate", "/copy": "Copy the last answer",
        "/exit": "Quit Claude Credits CLI", "/menu": "Browse every available command",
    }
    CLAUDE_HELP = {
        "/compact": "Summarize the conversation to free context",
        "/context": "Show context window usage",
        "/init": "Create project guidance for Claude",
        "/review": "Review code changes",
        "/memory": "Edit Claude memory files",
        "/mcp": "Manage MCP connections",
        "/permissions": "Manage tool permissions",
        "/plan": "Enter planning mode",
        "/status": "Show Claude session status",
        "/usage": "Show Claude usage",
        "/doctor": "Check Claude installation",
    }
    DEFAULT_HINT = "/menu or Ctrl+K: all commands · Tab: controls · Enter: select/send · Ctrl+C: quit/interrupt"

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="status-row"):
            yield Static(id="status")
            yield Link("Actual balance: Console ↗", url=BILLING_URL, id="billing-status")
        yield VerticalScroll(id="conversation")
        yield OptionList(id="slash-menu")
        with Horizontal(id="composer-row"):
            yield Composer(placeholder="Type here · Enter to send · Shift+Enter for a new line",
                           id="composer", soft_wrap=True)
            yield Button("Commands", id="commands")
            yield Button("Send", id="send", variant="primary")
        yield Static(self.DEFAULT_HINT, id="hint")
        yield Footer()

    def on_mount(self) -> None:
        self.update_status()
        self.query_one("#composer", TextArea).focus()
        if self.preload_commands and not self.initial_session:
            self.start_process(self._generation)
        if self.initial_session:
            self.open_session(self.initial_session)
        elif self.pick_at_start:
            self.action_sessions()
        else:
            self.add_note("Ready to chat. Type /menu (or press Ctrl+K) to browse commands."
                          " Previous shell commands remain in your terminal.")
            if self.starting_balance is None:
                self.add_billing_note("Use /balance USD for a local estimate")

    def update_status(self) -> None:
        session = (self.state.session_id or "new")[:8]
        model = self.state.model or "default"
        balance = (f"estimated balance ${self.starting_balance - self.tool_spend:.4f}"
                   if self.starting_balance is not None else "")
        self.query_one("#status", Static).update(
            f"{self.state.cwd}  ·  {model}  ·  {self.state.permission_mode}  ·  "
            f"session {session}  ·  spent here ${self.tool_spend:.4f}"
            + (f"  ·  {balance}" if balance else ""))

    def add_note(self, value: str, style: str = "tool") -> None:
        self.query_one("#conversation", VerticalScroll).mount(Static(value, classes=style))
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
        widget = Markdown(value or " ", classes=f"message {classes}-message")
        area.mount(widget)
        self.scroll_if_following()
        return widget

    def scroll_if_following(self) -> None:
        area = self.query_one("#conversation", VerticalScroll)
        if area.is_vertical_scroll_end or area.max_scroll_y == 0:
            area.scroll_end(animate=False)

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
        if event.button.id == "send":
            self.screen.clear_selection()
            self.action_send()
            self.query_one("#composer", Composer).focus()
        elif event.button.id == "commands":
            self.action_command_menu()

    def action_command_menu(self) -> None:
        composer = self.query_one("#composer", Composer)
        composer.load_text("/")
        self.slash_dismissed = False
        self.refresh_slash()
        composer.focus()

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
        commands = set(self.COMMAND_HELP) | set(self.CLAUDE_HELP) | self.sdk_commands
        matches = sorted(command for command in commands if command.startswith(prompt))
        menu = self.query_one("#slash-menu", OptionList)
        menu.clear_options()
        self.slash_matches = matches
        for command in matches:
            description = (self.COMMAND_HELP.get(command) or self.sdk_descriptions.get(command)
                           or self.CLAUDE_HELP.get(command) or "Claude command")
            if command in self.terminal_commands and command not in self.COMMAND_HELP:
                description = "Claude terminal command · may require Claude CLI"
            menu.add_option(Option(f"{command:<20} {description[:100]}", id=command))
        self.slash_visible = bool(matches)
        menu.set_class(self.slash_visible, "visible")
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
        self.query_one("#slash-menu", OptionList).remove_class("visible")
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
        if shutil.which("pbcopy"):
            subprocess.run(["pbcopy"], input=value, text=True, check=False)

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
            self.state.session_id = event["session_id"]
            self.update_status()
        kind = event.get("type")
        if kind == "command_catalog":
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
        elif kind == "permission_request":
            if event.get("tool") == "AskUserQuestion":
                self.ask_questions(process, event)
            else:
                self.push_screen(ApprovalScreen(event.get("tool", "tool"), event.get("input") or {}),
                                 lambda allowed: self.answer_permission(process, event["request_id"], allowed))
        elif kind == "stream_event":
            delta = event.get("event", {}).get("delta", {})
            if delta.get("type") == "text_delta":
                chunk = delta.get("text", "")
                self.reply_text += chunk
                self._streamed = True
                self.current_reply.update(self.reply_text)
                self.scroll_if_following()
        elif kind == "assistant":
            for block in event.get("message", {}).get("content", []):
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    name = block.get("name", "tool")
                    if block.get("id"):
                        self._tools[block["id"]] = name
                    detail = core.tool_summary(block)
                    self.add_note(f"⚙ {name}" + (f"  {detail}" if detail else ""))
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
                          answers: dict | None = None) -> None:
        if process is not self.state.process or process.poll() is not None:
            return
        response = {"type": "permission_response", "request_id": request_id, "allow": allowed}
        if answers is not None:
            response["answers"] = answers
        try:
            process.stdin.write(json.dumps(response) + "\n")
            process.stdin.flush()
            self.add_note("✓ Answer sent" if answers is not None else
                          ("✓ Action allowed" if allowed else "✗ Action denied"))
        except (BrokenPipeError, OSError, AttributeError):
            self.finish_error("Could not respond to the permission request.")

    def process_ended(self, process: subprocess.Popen) -> None:
        if process is self.state.process and self.busy:
            self.finish_error("Claude stopped before completing the response.")

    def finish_error(self, message: str) -> None:
        self.busy = False
        self.add_note(message, "cost")
        self.close_process(force=True)

    def close_process(self, force: bool = False) -> None:
        process = self.state.process
        self.state.process = None
        if process is None:
            return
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
            self.action_sessions()
        elif command == "/resume":
            if value:
                self.open_session(value)
            else:
                self.action_sessions()
        elif command in ("/new", "/clear"):
            self.close_process()
            self.state.session_id = None
            self.initial_session = None
            self.query_one("#conversation", VerticalScroll).remove_children()
            self.add_note("New conversation ready.")
            self.update_status()
        elif command in ("/model", "/effort", "/mode", "/cwd"):
            if not value:
                self.add_note(f"A value is required for {command}.")
                return True
            if command == "/effort" and value not in ("low", "medium", "high", "xhigh", "max"):
                self.add_note("Effort: low, medium, high, xhigh, max")
                return True
            if command == "/mode" and value not in ("manual", "acceptEdits", "auto", "dontAsk", "plan"):
                self.add_note("Mode: manual, acceptEdits, auto, dontAsk, plan")
                return True
            if command == "/cwd":
                path = Path(value).expanduser().resolve()
                if not path.is_dir():
                    self.add_note("Directory not found.")
                    return True
            self.close_process()
            if command == "/model": self.state.model = value
            if command == "/effort": self.state.effort = value
            if command == "/mode": self.state.permission_mode = value
            if command == "/cwd":
                self.state.cwd = path
                self.state.session_id = None
                self.initial_session = None
                self.reload_command_catalog()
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
        if self.busy:
            self.notify("Wait for the response to finish.")
            return
        self.push_screen(SessionPicker(), self.session_chosen)

    def session_chosen(self, session_id: str | None) -> None:
        if session_id:
            self.open_session(session_id)

    def open_session(self, session_id: str) -> None:
        self.close_process()
        self.state.session_id = session_id
        self.initial_session = session_id
        info = get_session_info(session_id)
        if info and info.cwd and Path(info.cwd).is_dir():
            self.state.cwd = Path(info.cwd)
        self.reload_command_catalog()
        area = self.query_one("#conversation", VerticalScroll)
        area.remove_children()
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
