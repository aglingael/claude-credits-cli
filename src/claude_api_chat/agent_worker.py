"""Pont JSON entre l'interface terminal et le Claude Agent SDK officiel."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import json
import os
import sys

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
from claude_agent_sdk.types import (AssistantMessage, ResultMessage, StreamEvent,
                                    SystemMessage, TextBlock, ToolResultBlock,
                                    ToolUseBlock, UserMessage)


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
        return {"type": "system", "session_id": message.data.get("session_id")}
    return None


async def run(args) -> None:
    options = ClaudeAgentOptions(
        tools={"type": "preset", "preset": "claude_code"},
        system_prompt={"type": "preset", "preset": "claude_code"},
        setting_sources=["user", "project", "local"],
        permission_mode="default" if args.permission_mode == "manual" else args.permission_mode,
        resume=args.resume,
        model=args.model,
        effort=args.effort,
        max_budget_usd=args.max_budget_usd,
        cwd=args.cwd,
        include_partial_messages=True,
    )
    async with ClaudeSDKClient(options=options) as client:
        while line := await asyncio.to_thread(sys.stdin.readline):
            try:
                request = json.loads(line)
                prompt = request["message"]["content"]
            except (ValueError, KeyError, TypeError):
                emit({"type": "result", "result": "Message invalide.", "is_error": True})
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
    parser.add_argument("--permission-mode", default="auto")
    parser.add_argument("--max-budget-usd", type=float)
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
        return 0
    except Exception as error:
        message = str(error)
        key = os.environ.get("ANTHROPIC_API_KEY")
        if key:
            message = message.replace(key, "[clé masquée]")
        emit({"type": "result", "result": message, "is_error": True})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
