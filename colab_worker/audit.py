"""JSONL audit logger with redaction."""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

from .redaction import redact_value


class AuditLogger:
    def __init__(self, path: Path, secrets_provider=None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._secrets_provider = secrets_provider
        try:
            if self.path.exists():
                os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _secrets(self) -> list[str]:
        if callable(self._secrets_provider):
            try:
                return [str(x) for x in (self._secrets_provider() or []) if x]
            except Exception:
                return []
        return []

    async def log(self, action: str, **fields: Any) -> dict[str, Any]:
        record: dict[str, Any] = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "ts": time.time(),
            "action": action,
        }
        record.update(fields)
        record = redact_value(record, self._secrets())
        line = json.dumps(record, ensure_ascii=False)
        async with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        return record

    def tail(self, limit: int = 100) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                lines = f.readlines()[-max(1, limit):]
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for line in lines:
            try:
                item = json.loads(line)
                if isinstance(item, dict):
                    out.append(item)
            except Exception:
                continue
        return out
