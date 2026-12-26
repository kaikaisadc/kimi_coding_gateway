"""Kimi Coding Plan Gateway."""

from __future__ import annotations

import hmac
import logging
import socket
from contextlib import asynccontextmanager
from uuid import uuid4

import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.config import DEFAULT_KIMI_API_KEY, GatewayConfig, load_config
from app.errors import GatewayError
from app.proxy import forward_request
from app.response_utils import build_json_error_response
from app.runtime import GatewayRuntime, close_runtime, create_runtime

logger = logging.getLogger("kimi_gateway")

_LAZY_CONFIG: GatewayConfig | None = None
_LAZY_APP: Starlette | None = None


def get_runtime(request: Request) -> GatewayRuntime:
    return request.app.state.runtime


def _is_authorized(request: Request, expected_api_key: str | None) -> bool:
    if not expected_api_key:
        return True
    auth_header = request.headers.get("authorization", "")
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        if hmac.compare_digest(token.strip(), expected_api_key):
            return True
    x_api_key = request.headers.get("x-api-key", "").strip()
    if x_api_key and hmac.compare_digest(x_api_key, expected_api_key):
        return True
    return False


def _unauthorized_response(runtime: GatewayRuntime, *, endpoint_path: str = ""):
    error = GatewayError(
        401,
        "gateway_unauthorized",
        "Invalid or missing gateway API key.",
    )
    runtime.metrics.record_error(error.error_type)
    runtime.metrics.record_status(error.status_code)
    return build_json_error_response(error, uuid4().hex, endpoint_path=endpoint_path)


def _build_target_url(base_url: str, path: str, query: str) -> str:
    url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"
    if query:
        return f"{url}?{query}"
    return url


def create_app(config: GatewayConfig | None = None) -> Starlette:
    effective_config = config or load_config()

    @asynccontextmanager
    async def lifespan(app_instance: Starlette):
        runtime = create_runtime(effective_config)
        app_instance.state.runtime = runtime
        try:
            yield
        finally:
            await close_runtime(runtime)

    async def proxy_v1(request: Request):
        runtime = get_runtime(request)
        path = request.path_params.get("path", "")
        if not _is_authorized(request, runtime.config.gateway_api_key):
            return _unauthorized_response(runtime, endpoint_path=path)
        target_url = _build_target_url(
            runtime.config.kimi_base_url,
            path,
            request.url.query,
        )
        return await forward_request(runtime, target_url, request, endpoint_path=path)

    async def root(request: Request):
        runtime = get_runtime(request)
        if not _is_authorized(request, runtime.config.gateway_api_key):
            return _unauthorized_response(runtime)
        cfg = runtime.config
        return JSONResponse(
            {
                "status": "running",
                "service": "Kimi Coding Plan Gateway",
                "kimi_base_url": cfg.kimi_base_url,
                "gateway_url": f"http://{cfg.gateway_host}:{cfg.gateway_port}",
                "client_profile": cfg.client_profile,
                "auth_enabled": bool(cfg.gateway_api_key),
                "upstream_key_count": len(cfg.api_keys),
                "model_map": dict(cfg.model_map),
                "default_reasoning_effort": cfg.default_reasoning_effort,
                "max_body_mb": round(cfg.max_body_bytes / (1024 * 1024), 2),
                "debug_mode": cfg.debug_mode,
                "debug_jsonl_file": cfg.debug_jsonl_file,
                "upstream_max_retries": cfg.upstream_max_retries,
                "non_stream_max_upstream_concurrency": cfg.non_stream_max_upstream_concurrency,
                "stream_max_upstream_concurrency": cfg.stream_max_upstream_concurrency,
                "metrics": runtime.metrics.snapshot(runtime.normal_gate, runtime.stream_gate),
            }
        )

    async def health(request: Request):
        runtime = get_runtime(request)
        snapshot = runtime.metrics.snapshot(runtime.normal_gate, runtime.stream_gate)
        return JSONResponse(
            {
                "status": "ok",
                "uptime_seconds": snapshot["uptime_seconds"],
                "active_streams": snapshot["active_streams"],
            }
        )

    async def metrics(request: Request):
        runtime = get_runtime(request)
        if not _is_authorized(request, runtime.config.gateway_api_key):
            return _unauthorized_response(runtime)
        snapshot = runtime.metrics.snapshot(runtime.normal_gate, runtime.stream_gate)
        if runtime.key_pool is not None:
            snapshot["upstream_keys"] = runtime.key_pool.snapshot()
        return JSONResponse(snapshot)

    middleware = []
    if effective_config.cors_allow_origins:
        middleware.append(
            Middleware(
                CORSMiddleware,
                allow_origins=list(effective_config.cors_allow_origins),
                allow_credentials=False,
                allow_methods=["*"],
                allow_headers=["*"],
            )
        )

    routes = [
        Route(
            "/v1/{path:path}",
            proxy_v1,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        ),
        Route("/", root, methods=["GET"]),
        Route("/health", health, methods=["GET"]),
        Route("/metrics", metrics, methods=["GET"]),
    ]

    return Starlette(routes=routes, middleware=middleware, lifespan=lifespan)


