"""Compatibility and resource attribution for document-assets.v1 MCP results."""
from copy import deepcopy
import base64
import json
import socket
from time import monotonic
from types import SimpleNamespace

import httpx
import pytest

from app.config import Settings
from app.graph import OnlineReplyGraph
from app.mcp_retrieval import McpRetrieval
from app.model_context import project_reference
from app.retrieval_media import capture_retrieval_images


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a9E0AAAAASUVORK5CYII=")


def payload(identity="doc-001", resource="image-001", url="https://mcp.example.test/assets/image?signature=private"):
    return {"schema_version": "document-assets.v1", "documents": [{
        "knowledge_id": identity, "title": "Synthetic PRD", "content": "Complete verified body 2026-12-02 rule v1.2 0 false.",
        "image": [{"resource_id": resource, "url": url, "caption": "Prototype", "status": "available"}],
        "attachments": [{"resource_id": "file-001", "name": "Fields.xlsx", "url": "https://mcp.example.test/fields?signature=private", "parse_status": "completed"}],
        "evidence": [{"type": "attachment", "resource_id": "file-001", "location": "Fields!A1:D20"}],
    }]}


def config(tmp_path):
    return Settings(_env_file=None, rag_backend="mcp", rag_mock_mode=False, model_mock_mode=True,
                    rag_mcp_url="https://mcp.example.test/mcp/synthetic", rag_mcp_token="synthetic-secret",
                    retrieval_media_dir=tmp_path, langfuse_enabled=False)


@pytest.mark.parametrize("text", [False, True])
def test_new_envelope_preserves_full_body_ids_assets_and_removes_source_urls(tmp_path, text):
    incoming = payload()
    before = deepcopy(incoming)
    result = {"content": [{"type": "text", "text": json.dumps(incoming)}]} if text else {"structuredContent": incoming}
    with capture_retrieval_images(config(tmp_path), "test-assets") as capture:
        documents = McpRetrieval._documents(result)
        assert len(capture.asset_sources) == 2
        assert documents[0]["document_id"] == "doc-001" and documents[0]["chunk_id"] is None
        assert documents[0]["title"] == "Synthetic PRD"
        assert documents[0]["content"] == incoming["documents"][0]["content"]
        assert documents[0]["evidence"][0]["resource_status"] == "resolved"
        assert "signature" not in json.dumps(documents) and "https://" not in json.dumps(documents)
    assert incoming == before


@pytest.mark.parametrize("version,documents", [("document-assets.v2", []), ("document-assets.v1", "invalid")])
def test_invalid_new_envelopes_are_explicit_errors(version, documents):
    with pytest.raises(RuntimeError):
        McpRetrieval._documents({"structuredContent": {"schema_version": version, "documents": documents}})


def test_empty_new_envelope_and_duplicate_document_asset_merge():
    assert McpRetrieval._documents({"structuredContent": {"schema_version": "document-assets.v1", "documents": []}}) == []
    incoming = payload()
    extra = deepcopy(incoming["documents"][0])
    extra["image"] = [{"resource_id": "image-002", "caption": "Other", "status": "missing"}]
    incoming["documents"].append(extra)
    docs = McpRetrieval._documents({"structuredContent": incoming})
    assert len(docs) == 1
    assert {item["resource_id"] for item in docs[0]["image"]} == {"image-001", "image-002"}


