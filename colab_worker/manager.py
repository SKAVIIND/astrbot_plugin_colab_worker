"""Session lifecycle, command execution, approvals, and housekeeping."""
from __future__ import annotations

import asyncio
import os
import re
import time
import uuid
from typing import Any, Optional

from .approvals import ApprovalManager, ApprovalRequest
from .audit import AuditLogger
from .config import Config
from .drive import DriveMountManager
from .executor import Executor
from .files import FileManager
from .installer import ColabCliInstaller
from .models import ColabError, ErrorCode, ExecResult, State, TaskRecord
from .notifier import Notifier
from .redaction import public_env_keys, redact_text
from .security import SecurityPolicy
from .state_machine import StateMachine
from .tasks import TaskManager

ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ColabManager:
    def __init__(
        self,
        config: Config,
        *,
        context: Any = None,
        logger: Any = None,
        executor: Optional[Executor] = None,
    ) -> None:
        self.config = config
        self.context = context
        self.logger = logger
        self.state_machine = StateMachine(State.STOPPED)
        self.state = State.STOPPED
        self._start_lock = asyncio.Lock()
        self._operation_lock = asyncio.Lock()
        self._ready_event = asyncio.Event()
        self._semaphore = asyncio.Semaphore(max(1, config.get_int("max_concurrent_commands", 2)))
        self._active_foreground = 0
        self._loops: list[asyncio.Task] = []
        self._closing = False

        self.last_activity = time.time()
        self.session_started_at: Optional[float] = None
        self.last_health: Optional[float] = None
        self.heartbeat_failures = 0
        self.last_error: Optional[str] = None
        self._max_warned = False
        self._max_exceeded_at: Optional[float] = None
        self._shells: set[str] = set()
        self._pending_specs: dict[str, dict[str, Any]] = {}
        self._drive_task: Optional[asyncio.Task] = None

        self.installer = ColabCliInstaller(config, logger)
        if executor is None:
            executor = self._build_executor()
        self.executor = executor
        self.security = SecurityPolicy(config)
        self.audit = AuditLogger(config.audit_path, secrets_provider=self._secrets)
        self.approvals = ApprovalManager(
            config.approvals_path,
            default_timeout=float(config.get_int("approval_timeout_seconds", 300)),
        )
        self.notifier = Notifier(config, context=context, logger=logger)
        self.tasks = TaskManager(config.data_dir)
        self.files = FileManager(config, self.security, self.executor, self.audit)
        self.drive = DriveMountManager(
            config,
            self.installer,
            lambda: self.executor,
            notifier=self.notifier,
            audit=self.audit,
            logger=self.logger,
        )

    def _build_executor(self) -> Executor:
        mode = self.config.execution_mode
        if mode == "ssh":
            from .adapters.ssh import SSHAdapter

            return SSHAdapter(self.config, self.installer, self.logger)
        if mode == "daemon":
            from .adapters.daemon import DaemonAdapter

            return DaemonAdapter(self.config, self.installer, self.logger)
        from .adapters.cli import CLIAdapter

        return CLIAdapter(self.config, self.installer, self.logger)

    def _secrets(self) -> list[str]:
        values = [
            self.config.get_str("service_api_key"),
            self.config.get_str("proxy_url"),
        ]
        env_name = self.config.get_str("tailscale_auth_key_env", "TAILSCALE_AUTH_KEY")
        if env_name and os.environ.get(env_name):
            values.append(os.environ.get(env_name, ""))
        return [v for v in values if v]

    def _log(self, method: str, msg: str, *args, **kwargs) -> None:
        if not self.logger:
            return
        try:
            getattr(self.logger, method)(msg, *args, **kwargs)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # State helpers
    # ------------------------------------------------------------------
    def _set_state(self, target: State) -> None:
        self.state_machine.force_set(target)
        self.state = target

    async def _transition(self, target: State, reason: str = "") -> None:
        await self.state_machine.transition(target, reason)
        self.state = target

    def _update_activity(self) -> None:
        self.last_activity = time.time()

    def _idle_limit_seconds(self) -> float:
        return max(1, self.config.get_int("idle_timeout_minutes", 30)) * 60.0

    def _max_session_seconds(self) -> float:
        return max(1, self.config.get_int("max_session_minutes", 300)) * 60.0

    def status_dict(self) -> dict[str, Any]:
        now = time.time()
        running_bg = self.tasks.running_background()
        idle_expires = 0.0
        if self.state in (State.READY,):
            idle_expires = max(0.0, self._idle_limit_seconds() - (now - self.last_activity))
        uptime = int(now - self.session_started_at) if self.session_started_at else 0
        return {
            "ok": True,
            "state": self.state.value,
            "session_name": self.config.get_str("session_name", "astrbot-worker"),
            "execution_mode": self.config.execution_mode,
            "connection": self.executor.name,
            "cwd": "/content",
            "last_activity": self.last_activity,
            "idle_expires_in_seconds": round(idle_expires, 1),
            "background_tasks": len(running_bg),
            "total_tasks_known": len(self.tasks.tasks),
            "active_shells": len(self._shells),
            "uptime_seconds": uptime,
            "last_health": self.last_health,
            "heartbeat_failures": self.heartbeat_failures,
            "last_error": self.last_error,
            "colab_cli": self.installer.public_status(),
            "pending_approvals": len(self.approvals.list_pending()),
            "drive": self.drive.status(),
            "security_mode": self.config.security_mode,
            "max_session_seconds": self._max_session_seconds(),
            "idle_timeout_seconds": self._idle_limit_seconds(),
        }

    # ------------------------------------------------------------------
    # Start / stop / restart / health
    # ------------------------------------------------------------------
    async def ensure_ready(self) -> dict[str, Any]:
        if self.state in (State.READY, State.BUSY):
            return {"ok": True, "state": self.state.value}
        if self.state == State.STARTING:
            timeout = float(self.config.get_int("startup_timeout_seconds", 180)) + 5
            try:
                await asyncio.wait_for(self._ready_event.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                raise ColabError(ErrorCode.START_FAILED, "等待 Colab 启动超时")
            if self.state in (State.READY, State.BUSY):
                return {"ok": True, "state": self.state.value}
            raise ColabError(ErrorCode.START_FAILED, self.last_error or "Colab 未就绪")
        async with self._start_lock:
            if self.state in (State.READY, State.BUSY):
                return {"ok": True, "state": self.state.value}
            if self.state == State.STARTING:
                await self._ready_event.wait()
                if self.state in (State.READY, State.BUSY):
                    return {"ok": True, "state": self.state.value}
                raise ColabError(ErrorCode.START_FAILED, self.last_error or "Colab 未就绪")
            return await self._start_locked()

    async def _start_locked(self) -> dict[str, Any]:
        self._ready_event.clear()
        self._set_state(State.STARTING)
        self.last_error = None
        wait_for_event = False
        try:
            await self.installer.wait_ready()
            result = await self.executor.start_session()
            ok, msg = await self.executor.health_check()
            if not ok:
                raise ColabError(ErrorCode.START_FAILED, f"启动后健康检查失败: {msg}")
            now = time.time()
            self.session_started_at = now
            self.last_activity = now
            self.last_health = now
            self.heartbeat_failures = 0
            self._max_warned = False
            self._max_exceeded_at = None
            await self.drive.on_session_started()
            self._set_state(State.READY)
            self._ready_event.set()
            if self.config.get_bool("auto_mount_drive", True):
                if self._drive_task is None or self._drive_task.done():
                    self._drive_task = asyncio.create_task(self._auto_mount_drive())
            await self.audit.log(
                "session_start",
                session=self.config.get_str("session_name", "astrbot-worker"),
                mode=self.config.execution_mode,
                result=result,
            )
            await self.notifier.send_admin(
                f"Colab 会话已启动: {self.config.get_str('session_name', 'astrbot-worker')} "
                f"({self.config.execution_mode})"
            )
            return {"ok": True, "state": State.READY.value, **result}
        except ColabError as exc:
            self.last_error = exc.message
            self._set_state(State.ERROR)
            self._ready_event.set()
            await self.audit.log("session_start_failed", error_code=exc.code, message=exc.message)
            await self.notifier.send_admin(f"Colab 启动失败 [{exc.code}]: {exc.message}")
            raise
        except Exception as exc:
            err = ColabError(ErrorCode.START_FAILED, f"启动失败: {redact_text(str(exc))}")
            self.last_error = err.message
            self._set_state(State.ERROR)
            self._ready_event.set()
            await self.audit.log("session_start_failed", error_code=err.code, message=err.message)
            await self.notifier.send_admin(f"Colab 启动失败: {err.message}")
            raise err from exc

    async def start(self, gpu_type: str | None = None, force: bool = False) -> dict[str, Any]:
        if gpu_type is not None and str(gpu_type).strip():
            self.config.raw["gpu_type"] = str(gpu_type).strip()
        if force and self.state != State.STOPPED:
            await self.stop(force=True, reason="start_force")
        await self.ensure_ready()
        return self.status_dict()

    async def stop(self, force: bool = False, reason: str = "manual") -> dict[str, Any]:
        async with self._operation_lock:
            if self.state == State.STOPPED:
                return {"ok": True, "state": State.STOPPED.value, "message": "会话已停止"}
            running = self.tasks.running_background()
            if running and not force:
                return {
                    "ok": False,
                    "error_code": ErrorCode.TASKS_RUNNING.value,
                    "error": ErrorCode.TASKS_RUNNING.value,
                    "message": "存在运行中的后台任务，请使用 force=true 确认强制停止",
                    "tasks": [t.to_public_dict() for t in running],
                }
            if running and force:
                for rec in running:
                    await self._save_task_logs(rec.task_id)
                    try:
                        await self.executor.kill_task(rec.task_id)
                    except Exception:
                        pass
                    await self.tasks.update(
                        rec.task_id, status="killed", finished_at=time.time(), exit_code=-15
                    )
                await self.notifier.send_admin(
                    f"强制停止 Colab，已终止 {len(running)} 个后台任务 ({reason})"
                )
            self._ready_event.clear()
            self._set_state(State.STOPPING)
            if self._drive_task is not None and not self._drive_task.done():
                self._drive_task.cancel()
                try:
                    await self._drive_task
                except (asyncio.CancelledError, Exception):
                    pass
            try:
                await self.drive.on_session_stopped()
            except Exception:
                self._log("debug", "[colab-worker] drive cleanup error", exc_info=True)
            try:
                await self.executor.stop_session()
            except Exception as exc:
                self.last_error = redact_text(str(exc))
                self._set_state(State.ERROR)
                await self.audit.log("session_stop_failed", reason=reason, error=self.last_error)
                raise ColabError(ErrorCode.ADAPTER_ERROR, f"停止失败: {self.last_error}") from exc
            self._set_state(State.STOPPED)
            self.session_started_at = None
            self._shells.clear()
            self._max_exceeded_at = None
            self._max_warned = False
            await self.audit.log("session_stop", reason=reason, force=force)
            await self.notifier.send_admin(f"Colab 会话已停止 ({reason})")
            return {"ok": True, "state": State.STOPPED.value}

    async def restart(self, force: bool = False) -> dict[str, Any]:
        await self.stop(force=force, reason="restart")
        return await self.start()

    async def health(self) -> dict[str, Any]:
        if self.state in (State.STOPPED,):
            return {
                "ok": True,
                "healthy": False,
                "state": self.state.value,
                "message": "会话未启动",
                "colab_cli": self.installer.public_status(),
            }
        try:
            ok, msg = await self.executor.health_check()
        except Exception as exc:
            ok, msg = False, redact_text(str(exc))
        self.last_health = time.time()
        if ok:
            self.heartbeat_failures = 0
        else:
            self.heartbeat_failures += 1
            self.last_error = msg
        await self.audit.log("health", healthy=ok, message=msg, state=self.state.value)
        return {
            "ok": ok,
            "healthy": ok,
            "state": self.state.value,
            "message": msg,
            "last_health": self.last_health,
            "heartbeat_failures": self.heartbeat_failures,
        }

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    def _normalize_exec_args(
        self,
        *,
        command: str,
        cwd: Optional[str],
        timeout_seconds: Optional[int],
        env: Optional[dict[str, Any]],
        background: bool,
        shell: str,
        max_output_chars: Optional[int],
    ) -> dict[str, Any]:
        if not isinstance(command, str) or not command.strip():
            raise ColabError(ErrorCode.INVALID_ARGUMENT, "command 不能为空")
        cwd_val = (cwd or "/content").strip()
        default_timeout = self.config.get_int("command_default_timeout_seconds", 60)
        max_timeout = self.config.get_int("command_max_timeout_seconds", 600)
        timeout_val = int(timeout_seconds if timeout_seconds is not None else default_timeout)
        timeout_val = max(1, min(timeout_val, max(1, max_timeout)))
        env_norm: dict[str, str] = {}
        if env:
            if not isinstance(env, dict):
                raise ColabError(ErrorCode.INVALID_ARGUMENT, "env 必须是对象")
            for k, v in env.items():
                key = str(k)
                if not ENV_KEY_RE.match(key):
                    raise ColabError(ErrorCode.INVALID_ARGUMENT, f"非法环境变量名: {key}")
                env_norm[key] = "" if v is None else str(v)
        max_out = int(max_output_chars if max_output_chars is not None else self.config.get_int("max_output_chars", 20000))
        max_out = max(200, min(max_out, 200000))
        return {
            "command": command,
            "cwd": cwd_val,
            "timeout_seconds": timeout_val,
            "env": env_norm,
            "background": bool(background),
            "shell": (shell or "/bin/bash").strip(),
            "max_output_chars": max_out,
        }

    async def exec_command(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout_seconds: int | None = None,
        env: dict[str, Any] | None = None,
        background: bool = False,
        shell: str = "/bin/bash",
        max_output_chars: int | None = None,
        actor_id: str = "",
        actor_name: str = "",
        actor_umo: str = "",
        is_admin: bool = False,
    ) -> dict[str, Any]:
        if actor_umo:
            self.notifier.remember_umo(actor_umo)
        try:
            spec = self._normalize_exec_args(
                command=command,
                cwd=cwd,
                timeout_seconds=timeout_seconds,
                env=env,
                background=background,
                shell=shell,
                max_output_chars=max_output_chars,
            )
        except ColabError as exc:
            result = exc.to_dict()
            result.update(self._empty_exec_fields())
            return result

        decision = self.security.check_command(
            spec["command"], is_admin=is_admin, cwd=spec["cwd"]
        )
        if not decision.allowed:
            await self.audit.log(
                "exec_denied",
                actor_id=actor_id,
                actor_name=actor_name,
                command=spec["command"],
                cwd=spec["cwd"],
                security_mode=self.config.security_mode,
                allowed=False,
                denied_reason=decision.reasons,
                error_code=decision.error_code,
            )
            if decision.reasons:
                await self.notifier.send_admin(
                    f"命令被拒绝（{actor_name or actor_id or '未知'}）: {command}\n"
                    f"原因: {'; '.join(decision.reasons)}"
                )
            result = {
                "ok": False,
                "error_code": decision.error_code or ErrorCode.COMMAND_BLOCKED.value,
                "error": "; ".join(decision.reasons) or "命令被拒绝",
                "message": "; ".join(decision.reasons) or "命令被拒绝",
                "status": "blocked",
            }
            result.update(self._empty_exec_fields())
            return result

        if decision.needs_approval:
            approval = await self.approvals.create(
                command=spec["command"],
                cwd=spec["cwd"],
                sender_id=actor_id,
                sender_name=actor_name,
                umo=actor_umo,
                reasons=decision.reasons,
                env_keys=public_env_keys(spec["env"]),
                extra={
                    "timeout_seconds": spec["timeout_seconds"],
                    "background": spec["background"],
                    "shell": spec["shell"],
                    "max_output_chars": spec["max_output_chars"],
                },
            )
            self._pending_specs[approval.approval_id] = {
                **spec,
                "actor_id": actor_id,
                "actor_name": actor_name,
                "actor_umo": actor_umo,
                "is_admin": is_admin,
            }
            await self.notifier.ask_approval(approval)
            await self.audit.log(
                "exec_pending_approval",
                actor_id=actor_id,
                actor_name=actor_name,
                approval_id=approval.approval_id,
                command=spec["command"],
                cwd=spec["cwd"],
                reasons=decision.reasons,
                security_mode=self.config.security_mode,
                allowed=True,
                pending=True,
            )
            result = {
                "ok": False,
                "error_code": ErrorCode.APPROVAL_REQUIRED.value,
                "error": "危险命令需要管理员确认",
                "status": "pending_approval",
                "approval_id": approval.approval_id,
                "risk_reasons": decision.reasons,
                "message": f"等待管理员确认: /colab approve {approval.approval_id}",
            }
            result.update(self._empty_exec_fields())
            return result

        if decision.warning:
            self._log("warning", "[colab-worker] %s", decision.warning)
        return await self._execute_allowed(
            spec,
            actor_id=actor_id,
            actor_name=actor_name,
            actor_umo=actor_umo,
            extra_audit={"warning": decision.warning},
        )

    @staticmethod
    def _empty_exec_fields() -> dict[str, Any]:
        return {
            "exit_code": None,
            "stdout": "",
            "stderr": "",
            "duration_ms": 0,
            "truncated": False,
            "background_task_id": None,
        }

    async def _execute_allowed(
        self,
        spec: dict[str, Any],
        *,
        actor_id: str,
        actor_name: str,
        actor_umo: str,
        extra_audit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        await self.ensure_ready()
        self._update_activity()
        command = spec["command"]
        cwd = spec["cwd"]
        background = bool(spec["background"])

        if background:
            task_id = self.tasks.new_id("task")
            try:
                await self.tasks.create(
                    task_id=task_id,
                    command=command,
                    cwd=cwd,
                    background=True,
                    owner_umo=actor_umo,
                    actor_id=actor_id,
                    actor_name=actor_name,
                    status="running",
                )
                async with self._semaphore:
                    await self.executor.start_background(
                        task_id,
                        command,
                        cwd=cwd,
                        env=spec["env"],
                        shell=spec["shell"],
                    )
                await self.audit.log(
                    "exec",
                    actor_id=actor_id,
                    actor_name=actor_name,
                    command=command,
                    cwd=cwd,
                    background=True,
                    task_id=task_id,
                    allowed=True,
                    security_mode=self.config.security_mode,
                    **(extra_audit or {}),
                )
                return {
                    "ok": True,
                    "exit_code": 0,
                    "stdout": "",
                    "stderr": "",
                    "duration_ms": 0,
                    "truncated": False,
                    "background_task_id": task_id,
                    "task_id": task_id,
                    "status": "running",
                    "error": None,
                }
            except Exception as exc:
                err = exc if isinstance(exc, ColabError) else ColabError(
                    ErrorCode.ADAPTER_ERROR, redact_text(str(exc))
                )
                await self.tasks.update(
                    task_id,
                    status="failed",
                    finished_at=time.time(),
                    error=err.message,
                )
                await self.audit.log(
                    "exec_background_failed",
                    actor_id=actor_id,
                    actor_name=actor_name,
                    command=command,
                    cwd=cwd,
                    error_code=err.code,
                    error=err.message,
                )
                result = err.to_dict()
                result.update(self._empty_exec_fields())
                result["background_task_id"] = task_id
                return result

        task_id = self.tasks.new_id("fg")
        await self.tasks.create(
            task_id=task_id,
            command=command,
            cwd=cwd,
            background=False,
            owner_umo=actor_umo,
            actor_id=actor_id,
            actor_name=actor_name,
            status="running",
        )
        async with self._semaphore:
            self._active_foreground += 1
            if self.state == State.READY:
                await self._transition(State.BUSY, "exec")
            try:
                res = await self.executor.run_foreground(
                    command,
                    cwd=cwd,
                    timeout=float(spec["timeout_seconds"]),
                    env=spec["env"],
                    shell=spec["shell"],
                    max_output_chars=spec["max_output_chars"],
                )
            except asyncio.CancelledError:
                await self.tasks.update(
                    task_id,
                    status="killed",
                    finished_at=time.time(),
                    error="cancelled",
                )
                await self.audit.log(
                    "exec_cancelled",
                    actor_id=actor_id,
                    actor_name=actor_name,
                    command=command,
                    cwd=cwd,
                    task_id=task_id,
                    error_code=ErrorCode.COMMAND_CANCELLED.value,
                    allowed=True,
                )
                raise
            except ColabError as exc:
                res = ExecResult(
                    ok=False,
                    exit_code=None,
                    error=exc.message,
                    error_code=exc.code,
                    duration_ms=0,
                )
            except Exception as exc:
                res = ExecResult(
                    ok=False,
                    exit_code=None,
                    error=redact_text(str(exc)),
                    error_code=ErrorCode.ADAPTER_ERROR.value,
                    duration_ms=0,
                )
            finally:
                self._active_foreground = max(0, self._active_foreground - 1)
                if self._active_foreground == 0 and self.state == State.BUSY:
                    await self._transition(State.READY, "exec_done")
                self._update_activity()

        await self.tasks.write_log(task_id, res.stdout, res.stderr)
        final_status = "exited" if res.exit_code == 0 else (
            "killed" if res.error_code == ErrorCode.COMMAND_CANCELLED.value else "failed"
        )
        if res.ok and res.exit_code == 0:
            final_status = "exited"
        await self.tasks.update(
            task_id,
            status=final_status,
            finished_at=time.time(),
            exit_code=res.exit_code,
            stdout=res.stdout,
            stderr=res.stderr,
            truncated=res.truncated,
            error=res.error,
        )
        await self.audit.log(
            "exec",
            actor_id=actor_id,
            actor_name=actor_name,
            command=command,
            cwd=cwd,
            background=False,
            task_id=task_id,
            exit_code=res.exit_code,
            duration_ms=res.duration_ms,
            truncated=res.truncated,
            allowed=True,
            error_code=res.error_code,
            security_mode=self.config.security_mode,
            **(extra_audit or {}),
        )
        out = res.to_dict()
        out["task_id"] = task_id
        out.setdefault("status", "exited" if res.exit_code == 0 else "failed")
        return out

    # ------------------------------------------------------------------
    # Approvals
    # ------------------------------------------------------------------
    async def approve_approval(self, approval_id: str, admin: str) -> dict[str, Any]:
        req = await self.approvals.approve(approval_id, admin)
        spec = self._pending_specs.pop(approval_id, None)
        if spec is None:
            await self.approvals.update_status(
                approval_id, "failed", {"ok": False, "error": "审批对应的命令参数已丢失（可能插件重启）"}
            )
            await self.notifier.send_admin(f"审批 {approval_id} 参数丢失，无法执行")
            return {"ok": False, "error": "审批参数丢失"}
        await self.approvals.update_status(approval_id, "executing")
        await self.audit.log(
            "approval_approved",
            approval_id=approval_id,
            admin=admin,
            command=spec["command"],
        )
        task = asyncio.create_task(self._run_approved(approval_id, req, spec))
        self._loops.append(task)
        return {"ok": True, "approval_id": approval_id, "status": "approved", "executing": True}

    async def deny_approval(self, approval_id: str, admin: str) -> dict[str, Any]:
        req = await self.approvals.deny(approval_id, admin)
        self._pending_specs.pop(approval_id, None)
        await self.audit.log(
            "approval_denied",
            approval_id=approval_id,
            admin=admin,
            command=req.command,
        )
        await self.notifier.send_admin(f"已拒绝危险命令审批 {approval_id}: {req.command}")
        return {"ok": True, "approval_id": approval_id, "status": req.status}

    async def _run_approved(
        self,
        approval_id: str,
        req: ApprovalRequest,
        spec: dict[str, Any],
    ) -> None:
        try:
            result = await self._execute_allowed(
                spec,
                actor_id=spec.get("actor_id", req.sender_id),
                actor_name=spec.get("actor_name", req.sender_name),
                actor_umo=spec.get("actor_umo", req.umo),
                extra_audit={"approved_by": req.decided_by, "approval_id": approval_id},
            )
            await self.approvals.update_status(
                approval_id,
                "done" if result.get("ok") else "failed",
                {
                    "ok": result.get("ok"),
                    "exit_code": result.get("exit_code"),
                    "status": result.get("status"),
                    "background_task_id": result.get("background_task_id"),
                    "error": result.get("error"),
                    "error_code": result.get("error_code"),
                },
            )
            summary = (
                f"审批 {approval_id} 已执行: exit_code={result.get('exit_code')} "
                f"background_task_id={result.get('background_task_id')} error={result.get('error')}"
            )
            await self.notifier.send_admin(summary)
            if req.umo:
                await self.notifier.send_to(req.umo, summary)
        except Exception as exc:
            msg = redact_text(str(exc))
            await self.approvals.update_status(
                approval_id, "failed", {"ok": False, "error": msg}
            )
            await self.notifier.send_admin(f"审批 {approval_id} 执行失败: {msg}")

    # ------------------------------------------------------------------
    # Tasks / logs
    # ------------------------------------------------------------------
    async def _refresh_task(self, rec: TaskRecord) -> TaskRecord:
        if not rec.background or rec.status not in ("queued", "running"):
            return rec
        try:
            st = await self.executor.task_status(rec.task_id)
        except Exception:
            return rec
        status = str(st.get("status") or rec.status)
        if status != rec.status:
            rec = await self.tasks.update(
                rec.task_id,
                status=status,
                exit_code=st.get("exit_code"),
                finished_at=time.time() if status in ("exited", "killed", "failed") else None,
            ) or rec
        return rec

    async def list_tasks(self) -> dict[str, Any]:
        for rec in list(self.tasks.tasks.values()):
            await self._refresh_task(rec)
        return {
            "ok": True,
            "tasks": [t.to_public_dict() for t in self.tasks.list()],
        }

    async def _save_task_logs(self, task_id: str) -> None:
        try:
            text = await self.executor.task_logs(task_id, tail=1000)
        except Exception:
            text = ""
        if text:
            await self.tasks.write_log(task_id, stdout=text)

    async def task_logs(self, task_id: str, tail: int = 100, timeout_seconds: int | None = None) -> dict[str, Any]:
        rec = await self.tasks.get(task_id)
        if not rec:
            raise ColabError(ErrorCode.TASK_NOT_FOUND, f"任务不存在: {task_id}")
        self._update_activity()
        try:
            rec = await self._refresh_task(rec)
        except Exception:
            pass
        text = ""
        if rec.background:
            try:
                text = await self.executor.task_logs(task_id, tail=max(1, int(tail)))
                if text:
                    await self.tasks.write_log(task_id, stdout=text)
            except Exception:
                text = ""
        if not text:
            text = self.tasks.read_log_tail(task_id, tail=max(1, int(tail)))
        await self.audit.log("task_logs", task_id=task_id, tail=tail)
        return {
            "ok": True,
            "task_id": task_id,
            "status": rec.status,
            "exit_code": rec.exit_code,
            "logs": text,
            "log_path": rec.log_path,
            "truncated": rec.truncated,
        }

    async def kill_task(self, task_id: str, signal: str = "TERM") -> dict[str, Any]:
        rec = await self.tasks.get(task_id)
        if not rec:
            raise ColabError(ErrorCode.TASK_NOT_FOUND, f"任务不存在: {task_id}")
        self._update_activity()
        ok = False
        try:
            ok = await self.executor.kill_task(task_id, signal=signal)
        except Exception:
            ok = False
        if not ok:
            raise ColabError(ErrorCode.TASK_KILL_FAILED, f"终止任务失败: {task_id}")
        rec = await self.tasks.update(
            task_id, status="killed", finished_at=time.time(), exit_code=-15
        )
        await self.audit.log("task_kill", task_id=task_id, signal=signal)
        return {"ok": True, "task_id": task_id, "status": rec.status if rec else "killed"}

    # ------------------------------------------------------------------
    # Files
    # ------------------------------------------------------------------
    async def upload_file(self, local_path: str, remote_path: str, *, actor_id: str = "", actor_name: str = "") -> dict[str, Any]:
        await self.ensure_ready()
        self._update_activity()
        try:
            result = await self.files.upload(local_path, remote_path)
            await self.audit.log("upload", actor_id=actor_id, actor_name=actor_name, **result)
            return result
        except ColabError as exc:
            await self.audit.log(
                "upload_denied",
                actor_id=actor_id,
                actor_name=actor_name,
                local_path=local_path,
                remote_path=remote_path,
                error_code=exc.code,
                error=exc.message,
            )
            raise

    async def download_file(self, remote_path: str, local_name: str | None = None, *, actor_id: str = "", actor_name: str = "") -> dict[str, Any]:
        await self.ensure_ready()
        self._update_activity()
        try:
            result = await self.files.download(remote_path, local_name)
            await self.audit.log("download", actor_id=actor_id, actor_name=actor_name, **result)
            return result
        except ColabError as exc:
            await self.audit.log(
                "download_denied",
                actor_id=actor_id,
                actor_name=actor_name,
                remote_path=remote_path,
                error_code=exc.code,
                error=exc.message,
            )
            raise

    # ------------------------------------------------------------------
    # Shell (tmux)
    # ------------------------------------------------------------------
    async def shell_start(self, shell_id: str, cwd: str = "/content") -> dict[str, Any]:
        await self.ensure_ready()
        self._update_activity()
        if not self.security.is_remote_path_allowed(cwd):
            raise ColabError(ErrorCode.PATH_FORBIDDEN, f"工作目录不允许: {cwd}")
        result = await self.executor.shell_start(shell_id, cwd=cwd)
        self._shells.add(shell_id)
        await self.audit.log("shell_start", shell_id=shell_id, cwd=cwd)
        return result

    async def shell_send(self, shell_id: str, text: str, enter: bool = True) -> dict[str, Any]:
        await self.ensure_ready()
        self._update_activity()
        result = await self.executor.shell_send(shell_id, text, enter=enter)
        await self.audit.log("shell_send", shell_id=shell_id, text=redact_text(text))
        return result

    async def shell_capture(self, shell_id: str, lines: int = 200) -> dict[str, Any]:
        await self.ensure_ready()
        self._update_activity()
        return await self.executor.shell_capture(shell_id, lines=lines)

    async def shell_kill(self, shell_id: str) -> dict[str, Any]:
        await self.ensure_ready()
        self._update_activity()
        result = await self.executor.shell_kill(shell_id)
        self._shells.discard(shell_id)
        await self.audit.log("shell_kill", shell_id=shell_id, result=result)
        return result

    # ------------------------------------------------------------------
    # Google Drive mount
    # ------------------------------------------------------------------
    async def _notify_drive_status(self, status: dict[str, Any], *, auto: bool = False) -> None:
        state = status.get("state")
        path = status.get("mount_path") or self.config.get_str("drive_mount_path", "/content/drive")
        if state == "waiting_auth":
            url = status.get("auth_url") or ""
            await self.notifier.send_admin(
                f"Google Drive 需要授权挂载到 {path}。\n"
                f"授权链接: {url}\n"
                "完成浏览器授权后，在插件页面 Drive 卡片点击“已完成授权，继续挂载”。"
            )
        elif state == "mounted":
            await self.notifier.send_admin(f"Google Drive 已挂载到 {path}")
        elif state == "failed":
            err = status.get("last_error") or "未知错误"
            await self.notifier.send_admin(f"Google Drive 挂载失败: {err}")

    async def _auto_mount_drive(self) -> None:
        try:
            path = self.config.get_str("drive_mount_path", "/content/drive") or "/content/drive"
            status = await self.drive.start(path, auto=True)
            await self._notify_drive_status(status, auto=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            msg = redact_text(str(exc))
            await self.audit.log("drive_auto_mount_failed", error=msg)
            await self.notifier.send_admin(f"Google Drive 自动挂载失败: {msg}")

    async def drive_mount(self, path: Optional[str] = None) -> dict[str, Any]:
        await self.ensure_ready()
        self._update_activity()
        result = await self.drive.start(path, auto=False)
        await self._notify_drive_status(result)
        return result

    async def drive_confirm(self, job_id: Optional[str] = None) -> dict[str, Any]:
        self._update_activity()
        result = await self.drive.confirm(job_id)
        if result.get("state") == "mounted":
            await self._notify_drive_status(result)
        elif result.get("state") == "failed":
            await self._notify_drive_status(result)
        return result

    async def drive_cancel(self) -> dict[str, Any]:
        return await self.drive.cancel()

    # ------------------------------------------------------------------
    # Housekeeping
    # ------------------------------------------------------------------
    def start_background_loops(self) -> None:
        if self._loops:
            return
        self._loops.append(asyncio.create_task(self._keepalive_loop(), name="colab-keepalive"))
        self._loops.append(asyncio.create_task(self._housekeeping_loop(), name="colab-housekeeping"))
        self._loops.append(asyncio.create_task(self._approval_expiry_loop(), name="colab-approval-expiry"))

    async def stop_background_loops(self) -> None:
        self._closing = True
        for task in list(self._loops):
            task.cancel()
        for task in list(self._loops):
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._loops.clear()

    async def handle_heartbeat_once(self) -> bool:
        """Run one heartbeat check and apply failure/rebuild policy."""
        if self.state not in (State.READY, State.BUSY):
            return False
        try:
            ok, msg = await self.executor.health_check()
        except Exception as exc:
            ok, msg = False, redact_text(str(exc))
        self.last_health = time.time()
        if ok:
            self.heartbeat_failures = 0
            return True
        self.heartbeat_failures += 1
        self.last_error = msg
        await self.audit.log(
            "heartbeat_failed",
            failures=self.heartbeat_failures,
            message=msg,
            state=self.state.value,
        )
        retries = max(1, self.config.get_int("heartbeat_retries", 3))
        if self.heartbeat_failures < retries:
            return False
        running = self.tasks.running_background()
        if running:
            await self.notifier.send_admin(
                f"Colab 心跳连续失败 {self.heartbeat_failures} 次，但仍有 "
                f"{len(running)} 个后台任务；为避免打断任务暂不重建，请管理员关注。"
            )
            # Avoid spamming: reset counter but keep trying.
            self.heartbeat_failures = 0
            return False
        self._set_state(State.ERROR)
        await self.notifier.send_admin(
            f"Colab 心跳连续失败，进入 ERROR 并尝试重建: {msg}"
        )
        await self.audit.log("session_rebuild_trigger", reason="heartbeat_failed")
        try:
            async with self._start_lock:
                await self._start_locked()
            return True
        except Exception:
            self._log("error", "[colab-worker] 自动重建失败", exc_info=True)
            return False

    async def _keepalive_loop(self) -> None:
        try:
            while not self._closing:
                interval = max(5, self.config.get_int("keepalive_interval_seconds", 90))
                await asyncio.sleep(interval)
                await self.handle_heartbeat_once()
        except asyncio.CancelledError:
            return

    async def _approval_expiry_loop(self) -> None:
        try:
            while not self._closing:
                await asyncio.sleep(5)
                expired = await self.approvals.expire_due()
                for req in expired:
                    self._pending_specs.pop(req.approval_id, None)
                    await self.audit.log(
                        "approval_expired", approval_id=req.approval_id, command=req.command
                    )
                    await self.notifier.send_admin(
                        f"危险命令审批已过期: {req.approval_id}\n{req.command}"
                    )
        except asyncio.CancelledError:
            return

    async def _housekeeping_loop(self) -> None:
        try:
            while not self._closing:
                await asyncio.sleep(5)
                try:
                    await self.reclaim_idle_if_needed()
                except Exception:
                    self._log("debug", "[colab-worker] idle reclaim error", exc_info=True)
                try:
                    await self.check_max_session()
                except Exception:
                    self._log("debug", "[colab-worker] max session check error", exc_info=True)
        except asyncio.CancelledError:
            return

    async def reclaim_idle_if_needed(self, now: float | None = None) -> bool:
        now = now if now is not None else time.time()
        if self.state != State.READY:
            return False
        idle_for = now - self.last_activity
        if idle_for < self._idle_limit_seconds():
            return False
        running = self.tasks.running_background()
        force_cfg = self.config.get_bool("force_reclaim_with_tasks", False)
        if (running or self._shells) and not force_cfg:
            return False
        if running:
            for rec in running:
                await self._save_task_logs(rec.task_id)
            await self.notifier.send_admin(
                f"Colab 空闲回收（force_reclaim_with_tasks=true），将终止 {len(running)} 个后台任务"
            )
        else:
            await self.notifier.send_admin("Colab 会话空闲超过限制，自动回收")
        await self.audit.log(
            "idle_reclaim",
            idle_seconds=idle_for,
            running_tasks=len(running),
            force=bool(running),
        )
        await self.stop(force=True, reason="idle_timeout")
        return True

    async def check_max_session(self, now: float | None = None) -> bool:
        if self.state not in (State.READY, State.BUSY) or self.session_started_at is None:
            return False
        now = now if now is not None else time.time()
        elapsed = now - self.session_started_at
        limit = self._max_session_seconds()
        if elapsed >= limit * 0.8 and not self._max_warned:
            self._max_warned = True
            await self.notifier.send_admin(
                f"Colab 会话已运行 {int(elapsed // 60)} 分钟，接近最大时长限制 "
                f"{int(limit // 60)} 分钟"
            )
            await self.audit.log("max_session_warning", elapsed=elapsed, limit=limit)
        if elapsed < limit:
            return False
        if self._max_exceeded_at is None:
            self._max_exceeded_at = now
            running = self.tasks.running_background()
            for rec in running:
                await self._save_task_logs(rec.task_id)
            await self.notifier.send_admin(
                f"Colab 会话超过最大时长 {int(limit // 60)} 分钟，准备回收并重建；"
                f"当前后台任务 {len(running)} 个，日志已保存。"
            )
            await self.audit.log(
                "max_session_exceeded",
                elapsed=elapsed,
                limit=limit,
                running_tasks=len(running),
            )
            if running:
                grace = max(0, self.config.get_int("max_session_grace_seconds", 60))
                if now - self._max_exceeded_at < grace:
                    return False
        grace = max(0, self.config.get_int("max_session_grace_seconds", 60))
        if now - self._max_exceeded_at < grace:
            return False
        await self.stop(force=True, reason="max_session_duration")
        # Rebuild on demand after max duration recycle.
        try:
            await self.start()
        except Exception:
            pass
        return True

    async def close(self) -> None:
        await self.stop_background_loops()
        if self._drive_task is not None and not self._drive_task.done():
            self._drive_task.cancel()
            try:
                await self._drive_task
            except (asyncio.CancelledError, Exception):
                pass
        try:
            await self.drive.close()
        except Exception:
            pass
        try:
            await self.executor.close()
        except Exception:
            pass
