from __future__ import annotations

import asyncio
from uuid import uuid4

from starlette.requests import Request

from app.errors import GatewayError
from app.normal_proxy import handle_normal_request
from app.request_utils import build_debug_context, parse_request_json, process_request
from app.response_utils import build_json_error_response
from app.stream_proxy import handle_stream_request


def _payload_too_large(runtime, size: int) -> GatewayError:
    limit_mb = runtime.config.max_body_bytes / (1024 * 1024)
    return GatewayError(
        413,
        "gateway_payload_too_large",
        f"Request body {size} bytes exceeds GATEWAY_MAX_BODY_MB={limit_mb:g}.",
    )


def _reject(runtime, error: GatewayError, *, endpoint_path: str = ""):
    runtime.metrics.record_error(error.error_type)
    runtime.metrics.record_status(error.status_code)
    return build_json_error_response(error, uuid4().hex, endpoint_path=endpoint_path)


async def _read_limited_body(runtime, request: Request) -> bytes | GatewayError:
    limit = runtime.config.max_body_bytes
    if limit <= 0:
        return await request.body()
    declared = request.headers.get("content-length")
    if declared and declared.strip().isdigit() and int(declared) > limit:
        return _payload_too_large(runtime, int(declared))
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > limit:
            return _payload_too_large(runtime, len(chunks))
    return bytes(chunks)


async def forward_request(
    runtime,
    target_url: str,
    request: Request,
    *,
    endpoint_path: str = "",
):
    started_at = asyncio.get_running_loop().time()
    deadline_at = started_at + runtime.config.request_deadline_seconds
    effective_path = endpoint_path or request.path_params.get("path", "") or "chat/completions"
    original_body = await _read_limited_body(runtime, request)
    if isinstance(original_body, GatewayError):
        return _reject(runtime, original_body, endpoint_path=effective_path)
    processed = process_request(
        original_body,
        runtime.config.default_reasoning_effort,
        endpoint_path=effective_path,
        assistant_reasoning_placeholder=runtime.config.assistant_reasoning_placeholder,
        model_map=runtime.config.model_map,
    )
    body, stream = processed.body, processed.stream
    if processed.upstream_model:
        runtime.metrics.record_model(processed.upstream_model)
    request_json = parse_request_json(runtime, original_body)
    debug_context = build_debug_context(
        request,
        target_url,
        stream,
        request_json,
        include_headers=runtime.debug_writer.enabled,
    )
    if processed.upstream_model:
        debug_context["upstream_model"] = processed.upstream_model
        if processed.requested_model != processed.upstream_model:
            debug_context["requested_model"] = processed.requested_model
    if request_json is not None:
        debug_context["forwarded_request_json"] = parse_request_json(runtime, body)
    handler = handle_stream_request if stream else handle_normal_request
    return await handler(
        runtime,
        request,
        target_url,
        body,
        debug_context,
        started_at,
        deadline_at,
        endpoint_path=effective_path,
    )
