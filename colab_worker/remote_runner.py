#!/usr/bin/env python3
"""Standalone remote helper executed inside the Colab runtime.

Stdlib only. Commands:
  exec <spec_b64>
  background <spec_b64>
  status <task_id>
  logs <task_id>
  kill <task_id> [signal]
  resolve <path>
  size <path>

All structured commands print a single JSON object to stdout.
"""
from __future__ import annotations

import base64
import json
import os
import shlex
import signal as signal_mod
import subprocess
import sys
import time
from pathlib import Path

WORKER_DIR = Path(os.environ.get("COLAB_WORKER_DIR", "/content/.astrbot_worker"))
TASKS_DIR = WORKER_DIR / "tasks"


def _decode(spec_b64: str) -> dict:
    return json.loads(base64.b64decode(spec_b64).decode("utf-8"))


def _task_dir(task_id: str) -> Path:
    safe = "".join(ch for ch in task_id if ch.isalnum() or ch in "_-")
    return TASKS_DIR / safe


def cmd_exec(spec: dict) -> int:
    command = spec.get("command", "")
    cwd = spec.get("cwd") or "/content"
    shell = spec.get("shell") or "/bin/bash"
    env = os.environ.copy()
    for k, v in (spec.get("env") or {}).items():
        env[str(k)] = str(v)
    timeout = spec.get("timeout")
    try:
        proc = subprocess.Popen(
            [shell, "-lc", command],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=None,
            stderr=None,
            start_new_session=True,
        )
    except FileNotFoundError:
        sys.stderr.write(f"shell not found: {shell}\n")
        return 127
    except Exception as exc:
        sys.stderr.write(f"exec failed: {exc}\n")
        return 1
    try:
        if timeout and float(timeout) > 0:
            return proc.wait(timeout=float(timeout))
        return proc.wait()
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal_mod.SIGTERM)
            proc.wait(timeout=2)
        except Exception:
            try:
                os.killpg(proc.pid, signal_mod.SIGKILL)
            except Exception:
                pass
        sys.stderr.write("\n[colab-worker] command timeout\n")
        return 124
    except KeyboardInterrupt:
        try:
            os.killpg(proc.pid, signal_mod.SIGKILL)
        except Exception:
            pass
        return 130


def _bg_run(spec_path: str, task_dir: str) -> int:
    task_path = Path(task_dir)
    spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    out_path = task_path / "stdout.log"
    err_path = task_path / "stderr.log"
    code_path = task_path / "exit_code"
    env = os.environ.copy()
    for k, v in (spec.get("env") or {}).items():
        env[str(k)] = str(v)
    cwd = spec.get("cwd") or "/content"
    shell = spec.get("shell") or "/bin/bash"
    code = 1
    try:
        with open(out_path, "wb") as out, open(err_path, "wb") as err:
            proc = subprocess.Popen(
                [shell, "-lc", spec.get("command", "")],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=False,
            )
            code = proc.wait()
    except Exception as exc:
        try:
            with open(err_path, "ab") as f:
                f.write(f"[colab-worker] background runner failed: {exc}\n".encode())
        except Exception:
            pass
        code = 127
    try:
        code_path.write_text(str(code), encoding="utf-8")
    except Exception:
        pass
    return code


