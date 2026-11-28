"""Connector management and command terminal for the interactive interface."""

from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import threading

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, OptionList, RichLog, Static, TextArea
from textual.widgets.option_list import Option


class SkillsPanel(ModalScreen[tuple[str, str, str] | None]):
    """Browse installed skills and choose a management action."""

    CSS = """
    SkillsPanel { align: center middle; background: #10100fcc; }
    #skills-card { width: 84%; max-width: 106; height: auto; max-height: 80%;
                   border: round #d97757; background: #242320; padding: 1 2; }
    #skills-title { height: 1; color: #f4eee8; text-style: bold; }
    #skills-subtitle { height: 2; color: #a99e96; }
    #skills-search { height: 2; margin-top: 1; padding: 0 1; border: none;
                     border-bottom: solid #6b4c40; background: #34312e; color: #f4eee8; }
    #skills-search:focus { border-bottom: solid #d97757; background: #3d3834; }
    #skills-list { height: 8; background: #242320; }
    #skills-list > .option-list--option-highlighted {
        background: #704b3e; color: #fff4eb; text-style: bold;
    }
    #skills-detail { height: 4; margin: 1 0; color: #c9beb5; }
    #skills-actions { height: auto; }
    #skills-actions Button { width: auto; min-width: 12; margin-right: 1; }
    #skills-footer { height: 1; color: #a99e96; }
    """

    def __init__(self, skills: list[tuple[str, str, str, Path]]) -> None:
        super().__init__()
        self.skills = skills
        self.matches = skills

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="skills-card"):
            yield Label("Installed skills", id="skills-title")
            yield Static("User skills work across projects. Project skills stay with this directory.",
                         id="skills-subtitle")
            yield Input(placeholder="Search installed skills…", id="skills-search")
            yield OptionList(id="skills-list")
            yield Static(id="skills-detail")
            with Horizontal(id="skills-actions"):
                yield Button("Install user", id="skill-install-user", variant="primary")
                yield Button("Install project", id="skill-install-project")
                yield Button("Remove", id="skill-remove")
                yield Button("Close", id="skill-close")
            yield Static("↑↓ select  ·  Enter preview  ·  Tab actions  ·  Esc close", id="skills-footer")

    def on_mount(self) -> None:
        self.refresh_options("")
        self.query_one("#skills-search", Input).focus()

    def refresh_options(self, query: str) -> None:
        options = self.query_one("#skills-list", OptionList)
        options.clear_options()
        self.matches = [item for item in self.skills
                        if query.casefold() in " ".join(str(part) for part in item[:3]).casefold()]
        for name, scope, description, _ in self.matches:
            options.add_option(Option(f"{name:<28} {scope:<8} {description[:54]}",
                                      id=f"{scope}:{name}"))
        options.styles.height = min(12, max(4, len(self.matches) + 3))
        if self.matches:
            options.highlighted = 0
        else:
            options.add_option(Option("No matching skills" if self.skills else "No skills installed yet"))
        self.query_one("#skill-remove", Button).disabled = not self.matches
        self.update_detail()

    def selected(self) -> tuple[str, str] | None:
        index = self.query_one("#skills-list", OptionList).highlighted
        if index is None or not 0 <= index < len(self.matches):
            return None
        name, scope, _, _ = self.matches[index]
        return name, scope

    def update_detail(self) -> None:
        selection = self.selected()
        detail = self.query_one("#skills-detail", Static)
        if selection is None:
            detail.update("No skills installed yet. Install a skill directory or Git repository to get started.")
            return
        name, scope = selection
        item = next(item for item in self.matches if item[0] == name and item[1] == scope)
        detail.update(f"{name}  ·  {scope}\n{item[2]}\n{item[3]}")

    def on_input_changed(self, event: Input.Changed) -> None:
        self.refresh_options(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if selected := self.selected():
            self.dismiss(("preview", *selected))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if selected := self.selected():
            self.dismiss(("preview", *selected))

    def on_key(self, event: events.Key) -> None:
        if self.focused and self.focused.id == "skills-search" and event.key in ("up", "down"):
            options = self.query_one("#skills-list", OptionList)
            if self.matches:
                options.highlighted = max(0, min(len(self.matches) - 1,
                                                  (options.highlighted or 0) + (-1 if event.key == "up" else 1)))
            event.stop()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self.update_detail()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        match event.button.id:
            case "skill-install-user":
                self.dismiss(("install", "", "user"))
            case "skill-install-project":
                self.dismiss(("install", "", "project"))
            case "skill-remove":
                if selected := self.selected():
                    self.dismiss(("remove", *selected))
            case "skill-close":
                self.dismiss(None)

    def key_escape(self) -> None:
        self.dismiss(None)


class McpPanel(ModalScreen[tuple[str, str | None] | None]):
    CSS = """
    McpPanel { align: center middle; background: #10100fcc; }
    #mcp-card { width: 88%; max-width: 130; height: auto; max-height: 80%; border: round #d97757;
                background: #242320; padding: 1 2; }
    #mcp-list { height: 9; background: #242320; }
    #mcp-list > .option-list--option-highlighted { background: #704b3e; color: #fff4eb; text-style: bold; }
    #mcp-detail { height: 5; color: #c9beb5; margin: 1 0; }
    .mcp-buttons { height: auto; }
    .mcp-buttons Button { margin: 0 1 1 0; min-width: 8; }
    """

    def __init__(self, servers: list[dict] | None = None):
        super().__init__()
        self.servers = servers or []
        self.selected: str | None = None

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="mcp-card"):
            yield Label("MCP CONNECTORS  ·  ↑↓ select · Tab actions · Esc close")
            yield Static("Loading connection status…", id="mcp-count")
            yield OptionList(id="mcp-list")
            yield Static(id="mcp-detail")
            with Horizontal(classes="mcp-buttons"):
                yield Button("Add URL", id="add-url", variant="primary")
                yield Button("Add cmd", id="add-command")
                yield Button("OAuth login", id="login")
                yield Button("Reconnect", id="reconnect")
                yield Button("Disable", id="toggle")
            with Horizontal(classes="mcp-buttons"):
                yield Button("Logout", id="logout")
                yield Button("Remove", id="remove")
                yield Button("Refresh", id="refresh")
                yield Button("Terminal", id="terminal")
                yield Button("Close", id="close")

    def on_mount(self) -> None:
        self.fit_height()
        self.set_servers(self.servers)
        self.query_one("#mcp-list", OptionList).focus()

    def on_resize(self, event: events.Resize) -> None:
        self.fit_height()

    def fit_height(self) -> None:
        height = self.app.size.height
        list_height, detail_height = ((9, 5) if height >= 40 else
                                      (6, 4) if height >= 28 else
                                      (4, 3) if height >= 24 else (3, 2))
        self.query_one("#mcp-list", OptionList).styles.height = min(
            list_height, max(4, len(self.servers) + 3))
        self.query_one("#mcp-detail", Static).styles.height = detail_height

    def set_servers(self, servers: list[dict]) -> None:
        self.servers = servers
        if not self.is_mounted:
            return
        self.fit_height()
        options = self.query_one("#mcp-list", OptionList)
        options.clear_options()
        if servers:
            entries = []
            for item in servers:
                healthy = item.get("status") in ("connected", "ready")
                label = Text()
                label.append("●  " if healthy else "○  ", style="#7cc998" if healthy else "#d9a66a")
                label.append(f"{item.get('name', '?'):25}", style="bold #f1e9e2")
                label.append(f"  {item.get('status', '?'):12}", style="#7cc998" if healthy else "#d9a66a")
                label.append(f"  {len(item.get('tools', []))} tools", style="#b8ada5")
                entries.append(Option(label, id=item.get("name", "?")))
            options.add_options(entries)
            names = {item.get("name") for item in servers}
            self.selected = self.selected if self.selected in names else servers[0].get("name")
            options.highlighted = next((i for i, item in enumerate(servers)
                                        if item.get("name") == self.selected), 0)
            self.show_detail()
        else:
            self.selected = None
            options.add_option(Option("No MCP servers configured yet", id="none"))
            self.query_one("#mcp-detail", Static).update(
                "Add a remote URL or local server command. The built-in browser appears when Claude starts.")
        self.query_one("#mcp-count", Static).update(f"{len(servers)} connectors  ·  user and project scopes")

    def show_detail(self) -> None:
        item = next((value for value in self.servers if value.get("name") == self.selected), None)
        if not item:
            return
        built_in = item.get("scope") in {"built-in", "dynamic"} and item.get("name") in {"browser", "interface"}
        self.query_one("#toggle", Button).label = ("Enable" if item.get("status") == "disabled"
                                                   else "Disable")
        for action in ("login", "logout", "remove"):
            self.query_one(f"#{action}", Button).disabled = built_in
        tools = item.get("tools", [])
        names = ", ".join(tool.get("name", "?") for tool in tools[:8])
        if len(tools) > 8:
            names += f"  +{len(tools)-8} more"
        lines = [f"{item.get('name')} · {item.get('status')} · {item.get('scope') or 'session'}"]
        if item.get("error"):
            lines.append(str(item["error"])[:240])
        if names:
            lines.append(f"Tools: {names}")
        lines.append("Built into this app; available while Claude runs." if built_in else
                     "OAuth opens your browser. Disable keeps configuration; Logout clears its OAuth credentials.")
        self.query_one("#mcp-detail", Static).update("\n".join(lines))

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_id != "none":
            self.selected = event.option_id
            self.show_detail()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_id != "none":
            self.selected = event.option_id
            self.show_detail()
            (self.query_one("#reconnect", Button) if self.query_one("#login", Button).disabled else
             self.query_one("#login", Button)).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id or "close"
        if action == "close":
            self.dismiss(None)
        elif action in {"add-url", "add-command", "refresh", "terminal"} or self.selected:
            self.dismiss((action, self.selected))

    def key_escape(self) -> None:
        self.dismiss(None)


