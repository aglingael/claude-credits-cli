"""JSON bridge between the terminal interface and Claude Agent SDK."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import json
import os
import sys

from claude_agent_sdk import (ClaudeAgentOptions, ClaudeSDKClient,
                              PermissionResultAllow, PermissionResultDeny)
from claude_agent_sdk.types import (AssistantMessage, ResultMessage, StreamEvent,
                                    SystemMessage, TextBlock, ToolResultBlock,
                                    ToolUseBlock, UserMessage, PermissionUpdate,
                                    PermissionRuleValue)


def emit(event: dict) -> None:
    print(json.dumps(event, ensure_ascii=False, default=str), flush=True)


def serialize_block(block) -> dict:
    item = asdict(block)
    if isinstance(block, TextBlock):
        item["type"] = "text"
    elif isinstance(block, ToolUseBlock):
        item["type"] = "tool_use"
    elif isinstance(block, ToolResultBlock):
        item["type"] = "tool_result"
    return item


def serialize(message) -> dict | None:
    if isinstance(message, StreamEvent):
        return {"type": "stream_event", "session_id": message.session_id, "event": message.event}
    if isinstance(message, AssistantMessage):
        return {"type": "assistant", "session_id": message.session_id,
                "message": {"content": [serialize_block(block) for block in message.content]}}
    if isinstance(message, UserMessage):
        content = message.content
        return {"type": "user", "message": {"content": [serialize_block(block) for block in content]
                if isinstance(content, list) else content}}
    if isinstance(message, ResultMessage):
        return {"type": "result", "session_id": message.session_id,
                "result": message.result or "", "is_error": message.is_error,
                "total_cost_usd": message.total_cost_usd}
    if isinstance(message, SystemMessage):
        return {"type": "system", "session_id": message.data.get("session_id"),
                "slash_commands": message.data.get("slash_commands", []),
                "terminal_slash_commands": message.data.get("terminal_slash_commands", [])}
    return None


async def run(args) -> None:
    next_request_id = 0

    async def can_use_tool(name, tool_input, context):
        nonlocal next_request_id
        next_request_id += 1
        request_id = next_request_id
        emit({"type": "permission_request", "request_id": request_id,
              "tool": name, "input": tool_input})
        while line := await asyncio.to_thread(sys.stdin.readline):
            try:
                answer = json.loads(line)
            except ValueError:
                continue
            if answer.get("type") == "permission_response" and answer.get("request_id") == request_id:
                if answer.get("allow"):
                    updated = {**tool_input, "answers": answer.get("answers", {})} if name == "AskUserQuestion" else tool_input
                    always = answer.get("always_tool") == name and name != "AskUserQuestion"
                    permission_updates = [PermissionUpdate(
                        type="addRules", rules=[PermissionRuleValue(tool_name=name)],
                        behavior="allow", destination="localSettings",
                    )] if always else None
                    return PermissionResultAllow(updated_input=updated,
                                                 updated_permissions=permission_updates)
                return PermissionResultDeny(message="Denied by the user")
        return PermissionResultDeny(message="Interface closed")

    options = ClaudeAgentOptions(
        tools={"type": "preset", "preset": "claude_code"},
        system_prompt={"type": "preset", "preset": "claude_code"},
        setting_sources=["user", "project", "local"],
        permission_mode="default" if args.permission_mode == "manual" else args.permission_mode,
        can_use_tool=can_use_tool,
        resume=args.resume,
        model=args.model,
        effort=args.effort,
        max_budget_usd=args.max_budget_usd,
        cwd=args.cwd,
        include_partial_messages=True,
    )
    async with ClaudeSDKClient(options=options) as client:
        server_info = await client.get_server_info() if hasattr(client, "get_server_info") else None
        emit({"type": "command_catalog", "commands": (server_info or {}).get("commands", [])})
        while line := await asyncio.to_thread(sys.stdin.readline):
            try:
                request = json.loads(line)
                prompt = request["message"]["content"]
            except (ValueError, KeyError, TypeError):
                emit({"type": "result", "result": "Invalid message.", "is_error": True})
                continue
            await client.query(prompt)
            async for message in client.receive_response():
                event = serialize(message)
                if event is not None:
                    emit(event)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--resume")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--permission-mode", default="manual")
    parser.add_argument("--max-budget-usd", type=float)
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
        return 0
    except Exception as error:
        message = str(error)
        key = os.environ.get("ANTHROPIC_API_KEY")
        if key:
            message = message.replace(key, "[redacted key]")
        emit({"type": "result", "result": message, "is_error": True})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
