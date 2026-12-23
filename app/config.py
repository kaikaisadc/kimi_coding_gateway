from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

from app.fingerprint import normalize_profile_name

load_dotenv()

DEFAULT_KIMI_BASE_URL = "https://api.kimi.com/coding/v1"
DEFAULT_KIMI_API_KEY = "sk-kimi"
DEFAULT_USER_AGENT = "KimiCLI/1.52.0"
DEFAULT_CLIENT_PROFILE = "auto"
DEFAULT_OPENAI_SDK_VERSION = "3.76.1"
DEFAULT_ANTHROPIC_SDK_VERSION = "1.25.0"
DEFAULT_CLAUDE_CODE_USER_AGENT = "claude-cli/2.1.357 (external, cli)"
DEFAULT_NODE_RUNTIME_VERSION = "v22.0.0"
DEFAULT_ASSISTANT_REASONING_PLACEHOLDER = " "
DEFAULT_DEVICE_ID_FILE = "./data/device_id"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_REASONING_EFFORT = "high"
DEFAULT_MAX_UPSTREAM_CONCURRENCY = 4
DEFAULT_QUEUE_TIMEOUT_SECONDS = 10.0
DEFAULT_CONNECT_TIMEOUT_SECONDS = 10.0
DEFAULT_WRITE_TIMEOUT_SECONDS = 30.0
DEFAULT_READ_TIMEOUT_SECONDS = 300.0
DEFAULT_POOL_TIMEOUT_SECONDS = 5.0
DEFAULT_KEEPALIVE_EXPIRY_SECONDS = 30.0
DEFAULT_REQUEST_DEADLINE_SECONDS = 600.0
DEFAULT_DISCONNECT_POLL_INTERVAL_SECONDS = 0.5
DEFAULT_QUEUE_MULTIPLIER = 2
DEFAULT_DEBUG_MAX_BODY_BYTES = 262144
DEFAULT_DEBUG_MAX_FILE_BYTES = 10 * 1024 * 1024
DEFAULT_DEBUG_BACKUP_COUNT = 3
DEFAULT_UPSTREAM_MAX_RETRIES = 2
DEFAULT_UPSTREAM_RETRY_BASE_DELAY_SECONDS = 0.5
DEFAULT_UPSTREAM_RETRY_MAX_DELAY_SECONDS = 5.0
DEFAULT_KEY_COOLDOWN_SECONDS = 60.0
DEFAULT_MAX_BODY_MB = 32.0

@dataclass(frozen=True)
class GatewayConfig:
    kimi_base_url: str
    kimi_api_key: str
    kimi_cli_user_agent: str
    gateway_host: str
    gateway_port: int
    debug_mode: bool
    debug_jsonl_file: str
    default_reasoning_effort: str
    max_upstream_concurrency: int
    non_stream_max_upstream_concurrency: int
    stream_max_upstream_concurrency: int
    non_stream_max_queue_size: int
    stream_max_queue_size: int
    upstream_queue_timeout_seconds: float
    request_deadline_seconds: float
    disconnect_poll_interval_seconds: float
    connect_timeout_seconds: float
    write_timeout_seconds: float
    read_timeout_seconds: float
    pool_timeout_seconds: float
    non_stream_max_connections: int
    stream_max_connections: int
    non_stream_max_keepalive_connections: int
    stream_max_keepalive_connections: int
    keepalive_expiry_seconds: float
    gateway_api_key: str | None = None
    cors_allow_origins: tuple[str, ...] = ()
    debug_max_body_bytes: int = DEFAULT_DEBUG_MAX_BODY_BYTES
    debug_max_file_bytes: int = DEFAULT_DEBUG_MAX_FILE_BYTES
    debug_backup_count: int = DEFAULT_DEBUG_BACKUP_COUNT
    upstream_max_retries: int = DEFAULT_UPSTREAM_MAX_RETRIES
    upstream_retry_base_delay_seconds: float = DEFAULT_UPSTREAM_RETRY_BASE_DELAY_SECONDS
    upstream_retry_max_delay_seconds: float = DEFAULT_UPSTREAM_RETRY_MAX_DELAY_SECONDS
    client_profile: str = DEFAULT_CLIENT_PROFILE
    assistant_reasoning_placeholder: str = DEFAULT_ASSISTANT_REASONING_PLACEHOLDER
    device_id_file: str = DEFAULT_DEVICE_ID_FILE
    device_name: str = ""
    device_model: str = ""
    os_version: str = ""
    openai_sdk_version: str = DEFAULT_OPENAI_SDK_VERSION
    anthropic_sdk_version: str = DEFAULT_ANTHROPIC_SDK_VERSION
    claude_code_user_agent: str = DEFAULT_CLAUDE_CODE_USER_AGENT
    node_runtime_version: str = DEFAULT_NODE_RUNTIME_VERSION
    model_map: tuple[tuple[str, str], ...] = ()
    kimi_api_keys: tuple[str, ...] = ()
    key_cooldown_seconds: float = DEFAULT_KEY_COOLDOWN_SECONDS
    max_body_bytes: int = int(DEFAULT_MAX_BODY_MB * 1024 * 1024)

    @property
    def api_keys(self) -> tuple[str, ...]:
        """所有可用上游 Key（KIMI_API_KEYS 优先，其次 KIMI_API_KEY），去重保序。"""
        keys = self.kimi_api_keys or (self.kimi_api_key,)
        return tuple(dict.fromkeys(k for k in keys if k))

