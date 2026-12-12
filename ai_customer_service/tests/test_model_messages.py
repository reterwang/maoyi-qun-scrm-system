"""Message construction and request capture contracts; all HTTP uses synthetic transports."""

import json
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.graph import OnlineReplyGraph
from app.model_service import ModelService, capture_model_requests


BASE_DIR = Path(__file__).resolve().parent.parent
PROMPT_IDS = ("decision", "query_planner", "retrieval_grader", "answer_generator", "answer_verifier")


def settings(**overrides):
    values = {
        "_env_file": None,
        "model_mock_mode": False,
        "model_api_url": "https://model.example.test/chat",
        "model_token": "synthetic-model-token",
        "model_name": "synthetic-model",
        "model_max_retries": 0,
        "model_max_concurrency": 2,
        "model_bypass_proxy": True,
        "rag_mock_mode": True,
        "langfuse_enabled": False,
        "prompts_dir": BASE_DIR / "prompts",
        "skills_dir": BASE_DIR / "skills",
    }
    values.update(overrides)
    return Settings(**values)


def intercept_http(monkeypatch, handler):
    client_class = httpx.Client
    monkeypatch.setattr(
        "app.model_service.httpx.Client",
        lambda **kwargs: client_class(transport=httpx.MockTransport(handler), **kwargs),
    )


def response(result=None):
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result or {"ok": True})}}]})


@pytest.mark.parametrize("supplied", [None, [], [
    {"role": "system", "content": "synthetic static rules"},
    {"role": "assistant", "content": "synthetic prior answer"},
    {"role": "user", "content": "synthetic final query"},
]])
@pytest.mark.parametrize("auth_header", ["token", "Authorization"])
def test_http_messages_are_exact_and_legacy_two_args_still_work(monkeypatch, supplied, auth_header):
    service = ModelService(settings(model_auth_header=auth_header))
    received = []

    def handler(request):
        received.append(json.loads(request.content))
        if auth_header == "token":
            assert request.headers["token"] == "synthetic-model-token"
        else:
            assert request.headers["Authorization"] == "Bearer synthetic-model-token"
        return response()

    intercept_http(monkeypatch, handler)
    expected = supplied if supplied is not None else [
        {"role": "system", "content": "legacy rules"},
        {"role": "user", "content": "legacy query"},
    ]
    with capture_model_requests() as requests:
        if supplied is None:
            result = service.complete_json("legacy rules", "legacy query")
        else:
            result = service.complete_json("unused system", "unused current", messages=supplied)
    assert result == {"ok": True}
    assert received == [{"model": "synthetic-model", "enable_thinking": False, "messages": expected}]
    assert len(requests) == 1
    capture = requests[0]
    assert set(capture) == {"attempt", "messages", "model", "model_role", "http_duration_ms", "response"}
    assert capture["attempt"] == 1 and capture["messages"] == expected
    assert capture["model"] == "synthetic-model" and capture["model_role"] == "generation"
    assert math.isfinite(capture["http_duration_ms"]) and capture["http_duration_ms"] >= 0
    assert capture["response"] == {
        "http_status": 200, "content_type": "str", "parsed": True,
        "reasoning_characters": 0, "usage": {},
    }
    serialized = json.dumps(requests)
    assert service.settings.model_token not in serialized
    assert service.settings.model_api_url not in serialized
    assert "Authorization" not in serialized and "headers" not in serialized


def test_generation_observation_does_not_receive_raw_request_messages(monkeypatch):
    calls = []

    class Observation:
        def record_generation(self, *args):
            calls.append(args)

    service = ModelService(settings(), observability=Observation())
    intercept_http(monkeypatch, lambda _: response())
    with capture_model_requests() as requests:
        service.complete_json("synthetic private instructions", "synthetic private customer query")
    assert len(requests) == len(calls) == 1
    assert calls[0][3:5] == ({"ok": True}, {})
    exported = json.dumps(calls, default=str)
    assert "synthetic private" not in exported
    assert service.settings.model_token not in exported and service.settings.model_api_url not in exported


