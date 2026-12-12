"""Focused contracts for one front decision and deterministic workflow routing."""

from pathlib import Path

from pydantic import ValidationError
import pytest

from app.config import Settings
from app.flow_spec import EDGES, GRAPH_VERSION, NODE_IDS
from app.graph import OnlineReplyGraph, RUNTIME_GRAPH_VERSION
from app.model_service import ModelService
from app.schemas import DecisionResult


BASE_DIR = Path(__file__).resolve().parent.parent


class Trace:
    def __init__(self):
        self.nodes = []

    def record_node(self, trace_id, sequence, name, before, output, started, error=None, **kwargs):
        self.nodes.append((name, output, error))


def request(query, **overrides):
    payload = {
        "conversation": {"conversation_id": "synthetic-session"},
        "sender": {"sender_id": "synthetic-user"},
        "current_message": {"content": query, "is_followup": False},
        "recent_messages": [],
        "active_issue": None,
    }
    payload.update(overrides)
    return payload


def decision(query="会员费用如何计算", intent="platform_membership", **overrides):
    payload = {
        "resolved_query": query,
        "primary_intent": {"name": intent, "confidence": 0.9},
        "secondary_intents": [],
        "entities": {},
        "missing_slots": [],
        "confidence": 0.9,
        "decision": "answer",
        "risk_level": "low",
        "reason_code": "synthetic_policy",
        "allowed_scope": "full",
        "clarifying_question": "",
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def graph():
    settings = Settings(
        _env_file=None, model_mock_mode=True, rag_mock_mode=True,
        langfuse_enabled=False, force_manual_review=False, graph_version="1.3.1",
        prompts_dir=BASE_DIR / "prompts", skills_dir=BASE_DIR / "skills",
    )
    graph = OnlineReplyGraph(settings, Trace())
    graph.rag.search = lambda _: [{"document_id": "synthetic-doc", "content": "合成规则说明。"}]
    return graph


def install_model(graph, front_result):
    calls = []

    def complete(prompt, query, *, messages=None):
        marker = prompt.splitlines()[0].strip()
        calls.append((marker, query, prompt))
        if marker == "PROMPT_ID=decision":
            return front_result
        return ModelService._mock_response(prompt, query, messages=messages)

    graph.model.complete_json = complete
    return calls


def test_graph_and_active_prompt_contract(graph):
    assert RUNTIME_GRAPH_VERSION == GRAPH_VERSION == "2.0.0"
    assert len(NODE_IDS) == 9 and len(EDGES) == 18
    assert "understand_and_decide" in NODE_IDS
    assert not {"event_understanding", "boundary", "skill_router"} & set(NODE_IDS)
    fields = DecisionResult.model_fields
    assert set(fields) == {"resolved_query", "primary_intent", "secondary_intents", "entities", "missing_slots",
                           "confidence", "decision", "risk_level", "reason_code", "allowed_scope", "clarifying_question",
                           "clarification_type", "clarification_field", "clarification_reason", "clarification_history",
                           "clarification_context"}
    validated = DecisionResult.model_validate(decision(confidence=0.6, secondary_intents=[
        {"name": "platform_selling", "confidence": 0.85},
    ]))
    assert validated.clarification_type == "none"
    assert validated.primary_intent.model_dump() == {"name": "platform_membership", "confidence": 0.9}
    assert [intent.model_dump() for intent in validated.secondary_intents] == [
        {"name": "platform_selling", "confidence": 0.85},
    ]
    assert validated.confidence == 0.6
    for field, value, location in [
        ("primary_intent", {"name": "platform_membership", "confidence": -0.1}, ("primary_intent", "confidence")),
        ("primary_intent", {"name": "platform_membership", "confidence": 1.1}, ("primary_intent", "confidence")),
        ("secondary_intents", [{"name": "platform_selling", "confidence": -0.1}], ("secondary_intents", 0, "confidence")),
        ("secondary_intents", [{"name": "platform_selling", "confidence": 1.1}], ("secondary_intents", 0, "confidence")),
    ]:
        with pytest.raises(ValidationError) as error:
            DecisionResult.model_validate(decision(**{field: value}))
        assert error.value.errors()[0]["loc"] == location
    loaded = graph.load_context({"request": request("会员费用如何计算")})
    assert loaded["graph_version"] == "2.0.0"
    assert set(loaded["prompt_versions"]) == {"decision", "query_planner", "retrieval_grader", "answer_generator", "answer_verifier"}


def test_one_front_model_call_and_one_combined_trace_node(graph):
    calls = install_model(graph, decision())
    result = graph.invoke({"trace_id": "synthetic-trace", "request": request("会员费用如何计算")})
    markers = [call[0] for call in calls]
    assert markers == ["PROMPT_ID=decision", "PROMPT_ID=retrieval_grader",
                       "PROMPT_ID=answer_generator", "PROMPT_ID=answer_verifier"]
    assert result["rewritten_queries"] == ["会员费用如何计算"]
    assert result["query_planner_diagnostics"]["source"] == "direct"
    assert result["query_planner_diagnostics"]["round"] == 0
    assert [node[0] for node in graph.trace_service.nodes].count("understand_and_decide") == 1
    assert result["decision_source"] == "model" and result["workflow"] == "rag"
    assert result["final_action"] == "reply"
    assert result["boundary_result"]["reason_code"] == "synthetic_policy"


@pytest.mark.parametrize("query,action,intent,missing", [
    ("13系列现在什么价格", "reply", "price_query", []),
    ("跟我交易的买家不打款，我要投诉", "reply", "complaint_registration", []),
    ("怎么取消订单", None, "cancel_order", ["order_type"]),
    ("抢单大厅订单怎么取消", None, "cancel_order", []),
    ("他还不在平台报价，让他退货，他让我发地址", None, "transaction_dispute", ["transaction_type"]),
    ("你们是干什么的", None, "platform_introduction", []),
])
def test_standalone_fixed_front_paths_make_zero_model_calls(graph, query, action, intent, missing):
    graph.model.complete_json = lambda *_, **kwargs: pytest.fail("standalone shortcut must not call a model")
    result = graph.understand_and_decide({"query": query, "request": request(query)})
    assert result["intents"] == [intent]
    assert result["missing_slots"] == missing
    assert result.get("final_action") == action
    assert result["decision_source"] == "fixed"
    assert result["workflow"] == ("stop" if action else "rag")
    if missing:
        assert result["answer_level"] == "limited"
        assert result["boundary_result"]["allowed_scope"] == "general_only"
        assert result["boundary_result"]["clarifying_question"] == ""
        assert "final_answer" not in result


@pytest.mark.parametrize("intent,secondary,entities,missing,expected", [
    ("greeting", [], {}, [], "direct"),
    ("greeting", [{"name": "greeting", "confidence": 0.9}], {}, [], "direct"),
    ("greeting", [{"name": "membership_refund", "confidence": 0.9}], {}, [], "rag"),
    ("platform_membership", [{"name": "greeting", "confidence": 0.9}], {}, [], "rag"),
    ("greeting", [], {"order_type": "自由市场"}, [], "rag"),
    ("greeting", [], {}, ["fee_type"], "rag"),
    ("unclear", [], {}, [], "rag"),
    ("unrecognized_existing_value", [], {}, [], "rag"),
])
def test_workflow_uses_all_intents_and_slots(graph, intent, secondary, entities, missing, expected):
    calls = install_model(graph, decision(intent=intent, secondary_intents=secondary, entities=entities, missing_slots=missing))
    result = graph.understand_and_decide({"query": "你好，费用这事", "request": request("你好，费用这事")})
    assert result["workflow"] == expected
    assessment = result["intent_assessment"]
    expected_names = list(dict.fromkeys([intent, *(item["name"] for item in secondary)]))
    business = [name for name in expected_names if name != "greeting"]
    primary = business[0] if business else expected_names[0]
    assert result["intents"] == [primary, *(name for name in expected_names if name != primary)]
    assert assessment["primary"] == {"name": primary, "confidence": 0.9}
    assert result["intent_confidence"] == 0.9
    assert assessment["raw_primary"] == {"name": intent, "confidence": 0.9}
    assert assessment["raw_secondary"] == secondary
    assert [call[0] for call in calls] == ["PROMPT_ID=decision"]
    assert graph._route_after_decision({**result, "skill_id": "general_no_rag"}) == (
        "answer_generator" if expected == "direct" else "query_planner")


def test_pure_greeting_still_calls_combined_model_before_direct_generation(graph):
    calls = install_model(graph, decision("你好", "greeting"))
    graph.rag.search = lambda _: pytest.fail("pure greeting must skip retrieval")
    result = graph.invoke({"trace_id": "synthetic-greeting", "request": request("你好")})
    assert [call[0] for call in calls] == ["PROMPT_ID=decision", "PROMPT_ID=answer_generator", "PROMPT_ID=answer_verifier"]
    assert result["workflow"] == "direct"


@pytest.mark.parametrize("context", [
    {"active_issue": {"resolved_query": "自由市场订单怎么取消", "entities": {"order_type": "自由市场"}}},
    {"recent_messages": [{"direction": "in", "content": "自由市场订单怎么取消"}]},
    {"current_message": {"content": "怎么取消订单", "is_followup": True}},
])
def test_context_forces_model_first_and_preserves_known_slots(graph, context):
    payload = request("怎么取消订单", **context)
    calls = install_model(graph, decision("怎么取消订单", "cancel_order", entities={"order_type": "自由市场"},
                                          decision="limited_answer", allowed_scope="general_only"))
    result = graph.understand_and_decide({"query": "怎么取消订单", "request": payload})
    assert len(calls) == 1 and calls[0][0] == "PROMPT_ID=decision"
    assert result["entities"] == {"order_type": "自由市场"}
    assert result["missing_slots"] == []
    assert result["workflow"] == "rag" and "final_action" not in result


def test_model_resolves_followup_before_fixed_handling(graph):
    payload = request("抢单大厅的", active_issue={"resolved_query": "怎么取消订单"})
    calls = install_model(graph, decision("抢单大厅订单怎么取消", "cancel_order", entities={"order_type": "抢单大厅"}))
    result = graph.understand_and_decide({"query": "抢单大厅的", "request": payload})
    assert calls[0][1] == "抢单大厅的"
    assert result["resolved_query"] == "抢单大厅订单怎么取消"
    assert result["entities"] == {"order_type": "抢单大厅"}
    assert result["answer_level"] == "limited" and result["workflow"] == "rag"
    assert graph.query_planner(result)["rewritten_queries"] == ["抢单大厅订单怎么取消"]
    assert [call[0] for call in calls] == ["PROMPT_ID=decision"]


@pytest.mark.parametrize("action", ["clarify", "transfer", "reject"])
def test_terminal_model_decision_wins_over_fixed_price_reply(graph, action):
    calls = install_model(graph, decision("13系列现在什么价格", "price_query", decision=action,
                                          reason_code="model_terminal", clarifying_question="请说明您希望了解哪个问题",
                                          clarification_type="request" if action == "clarify" else "none",
                                          clarification_field="referent", clarification_reason="需要确认指代对象",
                                          clarification_context=[{"source": "current", "quote": "13系列"}]))
    payload = request("13系列现在什么价格", recent_messages=[{"content": "上个问题"}])
    result = graph.understand_and_decide({"query": "13系列现在什么价格", "request": payload})
    assert len(calls) == 1
    assert result["final_action"] == action and result["workflow"] == "stop"
    assert result["boundary_result"]["reason_code"] == "model_terminal"
    assert "AI查价" not in result["final_answer"]


@pytest.mark.parametrize("query,intent,secondary", [
    ("13系列什么价格，会员退款怎么操作", "price_query", [{"name": "membership_refund", "confidence": 0.9}]),
    ("怎么取消订单并退款", "cancel_order", [{"name": "order_process", "confidence": 0.9}]),
    ("你好，会员退款流程是什么", "greeting", [{"name": "membership_refund", "confidence": 0.9}]),
    ("会员收费以及平台卖货流程", "platform_membership", [{"name": "platform_selling", "confidence": 0.9}]),
])
def test_mixed_business_turn_preserves_all_intents_and_planner_scope(graph, query, intent, secondary):
    calls = install_model(graph, decision(query, intent, secondary_intents=secondary))
    result = graph.understand_and_decide({"query": query, "request": request(query)})
    assert len(calls) == 1 and result["decision_source"] == "model"
    assert result["workflow"] == "rag" and "final_action" not in result
    expected_names = [intent, *(item["name"] for item in secondary)]
    if intent == "greeting":
        expected_names = [*expected_names[1:], "greeting"]
    assert result["intents"] == expected_names
    assert result["intent_assessment"]["primary"] == {"name": expected_names[0], "confidence": 0.9}
    assert result["intent_assessment"]["raw_secondary"] == secondary
    if intent == "platform_membership":
        assert result["skill_id"] == "platform_membership"
        assert result["supplementary_skills"] == [{
            "intent": "platform_selling", "skill_id": "operation_guide",
            "skill_version": graph.skills.get("operation_guide")["version"],
            "skill": graph.skills.get("operation_guide"),
        }]
    elif intent == "greeting":
        assert result["skill_id"] == "transaction_risk"
        assert result["supplementary_skills"] == []
    planned = graph.query_planner(result)
    assert [call[0] for call in calls] == ["PROMPT_ID=decision"]
    assert planned["rewritten_queries"] == [query]
    assert planned["query_planner_diagnostics"]["source"] == "direct"
    assert planned["query_planner_diagnostics"]["round"] == 0
    assert planned["retrieval_scope"] == ""


@pytest.mark.parametrize("before", [
    {"final_action": "transfer", "final_answer": "", "needs_handoff": True},
    {"error": {"type": "SyntheticFailure"}},
])
def test_preexisting_terminal_state_never_calls_model(graph, before):
    graph.model.complete_json = lambda *_, **kwargs: pytest.fail("terminal state must stop before the model")
    state = {"query": "13系列什么价格", **before}
    result = graph.understand_and_decide(state)
    assert result == {**state, "workflow": "stop"}
    assert graph._route_after_decision(result) == "finalize"


@pytest.mark.parametrize("malformed", [{}, {"decision": "unknown"}, decision(skill_id="operation_guide"),
                                        decision(confidence=2), decision(secondary_intents="greeting"),
                                        decision(primary_intent="platform_membership"), decision(secondary_intents=["greeting"]),
                                        decision(primary_intent={"name": "   ", "confidence": 0.9}),
                                        decision(resolved_query="   "), decision(primary_intent="   "), decision(reason_code="   ")])
def test_malformed_decision_fails_closed_once(graph, malformed):
    calls = install_model(graph, malformed)
    result = graph.invoke({"trace_id": "synthetic-malformed", "request": request("会员费用如何计算")})
    assert [call[0] for call in calls] == ["PROMPT_ID=decision"]
    assert result["workflow"] == "stop" and result["final_action"] == "transfer"
    assert result["final_answer"] == "" and result["auto_send"] is False
    assert result["error"]["node"] == "understand_and_decide"
    assert result["error"]["type"] == "ValidationError"


def test_no_knowledge_captures_gap_and_cannot_auto_send(graph):
    calls = install_model(graph, decision())
    original = graph.model.complete_json

    def complete(prompt, query, *, messages=None):
        marker = prompt.splitlines()[0].strip()
        if marker in {"PROMPT_ID=retrieval_grader", "PROMPT_ID=query_planner"}:
            calls.append((marker, query, prompt))
        if marker == "PROMPT_ID=retrieval_grader":
            return {"sufficient": False, "conflict": False, "retry": False, "coverage": "none",
                    "recommended_action": "transfer", "reason": "synthetic knowledge gap"}
        if marker == "PROMPT_ID=query_planner":
            return {"rewritten_queries": ["会员费用规则适用范围"]}
        return original(prompt, query, messages=messages)

    graph.model.complete_json = complete
    searches = []
    graph.rag.search = lambda query: searches.append(query) or []
    result = graph.invoke({"trace_id": "synthetic-gap", "request": request("会员费用如何计算")})
    assert result["knowledge_gap"] is True and result["knowledge_gap_reason"] == "synthetic knowledge gap"
    assert result["final_action"] == "transfer" and result["final_answer"] == ""
    assert result["needs_human_operator"] is True and result["auto_send"] is False
    assert [call[0] for call in calls] == ["PROMPT_ID=decision", "PROMPT_ID=retrieval_grader",
                                         "PROMPT_ID=query_planner", "PROMPT_ID=retrieval_grader"]
    assert searches == ["会员费用如何计算", "会员费用规则适用范围"]
    first_grade = next(output for name, output, _ in graph.trace_service.nodes if name == "retrieval_grader")
    assert first_grade["knowledge_gap"] is False and "final_action" not in first_grade
    assert first_grade["retrieval_retry_count"] == 1
    assert result["retrieval_retry_count"] == 1


@pytest.mark.parametrize("manual,risk,handoff,expected", [
    (False, "low", False, True), (True, "low", False, False),
    (False, "medium", False, False), (False, "high", False, False), (False, "low", True, False),
])
def test_existing_send_constraints_survive_combined_routing(graph, manual, risk, handoff, expected):
    graph.settings.force_manual_review = manual
    result = graph.finalize({"final_action": "reply", "final_answer": "合成答复", "risk_level": risk,
                             "needs_handoff": handoff, "confidence": 0.9})
    assert result["auto_send"] is expected
