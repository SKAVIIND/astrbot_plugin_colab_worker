#!/usr/bin/env python3
"""Initialize the Colab worker runtime (stdlib only).

Modes:
  ssh     prepare workspace / info
  cli     prepare workspace / info
  daemon  upload/start remote_daemon.py (optionally Tailscale if available)
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

DEFAULT_WORKER_DIR = "/content/.astrbot_worker"


def _which(name: str) -> str:
    return shutil.which(name) or ""


def _redact(text: str, secrets: list[str]) -> str:
    out = text
    for secret in secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "***")
    return out


def _health_check(host: str, port: int, api_key: str, timeout: float = 2.0) -> bool:
    url = f"http://{host}:{port}/health"
    try:
        req = urllib.request.Request(url, headers={"X-API-Key": api_key})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _setup_tailscale(cfg: dict, secrets: list[str], notes: list[str]) -> None:
    if cfg.get("tunnel_mode") != "tailscale":
        return
    auth_key = cfg.get("tailscale_auth_key")
    if not auth_key:
        notes.append("tailscale: auth key missing")
        return
    binary = _which("tailscale")
    if not binary:
        notes.append("tailscale: binary not installed")
        return
    hostname = str(cfg.get("tailscale_hostname") or "astrbot-colab-worker")
    try:
        res = subprocess.run(
            [binary, "up", "--authkey", auth_key, "--hostname", hostname],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if res.returncode != 0:
            notes.append("tailscale up failed: " + _redact((res.stderr or res.stdout)[-300:], secrets))
    except Exception as exc:
        notes.append("tailscale error: " + _redact(str(exc), secrets))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["ssh", "cli", "daemon"], default="cli")
    parser.add_argument("--worker-dir", default=DEFAULT_WORKER_DIR)
    parser.add_argument("--config", default="")
    args = parser.parse_args(argv[1:])

    worker_dir = Path(args.worker_dir)
    (worker_dir / "tasks").mkdir(parents=True, exist_ok=True)
    (worker_dir / "logs").mkdir(parents=True, exist_ok=True)
    (worker_dir / "uploads").mkdir(parents=True, exist_ok=True)

    cfg: dict = {}
    secrets: list[str] = []
    if args.config and Path(args.config).exists():
        try:
            cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    # Environment fallbacks (all optional; config file takes precedence).
    cfg.setdefault("worker_dir", str(worker_dir))
    if not cfg.get("api_key"):
        cfg["api_key"] = os.environ.get("COLAB_WORKER_API_KEY", "")
    if not cfg.get("port"):
        cfg["port"] = os.environ.get("COLAB_WORKER_PORT", "18765")
    if not cfg.get("host"):
        cfg["host"] = os.environ.get("COLAB_WORKER_HOST", "127.0.0.1")
    if not cfg.get("tunnel_mode"):
        cfg["tunnel_mode"] = os.environ.get("COLAB_TUNNEL_MODE", "none")
    if not cfg.get("tailscale_auth_key"):
        ts_env = str(cfg.get("tailscale_auth_key_env") or "TAILSCALE_AUTH_KEY")
        cfg["tailscale_auth_key"] = os.environ.get(ts_env, "")
    for key in ("api_key", "tailscale_auth_key"):
        val = str(cfg.get(key) or "")
        if val:
            secrets.append(val)

    notes: list[str] = []
    disk = {}
    try:
        usage = shutil.disk_usage(worker_dir)
        disk = {"total": usage.total, "used": usage.used, "free": usage.free}
        if usage.free < 200 * 1024 * 1024:
            notes.append("disk free space below 200MB")
    except Exception:
        pass

    info = {
        "ok": True,
        "mode": args.mode,
        "worker_dir": str(worker_dir),
        "cwd": os.getcwd(),
        "python": sys.version.split()[0],
        "python_exe": sys.executable,
        "nvidia_smi": _which("nvidia-smi"),
        "tmux": _which("tmux"),
        "disk": disk,
        "notes": notes,
    }

    if args.mode == "daemon":
        if not cfg.get("api_key"):
            info.update({"ok": False, "error": "daemon mode requires api_key"})
            print(json.dumps(info, ensure_ascii=False))
            return 2
        host = str(cfg.get("host") or "127.0.0.1")
        port = int(cfg.get("port") or 18765)
        tunnel_mode = str(cfg.get("tunnel_mode") or "none")
        if tunnel_mode == "cloudflared":
            info["notes"].append("cloudflared tunnel is opt-in manual; daemon will only listen locally unless configured")
        if tunnel_mode == "tailscale":
            _setup_tailscale(cfg, secrets, info["notes"])

        daemon_src = Path(__file__).resolve().parent / "remote_daemon.py"
        if not daemon_src.exists():
            info.update({"ok": False, "error": "remote_daemon.py missing"})
            print(json.dumps(info, ensure_ascii=False))
            return 2
        # Ensure config file exists with owner-only permissions.
        config_path = worker_dir / "daemon_config.json"
        try:
            config_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            os.chmod(config_path, 0o600)
        except Exception as exc:
            info.update({"ok": False, "error": f"write daemon config failed: {exc}"})
            print(json.dumps(info, ensure_ascii=False))
            return 1

        pid_path = worker_dir / "daemon.pid"
        pid = 0
        if pid_path.exists():
            try:
                pid = int(pid_path.read_text(encoding="utf-8").strip())
            except Exception:
                pid = 0
        alive = False
        if pid:
            try:
                os.kill(pid, 0)
                alive = True
            except Exception:
                alive = False
        if not alive:
            log_path = worker_dir / "logs" / "daemon.log"
            with open(log_path, "ab") as log, open(os.devnull, "rb") as null:
                proc = subprocess.Popen(
                    [sys.executable, str(daemon_src), "--config", str(config_path)],
                    stdin=null,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                    close_fds=True,
                )
            pid_path.write_text(str(proc.pid), encoding="utf-8")
            pid = proc.pid
        info["daemon_pid"] = pid
        deadline = time.time() + 20
        ready = False
        while time.time() < deadline:
            host_check = "127.0.0.1" if host in ("0.0.0.0", "::") else host
            if _health_check(host_check, port, str(cfg.get("api_key"))):
                ready = True
                break
            time.sleep(0.5)
        info["daemon_ready"] = ready
        if not ready:
            info["ok"] = False
            info["error"] = "daemon health check failed (check tunnel/tailscale and service_host)"
        elif tunnel_mode == "tailscale":
            info["notes"].append("tailscale mode: ensure plugin service_host is reachable on the tailnet")

    print(json.dumps(info, ensure_ascii=False))
    return 0 if info.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
