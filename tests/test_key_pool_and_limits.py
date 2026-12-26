from __future__ import annotations

import json
import unittest
from dataclasses import replace

import httpx

from app.fingerprint import PROFILE_AUTO
from app.key_pool import KeyPool, mask_key
from app.main import create_app
from app.proxy_utils import safe_aclose
from app.request_utils import build_upstream_request, process_request
from app.runtime import close_runtime
from tests.test_gateway_e2e import make_mock_runtime, make_test_config


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class KeyPoolTests(unittest.TestCase):
    def test_round_robin_and_cooldown(self):
        clock = FakeClock()
        pool = KeyPool(("k1", "k2", "k3"), cooldown_seconds=30, clock=clock)
        self.assertEqual([pool.acquire() for _ in range(4)], ["k1", "k2", "k3", "k1"])
        pool.report("k2", 429)
        self.assertEqual([pool.acquire() for _ in range(3)], ["k3", "k1", "k3"])
        clock.now += 31
        self.assertIn("k2", {pool.acquire() for _ in range(3)})

    def test_auth_failure_cools_longer_and_exclude(self):
        clock = FakeClock()
        pool = KeyPool(("a", "b"), cooldown_seconds=10, clock=clock)
        pool.report("a", 401)
        clock.now += 20
        self.assertEqual(pool.acquire(), "b")
        self.assertEqual(pool.acquire(exclude={"b"}), "a")  # all cooling -> soonest

    def test_single_key_always_returned(self):
        pool = KeyPool(("only",), cooldown_seconds=60)
        pool.report("only", 429)
        self.assertEqual(pool.acquire(), "only")
        self.assertEqual(pool.acquire(exclude={"only"}), "only")

    def test_mask_and_config_api_keys(self):
        self.assertEqual(mask_key("sk-kimi-abcdefghijklmnop"), "sk-kimi...mnop")
        cfg = make_test_config(kimi_api_keys=("x", "y", "x"))
        self.assertEqual(cfg.api_keys, ("x", "y"))
        self.assertEqual(make_test_config().api_keys, ("sk-test-upstream",))


class AutoProfileTests(unittest.TestCase):
    def test_auto_profile_matches_protocol(self):
        client = httpx.AsyncClient()
        cfg = make_test_config(client_profile=PROFILE_AUTO)
        openai_req = build_upstream_request(
            client, cfg, "POST", "https://x/v1/chat/completions", b"{}",
            endpoint_path="chat/completions", api_key="sk-other",
        )
        self.assertTrue(openai_req.headers["user-agent"].startswith("KimiCLI/"))
        self.assertEqual(openai_req.headers["authorization"], "Bearer sk-other")
        anth_req = build_upstream_request(
            client, cfg, "POST", "https://x/v1/messages", b"{}",
            endpoint_path="messages",
            incoming_headers={"Anthropic-Version": "2023-06-01"},
        )
        self.assertTrue(anth_req.headers["user-agent"].startswith("claude-cli/"))
        self.assertEqual(anth_req.headers.get_list("anthropic-version"), ["2023-06-01"])

    def test_anthropic_headers_not_forwarded_to_openai_endpoint(self):
        client = httpx.AsyncClient()
        req = build_upstream_request(
            client, make_test_config(), "POST", "https://x/v1/chat/completions", b"{}",
            endpoint_path="chat/completions",
            incoming_headers={"anthropic-beta": "x"},
        )
        self.assertNotIn("anthropic-beta", req.headers)

    def test_process_request_reports_models(self):
        body = json.dumps({"model": "gpt-4o", "messages": []}).encode()
        result = process_request(body, "", model_map=(("gpt-4o", "k3"),))
        self.assertEqual(result.requested_model, "gpt-4o")
        self.assertEqual(result.upstream_model, "k3")
        self.assertEqual(json.loads(result.body)["model"], "k3")
        self.assertEqual(process_request(b"\xff\xfe", "").body, b"\xff\xfe")


