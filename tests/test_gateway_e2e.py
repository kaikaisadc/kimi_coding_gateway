from __future__ import annotations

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
        kimi_cli_user_agent="KimiCLI/1.52.0",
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
        upstream_max_retries=2,
        upstream_retry_base_delay_seconds=0.01,
        upstream_retry_max_delay_seconds=0.2,
    )
    return replace(base, **overrides)


def make_mock_runtime(config: GatewayConfig, handler) -> GatewayRuntime:
    from app.metrics import RuntimeMetrics

    transport = httpx.MockTransport(handler)
    return GatewayRuntime(
        config=config,
        normal_client=httpx.AsyncClient(transport=transport),
        stream_client=httpx.AsyncClient(transport=transport),
        debug_writer=DebugWriter(
            config.debug_mode,
            config.debug_jsonl_file,
            max_file_bytes=config.debug_max_file_bytes,
            backup_count=config.debug_backup_count,
        ),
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
    def test_empty_env_vars_fall_back_to_safe_defaults(self):
        env = {
            "GATEWAY_HOST": "",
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
        self.assertEqual(cfg.gateway_host, "127.0.0.1")
        self.assertEqual(cfg.gateway_port, 8765)
        self.assertTrue(cfg.debug_mode)
        self.assertEqual(cfg.kimi_base_url, "https://api.kimi.com/coding/v1")
        self.assertEqual(cfg.default_reasoning_effort, "")
        self.assertEqual(cfg.gateway_api_key, "secret-token")
        self.assertEqual(cfg.cors_allow_origins, ("http://localhost:3000", "https://example.com"))

    def test_process_request_body_handles_non_dict_and_unicode(self):
        body, stream = process_request_body(b"[1, 2, 3]", "high")
        self.assertEqual(body, b"[1, 2, 3]")
        self.assertFalse(stream)

        payload = {"messages": [{"role": "user", "content": "你好世界"}]}
        out, stream = process_request_body(json.dumps(payload).encode("utf-8"), "high")
        self.assertFalse(stream)
        self.assertIn("你好世界".encode("utf-8"), out)
        self.assertIn(b'"reasoning_effort": "high"', out)

    def test_process_request_body_skips_openai_fields_for_anthropic_messages(self):
        payload = {
            "model": "kimi-for-coding",
            "max_tokens": 1024,
            "stream": True,
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": [{"type": "text", "text": "hello"}]},
            ],
        }
        raw = json.dumps(payload).encode("utf-8")
        out, stream = process_request_body(raw, "high", endpoint_path="messages")
        self.assertTrue(stream)
        self.assertEqual(out, raw)

    def test_build_upstream_request_preserves_content_type_and_anthropic_headers(self):
        client = httpx.AsyncClient()
        config = make_test_config(kimi_api_key="sk-key", client_profile="kimi-cli-apikey")
        req = build_upstream_request(
            client,
            config,
            "POST",
            "https://example.com/v1/messages",
            b"{}",
            incoming_headers={
                "content-type": "application/json",
                "accept": "text/event-stream",
                "anthropic-version": "2023-06-01",
                "anthropic-beta": "prompt-caching-2024-07-31",
                "anthropic-api-key": "should-not-leak",
                "anthropic-dangerous-direct-browser-access": "true",
                "anthropic-custom-unknown": "should-not-leak",
            },
            endpoint_path="messages",
        )
        self.assertEqual(req.headers["content-type"], "application/json")
        self.assertEqual(req.headers["accept"], "text/event-stream")
        self.assertEqual(req.headers["user-agent"], "KimiCLI/1.52.0")
        self.assertEqual(req.headers["x-stainless-lang"], "python")
        self.assertNotIn("authorization", req.headers)
        self.assertEqual(req.headers["x-api-key"], "sk-key")
        self.assertEqual(req.headers["anthropic-version"], "2023-06-01")
        self.assertEqual(req.headers["anthropic-beta"], "prompt-caching-2024-07-31")
        self.assertNotIn("anthropic-api-key", req.headers)
        self.assertNotIn("anthropic-dangerous-direct-browser-access", req.headers)
        self.assertNotIn("anthropic-custom-unknown", req.headers)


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

    async def test_gateway_api_key_auth_supports_bearer_and_x_api_key(self):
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
                wrong_bearer = await client.get("/v1/models", headers={"Authorization": "Bearer wrong"})
                wrong_xkey = await client.get("/v1/models", headers={"x-api-key": "wrong"})
                ok_bearer = await client.get(
                    "/v1/models",
                    headers={"Authorization": "Bearer my-secret-key"},
                )
                ok_xkey = await client.get(
                    "/v1/models",
                    headers={"x-api-key": "my-secret-key"},
                )
                root = await client.get("/")
            self.assertEqual(unauth.status_code, 401)
            self.assertEqual(unauth.json()["error"]["type"], "gateway_unauthorized")
            self.assertEqual(wrong_bearer.status_code, 401)
            self.assertEqual(wrong_xkey.status_code, 401)
            self.assertEqual(ok_bearer.status_code, 200)
            self.assertEqual(ok_xkey.status_code, 200)
            self.assertTrue(root.json()["auth_enabled"])
        finally:
            await close_runtime(runtime)

    async def test_anthropic_messages_e2e_preserves_schema_and_headers(self):
        seen_requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_requests.append(request)
            return httpx.Response(200, json={"id": "msg_1", "type": "message"})

        config = make_test_config(gateway_api_key="claude-code-token")
        app = create_app(config)
        runtime = make_mock_runtime(config, handler)
        app.state.runtime = runtime
        payload = {
            "model": "kimi-for-coding",
            "max_tokens": 256,
            "messages": [
                {"role": "user", "content": "ping"},
                {"role": "assistant", "content": [{"type": "text", "text": "pong"}]},
                {"role": "user", "content": "again"},
            ],
        }
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/v1/messages?beta=true",
                    json=payload,
                    headers={
                        "x-api-key": "claude-code-token",
                        "anthropic-version": "2023-06-01",
                        "anthropic-beta": "tools-2024-04-04",
                    },
                )
            self.assertEqual(resp.status_code, 200)
            upstream_req = seen_requests[0]
            self.assertEqual(
                str(upstream_req.url),
                "https://mock.kimi.local/coding/v1/messages?beta=true",
            )
            self.assertEqual(upstream_req.headers["x-api-key"], "sk-test-upstream")
            self.assertEqual(upstream_req.headers["anthropic-version"], "2023-06-01")
            self.assertEqual(upstream_req.headers["anthropic-beta"], "tools-2024-04-04")
            forwarded_body = json.loads(upstream_req.content)
            self.assertNotIn("reasoning_effort", forwarded_body)
            self.assertNotIn("reasoning_content", forwarded_body["messages"][1])
        finally:
            await close_runtime(runtime)

    async def test_automatic_retry_on_transient_status_and_connect_error(self):
        attempts = {"normal": 0, "stream": 0, "connect": 0, "long_429": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/normal-flaky"):
                attempts["normal"] += 1
                if attempts["normal"] < 3:
                    return httpx.Response(503, headers={"Retry-After": "0.01"}, json={"error": "busy"})
                return httpx.Response(200, json={"ok": True, "attempts": attempts["normal"]})
            if path.endswith("/stream-flaky"):
                attempts["stream"] += 1
                if attempts["stream"] == 1:
                    return httpx.Response(502, json={"error": "bad gateway"})
                sse = b'data: {"choices":[{"delta":{"content":"recovered"}}]}\n\ndata: [DONE]\n\n'
                return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})
            if path.endswith("/connect-flaky"):
                attempts["connect"] += 1
                if attempts["connect"] == 1:
                    raise httpx.ConnectError("temporary reset")
                return httpx.Response(200, json={"ok": True})
            if path.endswith("/long-429"):
                attempts["long_429"] += 1
                return httpx.Response(429, headers={"Retry-After": "60"}, json={"error": "quota"})
            return httpx.Response(404)

        config = make_test_config(
            upstream_max_retries=2,
            upstream_retry_base_delay_seconds=0.01,
            upstream_retry_max_delay_seconds=0.2,
        )
        app = create_app(config)
        runtime = make_mock_runtime(config, handler)
        app.state.runtime = runtime
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                r1 = await client.post("/v1/normal-flaky", json={"messages": [{"role": "user", "content": "hi"}]})
                r2 = await client.post(
                    "/v1/stream-flaky",
                    json={"stream": True, "messages": [{"role": "user", "content": "hi"}]},
                )
                r3 = await client.get("/v1/connect-flaky")
                r4 = await client.get("/v1/long-429")

            self.assertEqual(r1.status_code, 200)
            self.assertEqual(attempts["normal"], 3)
            self.assertEqual(r2.status_code, 200)
            self.assertIn(b"recovered", r2.content)
            self.assertEqual(attempts["stream"], 2)
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(attempts["connect"], 2)
            # Long Retry-After (> max_delay) returns immediately without blocking slot
            self.assertEqual(r4.status_code, 429)
            self.assertEqual(attempts["long_429"], 1)

            snapshot = runtime.metrics.snapshot(runtime.normal_gate, runtime.stream_gate)
            self.assertEqual(snapshot["upstream_retry_total"], 4)
            self.assertEqual(snapshot["normal_gate"]["in_flight"], 0)
            self.assertEqual(snapshot["stream_gate"]["in_flight"], 0)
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

        config = make_test_config(upstream_max_retries=0)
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

    async def test_debug_jsonl_redaction_truncation_and_rotation(self):
        large_events = b"".join(
            f'data: {{"seq": {i}, "text": "{"x" * 120}"}}\n\n'.encode("utf-8")
            for i in range(20)
        ) + b"data: [DONE]\n\n"

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/stream"):
                return httpx.Response(
                    200,
                    content=large_events,
                    headers={"content-type": "text/event-stream"},
                )
            return httpx.Response(200, json={"id": "chatcmpl-1"})

        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = os.path.join(tmpdir, "nested", "gateway.jsonl")
            config = make_test_config(
                debug_mode=True,
                debug_jsonl_file=log_path,
                debug_max_body_bytes=1024,
                debug_max_file_bytes=1500,
                debug_backup_count=2,
            )
            app = create_app(config)
            runtime = make_mock_runtime(config, handler)
            app.state.runtime = runtime
            try:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    # 1) Stream exceeding 1024-byte debug cap still delivers full payload to client
                    stream_resp = await client.post(
                        "/v1/stream",
                        json={"stream": True, "messages": [{"role": "user", "content": "hi"}]},
                        headers={
                            "Authorization": "Bearer super-secret-bearer",
                            "x-api-key": "super-secret-xkey",
                        },
                    )
                    self.assertEqual(stream_resp.status_code, 200)
                    self.assertEqual(len(stream_resp.content), len(large_events))

                    # 2) Trigger rotation across multiple requests
                    for _ in range(5):
                        resp = await client.post(
                            "/v1/chat/completions",
                            json={"model": "kimi-for-coding", "messages": [{"role": "user", "content": "hi"}]},
                            headers={"Authorization": "Bearer super-secret-bearer"},
                        )
                        self.assertEqual(resp.status_code, 200)

                self.assertTrue(os.path.exists(log_path))
                self.assertTrue(os.path.exists(f"{log_path}.1"))
                self.assertTrue(os.path.exists(f"{log_path}.2"))
                self.assertFalse(os.path.exists(f"{log_path}.3"))

                all_records = []
                for candidate in (f"{log_path}.2", f"{log_path}.1", log_path):
                    with open(candidate, encoding="utf-8") as fh:
                        for line in fh:
                            if line.strip():
                                all_records.append(json.loads(line))
                                self.assertNotIn("super-secret-bearer", line)
                                self.assertNotIn("super-secret-xkey", line)

                for rec in all_records:
                    headers = rec.get("request_headers", {})
                    if "authorization" in headers:
                        self.assertEqual(headers["authorization"], "***REDACTED***")
                    if "x-api-key" in headers:
                        self.assertEqual(headers["x-api-key"], "***REDACTED***")
                    if rec.get("stream"):
                        self.assertTrue(rec["response_json"][-1].get("_truncated"))
            finally:
                await close_runtime(runtime)

    async def test_model_map_rewrites_requests_and_augments_models_list(self):
        seen_models: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/models"):
                return httpx.Response(
                    200,
                    json={"data": [{"id": "k3", "object": "model", "context_length": 262144}]},
                )
            body = json.loads(request.content)
            seen_models.append(body.get("model"))
            return httpx.Response(200, json={"ok": True, "model": body.get("model")})

        config = make_test_config(model_map=(("gpt-4o", "k3"), ("*", "kimi-for-coding")))
        app = create_app(config)
        runtime = make_mock_runtime(config, handler)
        app.state.runtime = runtime
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                models_resp = await client.get("/v1/models")
                chat_resp = await client.post(
                    "/v1/chat/completions",
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                )
                fallback_resp = await client.post(
                    "/v1/messages",
                    json={"model": "claude-3-5-sonnet", "messages": [{"role": "user", "content": "hi"}]},
                )
            self.assertEqual(models_resp.status_code, 200)
            returned_ids = [item["id"] for item in models_resp.json()["data"]]
            self.assertEqual(returned_ids, ["gpt-4o", "k3"])
            self.assertEqual(chat_resp.status_code, 200)
            self.assertEqual(fallback_resp.status_code, 200)
            self.assertEqual(seen_models, ["k3", "kimi-for-coding"])
        finally:
            await close_runtime(runtime)


if __name__ == "__main__":
    unittest.main()
