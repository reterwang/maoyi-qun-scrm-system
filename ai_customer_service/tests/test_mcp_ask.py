"""Offline checks for the explicitly authorized, non-idempotent MCP ask tool."""

from copy import deepcopy
import json

import httpx
import pytest

from app.config import Settings
from app.input_images import prepare_input_images
from app.mcp_ask import McpAsk, McpAskError
from app.mcp_retrieval import McpRetrieval


ASK_SCHEMA = {
    "properties": {
        "knowledge_base_ids": {"description": "Optional knowledge base ids or names to retrieve from; defaults to endpoint scope or agent config",
                               "items": {"type": "string"}, "type": "array"},
        "question": {"description": "The question to answer", "type": "string"},
        "session_id": {"description": "Session id returned by previous ask call to continue that conversation", "type": "string"},
    },
    "required": ["question"], "type": "object",
}
IMAGE_SCHEMA = deepcopy(ASK_SCHEMA)
IMAGE_SCHEMA["required"] = []
IMAGE_SCHEMA["properties"]["images"] = {
    "type": "array", "maxItems": 5, "items": {"type": "object", "additionalProperties": False,
        "properties": {"data": {"type": "string"}}, "required": ["data"]}}
IMAGE_SOURCE = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a9E0AAAAASUVORK5CYII="
ASK_TOOL = {"name": "ask", "inputSchema": ASK_SCHEMA,
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True}}
ANSWER = '合成答案 <kb doc="合成来源" chunk_id="chunk-1" kb_id="kb-1" />'
RESULT = {"content": [{"type": "text", "text": ANSWER + "\n\nsession_id: appended-session"}],
          "structuredContent": {"agent_id": "builtin-smart-reasoning", "answer": ANSWER,
                                "references": [], "session_id": "remote-conversation-1"}}


@pytest.fixture
def mcp_server(monkeypatch):
    original = httpx.Client

    def build(*, result=None, schema=None, sse=False, pages=None, failure=None, version="2025-11-25"):
        config = Settings(_env_file=None, rag_backend="mcp", rag_mock_mode=False,
                          rag_mcp_url="https://mcp.example.test/mcp/private-endpoint", rag_mcp_token="synthetic-private-token",
                          rag_mcp_ask_timeout_seconds=180)
        calls, options = [], []
        sessions = 0
        pages = pages if pages is not None else [{"tools": [{**ASK_TOOL, "inputSchema": schema or ASK_SCHEMA}]}]

        def handle(request):
            nonlocal sessions
            payload = json.loads(request.content)
            calls.append(payload)
            assert request.method == "POST"
            assert request.headers["Authorization"] == "Bearer synthetic-private-token"
            assert request.headers["Accept"] == "application/json, text/event-stream"
            method = payload["method"]
            if method == "initialize":
                sessions += 1
                assert "Mcp-Session-Id" not in request.headers
                assert "MCP-Protocol-Version" not in request.headers
                data = {"protocolVersion": version, "capabilities": {"tools": {}}}
            else:
                expected = f"rotated-session-{sessions}" if method == "tools/call" else f"transport-session-{sessions}"
                assert request.headers["Mcp-Session-Id"] == expected
                assert request.headers["MCP-Protocol-Version"] == version
                if method == "notifications/initialized":
                    return httpx.Response(202)
                if method == "tools/list":
                    page = payload["id"] - 2
                    data = pages[page]
                elif method == "tools/call":
                    data = deepcopy(RESULT if result is None else result)
                    if failure == "timeout":
                        raise httpx.ReadTimeout("synthetic-private-token private-endpoint", request=request)
                    if failure == "network":
                        raise httpx.ConnectError("synthetic-private-token private-endpoint", request=request)
                    if failure == "http":
                        return httpx.Response(503, text="synthetic-private-token private-endpoint")
                    if failure == "redirect":
                        return httpx.Response(307, headers={"Location": "https://untrusted.example.test"})
                    if failure == "tool":
                        data = {"isError": True, "content": [{"type": "text", "text": "synthetic-private-token private-endpoint"}]}
                    if failure == "malformed":
                        return httpx.Response(200, content=b"not json synthetic-private-token", headers={"Content-Type": "application/json"})
                    if failure == "content_type":
                        return httpx.Response(200, text="private-endpoint")
                else:
                    pytest.fail("Unexpected MCP request")
            reply = {"jsonrpc": "2.0", "id": payload["id"], "result": data}
            if method == "tools/call" and failure == "rpc":
                reply = {"jsonrpc": "2.0", "id": payload["id"], "error": {"message": "synthetic-private-token private-endpoint"}}
            if method == "tools/call" and failure == "identity":
                reply["id"] = -1
            response_headers = {"Mcp-Session-Id": f"transport-session-{sessions}"}
            if method == "tools/list" and "nextCursor" not in data:
                response_headers["Mcp-Session-Id"] = f"rotated-session-{sessions}"
            if sse:
                response_headers["Content-Type"] = "text/event-stream"
                content = ': keepalive\n\nevent: message\ndata: {"jsonrpc":"2.0","method":"notifications/message"}\n\ndata: ' + json.dumps(reply) + '\n\n'
                return httpx.Response(200, content=content, headers=response_headers)
            return httpx.Response(200, json=reply, headers=response_headers)

        def client(**kwargs):
            options.append(kwargs)
            return original(transport=httpx.MockTransport(handle), **kwargs)

        monkeypatch.setattr("app.mcp_ask.httpx.Client", client)
        return config, calls, options

    return build


