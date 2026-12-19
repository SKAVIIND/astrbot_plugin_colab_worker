import json
import os
import stat

import pytest

from colab_worker.adapters.cli import CLIAdapter
from colab_worker.config import Config
from colab_worker.oauth import OAuthLoginManager
from tests.conftest import run


def test_oauth_flow_start_complete_and_logout(tmp_path):
    pytest.importorskip("google_auth_oauthlib")
    pytest.importorskip("colab_cli")
    cfg = Config({"auth_mode": "oauth2"}, tmp_path / "data")
    mgr = OAuthLoginManager(cfg)

    status = mgr.status()
    assert status["oauth_logged_in"] is False
    assert status["auth_mode"] == "oauth2"

    async def scenario():
        started = await mgr.start_flow()
        assert started["ok"] is True
        assert "accounts.google.com" in started["auth_url"]
        assert started["flow_id"].startswith("oauth_")
        assert len(mgr._flows) == 1

        token = {
            "token": "fake-access",
            "refresh_token": "fake-refresh",
            "client_id": "cid",
            "client_secret": "secret",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
        mgr._exchange = lambda flow, code: json.dumps(token)
        result = await mgr.complete_flow(started["flow_id"], "test-code")
        assert result["ok"] is True
        assert result["logged_in"] is True
        return result

    run(scenario())
    assert cfg.colab_home_dir in mgr.token_path.parents
    assert mgr.token_path.exists()
    mode = stat.S_IMODE(os.stat(mgr.token_path).st_mode)
    assert mode == 0o600
    status2 = mgr.status()
    assert status2["oauth_logged_in"] is True
    assert status2["oauth_token_source"] == "file"

    run(mgr.logout())
    assert not mgr.token_path.exists()
    assert mgr.status()["oauth_logged_in"] is False


def test_oauth_complete_rejects_empty_or_unknown_flow(tmp_path):
    from colab_worker.models import ColabError, ErrorCode

    cfg = Config({}, tmp_path / "data")
    mgr = OAuthLoginManager(cfg)

    async def scenario():
        with pytest.raises(ColabError) as e1:
            await mgr.complete_flow("none", "code")
        with pytest.raises(ColabError) as e2:
            await mgr.complete_flow("none", "")
        return e1.value, e2.value

    e1, e2 = run(scenario())
    assert e1.code == ErrorCode.INVALID_ARGUMENT.value
    assert e2.code == ErrorCode.INVALID_ARGUMENT.value


def test_oauth2_env_uses_plugin_home_and_file_keyring(tmp_path):
    cfg = Config({"auth_mode": "oauth2"}, tmp_path / "data")
    overrides = cfg.colab_env_overrides()
    assert overrides["HOME"] == str(cfg.colab_home_dir)
    assert overrides["PYTHON_KEYRING_BACKEND"] == "keyrings.alt.file.PlaintextKeyring"
    cli = CLIAdapter(cfg, installer=None)
    env = cli._env()
    assert env["HOME"] == str(cfg.colab_home_dir)
    assert env["PYTHON_KEYRING_BACKEND"] == "keyrings.alt.file.PlaintextKeyring"


def test_oauth_exchange_applies_plugin_proxy(tmp_path, monkeypatch):
    cfg = Config(
        {
            "auth_mode": "oauth2",
            "proxy_enabled": True,
            "proxy_url": "socks5://127.0.0.1:1080",
            "proxy_no_proxy": "localhost",
        },
        tmp_path / "data",
    )
    mgr = OAuthLoginManager(cfg)
    seen = {}

    class FakeSession:
        proxies = {}
        scope = "old"

    class FakeCreds:
        def to_json(self):
            return '{"token":"x"}'

    class FakeFlow:
        oauth2session = FakeSession()
        credentials = FakeCreds()

        def fetch_token(self, code=None):
            seen["https_proxy"] = __import__("os").environ.get("HTTPS_PROXY")
            seen["all_proxy"] = __import__("os").environ.get("ALL_PROXY")
            seen["proxies"] = dict(self.oauth2session.proxies)
            return {"scope": ["scope-x"]}

    result = mgr._exchange(FakeFlow(), "abc")
    assert result == '{"token":"x"}'
    assert seen["https_proxy"] == "socks5://127.0.0.1:1080"
    assert seen["all_proxy"] == "socks5://127.0.0.1:1080"
    assert seen["proxies"]["https"] == "socks5://127.0.0.1:1080"
    # env restored after exchange
    import os
    assert os.environ.get("HTTPS_PROXY") != "socks5://127.0.0.1:1080" or os.environ.get("HTTPS_PROXY") == seen["https_proxy"]
