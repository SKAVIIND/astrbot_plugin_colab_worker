#!/usr/bin/env python3
"""Lightweight stdlib HTTP RPC daemon for Colab runtime.

Endpoints (all except /health require X-API-Key):
  GET  /health
  POST /v1/exec
  POST /v1/tasks
  GET  /v1/tasks/<id>/status
  GET  /v1/tasks/<id>/logs?tail=100
  POST /v1/tasks/<id>/kill
  POST /v1/upload
  GET  /v1/download?path=...
  GET  /v1/resolve?path=...
  GET  /v1/size?path=...
"""
from __future__ import annotations

import base64
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

DEFAULT_WORKER_DIR = os.environ.get("COLAB_WORKER_DIR", "/content/.astrbot_worker")
API_KEY = ""
WORKER_DIR = Path(DEFAULT_WORKER_DIR)
TASKS_DIR = WORKER_DIR / "tasks"
RUNNER = WORKER_DIR / "remote_runner.py"
RATE_LIMIT_PER_MINUTE = 120
_RATE_LOCK = threading.Lock()
_RATE_HITS: dict[str, list[float]] = {}


def _rate_limited(client: str) -> bool:
    if RATE_LIMIT_PER_MINUTE <= 0:
        return False
    now = time.time()
    with _RATE_LOCK:
        hits = [t for t in _RATE_HITS.get(client, []) if now - t < 60.0]
        if len(hits) >= RATE_LIMIT_PER_MINUTE:
            _RATE_HITS[client] = hits
            return True
        hits.append(now)
        _RATE_HITS[client] = hits
    return False


def _json_response(handler, status: int, payload: dict) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def _truncate_pair(stdout: str, stderr: str, max_chars: int) -> tuple[str, str, bool]:
    max_chars = max(200, int(max_chars or 20000))
    truncated = False

    def clip(text: str, budget: int) -> str:
        nonlocal truncated
        if len(text) <= budget:
            return text
        truncated = True
        head = budget // 2
        tail = max(0, budget - head - 40)
        return text[:head] + "\n...[truncated]...\n" + (text[-tail:] if tail else "")

    if len(stdout) + len(stderr) > max_chars:
        ob = max_chars // 2
        eb = max_chars - ob
        if len(stdout) < ob:
            eb += ob - len(stdout)
        elif len(stderr) < eb:
            ob += eb - len(stderr)
        stdout = clip(stdout, ob)
        stderr = clip(stderr, eb)
    return stdout, stderr, truncated


def run_limited(command: str, cwd: str, env: dict, shell: str, timeout: float, max_chars: int) -> dict:
    started = time.monotonic()
    merged_env = os.environ.copy()
    merged_env.update({str(k): str(v) for k, v in (env or {}).items()})
    out_tmp = tempfile.TemporaryFile()
    err_tmp = tempfile.TemporaryFile()
    try:
        proc = subprocess.Popen(
            [shell, "-lc", command],
            cwd=cwd,
            env=merged_env,
            stdin=subprocess.DEVNULL,
            stdout=out_tmp,
            stderr=err_tmp,
            start_new_session=True,
        )
    except Exception as exc:
        out_tmp.close()
        err_tmp.close()
        return {
            "ok": False,
            "exit_code": 127,
            "stdout": "",
            "stderr": str(exc),
            "duration_ms": int((time.monotonic() - started) * 1000),
            "truncated": False,
            "error": str(exc),
        }
    timed_out = False
    try:
        if timeout and timeout > 0:
            code = proc.wait(timeout=timeout)
        else:
            code = proc.wait()
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=2)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                pass
        code = 124
    except Exception:
        code = 1
    duration_ms = int((time.monotonic() - started) * 1000)
    limit_bytes = max(64 * 1024, int(max_chars) * 4 + 8192)

    def read_tmp(f) -> str:
        try:
            f.seek(0)
            data = f.read(limit_bytes)
            return data.decode("utf-8", errors="replace")
        except Exception:
            return ""
        finally:
            try:
                f.close()
            except Exception:
                pass

    stdout = read_tmp(out_tmp)
    stderr = read_tmp(err_tmp)
    stdout, stderr, truncated = _truncate_pair(stdout, stderr, max_chars)
    if timed_out:
        stderr = (stderr + "\n[colab-worker] command timeout").strip()
    return {
        "ok": code == 0 and not timed_out,
        "exit_code": code,
        "stdout": stdout,
        "stderr": stderr,
        "duration_ms": duration_ms,
        "truncated": truncated,
        "error": None if code == 0 else (stderr.strip() or f"exit code {code}"),
        "error_code": None if code == 0 else ("COMMAND_TIMEOUT" if timed_out else "ADAPTER_ERROR"),
    }


