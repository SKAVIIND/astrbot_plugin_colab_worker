"""AstrBot FunctionTool definitions for the Colab worker."""
from __future__ import annotations

import json
from typing import Any

from pydantic import Field
from pydantic.dataclasses import dataclass

from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext

from .models import ColabError, ErrorCode

OBJ_SCHEMA = {"type": "object", "properties": {}, "required": []}


def _json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False)


def _actor(context: ContextWrapper[AstrAgentContext]) -> dict[str, Any]:
    event = None
    try:
        event = context.context.event
    except Exception:
        event = None
    if event is None:
        return {"actor_id": "", "actor_name": "", "actor_umo": "", "is_admin": False}
    try:
        sender_id = str(event.get_sender_id() or "")
    except Exception:
        sender_id = ""
    try:
        sender_name = str(event.get_sender_name() or "")
    except Exception:
        sender_name = ""
    try:
        umo = str(event.unified_msg_origin or "")
    except Exception:
        umo = ""
    try:
        is_admin = bool(event.is_admin())
    except Exception:
        is_admin = False
    return {
        "actor_id": sender_id,
        "actor_name": sender_name,
        "actor_umo": umo,
        "is_admin": is_admin,
    }


def _error(exc: Exception) -> str:
    if isinstance(exc, ColabError):
        return _json(exc.to_dict())
    return _json(
        {
            "ok": False,
            "error_code": ErrorCode.INTERNAL_ERROR.value,
            "error": str(exc),
            "message": str(exc),
        }
    )


@dataclass
class BaseColabTool(FunctionTool[AstrAgentContext]):
    manager: Any = None


@dataclass
class ColabStatusTool(BaseColabTool):
    name: str = "colab_status"
    description: str = (
        "查看远程 Google Colab 会话状态：状态机、会话名、连接方式、工作目录、"
        "最近活动、空闲剩余时间、后台任务数量、Colab CLI 安装状态。"
    )
    parameters: dict = Field(default_factory=lambda: dict(OBJ_SCHEMA))

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> ToolExecResult:
        try:
            _actor(context)
            return _json(self.manager.status_dict())
        except Exception as exc:
            return _error(exc)


@dataclass
class ColabStartTool(BaseColabTool):
    name: str = "colab_start"
    description: str = "启动或重建远程 Colab 会话，可选指定 GPU 类型（T4/L4/G4/H100/A100）。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "gpu_type": {
                    "type": "string",
                    "description": "可选 GPU 类型：T4/L4/G4/H100/A100，留空使用配置值",
                },
                "force": {"type": "boolean", "description": "是否强制重建已有会话", "default": False},
            },
            "required": [],
        }
    )

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> ToolExecResult:
        try:
            gpu = kwargs.get("gpu_type")
            force = bool(kwargs.get("force", False))
            result = await self.manager.start(gpu_type=gpu, force=force)
            return _json(result)
        except Exception as exc:
            return _error(exc)


@dataclass
class ColabStopTool(BaseColabTool):
    name: str = "colab_stop"
    description: str = "停止远程 Colab 会话。若存在运行中后台任务，需要显式 force=true 确认强制停止。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "force": {"type": "boolean", "description": "强制停止并终止后台任务", "default": False}
            },
            "required": [],
        }
    )

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> ToolExecResult:
        try:
            result = await self.manager.stop(force=bool(kwargs.get("force", False)), reason="tool_stop")
            return _json(result)
        except Exception as exc:
            return _error(exc)


