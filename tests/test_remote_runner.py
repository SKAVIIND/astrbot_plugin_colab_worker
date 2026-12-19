import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "colab_worker" / "remote_runner.py"
DAEMON = ROOT / "colab_worker" / "remote_daemon.py"


def _b64(spec: dict) -> str:
    return base64.b64encode(json.dumps(spec, ensure_ascii=False).encode("utf-8")).decode("ascii")


def test_remote_runner_exec_and_background(tmp_path):
    env = os.environ.copy()
    env["COLAB_WORKER_DIR"] = str(tmp_path / "worker")
    spec = {
        "command": "echo out; echo err >&2; exit 3",
        "cwd": str(tmp_path),
        "env": {"DEMO": "1"},
        "shell": "/bin/bash",
        "timeout": 5,
    }
    res = subprocess.run(
        [sys.executable, str(RUNNER), "exec", _b64(spec)],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert res.returncode == 3
    assert "out" in res.stdout
    assert "err" in res.stderr

    bg_spec = {
        "task_id": "bg1",
        "command": "echo line1; sleep 0.2; echo line2; exit 7",
        "cwd": str(tmp_path),
        "env": {},
        "shell": "/bin/bash",
    }
    start = subprocess.run(
        [sys.executable, str(RUNNER), "background", _b64(bg_spec)],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert start.returncode == 0
    assert json.loads(start.stdout.strip())["ok"] is True
    data = {}
    for _ in range(50):
        status = subprocess.run(
            [sys.executable, str(RUNNER), "status", "bg1"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        data = json.loads(status.stdout.strip())
        if data.get("status") != "running":
            break
        time.sleep(0.1)
    assert data["status"] == "exited"
    assert data["exit_code"] == 7
    logs = subprocess.run(
        [sys.executable, str(RUNNER), "logs", "bg1"],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    log_data = json.loads(logs.stdout.strip())
    assert "line1" in log_data["stdout"]
    assert "line2" in log_data["stdout"]


def test_remote_daemon_health_auth_exec(tmp_path):
    import socket
    import urllib.error
    import urllib.request

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    cfg = {
        "host": "127.0.0.1",
        "port": port,
        "api_key": "test-key-123",
        "worker_dir": str(tmp_path / "worker"),
        "tunnel_mode": "none",
    }
    (tmp_path / "worker").mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "daemon.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(DAEMON), "--config", str(cfg_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                with urllib.request.urlopen(base + "/health", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.1)
        else:
            raise AssertionError("daemon did not start")

        req = urllib.request.Request(
            base + "/v1/exec",
            data=json.dumps({"command": "echo hi", "cwd": str(tmp_path), "shell": "/bin/bash", "timeout": 5}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("expected 401")
        except urllib.error.HTTPError as exc:
            assert exc.code == 401

        req = urllib.request.Request(
            base + "/v1/exec",
            data=json.dumps({"command": "echo hi", "cwd": str(tmp_path), "shell": "/bin/bash", "timeout": 5, "max_output_chars": 1000}).encode(),
            headers={"Content-Type": "application/json", "X-API-Key": "test-key-123"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode())
        assert data["ok"] is True
        assert data["exit_code"] == 0
        assert "hi" in data["stdout"]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
