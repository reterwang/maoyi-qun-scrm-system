"""Search business rules before asking applicability questions; synthetic evidence only."""
from copy import deepcopy
from types import SimpleNamespace
import json

import pytest

from app.config import Settings
from app.graph import OnlineReplyGraph


@pytest.fixture
def graph():
    nodes = []
    service = OnlineReplyGraph(Settings(_env_file=None, model_mock_mode=True, rag_mock_mode=True,
                                       langfuse_enabled=False, force_manual_review=False),
                               SimpleNamespace(record_node=lambda trace, seq, name, before, out, started, *args, **kwargs: nodes.append(name)))
    service.saved_nodes = nodes
    return service


def front(query, **values):
    return {"resolved_query": query, "primary_intent": {"name": "transaction_dispute", "confidence": 0.9}, "confidence": 0.9,
            "decision": "clarify", "clarification_type": "business_condition", "risk_level": "low",
            "reason_code": "condition_unconfirmed", "allowed_scope": "general_only",
            "missing_slots": ["transaction_type"], "clarifying_question": "请先说明交易类型", **values}


def evidence_state(**values):
    return {"query": "退货运费谁承担", "resolved_query": "退货运费谁承担", "entities": {},
            "retrieved_documents": [{"document_id": "rule-1", "content": "演示规则：质量问题的退货运费由卖家承担；其他原因由买家承担。"}],
            "retrieval_retry_count": 0, "generation_retry_count": 0, **values}


def clarification(**values):
    return {"clarifying_question": "请问退货是否因商品质量问题？", "clarification_field": "return_reason",
            "clarification_evidence": [{"document_id": "rule-1", "quote": "质量问题的退货运费由卖家承担；其他原因由买家承担。"}], **values}


def test_freight_question_reaches_retrieval_before_any_business_clarification(graph):
    query = "如果购买后退货退款，退货的运费谁承担"
    calls, searches = [], []
    answer = "演示规则中，质量问题由卖家承担，其他原因由买家承担。"

    def complete(prompt, user, *, messages=None):
        marker = prompt.splitlines()[0]
        calls.append(marker)
        refs = json.loads(messages[-2]["content"].split("\n", 1)[1])
        if marker == "PROMPT_ID=decision":
            return front(query)
        if marker == "PROMPT_ID=retrieval_grader":
            assert refs["missing_slots"] == ["transaction_type"]
            assert searches == [query]
            return {"sufficient": True, "coverage": "full", "conflict": False, "retry": False,
                    "recommended_action": "answer", "reason": "资料可直接分条件说明"}
        if marker == "PROMPT_ID=answer_generator":
            return {"reply": answer, "confidence": 0.9}
        if marker == "PROMPT_ID=answer_verifier":
            return {"passed": True, "decision": "publish", "risk_level": "low", "reason": "有演示依据"}
        raise AssertionError(marker)

    graph.model.complete_json = complete
    graph.rag.search = lambda q: searches.append(q) or evidence_state()["retrieved_documents"]
    request = {"conversation": {}, "sender": {}, "current_message": {"content": query},
               "recent_messages": [{"direction": "inbound", "content": "在自由市场卖货需要会员吗"}]}
    result = graph.invoke({"trace_id": "synthetic-freight", "request": request})
    assert result["final_action"] == "reply" and result["final_answer"] == answer
    assert result["workflow"] == "rag"
    assert result["missing_slots"] == ["transaction_type"]
    assert result["decision_result"]["decision"] == "limited_answer"
    assert result["decision_result"]["clarifying_question"] == ""
    assert graph.saved_nodes.index("retrieval") < graph.saved_nodes.index("answer_generator")
    assert calls == ["PROMPT_ID=decision", "PROMPT_ID=retrieval_grader",
                     "PROMPT_ID=answer_generator", "PROMPT_ID=answer_verifier"]
    assert result["rewritten_queries"] == [query]
    assert result["query_planner_diagnostics"]["source"] == "direct"
    assert result["query_planner_diagnostics"]["round"] == 0


@pytest.mark.parametrize("query,slot", [("怎么取消订单", "order_type"), ("报价后退货怎么处理", "transaction_type")])
def test_fixed_business_missing_type_continues_without_a_model_question(graph, query, slot):
    graph.model.complete_json = lambda *args, **kwargs: pytest.fail("fixed understanding must not call a model")
    result = graph.understand_and_decide({"query": query})
    assert result["workflow"] == "rag" and "final_action" not in result
    assert result["answer_level"] == "limited" and slot in result["missing_slots"]
    assert result["boundary_result"]["clarifying_question"] == ""


@pytest.mark.parametrize("kind,expected", [("request", "clarify"), ("business_condition", None), ("none", None)])
def test_only_unresolved_request_can_clarify_before_retrieval(graph, kind, expected):
    graph.model.complete_json = lambda *args, **kwargs: front(
        "这个怎么办", primary_intent={"name": "unclear", "confidence": 0.9}, clarification_type=kind,
        clarifying_question="您指的是哪个功能的问题？", clarification_field="referent",
        clarification_reason="需要确定指代对象才能检索", clarification_context=[{"source": "current", "quote": "这个怎么办"}])
    result = graph.understand_and_decide({"query": "这个怎么办"})
    assert result.get("final_action") == expected
    assert result["workflow"] == ("stop" if expected else "rag")


