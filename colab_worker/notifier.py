"""Admin/user notifications through AstrBot context."""
from __future__ import annotations

from typing import Any

from .config import Config
from .redaction import redact_text


class Notifier:
    def __init__(self, config: Config, context: Any = None, logger: Any = None) -> None:
        self.config = config
        self.context = context
        self.logger = logger
        self.last_umo: str = ""
        self.sent: list[dict[str, str]] = []

    def remember_umo(self, umo: str) -> None:
        if umo:
            self.last_umo = str(umo)

    def admin_targets(self) -> list[str]:
        raw = self.config.get("admin_notify_target", [])
        if isinstance(raw, str):
            targets = [raw.strip()] if raw.strip() else []
        elif isinstance(raw, (list, tuple, set)):
            targets = [str(x).strip() for x in raw if str(x).strip()]
        else:
            targets = []
        if not targets and self.last_umo:
            targets = [self.last_umo]
        return list(dict.fromkeys(targets))

    async def send_admin(self, text: str) -> bool:
        msg = redact_text("[colab-worker] " + str(text))
        targets = self.admin_targets()
        if not targets:
            if self.logger:
                self.logger.info("[colab-worker] 无管理员通知目标，跳过通知: %s", msg)
            return False
        if self.context is None or not hasattr(self.context, "send_message"):
            self.sent.append({"target": ",".join(targets), "text": msg})
            return False
        try:
            from astrbot.api.event import MessageChain

            ok_any = False
            for uma in targets:
                try:
                    await self.context.send_message(uma, MessageChain().message(msg))
                    ok_any = True
                    self.sent.append({"target": uma, "text": msg})
                except Exception:
                    if self.logger:
                        self.logger.debug("[colab-worker] 通知发送失败: %s", uma, exc_info=True)
            return ok_any
        except Exception:
            if self.logger:
                self.logger.debug("[colab-worker] 无法导入 MessageChain", exc_info=True)
            return False

    async def send_to(self, umo: str, text: str) -> bool:
        if not umo:
            return False
        msg = redact_text("[colab-worker] " + str(text))
        if self.context is None or not hasattr(self.context, "send_message"):
            self.sent.append({"target": umo, "text": msg})
            return False
        try:
            from astrbot.api.event import MessageChain

            await self.context.send_message(umo, MessageChain().message(msg))
            self.sent.append({"target": umo, "text": msg})
            return True
        except Exception:
            if self.logger:
                self.logger.debug("[colab-worker] 发送消息失败: %s", umo, exc_info=True)
            return False

    async def ask_approval(self, approval) -> None:
        text = (
            f"危险命令等待管理员确认\n"
            f"审批 ID: {approval.approval_id}\n"
            f"发起者: {approval.sender_name or approval.sender_id}\n"
            f"目录: {approval.cwd}\n"
            f"命令: {approval.command}\n"
            f"原因: {'; '.join(approval.reasons) or '危险规则'}\n"
            f"确认: /colab approve {approval.approval_id}\n"
            f"拒绝: /colab deny {approval.approval_id}"
        )
        await self.send_admin(text)
