"""Direct multimodal workbench inputs; synthetic images and intercepted HTTP only."""
import base64
from copy import deepcopy
import json
import math
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.graph import OnlineReplyGraph
from app.input_images import (ChatBodyLimitMiddleware, IMAGE_ONLY_QUERY, InputImageError,
                              message_content, prepare_input_images, trace_input_images)
from app.model_service import ModelService, capture_model_requests


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a9E0AAAAASUVORK5CYII=")
SOURCE = "data:image/png;base64," + base64.b64encode(PNG).decode()


def settings(tmp_path, **overrides):
    values = {"_env_file": None, "model_mock_mode": True, "rag_mock_mode": True,
              "langfuse_enabled": False, "input_media_dir": tmp_path,
              "model_token": "synthetic-token", "model_api_url": "https://model.example.test/chat",
              "model_max_retries": 0}
    return Settings(**(values | overrides))


def image(identity="image-current", **overrides):
    return {"message_id": identity, "mime_type": "image/png", "data_url": SOURCE, **overrides}


def request(**overrides):
    return {"input_format": "multimodal_v1", "conversation": {"conversation_id": "synthetic-session"},
            "sender": {"sender_id": "synthetic-user"},
            "current_message": {"content": "What does this show?", "message_ids": ["image-current"], "images": [image()]},
            "recent_messages": [], "safety": {"manual_review_required": True}, **overrides}


def test_prepare_saves_images_deduplicates_and_prioritizes_current_then_newest_history(tmp_path):
    incoming = request(recent_messages=[
        {"message_id": "old-image", "direction": "in", "content": "old", "images": [image("old-image")]},
        {"message_id": "image-current", "direction": "in", "content": "current duplicate", "images": [image()]},
        {"message_id": "newer-image", "direction": "in", "content": "newer", "images": [image("newer-image")]},
    ])
    before = deepcopy(incoming)
    result = prepare_input_images(incoming, "trace-synthetic", settings(tmp_path, input_image_max_count=2))
    assert incoming == before
    assert result["current_message"]["images"][0]["byte_size"] == len(PNG)
    assert result["current_message"]["images"][0]["width"] == 1
    assert result["recent_messages"][0]["images"] == []
    assert result["recent_messages"][1]["images"] == []
    assert len(result["recent_messages"][2]["images"]) == 1
    assert {item["reason"] for item in result["input_image_diagnostics"]} == {
        "input_images_budget_exceeded", "current_image_identity_priority",
    }
    assert SOURCE not in json.dumps(result)
    inputs = trace_input_images({"trace": {"request_json": result}})
    assert [item["scope"] for item in inputs] == ["current", "history"]
    assert len(list(tmp_path.rglob("*.png"))) == 1


@pytest.mark.parametrize("bad,code,status", [
    (image(data_url="https://images.example.test/image.png"), "input_image_format_invalid", 422),
    (image(mime_type="image/jpeg"), "input_image_format_invalid", 422),
    (image(data_url="data:image/png;base64,!!!!"), "input_image_format_invalid", 422),
    (image(data_url="data:image/png;base64,aA=="), "input_image_signature_invalid", 422),
    ({"mime_type": "image/png", "data_url": SOURCE}, "input_image_message_id_required", 422),
])
def test_current_invalid_image_fails_without_exposing_bytes(tmp_path, bad, code, status):
    incoming = request(current_message={"content": "question", "images": [bad]})
    with pytest.raises(InputImageError) as exc:
        prepare_input_images(incoming, "trace-synthetic", settings(tmp_path))
    assert str(exc.value) == code and exc.value.status_code == status
    assert SOURCE not in str(exc.value)


@pytest.mark.parametrize("limits", [
    {"input_image_max_bytes": len(PNG) - 1},
    {"input_images_total_max_bytes": len(PNG) - 1},
])
def test_current_image_budget_fails_explicitly(tmp_path, limits):
    with pytest.raises(InputImageError) as exc:
        prepare_input_images(request(), "trace-synthetic", settings(tmp_path, **limits))
    assert exc.value.status_code == 413


