"""Explicitly authorized, single-call MCP ask adapter; retrieval stays read-only."""

import hashlib
import html
import json
import math
import re
from time import monotonic
from typing import Any
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import httpx

from .config import Settings
from .input_images import input_image_data_url
from .mcp_retrieval import McpRetrieval


class McpAskError(RuntimeError):
    MESSAGES = {
        "invalid_request": "MCP ask requires a nonempty question and an image list",
        "images_unsupported": "MCP ask does not support images",
        "invalid_images": "MCP ask image references or limits are invalid",
        "image_unavailable": "MCP ask input image is unavailable",
        "configuration_invalid": "MCP ask configuration is invalid",
        "tool_unavailable": "MCP ask tool is not available",
        "unsupported_schema": "MCP ask input schema is not supported",
        "timeout": "MCP ask timed out",
        "http_error": "MCP ask rejected",
        "protocol_error": "MCP ask protocol request failed",
        "tool_error": "MCP ask tool failed",
        "invalid_response": "MCP ask returned an invalid response",
    }

    def __init__(self, code: str, *, status_code: int | None = None):
        self.code = code
        self.status_code = status_code
        message = self.MESSAGES[code]
        if status_code is not None:
            message += f" (HTTP {status_code})"
        super().__init__(message)


class McpAsk:
    TOOL = "ask"
    MAX_TOOL_PAGES = 20
    _PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
    _ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z")
    _DATA_URL = re.compile(r"\bdata:[^\s<>\"']+", re.I)
    _URL = re.compile(r"https?://[^\s<>\"']+", re.I)
    _BEARER = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", re.I)
    _KB_TAG = re.compile(r"<kb\b[^<>]*?/\s*>", re.I)
    _KB_ATTR = re.compile(r"\b(doc|chunk_id|kb_id)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", re.I)
    _SCHEMA_METADATA = {"title", "description", "default", "examples"}

    def __init__(self, settings: Settings):
        self.settings = settings

    def ask(self, question: str, *, images: list[dict] | None = None) -> dict:
        if not isinstance(question, str) or not question.strip() or (images is not None and not isinstance(images, list)):
            raise McpAskError("invalid_request")
        if self._DATA_URL.search(question):
            raise McpAskError("invalid_request")
        images = self._image_references(images or [])
        request = self.request_record(question, images)
        if self.settings.rag_mock_mode:
            self._wire_images(images)
            return self._mock(question, request)
        endpoint, token, seconds = self._configuration()
        headers = {"Authorization": "Bearer " + token,
                   "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        started = monotonic()
        deadline = started + seconds
        try:
            # Headers and transport sessions belong to this one invocation only.
            with httpx.Client(trust_env=False, follow_redirects=False) as client:
                initialized = self._rpc(client, endpoint, headers, deadline, {
                    "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                        "protocolVersion": McpRetrieval.PROTOCOL, "capabilities": {},
                        "clientInfo": {"name": "ai-customer-service-runtime", "version": "1.0"},
                    },
                })
                version = initialized.get("protocolVersion")
                if not isinstance(version, str) or version not in self._PROTOCOLS:
                    raise McpAskError("protocol_error")
                headers["MCP-Protocol-Version"] = version
                self._rpc(client, endpoint, headers, deadline, {"jsonrpc": "2.0", "method": "notifications/initialized"})
                request_id, image_limit = self._discover(client, endpoint, headers, deadline)
                arguments = {"question": question}
                if images:
                    if not image_limit:
                        raise McpAskError("images_unsupported")
                    if len(images) > image_limit:
                        raise McpAskError("invalid_images")
                    arguments["images"] = self._wire_images(images)
                # ask creates server state and is non-idempotent: never retry it,
                # and never pass an earlier conversation's session_id.
                result = self._rpc(client, endpoint, headers, deadline, {
                    "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                    "params": {"name": self.TOOL, "arguments": arguments},
                })
            if result.get("isError"):
                raise McpAskError("tool_error")
            payload = McpRetrieval._structured_payload(result)
            answer = payload.get("answer")
            if not isinstance(answer, str) or not answer.strip():
                raise McpAskError("invalid_response")
            references = payload.get("references", [])
            if not isinstance(references, list):
                raise McpAskError("invalid_response")
            answer = self._safe_text(answer)
            documents = self._documents(references)
            citations = self._citations(answer)
            metadata = {
                "tool": self.TOOL, "status": "completed", "duration_ms": round((monotonic() - started) * 1000),
                "protocol_version": version, "evidence_status": "available" if documents else "missing",
                "citation_count": len(citations), "citations": citations,
            }
            for source, target in (("agent_id", "agent_id"), ("session_id", "server_session_id")):
                identity = self._safe_id(payload.get(source))
                if identity:
                    metadata[target] = identity
            return {"answer": answer, "documents": documents, "metadata": metadata, "request": request}
        except McpAskError:
            raise
        except httpx.TimeoutException:
            raise McpAskError("timeout") from None
        except httpx.HTTPStatusError as exc:
            raise McpAskError("http_error", status_code=exc.response.status_code) from None
        except (httpx.RequestError, httpx.InvalidURL, ValueError, TypeError, KeyError, OverflowError):
            raise McpAskError("invalid_response") from None
        except RuntimeError:
            raise McpAskError("invalid_response") from None

    def request_record(self, question, images):
        return {"question": self._safe_text(question), "image_count": len(images), "images": images}

    def _image_references(self, images):
        if len(images) > min(5, self.settings.input_image_max_count):
            raise McpAskError("invalid_images")
        fields = ("trace_id", "message_id", "mime_type", "asset_id", "sha256", "byte_size", "width", "height", "scope")
        references, seen, total = [], set(), 0
        for image in images:
            if not isinstance(image, dict):
                raise McpAskError("invalid_images")
            if (not all(isinstance(image.get(key), str) and image[key] for key in (
                    "trace_id", "message_id", "mime_type", "asset_id", "sha256"))
                    or image["mime_type"] not in {"image/png", "image/jpeg", "image/gif", "image/webp"}
                    or not re.fullmatch(r"[a-f0-9]{64}", image["sha256"])
                    or type(image.get("byte_size")) is not int
                    or not 0 < image["byte_size"] <= min(self.settings.input_image_max_bytes, 10 * 1024 * 1024)):
                raise McpAskError("invalid_images")
            key = (image["trace_id"], image["asset_id"], image["sha256"])
            if key in seen:
                continue
            seen.add(key)
            total += image["byte_size"]
            if total > self.settings.input_images_total_max_bytes:
                raise McpAskError("invalid_images")
            references.append({field: image[field] for field in fields if field in image})
        return references

    def _wire_images(self, images):
        try:
            return [{"data": input_image_data_url(image, self.settings)} for image in images]
        except RuntimeError:
            raise McpAskError("image_unavailable") from None

    def _configuration(self):
        try:
            endpoint, token = self.settings.rag_mcp_url, self.settings.rag_mcp_token
            parsed = urlsplit(endpoint)
            parsed.port
            seconds = self.settings.rag_mcp_ask_timeout_seconds
            valid = (self.settings.rag_backend == "mcp" and parsed.scheme in {"http", "https"}
                     and parsed.hostname and not any((parsed.username, parsed.password, parsed.query, parsed.fragment))
                     and isinstance(token, str) and token and not any(char.isspace() for char in token)
                     and not isinstance(seconds, bool) and math.isfinite(seconds) and 0 < seconds <= 600)
        except (AttributeError, ValueError, TypeError, OverflowError):
            valid = False
        if not valid:
            raise McpAskError("configuration_invalid")
        return endpoint, token, seconds

    @staticmethod
    def _rpc(client, endpoint, headers, deadline, payload):
        try:
            return McpRetrieval._rpc(client, endpoint, headers, deadline, payload)
        except RuntimeError:
            code = "timeout" if monotonic() >= deadline else "protocol_error"
            raise McpAskError(code) from None

    def _discover(self, client, endpoint, headers, deadline):
        cursor, seen = None, set()
        for page in range(self.MAX_TOOL_PAGES):
            request_id = page + 2
            tools = self._rpc(client, endpoint, headers, deadline, {
                "jsonrpc": "2.0", "id": request_id, "method": "tools/list",
                "params": {"cursor": cursor} if cursor is not None else {},
            })
            advertised = tools.get("tools")
            if not isinstance(advertised, list) or not all(isinstance(item, dict) for item in advertised):
                raise McpAskError("invalid_response")
            matches = [item for item in advertised if item.get("name") == self.TOOL]
            if len(matches) > 1:
                raise McpAskError("unsupported_schema")
            if matches:
                image_limit = self._validate_schema(matches[0].get("inputSchema"))
                return request_id + 1, image_limit
            cursor = tools.get("nextCursor")
            if cursor is None:
                raise McpAskError("tool_unavailable")
            if not isinstance(cursor, str) or not cursor or len(cursor) > 4096 or cursor in seen:
                raise McpAskError("protocol_error")
            seen.add(cursor)
        raise McpAskError("tool_unavailable")

    @classmethod
    def _validate_schema(cls, schema):
        def typed(value, kind, extra=()):
            return (isinstance(value, dict) and value.get("type") == kind
                    and not set(value).difference({"type", *extra, *cls._SCHEMA_METADATA}))

        if (not typed(schema, "object", {"properties", "required", "additionalProperties", "$schema"})
                or schema.get("required", []) not in ([], ["question"])
                or not isinstance(schema.get("additionalProperties", True), bool)):
            raise McpAskError("unsupported_schema")
        properties = schema.get("properties")
        if (not isinstance(properties, dict) or set(properties).difference({"question", "session_id", "knowledge_base_ids", "images"})
                or not typed(properties.get("question"), "string")
                or "session_id" in properties and not typed(properties["session_id"], "string")):
            raise McpAskError("unsupported_schema")
        if "knowledge_base_ids" in properties:
            ids = properties["knowledge_base_ids"]
            if not typed(ids, "array", {"items"}) or not typed(ids.get("items"), "string"):
                raise McpAskError("unsupported_schema")
        if "images" not in properties:
            return 0
        images = properties["images"]
        if (not typed(images, "array", {"items", "maxItems"})
                or type(images.get("maxItems")) is not int or not 1 <= images["maxItems"] <= 5):
            raise McpAskError("unsupported_schema")
        item = images.get("items")
        if (not typed(item, "object", {"properties", "required", "additionalProperties"})
                or item.get("required") != ["data"] or item.get("additionalProperties") is not False
                or not isinstance(item.get("properties"), dict) or set(item["properties"]) != {"data"}
                or not typed(item["properties"]["data"], "string")):
            raise McpAskError("unsupported_schema")
        return images["maxItems"]

    def _documents(self, references):
        documents, seen = [], set()
        for row in references:
            if not isinstance(row, dict):
                continue
            identity = next((self._safe_id(row.get(key)) for key in ("document_id", "knowledge_id", "id")
                             if self._safe_id(row.get(key))), None)
            content = row.get("content")
            if not identity or not isinstance(content, str) or not content.strip():
                continue
            content, chunk_id = self._safe_text(content), self._safe_id(row.get("chunk_id"))
            key = (identity, chunk_id, content)
            if key in seen:
                continue
            seen.add(key)
            title = row.get("title") or row.get("knowledge_title")
            title = self._safe_text(title) if isinstance(title, str) else ""
            source = row.get("source")
            source = self._safe_text(source) if isinstance(source, str) else title or identity
            try:
                score = float(row.get("score"))
                if isinstance(row.get("score"), bool) or not math.isfinite(score):
                    score = None
            except (TypeError, ValueError, OverflowError):
                score = None
            documents.append({
                "document_id": identity, "knowledge_id": identity, "chunk_id": chunk_id,
                "knowledge_base_id": self._safe_id(row.get("knowledge_base_id") or row.get("kb_id")),
                "content": content, "title": title, "source": source, "score": score,
                "backend": "weknora_mcp_ask", "status": "retrieved",
            })
        return documents

    def _citations(self, answer):
        citations = []
        for tag in self._KB_TAG.finditer(answer):
            attrs = {match[1].lower(): html.unescape(match[2] if match[2] is not None else match[3])
                     for match in self._KB_ATTR.finditer(tag[0])}
            citation = {}
            title = attrs.get("doc")
            if title:
                citation["title"] = self._safe_text(title)[:500]
            for source, target in (("chunk_id", "chunk_id"), ("kb_id", "knowledge_base_id")):
                identity = self._safe_id(attrs.get(source))
                if identity:
                    citation[target] = identity
            if citation:
                citations.append(citation)
        return citations

    def _safe_id(self, value):
        return value if isinstance(value, str) and self._ID.fullmatch(value) and self._safe_text(value) == value else None

    def _safe_text(self, value):
        value = self._DATA_URL.sub("[image data omitted]", value)
        value = self._URL.sub(self._safe_url, value)
        value = self._BEARER.sub("Bearer [credential omitted]", value)
        token, endpoint = self.settings.rag_mcp_token, self.settings.rag_mcp_url
        if token:
            value = value.replace(token, "[credential omitted]")
        if endpoint:
            value = value.replace(endpoint, "[MCP endpoint omitted]")
        return value

    @staticmethod
    def _safe_url(match):
        original = match[0]
        value = original.rstrip(".,;!?)']}，。；")
        suffix = original[len(value):]
        try:
            parsed = urlsplit(value)
            parsed.port
            sensitive = {"token", "access_token", "api_key", "apikey", "key", "sig", "signature", "auth",
                         "authorization", "credential", "credentials", "expires", "expiry", "expiration",
                         "policy", "awsaccesskeyid", "ossaccesskeyid", "password", "secret", "code"}
            keys = [key.lower() for key, _ in parse_qsl(parsed.query) + parse_qsl(parsed.fragment)]
            signed = any(key in sensitive or key.startswith(("x-amz-", "x-goog-", "x-oss-", "x-ms-")) for key in keys)
            return urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path,
                               "" if signed else parsed.query, "" if signed else parsed.fragment)) + suffix
        except ValueError:
            return "[URL omitted]" + suffix

    def _mock(self, question, request):
        content = "用于本地链路验证的模拟知识：" + request["question"]
        identity = "mock-ask-" + hashlib.sha256(question.encode("utf-8")).hexdigest()[:16]
        return {
            "answer": "本地模拟回答：" + request["question"],
            "documents": [{"document_id": identity, "knowledge_id": identity, "chunk_id": identity + "-chunk",
                           "knowledge_base_id": "mock-ask-kb", "content": content, "title": "本地模拟知识",
                           "source": "mock", "score": 1.0, "backend": "mcp_ask_mock", "status": "mock"}],
            "metadata": {"tool": self.TOOL, "status": "mock", "duration_ms": 0, "protocol_version": "mock",
                         "evidence_status": "available", "citation_count": 0, "citations": []},
            "request": request,
        }
