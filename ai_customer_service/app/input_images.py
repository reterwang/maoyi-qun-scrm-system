"""Validate workbench image inputs and resolve local references only at model submission."""
from __future__ import annotations

import base64
import binascii
from copy import deepcopy
import hashlib
import re
from typing import Any

from .config import Settings
from .message_context import message_ids, message_role
from .retrieval_media import RetrievalMediaStore, image_info


class ChatBodyLimitMiddleware:
    def __init__(self, app, max_bytes: int):
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST" or scope.get("path") != "/api/chat":
            return await self.app(scope, receive, send)
        from starlette.responses import JSONResponse
        headers = dict(scope.get("headers") or [])
        length = headers.get(b"content-length", b"")
        if length.isdigit() and int(length) > self.max_bytes:
            return await JSONResponse({"detail": "chat_request_size_limit"}, status_code=413)(scope, receive, send)
        chunks, size = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > self.max_bytes:
                return await JSONResponse({"detail": "chat_request_size_limit"}, status_code=413)(scope, receive, send)
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        delivered = False

        async def buffered_receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        return await self.app(scope, buffered_receive, send)


_DATA_URL = re.compile(r"data:(image/(?:png|jpeg|gif|webp));base64,([A-Za-z0-9+/]*={0,2})\Z")
_INLINE_IMAGE = re.compile(r"data:image/[^\s,;\"']+(?:;[^\s,\"']+)*,[A-Za-z0-9+/=_-]+", re.I)
IMAGE_ONLY_QUERY = "[用户仅发送图片，未附文字诉求]"


class InputImageError(ValueError):
    def __init__(self, code: str, status_code: int = 422):
        super().__init__(code)
        self.status_code = status_code


