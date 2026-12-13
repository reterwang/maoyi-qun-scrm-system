"""Read-only MCP image capture, local storage, and Trace-only delivery."""
import base64
from contextlib import nullcontext
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest

from app.config import Settings
from app.graph import OnlineReplyGraph
from app.mcp_retrieval import McpRetrieval
from app.model_service import capture_model_requests
from app.rag_service import RagService
from app.retrieval_media import RetrievalMediaStore, capture_retrieval_images, collect_mcp_images, relative_image_references


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a9E0AAAAASUVORK5CYII=")


def image_result(data=PNG, mime="image/png"):
    return {"content": [
        {"type": "text", "text": "Image picture-1 from document doc-image: Synthetic image"},
        {"type": "image", "mimeType": mime, "data": base64.b64encode(data).decode()},
    ], "structuredContent": {"image_assets": {"images": [{
        "image_id": "picture-1", "knowledge_id": "doc-image", "chunk_id": "image-chunk",
        "caption": "Synthetic image", "url": "https://private.example.test/image?token=must-not-store",
    }]}}}


def config(tmp_path, **overrides):
    values = {"_env_file": None, "rag_backend": "mcp", "rag_mock_mode": False,
              "rag_mcp_url": "https://mcp.example.test/mcp/synthetic", "rag_mcp_token": "synthetic-secret",
              "retrieval_media_dir": tmp_path, "model_mock_mode": True, "langfuse_enabled": False}
    return Settings(**(values | overrides))


@pytest.mark.parametrize("mime,data", [("image/png", PNG), ("image/jpeg", PNG), ("image/svg+xml", b"<svg/>")])
def test_capture_validates_and_does_not_store_remote_url_or_base64(tmp_path, mime, data):
    with capture_retrieval_images(config(tmp_path), "test-trace") as capture:
        collect_mcp_images(image_result(data, mime), "doc-image", "image.png")
    if mime != "image/png":
        assert not capture.images and capture.diagnostics
        assert not list(tmp_path.iterdir())
        return
    assert len(capture.images) == 1
    image = capture.images[0]
    assert image["document_id"] == "doc-image" and image["chunk_id"] == "image-chunk"
    assert image["width"] == image["height"] == 1
    assert RetrievalMediaStore(tmp_path).path("test-trace", image["asset_id"]).read_bytes() == PNG
    assert "must-not-store" not in json.dumps(capture.images)
    assert "base64" not in json.dumps(capture.images) and "data" not in image


def test_capture_rejects_invalid_and_oversized_data_and_deduplicates(tmp_path):
    with capture_retrieval_images(config(tmp_path), "test-trace") as capture:
        invalid = image_result()
        invalid["content"][1]["data"] = "not-base64!"
        collect_mcp_images(invalid)
        capture.MAX_IMAGE_BYTES = 20
        collect_mcp_images(image_result())
        capture.MAX_IMAGE_BYTES = 2 * 1024 * 1024
        collect_mcp_images(image_result())
        collect_mcp_images(image_result())
    assert len(capture.images) == 1 and len(capture.diagnostics) == 2


def test_search_images_without_explicit_mapping_remain_search_scope(tmp_path):
    result = {"content": [image_result()["content"][1]], "structuredContent": image_result()["structuredContent"]}
    with capture_retrieval_images(config(tmp_path), "test-trace") as capture:
        collect_mcp_images(result)
    assert capture.images[0]["scope"] == "search"
    assert "document_id" not in capture.images[0] and "chunk_id" not in capture.images[0]