@pytest.mark.parametrize("sse", [False, True])
def test_exact_live_envelope_and_fresh_session_single_call(mcp_server, sse):
    config, calls, options = mcp_server(sse=sse)
    service = McpAsk(config)
    for question in ("完整独立问题一", "完整独立问题二"):
        result = service.ask(question)
        assert result["answer"] == ANSWER
        assert result["documents"] == []
        assert result["request"] == {"question": question, "image_count": 0, "images": []}
        metadata = result["metadata"]
        assert metadata["evidence_status"] == "missing"
        assert metadata["tool"] == "ask" and metadata["status"] == "completed"
        assert metadata["duration_ms"] >= 0 and metadata["protocol_version"] == "2025-11-25"
        assert metadata["server_session_id"] == "remote-conversation-1"
        assert metadata["agent_id"] == "builtin-smart-reasoning"
        assert metadata["citations"] == [{"title": "合成来源", "chunk_id": "chunk-1", "knowledge_base_id": "kb-1"}]
        assert metadata["citation_count"] == 1
        assert calls[-1]["params"] == {"name": "ask", "arguments": {"question": question}}
    assert [call["method"] for call in calls] == ["initialize", "notifications/initialized", "tools/list", "tools/call"] * 2
    assert options == [{"trust_env": False, "follow_redirects": False}] * 2


def test_real_source_identity_and_body_are_required_without_fabrication(mcp_server):
    result = deepcopy(RESULT)
    row = {"id": "real-doc", "chunk_id": "real-chunk", "content": "真实来源正文", "title": "真实标题",
           "knowledge_base_id": "real-kb", "score": 0.75, "unsafe_extra": "ignored"}
    result["structuredContent"]["references"] = [row, row, {"id": "no-body", "title": "标题不是正文"},
                                                   {"content": "缺少编号"}, {"chunk_id": "chunk-only", "content": "只有片段编号"},
                                                   {"id": "answer-only", "answer": "答案不是来源正文"}, "invalid"]
    config, _, _ = mcp_server(result=result)
    actual = McpAsk(config).ask("问题")
    assert actual["metadata"]["evidence_status"] == "available"
    assert actual["documents"] == [{"document_id": "real-doc", "knowledge_id": "real-doc", "chunk_id": "real-chunk",
                                    "knowledge_base_id": "real-kb", "content": "真实来源正文", "title": "真实标题",
                                    "source": "真实标题", "score": 0.75, "backend": "weknora_mcp_ask", "status": "retrieved"}]


def test_paginated_tool_discovery_only_calls_exact_ask(mcp_server):
    config, calls, _ = mcp_server(pages=[{"tools": [{"name": "other_ask"}], "nextCursor": "page-2"}, {"tools": [ASK_TOOL]}])
    McpAsk(config).ask("独立问题")
    assert calls[3]["params"] == {"cursor": "page-2"}
    assert calls[-1]["id"] == 4 and calls[-1]["params"]["name"] == "ask"
    assert sum(call["method"] == "tools/call" for call in calls) == 1


