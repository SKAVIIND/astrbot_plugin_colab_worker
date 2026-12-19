"""Secret redaction helpers."""
from __future__ import annotations

import re
from typing import Any, Iterable

_SECRET_KEY_RE = re.compile(
    r"(?i)(api[_-]?key|token|password|passwd|secret|authorization|auth[_-]?key|credential)(\s*['\"]?\s*[:=]\s*['\"]?|\s+)([^\s,'\";]+)"
)
_BEARER_RE = re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._~+/=-]+)")
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:token|key|api_key|access_token|auth|password)=)([^&\s]+)"
)
_ENV_ASSIGN_RE = re.compile(r"(?i)\b([A-Z0-9_]*(?:TOKEN|KEY|SECRET|PASSWORD|PASSWD)[A-Z0-9_]*)=([^\s]+)")


def redact_text(text: str, secrets: Iterable[str] | None = None) -> str:
    if not isinstance(text, str) or not text:
        return text
    out = text
    for secret in secrets or []:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "***")
    out = _BEARER_RE.sub(r"\1***", out)
    out = _QUERY_SECRET_RE.sub(r"\1***", out)
    out = _SECRET_KEY_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}***", out)
    out = _ENV_ASSIGN_RE.sub(lambda m: f"{m.group(1)}=***", out)
    return out


def redact_value(value: Any, secrets: Iterable[str] | None = None) -> Any:
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            lower = str(key).lower()
            if any(
                marker in lower
                for marker in ("secret", "token", "password", "api_key", "api-key", "auth_key")
            ) and not isinstance(item, (bool, dict, list)):
                out[key] = "***"
            else:
                out[key] = redact_value(item, secrets)
        return out
    if isinstance(value, list):
        return [redact_value(item, secrets) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item, secrets) for item in value)
    return value


def redact_env(env: dict[str, str] | None) -> dict[str, str]:
    """Return env key names only; never values."""
    if not env:
        return {}
    return {str(k): "***" for k in env.keys()}


def public_env_keys(env: dict[str, str] | None) -> list[str]:
    return [str(k) for k in (env or {}).keys()]
