"""Detect and auto-install google-colab-cli (command: colab)."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Optional

from .config import Config
from .redaction import redact_text
from .subprocess_utils import run_command


class ColabCliInstaller:
    def __init__(self, config: Config, logger=None) -> None:
        self.config = config
        self.logger = logger
        self._lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self.binary_path: str = ""
        self.status: dict[str, Any] = {
            "state": "unknown",  # unknown/checking/missing/installing/installed/failed
            "available": False,
            "path": "",
            "version": "",
            "message": "",
            "output": "",
            "updated_at": 0.0,
        }
        self._load_status()

    def _load_status(self) -> None:
        path = self.config.install_status_path
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.status.update(data)
                if self.status.get("available") and self.status.get("path"):
                    self.binary_path = str(self.status["path"])
        except Exception:
            pass

    def _save_status(self) -> None:
        try:
            tmp = self.config.install_status_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self.status, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.chmod(tmp, 0o600)
            tmp.replace(self.config.install_status_path)
        except Exception:
            pass

    def _log(self, msg: str, *args) -> None:
        if self.logger:
            try:
                self.logger.info(msg, *args)
            except Exception:
                pass

    def _resolve_candidate(self) -> str:
        raw = self.config.get_str("colab_cli_path", "colab")
        if not raw:
            raw = "colab"
        if os.sep in raw or raw.startswith("~"):
            candidate = Path(raw).expanduser()
            if candidate.exists() and os.access(candidate, os.X_OK):
                return str(candidate)
            return ""
        found = shutil.which(raw)
        if found:
            return found
        # pip --user / same interpreter bin directory fallback
        for name in ("colab", "colab.exe"):
            candidate = Path(sys.executable).parent / name
            if candidate.exists() and os.access(candidate, os.X_OK):
                return str(candidate)
        return ""

    async def get_version(self, path: str) -> str:
        res = await run_command([path, "version"], timeout=15, max_output_bytes=16 * 1024)
        if res.returncode == 0:
            text = (res.stdout or res.stderr).strip()
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            return lines[-1] if lines else ""
        return ""

    async def check(self) -> dict[str, Any]:
        async with self._lock:
            return await self._check_locked()

    async def _check_locked(self) -> dict[str, Any]:
        path = self._resolve_candidate()
        if path:
            version = await self.get_version(path)
            self.binary_path = path
            self.status.update(
                {
                    "state": "installed",
                    "available": True,
                    "path": path,
                    "version": version,
                    "message": "google-colab-cli 可用",
                    "updated_at": time.time(),
                }
            )
        else:
            self.binary_path = ""
            self.status.update(
                {
                    "state": "missing",
                    "available": False,
                    "path": "",
                    "version": "",
                    "message": "未检测到 colab 命令",
                    "updated_at": time.time(),
                }
            )
        self._save_status()
        return dict(self.status)

    def start_check(self) -> Optional[asyncio.Task]:
        """Non-blocking check/install started on plugin load."""
        if self._task and not self._task.done():
            return self._task
        self._task = asyncio.create_task(self.ensure_installed())
        return self._task

    async def wait_ready(self) -> str:
        if self._task and not self._task.done():
            try:
                await self._task
            except Exception:
                pass
        if not self.binary_path:
            await self.ensure_installed()
        if not self.binary_path:
            from .models import ColabError, ErrorCode

            raise ColabError(
                ErrorCode.CLI_NOT_FOUND,
                "未找到 google-colab-cli（colab 命令），请管理员在插件页面点击检查/安装，或手动执行 pip install google-colab-cli。",
            )
        return self.binary_path

    async def ensure_installed(self, force_install: bool = False) -> dict[str, Any]:
        if self._task and not self._task.done() and force_install is False:
            try:
                await self._task
            except Exception:
                pass
            if self.status.get("available"):
                return dict(self.status)
        async with self._lock:
            current = await self._check_locked()
            if current.get("available") and not force_install:
                return dict(current)
            if not self.config.get_bool("auto_install_colab", True) and not force_install:
                current["message"] = "未检测到 colab，自动安装已关闭"
                self._save_status()
                return dict(current)
            return await self._install_locked()

    async def _install_locked(self) -> dict[str, Any]:
        self.status.update(
            {
                "state": "installing",
                "available": False,
                "message": "正在安装 google-colab-cli ...",
                "output": "",
                "updated_at": time.time(),
            }
        )
        self._save_status()
        self._log("[colab-worker] 未检测到 colab，开始安装 google-colab-cli")
        timeout = self.config.get_int("colab_install_timeout_seconds", 600)
        argv = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--upgrade",
            "--disable-pip-version-check",
            "--timeout",
            "60",
            "--retries",
            "3",
            "google-colab-cli",
            "keyrings.alt",
        ]
        env = os.environ.copy()
        env.update(self.config.proxy_env())
        res = await run_command(
            argv,
            timeout=timeout,
            max_output_bytes=64 * 1024,
            env=env,
        )
        output = redact_text((res.stdout + "\n" + res.stderr).strip())
        if len(output) > 8000:
            output = output[:4000] + "\n...[truncated]...\n" + output[-4000:]
        if res.returncode == 0 and not res.timed_out:
            # refresh PATH resolution and verify
            path = self._resolve_candidate()
            version = await self.get_version(path) if path else ""
            if path:
                self.binary_path = path
                self.status.update(
                    {
                        "state": "installed",
                        "available": True,
                        "path": path,
                        "version": version,
                        "message": "google-colab-cli 安装完成",
                        "output": output,
                        "updated_at": time.time(),
                    }
                )
                self._save_status()
                self._log("[colab-worker] google-colab-cli 安装完成: %s", path)
                return dict(self.status)
            error_msg = "pip 安装成功但找不到 colab 可执行文件，请检查 PATH"
        elif res.timed_out:
            error_msg = f"安装超时（{timeout}s）"
        else:
            error_msg = f"安装失败，退出码 {res.returncode}"
        self.status.update(
            {
                "state": "failed",
                "available": False,
                "message": error_msg,
                "output": output,
                "updated_at": time.time(),
            }
        )
        self._save_status()
        if self.logger:
            try:
                self.logger.error("[colab-worker] %s: %s", error_msg, output[-1000:])
            except Exception:
                pass
        return dict(self.status)

    def public_status(self) -> dict[str, Any]:
        return dict(self.status)
