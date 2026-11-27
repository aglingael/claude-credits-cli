#!/usr/bin/env python3
"""Agent de code terminal utilisant le Claude Agent SDK et les crédits API.

La clé API vient de l'environnement ou du coffre sécurisé du système.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import uuid

try:
    import readline  # Active les flèches haut/bas pour l'historique de cette session.
except ImportError:
    readline = None


PROJECTS = Path.home() / ".claude" / "projects"
COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"
COMMANDS = ("/help", "/multi", "/sessions", "/resume", "/new", "/clear",
            "/model", "/effort", "/mode", "/cwd", "/status", "/cost",
            "/copy", "/exit")


def complete_command(text, index):
    line = readline.get_line_buffer() if readline else ""
    if line.startswith("/model "):
        options = ("sonnet", "opus", "haiku")
    elif line.startswith("/effort "):
        options = ("low", "medium", "high", "xhigh", "max")
    elif line.startswith("/mode "):
        options = ("manual", "acceptEdits", "auto", "dontAsk", "plan")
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
    """Rend le Markdown par ligne, même si les marqueurs arrivent en morceaux."""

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
        # Les longs paragraphes arrivent parfois sans retour à la ligne.
        # Afficher une portion complète évite de faire attendre le prochain saut de ligne.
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
        # Limiter la largeur sans casser les séquences ANSI.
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
            print(colored(f"… {self.table_more} ligne(s) supplémentaires non affichées", "2"), flush=True)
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
    """Indicateur discret pendant l'attente de la première sortie utile."""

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
                  colored(f"  Claude réfléchit… {elapsed:.0f}s", "2"), end="", flush=True)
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
        print("Aucune session locale trouvée.")
    elif len(sessions) > 30:
        print(f"{len(sessions) - 30} autre(s) résultat(s) non affiché(s). Affinez la recherche.")


def choose_session(query=""):
    sessions = matching_sessions(query)[:20] if query else recent_sessions()
    if not sessions:
        print("Aucune session locale trouvée.")
        return None
    print(colored("Sessions de tous les projets et worktrees :", "1;36"))
    for number, session in enumerate(sessions, 1):
        label = f"{number:2}. {(session.summary or '(sans titre)')[:48]:48}  {session.session_id}"
        if session.git_branch:
            label += f"  [{session.git_branch}]"
        print(label)
        if session.cwd:
            print(colored(f"    {session.cwd}", "2"))
    try:
        choice = input(colored("Numéro ou recherche (Entrée pour annuler) > ", "1;36")).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if not choice:
        return None
    if not choice.isdigit():
        return choose_session(choice)
    if not 1 <= int(choice) <= len(sessions):
        print("Choix invalide.")
        return None
    return sessions[int(choice) - 1].session_id


def print_stderr(stream):
    for line in stream:
        print(line, end="", file=sys.stderr, flush=True)


def read_prompt():
    try:
        prompt = input(colored("Vous > ", "1;36"))
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if prompt.strip() == "/exit":
        return None
    if prompt.strip() != "/multi":
        return prompt

    print(colored("Saisie multiligne — /send sur une ligne pour envoyer, /cancel pour annuler.", "2"))
    lines = []
    while True:
        try:
            line = input(colored("  │ ", "2;36"))
        except (EOFError, KeyboardInterrupt):
            print("\nMessage annulé.")
            return ""
        if line == "/cancel":
            print("Message annulé.")
            return ""
        if line == "/send":
            return "\n".join(lines)
        lines.append(line)


@dataclass
class ChatState:
    cwd: Path
    session_id: str | None = None
    model: str | None = None
    effort: str | None = None
    permission_mode: str | None = None
    max_budget_usd: float | None = None
    process: subprocess.Popen | None = None
    last_response: str = ""
    last_cost_usd: float | None = None
    process_total_usd: float | None = None
    spent_usd: float = 0.0
    starting_balance_usd: float | None = None


def close_process(state, force=False):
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
    path = session_file(session_id)
    if path:
        saved_cwd, _ = session_metadata(path)
        if saved_cwd and Path(saved_cwd).is_dir():
            state.cwd = Path(saved_cwd)
    else:
        print(colored("Session absente de l'historique local ; tentative avec le dossier actuel.", "33"))
    print(colored(f"Session : {session_id}  |  dossier : {state.cwd}", "2"))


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
    for flag, value in (
        ("--resume", state.session_id), ("--model", state.model),
        ("--effort", state.effort), ("--permission-mode", state.permission_mode),
        ("--max-budget-usd", state.max_budget_usd),
    ):
        if value is not None:
            command += [flag, str(value)]
    return command


