import json
import asyncio
from pathlib import Path
import io
import os
import shlex
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
import uuid
import warnings
from unittest.mock import patch

from textual import events
from textual.widgets import Input, Markdown
from claude_api_chat import core
from claude_api_chat import auth
from claude_api_chat import agent_worker
from claude_api_chat import mcp_config
from claude_api_chat import skills
from claude_api_chat import interface_tools
from claude_api_chat import power
from claude_api_chat.terminal_runner import TerminalRunner
from claude_api_chat.browser_tools import Browser, server as browser_server
from claude_api_chat.agent_worker import serialize
from claude_api_chat.tui import (ActionFence, ActionHub, ApprovalScreen, ChoicePicker, QuestionScreen,
                                  ClaudeChatApp, Composer, ConversationScroll, CopyButton,
                                  SessionDetails, history, local_link_path, pasted_image_paths,
                                  shell_command)
from claude_api_chat.integration_views import McpPanel, SkillsPanel, TerminalPanel
from claude_api_chat.transcript import ToolLine, history_items, result_rows, result_summary, tool_parts
from claude_api_chat.workspace_views import (FilePanel, TaskPanel, WorkspaceSidebar,
                                              load_saved_tasks, save_task_cache, task_duration,
                                              short_task_description, task_kind)
from claude_agent_sdk.types import (AssistantMessage, ResultMessage, TaskStartedMessage,
                                    TaskUpdatedMessage, TextBlock, ToolUseBlock,
                                    CanUseToolShadowedWarning)
from claude_agent_sdk import SDKSessionInfo


def args(**overrides):
    values = dict(cwd=None, model=None, effort=None, permission_mode=None,
                  max_budget_usd=None, resume=None, sessions=False,
                  starting_balance_usd=None, preload_commands=False)
    values.update(overrides)
    return SimpleNamespace(**values)