@dataclass
class ColabExecTool(BaseColabTool):
    name: str = "colab_exec"
    description: str = (
        "在 Colab 中执行一条任意 Bash 命令，返回退出码、stdout、stderr、耗时、截断标记；"
        "长任务可设置 background=true 立即返回 background_task_id。"
    )
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "要执行的 Bash 命令"},
                "cwd": {"type": "string", "description": "工作目录，默认 /content"},
                "timeout_seconds": {"type": "integer", "description": "超时秒数"},
                "env": {"type": "object", "description": "额外环境变量键值对"},
                "background": {"type": "boolean", "description": "是否后台执行", "default": False},
                "shell": {"type": "string", "description": "shell 路径，默认 /bin/bash", "default": "/bin/bash"},
                "max_output_chars": {"type": "integer", "description": "输出最大字符数"},
            },
            "required": ["command"],
        }
    )

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> ToolExecResult:
        try:
            actor = _actor(context)
            result = await self.manager.exec_command(
                str(kwargs.get("command") or ""),
                cwd=kwargs.get("cwd"),
                timeout_seconds=kwargs.get("timeout_seconds"),
                env=kwargs.get("env"),
                background=bool(kwargs.get("background", False)),
                shell=str(kwargs.get("shell") or "/bin/bash"),
                max_output_chars=kwargs.get("max_output_chars"),
                **actor,
            )
            return _json(result)
        except Exception as exc:
            return _error(exc)


@dataclass
class ColabShellStartTool(BaseColabTool):
    name: str = "colab_shell_start"
    description: str = "基于 tmux 启动持久交互式 shell 会话（Colab 需要安装 tmux）。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "shell_id": {"type": "string", "description": "shell 会话 ID"},
                "cwd": {"type": "string", "description": "工作目录，默认 /content", "default": "/content"},
            },
            "required": ["shell_id"],
        }
    )

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> ToolExecResult:
        try:
            result = await self.manager.shell_start(str(kwargs.get("shell_id") or ""), str(kwargs.get("cwd") or "/content"))
            return _json(result)
        except Exception as exc:
            return _error(exc)


@dataclass
class ColabShellSendTool(BaseColabTool):
    name: str = "colab_shell_send"
    description: str = "向持久交互式 shell 发送输入，可选择是否自动回车。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "shell_id": {"type": "string", "description": "shell 会话 ID"},
                "text": {"type": "string", "description": "发送的文本"},
                "enter": {"type": "boolean", "description": "是否自动回车", "default": True},
            },
            "required": ["shell_id", "text"],
        }
    )

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> ToolExecResult:
        try:
            result = await self.manager.shell_send(
                str(kwargs.get("shell_id") or ""),
                str(kwargs.get("text") or ""),
                enter=bool(kwargs.get("enter", True)),
            )
            return _json(result)
        except Exception as exc:
            return _error(exc)


@dataclass
class ColabShellCaptureTool(BaseColabTool):
    name: str = "colab_shell_capture"
    description: str = "抓取持久交互式 shell 的最近输出。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "shell_id": {"type": "string", "description": "shell 会话 ID"},
                "lines": {"type": "integer", "description": "抓取行数", "default": 200},
            },
            "required": ["shell_id"],
        }
    )

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> ToolExecResult:
        try:
            result = await self.manager.shell_capture(
                str(kwargs.get("shell_id") or ""),
                lines=int(kwargs.get("lines") or 200),
            )
            return _json(result)
        except Exception as exc:
            return _error(exc)


@dataclass
class ColabShellKillTool(BaseColabTool):
    name: str = "colab_shell_kill"
    description: str = "终止持久交互式 shell 会话。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {"shell_id": {"type": "string", "description": "shell 会话 ID"}},
            "required": ["shell_id"],
        }
    )

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> ToolExecResult:
        try:
            result = await self.manager.shell_kill(str(kwargs.get("shell_id") or ""))
            return _json(result)
        except Exception as exc:
            return _error(exc)


@dataclass
class ColabListTasksTool(BaseColabTool):
    name: str = "colab_list_tasks"
    description: str = "列出前台/后台任务、任务 ID、状态、启动时间、退出码和日志路径。"
    parameters: dict = Field(default_factory=lambda: dict(OBJ_SCHEMA))

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> ToolExecResult:
        try:
            return _json(await self.manager.list_tasks())
        except Exception as exc:
            return _error(exc)


