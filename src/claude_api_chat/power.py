"""Keep a local worker awake only while it has active work."""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys


class KeepAwake:
    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self.working = False
        self._process: subprocess.Popen | None = None
        self._windows_held = False

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        self._sync()

    def set_working(self, working: bool) -> None:
        self.working = working
        self._sync()

    def _sync(self) -> None:
        if self.enabled and self.working:
            if sys.platform == "win32":
                if not self._windows_held:
                    self._windows_held = bool(ctypes.windll.kernel32.SetThreadExecutionState(
                        0x80000000 | 0x00000001))
                return
            if self._process is not None and self._process.poll() is None:
                return
            if sys.platform == "darwin" and shutil.which("caffeinate"):
                command = ["caffeinate", "-i", "-w", str(os.getpid())]
            elif sys.platform.startswith("linux") and shutil.which("systemd-inhibit"):
                command = ["systemd-inhibit", "--what=idle:sleep", "--mode=block",
                           "--who=claude-credits", "--why=Claude Credits is working",
                           sys.executable, "-c", "import time; time.sleep(31536000)"]
            else:
                return
            try:
                self._process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                self._process = None
        else:
            if self._windows_held:
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
                self._windows_held = False
            if self._process is not None:
                process, self._process = self._process, None
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()

    def close(self) -> None:
        self.working = False
        self._sync()
