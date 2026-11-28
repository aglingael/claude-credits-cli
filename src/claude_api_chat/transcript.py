"""Compact, chronological rendering of Claude's tool activity."""

from __future__ import annotations

import json
from pathlib import Path
import re

from rich.text import Text
from textual import events
from textual.widgets import Static

from . import core

FILE_TOOLS = {"Read", "Edit", "MultiEdit", "Write", "NotebookEdit"}
TODO_MARKS = {"completed": "☑", "in_progress": "◐", "pending": "☐"}
MAX_DETAIL_LINES = 40
INTERNAL_PREFIXES = ("<local-command", "<task-notification>", "<system-reminder>", "<command-name>")


def tool_name(name: str) -> str:
    """mcp__browser__open → browser·open; other names are kept."""
    if name.startswith("mcp__"):
        server, _, tool = name[5:].partition("__")
        return f"{server}·{tool}" if tool else server
    return name


def tool_target(block: dict, cwd: Path) -> Path | None:
    tool_input = block.get("input") or {}
    file_name = (tool_input.get("file_path") or tool_input.get("notebook_path")
                 if isinstance(tool_input, dict) else None)
    if block.get("name") not in FILE_TOOLS or not isinstance(file_name, str):
        return None
    path = Path(file_name).expanduser()
    return path if path.is_absolute() else cwd / path


