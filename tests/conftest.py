import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from colab_worker.adapters.mock import MockExecutor
from colab_worker.config import Config
from colab_worker.manager import ColabManager


@pytest.fixture
def make_manager(tmp_path):
    def _make(**overrides):
        raw = {
            "execution_mode": "cli",
            "security_mode": "confirm",
            "command_default_timeout_seconds": 5,
            "command_max_timeout_seconds": 30,
            "keepalive_interval_seconds": 60,
            "heartbeat_retries": 3,
            "idle_timeout_minutes": 30,
            "max_session_minutes": 300,
            "max_session_grace_seconds": 0,
            "auto_install_colab": False,
            "auto_mount_drive": False,
            "colab_cli_path": "colab",
            "admin_notify_target": ["test:FriendMessage:admin"],
        }
        raw.update(overrides)
        cfg = Config(raw, tmp_path / "plugin_data")
        mock = MockExecutor(cfg)
        mgr = ColabManager(cfg, executor=mock)

        async def _fake_wait_ready():
            return "/bin/true"

        mgr.installer.wait_ready = _fake_wait_ready
        return mgr, mock, cfg

    return _make


def run(coro):
    return asyncio.run(coro)
