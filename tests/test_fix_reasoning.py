import json
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.request_utils import process_request_body


class ReasoningInjectionTests(unittest.TestCase):
    def test_no_reasoning_content_injection_by_default(self):
        payload = {
            "model": "kimi-for-coding",
            "messages": [
                {"role": "user", "content": "Start"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_123",
                            "type": "function",
                            "function": {"name": "test", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_123", "content": "Done"},
            ],
        }
        body_bytes = json.dumps(payload).encode("utf-8")
        new_body, stream = process_request_body(body_bytes, "high")
        self.assertFalse(stream)
        new_data = json.loads(new_body)
        self.assertEqual(new_data["reasoning_effort"], "high")
        self.assertNotIn("reasoning_content", new_data["messages"][1])

    def test_opt_in_placeholder_injects_missing_reasoning(self):
        payload = {
            "model": "kimi-for-coding",
            "messages": [
                {"role": "user", "content": "Start"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_123",
                            "type": "function",
                            "function": {"name": "test", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_123", "content": "Done"},
            ],
        }
        body_bytes = json.dumps(payload).encode("utf-8")
        new_body, _ = process_request_body(
            body_bytes,
            "high",
            assistant_reasoning_placeholder=" ",
        )
        new_data = json.loads(new_body)
        self.assertEqual(new_data["messages"][1]["reasoning_content"], " ")

    def test_preserve_existing_reasoning_and_skip_when_effort_empty(self):
        payload = {
            "messages": [
                {"role": "assistant", "content": "Hello", "reasoning_content": "already set"},
            ]
        }
        raw = json.dumps(payload).encode("utf-8")
        new_body, stream = process_request_body(
            raw,
            "",
            assistant_reasoning_placeholder=" ",
        )
        self.assertFalse(stream)
        new_data = json.loads(new_body)
        self.assertNotIn("reasoning_effort", new_data)
        self.assertEqual(new_data["messages"][0]["reasoning_content"], "already set")


if __name__ == "__main__":
    unittest.main()
