from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

import httpx
from starlette.requests import Request

from app.debug_utils import parse_json_payload, redact_headers
from app.fingerprint import build_upstream_headers, is_anthropic_messages_endpoint

# openai==2.14.0 中 chat.completions.create() 构造请求体字面量的顶层字段顺序
# （见 openai/resources/chat/completions/completions.py）。官方 Kimi CLI 走 openai Python SDK，
# 上游看到的 key 顺序来源于此；extra_body 等未知字段合并后排在末尾。
OPENAI_CHAT_COMPLETION_FIELD_ORDER = (
    "messages",
    "model",
    "audio",
    "frequency_penalty",
    "function_call",
    "functions",
    "logit_bias",
    "logprobs",
    "max_completion_tokens",
    "max_tokens",
    "metadata",
    "modalities",
    "n",
    "parallel_tool_calls",
    "prediction",
    "presence_penalty",
    "prompt_cache_key",
    "prompt_cache_retention",
    "reasoning_effort",
    "response_format",
    "safety_identifier",
    "seed",
    "service_tier",
    "stop",
    "store",
    "stream",
    "stream_options",
    "temperature",
    "tool_choice",
    "tools",
    "top_logprobs",
    "top_p",
    "user",
    "verbosity",
    "web_search_options",
)


def _normalize_endpoint_path(endpoint_path: str) -> str:
    return endpoint_path.strip("/").lower()


def _order_top_level_fields(payload: dict, field_order: tuple[str, ...]) -> dict:
    ordered = {key: payload[key] for key in field_order if key in payload}
    ordered.update({key: value for key, value in payload.items() if key not in ordered})
    return ordered


def canonicalize_request_body(data: dict, endpoint_path: str, *, fallback: bytes) -> bytes:
    """把 JSON 请求体归一化成与官方 SDK 同构的紧凑 UTF-8 JSON。

    - /v1/chat/completions：按 openai Python SDK 的顶层字段顺序重排（未修改也重排），
      未知字段（extra_body 等）保持原相对顺序并追加在末尾；
    - /v1/messages 等其它端点：保持调用方字段顺序（@anthropic-ai/sdk 原样透传调用方对象），
      只统一序列化格式（紧凑分隔符、ensure_ascii=False，与 httpx / JSON.stringify 一致）。
    序列化失败（例如非标准的 NaN）时回退为原始请求体。
    """
    payload = data
    if _normalize_endpoint_path(endpoint_path) == "chat/completions":
        payload = _order_top_level_fields(data, OPENAI_CHAT_COMPLETION_FIELD_ORDER)
    try:
        return json.dumps(
            payload,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError):
        return fallback


def resolve_mapped_model(
    model: str,
    model_map: tuple[tuple[str, str], ...],
) -> str:
    if not model or not model_map:
        return model
    wildcard_target: str | None = None
    for alias, target in model_map:
        if alias == model:
            return target
        if alias == "*" and wildcard_target is None:
            wildcard_target = target
    return wildcard_target if wildcard_target is not None else model


def augment_models_response(
    content: bytes,
    model_map: tuple[tuple[str, str], ...],
) -> bytes:
    if not content or not model_map:
        return content
    try:
        payload = json.loads(content)
    except json.JSONDecodeError:
        return content
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return content
    models_list = payload["data"]
    by_id: dict[str, dict] = {}
    for entry in models_list:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            by_id[entry["id"]] = entry
    alias_entries: list[dict] = []
    seen_ids = set(by_id)
    for alias, target in model_map:
        if alias == "*" or alias in seen_ids:
            continue
        seen_ids.add(alias)
        if target in by_id:
            cloned = dict(by_id[target])
            cloned["id"] = alias
            cloned["display_name"] = f"{alias} -> {target}"
            cloned["gateway_alias_of"] = target
            alias_entries.append(cloned)
        else:
            alias_entries.append(
                {
                    "id": alias,
                    "object": "model",
                    "display_name": f"{alias} -> {target}",
                }
            )
    if not alias_entries:
        return content
    payload["data"] = alias_entries + models_list
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def process_request_body(
    body: bytes,
    default_reasoning_effort: str,
    *,
    endpoint_path: str = "chat/completions",
    assistant_reasoning_placeholder: str = "",
    model_map: tuple[tuple[str, str], ...] = (),
) -> tuple[bytes, bool]:
    result = process_request(
        body,
        default_reasoning_effort,
        endpoint_path=endpoint_path,
        assistant_reasoning_placeholder=assistant_reasoning_placeholder,
        model_map=model_map,
    )
    return result.body, result.stream


