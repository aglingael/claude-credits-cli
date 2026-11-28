"""Install filesystem Claude Code skills for the Agent SDK session."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlparse


SKILL_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")


def directory(scope: str, cwd: Path | None = None) -> Path:
    return (Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))) / "skills"
            if scope == "user" else
            (cwd or Path.cwd()) / ".claude" / "skills")


def metadata(path: Path) -> tuple[str, str]:
    content = (path / "SKILL.md").read_text(encoding="utf-8")
    frontmatter = content.split("---", 2)
    header = frontmatter[1] if len(frontmatter) >= 3 and not frontmatter[0].strip() else ""
    name = re.search(r"(?m)^name:\s*['\"]?([^'\"\n]+)", header)
    description = re.search(r"(?m)^description:\s*['\"]?([^'\"\n]+)", header)
    return (name.group(1).strip() if name else path.name,
            description.group(1).strip() if description else "")


def list_skills(cwd: Path | None = None) -> list[tuple[str, str, str, Path]]:
    result = []
    for scope in ("user", "project"):
        root = directory(scope, cwd)
        if not root.is_dir():
            continue
        for path in sorted(root.iterdir()):
            if (path / "SKILL.md").is_file():
                try:
                    name, description = metadata(path)
                except OSError:
                    continue
                result.append((name, scope, description, path))
    return result


def install(source: str, *, scope: str = "user", subdir: str = "", name: str | None = None,
            cwd: Path | None = None) -> Path:
    with ExitStack() as stack:
        parsed = urlparse(source.removeprefix("git+"))
        if parsed.scheme in ("https", "http", "ssh", "git"):
            if shutil.which("git") is None:
                raise ValueError("Git is required to install a skill from a repository URL.")
            checkout = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "source"
            try:
                result = subprocess.run(["git", "clone", "--depth", "1", "--", source.removeprefix("git+"),
                                         str(checkout)], capture_output=True, text=True, timeout=60)
            except subprocess.TimeoutExpired as error:
                raise ValueError("Git clone did not finish within 60 seconds.") from error
            if result.returncode:
                raise ValueError(f"Cannot clone skill repository: {result.stderr.strip()[-500:]}")
            root = checkout
        else:
            root = Path(source).expanduser().resolve()
        skill = (root / subdir).resolve()
        if not skill.is_relative_to(root.resolve()):
            raise ValueError("Skill subdirectory must stay within its source.")
        if not (skill / "SKILL.md").is_file():
            raise ValueError(f"No SKILL.md in {skill}. Use --subdir for a skill inside a repository.")
        for child in skill.rglob("*"):
            if child.is_symlink():
                raise ValueError("Skill packages containing symlinks are not supported.")
        declared_name, _ = metadata(skill)
        skill_name = name or declared_name
        if not SKILL_NAME.fullmatch(skill_name):
            raise ValueError("Skill name must contain only letters, digits, - or _ (up to 64 characters).")
        target = directory(scope, cwd) / skill_name
        if target.exists():
            raise ValueError(f"Skill {skill_name} already exists at {target}.")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(skill, target, ignore=shutil.ignore_patterns(".git", "__pycache__", ".DS_Store"))
        return target


def remove(name: str, scope: str = "user", cwd: Path | None = None) -> Path:
    if not SKILL_NAME.fullmatch(name):
        raise ValueError("Invalid skill name.")
    path = directory(scope, cwd) / name
    if not (path / "SKILL.md").is_file():
        raise ValueError(f"No installed skill {name} in {scope} scope.")
    shutil.rmtree(path)
    return path


def command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="claude-credits skills", description="Manage local Claude Code skills")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("list", help="list user and project skills")
    add = sub.add_parser("install", help="install a skill directory or Git repository")
    add.add_argument("source", help="local directory or Git repository URL")
    add.add_argument("--scope", choices=("user", "project"), default="user")
    add.add_argument("--subdir", default="", help="skill directory inside a repository")
    add.add_argument("--name", help="override the installed skill name")
    remove = sub.add_parser("remove", help="remove an installed skill")
    remove.add_argument("name")
    remove.add_argument("--scope", choices=("user", "project"), default="user")
    args = parser.parse_args(argv)
    try:
        if args.action == "list":
            skills = list_skills()
            if not skills:
                print("No skills found. Install one with `claude-credits skills install PATH_OR_GIT_URL`.")
            for name, scope, description, path in skills:
                print(f"{name:28} {scope:7} {description or path}")
        elif args.action == "install":
            target = install(args.source, scope=args.scope, subdir=args.subdir, name=args.name)
            print(f"Installed {target.name} at {target}. Restart the active chat to load it.")
        else:
            remove(args.name, args.scope)
            print(f"Removed {args.name}. Restart the active chat to apply the change.")
        return 0
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 2