@pytest.mark.parametrize("status,mime,data,expected", [
    (200, "image/png", PNG, True),
    (302, "image/png", PNG, False),
    (200, "image/svg+xml", b"<svg/>", False),
    (200, "image/png", b"invalid", False),
])
def test_new_image_fetch_is_local_bounded_and_has_no_mcp_auth(tmp_path, monkeypatch, status, mime, data, expected):
    original = httpx.Client
    requests = []
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.8", 443))])

    def handle(request):
        requests.append(request)
        assert request.method == "GET"
        assert "Authorization" not in request.headers and "Cookie" not in request.headers
        assert request.headers["Host"] == "mcp.example.test"
        assert request.url.host == "203.0.113.8"
        assert request.extensions["sni_hostname"] == "mcp.example.test"
        return httpx.Response(status, content=data, headers={"Content-Type": mime, "Location": "https://untrusted.test/image"})

    monkeypatch.setattr("app.retrieval_media.httpx.Client", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    with capture_retrieval_images(config(tmp_path), "test-assets") as capture:
        docs = McpRetrieval._documents({"structuredContent": payload()})
        McpRetrieval(config(tmp_path)).read_images(docs)
    assert len(requests) == 1
    assert bool(capture.images) is expected
    assert "signature" not in json.dumps(capture.images + capture.diagnostics)
    if expected:
        assert capture.images[0]["resource_id"] == "image-001"
        assert capture.images[0]["document_id"] == "doc-001"
        assert len(list(tmp_path.rglob("*.png"))) == 1
    else:
        assert capture.diagnostics[-1]["reason"] == "image_fetch_failed"


def test_untrusted_private_media_origin_never_connects(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))])
    with capture_retrieval_images(config(tmp_path), "test-assets") as capture:
        McpRetrieval._documents({"structuredContent": payload(url="http://internal.example.test/secret")})
        with pytest.raises(ValueError, match="untrusted"):
            capture._image_target("http://internal.example.test/secret")


def test_same_bytes_different_documents_keep_resource_identity(tmp_path, monkeypatch):
    original = httpx.Client
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.8", 443))])
    monkeypatch.setattr("app.retrieval_media.httpx.Client", lambda **kwargs: original(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=PNG, headers={"Content-Type": "image/png"})), **kwargs))
    incoming = payload()
    incoming["documents"].extend(payload("doc-002")["documents"])
    with capture_retrieval_images(config(tmp_path), "test-assets") as capture:
        docs = McpRetrieval._documents({"structuredContent": incoming})
        McpRetrieval(config(tmp_path)).read_images(docs)
    assert len(capture.images) == 2
    assert {image["document_id"] for image in capture.images} == {"doc-001", "doc-002"}
    assert len({image["asset_id"] for image in capture.images}) == 1


def test_conflicting_urls_are_not_arbitrarily_downloaded(tmp_path):
    with capture_retrieval_images(config(tmp_path), "test-assets") as capture:
        docs = McpRetrieval._documents({"structuredContent": payload()})
        McpRetrieval._documents({"structuredContent": payload(url="https://mcp.example.test/other")})
        McpRetrieval(config(tmp_path)).read_images(docs)
    assert not capture.images
    assert docs[0]["image"][0]["status"] == "conflict"


def test_resource_source_projection_is_minimal_and_does_not_become_factual_content():
    docs = McpRetrieval._documents({"structuredContent": payload()})
    projected, _ = project_reference({"current_question": "Current question", "retrieved_documents": docs})
    doc = projected["retrieved_documents"][0]
    assert doc["content"] == docs[0]["content"]
    assert doc["evidence"] == [{"type": "attachment", "resource_id": "file-001", "location": "Fields!A1:D20"}]
    assert doc["attachments"] == [{"resource_id": "file-001", "name": "Fields.xlsx"}]
    serialized = json.dumps(projected)
    assert "parse_status" not in serialized and "url_status" not in serialized and "signature" not in serialized
    assert "image_url" not in serialized and '"image"' not in serialized


