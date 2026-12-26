from __future__ import annotations

import platform
import socket
import sys
import threading
from pathlib import Path
from uuid import uuid4

PROFILE_AUTO = "auto"
PROFILE_KIMI_CLI_APIKEY = "kimi-cli-apikey"
PROFILE_KIMI_CLI_OAUTH = "kimi-cli-oauth"
PROFILE_CLAUDE_CODE_APIKEY = "claude-code-apikey"

# auto: OpenAI 兼容端点使用 Kimi CLI 请求头，Anthropic /messages 端点使用 Claude Code 请求头，
# 保证每个协议的请求头与其官方客户端一致，避免出现 Python SDK 头 + Anthropic 协议的混搭。
DEFAULT_CLIENT_PROFILE = PROFILE_AUTO
VALID_CLIENT_PROFILES = (
    PROFILE_AUTO,
    PROFILE_KIMI_CLI_APIKEY,
    PROFILE_KIMI_CLI_OAUTH,
    PROFILE_CLAUDE_CODE_APIKEY,
)

ANTHROPIC_DEFAULT_VERSION = "2023-06-01"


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


_DEVICE_ID_CACHE: dict[str, str] = {}
_DEVICE_ID_LOCK = threading.Lock()


def _load_device_id(path: str) -> str:
    cached = _DEVICE_ID_CACHE.get(path)
    if cached:
        return cached
    with _DEVICE_ID_LOCK:
        cached = _DEVICE_ID_CACHE.get(path)
        if cached:
            return cached
        value = _read_or_create_device_id(path)
        _DEVICE_ID_CACHE[path] = value
        return value


def _read_or_create_device_id(path: str) -> str:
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


def _python_platform() -> str:
    """与 openai._base_client.get_platform() 保持一致（X-Stainless-OS）。"""
    try:
        system = platform.system().lower()
        platform_name = platform.platform().lower()
    except Exception:
        return "Unknown"
    if "iphone" in platform_name or "ipad" in platform_name:
        return "iOS"
    if system == "darwin":
        return "MacOS"
    if system == "windows":
        return "Windows"
    if "android" in platform_name:
        return "Android"
    if system == "freebsd":
        return "FreeBSD"
    if system == "openbsd":
        return "OpenBSD"
    if system == "linux":
        return "Linux"
    if platform_name:
        return f"other:{platform_name}"
    return "Unknown"


def _python_architecture() -> str:
    """与 openai._base_client.get_architecture() 保持一致（X-Stainless-Arch）。"""
    try:
        machine = platform.machine().lower()
    except Exception:
        return "unknown"
    if machine in ("arm64", "aarch64"):
        return "arm64"
    if machine == "arm":
        return "arm"
    if machine == "x86_64":
        return "x64"
    if sys.maxsize <= 2**32:
        return "x32"
    if machine:
        return f"other:{machine}"
    return "unknown"


def _python_platform_headers(config) -> dict[str, str]:
    """openai SDK 的 platform_headers()，键序与 SDK 一致。"""
    return {
        "X-Stainless-Lang": "python",
        "X-Stainless-Package-Version": config.openai_sdk_version,
        "X-Stainless-OS": _python_platform(),
        "X-Stainless-Arch": _python_architecture(),
        "X-Stainless-Runtime": "CPython",
        "X-Stainless-Runtime-Version": platform.python_version(),
    }


def _js_platform_headers(config) -> dict[str, str]:
    """@anthropic-ai/sdk 的 getPlatformProperties()，键序与 SDK 一致。"""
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


def resolve_effective_profile(profile: str, anthropic_endpoint: bool) -> str:
    if profile != PROFILE_AUTO:
        return profile
    return PROFILE_CLAUDE_CODE_APIKEY if anthropic_endpoint else PROFILE_KIMI_CLI_APIKEY


def _get_incoming_header(incoming_headers, name: str) -> str | None:
    """大小写不敏感地取下游请求头。

    Starlette 的 request.headers 本身大小写不敏感，但调用方传入普通 dict 时
    （键名可能是 Content-Type 这类大写形式）直接 .get("content-type") 会漏匹。
    """
    if incoming_headers is None:
        return None
    value = incoming_headers.get(name)
    if value is not None:
        return value
    target = name.lower()
    for key, candidate in incoming_headers.items():
        if str(key).lower() == target:
            return candidate
    return None