def short(value: str, limit: int = 100) -> str:
    value = " ".join(str(value).split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def relative_place(value, cwd: Path) -> str | None:
    """A searched path relative to the project; None when it is the project itself."""
    if not value:
        return None
    try:
        path = Path(str(value)).expanduser().resolve()
        base = cwd.resolve()
        if path == base:
            return None
        return str(path.relative_to(base))
    except (ValueError, OSError):
        return core.display_path(value)


def tool_parts(block: dict, cwd: Path) -> tuple[str, str, str]:
    """A tool call as (name, arguments, tag), the way Claude Code labels it."""
    name = str(block.get("name") or "tool")
    tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
    if name == "TodoWrite":
        return "Update plan", "", ""
    if name.startswith("mcp__"):
        server, _, tool = name[5:].partition("__")
        return (f"{server} · {tool}" if tool else server), short(core.tool_summary(block)), "MCP"
    if name in {"Task", "Agent"}:
        return (str(tool_input.get("subagent_type") or "Agent"),
                short(tool_input.get("description") or ""), "agent")
    if name == "Grep":
        where = relative_place(tool_input.get("path"), cwd) or tool_input.get("glob")
        return "Search", short(f'"{tool_input.get("pattern", "")}"' + (f" in {where}" if where else "")), ""
    if name == "Glob":
        where = relative_place(tool_input.get("path"), cwd)
        return "Glob", short(str(tool_input.get("pattern", "")) + (f" in {where}" if where else "")), ""
    target = tool_target(block, cwd)
    if target is not None:
        try:
            return name, str(target.relative_to(cwd)), ""
        except ValueError:
            return name, core.display_path(target), ""
    if name in {"Bash", "Shell"} and isinstance(tool_input.get("command"), str):
        # Like Claude Code: show the command itself, not its description.
        return name, short(tool_input["command"]), ""
    return name, short(core.tool_summary(block)), ""


def tool_label(block: dict, cwd: Path) -> str:
    name, args, _ = tool_parts(block, cwd)
    return f"{name}({args})" if args else name


def result_text(content) -> str:
    if isinstance(content, list):
        content = "\n".join(item.get("text", "") for item in content
                            if isinstance(item, dict) and isinstance(item.get("text"), str))
    if not isinstance(content, str):
        return ""
    # Claude Code wraps tool errors in markup meant for the model, not for people.
    return re.sub(r"</?tool_use_error>", "", content)


def changed_lines(old: str, new: str) -> tuple[int, int]:
    return len(new.splitlines()), len(old.splitlines())


def result_summary(block: dict, result: dict) -> str:
    """One line describing a tool result, in the spirit of Claude Code's ⎿ line."""
    name = block.get("name")
    tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
    text = result_text(result.get("content")).strip()
    lines = result.get("line_count") or len(text.splitlines())
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    if result.get("is_error"):
        return first[:160] or "Failed"
    if name == "Read":
        return f"Read {lines} line{'s' * (lines != 1)}"
    if name in {"Edit", "MultiEdit"}:
        edits = tool_input.get("edits") or [tool_input]
        added = removed = 0
        for edit in edits if isinstance(edits, list) else []:
            if isinstance(edit, dict):
                plus, minus = changed_lines(str(edit.get("old_string", "")), str(edit.get("new_string", "")))
                added, removed = added + plus, removed + minus
        return f"Updated · +{added} −{removed} lines"
    if name == "Write":
        written = len(str(tool_input.get("content", "")).splitlines())
        return f"Wrote {written} line{'s' * (written != 1)}"
    if name == "TodoWrite":
        todos = [todo for todo in tool_input.get("todos") or [] if isinstance(todo, dict)]
        done = sum(todo.get("status") == "completed" for todo in todos)
        current = next((todo.get("activeForm") or todo.get("content") for todo in todos
                        if todo.get("status") == "in_progress"), None)
        return f"{done}/{len(todos)} done" + (f" · now: {current}" if current else "")
    if not first:
        return "Done" if name not in {"Bash", "Shell", "Grep", "Glob"} else "No output"
    summary = first[:110] + ("…" if len(first) > 110 else "")
    return summary + (f"  … +{lines - 1} lines" if lines > 1 else "")


def todo_lines(todos) -> list[Text]:
    rows = []
    for todo in todos if isinstance(todos, list) else []:
        if not isinstance(todo, dict):
            continue
        status = todo.get("status", "pending")
        label = (todo.get("activeForm") if status == "in_progress" else None) or todo.get("content", "")
        style = ("#8ba98b strike" if status == "completed" else
                 "bold #e0b875" if status == "in_progress" else "#d6cbc3")
        rows.append(Text(f"  {TODO_MARKS.get(status, '☐')} {label}", style=style))
    return rows


def tool_details(block: dict, result: dict | None) -> list[Text]:
    """What a click reveals: the diff of an edit, or the output of a command."""
    name = block.get("name")
    tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
    rows: list[Text] = []
    if name in {"Edit", "MultiEdit"}:
        edits = tool_input.get("edits") or [tool_input]
        for edit in edits if isinstance(edits, list) else []:
            if not isinstance(edit, dict):
                continue
            rows += [Text(f"- {line}", style="#e8a39b on #3a2422") for line in str(edit.get("old_string", "")).splitlines()]
            rows += [Text(f"+ {line}", style="#a9d1a6 on #1f3324") for line in str(edit.get("new_string", "")).splitlines()]
    elif name == "Write":
        rows = [Text(f"+ {line}", style="#a9d1a6 on #1f3324") for line in str(tool_input.get("content", "")).splitlines()]
    elif name != "Read" and result is not None:
        rows = [Text(line, style="#c76d65" if result.get("is_error") else "#b7aaa1")
                for line in result_text(result.get("content")).rstrip().splitlines()]
        if len(rows) <= 1:
            return []  # The ⎿ summary already shows a single line.
    if len(rows) > MAX_DETAIL_LINES:
        hidden = len(rows) - MAX_DETAIL_LINES
        rows = rows[:MAX_DETAIL_LINES] + [Text(f"… {hidden} more lines", style="italic #8f857e")]
    return rows


# Tools whose result is a status ("Read 12 lines"); the others show their output.
SUMMARY_TOOLS = {"Read", "Edit", "MultiEdit", "Write", "NotebookEdit", "TodoWrite"}
PREVIEW_LINES = 3
DIFF_PREVIEW_LINES = 6
SPINNER_MARKS = "◐◓◑◒"


def result_rows(block: dict, result: dict, expanded: bool = False) -> tuple[list[Text], bool]:
    """Lines shown under a finished tool, and whether a click would show more."""
    name = block.get("name")
    error = bool(result.get("is_error"))
    if name in SUMMARY_TOOLS and not error:
        rows = [Text(result_summary(block, result), style="#a99e96")]
        details = tool_details(block, result)
        limit = len(details) if expanded else DIFF_PREVIEW_LINES if name in {"Edit", "MultiEdit"} else \
            PREVIEW_LINES if name == "Write" else 0
        shown = details[:limit]
        rows += shown
        hidden = len(details) - len(shown)
    else:
        output = [line for line in result_text(result.get("content")).rstrip().splitlines() if line.strip()]
        if not output:
            return [Text(result_summary(block, result), style="#c76d65" if error else "#a99e96")], False
        limit = MAX_DETAIL_LINES if expanded else PREVIEW_LINES
        # A failure's useful part (the error, the test summary) is usually at the end.
        shown = output[-limit:] if error else output[:limit]
        rows = [Text(short(line, 160), style="#c76d65" if error else "#b7aaa1") for line in shown]
        total = result.get("line_count") or len(output)
        hidden = max(0, total - len(shown))
    if hidden and not expanded:
        rows.append(Text(f"… +{hidden} lines · click to expand", style="italic #6f6660"))
    return rows, bool(hidden) or expanded


class ToolLine(Static):
    """One tool call: running, then finished with a short preview of its result.

    Clicking expands the full output or diff or, for a file read, previews it.
    """

    DEFAULT_CSS = """
    ToolLine { width: 100%; max-width: 132; height: auto; padding-left: 1; color: #a99e96; }
    ToolLine.clickable:hover { background: #2a2826; }
    """

    def __init__(self, block: dict, cwd: Path) -> None:
        self.block = block
        self.label = tool_label(block, cwd)
        self.title, self.args, self.tag = tool_parts(block, cwd)
        self.path = tool_target(block, cwd)
        self.summary = ""
        self.state = "running"
        self.result: dict | None = None
        self.expanded = False
        self.expandable = False
        self.frame = 0
        super().__init__(self.describe())
        self.refresh_hint()

    def refresh_hint(self) -> None:
        self.set_class(self.expandable or self.path is not None, "clickable")
        self.tooltip = ("Click to collapse" if self.expanded else "Click to show everything"
                        if self.expandable else f"Click to preview {self.path}" if self.path else None)

    def describe(self) -> Text:
        mark, style = {"running": (SPINNER_MARKS[self.frame % len(SPINNER_MARKS)], "#e0b875"),
                       "done": ("●", "#8ba98b"), "error": ("●", "#c76d65")}[self.state]
        line = Text.assemble((mark + " ", style),
                             (self.title, "bold #f4eee8" if self.state != "running" else "bold #d6cbc3"))
        if self.args:
            line.append("(", style="#6f6660")
            line.append(self.args, style="#b7aaa1")
            line.append(")", style="#6f6660")
        if self.tag:
            line.append(f"  {self.tag}", style="italic #6f6660")
        if self.result is not None:
            rows, self.expandable = result_rows(self.block, self.result, self.expanded)
            for index, row in enumerate(rows):
                line.append("\n  ⎿  " if index == 0 else "\n     ", style="#6f6660")
                line.append_text(row)
        return line

    def tick(self) -> None:
        """Animate the mark while the tool runs."""
        if self.state == "running":
            self.frame += 1
            self.update(self.describe())

    def finish(self, result: dict) -> None:
        self.state = "error" if result.get("is_error") else "done"
        self.result = result
        self.summary = result_summary(self.block, result)
        self.update(self.describe())
        self.refresh_hint()

    def on_click(self, event: events.Click) -> None:
        if self.expandable:
            self.expanded = not self.expanded
            self.update(self.describe())
            self.refresh_hint()
            event.stop()
        elif self.path and self.path.is_file():
            self.app.open_project_file(self.path)
            event.stop()


def history_items(session_id: str, limit: int = 800) -> list[tuple]:
    """A session's visible history in order: user and Claude text, and tool calls.

    Items are ("user", text), ("assistant", text), or ("tool", tool_use, tool_result).
    """
    path = core.session_file(session_id)
    if not path:
        return []
    items: list[list] = []
    tools: dict[str, list] = {}
    seen_text: set[tuple] = set()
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
                content = message.get("content", [])
                blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
                for block in blocks if isinstance(blocks, list) else []:
                    if not isinstance(block, dict):
                        continue
                    kind = block.get("type")
                    if kind == "tool_use" and role == "assistant" and block.get("id") not in tools:
                        entry = ["tool", block, None]
                        tools[block.get("id")] = entry
                        items.append(entry)
                    elif kind == "tool_result" and block.get("tool_use_id") in tools:
                        tools[block["tool_use_id"]][2] = block
                    elif kind == "text" and isinstance(block.get("text"), str):
                        text = block["text"]
                        if not text.strip() or text.lstrip().startswith(INTERNAL_PREFIXES):
                            continue
                        key = (message.get("id"), text) if role == "assistant" else None
                        if key and key in seen_text:
                            continue
                        if key:
                            seen_text.add(key)
                        if role == "assistant" and items and items[-1][0] == "assistant":
                            items[-1][1] += "\n\n" + text
                        else:
                            items.append([role, text])
    except OSError:
        return []
    return [tuple(entry) for entry in items[-limit:]]


def rewind_points(session_id: str) -> list[dict]:
    """The user prompts of a session, newest first, as places to rewind to.

    Each point has the prompt's ``uuid`` (for restoring files), the ``parent``
    entry to fork the conversation up to, its ``text``, and its ``timestamp``.
    """
    path = core.session_file(session_id)
    if not path:
        return []
    points = []
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (item.get("type") != "user" or item.get("isSidechain") or item.get("isMeta")
                        or not item.get("uuid")):
                    continue
                content = (item.get("message") or {}).get("content")
                if isinstance(content, list):
                    if any(isinstance(block, dict) and block.get("type") == "tool_result" for block in content):
                        continue
                    content = "\n".join(block.get("text", "") for block in content
                                        if isinstance(block, dict) and block.get("type") == "text")
                if not isinstance(content, str) or not content.strip() or \
                        content.lstrip().startswith(INTERNAL_PREFIXES):
                    continue
                points.append({"uuid": item["uuid"], "parent": item.get("parentUuid"),
                               "text": content.strip(), "timestamp": item.get("timestamp", "")})
    except OSError:
        return []
    return points[::-1]
