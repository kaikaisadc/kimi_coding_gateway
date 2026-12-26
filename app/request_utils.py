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
    assistant_reasoning_placeholder: str = " ",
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
    assistant_reasoning_placeholder: str = " ",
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
    modified = False
    raw_model = data.get("model")
    requested_model = raw_model if isinstance(raw_model, str) else None
    upstream_model = requested_model
    if requested_model and model_map:
        mapped_model = resolve_mapped_model(requested_model, model_map)
        if mapped_model != requested_model:
            data["model"] = mapped_model
            upstream_model = mapped_model
            modified = True

    def finish() -> ProcessedRequest:
        out = (
            json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if modified
            else body
        )
        return ProcessedRequest(out, stream, requested_model, upstream_model)

    if is_anthropic_messages_endpoint(endpoint_path):
        return finish()
    messages = data.get("messages")
    if (
        isinstance(messages, list)
        and messages
        and default_reasoning_effort
        and "reasoning_effort" not in data
    ):
        data["reasoning_effort"] = default_reasoning_effort
        modified = True
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            if message.get("role") != "assistant":
                continue
            if not assistant_reasoning_placeholder:
                continue
            if "reasoning_content" in message:
                continue
            message["reasoning_content"] = assistant_reasoning_placeholder
            modified = True
    return finish()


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