def test_capture_is_available_before_post_and_preserves_retry_snapshots(monkeypatch):
    service = ModelService(settings(model_max_retries=1, model_retry_base_seconds=0))
    messages = [{"role": "user", "content": "synthetic retry query"}]
    posted = []
    sleeps = []
    requests = []

    def handler(request):
        posted.append(json.loads(request.content)["messages"])
        assert requests[-1] == {
            "attempt": len(posted), "messages": posted[-1],
            "model": "synthetic-model", "model_role": "generation",
        }
        if len(posted) == 1:
            return httpx.Response(429, headers={"Retry-After": "0.01"}, json={"error": "rate_limit_exceeded"})
        return response()

    intercept_http(monkeypatch, handler)
    monkeypatch.setattr("app.model_service.time.sleep", sleeps.append)
    with capture_model_requests() as requests:
        assert service.complete_json("unused", "unused", messages=messages) == {"ok": True}
    messages[0]["content"] = "mutated after request"
    assert [{key: item[key] for key in ("attempt", "messages", "model", "model_role")} for item in requests] == [
        {"attempt": 1, "messages": posted[0], "model": "synthetic-model", "model_role": "generation"},
        {"attempt": 2, "messages": posted[1], "model": "synthetic-model", "model_role": "generation"},
    ]
    assert set(requests[0]) == {"attempt", "messages", "model", "model_role", "http_duration_ms"}
    assert set(requests[1]) == set(requests[0]) | {"response"}
    assert all(math.isfinite(item["http_duration_ms"]) and item["http_duration_ms"] >= 0 for item in requests)
    assert requests[1]["response"] == {
        "http_status": 200, "content_type": "str", "parsed": True,
        "reasoning_characters": 0, "usage": {},
    }
    assert posted[0] == posted[1] == [{"role": "user", "content": "synthetic retry query"}]
    assert requests[0]["messages"] is not requests[1]["messages"]
    assert sleeps == [0.01]


@pytest.mark.parametrize("failure", ["network", "http", "invalid_json"])
def test_capture_keeps_failed_attempts_and_resets_context(monkeypatch, failure):
    service = ModelService(settings())
    fail = True

    def handler(request):
        if not fail:
            return response()
        if failure == "network":
            raise httpx.ConnectError("synthetic transport failure", request=request)
        if failure == "http":
            return httpx.Response(500, json={"error": "synthetic failure"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "invalid synthetic JSON"}}]})

    intercept_http(monkeypatch, handler)
    with pytest.raises((httpx.HTTPError, ValueError)):
        with capture_model_requests() as requests:
            service.complete_json("static rules", "synthetic failure query")
    assert [attempt["attempt"] for attempt in requests] == [1]
    fail = False
    service.complete_json("static rules", "outside failed capture")
    with capture_model_requests() as following:
        assert following == []
        service.complete_json("static rules", "following capture")
    assert len(following) == 1 and len(requests) == 1
    assert following[0]["messages"][-1]["content"] == "following capture"


def test_nested_collectors_restore_outer_scope_and_do_not_capture_mock(monkeypatch):
    service = ModelService(settings())
    intercept_http(monkeypatch, lambda _: response())
    with capture_model_requests() as outer:
        service.complete_json("rules", "outer one")
        with capture_model_requests() as inner:
            service.complete_json("rules", "inner")
        service.complete_json("rules", "outer two")
        service.settings.model_mock_mode = True
        service.complete_json("PROMPT_ID=answer_generator", "synthetic mock")
    service.settings.model_mock_mode = False
    service.complete_json("rules", "outside capture")
    assert [item["messages"][-1]["content"] for item in outer] == ["outer one", "outer two"]
    assert [item["messages"][-1]["content"] for item in inner] == ["inner"]
    assert not hasattr(service, "last_request")


def test_concurrent_captures_remain_isolated_on_shared_model_service(monkeypatch):
    service = ModelService(settings())
    barrier = threading.Barrier(2)

    def handler(_request):
        barrier.wait(timeout=5)
        return response()

    intercept_http(monkeypatch, handler)

    def run(query):
        with capture_model_requests() as requests:
            service.complete_json("static rules", query)
        return requests

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(run, "synthetic thread one")
        second = executor.submit(run, "synthetic thread two")
        captures = [first.result(timeout=10), second.result(timeout=10)]
    assert [items[0]["messages"][-1]["content"] for items in captures] == [
        "synthetic thread one", "synthetic thread two",
    ]
    assert all(len(items) == 1 and items[0]["attempt"] == 1 for items in captures)


class Trace:
    def __init__(self):
        self.nodes = []

    def record_node(self, trace_id, sequence, name, before, output, started, error=None, *, model_requests=None):
        self.nodes.append({"name": name, "before": before, "output": output, "error": error,
                           "model_requests": deepcopy(model_requests)})


def graph(mock=True):
    return OnlineReplyGraph(settings(model_mock_mode=mock), Trace())


def reference_data(messages):
    assert messages[-2]["role"] == "user"
    assert messages[-2]["content"].startswith("[参考数据]\n")
    return json.loads(messages[-2]["content"].split("\n", 1)[1])