@pytest.mark.parametrize("alter", ["question_type", "required", "optional_type", "extra", "union"])
def test_incompatible_schema_fails_before_tool_call(mcp_server, alter):
    schema = deepcopy(ASK_SCHEMA)
    if alter == "question_type":
        schema["properties"]["question"]["type"] = "array"
    elif alter == "required":
        schema["required"].append("session_id")
    elif alter == "optional_type":
        schema["properties"]["knowledge_base_ids"]["items"]["type"] = "integer"
    elif alter == "extra":
        schema["properties"]["images"] = {"type": "array"}
    else:
        schema["oneOf"] = [{}]
    config, calls, _ = mcp_server(schema=schema)
    with pytest.raises(McpAskError) as error:
        McpAsk(config).ask("问题")
    assert error.value.code == "unsupported_schema"
    assert not any(call["method"] == "tools/call" for call in calls)


def image_reference(config, tmp_path):
    config.input_media_dir = tmp_path
    request = {"input_format": "multimodal_v1", "current_message": {"message_id": "image-current",
        "content": "What is shown?", "images": [{"message_id": "image-current", "mime_type": "image/png", "data_url": IMAGE_SOURCE}]}}
    normalized = prepare_input_images(request, "trace-image-test", config)
    return {**normalized["current_message"]["images"][0], "trace_id": "trace-image-test", "scope": "current"}


@pytest.mark.parametrize("sse", [False, True])
def test_images_are_loaded_only_into_declared_wire_data_not_trace(mcp_server, tmp_path, sse):
    config, calls, _ = mcp_server(schema=IMAGE_SCHEMA, sse=sse)
    image = image_reference(config, tmp_path)
    before = deepcopy(image)
    actual = McpAsk(config).ask("What is shown?", images=[image])
    assert calls[-1]["params"]["arguments"] == {"question": "What is shown?", "images": [{"data": IMAGE_SOURCE}]}
    assert actual["request"] == {"question": "What is shown?", "image_count": 1, "images": [image]}
    assert image == before
    assert IMAGE_SOURCE not in json.dumps(actual)
    assert "base64," not in json.dumps(actual)
    assert sum(call["method"] == "tools/call" for call in calls) == 1


def test_old_text_only_schema_rejects_images_without_dropping_them(mcp_server, tmp_path):
    config, calls, _ = mcp_server()
    image = image_reference(config, tmp_path)
    with pytest.raises(McpAskError) as error:
        McpAsk(config).ask("Question", images=[image])
    assert error.value.code == "images_unsupported"
    assert not any(call["method"] == "tools/call" for call in calls)


def test_changed_local_image_fails_before_ask_submission(mcp_server, tmp_path):
    config, calls, _ = mcp_server(schema=IMAGE_SCHEMA)
    image = image_reference(config, tmp_path)
    image["sha256"] = "0" * 64
    with pytest.raises(McpAskError) as error:
        McpAsk(config).ask("Question", images=[image])
    assert error.value.code == "image_unavailable"
    assert not any(call["method"] == "tools/call" for call in calls)


def test_image_limit_fails_instead_of_truncating_or_sending_only_text(mcp_server, tmp_path):
    config, calls, _ = mcp_server(schema=IMAGE_SCHEMA)
    image = image_reference(config, tmp_path)
    with pytest.raises(McpAskError) as error:
        McpAsk(config).ask("Question", images=[{**image, "message_id": str(i)} for i in range(6)])
    assert error.value.code == "invalid_images" and calls == []


def test_inline_image_bytes_are_not_accepted_inside_question(mcp_server):
    config, calls, _ = mcp_server()
    with pytest.raises(McpAskError) as error:
        McpAsk(config).ask("Question " + IMAGE_SOURCE)
    assert error.value.code == "invalid_request" and calls == []


def test_mock_is_deterministic_with_synthetic_evidence_and_no_network(mcp_server):
    config, calls, _ = mcp_server()
    config.rag_mock_mode = True
    config.rag_backend, config.rag_mcp_token, config.rag_mcp_url = "http", "", ""
    service = McpAsk(config)
    actual = service.ask("合成问题", images=[])
    assert actual == service.ask("合成问题")
    assert actual["answer"] and actual["documents"][0]["content"]
    assert actual["documents"][0]["document_id"].startswith("mock-ask-")
    assert actual["metadata"]["status"] == "mock" and actual["metadata"]["evidence_status"] == "available"
    assert calls == []


