from __future__ import annotations

import platform
import socket
from pathlib import Path
from uuid import uuid4

PROFILE_KIMI_CLI_APIKEY = "kimi-cli-apikey"
PROFILE_KIMI_CLI_OAUTH = "kimi-cli-oauth"
PROFILE_CLAUDE_CODE_APIKEY = "claude-code-apikey"

DEFAULT_CLIENT_PROFILE = PROFILE_KIMI_CLI_APIKEY
VALID_CLIENT_PROFILES = (
    PROFILE_KIMI_CLI_APIKEY,
    PROFILE_KIMI_CLI_OAUTH,
    PROFILE_CLAUDE_CODE_APIKEY,
)

ANTHROPIC_DEFAULT_VERSION = "2023-06-01"
ALLOWED_ANTHROPIC_HEADERS = frozenset({"anthropic-version", "anthropic-beta"})
BLOCKED_ANTHROPIC_HEADERS = frozenset(
    {
        "anthropic-api-key",
        "anthropic-auth-token",
        "anthropic-dangerous-direct-browser-access",
    }
)


def normalize_profile_name(value: str | None) -> str:
    name = (value or DEFAULT_CLIENT_PROFILE).strip().lower()
    if name not in VALID_CLIENT_PROFILES:
        raise ValueError(
            "GATEWAY_CLIENT_PROFILE must be one of "
            + ", ".join(VALID_CLIENT_PROFILES)
            + f", got {name!r}"
        )
    return name


def is_anthropic_messages_endpoint(endpoint_path: str) -> bool:
    normalized = endpoint_path.strip("/").lower()
    return normalized == "messages" or normalized.startswith("messages/")


def _ascii_header_value(value: str, *, fallback: str = "unknown") -> str:
    try:
        value.encode("ascii")
        return value.strip()
    except UnicodeEncodeError:
        sanitized = value.encode("ascii", errors="ignore").decode("ascii").strip()
        return sanitized or fallback


def _kimi_cli_version(user_agent: str) -> str:
    _, _, version = user_agent.partition("/")
    return _ascii_header_value(version or "unknown")


def _load_device_id(path: str) -> str:
    device_path = Path(path)
    try:
        existing = device_path.read_text(encoding="ascii").strip()
        if existing:
            return existing
    except (OSError, UnicodeDecodeError):
        pass
    value = uuid4().hex
    try:
        device_path.parent.mkdir(parents=True, exist_ok=True)
        device_path.write_text(value, encoding="ascii")
    except OSError:
        pass
    return value


def _python_stainless_headers(config) -> dict[str, str]:
    return {
        "X-Stainless-Lang": "python",
        "X-Stainless-Package-Version": config.openai_sdk_version,
        "X-Stainless-OS": platform.system() or "unknown",
        "X-Stainless-Arch": platform.machine() or "unknown",
        "X-Stainless-Runtime": "CPython",
        "X-Stainless-Runtime-Version": platform.python_version(),
        "X-Stainless-Retry-Count": "0",
        "X-Stainless-Timeout": str(int(config.read_timeout_seconds)),
    }


def _js_stainless_headers(config) -> dict[str, str]:
    arch = platform.machine().lower()
    if arch in {"x86_64", "amd64"}:
        arch = "x64"
    elif arch in {"aarch64", "arm64"}:
        arch = "arm64"
    return {
        "X-Stainless-Lang": "js",
        "X-Stainless-Package-Version": config.anthropic_sdk_version,
        "X-Stainless-OS": platform.system() or "unknown",
        "X-Stainless-Arch": arch or "unknown",
        "X-Stainless-Runtime": "node",
        "X-Stainless-Runtime-Version": config.node_runtime_version,
        "X-Stainless-Retry-Count": "0",
        "X-Stainless-Timeout": str(int(config.read_timeout_seconds)),
    }


def _device_headers(config) -> dict[str, str]:
    device_name = config.device_name or platform.node() or socket.gethostname() or "unknown"
    device_model = config.device_model or platform.machine() or "unknown"
    os_version = config.os_version or platform.version() or "unknown"
    return {
        "X-Msh-Platform": "kimi_cli",
        "X-Msh-Version": _kimi_cli_version(config.kimi_cli_user_agent),
        "X-Msh-Device-Name": _ascii_header_value(device_name),
        "X-Msh-Device-Model": _ascii_header_value(device_model),
        "X-Msh-Os-Version": _ascii_header_value(os_version),
        "X-Msh-Device-Id": _ascii_header_value(_load_device_id(config.device_id_file)),
    }


def build_upstream_headers(
    config,
    endpoint_path: str,
    *,
    api_key: str,
    incoming_headers=None,
    has_body: bool = False,
    method: str = "POST",
) -> dict[str, str]:
    profile = normalize_profile_name(getattr(config, "client_profile", DEFAULT_CLIENT_PROFILE))
    anthropic_endpoint = is_anthropic_messages_endpoint(endpoint_path)

    headers: dict[str, str] = {}
    if profile == PROFILE_CLAUDE_CODE_APIKEY:
        headers["User-Agent"] = config.claude_code_user_agent
        headers["x-app"] = "cli"
        headers.update(_js_stainless_headers(config))
    else:
        headers["User-Agent"] = config.kimi_cli_user_agent
        headers.update(_python_stainless_headers(config))
        if profile == PROFILE_KIMI_CLI_OAUTH:
            headers.update(_device_headers(config))

    content_type = None
    accept = None
    if incoming_headers is not None:
        content_type = incoming_headers.get("content-type")
        accept = incoming_headers.get("accept")
        for key, value in incoming_headers.items():
            lower_key = key.lower()
            if lower_key not in ALLOWED_ANTHROPIC_HEADERS:
                continue
            if lower_key in BLOCKED_ANTHROPIC_HEADERS:
                continue
            headers[key] = value

    if anthropic_endpoint:
        headers.setdefault("anthropic-version", ANTHROPIC_DEFAULT_VERSION)
        headers["x-api-key"] = api_key
    else:
        headers["Authorization"] = f"Bearer {api_key}"

    if content_type:
        headers["Content-Type"] = content_type
    elif has_body or method.upper() in {"POST", "PUT", "PATCH"}:
        headers["Content-Type"] = "application/json"
    if accept:
        headers["Accept"] = accept

    return {key: value for key, value in headers.items() if value is not None}