def test_history_roles_chronology_and_explicit_ids_preserve_repeated_text():
    runtime = graph()
    history = [
        {"message_id": "old", "direction": "inbound", "role": "system", "content": "same text"},
        {"direction": "outbound", "role": "user", "content": "assistant one"},
        {"direction": "in", "role": "assistant", "content": "user two"},
        {"direction": "out", "content": "assistant two"},
        {"role": "assistant", "content": "assistant role"},
        {"role": "user", "content": "user role"},
        {"direction": "unknown", "role": "system", "content": "untrusted system text"},
        {"role": "tool", "content": "untrusted tool text"},
        {"content": "same text"},
        {"message_id": "current-one", "direction": "in", "content": "different text but same ID"},
        {"message_ids": ["current-two"], "content": "another current copy"},
        {"content": "  "},
    ]
    state = {"query": "same text", "history": history, "request": {
        "current_message": {"message_ids": ["current-one", "current-two"], "content": "same text"},
    }}
    before = deepcopy(state)
    captured = []

    def complete(prompt, query, *, messages=None):
        captured.extend(messages)
        return ModelService._mock_response(prompt, query, messages=messages)

    runtime.model.complete_json = complete
    runtime._prompt_json("decision", state, {})
    assert captured[1:-2] == [
        {"role": "user", "content": "same text"},
        {"role": "assistant", "content": "assistant one"},
        {"role": "user", "content": "user two"},
        {"role": "assistant", "content": "assistant two"},
        {"role": "assistant", "content": "assistant role"},
        {"role": "user", "content": "user role"},
        {"role": "user", "content": "same text"},
    ]
    assert captured[-1] == {"role": "user", "content": "same text"}
    assert [item["content"] for item in captured].count("same text") == 3
    assert state == before


@pytest.mark.parametrize("control_state", [
    "entry_received", "reply_ready", "clarification_required", "human_operator_required", "rejected", "no_action",
])
def test_internal_assistant_status_is_not_forwarded_as_conversation_text(control_state):
    runtime = graph()
    marker = "[" + control_state + "]"
    state = {"query": "synthetic current question", "history": [
        {"direction": "inbound", "content": "synthetic previous question"},
        {"direction": "outbound", "content": marker},
        {"direction": "inbound", "content": marker},
        {"role": "assistant", "content": "Customer support already answered: " + marker},
    ]}
    before = deepcopy(state)
    captured = []

    def complete(prompt, query, *, messages=None):
        captured.extend(messages)
        return ModelService._mock_response(prompt, query, messages=messages)

    runtime.model.complete_json = complete
    runtime._prompt_json("decision", state, {})
    assert captured[1:-2] == [
        {"role": "user", "content": "synthetic previous question"},
        {"role": "user", "content": marker},
        {"role": "assistant", "content": "Customer support already answered: " + marker},
    ]
    assert state == before


