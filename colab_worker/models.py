"""Shared data models and error codes."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Optional


class State(str, Enum):
    STOPPED = "STOPPED"
    STARTING = "STARTING"
    READY = "READY"
    BUSY = "BUSY"
    STOPPING = "STOPPING"
    ERROR = "ERROR"


class ErrorCode(str, Enum):
    OK = "OK"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    CLI_NOT_FOUND = "CLI_NOT_FOUND"
    AUTH_FAILED = "AUTH_FAILED"
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
    START_FAILED = "START_FAILED"
    TUNNEL_NOT_READY = "TUNNEL_NOT_READY"
    SSH_DISCONNECTED = "SSH_DISCONNECTED"
    SESSION_LOST = "SESSION_LOST"
    COMMAND_TIMEOUT = "COMMAND_TIMEOUT"
    COMMAND_CANCELLED = "COMMAND_CANCELLED"
    COMMAND_BLOCKED = "COMMAND_BLOCKED"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    APPROVAL_TIMEOUT = "APPROVAL_TIMEOUT"
    TASKS_RUNNING = "TASKS_RUNNING"
    TASK_NOT_FOUND = "TASK_NOT_FOUND"
    TASK_KILL_FAILED = "TASK_KILL_FAILED"
    DISK_FULL = "DISK_FULL"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    FILE_NOT_FOUND = "FILE_NOT_FOUND"
    PATH_FORBIDDEN = "PATH_FORBIDDEN"
    SYMLINK_FORBIDDEN = "SYMLINK_FORBIDDEN"
    SHELL_UNAVAILABLE = "SHELL_UNAVAILABLE"
    NOT_READY = "NOT_READY"
    ADAPTER_ERROR = "ADAPTER_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class ColabError(Exception):
    """Structured plugin error."""

    def __init__(
        self,
        code: ErrorCode | str,
        message: str,
        *,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code.value if isinstance(code, ErrorCode) else str(code)
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": False,
            "error_code": self.code,
            "error": self.code,
            "message": self.message,
        }
        if self.details:
            out["details"] = self.details
        return out


@dataclass
class ExecResult:
    ok: bool = True
    exit_code: Optional[int] = 0
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    truncated: bool = False
    background_task_id: Optional[str] = None
    error: Optional[str] = None
    error_code: Optional[str] = None
    status: Optional[str] = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        extra = data.pop("extra", {}) or {}
        data.update(extra)
        return data


@dataclass
class TaskRecord:
    task_id: str
    command: str
    cwd: str = "/content"
    background: bool = True
    status: str = "queued"  # queued/running/exited/killed/failed
    started_at: float = 0.0
    finished_at: Optional[float] = None
    exit_code: Optional[int] = None
    log_path: str = ""
    stdout: str = ""
    stderr: str = ""
    truncated: bool = False
    owner_umo: str = ""
    actor_id: str = ""
    actor_name: str = ""
    error: Optional[str] = None

    def to_public_dict(self, max_text: int = 400) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "command": self.command[:max_text],
            "cwd": self.cwd,
            "background": self.background,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "exit_code": self.exit_code,
            "log_path": self.log_path,
            "truncated": self.truncated,
            "owner_umo": self.owner_umo,
            "error": self.error,
        }
