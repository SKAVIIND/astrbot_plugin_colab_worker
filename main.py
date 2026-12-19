"""AstrBot plugin: remote Google Colab Bash worker."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register

from .colab_worker import PLUGIN_NAME
from .colab_worker.config import Config
from .colab_worker.manager import ColabManager
from .colab_worker.models import ColabError, ErrorCode
from .colab_worker.oauth import OAuthLoginManager
from .colab_worker.redaction import redact_text
from .colab_worker.tools import build_tools


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on", "force", "--force", "是")


@register(
    PLUGIN_NAME,
    "SKAVIIND",
    "远程 Google Colab 通用 Bash/文件/长任务工作节点",
    "0.1.0",
)
class ColabWorkerPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.context = context
        self.config = config or {}
        data_dir = self._plugin_data_dir()
        self.cfg = Config(self.config, data_dir)
        self.manager = ColabManager(
            self.cfg,
            context=context,
            logger=logger,
        )
        self.oauth = OAuthLoginManager(
            self.cfg,
            logger=logger,
            audit=self.manager.audit,
        )
        self._register_web_apis()
        self._register_tools()

    @staticmethod
    def _plugin_data_dir() -> Path:
        try:
            return Path(StarTools.get_data_dir(PLUGIN_NAME))
        except Exception:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            return Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME

    def _register_tools(self) -> None:
        try:
            self.context.add_llm_tools(*build_tools(self.manager))
        except Exception:
            logger.error("[colab-worker] 注册 LLM 工具失败", exc_info=True)

    def _register_web_apis(self) -> None:
        register_api = getattr(self.context, "register_web_api", None)
        if not callable(register_api):
            return
        base = f"/{PLUGIN_NAME}"

        def reg(path: str, handler, methods: list[str], desc: str) -> None:
            try:
                register_api(f"{base}/{path}", handler, methods, desc)
            except Exception:
                logger.debug("[colab-worker] register_web_api failed: %s", path, exc_info=True)

        reg("status", self.api_status, ["GET"], "Colab worker status")
        reg("start", self.api_start, ["POST"], "Start/recreate Colab session")
        reg("stop", self.api_stop, ["POST"], "Stop Colab session")
        reg("restart", self.api_restart, ["POST"], "Restart Colab session")
        reg("health", self.api_health, ["GET"], "Health check")
        reg("tasks", self.api_tasks, ["GET"], "List tasks")
        reg("logs", self.api_logs, ["GET"], "Task logs")
        reg("task/kill", self.api_kill_task, ["POST"], "Kill task")
        reg("approvals", self.api_approvals, ["GET"], "List pending approvals")
        reg("approval/approve", self.api_approve, ["POST"], "Approve dangerous command")
        reg("approval/deny", self.api_deny, ["POST"], "Deny dangerous command")
        reg("audit", self.api_audit, ["GET"], "Audit tail")
        reg("install", self.api_install, ["POST"], "Check/install google-colab-cli")
        reg("auth/status", self.api_auth_status, ["GET"], "Google OAuth login status")
        reg("auth/start", self.api_auth_start, ["POST"], "Start Google Colab OAuth flow")
        reg("auth/callback", self.api_auth_callback, ["POST"], "Submit Google OAuth code")
        reg("auth/logout", self.api_auth_logout, ["POST"], "Clear plugin OAuth credentials")
        reg("drive/status", self.api_drive_status, ["GET"], "Google Drive mount status")
        reg("drive/mount", self.api_drive_mount, ["POST"], "Start Google Drive mount/auth flow")
        reg("drive/confirm", self.api_drive_confirm, ["POST"], "Confirm Drive auth and continue mount")
        reg("drive/cancel", self.api_drive_cancel, ["POST"], "Cancel Drive mount flow")

    async def initialize(self):
        logger.info(
            "[colab-worker] 已加载 | mode=%s security=%s session=%s auto_install=%s",
            self.cfg.execution_mode,
            self.cfg.security_mode,
            self.cfg.get_str("session_name", "astrbot-worker"),
            self.cfg.get_bool("auto_install_colab", True),
        )
        self.manager.start_background_loops()
        # 安装插件后自动检查 colab 命令，缺失时自动 pip install google-colab-cli
        if self.cfg.get_bool("auto_install_colab", True):
            self.manager.installer.start_check()

    async def terminate(self):
        try:
            await self.manager.close()
        except Exception:
            logger.debug("[colab-worker] close error", exc_info=True)
        logger.info("[colab-worker] 已卸载")

    # ------------------------------------------------------------------
    # LLM 工具 / Web API 共用的状态与操作
    # ------------------------------------------------------------------
    async def _safe(self, coro):
        try:
            return await coro
        except ColabError as exc:
            return exc.to_dict()
        except Exception as exc:
            logger.error("[colab-worker] operation failed", exc_info=True)
            return {
                "ok": False,
                "error_code": ErrorCode.INTERNAL_ERROR.value,
                "error": redact_text(str(exc)),
                "message": redact_text(str(exc)),
            }

    # ------------------------------------------------------------------
    # 命令入口
    # ------------------------------------------------------------------
    @filter.command_group("colab")
    def colab_group(self):
        """Google Colab 工作节点管理"""
        pass

    @colab_group.command("status")
    async def colab_status_cmd(self, event: AstrMessageEvent):
        """查看 Colab 会话状态"""
        self.manager.notifier.remember_umo(event.unified_msg_origin)
        data = self.manager.status_dict()
        data["config"] = self.cfg.public_summary()
        yield event.plain_result(json.dumps(data, ensure_ascii=False, indent=2)[:4000])

    @colab_group.command("health")
    async def colab_health_cmd(self, event: AstrMessageEvent):
        """健康检查"""
        self.manager.notifier.remember_umo(event.unified_msg_origin)
        data = await self.manager.health()
        yield event.plain_result(json.dumps(data, ensure_ascii=False, indent=2)[:3000])

    @filter.permission_type(filter.PermissionType.ADMIN)
    @colab_group.command("start")
    async def colab_start_cmd(self, event: AstrMessageEvent, gpu_type: str = "", force: str = ""):
        """启动 Colab：/colab start [T4] [force]"""
        self.manager.notifier.remember_umo(event.unified_msg_origin)
        data = await self._safe(self.manager.start(gpu_type=gpu_type or None, force=_truthy(force)))
        yield event.plain_result(json.dumps(data, ensure_ascii=False, indent=2)[:4000])

    @filter.permission_type(filter.PermissionType.ADMIN)
    @colab_group.command("stop")
    async def colab_stop_cmd(self, event: AstrMessageEvent, force: str = ""):
        """停止 Colab：/colab stop [force]"""
        self.manager.notifier.remember_umo(event.unified_msg_origin)
        data = await self._safe(self.manager.stop(force=_truthy(force), reason="command_stop"))
        yield event.plain_result(json.dumps(data, ensure_ascii=False, indent=2)[:3000])

    @filter.permission_type(filter.PermissionType.ADMIN)
    @colab_group.command("restart")
    async def colab_restart_cmd(self, event: AstrMessageEvent, force: str = ""):
        """重启 Colab：/colab restart [force]"""
        self.manager.notifier.remember_umo(event.unified_msg_origin)
        data = await self._safe(self.manager.restart(force=_truthy(force)))
        yield event.plain_result(json.dumps(data, ensure_ascii=False, indent=2)[:3000])

    @colab_group.command("tasks")
    async def colab_tasks_cmd(self, event: AstrMessageEvent):
        """列出任务"""
        data = await self._safe(self.manager.list_tasks())
        yield event.plain_result(json.dumps(data, ensure_ascii=False, indent=2)[:5000])

    @colab_group.command("logs")
    async def colab_logs_cmd(self, event: AstrMessageEvent, task_id: str, tail: int = 100):
        """查看任务日志：/colab logs <task_id> [tail]"""
        data = await self._safe(self.manager.task_logs(task_id, tail=tail))
        yield event.plain_result(json.dumps(data, ensure_ascii=False, indent=2)[:6000])

    @filter.permission_type(filter.PermissionType.ADMIN)
    @colab_group.command("kill")
    async def colab_kill_cmd(self, event: AstrMessageEvent, task_id: str, signal: str = "TERM"):
        """终止任务：/colab kill <task_id> [signal]"""
        data = await self._safe(self.manager.kill_task(task_id, signal=signal))
        yield event.plain_result(json.dumps(data, ensure_ascii=False, indent=2)[:3000])

    @filter.permission_type(filter.PermissionType.ADMIN)
    @colab_group.command("approve")
    async def colab_approve_cmd(self, event: AstrMessageEvent, approval_id: str):
        """批准危险命令：/colab approve <approval_id>"""
        admin = str(event.get_sender_name() or event.get_sender_id() or "admin")
        data = await self._safe(self.manager.approve_approval(approval_id, admin))
        yield event.plain_result(json.dumps(data, ensure_ascii=False, indent=2)[:3000])

    @filter.permission_type(filter.PermissionType.ADMIN)
    @colab_group.command("deny")
    async def colab_deny_cmd(self, event: AstrMessageEvent, approval_id: str):
        """拒绝危险命令：/colab deny <approval_id>"""
        admin = str(event.get_sender_name() or event.get_sender_id() or "admin")
        data = await self._safe(self.manager.deny_approval(approval_id, admin))
        yield event.plain_result(json.dumps(data, ensure_ascii=False, indent=2)[:3000])

    @filter.permission_type(filter.PermissionType.ADMIN)
    @colab_group.command("install")
    async def colab_install_cmd(self, event: AstrMessageEvent):
        """检查并安装 google-colab-cli"""
        status = await self._safe(self.manager.installer.ensure_installed(force_install=True))
        yield event.plain_result(json.dumps(status, ensure_ascii=False, indent=2)[:4000])

    @filter.permission_type(filter.PermissionType.ADMIN)
    @colab_group.command("audit")
    async def colab_audit_cmd(self, event: AstrMessageEvent, tail: int = 20):
        """查看审计日志：/colab audit [tail]"""
        rows = self.manager.audit.tail(max(1, min(int(tail), 200)))
        yield event.plain_result(json.dumps(rows, ensure_ascii=False, indent=2)[:8000])

    # ------------------------------------------------------------------
    # 插件页面 Web API
    # ------------------------------------------------------------------
    async def api_status(self):
        from astrbot.api.web import json_response

        data = self.manager.status_dict()
        data["config"] = self.cfg.public_summary()
        data["pending_approvals_list"] = [
            r.to_dict() for r in self.manager.approvals.list_pending()
        ]
        data["recent_notifications"] = self.manager.notifier.sent[-20:]
        return json_response(data)

    async def api_start(self):
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        try:
            data = await self.manager.start(
                gpu_type=payload.get("gpu_type"),
                force=bool(payload.get("force", False)),
            )
            return json_response(data)
        except ColabError as exc:
            return error_response(exc.message, status_code=400)

    async def api_stop(self):
        from astrbot.api.web import json_response, request

        payload = await request.json(default={})
        data = await self._safe(
            self.manager.stop(force=bool(payload.get("force", False)), reason="page_stop")
        )
        return json_response(data)

    async def api_restart(self):
        from astrbot.api.web import json_response, request

        payload = await request.json(default={})
        data = await self._safe(self.manager.restart(force=bool(payload.get("force", False))))
        return json_response(data)

    async def api_health(self):
        from astrbot.api.web import json_response

        return json_response(await self.manager.health())

    async def api_tasks(self):
        from astrbot.api.web import json_response

        return json_response(await self.manager.list_tasks())

    async def api_logs(self):
        from astrbot.api.web import error_response, json_response, request

        task_id = request.query.get("task_id", "")
        tail = request.query.get("tail", 100, type=int)
        try:
            return json_response(await self.manager.task_logs(task_id, tail=tail))
        except ColabError as exc:
            return error_response(exc.message, status_code=404)

    async def api_kill_task(self):
        from astrbot.api.web import json_response, request

        payload = await request.json(default={})
        data = await self._safe(
            self.manager.kill_task(str(payload.get("task_id") or ""), signal=str(payload.get("signal") or "TERM"))
        )
        return json_response(data)

    async def api_approvals(self):
        from astrbot.api.web import json_response

        return json_response(
            {
                "ok": True,
                "approvals": [r.to_dict() for r in self.manager.approvals.list_pending()],
            }
        )

    async def api_approve(self):
        from astrbot.api.web import json_response, request

        payload = await request.json(default={})
        admin = str(getattr(request, "username", None) or "dashboard")
        data = await self._safe(
            self.manager.approve_approval(str(payload.get("approval_id") or ""), admin)
        )
        return json_response(data)

    async def api_deny(self):
        from astrbot.api.web import json_response, request

        payload = await request.json(default={})
        admin = str(getattr(request, "username", None) or "dashboard")
        data = await self._safe(
            self.manager.deny_approval(str(payload.get("approval_id") or ""), admin)
        )
        return json_response(data)

    async def api_audit(self):
        from astrbot.api.web import json_response, request

        limit = request.query.get("tail", 100, type=int)
        return json_response({"ok": True, "rows": self.manager.audit.tail(max(1, min(limit, 500)))})

    async def api_install(self):
        from astrbot.api.web import json_response, request

        payload = await request.json(default={})
        action = str(payload.get("action") or "install")
        if action == "check":
            status = await self.manager.installer.check()
            return json_response({"ok": True, **status})
        task = self.manager.installer._task
        if task is None or task.done():
            self.manager.installer._task = asyncio.create_task(
                self.manager.installer.ensure_installed(force_install=True)
            )
        status = self.manager.installer.public_status()
        return json_response({"ok": True, "started": True, **status})

    async def api_auth_status(self):
        from astrbot.api.web import json_response

        return json_response(self.oauth.status())

    async def api_auth_start(self):
        from astrbot.api.web import error_response, json_response

        try:
            return json_response(await self.oauth.start_flow())
        except ColabError as exc:
            return error_response(exc.message, status_code=400)

    async def api_auth_callback(self):
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        try:
            data = await self.oauth.complete_flow(
                str(payload.get("flow_id") or ""),
                str(payload.get("code") or ""),
            )
            return json_response(data)
        except ColabError as exc:
            return error_response(exc.message, status_code=400)

    async def api_auth_logout(self):
        from astrbot.api.web import json_response

        return json_response(await self.oauth.logout())

    async def api_drive_status(self):
        from astrbot.api.web import json_response

        return json_response(self.manager.drive.status())

    async def api_drive_mount(self):
        from astrbot.api.web import json_response, request

        payload = await request.json(default={})
        data = await self._safe(self.manager.drive_mount(payload.get("path")))
        return json_response(data)

    async def api_drive_confirm(self):
        from astrbot.api.web import json_response, request

        payload = await request.json(default={})
        data = await self._safe(self.manager.drive_confirm(payload.get("job_id")))
        return json_response(data)

    async def api_drive_cancel(self):
        from astrbot.api.web import json_response

        data = await self._safe(self.manager.drive_cancel())
        return json_response(data)
