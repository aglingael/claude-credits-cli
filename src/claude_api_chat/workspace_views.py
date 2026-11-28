"""Terminal panels for background tasks and project files."""

from __future__ import annotations

import mimetypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Iterable
import uuid

from platformdirs import user_data_path

from pygments.lexers import get_lexer_for_filename
from pygments.util import ClassNotFound
from rich.syntax import Syntax
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DirectoryTree, Label, Markdown, OptionList, Static
from textual.widgets.option_list import Option


FINISHED_TASK_STATES = frozenset({"completed", "success", "failed", "stopped", "killed", "interrupted"})
TASK_CACHE = user_data_path("claude-credits-cli") / "tasks"


def task_duration(task: dict, now: float | None = None) -> str:
    start = task.get("started_at")
    if not isinstance(start, (int, float)):
        return "duration unknown"
    end = task.get("finished_at") or now or time.time()
    seconds = max(0, int(end - start))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m"


def short_task_description(task: dict) -> str:
    value = " ".join(str(task.get("description") or task.get("summary") or task.get("task_id")).split())
    if value.startswith("cd "):
        for separator in (" && ", " ; ", "; "):
            if separator in value:
                command = value.split(separator, 1)[1]
                if command:
                    return command
        first = value[3:].split(" ", 1)[0]
        return "cd …/" + Path(first).name if "/" in first else value
    return value


def task_kind(task: dict) -> str:
    return "Agent" if task.get("task_type") in {"subagent", "local_agent"} else "Task"


def task_cache_path(session_id: str) -> Path:
    return TASK_CACHE / (hashlib.sha256(session_id.encode("utf-8")).hexdigest() + ".json")


def save_task_cache(session_id: str | None, tasks: dict[str, dict]) -> None:
    if not session_id:
        return
    try:
        uuid.UUID(session_id)
    except ValueError:
        return
    target = task_cache_path(session_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + f".{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps({"session_id": session_id, "tasks": tasks}, ensure_ascii=False),
                             encoding="utf-8")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def task_label(task: dict) -> Text:
    kind = task_kind(task)
    description = short_task_description(task)
    status = str(task.get("status", "running"))
    color = ("#79c99a" if status in {"completed", "success"} else
             "#e0b875" if status in {"running", "in_progress", "pending"} else "#e58a6b")
    label = Text()
    label.append(f"{kind:<6}", style="#d9a28c" if kind == "Agent" else "#b7aaa1")
    label.append(f" {status:<11}", style=color)
    label.append(f" {task_duration(task):>8}  ", style="#a99e96")
    label.append(description[:75])
    return label


def compact_task_label(task: dict) -> Text:
    kind = task_kind(task)
    status = str(task.get("status", "running"))
    color = ("#79c99a" if status in {"completed", "success"} else
             "#e0b875" if status in {"running", "in_progress", "pending"} else "#e58a6b")
    description = short_task_description(task)
    label = Text()
    label.append("● ", style=color)
    elapsed = task_duration(task)
    label.append(f"{elapsed:>5}  " if elapsed != "duration unknown" else "  —    ", style="#a99e96")
    label.append(f"{kind} ", style="#d9a28c" if kind == "Agent" else "#b7aaa1")
    label.append(description[:13] + ("…" if len(description) > 13 else ""))
    return label


def load_saved_tasks(session_path: Path | None) -> dict[str, dict]:
    """Restore task lifecycle information recorded in a Claude session file."""
    tasks: dict[str, dict] = {}
    if session_path is None:
        return tasks
    try:
        with session_path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if item.get("type") != "system" or item.get("subtype") not in {
                        "task_started", "task_progress", "task_updated", "task_notification"}:
                    continue
                task_id = item.get("task_id")
                if not task_id:
                    continue
                task = tasks.setdefault(task_id, {"task_id": task_id, "status": "running"})
                task.update({key: item[key] for key in (
                    "description", "task_type", "status", "summary", "output_file",
                    "usage", "last_tool_name") if item.get(key) is not None})
                task.update(item.get("patch") or {})
    except OSError:
        pass
    try:
        uuid.UUID(session_path.stem)
        saved = json.loads(task_cache_path(session_path.stem).read_text(encoding="utf-8"))
        if saved.get("session_id") == session_path.stem and isinstance(saved.get("tasks"), dict):
            tasks.update({key: value for key, value in saved["tasks"].items() if isinstance(value, dict)})
    except (OSError, ValueError, TypeError):
        pass
    for task in tasks.values():
        if task.get("status", "running") not in FINISHED_TASK_STATES:
            task["status"] = "interrupted"
            task.setdefault("finished_at", task.get("updated_at", task.get("started_at")))
    return tasks


