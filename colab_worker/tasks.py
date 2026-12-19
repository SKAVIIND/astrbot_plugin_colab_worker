"""Task metadata and local log storage."""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from .models import TaskRecord


class TaskManager:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.logs_dir = self.data_dir / "logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.data_dir / "tasks.json"
        self.tasks: dict[str, TaskRecord] = {}
        self._lock = asyncio.Lock()
        self._load()

    def _load(self) -> None:
        if not self.index_path.exists():
            return
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key, item in data.items():
                    if isinstance(item, dict):
                        try:
                            self.tasks[key] = TaskRecord(**item)
                        except Exception:
                            continue
        except Exception:
            self.tasks = {}

    def _save_sync(self) -> None:
        payload = {k: v.__dict__ for k, v in self.tasks.items()}
        if len(payload) > 200:
            keep = sorted(self.tasks.values(), key=lambda x: x.started_at)[-200:]
            payload = {v.task_id: v.__dict__ for v in keep}
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.index_path)

    @staticmethod
    def new_id(prefix: str = "task") -> str:
        return f"{prefix}_{uuid.uuid4().hex[:12]}"

    def log_path(self, task_id: str) -> Path:
        return self.logs_dir / f"{task_id}.log"

    async def create(
        self,
        *,
        task_id: str | None = None,
        command: str,
        cwd: str,
        background: bool,
        owner_umo: str = "",
        actor_id: str = "",
        actor_name: str = "",
        status: str | None = None,
    ) -> TaskRecord:
        tid = task_id or self.new_id("task")
        rec = TaskRecord(
            task_id=tid,
            command=command,
            cwd=cwd,
            background=background,
            status=status or ("running" if background else "running"),
            started_at=time.time(),
            log_path=str(self.log_path(tid)),
            owner_umo=owner_umo,
            actor_id=actor_id,
            actor_name=actor_name,
        )
        async with self._lock:
            self.tasks[tid] = rec
            self._save_sync()
        return rec

    async def update(self, task_id: str, **fields: Any) -> TaskRecord | None:
        async with self._lock:
            rec = self.tasks.get(task_id)
            if not rec:
                return None
            for key, value in fields.items():
                if hasattr(rec, key):
                    setattr(rec, key, value)
            self._save_sync()
            return rec

    async def get(self, task_id: str) -> TaskRecord | None:
        return self.tasks.get(task_id)

    def list(self) -> list[TaskRecord]:
        return sorted(self.tasks.values(), key=lambda x: x.started_at, reverse=True)

    def running_background(self) -> list[TaskRecord]:
        return [
            t
            for t in self.tasks.values()
            if t.background and t.status in ("queued", "running")
        ]

    def running_count(self) -> int:
        return len(self.running_background())

    async def write_log(self, task_id: str, stdout: str = "", stderr: str = "") -> None:
        path = self.log_path(task_id)
        text = ""
        if stdout:
            text += stdout
        if stderr:
            if text and not text.endswith("\n"):
                text += "\n"
            text += "[stderr]\n" + stderr
        if not text:
            return
        async with self._lock:
            with open(path, "a", encoding="utf-8") as f:
                f.write(text)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            rec = self.tasks.get(task_id)
            if rec:
                rec.log_path = str(path)

    async def append_log(self, task_id: str, text: str) -> None:
        await self.write_log(task_id, stdout=text)

    def read_log_tail(self, task_id: str, tail: int = 100) -> str:
        path = self.log_path(task_id)
        if not path.exists():
            rec = self.tasks.get(task_id)
            if rec:
                combined = "\n".join(x for x in (rec.stdout, rec.stderr) if x)
                return "\n".join(combined.splitlines()[-max(1, tail):])
            return ""
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            return "".join(lines[-max(1, tail):])
        except OSError:
            return ""
