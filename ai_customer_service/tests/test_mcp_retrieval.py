"""Offline protocol checks for the read-only WeKnora MCP retrieval adapter."""

import json
from types import SimpleNamespace

import httpx
import pytest

from app.config import Settings
from app.knowledge_gap_service import KnowledgeGapService
from app.knowledge_review_config import KnowledgeReviewConfig
from app.mcp_retrieval import McpRetrieval
from app.rag_service import RagService


@pytest.fixture
def mcp_server(monkeypatch):
    original = httpx.Client

    def build(result=None, *, sse=False, read_only=True, rpc_error=False, tool_error=False, query="synthetic query"):
        requests = []
        config = Settings(_env_file=None, rag_backend="mcp", rag_mock_mode=False,
                          rag_mcp_url="http://mcp.example.test/mcp/synthetic", rag_mcp_token="synthetic-mcp-token")
        if result is None:
            result = {"structuredContent": {"results": [{
                "knowledge_id": "synthetic-doc", "chunk_id": "synthetic-chunk", "content": "Synthetic knowledge content",
                "knowledge_base_id": "synthetic-kb", "knowledge_title": "Synthetic source", "score": 0.9,
            }]}}

        def handle(request):
            payload = json.loads(request.content)
            requests.append(payload)
            assert request.headers["Authorization"] == "Bearer synthetic-mcp-token"
            method = payload["method"]
            response_headers = {"Mcp-Session-Id": "synthetic-session"}
            if method == "initialize":
                data = {"protocolVersion": "2024-11-05", "serverInfo": {"name": "synthetic"}, "capabilities": {"tools": {}}}
            else:
                assert request.headers["Mcp-Session-Id"] == "synthetic-session"
                assert request.headers["MCP-Protocol-Version"] == "2024-11-05"
                if method == "notifications/initialized":
                    return httpx.Response(202)
                if method == "tools/list":
                    data = {"tools": [{"name": "ask", "annotations": {"readOnlyHint": False}},
                                      {"name": "search_knowledge", "annotations": {"readOnlyHint": read_only, "destructiveHint": False}}]}
                elif method == "tools/call":
                    assert payload["params"]["name"] == "search_knowledge"
                    assert payload["params"]["arguments"] == {"query": query, "mode": "hybrid", "limit": 6}
                    data = {"isError": True, "content": [{"type": "text", "text": "synthetic-private-detail"}]} if tool_error else result
                else:
                    pytest.fail("Unexpected MCP operation")
            reply = {"jsonrpc": "2.0", "id": payload["id"], "result": data}
            if method == "tools/call" and rpc_error:
                reply = {"jsonrpc": "2.0", "id": payload["id"], "error": {"code": -32000, "message": "synthetic-private-detail"}}
            if sse:
                response_headers["Content-Type"] = "text/event-stream"
                content = ': keepalive\n\nevent: message\ndata: ' + json.dumps(reply) + '\n\n'
                return httpx.Response(200, content=content, headers=response_headers)
            return httpx.Response(200, json=reply, headers=response_headers)

        monkeypatch.setattr("app.mcp_retrieval.httpx.Client", lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
        return config, requests

    return build


@pytest.mark.parametrize("sse", [False, True])
def test_search_uses_only_readonly_tool_and_preserves_metadata(mcp_server, sse):
    config, calls = mcp_server(sse=sse)
    docs = RagService(config).search("synthetic query")
    assert [call["method"] for call in calls] == ["initialize", "notifications/initialized", "tools/list", "tools/call"]
    assert docs[0] == {
        "document_id": "synthetic-doc", "knowledge_id": "synthetic-doc", "chunk_id": "synthetic-chunk",
        "knowledge_base_id": "synthetic-kb", "content": "Synthetic knowledge content", "score": 0.9,
        "source": "Synthetic source", "title": "Synthetic source", "backend": "weknora_mcp", "version": None, "status": "retrieved",
    }
    assert "synthetic-mcp-token" not in repr(config)


def test_hypothetical_passage_is_sent_as_readonly_search_text(mcp_server):
    passage = "Synthetic membership rules describe auction eligibility.\nBasic membership and trading permissions have different conditions."
    config, calls = mcp_server(query=passage)
    docs = RagService(config).search(passage)
    assert docs[0]["document_id"] == "synthetic-doc"
    assert calls[-1]["params"]["arguments"] == {"query": passage, "mode": "hybrid", "limit": 6}


def test_empty_structured_results_are_a_success_without_text_fallback(mcp_server):
    config, _ = mcp_server({"structuredContent": {"results": []}, "content": [{"type": "text", "text": "not a result"}]})
    assert RagService(config).search("synthetic query") == []


def test_text_results_are_parsed_as_individual_documents(mcp_server):
    text = '<search_results count="1"><chunk knowledge_id="synthetic-doc" chunk_id="synthetic-chunk" knowledge_title="Synthetic source" score="0.5"><content>Safe &amp; synthetic content</content></chunk></search_results>'
    config, _ = mcp_server({"content": [{"type": "text", "text": text}]})
    docs = RagService(config).search("synthetic query")
    assert docs[0]["document_id"] == "synthetic-doc"
    assert docs[0]["content"] == "Safe & synthetic content"
    assert docs[0]["score"] == 0.5


@pytest.mark.parametrize("option", ["rpc_error", "tool_error"])
def test_protocol_and_tool_errors_are_sanitized_and_never_fall_back(mcp_server, option):
    config, calls = mcp_server(**{option: True})
    with pytest.raises(RuntimeError) as error:
        RagService(config).search("synthetic query")
    assert "synthetic-private-detail" not in str(error.value)
    assert "synthetic-mcp-token" not in str(error.value)
    assert len(calls) == 4


def test_unmarked_tool_is_not_called(mcp_server):
    config, calls = mcp_server(read_only=False)
    with pytest.raises(RuntimeError, match="read-only"):
        RagService(config).search("synthetic query")
    assert all(call["method"] != "tools/call" for call in calls)


@pytest.mark.parametrize("result", [
    {"structuredContent": {"results": "invalid"}},
    {"structuredContent": {"results": [{"content": "missing identity"}]}},
    {"content": [{"type": "text", "text": '<!DOCTYPE test [<!ENTITY x "unsafe">]><search_results/>'}]},
    {"content": [{"type": "text", "text": 'upstream private detail'}]},
])
def test_malformed_results_are_errors_not_knowledge(mcp_server, result):
    config, _ = mcp_server(result)
    with pytest.raises(RuntimeError):
        RagService(config).search("synthetic query")


def test_timeout_and_http_errors_do_not_expose_endpoint_or_credentials(monkeypatch):
    original = httpx.Client
    config = Settings(_env_file=None, rag_backend="mcp", rag_mock_mode=False,
                      rag_mcp_url="http://mcp.example.test/mcp/private-id", rag_mcp_token="synthetic-private-key")
    def handle(request):
        raise httpx.ReadTimeout("synthetic-private-key private-id", request=request)
    monkeypatch.setattr("app.mcp_retrieval.httpx.Client", lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    with pytest.raises(RuntimeError, match="timed out") as error:
        RagService(config).search("synthetic query")
    assert "synthetic-private-key" not in str(error.value) and "private-id" not in str(error.value)


def test_local_publication_mode_does_not_change_real_mcp_retrieval():
    config = Settings(_env_file=None, rag_backend="mcp", rag_mock_mode=False, allow_remote_knowledge_writes=False)
    review = KnowledgeReviewConfig(config)
    review._apply({"publish_mode": "local_test"})
    assert config.rag_mock_mode is False
    assert config.local_knowledge_only is True
    assert config.allow_remote_knowledge_writes is False


def test_mcp_metadata_is_available_to_knowledge_summaries():
    docs = [{"document_id": "doc-id", "knowledge_id": "doc-id", "title": "Synthetic title", "content": "Plain synthetic body"}]
    summaries = KnowledgeGapService._knowledge_summaries(docs)
    assert summaries[0]["title"] == "Synthetic title" and summaries[0]["knowledge_id"] == "doc-id"