class TaskPanel(ModalScreen[None]):
    CSS = """
    TaskPanel { align: center middle; background: #10100fcc; }
    #task-card { width: 90%; max-width: 126; height: 76%; max-height: 35;
                 border: round #d97757; background: #242320; padding: 1 2; }
    #task-title { height: 1; color: #f4eee8; text-style: bold; }
    #task-subtitle { height: 1; color: #a99e96; }
    #task-list { height: 1fr; background: #242320; margin-top: 1; }
    #task-list > .option-list--option-highlighted { background: #704b3e; color: #fff4eb; }
    #task-detail { height: 5; padding: 0 1; background: #302d2a; color: #d6cbc3; }
    #task-actions { height: 3; margin-top: 1; }
    #task-actions Button { width: auto; min-width: 13; margin-right: 1; }
    #task-footer { height: 1; color: #a99e96; }
    """

    def __init__(self, tasks: dict[str, dict]) -> None:
        super().__init__()
        self.tasks = tasks
        self.ids: list[str] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="task-card"):
            yield Label("Background tasks & agents", id="task-title")
            yield Static("Live work and completed history in this session", id="task-subtitle")
            yield OptionList(id="task-list")
            yield Static(id="task-detail")
            with Horizontal(id="task-actions"):
                yield Button("Stop selected", id="stop-task")
                yield Button("Open output", id="open-task-output")
                yield Button("Close", id="close-task")
            yield Static("↑↓ select  ·  Tab actions  ·  Esc close", id="task-footer")

    def on_mount(self) -> None:
        self.refresh_tasks()
        self.query_one("#task-list", OptionList).focus()

    def refresh_tasks(self) -> None:
        options = self.query_one("#task-list", OptionList)
        selected = self.selected_id
        self.ids = sorted(self.tasks, key=lambda key: (
            self.tasks[key].get("status") in FINISHED_TASK_STATES, key))
        options.clear_options()
        for task_id in self.ids:
            options.add_option(Option(task_label(self.tasks[task_id]), id=task_id))
        self.query_one("#task-card", Vertical).styles.height = min(
            35, max(21, len(self.ids) + 19), max(12, self.app.size.height - 2)
        )
        if self.ids:
            options.highlighted = self.ids.index(selected) if selected in self.ids else 0
        self.update_detail()

    @property
    def selected_id(self) -> str | None:
        options = self.query_one("#task-list", OptionList)
        index = options.highlighted
        return self.ids[index] if index is not None and 0 <= index < len(self.ids) else None

    def update_detail(self) -> None:
        task_id = self.selected_id
        detail = self.query_one("#task-detail", Static)
        if task_id is None:
            detail.update("No background tasks yet. They will appear here when Claude starts one.")
            return
        task = self.tasks[task_id]
        usage = task.get("usage") or {}
        lines = [f"ID: {task_id}  ·  {task.get('status', 'running')}  ·  {task_duration(task)}",
                 str(task.get("description") or task.get("summary") or ""),
                 f"Last tool: {task.get('last_tool_name') or '—'}  ·  tool calls: {usage.get('tool_uses', '—')}",
                 f"Output: {task.get('output_file') or '—'}"]
        detail.update("\n".join(lines))

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self.update_detail()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close-task":
            self.dismiss(None)
        elif event.button.id == "stop-task" and self.selected_id:
            if self.tasks[self.selected_id].get("status") not in FINISHED_TASK_STATES:
                self.app.stop_background_task(self.selected_id)
        elif event.button.id == "open-task-output" and self.selected_id:
            output = self.tasks[self.selected_id].get("output_file")
            if output and Path(output).is_file():
                self.app.open_project_file(Path(output))

    def key_escape(self) -> None:
        self.dismiss(None)


class ProjectTree(DirectoryTree):
    def filter_paths(self, paths: Iterable[Path]) -> Iterable[Path]:
        hidden = {".git", ".venv", "node_modules", "__pycache__", ".next"}
        return (path for path in paths if path.name not in hidden)


