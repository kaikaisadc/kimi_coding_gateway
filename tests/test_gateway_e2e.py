from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from dataclasses import replace
from unittest import mock

import httpx

from app.concurrency import ConcurrencyGate
from app.config import GatewayConfig, load_config
from app.debug_utils import DebugWriter
from app.main import create_app
from app.request_utils import build_upstream_request, process_request_body
from app.runtime import GatewayRuntime, close_runtime


def make_test_config(**overrides) -> GatewayConfig:
    base = GatewayConfig(
        kimi_base_url="https://mock.kimi.local/coding/v1",
        kimi_api_key="sk-test-upstream",
        kimi_cli_user_agent="KimiCLI/1.3",
        gateway_host="127.0.0.1",
        gateway_port=8765,
        debug_mode=False,
        debug_jsonl_file="",
        default_reasoning_effort="high",
        max_upstream_concurrency=4,
        non_stream_max_upstream_concurrency=2,
        stream_max_upstream_concurrency=2,
        non_stream_max_queue_size=2,
        stream_max_queue_size=2,
        upstream_queue_timeout_seconds=0.5,
        request_deadline_seconds=5.0,
        disconnect_poll_interval_seconds=0.05,
        connect_timeout_seconds=1.0,
        write_timeout_seconds=1.0,
        read_timeout_seconds=1.0,
        pool_timeout_seconds=1.0,
        non_stream_max_connections=2,
        stream_max_connections=2,
        non_stream_max_keepalive_connections=2,
        stream_max_keepalive_connections=2,
        keepalive_expiry_seconds=5.0,
        gateway_api_key=None,
        cors_allow_origins=(),
    )
    return replace(base, **overrides)


def make_mock_runtime(config: GatewayConfig, handler) -> GatewayRuntime:
    from app.metrics import RuntimeMetrics

    transport = httpx.MockTransport(handler)
    return GatewayRuntime(
        config=config,
        normal_client=httpx.AsyncClient(transport=transport),
        stream_client=httpx.AsyncClient(transport=transport),
        debug_writer=DebugWriter(config.debug_mode, config.debug_jsonl_file),
        normal_gate=ConcurrencyGate(
            "normal",
            config.non_stream_max_upstream_concurrency,
            config.non_stream_max_queue_size,
            config.upstream_queue_timeout_seconds,
        ),
        stream_gate=ConcurrencyGate(
            "stream",
            config.stream_max_upstream_concurrency,
            config.stream_max_queue_size,
            config.upstream_queue_timeout_seconds,
        ),
        metrics=RuntimeMetrics(),
    )


