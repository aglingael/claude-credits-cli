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

## Use

```bash
claude-credits
claude-credits --starting-balance-usd 50
claude-credits --sessions
claude-credits resume
claude-credits resume SESSION_ID
```

The full-screen interface renders Markdown, balanced tables, tool calls, and the cost after each response in a readable centered column. Its warm dark theme keeps menus, messages, controls, and Markdown accents consistent. Its compact status line shows the active worktree and spending, while the multiline composer stays available at the bottom. Scroll with Page Up/Page Down or the mouse. Enter sends a message; Shift+Enter inserts a newline. If the terminal does not distinguish Shift+Enter, use Ctrl+O. You can also send with Ctrl+S or the Send button. The visible **Menu · /menu** button, `/menu`, and Ctrl+K open a compact searchable popup of actions. It includes session browsing across all projects, the current project, and worktrees; session details, forking, renaming, tagging, costs, settings, API key status, and help. Use Up/Down and Enter to choose an action. Typing `/` opens a centered slash command list with local commands first, followed by Claude's catalog and descriptions loaded at startup. Use Page Up/Page Down to scroll and Enter or Tab to select. Tab reaches buttons and links. Commands not handled locally are passed through to the Agent SDK. Some commands tied to Claude's own terminal may require the Claude CLI. F2 opens the session picker. Ctrl+C interrupts a response or quits when idle; Ctrl+Q always quits.

The session picker shows compact one-line rows with a separate detail preview. Its scope buttons switch between all projects, the current project, and worktrees. Search matches full paths and session IDs even when rows shorten them. Saved conversations group consecutive Claude steps under one speaker label and omit internal notifications. User messages have balanced spacing in their shaded area. The default `manual` mode prompts for actions that need permission: choose **Allow once**, **Always allow tool** (saved for this project), or **Deny**. Select the permission mode from the visible status control or type `/mode` to open the picker. `/mode bypassPermissions` skips permission prompts for all tools during this run, including resumed sessions; `--permission-mode bypassPermissions` starts in that mode. Other modes are `acceptEdits`, `auto`, `dontAsk`, and `plan`. Use `--classic` for output in the current terminal instead of the full-screen interface.

## Help

F3 or `/tasks` opens a collapsible side panel for background tasks and agents. Select a task for details, to stop it, or to open its output file. F4 or `/files` opens the local project file tree beside the conversation. Select a file for a larger terminal preview: source code and HTML have syntax highlighting, and Markdown is rendered. Open HTML in a browser for its visual rendering; images, PDFs, and other binary files can be opened with the system app or revealed in the file manager. **Expand** opens a full task or file window; **Hide** closes the side panel. `/agents` is an alias for `/tasks`. Files generated in the project appear in the tree. Claude.ai artifacts are hosted remotely and are not listed by `/files`; a regular Claude API key cannot read them. `/artifacts` explains this limitation.

Markdown file links in the conversation are underlined and colored. Select one to show its containing folder in the side tree, with **Preview**, **Open**, and **Reveal** actions for that file. The full preview also offers external opening. Web links open in the browser.

- `claude-credits --help`: startup options.
- `claude-credits auth --help`: API key commands.
- `/menu` or `/help`: open the searchable actions popup.
- [Full documentation](https://aglingael.github.io/claude-credits-cli/): setup, sessions, shortcuts, costs, and FAQ.

Selecting conversation text with the mouse copies it to the clipboard. On macOS, the tool also uses `pbcopy`.

Any displayed remaining balance is a **local estimate** based on an amount you provide. The “Actual balance: Console ↗” link in the full-screen interface opens [Claude Console billing](https://platform.claude.com/settings/billing).

## Development

From a local clone:

```bash
uv venv
uv pip install -e .
.venv/bin/python -m unittest discover -s tests
```