class FilePanel(ModalScreen[None]):
    CSS = """
    FilePanel { align: center middle; background: #10100fcc; }
    #file-card { width: 94%; max-width: 150; height: 88%; max-height: 46;
                 border: round #d97757; background: #242320; padding: 1 2; }
    #file-title { height: 1; color: #f4eee8; text-style: bold; }
    #file-location { height: 1; color: #a99e96; overflow: hidden; }
    #file-body { height: 1fr; margin-top: 1; }
    #file-tree { width: 34%; min-width: 24; height: 1fr; border-right: solid #6b4c40; }
    #file-preview { width: 1fr; height: 1fr; padding: 0 1; scrollbar-size: 1 1; }
    #file-preview Static, #file-preview Markdown { width: 100%; height: auto; }
    #file-actions { height: 3; margin-top: 1; }
    #file-actions Button { width: auto; min-width: 14; margin-right: 1; }
    #file-footer { height: 1; color: #a99e96; }
    """

    def __init__(self, root: Path, initial_file: Path | None = None) -> None:
        super().__init__()
        self.root_path = root.resolve()
        self.selected_path: Path | None = None
        self.initial_file = initial_file

    def compose(self) -> ComposeResult:
        with Vertical(id="file-card"):
            yield Label("Project files", id="file-title")
            yield Static(str(self.root_path), id="file-location")
            with Horizontal(id="file-body"):
                yield ProjectTree(self.root_path, id="file-tree")
                with VerticalScroll(id="file-preview"):
                    yield Static("Choose a file to preview it here.")
            with Horizontal(id="file-actions"):
                yield Button("Open externally", id="open-file")
                yield Button("Reveal in folder", id="reveal-file")
                yield Button("Refresh", id="refresh-files")
                yield Button("Close", id="close-files")
            yield Static("↑↓ browse  ·  Enter expand/preview  ·  Tab actions  ·  Esc close", id="file-footer")

    def on_mount(self) -> None:
        self.query_one("#file-tree", ProjectTree).focus()
        if self.initial_file:
            self.preview_file(self.initial_file)

    def on_directory_tree_file_selected(self, event: DirectoryTree.FileSelected) -> None:
        self.preview_file(event.path)

    def preview_file(self, path: Path) -> None:
        path = path.resolve()
        if not path.is_relative_to(self.root_path) or not path.is_file():
            return
        self.selected_path = path
        self.query_one("#file-location", Static).update(str(path))
        pane = self.query_one("#file-preview", VerticalScroll)
        pane.remove_children()
        try:
            size = path.stat().st_size
            if size > 1_000_000:
                pane.mount(Static(f"{path.name} · {size:,} bytes\nToo large to preview. Open externally."))
                return
            data = path.read_bytes()
        except OSError as error:
            pane.mount(Static(f"Could not read {path.name}: {error}"))
            return
        mime = mimetypes.guess_type(path.name)[0] or ""
        if b"\0" in data[:4096] or (not mime.startswith("text/") and path.suffix.lower() in
                                     {".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".svgz", ".mp4", ".mov"}):
            pane.mount(Static(f"{path.name} · {size:,} bytes · {mime or 'binary file'}\n"
                              "Open externally to view it in the right app."))
            return
        text = data.decode("utf-8", errors="replace")
        if path.suffix.lower() in {".md", ".markdown"}:
            pane.mount(Markdown(text, open_links=False))
            return
        try:
            lexer = get_lexer_for_filename(path.name, text).aliases[0]
        except (ClassNotFound, IndexError):
            lexer = "text"
        pane.mount(Static(Syntax(text, lexer, theme="monokai", line_numbers=True,
                                 word_wrap=True, background_color="#242320")))

    def on_markdown_link_clicked(self, event: Markdown.LinkClicked) -> None:
        event.stop()
        if self.selected_path:
            from .tui import local_link_path
            linked = local_link_path(event.href, self.selected_path.parent)
            if linked:
                self.preview_file(linked)
                return
        if event.href.startswith(("https://", "http://")):
            self.app.open_url(event.href)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close-files":
            self.dismiss(None)
        elif event.button.id == "refresh-files":
            self.query_one("#file-tree", ProjectTree).reload()
        elif self.selected_path and event.button.id in {"open-file", "reveal-file"}:
            try:
                open_external(self.selected_path, reveal=event.button.id == "reveal-file")
            except OSError as error:
                self.query_one("#file-preview", VerticalScroll).mount(Static(f"Could not open file: {error}"))

    def key_escape(self) -> None:
        self.dismiss(None)


def open_external(path: Path, *, reveal: bool = False) -> None:
    """Open a file with the system app, or show its containing folder."""
    if sys.platform == "darwin":
        command = ["open", "-R", str(path)] if reveal else ["open", str(path)]
    elif os.name == "nt":
        command = ["explorer", "/select,", str(path)] if reveal else None
        if command is None:
            os.startfile(str(path))  # type: ignore[attr-defined]
            return
    else:
        command = ["xdg-open", str(path.parent if reveal else path)]
    subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class WorkspaceSidebar(Vertical):
    """Collapsible project navigation beside the conversation."""

    DEFAULT_CSS = """
    WorkspaceSidebar { display: none; width: 36; min-width: 28; height: 1fr;
                       border-left: solid #6b4c40; background: #242320; padding: 1; }
    WorkspaceSidebar.visible { display: block; }
    #workspace-heading { height: 1; color: #f4eee8; text-style: bold; }
    #workspace-tabs { height: 3; }
    #workspace-tabs Button { width: 1fr; min-width: 0; margin-right: 1; }
    #workspace-task-list { height: 6; max-height: 50%; text-wrap: nowrap; }
    #workspace-file-tree { height: 1fr; }
    #workspace-task-list > .option-list--option-highlighted {
        background: #704b3e; color: #fff4eb;
    }
    #workspace-note { height: 5; color: #a99e96; text-wrap: nowrap; overflow: hidden; }
    #workspace-linked { display: none; height: 2; color: #d9a28c; overflow: hidden; }
    #workspace-link-actions { display: none; height: 3; }
    #workspace-link-actions Button { width: 1fr; min-width: 0; margin-right: 1; }
    #workspace-stop-task { display: none; width: 1fr; height: 3; margin-bottom: 1;
                           background: #713e34; color: #fff4eb; }
    #workspace-actions { height: 3; }
    #workspace-actions Button { width: 1fr; min-width: 0; margin-right: 1; }
    """

    def __init__(self, root: Path, tasks: dict[str, dict], **kwargs) -> None:
        super().__init__(**kwargs)
        self.root_path = root.resolve()
        self.tasks = tasks
        self.mode: str | None = None
        self.ids: list[str] = []
        self.stopping_ids: set[str] = set()
        self.linked_file: Path | None = None

    def compose(self) -> ComposeResult:
        yield Label("Workspace", id="workspace-heading")
        with Horizontal(id="workspace-tabs"):
            yield Button("Tasks", id="workspace-tasks")
            yield Button("Files", id="workspace-files")
        yield OptionList(id="workspace-task-list")
        yield ProjectTree(self.root_path, id="workspace-file-tree")
        yield Static(id="workspace-note")
        yield Static(id="workspace-linked")
        with Horizontal(id="workspace-link-actions"):
            yield Button("Preview", id="workspace-preview-link")
            yield Button("Open", id="workspace-open-link")
            yield Button("Reveal", id="workspace-reveal-link")
        yield Button("Stop selected", id="workspace-stop-task", variant="error")
        with Horizontal(id="workspace-actions"):
            yield Button("Expand", id="workspace-expand")
            yield Button("Hide", id="workspace-hide")

    def on_mount(self) -> None:
        self.query_one("#workspace-task-list", OptionList).display = False
        self.query_one("#workspace-file-tree", ProjectTree).display = False
        self.refresh_tasks()

    def show_mode(self, mode: str, *, toggle: bool = True) -> None:
        if toggle and self.mode == mode and self.has_class("visible"):
            self.hide()
            return
        self.mode = mode
        self.add_class("visible")
        tasks = self.query_one("#workspace-task-list", OptionList)
        files = self.query_one("#workspace-file-tree", ProjectTree)
        tasks.display = mode == "tasks"
        files.display = mode == "files"
        self.query_one("#workspace-stop-task", Button).display = mode == "tasks"
        self.query_one("#workspace-heading", Label).update(
            "Background tasks & agents" if mode == "tasks" else "Project files")
        self.query_one("#workspace-note", Static).update(
            ("Select a task for details." if self.tasks else
             "No tasks yet. Claude's background work will appear here.") if mode == "tasks" else
            "Select a file for a larger preview.")
        if mode == "tasks":
            self.update_task_note()
        (tasks if mode == "tasks" else files).focus()

    async def reveal_file(self, path: Path) -> None:
        """Expand the tree to a linked file and let the user choose how to open it."""
        path = path.resolve()
        self.linked_file = path
        root = path.parent
        if root != self.root_path:
            self.set_root(root)
        self.show_mode("files", toggle=False)
        self.query_one("#workspace-linked", Static).update(f"Linked file: {path.name}")
        self.query_one("#workspace-linked", Static).display = True
        self.query_one("#workspace-link-actions", Horizontal).display = True
        tree = self.query_one("#workspace-file-tree", ProjectTree)
        await tree.reload()
        node = tree.root
        child = next((item for item in node.children if item.data and
                      item.data.path == path), None)
        if child is None:
            self.query_one("#workspace-note", Static).update(str(path))
            return
        node = child
        tree.select_node(node)
        tree.move_cursor(node)
        tree.scroll_to_node(node, animate=False)
        self.query_one("#workspace-note", Static).update(
            "Enter to preview · Expand for full view")

    def hide(self) -> None:
        self.remove_class("visible")
        self.app.query_one("#composer").focus()

    def clear_link(self) -> None:
        self.linked_file = None
        self.query_one("#workspace-linked", Static).display = False
        self.query_one("#workspace-link-actions", Horizontal).display = False

    def set_root(self, root: Path) -> None:
        root = root.resolve()
        if root == self.root_path:
            return
        self.root_path = root
        self.query_one("#workspace-file-tree", ProjectTree).path = root
        self.query_one("#workspace-file-tree", ProjectTree).reload()

    def refresh_tasks(self) -> None:
        options = self.query_one("#workspace-task-list", OptionList)
        self.stopping_ids = {task_id for task_id in self.stopping_ids
                             if task_id in self.tasks and
                             self.tasks[task_id].get("status") not in FINISHED_TASK_STATES}
        selected = self.ids[options.highlighted] if options.highlighted is not None and 0 <= options.highlighted < len(self.ids) else None
        self.ids = sorted(self.tasks, key=lambda key: (
            self.tasks[key].get("status") in FINISHED_TASK_STATES, key))
        options.clear_options()
        for task_id in self.ids:
            options.add_option(Option(compact_task_label(self.tasks[task_id]), id=task_id))
        if self.ids:
            options.highlighted = self.ids.index(selected) if selected in self.ids else 0
        options.styles.height = min(14, max(5, len(self.ids) + 3))
        if self.mode == "tasks":
            self.update_task_note()

    def update_task_note(self) -> None:
        index = self.query_one("#workspace-task-list", OptionList).highlighted
        stop_button = self.query_one("#workspace-stop-task", Button)
        if index is None or not 0 <= index < len(self.ids):
            stop_button.disabled = True
            self.query_one("#workspace-note", Static).update(
                "No tasks yet. Claude's background work will appear here.")
            return
        task = self.tasks[self.ids[index]]
        process = self.app.state.process
        stop_button.disabled = (self.ids[index] in self.stopping_ids or
                                task.get("status") in FINISHED_TASK_STATES or
                                process is None or process.poll() is not None)
        description = short_task_description(task)
        self.query_one("#workspace-note", Static).update(
            f"{task.get('status', 'running')}  ·  {task_duration(task)}\n"
            f"{description[:28]}\n"
            f"Last: {task.get('last_tool_name') or '—'}\nEnter for details")

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == "workspace-task-list":
            self.update_task_note()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "workspace-task-list":
            self.app.push_screen(TaskPanel(self.tasks))

    def on_directory_tree_file_selected(self, event: DirectoryTree.FileSelected) -> None:
        self.app.open_project_file(event.path)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        match event.button.id:
            case "workspace-tasks":
                self.show_mode("tasks")
            case "workspace-files":
                if self.mode != "files":
                    self.app.action_files()
            case "workspace-hide":
                self.hide()
            case "workspace-stop-task":
                index = self.query_one("#workspace-task-list", OptionList).highlighted
                if index is not None and 0 <= index < len(self.ids):
                    task_id = self.ids[index]
                    if self.tasks[task_id].get("status") not in FINISHED_TASK_STATES:
                        self.app.stop_background_task(task_id)
                        self.stopping_ids.add(task_id)
                        event.button.disabled = True
            case "workspace-expand":
                if self.mode == "tasks":
                    self.app.push_screen(TaskPanel(self.tasks))
                else:
                    self.app.push_screen(FilePanel(self.root_path))
            case "workspace-preview-link" if self.linked_file:
                self.app.open_project_file(self.linked_file)
            case "workspace-open-link" if self.linked_file:
                open_external(self.linked_file)
            case "workspace-reveal-link" if self.linked_file:
                open_external(self.linked_file, reveal=True)