def cmd_background(spec: dict) -> int:
    task_id = spec.get("task_id") or "task"
    task_dir = _task_dir(task_id)
    task_dir.mkdir(parents=True, exist_ok=True)
    spec_path = task_dir / "spec.json"
    spec_path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    meta = {
        "task_id": task_id,
        "command": spec.get("command", ""),
        "cwd": spec.get("cwd", "/content"),
        "started_at": time.time(),
        "log_dir": str(task_dir),
    }
    (task_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, __file__, "_bg_run", str(spec_path), str(task_dir)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    (task_dir / "pid").write_text(str(proc.pid), encoding="utf-8")
    print(json.dumps({"ok": True, "task_id": task_id, "pid": proc.pid, "log_dir": str(task_dir)}))
    return 0


def _read_pid(task_id: str) -> int | None:
    try:
        return int((_task_dir(task_id) / "pid").read_text(encoding="utf-8").strip())
    except Exception:
        return None


def _pid_alive(pid: int) -> bool:
    try:
        stat_path = Path(f"/proc/{pid}/stat")
        if stat_path.exists():
            stat_text = stat_path.read_text(encoding="utf-8", errors="replace")
            # Format: pid (comm) state ...
            rparen = stat_text.rfind(")")
            if rparen != -1:
                fields = stat_text[rparen + 2 :].split()
                if fields and fields[0] == "Z":
                    return False
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def cmd_status(task_id: str) -> int:
    task_dir = _task_dir(task_id)
    if not task_dir.exists():
        print(json.dumps({"ok": False, "error": "task not found"}))
        return 1
    pid = _read_pid(task_id)
    code_path = task_dir / "exit_code"
    exit_code = None
    if code_path.exists():
        try:
            exit_code = int(code_path.read_text(encoding="utf-8").strip())
        except Exception:
            exit_code = None
    alive = bool(pid and _pid_alive(pid))
    killed_marker = (task_dir / "killed").exists()
    if killed_marker:
        status = "killed"
    elif exit_code is not None:
        status = "exited"
    elif alive:
        status = "running"
    else:
        status = "failed"
    print(
        json.dumps(
            {
                "ok": True,
                "task_id": task_id,
                "pid": pid,
                "alive": alive,
                "status": status,
                "exit_code": exit_code,
                "log_dir": str(task_dir),
            }
        )
    )
    return 0


def cmd_logs(task_id: str, tail: int = 0) -> int:
    task_dir = _task_dir(task_id)
    if not task_dir.exists():
        print(json.dumps({"ok": False, "error": "task not found"}))
        return 1

    def read(name: str) -> str:
        path = task_dir / name
        if not path.exists():
            return ""
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return ""
        if tail and tail > 0:
            return "\n".join(text.splitlines()[-tail:])
        return text

    stdout = read("stdout.log")
    stderr = read("stderr.log")
    print(json.dumps({"ok": True, "stdout": stdout, "stderr": stderr}))
    return 0


def cmd_kill(task_id: str, sig: str = "TERM") -> int:
    task_dir = _task_dir(task_id)
    pid = _read_pid(task_id)
    if not task_dir.exists() or not pid:
        print(json.dumps({"ok": False, "error": "task not found"}))
        return 1
    number = getattr(signal_mod, "SIG" + sig.upper(), signal_mod.SIGTERM)
    try:
        os.killpg(pid, number)
    except ProcessLookupError:
        pass
    except Exception:
        try:
            os.kill(pid, number)
        except Exception:
            pass
    (task_dir / "killed").write_text("1", encoding="utf-8")
    print(json.dumps({"ok": True, "task_id": task_id, "pid": pid, "signal": sig.upper()}))
    return 0


def cmd_resolve(path: str) -> int:
    p = os.path.normpath(path)
    real = os.path.realpath(p)
    print(
        json.dumps(
            {
                "ok": True,
                "path": p,
                "realpath": real,
                "exists": os.path.exists(p),
                "is_symlink": os.path.islink(p),
                "size": os.path.getsize(real) if os.path.isfile(real) else None,
            }
        )
    )
    return 0


def cmd_size(path: str) -> int:
    p = os.path.realpath(path)
    print(
        json.dumps(
            {
                "ok": True,
                "path": p,
                "exists": os.path.exists(p),
                "size": os.path.getsize(p) if os.path.isfile(p) else None,
            }
        )
    )
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: remote_runner.py <command> ...", file=sys.stderr)
        return 2
    cmd = argv[1]
    if cmd == "exec" and len(argv) >= 3:
        return cmd_exec(_decode(argv[2]))
    if cmd == "_bg_run" and len(argv) >= 4:
        return _bg_run(argv[2], argv[3])
    if cmd == "background" and len(argv) >= 3:
        return cmd_background(_decode(argv[2]))
    if cmd == "status" and len(argv) >= 3:
        return cmd_status(argv[2])
    if cmd == "logs" and len(argv) >= 3:
        tail = int(argv[3]) if len(argv) >= 4 else 0
        return cmd_logs(argv[2], tail)
    if cmd == "kill" and len(argv) >= 3:
        sig = argv[3] if len(argv) >= 4 else "TERM"
        return cmd_kill(argv[2], sig)
    if cmd == "resolve" and len(argv) >= 3:
        return cmd_resolve(argv[2])
    if cmd == "size" and len(argv) >= 3:
        return cmd_size(argv[2])
    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