class TerminalPanel(ModalScreen[None]):
    CSS = """
    TerminalPanel { align: center middle; background: #10100fcc; }
    #terminal-card { width: 92%; height: 82%; border: round #d97757;
                     background: #1e1d1b; padding: 1 2; }
    #terminal-log { height: 1fr; background: #151514; color: #e9e5df;
                    border: solid #443c36; margin: 1 0; }
    #terminal-command { height: 4; border: solid #845b4c; }
    #terminal-stdin { height: 3; }
    #terminal-actions { height: 3; }
    #terminal-actions Button { margin-right: 1; }
    """

    def __init__(self, cwd: Path, command: str = "", auto_run: bool = False):
        super().__init__()
        self.cwd = cwd
        self.initial_command = command
        self.auto_run = auto_run
        self.process: subprocess.Popen | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="terminal-card"):
            yield Label(f"TERMINAL  ·  {self.cwd}  ·  Esc close")
            yield RichLog(id="terminal-log", highlight=False, markup=False, wrap=True)
            yield TextArea(self.initial_command, id="terminal-command")
            with Horizontal(id="terminal-actions"):
                yield Button("Run", id="terminal-run", variant="primary")
                yield Button("Run interactive", id="terminal-interactive")
                yield Button("Stop", id="terminal-stop")
                yield Button("Close", id="terminal-close")
            yield Input(placeholder="Input for a running command · Enter to send", id="terminal-stdin")

    def on_mount(self) -> None:
        self.query_one("#terminal-command", TextArea).focus()
        if self.auto_run:
            self.call_after_refresh(self.run_command)

    def write_output(self, value: str) -> None:
        if self.is_mounted:
            self.query_one("#terminal-log", RichLog).write(Text.from_ansi(value.rstrip("\r\n")))

    def run_command(self) -> None:
        if self.process and self.process.poll() is None:
            self.write_output("A command is already running. Stop it first.")
            return
        command = self.query_one("#terminal-command", TextArea).text.strip()
        if not command:
            return
        self.write_output(f"$ {command}")
        try:
            self.process = subprocess.Popen(command, shell=True, cwd=self.cwd,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.STDOUT, text=True,
                                            encoding="utf-8", errors="replace", bufsize=1,
                                            start_new_session=os.name == "posix")
        except OSError as error:
            self.write_output(str(error))
            return
        process = self.process

        def read_output():
            try:
                with process.stdout:
                    for line in process.stdout:
                        self.app.call_from_thread(self.write_output, line)
                result = process.wait()
                self.app.call_from_thread(self.write_output, f"[exit {result}]")
            except RuntimeError:
                pass
            finally:
                if process.stdin:
                    process.stdin.close()

        threading.Thread(target=read_output, daemon=True).start()

    def stop_command(self) -> None:
        process = self.process
        if process and process.poll() is None:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGTERM)
            else:
                process.terminate()
            self.write_output("[stopped]")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self.process and self.process.poll() is None and self.process.stdin:
            try:
                self.process.stdin.write(event.value + "\n")
                self.process.stdin.flush()
                self.write_output("[input sent]")
            except OSError as error:
                self.write_output(str(error))
        event.input.value = ""

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        if action == "terminal-run":
            self.run_command()
        elif action == "terminal-interactive":
            command = self.query_one("#terminal-command", TextArea).text.strip()
            if command:
                self.stop_command()
                with self.app.suspend():
                    result = subprocess.call(command, shell=True, cwd=self.cwd)
                self.write_output(f"$ {command}\n[interactive exit {result}]")
        elif action == "terminal-stop":
            self.stop_command()
        elif action == "terminal-close":
            self.dismiss(None)

    def key_escape(self) -> None:
        self.dismiss(None)

    def on_unmount(self) -> None:
        self.stop_command()