class ConfigAndUtilsTests(unittest.TestCase):
    def test_empty_env_vars_fall_back_to_defaults(self):
        env = {
            "GATEWAY_PORT": "",
            "GATEWAY_MAX_UPSTREAM_CONCURRENCY": "  ",
            "GATEWAY_DEBUG": "yes",
            "KIMI_BASE_URL": "https://api.kimi.com/coding/v1/",
            "GATEWAY_REASONING_EFFORT": "",
            "GATEWAY_API_KEY": "  secret-token  ",
            "GATEWAY_CORS_ORIGINS": "http://localhost:3000, https://example.com",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            cfg = load_config()
        self.assertEqual(cfg.gateway_port, 8765)
        self.assertTrue(cfg.debug_mode)
        self.assertEqual(cfg.kimi_base_url, "https://api.kimi.com/coding/v1")
        self.assertEqual(cfg.default_reasoning_effort, "")
        self.assertEqual(cfg.gateway_api_key, "secret-token")
        self.assertEqual(cfg.cors_allow_origins, ("http://localhost:3000", "https://example.com"))

    def test_process_request_body_handles_non_dict_and_unicode(self):
        body, stream = process_request_body(b'[1, 2, 3]', "high")
        self.assertEqual(body, b'[1, 2, 3]')
        self.assertFalse(stream)

        payload = {"messages": [{"role": "user", "content": "你好世界"}]}
        out, stream = process_request_body(json.dumps(payload).encode("utf-8"), "high")
        self.assertFalse(stream)
        self.assertIn("你好世界".encode("utf-8"), out)
        self.assertIn(b'"reasoning_effort": "high"', out)

    def test_build_upstream_request_preserves_content_type(self):
        client = httpx.AsyncClient()
        req = build_upstream_request(
            client,
            "sk-key",
            "KimiCLI/1.3",
            "POST",
            "https://example.com/v1/files",
            b"raw-bytes",
            incoming_headers={"content-type": "multipart/form-data; boundary=abc", "accept": "*/*"},
        )
        self.assertEqual(req.headers["content-type"], "multipart/form-data; boundary=abc")
        self.assertEqual(req.headers["accept"], "*/*")
        self.assertEqual(req.headers["authorization"], "Bearer sk-key")


class ConcurrencyEdgeCaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_zero_queue_size_allows_free_slot_and_rejects_when_busy(self):
        gate = ConcurrencyGate("test", max_concurrency=1, max_queue_size=0, acquire_timeout=0.1)
        lease = await gate.acquire()
        self.assertEqual(gate.snapshot()["in_flight"], 1)
        with self.assertRaises(Exception) as ctx:
            await gate.acquire()
        self.assertEqual(ctx.exception.error_type, "test_queue_full")
        lease.release()
        self.assertEqual(gate.snapshot()["in_flight"], 0)

    async def test_debug_writer_ignores_os_errors(self):
        writer = DebugWriter(True, "/nonexistent_root_dir_xyz/file.jsonl")
        with mock.patch("app.debug_utils.append_debug_record_sync", side_effect=OSError("disk full")):
            await writer.append({"ok": True})


class GatewayIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_query_string_forwarding_and_normal_response(self):
        seen_requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_requests.append(request)
            return httpx.Response(200, json={"ok": True, "url": str(request.url)})

        config = make_test_config()
        app = create_app(config)
        runtime = make_mock_runtime(config, handler)
        app.state.runtime = runtime
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get("/v1/models?limit=5&after=abc")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(
                str(seen_requests[0].url),
                "https://mock.kimi.local/coding/v1/models?limit=5&after=abc",
            )
            self.assertIn("x-gateway-request-id", resp.headers)
            snapshot = runtime.metrics.snapshot(runtime.normal_gate, runtime.stream_gate)
            self.assertEqual(snapshot["status_counts"].get("2xx"), 1)
        finally:
            await close_runtime(runtime)

    async def test_gateway_api_key_auth(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True})

        config = make_test_config(gateway_api_key="my-secret-key")
        app = create_app(config)
        runtime = make_mock_runtime(config, handler)
        app.state.runtime = runtime
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                unauth = await client.get("/v1/models")
                wrong = await client.get("/v1/models", headers={"Authorization": "Bearer wrong"})
                ok = await client.get("/v1/models", headers={"Authorization": "Bearer my-secret-key"})
                root = await client.get("/")
            self.assertEqual(unauth.status_code, 401)
            self.assertEqual(unauth.json()["error"]["type"], "gateway_unauthorized")
            self.assertEqual(wrong.status_code, 401)
            self.assertEqual(ok.status_code, 200)
            self.assertTrue(root.json()["auth_enabled"])
        finally:
            await close_runtime(runtime)

    async def test_stream_success_and_sse_headers(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

        config = make_test_config()
        app = create_app(config)
        runtime = make_mock_runtime(config, handler)
        app.state.runtime = runtime
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    json={"model": "kimi-for-coding", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers.get("cache-control"), "no-cache")
            self.assertEqual(resp.headers.get("x-accel-buffering"), "no")
            self.assertIn(b'"content":"hi"', resp.content)
            snapshot = runtime.metrics.snapshot(runtime.normal_gate, runtime.stream_gate)
            self.assertEqual(snapshot["stream_gate"]["in_flight"], 0)
            self.assertEqual(snapshot["active_streams"], 0)
            self.assertEqual(snapshot["status_counts"].get("2xx"), 1)
        finally:
            await close_runtime(runtime)

    async def test_stream_non_200_releases_lease_on_read_error(self):
        class FailingStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                raise httpx.RemoteProtocolError("connection reset mid-error-body")
                yield b""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(502, stream=FailingStream())

        config = make_test_config()
        app = create_app(config)
        runtime = make_mock_runtime(config, handler)
        app.state.runtime = runtime
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    json={"model": "kimi-for-coding", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                )
            self.assertEqual(resp.status_code, 502)
            snapshot = runtime.metrics.snapshot(runtime.normal_gate, runtime.stream_gate)
            self.assertEqual(snapshot["stream_gate"]["in_flight"], 0)
            self.assertEqual(snapshot["error_counts"].get("upstream_protocol_error"), 1)
        finally:
            await close_runtime(runtime)

    async def test_debug_jsonl_records_request_and_response(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"id": "chatcmpl-1"})

        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = os.path.join(tmpdir, "nested", "gateway.jsonl")
            config = make_test_config(debug_mode=True, debug_jsonl_file=log_path)
            app = create_app(config)
            runtime = make_mock_runtime(config, handler)
            app.state.runtime = runtime
            try:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    resp = await client.post(
                        "/v1/chat/completions",
                        json={"model": "kimi-for-coding", "messages": [{"role": "user", "content": "hi"}]},
                    )
                self.assertEqual(resp.status_code, 200)
                with open(log_path, encoding="utf-8") as fh:
                    lines = [json.loads(line) for line in fh if line.strip()]
                self.assertEqual(len(lines), 1)
                self.assertEqual(lines[0]["status_code"], 200)
                self.assertEqual(lines[0]["response_json"], {"id": "chatcmpl-1"})
            finally:
                await close_runtime(runtime)


if __name__ == "__main__":
    unittest.main()
