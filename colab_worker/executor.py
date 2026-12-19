"""Executor abstraction and shared helpers."""
from __future__ import annotations

import asyncio
import shlex
import time
from abc import ABC, abstractmethod
from typing import Any, Optional

from .models import ColabError, ErrorCode, ExecResult


def truncate_outputs(
    stdout: str,
    stderr: str,
    max_chars: int,
    *,
    duration_ms: int = 0,
    exit_code: Optional[int] = 0,
) -> ExecResult:
    max_chars = max(200, int(max_chars or 20000))
    truncated = False
    out = stdout or ""
    err = stderr or ""

    def clip(text: str, budget: int) -> str:
        nonlocal truncated
        if len(text) <= budget:
            return text
        truncated = True
        head = budget // 2
        tail = budget - head - 40
        return text[:head] + "\n...[truncated]...\n" + (text[-tail:] if tail > 0 else "")

    total = len(out) + len(err)
    if total > max_chars:
        out_budget = max_chars // 2
        err_budget = max_chars - out_budget
        if len(out) < out_budget:
            err_budget += out_budget - len(out)
        elif len(err) < err_budget:
            out_budget += err_budget - len(err)
        out = clip(out, out_budget)
        err = clip(err, err_budget)
    return ExecResult(
        ok=exit_code == 0,
        exit_code=exit_code,
        stdout=out,
        stderr=err,
        duration_ms=duration_ms,
        truncated=truncated,
        error=None,
        error_code=None if exit_code == 0 else ErrorCode.ADAPTER_ERROR.value,
    )


def shell_quote(value: str) -> str:
    return shlex.quote(str(value))


class Executor(ABC):
    """Base interface for remote execution adapters."""

    name = "base"

    def __init__(self, config, logger=None) -> None:
        self.config = config
        self.logger = logger

    @abstractmethod
    async def start_session(self) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    async def stop_session(self) -> None:
        raise NotImplementedError

    @abstractmethod
    async def health_check(self) -> tuple[bool, str]:
        raise NotImplementedError

    @abstractmethod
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
        raise NotImplementedError

    @abstractmethod
    async def start_background(
        self,
        task_id: str,
        command: str,
        *,
        cwd: str = "/content",
        env: dict[str, str] | None = None,
        shell: str = "/bin/bash",
    ) -> ExecResult:
        raise NotImplementedError

    @abstractmethod
    async def task_status(self, task_id: str) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    async def task_logs(self, task_id: str, tail: int = 100) -> str:
        raise NotImplementedError

    @abstractmethod
    async def kill_task(self, task_id: str, signal: str = "TERM") -> bool:
        raise NotImplementedError

    @abstractmethod
    async def upload(self, local_path: str, remote_path: str) -> None:
        raise NotImplementedError

    @abstractmethod
    async def download(self, remote_path: str, local_path: str) -> None:
        raise NotImplementedError

    @abstractmethod
    async def resolve_remote_path(self, path: str) -> str:
        raise NotImplementedError

    @abstractmethod
    async def remote_size(self, path: str) -> Optional[int]:
        raise NotImplementedError

    @abstractmethod
    async def exec_internal(self, command: str, timeout: float = 30.0) -> ExecResult:
        """Run a trusted internal command (tmux/init) without user policy."""
        raise NotImplementedError

    @abstractmethod
    async def close(self) -> None:
        raise NotImplementedError

    # ---- optional tmux shell helpers ----
    @staticmethod
    def _tmux_name(shell_id: str) -> str:
        safe = "".join(ch for ch in str(shell_id) if ch.isalnum() or ch in "_-")
        return "colab_" + (safe or "shell")[:40]

    async def shell_start(self, shell_id: str, cwd: str = "/content") -> dict[str, Any]:
        name = self._tmux_name(shell_id)
        res = await self.exec_internal(
            f"command -v tmux >/dev/null 2>&1 && tmux new-session -d -s {shlex.quote(name)} -c {shlex.quote(cwd)} /bin/bash -l"
        )
        if res.exit_code != 0:
            raise ColabError(ErrorCode.SHELL_UNAVAILABLE, "Colab 中没有 tmux 或无法创建 shell 会话")
        return {"ok": True, "shell_id": shell_id, "tmux_session": name, "cwd": cwd}

    async def shell_send(self, shell_id: str, text: str, enter: bool = True) -> dict[str, Any]:
        name = self._tmux_name(shell_id)
        res = await self.exec_internal(
            f"tmux send-keys -t {shlex.quote(name)} -l -- {shlex.quote(text)}"
        )
        if res.exit_code != 0:
            raise ColabError(ErrorCode.SHELL_UNAVAILABLE, "tmux 会话不存在或发送失败")
        if enter:
            await self.exec_internal(f"tmux send-keys -t {shlex.quote(name)} Enter")
        return {"ok": True, "shell_id": shell_id, "sent": text}

    async def shell_capture(self, shell_id: str, lines: int = 200) -> dict[str, Any]:
        name = self._tmux_name(shell_id)
        lines = max(1, min(int(lines), 5000))
        res = await self.exec_internal(
            f"tmux capture-pane -p -t {shlex.quote(name)} -S -{lines}"
        )
        if res.exit_code != 0:
            raise ColabError(ErrorCode.SHELL_UNAVAILABLE, "tmux 会话不存在或抓取失败")
        return {"ok": True, "shell_id": shell_id, "output": res.stdout}

    async def shell_kill(self, shell_id: str) -> dict[str, Any]:
        name = self._tmux_name(shell_id)
        res = await self.exec_internal(f"tmux kill-session -t {shlex.quote(name)}")
        return {"ok": res.exit_code == 0, "shell_id": shell_id}
