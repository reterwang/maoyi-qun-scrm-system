"""Request understanding can clarify without business knowledge; synthetic inputs only."""
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.graph import OnlineReplyGraph


@pytest.fixture
def graph():
    return OnlineReplyGraph(Settings(_env_file=None, model_mock_mode=True, rag_mock_mode=True,
                                    langfuse_enabled=False, force_manual_review=True),
                            SimpleNamespace(record_node=lambda *args, **kwargs: None))


def state(**changes):
    return {"query": "这个不行", "resolved_query": "这个不行", "entities": {}, "history": [],
            "retrieved_documents": [], "retrieval_retry_count": 0, "generation_retry_count": 0,
            "risk_level": "low", **changes}


def request_question(**changes):
    return {"clarification_type": "request", "clarification_field": "referent",
            "clarifying_question": "您说不行的是哪个功能？",
            "clarification_reason": "当前没有指出问题对象，确认功能后才能确定检索目标",
            "clarification_history": "new", "clarification_context": [{"source": "current", "quote": "这个不行"}],
            **changes}


def grade(**changes):
    return {"sufficient": False, "coverage": "none", "conflict": False, "retry": False,
            "recommended_action": "clarify", "reason": "尚不明确本轮问题对象", **request_question(), **changes}


def test_unresolved_request_can_clarify_after_zero_knowledge_without_inventing_coverage(graph):
    graph.model.complete_json = lambda *args, **kwargs: grade()
    result = graph.retrieval_grader(state())
    assert result["final_action"] == "clarify"
    assert result["final_answer"] == request_question()["clarifying_question"]
    assert result["knowledge_gap"] is False and result["knowledge_gap_reason"] == ""
    assert result["retrieval_evaluation"]["coverage"] == "none"
    assert result["retrieval_evaluation"]["sufficient"] is False
    assert result["clarification_result"]["allowed"] is True
    assert result["needs_human_operator"] is False


@pytest.mark.parametrize("node", ["front", "generator", "verifier"])
def test_all_nodes_support_the_same_request_clarification(graph, node):
    payload = request_question()
    if node == "front":
        graph.model.complete_json = lambda *args, **kwargs: {
            "resolved_query": "这个不行", "primary_intent": {"name": "unclear", "confidence": 0.9}, "confidence": 0.8,
            "decision": "clarify", "risk_level": "low", "reason_code": "request_unclear", **payload,
        }
        result = graph.understand_and_decide(state())
        assert result["workflow"] == "stop"
    elif node == "generator":
        graph.model.complete_json = lambda *args, **kwargs: {"reply": "", "confidence": 0.8, **payload}
        result = graph.answer_generator(state())
    else:
        graph.model.complete_json = lambda *args, **kwargs: {
            "decision": "clarify", "passed": False, "risk_level": "low", "reason": "request_unclear", **payload,
        }
        result = graph.answer_verifier(state(draft_answer="unreliable draft"))
    assert result["final_action"] == "clarify"
    assert result["final_answer"] == payload["clarifying_question"]
    assert result["clarification_result"]["type"] == "request"


@pytest.mark.parametrize("change", [
    {"clarification_field": "order_type"}, {"clarification_field": "phone_number"},
    {"clarification_field": ""}, {"clarification_reason": ""}, {"clarifying_question": ""},
    {"clarifying_question": "在哪个页面？有什么报错？"},
    {"clarification_context": []}, {"clarification_context": [{"source": "current", "quote": "invented"}]},
])
def test_request_label_cannot_bypass_missing_context_or_business_evidence(graph, change):
    result = graph._clarification_check(request_question(**change), state())
    assert result["allowed"] is False


@pytest.mark.parametrize("known", [False, 0, "会员页面", "无报错"])
def test_known_request_fields_and_aliases_are_not_asked_again(graph, known):
    question = request_question(clarification_field="operation_context")
    result = graph._clarification_check(question, state(entities={"page": known}))
    assert result["allowed"] is False and result["reason"] == "already_known"


@pytest.mark.parametrize("known", [False, 0, "质量问题"])
def test_business_evidence_does_not_reask_false_or_zero_fields(graph, known):
    question = {"clarification_type": "business_condition", "clarification_field": "return_reason",
                "clarifying_question": "是质量问题导致退货吗？",
                "clarification_evidence": [{"document_id": "rule", "quote": "质量问题退货由卖方承担运费"}]}
    value = state(entities={"return_reason": known}, retrieved_documents=[
        {"document_id": "rule", "content": "质量问题退货由卖方承担运费"}])
    assert graph._has_clarification_evidence(question, value) is False
    assert graph._clarification_check(question, value)["allowed"] is False


