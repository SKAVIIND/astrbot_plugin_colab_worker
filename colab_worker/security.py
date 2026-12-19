"""Command policy and path security."""
from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config, DEFAULT_ALLOWED_COMMANDS, DEFAULT_DANGEROUS_PATTERNS
from .models import ColabError, ErrorCode

SHELL_SPLIT_RE = re.compile(r"(?:\|\||&&|\||;|\n)")
ENV_PREFIX_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
FORBIDDEN_REMOTE_PREFIXES = (
    "/proc",
    "/sys",
    "/etc/shadow",
    "/etc/passwd",
    "/etc/sudoers",
    "/root/.ssh",
    "/home/.ssh",
)
FORBIDDEN_REMOTE_PARTS = (
    "/.ssh/",
    "/.aws/",
    "/.config/gcloud/",
    "/service-account",
    "/service_account",
    "/credentials",
    "/id_rsa",
    "/id_ed25519",
    "/.env",
    "/passwd",
    "/shadow",
)
FORBIDDEN_REMOTE_SUFFIXES = (".pem", ".key", ".p12", ".pfx")


@dataclass
class SecurityDecision:
    allowed: bool
    needs_approval: bool = False
    reasons: list[str] = field(default_factory=list)
    error_code: str | None = None
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "needs_approval": self.needs_approval,
            "reasons": list(self.reasons),
            "error_code": self.error_code,
            "warning": self.warning,
        }


