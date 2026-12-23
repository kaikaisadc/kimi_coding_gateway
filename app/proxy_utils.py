from __future__ import annotations

import asyncio
import contextlib
import inspect

from starlette.requests import Request

from app.errors import GatewayError, build_request_deadline_error


class DownstreamDisconnected(Exception):
    pass


async def await_or_disconnect(
    awaitable,
    request: Request,
    poll_interval: float,
    deadline_at: float,
    on_discard=None,
):
    disconnect_task = asyncio.create_task(wait_for_disconnect(request, poll_interval))
    awaitable_task = asyncio.create_task(awaitable)
    try:
        done, _ = await asyncio.wait(
            {awaitable_task, disconnect_task},
            timeout=remaining_timeout(deadline_at),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            await _discard_if_completed(awaitable_task, on_discard)
            raise build_request_deadline_error()
        if disconnect_task in done:
            await _discard_if_completed(awaitable_task, on_discard)
            raise DownstreamDisconnected()
        return awaitable_task.result()
    finally:
        await cleanup_task(awaitable_task)
        await cleanup_task(disconnect_task)


async def _discard_if_completed(task: asyncio.Task, on_discard):
    if on_discard is None or not task.done() or task.cancelled():
        return
    if task.exception() is not None:
        return
    result = on_discard(task.result())
    if inspect.isawaitable(result):
        with contextlib.suppress(BaseException):
            await result


async def wait_for_disconnect(request: Request, poll_interval_seconds: float):
    while True:
        if await request.is_disconnected():
            raise DownstreamDisconnected()
        await asyncio.sleep(poll_interval_seconds)


def remaining_timeout(deadline_at: float) -> float:
    remaining = deadline_at - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise build_request_deadline_error()
    return remaining


def elapsed_since(started_at: float) -> float:
    return asyncio.get_running_loop().time() - started_at


def record_error_metrics(runtime, error: GatewayError):
    runtime.metrics.record_error(error.error_type)
    if error.error_type == "gateway_request_deadline_exceeded":
        runtime.metrics.record_deadline_exceeded()


async def cleanup_task(task: asyncio.Task):
    if not task.done():
        task.cancel()
        with contextlib.suppress(BaseException):
            await task
        return
    with contextlib.suppress(BaseException):
        task.result()
