from __future__ import annotations

import json
from collections.abc import Mapping

import httpx
from starlette.responses import JSONResponse, Response, StreamingResponse

from app.debug_utils import parse_json_payload
from app.errors import GatewayError
from app.fingerprint import is_anthropic_messages_endpoint

REQUEST_ID_HEADER = "X-Gateway-Request-Id"
UPSTREAM_MODEL_HEADER = "X-Gateway-Upstream-Model"
HOP_BY_HOP_HEADERS = {
    "connection",
    "content-encoding",
    "content-length",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


def build_error_payload(
    error: GatewayError,
    request_id: str,
    *,
    endpoint_path: str = "",
) -> dict:
    if is_anthropic_messages_endpoint(endpoint_path):
        return {
            "type": "error",
            "error": {
                "type": error.error_type,
                "message": error.message,
            },
            "request_id": request_id,
        }
    return {
        "error": {
            "message": error.message,
            "type": error.error_type,
            "request_id": request_id,
        }
    }


def build_json_error_response(
    error: GatewayError,
    request_id: str,
    *,
    endpoint_path: str = "",
    extra_headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    headers = dict(extra_headers) if extra_headers else {}
    headers[REQUEST_ID_HEADER] = request_id
    return JSONResponse(
        content=build_error_payload(error, request_id, endpoint_path=endpoint_path),
        status_code=error.status_code,
        headers=headers,
    )


def build_stream_error_events(
    error: GatewayError,
    request_id: str,
    *,
    endpoint_path: str = "",
) -> tuple[bytes, ...]:
    payload = build_error_payload(error, request_id, endpoint_path=endpoint_path)
    encoded = json.dumps(payload, ensure_ascii=False)
    if is_anthropic_messages_endpoint(endpoint_path):
        return (f"event: error\ndata: {encoded}\n\n".encode(),)
    return (
        f"data: {encoded}\n\n".encode(),
        b"data: [DONE]\n\n",
    )


def build_stream_error_response(
    error: GatewayError,
    request_id: str,
    *,
    endpoint_path: str = "",
):
    events = build_stream_error_events(error, request_id, endpoint_path=endpoint_path)

    async def event_stream():
        for chunk in events:
            yield chunk

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        status_code=error.status_code,
        headers={REQUEST_ID_HEADER: request_id},
    )


def _is_json_object_body(content: bytes) -> bool:
    if not content:
        return False
    try:
        return isinstance(json.loads(content), dict)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return False


def _ensure_json_content_type(headers: dict[str, str]) -> dict[str, str]:
    existing_key = next((key for key in headers if key.lower() == "content-type"), None)
    if existing_key is not None:
        if "json" in headers[existing_key].lower():
            return headers
        headers.pop(existing_key)
    headers["content-type"] = "application/json"
    return headers


def build_upstream_error_response(
    response: httpx.Response,
    content: bytes,
    error: GatewayError,
    debug_context: dict,
    *,
    endpoint_path: str = "",
) -> Response:
    """将首包前的上游非 2xx 错误以标准 JSON 返回，便于 OpenAI / Anthropic SDK 解析与重试。"""
    if _is_json_object_body(content):
        headers = apply_gateway_headers(
            _ensure_json_content_type(filter_response_headers(response.headers)),
            debug_context,
        )
        return Response(content=content, status_code=response.status_code, headers=headers)
    extra_headers: dict[str, str] = {}
    retry_after = response.headers.get("retry-after")
    if retry_after:
        extra_headers["retry-after"] = retry_after
    upstream_model = debug_context.get("upstream_model")
    if upstream_model:
        extra_headers[UPSTREAM_MODEL_HEADER] = upstream_model
    return build_json_error_response(
        error,
        debug_context["request_id"],
        endpoint_path=endpoint_path,
        extra_headers=extra_headers,
    )


def build_upstream_status_error(status_code: int, response_body: bytes) -> GatewayError:
    details = parse_json_payload(response_body)
    message = f"Upstream returned status {status_code}"
    if isinstance(details, dict) and "error" in details:
        message = f"{message}: {details['error']}"
    return GatewayError(status_code, "upstream_status_error", message)


def filter_response_headers(headers: httpx.Headers) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in headers.items():
        if key.lower() in HOP_BY_HOP_HEADERS:
            continue
        result[key] = value
    return result


def apply_gateway_headers(headers: dict[str, str], debug_context: dict) -> dict[str, str]:
    """附加网关自有响应头：请求 ID 与实际调用的上游模型。"""
    headers[REQUEST_ID_HEADER] = debug_context["request_id"]
    upstream_model = debug_context.get("upstream_model")
    if upstream_model:
        headers[UPSTREAM_MODEL_HEADER] = upstream_model
    return headers