@dataclass(frozen=True)
class ProcessedRequest:
    body: bytes
    stream: bool
    requested_model: str | None = None
    upstream_model: str | None = None


def process_request(
    body: bytes,
    default_reasoning_effort: str,
    *,
    endpoint_path: str = "chat/completions",
    assistant_reasoning_placeholder: str = "",
    model_map: tuple[tuple[str, str], ...] = (),
) -> ProcessedRequest:
    if not body:
        return ProcessedRequest(body, False)
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return ProcessedRequest(body, False)
    if not isinstance(data, dict):
        return ProcessedRequest(body, False)
    stream = bool(data.get("stream", False))
    raw_model = data.get("model")
    requested_model = raw_model if isinstance(raw_model, str) else None
    upstream_model = requested_model
    if requested_model and model_map:
        mapped_model = resolve_mapped_model(requested_model, model_map)
        if mapped_model != requested_model:
            data["model"] = mapped_model
            upstream_model = mapped_model

    if not is_anthropic_messages_endpoint(endpoint_path):
        messages = data.get("messages")
        if (
            isinstance(messages, list)
            and messages
            and default_reasoning_effort
            and "reasoning_effort" not in data
        ):
            data["reasoning_effort"] = default_reasoning_effort
        # 默认不注入 reasoning_content：空占位值会产生上游可见的合成内容痕迹。
        # 仅在显式配置 GATEWAY_ASSISTANT_REASONING_PLACEHOLDER 时，为缺失该字段的
        # assistant 历史消息补齐。
        if isinstance(messages, list) and assistant_reasoning_placeholder:
            for message in messages:
                if not isinstance(message, dict):
                    continue
                if message.get("role") != "assistant":
                    continue
                if "reasoning_content" in message:
                    continue
                message["reasoning_content"] = assistant_reasoning_placeholder

    out = canonicalize_request_body(data, endpoint_path, fallback=body)
    return ProcessedRequest(out, stream, requested_model, upstream_model)


def build_debug_context(
    request: Request,
    target_url: str,
    stream: bool,
    request_json=None,
    *,
    include_headers: bool = False,
):
    context = {
        "request_id": uuid4().hex,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "method": request.method,
        "path": request.url.path,
        "query": request.url.query,
        "target_url": target_url,
        "stream": stream,
    }
    if include_headers:
        context["request_headers"] = redact_headers(request.headers)
    if request_json is not None:
        context["request_json"] = request_json
    return context


def build_upstream_request(
    client: httpx.AsyncClient,
    config,
    method: str,
    target_url: str,
    body: bytes,
    incoming_headers: Mapping[str, str] | None = None,
    *,
    endpoint_path: str = "",
    api_key: str | None = None,
    retry_count: int = 0,
) -> httpx.Request:
    headers = build_upstream_headers(
        config,
        endpoint_path,
        api_key=api_key or config.kimi_api_key,
        incoming_headers=incoming_headers,
        has_body=bool(body),
        method=method,
        retry_count=retry_count,
    )
    return client.build_request(
        method=method,
        url=target_url,
        content=body,
        headers=headers,
    )


async def append_debug_record(
    runtime,
    debug_context: dict,
    status_code: int | None,
    response_json=None,
    upstream_exception: str | None = None,
):
    if not runtime.debug_writer.enabled:
        return
    record = {**debug_context, "status_code": status_code}
    if response_json is not None:
        record["response_json"] = response_json
    if upstream_exception is not None:
        record["upstream_exception"] = upstream_exception
    await runtime.debug_writer.append(record)


def parse_request_json(runtime, original_body: bytes):
    if not runtime.debug_writer.enabled:
        return None
    return parse_json_payload(
        original_body,
        max_bytes=runtime.config.debug_max_body_bytes,
    )