def test_read_document_uses_readonly_tool_and_keeps_image_bytes_outside_state(tmp_path, monkeypatch):
    settings = config(tmp_path)
    requests = []
    original = httpx.Client

    def handle(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert request.headers["Authorization"] == "Bearer synthetic-secret"
        method = payload["method"]
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26"}
        elif method == "notifications/initialized":
            return httpx.Response(202)
        elif method == "tools/list":
            result = {"tools": [{"name": "read_document", "annotations": {"readOnlyHint": True, "destructiveHint": False}}]}
        else:
            assert payload["params"] == {"name": "read_document", "arguments": {
                "knowledge_id": "doc-image", "include_images": True, "image_page": 1, "limit": 1,
            }}
            result = image_result()
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})

    monkeypatch.setattr("app.mcp_retrieval.httpx.Client", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    with capture_retrieval_images(settings, "test-trace") as capture:
        RagService(settings).read_images([{"document_id": "doc-image", "title": "image.png", "backend": "weknora_mcp"}])
    assert len(capture.images) == 1
    assert requests[-1]["params"]["name"] == "read_document"


def test_all_ten_legacy_image_documents_are_read_and_kept(tmp_path, monkeypatch):
    settings = config(tmp_path)
    original = httpx.Client
    reads = []

    def handle(request):
        payload = json.loads(request.content)
        method = payload["method"]
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26"}
        elif method == "notifications/initialized":
            return httpx.Response(202)
        elif method == "tools/list":
            result = {"tools": [{"name": "read_document", "annotations": {"readOnlyHint": True}}]}
        else:
            identity = payload["params"]["arguments"]["knowledge_id"]
            reads.append(identity)
            result = image_result()
            result["content"][0]["text"] = f"Image picture-1 from document {identity}: Synthetic image"
            result["structuredContent"]["image_assets"]["images"][0]["knowledge_id"] = identity
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})

    monkeypatch.setattr("app.mcp_retrieval.httpx.Client", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    documents = [{"document_id": f"doc-{index}", "title": f"image-{index}.png", "backend": "weknora_mcp"} for index in range(10)]
    with capture_retrieval_images(settings, "ten-image-trace") as capture:
        McpRetrieval(settings).read_images(documents)
    assert reads == [f"doc-{index}" for index in range(10)]
    assert len(capture.images) == 10
    assert {image["document_id"] for image in capture.images} == set(reads)
    assert not any(item.get("status") == "skipped" for item in capture.diagnostics)


def test_slow_document_does_not_prevent_later_image_reads(tmp_path, monkeypatch):
    settings = config(tmp_path)
    original = httpx.Client
    reads = []

    def handle(request):
        payload = json.loads(request.content)
        if payload["method"] == "initialize":
            result = {"protocolVersion": "2025-03-26"}
        elif payload["method"] == "notifications/initialized":
            return httpx.Response(202)
        elif payload["method"] == "tools/list":
            result = {"tools": [{"name": "read_document", "annotations": {"readOnlyHint": True}}]}
        else:
            identity = payload["params"]["arguments"]["knowledge_id"]
            reads.append(identity)
            assert request.extensions["timeout"]["read"] <= 10
            if identity == "slow-document":
                raise httpx.ReadTimeout("Synthetic slow image", request=request)
            result = image_result()
            result["content"][0]["text"] = f"Image picture-1 from document {identity}: Synthetic image"
            result["structuredContent"]["image_assets"]["images"][0]["knowledge_id"] = identity
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})

    monkeypatch.setattr("app.mcp_retrieval.httpx.Client", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    documents = [{"document_id": identity, "title": identity + ".png", "backend": "weknora_mcp"}
                 for identity in ("slow-document", "later-document")]
    with capture_retrieval_images(settings, "slow-image-trace") as capture:
        McpRetrieval(settings).read_images(documents)
    assert reads == ["slow-document", "later-document"]
    assert capture.images[0]["document_id"] == "later-document"
    assert capture.diagnostics[0]["error_type"] == "ReadTimeout"


def test_unmarked_read_tool_and_image_failure_leave_text_results_usable(tmp_path, monkeypatch):
    settings = config(tmp_path)
    original = httpx.Client
    calls = []

    def handle(request):
        payload = json.loads(request.content)
        calls.append(payload["method"])
        if payload["method"] == "initialize":
            result = {"protocolVersion": "2025-03-26"}
        elif payload["method"] == "notifications/initialized":
            return httpx.Response(202)
        else:
            result = {"tools": [{"name": "read_document", "annotations": {"readOnlyHint": False}}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})

    monkeypatch.setattr("app.mcp_retrieval.httpx.Client", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    with capture_retrieval_images(settings, "test-trace") as capture:
        McpRetrieval(settings).read_images([{"document_id": "doc-image", "backend": "weknora_mcp"}])
    assert "tools/call" not in calls
    assert capture.images == [] and capture.diagnostics[0]["status"] == "failed"


def test_graph_keeps_media_outside_documents_and_downstream_model_messages(tmp_path):
    graph = OnlineReplyGraph(config(tmp_path), SimpleNamespace(record_node=lambda *args, **kwargs: None))
    doc = {"document_id": "doc-image", "content": "Synthetic verified knowledge", "backend": "weknora_mcp"}
    graph.rag.search = lambda query: [doc]
    graph.rag.read_images = lambda documents: collect_mcp_images(image_result(), "doc-image", "image.png")
    output = graph.retrieval({"trace_id": "test-trace", "query": "synthetic question"})
    assert output["retrieved_documents"] == [doc]
    assert len(output["evidence_images"]) == 1
    received = []

    def complete(prompt, query, *, messages=None):
        received.extend(messages)
        return {"reply": "Synthetic answer", "confidence": 0.9}

    graph.model.complete_json = complete
    graph.answer_generator({"query": "synthetic question", **output})
    serialized = json.dumps(received)
    assert "Synthetic verified knowledge" in serialized
    assert output["evidence_images"][0]["asset_id"] not in serialized
    assert base64.b64encode(PNG).decode() not in serialized
    assert "image_url" not in serialized and "evidence_images" not in serialized


def test_relative_image_parser_decodes_paths_without_guessing_names():
    content = ('![query\\.png](图片和附件/query.png) '
               '![mini\\-ai](图片和附件/mini-ai%202.png) '
               '<img src="图片和附件/mini-recycle%201.png" alt="HTML"> '
               '![external](https://images.example.test/a.png) '
               '[ordinary](图片和附件/not-an-image.png) '
               '<img src="javascript:alert(1)"> plain.png')
    references = relative_image_references(content)
    assert {row["filename"] for row in references} == {"query.png", "mini-ai 2.png", "mini-recycle 1.png"}
    assert any(row["source_path"] == "图片和附件/mini-ai%202.png" for row in references)


@pytest.mark.parametrize("scenario", ["exact", "missing", "ambiguous", "incomplete", "unavailable"])
def test_relative_image_resolution_requires_unique_complete_same_library_listing(tmp_path, monkeypatch, scenario):
    settings = config(tmp_path)
    original = httpx.Client
    listings, reads = [], []

    def handle(request):
        payload = json.loads(request.content)
        method = payload["method"]
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26"}
        elif method == "notifications/initialized":
            return httpx.Response(202)
        elif method == "tools/list":
            names = ["read_document"] if scenario == "unavailable" else ["read_document", "list_documents"]
            result = {"tools": [{"name": name, "annotations": {"readOnlyHint": True, "destructiveHint": False}} for name in names]}
        elif payload["params"]["name"] == "list_documents":
            arguments = payload["params"]["arguments"]
            listings.append(arguments)
            assert arguments["knowledge_base_id"] == "same-library" and arguments["page_size"] == 100
            name = "mini-ai 1.png" if scenario == "missing" else "mini-ai 2.png"
            documents = [{"id": "doc-image", "file_name": name, "title": "not-used-for-matching"}]
            if scenario == "ambiguous":
                documents.append({"id": "other-image", "file_name": name})
            if scenario == "incomplete" and arguments["page"] > 1:
                documents = []
            result = {"structuredContent": {"knowledge_base_id": "same-library", "documents": documents,
                                            "total": 2 if scenario == "incomplete" else len(documents)}}
        else:
            arguments = payload["params"]["arguments"]
            reads.append(arguments["knowledge_id"])
            assert arguments["include_images"] is True
            result = image_result() if arguments["knowledge_id"] == "doc-image" else {"content": []}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})

    monkeypatch.setattr("app.mcp_retrieval.httpx.Client", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    doc = {"document_id": "parent-prd", "chunk_id": "parent-chunk", "knowledge_base_id": "same-library",
           "title": "PRD.md", "content": "![mini](图片和附件/mini-ai%202.png)", "backend": "weknora_mcp"}
    graph = OnlineReplyGraph(settings, SimpleNamespace(record_node=lambda *args, **kwargs: None))
    graph.rag.search = lambda query: [doc]
    output = graph.retrieval({"trace_id": "relative-trace", "query": "synthetic question"})
    reference = output["evidence_image_references"][0]
    expected = {"exact": "resolved", "missing": "missing", "ambiguous": "ambiguous",
                "incomplete": "listing_incomplete", "unavailable": "listing_unavailable"}[scenario]
    assert reference["status"] == expected
    assert reference["filename"] == "mini-ai 2.png"
    assert reference["parent_document_id"] == "parent-prd" and reference["parent_chunk_id"] == "parent-chunk"
    if scenario == "exact":
        image = output["evidence_images"][0]
        assert image["document_id"] == "doc-image"
        assert reference["image_document_id"] == "doc-image"
        assert reference["asset_ids"] == [image["asset_id"]]
        assert reads == ["doc-image", "parent-prd"]
    else:
        assert output["evidence_images"] == []
        assert "doc-image" not in reads
    assert len(listings) == (0 if scenario == "unavailable" else 2 if scenario == "incomplete" else 1)


def test_trace_media_route_checks_trace_membership_and_file_identity(tmp_path, monkeypatch):
    settings = config(tmp_path)
    monkeypatch.setattr("app.config.get_settings", lambda: settings)
    import app.main as main
    monkeypatch.setattr(main, "settings", settings)
    with capture_retrieval_images(settings, "test-trace") as capture:
        collect_mcp_images(image_result(), "doc-image", "image.png")
    image = capture.images[0]
    stored = {"trace": {"trace_id": "test-trace", "workflow_generation": "merged"}, "nodes": [
        {"node_name": "retrieval", "output_json": {"evidence_images": capture.images}},
    ]}
    monkeypatch.setattr(main, "trace_service", SimpleNamespace(get=lambda identity: stored if identity == "test-trace" else None))
    monkeypatch.setattr(main, "knowledge_gap_service", SimpleNamespace(find_gap_for_trace=lambda *args: None))
    client = TestClient(main.app)
    try:
        detail = client.get("/api/traces/test-trace")
        assert detail.status_code == 200
        url = detail.json()["evidence_images"][0]["url"]
        response = client.get(url)
        assert response.status_code == 200 and response.content == PNG
        assert response.headers["content-type"] == "image/png"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert client.get(url.replace("test-trace", "other-trace")).status_code == 404
        assert client.get("/api/traces/test-trace/media/" + "0" * 64 + ".png").status_code == 404
        assert client.get("/api/traces/test-trace/media/not-an-asset.png").status_code == 404
    finally:
        client.close()
    for trace_id, asset in (("..", image["asset_id"]), ("test-trace", "../../.env")):
        with pytest.raises(ValueError):
            RetrievalMediaStore(tmp_path).path(trace_id, asset)