@pytest.mark.parametrize("field,value", [("rag_backend", "http"), ("rag_mcp_token", ""),
                                        ("rag_mcp_url", "https://user:pass@mcp.example.test/mcp?token=secret"),
                                        ("rag_mcp_ask_timeout_seconds", 0), ("rag_mcp_ask_timeout_seconds", 601)])
def test_live_configuration_fails_closed(mcp_server, field, value):
    config, calls, _ = mcp_server()
    config = config.model_copy(update={field: value})
    with pytest.raises(McpAskError) as error:
        McpAsk(config).ask("问题")
    assert error.value.code == "configuration_invalid" and calls == []


@pytest.mark.parametrize("failure,code", [("timeout", "timeout"), ("network", "invalid_response"), ("http", "http_error"),
                                         ("redirect", "http_error"), ("tool", "tool_error"), ("rpc", "protocol_error"),
                                         ("identity", "protocol_error"), ("malformed", "invalid_response"),
                                         ("content_type", "protocol_error")])
def test_failures_are_safe_and_non_idempotent_call_is_never_retried(mcp_server, failure, code):
    config, calls, _ = mcp_server(failure=failure)
    config.rag_max_retries = 10
    with pytest.raises(McpAskError) as error:
        McpAsk(config).ask("问题")
    assert error.value.code == code
    assert "synthetic-private-token" not in str(error.value) and "private-endpoint" not in str(error.value)
    assert sum(call["method"] == "tools/call" for call in calls) == 1
    if failure == "http":
        assert error.value.status_code == 503 and str(error.value).endswith("(HTTP 503)")


@pytest.mark.parametrize("result", [{"structuredContent": {"answer": "", "references": []}},
                                    {"structuredContent": {"answer": 123, "references": []}},
                                    {"structuredContent": {"answer": "答案", "references": {}}},
                                    {"content": [{"type": "text", "text": "unstructured private text"}]}])
def test_malformed_answer_is_not_silently_used(mcp_server, result):
    config, calls, _ = mcp_server(result=result)
    with pytest.raises(McpAskError) as error:
        McpAsk(config).ask("问题")
    assert error.value.code == "invalid_response"
    assert sum(call["method"] == "tools/call" for call in calls) == 1


@pytest.mark.parametrize("sse", [False, True])
def test_shared_transport_enforces_response_limit(mcp_server, monkeypatch, sse):
    result = deepcopy(RESULT)
    result["structuredContent"]["answer"] = "x" * 4096
    config, calls, _ = mcp_server(result=result, sse=sse)
    monkeypatch.setattr(McpRetrieval, "MAX_RESPONSE_BYTES", 2048)
    with pytest.raises(McpAskError, match="protocol"):
        McpAsk(config).ask("问题")
    assert sum(call["method"] == "tools/call" for call in calls) == 1


def test_safe_result_omits_credentials_bytes_and_signed_links(mcp_server):
    result = deepcopy(RESULT)
    unsafe = ("secret synthetic-private-token endpoint https://mcp.example.test/mcp/private-endpoint "
              "Bearer synthetic-extra-secret data:image/png;base64,cHJpdmF0ZQ== "
              "[asset](https://media.example.test/image.png?token=synthetic-private-token&expires=99) "
              "[guide](https://help.example.test/guide?page=2#details)")
    result["structuredContent"].update(answer=unsafe, session_id="https://private.example.test?token=secret",
                                       agent_id="data:image/png;base64,cHJpdmF0ZQ==",
                                       references=[{"document_id": "doc-1", "content": unsafe,
                                                    "metadata": {"token": "synthetic-private-token", "base64": "private"}}])
    config, _, _ = mcp_server(result=result)
    actual = McpAsk(config).ask("问题 synthetic-private-token")
    encoded = json.dumps(actual)
    for secret in ("synthetic-private-token", "private-endpoint", "synthetic-extra-secret", "cHJpdmF0ZQ", "expires=99", "?token="):
        assert secret not in encoded
    assert "https://media.example.test/image.png" in encoded
    assert "https://help.example.test/guide?page=2#details" in encoded
    assert "server_session_id" not in actual["metadata"] and "agent_id" not in actual["metadata"]
    assert "metadata" not in actual["documents"][0]


def test_ask_does_not_weaken_readonly_retrieval_guard(mcp_server):
    config, calls, _ = mcp_server()
    with pytest.raises(RuntimeError, match="read-only"):
        McpRetrieval(config).search("问题")
    assert not any(call["method"] == "tools/call" for call in calls)
