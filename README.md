# Claude Credits CLI

**A terminal coding agent for the API credits included with eligible Claude Max, Ultra, and Team plans.**
[Documentation](https://aglingael.github.io/claude-credits-cli/) · [Source code](https://github.com/aglingael/claude-credits-cli)

Claude Credits CLI uses the Claude Agent SDK to inspect projects, edit files, run commands, and chat in a full-screen terminal interface. It works on macOS, Linux, and Windows in a terminal supported by Textual. This is an independent project and is not affiliated with Anthropic.

Eligible subscribers must activate API credits in Claude billing, link a Claude Console organization, and create an API key in that organization. The tool also works with purchased API credits. It uses Agent SDK coding tools, but does not reproduce every Claude Code command, shortcut, or integration. Signing in to claude.ai uses subscription limits; to use included API credits here, you need the linked Console organization's API key.

## Install

Python 3.10 or newer is required. The Claude Agent SDK is installed with this package; you do not need to install the separate `claude` CLI. Create your key in [Claude Console](https://platform.claude.com/settings/keys) after activating the included credits.

### With `uv`

```bash
uv tool install git+https://github.com/aglingael/claude-credits-cli.git
claude-credits auth login
claude-credits
```

If `claude-credits` is not found, run `uv tool update-shell` and open a new terminal.

### With `pipx`

```bash
pipx install git+https://github.com/aglingael/claude-credits-cli.git
claude-credits auth login
claude-credits
```

**Installing with pipx does not configure your API key.** Run `auth login` unless `ANTHROPIC_API_KEY` is already set. The environment variable is detected automatically and takes priority over the system keyring.

To try it without a permanent installation:

```bash
uvx --from git+https://github.com/aglingael/claude-credits-cli.git claude-credits
```

`claude-credits auth login` lets you enter an existing key or open Claude Console to create one. Key entry is hidden. The key is stored in the system keyring when available (macOS Keychain, Windows Credential Locker, or Linux Secret Service). No plaintext configuration file is written. Use `claude-credits auth status` to check the key source and `claude-credits auth logout` to remove a stored key. If no compatible keyring is available, set `ANTHROPIC_API_KEY`; the first-run prompt can otherwise use a key for the current process only. First-run setup happens in the terminal before the full-screen interface opens.

Inside the interactive app, `/auth status`, `/auth login`, and `/auth logout` provide the same key controls. The action menu includes key status and setup.

## Use

```bash
claude-credits
claude-credits --starting-balance-usd 50
claude-credits --sessions
claude-credits resume
claude-credits resume SESSION_ID
```

When a previous local session is available, the new conversation shows a compact **Resume last** card with its title and project. Choose **Resume last** or **Browse sessions**, or simply type a message to start a new session; the card then disappears. A deleted session is not offered. Explicit `--resume` and `--sessions` options keep their normal behavior.

The full-screen interface renders Markdown, balanced tables, tool calls, and the cost after each response in a readable centered column. Each reply reads in the order it happened: text Claude writes between steps stays next to those steps, and a final summary appears after the work it summarizes. Every tool call reads like Claude Code's: the tool in bold with its arguments, such as `● Bash(npm test)` or `● Search("def add" in src)`, agents and connectors tagged, and a spinning mark while it runs. Beneath it comes a short preview: the first lines of a command's output (the last lines when it fails, where the error and test summary are), the diff of an edit, or a status such as `Read 120 lines`; click to expand everything, or click a read file to preview it. Claude's reasoning, when the model streams it, sits in a collapsed **✻ Thought for Ns** block at that point. While Claude works, a live line above the prompt shows what it is doing, for how long, and how many tokens it has produced, with its current plan (from its to-do list) underneath; Esc interrupts. Each response ends with one quiet line for duration, tokens, its cost, what the session has cost since it began (across days and resumes, as Claude Code reports it), and what it has cost today. The status bar shows what was spent in this window (`spent here`) and today across all sessions of this tool (`today`); `/cost` lists all three. Today's totals come from a local log of each response's cost, shared by every window of the tool; they count from version 0.1.49 and exclude usage outside this tool. Resumed sessions replay text and tool calls in the same order. Click a command or edit line to expand its output or diff. The status bar shows how much of the context window is in use (`ctx 42%`, with a warning from 80%). As in Claude Code, Shift+Tab cycles manual approval, accept edits, and plan mode, with the active mode shown under the prompt; `!command` runs a shell command in the project and shows its output inline; Claude receives that output with your next message; typing `@` completes project files and folders; and Up/Down recall prompts sent in this project, even after a restart. The terminal bell rings when a response that took over 30 seconds finishes. The prompt starts as a single `❯` line that grows with your text; the line beneath shows tips on the left and the permission mode on the right. Press `?` in an empty prompt (or type `/help`) for every keyboard shortcut. The actions menu (Ctrl+K or **☰ Menu**) groups everything by purpose: conversation, sessions, settings, workspace, credits, and help, with each action's shortcut. `/export [FILE]` saves the conversation as Markdown in the project and copies it; `/context` shows what fills the context window, category by category. When Claude needs a decision from you, it asks in a dialog: press 1–9 or Enter to pick an option, toggle several with Space when it allows more than one, or type your own answer. Several questions follow one another, and each question with its answer stays in the conversation; Claude continues with your answers. Sending a message always brings the conversation back to the latest output. If you scroll up to read while Claude writes, a **↓ New output below** bar appears; click it or press Ctrl+End to jump back. Each answer has a **⧉ Copy** button, Ctrl+R searches the prompts you sent in this project, and `/output-style` switches how Claude writes (for example Explanatory or Concise; saved per session). Press Esc twice, or type `/rewind`, to go back to an earlier message: choose the message, then restore the conversation, Claude's file edits, or both. The conversation continues on a new branch with your message back in the prompt for editing; the original session is kept. File restore covers edits made since version 0.1.43. Claude is also told how this interface displays its work, so it keeps a live to-do plan for longer tasks, explains each step briefly, and links files you can click. Its warm dark theme keeps menus, messages, controls, and Markdown accents consistent. Its compact status line shows the active worktree and spending, while the multiline composer stays available at the bottom. Scroll with Page Up/Page Down or the mouse. New messages and streamed replies stay in view while you are at the bottom; scrolling up pauses this, and returning to the bottom resumes it. Enter sends a message; Shift+Enter inserts a newline. If the terminal does not distinguish Shift+Enter, use Ctrl+O. You can also send with Ctrl+S or the Send button. The visible **Menu · /menu** button, `/menu`, and Ctrl+K open a compact searchable popup of actions. It includes session browsing across all projects, the current project, and worktrees; session details, forking, renaming, tagging, costs, settings, API key status, and help. Use Up/Down and Enter to choose an action. Typing `/` opens a centered slash command list with local commands first, followed by Claude's catalog and descriptions loaded at startup. Use Page Up/Page Down to scroll and Enter or Tab to insert the highlighted command into the prompt, where you can add arguments before sending; Enter sends a command you have already typed in full. After a command and a space, the list offers its known arguments: models and effort levels, permission modes, recent sessions by title for `/resume` and `/fork`, recent projects and subfolders for `/cwd`, `/mcp` subcommands and connector names, installed skills for `/skills remove`, and the choices of `/awake` and `/auth`. Tab reaches buttons and links. Commands not handled locally are passed through to the Agent SDK. Some commands tied to Claude's own terminal may require the Claude CLI. F2 opens the session picker. Ctrl+C interrupts a response cleanly: the session, its background agents, and terminal jobs keep running, and a second Ctrl+C force-stops Claude if it does not respond. Ctrl+C quits when idle; Ctrl+Q always quits.

The interface never waits for Claude. While it works, Enter sends your message immediately and Claude takes it into account at its next step (or answers it right after the current step if it was already finishing); Ctrl+T or the **Queue** button holds a message until the response ends, and queued messages then go out in order. Changing the permission mode or model applies to the running session at once. Reasoning effort, connector, and skill changes need a fresh Claude process, so they apply as soon as current work ends instead of interrupting it. Sessions, panels, files, and local commands stay available throughout. Claude is also told that it can run independent tool calls, subagents, and long commands in parallel.

The session picker shows compact one-line rows with a separate detail preview. Its scope buttons switch between all projects, the current project, and worktrees. Search matches full paths and session IDs even when rows shorten them. Saved conversations group consecutive Claude steps under one speaker label and omit internal notifications. User messages have balanced spacing in their shaded area. The status bar shows the model and reasoning effort actually in use, such as `Opus 5.5 (default)` and `high (default)`, never a bare "default". Click either control, or type `/model` or `/effort` without a value, to choose from the models Claude reports and the effort levels that model supports; **Other model ID…** accepts any full model ID. The list is cached locally, so it is available at the next launch. Model changes apply to the running session immediately, even mid-response; an effort change applies when the current work ends. The status bar refreshes immediately after `/model`, `/effort`, or `/mode`. All three settings are saved per session and restored when that session is resumed, including values set with startup options. The default `manual` mode prompts for actions that need permission, showing the command or a colored diff of the edit. Press 1 (**Yes**), 2 (**Yes, always allow** the tool in this project), or 3 / Esc (**No**), or type what Claude should do instead: it receives the denial with your instructions and carries on with them. The header shows the session's title once Claude has named it. Select the permission mode from the visible status control or type `/mode` to open the picker. `/new` starts with the startup defaults; explicit startup options override stored values. The project directory Claude works in is shown above the prompt and in the status bar; `/cwd DIRECTORY` or **Session · New in another project** starts a new session elsewhere.

Sessions run in parallel. Starting a new conversation, resuming another session, or forking while Claude is still working leaves that work running in the background; the status bar counts sessions working in the background and the session picker marks them **▶ working**. Permission requests and questions from a background session open immediately, labeled with its title, and a notification appears when it finishes. Reopen it from the session picker to continue watching its live response. Quitting while background sessions are working asks for confirmation first.

To attach images, drag image files onto the terminal (most terminals paste their path) or copy an image and press Ctrl+V (macOS). Each appears in the prompt as `[Image #1]`; write around it and send. PNG, JPEG, GIF, and WebP are supported; on macOS, images above the API size limit are downscaled automatically. `/mode bypassPermissions` skips permission prompts for all tools in the current session. Other modes are `acceptEdits`, `auto`, `dontAsk`, and `plan`. Use `--classic` for output in the current terminal instead of the full-screen interface.

## Help

F3 or `/tasks` opens a collapsible side panel with Claude's plan (its to-do list, with progress such as `2/5 done`) above its background tasks and agents. The status bar shows the plan's progress too. The status shows active tasks and active agents separately; each entry has a live elapsed time, and completed work remains available for inspection. Each task shows its status and elapsed time, with what it does on a second line; the selected task's details appear below the list. Select a running task and press **■ Stop selected** directly in the side panel; Tab and Enter work as well. The button is disabled after the task finishes. Select a task for details or to open its output file. Task history is restored when you reopen a session; a task that was still active when the local worker closed is marked interrupted. Claude's follow-up messages after a background task appear automatically in the conversation. F4 or `/files` opens the local project file tree beside the conversation. When a file is shown, by a click on a file link or tool line or at Claude's request, the tree opens the folders down to it and puts the cursor on it. Select a file for a larger terminal preview: source code and HTML have syntax highlighting, and Markdown is rendered. Open HTML in a browser for its visual rendering; images, PDFs, and other binary files can be opened with the system app or revealed in the file manager. **⤢** opens a full task or file window; **✕** closes the side panel. `/agents` is an alias for `/tasks`. Files generated in the project appear in the tree. Claude.ai Artifact publishing requires a claude.ai-signed-in Claude Code session: [Anthropic says API-key sessions cannot publish and Agent SDK sessions have Artifacts off by default](https://code.claude.com/docs/en/artifacts#availability). `/artifact-help` explains the distinction; `/artifacts` remains an alias for compatibility. Local HTML and Markdown can still be previewed and published through your own hosting.

In the full-screen interface, Claude can open a file preview or show the files, tasks, sessions, connectors, skills, terminal, actions, permissions, or session details panel while continuing its work. The `show_panel` tool can place a command in the terminal editor for review; it does not run it. Claude can separately use the `run_terminal` tool to **start** a command or script in a new terminal tab after tool permission is granted. The tool returns a job ID immediately, so Claude can do other work. Output streams in the tab; once the job exits, its exit code and captured output are sent to Claude in the same session for a follow-up turn. File tool activity includes a **Preview file** button. These interface tools are available in the full-screen interface, not `--classic` mode.

Markdown file links in the conversation are underlined and colored. Select one to show its containing folder in the side tree, with **Preview**, **Open**, and **Reveal** actions for that file. The full preview also offers external opening. Web links open in the browser.

## Keeping local work awake

While a local response or background task is running, Claude Credits prevents idle sleep by default. Use `/awake off` to disable it, `/awake on` to re-enable it, or `/awake status` to check. Start with `--no-keep-awake` to disable it for that run. The inhibitor is released when work finishes or the tool exits. This does not keep a MacBook working after its lid is closed: macOS sleeps the local machine in that case. Linux and Windows also depend on their lid-close and power settings.

## Browser and MCP connectors

Claude can use a visible browser through the built-in `browser` MCP tools. Ask it to open a page, inspect its accessible content, click, fill fields, use the keyboard, switch tabs, or take a screenshot. The browser keeps a dedicated profile between runs, so sign-ins in that window persist. It tries installed Chrome or Edge first; if neither is available, Playwright downloads its matching Chromium on first use. This is a separate browser profile, so existing Chrome sign-ins are not imported. You can interact with the window yourself, including signing in. Keep only one active Claude Credits browser session at a time because the profile is shared.

For **any MCP-compatible connector**, use the bundled MCP manager. Its configuration and OAuth credentials are shared with the Agent SDK; no separate Claude CLI installation is needed. New servers are added to the user scope by default, so they work across projects. Local `stdio`, remote HTTP/SSE, and JSON server configurations are supported. Restart the active chat after adding or removing a server.

```bash
claude-credits mcp --help
claude-credits mcp add --transport http my-service https://example.com/mcp
claude-credits mcp add local-service -- my-mcp-server --flag
claude-credits mcp add-json custom '{"type":"http","url":"https://example.com/mcp"}'
claude-credits mcp list
claude-credits mcp login my-service
claude-credits mcp logout my-service
claude-credits mcp remove my-service
```

`mcp add --help` also documents headers, environment variables, OAuth client IDs, and scopes. Avoid putting secrets directly in shell history; use the interactive OAuth login where the server supports it. Some providers require their own CLI sign-in or OAuth client setup. Examples: `claude-credits mcp preset railway` requires Railway CLI and `railway login`; `preset elevenlabs` uses ElevenLabs' hosted OAuth endpoint; `preset gmail` requires a Google Cloud OAuth client configured for AI agents. These are examples; **no connector list is hardcoded as the only supported set**. Services without an MCP server need an MCP adapter.

In the interactive chat, `/mcp` opens a connector panel with status, tool counts, and buttons to add a URL or local command, start OAuth login, reconnect, enable or disable, logout, remove, refresh, and open the terminal. The panel supports arrow keys, Tab, and Enter. `/mcp tools NAME` lists tool descriptions. You can also type native commands in the chat, for example `/mcp add --transport http NAME URL`, `/mcp login NAME`, `/mcp remove NAME`, `/mcp reconnect NAME`, `/mcp enable NAME`, and `/mcp disable NAME`. OAuth login opens the provider's browser sign-in flow. Disabling a connection affects the active SDK process; removal changes its saved configuration.

`/terminal` opens an integrated command runner in the current project. Each **Run** creates a separate tab, so multiple commands can run at once. Closing the panel leaves those jobs running; reopen it to inspect their output, send input, or stop a selected job. They end when the app exits. Paste an installation command from a service website and press **Run**, or use `/terminal COMMAND`. **Run interactive** temporarily uses the host terminal for programs that require a real TTY. Shell code blocks in Claude's answers show **Copy** and **Run** buttons; **Run** creates a terminal tab and executes the command. Other code blocks show **Copy**.

## Skills

Claude Code skills in `~/.claude/skills/` and the current project's `.claude/skills/` are available to the Agent SDK. Install a directory containing `SKILL.md`, or clone a Git repository and select a skill subdirectory. Restart the active chat after installing a skill. Use `/skills` or the action menu to search user and project skills, preview their `SKILL.md`, and install or remove them. The interactive `/skills install SOURCE [--scope project] [--subdir PATH]` and `/skills remove NAME` commands mirror the CLI commands.

```bash
claude-credits skills --help
claude-credits skills install ./my-skill
claude-credits skills install https://github.com/owner/skills.git --subdir skills/my-skill
claude-credits skills install ./my-skill --scope project
claude-credits skills list
claude-credits skills remove my-skill
```

Installed skills may contain instructions and scripts that Claude can run with normal tool permissions. Inspect a skill before installing it.

- `claude-credits --help`: startup options.
- `claude-credits auth --help`: API key commands.
- `claude-credits mcp --help`: add, authenticate, and manage MCP connectors.
- `claude-credits skills --help`: install and manage Claude Code skills.
- `/menu` or `/help`: open the searchable actions popup.
- [Full documentation](https://aglingael.github.io/claude-credits-cli/): setup, sessions, shortcuts, costs, and FAQ.

Select conversation or prompt text with the mouse to copy it automatically. In the prompt, use Shift+arrow keys to select text, then **Alt+C** (or **F8**) to copy; **Ctrl+Shift+A** selects the whole prompt. These shortcuts are available on macOS, Windows, and Linux when the terminal forwards the keys to the app. **Ctrl+C** interrupts the current response or quits when idle. The app uses the terminal's OSC 52 clipboard support and also uses `pbcopy` on macOS, `clip.exe` on Windows, or `wl-copy`/`xclip`/`xsel` when available on Linux.

Any displayed remaining balance is a **local estimate** based on an amount you provide. The “Actual balance: Console ↗” link in the full-screen interface opens [Claude Console billing](https://platform.claude.com/settings/billing).

## Development

From a local clone:

```bash
uv venv
uv pip install -e .
.venv/bin/python -m unittest discover -s tests
```
