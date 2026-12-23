from __future__ import annotations

import asyncio

from starlette.requests import Request

from app.normal_proxy import handle_normal_request
from app.request_utils import build_debug_context, parse_request_json, process_request_body
from app.stream_proxy import handle_stream_request


async def forward_request(
    runtime,
    target_url: str,
    request: Request,
    *,
    endpoint_path: str = "",
):
    started_at = asyncio.get_running_loop().time()
    deadline_at = started_at + runtime.config.request_deadline_seconds
    original_body = await request.body()
    effective_path = endpoint_path or request.path_params.get("path", "") or "chat/completions"
    body, stream = process_request_body(
        original_body,
        runtime.config.default_reasoning_effort,
        endpoint_path=effective_path,
        assistant_reasoning_placeholder=runtime.config.assistant_reasoning_placeholder,
        model_map=runtime.config.model_map,
    )
    request_json = parse_request_json(runtime, original_body)
    debug_context = build_debug_context(
        request,
        target_url,
        stream,
        request_json,
        include_headers=runtime.debug_writer.enabled,
    )
    if request_json is not None:
        debug_context["forwarded_request_json"] = parse_request_json(runtime, body)
    if stream:
        return await handle_stream_request(
            runtime,
            request,
            target_url,
            body,
            debug_context,
            started_at,
            deadline_at,
            endpoint_path=effective_path,
        )
    return await handle_normal_request(
        runtime,
        request,
        target_url,
        body,
        debug_context,
        started_at,
        deadline_at,
        endpoint_path=effective_path,
    )