def get_env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"true", "1", "yes", "on"}


def get_env_float(name: str, default: float, min_value: float | None = None) -> float:
    value = os.getenv(name)
    if value is None or not value.strip():
        parsed = default
    else:
        parsed = float(value.strip())
    if min_value is not None and parsed < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {parsed}")
    return parsed


def get_env_int(name: str, default: int, min_value: int | None = None) -> int:
    value = os.getenv(name)
    if value is None or not value.strip():
        parsed = default
    else:
        parsed = int(value.strip())
    if min_value is not None and parsed < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {parsed}")
    return parsed


def get_env_optional_int(name: str, min_value: int | None = None) -> int | None:
    value = os.getenv(name)
    if value is None or not value.strip():
        return None
    parsed = int(value.strip())
    if min_value is not None and parsed < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {parsed}")
    return parsed


def get_env_optional_str(name: str) -> str | None:
    value = os.getenv(name)
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def get_env_csv(name: str) -> tuple[str, ...]:
    value = os.getenv(name)
    if value is None or not value.strip():
        return ()
    return tuple(item.strip() for item in value.split(",") if item.strip())


def parse_model_map(raw: str | None) -> tuple[tuple[str, str], ...]:
    if raw is None or not raw.strip():
        return ()
    pairs: list[tuple[str, str]] = []
    for entry in raw.split(","):
        item = entry.strip()
        if not item:
            continue
        sep = "=" if "=" in item else (":" if ":" in item else None)
        if sep is None:
            raise ValueError(
                f"Invalid GATEWAY_MODEL_MAP entry {item!r}; expected 'alias=target'"
            )
        alias, _, target = item.partition(sep)
        alias = alias.strip()
        target = target.strip()
        if not alias or not target:
            raise ValueError(
                f"Invalid GATEWAY_MODEL_MAP entry {item!r}; expected 'alias=target'"
            )
        pairs.append((alias, target))
    return tuple(pairs)


