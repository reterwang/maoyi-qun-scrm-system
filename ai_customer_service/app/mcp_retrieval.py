"""Read-only Streamable HTTP MCP adapter for WeKnora knowledge retrieval."""

import json
import math
from contextlib import contextmanager
from time import monotonic
from typing import Any
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx

from .config import Settings
from .document_assets import merge_document_assets, normalize_document_assets
from .retrieval_media import collect_mcp_images, current_image_capture, relative_image_references


class McpRetrieval:
    TOOL = "search_knowledge"
    PROTOCOL = "2024-11-05"
    MAX_RESPONSE_BYTES = 4 * 1024 * 1024

    def __init__(self, settings: Settings):
        self.settings = settings

    @contextmanager
    def _connection(self, seconds: float, tool_name: str, *, available_tools=None):
        endpoint = self.settings.rag_mcp_url
        parsed = urlsplit(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise RuntimeError("MCP retrieval endpoint configuration is invalid")
        if not self.settings.rag_mcp_token:
            raise RuntimeError("RAG_MCP_TOKEN is not configured")
        if not math.isfinite(seconds) or not 0 < seconds <= 120:
            raise RuntimeError("MCP retrieval timeout configuration is invalid")
        headers = {"Authorization": "Bearer " + self.settings.rag_mcp_token,
                   "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        deadline = monotonic() + seconds
        with httpx.Client(trust_env=False, follow_redirects=False) as client:
            initialized = self._rpc(client, endpoint, headers, deadline, {
                "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": self.PROTOCOL, "capabilities": {},
                    "clientInfo": {"name": "ai-customer-service-runtime", "version": "1.0"},
                },
            })
            version = initialized.get("protocolVersion")
            if version not in {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}:
                raise RuntimeError("MCP server returned an unsupported protocol version")
            headers["MCP-Protocol-Version"] = version
            self._rpc(client, endpoint, headers, deadline, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            tools = self._rpc(client, endpoint, headers, deadline, {
                "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {},
            })
            advertised = tools.get("tools")
            if not isinstance(advertised, list):
                raise RuntimeError("MCP tool discovery returned an invalid response")
            tool = next((item for item in advertised if isinstance(item, dict) and item.get("name") == tool_name), None)
            annotations = (tool or {}).get("annotations") or {}
            if annotations.get("readOnlyHint") is not True or annotations.get("destructiveHint") is True:
                raise RuntimeError("MCP read-only knowledge tool is not available")
            if available_tools is not None:
                available_tools.update(item["name"] for item in advertised if isinstance(item, dict)
                                       and isinstance(item.get("name"), str)
                                       and isinstance(item.get("annotations"), dict)
                                       and item["annotations"].get("readOnlyHint") is True
                                       and item["annotations"].get("destructiveHint") is not True)
            yield client, endpoint, headers, deadline

    def search(self, query: str) -> list[dict[str, Any]]:
        try:
            with self._connection(self.settings.rag_mcp_timeout_seconds, self.TOOL) as (client, endpoint, headers, deadline):
                result = self._rpc(client, endpoint, headers, deadline, {
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                        "name": self.TOOL, "arguments": {
                            "query": query, "mode": self.settings.rag_mcp_mode, "limit": self.settings.rag_mcp_limit,
                        },
                    },
                })
            if result.get("isError"):
                raise RuntimeError("MCP knowledge search failed")
            documents = self._documents(result)
            collect_mcp_images(result)
            return documents
        except httpx.TimeoutException:
            raise RuntimeError("MCP knowledge search timed out") from None
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(f"MCP knowledge search rejected (HTTP {exc.response.status_code})") from None
        except (httpx.RequestError, ValueError, TypeError, KeyError, ElementTree.ParseError):
            raise RuntimeError("MCP knowledge search returned an invalid response") from None

    @staticmethod
    def _structured_payload(result: dict[str, Any]) -> dict[str, Any]:
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        for block in result.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                try:
                    payload = json.loads(block.get("text") or "")
                except (TypeError, ValueError):
                    continue
                if isinstance(payload, dict):
                    return payload
        raise RuntimeError("MCP returned invalid document listing")

    def read_images(self, documents: list[dict[str, Any]]) -> None:
        capture = current_image_capture()
        if capture is None or not documents:
            return
        deadline = monotonic() + self.settings.rag_mcp_image_timeout_seconds
        capture.fetch_document_assets(documents, deadline)
        legacy_documents = [document for document in documents if document.get("schema_version") != "document-assets.v1"]
        if not legacy_documents:
            return
        selected, reference_keys = {}, set()
        for document in legacy_documents:
            identity = document.get("knowledge_id") or document.get("document_id")
            if not isinstance(identity, str) or not identity or document.get("backend") != "weknora_mcp":
                continue
            selected.setdefault(identity, str(document.get("title") or document.get("source") or ""))
            for reference in relative_image_references(str(document.get("content") or "")):
                key = (identity, document.get("chunk_id"), reference["source_path"])
                if key in reference_keys or len(capture.references) >= 24:
                    continue
                reference_keys.add(key)
                capture.references.append({**reference, "parent_document_id": identity,
                                           "parent_chunk_id": document.get("chunk_id"),
                                           "knowledge_base_id": document.get("knowledge_base_id") or "",
                                           "status": "pending", "asset_ids": []})
        if not selected:
            return
        available_tools = set()
        remaining = deadline - monotonic()
        if remaining <= 0:
            capture.diagnostics.append({"status": "skipped", "reason": "image_budget_exceeded"})
            return
        try:
            with self._connection(remaining, "read_document", available_tools=available_tools) as (client, endpoint, headers, connection_deadline):
                deadline = min(deadline, connection_deadline)
                request_id = 2
                reads = {}

                def call(name, arguments):
                    nonlocal request_id
                    request_id += 1
                    result = self._rpc(client, endpoint, headers, min(deadline, monotonic() + 10), {
                        "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    }, max_bytes=self.settings.rag_mcp_image_response_mb * 1024 * 1024)
                    if result.get("isError"):
                        text = "\n".join(str(block.get("text") or "") for block in result.get("content") or []
                                         if isinstance(block, dict) and block.get("type") == "text").lower()
                        reason = "document_not_found" if "not found" in text else "image_tool_failed"
                        raise RuntimeError(reason)
                    return result

                def read(identity, title):
                    if identity in reads:
                        return reads[identity]
                    existing = [image["asset_id"] for image in capture.images if image.get("document_id") == identity]
                    if existing:
                        reads[identity] = ("resolved", existing)
                        return reads[identity]
                    if (identity not in capture.document_reads and len(capture.document_reads) >= capture.MAX_DOCUMENTS
                            or len(capture.images) >= capture.MAX_IMAGES or monotonic() >= deadline):
                        capture.diagnostics.append({"document_id": identity, "status": "skipped",
                                                    "reason": "image_timeout" if monotonic() >= deadline else "image_budget_exceeded"})
                        reads[identity] = ("budget_exceeded", [])
                        return reads[identity]
                    capture.document_reads.add(identity)
                    reads[identity] = ("read_failed", [])
                    try:
                        result = call("read_document", {"knowledge_id": identity, "include_images": True,
                                                        "image_page": 1, "limit": 1})
                        try:
                            payload = self._structured_payload(result)
                        except RuntimeError:
                            payload = {}
                        related_documents = [document for document in documents if document.get("document_id") == identity]
                        if payload.get("schema_version") == "document-assets.v1":
                            rows = payload.get("documents")
                            if not isinstance(rows, list):
                                raise RuntimeError("MCP returned invalid document assets")
                            for row in rows:
                                if isinstance(row, dict) and row.get("knowledge_id") == identity:
                                    asset_fields, sources = normalize_document_assets(row)
                                    capture.register_document_assets(identity, sources, asset_fields)
                                    if not related_documents:
                                        related_documents.append({"document_id": identity, "schema_version": "document-assets.v1",
                                                                  "title": row.get("title") or title, **asset_fields})
                                    for document in related_documents:
                                        document["schema_version"] = "document-assets.v1"
                                        merge_document_assets(document, asset_fields)
                            capture.fetch_document_assets(related_documents, deadline)
                        collect_mcp_images(result, identity, title, limit=3)
                        assets = [image["asset_id"] for image in capture.images if image.get("document_id") == identity]
                        reads[identity] = ("resolved" if assets else "no_images", assets)
                        capture.diagnostics.append({"document_id": identity, "status": "completed", "image_count": len(assets)})
                    except Exception as exc:
                        reason = "image_timeout" if isinstance(exc, httpx.TimeoutException) else (
                            str(exc) if str(exc) in {"document_not_found", "image_tool_failed"} else "image_read_failed")
                        capture.diagnostics.append({"document_id": identity, "status": "failed", "reason": reason,
                                                    "error_type": type(exc).__name__})
                    return reads[identity]

                listings = {}
                for reference in capture.references:
                    knowledge_base = reference["knowledge_base_id"]
                    if not knowledge_base:
                        reference["status"] = "missing_knowledge_base"
                        continue
                    if "list_documents" not in available_tools:
                        reference["status"] = "listing_unavailable"
                        continue
                    if knowledge_base not in listings:
                        rows, complete = [], False
                        try:
                            for page in range(1, 6):
                                payload = self._structured_payload(call("list_documents", {
                                    "knowledge_base_id": knowledge_base, "page": page, "page_size": 100,
                                }))
                                batch, total = payload.get("documents"), payload.get("total")
                                if not isinstance(batch, list) or not isinstance(total, int) or isinstance(total, bool) or total < 0:
                                    raise RuntimeError("MCP returned invalid document listing")
                                if payload.get("knowledge_base_id") not in (None, knowledge_base):
                                    raise RuntimeError("MCP returned a different knowledge base")
                                if not all(isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"] for item in batch):
                                    raise RuntimeError("MCP returned invalid document identity")
                                rows.extend(batch)
                                if len({item["id"] for item in rows}) == total and len(rows) == total:
                                    complete = True
                                    break
                                if not batch or len(rows) > total:
                                    break
                        except Exception as exc:
                            capture.diagnostics.append({"knowledge_base_id": knowledge_base, "status": "listing_failed", "error_type": type(exc).__name__})
                        listings[knowledge_base] = rows if complete else None
                    rows = listings[knowledge_base]
                    if rows is None:
                        reference["status"] = "listing_incomplete"
                        continue
                    candidates = {row["id"] for row in rows if row.get("file_name") == reference["filename"]}
                    reference["status"] = "missing" if not candidates else "ambiguous" if len(candidates) > 1 else "matched"
                    if len(candidates) == 1:
                        reference["image_document_id"] = next(iter(candidates))

                referenced = {}
                for reference in capture.references:
                    if reference["status"] == "matched":
                        referenced.setdefault(reference["image_document_id"], reference["filename"])
                direct = [identity for identity in selected if selected[identity].lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp"))]
                order = list(dict.fromkeys([*referenced, *direct, *selected]))
                for identity in order:
                    read(identity, referenced.get(identity) or selected.get(identity) or "")
                for reference in capture.references:
                    if reference["status"] == "matched":
                        reference["status"], reference["asset_ids"] = read(reference["image_document_id"], reference["filename"])
        except Exception as exc:
            capture.diagnostics.append({"status": "failed", "error_type": type(exc).__name__})
        for reference in capture.references:
            if reference["status"] in {"pending", "matched"}:
                reference["status"] = "read_failed"

    @classmethod
    def _rpc(cls, client, endpoint, headers, deadline, payload, *, max_bytes=None) -> dict[str, Any]:
        max_bytes = cls.MAX_RESPONSE_BYTES if max_bytes is None else max_bytes
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise RuntimeError("MCP knowledge search timed out")
        with client.stream(
            "POST", endpoint, headers=headers, json=payload,
            timeout=httpx.Timeout(remaining, connect=min(remaining, 5)),
        ) as response:
            response.raise_for_status()
            session = response.headers.get("Mcp-Session-Id")
            if session:
                headers["Mcp-Session-Id"] = session
            if "id" not in payload:
                return {}
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type == "text/event-stream":
                reply = cls._sse_response(response, payload["id"], deadline, max_bytes=max_bytes)
            elif content_type == "application/json":
                chunks, size = [], 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > max_bytes or monotonic() > deadline:
                        raise RuntimeError("MCP response exceeded retrieval limits")
                    chunks.append(chunk)
                reply = json.loads(b"".join(chunks))
            else:
                raise RuntimeError("MCP server returned an unsupported response type")
            if not isinstance(reply, dict) or reply.get("jsonrpc") != "2.0" or reply.get("id") != payload["id"]:
                raise RuntimeError("MCP server returned an invalid response identity")
            if "error" in reply or not isinstance(reply.get("result"), dict):
                raise RuntimeError("MCP protocol request failed")
            return reply["result"]

    @classmethod
    def _sse_response(cls, response, request_id, deadline, *, max_bytes=None):
        max_bytes = cls.MAX_RESPONSE_BYTES if max_bytes is None else max_bytes
        data, size = [], 0
        for line in response.iter_lines():
            size += len(line.encode("utf-8")) + 1
            if size > max_bytes or monotonic() > deadline:
                raise RuntimeError("MCP event stream exceeded retrieval limits")
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
            elif not line and data:
                item = json.loads("\n".join(data))
                data = []
                if isinstance(item, dict) and item.get("id") == request_id:
                    return item
        if data:
            item = json.loads("\n".join(data))
            if isinstance(item, dict) and item.get("id") == request_id:
                return item
        raise RuntimeError("MCP event stream ended without a retrieval response")

    @classmethod
    def _documents(cls, result: dict[str, Any]) -> list[dict[str, Any]]:
        structured = result.get("structuredContent")
        if structured is None:
            for block in result.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text")
                    if isinstance(text, str) and text.lstrip().startswith("{"):
                        structured = cls._structured_payload(result)
                        break
        version = None
        if structured is not None:
            if not isinstance(structured, dict):
                raise RuntimeError("MCP search returned invalid structured knowledge")
            version = structured.get("schema_version")
            if version not in (None, "document-assets.v1"):
                raise RuntimeError("MCP search returned an unsupported document schema")
            rows = structured.get("documents" if version else "results")
            if not isinstance(rows, list):
                raise RuntimeError("MCP search returned invalid structured knowledge")
        else:
            rows = []
            content = result.get("content")
            if not isinstance(content, list):
                raise RuntimeError("MCP search returned no knowledge content")
            found = False
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "text":
                    continue
                text = block.get("text", "")
                if not isinstance(text, str) or "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
                    raise RuntimeError("MCP search returned invalid text knowledge")
                root = ElementTree.fromstring(text)
                if root.tag != "search_results":
                    raise RuntimeError("MCP search returned an unexpected text format")
                found = True
                for chunk in root.findall("chunk"):
                    body = chunk.find("content")
                    rows.append({**chunk.attrib, "content": "".join(body.itertext()) if body is not None else ""})
            if not found:
                raise RuntimeError("MCP search returned no recognized knowledge content")
        documents = []
        seen = {}
        for row in rows:
            if not isinstance(row, dict):
                raise RuntimeError("MCP search returned an invalid knowledge row")
            document_id, chunk_id, content = row.get("knowledge_id"), row.get("chunk_id"), row.get("content")
            if not isinstance(document_id, str) or not document_id or not isinstance(content, str) or not content.strip():
                raise RuntimeError("MCP search returned knowledge without an identity or content")
            if chunk_id is not None and (not isinstance(chunk_id, str) or not chunk_id.strip()):
                chunk_id = None
            key = (document_id, chunk_id, content)
            asset_fields = {}
            if version:
                asset_fields, sources = normalize_document_assets(row)
                capture = current_image_capture()
                if capture is not None:
                    capture.register_document_assets(document_id, sources, asset_fields)
            if key in seen:
                if version:
                    merge_document_assets(seen[key], asset_fields)
                continue
            try:
                score = float(row.get("score"))
                if not math.isfinite(score):
                    score = None
            except (ValueError, TypeError):
                score = None
            title = row.get("title") if version else row.get("knowledge_title")
            title = title if isinstance(title, str) else ""
            document = {
                "document_id": document_id, "knowledge_id": document_id, "chunk_id": chunk_id,
                "knowledge_base_id": row.get("knowledge_base_id"),
                "content": content, "score": score, "source": title or document_id,
                "title": title, "backend": "weknora_mcp",
                "version": row.get("version"), "status": "retrieved",
            }
            if version:
                document.update(schema_version=version, **asset_fields)
            seen[key] = document
            documents.append(document)
        return documents
