"""Configuration defaults, paths, and light-weight accessors."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping

from . import PLUGIN_NAME
from .models import ColabError, ErrorCode

DEFAULT_DANGEROUS_PATTERNS = [
    r"(^|[\s;&|])rm\s+-rf?\s+(/|/\*|~|\$HOME)([\s;&|]|$)",
    r"(^|[\s;&|])(sudo|su|doas)([\s;&|]|$)",
    r"(^|[\s;&|])(shutdown|reboot|halt|poweroff)([\s;&|]|$)",
    r"(^|[\s;&|])(mkfs|fdisk|parted)([\s.]|$)",
    r"(^|[\s;&|])dd\s+",
    r"(^|[\s;&|])(chmod|chown)\s+-R\s+[^\n]*\s/(\s|$)",
    r"(^|[\s;&|])(curl|wget)[^\n]*\|\s*(ba)?sh",
    r"/etc/(passwd|shadow|sudoers)",
    r"(\.ssh|id_rsa|id_ed25519|\.env|credentials|service[-_]?account)",
    r"(^|[\s;&|])(base64|nc|ncat|socat)\b[^\n]*(\||>|<)",
    r">\s*/dev/sd[a-z]",
]

DEFAULT_ALLOWED_COMMANDS = [
    "ls", "pwd", "echo", "cat", "head", "tail", "grep", "find", "wc",
    "whoami", "id", "uname", "df", "du", "free", "ps", "date", "env",
    "python", "python3", "pip", "pip3", "nvidia-smi", "nvidia-smi.exe",
    "mkdir", "touch", "cp", "mv", "git", "sed", "awk", "sort", "uniq",
    "realpath", "readlink", "stat", "sha256sum", "md5sum", "tar", "zip", "unzip",
]

DEFAULTS: dict[str, Any] = {
    "auto_install_colab": True,
    "colab_install_timeout_seconds": 600,
    "proxy_enabled": False,
    "proxy_url": "",
    "proxy_no_proxy": "127.0.0.1,localhost,host.docker.internal",
    "colab_cli_path": "colab",
    "session_name": "astrbot-worker",
    "auto_mount_drive": True,
    "drive_mount_path": "/content/drive",
    "gpu_type": "",
    "auth_mode": "adc",
    "service_account_key_path": "",
    "execution_mode": "ssh",
    "service_host": "127.0.0.1",
    "service_port": 18765,
    "service_api_key": "",
    "tunnel_mode": "none",
    "tailscale_auth_key_env": "TAILSCALE_AUTH_KEY",
    "init_script_path": "",
    "keepalive_interval_seconds": 90,
    "heartbeat_retries": 3,
    "idle_timeout_minutes": 30,
    "max_session_minutes": 300,
    "max_session_grace_seconds": 60,
    "startup_timeout_seconds": 180,
    "command_default_timeout_seconds": 60,
    "command_max_timeout_seconds": 600,
    "max_output_chars": 20000,
    "max_upload_mb": 100,
    "max_download_mb": 100,
    "max_concurrent_commands": 2,
    "security_mode": "confirm",
    "dangerous_command_patterns": DEFAULT_DANGEROUS_PATTERNS,
    "allowed_commands": DEFAULT_ALLOWED_COMMANDS,
    "admin_notify_target": [],
    "approval_timeout_seconds": 300,
    "allow_admin_self_confirm": False,
    "force_reclaim_with_tasks": False,
    "upload_allowed_dirs": [],
    "allowed_upload_extensions": [],
    "allowed_download_extensions": [],
    "remote_allowed_roots": ["/content"],
    "audit_log_path": "",
    "log_level": "INFO",
    "ssh_key_path": "",
    "colab_config_path": "",
}


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "是", "开")
    return bool(value)


class Config:
    """Reads flat plugin config with defaults and resolves private data paths."""

    def __init__(self, raw: Mapping[str, Any] | None, data_dir: Path) -> None:
        self.raw = dict(raw or {})
        self.data_dir = Path(data_dir)
        self.uploads_dir = self.data_dir / "uploads"
        self.downloads_dir = self.data_dir / "downloads"
        self.logs_dir = self.data_dir / "logs"
        self.keys_dir = self.data_dir / "keys"
        self.cli_dir = self.data_dir / "cli"
        self.colab_home_dir = self.data_dir / "home"
        self.state_path = self.data_dir / "state.json"
        self.approvals_path = self.data_dir / "approvals.json"
        self.install_status_path = self.data_dir / "install_status.json"

        self.audit_path = self._resolve_data_path(
            self.get_str("audit_log_path") or "audit.jsonl"
        )
        self.ssh_key_path = self._resolve_data_path(
            self.get_str("ssh_key_path") or "keys/id_ed25519"
        )
        self.colab_config_path = self._resolve_data_path(
            self.get_str("colab_config_path") or "cli/sessions.json"
        )
        self.ensure_dirs()

    def ensure_dirs(self) -> None:
        for path in (
            self.data_dir,
            self.uploads_dir,
            self.downloads_dir,
            self.logs_dir,
            self.keys_dir,
            self.cli_dir,
            self.colab_home_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        self.ssh_key_path.parent.mkdir(parents=True, exist_ok=True)
        self.colab_config_path.parent.mkdir(parents=True, exist_ok=True)

    def _resolve_data_path(self, value: str) -> Path:
        p = Path(value).expanduser()
        if not p.is_absolute():
            p = self.data_dir / p
        return p

    def get(self, key: str, default: Any = None) -> Any:
        if key in self.raw and self.raw[key] is not None:
            return self.raw[key]
        if key in DEFAULTS:
            return DEFAULTS[key]
        return default

    def get_str(self, key: str, default: str = "") -> str:
        value = self.get(key, default)
        return "" if value is None else str(value).strip()

    def get_bool(self, key: str, default: bool = False) -> bool:
        value = self.get(key, default)
        if value is None:
            return default
        return _truthy(value)

    def get_int(self, key: str, default: int = 0) -> int:
        try:
            return int(self.get(key, default))
        except (TypeError, ValueError):
            try:
                return int(DEFAULTS.get(key, default))
            except (TypeError, ValueError):
                return default

    def get_list(self, key: str) -> list[str]:
        value = self.get(key, DEFAULTS.get(key, []))
        if value is None:
            return []
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return []
            if text.startswith("["):
                import json

                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, list):
                        return [str(x) for x in parsed if str(x).strip()]
                except Exception:
                    pass
            return [line.strip() for line in text.splitlines() if line.strip()]
        if isinstance(value, (list, tuple, set)):
            return [str(x) for x in value if str(x).strip()]
        return [str(value)]

    @property
    def auth_mode(self) -> str:
        mode = self.get_str("auth_mode", "adc").lower()
        if mode not in ("adc", "service_account", "oauth2"):
            return "adc"
        return mode

    @property
    def cli_auth_arg(self) -> str:
        return "oauth2" if self.auth_mode == "oauth2" else "adc"

    @property
    def execution_mode(self) -> str:
        mode = self.get_str("execution_mode", "ssh").lower()
        return mode if mode in ("ssh", "daemon", "cli") else "ssh"

    @property
    def security_mode(self) -> str:
        mode = self.get_str("security_mode", "confirm").lower()
        return mode if mode in ("safe", "confirm", "unsafe") else "confirm"

    def proxy_env(self) -> dict[str, str]:
        if not self.get_bool("proxy_enabled", False):
            return {}
        url = self.get_str("proxy_url")
        if not url:
            return {}
        env = {
            "HTTP_PROXY": url,
            "HTTPS_PROXY": url,
            "ALL_PROXY": url,
            "http_proxy": url,
            "https_proxy": url,
            "all_proxy": url,
        }
        no_proxy = self.get_str("proxy_no_proxy")
        if no_proxy:
            env["NO_PROXY"] = no_proxy
            env["no_proxy"] = no_proxy
        return env

    def colab_env_overrides(self) -> dict[str, str]:
        env: dict[str, str] = {}
        if self.auth_mode == "oauth2":
            # Keep CLI legacy token / keyrings.alt files inside plugin_data.
            env["HOME"] = str(self.colab_home_dir)
            env["PYTHON_KEYRING_BACKEND"] = "keyrings.alt.file.PlaintextKeyring"
        env.update(self.proxy_env())
        return env

    def proxy_env_prefix(self) -> list[str]:
        """Return argv prefix for wrapping a local subprocess with proxy env."""
        pairs = self.proxy_env()
        if not pairs:
            return []
        argv = ["env"]
        for key in sorted(pairs):
            argv.append(f"{key}={pairs[key]}")
        return argv

    def colab_env_prefix(self) -> list[str]:
        pairs = self.colab_env_overrides()
        if not pairs:
            return []
        argv = ["env"]
        for key in sorted(pairs):
            argv.append(f"{key}={pairs[key]}")
        return argv

    def upload_allowed_dirs(self) -> list[Path]:
        dirs = [self.uploads_dir]
        for raw in self.get_list("upload_allowed_dirs"):
            p = Path(raw).expanduser()
            if not p.is_absolute():
                p = self.data_dir / p
            dirs.append(p.resolve())
        return dirs

    def remote_allowed_roots(self) -> list[str]:
        roots = self.get_list("remote_allowed_roots") or ["/content"]
        return roots

    def public_summary(self) -> dict[str, Any]:
        return {
            "auto_install_colab": self.get_bool("auto_install_colab", True),
            "proxy_enabled": self.get_bool("proxy_enabled", False),
            "proxy_configured": bool(self.get_str("proxy_url")),
            "colab_cli_path": self.get_str("colab_cli_path", "colab"),
            "session_name": self.get_str("session_name", "astrbot-worker"),
            "gpu_type": self.get_str("gpu_type", ""),
            "auth_mode": self.auth_mode,
            "service_account_key_configured": bool(
                self.get_str("service_account_key_path")
                or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
            ),
            "execution_mode": self.execution_mode,
            "auto_mount_drive": self.get_bool("auto_mount_drive", True),
            "drive_mount_path": self.get_str("drive_mount_path", "/content/drive"),
            "service_host": self.get_str("service_host", "127.0.0.1"),
            "service_port": self.get_int("service_port", 18765),
            "service_api_key_configured": bool(self.get_str("service_api_key")),
            "tunnel_mode": self.get_str("tunnel_mode", "none"),
            "keepalive_interval_seconds": self.get_int("keepalive_interval_seconds", 90),
            "idle_timeout_minutes": self.get_int("idle_timeout_minutes", 30),
            "max_session_minutes": self.get_int("max_session_minutes", 300),
            "security_mode": self.security_mode,
            "max_concurrent_commands": self.get_int("max_concurrent_commands", 2),
            "max_output_chars": self.get_int("max_output_chars", 20000),
            "audit_log_path": str(self.audit_path),
            "log_level": self.get_str("log_level", "INFO"),
            "data_dir": str(self.data_dir),
        }

    def validate_for_execution(self) -> None:
        if self.get_bool("proxy_enabled", False) and not self.get_str("proxy_url"):
            raise ColabError(
                ErrorCode.INVALID_ARGUMENT,
                "已开启 proxy_enabled，但 proxy_url 为空；请填写代理地址或关闭代理。",
            )
        if self.execution_mode == "daemon":
            if not self.get_str("service_api_key"):
                raise ColabError(
                    ErrorCode.INVALID_ARGUMENT,
                    "daemon 模式必须设置 service_api_key，且默认不要把服务暴露到公网。",
                )
            if self.get_str("tunnel_mode") == "cloudflared" and not self.get_str(
                "service_api_key"
            ):
                raise ColabError(ErrorCode.INVALID_ARGUMENT, "cloudflared 模式必须设置 API Key")