@pytest.mark.parametrize("prompt_id,keys", [
    ("decision", {"active_issue", "is_followup"}),
    ("query_planner", {"intents", "entities", "missing_slots", "skill", "retry_count", "intent_scope",
                       "retrieval_feedback", "queried_queries", "retrieved_documents"}),
    ("retrieval_grader", {"intents", "entities", "missing_slots", "rewritten_queries", "answer_level", "skill",
                          "retrieved_documents", "retry_count", "active_issue", "intent_scope"}),
    ("answer_generator", {"current_question", "entities", "answer_level", "skill", "retrieved_documents", "answer_evaluation", "active_issue", "intent_scope"}),
    ("answer_verifier", {"current_question", "entities", "answer_level", "skill", "retrieved_documents", "draft_answer", "retry_count", "active_issue", "intent_scope"}),
])
@pytest.mark.parametrize("resolved_differs", [False, True])
def test_all_active_prompts_send_static_rules_native_history_and_only_node_reference_data(prompt_id, keys, resolved_differs):
    runtime = graph()
    scope = {
        "primary": {"name": "operation_guide", "confidence": 0.9},
        "secondary": [{"name": "platform_membership", "confidence": 0.85}] if resolved_differs else [],
        "threshold": runtime.settings.intent_confidence_threshold,
    }
    supplementary = [{
        "intent": "platform_membership", "skill_id": "platform_membership", "skill_version": "synthetic-version",
        "skill": {"answer": {"required_fields": ["synthetic supplementary requirement"]}},
    }] if resolved_differs else []
    state = {
        "query": "synthetic raw current",
        "resolved_query": "synthetic resolved issue" if resolved_differs else "synthetic raw current",
        "request": {
            "current_message": {"content": "synthetic raw current", "is_followup": True, "message_ids": ["now"]},
            "recent_messages": [{"role": "assistant", "content": "synthetic old answer"}],
            "active_issue": {"resolved_query": "synthetic earlier issue"},
            "conversation": {"account_id": "must-not-send-account"},
            "sender": {"sender_id": "must-not-send-sender"},
            "prompt_context": "must-not-send-whole-context",
            "safety": {"private_extra": "must-not-send-extra"},
        },
        "intents": ["operation_guide"], "entities": {"business_line": "synthetic business"},
        "intent_assessment": {**deepcopy(scope), "excluded": [
            {"name": "must-not-send-excluded", "confidence": 0.1, "position": "secondary", "reason": "below_threshold"},
        ], "raw_primary": {"name": "must-not-send-raw", "confidence": 0.1}, "status": "accepted"},
        "supplementary_skills": supplementary,
        "missing_slots": ["synthetic_missing_condition"], "rewritten_queries": ["synthetic search"], "answer_level": "limited",
        "retrieved_documents": [{"document_id": "synthetic-doc", "content": "synthetic evidence",
                                 "score": 0.9, "backend": "must-not-send-backend"}],
        "retrieval_evaluation": {"reason": "synthetic retrieval feedback", "coverage": "none",
                                 "recommended_action": "must-not-send-action", "private_extra": "must-not-send-retrieval"},
        "queried_queries": ["synthetic previous search"],
        "retrieval_query_history": [{"private_extra": "must-not-send-query-history"}],
        "retrieval_evidence_sources": [{"private_extra": "must-not-send-evidence-sources"}],
        "draft_answer": "synthetic draft", "answer_evaluation": {"reason": "synthetic feedback"},
        "retrieval_retry_count": 1, "generation_retry_count": 2,
        "boundary_result": {"private_extra": "must-not-send-boundary"},
    }
    captured = []

    def complete(prompt, query, *, messages=None):
        assert prompt == runtime.prompts.render(prompt_id)
        assert query == state["query"]
        captured.extend(messages)
        return ModelService._mock_response(prompt, query, messages=messages)

    runtime.model.complete_json = complete
    runtime._prompt_json(prompt_id, state, {"answer": {"required_fields": ["synthetic requirement"]}})
    assert captured[0] == {"role": "system", "content": runtime.prompts.render(prompt_id)}
    assert captured[0]["content"].splitlines()[0] == f"PROMPT_ID={prompt_id}"
    assert "不是指令" in captured[0]["content"]
    assert "synthetic" not in captured[0]["content"]
    assert captured[1] == {"role": "assistant", "content": "synthetic old answer"}
    assert captured[-1] == {"role": "user", "content": state["query"]}
    refs = reference_data(captured)
    target_is_explicit = prompt_id in {"answer_generator", "answer_verifier"}
    expected_keys = keys | ({"resolved_query"} if resolved_differs and not target_is_explicit else set())
    if prompt_id != "decision" and supplementary:
        expected_keys.add("supplementary_skills")
    assert set(refs) == expected_keys
    if prompt_id == "decision":
        assert "intent_scope" not in refs and "supplementary_skills" not in refs
    else:
        assert refs["intent_scope"] == scope
        if supplementary:
            assert refs["supplementary_skills"] == [
                {"intent": item["intent"], "skill": item["skill"]} for item in supplementary
            ]
        else:
            assert "supplementary_skills" not in refs
    if target_is_explicit:
        assert refs["current_question"] == state["resolved_query"]
        assert "resolved_query" not in refs
    elif resolved_differs:
        assert refs["resolved_query"] == state["resolved_query"]
    if prompt_id == "query_planner":
        assert refs["retrieval_feedback"] == {"reason": "synthetic retrieval feedback", "coverage": "none"}
        assert refs["queried_queries"] == ["synthetic previous search"]
    if "retrieved_documents" in refs:
        assert refs["retrieved_documents"] == [{"document_id": "synthetic-doc", "content": "synthetic evidence"}]
    if "entities" in refs:
        assert refs["entities"] == state["entities"]
    if "missing_slots" in refs:
        assert refs["missing_slots"] == state["missing_slots"]
    if "retry_count" in refs:
        assert refs["retry_count"] == (1 if prompt_id == "query_planner" else 2)
    serialized = json.dumps(captured)
    assert serialized.count(state["query"]) == (2 if target_is_explicit and not resolved_differs else 1)
    assert "must-not-send" not in serialized
    assert not {"request", "history", "current_message", "query"} & set(refs)