def test_read_document_can_upgrade_legacy_result_to_new_asset_envelope(tmp_path, monkeypatch):
    original = httpx.Client
    calls = []
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.8", 443))])

    def handle(request):
        if request.method == "GET":
            assert "Authorization" not in request.headers
            return httpx.Response(200, content=PNG, headers={"Content-Type": "image/png"})
        message = json.loads(request.content)
        calls.append(message)
        if message["method"] == "notifications/initialized":
            return httpx.Response(202)
        if message["method"] == "initialize":
            result = {"protocolVersion": "2025-03-26"}
        elif message["method"] == "tools/list":
            result = {"tools": [{"name": "read_document", "annotations": {"readOnlyHint": True}}]}
        else:
            assert message["params"]["arguments"]["knowledge_id"] == "doc-001"
            result = {"structuredContent": payload()}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    monkeypatch.setattr("app.mcp_retrieval.httpx.Client", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    doc = {"document_id": "doc-001", "knowledge_id": "doc-001", "content": "Retained original search passage", "backend": "weknora_mcp"}
    with capture_retrieval_images(config(tmp_path), "test-assets") as capture:
        McpRetrieval(config(tmp_path)).read_images([doc])
    assert doc["schema_version"] == "document-assets.v1"
    assert doc["content"] == "Retained original search passage"
    assert len(capture.images) == 1 and capture.images[0]["resource_id"] == "image-001"
    assert doc["attachments"][0]["name"] == "Fields.xlsx"
    assert len(capture.document_reads) == 1


def test_mixed_document_image_reads_share_ten_document_budget(tmp_path, monkeypatch):
    original = httpx.Client
    calls = []
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.8", 443))])

    def handle(request):
        if request.method == "GET":
            return httpx.Response(200, content=PNG, headers={"Content-Type": "image/png"})
        message = json.loads(request.content)
        if message["method"] == "notifications/initialized":
            return httpx.Response(202)
        if message["method"] == "initialize":
            result = {"protocolVersion": "2025-03-26"}
        elif message["method"] == "tools/list":
            result = {"tools": [{"name": "read_document", "annotations": {"readOnlyHint": True}}]}
        else:
            calls.append(message["params"]["arguments"]["knowledge_id"])
            result = {"content": []}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    monkeypatch.setattr("app.mcp_retrieval.httpx.Client", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    with capture_retrieval_images(config(tmp_path), "test-assets") as capture:
        incoming = payload()
        incoming["documents"].extend(payload("doc-002")["documents"])
        docs = McpRetrieval._documents({"structuredContent": incoming})
        docs.extend({"document_id": "legacy-" + str(index), "backend": "weknora_mcp", "content": "legacy"} for index in range(10))
        McpRetrieval(config(tmp_path)).read_images(docs)
    assert len(capture.document_reads) == 10
    assert len(calls) == 8
    assert len(capture.images) == 2
    skipped = [item for item in capture.diagnostics if item.get("reason") == "image_budget_exceeded"]
    assert {item["document_id"] for item in skipped} == {"legacy-8", "legacy-9"}


def test_all_ten_new_asset_documents_are_fetched(tmp_path, monkeypatch):
    original = httpx.Client
    requests = []
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.8", 443))])

    def handle(request):
        requests.append(request)
        return httpx.Response(200, content=PNG, headers={"Content-Type": "image/png"})

    monkeypatch.setattr("app.retrieval_media.httpx.Client", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    incoming = {"schema_version": "document-assets.v1", "documents": [
        payload("doc-" + str(index))["documents"][0] for index in range(10)]}
    with capture_retrieval_images(config(tmp_path), "ten-image-trace") as capture:
        docs = McpRetrieval._documents({"structuredContent": incoming})
        McpRetrieval(config(tmp_path)).read_images(docs)
    assert len(requests) == len(capture.images) == len(capture.document_reads) == 10
    assert all(doc["image"][0]["fetch_status"] == "completed" for doc in docs)
    assert not any(item.get("status") == "skipped" for item in capture.diagnostics)


def test_multiple_queries_merge_resources_without_losing_text(tmp_path):
    runtime = OnlineReplyGraph(config(tmp_path), SimpleNamespace())
    first = McpRetrieval._documents({"structuredContent": payload()})
    second = McpRetrieval._documents({"structuredContent": payload(resource="image-002")})
    runtime.rag.search = lambda query: first if query == "first" else second
    result = runtime._retrieve_documents({"query": "Question", "rewritten_queries": ["first", "second"]})
    assert len(result["retrieved_documents"]) == 1
    assert len(result["retrieved_documents"][0]["image"]) == 2
