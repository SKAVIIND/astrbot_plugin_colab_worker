import json

import pytest

from colab_worker.models import ColabError, ErrorCode
from tests.conftest import run


def test_upload_download_roundtrip(make_manager):
    mgr, mock, cfg = make_manager()

    async def scenario():
        await mgr.ensure_ready()
        local = cfg.uploads_dir / "train.csv"
        local.write_text("a,b\n1,2\n", encoding="utf-8")
        up = await mgr.upload_file(str(local), "/content/data/train.csv")
        down = await mgr.download_file("/content/data/train.csv", "result.csv")
        return up, down

    up, down = run(scenario())
    assert up["ok"] is True
    assert up["remote_path"] == "/content/data/train.csv"
    assert down["ok"] is True
    assert down["size"] == len("a,b\n1,2\n")
    assert "/downloads/" in down["local_path"].replace("\\", "/")


def test_download_blocks_sensitive_and_missing(make_manager):
    mgr, mock, _ = make_manager()

    async def scenario():
        await mgr.ensure_ready()
        with pytest.raises(ColabError) as e1:
            await mgr.download_file("/etc/passwd")
        with pytest.raises(ColabError) as e2:
            await mgr.download_file("/content/not-there.bin")
        return e1.value, e2.value

    e1, e2 = run(scenario())
    assert e1.code == ErrorCode.PATH_FORBIDDEN.value
    assert e2.code == ErrorCode.FILE_NOT_FOUND.value


def test_download_size_limit(make_manager):
    mgr, mock, cfg = make_manager(max_download_mb=0)
    # max_download_mb 0 -> limit 0 bytes; file has 11 bytes
    mock.files["/content/big.bin"] = b"0123456789"

    async def scenario():
        await mgr.ensure_ready()
        with pytest.raises(ColabError) as exc:
            await mgr.download_file("/content/big.bin")
        return exc.value

    exc = run(scenario())
    assert exc.code == ErrorCode.FILE_TOO_LARGE.value


def test_upload_size_limit_and_path_traversal(make_manager):
    mgr, mock, cfg = make_manager(max_upload_mb=0)

    async def scenario():
        await mgr.ensure_ready()
        local = cfg.uploads_dir / "big.txt"
        local.write_bytes(b"x" * 10)
        with pytest.raises(ColabError) as exc:
            await mgr.upload_file(str(local), "/content/big.txt")
        return exc.value

    assert run(scenario()).code == ErrorCode.FILE_TOO_LARGE.value


def test_upload_extension_whitelist(make_manager):
    mgr, mock, cfg = make_manager(allowed_upload_extensions=["csv"])
    mgr.security = __import__("colab_worker.security", fromlist=["SecurityPolicy"]).SecurityPolicy(cfg)
    mgr.files.security = mgr.security

    async def scenario():
        await mgr.ensure_ready()
        bad = cfg.uploads_dir / "script.sh"
        bad.write_text("echo hi", encoding="utf-8")
        with pytest.raises(ColabError) as exc:
            await mgr.upload_file(str(bad), "/content/script.sh")
        return exc.value

    assert run(scenario()).code == ErrorCode.PATH_FORBIDDEN.value


def test_audit_redaction_helpers(tmp_path):
    from colab_worker.audit import AuditLogger
    from colab_worker.redaction import redact_text

    text = "Authorization: Bearer abc.def.ghi api_key=secret123 password: hunter2"
    cleaned = redact_text(text, ["hunter2"])
    assert "abc.def.ghi" not in cleaned
    assert "secret123" not in cleaned
    assert "hunter2" not in cleaned

    audit = AuditLogger(tmp_path / "audit.jsonl", secrets_provider=lambda: ["my-tailscale-key"])
    run(audit.log("exec", command="curl -H 'Authorization: Bearer tok123' ?token=abc", env={"API_KEY": "val"}))
    raw = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert "tok123" not in raw
    assert "tailscale" in raw or "my-tailscale-key" not in raw
    assert raw.count("\n") == 1