def _runner_call(subcommand: str, args: list[str], timeout: float = 30.0) -> dict:
    if not RUNNER.exists():
        return {"ok": False, "error": "remote_runner.py missing"}
    try:
        res = subprocess.run(
            [sys.executable, str(RUNNER), subcommand, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    lines = [line for line in (res.stdout or "").strip().splitlines() if line.strip()]
    if lines:
        try:
            return json.loads(lines[-1])
        except Exception:
            pass
    return {"ok": False, "error": (res.stderr or res.stdout or "runner failed")[-400:]}


class Handler(BaseHTTPRequestHandler):
    server_version = "ColabWorkerDaemon/0.1"

    def log_message(self, fmt, *args):  # noqa: A003
        sys.stderr.write("[colab-daemon] " + (fmt % args) + "\n")

    def _auth(self) -> bool:
        if not API_KEY:
            _json_response(self, 503, {"ok": False, "error": "API key not configured"})
            return False
        if _rate_limited(self.client_address[0] if self.client_address else "unknown"):
            _json_response(self, 429, {"ok": False, "error": "rate limited"})
            return False
        if self.headers.get("X-API-Key", "") != API_KEY:
            _json_response(self, 401, {"ok": False, "error": "unauthorized"})
            return False
        return True

    def _body_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 50 * 1024 * 1024))
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path == "/health":
            _json_response(
                self,
                200,
                {
                    "ok": True,
                    "state": "ready",
                    "worker_dir": str(WORKER_DIR),
                    "cwd": "/content",
                    "python": sys.version.split()[0],
                    "tasks": len(list(TASKS_DIR.iterdir())) if TASKS_DIR.exists() else 0,
                    "time": time.time(),
                },
            )
            return
        if not self._auth():
            return
        if parsed.path == "/v1/resolve":
            path = (query.get("path") or ["/content"])[0]
            norm = os.path.normpath(path)
            real = os.path.realpath(norm)
            _json_response(
                self,
                200,
                {
                    "ok": True,
                    "path": norm,
                    "realpath": real,
                    "exists": os.path.exists(norm),
                    "is_symlink": os.path.islink(norm),
                    "size": os.path.getsize(real) if os.path.isfile(real) else None,
                },
            )
            return
        if parsed.path == "/v1/size":
            path = (query.get("path") or [""])[0]
            real = os.path.realpath(path)
            _json_response(
                self,
                200,
                {
                    "ok": True,
                    "path": real,
                    "exists": os.path.exists(real),
                    "size": os.path.getsize(real) if os.path.isfile(real) else None,
                },
            )
            return
        if parsed.path == "/v1/download":
            path = (query.get("path") or [""])[0]
            if not os.path.isfile(path):
                _json_response(self, 404, {"ok": False, "error": "file not found"})
                return
            try:
                data = Path(path).read_bytes()
                _json_response(
                    self,
                    200,
                    {
                        "ok": True,
                        "path": path,
                        "size": len(data),
                        "content_b64": base64.b64encode(data).decode("ascii"),
                    },
                )
            except Exception as exc:
                _json_response(self, 500, {"ok": False, "error": str(exc)})
            return
        if parsed.path.startswith("/v1/tasks/"):
            parts = parsed.path.strip("/").split("/")
            if len(parts) >= 4 and parts[2] == "tasks" and parts[3] == "status":
                pass
            # /v1/tasks/<id>/status or /logs
            if len(parts) == 4 and parts[0] == "v1" and parts[1] == "tasks":
                task_id = parts[2]
                action = parts[3]
                if action == "status":
                    _json_response(self, 200, _runner_call("status", [task_id]))
                    return
                if action == "logs":
                    tail = (query.get("tail") or ["100"])[0]
                    _json_response(self, 200, _runner_call("logs", [task_id, str(tail)]))
                    return
        _json_response(self, 404, {"ok": False, "error": "not found"})

    def do_POST(self):  # noqa: N802
        if not self._auth():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        payload = self._body_json()
        if path == "/v1/exec":
            result = run_limited(
                str(payload.get("command", "")),
                str(payload.get("cwd") or "/content"),
                payload.get("env") or {},
                str(payload.get("shell") or "/bin/bash"),
                float(payload.get("timeout") or 60),
                int(payload.get("max_output_chars") or 20000),
            )
            _json_response(self, 200, result)
            return
        if path == "/v1/tasks":
            spec = {
                "task_id": str(payload.get("task_id") or "task"),
                "command": str(payload.get("command", "")),
                "cwd": str(payload.get("cwd") or "/content"),
                "env": payload.get("env") or {},
                "shell": str(payload.get("shell") or "/bin/bash"),
            }
            b64 = base64.b64encode(json.dumps(spec, ensure_ascii=False).encode("utf-8")).decode("ascii")
            _json_response(self, 200, _runner_call("background", [b64], timeout=60))
            return
        if path.startswith("/v1/tasks/") and path.endswith("/kill"):
            parts = path.strip("/").split("/")
            task_id = parts[2]
            sig = str(payload.get("signal") or "TERM")
            _json_response(self, 200, _runner_call("kill", [task_id, sig], timeout=30))
            return
        if path == "/v1/upload":
            target = str(payload.get("path") or "")
            if not target.startswith("/content/"):
                _json_response(self, 403, {"ok": False, "error": "path must be under /content"})
                return
            try:
                data = base64.b64decode(payload.get("content_b64") or "")
                p = Path(target)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
                os.chmod(p, 0o600)
                _json_response(self, 200, {"ok": True, "path": target, "size": len(data)})
            except Exception as exc:
                _json_response(self, 500, {"ok": False, "error": str(exc)})
            return
        _json_response(self, 404, {"ok": False, "error": "not found"})

    def do_POST_UNUSED(self):  # pragma: no cover
        pass


def main(argv: list[str]) -> int:
    global API_KEY, WORKER_DIR, TASKS_DIR, RUNNER, RATE_LIMIT_PER_MINUTE
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args(argv[1:])
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    API_KEY = str(cfg.get("api_key") or "")
    if not API_KEY:
        print("api_key required", file=sys.stderr)
        return 2
    try:
        RATE_LIMIT_PER_MINUTE = int(cfg.get("rate_limit_per_minute", 120))
    except (TypeError, ValueError):
        RATE_LIMIT_PER_MINUTE = 120
    WORKER_DIR = Path(cfg.get("worker_dir") or DEFAULT_WORKER_DIR)
    TASKS_DIR = WORKER_DIR / "tasks"
    RUNNER = WORKER_DIR / "remote_runner.py"
    TASKS_DIR.mkdir(parents=True, exist_ok=True)
    host = str(cfg.get("host") or "127.0.0.1")
    port = int(cfg.get("port") or 18765)
    if host in ("0.0.0.0", "::") and not cfg.get("allow_public"):
        print("refusing to bind public address without allow_public", file=sys.stderr)
        return 2
    server = ThreadingHTTPServer((host, port), Handler)
    sys.stderr.write(f"[colab-daemon] listening on {host}:{port}\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
