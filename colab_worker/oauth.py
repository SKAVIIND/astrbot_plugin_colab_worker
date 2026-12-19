"""Google Colab OAuth2 web login flow backed by google-colab-cli's OAuth client."""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from .config import Config
from .models import ColabError, ErrorCode
from .redaction import redact_text

FALLBACK_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/colaboratory",
    "https://www.googleapis.com/auth/drive.file",
]
FALLBACK_REDIRECT_URI = "https://sdk.cloud.google.com/applicationdefaultauthcode.html"
FLOW_TTL_SECONDS = 600


class OAuthLoginManager:
    def __init__(self, config: Config, logger=None, audit=None) -> None:
        self.config = config
        self.logger = logger
        self.audit = audit
        self._flows: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._env_lock = threading.Lock()
        self.token_path = (
            config.colab_home_dir / ".config" / "colab-cli" / "token.json"
        )
        self.keyring_path = (
            config.colab_home_dir
            / ".local"
            / "share"
            / "python_keyring"
            / "keyring_pass.cfg"
        )

    def _log(self, method: str, msg: str, *args, **kwargs) -> None:
        if not self.logger:
            return
        try:
            getattr(self.logger, method)(msg, *args, **kwargs)
        except Exception:
            pass

    def _client_config(self) -> dict[str, Any]:
        candidates: list[Path] = []
        home_cfg = Path(os.path.expanduser("~/.colab-cli-oauth-config.json"))
        candidates.append(home_cfg)
        plugin_cfg = self.config.colab_home_dir / ".colab-cli-oauth-config.json"
        candidates.append(plugin_cfg)
        for path in candidates:
            if path.exists():
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        return data
                except Exception:
                    continue
        try:
            from importlib import resources

            cfg_file = resources.files("colab_cli").joinpath("oauth_config.json")
            if cfg_file.is_file():
                data = json.loads(cfg_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception as exc:
            raise ColabError(
                ErrorCode.INTERNAL_ERROR,
                f"读取 Colab CLI OAuth 客户端配置失败: {redact_text(str(exc))}",
            ) from exc
        raise ColabError(
            ErrorCode.CLI_NOT_FOUND,
            "未找到 google-colab-cli 的 OAuth 配置，请先在插件页面安装 Colab CLI。",
        )

    @staticmethod
    def _scopes_and_redirect() -> tuple[list[str], str]:
        try:
            from colab_cli.auth import PUBLIC_SCOPES, REMOTE_REDIRECT_URI

            return list(PUBLIC_SCOPES), str(REMOTE_REDIRECT_URI)
        except Exception:
            return list(FALLBACK_SCOPES), FALLBACK_REDIRECT_URI

    def status(self) -> dict[str, Any]:
        logged_in = False
        token_source = ""
        token_valid = False
        if self.token_path.exists():
            try:
                data = json.loads(self.token_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and (data.get("token") or data.get("refresh_token")):
                    logged_in = True
                    token_source = "file"
                    token_valid = bool(data.get("refresh_token") or data.get("token"))
            except Exception:
                pass
        if not logged_in and self.keyring_path.exists():
            try:
                if self.keyring_path.stat().st_size > 0:
                    logged_in = True
                    token_source = "keyring"
                    token_valid = True
            except OSError:
                pass
        try:
            import importlib.util

            oauth_deps = bool(
                importlib.util.find_spec("google_auth_oauthlib")
                and importlib.util.find_spec("colab_cli")
            )
        except Exception:
            oauth_deps = False
        adc_key = self.config.get_str("service_account_key_path")
        adc_configured = bool(
            os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or adc_key
        )
        now = time.time()
        self._prune_flows(now)
        return {
            "ok": True,
            "auth_mode": self.config.auth_mode,
            "oauth_available": oauth_deps,
            "oauth_logged_in": logged_in,
            "oauth_token_source": token_source,
            "oauth_token_valid": token_valid,
            "adc_configured": adc_configured,
            "proxy_enabled": self.config.get_bool("proxy_enabled", False),
            "pending_flows": len(self._flows),
            "flow_ttl_seconds": FLOW_TTL_SECONDS,
        }

    def _prune_flows(self, now: Optional[float] = None) -> None:
        now = now if now is not None else time.time()
        expired = [
            fid
            for fid, item in self._flows.items()
            if now - float(item.get("created_at", 0)) > FLOW_TTL_SECONDS
        ]
        for fid in expired:
            self._flows.pop(fid, None)

    async def start_flow(self) -> dict[str, Any]:
        async with self._lock:
            self._prune_flows()
            try:
                from google_auth_oauthlib.flow import InstalledAppFlow
            except Exception as exc:
                raise ColabError(
                    ErrorCode.CLI_NOT_FOUND,
                    f"缺少 google-auth-oauthlib（随 google-colab-cli 安装）: {redact_text(str(exc))}",
                ) from exc
            client_config = self._client_config()
            scopes, redirect_uri = self._scopes_and_redirect()
            try:
                flow = InstalledAppFlow.from_client_config(client_config, scopes)
                flow.redirect_uri = redirect_uri
                auth_url, _ = flow.authorization_url(
                    prompt="consent",
                    token_usage="remote",
                )
            except Exception as exc:
                raise ColabError(
                    ErrorCode.INTERNAL_ERROR,
                    f"生成 Google 授权链接失败: {redact_text(str(exc))}",
                ) from exc
            if len(self._flows) >= 5:
                oldest = sorted(self._flows.items(), key=lambda kv: kv[1].get("created_at", 0))
                for old_id, _ in oldest[: len(self._flows) - 4]:
                    self._flows.pop(old_id, None)
            flow_id = "oauth_" + uuid.uuid4().hex[:12]
            self._flows[flow_id] = {"flow": flow, "created_at": time.time()}
            if self.audit:
                try:
                    await self.audit.log("oauth_login_start", flow_id=flow_id)
                except Exception:
                    pass
            return {
                "ok": True,
                "flow_id": flow_id,
                "auth_url": auth_url,
                "redirect_uri": redirect_uri,
                "expires_in": FLOW_TTL_SECONDS,
                "auth_mode": self.config.auth_mode,
                "message": "已生成 Google 授权链接，请在浏览器打开并完成授权，然后把授权码粘贴回插件页面。",
            }

    def _exchange(self, flow: Any, code: str) -> str:
        # Same semantics as google-colab-cli's remote OAuth flow.
        # Apply plugin proxy config because token exchange runs inside the
        # AstrBot process (not inside a colab CLI subprocess).
        proxy_env = self.config.proxy_env()
        proxy_url = self.config.get_str("proxy_url") if self.config.get_bool("proxy_enabled", False) else ""
        session = getattr(flow, "oauth2session", None)
        if session is not None and proxy_url:
            try:
                session.proxies.update({"http": proxy_url, "https": proxy_url})
            except Exception:
                pass
        if not proxy_env:
            flow.oauth2session.scope = None
            token = flow.fetch_token(code=code)
            flow.oauth2session.scope = token.get("scope")
            return flow.credentials.to_json()

        with self._env_lock:
            saved: dict[str, Any] = {}
            for key, value in proxy_env.items():
                saved[key] = os.environ.get(key)
                os.environ[key] = value
            try:
                flow.oauth2session.scope = None
                token = flow.fetch_token(code=code)
                flow.oauth2session.scope = token.get("scope")
                return flow.credentials.to_json()
            finally:
                for key, old in saved.items():
                    if old is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = old

    def _save_token_file(self, token_json: str) -> None:
        target = self.token_path
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(target.parent, 0o700)
            os.chmod(target.parent.parent, 0o700)
        except OSError:
            pass
        tmp = target.with_suffix(".tmp")
        tmp.write_text(token_json, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass

    async def complete_flow(self, flow_id: str, code: str) -> dict[str, Any]:
        code = (code or "").strip()
        if not code:
            raise ColabError(ErrorCode.INVALID_ARGUMENT, "请填写 Google 返回的授权码")
        async with self._lock:
            self._prune_flows()
            item = self._flows.get(flow_id)
            if not item:
                raise ColabError(
                    ErrorCode.INVALID_ARGUMENT,
                    "授权会话不存在或已过期，请重新点击“跳转 Google 授权登录”。",
                )
            flow = item["flow"]
            try:
                token_json = await asyncio.wait_for(
                    asyncio.to_thread(self._exchange, flow, code),
                    timeout=90,
                )
            except asyncio.TimeoutError as exc:
                if self.audit:
                    try:
                        await self.audit.log(
                            "oauth_login_failed", flow_id=flow_id, error="timeout"
                        )
                    except Exception:
                        pass
                raise ColabError(ErrorCode.COMMAND_TIMEOUT, "兑换授权码超时，请重试") from exc
            except Exception as exc:
                msg = redact_text(str(exc))
                if self.audit:
                    try:
                        await self.audit.log(
                            "oauth_login_failed", flow_id=flow_id, error=msg
                        )
                    except Exception:
                        pass
                raise ColabError(
                    ErrorCode.AUTH_FAILED,
                    f"授权码兑换失败: {msg}",
                ) from exc
            try:
                self._save_token_file(token_json)
            except Exception as exc:
                raise ColabError(
                    ErrorCode.INTERNAL_ERROR,
                    f"保存 OAuth 凭据失败: {redact_text(str(exc))}",
                ) from exc
            self._flows.pop(flow_id, None)
            if self.audit:
                try:
                    await self.audit.log(
                        "oauth_login_success",
                        flow_id=flow_id,
                        auth_mode=self.config.auth_mode,
                    )
                except Exception:
                    pass
            note = ""
            if self.config.auth_mode != "oauth2":
                note = (
                    f"当前 auth_mode={self.config.auth_mode}；如需使用网页 OAuth 登录，"
                    "请在插件配置中把 auth_mode 改为 oauth2 并重载/保存。"
                )
            return {
                "ok": True,
                "logged_in": True,
                "auth_mode": self.config.auth_mode,
                "message": "Google OAuth 登录授权成功。",
                "note": note,
            }

    async def logout(self) -> dict[str, Any]:
        async with self._lock:
            removed: list[str] = []
            for path, label in (
                (self.token_path, "token_file"),
                (self.keyring_path, "keyring_file"),
            ):
                try:
                    if path.exists():
                        path.unlink()
                        removed.append(label)
                except OSError:
                    pass
            self._flows.clear()
            if self.audit:
                try:
                    await self.audit.log("oauth_logout", removed=removed)
                except Exception:
                    pass
            return {
                "ok": True,
                "logged_in": False,
                "removed": removed,
                "message": "已清除插件保存的 Google OAuth 登录凭据。",
            }