@dataclass
class ColabTaskLogsTool(BaseColabTool):
    name: str = "colab_task_logs"
    description: str = "获取指定后台任务的日志，支持 tail 行数。轮询日志也算会话活动。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "后台任务 ID"},
                "tail": {"type": "integer", "description": "返回最后多少行", "default": 100},
                "timeout_seconds": {"type": "integer", "description": "可选超时秒数"},
            },
            "required": ["task_id"],
        }
    )

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> ToolExecResult:
        try:
            result = await self.manager.task_logs(
                str(kwargs.get("task_id") or ""),
                tail=int(kwargs.get("tail") or 100),
                timeout_seconds=kwargs.get("timeout_seconds"),
            )
            return _json(result)
        except Exception as exc:
            return _error(exc)


@dataclass
class ColabKillTaskTool(BaseColabTool):
    name: str = "colab_kill_task"
    description: str = "终止指定后台任务。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务 ID"},
                "signal": {"type": "string", "description": "信号，默认 TERM", "default": "TERM"},
            },
            "required": ["task_id"],
        }
    )

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> ToolExecResult:
        try:
            result = await self.manager.kill_task(
                str(kwargs.get("task_id") or ""),
                signal=str(kwargs.get("signal") or "TERM"),
            )
            return _json(result)
        except Exception as exc:
            return _error(exc)


@dataclass
class ColabUploadTool(BaseColabTool):
    name: str = "colab_upload"
    description: str = "从 AstrBot 允许的本地目录上传文件到 Colab 指定路径。受大小、路径和类型限制。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "local_path": {"type": "string", "description": "本地文件路径（必须在允许目录中）"},
                "remote_path": {"type": "string", "description": "Colab 远程绝对路径，默认允许 /content"},
            },
            "required": ["local_path", "remote_path"],
        }
    )

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> ToolExecResult:
        try:
            actor = _actor(context)
            result = await self.manager.upload_file(
                str(kwargs.get("local_path") or ""),
                str(kwargs.get("remote_path") or ""),
                actor_id=actor["actor_id"],
                actor_name=actor["actor_name"],
            )
            return _json(result)
        except Exception as exc:
            return _error(exc)


@dataclass
class ColabDownloadTool(BaseColabTool):
    name: str = "colab_download"
    description: str = "从 Colab 下载文件到 AstrBot 插件下载目录，返回本地路径。禁止下载敏感文件和超限文件。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "remote_path": {"type": "string", "description": "Colab 远程文件路径"},
                "local_name": {"type": "string", "description": "可选本地文件名"},
            },
            "required": ["remote_path"],
        }
    )

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> ToolExecResult:
        try:
            actor = _actor(context)
            result = await self.manager.download_file(
                str(kwargs.get("remote_path") or ""),
                kwargs.get("local_name"),
                actor_id=actor["actor_id"],
                actor_name=actor["actor_name"],
            )
            return _json(result)
        except Exception as exc:
            return _error(exc)


@dataclass
class ColabHealthTool(BaseColabTool):
    name: str = "colab_health"
    description: str = "执行 Colab 连接与执行通道健康检查。"
    parameters: dict = Field(default_factory=lambda: dict(OBJ_SCHEMA))

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> ToolExecResult:
        try:
            return _json(await self.manager.health())
        except Exception as exc:
            return _error(exc)


@dataclass
class ColabRestartTool(BaseColabTool):
    name: str = "colab_restart"
    description: str = "重启 Colab 会话（停止后重新启动）。有后台任务时需 force=true。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "force": {"type": "boolean", "description": "是否强制终止后台任务并重启", "default": False}
            },
            "required": [],
        }
    )

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> ToolExecResult:
        try:
            result = await self.manager.restart(force=bool(kwargs.get("force", False)))
            return _json(result)
        except Exception as exc:
            return _error(exc)


ALL_TOOL_CLASSES = [
    ColabStatusTool,
    ColabStartTool,
    ColabStopTool,
    ColabExecTool,
    ColabShellStartTool,
    ColabShellSendTool,
    ColabShellCaptureTool,
    ColabShellKillTool,
    ColabListTasksTool,
    ColabTaskLogsTool,
    ColabKillTaskTool,
    ColabUploadTool,
    ColabDownloadTool,
    ColabHealthTool,
    ColabRestartTool,
]


def build_tools(manager: Any) -> list[FunctionTool]:
    return [cls(manager=manager) for cls in ALL_TOOL_CLASSES]
