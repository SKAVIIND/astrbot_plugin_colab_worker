import os
import stat

from colab_worker.config import Config
from colab_worker.drive import DriveMountManager
from tests.conftest import run


class FakeInstaller:
    def __init__(self, path):
        self.path = path

    async def wait_ready(self):
        return self.path


class FakeExecutor:
    async def resolve_remote_path(self, path):
        return path


def make_fake_colab(tmp_path, body: str):
    script = tmp_path / "fake-colab"
    script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    os.chmod(script, stat.S_IRWXU)
    return str(script)


def test_drive_mount_waits_auth_then_confirms(tmp_path):
    script = make_fake_colab(
        tmp_path,
        'echo "[colab] REQUIRED: Google Drive Authorization needed."\n'
        'echo "Please visit:"\n'
        'echo "https://accounts.google.com/o/oauth2/auth?client_id=test"\n'
        'read line\n'
        'echo "[colab] Credentials propagated. Resuming mount..."\n'
        'exit 0\n',
    )
    cfg = Config({"auto_mount_drive": False, "drive_mount_path": "/content/drive"}, tmp_path / "data")
    mgr = DriveMountManager(cfg, FakeInstaller(script), lambda: FakeExecutor())

    async def scenario():
        started = await mgr.start("/content/drive")
        assert started["state"] == "waiting_auth"
        assert started["auth_url"].startswith("https://accounts.google.com/")
        job_id = started["job_id"]
        confirmed = await mgr.confirm(job_id)
        return started, confirmed

    started, confirmed = run(scenario())
    assert confirmed["state"] == "mounted"
    assert confirmed["mounted"] is True
    assert mgr.status()["mounted"] is True

    async def stop_scenario():
        await mgr.on_session_stopped()

    run(stop_scenario())
    assert mgr.status()["mounted"] is False


def test_drive_mount_without_auth_completes(tmp_path):
    script = make_fake_colab(
        tmp_path,
        'echo "[colab] Authorizing VM..."\n'
        'echo "[colab] Credentials propagated. Resuming mount..."\n'
        'exit 0\n',
    )
    cfg = Config({"auto_mount_drive": False}, tmp_path / "data")
    mgr = DriveMountManager(cfg, FakeInstaller(script), lambda: FakeExecutor())

    async def scenario():
        return await mgr.start("/content/drive")

    status = run(scenario())
    assert status["state"] == "mounted"
    assert status["mounted"] is True


def test_drive_mount_failure_and_cancel(tmp_path):
    script = make_fake_colab(
        tmp_path,
        'echo "boom error"\n'
        'exit 2\n',
    )
    cfg = Config({"auto_mount_drive": False}, tmp_path / "data")
    mgr = DriveMountManager(cfg, FakeInstaller(script), lambda: FakeExecutor())

    async def scenario():
        return await mgr.start("/content/drive")

    status = run(scenario())
    assert status["state"] == "failed"
    assert status["mounted"] is False
    assert "boom error" in (status.get("last_error") or "")
