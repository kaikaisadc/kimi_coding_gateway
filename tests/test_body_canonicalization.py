import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.config import load_config
from app.request_utils import (
    OPENAI_CHAT_COMPLETION_FIELD_ORDER,
    canonicalize_request_body,
    process_request,
    process_request_body,
)


class BodyCanonicalizationTests(unittest.TestCase):
    def test_chat_completions_fields_follow_openai_sdk_order(self):
        payload = {
            "temperature": 0.2,
            "model": "kimi-for-coding",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
            "custom_extra": {"b": 2, "a": 1},
        }
        raw = json.dumps(payload, indent=2).encode("utf-8")
        out, stream = process_request_body(raw, "")
        self.assertTrue(stream)
        data = json.loads(out)
        self.assertEqual(
            list(data.keys()),
            ["messages", "model", "stream", "temperature", "custom_extra"],
        )
        self.assertEqual(data["custom_extra"], {"b": 2, "a": 1})
        self.assertEqual(
            out,
            b'{"messages":[{"role":"user","content":"hi"}],"model":"kimi-for-coding",'
            b'"stream":true,"temperature":0.2,"custom_extra":{"b":2,"a":1}}',
        )

    def test_chat_completions_keeps_already_ordered_body_byte_identical(self):
        body = (
            b'{"messages":[{"role":"user","content":"hi"}],"model":"kimi-for-coding",'
            b'"reasoning_effort":"high","stream":false}'
        )
        out, _ = process_request_body(body, "")
        self.assertEqual(out, body)

    def test_unicode_is_not_ascii_escaped(self):
        payload = {"messages": [{"role": "user", "content": "你好世界"}], "model": "k3"}
        out, _ = process_request_body(json.dumps(payload, ensure_ascii=True).encode("utf-8"), "")
        self.assertIn("你好世界".encode("utf-8"), out)
        self.assertNotIn(b"\\u", out)

    def test_anthropic_messages_preserves_field_order(self):
        payload = {
            "model": "kimi-for-coding",
            "max_tokens": 1024,
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        }
        raw = json.dumps(payload, indent=4).encode("utf-8")
        out, stream = process_request_body(raw, "high", endpoint_path="messages")
        self.assertTrue(stream)
        self.assertEqual(
            list(json.loads(out).keys()),
            ["model", "max_tokens", "stream", "messages"],
        )
        self.assertEqual(
            out,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        )

    def test_model_map_rewrite_stays_canonical(self):
        body = json.dumps({"model": "gpt-4o", "messages": []}).encode()
        result = process_request(body, "", model_map=(("gpt-4o", "k3"),))
        self.assertEqual(result.upstream_model, "k3")
        self.assertEqual(
            result.body,
            b'{"messages":[],"model":"k3"}',
        )

    def test_non_json_and_non_dict_bodies_are_untouched(self):
        self.assertEqual(process_request(b"\xff\xfe", "").body, b"\xff\xfe")
        self.assertEqual(process_request(b"[1, 2, 3]", "").body, b"[1, 2, 3]")

    def test_unknown_endpoint_compacts_without_reordering(self):
        data = {"b": 1, "a": 2}
        out = canonicalize_request_body(data, "embeddings", fallback=b"raw")
        self.assertEqual(out, b'{"b":1,"a":2}')

    def test_field_order_constant_matches_openai_sdk_prefix(self):
        self.assertEqual(
            OPENAI_CHAT_COMPLETION_FIELD_ORDER[:6],
            (
                "messages",
                "model",
                "audio",
                "frequency_penalty",
                "function_call",
                "functions",
            ),
        )

    def test_default_reasoning_placeholder_is_disabled(self):
        env = {
            "GATEWAY_ASSISTANT_REASONING_PLACEHOLDER": "",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            cfg = load_config()
        self.assertEqual(cfg.assistant_reasoning_placeholder, "")


if __name__ == "__main__":
    unittest.main()
