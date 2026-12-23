from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timezone
from uuid import uuid4

import httpx
from starlette.requests import Request

from app.debug_utils import parse_json_payload, redact_headers
from app.fingerprint import build_upstream_headers, is_anthropic_messages_endpoint


def process_request_body(
    body: bytes,
    default_reasoning_effort: str,
    *,
    endpoint_path: str = "chat/completions",
    assistant_reasoning_placeholder: str = " ",
) -> tuple[bytes, bool]:
    if not body:
        return body, False
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return body, False
    if not isinstance(data, dict):
        return body, False
    stream = bool(data.get("stream", False))
    if is_anthropic_messages_endpoint(endpoint_path):
        return body, stream
    modified = False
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
    if not modified:
        return body, stream
    return json.dumps(data, ensure_ascii=False).encode("utf-8"), stream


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
) -> httpx.Request:
    headers = build_upstream_headers(
        config,
        endpoint_path,
        api_key=config.kimi_api_key,
        incoming_headers=incoming_headers,
        has_body=bool(body),
        method=method,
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
