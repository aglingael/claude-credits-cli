#!/usr/bin/env python3
"""Terminal coding agent using the Claude Agent SDK and API credits.

The API key comes from the environment or the system keyring.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import uuid

from platformdirs import user_data_path

try:
    import readline  # Enable Up/Down navigation through this session's input history.
except ImportError:
    readline = None


PROJECTS = Path.home() / ".claude" / "projects"
SESSION_MODES = user_data_path("claude-credits-cli") / "session-modes"
LAST_SESSION = user_data_path("claude-credits-cli") / "last-session.json"
MODEL_CACHE = user_data_path("claude-credits-cli") / "models.json"
PROMPT_HISTORY = user_data_path("claude-credits-cli") / "prompt-history.jsonl"
# One line per response cost, shared by every window of this tool.
SPEND_LEDGER = user_data_path("claude-credits-cli") / "spend.jsonl"
PERMISSION_MODES = frozenset(("manual", "acceptEdits", "auto", "dontAsk", "plan", "bypassPermissions"))
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
# Used until Claude reports its own catalog (first launch, offline start).
FALLBACK_MODELS = (
    {"value": "default", "displayName": "Default (recommended)",
     "description": "Claude Code's recommended model"},
    {"value": "opus", "displayName": "Opus", "description": "Most capable for complex work"},
    {"value": "sonnet", "displayName": "Sonnet", "description": "Fast and capable for routine tasks"},
    {"value": "haiku", "displayName": "Haiku", "description": "Fastest for simple tasks"},
)
COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"
COMMANDS = ("/help", "/multi", "/sessions", "/resume", "/new", "/clear",
            "/model", "/effort", "/mode", "/awake", "/cwd", "/status", "/cost",
            "/copy", "/mcp", "/exit")


def complete_command(text, index):
    line = readline.get_line_buffer() if readline else ""
    if line.startswith("/model "):
        options = tuple(item["value"] for item in load_model_catalog())
    elif line.startswith("/effort "):
        options = ("low", "medium", "high", "xhigh", "max")
    elif line.startswith("/mode "):
        options = ("manual", "acceptEdits", "auto", "dontAsk", "plan", "bypassPermissions")
    elif line.startswith("/"):
        options = COMMANDS
    else:
        options = ()
    matches = [option for option in options if option.startswith(text)]
    return matches[index] if index < len(matches) else None


if readline:
    readline.set_completer(complete_command)
    if "libedit" in (readline.__doc__ or ""):
        readline.parse_and_bind("bind ^I rl_complete")
    else:
        readline.parse_and_bind("tab: complete")


def colored(value, code):
    return f"\033[{code}m{value}\033[0m" if COLOR else value


class MarkdownStream:
    """Render Markdown line by line, even when markers arrive in chunks."""

    INLINE = re.compile(
        r"(?<!\\)(`[^`]+`|\[[^]]+\]\([^)]+\)|</?u>|\*\*\*|___|\*\*|__|~~|\*|_)"
    )

    def __init__(self):
        self.pending = ""
        self.code = False
        self.table_header = None
        self.table_rows = []
        self.table_more = 0

    def write(self, chunk):
        self.pending += chunk
        while "\n" in self.pending:
            line, self.pending = self.pending.split("\n", 1)
            self.consume_line(line)
        # Long paragraphs can arrive without newlines.
        # Render a complete chunk instead of waiting for the next newline.
        if (len(self.pending) > 120 and not self.code and not self.table_rows
                and self.table_header is None and "|" not in self.pending
                and not re.match(r"^\s*(?:#|>|[-*+]\s|\d+\.\s|```)", self.pending)):
            cut = self.pending.rfind(" ", 80, 120)
            if cut > 0:
                part = self.pending[:cut + 1]
                if (part.count("*") % 2 == 0 and part.count("_") % 2 == 0
                        and part.count("`") % 2 == 0
                        and part.count("[") <= part.count("]")
                        and part.count("<u>") == part.count("</u>")):
                    print(self.inline(part), end="", flush=True)
                    self.pending = self.pending[cut + 1:]

    def finish(self):
        if self.pending:
            self.consume_line(self.pending)
            self.pending = ""
        self.flush_table()
        if self.table_header is not None:
            print(self.render_line(self.table_header), flush=True)
            self.table_header = None

    @staticmethod
    def cells(line):
        text = line.strip().strip("|")
        return [cell.strip().replace(r"\|", "|") for cell in re.split(r"(?<!\\)\|", text)]

    @staticmethod
    def visible_width(text):
        plain = re.sub(r"\033\[[0-9;]*m", "", text)
        return sum(0 if unicodedata.combining(char) else
                   2 if unicodedata.east_asian_width(char) in "WF" else 1
                   for char in plain)

    @classmethod
    def fit(cls, text, width):
        # Limit width without breaking ANSI sequences.
        tokens = re.split(r"(\033\[[0-9;]*m)", text)
        result, used = [], 0
        full = cls.visible_width(text)
        limit = width - 1 if full > width else width
        for token in tokens:
            if token.startswith("\033["):
                result.append(token)
                continue
            for char in token:
                size = cls.visible_width(char)
                if used + size > limit:
                    break
                result.append(char)
                used += size
            if used >= limit:
                break
        if full > width:
            result.append("…")
            used += 1
        result.append("\033[0m" if COLOR else "")
        return "".join(result) + " " * max(0, width - used)

    def consume_line(self, line):
        cells = self.cells(line) if "|" in line else []
        if self.table_rows:
            if len(cells) == len(self.table_rows[0]):
                if len(self.table_rows) <= 200:
                    self.table_rows.append(cells)
                else:
                    self.table_more += 1
                return
            self.flush_table()
        if self.table_header is not None:
            separator = bool(cells) and len(cells) == len(self.cells(self.table_header)) and all(
                re.fullmatch(r":?-{3,}:?", cell) for cell in cells)
            if separator:
                self.table_rows = [self.cells(self.table_header)]
                self.table_more = 0
                self.table_align = ["center" if cell.startswith(":") and cell.endswith(":")
                                    else "right" if cell.endswith(":") else "left" for cell in cells]
                self.table_header = None
                return
            print(self.render_line(self.table_header), flush=True)
            self.table_header = None
        if not self.code and len(cells) >= 2:
            self.table_header = line
        else:
            print(self.render_line(line), flush=True)

    def flush_table(self):
        if not self.table_rows:
            return
        rows = self.table_rows
        rendered = [[self.inline(re.sub(r"\[([^]]+)\]\([^)]+\)", r"\1", cell))
                     for cell in row] for row in rows]
        widths = [min(48, max(3, *(self.visible_width(row[col]) for row in rendered)))
                  for col in range(len(rendered[0]))]
        terminal_width = shutil.get_terminal_size((100, 24)).columns
        while sum(widths) + 3 * len(widths) + 1 > terminal_width and max(widths) > 8:
            index = max(range(len(widths)), key=lambda col: widths[col])
            widths[index] -= 1

        def border(left, join, right):
            return colored(left + join.join("─" * (width + 2) for width in widths) + right, "2;36")

        def row_text(row, header=False):
            parts = []
            for col, value in enumerate(row):
                if header:
                    value = colored(re.sub(r"\033\[[0-9;]*m", "", value), "1;96")
                fitted = self.fit(value, widths[col])
                if self.table_align[col] == "right" and not header:
                    fitted = " " * max(0, widths[col] - self.visible_width(value)) + fitted.rstrip()
                parts.append(" " + fitted + " ")
            return colored("│", "2;36") + colored("│", "2;36").join(parts) + colored("│", "2;36")

        print(border("┌", "┬", "┐"), flush=True)
        print(row_text(rendered[0], header=True), flush=True)
        print(border("├", "┼", "┤"), flush=True)
        for row in rendered[1:]:
            print(row_text(row), flush=True)
        if self.table_more:
            print(colored(f"… {self.table_more} additional row(s) not shown", "2"), flush=True)
        print(border("└", "┴", "┘"), flush=True)
        self.table_rows = []
        self.table_more = 0

    def inline(self, line, base=""):
        styles = {"***": "1;3;93", "___": "1;3;93", "**": "1;93", "__": "1;93",
                  "*": "3", "_": "3", "~~": "9", "<u>": "4"}
        active = []
        rendered = []
        position = 0

        def emit(value):
            codes = [base] if base else []
            codes += [styles[marker] for marker in active]
            return colored(value, ";".join(codes)) if codes else value

        for match in self.INLINE.finditer(line):
            token = match.group()
            rendered.append(emit(line[position:match.start()]))
            position = match.end()
            if token.startswith("`") and token.endswith("`"):
                rendered.append(colored(token[1:-1], "1;33"))
                continue
            if token.startswith("[") and "](" in token:
                label, url = token[1:-1].split("](", 1)
                rendered.append(colored(label, "4;34") + colored(f" ({url})", "2"))
                continue
            marker = "<u>" if token == "</u>" else token
            if marker in ("_", "__", "___"):
                before = line[match.start() - 1] if match.start() else ""
                after = line[match.end()] if match.end() < len(line) else ""
                if before.isalnum() and after.isalnum():
                    rendered.append(emit(token))
                    continue
            if marker in active and active[-1] == marker:
                active.pop()
            elif token != "</u>" and (marker == "<u>" and "</u>" in line[position:]
                                           or marker != "<u>" and marker in line[position:]):
                active.append(marker)
            else:
                rendered.append(emit(token))
        rendered.append(emit(line[position:]))
        return "".join(rendered)

    def render_line(self, line):
        stripped = line.lstrip()
        if stripped.startswith("```"):
            language = stripped[3:].strip()
            if not self.code:
                self.code = True
                return colored(f"  ┌─ {language or 'code'}", "2;36")
            self.code = False
            return colored("  └─", "2;36")
        if self.code:
            return colored("  │ ", "2;36") + self.code_line(line)
        heading = re.match(r"^(#{1,6})\s+(.+)$", line)
        if heading:
            return colored("▌ ", "1;36") + self.inline(heading.group(2), "1;96")
        quote = re.match(r"^\s*>\s?(.*)$", line)
        if quote:
            return colored("│ ", "34") + self.inline(quote.group(1), "2")
        bullet = re.match(r"^(\s*)([-*+]\s+|\d+\.\s+)(.*)$", line)
        if bullet:
            mark = "• " if not bullet.group(2)[0].isdigit() else bullet.group(2)
            return bullet.group(1) + colored(mark, "1;35") + self.inline(bullet.group(3))
        if re.fullmatch(r"\s*([-*_])\1{2,}\s*", line):
            return colored("─" * 28, "2")
        return self.inline(line)

    @staticmethod
    def code_line(line):
        if not COLOR:
            return line
        token = re.compile(
            r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|//.*|#.*|'''
            r"\b(?:def|class|return|if|else|elif|for|while|try|except|import|from|as|"
            r"const|let|var|function|async|await|export|default|true|false|null|None)\b|"
            r"\b\d+(?:\.\d+)?\b"
        )
        pieces, start = [], 0
        for match in token.finditer(line):
            pieces.append(colored(line[start:match.start()], "37"))
            value = match.group()
            code = "2" if value.startswith(("#", "//")) else "33" if value.startswith(("'", '"')) else "35"
            pieces.append(colored(value, code))
            start = match.end()
        pieces.append(colored(line[start:], "37"))
        return "".join(pieces)


class WaitIndicator:
    """Show a subtle indicator while waiting for the first useful output."""

    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self):
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        if not COLOR:
            print("\nClaude > ", end="", flush=True)
            return
        print("\n", end="", flush=True)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        start = time.monotonic()
        index = 0
        while not self.stop_event.wait(0.12):
            elapsed = time.monotonic() - start
            print("\r\033[2K" + colored(self.FRAMES[index % len(self.FRAMES)], "1;35") +
                  colored(f"  Claude is thinking… {elapsed:.0f}s", "2"), end="", flush=True)
            index += 1

    def stop(self):
        if self.thread is not None:
            self.stop_event.set()
            self.thread.join()
            print("\r\033[2K" + colored("Claude > ", "1;32"), end="", flush=True)
            self.thread = None


def session_file(session_id):
    try:
        uuid.UUID(session_id)
    except ValueError:
        return None
    return next(PROJECTS.glob(f"*/{session_id}.jsonl"), None)


def load_last_session() -> str | None:
    try:
        data = json.loads(LAST_SESSION.read_text(encoding="utf-8"))
        session_id = data.get("session_id")
        return session_id if isinstance(session_id, str) and session_file(session_id) else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def save_last_session(session_id: str | None) -> None:
    if not session_id:
        return
    try:
        uuid.UUID(session_id)
        LAST_SESSION.parent.mkdir(parents=True, exist_ok=True)
        temporary = LAST_SESSION.with_name(LAST_SESSION.name + f".{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps({"session_id": session_id}), encoding="utf-8")
            temporary.replace(LAST_SESSION)
        finally:
            temporary.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def load_model_catalog() -> list[dict]:
    """Return Claude's last reported model list, or a small built-in list."""
    try:
        data = json.loads(MODEL_CACHE.read_text(encoding="utf-8"))
        models = [item for item in data.get("models", [])
                  if isinstance(item, dict) and isinstance(item.get("value"), str)]
        if models:
            return models
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return [dict(item) for item in FALLBACK_MODELS]