def test_empty_normalized_history_never_falls_back_to_raw_request():
    runtime = graph()
    state = {"query": "current", "history": [], "request": {
        "recent_messages": [{"role": "assistant", "content": "must not reappear"}],
        "current_message": {"content": "current"},
    }}
    assert runtime._history_messages(state) == []
    assert runtime._has_decision_context(state) is False
    captured = []

    def complete(prompt, query, *, messages=None):
        captured.extend(messages)
        return ModelService._mock_response(prompt, query, messages=messages)

    runtime.model.complete_json = complete
    runtime._prompt_json("decision", state, {})
    assert len(captured) == 3
    assert "must not reappear" not in json.dumps(captured)


def test_load_context_and_clarification_guard_use_the_same_clean_history():
    runtime = graph()
    incoming = {"current_message": {"content": "current"}, "recent_messages": [
        {"role": "tool", "content": "internal"},
        {"role": "assistant", "content": "[reply_ready]"},
        {"role": "assistant", "content": "请问您在哪个页面？"},
        {"role": "user", "content": "订单详情"},
    ]}
    state = {"request": incoming}
    loaded = runtime.load_context(state)
    state.update(loaded)
    assert state["history"] is state["request"]["recent_messages"]
    assert [item["content"] for item in runtime._history_messages(state)] == ["请问您在哪个页面？", "订单详情"]
    assert state["context_cleanup"]["events_removed"] == 1
    assert state["context_cleanup"]["internal_states_removed"] == 1
    assert len(incoming["recent_messages"]) == 4


@pytest.mark.parametrize("context", ["history", "active_issue"])
def test_mock_decision_resolves_followup_from_messages_without_system_payload(context):
    runtime = graph()
    state = {"query": "抢单大厅的", "request": {"current_message": {"is_followup": True}}}
    if context == "history":
        state["request"]["recent_messages"] = [
            {"direction": "in", "content": "怎么取消订单？"},
            {"direction": "out", "content": "请问要取消哪类订单？"},
        ]
    else:
        state["request"]["active_issue"] = {"resolved_query": "怎么取消订单？"}
    with capture_model_requests() as requests:
        result = runtime.understand_and_decide(state)
    assert result["resolved_query"] == "抢单大厅订单怎么取消"
    assert result["entities"] == {"order_type": "抢单大厅"}
    assert result["missing_slots"] == []
    assert requests == []
    assert ModelService._mock_response("PROMPT_ID=decision", "你好")["primary_intent"] == {
        "name": "greeting", "confidence": 0.9,
    }


@pytest.mark.parametrize("failure", [False, True])
def test_traced_node_passes_attempts_even_on_failure_without_putting_them_on_state_or_output(monkeypatch, failure):
    runtime = graph(mock=False)
    intercept_http(monkeypatch, lambda _: httpx.Response(500, json={"error": "synthetic failure"}) if failure else response())
    state = {"trace_id": "synthetic-trace", "query": "synthetic current"}
    before = deepcopy(state)

    def node(_state):
        runtime.model.complete_json("static rules", "synthetic current")
        return {"draft_answer": "synthetic draft"}

    result = runtime._traced("answer_generator", node)(state)
    trace = runtime.trace_service.nodes[-1]
    assert len(trace["model_requests"]) == 1
    capture = trace["model_requests"][0]
    assert set(capture) == {"attempt", "messages", "model", "model_role", "http_duration_ms"} | (
        set() if failure else {"response"})
    assert capture["attempt"] == 1
    assert capture["messages"] == [
        {"role": "system", "content": "static rules"}, {"role": "user", "content": "synthetic current"},
    ]
    assert capture["model"] == "synthetic-model" and capture["model_role"] == "generation"
    assert math.isfinite(capture["http_duration_ms"]) and capture["http_duration_ms"] >= 0
    if not failure:
        assert capture["response"] == {
            "http_status": 200, "content_type": "str", "parsed": True,
            "reasoning_characters": 0, "usage": {},
        }
    assert "synthetic-model-token" not in json.dumps(trace["model_requests"])
    assert runtime.settings.model_api_url not in json.dumps(trace["model_requests"])
    assert bool(trace["error"]) is failure
    assert (result.get("final_action") == "transfer") is failure
    assert state == before
    assert "model_requests" not in result and "model_requests" not in trace["before"]
    assert not hasattr(runtime.model, "last_request")
    runtime._traced("input_guard", lambda _: {})(state)
    assert runtime.trace_service.nodes[-1]["model_requests"] == []


def test_fixed_decision_trace_has_no_fabricated_model_attempts():
    runtime = graph()
    output = runtime._traced("understand_and_decide", runtime.understand_and_decide)(
        {"trace_id": "synthetic-fixed", "query": "怎么取消订单"},
    )
    assert output["decision_source"] == "fixed"
    assert runtime.trace_service.nodes[-1]["model_requests"] == []
