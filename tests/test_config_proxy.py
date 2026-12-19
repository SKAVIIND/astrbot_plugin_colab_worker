import json

import pytest

from colab_worker.adapters.cli import CLIAdapter
from colab_worker.adapters.daemon import DaemonAdapter
from colab_worker.adapters.ssh import SSHAdapter
from colab_worker.config import Config
from colab_worker.models import ColabError, ErrorCode
from tests.conftest import run


def test_proxy_config_disabled_and_enabled(tmp_path):
    cfg = Config({}, tmp_path / "data")
    assert cfg.proxy_env() == {}
    assert cfg.proxy_env_prefix() == []
    summary = cfg.public_summary()
    assert summary["proxy_enabled"] is False
    assert summary["proxy_configured"] is False
    assert "proxy_url" not in summary

    cfg2 = Config(
        {
            "proxy_enabled": True,
            "proxy_url": "http://user:secret@127.0.0.1:7890",
            "proxy_no_proxy": "127.0.0.1,localhost",
        },
        tmp_path / "data2",
    )
    env = cfg2.proxy_env()
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        assert env[key] == "http://user:secret@127.0.0.1:7890"
    assert env["NO_PROXY"] == "127.0.0.1,localhost"
    assert env["no_proxy"] == "127.0.0.1,localhost"
    prefix = cfg2.proxy_env_prefix()
    assert prefix[0] == "env"
    assert any(x.startswith("HTTPS_PROXY=") for x in prefix)
    assert any(x.startswith("NO_PROXY=") for x in prefix)
    summary2 = cfg2.public_summary()
    assert summary2["proxy_enabled"] is True
    assert summary2["proxy_configured"] is True
    assert "secret" not in json.dumps(summary2, ensure_ascii=False)


def test_proxy_enabled_without_url_rejected(tmp_path):
    cfg = Config({"proxy_enabled": True, "proxy_url": ""}, tmp_path / "data")
    with pytest.raises(ColabError) as exc:
        cfg.validate_for_execution()
    assert exc.value.code == ErrorCode.INVALID_ARGUMENT.value


def test_adapters_apply_proxy_env_and_ssh_proxy_command(tmp_path):
    cfg = Config(
        {
            "proxy_enabled": True,
            "proxy_url": "socks5h://127.0.0.1:1080",
            "proxy_no_proxy": "localhost",
        },
        tmp_path / "data",
    )
    cli = CLIAdapter(cfg, installer=None)
    env = cli._env()
    assert env["HTTPS_PROXY"] == "socks5h://127.0.0.1:1080"
    assert env["ALL_PROXY"] == "socks5h://127.0.0.1:1080"
    assert env["NO_PROXY"] == "localhost"

    daemon = DaemonAdapter(cfg, installer=None)
    assert daemon._env()["HTTPS_PROXY"] == "socks5h://127.0.0.1:1080"

    class FakeInstaller:
        async def wait_ready(self):
            return "/usr/bin/colab"

    ssh = SSHAdapter(cfg, installer=FakeInstaller())

    async def fake_key():
        return str(tmp_path / "key")

    ssh._ensure_keypair = fake_key

    async def scenario():
        return await ssh._proxy_command()

    cmd = run(scenario())
    assert cmd[0] == "env"
    assert any(x == "HTTPS_PROXY=socks5h://127.0.0.1:1080" for x in cmd)
    assert any(x == "NO_PROXY=localhost" for x in cmd)
    assert "/usr/bin/colab" in cmd
    assert "--proxy-mode" in cmd