def __getattr__(name: str):
    global _LAZY_CONFIG, _LAZY_APP
    if name == "CONFIG":
        if _LAZY_CONFIG is None:
            _LAZY_CONFIG = load_config()
        return _LAZY_CONFIG
    if name == "app":
        if _LAZY_APP is None:
            if _LAZY_CONFIG is None:
                _LAZY_CONFIG = load_config()
            _LAZY_APP = create_app(_LAZY_CONFIG)
        return _LAZY_APP
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def get_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def print_startup_banner(config: GatewayConfig):
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    logger.info("启动 Kimi Coding Plan Gateway...")
    logger.info("监听地址: http://%s:%s", config.gateway_host, config.gateway_port)
    logger.info("普通请求并发上限: %s", config.non_stream_max_upstream_concurrency)
    logger.info("流式请求并发上限: %s", config.stream_max_upstream_concurrency)
    logger.info("上游自动重试上限: %s 次", config.upstream_max_retries)
    logger.info("请求头 profile: %s", config.client_profile)
    logger.info("默认推理强度: %s", config.default_reasoning_effort or "(不注入)")
    if len(config.api_keys) > 1:
        logger.info("上游 Key 数量: %s（轮询 + 失败冷却）", len(config.api_keys))
    if config.model_map:
        logger.info(
            "模型别名: %s",
            ", ".join(f"{alias}->{target}" for alias, target in config.model_map),
        )
    if config.gateway_api_key:
        logger.info("网关鉴权: 已启用 (支持 Bearer 与 x-api-key)")
    if config.kimi_api_key == DEFAULT_KIMI_API_KEY or config.kimi_api_key.startswith("sk-xxxx"):
        logger.warning("KIMI_API_KEY 未配置或仍为占位符，上游请求将会失败")
    if config.gateway_host not in {"0.0.0.0", "::"}:
        logger.info("当前仅本机可访问；如需局域网访问请设置 GATEWAY_HOST=0.0.0.0")
        return
    local_ip = get_local_ip()
    logger.info("局域网访问地址: http://%s:%s", local_ip, config.gateway_port)
    if not config.gateway_api_key:
        logger.warning("注意：允许外部访问且未设置 GATEWAY_API_KEY，可能导致局域网内其他人使用你的 API Key")


def start_gateway():
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    try:
        config = load_config()
    except ValueError as exc:
        logger.error("环境变量配置错误: %s", exc)
        raise SystemExit(1) from exc
    print_startup_banner(config)
    uvicorn.run(create_app(config), host=config.gateway_host, port=config.gateway_port)


if __name__ == "__main__":
    start_gateway()