@pytest.mark.parametrize("action", ["transfer", "reject"])
def test_terminal_permission_and_scope_decisions_still_stop(graph, action):
    graph.model.complete_json = lambda *args, **kwargs: front("请代办演示事项", decision=action, clarification_type="none")
    result = graph.understand_and_decide({"query": "请代办演示事项"})
    assert result["final_action"] == action and result["workflow"] == "stop"


def test_supported_post_retrieval_question_has_priority_over_sufficient_default(graph):
    result = {"sufficient": True, "conflict": False, "retry": False, "recommended_action": "clarify",
              "reason": "具体承担方取决于退货原因", **clarification()}
    graph.model.complete_json = lambda *args, **kwargs: result
    output = graph.retrieval_grader(evidence_state())
    assert output["final_action"] == "clarify"
    assert output["final_answer"] == clarification()["clarifying_question"]
    assert output["retrieval_evaluation"]["coverage"] == "partial"
    assert output["retrieval_evaluation"]["sufficient"] is False
    assert output["knowledge_gap"] is False


@pytest.mark.parametrize("change", [
    {"clarification_evidence": []},
    {"clarification_evidence": [{"document_id": "unknown", "quote": "质量问题"}]},
    {"clarification_evidence": [{"document_id": "rule-1", "quote": "不存在的规则"}]},
    {"clarification_field": ""}, {"clarifying_question": ""},
])
def test_unsupported_partial_business_questions_retry_once_then_transfer(graph, change):
    result = {"sufficient": False, "coverage": "partial", "conflict": False, "retry": False,
              "recommended_action": "clarify", "reason": "演示", **clarification(**change)}
    graph.model.complete_json = lambda *args, **kwargs: result
    output = graph.retrieval_grader(evidence_state())
    assert "final_action" not in output
    assert output["knowledge_gap"] is False
    assert output["retrieval_retry_count"] == 1
    output = graph.retrieval_grader(evidence_state(retrieval_retry_count=1))
    assert output["final_action"] == "transfer" and output["final_answer"] == ""


def test_known_condition_is_not_asked_again(graph):
    question = clarification()
    state = evidence_state(entities={"return_reason": "质量问题"})
    assert graph._has_clarification_evidence(question, state) is False


def test_no_knowledge_retries_once_before_transferring_and_recording_gap(graph):
    graph.model.complete_json = lambda *args, **kwargs: {"sufficient": False, "coverage": "none", "conflict": False,
        "retry": False, "recommended_action": "clarify", "reason": "没有相关规则", **clarification()}
    result = graph.retrieval_grader(evidence_state(retrieved_documents=[]))
    assert result["knowledge_gap"] is False and "final_action" not in result
    assert result["retrieval_retry_count"] == 1
    assert result["retrieval_evaluation"]["recommended_action"] == "retry"
    result = graph.retrieval_grader(evidence_state(retrieved_documents=[], retrieval_retry_count=1))
    assert result["knowledge_gap"] is True and result["final_action"] == "transfer"
    assert result["final_answer"] == ""


@pytest.mark.parametrize("supported", [True, False])
def test_generator_question_requires_real_retrieved_quote(graph, supported):
    payload = {"reply": "", "confidence": 0.8, **clarification(clarification_evidence=clarification()["clarification_evidence"] if supported else [])}
    graph.model.complete_json = lambda *args, **kwargs: payload
    result = graph.answer_generator(evidence_state())
    assert result["final_action"] == ("clarify" if supported else "transfer")
    if not supported:
        assert result["final_answer"] == ""


def test_verifier_without_question_evidence_cannot_emit_guessed_options(graph):
    graph.model.complete_json = lambda *args, **kwargs: {"passed": False, "decision": "clarify", "risk_level": "low",
        "reason": "猜测的业务条件", "clarifying_question": "请问是某交易类型吗"}
    state = evidence_state(draft_answer="演示回答")
    result = graph.answer_verifier(state)
    assert result["generation_retry_count"] == 1 and "final_action" not in result
    state["generation_retry_count"] = graph.settings.generation_max_retries
    result = graph.answer_verifier(state)
    assert result["final_action"] == "transfer" and result["final_answer"] == ""


def test_verifier_can_ask_one_supported_question(graph):
    graph.model.complete_json = lambda *args, **kwargs: {"passed": False, "decision": "clarify", "risk_level": "low",
        "reason": "依据表明退货原因影响承担方", **clarification()}
    result = graph.answer_verifier(evidence_state(draft_answer="需要确认退货原因"))
    assert result["final_action"] == "clarify"
    assert result["final_answer"] == clarification()["clarifying_question"]
