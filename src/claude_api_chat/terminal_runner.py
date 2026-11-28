"""Run concurrent terminal commands for the interactive interface."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import signal
import subprocess
from typing import Awaitable, Callable
from uuid import uuid4


class TerminalRunner:
    def __init__(self, cwd: Path, emit: Callable[[dict], None],
                 on_change: Callable[[], None] | None = None) -> None:
        self.cwd = cwd
        self.emit = emit
        self.processes: dict[str, asyncio.subprocess.Process] = {}
        self.jobs: set[asyncio.Task] = set()
        self.pending_stops: set[str] = set()
        self.closing = False
        self.on_change = on_change or (lambda: None)

    async def run(self, command: str, *, run_id: str | None = None,
                  origin: str = "user") -> dict:
        run_id = run_id or uuid4().hex
        self.emit({"type": "terminal_started", "run_id": run_id,
                   "command": command, "origin": origin, "cwd": str(self.cwd)})
        output = bytearray()
        try:
            process = await asyncio.create_subprocess_shell(
                command, cwd=self.cwd, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                start_new_session=os.name == "posix")
        except OSError as error:
            message = str(error)
            self.emit({"type": "terminal_finished", "run_id": run_id,
                       "exit_code": None, "error": message})
            return {"run_id": run_id, "exit_code": None, "output": message}
        self.processes[run_id] = process
        self.on_change()
        if self.closing or run_id in self.pending_stops:
            self.stop(run_id)
        try:
            while chunk := await process.stdout.read(4096):
                if len(output) < 65536:
                    output.extend(chunk[:65536 - len(output)])
                self.emit({"type": "terminal_output", "run_id": run_id,
                           "text": chunk.decode("utf-8", errors="replace")})
            exit_code = await process.wait()
        finally:
            self.processes.pop(run_id, None)
            self.pending_stops.discard(run_id)
            self.on_change()
            if process.stdin:
                process.stdin.close()
        self.emit({"type": "terminal_finished", "run_id": run_id,
                   "exit_code": exit_code})
        result = output.decode("utf-8", errors="replace")
        if len(output) >= 65536:
            result += "\n[output returned to Claude was truncated at 64 KiB]"
        return {"run_id": run_id, "exit_code": exit_code, "output": result}

    def start(self, command: str, run_id: str | None = None, *, origin: str = "user",
              on_complete: Callable[[dict], Awaitable[None]] | None = None) -> str:
        run_id = run_id or uuid4().hex

        async def job() -> None:
            result = await self.run(command, run_id=run_id, origin=origin)
            if on_complete:
                await on_complete(result)

        task = asyncio.create_task(job())
        self.jobs.add(task)
        task.add_done_callback(self.jobs.discard)
        return run_id

    async def send_input(self, run_id: str, value: str) -> None:
        process = self.processes.get(run_id)
        if process and process.stdin:
            process.stdin.write((value + "\n").encode("utf-8"))
            await process.stdin.drain()

    def stop(self, run_id: str) -> None:
        self.pending_stops.add(run_id)
        process = self.processes.get(run_id)
        if process and process.returncode is None:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGTERM)
            else:
                subprocess.Popen(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    async def close(self) -> None:
        self.closing = True
        for run_id in list(self.processes):
            self.stop(run_id)
        if self.jobs:
            try:
                await asyncio.wait_for(asyncio.gather(*self.jobs, return_exceptions=True), 3)
            except asyncio.TimeoutError:
                for process in self.processes.values():
                    if process.returncode is None:
                        if os.name == "posix":
                            os.killpg(process.pid, signal.SIGKILL)
                        else:
                            subprocess.Popen(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                             stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL)
                await asyncio.gather(*self.jobs, return_exceptions=True)