def show_status(state):
    print(colored(f"Session : {state.session_id or 'nouvelle'}", "2"))
    print(colored(f"Dossier : {state.cwd}", "2"))
    print(colored(f"Modèle : {state.model or 'défaut'}  |  Effort : {state.effort or 'défaut'}", "2"))
    print(colored(f"Permissions : {state.permission_mode or 'défaut Claude'}", "2"))
    if state.max_budget_usd is not None:
        print(colored(f"Plafond par processus : USD {state.max_budget_usd:.2f}", "2"))
    if state.last_cost_usd is not None:
        print(colored(f"Dernière réponse : USD {state.last_cost_usd:.4f}", "2"))
    print(colored(f"Dépensé dans cet outil : USD {state.spent_usd:.4f}", "2"))
    if state.starting_balance_usd is not None:
        print(colored(f"Solde estimé : USD {state.starting_balance_usd - state.spent_usd:.4f}", "2"))


def local_command(prompt, state):
    command, _, value = prompt.strip().partition(" ")
    value = value.strip()
    if command == "/help":
        print("Commandes : /multi, /sessions [recherche], /resume [ID], /new, /clear,")
        print("            /model NOM, /effort NIVEAU, /mode MODE, /cwd DOSSIER,")
        print("            /status, /cost, /copy, /exit")
        print("Les autres commandes /... sont transmises à Claude.")
    elif command == "/status":
        show_status(state)
    elif command == "/cost":
        if state.last_cost_usd is None:
            print("Aucun coût reçu pour cette session.")
        else:
            print(colored(f"Dernière réponse : USD {state.last_cost_usd:.4f}  |  dépensé ici : USD {state.spent_usd:.4f}", "2"))
    elif command in ("/sessions", "/resume"):
        selected = value if command == "/resume" and value else choose_session(
            value if command == "/sessions" else "")
        if selected:
            set_session(state, selected)
    elif command in ("/new", "/clear"):
        close_process(state)
        state.session_id = None
        state.last_response = ""
        print(colored("Nouvelle session au prochain message.", "2"))
    elif command == "/model":
        if value:
            close_process(state)
            state.model = value
            print(colored(f"Modèle : {value}", "2"))
        else:
            print(f"Modèle actuel : {state.model or 'défaut'}")
    elif command == "/effort":
        if value in ("low", "medium", "high", "xhigh", "max"):
            close_process(state)
            state.effort = value
            print(colored(f"Effort : {value}", "2"))
        else:
            print("Niveaux : low, medium, high, xhigh, max")
    elif command == "/mode":
        if value in ("manual", "acceptEdits", "auto", "dontAsk", "plan"):
            close_process(state)
            state.permission_mode = value
            print(colored(f"Permissions : {value}", "2"))
        else:
            print("Modes : manual, acceptEdits, auto, dontAsk, plan")
    elif command == "/cwd":
        if value:
            directory = Path(value).expanduser().resolve()
            if directory.is_dir():
                close_process(state)
                state.cwd = directory
                state.session_id = None
                print(colored(f"Dossier : {directory}  |  nouvelle session", "2"))
            else:
                print("Dossier introuvable.")
        else:
            print(f"Dossier : {state.cwd}")
    elif command == "/copy":
        if not state.last_response:
            print("Aucune réponse à copier.")
        elif shutil.which("pbcopy"):
            subprocess.run(["pbcopy"], input=state.last_response, text=True, check=True)
            print(colored("Dernière réponse copiée.", "2"))
        else:
            print("Presse-papiers non disponible sur ce système.")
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


def parse_question_answer(response: str, options: list[dict]) -> str | list[str]:
    """Convertit un ou plusieurs numéros en libellés ; conserve le texte libre."""
    try:
        indices = [int(part.strip()) - 1 for part in response.split(",")]
    except ValueError:
        return response
    labels = [options[index]["label"] for index in indices if 0 <= index < len(options)]
    if not labels:
        return response
    return labels[0] if len(labels) == 1 else labels