def split_concurrency(total: int) -> tuple[int, int]:
    total = max(1, total)
    if total == 1:
        return 1, 1
    stream = max(1, total // 3)
    normal = max(1, total - stream)
    return normal, stream


def resolve_pool_size(name: str, fallback: int, legacy_value: int | None) -> int:
    return get_env_int(name, legacy_value or fallback, min_value=1)


def load_config() -> GatewayConfig:
    max_upstream_concurrency = get_env_int(
        "GATEWAY_MAX_UPSTREAM_CONCURRENCY",
        DEFAULT_MAX_UPSTREAM_CONCURRENCY,
        min_value=1,
    )
    normal_concurrency, stream_concurrency = split_concurrency(max_upstream_concurrency)
    normal_concurrency = get_env_int(
        "GATEWAY_NON_STREAM_MAX_UPSTREAM_CONCURRENCY",
        normal_concurrency,
        min_value=1,
    )
    stream_concurrency = get_env_int(
        "GATEWAY_STREAM_MAX_UPSTREAM_CONCURRENCY",
        stream_concurrency,
        min_value=1,
    )
    legacy_max_connections = get_env_optional_int("GATEWAY_MAX_CONNECTIONS", min_value=1)
    legacy_keepalive = get_env_optional_int("GATEWAY_MAX_KEEPALIVE_CONNECTIONS", min_value=1)
    raw_base_url = (os.getenv("KIMI_BASE_URL") or DEFAULT_KIMI_BASE_URL).strip()
    raw_reasoning = os.getenv("GATEWAY_REASONING_EFFORT")
    default_reasoning_effort = (
        DEFAULT_REASONING_EFFORT if raw_reasoning is None else raw_reasoning.strip()
    )
    client_profile = normalize_profile_name(os.getenv("GATEWAY_CLIENT_PROFILE"))
    raw_reasoning_placeholder = os.getenv("GATEWAY_ASSISTANT_REASONING_PLACEHOLDER")
    assistant_reasoning_placeholder = (
        DEFAULT_ASSISTANT_REASONING_PLACEHOLDER
        if raw_reasoning_placeholder is None
        else raw_reasoning_placeholder
    )
    gateway_port = get_env_int("GATEWAY_PORT", DEFAULT_PORT, min_value=1)
    if gateway_port > 65535:
        raise ValueError(f"GATEWAY_PORT must be <= 65535, got {gateway_port}")

    return GatewayConfig(
        kimi_base_url=raw_base_url.rstrip("/"),
        kimi_api_key=(os.getenv("KIMI_API_KEY") or DEFAULT_KIMI_API_KEY).strip(),
        kimi_cli_user_agent=(os.getenv("KIMI_CLI_USER_AGENT") or DEFAULT_USER_AGENT).strip(),
        gateway_host=(os.getenv("GATEWAY_HOST") or DEFAULT_HOST).strip(),
        gateway_port=gateway_port,
        debug_mode=get_env_bool("GATEWAY_DEBUG", False),
        debug_jsonl_file=(
            os.getenv("GATEWAY_DEBUG_JSONL_FILE") or "gateway_requests.jsonl"
        ).strip(),
        default_reasoning_effort=default_reasoning_effort,
        max_upstream_concurrency=max_upstream_concurrency,
        non_stream_max_upstream_concurrency=normal_concurrency,
        stream_max_upstream_concurrency=stream_concurrency,
        non_stream_max_queue_size=get_env_int(
            "GATEWAY_NON_STREAM_MAX_QUEUE_SIZE",
            normal_concurrency * DEFAULT_QUEUE_MULTIPLIER,
            min_value=0,
        ),
        stream_max_queue_size=get_env_int(
            "GATEWAY_STREAM_MAX_QUEUE_SIZE",
            stream_concurrency * DEFAULT_QUEUE_MULTIPLIER,
            min_value=0,
        ),
        upstream_queue_timeout_seconds=get_env_float(
            "GATEWAY_UPSTREAM_QUEUE_TIMEOUT_SECONDS",
            DEFAULT_QUEUE_TIMEOUT_SECONDS,
            min_value=0.001,
        ),
        request_deadline_seconds=get_env_float(
            "GATEWAY_REQUEST_DEADLINE_SECONDS",
            DEFAULT_REQUEST_DEADLINE_SECONDS,
            min_value=0.001,
        ),
        disconnect_poll_interval_seconds=get_env_float(
            "GATEWAY_DISCONNECT_POLL_INTERVAL_SECONDS",
            DEFAULT_DISCONNECT_POLL_INTERVAL_SECONDS,
            min_value=0.01,
        ),
        connect_timeout_seconds=get_env_float(
            "GATEWAY_CONNECT_TIMEOUT_SECONDS",
            DEFAULT_CONNECT_TIMEOUT_SECONDS,
            min_value=0.001,
        ),
        write_timeout_seconds=get_env_float(
            "GATEWAY_WRITE_TIMEOUT_SECONDS",
            DEFAULT_WRITE_TIMEOUT_SECONDS,
            min_value=0.001,
        ),
        read_timeout_seconds=get_env_float(
            "GATEWAY_READ_TIMEOUT_SECONDS",
            DEFAULT_READ_TIMEOUT_SECONDS,
            min_value=0.001,
        ),
        pool_timeout_seconds=get_env_float(
            "GATEWAY_POOL_TIMEOUT_SECONDS",
            DEFAULT_POOL_TIMEOUT_SECONDS,
            min_value=0.001,
        ),
        non_stream_max_connections=resolve_pool_size(
            "GATEWAY_NON_STREAM_MAX_CONNECTIONS",
            normal_concurrency,
            legacy_max_connections,
        ),
        stream_max_connections=resolve_pool_size(
            "GATEWAY_STREAM_MAX_CONNECTIONS",
            stream_concurrency,
            legacy_max_connections,
        ),
        non_stream_max_keepalive_connections=resolve_pool_size(
            "GATEWAY_NON_STREAM_MAX_KEEPALIVE_CONNECTIONS",
            normal_concurrency,
            legacy_keepalive,
        ),
        stream_max_keepalive_connections=resolve_pool_size(
            "GATEWAY_STREAM_MAX_KEEPALIVE_CONNECTIONS",
            stream_concurrency,
            legacy_keepalive,
        ),
        keepalive_expiry_seconds=get_env_float(
            "GATEWAY_KEEPALIVE_EXPIRY_SECONDS",
            DEFAULT_KEEPALIVE_EXPIRY_SECONDS,
            min_value=0.0,
        ),
        gateway_api_key=get_env_optional_str("GATEWAY_API_KEY"),
        cors_allow_origins=get_env_csv("GATEWAY_CORS_ORIGINS"),
        debug_max_body_bytes=get_env_int(
            "GATEWAY_DEBUG_MAX_BODY_BYTES",
            DEFAULT_DEBUG_MAX_BODY_BYTES,
            min_value=1024,
        ),
        debug_max_file_bytes=get_env_int(
            "GATEWAY_DEBUG_MAX_FILE_BYTES",
            DEFAULT_DEBUG_MAX_FILE_BYTES,
            min_value=0,
        ),
        debug_backup_count=get_env_int(
            "GATEWAY_DEBUG_BACKUP_COUNT",
            DEFAULT_DEBUG_BACKUP_COUNT,
            min_value=0,
        ),
        upstream_max_retries=get_env_int(
            "GATEWAY_UPSTREAM_MAX_RETRIES",
            DEFAULT_UPSTREAM_MAX_RETRIES,
            min_value=0,
        ),
        upstream_retry_base_delay_seconds=get_env_float(
            "GATEWAY_UPSTREAM_RETRY_BASE_DELAY_SECONDS",
            DEFAULT_UPSTREAM_RETRY_BASE_DELAY_SECONDS,
            min_value=0.0,
        ),
        upstream_retry_max_delay_seconds=get_env_float(
            "GATEWAY_UPSTREAM_RETRY_MAX_DELAY_SECONDS",
            DEFAULT_UPSTREAM_RETRY_MAX_DELAY_SECONDS,
            min_value=0.0,
        ),
        client_profile=client_profile,
        assistant_reasoning_placeholder=assistant_reasoning_placeholder,
        device_id_file=(os.getenv("GATEWAY_DEVICE_ID_FILE") or DEFAULT_DEVICE_ID_FILE).strip(),
        device_name=(os.getenv("GATEWAY_DEVICE_NAME") or "").strip(),
        device_model=(os.getenv("GATEWAY_DEVICE_MODEL") or "").strip(),
        os_version=(os.getenv("GATEWAY_OS_VERSION") or "").strip(),
        openai_sdk_version=(os.getenv("GATEWAY_OPENAI_SDK_VERSION") or DEFAULT_OPENAI_SDK_VERSION).strip(),
        anthropic_sdk_version=(os.getenv("GATEWAY_ANTHROPIC_SDK_VERSION") or DEFAULT_ANTHROPIC_SDK_VERSION).strip(),
        claude_code_user_agent=(os.getenv("GATEWAY_CLAUDE_CODE_USER_AGENT") or DEFAULT_CLAUDE_CODE_USER_AGENT).strip(),
        node_runtime_version=(os.getenv("GATEWAY_NODE_RUNTIME_VERSION") or DEFAULT_NODE_RUNTIME_VERSION).strip(),
        model_map=parse_model_map(os.getenv("GATEWAY_MODEL_MAP")),
        kimi_api_keys=get_env_csv("KIMI_API_KEYS"),
        key_cooldown_seconds=get_env_float(
            "GATEWAY_KEY_COOLDOWN_SECONDS",
            DEFAULT_KEY_COOLDOWN_SECONDS,
            min_value=0.0,
        ),
        max_body_bytes=int(
            get_env_float("GATEWAY_MAX_BODY_MB", DEFAULT_MAX_BODY_MB, min_value=0.0)
            * 1024
            * 1024
        ),
    )
