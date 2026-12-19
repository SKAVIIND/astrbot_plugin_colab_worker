"""Google Drive mount coordinator backed by `colab drivemount`."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import time
import uuid
from typing import Any, Callable, Optional

from .config import Config
from .models import ColabError, ErrorCode
from .redaction import redact_text

URL_RE = re.compile(r"https?://[^\s'\"<>]+")


class DriveMountManager:
    def __init__(
        self,
        config: Config,
        installer,
        executor_getter: Callable[[], Any],
        notifier=None,
        audit=None,
        logger=None,
    ) -> None:
        self.config = config
        self.installer = installer
        self.executor_getter = executor_getter
        self.notifier = notifier
        self.audit = audit
        self.logger = logger
        self._lock = asyncio.Lock()
        self._job: Optional[dict[str, Any]] = None
        self.status_path = config.data_dir / "drive_status.json"
        self.mount_path = config.get_str("drive_mount_path", "/content/drive") or "/content/drive"
        self._persisted: dict[str, Any] = {
            "state": "idle",
            "mounted": False,
            "mount_path": self.mount_path,
            "last_error": None,
            "updated_at": 0.0,
        }
        self._load_status()

    def _log(self, method: str, msg: str, *args, **kwargs) -> None:
        if not self.logger:
            return
        try:
            getattr(self.logger, method)(msg, *args, **kwargs)
        except Exception:
            pass

    def _load_status(self) -> None:
        if not self.status_path.exists():
            return
        try:
            data = json.loads(self.status_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._persisted.update(data)
                self.mount_path = self.config.get_str(
                    "drive_mount_path", self.mount_path
                ) or self.mount_path
                self._persisted["mount_path"] = self.mount_path
        except Exception:
            pass

    def _save_sync(self, payload: dict[str, Any]) -> None:
        self._persisted = dict(payload)
        self._persisted["mount_path"] = payload.get("mount_path") or self.mount_path
        self._persisted["updated_at"] = time.time()
        try:
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.status_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._persisted, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            tmp.replace(self.status_path)
        except Exception:
            pass

    def _save_from_job(self, job: dict[str, Any]) -> None:
        self._save_sync(
            {
                "state": job.get("state") or "idle",
                "mounted": bool(job.get("mounted", False)),
                "mount_path": job.get("mount_path") or self.mount_path,
                "last_error": job.get("last_error"),
                "job_id": job.get("job_id"),
                "mounted_at": job.get("mounted_at"),
                "auth_url": job.get("auth_url") or "",
            }
        )

    async def _audit(self, action: str, **fields: Any) -> None:
        if self.audit:
            try:
                await self.audit.log(action, **fields)
            except Exception:
                pass

    @staticmethod
    def _redact_output(text: str) -> str:
        text = redact_text(text or "")
        if len(text) > 3000:
            text = text[-3000:]
        return text

    async def _verify_mount(self, path: str) -> bool:
        try:
            executor = self.executor_getter()
            if executor is None:
                return False
            real = await executor.resolve_remote_path(path)
            return bool(real)
        except Exception:
            return False

    async def _pump(self, job: dict[str, Any]) -> None:
        proc = job["process"]
        try:
            while True:
                try:
                    chunk = await proc.stdout.read(4096)
                except Exception:
                    break
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace")
                job["buffer"] = (job["buffer"] + text)[-30000:]
                if not job.get("auth_url"):
                    match = URL_RE.search(job["buffer"])
                    if match:
                        url = match.group(0).rstrip(".,);")
                        job["auth_url"] = url
                        job["state"] = "waiting_auth"
                        job["auth_event"].set()
                        await self._audit(
                            "drive_auth_required",
                            job_id=job["job_id"],
                            mount_path=job["mount_path"],
                        )
            rc = await proc.wait()
            job["returncode"] = rc
        except asyncio.CancelledError:
            job["cancelled"] = True
            raise
        except Exception as exc:
            job["returncode"] = 1
            job["last_error"] = redact_text(str(exc))
        finally:
            if job.get("returncode") is None:
                try:
                    job["returncode"] = await proc.wait()
                except Exception:
                    job["returncode"] = 1
            rc = int(job.get("returncode") or 0)
            if job.get("cancelled"):
                job["state"] = "cancelled"
                job["mounted"] = False
                job["last_error"] = job.get("last_error") or "已取消挂载"
            elif rc == 0:
                mounted = await self._verify_mount(job["mount_path"])
                if mounted:
                    job["state"] = "mounted"
                    job["mounted"] = True
                    job["mounted_at"] = time.time()
                    job["last_error"] = None
                else:
                    job["state"] = "failed"
                    job["mounted"] = False
                    job["last_error"] = "drivemount 命令完成，但目标目录不存在"
            else:
                job["state"] = "failed"
                job["mounted"] = False
                out = self._redact_output(job.get("buffer", ""))
                job["last_error"] = (
                    job.get("last_error")
                    or f"drivemount 失败，退出码 {rc}: {out[-600:]}"
                )
            self._save_from_job(job)
            await self._audit(
                "drive_mount_finished",
                job_id=job["job_id"],
                state=job["state"],
                mount_path=job["mount_path"],
                exit_code=rc,
                error=job.get("last_error"),
            )
            job["done_event"].set()

    def _status_from_job(self, job: dict[str, Any]) -> dict[str, Any]:
        state = job.get("state")
        if not state:
            state = "waiting_auth" if job.get("auth_url") else "mounting"
        return {
            "ok": True,
            "state": state,
            "mounted": bool(job.get("mounted")),
            "mount_path": job.get("mount_path") or self.mount_path,
            "job_id": job.get("job_id"),
            "auth_url": job.get("auth_url") or "",
            "output": self._redact_output(job.get("buffer", "")),
            "last_error": job.get("last_error"),
            "updated_at": time.time(),
        }

    def status(self) -> dict[str, Any]:
        job = self._job
        if job is not None and not job.get("done_event", asyncio.Event()).is_set():
            return self._status_from_job(job)
        if job is not None:
            return self._status_from_job(job)
        data = dict(self._persisted)
        data["ok"] = True
        data.setdefault("state", "idle")
        data.setdefault("mounted", False)
        data.setdefault("mount_path", self.mount_path)
        data.setdefault("job_id", None)
        data.setdefault("auth_url", "")
        data.setdefault("output", "")
        data.setdefault("last_error", None)
        return data

    async def start(self, mount_path: Optional[str] = None, *, auto: bool = False) -> dict[str, Any]:
        async with self._lock:
            path = (mount_path or self.config.get_str("drive_mount_path", "/content/drive") or "/content/drive").strip()
            if not path.startswith("/"):
                raise ColabError(ErrorCode.INVALID_ARGUMENT, "Drive 挂载路径必须是绝对路径")
            existing = self._job
            if existing and not existing.get("done_event", asyncio.Event()).is_set():
                st = self._status_from_job(existing)
                if st["state"] in ("waiting_auth", "mounting"):
                    return st
            if existing and existing.get("state") == "mounted" and existing.get("mount_path") == path:
                return self._status_from_job(existing)

            await self._cleanup_job()
            self.mount_path = path
            cli = await self.installer.wait_ready()
            session = self.config.get_str("session_name", "astrbot-worker")
            argv = [
                cli,
                "--config",
                str(self.config.colab_config_path),
                "--auth",
                self.config.cli_auth_arg,
                "drivemount",
                "-s",
                session,
                path,
            ]
            env = os.environ.copy()
            env.update(self.config.colab_env_overrides())
            env["PYTHONUNBUFFERED"] = "1"
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env=env,
                    cwd=str(self.config.data_dir),
                    start_new_session=True,
                )
            except FileNotFoundError as exc:
                raise ColabError(ErrorCode.CLI_NOT_FOUND, f"找不到 colab 命令: {cli}") from exc
            except Exception as exc:
                raise ColabError(
                    ErrorCode.ADAPTER_ERROR,
                    f"启动 drivemount 失败: {redact_text(str(exc))}",
                ) from exc
            job: dict[str, Any] = {
                "job_id": "drive_" + uuid.uuid4().hex[:10],
                "process": proc,
                "buffer": "",
                "auth_url": "",
                "confirmed": False,
                "cancelled": False,
                "mount_path": path,
                "mounted": False,
                "mounted_at": None,
                "returncode": None,
                "last_error": None,
                "state": "mounting",
                "created_at": time.time(),
                "auth_event": asyncio.Event(),
                "done_event": asyncio.Event(),
            }
            self._job = job
            job["reader"] = asyncio.create_task(self._pump(job))
            self._save_from_job(job)
            await self._audit(
                "drive_mount_start",
                job_id=job["job_id"],
                mount_path=path,
                auto=auto,
            )

            waiters = [
                asyncio.create_task(job["auth_event"].wait()),
                asyncio.create_task(job["done_event"].wait()),
            ]
            try:
                await asyncio.wait(
                    waiters,
                    timeout=50.0,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for task in waiters:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)
            return self.status()

    async def confirm(self, job_id: Optional[str] = None) -> dict[str, Any]:
        async with self._lock:
            job = self._job
            if not job or (job_id and job_id != job["job_id"]):
                raise ColabError(ErrorCode.INVALID_ARGUMENT, "没有进行中的 Drive 挂载或授权流程")
            if job.get("state") == "mounted":
                return self._status_from_job(job)
            if job.get("done_event", asyncio.Event()).is_set():
                return self._status_from_job(job)
            if not job.get("auth_url"):
                return self._status_from_job(job)
            proc = job["process"]
            if proc.returncode is not None:
                return self._status_from_job(job)
            try:
                job["confirmed"] = True
                proc.stdin.write(b"\n")
                await proc.stdin.drain()
            except Exception as exc:
                raise ColabError(
                    ErrorCode.ADAPTER_ERROR,
                    f"向 drivemount 发送确认失败: {redact_text(str(exc))}",
                ) from exc
            await self._audit("drive_mount_confirmed", job_id=job["job_id"])
            try:
                await asyncio.wait_for(job["done_event"].wait(), timeout=180.0)
            except asyncio.TimeoutError:
                job["last_error"] = "等待 Drive 挂载完成超时"
                self._save_from_job(job)
            return self._status_from_job(job)

    async def cancel(self) -> dict[str, Any]:
        async with self._lock:
            job = self._job
            if not job:
                self._save_sync(
                    {
                        "state": "idle",
                        "mounted": False,
                        "mount_path": self.mount_path,
                        "last_error": None,
                    }
                )
                return self.status()
            job["cancelled"] = True
            job["state"] = "cancelled"
            job["mounted"] = False
            job["last_error"] = "已取消 Drive 挂载流程"
            proc = job.get("process")
            if proc is not None and proc.returncode is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            try:
                await asyncio.wait_for(job["done_event"].wait(), timeout=5)
            except Exception:
                pass
            self._save_from_job(job)
            await self._audit("drive_mount_cancelled", job_id=job["job_id"])
            return self._status_from_job(job)

    async def _cleanup_job(self) -> None:
        job = self._job
        if not job:
            return
        proc = job.get("process")
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        reader = job.get("reader")
        if reader is not None and not reader.done():
            reader.cancel()
        self._job = None

    async def on_session_started(self) -> None:
        async with self._lock:
            await self._cleanup_job()
            self.mount_path = self.config.get_str(
                "drive_mount_path", "/content/drive"
            ) or "/content/drive"
            self._save_sync(
                {
                    "state": "idle",
                    "mounted": False,
                    "mount_path": self.mount_path,
                    "last_error": None,
                }
            )

    def mark_unmounted(self) -> None:
        self._save_sync(
            {
                "state": "idle",
                "mounted": False,
                "mount_path": self.mount_path,
                "last_error": None,
            }
        )

    async def on_session_stopped(self) -> None:
        async with self._lock:
            job = self._job
            if job:
                job["cancelled"] = True
                job["state"] = "cancelled"
                job["mounted"] = False
                proc = job.get("process")
                if proc is not None and proc.returncode is None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                try:
                    await asyncio.wait_for(job["done_event"].wait(), timeout=5)
                except Exception:
                    pass
            await self._cleanup_job()
            self._save_sync(
                {
                    "state": "idle",
                    "mounted": False,
                    "mount_path": self.mount_path,
                    "last_error": None,
                }
            )

    async def close(self) -> None:
        await self.on_session_stopped()