class GatewayFeatureTests(unittest.IsolatedAsyncioTestCase):
    async def _client(self, config, handler, key_pool=None):
        app = create_app(config)
        runtime = make_mock_runtime(config, handler)
        if key_pool is not None:
            runtime = replace(runtime, key_pool=key_pool)
        app.state.runtime = runtime
        transport = httpx.ASGITransport(app=app)
        return runtime, httpx.AsyncClient(transport=transport, base_url="http://test")

    async def test_multi_key_failover_on_401_and_429(self):
        seen = []
        seen_retry_counts = []

        def handler(request):
            key = request.headers["authorization"].split()[-1]
            seen.append(key)
            seen_retry_counts.append((key, request.headers.get("x-stainless-retry-count")))
            if key == "bad":
                return httpx.Response(401, json={"error": "invalid"})
            if key == "limited":
                return httpx.Response(429, json={"error": "rate"})
            return httpx.Response(200, json={"ok": key})

        config = make_test_config(upstream_max_retries=3)
        pool = KeyPool(("bad", "limited", "good"), cooldown_seconds=60)
        runtime, client = await self._client(config, handler, pool)
        try:
            async with client:
                resp = await client.post("/v1/chat/completions", json={"model": "k3", "messages": []})
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json(), {"ok": "good"})
                self.assertEqual(seen, ["bad", "limited", "good"])
                # 换新 Key 时 x-stainless-retry-count 必须从 0 重新开始
                self.assertEqual(
                    seen_retry_counts,
                    [("bad", "0"), ("limited", "0"), ("good", "0")],
                )
                resp2 = await client.post("/v1/chat/completions", json={"model": "k3", "messages": []})
                self.assertEqual(resp2.json(), {"ok": "good"})
                self.assertEqual(seen[-1], "good")
                metrics = (await client.get("/metrics")).json()
                self.assertEqual(len(metrics["upstream_keys"]), 3)
        finally:
            await close_runtime(runtime)

    async def test_multi_key_retry_count_tracks_each_key_independently(self):
        seen = []

        def handler(request):
            key = request.headers["authorization"].split()[-1]
            retry_count = request.headers.get("x-stainless-retry-count")
            seen.append((key, retry_count))
            if len(seen) < 3:
                return httpx.Response(502, json={"error": "bad gateway"})
            return httpx.Response(200, json={"ok": key})

        config = make_test_config(
            upstream_max_retries=2,
            upstream_retry_base_delay_seconds=0.001,
            upstream_retry_max_delay_seconds=0.01,
        )
        pool = KeyPool(("k1", "k2"), cooldown_seconds=60)
        runtime, client = await self._client(config, handler, pool)
        try:
            async with client:
                resp = await client.post("/v1/chat/completions", json={"model": "k3", "messages": []})
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(seen, [("k1", "0"), ("k2", "0"), ("k1", "1")])
        finally:
            await close_runtime(runtime)

    async def test_payload_too_large_returns_413(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(200, json={})

        config = make_test_config(max_body_bytes=100)
        runtime, client = await self._client(config, handler)
        try:
            async with client:
                resp = await client.post("/v1/chat/completions", content=b"x" * 500)
                self.assertEqual(resp.status_code, 413)
                self.assertEqual(resp.json()["error"]["type"], "gateway_payload_too_large")
                ok = await client.post("/v1/chat/completions", json={"model": "k3"})
                self.assertEqual(ok.status_code, 200)
            self.assertEqual(len(calls), 1)
        finally:
            await close_runtime(runtime)

    async def test_upstream_model_header_and_metrics(self):
        def handler(request):
            body = json.loads(request.content)
            if body.get("stream"):
                return httpx.Response(200, content=b"data: [DONE]\n\n",
                                      headers={"content-type": "text/event-stream"})
            return httpx.Response(200, json={"model": body["model"]})

        config = make_test_config(model_map=(("gpt-4o", "k3"),))
        runtime, client = await self._client(config, handler)
        try:
            async with client:
                resp = await client.post("/v1/chat/completions", json={"model": "gpt-4o", "messages": []})
                self.assertEqual(resp.headers["x-gateway-upstream-model"], "k3")
                stream = await client.post(
                    "/v1/chat/completions",
                    json={"model": "k3.1-pro", "stream": True, "messages": []},
                )
                self.assertEqual(stream.headers["x-gateway-upstream-model"], "k3.1-pro")
                metrics = (await client.get("/metrics")).json()
                self.assertEqual(metrics["model_counts"], {"k3": 1, "k3.1-pro": 1})
        finally:
            await close_runtime(runtime)

    async def test_stream_disconnect_inside_cancelled_anyio_scope_never_leaks_pool_connection(self):
        import anyio

        closed_streams = 0

        class SlowByteStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"data: {\"ok\":1}\n\n"
                await anyio.sleep(10)

            async def aclose(self):
                nonlocal closed_streams
                await anyio.sleep(0)  # checkpoint that would raise under unshielded cancelled scope
                closed_streams += 1

        # Simulate Starlette StreamingResponse cancelling anyio.CancelScope on client disconnect
        for _ in range(5):
            resp = httpx.Response(200, stream=SlowByteStream())
            with anyio.CancelScope() as scope:
                scope.cancel()
                await safe_aclose(resp)
        self.assertEqual(closed_streams, 5)


if __name__ == "__main__":
    unittest.main()