def save_model_catalog(models) -> list[dict]:
    models = [item for item in models or []
              if isinstance(item, dict) and isinstance(item.get("value"), str)]
    if not models:
        return load_model_catalog()
    try:
        MODEL_CACHE.parent.mkdir(parents=True, exist_ok=True)
        temporary = MODEL_CACHE.with_name(MODEL_CACHE.name + f".{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps({"models": models}), encoding="utf-8")
            temporary.replace(MODEL_CACHE)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError:
        pass
    return models


def record_spend(session_id: str | None, usd: float) -> None:
    """Remember what a response cost, for "today" totals across sessions."""
    if usd <= 0:
        return
    try:
        SPEND_LEDGER.parent.mkdir(parents=True, exist_ok=True)
        with SPEND_LEDGER.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"ts": time.time(), "session_id": session_id, "usd": usd}) + "\n")
        if SPEND_LEDGER.stat().st_size > 4_000_000:
            # Keep it small: only recent entries matter, and they are at the end.
            lines = SPEND_LEDGER.read_text(encoding="utf-8").splitlines(keepends=True)
            SPEND_LEDGER.write_text("".join(lines[-20_000:]), encoding="utf-8")
    except OSError:
        pass


def spend_today(now: float | None = None) -> tuple[float, dict[str, float]]:
    """Today's spending in this tool (local time): the total and per session."""
    now = time.time() if now is None else now
    midnight = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
    total, sessions = 0.0, {}
    try:
        with SPEND_LEDGER.open(encoding="utf-8") as stream:
            lines = stream.readlines()
    except OSError:
        return total, sessions
    for line in reversed(lines):  # Newest last: stop at the first entry before today.
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict) or not isinstance(item.get("usd"), (int, float)):
            continue
        if not isinstance(item.get("ts"), (int, float)) or item["ts"] < midnight:
            break
        total += item["usd"]
        if item.get("session_id"):
            sessions[item["session_id"]] = sessions.get(item["session_id"], 0.0) + item["usd"]
    return total, sessions