@pytest.mark.parametrize("context", ["same_question", "semantic_asked", "explicit_field"])
def test_same_gap_without_new_information_does_not_repeat_or_retry(graph, context):
    payload = grade()
    value = state(history=[{"role": "assistant", "content": request_question()["clarifying_question"]},
                           {"role": "user", "content": "还是不行"}])
    if context == "semantic_asked":
        value["history"][0]["content"] = "哪个位置有问题？"
        payload["clarification_history"] = "asked"
    elif context == "explicit_field":
        value["history"] = []
        value["request"] = {"active_issue": {"asked_clarification_fields": ["referent"]}}
    graph.model.complete_json = lambda *args, **kwargs: payload
    result = graph.retrieval_grader(value)
    assert result["final_action"] == "transfer"
    assert result["final_answer"] == ""
    assert result["clarification_result"]["reason"] == "already_asked"
    assert "retrieval_retry_count" not in result
    assert result["knowledge_gap"] is False


def test_semantic_answered_history_does_not_reask(graph):
    result = graph._clarification_check(request_question(clarification_history="answered"), state())
    assert not result["allowed"] and result["reason"] == "already_known"


@pytest.mark.parametrize("changes", [
    {"risk_level": "high"}, {"error": {"type": "synthetic"}}, {"needs_handoff": True},
    {"boundary_result": {"decision": "transfer"}}, {"retrieval_evaluation": {"conflict": True}},
    {"retrieval_diagnostics": [{"degraded": True}]},
])
def test_request_clarification_never_bypasses_terminal_or_backend_failures(graph, changes):
    assert not graph._clarification_check(request_question(), state(**changes))["allowed"]


def test_manual_permission_request_cannot_be_bypassed_by_clarification(graph):
    graph.model.complete_json = lambda *args, **kwargs: grade(requires_human=True)
    result = graph.retrieval_grader(state())
    assert result["final_action"] == "transfer" and not result["knowledge_gap"]
    assert result["clarification_result"]["allowed"] is False
    assert "retrieval_retry_count" not in result


def test_conflicting_knowledge_cannot_be_bypassed_by_request_label(graph):
    graph.model.complete_json = lambda *args, **kwargs: grade(conflict=True)
    result = graph.retrieval_grader(state(retrieval_retry_count=graph.settings.rag_max_retries))
    assert result["final_action"] == "transfer"
    assert result["clarification_result"]["allowed"] is False


def test_clear_question_without_knowledge_is_still_a_gap_not_a_request_clarification(graph):
    graph.model.complete_json = lambda *args, **kwargs: {
        "sufficient": False, "coverage": "none", "conflict": False, "retry": False,
        "recommended_action": "retry", "reason": "没有该会员规则", "clarification_type": "none",
    }
    first = graph.retrieval_grader(state(query="基础会员能不能竞拍买货", resolved_query="基础会员能不能竞拍买货"))
    assert not first["knowledge_gap"] and first["retrieval_retry_count"] == 1
    assert "clarification_result" not in first and "final_action" not in first
    result = graph.retrieval_grader(state(query="基础会员能不能竞拍买货", resolved_query="基础会员能不能竞拍买货", retrieval_retry_count=1))
    assert result["knowledge_gap"] is True and result["final_action"] == "transfer"
    assert result["final_answer"] == ""


def test_legacy_business_clarification_still_requires_real_document_quotes(graph):
    payload = {"clarification_field": "return_reason", "clarifying_question": "是质量问题导致退货吗？",
               "clarification_evidence": [{"document_id": "rule", "quote": "质量问题由卖家承担"}]}
    value = state(retrieved_documents=[{"document_id": "rule", "content": "质量问题由卖家承担退货运费"}])
    assert graph._clarification_check(payload, value)["allowed"] is True
    payload["clarification_evidence"] = []
    assert graph._clarification_check(payload, value)["allowed"] is False


def test_history_context_supports_specific_operation_clarification(graph):
    payload = request_question(clarification_field="observed_behavior",
                               clarification_context=[{"source": "history", "quote": "点进去没有成功"}])
    value = state(history=[{"role": "user", "content": "我点进去没有成功"}])
    assert graph._clarification_check(payload, value)["allowed"] is True