def redact_image_data(value: Any) -> Any:
    if isinstance(value, str):
        return _INLINE_IMAGE.sub("[图片字节已省略]", value)
    if isinstance(value, list):
        return [redact_image_data(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_image_data(item) for key, item in value.items()}
    return value


def prepare_input_images(request: dict[str, Any], trace_id: str, settings: Settings) -> dict[str, Any]:
    current = request.get("current_message") or {}
    history = request.get("recent_messages") or []
    messages = [current, *(item for item in history if isinstance(item, dict))]
    if not any("images" in message for message in messages):
        return request
    if request.get("input_format") != "multimodal_v1":
        raise InputImageError("input_images_require_multimodal_v1")
    store = RetrievalMediaStore(settings.input_media_dir)
    result = deepcopy(request)
    current = result["current_message"]
    history = result.get("recent_messages") or []
    counts = {"images": 0, "bytes": 0}
    seen: dict[str, str] = {}
    diagnostics = []
    current_ids = message_ids(current)
    current_attachments = current.get("images") or []
    current_payloads = {image["message_id"].strip(): (image.get("mime_type"), image.get("data_url"))
                        for image in current_attachments if isinstance(image, dict)
                        and isinstance(image.get("message_id"), str)} if isinstance(current_attachments, list) else {}
    identities: dict[str, set[str]] = {}
    for item in history:
        if not isinstance(item, dict) or message_role(item) != "user":
            continue
        attachments = item.get("images") or []
        for image in attachments if isinstance(attachments, list) else []:
            if isinstance(image, dict) and isinstance(image.get("message_id"), str):
                identities.setdefault(image["message_id"].strip(), set()).add(
                    str((image.get("mime_type"), image.get("data_url"))))
    conflicting_ids = {identity for identity, payloads in identities.items() if len(payloads) > 1}

    def convert(message: dict[str, Any], required: bool, history_index: int | None = None):
        images = message.pop("images", [])
        output = []
        if not required and message_role(message) != "user":
            if images:
                diagnostics.append({"scope": "history", "history_index": history_index, "reason": "non_user_attachment"})
            message["images"] = []
            return
        if not isinstance(images, list):
            if required:
                raise InputImageError("input_images_must_be_array")
            diagnostics.append({"scope": "history", "history_index": history_index, "reason": "invalid_images"})
            message["images"] = []
            return
        for image in images:
            try:
                if not isinstance(image, dict) or not isinstance(image.get("message_id"), str) or not image["message_id"].strip():
                    raise InputImageError("input_image_message_id_required")
                message_id = image["message_id"].strip()
                owner_ids = message_ids(message)
                if owner_ids and message_id not in owner_ids:
                    raise InputImageError("input_image_owner_mismatch")
                if not required and message_id in current_ids:
                    conflict = message_id in current_payloads and current_payloads[message_id] != (
                        image.get("mime_type"), image.get("data_url"))
                    diagnostics.append({"scope": "history", "history_index": history_index,
                                        "reason": "current_image_identity_conflict" if conflict else "current_image_identity_priority"})
                    continue
                if not required and message_id in conflicting_ids:
                    raise InputImageError("input_image_identity_conflict")
                source, mime = image.get("data_url"), image.get("mime_type")
                if not isinstance(source, str):
                    raise InputImageError("input_image_data_url_required")
                if len(source) > ((settings.input_image_max_bytes + 2) // 3) * 4 + 100:
                    raise InputImageError("input_image_size_limit", 413)
                match = _DATA_URL.fullmatch(source)
                if match is None or match[1] != mime:
                    raise InputImageError("input_image_format_invalid")
                try:
                    data = base64.b64decode(match[2], validate=True)
                except (ValueError, binascii.Error):
                    raise InputImageError("input_image_base64_invalid") from None
                if not data or len(data) > settings.input_image_max_bytes:
                    raise InputImageError("input_image_size_limit", 413)
                digest = hashlib.sha256(data).hexdigest()
                if message_id in seen:
                    if seen[message_id] != digest:
                        raise InputImageError("input_image_identity_conflict")
                    continue
                if counts["images"] >= settings.input_image_max_count or counts["bytes"] + len(data) > settings.input_images_total_max_bytes:
                    raise InputImageError("input_images_budget_exceeded", 413)
                try:
                    extension, width, height = image_info(data, mime)
                except (ValueError, TypeError):
                    raise InputImageError("input_image_signature_invalid") from None
                asset_id = store.save(trace_id, data, extension)
                reference = {"message_id": message_id, "mime_type": mime, "asset_id": asset_id,
                             "sha256": digest, "byte_size": len(data)}
                if width is not None:
                    reference.update(width=width, height=height)
                output.append(reference)
                counts["images"] += 1
                counts["bytes"] += len(data)
                seen[message_id] = digest
                if required:
                    current_ids.add(message_id)
            except InputImageError as exc:
                if required:
                    raise
                diagnostics.append({"scope": "history", "history_index": history_index, "reason": str(exc)})
        message["images"] = output

    convert(current, True)
    for index in range(len(history) - 1, -1, -1):
        item = history[index]
        if isinstance(item, dict) and "images" in item:
            convert(item, False, index)
    if diagnostics:
        result["input_image_diagnostics"] = diagnostics
    return redact_image_data(result)


def message_content(text: str, images: list[dict[str, Any]], trace_id: str) -> str | list[dict[str, Any]]:
    if not images:
        return text
    parts: list[dict[str, Any]] = [{"type": "text", "text": text or IMAGE_ONLY_QUERY}]
    for image in images:
        parts.append({"type": "image_url", "image_url": {"url": f"/api/traces/{trace_id}/input-media/{image['asset_id']}"},
                      "image_data_omitted": True, "image_reference": {**image, "trace_id": trace_id}})
    return parts


def input_image_data_url(image: dict[str, Any], settings: Settings) -> str:
    store = RetrievalMediaStore(settings.input_media_dir)
    try:
        path = store.path(image["trace_id"], image["asset_id"])
        size = path.stat().st_size
        if size != image["byte_size"] or size > settings.input_image_max_bytes:
            raise ValueError("Invalid local image size")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != image["sha256"]:
            raise ValueError("Image contents changed")
        image_info(data, image["mime_type"])
    except (OSError, ValueError, KeyError, TypeError):
        raise RuntimeError("input_image_unavailable") from None
    return "data:" + image["mime_type"] + ";base64," + base64.b64encode(data).decode()


def wire_model_messages(messages: list[dict[str, Any]], settings: Settings) -> list[dict[str, Any]]:
    result = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            result.append(message)
            continue
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url" and "image_reference" in part:
                parts.append({"type": "image_url", "image_url": {"url": input_image_data_url(part["image_reference"], settings)}})
            else:
                parts.append(part)
        result.append({**message, "content": parts})
    return result


def trace_input_images(payload: dict[str, Any]) -> list[dict[str, Any]]:
    request = (payload.get("trace") or {}).get("request_json") or {}
    if isinstance(request.get("normalized_context"), dict):
        request = request["normalized_context"]
    images = []
    for scope, index, message in [("current", None, request.get("current_message") or {}),
                                  *(("history", index, item) for index, item in enumerate(request.get("recent_messages") or []) if isinstance(item, dict))]:
        for image in message.get("images") or []:
            if isinstance(image, dict) and isinstance(image.get("asset_id"), str) and "data_url" not in image:
                images.append({**image, "scope": scope, "history_index": index,
                               "title": ("本轮图片" if scope == "current" else "历史图片") + " · " + str(image.get("message_id") or "")})
    return images
