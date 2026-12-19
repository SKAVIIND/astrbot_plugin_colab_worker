"""Official `colab ssh --proxy-mode` + asyncssh adapter (no Tailscale/public port)."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import shlex
import time
from pathlib import Path
from typing import Any, Optional

from .. import REMOTE_WORKER_DIR
from ..executor import Executor, truncate_outputs
from ..models import ColabError, ErrorCode, ExecResult
from ..redaction import redact_text
from ..subprocess_utils import run_command


class SSHAdapter(Executor):
    name = "ssh"

    def __init__(self, config, installer, logger=None) -> None:
        super().__init__(config, logger)
        self.installer = installer
        self._conn = None
        self._runner_ready = False
        self._session_created = False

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

    async def _run_cli(
        self,
        args: list[str],
        *,
        timeout: float = 120.0,
        max_output_bytes: int = 256 * 1024,
    ) -> Any:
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
            max_output_bytes=max_output_bytes,
            env=self._env(),
        )

    async def _ensure_keypair(self) -> str:
        try:
            import asyncssh
        except Exception as exc:
            raise ColabError(
                ErrorCode.ADAPTER_ERROR,
                f"asyncssh 未安装: {exc}",
            ) from exc
        priv_path = self.config.ssh_key_path
        pub_path = Path(str(priv_path) + ".pub")
        if priv_path.exists() and pub_path.exists():
            return str(priv_path)
        key = asyncssh.generate_private_key("ssh-ed25519")
        priv_path.parent.mkdir(parents=True, exist_ok=True)
        priv_path.write_bytes(key.export_private_key())
        pub_path.write_bytes(key.export_public_key())
        try:
            os.chmod(priv_path, 0o600)
            os.chmod(pub_path, 0o644)
        except OSError:
            pass
        return str(priv_path)

    async def _proxy_command(self) -> tuple[str, ...]:
        cli = await self._cli_path()
        await self._ensure_keypair()
        session = self.config.get_str("session_name", "astrbot-worker")
        return tuple(self.config.colab_env_prefix()) + (
            cli,
            "--config",
            str(self.config.colab_config_path),
            "--auth",
            self.config.cli_auth_arg,
            "ssh",
            "--proxy-mode",
            "-s",
            session,
            "--identity",
            str(self.config.ssh_key_path),
        )

    async def _connect(self, timeout: float = 40.0) -> Any:
        try:
            import asyncssh
        except Exception as exc:
            raise ColabError(ErrorCode.ADAPTER_ERROR, f"asyncssh 未安装: {exc}") from exc
        if self._conn is not None and not self._conn.is_closed():
            return self._conn
        key_path = await self._ensure_keypair()
        proxy = await self._proxy_command()
        try:
            key = asyncssh.read_private_key(key_path)
        except Exception as exc:
            raise ColabError(ErrorCode.AUTH_FAILED, f"读取 SSH 私钥失败: {exc}") from exc
        try:
            self._conn = await asyncssh.connect(
                "colab-runtime",
                username="root",
                client_keys=[key],
                known_hosts=None,
                proxy_command=proxy,
                connect_timeout=timeout,
                keepalive_interval=30,
                keepalive_count_max=3,
            )
        except Exception as exc:
            text = str(exc)
            lower = text.lower()
            if "401" in lower or "auth" in lower:
                raise ColabError(ErrorCode.AUTH_FAILED, f"Colab SSH 认证失败: {redact_text(text)}") from exc
            if "404" in lower or "endpoint" in lower:
                raise ColabError(ErrorCode.SSH_DISCONNECTED, f"当前运行时未暴露 SSH endpoint: {redact_text(text)}") from exc
            if "429" in lower:
                raise ColabError(ErrorCode.ADAPTER_ERROR, f"SSH 会话数达到上限: {redact_text(text)}") from exc
            raise ColabError(ErrorCode.SSH_DISCONNECTED, f"SSH 连接失败: {redact_text(text)}") from exc
        return self._conn

    async def _ssh_run(
        self,
        argv: list[str],
        *,
        timeout: float = 60.0,
        max_output_bytes: int = 256 * 1024,
    ) -> tuple[int, str, str, bool]:
        conn = await self._connect()
        command = shlex.join(argv)
        started = time.monotonic()
        try:
            proc = await conn.create_process(command, encoding=None)
        except Exception as exc:
            raise ColabError(ErrorCode.SSH_DISCONNECTED, f"SSH 启动进程失败: {redact_text(str(exc))}") from exc

        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []

        async def _read(stream, sink):
            kept = 0
            while True:
                chunk = await stream.read(4096)
                if not chunk:
                    break
                if kept < max_output_bytes:
                    take = min(len(chunk), max_output_bytes - kept)
                    sink.append(chunk[:take])
                    kept += take

        out_task = asyncio.create_task(_read(proc.stdout, out_chunks))
        err_task = asyncio.create_task(_read(proc.stderr, err_chunks))
        timed_out = False
        try:
            if timeout and timeout > 0:
                result = await asyncio.wait_for(proc.wait(), timeout=timeout)
            else:
                result = await proc.wait()
            code = getattr(result, "exit_status", None)
            if code is None:
                signal = getattr(result, "exit_signal", None)
                code = 128 + int(signal) if signal else 1
        except asyncio.TimeoutError:
            timed_out = True
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            code = 124
        for task in (out_task, err_task):
            try:
                await asyncio.wait_for(task, timeout=2)
            except Exception:
                task.cancel()
        stdout = b"".join(out_chunks).decode("utf-8", errors="replace")
        stderr = b"".join(err_chunks).decode("utf-8", errors="replace")
        return int(code if code is not None else 1), stdout, stderr, timed_out

    async def _write_remote_file(self, remote_path: str, data: bytes, mode: int = 0o644) -> None:
        await self._connect()
        b64 = base64.b64encode(data).decode("ascii")
        code = (
            "import base64, os\n"
            f"p = {remote_path!r}\n"
            "os.makedirs(os.path.dirname(p) or '/', exist_ok=True)\n"
            f"open(p, 'wb').write(base64.b64decode({b64!r}))\n"
            f"os.chmod(p, {int(mode)})\n"
        )
        rc, out, err, timed_out = await self._ssh_run(
            ["python3", "-c", code], timeout=60, max_output_bytes=32 * 1024
        )
        if timed_out or rc != 0:
            raise ColabError(
                ErrorCode.ADAPTER_ERROR,
                f"写入远程文件失败 {remote_path}: {redact_text((err or out)[-300:])}",
            )

    async def _ensure_remote_runner(self) -> None:
        if self._runner_ready:
            return
        runner_src = Path(__file__).resolve().parent.parent / "remote_runner.py"
        await self._write_remote_file(
            f"{REMOTE_WORKER_DIR}/runner.py",
            runner_src.read_bytes(),
            0o755,
        )
        await self._run_init_script()
        self._runner_ready = True

    async def _run_init_script(self) -> None:
        custom = self.config.get_str("init_script_path")
        init_path = (
            Path(custom).expanduser()
            if custom
            else Path(__file__).resolve().parent.parent.parent / "init_colab_worker.py"
        )
        if not init_path.exists():
            return
        target = f"{REMOTE_WORKER_DIR}/init_colab_worker.py"
        await self._write_remote_file(target, init_path.read_bytes(), 0o755)
        code, stdout, stderr, timed_out = await self._ssh_run(
            ["python3", target, "--mode", "ssh", "--worker-dir", REMOTE_WORKER_DIR],
            timeout=90,
        )
        if timed_out or code != 0:
            raise ColabError(
                ErrorCode.START_FAILED,
                f"初始化 Colab worker 失败: {redact_text((stderr or stdout)[-500:])}",
            )

    async def _runner_payload(self, subcommand: str, args: list[str], timeout: float = 60.0) -> dict[str, Any]:
        await self._ensure_remote_runner()
        argv = ["python3", f"{REMOTE_WORKER_DIR}/runner.py", subcommand, *args]
        code, stdout, stderr, timed_out = await self._ssh_run(argv, timeout=timeout)
        if timed_out:
            raise ColabError(ErrorCode.COMMAND_TIMEOUT, "远程 runner 超时")
        lines = [line for line in (stdout or "").strip().splitlines() if line.strip()]
        payload = None
        if lines:
            try:
                payload = json.loads(lines[-1])
            except Exception:
                payload = None
        if not isinstance(payload, dict):
            raise ColabError(
                ErrorCode.ADAPTER_ERROR,
                f"远程 runner 返回无法解析: rc={code} {redact_text((stderr or stdout)[-400:])}",
            )
        if not payload.get("ok", False):
            raise ColabError(ErrorCode.ADAPTER_ERROR, str(payload.get("error") or "remote runner error"))
        return payload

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
            new_res = await self._run_cli(
                args,
                timeout=float(self.config.get_int("startup_timeout_seconds", 180)),
            )
            if new_res.returncode != 0 or "READY" not in (new_res.stdout + new_res.stderr).upper():
                text = (new_res.stdout + "\n" + new_res.stderr).lower()
                clean = redact_text((new_res.stderr or new_res.stdout).strip()[-800:])
                if new_res.timed_out:
                    raise ColabError(ErrorCode.START_FAILED, "启动 Colab 超时")
                if "401" in text or "auth" in text or "credential" in text:
                    raise ColabError(ErrorCode.AUTH_FAILED, f"Colab 认证失败: {clean}")
                if "quota" in text or "entitlement" in text or "allocation refused" in text or "429" in text:
                    raise ColabError(ErrorCode.QUOTA_EXCEEDED, f"Colab 配额限制: {clean}")
                raise ColabError(ErrorCode.START_FAILED, f"colab new 失败: {clean}")
        self._session_created = True
        self._runner_ready = False
        # Connect with retries while runtime sshd comes up.
        deadline = time.time() + float(self.config.get_int("startup_timeout_seconds", 180))
        last_error: Exception | None = None
        while time.time() < deadline:
            try:
                await self._connect(timeout=30)
                await self._ensure_remote_runner()
                break
            except Exception as exc:
                last_error = exc
                await self._close_conn()
                await asyncio.sleep(3)
        else:
            raise ColabError(
                ErrorCode.TUNNEL_NOT_READY,
                f"Colab 已创建但 SSH 通道未就绪: {redact_text(str(last_error or 'timeout'))}",
            )
        return {"session_name": session, "mode": "ssh"}

    async def _close_conn(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.close()
                await conn.wait_closed()
            except Exception:
                pass

    async def stop_session(self) -> None:
        await self._close_conn()
        session = self.config.get_str("session_name", "astrbot-worker")
        res = await self._run_cli(["stop", "-s", session], timeout=60)
        self._runner_ready = False
        self._session_created = False
        if res.returncode != 0 and "not found" not in (res.stdout + res.stderr).lower():
            raise ColabError(
                ErrorCode.ADAPTER_ERROR,
                f"colab stop 失败: {redact_text((res.stderr or res.stdout)[-400:])}",
            )

    async def health_check(self) -> tuple[bool, str]:
        try:
            await self._runner_payload("resolve", ["/content"], timeout=20)
            return True, "ok"
        except Exception as exc:
            await self._close_conn()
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
        await self._ensure_remote_runner()
        spec = {
            "command": command,
            "cwd": cwd,
            "env": env or {},
            "shell": shell,
            "timeout": timeout,
        }
        b64 = base64.b64encode(json.dumps(spec, ensure_ascii=False).encode("utf-8")).decode("ascii")
        started = time.monotonic()
        code, stdout, stderr, timed_out = await self._ssh_run(
            ["python3", f"{REMOTE_WORKER_DIR}/runner.py", "exec", b64],
            timeout=timeout + 10,
            max_output_bytes=max(64 * 1024, int(max_output_chars) * 4 + 8192),
        )
        duration_ms = int((time.monotonic() - started) * 1000)
        if timed_out:
            raise ColabError(ErrorCode.COMMAND_TIMEOUT, f"命令超时（{timeout}s）")
        res = truncate_outputs(
            stdout,
            stderr,
            max_output_chars,
            duration_ms=duration_ms,
            exit_code=code,
        )
        if code == 124:
            res.ok = False
            res.error_code = ErrorCode.COMMAND_TIMEOUT.value
            res.error = res.stderr.strip() or "command timeout"
        elif code != 0:
            res.ok = False
            res.error_code = ErrorCode.ADAPTER_ERROR.value
            res.error = res.stderr.strip() or f"exit code {code}"
        return res

    async def start_background(
        self,
        task_id: str,
        command: str,
        *,
        cwd: str = "/content",
        env: dict[str, str] | None = None,
        shell: str = "/bin/bash",
    ) -> ExecResult:
        spec = {
            "task_id": task_id,
            "command": command,
            "cwd": cwd,
            "env": env or {},
            "shell": shell,
        }
        b64 = base64.b64encode(json.dumps(spec, ensure_ascii=False).encode("utf-8")).decode("ascii")
        payload = await self._runner_payload("background", [b64], timeout=60)
        return ExecResult(
            ok=True,
            exit_code=0,
            background_task_id=task_id,
            status="running",
            extra={"pid": payload.get("pid"), "log_dir": payload.get("log_dir")},
        )

    async def task_status(self, task_id: str) -> dict[str, Any]:
        return await self._runner_payload("status", [task_id], timeout=30)

    async def task_logs(self, task_id: str, tail: int = 100) -> str:
        payload = await self._runner_payload("logs", [task_id, str(max(1, int(tail)))], timeout=30)
        out = payload.get("stdout", "")
        err = payload.get("stderr", "")
        text = out
        if err:
            if text and not text.endswith("\n"):
                text += "\n"
            text += "[stderr]\n" + err
        return text

    async def kill_task(self, task_id: str, signal: str = "TERM") -> bool:
        try:
            await self._runner_payload("kill", [task_id, signal], timeout=30)
            return True
        except Exception:
            return False

    async def upload(self, local_path: str, remote_path: str) -> None:
        conn = await self._connect()
        parent = os.path.dirname(remote_path) or "/content"
        await conn.run(f"mkdir -p -- {shlex.quote(parent)}", check=False)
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
        Path(local_path).parent.mkdir(parents=True, exist_ok=True)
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
            payload = await self._runner_payload("resolve", [path], timeout=30)
        except Exception:
            return ""
        if not payload.get("exists"):
            return ""
        return str(payload.get("realpath") or "")

    async def remote_size(self, path: str) -> Optional[int]:
        try:
            payload = await self._runner_payload("size", [path], timeout=30)
        except Exception:
            return None
        if not payload.get("exists"):
            return None
        size = payload.get("size")
        return int(size) if isinstance(size, int) else None

    async def exec_internal(self, command: str, timeout: float = 30.0) -> ExecResult:
        return await self.run_foreground(command, timeout=timeout, max_output_chars=20000)

    async def close(self) -> None:
        await self._close_conn()
