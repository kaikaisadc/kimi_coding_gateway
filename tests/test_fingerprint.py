from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import replace
from unittest import mock

import httpx

from app import fingerprint
from app.config import GatewayConfig, load_config
from app.fingerprint import (
    PROFILE_CLAUDE_CODE_APIKEY,
    PROFILE_KIMI_CLI_OAUTH,
    normalize_profile_name,
)
from app.request_utils import build_upstream_request, process_request_body


def make_config(**overrides) -> GatewayConfig:
    base = GatewayConfig(
        kimi_base_url="https://api.kimi.com/coding/v1",
        kimi_api_key="sk-test",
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


class FingerprintHeaderTests(unittest.TestCase):
    def setUp(self):
        self.client = httpx.AsyncClient()

    def tearDown(self):
        self.client = None

    def test_openai_endpoint_uses_bearer_only(self):
        req = build_upstream_request(
            self.client,
            make_config(),
            "POST",
            "https://example.com/v1/chat/completions",
            b"{}",
            endpoint_path="chat/completions",
        )
        self.assertEqual(req.headers["authorization"], "Bearer sk-test")
        self.assertNotIn("x-api-key", req.headers)
        self.assertEqual(req.headers["user-agent"], "KimiCLI/1.52.0")
        self.assertEqual(req.headers["x-stainless-lang"], "python")
        self.assertEqual(req.headers["x-stainless-async"], "async:asyncio")
        self.assertEqual(req.headers["x-stainless-retry-count"], "0")
        self.assertEqual(req.headers["x-stainless-read-timeout"], "600")
        self.assertNotIn("x-stainless-timeout", req.headers)

    def test_openai_header_order_matches_sdk(self):
        req = build_upstream_request(
            self.client,
            make_config(),
            "POST",
            "https://example.com/v1/chat/completions",
            b"{}",
            endpoint_path="chat/completions",
            incoming_headers={"accept": "text/event-stream"},
        )
        self.assertEqual(
            [key.lower() for key in req.headers.keys()],
            [
                "host",
                "accept-encoding",
                "connection",
                "accept",
                "content-type",
                "user-agent",
                "x-stainless-lang",
                "x-stainless-package-version",
                "x-stainless-os",
                "x-stainless-arch",
                "x-stainless-runtime",
                "x-stainless-runtime-version",
                "authorization",
                "x-stainless-async",
                "x-stainless-retry-count",
                "x-stainless-read-timeout",
                "content-length",
            ],
        )

    def test_openai_get_without_body_sends_no_content_type(self):
        req = build_upstream_request(
            self.client,
            make_config(),
            "GET",
            "https://example.com/v1/models",
            b"",
            endpoint_path="models",
        )
        keys = [key.lower() for key in req.headers.keys()]
        self.assertNotIn("content-type", keys)
        self.assertEqual(keys[3:6], ["accept", "user-agent", "x-stainless-lang"])

    def test_multipart_content_type_is_preserved(self):
        req = build_upstream_request(
            self.client,
            make_config(),
            "POST",
            "https://example.com/v1/files",
            b"--abc--",
            endpoint_path="files",
            incoming_headers={"content-type": "multipart/form-data; boundary=abc"},
        )
        self.assertEqual(
            req.headers["content-type"],
            "multipart/form-data; boundary=abc",
        )

    def test_claude_code_header_order_matches_sdk(self):
        req = build_upstream_request(
            self.client,
            make_config(client_profile=PROFILE_CLAUDE_CODE_APIKEY),
            "POST",
            "https://example.com/v1/messages",
            b"{}",
            endpoint_path="messages",
            incoming_headers={"anthropic-beta": "prompt-caching-2024-07-31"},
        )
        self.assertEqual(
            [key.lower() for key in req.headers.keys()],
            [
                "host",
                "accept-encoding",
                "connection",
                "accept",
                "user-agent",
                "x-stainless-retry-count",
                "x-stainless-timeout",
                "x-stainless-lang",
                "x-stainless-package-version",
                "x-stainless-os",
                "x-stainless-arch",
                "x-stainless-runtime",
                "x-stainless-runtime-version",
                "anthropic-version",
                "x-api-key",
                "x-app",
                "anthropic-beta",
                "content-type",
                "content-length",
            ],
        )

    def test_python_platform_and_arch_follow_sdk_mapping(self):
        with (
            mock.patch.object(fingerprint.platform, "system", return_value="Linux"),
            mock.patch.object(
                fingerprint.platform,
                "platform",
                return_value="Linux-6.1.23-android13-8-aarch64-with-libc",
            ),
            mock.patch.object(fingerprint.platform, "machine", return_value="aarch64"),
        ):
            self.assertEqual(fingerprint._python_platform(), "Android")
            self.assertEqual(fingerprint._python_architecture(), "arm64")
        with (
            mock.patch.object(fingerprint.platform, "system", return_value="Darwin"),
            mock.patch.object(fingerprint.platform, "platform", return_value="Darwin-24.0.0-arm64"),
            mock.patch.object(fingerprint.platform, "machine", return_value="x86_64"),
        ):
            self.assertEqual(fingerprint._python_platform(), "MacOS")
            self.assertEqual(fingerprint._python_architecture(), "x64")

    def test_anthropic_endpoint_uses_x_api_key_only(self):
        req = build_upstream_request(
            self.client,
            make_config(),
            "POST",
            "https://example.com/v1/messages",
            b"{}",
            endpoint_path="messages",
        )
        self.assertNotIn("authorization", req.headers)
        self.assertEqual(req.headers["x-api-key"], "sk-test")
        self.assertEqual(req.headers["anthropic-version"], "2023-06-01")

    def test_claude_code_profile_headers(self):
        req = build_upstream_request(
            self.client,
            make_config(client_profile=PROFILE_CLAUDE_CODE_APIKEY),
            "POST",
            "https://example.com/v1/messages",
            b"{}",
            endpoint_path="messages",
        )
        self.assertEqual(req.headers["user-agent"], "claude-cli/2.1.357 (external, cli)")
        self.assertEqual(req.headers["x-app"], "cli")
        self.assertEqual(req.headers["x-stainless-lang"], "js")
        self.assertEqual(req.headers["x-api-key"], "sk-test")
        self.assertNotIn("authorization", req.headers)

    def test_oauth_profile_adds_stable_device_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = make_config(
                client_profile=PROFILE_KIMI_CLI_OAUTH,
                device_id_file=f"{tmp}/device_id",
                device_name="test-host",
                device_model="test-model",
                os_version="Linux 6.0",
            )
            first = build_upstream_request(
                self.client,
                config,
                "POST",
                "https://example.com/v1/chat/completions",
                b"{}",
                endpoint_path="chat/completions",
            )
            second = build_upstream_request(
                self.client,
                config,
                "POST",
                "https://example.com/v1/chat/completions",
                b"{}",
                endpoint_path="chat/completions",
            )
        self.assertEqual(first.headers["x-msh-platform"], "kimi_cli")
        self.assertEqual(first.headers["x-msh-version"], "1.52.0")
        self.assertEqual(first.headers["x-msh-device-name"], "test-host")
        self.assertEqual(first.headers["x-msh-device-model"], "test-model")
        self.assertEqual(first.headers["x-msh-os-version"], "Linux 6.0")
        self.assertEqual(first.headers["x-msh-device-id"], second.headers["x-msh-device-id"])
        self.assertTrue(first.headers["x-msh-device-id"])

    def test_plain_dict_incoming_headers_are_matched_case_insensitively(self):
        req = build_upstream_request(
            self.client,
            make_config(),
            "POST",
            "https://example.com/v1/messages",
            b"{}",
            endpoint_path="messages",
            incoming_headers={
                "Content-Type": "multipart/form-data; boundary=abc",
                "Anthropic-Version": "2025-01-01",
                "Anthropic-Beta": "prompt-caching-2024-07-31",
            },
        )
        self.assertEqual(
            req.headers["content-type"], "multipart/form-data; boundary=abc"
        )
        self.assertEqual(req.headers["anthropic-version"], "2025-01-01")
        self.assertEqual(
            req.headers["anthropic-beta"], "prompt-caching-2024-07-31"
        )

    def test_retry_count_header_is_set_for_both_profiles_and_clamped(self):
        openai_req = build_upstream_request(
            self.client,
            make_config(),
            "POST",
            "https://example.com/v1/chat/completions",
            b"{}",
            endpoint_path="chat/completions",
            retry_count=2,
        )
        self.assertEqual(openai_req.headers["x-stainless-retry-count"], "2")

        claude_req = build_upstream_request(
            self.client,
            make_config(client_profile=PROFILE_CLAUDE_CODE_APIKEY),
            "POST",
            "https://example.com/v1/messages",
            b"{}",
            endpoint_path="messages",
            retry_count=3,
        )
        self.assertEqual(claude_req.headers["x-stainless-retry-count"], "3")

        clamped_req = build_upstream_request(
            self.client,
            make_config(),
            "POST",
            "https://example.com/v1/chat/completions",
            b"{}",
            endpoint_path="chat/completions",
            retry_count=-1,
        )
        self.assertEqual(clamped_req.headers["x-stainless-retry-count"], "0")

    def test_unknown_profile_rejected(self):
        with self.assertRaises(ValueError):
            normalize_profile_name("not-a-profile")

    def test_load_config_accepts_profile(self):
        with mock.patch.dict(os.environ, {"GATEWAY_CLIENT_PROFILE": "kimi-cli-apikey"}, clear=False):
            config = load_config()
        self.assertEqual(config.client_profile, "kimi-cli-apikey")

    def test_load_config_rejects_unknown_profile(self):
        with mock.patch.dict(os.environ, {"GATEWAY_CLIENT_PROFILE": "unknown"}, clear=False):
            with self.assertRaises(ValueError):
                load_config()

    def test_placeholder_can_be_disabled(self):
        payload = {
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello"},
            ]
        }
        out, _ = process_request_body(
            json.dumps(payload).encode("utf-8"),
            "high",
            assistant_reasoning_placeholder="",
        )
        data = json.loads(out)
        self.assertNotIn("reasoning_content", data["messages"][1])
        self.assertEqual(data["reasoning_effort"], "high")

    def test_placeholder_custom_value(self):
        payload = {"messages": [{"role": "assistant", "content": "hello"}]}
        out, _ = process_request_body(
            json.dumps(payload).encode("utf-8"),
            "",
            assistant_reasoning_placeholder=" ",
        )
        data = json.loads(out)
        self.assertEqual(data["messages"][0]["reasoning_content"], " ")


if __name__ == "__main__":
    unittest.main()