class SecurityPolicy:
    def __init__(self, config: Config) -> None:
        self.config = config
        builtin = list(DEFAULT_DANGEROUS_PATTERNS)
        configured = config.get_list("dangerous_command_patterns")
        patterns: list[str] = []
        for pattern in builtin + configured:
            if pattern and pattern not in patterns:
                patterns.append(pattern)
        self.patterns: list[re.Pattern[str]] = []
        for pattern in patterns:
            try:
                self.patterns.append(re.compile(pattern, re.I))
            except re.error:
                continue
        self.allowed_commands = {
            x.strip() for x in (config.get_list("allowed_commands") or DEFAULT_ALLOWED_COMMANDS)
        }

    def check_command(
        self,
        command: str,
        *,
        is_admin: bool = False,
        cwd: str | None = None,
    ) -> SecurityDecision:
        command = (command or "").strip()
        if not command:
            return SecurityDecision(
                False,
                error_code=ErrorCode.INVALID_ARGUMENT.value,
                reasons=["command 不能为空"],
            )
        mode = self.config.security_mode
        root_check = self._cwd_reason(cwd)
        if root_check:
            return SecurityDecision(
                False,
                reasons=[root_check],
                error_code=ErrorCode.COMMAND_BLOCKED.value,
            )
        reasons = self._match_reasons(command)

        if mode == "unsafe":
            warning = "unsafe 模式已开启：允许任意 Bash 命令，请确认风险"
            return SecurityDecision(
                True,
                needs_approval=False,
                reasons=reasons,
                warning=warning,
            )

        if mode == "safe":
            blocked: list[str] = []
            if reasons:
                blocked.extend(reasons)
            commands = self._extract_commands(command)
            if not commands:
                blocked.append("无法解析命令")
            for cmd in commands:
                base = os.path.basename(cmd.split()[0]) if cmd.split() else cmd
                if base not in self.allowed_commands:
                    blocked.append(f"命令不在白名单: {base}")
            if blocked:
                return SecurityDecision(
                    False,
                    reasons=list(dict.fromkeys(blocked)),
                    error_code=ErrorCode.COMMAND_BLOCKED.value,
                )
            return SecurityDecision(True)

        # confirm mode
        if reasons:
            if is_admin and self.config.get_bool("allow_admin_self_confirm", False):
                return SecurityDecision(True, reasons=reasons, warning="管理员自动确认危险命令")
            return SecurityDecision(
                True,
                needs_approval=True,
                reasons=list(dict.fromkeys(reasons)),
                error_code=ErrorCode.APPROVAL_REQUIRED.value,
            )
        return SecurityDecision(True)

    def _match_reasons(self, command: str) -> list[str]:
        reasons: list[str] = []
        for pattern in self.patterns:
            if pattern.search(command):
                reasons.append(f"命中危险规则: {pattern.pattern}")
        return reasons

    def _cwd_reason(self, cwd: str | None) -> str | None:
        if not cwd:
            return None
        if not self.is_remote_path_allowed(cwd):
            return f"工作目录不在允许范围: {cwd}"
        return None

    @staticmethod
    def _extract_commands(command: str) -> list[str]:
        commands: list[str] = []
        for segment in SHELL_SPLIT_RE.split(command):
            segment = segment.strip()
            if not segment:
                continue
            # strip redirections and leading env assignments
            try:
                tokens = shlex.split(segment, posix=True)
            except ValueError:
                tokens = segment.split()
            while tokens and ENV_PREFIX_RE.match(tokens[0]):
                tokens.pop(0)
            while tokens and tokens[0] in ("(", "{", "!", "exec", "command", "builtin"):
                tokens.pop(0)
            if tokens:
                commands.append(tokens[0])
        return commands

    def is_remote_path_allowed(self, path: str) -> bool:
        raw = str(path or "").strip()
        if not raw:
            return False
        if not raw.startswith("/"):
            raw = "/content/" + raw.lstrip("./")
        normalized = os.path.normpath(raw)
        if self.is_forbidden_remote_path(normalized):
            return False
        roots = self.config.remote_allowed_roots()
        for root in roots:
            root_norm = os.path.normpath(root)
            if normalized == root_norm or normalized.startswith(root_norm.rstrip("/") + "/"):
                return True
        return False

    @staticmethod
    def is_forbidden_remote_path(path: str) -> bool:
        norm = os.path.normpath(str(path or ""))
        lower = norm.lower()
        for prefix in FORBIDDEN_REMOTE_PREFIXES:
            if norm == prefix or norm.startswith(prefix + "/"):
                return True
        for part in FORBIDDEN_REMOTE_PARTS:
            if part in lower:
                return True
        if lower.endswith(FORBIDDEN_REMOTE_SUFFIXES):
            return True
        if "/token" in lower or "secret" in lower or "credential" in lower:
            return True
        if lower.endswith("/.ssh") or "/.ssh/" in lower:
            return True
        return False

    def validate_remote_download_path(self, path: str) -> str:
        if not self.is_remote_path_allowed(path):
            raise ColabError(ErrorCode.PATH_FORBIDDEN, f"不允许下载该路径: {path}")
        if self.is_forbidden_remote_path(path):
            raise ColabError(ErrorCode.PATH_FORBIDDEN, f"禁止下载敏感路径: {path}")
        return os.path.normpath(path)

    def validate_local_upload_path(self, path: str) -> Path:
        p = Path(path).expanduser()
        try:
            resolved = p.resolve(strict=True)
        except FileNotFoundError as exc:
            raise ColabError(ErrorCode.FILE_NOT_FOUND, f"本地文件不存在: {path}") from exc
        if not resolved.is_file():
            raise ColabError(ErrorCode.INVALID_ARGUMENT, f"不是普通文件: {path}")
        roots = [r.resolve() for r in self.config.upload_allowed_dirs()]
        if not any(resolved == r or r in resolved.parents for r in roots):
            raise ColabError(
                ErrorCode.PATH_FORBIDDEN,
                f"允许上传的本地目录之外的文件: {path}",
                details={"allowed_dirs": [str(r) for r in roots]},
            )
        return resolved

    def validate_remote_write_path(self, path: str) -> str:
        if not path or not str(path).startswith("/"):
            raise ColabError(ErrorCode.INVALID_ARGUMENT, "remote_path 必须是绝对路径")
        normalized = os.path.normpath(path)
        if not self.is_remote_path_allowed(normalized):
            raise ColabError(ErrorCode.PATH_FORBIDDEN, f"不允许写入该远程路径: {path}")
        if self.is_forbidden_remote_path(normalized):
            raise ColabError(ErrorCode.PATH_FORBIDDEN, f"禁止写入敏感路径: {path}")
        return normalized
