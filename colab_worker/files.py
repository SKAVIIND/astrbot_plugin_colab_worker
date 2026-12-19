"""Safe file upload/download coordinator."""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any

from .models import ColabError, ErrorCode
from .security import SecurityPolicy


class FileManager:
    def __init__(self, config, security: SecurityPolicy, executor, audit=None) -> None:
        self.config = config
        self.security = security
        self.executor = executor
        self.audit = audit

    def _check_extension(self, path: str, config_key: str, label: str) -> None:
        allowed = [x.strip().lower().lstrip(".") for x in self.config.get_list(config_key)]
        if not allowed:
            return
        name = str(path).rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in allowed:
            raise ColabError(
                ErrorCode.PATH_FORBIDDEN,
                f"{label}文件类型不在白名单: .{ext or '(无扩展名)'}",
            )

    async def upload(self, local_path: str, remote_path: str) -> dict[str, Any]:
        local = self.security.validate_local_upload_path(local_path)
        remote = self.security.validate_remote_write_path(remote_path)
        self._check_extension(local.name, "allowed_upload_extensions", "上传")
        size = local.stat().st_size
        limit = self.config.get_int("max_upload_mb", 100) * 1024 * 1024
        if size > limit:
            raise ColabError(
                ErrorCode.FILE_TOO_LARGE,
                f"上传文件超过限制: {size} > {limit} bytes",
            )
        # remote path symlink/parent checks
        parent = os.path.dirname(remote) or "/"
        resolved_parent = await self.executor.resolve_remote_path(parent)
        if resolved_parent and not self.security.is_remote_path_allowed(resolved_parent):
            raise ColabError(ErrorCode.PATH_FORBIDDEN, f"远程目录不允许写入: {resolved_parent}")
        remote_existing = await self.executor.resolve_remote_path(remote)
        if remote_existing and not self.security.is_remote_path_allowed(remote_existing):
            raise ColabError(ErrorCode.PATH_FORBIDDEN, f"远程目标不允许写入: {remote_existing}")

        await self.executor.upload(str(local), remote)
        if self.audit:
            await self.audit.log(
                "upload",
                local_path=str(local),
                remote_path=remote,
                size=size,
                allowed=True,
            )
        return {
            "ok": True,
            "local_path": str(local),
            "remote_path": remote,
            "size": size,
        }

    async def download(
        self,
        remote_path: str,
        local_name: str | None = None,
    ) -> dict[str, Any]:
        remote_raw = self.security.validate_remote_download_path(remote_path)
        resolved = await self.executor.resolve_remote_path(remote_raw)
        if not resolved:
            raise ColabError(ErrorCode.FILE_NOT_FOUND, f"远程文件不存在: {remote_raw}")
        # Resolve symlinks and reject escape / sensitive targets.
        if not self.security.is_remote_path_allowed(resolved):
            raise ColabError(ErrorCode.PATH_FORBIDDEN, f"远程真实路径不在允许范围: {resolved}")
        if self.security.is_forbidden_remote_path(resolved):
            raise ColabError(ErrorCode.PATH_FORBIDDEN, f"禁止下载敏感路径: {resolved}")

        self._check_extension(resolved, "allowed_download_extensions", "下载")
        size = await self.executor.remote_size(resolved)
        limit = self.config.get_int("max_download_mb", 100) * 1024 * 1024
        if size is not None and size > limit:
            raise ColabError(
                ErrorCode.FILE_TOO_LARGE,
                f"下载文件超过限制: {size} > {limit} bytes",
            )

        safe_name = Path(local_name or os.path.basename(resolved)).name
        safe_name = "".join(ch for ch in safe_name if ch.isalnum() or ch in "._-")
        if not safe_name or safe_name in (".", ".."):
            safe_name = "download.bin"
        target = self.config.downloads_dir / f"{uuid.uuid4().hex[:8]}_{safe_name}"
        target.parent.mkdir(parents=True, exist_ok=True)
        await self.executor.download(resolved, str(target))
        actual = target.stat().st_size
        if actual > limit:
            target.unlink(missing_ok=True)
            raise ColabError(ErrorCode.FILE_TOO_LARGE, "下载文件超过限制")
        if self.audit:
            await self.audit.log(
                "download",
                remote_path=resolved,
                local_path=str(target),
                size=actual,
                allowed=True,
            )
        return {
            "ok": True,
            "remote_path": resolved,
            "local_path": str(target),
            "size": actual,
        }
