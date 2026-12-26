from __future__ import annotations

import asyncio
import contextlib

import anyio
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from app.debug_utils import parse_json_payload, parse_stream_json_events
from app.errors import build_request_deadline_error, normalize_gateway_exception
from app.proxy_utils import (
    DownstreamDisconnected,
    await_or_disconnect,
    cleanup_task as _cleanup_task,
    elapsed_since,
    record_error_metrics,
    remaining_timeout,
    safe_aclose,
    send_upstream_with_retry,
    wait_for_disconnect,
)
from app.request_utils import append_debug_record, build_upstream_request
from app.response_utils import (
    apply_gateway_headers,
    build_json_error_response,
    build_stream_error_events,
    build_upstream_error_response,
    build_upstream_status_error,
)

__all__ = [
    "DownstreamDisconnected",
    "_cleanup_task",
    "handle_stream_request",
]


async def handle_stream_request(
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
    runtime.metrics.record_request_start(True)
    lease = None
    response = None
    try:
        lease = await await_or_disconnect(
            runtime.stream_gate.acquire(timeout=remaining_timeout(deadline_at)),
            request,
            runtime.config.disconnect_poll_interval_seconds,
            deadline_at,
            on_discard=lambda acquired_lease: acquired_lease.release(),
        )
        response = await send_upstream_with_retry(
            runtime,
            runtime.stream_client,
            request,
            lambda api_key, retry_count: build_upstream_request(
                runtime.stream_client,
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
    except (DownstreamDisconnected, asyncio.CancelledError):
        if lease is not None:
            lease.release()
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
        if lease is not None:
            lease.release()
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
    if not (200 <= response.status_code < 300):
        return await _handle_non_success_response(
            runtime,
            request,
            response,
            lease,
            debug_context,
            started_at,
            deadline_at,
            endpoint_path=endpoint_path,
        )
    runtime.metrics.record_stream_started()
    headers = apply_gateway_headers(
        {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        debug_context,
    )
    return StreamingResponse(
        _stream_chunks(
            runtime,
            request,
            response,
            lease,
            debug_context,
            started_at,
            deadline_at,
            endpoint_path=endpoint_path,
        ),
        media_type="text/event-stream",
        status_code=response.status_code,
        headers=headers,
    )


async def _handle_non_success_response(
    runtime,
    request: Request,
    response,
    lease,
    debug_context: dict,
    started_at: float,
    deadline_at: float,
    *,
    endpoint_path: str = "",
):
    try:
        content = await await_or_disconnect(
            response.aread(),
            request,
            runtime.config.disconnect_poll_interval_seconds,
            deadline_at,
        )
        error = build_upstream_status_error(response.status_code, content)
        record_error_metrics(runtime, error)
        runtime.metrics.record_status(response.status_code)
        response_json = None
        if runtime.debug_writer.enabled:
            response_json = parse_json_payload(
                content,
                max_bytes=runtime.config.debug_max_body_bytes,
            )
        await append_debug_record(
            runtime,
            debug_context,
            status_code=response.status_code,
            response_json=response_json,
            upstream_exception=error.message,
        )
        runtime.metrics.record_request_complete(elapsed_since(started_at))
        return build_upstream_error_response(
            response,
            content,
            error,
            debug_context,
            endpoint_path=endpoint_path,
        )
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
            lease.release()


async def _stream_chunks(
    runtime,
    request: Request,
    response,
    lease,
    debug_context: dict,
    started_at: float,
    deadline_at: float,
    *,
    endpoint_path: str = "",
):
    iterator = response.aiter_bytes()
    disconnect_task = asyncio.create_task(
        wait_for_disconnect(request, runtime.config.disconnect_poll_interval_seconds)
    )
    max_capture_bytes = runtime.config.debug_max_body_bytes
    raw_stream = bytearray() if runtime.debug_writer.enabled else None
    total_stream_bytes = 0
    stream_truncated = False
    first_chunk_seen = False
    stream_error = None
    disconnected = False
    try:
        while True:
            chunk = await _next_chunk(iterator, disconnect_task, deadline_at)
            if chunk is None:
                break
            if not first_chunk_seen:
                runtime.metrics.record_first_byte(True, elapsed_since(started_at))
                first_chunk_seen = True
            if raw_stream is not None:
                total_stream_bytes += len(chunk)
                remaining_capture = max_capture_bytes - len(raw_stream)
                if remaining_capture > 0:
                    raw_stream.extend(chunk[:remaining_capture])
                if total_stream_bytes > max_capture_bytes:
                    stream_truncated = True
            yield chunk
    except (DownstreamDisconnected, asyncio.CancelledError):
        disconnected = True
        runtime.metrics.record_client_disconnect()
    except Exception as exc:
        stream_error = normalize_gateway_exception(exc)
        record_error_metrics(runtime, stream_error)
        for event_chunk in build_stream_error_events(
            stream_error,
            debug_context["request_id"],
            endpoint_path=endpoint_path,
        ):
            yield event_chunk
    finally:
        try:
            await _cleanup_task(disconnect_task)
            await safe_aclose(response)
        finally:
            lease.release()
            runtime.metrics.record_stream_finished()
            final_status = 499 if disconnected else (
                stream_error.status_code if stream_error is not None else response.status_code
            )
            runtime.metrics.record_status(final_status)
            runtime.metrics.record_request_complete(elapsed_since(started_at))
        with anyio.CancelScope(shield=True):
            with contextlib.suppress(BaseException):
                await _finalize_stream(
                    runtime,
                    debug_context,
                    final_status,
                    raw_stream,
                    stream_truncated,
                    total_stream_bytes,
                    stream_error,
                    disconnected,
                )


async def _next_chunk(iterator, disconnect_task, deadline_at: float):
    chunk_task = asyncio.create_task(iterator.__anext__())
    try:
        done, _ = await asyncio.wait(
            {chunk_task, disconnect_task},
            timeout=remaining_timeout(deadline_at),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            raise build_request_deadline_error()
        if disconnect_task in done:
            raise DownstreamDisconnected()
        return chunk_task.result()
    except StopAsyncIteration:
        return None
    finally:
        await _cleanup_task(chunk_task)


async def _finalize_stream(
    runtime,
    debug_context: dict,
    status_code: int,
    raw_stream: bytearray | None,
    stream_truncated: bool,
    total_stream_bytes: int,
    stream_error,
    disconnected: bool,
):
    response_json = None
    if raw_stream is not None:
        response_json = parse_stream_json_events(
            bytes(raw_stream),
            truncated=stream_truncated,
            total_bytes=total_stream_bytes,
        )
    error_message = None if stream_error is None else stream_error.message
    if disconnected:
        error_message = "downstream client disconnected"
    await append_debug_record(
        runtime,
        debug_context,
        status_code=status_code,
        response_json=response_json,
        upstream_exception=error_message,
    )
