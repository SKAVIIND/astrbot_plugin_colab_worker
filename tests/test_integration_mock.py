import asyncio
import os
import stat
import sys

from colab_worker.config import Config
from colab_worker.installer import ColabCliInstaller
from colab_worker.subprocess_utils import run_command
from tests.conftest import run


def test_mock_integration_full_flow(make_manager):
    mgr, mock, cfg = make_manager(
        security_mode="confirm",
        idle_timeout_minutes=1,
        max_session_minutes=10,
    )

    async def scenario():
        await mgr.ensure_ready()
        status = mgr.status_dict()
        assert status["state"] == "READY"

        gpu = await mgr.exec_command("nvidia-smi", actor_id="a", actor_name="A")
        assert gpu["ok"] is True and "T4" in gpu["stdout"]

        install = await mgr.exec_command("pip install -q numpy", background=True)
        task_id = install["background_task_id"]
        logs = await mgr.task_logs(task_id, tail=50)
        assert task_id == logs["task_id"]

        local = cfg.uploads_dir / "input.txt"
        local.write_text("hello", encoding="utf-8")
        up = await mgr.upload_file(str(local), "/content/input.txt")
        assert up["ok"] is True
        down = await mgr.download_file("/content/input.txt", "output.txt")
        assert down["size"] == 5

        dangerous = await mgr.exec_command("rm -rf /", actor_id="a", actor_name="A")
        assert dangerous["status"] == "pending_approval"

        killed = await mgr.kill_task(task_id)
        assert killed["ok"] is True

        stopped = await mgr.stop(force=False)
        assert stopped["ok"] is True
        return status, gpu

    status, gpu = run(scenario())
    assert status["execution_mode"] == "cli"
    assert "timeout" not in gpu


def test_subprocess_utils_truncates_output():
    async def scenario():
        code = "print('a' * 100000)"
        return await run_command([sys.executable, "-c", code], timeout=10, max_output_bytes=1024)

    res = run(scenario())
    assert res.returncode == 0
    assert len(res.stdout) <= 1024
    assert res.stdout_truncated is True


def test_installer_detects_executable(tmp_path):
    script = tmp_path / "fake-colab"
    script.write_text("#!/bin/sh\necho fake-colab 9.9.9\n", encoding="utf-8")
    os.chmod(script, stat.S_IRWXU)
    cfg = Config({"colab_cli_path": str(script), "auto_install_colab": False}, tmp_path / "data")
    installer = ColabCliInstaller(cfg)

    async def scenario():
        return await installer.check()

    status = run(scenario())
    assert status["available"] is True
    assert status["state"] == "installed"
    assert "fake-colab" in status["version"]