def load_prompt_history(cwd: Path, limit: int = 200) -> list[str]:
    """Prompts previously sent in this project, oldest first (for Up/Down recall)."""
    try:
        with PROMPT_HISTORY.open(encoding="utf-8") as stream:
            lines = stream.readlines()[-5000:]
    except OSError:
        return []
    prompts = []
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("cwd") == str(cwd) and isinstance(item.get("text"), str):
            if not prompts or prompts[-1] != item["text"]:
                prompts.append(item["text"])
    return prompts[-limit:]


def save_prompt_history(cwd: Path, text: str) -> None:
    if not text.strip() or len(text) > 20_000:
        return
    try:
        PROMPT_HISTORY.parent.mkdir(parents=True, exist_ok=True)
        with PROMPT_HISTORY.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"cwd": str(cwd), "text": text}, ensure_ascii=False) + "\n")
        if PROMPT_HISTORY.stat().st_size > 4_000_000:
            # Keep the file bounded: retain the most recent half.
            lines = PROMPT_HISTORY.read_text(encoding="utf-8").splitlines(keepends=True)
            PROMPT_HISTORY.write_text("".join(lines[len(lines) // 2:]), encoding="utf-8")
    except OSError:
        pass


def pretty_model(model_id: str | None) -> str:
    """Turn an ID such as claude-opus-5-5 or claude-fable-5-2[1m] into "Opus 5.5"."""
    if not model_id:
        return ""
    base, _, suffix = model_id.partition("[")
    if not base.startswith("claude-"):
        return model_id
    parts = [part for part in base.removeprefix("claude-").split("-")
             if not (part.isdigit() and len(part) == 8)]  # Drop date stamps.
    names = [part for part in parts if not part.isdigit()]
    numbers = [part for part in parts if part.isdigit()]
    if not names:
        return model_id
    label = " ".join(name.capitalize() for name in names)
    if numbers:
        label += " " + ".".join(numbers)
    if suffix.rstrip("]"):
        label += f" ({suffix.rstrip(']').upper()} context)"
    return label


def model_label(model: str | None, catalog: list[dict] | None = None,
                active: str | None = None) -> str:
    """Describe the model actually in use, never just "default"."""
    entry = next((item for item in catalog or [] if item.get("value") == (model or "default")), {})
    resolved = active or (model if model and model.startswith("claude-") else entry.get("resolvedModel"))
    if resolved and model and "[" in model and "[" not in resolved:
        resolved += model[model.index("["):]  # Keep the context-window variant, e.g. [1m].
    default = not model or model == "default"
    if not resolved:
        # Only until Claude reports its catalog (first launch).
        return "Claude Code default" if default else entry.get("displayName") or model
    return pretty_model(resolved) + (" (default)" if default else "")


def default_effort() -> str:
    """Effort Claude Code uses when none is chosen: env, user setting, else high.

    Claude Code may also apply a per-model default that the SDK does not
    report; "high" is the documented default for current models.
    """
    if os.environ.get("CLAUDE_CODE_EFFORT_LEVEL") in EFFORT_LEVELS:
        return os.environ["CLAUDE_CODE_EFFORT_LEVEL"]
    try:
        value = json.loads((Path.home() / ".claude" / "settings.json").read_text(
            encoding="utf-8")).get("effortLevel")
    except (OSError, ValueError, AttributeError):
        value = None
    return value if value in EFFORT_LEVELS else "high"


def effort_label(effort: str | None) -> str:
    return effort or f"{default_effort()} (default)"


def display_path(path: Path | str) -> str:
    text = str(path)
    home = str(Path.home())
    return "~" + text[len(home):] if text == home or text.startswith(home + os.sep) else text


def session_mode_path(session_id: str) -> Path:
    return SESSION_MODES / (hashlib.sha256(session_id.encode("utf-8")).hexdigest() + ".json")


def load_session_mode(session_id: str) -> str | None:
    return load_session_settings(session_id).get("permission_mode")


def load_session_settings(session_id: str) -> dict:
    try:
        uuid.UUID(session_id)
    except (ValueError, TypeError):
        return {}
    try:
        data = json.loads(session_mode_path(session_id).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict) or data.get("session_id") != session_id:
        return {}
    settings = {}
    if data.get("permission_mode") in PERMISSION_MODES:
        settings["permission_mode"] = data["permission_mode"]
    if isinstance(data.get("output_style"), str):
        settings["output_style"] = data["output_style"]
    for field in ("model", "effort"):
        value = data.get(field)
        if value is None or isinstance(value, str) and (field == "model" or
                                                        value in ("low", "medium", "high", "xhigh", "max")):
            if field in data:
                settings[field] = value
    return settings


def save_session_settings(session_id: str | None, **changes) -> None:
    if not session_id:
        return
    try:
        uuid.UUID(session_id)
    except ValueError:
        return
    allowed = {"permission_mode", "model", "effort", "output_style"}
    changes = {key: value for key, value in changes.items() if key in allowed}
    if not changes:
        return
    data = load_session_settings(session_id)
    data.update(changes)
    data["session_id"] = session_id
    target = session_mode_path(session_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + f".{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(data), encoding="utf-8")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def save_session_mode(session_id: str | None, mode: str | None) -> None:
    if mode in PERMISSION_MODES:
        save_session_settings(session_id, permission_mode=mode)


def session_metadata(path):
    cwd = title = None
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                cwd = cwd or item.get("cwd")
                if item.get("type") == "custom-title":
                    title = item.get("customTitle") or title
                elif item.get("type") == "agent-name":
                    title = item.get("agentName") or title
                elif item.get("type") == "ai-title" and not title:
                    title = item.get("title")
    except OSError:
        pass
    return cwd, title


def session_cost_total(session_id):
    path = session_file(session_id)
    if not path:
        return None
    latest = None
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if '"totalCostUSD"' not in line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                value = item.get("totalCostUSD")
                if item.get("type") == "cost-state" and isinstance(value, (int, float)):
                    latest = float(value)
    except OSError:
        pass
    return latest


def matching_sessions(query):
    from claude_agent_sdk import list_sessions
    needle = query.casefold()
    return [session for session in list_sessions(limit=500, include_worktrees=True)
            if needle in " ".join(str(part or "") for part in (
                session.summary, session.cwd, session.git_branch,
                session.tag, session.session_id)).casefold()]


def recent_sessions(limit=20):
    from claude_agent_sdk import list_sessions
    return list_sessions(limit=limit, include_worktrees=True)


def find_sessions(query):
    sessions = matching_sessions(query)
    for session in sessions[:30]:
        print(f"{session.session_id} | {session.summary} | {session.cwd or '?'}"
              + (f" | {session.git_branch}" if session.git_branch else ""))
    if not sessions:
        print("No local sessions found.")
    elif len(sessions) > 30:
        print(f"{len(sessions) - 30} more result(s) not shown. Refine your search.")


def choose_session(query=""):
    sessions = matching_sessions(query)[:20] if query else recent_sessions()
    if not sessions:
        print("No local sessions found.")
        return None
    print(colored("Sessions across all projects and worktrees:", "1;36"))
    for number, session in enumerate(sessions, 1):
        label = f"{number:2}. {(session.summary or '(untitled)')[:48]:48}  {session.session_id}"
        if session.git_branch:
            label += f"  [{session.git_branch}]"
        print(label)
        if session.cwd:
            print(colored(f"    {session.cwd}", "2"))
    try:
        choice = input(colored("Number or search (Enter to cancel) > ", "1;36")).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if not choice:
        return None
    if not choice.isdigit():
        return choose_session(choice)
    if not 1 <= int(choice) <= len(sessions):
        print("Invalid choice.")
        return None
    return sessions[int(choice) - 1].session_id


def print_stderr(stream):
    for line in stream:
        print(line, end="", file=sys.stderr, flush=True)


def read_prompt():
    try:
        prompt = input(colored("You > ", "1;36"))
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if prompt.strip() == "/exit":
        return None
    if prompt.strip() != "/multi":
        return prompt

    print(colored("Multiline input — type /send on a new line to send, or /cancel to cancel.", "2"))
    lines = []
    while True:
        try:
            line = input(colored("  │ ", "2;36"))
        except (EOFError, KeyboardInterrupt):
            print("\nMessage cancelled.")
            return ""
        if line == "/cancel":
            print("Message cancelled.")
            return ""
        if line == "/send":
            return "\n".join(lines)
        lines.append(line)


@dataclass
class ChatState:
    cwd: Path
    ui_enabled: bool = False
    keep_awake: bool = True
    session_id: str | None = None
    model: str | None = None
    effort: str | None = None
    default_model: str | None = None
    default_effort: str | None = None
    model_override: bool = False
    effort_override: bool = False
    permission_mode: str | None = None
    output_style: str | None = None
    default_permission_mode: str = "manual"
    permission_mode_override: bool = False
    max_budget_usd: float | None = None
    process: subprocess.Popen | None = None
    last_response: str = ""
    last_cost_usd: float | None = None
    process_total_usd: float | None = None
    spent_usd: float = 0.0
    starting_balance_usd: float | None = None


def close_process(state, force=False):
    save_session_settings(state.session_id, permission_mode=state.permission_mode,
                          model=state.model, effort=state.effort)
    process = state.process
    state.process = None
    if process is None:
        return
    try:
        if process.poll() is None:
            if not force:
                try:
                    process.stdin.close()
                    process.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    force = True
            if force and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    finally:
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream and not stream.closed:
                stream.close()


def set_session(state, session_id):
    close_process(state)
    state.session_id = session_id
    saved = load_session_settings(session_id)
    state.permission_mode = (state.default_permission_mode if state.permission_mode_override else
                             saved.get("permission_mode") or state.default_permission_mode)
    state.model = state.default_model if state.model_override else saved.get("model", state.default_model)
    state.effort = state.default_effort if state.effort_override else saved.get("effort", state.default_effort)
    save_session_settings(session_id, permission_mode=state.permission_mode,
                          model=state.model, effort=state.effort)
    path = session_file(session_id)
    if path:
        saved_cwd, _ = session_metadata(path)
        if saved_cwd and Path(saved_cwd).is_dir():
            state.cwd = Path(saved_cwd)
    else:
        print(colored("Session not found in local history; trying the current directory.", "33"))
    print(colored(f"Session: {session_id}  |  directory: {state.cwd}", "2"))


def start_process(state):
    command = worker_command(state)
    state.process_total_usd = session_cost_total(state.session_id) if state.session_id else None
    state.process = subprocess.Popen(
        command, cwd=state.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1,
        start_new_session=(os.name == "posix"),
    )
    threading.Thread(target=print_stderr, args=(state.process.stderr,), daemon=True).start()


def worker_command(state):
    command = [sys.executable, "-m", "claude_api_chat.agent_worker", "--cwd", str(state.cwd)]
    if state.ui_enabled:
        command.append("--ui-enabled")
    if not state.keep_awake:
        command.append("--no-keep-awake")
    for flag, value in (
        ("--resume", state.session_id), ("--model", state.model),
        ("--effort", state.effort), ("--permission-mode", state.permission_mode),
        ("--output-style", state.output_style),
        ("--max-budget-usd", state.max_budget_usd),
    ):
        if value is not None:
            command += [flag, str(value)]
    return command


def show_status(state):
    print(colored(f"Session: {state.session_id or 'new'}", "2"))
    print(colored(f"Directory: {state.cwd}", "2"))
    print(colored(f"Model: {model_label(state.model, load_model_catalog())}  |  "
                  f"Effort: {effort_label(state.effort)}", "2"))
    print(colored(f"Permissions: {state.permission_mode or 'Claude default'}", "2"))
    if state.max_budget_usd is not None:
        print(colored(f"Per-process limit: USD {state.max_budget_usd:.2f}", "2"))
    if state.last_cost_usd is not None:
        print(colored(f"Last response: USD {state.last_cost_usd:.4f}", "2"))
    print(colored(f"Spent in this tool: USD {state.spent_usd:.4f}", "2"))
    if state.starting_balance_usd is not None:
        print(colored(f"Estimated balance: USD {state.starting_balance_usd - state.spent_usd:.4f}", "2"))


def local_command(prompt, state):
    command, _, value = prompt.strip().partition(" ")
    value = value.strip()
    if command == "/help":
        print("Commands: /multi, /sessions [search], /resume [ID], /new, /clear,")
        print("            /model NAME, /effort LEVEL, /mode MODE, /cwd DIRECTORY,")
        print("            /status, /cost, /copy, /exit")
        print("            /mcp [list|add|login|logout|remove|...]")
    elif command == "/mcp":
        from .mcp_config import command as mcp_command
        try:
            arguments = shlex.split(value) if value else ["list"]
        except ValueError as error:
            print(f"MCP arguments: {error}")
            return True
        if arguments[0] not in ("list", "get", "help"):
            close_process(state)
        mcp_command(arguments)
        print("Other /... commands are forwarded to Claude.")
    elif command == "/status":
        show_status(state)
    elif command == "/cost":
        if state.last_cost_usd is None:
            print("No cost reported for this session.")
        else:
            print(colored(f"Last response: USD {state.last_cost_usd:.4f}  |  spent here: USD {state.spent_usd:.4f}", "2"))
    elif command in ("/sessions", "/resume"):
        selected = value if command == "/resume" and value else choose_session(
            value if command == "/sessions" else "")
        if selected:
            set_session(state, selected)
    elif command in ("/new", "/clear"):
        close_process(state)
        state.session_id = None
        state.permission_mode = state.default_permission_mode
        state.model = state.default_model
        state.effort = state.default_effort
        state.last_response = ""
        print(colored("New session will start with the next message.", "2"))
    elif command == "/model":
        if value:
            close_process(state)
            state.model = value
            save_session_settings(state.session_id, model=value)
            print(colored(f"Model: {value}", "2"))
        else:
            catalog = load_model_catalog()
            print(f"Current model: {model_label(state.model, catalog)}")
            print("Available: " + ", ".join(item["value"] for item in catalog))
    elif command == "/effort":
        if value in ("low", "medium", "high", "xhigh", "max"):
            close_process(state)
            state.effort = value
            save_session_settings(state.session_id, effort=value)
            print(colored(f"Effort: {value}", "2"))
        else:
            print("Levels: low, medium, high, xhigh, max")
    elif command == "/mode":
        if value in ("manual", "acceptEdits", "auto", "dontAsk", "plan", "bypassPermissions"):
            close_process(state)
            state.permission_mode = value
            save_session_mode(state.session_id, value)
            print(colored(f"Permissions: {value}", "2"))
        else:
            print("Modes: manual, acceptEdits, auto, dontAsk, plan, bypassPermissions")
    elif command == "/awake":
        if value in ("on", "off"):
            state.keep_awake = value == "on"
            if state.process is not None and state.process.poll() is None:
                state.process.stdin.write(json.dumps({"type": "keep_awake", "enabled": state.keep_awake}) + "\n")
                state.process.stdin.flush()
        print(f"Keep awake during active work: {'on' if state.keep_awake else 'off'}")
    elif command == "/cwd":
        if value:
            directory = Path(value).expanduser().resolve()
            if directory.is_dir():
                close_process(state)
                state.cwd = directory
                state.session_id = None
                state.permission_mode = state.default_permission_mode
                state.model = state.default_model
                state.effort = state.default_effort
                print(colored(f"Directory: {directory}  |  new session", "2"))
            else:
                print("Directory not found.")
        else:
            print(f"Directory: {state.cwd}")
    elif command == "/copy":
        if not state.last_response:
            print("No response to copy.")
        elif shutil.which("pbcopy"):
            subprocess.run(["pbcopy"], input=state.last_response, text=True, check=True)
            print(colored("Last response copied.", "2"))
        else:
            print("Clipboard unavailable on this system.")
    else:
        return False
    return True


def tool_summary(block):
    details = block.get("input")
    if not isinstance(details, dict):
        return ""
    for key in ("description", "file_path", "path", "command", "url", "query"):
        value = details.get(key)
        if isinstance(value, str) and value.strip():
            compact = " ".join(value.split())
            return (compact[:100] + "…") if len(compact) > 100 else compact
    return ""


def parse_question_answer(response: str, options: list[dict]) -> str:
    """Convert one or more option numbers to labels; preserve free text.

    Claude Code expects one string per question; several choices are joined
    with ", " as its own question dialog does.
    """
    try:
        indices = [int(part.strip()) - 1 for part in response.split(",")]
    except ValueError:
        return response
    labels = [options[index]["label"] for index in indices if 0 <= index < len(options)]
    return ", ".join(labels) if labels else response


def chat(args):
    from .auth import ensure_interactive
    if not ensure_interactive():
        raise RuntimeError("No API key found. Run `claude-credits auth login` or set ANTHROPIC_API_KEY.")

    state = ChatState(
        cwd=Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd(),
        keep_awake=not getattr(args, "no_keep_awake", False),
        model=args.model, effort=args.effort, permission_mode=args.permission_mode or "manual",
        default_model=args.model, default_effort=args.effort,
        model_override=args.model is not None, effort_override=args.effort is not None,
        default_permission_mode=args.permission_mode or "manual",
        permission_mode_override=args.permission_mode is not None,
        max_budget_usd=args.max_budget_usd,
        starting_balance_usd=args.starting_balance_usd,
    )
    if not state.cwd.is_dir():
        raise RuntimeError(f"Directory not found: {state.cwd}")
    if args.resume:
        set_session(state, args.resume)
    elif args.sessions:
        selected = choose_session()
        if selected:
            set_session(state, selected)

    print(colored("Claude Credits CLI", "1;35") + colored(f"  |  directory: {state.cwd}  |  mode: {state.permission_mode}", "2"))
    print(colored("Type /help for commands; press Up to recall a message.", "2"))
    if state.max_budget_usd is not None:
        print(colored(f"Per-process limit: USD {state.max_budget_usd:.2f}", "2"))
    print()

    try:
        while True:
            prompt = read_prompt()
            if prompt is None:
                break
            if not prompt.strip():
                continue
            if "\n" not in prompt and prompt.startswith("/") and local_command(prompt, state):
                continue
            if state.process is None or state.process.poll() is not None:
                start_process(state)
            request = {"type": "user", "message": {"role": "user", "content": prompt}}
            try:
                state.process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
                state.process.stdin.flush()
            except (BrokenPipeError, OSError):
                print("Claude stopped before receiving the message.", file=sys.stderr)
                close_process(state, force=True)
                continue

            started_at = time.monotonic()
            indicator = WaitIndicator()
            indicator.start()
            renderer = MarkdownStream()
            streamed = False
            response_parts = []
            tools_in_flight = {}
            while True:
                try:
                    line = state.process.stdout.readline()
                except KeyboardInterrupt:
                    indicator.stop()
                    renderer.finish()
                    if state.session_id:
                        print("\n[Response interrupted; session resumes with the next message]")
                    else:
                        print("\n[Response interrupted before receiving a session ID]")
                    close_process(state, force=True)
                    break
                if not line:
                    indicator.stop()
                    renderer.finish()
                    print("\nClaude stopped before completing the response.", file=sys.stderr)
                    close_process(state, force=True)
                    break
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    indicator.stop()
                    print(line, end="", flush=True)
                    continue
                if event.get("session_id"):
                    if state.session_id != event["session_id"]:
                        save_session_settings(event["session_id"],
                                              permission_mode=state.permission_mode,
                                              model=state.model, effort=state.effort)
                    state.session_id = event["session_id"]
                kind = event.get("type")
                if kind == "permission_request":
                    indicator.stop()
                    renderer.finish()
                    tool_input = event.get("input") or {}
                    answers = {}
                    if event.get("tool") == "AskUserQuestion":
                        try:
                            for question in tool_input.get("questions", []):
                                print(colored("\n" + question.get("question", "Question"), "1;33"))
                                options = question.get("options", [])
                                for index, option in enumerate(options, 1):
                                    print(f"  {index}. {option.get('label', '')} — {option.get('description', '')}")
                                print("Comma-separated number(s), or free text.")
                                answers[question["question"]] = parse_question_answer(
                                    input("Answer: ").strip(), options)
                        except (EOFError, KeyboardInterrupt):
                            answers.clear()
                            print()
                        allowed = bool(answers)
                    else:
                        print(colored(f"\nAllow {event.get('tool', 'tool')} ?", "1;33"))
                        print(json.dumps(tool_input, ensure_ascii=False, indent=2))
                        try:
                            choice = input("Allow once [y], always allow this tool [a], deny [N]: ").strip().lower()
                            allowed = choice in ("y", "yes", "a", "always")
                        except (EOFError, KeyboardInterrupt):
                            allowed = False
                            choice = ""
                            print()
                    response = {"type": "permission_response",
                        "request_id": event.get("request_id"), "allow": allowed,
                        "answers": answers}
                    if event.get("tool") != "AskUserQuestion" and choice in ("a", "always"):
                        response["always_tool"] = event.get("tool")
                    state.process.stdin.write(json.dumps(response, ensure_ascii=False) + "\n")
                    state.process.stdin.flush()
                elif kind == "stream_event":
                    delta = event.get("event", {}).get("delta", {})
                    if delta.get("type") == "text_delta":
                        indicator.stop()
                        chunk = delta.get("text", "")
                        renderer.write(chunk)
                        response_parts.append(chunk)
                        streamed = True
                elif kind == "assistant":
                    content = event.get("message", {}).get("content", [])
                    for block in content if isinstance(content, list) else []:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            indicator.stop()
                            renderer.finish()
                            name = block.get("name", "?")
                            if block.get("id"):
                                tools_in_flight[block["id"]] = name
                            detail = tool_summary(block)
                            label = f"[Tool: {name}]" + (f"  {detail}" if detail else "")
                            print("\n" + colored(label, "35"), flush=True)
                elif kind == "user":
                    content = event.get("message", {}).get("content", [])
                    for block in content if isinstance(content, list) else []:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            tool_id = block.get("tool_use_id")
                            name = tools_in_flight.pop(tool_id, "tool")
                            if block.get("is_error"):
                                print(colored(f"[Failed: {name}]", "1;31"), flush=True)
                            else:
                                print(colored(f"[Completed: {name}]", "2;32"), flush=True)
                elif kind == "result":
                    indicator.stop()
                    renderer.finish()
                    if not streamed or event.get("is_error"):
                        result_text = event.get("result", "")
                        renderer.write(result_text)
                        renderer.finish()
                        response_parts.append(result_text)
                    print()
                    if event.get("is_error"):
                        print(colored("[Claude error]", "1;31"))
                    cost = event.get("total_cost_usd")
                    if isinstance(cost, (int, float)):
                        if state.process_total_usd is None:
                            delta = cost if not args.resume else None
                        else:
                            delta = cost - state.process_total_usd if cost >= state.process_total_usd else None
                        state.process_total_usd = cost
                        if delta is not None:
                            state.last_cost_usd = delta
                            state.spent_usd += delta
                            label = f"[Response: USD {delta:.4f}  |  spent here: USD {state.spent_usd:.4f}"
                            if state.starting_balance_usd is not None:
                                label += f"  |  estimated remaining: USD {state.starting_balance_usd - state.spent_usd:.4f}"
                            print(colored(label + "]", "2"))
                        else:
                            print(colored(f"[Claude total: USD {cost:.4f} ; turn cost unavailable after resuming]", "2"))
                    print(colored(f"[Duration: {time.monotonic() - started_at:.1f}s]", "2"))
                    if state.session_id:
                        print(colored(f"[Session: {state.session_id}]", "2"))
                    print()
                    state.last_response = "".join(response_parts)
                    break
    finally:
        close_process(state)
    return 0


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "skills":
        from .skills import command
        return command(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "mcp":
        from .mcp_config import command
        return command(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "auth":
        from .auth import command
        return command(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] in ("resume", "sessions"):
        command = sys.argv[1]
        rest = sys.argv[2:]
        sys.argv = [sys.argv[0], *(["--resume", rest[0], *rest[1:]]
                   if command == "resume" and rest and not rest[0].startswith("-")
                   else ["--sessions", *rest])]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--classic", action="store_true", help="use the classic output in the current terminal")
    parser.add_argument("--no-keep-awake", action="store_true",
                        help="allow idle sleep while Claude is working")
    parser.add_argument("--resume", metavar="ID", help="resume a local Agent SDK session")
    parser.add_argument("--sessions", action="store_true", help="choose a local session at startup")
    parser.add_argument("--find", metavar="TEXT", help="search local session history")
    parser.add_argument("--cwd", metavar="DIRECTORY", help="working directory (defaults to session or current directory)")
    parser.add_argument("--model", help="Claude model, such as sonnet or opus")
    parser.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"))
    parser.add_argument("--permission-mode", choices=("manual", "acceptEdits", "auto", "dontAsk", "plan", "bypassPermissions"),
                        help="Agent SDK permission mode (manual confirmation by default)")
    parser.add_argument("--max-budget-usd", type=float, metavar="USD", help="API cost limit for this Agent SDK process")
    parser.add_argument("--starting-balance-usd", type=float, metavar="USD",
                        help="starting amount for estimating the remaining balance in this tool")
    args = parser.parse_args()
    if args.max_budget_usd is not None and args.max_budget_usd <= 0:
        parser.error("--max-budget-usd must be greater than zero")
    if args.starting_balance_usd is not None and args.starting_balance_usd < 0:
        parser.error("--starting-balance-usd cannot be negative")
    try:
        if args.find:
            find_sessions(args.find)
            return 0
        interactive_terminal = sys.stdin.isatty() and sys.stdout.isatty()
        if not args.classic and interactive_terminal:
            from .tui import run
            return run(args)
        if not args.classic:
            print("Full-screen mode needs an interactive terminal; using classic mode.",
                  file=sys.stderr)
        return chat(args)
    except RuntimeError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
