from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Mapping

logger = logging.getLogger("kimi_gateway.debug")

SENSITIVE_HEADER_NAMES = frozenset(
    {
        "authorization",
        "x-api-key",
        "api-key",
        "proxy-authorization",
        "cookie",
        "set-cookie",
    }
)


def redact_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    if not headers:
        return {}
    redacted: dict[str, str] = {}
    for key, value in headers.items():
        lower_key = key.lower()
        if (
            lower_key in SENSITIVE_HEADER_NAMES
            or lower_key.endswith("-api-key")
            or lower_key.endswith("-token")
        ):
            redacted[key] = "***REDACTED***"
        else:
            redacted[key] = value
    return redacted


def parse_json_payload(body: bytes, max_bytes: int | None = None):
    if not body:
        return None
    if max_bytes is not None and len(body) > max_bytes:
        return {
            "_truncated": True,
            "_captured_bytes": max_bytes,
            "_total_bytes": len(body),
            "_preview": body[:max_bytes].decode("utf-8", errors="replace"),
        }
    try:
        return json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return {
            "_parse_error": str(exc),
            "_raw": body.decode("utf-8", errors="replace"),
        }


def parse_stream_json_events(
    raw_stream: bytes,
    *,
    truncated: bool = False,
    total_bytes: int | None = None,
):
    stream_slice = raw_stream
    if truncated and stream_slice and not stream_slice.endswith(b"\n"):
        last_newline = stream_slice.rfind(b"\n")
        stream_slice = stream_slice[: last_newline + 1] if last_newline != -1 else b""
    text = stream_slice.decode("utf-8", errors="replace")
    events = []
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            events.append(json.loads(payload))
        except json.JSONDecodeError as exc:
            events.append({"_parse_error": str(exc), "_raw": payload})
    if truncated:
        events.append(
            {
                "_truncated": True,
                "_captured_bytes": len(raw_stream),
                "_total_bytes": total_bytes if total_bytes is not None else len(raw_stream),
            }
        )
    return events


def _rotate_file_if_needed(
    path: str,
    incoming_bytes: int,
    max_file_bytes: int,
    backup_count: int,
):
    if max_file_bytes <= 0 or not os.path.exists(path):
        return
    current_size = os.path.getsize(path)
    if current_size <= 0 or current_size + incoming_bytes <= max_file_bytes:
        return
    if backup_count <= 0:
        os.remove(path)
        return
    oldest = f"{path}.{backup_count}"
    if os.path.exists(oldest):
        os.remove(oldest)
    for idx in range(backup_count - 1, 0, -1):
        src = f"{path}.{idx}"
        if os.path.exists(src):
            os.replace(src, f"{path}.{idx + 1}")
    os.replace(path, f"{path}.1")


def append_debug_record_sync(
    path: str,
    record: dict,
    max_file_bytes: int = 0,
    backup_count: int = 3,
):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    encoded = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    _rotate_file_if_needed(path, len(encoded), max_file_bytes, backup_count)
    with open(path, "ab") as file_obj:
        file_obj.write(encoded)


class DebugWriter:
    def __init__(
        self,
        enabled: bool,
        path: str,
        max_file_bytes: int = 0,
        backup_count: int = 3,
    ):
        self._enabled = enabled
        self._path = path
        self._max_file_bytes = max_file_bytes
        self._backup_count = backup_count
        self._lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def append(self, record: dict):
        if not self._enabled:
            return
        async with self._lock:
            try:
                await asyncio.to_thread(
                    append_debug_record_sync,
                    self._path,
                    record,
                    self._max_file_bytes,
                    self._backup_count,
                )
            except OSError as exc:
                logger.warning("Failed to append debug record to %s: %s", self._path, exc)