def test_no_images_keeps_text_request_unchanged_and_format_is_required(tmp_path):
    plain = {"current_message": {"content": "a text question"}, "recent_messages": []}
    assert prepare_input_images(plain, "trace-synthetic", settings(tmp_path)) is plain
    incoming = request()
    del incoming["input_format"]
    with pytest.raises(InputImageError, match="require_multimodal"):
        prepare_input_images(incoming, "trace-synthetic", settings(tmp_path))


@pytest.mark.parametrize("prompt_id", ["decision", "query_planner", "retrieval_grader", "answer_generator", "answer_verifier"])
def test_each_node_sends_actual_images_and_captures_only_local_references(tmp_path, monkeypatch, prompt_id):
    config = settings(tmp_path, model_mock_mode=False)
    graph = OnlineReplyGraph(config, SimpleNamespace(record_node=lambda *args, **kwargs: None))
    prepared = prepare_input_images(request(recent_messages=[
        {"message_id": "earlier", "direction": "in", "content": "Earlier picture", "images": [image("earlier")]},
        {"direction": "out", "content": "Earlier reply"},
        {"message_id": "image-current", "direction": "in", "content": "must-not-repeat", "images": [image()]},
    ]), "trace-synthetic", config)
    state = {"trace_id": "trace-synthetic", "request": prepared, "query": "What does this show?",
             "history": prepared["recent_messages"], "retrieved_documents": [], "draft_answer": "synthetic answer"}
    results = {
        "decision": {"resolved_query": "synthetic question", "primary_intent": {"name": "operation_guide", "confidence": 0.9}, "confidence": 0.9,
                     "decision": "answer", "risk_level": "low", "reason_code": "synthetic"},
        "query_planner": {"rewritten_queries": ["synthetic query"]},
        "retrieval_grader": {"sufficient": True, "conflict": False, "retry": False, "reason": "synthetic"},
        "answer_generator": {"reply": "synthetic answer", "confidence": 0.9},
        "answer_verifier": {"passed": True, "decision": "publish", "risk_level": "low", "reason": "synthetic"},
    }
    original = httpx.Client
    calls = []

    def handle(request):
        payload = json.loads(request.content)
        calls.append(payload)
        history = payload["messages"][1]
        current = payload["messages"][-1]
        assert history["content"][0]["text"] == "Earlier picture"
        assert history["content"][1]["image_url"]["url"] == SOURCE
        assert payload["messages"][2] == {"role": "assistant", "content": "Earlier reply"}
        assert current["content"][1]["image_url"]["url"] == SOURCE
        assert "image_reference" not in json.dumps(payload)
        assert "must-not-repeat" not in json.dumps(payload)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(results[prompt_id])}}]})

    monkeypatch.setattr("app.model_service.httpx.Client", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    with capture_model_requests() as captured:
        graph._prompt_json(prompt_id, state, {})
    assert len(calls) == len(captured) == 1
    assert set(captured[0]) == {"attempt", "messages", "model", "model_role", "http_duration_ms", "response"}
    assert captured[0]["attempt"] == 1 and captured[0]["model"] == config.model_name
    assert captured[0]["model_role"] == ("verification" if prompt_id == "answer_verifier" else "generation")
    assert math.isfinite(captured[0]["http_duration_ms"]) and captured[0]["http_duration_ms"] >= 0
    assert captured[0]["response"] == {
        "http_status": 200, "content_type": "str", "parsed": True, "reasoning_characters": 0, "usage": {},
    }
    serialized = json.dumps(captured)
    assert config.model_token not in serialized and config.model_api_url not in serialized
    assert SOURCE not in serialized and "base64" not in serialized
    current = captured[0]["messages"][-1]["content"][1]
    assert current["image_data_omitted"] is True
    assert current["image_reference"]["message_id"] == "image-current"
    assert "input-media" in current["image_url"]["url"]


def test_image_only_input_enters_model_instead_of_empty_guard_or_fixed_rules(tmp_path):
    config = settings(tmp_path)
    graph = OnlineReplyGraph(config, SimpleNamespace(record_node=lambda *args, **kwargs: None))
    prepared = prepare_input_images(request(current_message={"content": "", "images": [image()]}), "trace-synthetic", config)
    state = {"trace_id": "trace-synthetic", "request": prepared}
    state.update(graph.load_context(state))
    assert state["query"] == IMAGE_ONLY_QUERY
    assert graph.input_guard(state) == {}
    calls = []

    def complete(prompt, query, *, messages=None):
        calls.append(messages)
        assert messages[-1]["content"][1]["type"] == "image_url"
        return {"resolved_query": "User sent a product image without stating a request", "primary_intent": {"name": "unclear", "confidence": 0.9},
                "confidence": 0.8, "decision": "clarify", "clarification_type": "request", "risk_level": "low",
                "reason_code": "missing_user_goal", "clarifying_question": "您想了解图片中的哪方面信息？",
                "clarification_field": "request_goal", "clarification_reason": "仅提供图片，尚不知道用户想了解什么",
                "clarification_context": [{"source": "current", "quote": IMAGE_ONLY_QUERY}]}

    graph.model.complete_json = complete
    result = graph.understand_and_decide(state)
    assert len(calls) == 1 and result["decision_source"] == "model"
    assert result["final_action"] == "clarify"


def test_multimodal_upstream_errors_are_sanitized(tmp_path, monkeypatch):
    config = settings(tmp_path, model_mock_mode=False)
    prepared = prepare_input_images(request(), "trace-synthetic", config)
    messages = [{"role": "user", "content": message_content("question", prepared["current_message"]["images"], "trace-synthetic")}]
    original = httpx.Client
    monkeypatch.setattr("app.model_service.httpx.Client", lambda **kwargs: original(
        transport=httpx.MockTransport(lambda request: httpx.Response(400, json={"error": SOURCE + " synthetic-token"})), **kwargs))
    with capture_model_requests() as captured, pytest.raises(RuntimeError) as error:
        ModelService(config).complete_json("rules", "question", messages=messages)
    assert str(error.value) == "multimodal model request failed (HTTP 400)"
    assert SOURCE not in json.dumps(captured) and "synthetic-token" not in str(error.value)


def test_chat_entry_stores_sanitized_request_and_provides_input_media(tmp_path, monkeypatch):
    config = settings(tmp_path)
    import app.main as main
    monkeypatch.setattr(main, "settings", config)
    stored = {}

    def create(trace_id, incoming, *args, **kwargs):
        assert SOURCE not in json.dumps(incoming)
        stored.update(trace={"trace_id": trace_id, "workflow_generation": "merged", "request_json": incoming}, nodes=[])

    def invoke(state):
        assert SOURCE not in json.dumps(state)
        return {**state, "query": "question", "final_action": "clarify", "control_state": "clarification_required",
                "final_answer": "What would you like to know?", "answer_level": "clarification", "auto_send": False}

    monkeypatch.setattr(main, "runtime_graph", SimpleNamespace(invoke=invoke))
    monkeypatch.setattr(main, "trace_service", SimpleNamespace(create=create, finish=lambda *args: None,
                         get=lambda identity: stored if stored and stored["trace"]["trace_id"] == identity else None,
                         response_from_state=__import__("app.trace_service", fromlist=["TraceService"]).TraceService.response_from_state))
    monkeypatch.setattr(main, "knowledge_gap_service", SimpleNamespace(find_gap_for_trace=lambda *args: None))
    client = TestClient(main.app)
    try:
        response = client.post("/api/chat", json=request())
        assert response.status_code == 200
        trace_id = response.json()["trace_id"]
        detail = client.get("/api/traces/" + trace_id).json()
        assert SOURCE not in json.dumps(detail)
        url = detail["input_images"][0]["url"]
        assert client.get(url).content == PNG
        assert client.get(url.replace(trace_id, "other-trace")).status_code == 404
        invalid = request(current_message={"content": "", "images": [image(data_url="data:image/png;base64,!")]})
        invalid_response = client.post("/api/chat", json=invalid)
        assert invalid_response.status_code == 422
        assert "base64," not in invalid_response.text
    finally:
        client.close()


def test_assistant_attachments_do_not_consume_user_budget_or_remove_real_text(tmp_path):
    from app.message_context import normalize_context
    incoming = request(recent_messages=[
        {"message_id": "user-photo", "role": "user", "content": "old photo", "images": [image("user-photo")]},
        {"message_id": "assistant-photo", "role": "assistant", "content": "real reply", "images": [image("assistant-photo")]},
    ])
    normalized, stats = normalize_context(incoming)
    result = prepare_input_images(normalized, "trace-synthetic", settings(tmp_path, input_image_max_count=2))
    assert len(result["recent_messages"][0]["images"]) == 1
    assert result["recent_messages"][1]["content"] == "real reply"
    assert "images" not in result["recent_messages"][1]
    assert stats["image_skip_reasons"][0]["reason"] == "assistant_attachment"


def test_image_owner_mismatch_and_distinct_ids_with_same_bytes(tmp_path):
    with pytest.raises(InputImageError, match="owner_mismatch"):
        prepare_input_images(request(current_message={"message_id": "owner", "images": [image("other")]}),
                             "trace-synthetic", settings(tmp_path))
    result = prepare_input_images(request(recent_messages=[
        {"message_id": "history-photo", "role": "user", "images": [image("history-photo")]},
    ]), "trace-synthetic", settings(tmp_path, input_image_max_count=2))
    assert len(result["current_message"]["images"]) == len(result["recent_messages"][0]["images"]) == 1
    assert result["current_message"]["images"][0]["sha256"] == result["recent_messages"][0]["images"][0]["sha256"]


def test_chat_entry_keeps_raw_history_but_removes_image_only_rows_after_budget(tmp_path, monkeypatch):
    import app.main as main
    config = settings(tmp_path, input_image_max_count=1)
    monkeypatch.setattr(main, "settings", config)
    stored = {}

    def create(trace_id, incoming, *args, **kwargs):
        stored.update(incoming)

    def invoke(state):
        assert state["request"]["recent_messages"] == []
        assert state["context_cleanup"]["effective_history_count"] == 0
        assert state["context_cleanup"]["empty_history_removed"] == 1
        return {**state, "query": "question", "final_action": "clarify", "control_state": "clarification_required",
                "final_answer": "What would you like to know?", "answer_level": "clarification", "auto_send": False}

    from app.trace_service import TraceService
    monkeypatch.setattr(main, "runtime_graph", SimpleNamespace(invoke=invoke))
    monkeypatch.setattr(main, "trace_service", SimpleNamespace(create=create, finish=lambda *args: None,
                                                              response_from_state=TraceService.response_from_state))
    incoming = request(recent_messages=[{"message_id": "old", "role": "user", "content": "", "images": [image("old")]}])
    client = TestClient(main.app)
    try:
        response = client.post("/api/chat", json=incoming)
        assert response.status_code == 200
        assert len(stored["recent_messages"]) == 1
        assert stored["normalized_context"]["recent_messages"] == []
        assert SOURCE not in json.dumps(stored)
        assert stored["context_cleanup"]["image_skip_reasons"][0]["reason"] == "input_images_budget_exceeded"
    finally:
        client.close()


def test_chat_body_limit_rejects_large_requests_before_parsing():
    from fastapi import FastAPI
    app = FastAPI()
    app.add_middleware(ChatBodyLimitMiddleware, max_bytes=10)
    client = TestClient(app)
    try:
        response = client.post("/api/chat", content=b"x" * 11)
        assert response.status_code == 413 and response.json()["detail"] == "chat_request_size_limit"
    finally:
        client.close()
