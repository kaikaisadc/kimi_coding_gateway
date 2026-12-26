from __future__ import annotations

import asyncio
import contextlib
import inspect
import math
import random
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import anyio
import httpx
from starlette.requests import Request

from app.errors import GatewayError, build_request_deadline_error
from app.key_pool import COOLDOWN_STATUS_CODES

RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})
RETRYABLE_SEND_EXCEPTIONS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.WriteTimeout,
    httpx.RemoteProtocolError,
)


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
    with anyio.CancelScope(shield=True):
        result = on_discard(task.result())
        if inspect.isawaitable(result):
            with contextlib.suppress(BaseException):
                await asyncio.shield(asyncio.ensure_future(result))


async def safe_aclose(response: httpx.Response | None):
    """在屏蔽取消的作用域内关闭上游响应，防止断连取消打断 httpcore 归还连接池。"""
    if response is None:
        return
    with anyio.CancelScope(shield=True):
        with contextlib.suppress(BaseException):
            await asyncio.shield(asyncio.create_task(response.aclose()))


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


def parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
        if math.isfinite(seconds):
            return max(0.0, seconds)
        return None
    except ValueError:
        pass
    try:
        parsed_dt = parsedate_to_datetime(raw)
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
        delta = (parsed_dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        return None


def compute_backoff_delay(
    attempt: int,
    base_delay: float,
    max_delay: float,
    *,
    jitter_ratio: float = 0.2,
) -> float:
    if max_delay <= 0 or base_delay <= 0:
        return 0.0
    delay = min(max_delay, base_delay * (2**attempt))
    if jitter_ratio > 0:
        delay *= random.uniform(1 - jitter_ratio, 1 + jitter_ratio)
    return min(max_delay, max(0.0, delay))


async def send_upstream_with_retry(
    runtime,
    client: httpx.AsyncClient,
    request: Request,
    build_request_fn,
    deadline_at: float,
) -> httpx.Response:
    """发送上游请求，并在尚未向下游写出任何字节前处理瞬态故障。

    build_request_fn(api_key, retry_count) 每次尝试都会被调用，以便多 Key 时
    切换到另一个 Key，并按单个 Key 独立记录重试次数（换新 Key 时从 0 开始）。
    """
    cfg = runtime.config
    max_retries = cfg.upstream_max_retries
    base_delay = cfg.upstream_retry_base_delay_seconds
    max_delay = cfg.upstream_retry_max_delay_seconds
    poll_interval = cfg.disconnect_poll_interval_seconds
    pool = getattr(runtime, "key_pool", None)
    multi_key = pool is not None and len(pool) > 1
    failed_keys: set[str] = set()
    key_attempts: dict[str, int] = {}

    for attempt in range(max_retries + 1):
        api_key = pool.acquire(failed_keys) if pool is not None else cfg.kimi_api_key
        retry_count = key_attempts.get(api_key, 0)
        key_attempts[api_key] = retry_count + 1
        upstream_req = build_request_fn(api_key, retry_count)
        try:
            response = await await_or_disconnect(
                client.send(upstream_req, stream=True),
                request,
                poll_interval,
                deadline_at,
                on_discard=lambda resp: resp.aclose(),
            )
        except RETRYABLE_SEND_EXCEPTIONS:
            if attempt >= max_retries:
                raise
            delay = compute_backoff_delay(attempt, base_delay, max_delay)
            remaining = deadline_at - asyncio.get_running_loop().time()
            if remaining <= delay:
                raise
            runtime.metrics.record_retry()
            if delay > 0:
                await await_or_disconnect(
                    asyncio.sleep(delay),
                    request,
                    poll_interval,
                    deadline_at,
                )
            continue

        retry_after = parse_retry_after(response.headers.get("retry-after"))
        status = response.status_code
        if pool is not None:
            pool.report(api_key, status, retry_after)

        # 多 Key：认证失败或限流时立即换下一个 Key，无需退避等待
        if multi_key and status in COOLDOWN_STATUS_CODES and attempt < max_retries:
            failed_keys.add(api_key)
            if len(failed_keys) < len(pool):
                await response.aclose()
                runtime.metrics.record_retry()
                continue

        if status not in RETRYABLE_STATUS_CODES or attempt >= max_retries:
            return response

        if retry_after is not None:
            if retry_after > max_delay:
                return response
            delay = retry_after
        else:
            delay = compute_backoff_delay(attempt, base_delay, max_delay)

        remaining = deadline_at - asyncio.get_running_loop().time()
        if remaining <= delay:
            return response

        await safe_aclose(response)
        runtime.metrics.record_retry()
        if delay > 0:
            await await_or_disconnect(
                asyncio.sleep(delay),
                request,
                poll_interval,
                deadline_at,
            )

    raise RuntimeError("unreachable retry loop termination")


async def cleanup_task(task: asyncio.Task):
    with anyio.CancelScope(shield=True):
        if not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            return
        with contextlib.suppress(BaseException):
            task.result()
