"""google-colab-cli adapter (no local OpenSSH required)."""
from __future__ import annotations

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


class CLIAdapter(Executor):
    name = "cli"

    def __init__(self, config, installer, logger=None) -> None:
        super().__init__(config, logger)
        self.installer = installer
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
        input_data: str | bytes | None = None,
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
            input_data=input_data,
            max_output_bytes=max_output_bytes,
            env=self._env(),
        )

    def _map_start_error(self, stdout: str, stderr: str) -> ColabError:
        text = (stdout + "\n" + stderr).lower()
        clean = redact_text((stderr or stdout).strip()[-800:])
        if "401" in text or "authentication" in text or "application-default" in text or "credentials" in text:
            return ColabError(ErrorCode.AUTH_FAILED, f"Colab 认证失败: {clean}")
        if "quota" in text or "entitlement" in text or "allocation refused" in text or "429" in text:
            return ColabError(ErrorCode.QUOTA_EXCEEDED, f"Colab GPU/配额限制: {clean}")
        return ColabError(ErrorCode.START_FAILED, f"colab new 失败: {clean}")

    async def _run_python(
        self,
        code: str,
        *,
        timeout: float,
        cli_silence_timeout: float = 0,
        max_output_bytes: int = 256 * 1024,
    ) -> Any:
        session = self.config.get_str("session_name", "astrbot-worker")
        args = [
            "exec",
            "-s",
            session,
            "--timeout",
            str(int(cli_silence_timeout)),
        ]
        return await self._run_cli(
            args,
            timeout=timeout,
            input_data=code,
            max_output_bytes=max_output_bytes,
        )

    async def _ensure_remote_runner(self) -> None:
        if self._runner_ready:
            return
        runner_src = Path(__file__).resolve().parent.parent / "remote_runner.py"
        if not runner_src.exists():
            raise ColabError(ErrorCode.INTERNAL_ERROR, "缺少 remote_runner.py")
        runner_b64 = base64.b64encode(runner_src.read_bytes()).decode("ascii")
        script = (
            "import base64, os\n"
            f"d = {REMOTE_WORKER_DIR!r}\n"
            "os.makedirs(d + '/tasks', exist_ok=True)\n"
            "p = d + '/runner.py'\n"
            "open(p, 'wb').write(base64.b64decode(" + repr(runner_b64) + "))\n"
            "os.chmod(p, 0o755)\n"
            "print('RUNNER_READY')\n"
        )
        res = await self._run_python(script, timeout=90, cli_silence_timeout=30)
        if res.returncode != 0 or "RUNNER_READY" not in res.stdout:
            raise ColabError(
                ErrorCode.ADAPTER_ERROR,
                f"写入远程 runner 失败: {redact_text((res.stderr or res.stdout)[-500:])}",
            )
        self._runner_ready = True

    async def _run_kernel_argv(
        self,
        argv: list[str],
        *,
        timeout: float = 60.0,
        cli_silence_timeout: float = 0,
        max_output_bytes: int = 256 * 1024,
    ) -> Any:
        """Run argv in the Colab kernel and stream subprocess output via sys.stdout/stderr.

        Directly inheriting OS fds from a kernel subprocess is not captured by
        Jupyter/colab exec, so we pump child pipes into the kernel's Python
        stdout/stderr streams.
        """
        code = (
            "import subprocess, sys, threading\n"
            f"argv = {argv!r}\n"
            "p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n"
            "def _pump(stream, target):\n"
            "    try:\n"
            "        while True:\n"
            "            b = stream.read(4096)\n"
            "            if not b:\n"
            "                break\n"
            "            target.write(b.decode('utf-8', 'replace'))\n"
            "            target.flush()\n"
            "    except Exception:\n"
            "        pass\n"
            "t1 = threading.Thread(target=_pump, args=(p.stdout, sys.stdout), daemon=True)\n"
            "t2 = threading.Thread(target=_pump, args=(p.stderr, sys.stderr), daemon=True)\n"
            "t1.start(); t2.start()\n"
            "rc = p.wait(); t1.join(); t2.join()\n"
            "raise SystemExit(rc)\n"
        )
        return await self._run_python(
            code,
            timeout=timeout,
            cli_silence_timeout=cli_silence_timeout,
            max_output_bytes=max_output_bytes,
        )

    async def _run_runner(
        self,
        subcommand: str,
        args: list[str] | None = None,
        *,
        timeout: float = 60.0,
        cli_silence_timeout: float = 0,
    ) -> dict[str, Any]:
        await self._ensure_remote_runner()
        argv = ["python3", f"{REMOTE_WORKER_DIR}/runner.py", subcommand, *(args or [])]
        res = await self._run_kernel_argv(
            argv,
            timeout=timeout,
            cli_silence_timeout=cli_silence_timeout,
        )
        text = (res.stdout or "").strip()
        lines = [line for line in text.splitlines() if line.strip()]
        payload: dict[str, Any] | None = None
        if lines:
            try:
                payload = json.loads(lines[-1])
            except Exception:
                payload = None
        if payload is None:
            raise ColabError(
                ErrorCode.ADAPTER_ERROR,
                f"远程 runner 返回无法解析: rc={res.returncode} {redact_text((res.stderr or text)[-400:])}",
            )
        if not payload.get("ok", False):
            raise ColabError(
                ErrorCode.ADAPTER_ERROR,
                str(payload.get("error") or "remote runner error"),
                details=payload,
            )
        return payload

    async def start_session(self) -> dict[str, Any]:
        self.config.validate_for_execution()
        session = self.config.get_str("session_name", "astrbot-worker")
        # Check existing local/remote session first.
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
                if new_res.timed_out:
                    raise ColabError(ErrorCode.START_FAILED, "启动 Colab 超时")
                raise self._map_start_error(new_res.stdout, new_res.stderr)
        self._session_created = True
        self._runner_ready = False
        await self._ensure_remote_runner()
        await self._run_init_script()
        return {"session_name": session, "mode": "cli"}

    async def _run_init_script(self) -> None:
        custom = self.config.get_str("init_script_path")
        if custom:
            init_path = Path(custom).expanduser()
        else:
            init_path = Path(__file__).resolve().parent.parent.parent / "init_colab_worker.py"
        if not init_path.exists():
            return
        init_b64 = base64.b64encode(init_path.read_bytes()).decode("ascii")
        target = f"{REMOTE_WORKER_DIR}/init_colab_worker.py"
        script = (
            "import base64, os, subprocess, sys\n"
            f"p = {target!r}\n"
            f"open(p, 'wb').write(base64.b64decode({init_b64!r}))\n"
            "os.chmod(p, 0o755)\n"
            f"sys.exit(subprocess.call(['python3', p, '--mode', 'cli', '--worker-dir', {REMOTE_WORKER_DIR!r}]))\n"
        )
        res = await self._run_python(script, timeout=90, cli_silence_timeout=30)
        if res.returncode != 0:
            raise ColabError(
                ErrorCode.START_FAILED,
                f"初始化 Colab worker 失败: {redact_text((res.stderr or res.stdout)[-500:])}",
            )

    async def stop_session(self) -> None:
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
            await self._run_runner("resolve", ["/content"], timeout=25, cli_silence_timeout=15)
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
        await self._ensure_remote_runner()
        spec = {
            "command": command,
            "cwd": cwd,
            "env": env or {},
            "shell": shell,
            "timeout": timeout,
        }
        b64 = base64.b64encode(json.dumps(spec, ensure_ascii=False).encode("utf-8")).decode("ascii")
        argv = ["python3", f"{REMOTE_WORKER_DIR}/runner.py", "exec", b64]
        started = time.monotonic()
        res = await self._run_kernel_argv(
            argv,
            timeout=timeout + 25,
            cli_silence_timeout=timeout + 10,
            max_output_bytes=max(64 * 1024, int(max_output_chars) * 4 + 8192),
        )
        duration_ms = int((time.monotonic() - started) * 1000)
        exit_code = res.returncode
        if res.timed_out:
            raise ColabError(
                ErrorCode.COMMAND_TIMEOUT,
                f"命令超时（{timeout}s）",
            )
        out = truncate_outputs(
            res.stdout,
            res.stderr,
            max_output_chars,
            duration_ms=duration_ms,
            exit_code=exit_code,
        )
        if exit_code == 124:
            out.ok = False
            out.error_code = ErrorCode.COMMAND_TIMEOUT.value
            out.error = out.stderr.strip() or "command timeout"
        elif exit_code != 0:
            out.ok = False
            out.error_code = ErrorCode.ADAPTER_ERROR.value
            out.error = out.stderr.strip() or f"exit code {exit_code}"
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
        await self._ensure_remote_runner()
        spec = {
            "task_id": task_id,
            "command": command,
            "cwd": cwd,
            "env": env or {},
            "shell": shell,
        }
        b64 = base64.b64encode(json.dumps(spec, ensure_ascii=False).encode("utf-8")).decode("ascii")
        payload = await self._run_runner("background", [b64], timeout=60, cli_silence_timeout=30)
        return ExecResult(
            ok=True,
            exit_code=0,
            background_task_id=task_id,
            status="running",
            extra={"pid": payload.get("pid"), "log_dir": payload.get("log_dir")},
        )

    async def task_status(self, task_id: str) -> dict[str, Any]:
        return await self._run_runner("status", [task_id], timeout=30, cli_silence_timeout=15)

    async def task_logs(self, task_id: str, tail: int = 100) -> str:
        payload = await self._run_runner(
            "logs", [task_id, str(max(1, int(tail)))], timeout=30, cli_silence_timeout=15
        )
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
            await self._run_runner("kill", [task_id, signal], timeout=30, cli_silence_timeout=15)
            return True
        except ColabError:
            return False

    async def upload(self, local_path: str, remote_path: str) -> None:
        await self._ensure_remote_runner()
        parent = os.path.dirname(remote_path) or "/content"
        # Ensure parent directory exists remotely.
        script = f"import os\nos.makedirs({parent!r}, exist_ok=True)\nprint('DIR_OK')\n"
        prep = await self._run_python(script, timeout=45, cli_silence_timeout=20)
        if prep.returncode != 0:
            raise ColabError(ErrorCode.ADAPTER_ERROR, "创建远程目录失败")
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
            payload = await self._run_runner("resolve", [path], timeout=30, cli_silence_timeout=15)
        except ColabError:
            return ""
        if not payload.get("exists"):
            return ""
        return str(payload.get("realpath") or "")

    async def remote_size(self, path: str) -> Optional[int]:
        try:
            payload = await self._run_runner("size", [path], timeout=30, cli_silence_timeout=15)
        except ColabError:
            return None
        if not payload.get("exists"):
            return None
        size = payload.get("size")
        return int(size) if isinstance(size, int) else None

    async def exec_internal(self, command: str, timeout: float = 30.0) -> ExecResult:
        return await self.run_foreground(command, timeout=timeout, max_output_chars=20000)

    async def close(self) -> None:
        return None
