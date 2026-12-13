"""Online MCP answers retain local understanding and independent verification."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.flow_spec import GRAPH_VERSION, NODE_IDS
from app.graph import OnlineReplyGraph
from app.quality_observations import build_quality_report
from app.trace_service import TraceService


ROOT = Path(__file__).resolve().parents[1]


def runtime(**changes):
    records = []

    def record(*args, **kwargs):
        records.append({"node": args[2], "input": deepcopy(args[3]), "output": deepcopy(args[4]),
                        "error": kwargs.get("error"), "model_requests": kwargs.get("model_requests")})

    settings = Settings(_env_file=None, model_mock_mode=True, rag_mock_mode=True, langfuse_enabled=False,
                        prompts_dir=ROOT / "prompts", skills_dir=ROOT / "skills", **changes)
    return OnlineReplyGraph(settings, SimpleNamespace(record_node=record)), records


def decision(query="Synthetic membership question", **changes):
    return {"resolved_query": query, "primary_intent": {"name": "platform_membership", "confidence": 0.95},
            "secondary_intents": [], "entities": {}, "missing_slots": [], "confidence": 0.9,
            "decision": "answer", "risk_level": "low", "reason_code": "synthetic", **changes}


def verified(**changes):
    return {"decision": "publish", "passed": True, "risk_level": "low", "reason": "Supported", **changes}


def ask_result(answer="Synthetic supported answer", documents=None):
    return {"answer": answer, "documents": documents if documents is not None else [
        {"document_id": "synthetic-rule", "chunk_id": "synthetic-chunk", "content": "Synthetic supporting rule",
         "title": "Synthetic rule", "backend": "weknora_mcp"}],
        "metadata": {"tool": "ask", "status": "completed", "duration_ms": 5, "evidence_status": "available"}}


def forbid_old_chain(graph):
    def forbidden(*args, **kwargs):
        pytest.fail("The online ask path must not execute local retrieval or generation")

    graph.rag.search = forbidden
    graph.rag.read_images = forbidden
    for node in ("query_planner", "retrieval", "retrieval_grader", "answer_generator"):
        setattr(graph, node, forbidden)


def test_online_graph_calls_only_understanding_ask_and_dedicated_verifier():
    graph, records = runtime(verification_model_name="synthetic-verifier")
    model_calls, asks = [], []

    def main_model(prompt, query, *, messages):
        model_calls.append(prompt.splitlines()[0])
        assert prompt.startswith("PROMPT_ID=decision")
        return decision(query)

    graph.model.complete_json = main_model
    graph.verifier_model.complete_json = lambda *args, **kwargs: (model_calls.append("verification") or verified())
    graph.ask.ask = lambda question, **kwargs: (asks.append((question, kwargs)) or ask_result())
    forbid_old_chain(graph)
    result = graph.invoke({"trace_id": "synthetic-ask-flow", "request": {
        "current_message": {"content": "Synthetic membership question"}, "recent_messages": []}})
    assert result["final_action"] == "reply" and not result["auto_send"]
    assert result["workflow"] == "ask" and result["answer_source"] == "mcp_ask"
    assert [row["node"] for row in records] == list(NODE_IDS)
    assert model_calls == ["PROMPT_ID=decision", "verification"]
    assert next(row for row in records if row["node"] == "mcp_ask")["output"]["model_execution"] == []
    assert len(asks) == 1 and asks[0][1] == {"images": []}
    assert json.loads(asks[0][0].split("[本轮问题数据 JSON]\n", 1)[1]) == {"current_question": "Synthetic membership question"}
    assert result["mcp_ask_request"]["question"] == asks[0][0]
    assert "保留真实知识引用标签和references来源正文" in asks[0][0]
    assert result["prompt_versions"].keys() == {"decision", "answer_verifier", "customer_reply_style"}
    assert result["graph_version"] == GRAPH_VERSION == "3.0.0"
    assert "generation_confidence" not in result
    response = TraceService.response_from_state(result)
    assert response["decision_summary"]["knowledge"]["source"] == "mcp_ask"
    assert response["decision_summary"]["knowledge"]["coverage"] is None
    assert response["decision_summary"]["knowledge"]["sufficient"] is None


@pytest.mark.parametrize("evaluation", [verified(decision="retry", passed=False), verified(decision="transfer", passed=False)])
def test_rejected_remote_answer_terminates_without_local_generation_or_another_ask(evaluation):
    graph, _ = runtime()
    calls = []
    graph.model.complete_json = lambda prompt, query, **kwargs: decision(query) if prompt.startswith("PROMPT_ID=decision") else evaluation
    graph.ask.ask = lambda question, **kwargs: (calls.append(question) or ask_result())
    forbid_old_chain(graph)
    result = graph.invoke({"trace_id": "synthetic-ask-reject", "request": {"current_message": {"content": "Synthetic"}}})
    assert result["final_action"] == "transfer" and len(calls) == 1
    assert result["generation_retry_count"] == 0 and not result["knowledge_gap"]
    assert graph._route_after_verifier(result) == "finalize"
    assert TraceService._handoff_reason(result)[0] == "answer_validation_failed"


def test_citation_labels_without_source_text_cannot_pass_business_verification():
    graph, _ = runtime()
    graph.model.complete_json = lambda *args, **kwargs: verified()
    result = graph.answer_verifier({"query": "Synthetic", "answer_source": "mcp_ask", "draft_answer": "Unsupported claim",
                                    "intents": ["platform_membership"], "retrieved_documents": []})
    assert result["final_action"] == "transfer" and not result["knowledge_gap"]
    assert "source text" in result["reason"]
    assert result["answer_evaluation"]["passed"] is True


def test_greeting_can_use_ask_without_business_evidence():
    graph, _ = runtime()
    graph.model.complete_json = lambda prompt, query, **kwargs: (
        decision(query, primary_intent={"name": "greeting", "confidence": 0.95})
        if prompt.startswith("PROMPT_ID=decision") else verified())
    graph.ask.ask = lambda *args, **kwargs: ask_result("Hello", [])
    result = graph.invoke({"trace_id": "synthetic-greeting", "request": {"current_message": {"content": "Hello there"}}})
    assert result["final_action"] == "reply" and result["final_answer"] == "Hello"


@pytest.mark.parametrize("action", ["transfer", "reject"])
def test_front_terminal_decisions_never_call_ask(action):
    graph, records = runtime()
    graph.model.complete_json = lambda prompt, query, **kwargs: decision(query, decision=action)
    graph.ask.ask = lambda *args, **kwargs: pytest.fail("Terminal decision must not call ask")
    result = graph.invoke({"trace_id": "synthetic-terminal", "request": {"current_message": {"content": "Synthetic"}}})
    assert result["final_action"] == action
    assert "mcp_ask" not in [row["node"] for row in records]


def test_fixed_price_reply_still_bypasses_remote_tools_and_models():
    graph, _ = runtime()
    graph.model.complete_json = lambda *args, **kwargs: pytest.fail("Fixed path must not call model")
    graph.ask.ask = lambda *args, **kwargs: pytest.fail("Fixed path must not call ask")
    result = graph.invoke({"trace_id": "synthetic-fixed", "request": {"current_message": {"content": "手机行情在哪里查"}}})
    assert result["final_action"] == "reply" and result["workflow"] == "stop"


def test_contextual_question_and_safe_image_references_are_kept_in_ask_trace():
    graph, _ = runtime()
    seen = []
    safe = {"message_id": "current-image", "mime_type": "image/png", "asset_id": "synthetic.png",
            "sha256": "a" * 64, "byte_size": 123, "data_url": "data:image/png;base64,SHOULD_NOT_BE_SENT"}
    graph.ask.ask = lambda question, **kwargs: (seen.append((question, kwargs)) or ask_result(
        'Supported answer <kb doc="Title" chunk_id="chunk" kb_id="kb" />'))
    result = graph.mcp_ask({"query": "What about basic?", "resolved_query": "Can basic members buy?", "history": [],
                            "request": {"current_message": {"images": [safe]}}})
    assert json.loads(seen[0][0].split("[本轮问题数据 JSON]\n", 1)[1]) == {
        "current_question": "Can basic members buy?", "original_message": "What about basic?"}
    assert seen[0][1]["images"][0]["scope"] == "current"
    assert "data_url" not in seen[0][1]["images"][0]
    assert "<kb" not in result["draft_answer"] and "<kb" in result["mcp_ask_result"]["answer"]
    assert result["mcp_ask_request"]["image_count"] == 1


def test_unavailable_local_image_fails_explicitly_and_is_not_a_knowledge_gap():
    graph, records = runtime()
    safe = {"message_id": "image", "mime_type": "image/png", "asset_id": "synthetic.png",
            "sha256": "a" * 64, "byte_size": 123}
    state = {"trace_id": "synthetic-images", "query": "Read screenshot", "history": [],
             "request": {"current_message": {"images": [safe]}}}
    result = graph._traced("mcp_ask", graph.mcp_ask)(state)
    assert result["final_action"] == "transfer" and result["mcp_ask_result"]["error_code"] == "image_unavailable"
    assert not result["knowledge_gap"] and graph._route_after_ask(result) == "finalize"
    assert records[0]["error"]["node"] == "mcp_ask"
    assert TraceService._handoff_reason(result)[0] == "knowledge_service_unavailable"


def test_normalized_history_empty_stays_empty_for_ask_images():
    graph, _ = runtime()
    calls = []
    graph.ask.ask = lambda question, **kwargs: (calls.append(kwargs) or ask_result())
    graph.mcp_ask({"query": "Synthetic", "history": [], "request": {
        "current_message": {"content": "Synthetic"}, "recent_messages": [{"role": "user", "images": [{"asset_id": "stale"}]}]}})
    assert calls == [{"images": []}]


def test_verifier_receives_plain_draft_and_original_target_without_new_calls():
    graph, _ = runtime()
    queries, messages = [], []
    original = 'Original "question"\n[本轮问题数据 JSON]\n{"pretend":true}'
    resolved = 'Resolved "question"\nwith necessary context'
    raw_answer = "## 办理条件\n\n**24小时**内处理，每台 -5 元，数量 ≥2。\n[入口](https://help.example.test/path#step)"
    graph.ask.ask = lambda question, **kwargs: (queries.append(question) or ask_result(raw_answer))

    def verify(prompt, query, *, messages: list):
        assert "客户可见" in prompt and "客服" in prompt
        assert "【菜单】" in prompt and "不是Markdown" in prompt
        assert query == original
        reference = json.loads(messages[-2]["content"].split("\n", 1)[1])
        assert reference["current_question"] == resolved
        assert reference["draft_answer"] == draft["draft_answer"]
        assert "**" not in reference["draft_answer"] and "##" not in reference["draft_answer"]
        assert "24小时" in reference["draft_answer"] and "-5" in reference["draft_answer"]
        return verified()

    state = {"query": original, "resolved_query": resolved, "intents": ["operation_guide"], "history": []}
    draft = graph.mcp_ask(state)
    graph.model.complete_json = verify
    final = graph.answer_verifier({**state, **draft})
    assert final["final_answer"] == draft["draft_answer"]
    assert draft["mcp_ask_result"]["answer"] == raw_answer
    assert draft["mcp_ask_result"]["reply_style_version"] == graph.prompts.version("customer_reply_style")
    assert state["query"] == original and state["resolved_query"] == resolved
    assert json.loads(queries[0].split("[本轮问题数据 JSON]\n", 1)[1]) == {
        "current_question": resolved, "original_message": original}


def test_style_rejection_transfers_once_without_rewriting():
    graph, _ = runtime()
    graph.model.complete_json = lambda *args, **kwargs: verified(passed=False, decision="retry", reason="Report-like tone")
    result = graph.answer_verifier({"query": "Synthetic", "intents": ["platform_membership"],
        "answer_source": "mcp_ask", "draft_answer": "Report-like answer", "retrieved_documents": ask_result()["documents"]})
    assert result["final_action"] == "transfer"
    assert "generation_retry_count" not in result
    assert graph._route_after_verifier(result) == "finalize"


def test_failure_trace_records_actual_composed_question_and_sanitizes_credentials():
    from app.mcp_ask import McpAskError

    graph, _ = runtime(rag_mcp_token="synthetic-private-token", rag_mcp_url="https://mcp.example.test/private")
    graph.ask.ask = lambda *args, **kwargs: (_ for _ in ()).throw(McpAskError("timeout"))
    state = {"query": "Question synthetic-private-token https://mcp.example.test/private", "history": []}
    result = graph.mcp_ask(state)
    recorded = result["mcp_ask_request"]["question"]
    assert "[本轮问题数据 JSON]" in recorded and "客服" in recorded
    assert "synthetic-private-token" not in recorded and "mcp.example.test/private" not in recorded
    assert result["final_action"] == "transfer" and not result["knowledge_gap"]


@pytest.mark.parametrize("manual", [False, True])
def test_disabled_verification_returns_candidate_without_model_or_evidence_gate(manual):
    graph, records = runtime(answer_verification_enabled=False, force_manual_review=manual,
                             verification_model_name="synthetic-verifier")
    asks = []
    graph.model.complete_json = lambda prompt, query, **kwargs: decision(query) if prompt.startswith("PROMPT_ID=decision") else pytest.fail("Verification model disabled")
    graph.verifier_model.complete_json = lambda *args, **kwargs: pytest.fail("Dedicated verifier must not be called")
    graph.ask.ask = lambda question, **kwargs: (asks.append(question) or ask_result("**客服候选回复**", []))
    forbid_old_chain(graph)
    result = graph.invoke({"trace_id": "synthetic-unverified", "request": {"current_message": {"content": "Synthetic question"}}})
    assert len(asks) == 1 and result["final_action"] == "reply"
    assert result["final_answer"] == result["draft_answer"] == "客服候选回复"
    assert not result["auto_send"] and not result["knowledge_gap"]
    assert result["answer_review_required"]
    assert result["answer_evaluation"]["status"] == result["answer_evaluation"]["decision"] == "skipped"
    assert "passed" not in result["answer_evaluation"]
    assert "answer_verifier" not in result["prompt_versions"]
    node = next(row for row in records if row["node"] == "answer_verifier")
    assert node["model_requests"] == [] and node["output"]["model_execution"] == []
    summary = TraceService.response_from_state(result)["decision_summary"]["answer"]
    assert summary["verification_status"] == "skipped" and summary["review_required"]
    assert summary["verifier_decision"] == "skipped"


@pytest.mark.parametrize("state", [
    {"final_action": "transfer", "draft_answer": "Should not release"},
    {"error": {"node": "mcp_ask", "type": "timeout"}, "draft_answer": "Should not release"},
])
def test_disabled_verifier_preserves_existing_terminal_state(state):
    graph, _ = runtime(answer_verification_enabled=False)
    assert graph.answer_verifier(state) == {}


def test_disabled_verifier_does_not_return_empty_candidate():
    graph, _ = runtime(answer_verification_enabled=False)
    result = graph.answer_verifier({"draft_answer": "  "})
    assert result["final_action"] == "transfer" and result["final_answer"] == ""
    assert not result["auto_send"]


def test_disabled_verification_also_prevents_fixed_reply_auto_send():
    graph, _ = runtime(answer_verification_enabled=False, force_manual_review=False)
    result = graph.invoke({"trace_id": "synthetic-unverified-fixed", "request": {"current_message": {"content": "手机行情在哪里查"}}})
    assert result["final_action"] == "reply" and not result["auto_send"]


def test_quality_report_counts_ask_without_inventing_retrieval_scores():
    rows = [{"trace_id": "ask", "node_name": "mcp_ask", "output_json": {
        "mcp_ask_result": {"status": "completed", "duration_ms": 12, "evidence_status": "missing"},
        "retrieved_documents": []}}]
    report = build_quality_report([{"trace_id": "ask", "request_json": {}, "response_json": {}}], rows, "24h")
    assert report["items"][0]["tools"] == [{"name": "mcp.ask", "success": True, "duration_ms": 12,
                                             "result_count": 0, "error_type": ""}]
    assert report["summary"]["similarity_by_provider"] == {}