def _passthrough_content_type(incoming_headers) -> str | None:
    """非 JSON 请求体（如 multipart 上传）沿用下游的 Content-Type 与 boundary。

    下游发来的 application/json（含 charset 之类的参数）统一归一化成 SDK 固定值。
    """
    value = _get_incoming_header(incoming_headers, "content-type")
    if not value:
        return None
    main, _, _ = value.partition(";")
    if main.strip().lower() == "application/json":
        return None
    return value


def build_upstream_headers(
    config,
    endpoint_path: str,
    *,
    api_key: str,
    incoming_headers=None,
    has_body: bool = False,
    method: str = "POST",
    retry_count: int = 0,
) -> dict[str, str]:
    anthropic_endpoint = is_anthropic_messages_endpoint(endpoint_path)
    profile = resolve_effective_profile(
        normalize_profile_name(getattr(config, "client_profile", DEFAULT_CLIENT_PROFILE)),
        anthropic_endpoint,
    )

    content_type = "application/json"
    send_content_type = has_body or method.upper() in {"POST", "PUT", "PATCH"}
    passthrough_content_type = _passthrough_content_type(incoming_headers)
    if passthrough_content_type:
        content_type = passthrough_content_type
        send_content_type = True

    anthropic_version = ANTHROPIC_DEFAULT_VERSION
    anthropic_beta = None
    if anthropic_endpoint:
        # 仅透传白名单内的 anthropic-* 头
        anthropic_version = (
            _get_incoming_header(incoming_headers, "anthropic-version") or anthropic_version
        )
        anthropic_beta = _get_incoming_header(incoming_headers, "anthropic-beta")

    # 键的插入顺序就是 httpx 写出的请求头顺序，属于可被计算（JA4H 等）的指纹，
    # 因此下面严格按官方 SDK 构建请求头的先后顺序落键。
    headers: dict[str, str] = {"Accept": "application/json"}
    retry_count_value = str(max(0, retry_count))

    if profile == PROFILE_CLAUDE_CODE_APIKEY:
        # @anthropic-ai/sdk buildHeaders(): Accept -> User-Agent -> Retry-Count/Timeout
        # -> 平台头 -> anthropic-version -> 认证 -> 客户端自定义头 -> 请求体头
        headers["User-Agent"] = config.claude_code_user_agent
        headers["X-Stainless-Retry-Count"] = retry_count_value
        headers["X-Stainless-Timeout"] = str(int(config.read_timeout_seconds))
        headers.update(_js_platform_headers(config))
        if anthropic_endpoint:
            headers["anthropic-version"] = anthropic_version
            headers["x-api-key"] = api_key
        else:
            headers["Authorization"] = f"Bearer {api_key}"
        headers["x-app"] = "cli"
        if anthropic_beta:
            headers["anthropic-beta"] = anthropic_beta
        if send_content_type:
            headers["Content-Type"] = content_type
    else:
        # openai SDK default_headers + _build_headers(): Accept -> Content-Type -> User-Agent
        # -> 平台头 -> Authorization -> X-Stainless-Async -> OAuth 设备头
        # -> x-stainless-retry-count -> x-stainless-read-timeout
        if send_content_type:
            headers["Content-Type"] = content_type
        headers["User-Agent"] = config.kimi_cli_user_agent
        headers.update(_python_platform_headers(config))
        if anthropic_endpoint:
            headers["x-api-key"] = api_key
        else:
            headers["Authorization"] = f"Bearer {api_key}"
        headers["X-Stainless-Async"] = "async:asyncio"
        if profile == PROFILE_KIMI_CLI_OAUTH:
            headers.update(_device_headers(config))
        if anthropic_endpoint:
            headers["anthropic-version"] = anthropic_version
            if anthropic_beta:
                headers["anthropic-beta"] = anthropic_beta
        # openai SDK 每次请求追加这两个小写头；官方 Kimi CLI 未覆盖 timeout，
        # 沿用 SDK 默认的 600s 读超时。
        headers["x-stainless-retry-count"] = retry_count_value
        headers["x-stainless-read-timeout"] = "600"

    return {key: value for key, value in headers.items() if value is not None}