def chat(args):
    from .auth import ensure_interactive
    if not ensure_interactive():
        raise RuntimeError("Clé API absente. Lance `claude-credits auth login` ou définis ANTHROPIC_API_KEY.")

    state = ChatState(
        cwd=Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd(),
        model=args.model, effort=args.effort, permission_mode=args.permission_mode or "manual",
        max_budget_usd=args.max_budget_usd,
        starting_balance_usd=args.starting_balance_usd,
    )
    if not state.cwd.is_dir():
        raise RuntimeError(f"Dossier introuvable : {state.cwd}")
    if args.resume:
        set_session(state, args.resume)
    elif args.sessions:
        selected = choose_session()
        if selected:
            set_session(state, selected)

    print(colored("Claude Credits CLI", "1;35") + colored(f"  |  dossier : {state.cwd}  |  mode : {state.permission_mode}", "2"))
    print(colored("Tape /help pour les commandes ; flèche haut pour rappeler un message.", "2"))
    if state.max_budget_usd is not None:
        print(colored(f"Plafond par processus : USD {state.max_budget_usd:.2f}", "2"))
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
                print("Claude s'est arrêté avant de recevoir le message.", file=sys.stderr)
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
                        print("\n[Réponse interrompue ; session reprise au prochain message]")
                    else:
                        print("\n[Réponse interrompue avant réception de l'identifiant de session]")
                    close_process(state, force=True)
                    break
                if not line:
                    indicator.stop()
                    renderer.finish()
                    print("\nClaude s'est arrêté avant la fin de la réponse.", file=sys.stderr)
                    close_process(state, force=True)
                    break
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    indicator.stop()
                    print(line, end="", flush=True)
                    continue
                if event.get("session_id"):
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
                                print("Numéro(s) séparé(s) par une virgule, ou texte libre.")
                                answers[question["question"]] = parse_question_answer(
                                    input("Réponse : ").strip(), options)
                        except (EOFError, KeyboardInterrupt):
                            answers.clear()
                            print()
                        allowed = bool(answers)
                    else:
                        print(colored(f"\nAutoriser {event.get('tool', 'outil')} ?", "1;33"))
                        print(json.dumps(tool_input, ensure_ascii=False, indent=2))
                        try:
                            allowed = input("Autoriser une fois ? [o/N] ").strip().lower() in ("o", "oui", "y", "yes")
                        except (EOFError, KeyboardInterrupt):
                            allowed = False
                            print()
                    state.process.stdin.write(json.dumps({"type": "permission_response",
                        "request_id": event.get("request_id"), "allow": allowed,
                        "answers": answers}, ensure_ascii=False) + "\n")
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
                            label = f"[Outil : {name}]" + (f"  {detail}" if detail else "")
                            print("\n" + colored(label, "35"), flush=True)
                elif kind == "user":
                    content = event.get("message", {}).get("content", [])
                    for block in content if isinstance(content, list) else []:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            tool_id = block.get("tool_use_id")
                            name = tools_in_flight.pop(tool_id, "outil")
                            if block.get("is_error"):
                                print(colored(f"[Échec : {name}]", "1;31"), flush=True)
                            else:
                                print(colored(f"[Terminé : {name}]", "2;32"), flush=True)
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
                        print(colored("[Erreur Claude]", "1;31"))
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
                            label = f"[Réponse : USD {delta:.4f}  |  dépensé ici : USD {state.spent_usd:.4f}"
                            if state.starting_balance_usd is not None:
                                label += f"  |  reste estimé : USD {state.starting_balance_usd - state.spent_usd:.4f}"
                            print(colored(label + "]", "2"))
                        else:
                            print(colored(f"[Total Claude : USD {cost:.4f} ; coût du tour indisponible après reprise]", "2"))
                    print(colored(f"[Durée : {time.monotonic() - started_at:.1f}s]", "2"))
                    if state.session_id:
                        print(colored(f"[Session : {state.session_id}]", "2"))
                    print()
                    state.last_response = "".join(response_parts)
                    break
    finally:
        close_process(state)
    return 0


def main():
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
    parser.add_argument("--classic", action="store_true", help="utiliser l'affichage classique sans interface plein écran")
    parser.add_argument("--resume", metavar="ID", help="reprendre une session Agent SDK locale")
    parser.add_argument("--sessions", action="store_true", help="choisir une session locale au démarrage")
    parser.add_argument("--find", metavar="TEXTE", help="chercher une session dans l'historique local")
    parser.add_argument("--cwd", metavar="DOSSIER", help="dossier de travail (sinon celui de la session ou le dossier courant)")
    parser.add_argument("--model", help="modèle Claude, par exemple sonnet ou opus")
    parser.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"))
    parser.add_argument("--permission-mode", choices=("manual", "acceptEdits", "auto", "dontAsk", "plan"),
                        help="mode de permission de l'Agent SDK (manual avec confirmation par défaut)")
    parser.add_argument("--max-budget-usd", type=float, metavar="USD", help="plafond de coût API pour ce processus Agent SDK")
    parser.add_argument("--starting-balance-usd", type=float, metavar="USD",
                        help="montant de départ pour estimer le solde restant dans cet outil")
    args = parser.parse_args()
    if args.max_budget_usd is not None and args.max_budget_usd <= 0:
        parser.error("--max-budget-usd doit être supérieur à zéro")
    if args.starting_balance_usd is not None and args.starting_balance_usd < 0:
        parser.error("--starting-balance-usd ne peut pas être négatif")
    try:
        if args.find:
            find_sessions(args.find)
            return 0
        if not args.classic and sys.stdin.isatty() and sys.stdout.isatty():
            from .tui import run
            return run(args)
        return chat(args)
    except RuntimeError as error:
        print(f"Erreur : {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
