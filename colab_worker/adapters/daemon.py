"""Colab-side lightweight HTTP daemon adapter."""
from __future__ import annotations

import base64
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from .. import REMOTE_WORKER_DIR
from ..executor import Executor, truncate_outputs
from ..models import ColabError, ErrorCode, ExecResult
from ..redaction import redact_text
from ..subprocess_utils import run_command


class DaemonAdapter(Executor):
    name = "daemon"

    def __init__(self, config, installer, logger=None) -> None:
        super().__init__(config, logger)
        self.installer = installer
        self._session: Any = None
        self._started = False

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.config.auth_mode == "service_account":
            key_path = self.config.get_str("service_account_key_path")
            if key_path:
                env["GOOGLE_APPLICATION_CREDENTIALS"] = str(Path(key_path).expanduser())
        env.update(self.config.colab_env_overrides())
        return env

    async def _cli_path(self) -> str:
        return await self.installer.wait_ready()

    async def _run_cli(self, args: list[str], *, timeout: float = 120.0, input_data=None):
        cli = await self._cli_path()
        argv = [
            cli,
            "--config",
            str(self.config.colab_config_path),
            "--auth",
            self.config.cli_auth_arg,
            *args,
        ]
        return await run_command(
            argv,
            timeout=timeout,
            input_data=input_data,
            env=self._env(),
        )

    async def _run_python(self, code: str, *, timeout: float = 90.0, silence: float = 0):
        session = self.config.get_str("session_name", "astrbot-worker")
        args = ["exec", "-s", session, "--timeout", str(int(silence))]
        return await self._run_cli(args, timeout=timeout, input_data=code)

    @property
    def _base_url(self) -> str:
        host = self.config.get_str("service_host", "127.0.0.1")
        port = self.config.get_int("service_port", 18765)
        return f"http://{host}:{port}"

    def _headers(self) -> dict[str, str]:
        return {"X-API-Key": self.config.get_str("service_api_key", "")}

    async def _session_client(self):
        import aiohttp

        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=30),
            )
        return self._session

    async def _http_json(self, method: str, path: str, *, json_body=None, params=None, timeout: float = 40.0) -> dict:
        import aiohttp

        session = await self._session_client()
        url = self._base_url + path
        try:
            async with session.request(
                method,
                url,
                json=json_body,
                params=params,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                data = await resp.json(content_type=None)
                if resp.status >= 400:
                    raise ColabError(
                        ErrorCode.ADAPTER_ERROR,
                        f"daemon HTTP {resp.status}: {data}",
                    )
                return data if isinstance(data, dict) else {"ok": True, "data": data}
        except ColabError:
            raise
        except Exception as exc:
            raise ColabError(ErrorCode.TUNNEL_NOT_READY, f"daemon 连接失败: {redact_text(str(exc))}") from exc

    async def _upload_bytes(self, remote: str, data: bytes) -> None:
        script = (
            "import base64, os\n"
            f"p = {remote!r}\n"
            "os.makedirs(os.path.dirname(p), exist_ok=True)\n"
            f"open(p, 'wb').write(base64.b64decode({base64.b64encode(data).decode('ascii')!r}))\n"
            "os.chmod(p, 0o755)\n"
        )
        res = await self._run_python(script, timeout=60, silence=30)
        if res.returncode != 0:
            raise ColabError(ErrorCode.ADAPTER_ERROR, "写入远程文件失败")

    async def start_session(self) -> dict[str, Any]:
        self.config.validate_for_execution()
        session = self.config.get_str("session_name", "astrbot-worker")
        status = await self._run_cli(["status", "-s", session], timeout=30)
        exists = status.returncode == 0 and "not found" not in (status.stdout + status.stderr).lower()
        if not exists:
            args = ["new", "-s", session]
            gpu = self.config.get_str("gpu_type")
            if gpu:
                args += ["--gpu", gpu.upper()]
            res = await self._run_cli(args, timeout=float(self.config.get_int("startup_timeout_seconds", 180)))
            if res.returncode != 0 or "READY" not in (res.stdout + res.stderr).upper():
                text = (res.stdout + "\n" + res.stderr).lower()
                clean = redact_text((res.stderr or res.stdout)[-500:])
                if "401" in text or "auth" in text:
                    raise ColabError(ErrorCode.AUTH_FAILED, f"Colab 认证失败: {clean}")
                if "quota" in text or "entitlement" in text or "429" in text:
                    raise ColabError(ErrorCode.QUOTA_EXCEEDED, f"Colab 配额限制: {clean}")
                raise ColabError(ErrorCode.START_FAILED, f"colab new 失败: {clean}")

        root = Path(__file__).resolve().parent.parent.parent
        daemon_src = Path(__file__).resolve().parent.parent / "remote_daemon.py"
        runner_src = Path(__file__).resolve().parent.parent / "remote_runner.py"
        init_src = root / "init_colab_worker.py"
        for name, src in (
            ("remote_daemon.py", daemon_src),
            ("remote_runner.py", runner_src),
        ):
            await self._upload_bytes(f"{REMOTE_WORKER_DIR}/{name}", src.read_bytes())
        await self._upload_bytes(f"{REMOTE_WORKER_DIR}/init_colab_worker.py", init_src.read_bytes())

        tailscale_key = ""
        if self.config.get_str("tunnel_mode", "none") == "tailscale":
            env_name = self.config.get_str("tailscale_auth_key_env", "TAILSCALE_AUTH_KEY")
            tailscale_key = os.environ.get(env_name, "")
        cfg = {
            "host": self.config.get_str("service_host", "127.0.0.1"),
            "port": self.config.get_int("service_port", 18765),
            "api_key": self.config.get_str("service_api_key"),
            "tunnel_mode": self.config.get_str("tunnel_mode", "none"),
            "tailscale_auth_key": tailscale_key,
            "worker_dir": REMOTE_WORKER_DIR,
        }
        # Upload config via temp file (never in command line history/logs).
        tmp = Path(tempfile.mkstemp(prefix="colab_daemon_", suffix=".json")[1])
        try:
            os.chmod(tmp, 0o600)
            tmp.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            up = await self._run_cli(
                ["upload", "-s", session, str(tmp), f"{REMOTE_WORKER_DIR}/daemon_config.json"],
                timeout=60,
            )
            if up.returncode != 0:
                raise ColabError(
                    ErrorCode.ADAPTER_ERROR,
                    f"上传 daemon 配置失败: {redact_text((up.stderr or up.stdout)[-300:])}",
                )
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

        init_code = (
            "import subprocess, sys\n"
            f"sys.exit(subprocess.call(['python3', {REMOTE_WORKER_DIR + '/init_colab_worker.py'!r}, "
            f"'--mode', 'daemon', '--worker-dir', {REMOTE_WORKER_DIR!r}, "
            f"'--config', {REMOTE_WORKER_DIR + '/daemon_config.json'!r}]))\n"
        )
        init_res = await self._run_python(init_code, timeout=120, silence=60)
        if init_res.returncode != 0:
            raise ColabError(
                ErrorCode.TUNNEL_NOT_READY,
                f"daemon 初始化失败: {redact_text((init_res.stderr or init_res.stdout)[-500:])}",
            )
        # Verify plugin-side reachability.
        deadline = time.time() + 30
        last_error: Exception | None = None
        while time.time() < deadline:
            try:
                await self._http_json("GET", "/health", timeout=5)
                self._started = True
                return {"session_name": session, "mode": "daemon", "endpoint": self._base_url}
            except Exception as exc:
                last_error = exc
            await self._asyncio_sleep(1)
        raise ColabError(
            ErrorCode.TUNNEL_NOT_READY,
            f"daemon 已在 Colab 侧尝试启动，但插件无法访问 {self._base_url}: {redact_text(str(last_error or 'timeout'))}",
        )

    @staticmethod
    async def _asyncio_sleep(seconds: float) -> None:
        import asyncio

        await asyncio.sleep(seconds)

    async def stop_session(self) -> None:
        if self._session is not None:
            try:
                await self._session.close()
            except Exception:
                pass
            self._session = None
        session = self.config.get_str("session_name", "astrbot-worker")
        res = await self._run_cli(["stop", "-s", session], timeout=60)
        self._started = False
        if res.returncode != 0 and "not found" not in (res.stdout + res.stderr).lower():
            raise ColabError(
                ErrorCode.ADAPTER_ERROR,
                f"colab stop 失败: {redact_text((res.stderr or res.stdout)[-400:])}",
            )

    async def health_check(self) -> tuple[bool, str]:
        try:
            await self._http_json("GET", "/health", timeout=10)
            return True, "ok"
        except Exception as exc:
            return False, str(exc)

    async def run_foreground(
        self,
        command: str,
        *,
        cwd: str = "/content",
        timeout: float = 60.0,
        env: dict[str, str] | None = None,
        shell: str = "/bin/bash",
        max_output_chars: int = 20000,
    ) -> ExecResult:
        started = time.monotonic()
        try:
            data = await self._http_json(
                "POST",
                "/v1/exec",
                json_body={
                    "command": command,
                    "cwd": cwd,
                    "env": env or {},
                    "shell": shell,
                    "timeout": timeout,
                    "max_output_chars": max_output_chars,
                },
                timeout=timeout + 15,
            )
        except ColabError:
            raise
        out = ExecResult(
            ok=bool(data.get("ok")),
            exit_code=data.get("exit_code"),
            stdout=str(data.get("stdout") or ""),
            stderr=str(data.get("stderr") or ""),
            duration_ms=int(data.get("duration_ms") or int((time.monotonic() - started) * 1000)),
            truncated=bool(data.get("truncated")),
            error=data.get("error"),
            error_code=data.get("error_code"),
        )
        return out

    async def start_background(
        self,
        task_id: str,
        command: str,
        *,
        cwd: str = "/content",
        env: dict[str, str] | None = None,
        shell: str = "/bin/bash",
    ) -> ExecResult:
        data = await self._http_json(
            "POST",
            "/v1/tasks",
            json_body={
                "task_id": task_id,
                "command": command,
                "cwd": cwd,
                "env": env or {},
                "shell": shell,
            },
            timeout=60,
        )
        if not data.get("ok"):
            raise ColabError(ErrorCode.ADAPTER_ERROR, str(data.get("error") or "start task failed"))
        return ExecResult(ok=True, exit_code=0, background_task_id=task_id, status="running")

    async def task_status(self, task_id: str) -> dict[str, Any]:
        return await self._http_json("GET", f"/v1/tasks/{task_id}/status", timeout=30)

    async def task_logs(self, task_id: str, tail: int = 100) -> str:
        data = await self._http_json(
            "GET",
            f"/v1/tasks/{task_id}/logs",
            params={"tail": str(max(1, int(tail)))},
            timeout=30,
        )
        out = str(data.get("stdout") or "")
        err = str(data.get("stderr") or "")
        text = out
        if err:
            if text and not text.endswith("\n"):
                text += "\n"
            text += "[stderr]\n" + err
        return text

    async def kill_task(self, task_id: str, signal: str = "TERM") -> bool:
        try:
            data = await self._http_json(
                "POST",
                f"/v1/tasks/{task_id}/kill",
                json_body={"signal": signal},
                timeout=30,
            )
            return bool(data.get("ok"))
        except Exception:
            return False

    async def upload(self, local_path: str, remote_path: str) -> None:
        session = self.config.get_str("session_name", "astrbot-worker")
        res = await self._run_cli(
            ["upload", "-s", session, local_path, remote_path],
            timeout=300,
        )
        if res.returncode != 0:
            raise ColabError(
                ErrorCode.ADAPTER_ERROR,
                f"上传失败: {redact_text((res.stderr or res.stdout)[-400:])}",
            )

    async def download(self, remote_path: str, local_path: str) -> None:
        session = self.config.get_str("session_name", "astrbot-worker")
        res = await self._run_cli(
            ["download", "-s", session, remote_path, local_path],
            timeout=300,
        )
        if res.returncode != 0:
            raise ColabError(
                ErrorCode.ADAPTER_ERROR,
                f"下载失败: {redact_text((res.stderr or res.stdout)[-400:])}",
            )

    async def resolve_remote_path(self, path: str) -> str:
        try:
            data = await self._http_json("GET", "/v1/resolve", params={"path": path}, timeout=20)
        except Exception:
            return ""
        if not data.get("exists"):
            return ""
        return str(data.get("realpath") or "")

    async def remote_size(self, path: str) -> Optional[int]:
        try:
            data = await self._http_json("GET", "/v1/size", params={"path": path}, timeout=20)
        except Exception:
            return None
        if not data.get("exists"):
            return None
        size = data.get("size")
        return int(size) if isinstance(size, int) else None

    async def exec_internal(self, command: str, timeout: float = 30.0) -> ExecResult:
        return await self.run_foreground(command, timeout=timeout, max_output_chars=20000)

    async def close(self) -> None:
        if self._session is not None:
            try:
                await self._session.close()
            except Exception:
                pass
            self._session = None
