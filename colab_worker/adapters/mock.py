"""Deterministic offline mock executor for tests and dry runs."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Optional

from ..executor import Executor, truncate_outputs
from ..models import ColabError, ErrorCode, ExecResult
from ..redaction import redact_text


class MockExecutor(Executor):
    name = "mock"

    def __init__(self, config, logger=None) -> None:
        super().__init__(config, logger)
        self.started = False
        self.start_delay = 0.0
        self.fail_start = False
        self.exec_delay = 0.0
        self.fail_exec = False
        self.fail_health = 0
        self.health_checks = 0
        self.start_count = 0
        self.stop_count = 0
        self.files: dict[str, bytes] = {
            "/content/hello.txt": b"hello from colab mock\n",
            "/content/result.bin": b"0123456789",
        }
        self.tasks: dict[str, dict[str, Any]] = {}
        self.shells: dict[str, dict[str, Any]] = {}
        self.commands: list[str] = []
        self.uploads: list[tuple[str, str]] = []
        self.downloads: list[tuple[str, str]] = []

    async def start_session(self) -> dict[str, Any]:
        self.start_count += 1
        if self.start_delay:
            await asyncio.sleep(self.start_delay)
        if self.fail_start:
            raise ColabError(ErrorCode.START_FAILED, "mock start failed")
        self.started = True
        return {"session_name": self.config.get_str("session_name", "astrbot-worker"), "mode": "mock"}

    async def stop_session(self) -> None:
        self.stop_count += 1
        self.started = False

    async def health_check(self) -> tuple[bool, str]:
        self.health_checks += 1
        if self.fail_health > 0:
            self.fail_health -= 1
            return False, "mock health failure"
        return self.started, "ok" if self.started else "stopped"

    async def run_foreground(
        self,
        command: str,
        *,
        cwd: str = "/content",
        timeout: float = 60.0,
        env: dict[str, str] | None = None,
        shell: str = "/bin/bash",
        max_output_chars: int = 20000,
    ) -> ExecResult:
        started = time.monotonic()
        self.commands.append(redact_text(command))
        if self.exec_delay:
            await asyncio.sleep(self.exec_delay)
        if timeout and self.exec_delay > timeout:
            raise ColabError(ErrorCode.COMMAND_TIMEOUT, f"command timed out after {timeout}s")
        if self.fail_exec:
            return ExecResult(
                ok=False,
                exit_code=1,
                stdout="",
                stderr="mock exec failed",
                duration_ms=int((time.monotonic() - started) * 1000),
                error="mock exec failed",
                error_code=ErrorCode.ADAPTER_ERROR.value,
            )
        if command.startswith("sleep "):
            try:
                seconds = float(command.split()[1])
            except Exception:
                seconds = 0
            await asyncio.sleep(seconds)
        if command == "pwd":
            stdout = cwd + "\n"
            stderr = ""
            code = 0
        elif command.startswith("echo "):
            stdout = command[5:].strip("\"'") + "\n"
            stderr = ""
            code = 0
        elif command == "fail":
            stdout = "partial stdout\n"
            stderr = "boom\n"
            code = 1
        elif command == "big":
            stdout = "x" * 100000
            stderr = ""
            code = 0
        elif command == "nvidia-smi":
            stdout = "Mock GPU: T4, 0 MiB / 15360 MiB\n"
            stderr = ""
            code = 0
        elif command.startswith("tmux "):
            if "has-session" in command or "new-session" in command:
                stdout = ""
                code = 0
            elif "capture-pane" in command:
                stdout = "mock shell output\n"
                code = 0
            elif "send-keys" in command:
                stdout = ""
                code = 0
                if "-l" in command:
                    shell_id = command.split("-t")[1].split()[0].strip("'\"")
                    self.shells.setdefault(shell_id, {"buffer": ""})["buffer"] += command.split("-l -- ")[-1].strip("'\"")
                    return self._shell_result(started, code)
            else:
                stdout = ""
                code = 0
        else:
            stdout = f"mock:{command}\n"
            stderr = ""
            code = 0
        res = truncate_outputs(
            stdout,
            stderr,
            max_output_chars,
            duration_ms=int((time.monotonic() - started) * 1000),
            exit_code=code,
        )
        return res

    def _shell_result(self, started: float, code: int) -> ExecResult:
        return truncate_outputs("", "", 1000, duration_ms=0, exit_code=code)

    async def start_background(
        self,
        task_id: str,
        command: str,
        *,
        cwd: str = "/content",
        env: dict[str, str] | None = None,
        shell: str = "/bin/bash",
    ) -> ExecResult:
        self.commands.append(redact_text(command))
        self.tasks[task_id] = {
            "status": "running",
            "exit_code": None,
            "stdout": f"started: {command}\n",
            "stderr": "",
            "started_at": time.time(),
            "cwd": cwd,
        }
        return ExecResult(
            ok=True,
            exit_code=0,
            stdout="",
            stderr="",
            background_task_id=task_id,
            status="running",
        )

    async def task_status(self, task_id: str) -> dict[str, Any]:
        task = self.tasks.get(task_id)
        if not task:
            return {"ok": False, "error": "task not found"}
        if task["status"] == "running" and task.get("auto_exit_after") is not None:
            if time.time() - task["started_at"] > task["auto_exit_after"]:
                task["status"] = "exited"
                task["exit_code"] = 0
        return {
            "ok": True,
            "task_id": task_id,
            "status": task["status"],
            "exit_code": task.get("exit_code"),
        }

    async def task_logs(self, task_id: str, tail: int = 100) -> str:
        task = self.tasks.get(task_id)
        if not task:
            raise ColabError(ErrorCode.TASK_NOT_FOUND, f"task not found: {task_id}")
        out = task.get("stdout", "")
        err = task.get("stderr", "")
        combined = out + (("\n[stderr]\n" + err) if err else "")
        return "\n".join(combined.splitlines()[-max(1, tail):])

    async def kill_task(self, task_id: str, signal: str = "TERM") -> bool:
        task = self.tasks.get(task_id)
        if not task:
            return False
        if task["status"] == "running":
            task["status"] = "killed"
            task["exit_code"] = -15
        return True

    async def upload(self, local_path: str, remote_path: str) -> None:
        self.uploads.append((local_path, remote_path))
        self.files[remote_path] = Path(local_path).read_bytes()

    async def download(self, remote_path: str, local_path: str) -> None:
        self.downloads.append((remote_path, local_path))
        if remote_path not in self.files:
            raise ColabError(ErrorCode.FILE_NOT_FOUND, f"remote file not found: {remote_path}")
        Path(local_path).parent.mkdir(parents=True, exist_ok=True)
        Path(local_path).write_bytes(self.files[remote_path])

    async def resolve_remote_path(self, path: str) -> str:
        import os

        norm = os.path.normpath(path)
        if norm in self.files:
            return norm
        if norm == "/content" or any(str(p).startswith(norm.rstrip("/") + "/") for p in self.files):
            return norm
        # Parent paths are allowed for upload checks; non-existent leaf returns empty.
        if path.endswith("/"):
            return norm
        return ""

    async def remote_size(self, path: str) -> Optional[int]:
        data = self.files.get(path)
        return len(data) if data is not None else None

    async def exec_internal(self, command: str, timeout: float = 30.0) -> ExecResult:
        if command.startswith("command -v tmux") or "tmux " in command:
            if "capture-pane" in command:
                return truncate_outputs("mock shell output\n", "", 1000, exit_code=0)
            return truncate_outputs("", "", 1000, exit_code=0)
        return await self.run_foreground(command, timeout=timeout)

    async def close(self) -> None:
        return None
