from __future__ import annotations

import asyncio

from starlette.requests import Request
from starlette.responses import Response

from app.debug_utils import parse_json_payload
from app.errors import normalize_gateway_exception
from app.proxy_utils import (
    DownstreamDisconnected,
    await_or_disconnect,
    cleanup_task as _cleanup_task,
    elapsed_since,
    record_error_metrics,
    remaining_timeout,
    safe_aclose,
    send_upstream_with_retry,
)
from app.request_utils import append_debug_record, augment_models_response, build_upstream_request
from app.response_utils import apply_gateway_headers, build_json_error_response, filter_response_headers

__all__ = [
    "DownstreamDisconnected",
    "_cleanup_task",
    "handle_normal_request",
]


async def handle_normal_request(
    runtime,
    request: Request,
    target_url: str,
    body: bytes,
    debug_context: dict,
    started_at: float,
    deadline_at: float,
    *,
    endpoint_path: str = "",
):
    runtime.metrics.record_request_start(False)
    response = None
    lease = None
    try:
        lease = await await_or_disconnect(
            runtime.normal_gate.acquire(timeout=remaining_timeout(deadline_at)),
            request,
            runtime.config.disconnect_poll_interval_seconds,
            deadline_at,
            on_discard=lambda acquired_lease: acquired_lease.release(),
        )
        response = await send_upstream_with_retry(
            runtime,
            runtime.normal_client,
            request,
            lambda api_key, retry_count: build_upstream_request(
                runtime.normal_client,
                runtime.config,
                request.method,
                target_url,
                body,
                incoming_headers=request.headers,
                endpoint_path=endpoint_path,
                api_key=api_key,
                retry_count=retry_count,
            ),
            deadline_at,
        )
        runtime.metrics.record_first_byte(False, elapsed_since(started_at))
        content = await _read_response(runtime, request, response, deadline_at)
    except (DownstreamDisconnected, asyncio.CancelledError):
        runtime.metrics.record_client_disconnect()
        runtime.metrics.record_status(499)
        await append_debug_record(
            runtime,
            debug_context,
            status_code=499,
            upstream_exception="downstream client disconnected",
        )
        runtime.metrics.record_request_complete(elapsed_since(started_at))
        return Response(status_code=499)
    except Exception as exc:
        error = normalize_gateway_exception(exc)
        record_error_metrics(runtime, error)
        runtime.metrics.record_status(error.status_code)
        await append_debug_record(
            runtime,
            debug_context,
            status_code=error.status_code,
            upstream_exception=error.message,
        )
        runtime.metrics.record_request_complete(elapsed_since(started_at))
        return build_json_error_response(
            error,
            debug_context["request_id"],
            endpoint_path=endpoint_path,
        )
    finally:
        try:
            await safe_aclose(response)
        finally:
            if lease is not None:
                lease.release()
    if (
        response.status_code == 200
        and runtime.config.model_map
        and request.method.upper() == "GET"
        and endpoint_path.strip("/").lower() == "models"
    ):
        content = augment_models_response(content, runtime.config.model_map)
    response_json = None
    if runtime.debug_writer.enabled:
        response_json = parse_json_payload(
            content,
            max_bytes=runtime.config.debug_max_body_bytes,
        )
    await append_debug_record(runtime, debug_context, response.status_code, response_json)
    runtime.metrics.record_status(response.status_code)
    runtime.metrics.record_request_complete(elapsed_since(started_at))
    headers = apply_gateway_headers(filter_response_headers(response.headers), debug_context)
    return Response(content=content, status_code=response.status_code, headers=headers)


async def _read_response(runtime, request: Request, response, deadline_at: float):
    return await await_or_disconnect(
        response.aread(),
        request,
        runtime.config.disconnect_poll_interval_seconds,
        deadline_at,
    )