class TranscriptTests(unittest.TestCase):
    def test_task_cache_restores_terminal_state_and_marks_stale_work(self):
        with tempfile.TemporaryDirectory() as root, \
             patch("claude_api_chat.workspace_views.TASK_CACHE", Path(root)):
            session_id = str(uuid.uuid4())
            session_file = Path(root) / f"{session_id}.jsonl"
            session_file.write_text("", encoding="utf-8")
            save_task_cache(session_id, {
                "done": {"status": "completed", "started_at": 10, "finished_at": 75},
                "active": {"status": "running", "started_at": 20, "updated_at": 40},
            })
            tasks = load_saved_tasks(session_file)
            self.assertEqual(tasks["done"]["status"], "completed")
            self.assertEqual(task_duration(tasks["done"]), "1m 05s")
            self.assertEqual(tasks["active"]["status"], "interrupted")
            self.assertEqual(tasks["active"]["finished_at"], 40)

    def test_task_command_shows_work_after_cd(self):
        self.assertEqual(short_task_description({
            "description": "cd /some/very/long/worktree && xcodebuild archive -scheme App"
        }), "xcodebuild archive -scheme App")
        self.assertEqual(task_kind({"task_type": "local_agent"}), "Agent")
        self.assertEqual(task_kind({"task_type": "shell"}), "Task")

    def test_keep_awake_starts_and_releases_mac_inhibitor(self):
        process = SimpleNamespace(poll=lambda: None)
        process.terminate = unittest.mock.Mock()
        process.wait = unittest.mock.Mock()
        with patch.object(power.sys, "platform", "darwin"), \
             patch.object(power.shutil, "which", return_value="/usr/bin/caffeinate"), \
             patch.object(power.subprocess, "Popen", return_value=process) as popen:
            guard = power.KeepAwake()
            guard.set_working(True)
            self.assertEqual(popen.call_args.args[0][:3], ["caffeinate", "-i", "-w"])
            guard.set_working(True)
            self.assertEqual(popen.call_count, 1)
            guard.close()
            process.terminate.assert_called_once()

    def test_permission_mode_is_saved_per_session_in_classic_mode(self):
        with tempfile.TemporaryDirectory() as root, patch.object(core, "SESSION_MODES", Path(root)):
            first, second = str(uuid.uuid4()), str(uuid.uuid4())
            state = core.ChatState(cwd=Path(root), permission_mode="manual")
            state.session_id = first
            core.local_command("/mode bypassPermissions", state)
            core.local_command("/model opus", state)
            core.local_command("/effort high", state)
            self.assertEqual(core.load_session_mode(first), "bypassPermissions")
            self.assertEqual(core.load_session_settings(first)["model"], "opus")
            self.assertEqual(core.load_session_settings(first)["effort"], "high")
            core.set_session(state, second)
            self.assertEqual(state.permission_mode, "manual")
            self.assertIsNone(state.model)
            self.assertIsNone(state.effort)
            core.set_session(state, first)
            self.assertEqual(state.permission_mode, "bypassPermissions")
            self.assertEqual((state.model, state.effort), ("opus", "high"))
            core.local_command("/new", state)
            self.assertEqual(state.permission_mode, "manual")
            self.assertEqual((state.model, state.effort), (None, None))

    def test_mcp_manager_uses_bundled_cli_and_user_scope(self):
        with patch.object(mcp_config, "BUNDLED_CLI", Path(__file__)), \
             patch.object(mcp_config.subprocess, "call", return_value=0) as call:
            self.assertEqual(mcp_config.command(["add", "--transport", "http", "example",
                                                  "https://example.com/mcp"]), 0)
            self.assertEqual(call.call_args.args[0][1:5],
                             ["mcp", "add", "--scope", "user"])
            self.assertEqual(mcp_config.command(["login", "example"]), 0)
            self.assertEqual(call.call_args.args[0][1:], ["mcp", "login", "example"])

    def test_browser_mcp_server_is_lazy_and_has_navigation_tools(self):
        browser = Browser()
        config = browser_server(browser)
        self.assertEqual(config["name"], "browser")
        self.assertIsNone(browser.context)

    def test_shell_code_removes_terminal_prompts(self):
        self.assertEqual(shell_command("$ npm install\n❯ npm test"), "npm install\nnpm test")

    def test_local_skill_install_and_discovery(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "source"
            source.mkdir()
            (source / "SKILL.md").write_text("---\nname: demo-skill\ndescription: Demo\n---\nUse it.\n")
            user_root = Path(root) / "installed"
            with patch.object(skills, "directory", return_value=user_root):
                installed = skills.install(str(source))
                self.assertEqual(installed.name, "demo-skill")
                self.assertEqual(skills.list_skills()[0][:3], ("demo-skill", "user", "Demo"))
                with self.assertRaises(ValueError):
                    skills.install(str(source))

    def test_local_markdown_links_resolve_files_and_lines(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "sample.py"
            path.write_text("print(1)\n", encoding="utf-8")
            self.assertEqual(local_link_path("sample.py#L10", Path(root)), path.resolve())
            self.assertEqual(local_link_path("sample.py:10", Path(root)), path.resolve())
            self.assertEqual(local_link_path(path.as_uri(), Path(root)), path.resolve())
            self.assertIsNone(local_link_path("https://example.com", Path(root)))

    def test_resume_history_and_cost_baseline(self):
        with tempfile.TemporaryDirectory() as root:
            session_id = str(uuid.uuid4())
            path = Path(root) / "project" / f"{session_id}.jsonl"
            path.parent.mkdir()
            rows = [
                {"type": "user", "message": {"content": "Hello"}},
                {"type": "assistant", "message": {"id": "m1", "content": [
                    {"type": "tool_use", "name": "Read"}]}},
                {"type": "assistant", "message": {"id": "m1", "content": [
                    {"type": "text", "text": "**Hi**"}]}},
                {"type": "assistant", "message": {"id": "m1", "content": [
                    {"type": "text", "text": "**Hi**"}]}},
                {"type": "cost-state", "totalCostUSD": 0.45},
            ]
            path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
            with patch.object(core, "PROJECTS", Path(root)):
                self.assertEqual(history(session_id),
                                 [("user", "Hello"), ("assistant", "**Hi**")])
                self.assertEqual(core.session_cost_total(session_id), 0.45)

    def test_history_groups_assistant_steps_and_hides_internal_events(self):
        with tempfile.TemporaryDirectory() as root:
            session_id = str(uuid.uuid4())
            path = Path(root) / "project" / f"{session_id}.jsonl"
            path.parent.mkdir()
            rows = [
                {"type": "user", "message": {"content": "Ship it"}},
                {"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "First step."}]}},
                {"type": "user", "message": {"content": "<task-notification>internal</task-notification>"}},
                {"type": "assistant", "message": {"id": "m2", "content": [{"type": "text", "text": "Done."}]}},
                {"type": "user", "message": {"content": "<system-reminder>internal</system-reminder>"}},
                {"type": "user", "message": {"content": "Thanks"}},
            ]
            path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
            with patch.object(core, "PROJECTS", Path(root)):
                self.assertEqual(history(session_id),
                                 [("user", "Ship it"), ("assistant", "First step.\n\nDone."),
                                  ("user", "Thanks")])

    def test_saved_background_tasks_include_agents_and_terminal_status(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "session.jsonl"
            path.write_text("\n".join(json.dumps(item) for item in [
                {"type": "system", "subtype": "task_started", "task_id": "agent-1",
                 "description": "Review code", "task_type": "subagent"},
                {"type": "system", "subtype": "task_updated", "task_id": "agent-1",
                 "patch": {"status": "completed"}},
            ]), encoding="utf-8")
            self.assertEqual(load_saved_tasks(path)["agent-1"]["status"], "completed")
            self.assertEqual(load_saved_tasks(path)["agent-1"]["task_type"], "subagent")

    def test_agent_sdk_events_keep_tool_type_and_cost(self):
        message = AssistantMessage(content=[TextBlock("Hello"), ToolUseBlock(
            id="tool-1", name="Read", input={"file_path": "a.py"})], model="sonnet")
        event = serialize(message)
        self.assertEqual(event["message"]["content"][1]["type"], "tool_use")
        result = ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                               is_error=False, num_turns=1, session_id="s1",
                               result="Hello", total_cost_usd=0.012)
        self.assertEqual(serialize(result)["total_cost_usd"], 0.012)

    def test_environment_key_takes_priority(self):
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}):
            with patch("claude_api_chat.auth.keyring.get_password") as get_password:
                self.assertEqual(auth.source(), ("test-key", "environment variable"))
                get_password.assert_not_called()

    def test_web_guided_key_setup_still_requires_api_key(self):
        with patch("builtins.input", return_value="2"), \
             patch("claude_api_chat.auth.webbrowser.open", return_value=True) as open_browser, \
             patch("claude_api_chat.auth.getpass.getpass", return_value="sk-ant-example"):
            self.assertEqual(auth.prompt_key(), "sk-ant-example")
        open_browser.assert_called_once_with(auth.KEYS_URL)

    def test_auth_help(self):
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(auth.command(["--help"]), 0)
        self.assertIn("auth [login|status|logout]", output.getvalue())
        self.assertIn("Save an API key", output.getvalue())

    def test_first_run_explains_when_full_screen_opens(self):
        with patch.object(auth, "activate", return_value=False), \
             patch.object(auth.sys, "stdin", SimpleNamespace(isatty=lambda: True)), \
             patch.object(auth, "prompt_key", return_value=""), \
             patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertFalse(auth.ensure_interactive())
        self.assertIn("full-screen interface will open after API key setup", output.getvalue())

    def test_noninteractive_fallback_is_explained(self):
        with patch.object(core.sys, "argv", ["claude-credits"]), \
             patch.object(core.sys, "stdin", SimpleNamespace(isatty=lambda: False)), \
             patch.object(core, "chat", return_value=0), \
             patch("sys.stderr", new_callable=io.StringIO) as errors:
            self.assertEqual(core.main(), 0)
        self.assertIn("needs an interactive terminal", errors.getvalue())

    def test_question_answer_numbers_and_free_text(self):
        options = [{"label": "Short"}, {"label": "Detailed"}]
        self.assertEqual(core.parse_question_answer("2", options), "Detailed")
        # Claude Code takes one string per question; several choices are comma-joined.
        self.assertEqual(core.parse_question_answer("1, 2", options), "Short, Detailed")
        self.assertEqual(core.parse_question_answer("another answer", options), "another answer")


class InterfaceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        last_session = patch.object(core, "LAST_SESSION", Path(storage.name) / "last-session.json")
        last_session.start()
        self.addCleanup(last_session.stop)
        model_cache = patch.object(core, "MODEL_CACHE", Path(storage.name) / "models.json")
        model_cache.start()
        self.addCleanup(model_cache.stop)
        ledger = patch.object(core, "SPEND_LEDGER", Path(storage.name) / "spend.jsonl")
        ledger.start()
        self.addCleanup(ledger.stop)
        prompt_history = patch.object(core, "PROMPT_HISTORY", Path(storage.name) / "history.jsonl")
        prompt_history.start()
        self.addCleanup(prompt_history.stop)

    async def test_last_session_shortcut_keeps_new_chat_until_selected(self):
        with tempfile.TemporaryDirectory() as root, \
             patch.object(core, "PROJECTS", Path(root) / "projects"):
            session_id = str(uuid.uuid4())
            session_path = core.PROJECTS / "sample" / f"{session_id}.jsonl"
            session_path.parent.mkdir(parents=True)
            session_path.write_text("", encoding="utf-8")
            core.save_last_session(session_id)
            info = SimpleNamespace(session_id=session_id, cwd=root,
                                   summary="Previous work", custom_title=None)
            with patch("claude_api_chat.tui.get_session_info", return_value=info):
                app = ClaudeChatApp(args(cwd=root))
                async with app.run_test(size=(100, 30)) as pilot:
                    await pilot.pause()
                    self.assertEqual(len(app.query("#startup-resume")), 1)
                    self.assertIsNone(app.state.session_id)
                    await pilot.click("#startup-resume-button")
                    await pilot.pause()
                    self.assertEqual(app.state.session_id, session_id)
                    self.assertEqual(len(app.query("#startup-resume")), 0)
                    app.action_quit()

                app = ClaudeChatApp(args(cwd=root))
                async with app.run_test(size=(100, 30)) as pilot:
                    await pilot.pause()
                    self.assertEqual(len(app.query("#startup-resume")), 1)
                    worker = SimpleNamespace(stdin=io.StringIO(), poll=lambda: None)
                    app.state.process = worker
                    app.query_one("#composer").load_text("Start fresh")
                    app.action_send()
                    await pilot.pause()
                    self.assertIsNone(app.state.session_id)
                    self.assertEqual(len(app.query("#startup-resume")), 0)
                    self.assertIn("Start fresh", worker.stdin.getvalue())
                    app.state.process = None
                    app.action_quit()

    async def test_deleted_last_session_is_not_offered(self):
        with tempfile.TemporaryDirectory() as root, \
             patch.object(core, "PROJECTS", Path(root) / "projects"):
            core.save_last_session(str(uuid.uuid4()))
            app = ClaudeChatApp(args(cwd=root))
            async with app.run_test(size=(90, 28)):
                self.assertEqual(len(app.query("#startup-resume")), 0)
                app.action_quit()

    async def test_existing_session_is_offered_before_first_saved_shortcut(self):
        with tempfile.TemporaryDirectory() as root, \
             patch.object(core, "PROJECTS", Path(root) / "projects"):
            session_id = str(uuid.uuid4())
            session_path = core.PROJECTS / "sample" / f"{session_id}.jsonl"
            session_path.parent.mkdir(parents=True)
            session_path.write_text("", encoding="utf-8")
            info = SimpleNamespace(session_id=session_id, cwd=root,
                                   summary="Recent session", custom_title=None)
            with patch("claude_api_chat.tui.list_sessions", return_value=[info]):
                app = ClaudeChatApp(args(cwd=root))
                async with app.run_test(size=(90, 28)) as pilot:
                    await pilot.pause()
                    self.assertEqual(app.last_session_id, session_id)
                    self.assertEqual(len(app.query("#startup-resume")), 1)
                    app.action_quit()

    async def test_permission_mode_is_restored_on_resume_and_new_session_resets(self):
        with tempfile.TemporaryDirectory() as root, patch.object(core, "SESSION_MODES", Path(root)):
            first, second = str(uuid.uuid4()), str(uuid.uuid4())
            app = ClaudeChatApp(args(cwd=root))
            async with app.run_test(size=(90, 28)) as pilot:
                app.state.session_id = first
                app.set_permission_mode("bypassPermissions")
                app.command("/model opus")
                app.command("/effort high")
                app.command("/mode plan")
                self.assertIn("plan", str(app.query_one("#mode-switch").label))
                self.assertEqual(core.load_session_mode(first), "plan")
                app.command("/mode bypassPermissions")
                self.assertEqual(core.load_session_mode(first), "bypassPermissions")
                self.assertEqual(core.load_session_settings(first)["model"], "opus")
                self.assertEqual(str(app.query_one("#model-switch").label), "Opus ▾")
                self.assertEqual(str(app.query_one("#effort-switch").label), "effort high ▾")
                app.open_session(second)
                self.assertEqual(app.state.permission_mode, "manual")
                self.assertEqual((app.state.model, app.state.effort), (None, None))
                app.open_session(first)
                self.assertEqual(app.state.permission_mode, "bypassPermissions")
                self.assertEqual((app.state.model, app.state.effort), ("opus", "high"))
                self.assertIn("bypassPermissions", str(app.query_one("#mode-switch").label))
                app.command("/new")
                self.assertEqual(app.state.permission_mode, "manual")
                self.assertEqual((app.state.model, app.state.effort), (None, None))
                app.state.session_id = None
                app.set_permission_mode("acceptEdits")
                worker = object()
                app.state.process = worker
                app.receive_event(worker, {"type": "system", "session_id": second})
                self.assertEqual(core.load_session_mode(second), "acceptEdits")
                app.state.process = None
                app.action_quit()

            resumed = ClaudeChatApp(args(cwd=root, resume=second))
            async with resumed.run_test(size=(90, 28)):
                self.assertEqual(resumed.state.permission_mode, "acceptEdits")
                resumed.action_quit()

            overridden = ClaudeChatApp(args(cwd=root, resume=second,
                                            permission_mode="plan"))
            async with overridden.run_test(size=(90, 28)):
                self.assertEqual(overridden.state.permission_mode, "plan")
                overridden.action_quit()

    async def test_explicit_startup_settings_are_saved_for_the_resumed_session(self):
        with tempfile.TemporaryDirectory() as root, patch.object(core, "SESSION_MODES", Path(root)):
            session_id = str(uuid.uuid4())
            app = ClaudeChatApp(args(cwd=root, resume=session_id,
                                     permission_mode="bypassPermissions",
                                     model="sonnet", effort="xhigh"))
            async with app.run_test(size=(100, 30)):
                self.assertEqual(app.state.permission_mode, "bypassPermissions")
                app.action_quit()
            self.assertEqual(core.load_session_settings(session_id), {
                "permission_mode": "bypassPermissions", "model": "sonnet", "effort": "xhigh"})
            reopened = ClaudeChatApp(args(cwd=root, resume=session_id))
            async with reopened.run_test(size=(100, 30)):
                self.assertEqual((reopened.state.permission_mode, reopened.state.model,
                                  reopened.state.effort), ("bypassPermissions", "sonnet", "xhigh"))
                self.assertIn("bypassPermissions", str(reopened.query_one("#mode-switch").label))
                self.assertEqual(str(reopened.query_one("#effort-switch").label), "effort xhigh ▾")
                reopened.action_quit()

    async def test_claude_can_open_views_without_stopping_its_response(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "result.py"
            path.write_text("print('done')\n")
            app = ClaudeChatApp(args(cwd=root))
            self.assertIn("--ui-enabled", core.worker_command(app.state))
            self.assertNotIn("--ui-enabled", core.worker_command(core.ChatState(cwd=Path(root))))
            async with app.run_test(size=(100, 35)) as pilot:
                worker = object()
                app.state.process = worker
                app.busy = True
                app.receive_event(worker, {"type": "ui_action", "action": "show_panel",
                                           "panel": "tasks"})
                await pilot.pause()
                self.assertTrue(app.query_one("#workspace-sidebar", WorkspaceSidebar).has_class("visible"))
                self.assertIs(app.state.process, worker)
                self.assertTrue(app.busy)
                app.receive_event(worker, {"type": "ui_action", "action": "show_file",
                                           "path": str(path)})
                await pilot.pause()
                self.assertIsInstance(app.screen, FilePanel)
                self.assertEqual(app.screen.selected_path, path.resolve())
                self.assertIs(app.state.process, worker)
                self.assertTrue(app.busy)
                app.receive_event(worker, {"type": "ui_action", "action": "show_panel",
                                           "panel": "terminal", "command": "echo done"})
                await pilot.pause()
                self.assertIsInstance(app.screen, TerminalPanel)
                self.assertIs(app.state.process, worker)
                self.assertTrue(app.busy)
                app.current_reply = app.add_message("assistant", " ")
                app.receive_event(worker, {"type": "stream_event", "event": {
                    "delta": {"type": "text_delta", "text": "Still working"}}})
                self.assertEqual(app.reply_text, "Still working")
                app.state.process = None
                app.busy = False
                app.action_quit()

    async def test_claude_presentation_tools_emit_immediately(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "result.md"
            path.write_text("# Result\n")
            events = []
            with patch.object(interface_tools, "create_sdk_mcp_server",
                              side_effect=lambda name, tools: tools):
                available = interface_tools.server(Path(root), events.append)
            tools = {item.name: item for item in available}
            result = await tools["show_file"].handler({"path": "result.md"})
            self.assertFalse(result.get("is_error"))
            self.assertEqual(events[-1]["path"], str(path.resolve()))
            result = await tools["show_panel"].handler({"panel": "terminal", "command": "echo ready"})
            self.assertFalse(result.get("is_error"))
            self.assertEqual(events[-1]["panel"], "terminal")
            self.assertEqual(events[-1]["command"], "echo ready")

    async def test_claude_terminal_tool_returns_before_job_finishes(self):
        with tempfile.TemporaryDirectory() as root:
            events = []
            completed = []
            runner = TerminalRunner(Path(root), events.append)

            async def notify(result):
                completed.append(result)

            with patch.object(interface_tools, "create_sdk_mcp_server",
                              side_effect=lambda name, tools: tools):
                available = interface_tools.server(
                    Path(root), events.append,
                    lambda command: runner.start(command, origin="claude",
                                                 on_complete=notify))
            tool = {item.name: item for item in available}["run_terminal"]
            response = await tool.handler({"command":
                "python -c \"import time; time.sleep(0.2); print('completed')\""})
            self.assertIn("started", response["content"][0]["text"])
            self.assertFalse(completed)
            for _ in range(50):
                if completed:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(len(completed), 1)
            self.assertIn("completed", completed[0]["output"])
            self.assertEqual(completed[0]["exit_code"], 0)
            self.assertTrue(any(event["type"] == "terminal_finished" for event in events))
            await runner.close()

    async def test_terminal_jobs_run_in_parallel_and_report_separately(self):
        with tempfile.TemporaryDirectory() as root:
            events = []
            results = []
            runner = TerminalRunner(Path(root), events.append)

            async def completed(result):
                results.append(result)

            first = runner.start("python -c \"import time; time.sleep(0.2); print('first')\"",
                                 on_complete=completed)
            second = runner.start("echo second", on_complete=completed)
            for _ in range(60):
                if len(results) == 2:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(len(results), 2)
            self.assertEqual({item["run_id"] for item in results}, {first, second})
            self.assertEqual(results[0]["run_id"], second)
            self.assertTrue(all(item["exit_code"] == 0 for item in results))
            self.assertEqual(len([item for item in events
                                  if item["type"] == "terminal_finished"]), 2)
            await runner.close()

    async def test_skills_panel_is_interactive(self):
        with tempfile.TemporaryDirectory() as root:
            app = ClaudeChatApp(args(cwd=root))
            with patch.object(skills, "list_skills", return_value=[
                    ("demo", "project", "Review project files", Path(root) / "demo")]):
                async with app.run_test(size=(90, 28)) as pilot:
                    app.command("/skills")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, SkillsPanel)
                    self.assertEqual(app.screen.selected(), ("demo", "project"))
                    app.action_quit()

    async def test_code_block_copy_and_run_actions(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(110, 35)) as pilot:
            app.add_message("assistant", "```bash\necho hello\n```")
            await pilot.pause()
            fence = app.query_one(ActionFence)
            self.assertEqual(fence.code.strip(), "echo hello")
            with patch.object(app, "open_terminal") as open_terminal:
                await pilot.click("#code-run")
                open_terminal.assert_called_once_with("echo hello", auto_run=True)
            app.action_quit()

    async def test_mcp_panel_lists_servers_and_actions(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(110, 35)) as pilot:
            with patch.object(app, "request_mcp_status"):
                app.action_mcp()
                await pilot.pause()
                self.assertIsInstance(app.screen, McpPanel)
                app.screen.set_servers([{"name": "demo", "status": "connected", "scope": "user",
                                        "tools": [{"name": "search"}]}])
                await pilot.pause()
                self.assertEqual(app.screen.selected, "demo")
                self.assertIn("search", str(app.screen.query_one("#mcp-detail").render()))
            app.action_quit()

    async def test_mcp_panel_add_url_flow(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(110, 35)) as pilot:
            with patch.object(app, "request_mcp_status"), patch.object(app, "mcp_capture") as add:
                app.action_mcp()
                await pilot.pause()
                await pilot.click("#add-url")
                await pilot.pause()
                app.screen.query_one("#text-prompt-input").value = "my-service"
                await pilot.press("enter")
                await pilot.pause()
                app.screen.query_one("#text-prompt-input").value = "https://example.com/mcp"
                await pilot.press("enter")
                await pilot.pause()
                add.assert_called_once_with(["add", "--transport", "http", "my-service",
                                             "https://example.com/mcp"])
            app.action_quit()

    async def test_mcp_panel_buttons_fit_small_terminal(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(80, 24)) as pilot:
            with patch.object(app, "request_mcp_status"):
                app.action_mcp()
                await pilot.pause()
                app.screen.set_servers([{"name": "example", "status": "connected", "scope": "user",
                                        "tools": []}])
                await pilot.pause()
                card = app.screen.query_one("#mcp-card").region
                for button in app.screen.query("Button"):
                    self.assertGreaterEqual(button.region.x, card.x)
                    self.assertLessEqual(button.region.right, card.right)
                    self.assertLessEqual(button.region.bottom, card.bottom)
            app.action_quit()

    async def test_integrated_terminal_runs_command(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(100, 35)) as pilot:
            worker = SimpleNamespace(stdin=io.StringIO(), poll=lambda: None)
            app.state.process = worker
            app.open_terminal("echo terminal-ok", auto_run=True)
            for _ in range(40):  # Slow CI runners need more than one refresh.
                await pilot.pause(0.05)
                if app.terminal_runs:
                    break
            self.assertIsInstance(app.screen, TerminalPanel)
            self.assertEqual(len(app.terminal_runs), 1)
            run_id = next(iter(app.terminal_runs))
            self.assertIn('"type": "terminal_run"', worker.stdin.getvalue())
            app.receive_event(worker, {"type": "terminal_started", "run_id": run_id,
                                       "origin": "user", "command": "echo terminal-ok"})
            app.receive_event(worker, {"type": "terminal_output", "run_id": run_id,
                                       "text": "terminal-ok\n"})
            app.receive_event(worker, {"type": "terminal_finished", "run_id": run_id,
                                       "exit_code": 0})
            await pilot.pause()
            self.assertEqual(app.terminal_runs[run_id]["exit_code"], 0)
            self.assertTrue(app.screen.query_one("#terminal-log").lines)
            app.receive_event(worker, {"type": "terminal_started", "run_id": "claude-job",
                                       "origin": "claude", "command": "sleep 2"})
            await pilot.pause()
            self.assertEqual(len(app.terminal_runs), 2)
            self.assertEqual(app.screen.selected_run, "claude-job")
            app.screen.dismiss(None)
            await pilot.pause()
            app.open_terminal()
            await pilot.pause()
            self.assertEqual(len(app.terminal_runs), 2)
            self.assertEqual(app.terminal_runs["claude-job"]["status"], "running")
            app.state.process = None
            app.action_quit()

    async def test_interactive_skill_install_and_remove(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "skill-source"
            source.mkdir()
            (source / "SKILL.md").write_text("---\nname: demo-skill\ndescription: Demo\n---\nDo it.\n")
            app = ClaudeChatApp(args(cwd=root))
            async with app.run_test(size=(90, 28)):
                app.command(f"/skills install {shlex.quote(str(source))} --scope project")
                self.assertTrue((Path(root) / ".claude" / "skills" / "demo-skill" / "SKILL.md").exists())
                app.command("/skills remove demo-skill --scope project")
                self.assertFalse((Path(root) / ".claude" / "skills" / "demo-skill").exists())
                app.action_quit()

    async def test_chat_file_link_reveals_it_in_sidebar(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "src"
            folder.mkdir()
            path = folder / "sample.py"
            path.write_text("print(1)\n", encoding="utf-8")
            app = ClaudeChatApp(args(cwd=root))
            async with app.run_test(size=(110, 34)) as pilot:
                message = app.add_message("assistant", "See [sample](src/sample.py#L1).")
                await pilot.pause()
                await app.on_markdown_link_clicked(
                    Markdown.LinkClicked(message, "src/sample.py#L1"))
                await pilot.pause()
                sidebar = app.query_one("#workspace-sidebar", WorkspaceSidebar)
                self.assertTrue(sidebar.has_class("visible"))
                self.assertEqual(sidebar.mode, "files")
                self.assertEqual(sidebar.root_path, Path(root).resolve())  # The project stays the root.
                self.assertEqual(sidebar.linked_file, path.resolve())
                tree = sidebar.query_one("#workspace-file-tree")
                for _ in range(40):  # The cursor moves once the opened folders are laid out.
                    node = tree.cursor_node
                    if node is not None and node.data and Path(node.data.path).resolve() == path.resolve():
                        break
                    await pilot.pause(0.05)
                self.assertEqual(Path(tree.cursor_node.data.path).resolve(), path.resolve())
                await pilot.click("#workspace-preview-link")
                await pilot.pause()
                self.assertIsInstance(app.screen, FilePanel)
                self.assertEqual(app.screen.selected_path, path.resolve())
                app.action_quit()

    async def test_tasks_and_files_panels(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "sample.py"
            source.write_text("print('hello')\n", encoding="utf-8")
            image = Path(root) / "photo.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n")
            app = ClaudeChatApp(args(cwd=root))
            async with app.run_test(size=(110, 34)) as pilot:
                await pilot.pause()
                process = SimpleNamespace(stdin=io.StringIO(), poll=lambda: None)
                app.state.process = process
                app.receive_event(process, {"type": "task_started", "task_id": "agent-1",
                                            "description": "Review code", "task_type": "subagent"})
                app.receive_event(process, {"type": "task_started", "task_id": "build-1",
                                            "description": "Build app", "task_type": "shell"})
                app.receive_event(process, {"type": "task_updated", "task_id": "build-1",
                                            "patch": {"status": "completed"}})
                self.assertEqual(str(app.query_one("#tasks-switch").label), "Tasks: 0 · Agents: 1")
                app.action_tasks()
                await pilot.pause()
                sidebar = app.query_one("#workspace-sidebar", WorkspaceSidebar)
                self.assertTrue(sidebar.has_class("visible"))
                self.assertEqual(sidebar.mode, "tasks")
                app.background_tasks["agent-1"]["started_at"] = time.time() - 125
                app.refresh_task_timers()
                self.assertIn("2m", str(sidebar.query_one("#workspace-task-list").get_option_at_index(0).prompt))
                stop_button = sidebar.query_one("#workspace-stop-task")
                self.assertFalse(stop_button.disabled)
                await pilot.click("#workspace-stop-task")
                self.assertEqual(json.loads(process.stdin.getvalue().splitlines()[0])["task_id"], "agent-1")
                await pilot.click("#workspace-expand")
                await pilot.pause()
                self.assertIsInstance(app.screen, TaskPanel)
                self.assertIn("Agent", str(app.screen.query_one("#task-list").get_option_at_index(0).prompt))
                await pilot.click("#stop-task")
                self.assertEqual(json.loads(process.stdin.getvalue().splitlines()[-1])["task_id"], "agent-1")
                app.receive_event(process, {"type": "task_updated", "task_id": "agent-1",
                                            "patch": {"status": "killed"}})
                self.assertEqual(str(app.query_one("#tasks-switch").label), "Tasks: 0 · Agents: 0")
                self.assertTrue(stop_button.disabled)
                app.state.process = None
                await pilot.press("escape")
                app.action_files()
                await pilot.pause()
                self.assertEqual(sidebar.mode, "files")
                await pilot.click("#workspace-expand")
                await pilot.pause()
                self.assertIsInstance(app.screen, FilePanel)
                panel = app.screen
                panel.preview_file(source)
                await pilot.pause()
                self.assertEqual(panel.selected_path, source.resolve())
                self.assertEqual(type(panel.query_one("#file-preview Static").content).__name__, "Syntax")
                panel.preview_file(image)
                await pilot.pause()
                self.assertIn("Open externally", str(panel.query_one("#file-preview Static").render()))
                with patch("claude_api_chat.workspace_views.open_external") as open_file:
                    await pilot.click("#reveal-file")
                    open_file.assert_called_once_with(image.resolve(), reveal=True)
                app.action_quit()

    async def test_background_follow_up_creates_visible_reply(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.pause()
            process = SimpleNamespace(poll=lambda: None)
            app.state.process = process
            app.current_process_has_results = True
            app.receive_event(process, {"type": "task_started", "task_id": "build-1",
                                        "description": "Build app", "task_type": "shell"})
            app.receive_event(process, {"type": "task_updated", "task_id": "build-1",
                                        "patch": {"status": "completed"}})
            self.assertEqual(str(app.query_one("#tasks-switch").label), "Tasks: 0 · Agents: 0")
            app.receive_event(process, {"type": "stream_event", "event": {
                "delta": {"type": "text_delta", "text": "Build finished."}}})
            self.assertTrue(app.busy)
            app.receive_event(process, {"type": "result", "result": "Build finished.",
                                        "is_error": False})
            self.assertFalse(app.busy)
            self.assertEqual(app.last_response, "Build finished.")
            app.state.process = None

    async def test_wide_conversation_uses_readable_column(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(160, 42)) as pilot:
            message = app.add_message(
                "assistant", "A response with a table.\n\n| Phone | Result |\n| --- | --- |\n| "
                "Build des stores 1.3 sur iPhone ou Android, la vidéo se fabrique | "
                + "A long explanation that must wrap within its column. " * 4 + " |")
            await pilot.pause()
            self.assertLessEqual(message.region.width, 132)
            self.assertGreater(message.region.x, 0)
            table = app.query_one("MarkdownTableContent")
            cells = list(table.query("MarkdownTableCellContents"))
            self.assertGreater(cells[2].region.width, 40)
            self.assertLess(table.region.height, 10)
            self.assertEqual(app.query_one("#composer-row").region.height, 3)  # One line until it grows.
            app.action_quit()

    async def test_conversation_follows_bottom_until_reader_scrolls_up(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(80, 22)) as pilot:
            area = app.query_one("#conversation", ConversationScroll)
            for index in range(20):
                app.add_message("assistant", f"Message {index}\n\n" + "A long line of text. " * 6)
            await pilot.pause()
            self.assertGreater(area.max_scroll_y, 0)
            self.assertTrue(area.is_vertical_scroll_end)
            area.scroll_page_up(animate=False)
            await pilot.pause()
            self.assertFalse(area.follow_tail)
            position = area.scroll_y
            app.add_message("assistant", "A new answer while reading older messages.")
            await pilot.pause()
            self.assertEqual(area.scroll_y, position)
            area.scroll_end(animate=False)
            await pilot.pause()
            self.assertTrue(area.follow_tail)
            reply = app.add_message("assistant", "Beginning of a streamed answer.")
            await pilot.pause()
            reply.update("Beginning of a streamed answer.\n\n" + "More output. " * 120)
            app.scroll_if_following()
            await pilot.pause()
            for _ in range(20):
                if area.is_vertical_scroll_end:
                    break
                await pilot.pause(0.1)
            self.assertTrue(area.is_vertical_scroll_end)
            composer = app.query_one("#composer", Composer)
            composer.insert("\n".join(f"Prompt line {index}" for index in range(20)))
            await pilot.pause()
            self.assertEqual(composer.scroll_y, composer.max_scroll_y)
            area.scroll_page_up(animate=False)
            await pilot.pause()
            self.assertFalse(area.follow_tail)
            app.command("/new")
            await pilot.pause()
            self.assertTrue(area.follow_tail)
            app.action_quit()

    async def test_session_picker_keeps_long_sessions_on_one_line(self):
        long_cwd = "/Users/example/code/project/.claude/worktrees/duplicate-color-characteristics-32a25e"
        session = SDKSessionInfo(session_id="long-session", summary="A long session title " * 8,
                                 last_modified=0, cwd=long_cwd, git_branch="feature/long-name")
        app = ClaudeChatApp(args())
        with patch("claude_api_chat.tui.list_sessions", return_value=[session]):
            async with app.run_test(size=(90, 28)) as pilot:
                app.show_sessions()
                await pilot.pause()
                table = app.screen.query_one("#session-list")
                self.assertEqual(table.row_count, 1)
                self.assertLessEqual(table.virtual_size.width, table.size.width)
                cells = table.get_row("long-session")
                self.assertNotIn(long_cwd, " ".join(str(cell) for cell in cells))
                preview = str(app.screen.query_one("#session-preview").render())
                self.assertIn("project", preview)
                self.assertIn("32a25e", preview)
                app.action_quit()

    async def test_typing_menu_opens_popup_and_worktree_scope_filters(self):
        with tempfile.TemporaryDirectory() as root:
            project = Path(root) / "project"
            worktree = Path(root) / "branch"
            project.mkdir()
            worktree.mkdir()
            (worktree / ".git").write_text("gitdir: elsewhere", encoding="utf-8")
            sessions = [SDKSessionInfo(session_id="main", summary="Main", last_modified=0,
                                       cwd=str(project)),
                        SDKSessionInfo(session_id="branch", summary="Branch", last_modified=0,
                                       cwd=str(worktree))]
            app = ClaudeChatApp(args(cwd=str(project)))
            with patch("claude_api_chat.tui.list_sessions", return_value=sessions):
                async with app.run_test(size=(90, 28)) as pilot:
                    app.query_one("#composer").insert("/menu")
                    await pilot.press("enter")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, ActionHub)
                    app.screen.query_one("#action-search").value = "Sessions · Worktrees"
                    await pilot.pause()
                    self.assertEqual(app.screen.matches[0][0], "sessions-worktrees")
                    await pilot.press("enter")
                    await pilot.pause()
                    self.assertEqual(app.screen.scope, "worktrees")
                    self.assertEqual([session.session_id for session in app.screen.sessions], ["branch"])
                    app.action_quit()

    async def test_action_hub_search_and_fork_selected_session(self):
        with tempfile.TemporaryDirectory() as root:
            source = SDKSessionInfo(session_id="source-id", summary="Build feature",
                                    last_modified=0, cwd=root, git_branch="main")
            app = ClaudeChatApp(args(cwd=root))
            with patch("claude_api_chat.tui.list_sessions", return_value=[source]), \
                 patch("claude_api_chat.tui.get_session_info", return_value=source), \
                 patch("claude_api_chat.tui.fork_session", return_value=SimpleNamespace(session_id="fork-id")) as fork, \
                 patch.object(app, "open_session") as open_session:
                async with app.run_test(size=(90, 28)) as pilot:
                    app.action_command_menu()
                    await pilot.pause()
                    app.screen.query_one("#action-search").value = "Fork another"
                    await pilot.pause()
                    self.assertEqual(len(app.screen.matches), 1)
                    await pilot.press("enter")
                    await pilot.pause()
                    self.assertEqual(app.screen.purpose, "fork")
                    await pilot.press("enter")
                    await pilot.pause()
                    fork.assert_called_once_with("source-id", directory=root)
                    open_session.assert_called_once_with("fork-id")
                    app.action_quit()

    async def test_session_details_keyboard_and_metadata_actions(self):
        source = SDKSessionInfo(session_id="source-id", summary="Build feature",
                                last_modified=0, cwd="/tmp", git_branch="main", tag="active")
        app = ClaudeChatApp(args())
        with patch("claude_api_chat.tui.get_session_info", return_value=source), \
             patch("claude_api_chat.tui.rename_session") as rename, \
             patch("claude_api_chat.tui.tag_session") as tag, \
             patch("claude_api_chat.tui.fork_session", return_value=SimpleNamespace(session_id="fork-id")) as fork, \
             patch.object(app, "open_session") as open_session:
            async with app.run_test(size=(90, 28)) as pilot:
                app.state.session_id = "source-id"
                app.action_chosen("session-current")
                await pilot.pause()
                self.assertIsInstance(app.screen, SessionDetails)
                self.assertIn("Tag: active", str(app.screen.query_one("#details-text").render()))
                await pilot.press("right", "enter")
                await pilot.pause()
                fork.assert_called_once_with("source-id", directory="/tmp")
                open_session.assert_called_once_with("fork-id")
                app.save_session_metadata("rename", "Useful title")
                app.save_session_metadata("tag", "important")
                rename.assert_called_once_with("source-id", "Useful title", directory="/tmp")
                tag.assert_called_once_with("source-id", "important", directory="/tmp")
                app.action_quit()

    async def test_session_picker_and_approval_work_with_keyboard(self):
        app = ClaudeChatApp(args())
        sessions = [SimpleNamespace(cwd="/tmp/example", last_modified=0, git_branch="",
                                    summary=f"Session {index}", session_id=f"session-{index}")
                    for index in range(3)]
        with patch("claude_api_chat.tui.list_sessions", return_value=sessions):
            async with app.run_test(size=(90, 28)) as pilot:
                app.action_sessions()
                await pilot.pause()
                await pilot.press("down", "enter")
                await pilot.pause()
                self.assertEqual(app.state.session_id, "session-1")
                decisions = []
                app.push_screen(ApprovalScreen("Bash", {"command": "pwd"}), decisions.append)
                await pilot.pause()
                self.assertEqual(app.screen.focused.id, "allow")
                await pilot.press("right", "enter")
                await pilot.pause()
                self.assertEqual(decisions, ["always"])
                app.action_quit()

    async def test_command_catalog_is_keyboard_accessible_before_first_prompt(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(90, 28)) as pilot:
            await pilot.pause()
            process = object()
            app.state.process = process
            commands = [{"name": f"project-command-{index:03}",
                         "description": f"Description for command {index}"}
                        for index in range(160)]
            app.receive_event(process, {"type": "command_catalog", "commands": commands})
            app.state.process = None
            await pilot.press("ctrl+k")
            await pilot.pause()
            self.assertIsInstance(app.screen, ActionHub)
            await pilot.press("escape")
            await pilot.pause()
            app.action_slash_commands()
            await pilot.pause()
            self.assertTrue(app.slash_visible)
            self.assertEqual(len(app.slash_matches), len(app.COMMAND_HELP) +
                             len(app.CLAUDE_HELP) - len(set(app.COMMAND_HELP) & set(app.CLAUDE_HELP)) + 160)
            self.assertIn("Description for command 159", app.sdk_descriptions["/project-command-159"])
            app.query_one("#composer").load_text("/project")
            await pilot.pause()
            self.assertEqual(len(app.slash_matches), 160)
            await pilot.press("up", "enter")
            await pilot.pause()
            self.assertEqual(app.query_one("#composer").text, "/project-command-159 ")
            self.assertFalse(app.slash_visible)
            self.assertTrue(app.command("/menu"))
            await pilot.pause()
            self.assertIsInstance(app.screen, ActionHub)
            await pilot.press("escape")
            await pilot.pause()
            app.query_one("#composer").clear()
            await pilot.press("tab")
            self.assertEqual(app.focused.id, "commands")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, ActionHub)
            app.action_quit()

    async def test_send_button_and_ctrl_c_quit(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(90, 28)) as pilot:
            await pilot.pause()
            composer = app.query_one("#composer")
            composer.insert("/cost")
            await pilot.pause()
            self.assertTrue(await pilot.click("#send"))
            await pilot.pause()
            self.assertEqual(composer.text, "")
            self.assertEqual(app.prompt_history, ["/cost"])
            await pilot.press("ctrl+c")
            await pilot.pause()
            self.assertFalse(app.is_running)

    async def test_slash_menu_keyboard_mouse_and_passthrough(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(90, 28)) as pilot:
            await pilot.pause()
            composer = app.query_one("#composer")
            composer.insert("/")
            await pilot.pause()
            self.assertTrue(app.slash_visible)
            self.assertGreater(len(app.slash_matches), 5)
            self.assertIn(app.slash_matches[0], app.COMMAND_HELP)
            self.assertFalse(any(command.startswith("/_") for command in app.slash_matches))
            await pilot.press("down", "tab")
            await pilot.pause()
            self.assertFalse(app.slash_visible)
            self.assertTrue(composer.text.startswith("/"))
            composer.load_text("/co")
            await pilot.pause()
            self.assertIn("/cost", app.slash_matches)
            menu = app.query_one("#slash-menu")
            self.assertTrue(await pilot.click(menu, offset=(5, 1)))
            await pilot.pause()
            self.assertEqual(composer.text, "/context ")
            self.assertFalse(app.slash_visible)

            class InitializedProcess:
                pass

            initialized = InitializedProcess()
            app.state.process = initialized
            app.receive_event(initialized, {"type": "system", "slash_commands": ["compact", "my-command"],
                                            "terminal_slash_commands": ["doctor"]})
            composer.load_text("/my")
            await pilot.pause()
            self.assertEqual(app.slash_matches, ["/my-command"])

            class FakeProcess:
                def __init__(self):
                    self.stdin = io.StringIO()
                def poll(self):
                    return None

            fake = FakeProcess()
            app.state.process = fake
            composer.load_text("/a-project-command argument")
            app.action_send()
            self.assertEqual(json.loads(fake.stdin.getvalue())["message"]["content"],
                             "/a-project-command argument")
            app.state.process = None
            app.action_quit()

    async def test_multiline_submit_and_clipboard(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(90, 28)) as pilot:
            await pilot.pause()
            composer = app.query_one("#composer")
            self.assertIn("Message Claude", composer.placeholder)
            composer.insert("line 1")
            await pilot.press("shift+enter")
            composer.insert("line 2")
            self.assertEqual(composer.text, "line 1\nline 2")
            composer.clear()
            composer.insert("/cost")
            await pilot.press("enter")
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(composer.text, "")
            with patch("claude_api_chat.tui.shutil.which", return_value=None):
                app.copy_selected("selected text")
            self.assertEqual(app.clipboard, "selected text")
            composer.clear()
            composer.insert("hello world")
            await pilot.press("shift+left", "shift+left", "shift+left")
            self.assertEqual(composer.selected_text, "rld")
            await pilot.press("alt+c")
            self.assertEqual(app.clipboard, "rld")
            await pilot.press("ctrl+shift+a", "f8")
            self.assertEqual(app.clipboard, "hello world")
            app.action_quit()

    async def test_balance_link_opens_console_billing(self):
        app = ClaudeChatApp(args())
        with patch.object(app, "open_url") as open_url:
            async with app.run_test(size=(100, 28)) as pilot:
                await pilot.pause()
                await pilot.click("#billing-status")
                await pilot.click(".billing-note Link")
                self.assertEqual(open_url.call_count, 2)
                open_url.assert_called_with(auth.BILLING_URL)
                app.action_quit()

    async def test_prompt_history_keeps_draft(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(90, 28)) as pilot:
            await pilot.pause()
            composer = app.query_one("#composer")
            composer.insert("/cost")
            await pilot.press("enter")
            await pilot.press("enter")
            await pilot.pause()
            composer.insert("draft")
            await pilot.press("up")
            await pilot.pause()
            self.assertEqual(composer.text, "/cost")
            await pilot.press("down")
            await pilot.pause()
            self.assertEqual(composer.text, "draft")
            app.action_quit()

    async def test_worker_permission_roundtrip_without_api(self):
        events = []
        clients = []

        class FakeClient:
            def __init__(self, options):
                self.options = options
                clients.append(self)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def get_server_info(self):
                return {"commands": [{"name": "project-test", "description": "A project command"}]}

            async def query(self, prompt):
                self.prompt = prompt

            async def receive_response(self):
                decision = await self.options.can_use_tool("Bash", {"command": "pwd"}, None)
                self.asserted_decision = decision.behavior
                self.permission_updates = decision.updated_permissions
                yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                                    is_error=False, num_turns=1, session_id="s1",
                                    result="ok", total_cost_usd=0.01)

        request = '{"message":{"content":"hello"}}\n'
        approval = '{"type":"permission_response","request_id":1,"allow":true,"always_tool":"Bash"}\n'
        with patch.object(agent_worker, "ClaudeSDKClient", FakeClient), \
             patch.object(agent_worker, "emit", events.append), \
             patch.object(sys, "stdin", io.StringIO(request + approval)):
            await agent_worker.run(args(cwd=str(Path.cwd()), resume=None,
                                        permission_mode="manual"))
        self.assertEqual(clients[0].prompt, "hello")
        self.assertEqual(clients[0].options.permission_mode, "default")
        self.assertEqual(clients[0].asserted_decision, "allow")
        self.assertEqual(clients[0].permission_updates[0].to_dict(), {
            "type": "addRules", "destination": "localSettings", "behavior": "allow",
            "rules": [{"toolName": "Bash"}],
        })
        self.assertEqual(events[0]["type"], "command_catalog")
        self.assertEqual(events[0]["commands"][0]["description"], "A project command")
        self.assertEqual(events[1]["type"], "permission_request")
        self.assertEqual(events[2]["total_cost_usd"], 0.01)

    async def test_denial_with_instructions_reaches_claude(self):
        decisions = []

        class FakeClient:
            def __init__(self, options):
                self.options = options

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def get_server_info(self):
                return {}

            async def query(self, prompt):
                pass

            async def receive_response(self):
                decisions.append(await self.options.can_use_tool("Bash", {"command": "rm x"}, None))
                yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                                    is_error=False, num_turns=1, session_id="s1", result="ok")

        lines = '{"message":{"content":"go"}}\n' + json.dumps(
            {"type": "permission_response", "request_id": 1, "allow": False,
             "message": "use make clean"}) + "\n"
        with patch.object(agent_worker, "ClaudeSDKClient", FakeClient), \
             patch.object(agent_worker, "emit"), \
             patch.object(sys, "stdin", io.StringIO(lines)):
            await agent_worker.run(args(cwd=str(Path.cwd()), resume=None, permission_mode="manual"))
        self.assertEqual(decisions[0].behavior, "deny")
        self.assertIn("use make clean", decisions[0].message)

    async def test_expected_sdk_permission_advisory_is_not_shown_at_startup(self):
        class FakeClient:
            def __init__(self, options):
                self.options = options

            async def __aenter__(self):
                warnings.warn("pre-approved presentation tools", CanUseToolShadowedWarning)
                return self

            async def __aexit__(self, *_):
                pass

            async def get_server_info(self):
                return {"commands": []}

        with warnings.catch_warnings(record=True) as caught, \
             patch.object(agent_worker, "ClaudeSDKClient", FakeClient), \
             patch.object(agent_worker, "emit"), \
             patch.object(sys, "stdin", io.StringIO("")):
            warnings.simplefilter("always", CanUseToolShadowedWarning)
            await agent_worker.run(args(cwd=str(Path.cwd()), resume=None,
                                        permission_mode="manual"))
        self.assertFalse(any(isinstance(item.message, CanUseToolShadowedWarning)
                             for item in caught))

    async def test_worker_receives_background_task_updates_after_result(self):
        events = []
        released = threading.Event()

        class Input:
            def __init__(self):
                self.first = True

            def readline(self):
                if self.first:
                    self.first = False
                    return '{"message":{"content":"start work"}}\n'
                released.wait(2)
                return ""

        class FakeClient:
            def __init__(self, options):
                self.options = options

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def get_server_info(self):
                return {}

            async def query(self, prompt):
                self.prompt = prompt

            async def receive_messages(self):
                yield TaskStartedMessage(subtype="task_started", data={}, task_id="agent-1",
                                         description="Review changes", uuid="u1", session_id="s1",
                                         task_type="subagent")
                yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                                    is_error=False, num_turns=1, session_id="s1",
                                    result="working", total_cost_usd=0.01)
                await asyncio.sleep(0.01)
                yield TaskUpdatedMessage(subtype="task_updated", data={}, task_id="agent-1",
                                         patch={"status": "completed"}, status="completed")
                released.set()

        with patch.object(agent_worker, "ClaudeSDKClient", FakeClient), \
             patch.object(agent_worker, "emit", events.append), \
             patch.object(sys, "stdin", Input()):
            await agent_worker.run(args(cwd=str(Path.cwd()), resume=None,
                                        permission_mode="manual"))
        self.assertEqual([event["type"] for event in events],
                         ["command_catalog", "task_started", "result", "task_updated"])

    async def test_worker_starts_in_bypass_mode(self):
        clients = []

        class FakeClient:
            def __init__(self, options):
                clients.append(self)
                self.options = options

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def get_server_info(self):
                return {}

        with patch.object(agent_worker, "ClaudeSDKClient", FakeClient), \
             patch.object(agent_worker, "emit"), \
             patch.object(sys, "stdin", io.StringIO("")):
            await agent_worker.run(args(cwd=str(Path.cwd()), resume=None,
                                        permission_mode="bypassPermissions"))
        self.assertEqual(clients[0].options.permission_mode, "bypassPermissions")

    async def test_permission_dialog_sends_choice(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(90, 28)) as pilot:
            await pilot.pause()
            process = SimpleNamespace(stdin=io.StringIO(), poll=lambda: None)
            app.state.process = process
            app.receive_event(process, {"type": "permission_request", "request_id": 7,
                                        "tool": "Bash", "input": {"command": "pwd"}})
            await pilot.pause()
            try:
                self.assertIn("pwd", str(app.screen.query_one("#approval-detail").render()))
                await pilot.click("#allow")
                await pilot.pause()
                self.assertEqual(json.loads(process.stdin.getvalue())["allow"], True)
            finally:
                app.state.process = None
            app.action_quit()

    async def test_always_allow_and_visible_bypass_mode(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(90, 28)) as pilot:
            await pilot.pause()
            process = SimpleNamespace(stdin=io.StringIO(), poll=lambda: None)
            app.state.process = process
            app.receive_event(process, {"type": "permission_request", "request_id": 9,
                                        "tool": "Bash", "input": {"command": "pwd"}})
            await pilot.pause()
            await pilot.click("#always")
            await pilot.pause()
            response = json.loads(process.stdin.getvalue())
            self.assertTrue(response["allow"])
            self.assertEqual(response["always_tool"], "Bash")
            app.state.process = None
            await pilot.click("#mode-switch")
            await pilot.pause()
            self.assertEqual(app.screen.__class__.__name__, "ModePicker")
            await pilot.press("end", "enter")
            await pilot.pause()
            self.assertEqual(app.state.permission_mode, "bypassPermissions")
            self.assertIn("bypassPermissions", str(app.query_one("#mode-switch").label))
            app.action_quit()

    async def test_question_dialog_sends_answer(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(90, 28)) as pilot:
            await pilot.pause()
            process = SimpleNamespace(stdin=io.StringIO(), poll=lambda: None)
            app.state.process = process
            app.receive_event(process, {"type": "permission_request", "request_id": 8,
                "tool": "AskUserQuestion", "input": {"questions": [{
                    "question": "Which format?", "options": [
                        {"label": "Short", "description": "Brief"},
                        {"label": "Detailed", "description": "Complete"}]}]}})
            await pilot.pause()
            try:
                app.screen.query_one("#answer").value = "2"
                await pilot.click("#answer-button")
                await pilot.pause()
                response = json.loads(process.stdin.getvalue())
                self.assertTrue(response["allow"])
                self.assertEqual(response["answers"], {"Which format?": "Detailed"})
            finally:
                app.state.process = None
            app.action_quit()

    async def test_two_turns_and_incremental_cost(self):
        with tempfile.TemporaryDirectory() as root:
            worker = Path(root) / "fake_worker.py"
            worker.write_text('''import json, sys
prompts = (line for line in sys.stdin if json.loads(line).get("type") == "user")
for number, line in enumerate(prompts, 1):
    print(json.dumps({"type": "system", "session_id": "11111111-1111-1111-1111-111111111111"}), flush=True)
    print(json.dumps({"type": "stream_event", "event": {"delta": {
        "type": "text_delta", "text": f"**Response {number}**"}}}), flush=True)
    print(json.dumps({"type": "result", "session_id": "11111111-1111-1111-1111-111111111111",
        "result": f"Response {number}", "total_cost_usd": number * 0.0125}), flush=True)
''', encoding="utf-8")
            app = ClaudeChatApp(args(cwd=root, starting_balance_usd=5.0))
            with patch.object(core, "worker_command", return_value=[sys.executable, str(worker)]):
                async with app.run_test(size=(90, 28)) as pilot:
                    await pilot.pause()
                    for number in range(2):
                        app.query_one("#composer").insert(f"Question {number}")
                        await pilot.press("enter")
                        for _ in range(100):
                            await asyncio.sleep(0.02)
                            if not app.busy:
                                break
                        self.assertFalse(app.busy)
                    self.assertAlmostEqual(app.tool_spend, 0.025)
                    self.assertEqual(len(app.query(".assistant-message")), 2)
                    app.action_quit()

    async def test_mouse_selection_copies_conversation_text(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(90, 28)) as pilot:
            await pilot.pause()
            message = app.add_message("assistant", "Easy selection")
            await pilot.pause()
            with patch("claude_api_chat.tui.shutil.which", return_value=None):
                await pilot.mouse_down(message, offset=(2, 0))
                await pilot._post_mouse_events([events.MouseMove], message, offset=(10, 0))
                await pilot.mouse_up(message, offset=(10, 0))
                await pilot.pause()
            self.assertIn(app.clipboard, "Easy selection")
            self.assertGreaterEqual(len(app.clipboard), 5)
            app.action_quit()

    async def test_slash_selection_inserts_commands_and_values_without_running_them(self):
        app = ClaudeChatApp(args())
        ran = []
        original = app.command
        app.command = lambda prompt: (ran.append(prompt), original(prompt))[1]
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            composer = app.query_one("#composer")
            await pilot.press("/", "h", "e", "l", "enter")
            await pilot.pause()
            self.assertEqual(composer.text, "/help ")
            self.assertEqual(ran, [])
            self.assertNotIsInstance(app.screen, ActionHub)
            composer.clear()
            await pilot.press("/", "m", "o", "d", "e", "l", "tab")
            await pilot.pause()
            self.assertEqual(composer.text, "/model ")
            self.assertTrue(app.slash_visible)
            self.assertIn("/model sonnet", app.slash_matches)
            composer.load_text("/model so")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(composer.text, "/model sonnet")
            self.assertFalse(app.slash_visible)
            self.assertEqual(ran, [])
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(ran, ["/model sonnet"])
            self.assertEqual(app.state.model, "sonnet")
            composer.load_text("/effort ")
            await pilot.pause()
            self.assertIn("/effort xhigh", app.slash_matches)
            composer.load_text("/cost")
            await pilot.pause()
            await pilot.press("enter")  # Fully typed: nothing to complete, so it runs.
            await pilot.pause()
            self.assertEqual(ran[-1], "/cost")
            app.action_quit()

    async def test_status_bar_pickers_show_and_change_real_model_and_effort(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(160, 30)) as pilot:
            await pilot.pause()
            process = object()
            app.state.process = process
            app.receive_event(process, {"type": "command_catalog", "commands": [], "models": [
                {"value": "default", "resolvedModel": "claude-opus-5-5", "displayName": "Default (recommended)",
                 "description": "Use the default model", "supportedEffortLevels": ["low", "high", "max"]},
                {"value": "sonnet", "resolvedModel": "claude-sonnet-5-5", "displayName": "Sonnet",
                 "description": "Sonnet 5.5 · Efficient"}]})
            app.state.process = None
            self.assertEqual(json.loads(core.MODEL_CACHE.read_text())["models"][1]["value"], "sonnet")
            self.assertEqual(str(app.query_one("#model-switch").label), "Model: Opus 5.5 (default) ▾")
            self.assertEqual(str(app.query_one("#effort-switch").label), "Effort: high (default) ▾")
            await pilot.click("#model-switch")
            await pilot.pause()
            self.assertIsInstance(app.screen, ChoicePicker)
            self.assertEqual([value for value, _, _ in app.screen.choices][:2], ["default", "sonnet"])
            await pilot.press("down", "enter")
            await pilot.pause()
            self.assertEqual(app.state.model, "sonnet")
            self.assertEqual(str(app.query_one("#model-switch").label), "Model: Sonnet 5.5 ▾")
            app.state.model = None
            app.update_status()
            await pilot.click("#effort-switch")
            await pilot.pause()
            self.assertEqual([value for value, _, _ in app.screen.choices],
                             ["default", "low", "high", "max"])
            await pilot.press("end", "enter")
            await pilot.pause()
            self.assertEqual(app.state.effort, "max")
            self.assertEqual(str(app.query_one("#effort-switch").label), "Effort: max ▾")
            worker = object()
            app.state.process = worker
            app.receive_event(worker, {"type": "system", "model": "claude-fable-5-2"})
            self.assertIn("Fable 5.2", str(app.query_one("#model-switch").label))
            app.state.process = None
            app.action_quit()

    async def test_settings_changed_during_a_response_apply_after_it(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            worker = FakeWorker()
            app.state.process = worker
            app.busy = True
            app.current_reply = app.add_message("assistant", " ")
            app.command("/effort low")
            self.assertIs(app.state.process, worker)
            self.assertTrue(app.restart_after_turn)
            app.receive_event(worker, {"type": "result", "result": "done", "total_cost_usd": 0.01})
            self.assertIsNone(app.state.process)
            self.assertTrue(worker.stopped)
            self.assertEqual(app.state.effort, "low")
            app.action_quit()

    async def test_working_session_continues_in_background_while_another_is_open(self):
        with tempfile.TemporaryDirectory() as root, patch.object(core, "SESSION_MODES", Path(root)):
            first, second = str(uuid.uuid4()), str(uuid.uuid4())
            app = ClaudeChatApp(args(cwd=root))
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                worker = FakeWorker()
                app.state.process = worker
                app.state.session_id = first
                app.previous_process_total = 0.0  # Cost recorded when the process started.
                app.busy = True
                app.current_reply = app.add_message("assistant", " ")
                app.open_session(second)
                self.assertFalse(worker.stopped)
                self.assertEqual(app.state.session_id, second)
                self.assertFalse(app.busy)
                self.assertEqual(app.working_session_ids(), {first})
                self.assertIn("▶ 1", str(app.query_one("#status").render()))
                self.assertIn("1 other session(s) working", app.query_one("#status").tooltip)
                app.receive_event(worker, {"type": "stream_event", "event": {
                    "delta": {"type": "text_delta", "text": "hidden"}}})
                self.assertEqual(app.reply_text, "")
                app.receive_event(worker, {"type": "permission_request", "request_id": 4,
                                           "tool": "Bash", "input": {"command": "pwd"}})
                await pilot.pause()
                self.assertIsInstance(app.screen, ApprovalScreen)
                self.assertIn("Background session", app.screen.context)
                await pilot.click("#allow")
                await pilot.pause()
                self.assertEqual(json.loads(worker.stdin.getvalue())["request_id"], 4)
                app.open_session(first)
                self.assertIs(app.state.process, worker)
                self.assertTrue(app.busy)
                self.assertEqual(app.background_runs, [])
                app.receive_event(worker, {"type": "stream_event", "event": {
                    "delta": {"type": "text_delta", "text": "visible"}}})
                self.assertEqual(app.reply_text, "visible")
                app.command("/new")
                self.assertEqual(len(app.background_runs), 1)
                self.assertIn(str(app.state.cwd), str(app.query(".tool").last().render()))
                app.receive_event(worker, {"type": "result", "result": "done",
                                           "total_cost_usd": 0.02})
                self.assertEqual(app.background_runs, [])
                self.assertTrue(worker.stopped)
                self.assertAlmostEqual(app.tool_spend, 0.02)
                app.action_quit()

    async def test_quit_asks_again_while_background_sessions_work(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            worker = FakeWorker()
            app.state.process = worker
            app.busy = True
            app.command("/new")
            app.action_quit()
            self.assertTrue(app.is_running)
            self.assertFalse(worker.stopped)
            app.action_quit()
            self.assertTrue(worker.stopped)

    async def test_dropped_and_pasted_images_are_sent_as_content_blocks(self):
        with tempfile.TemporaryDirectory() as root:
            image = Path(root) / "My Screen.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            self.assertEqual(pasted_image_paths(shlex.quote(str(image))), [image.resolve()])
            if os.name != "nt":  # Backslash escapes are a POSIX terminal convention.
                self.assertEqual(pasted_image_paths(str(image).replace(" ", "\\ ") + " "),
                                 [image.resolve()])
            self.assertEqual(pasted_image_paths(image.resolve().as_uri()), [image.resolve()])
            self.assertEqual(pasted_image_paths("hello world"), [])
            app = ClaudeChatApp(args(cwd=root))
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                composer = app.query_one("#composer")
                composer.insert("Look at")
                composer.post_message(events.Paste(shlex.quote(str(image))))
                await pilot.pause()
                self.assertEqual(composer.text, "Look at [Image #1] ")
                composer.insert("please")
                worker = FakeWorker()
                app.state.process = worker
                app.action_send()
                content = json.loads(worker.stdin.getvalue())["message"]["content"]
                self.assertEqual(content[0]["type"], "image")
                self.assertEqual(content[0]["source"]["media_type"], "image/png")
                self.assertEqual(content[1], {"type": "text", "text": "Look at [Image #1] please"})
                self.assertEqual(app.attachments, {})
                app.state.process = None
                app.busy = False
                app.action_quit()

    async def test_prompts_can_be_sent_or_queued_while_claude_works(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            worker = FakeWorker()
            app.state.process = worker
            composer = app.query_one("#composer")
            composer.insert("first task")
            await pilot.press("enter")
            self.assertTrue(app.busy)
            self.assertEqual(str(app.query_one("#send").label), "Send now")
            self.assertTrue(app.query_one("#queue").display)
            self.assertIn("Ctrl+T", str(app.query_one("#hint").render()))
            composer.insert("also check the tests")
            await pilot.press("enter")
            sent = [json.loads(line)["message"]["content"] for line in worker.stdin.getvalue().splitlines()]
            self.assertEqual(sent, ["first task", "also check the tests"])
            self.assertIn("You · sent while Claude works",
                          [str(label.render()) for label in app.query(".user-label")])
            composer.insert("then write the changelog")
            await pilot.press("ctrl+t")
            self.assertEqual(len(worker.stdin.getvalue().splitlines()), 2)
            self.assertEqual(str(app.query_one("#queue").label), "Queue 1")
            app.receive_event(worker, {"type": "stream_event", "event": {"type": "message_start"}})
            app.receive_event(worker, {"type": "stream_event", "event": {
                "delta": {"type": "text_delta", "text": "Both done."}}})
            app.receive_event(worker, {"type": "result", "result": "Both done.", "total_cost_usd": 0.01})
            await pilot.pause()
            self.assertTrue(app.busy)  # The queued prompt went out as the next turn.
            self.assertEqual(json.loads(worker.stdin.getvalue().splitlines()[-1])["message"]["content"],
                             "then write the changelog")
            self.assertEqual(app.queued_prompts, [])
            app.receive_event(worker, {"type": "result", "result": "Written.", "total_cost_usd": 0.02})
            self.assertFalse(app.busy)
            self.assertFalse(app.query_one("#queue").display)
            app.state.process = None
            app.action_quit()

    async def test_message_sent_as_a_turn_ends_is_answered_in_a_follow_up(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            worker = FakeWorker()
            app.state.process = worker
            app.current_process_has_results = True
            app.query_one("#composer").insert("start")
            app.action_send()
            app.receive_event(worker, {"type": "stream_event", "event": {
                "delta": {"type": "text_delta", "text": "Finished."}}})
            app.query_one("#composer").insert("one more thing")
            app.action_send()
            placeholder = app.current_reply
            app.receive_event(worker, {"type": "result", "result": "Finished.", "total_cost_usd": 0.01})
            self.assertFalse(app.busy)
            self.assertIn("answers this message next", placeholder.source)
            app.receive_event(worker, {"type": "stream_event", "event": {
                "delta": {"type": "text_delta", "text": "Here is the extra thing."}}})
            self.assertTrue(app.busy)
            self.assertIsNot(app.current_reply, placeholder)
            app.receive_event(worker, {"type": "result", "result": "Here is the extra thing.",
                                       "total_cost_usd": 0.02})
            self.assertFalse(app.busy)
            app.state.process = None
            app.action_quit()

    async def test_ctrl_c_interrupts_cleanly_and_keeps_the_process(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            worker = FakeWorker()
            app.state.process = worker
            composer = app.query_one("#composer")
            composer.insert("long job")
            app.action_send()
            composer.insert("queued idea")
            app.action_queue()
            await pilot.press("ctrl+c")
            self.assertEqual(json.loads(worker.stdin.getvalue().splitlines()[-1]), {"type": "interrupt"})
            self.assertFalse(worker.stopped)
            self.assertEqual(composer.text, "queued idea")
            self.assertEqual(app.queued_prompts, [])
            app.receive_event(worker, {"type": "result", "result": "", "is_error": True,
                                       "total_cost_usd": 0.01})
            self.assertFalse(app.busy)
            self.assertIs(app.state.process, worker)
            self.assertIn("Interrupted", str(app.query(".tool").last().render()))
            self.assertFalse(any("Claude error" in str(note.render()) for note in app.query(".cost")))
            composer.clear()
            composer.insert("again")
            app.action_send()
            await pilot.press("ctrl+c", "ctrl+c")  # A second press force-stops it.
            self.assertTrue(worker.stopped)
            self.assertFalse(app.busy)
            self.assertIsNone(app.state.process)
            app.action_quit()

    async def test_permission_mode_and_model_change_live_during_a_response(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            worker = FakeWorker()
            app.state.process = worker
            app.busy = True
            app.current_reply = app.add_message("assistant", " ")
            app.set_permission_mode("acceptEdits")
            app.command("/model sonnet")
            requests = [json.loads(line) for line in worker.stdin.getvalue().splitlines()]
            self.assertEqual(requests, [{"type": "set_permission_mode", "mode": "acceptEdits"},
                                        {"type": "set_model", "model": "sonnet"}])
            self.assertIs(app.state.process, worker)
            self.assertFalse(app.restart_after_turn)
            self.assertIn("acceptEdits", str(app.query_one("#mode-switch").label))
            app.receive_event(worker, {"type": "control_error", "request": "set_model",
                                       "error": "unknown model"})
            self.assertIn("unknown model", str(app.query(".cost").last().render()))
            app.state.process = None
            app.busy = False
            app.action_quit()

    async def test_reply_text_tools_and_thinking_appear_in_the_order_they_happen(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "app.py").write_text("print(1)\n")
            app = ClaudeChatApp(args(cwd=root))
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                worker = FakeWorker()
                app.state.process = worker
                app.query_one("#composer").insert("fix it")
                app.action_send()
                await pilot.pause(0.3)
                self.assertIn("Working", str(app.query_one("#activity").render()))
                app.receive_event(worker, {"type": "stream_event", "event": {
                    "delta": {"type": "thinking_delta", "thinking": "Look at app.py first."}}})
                app.receive_event(worker, {"type": "stream_event", "event": {
                    "delta": {"type": "text_delta", "text": "Let me check."}}})
                app.receive_event(worker, {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "app.py"}},
                    {"type": "tool_use", "id": "t2", "name": "TodoWrite", "input": {"todos": [
                        {"content": "Fix bug", "activeForm": "Fixing bug", "status": "in_progress"},
                        {"content": "Run tests", "status": "pending"}]}}]}})
                await pilot.pause(0.3)
                activity = str(app.query_one("#activity").render())
                self.assertIn("Running TodoWrite", activity)
                self.assertIn("◐ Fixing bug", activity)
                app.receive_event(worker, {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "1\tprint(1)", "line_count": 1}]}})
                app.receive_event(worker, {"type": "stream_event", "event": {
                    "delta": {"type": "text_delta", "text": "All fixed."}}})
                app.receive_event(worker, {"type": "result", "result": "All fixed.", "total_cost_usd": 0.01})
                await pilot.pause()
                area = app.query_one("#conversation")
                order = [type(child).__name__ if not isinstance(child, Markdown) else child.source
                         for child in area.children
                         if isinstance(child, (Markdown, ToolLine)) or "thinking" in child.classes]
                self.assertEqual(order[-5:], ["Collapsible", "Let me check.", "ToolLine", "ToolLine",
                                              "All fixed."])
                self.assertEqual(app.query_one(".thinking").title[:13], "✻ Thought for")
                read_line = app.query(ToolLine).first()
                self.assertEqual(str(read_line.render()).splitlines(),
                                 ["● Read(app.py)", "  ⎿  Read 1 line"])
                self.assertEqual(app.last_response, "Let me check.\n\nAll fixed.")
                self.assertEqual(len(app.query(".speaker.assistant-label")), 1)
                self.assertFalse(app.query_one("#activity").has_class("visible"))
                self.assertEqual(len([note for note in app.query(".cost")
                                      if "◈" in str(note.render())]), 1)
                await pilot.click(read_line)
                await pilot.pause()
                self.assertIsInstance(app.screen, FilePanel)
                app.state.process = None
                app.action_quit()

    async def test_esc_interrupts_a_response(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            worker = FakeWorker()
            app.state.process = worker
            app.query_one("#composer").insert("go")
            app.action_send()
            await pilot.press("escape")
            self.assertEqual(json.loads(worker.stdin.getvalue().splitlines()[-1]), {"type": "interrupt"})
            app.state.process = None
            app.busy = False
            app.action_quit()

    async def test_resumed_sessions_replay_text_and_tools_in_order(self):
        with tempfile.TemporaryDirectory() as root:
            session_id = str(uuid.uuid4())
            path = Path(root) / "project" / f"{session_id}.jsonl"
            path.parent.mkdir()
            rows = [
                {"type": "user", "message": {"content": "Ship it"}},
                {"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "Checking."}]}},
                {"type": "assistant", "message": {"id": "m1", "content": [
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "make test"}}]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "ok\n3 passed"}]}},
                {"type": "assistant", "message": {"id": "m2", "content": [{"type": "text", "text": "Shipped."}]}},
            ]
            path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
            with patch.object(core, "PROJECTS", Path(root)):
                items = history_items(session_id)
                self.assertEqual([item[0] for item in items], ["user", "assistant", "tool", "assistant"])
                self.assertEqual(result_summary(items[2][1], items[2][2]), "ok  … +1 lines")
                app = ClaudeChatApp(args(cwd=root))
                async with app.run_test(size=(100, 30)) as pilot:
                    await pilot.pause()
                    app.open_session(session_id)
                    await pilot.pause()
                    self.assertEqual(len(app.query(".speaker.assistant-label")), 1)
                    self.assertIn("Bash(make test)", str(app.query_one(ToolLine).render()))
                    app.action_quit()

    def test_tool_result_summaries_are_short(self):
        edit = {"name": "Edit", "input": {"old_string": "a", "new_string": "a\nb"}}
        self.assertEqual(result_summary(edit, {"content": "updated"}), "Updated · +2 −1 lines")
        self.assertEqual(result_summary({"name": "Bash"}, {"content": "boom\ntrace", "is_error": True}),
                         "boom")
        self.assertEqual(result_summary({"name": "Bash"}, {"content": ""}), "No output")

    async def test_claude_code_shortcuts_mode_cycle_shell_and_mentions(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "src").mkdir()
            (Path(root) / "src" / "calc.py").write_text("x = 1\n")
            (Path(root) / "README.md").write_text("hi\n")
            app = ClaudeChatApp(args(cwd=root))
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.pause()
                worker = FakeWorker()
                app.state.process = worker
                composer = app.query_one("#composer")
                await pilot.press("shift+tab")
                self.assertEqual(app.state.permission_mode, "acceptEdits")
                self.assertIn("accept edits on", str(app.query_one("#mode-hint").render()))
                await pilot.press("shift+tab", "shift+tab")
                self.assertEqual(app.state.permission_mode, "manual")
                self.assertEqual([json.loads(line)["mode"] for line in worker.stdin.getvalue().splitlines()],
                                 ["acceptEdits", "plan", "manual"])
                await pilot.press("f", "i", "x", "space", "@", "s", "r")
                await pilot.pause()
                self.assertEqual(app.slash_matches[:2], ["@src/", "@src/calc.py"])
                await pilot.press("down", "enter")
                await pilot.pause()
                self.assertEqual(composer.text, "fix @src/calc.py ")
                self.assertFalse(app.slash_visible)
                composer.load_text("!echo hello")
                await pilot.pause()
                self.assertTrue(app.query_one("#composer-row").has_class("shell-mode"))
                app.action_send()
                for _ in range(100):  # The command runs in a background thread.
                    await pilot.pause(0.05)
                    if app.shell_context:
                        break
                shell_line = app.query(ToolLine).last()
                self.assertEqual(str(shell_line.render()).splitlines(), ["● Shell(echo hello)", "  ⎿  hello"])
                self.assertEqual(core.load_prompt_history(app.state.cwd), ["!echo hello"])
                composer.insert("what did it print?")
                app.action_send()
                sent = json.loads(worker.stdin.getvalue().splitlines()[-1])["message"]["content"]
                self.assertTrue(sent.startswith("<bash-input>echo hello</bash-input>"))
                self.assertIn("<bash-stdout>hello", sent)
                self.assertTrue(sent.endswith("what did it print?"))
                self.assertEqual(app.shell_context, [])
                app.busy = False
                app.state.process = None
                app.action_quit()
            reopened = ClaudeChatApp(args(cwd=root))
            async with reopened.run_test(size=(120, 30)) as pilot:
                await pilot.pause()
                await pilot.press("up")
                self.assertEqual(reopened.query_one("#composer").text, "what did it print?")
                await pilot.press("up")
                self.assertEqual(reopened.query_one("#composer").text, "!echo hello")
                reopened.action_quit()

    async def test_context_usage_and_expandable_tool_details(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            worker = FakeWorker()
            app.state.process = worker
            app.query_one("#composer").insert("go")
            app.action_send()
            app.receive_event(worker, {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "make test"}}]}})
            app.receive_event(worker, {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "b1",
                 "content": "collecting\nmodule a ok\nmodule b ok\nmodule c ok\n3 passed"}]}})
            app.receive_event(worker, {"type": "result", "result": "Done.", "total_cost_usd": 0.01})
            self.assertEqual(json.loads(worker.stdin.getvalue().splitlines()[-1]), {"type": "context_usage"})
            app.receive_event(worker, {"type": "context_usage", "percentage": 84.2,
                                       "model": "claude-opus-5-5"})
            self.assertIn("⚠ ctx 84%", str(app.query_one("#status").render()))
            line = app.query_one(ToolLine)
            await pilot.pause()
            # A short preview first; the rest on click.
            self.assertIn("module b ok", str(line.render()))
            self.assertIn("+2 lines · click to expand", str(line.render()))
            self.assertNotIn("3 passed", str(line.render()))
            await pilot.click(line)
            await pilot.pause()
            self.assertIn("3 passed", str(line.render()))
            await pilot.click(line)
            await pilot.pause()
            self.assertNotIn("3 passed", str(line.render()))
            app.state.process = None
            app.action_quit()

    async def test_approval_shows_a_readable_preview_and_accepts_instructions(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(120, 35)) as pilot:
            await pilot.pause()
            worker = FakeWorker()
            app.state.process = worker
            app.receive_event(worker, {"type": "permission_request", "request_id": 3, "tool": "Edit",
                                       "input": {"file_path": "app.py", "old_string": "a - b",
                                                 "new_string": "a + b"}})
            await pilot.pause()
            detail = str(app.screen.query_one("#approval-detail").render())
            self.assertEqual(detail.splitlines(), ["- a - b", "+ a + b"])
            self.assertEqual(str(app.screen.query_one("#approval-title").render()), "Edit(app.py)")
            await pilot.press("2")
            await pilot.pause()
            response = json.loads(worker.stdin.getvalue().splitlines()[-1])
            self.assertEqual((response["allow"], response["always_tool"]), (True, "Edit"))
            app.receive_event(worker, {"type": "permission_request", "request_id": 4, "tool": "Bash",
                                       "input": {"command": "rm -rf build", "description": "Clean"}})
            await pilot.pause()
            self.assertIn("rm -rf build", str(app.screen.query_one("#approval-detail").render()))
            app.screen.query_one("#approval-feedback").focus()
            await pilot.press(*"use make clean", "enter")
            await pilot.pause()
            response = json.loads(worker.stdin.getvalue().splitlines()[-1])
            self.assertEqual((response["allow"], response["message"]), (False, "use make clean"))
            self.assertIn("told Claude: use make clean", str(app.query(".tool").last().render()))
            app.state.process = None
            app.action_quit()

    async def test_rewind_branches_before_a_prompt_and_can_restore_files(self):
        with tempfile.TemporaryDirectory() as root:
            session_id = str(uuid.uuid4())
            path = Path(root) / "project" / f"{session_id}.jsonl"
            path.parent.mkdir()
            ids = [str(uuid.uuid4()) for _ in range(4)]
            rows = [
                {"type": "user", "uuid": ids[0], "parentUuid": None, "sessionId": session_id,
                 "cwd": root, "timestamp": "2026-11-28T08:00:00Z", "message": {"role": "user", "content": "First idea"}},
                {"type": "assistant", "uuid": ids[1], "parentUuid": ids[0], "sessionId": session_id, "cwd": root,
                 "message": {"id": "m1", "role": "assistant", "content": [{"type": "text", "text": "Done one."}]}},
                {"type": "user", "uuid": ids[2], "parentUuid": ids[1], "sessionId": session_id, "cwd": root,
                 "timestamp": "2026-11-28T08:05:00Z", "message": {"role": "user", "content": "Second idea"}},
                {"type": "assistant", "uuid": ids[3], "parentUuid": ids[2], "sessionId": session_id, "cwd": root,
                 "message": {"id": "m2", "role": "assistant", "content": [{"type": "text", "text": "Done two."}]}},
            ]
            path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
            with patch.object(core, "PROJECTS", Path(root)), \
                 patch.object(core, "SESSION_MODES", Path(root) / "modes"):
                from claude_api_chat.transcript import rewind_points
                points = rewind_points(session_id)
                self.assertEqual([point["text"] for point in points], ["Second idea", "First idea"])
                self.assertEqual(points[0]["parent"], ids[1])
                app = ClaudeChatApp(args(cwd=root))
                async with app.run_test(size=(120, 30)) as pilot:
                    await pilot.pause()
                    app.state.session_id = session_id
                    composer = app.query_one("#composer")
                    composer.focus()
                    await pilot.press("escape", "escape")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, ChoicePicker)
                    self.assertEqual(app.screen.choices[0][2], "Second idea")
                    await pilot.press("enter")
                    await pilot.pause()
                    forked = SimpleNamespace(session_id=str(uuid.uuid4()))
                    with patch("claude_api_chat.tui.fork_session", return_value=forked) as fork, \
                         patch.object(app, "open_session") as open_session:
                        await pilot.press("enter")  # "Restore conversation" is preselected.
                        await pilot.pause()
                    self.assertEqual(fork.call_args.kwargs["up_to_message_id"], ids[1])
                    open_session.assert_called_once_with(forked.session_id)
                    self.assertEqual(composer.text, "Second idea")
                    worker = FakeWorker()
                    app.state.process = worker
                    app.rewind(points[1], "code")
                    self.assertEqual(json.loads(worker.stdin.getvalue().splitlines()[-1]),
                                     {"type": "rewind_files", "message_id": ids[0]})
                    app.receive_event(worker, {"type": "control_done", "request": "rewind_files"})
                    self.assertIn("Files restored", str(app.query(".tool").last().render()))
                    app.state.process = None
                    app.action_quit()

    async def test_menu_groups_actions_and_help_export_context_screens(self):
        with tempfile.TemporaryDirectory() as root:
            session_id = str(uuid.uuid4())
            path = Path(root) / "project" / f"{session_id}.jsonl"
            path.parent.mkdir()
            path.write_text("\n".join(json.dumps(row) for row in [
                {"type": "user", "message": {"content": "Ship it"}},
                {"type": "assistant", "message": {"id": "m1", "content": [
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "make"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1",
                                                          "content": "built"}]}},
                {"type": "assistant", "message": {"id": "m2", "content": [{"type": "text", "text": "Shipped."}]}},
            ]), encoding="utf-8")
            with patch.object(core, "PROJECTS", Path(root)):
                app = ClaudeChatApp(args(cwd=root))
                async with app.run_test(size=(120, 36)) as pilot:
                    await pilot.pause()
                    await pilot.press("ctrl+k")
                    await pilot.pause()
                    options = app.screen.query_one("#action-list")
                    self.assertTrue(options.get_option_at_index(0).disabled)  # A category heading.
                    self.assertEqual(app.screen.selected_action(), "new")
                    app.screen.query_one("#action-search").value = "rewind"
                    await pilot.pause()
                    self.assertEqual(app.screen.selected_action(), "rewind")
                    await pilot.press("escape")
                    await pilot.pause()
                    await pilot.press("?")
                    await pilot.pause()
                    self.assertEqual(type(app.screen).__name__, "HelpScreen")
                    await pilot.press("escape")
                    await pilot.pause()
                    app.state.session_id = session_id
                    with patch.object(app, "copy_selected") as copied:
                        app.command("/export notes.md")
                    exported = (Path(root) / "notes.md").read_text(encoding="utf-8")
                    self.assertIn("## You\n\nShip it", exported)
                    self.assertIn("- `Bash(make)` → built", exported)
                    self.assertIn("Shipped.", exported)
                    copied.assert_called_once()
                    worker = FakeWorker()
                    app.state.process = worker
                    app.command("/context")
                    self.assertEqual(json.loads(worker.stdin.getvalue().splitlines()[-1]),
                                     {"type": "context_usage", "detail": True})
                    app.receive_event(worker, {"type": "context_usage", "detail": True, "percentage": 25.0,
                                               "totalTokens": 50000, "maxTokens": 200000,
                                               "categories": [{"name": "Messages", "tokens": 30000},
                                                              {"name": "System prompt", "tokens": 20000}]})
                    await pilot.pause()
                    self.assertEqual(type(app.screen).__name__, "ContextScreen")
                    rendered = str(app.screen.render_usage())
                    self.assertIn("50.0k of 200.0k tokens · 25% used", rendered)
                    self.assertIn("Messages", rendered)
                    app.state.process = None
                    app.action_quit()

    async def test_command_arguments_have_known_values(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "alpha").mkdir()
            (Path(root) / "beta").mkdir()
            sessions = [SDKSessionInfo(session_id=str(uuid.uuid4()), summary="Fix login bug",
                                       last_modified=0, cwd=root)]
            app = ClaudeChatApp(args(cwd=root))
            with patch("claude_api_chat.tui.list_sessions", return_value=sessions):
                async with app.run_test(size=(120, 30)) as pilot:
                    await pilot.pause()
                    composer = app.query_one("#composer")
                    composer.load_text("/awake o")
                    await pilot.pause()
                    self.assertEqual(app.slash_matches, ["/awake on", "/awake off"])
                    composer.load_text("/resume login")
                    await pilot.pause()
                    self.assertEqual(app.slash_matches, ["Fix login bug"])
                    await pilot.press("enter")
                    await pilot.pause()
                    self.assertEqual(composer.text, f"/resume {sessions[0].session_id}")
                    composer.load_text(f"/cwd {root}/a")
                    await pilot.pause()
                    self.assertEqual(app.slash_matches, [f"{root}/alpha/"])
                    await pilot.press("tab")
                    await pilot.pause()
                    self.assertEqual(composer.text, f"/cwd {root}/alpha/")
                    app.mcp_servers = [{"name": "browser", "status": "ready"}]
                    composer.load_text("/mcp reconnect b")
                    await pilot.pause()
                    self.assertEqual(app.slash_matches, ["/mcp reconnect browser"])
                    composer.load_text("/mcp ")
                    await pilot.pause()
                    self.assertIn("/mcp login", app.slash_matches)
                    app.action_quit()

    async def test_sidebar_shows_claudes_plan_and_readable_tasks(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(120, 34)) as pilot:
            await pilot.pause()
            worker = FakeWorker()
            app.state.process = worker
            sidebar = app.query_one("#workspace-sidebar", WorkspaceSidebar)
            app.action_tasks()
            await pilot.pause()
            self.assertIn("Nothing running", str(sidebar.query_one("#workspace-note").render()))
            app.query_one("#composer").insert("go")
            app.action_send()
            app.receive_event(worker, {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "p1", "name": "TodoWrite", "input": {"todos": [
                    {"content": "Read code", "status": "completed"},
                    {"content": "Fix bug", "activeForm": "Fixing bug", "status": "in_progress"}]}}]}})
            app.receive_event(worker, {"type": "task_started", "task_id": "a1", "task_type": "subagent",
                                       "description": "Review the authentication module"})
            await pilot.pause(0.3)
            plan = str(sidebar.query_one("#workspace-plan").render())
            self.assertIn("1/2 done", plan)
            self.assertIn("◐ Fixing bug", plan)
            self.assertTrue(str(app.query_one("#tasks-switch").label).startswith("Plan 1/2"))
            row = str(sidebar.query_one("#workspace-task-list").get_option_at_index(0).prompt)
            self.assertTrue(row.splitlines()[1].strip().startswith("Review the authentication"))
            self.assertIn("Agent · running", row.splitlines()[0])
            self.assertNotIn("Fixing bug", str(app.query_one("#activity").render()))  # Not shown twice.
            app.state.process = None
            app.busy = False
            app.action_quit()

    async def test_questions_offer_choices_multiple_answers_and_free_text(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            worker = FakeWorker()
            app.state.process = worker
            app.query_one("#composer").insert("plan the release")
            app.action_send()
            app.receive_event(worker, {"type": "permission_request", "request_id": 5, "tool": "AskUserQuestion",
                                       "input": {"questions": [
                {"question": "Which database?", "header": "Storage", "multiSelect": False, "options": [
                    {"label": "Postgres (Recommended)", "description": "Mature"},
                    {"label": "SQLite", "description": "Simple"}]},
                {"question": "Which targets?", "header": "Targets", "multiSelect": True, "options": [
                    {"label": "Web"}, {"label": "iOS"}, {"label": "Android"}]},
                {"question": "Anything else?", "header": "Notes", "options": []}]}})
            await pilot.pause()
            self.assertIn("question 1 of 3", str(app.screen.query_one("#question-meta").render()))
            await pilot.press("2")  # Single choice: answers immediately.
            await pilot.pause()
            self.assertIn("choose any", str(app.screen.query_one("#question-meta").render()))
            await pilot.press("1", "3")
            await pilot.click("#answer-button")
            await pilot.pause()
            self.assertIsInstance(app.screen.focused, Input)  # Open question: a text box.
            await pilot.press(*"ship before friday", "enter")
            await pilot.pause()
            response = json.loads(worker.stdin.getvalue().splitlines()[-1])
            self.assertTrue(response["allow"])
            self.assertEqual(response["answers"], {"Which database?": "SQLite",
                                                   "Which targets?": "Web, Android",
                                                   "Anything else?": "ship before friday"})
            notes = [str(note.render()) for note in app.query(".qa")]
            self.assertEqual(len(notes), 3)
            self.assertIn("Which targets?", notes[1])
            self.assertIn("Web, Android", notes[1])
            app.state.process = None
            app.busy = False
            app.action_quit()

    async def test_sending_jumps_to_latest_and_jump_pill_returns_to_bottom(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(90, 24)) as pilot:
            area = app.query_one("#conversation", ConversationScroll)
            for index in range(20):
                app.add_message("assistant", f"Message {index}\n\n" + "A long line of text. " * 6)
            await pilot.pause()
            area.scroll_page_up(animate=False)
            await pilot.pause()
            self.assertFalse(area.follow_tail)
            app.add_message("assistant", "More output while the reader is away.")
            await pilot.pause(0.4)
            self.assertTrue(app.query_one("#jump-latest").has_class("visible"))
            await pilot.press("ctrl+end")
            await pilot.pause(0.4)
            self.assertTrue(area.follow_tail)
            self.assertFalse(app.query_one("#jump-latest").has_class("visible"))
            area.scroll_page_up(animate=False)
            await pilot.pause()
            worker = FakeWorker()
            app.state.process = worker
            app.query_one("#composer").insert("a new question")
            app.action_send()
            for _ in range(20):
                await pilot.pause(0.05)
                if area.is_vertical_scroll_end:
                    break
            self.assertTrue(area.follow_tail)
            self.assertTrue(area.is_vertical_scroll_end)
            app.state.process = None
            app.busy = False
            app.action_quit()

    async def test_copy_buttons_history_search_and_output_style(self):
        with tempfile.TemporaryDirectory() as root, patch.object(core, "SESSION_MODES", Path(root)):
            app = ClaudeChatApp(args(cwd=root))
            async with app.run_test(size=(110, 30)) as pilot:
                await pilot.pause()
                worker = FakeWorker()
                app.state.process = worker
                app.query_one("#composer").insert("explain the build")
                app.action_send()
                app.receive_event(worker, {"type": "stream_event", "event": {
                    "delta": {"type": "text_delta", "text": "It uses hatch."}}})
                app.receive_event(worker, {"type": "result", "result": "It uses hatch.", "total_cost_usd": 0.01})
                await pilot.pause()
                with patch.object(app, "copy_selected") as copied:
                    await pilot.click(app.query_one(CopyButton))
                copied.assert_called_once_with("It uses hatch.")
                for prompt in ("fix the tests", "explain the build again"):
                    app.prompt_history.append(prompt)
                await pilot.press("ctrl+r")
                await pilot.pause()
                await pilot.press(*"fix", "enter")
                await pilot.pause()
                self.assertEqual(app.query_one("#composer").text, "fix the tests")
                app.query_one("#composer").clear()
                app.receive_event(worker, {"type": "command_catalog", "commands": [],
                                           "output_styles": ["default", "Explanatory", "Concise"]})
                app.query_one("#composer").load_text("/output-style ")
                await pilot.pause()
                self.assertEqual(app.slash_matches, ["/output-style default", "/output-style Explanatory",
                                                     "/output-style Concise"])
                app.state.session_id = str(uuid.uuid4())
                app.busy = False
                app.command("/output-style concise")
                self.assertEqual(app.state.output_style, "Concise")
                self.assertIn("--output-style", core.worker_command(app.state))
                self.assertEqual(core.load_session_settings(app.state.session_id)["output_style"], "Concise")
                app.state.process = None
                app.action_quit()

    async def test_review_fixes_keep_sessions_and_answers_apart(self):
        app = ClaudeChatApp(args())
        async with app.run_test(size=(120, 34)) as pilot:
            await pilot.pause()
            composer = app.query_one("#composer")
            # Numeric labels are sent as chosen, not remapped to option numbers.
            answers = []
            app.push_screen(QuestionScreen({"question": "Replicas?", "options": [
                {"label": "2"}, {"label": "4"}, {"label": "8"}]}), answers.append)
            await pilot.pause()
            await pilot.press("1")
            await pilot.pause()
            self.assertEqual(answers, ["2"])
            # A crash hands queued prompts back instead of sending them elsewhere later.
            worker = FakeWorker()
            app.state.process = worker
            composer.insert("long job")
            app.action_send()
            composer.insert("follow-up")
            app.action_queue()
            app.finish_error("Claude stopped before completing the response.")
            self.assertEqual(app.queued_prompts, [])
            self.assertEqual(composer.text, "follow-up")
            composer.clear()
            # Shell output and the plan belong to the conversation they came from.
            app.shell_context = ["<bash-input>ls</bash-input>"]
            app.todos = [{"content": "Old plan", "status": "pending"}]
            app.command("/new")
            self.assertEqual((app.shell_context, app.todos), ([], []))
            # Esc never escalates an interrupt to a force-stop.
            worker = FakeWorker()
            app.state.process = worker
            composer.insert("again")
            app.action_send()
            await pilot.press("escape")
            await pilot.press("escape")
            self.assertFalse(worker.stopped)
            self.assertEqual(sum('"interrupt"' in line for line in worker.stdin.getvalue().splitlines()), 1)
            app.state.process = None
            app.busy = False
            app.action_quit()

    async def test_reattached_session_starts_a_clean_reply(self):
        with tempfile.TemporaryDirectory() as root, patch.object(core, "SESSION_MODES", Path(root)):
            first, second = str(uuid.uuid4()), str(uuid.uuid4())
            app = ClaudeChatApp(args(cwd=root))
            async with app.run_test(size=(120, 34)) as pilot:
                await pilot.pause()
                worker = FakeWorker()
                app.state.process, app.state.session_id = worker, first
                app.state.output_style = "Concise"
                app.query_one("#composer").insert("work")
                app.action_send()
                app.receive_event(worker, {"type": "stream_event", "event": {
                    "delta": {"type": "text_delta", "text": "Partial A"}}})
                app.open_session(second)
                app.turn_text = "B reply"
                app.open_session(first)
                self.assertEqual(app.state.output_style, "Concise")
                self.assertEqual(app.turn_text, "")
                app.receive_event(worker, {"type": "stream_event", "event": {
                    "delta": {"type": "text_delta", "text": " and more"}}})
                app.receive_event(worker, {"type": "assistant", "message": {"content": [
                    {"type": "text", "text": "Partial A and more"}]}})
                self.assertEqual(app.turn_text, "Partial A and more")
                app.receive_event(worker, {"type": "result", "result": "Partial A and more",
                                           "total_cost_usd": 0.01})
                self.assertEqual(app.last_response, "Partial A and more")
                app.state.process = None
                app.action_quit()

    async def test_costs_show_this_session_today_and_all_sessions_today(self):
        with patch.object(core, "SPEND_LEDGER", Path(tempfile.mkdtemp()) / "spend.jsonl"):
            yesterday = time.time() - 86400 * 2
            core.SPEND_LEDGER.write_text(json.dumps({"ts": yesterday, "session_id": "old", "usd": 5.0}) + "\n"
                                         + json.dumps({"ts": time.time(), "session_id": "other", "usd": 0.5}) + "\n")
            app = ClaudeChatApp(args())
            async with app.run_test(size=(160, 30)) as pilot:
                await pilot.pause()
                self.assertAlmostEqual(app.spent_today, 0.5)
                worker = FakeWorker()
                app.state.process = worker
                app.receive_event(worker, {"type": "system", "session_id": "11111111-1111-1111-1111-111111111111"})
                for cost in (0.02, 0.05):
                    app.query_one("#composer").insert("go")
                    app.action_send()
                    app.receive_event(worker, {"type": "result", "result": "ok", "total_cost_usd": cost})
                footers = [str(note.render()) for note in app.query(".turn-footer .cost")]
                self.assertIn("$0.0200 · $0.0200 in this session · $0.0200 today", footers[0])
                self.assertIn("$0.0300 · $0.0500 in this session · $0.0500 today", footers[1])
                with patch.object(app, "add_billing_note") as note:
                    app.command("/cost")
                self.assertIn("This session: $0.0500 in total, $0.0500 today", note.call_args.args[0])
                status = str(app.query_one("#status").render())
                self.assertIn("spent here $0.0500", status)
                self.assertIn("today $0.5500", status)
                app.state.process = None
                app.action_quit()

    def test_tool_lines_name_arguments_and_preview_results(self):
        cwd = Path.cwd()
        self.assertEqual(tool_parts({"name": "Grep", "input": {"pattern": "def add", "path": "src"}}, cwd),
                         ("Search", '"def add" in src', ""))
        self.assertEqual(tool_parts({"name": "Grep", "input": {"pattern": "x", "path": str(cwd)}}, cwd),
                         ("Search", '"x"', ""))
        rows, _ = result_rows({"name": "Grep"}, {"content": "<tool_use_error>Error: no tool</tool_use_error>",
                                                 "is_error": True})
        self.assertEqual(str(rows[0]), "Error: no tool")
        self.assertEqual(tool_parts({"name": "Task", "input": {"subagent_type": "Explore",
                                                               "description": "Find the bug"}}, cwd),
                         ("Explore", "Find the bug", "agent"))
        self.assertEqual(tool_parts({"name": "mcp__browser__open", "input": {"url": "https://x.test"}}, cwd),
                         ("browser · open", "https://x.test", "MCP"))
        failing = {"content": "F..\nFAILURES\ntest_sub failed\n1 failed, 2 passed", "is_error": True}
        rows, more = result_rows({"name": "Bash"}, failing)
        self.assertEqual([str(row) for row in rows][:3], ["FAILURES", "test_sub failed", "1 failed, 2 passed"])
        self.assertTrue(more)
        edit = {"name": "Edit", "input": {"old_string": "a - b", "new_string": "a + b"}}
        rows, _ = result_rows(edit, {"content": "updated"})
        self.assertEqual([str(row) for row in rows], ["Updated · +1 −1 lines", "- a - b", "+ a + b"])

    async def test_file_preview_opens_the_tree_down_to_the_file(self):
        with tempfile.TemporaryDirectory() as root:
            nested = Path(root) / "src" / "app" / "core"
            nested.mkdir(parents=True)
            target = nested / "engine.py"
            target.write_text("run = True\n", encoding="utf-8")
            (Path(root) / "README.md").write_text("hi\n", encoding="utf-8")
            app = ClaudeChatApp(args(cwd=root))
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                app.open_project_file(target)
                tree = None
                for _ in range(40):
                    await pilot.pause(0.05)
                    if isinstance(app.screen, FilePanel):
                        tree = app.screen.query_one("#file-tree")
                        node = tree.cursor_node
                        if node is not None and node.data and Path(node.data.path).resolve() == target.resolve():
                            break
                self.assertIsInstance(app.screen, FilePanel)
                self.assertEqual(Path(tree.cursor_node.data.path).resolve(), target.resolve())
                opened = [node for node in (tree.cursor_node.parent, tree.cursor_node.parent.parent)]
                self.assertTrue(all(node.is_expanded for node in opened))
                self.assertEqual(app.screen.selected_path, target.resolve())
                app.action_quit()


class FakeWorker:
    """Stand-in for a live worker process."""

    def __init__(self):
        self.stdin = io.StringIO()
        self.stdout = self.stderr = None
        self.stopped = False

    def poll(self):
        return 0 if self.stopped else None

    def wait(self, timeout=None):
        self.stopped = True
        return 0

    def terminate(self):
        self.stopped = True

    kill = terminate


class WorkerAndModelHelperTests(unittest.IsolatedAsyncioTestCase):
    def test_model_labels_show_real_models(self):
        catalog = [{"value": "default", "resolvedModel": "claude-opus-5-5"},
                   {"value": "claude-fable-5-2[1m]", "resolvedModel": "claude-fable-5-2"},
                   {"value": "haiku", "resolvedModel": "claude-haiku-4-5-20251001"}]
        self.assertEqual(core.model_label(None, catalog), "Opus 5.5 (default)")
        self.assertEqual(core.model_label("claude-fable-5-2[1m]", catalog), "Fable 5.2 (1M context)")
        self.assertEqual(core.model_label("haiku", catalog), "Haiku 4.5")
        self.assertEqual(core.model_label("claude-sonnet-4-5", catalog), "Sonnet 4.5")
        self.assertEqual(core.model_label(None, catalog, "claude-sonnet-5-5"), "Sonnet 5.5 (default)")
        with patch.dict("os.environ", {"CLAUDE_CODE_EFFORT_LEVEL": "medium"}):
            self.assertEqual(core.effort_label(None), "medium (default)")

    def test_large_tool_results_are_compacted_for_the_interface(self):
        from claude_agent_sdk.types import ToolResultBlock, UserMessage
        message = UserMessage(content=[ToolResultBlock(tool_use_id="t1", content=[
            {"type": "image", "source": {"type": "base64", "data": "A" * 2_000_000}},
            {"type": "text", "text": "x" * 10_000}])])
        event = serialize(message)
        self.assertLess(len(json.dumps(event)), 10_000)
        self.assertTrue(event["message"]["content"][0]["content"][0]["omitted"])

    async def test_worker_sends_images_and_raises_the_message_size_limit(self):
        clients, events = [], []

        class FakeClient:
            def __init__(self, options):
                self.options = options
                clients.append(self)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def get_server_info(self):
                return {"commands": [], "models": [{"value": "opus"}]}

            async def query(self, prompt):
                self.messages = [message async for message in prompt]

            async def receive_response(self):
                yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                                    is_error=False, num_turns=1, session_id="s1", result="ok")

        blocks = [{"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                               "data": "AAAA"}},
                  {"type": "text", "text": "what is this?"}]

        class Input:
            """Never reaches EOF on its own, like an open pipe."""

            def __init__(self):
                self.lines = [json.dumps({"message": {"content": blocks}}) + "\n"]

            def readline(self):
                if self.lines:
                    return self.lines.pop(0)
                threading.Event().wait(60)
                return ""

        with patch.object(agent_worker, "ClaudeSDKClient", FakeClient), \
             patch.object(agent_worker, "emit", events.append), \
             patch.object(sys, "stdin", Input()):
            task = asyncio.create_task(agent_worker.run(args(
                cwd=str(Path.cwd()), resume=None, permission_mode="manual")))
            for _ in range(100):
                await asyncio.sleep(0.01)
                if any(event["type"] == "result" for event in events):
                    break
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(clients[0].options.max_buffer_size, agent_worker.MAX_SDK_MESSAGE_BYTES)
        self.assertEqual(clients[0].messages[0]["message"]["content"], blocks)
        self.assertEqual(events[0]["models"], [{"value": "opus"}])
        self.assertEqual(agent_worker.stream_ended_message(ValueError("too big")),
                         "Claude event stream ended before a result: too big")

    async def test_worker_forwards_mid_turn_messages_and_live_controls_at_once(self):
        calls, events = [], []
        turn_done = asyncio.Event()

        class FakeClient:
            def __init__(self, options):
                self.options = options

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def get_server_info(self):
                return {}

            async def query(self, prompt):
                calls.append(("query", prompt))

            async def set_permission_mode(self, mode):
                calls.append(("mode", mode))

            async def set_model(self, model):
                calls.append(("model", model))

            async def interrupt(self):
                calls.append(("interrupt",))
                turn_done.set()

            async def receive_messages(self):
                await turn_done.wait()  # The first turn is still running throughout.
                yield ResultMessage(subtype="error_during_execution", duration_ms=1, duration_api_ms=1,
                                    is_error=True, num_turns=1, session_id="s1", result="")

        lines = ['{"message":{"content":"long task"}}', '{"message":{"content":"and this too"}}',
                 '{"type":"set_permission_mode","mode":"manual"}', '{"type":"set_model","model":"opus"}',
                 '{"type":"interrupt"}']

        class Input:
            def readline(self):
                if lines:
                    return lines.pop(0) + "\n"
                threading.Event().wait(60)
                return ""

        with patch.object(agent_worker, "ClaudeSDKClient", FakeClient), \
             patch.object(agent_worker, "emit", events.append), \
             patch.object(sys, "stdin", Input()):
            task = asyncio.create_task(agent_worker.run(args(
                cwd=str(Path.cwd()), resume=None, permission_mode="manual")))
            for _ in range(200):
                await asyncio.sleep(0.01)
                if any(event["type"] == "result" for event in events):
                    break
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(calls, [("query", "long task"), ("query", "and this too"),
                                 ("mode", "default"), ("model", "opus"), ("interrupt",)])
        self.assertIn({"type": "control_done", "request": "interrupt"}, events)

    async def test_worker_reports_context_usage(self):
        events = []

        class FakeClient:
            def __init__(self, options):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def get_server_info(self):
                return {}

            async def get_context_usage(self):
                return {"percentage": 12.5, "totalTokens": 25000, "maxTokens": 200000,
                        "model": "claude-opus-5-5", "gridRows": [[{"big": "x" * 1000}]]}

        lines = ['{"type":"context_usage"}']

        class Input:
            def readline(self):
                if lines:
                    return lines.pop(0) + "\n"
                threading.Event().wait(60)
                return ""

        with patch.object(agent_worker, "ClaudeSDKClient", FakeClient), \
             patch.object(agent_worker, "emit", events.append), \
             patch.object(sys, "stdin", Input()):
            task = asyncio.create_task(agent_worker.run(args(
                cwd=str(Path.cwd()), resume=None, permission_mode="manual")))
            for _ in range(100):
                await asyncio.sleep(0.01)
                if any(event["type"] == "context_usage" for event in events):
                    break
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        usage = next(event for event in events if event["type"] == "context_usage")
        self.assertEqual((usage["percentage"], usage["model"]), (12.5, "claude-opus-5-5"))
        self.assertNotIn("gridRows", usage)


if __name__ == "__main__":
    unittest.main()
