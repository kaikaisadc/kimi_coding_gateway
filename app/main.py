"""Kimi Coding Plan Gateway."""

from __future__ import annotations

import hmac
import logging
import socket
from contextlib import asynccontextmanager
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.config import DEFAULT_KIMI_API_KEY, GatewayConfig, load_config
from app.errors import GatewayError
from app.proxy import forward_request
from app.response_utils import build_json_error_response
from app.runtime import GatewayRuntime, close_runtime, create_runtime

logger = logging.getLogger("kimi_gateway")

CONFIG = load_config()


def get_runtime(request: Request) -> GatewayRuntime:
    return request.app.state.runtime


def _is_authorized(request: Request, expected_api_key: str | None) -> bool:
    if not expected_api_key:
        return True
    auth_header = request.headers.get("authorization", "")
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return False
    return hmac.compare_digest(token.strip(), expected_api_key)


def _build_target_url(base_url: str, path: str, query: str) -> str:
    url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"
    if query:
        return f"{url}?{query}"
    return url


def create_app(config: GatewayConfig | None = None) -> FastAPI:
    effective_config = config or load_config()

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        runtime = create_runtime(effective_config)
        app_instance.state.runtime = runtime
        try:
            yield
        finally:
            await close_runtime(runtime)

    app_instance = FastAPI(title="Kimi Coding Plan Gateway", lifespan=lifespan)

    if effective_config.cors_allow_origins:
        app_instance.add_middleware(
            CORSMiddleware,
            allow_origins=list(effective_config.cors_allow_origins),
            allow_credentials=False,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @app_instance.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def proxy_v1(path: str, request: Request):
        runtime = get_runtime(request)
        if not _is_authorized(request, runtime.config.gateway_api_key):
            error = GatewayError(
                401,
                "gateway_unauthorized",
                "Invalid or missing gateway API key.",
            )
            runtime.metrics.record_error(error.error_type)
            runtime.metrics.record_status(error.status_code)
            return build_json_error_response(error, uuid4().hex)
        target_url = _build_target_url(
            runtime.config.kimi_base_url,
            path,
            request.url.query,
        )
        return await forward_request(runtime, target_url, request)

    @app_instance.get("/")
    async def root(request: Request):
        runtime = get_runtime(request)
        cfg = runtime.config
        return {
            "status": "running",
            "service": "Kimi Coding Plan Gateway",
            "kimi_base_url": cfg.kimi_base_url,
            "gateway_url": f"http://{cfg.gateway_host}:{cfg.gateway_port}",
            "user_agent": cfg.kimi_cli_user_agent,
            "auth_enabled": bool(cfg.gateway_api_key),
            "debug_mode": cfg.debug_mode,
            "debug_jsonl_file": cfg.debug_jsonl_file,
            "non_stream_max_upstream_concurrency": cfg.non_stream_max_upstream_concurrency,
            "stream_max_upstream_concurrency": cfg.stream_max_upstream_concurrency,
            "metrics": runtime.metrics.snapshot(runtime.normal_gate, runtime.stream_gate),
        }

    @app_instance.get("/health")
    async def health(request: Request):
        runtime = get_runtime(request)
        snapshot = runtime.metrics.snapshot(runtime.normal_gate, runtime.stream_gate)
        return {
            "status": "ok",
            "uptime_seconds": snapshot["uptime_seconds"],
            "active_streams": snapshot["active_streams"],
        }

    @app_instance.get("/metrics")
    async def metrics(request: Request):
        runtime = get_runtime(request)
        return runtime.metrics.snapshot(runtime.normal_gate, runtime.stream_gate)

    return app_instance


app = create_app(CONFIG)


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
    if config.gateway_api_key:
        logger.info("网关鉴权: 已启用 (GATEWAY_API_KEY)")
    if config.kimi_api_key == DEFAULT_KIMI_API_KEY or config.kimi_api_key.startswith("sk-xxxx"):
        logger.warning("KIMI_API_KEY 未配置或仍为占位符，上游请求将会失败")
    if config.gateway_host != "0.0.0.0":
        return
    local_ip = get_local_ip()
    logger.info("局域网访问地址: http://%s:%s", local_ip, config.gateway_port)
    if not config.gateway_api_key:
        logger.warning("注意：允许外部访问且未设置 GATEWAY_API_KEY，可能导致局域网内其他人使用你的 API Key")


def start_gateway():
    print_startup_banner(CONFIG)
    uvicorn.run(app, host=CONFIG.gateway_host, port=CONFIG.gateway_port)


if __name__ == "__main__":
    start_gateway()
