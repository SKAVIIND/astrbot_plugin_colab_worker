"""Pending approval storage for dangerous commands."""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from .models import ColabError, ErrorCode


@dataclass
class ApprovalRequest:
    approval_id: str
    command: str
    cwd: str
    sender_id: str
    sender_name: str
    umo: str
    reasons: list[str] = field(default_factory=list)
    env_keys: list[str] = field(default_factory=list)
    status: str = "pending"  # pending/approved/denied/expired/executing/done/failed
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    decided_by: str = ""
    decided_at: Optional[float] = None
    result: Optional[dict[str, Any]] = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ApprovalManager:
    def __init__(self, path: Path, default_timeout: float = 300.0) -> None:
        self.path = Path(path)
        self.default_timeout = float(default_timeout)
        self._lock = asyncio.Lock()
        self.items: dict[str, ApprovalRequest] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key, value in data.items():
                    if isinstance(value, dict):
                        try:
                            self.items[key] = ApprovalRequest(**value)
                        except Exception:
                            continue
        except Exception:
            self.items = {}

    def _save_sync(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {k: v.to_dict() for k, v in self.items.items()}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.path)

    async def create(
        self,
        *,
        command: str,
        cwd: str,
        sender_id: str,
        sender_name: str,
        umo: str,
        reasons: list[str],
        env_keys: list[str] | None = None,
        extra: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> ApprovalRequest:
        timeout_val = float(timeout if timeout is not None else self.default_timeout)
        now = time.time()
        req = ApprovalRequest(
            approval_id="apr_" + uuid.uuid4().hex[:12],
            command=command,
            cwd=cwd,
            sender_id=sender_id,
            sender_name=sender_name,
            umo=umo,
            reasons=list(reasons),
            env_keys=list(env_keys or []),
            created_at=now,
            expires_at=now + timeout_val,
            extra=dict(extra or {}),
        )
        async with self._lock:
            self.items[req.approval_id] = req
            self._save_sync()
        return req

    async def get(self, approval_id: str) -> ApprovalRequest | None:
        async with self._lock:
            self._expire_locked()
            return self.items.get(approval_id)

    def list_pending(self) -> list[ApprovalRequest]:
        now = time.time()
        out = []
        for item in self.items.values():
            if item.status == "pending" and item.expires_at > now:
                out.append(item)
        return sorted(out, key=lambda x: x.created_at)

    async def approve(self, approval_id: str, admin: str) -> ApprovalRequest:
        async with self._lock:
            self._expire_locked()
            req = self.items.get(approval_id)
            if not req:
                raise ColabError(ErrorCode.INVALID_ARGUMENT, f"审批不存在: {approval_id}")
            if req.status == "expired":
                raise ColabError(ErrorCode.APPROVAL_TIMEOUT, "审批已过期")
            if req.status != "pending":
                raise ColabError(ErrorCode.INVALID_ARGUMENT, f"审批当前状态不可操作: {req.status}")
            req.status = "approved"
            req.decided_by = admin
            req.decided_at = time.time()
            self._save_sync()
            return req

    async def deny(self, approval_id: str, admin: str) -> ApprovalRequest:
        async with self._lock:
            self._expire_locked()
            req = self.items.get(approval_id)
            if not req:
                raise ColabError(ErrorCode.INVALID_ARGUMENT, f"审批不存在: {approval_id}")
            if req.status == "pending":
                req.status = "denied"
                req.decided_by = admin
                req.decided_at = time.time()
                self._save_sync()
            return req

    async def update_status(
        self,
        approval_id: str,
        status: str,
        result: dict[str, Any] | None = None,
    ) -> ApprovalRequest | None:
        async with self._lock:
            req = self.items.get(approval_id)
            if not req:
                return None
            req.status = status
            if result is not None:
                req.result = result
            self._save_sync()
            return req

    async def expire_due(self) -> list[ApprovalRequest]:
        async with self._lock:
            expired = self._expire_locked()
            if expired:
                self._save_sync()
            return list(expired)

    def _expire_locked(self) -> list[ApprovalRequest]:
        now = time.time()
        expired: list[ApprovalRequest] = []
        for req in self.items.values():
            if req.status == "pending" and req.expires_at <= now:
                req.status = "expired"
                req.decided_at = now
                expired.append(req)
        return expired

    def prune(self, keep_seconds: float = 86400.0) -> None:
        cutoff = time.time() - keep_seconds
        self.items = {
            k: v
            for k, v in self.items.items()
            if v.status in ("pending", "approved", "executing") or v.created_at >= cutoff
        }
