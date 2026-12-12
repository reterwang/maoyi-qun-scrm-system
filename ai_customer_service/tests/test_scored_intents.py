"""Scored intents remain model decisions; code only filters and scopes them."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.graph import OnlineReplyGraph
from app.intent_selection import assess_intents
from app.schemas import DecisionResult
from app.trace_service import TraceService


ROOT = Path(__file__).resolve().parents[1]


def scored(name, confidence=0.9):
    return {"name": name, "confidence": confidence}


def runtime(**changes):
    return OnlineReplyGraph(Settings(_env_file=None, model_mock_mode=True, rag_mock_mode=True,
        langfuse_enabled=False, prompts_dir=ROOT / "prompts", skills_dir=ROOT / "skills", **changes), SimpleNamespace())


def decision(primary, secondary=None, **changes):
    return {"resolved_query": "Synthetic current question", "primary_intent": primary,
            "secondary_intents": secondary or [], "entities": {}, "missing_slots": [],
            "confidence": 0.82, "decision": "answer", "risk_level": "low", "reason_code": "synthetic", **changes}


@pytest.mark.parametrize("score,accepted", [(0.749, False), (0.75, True), (1.0, True)])
def test_threshold_boundary_and_input_are_unchanged(score, accepted):
    primary = scored("platform_membership")
    secondary = [scored("platform_selling", score)]
    before = deepcopy((primary, secondary))
    result = assess_intents(primary, secondary, 0.75)
    assert bool(result["secondary"]) is accepted
    assert result["primary"] == primary
    assert (primary, secondary) == before


def test_primary_business_is_not_overridden_by_secondary_business():
    graph = runtime()
    graph.model.complete_json = lambda *args, **kwargs: decision(scored("platform_membership"), [scored("price_query")])
    state = graph.understand_and_decide({"query": "Membership eligibility and where to check prices"})
    assert state["intents"] == ["platform_membership", "price_query"]
    assert state["skill_id"] == "platform_membership"
    assert state["supplementary_skills"][0]["intent"] == "price_query"
    assert state["supplementary_skills"][0]["skill_id"] == "operation_guide"
    assert state["workflow"] == "rag"


def test_low_scored_secondary_does_not_pollute_membership_requirements():
    graph = runtime()
    graph.model.complete_json = lambda *args, **kwargs: decision(scored("platform_membership", 0.94), [scored("platform_selling", 0.43)],
        resolved_query="基础会员可以在竞拍中买货吗")
    state = graph.understand_and_decide({"query": "基础会员可以在竞拍中买货吗"})
    assert state["intents"] == ["platform_membership"]
    assert state["skill_id"] == "platform_membership" and not state["supplementary_skills"]
    assert state["intent_assessment"]["excluded"][0]["reason"] == "below_threshold"
    assert state["decision_result"]["secondary_intents"][0]["name"] == "platform_selling"
    assert state["intent_confidence"] == 0.94


def test_no_intent_above_threshold_does_not_create_membership_or_force_handoff():
    graph = runtime()
    graph.model.complete_json = lambda *args, **kwargs: decision(scored("operation_guide", 0.5), [scored("platform_membership", 0.4)])
    state = graph.understand_and_decide({"query": "Synthetic current question"})
    assert state["intents"] == [] and state["intent_assessment"]["status"] == "unmatched"
    assert state["skill"] == {} and state["skill_id"] == ""
    assert state["workflow"] == "rag" and "final_action" not in state


def test_greeting_cannot_override_accepted_business_and_low_primary_can_yield():
    result = assess_intents(scored("greeting", 0.95), [scored("membership_refund", 0.91)], 0.75)
    assert result["primary"]["name"] == "membership_refund"
    assert result["secondary"][0]["name"] == "greeting"
    promoted = assess_intents(scored("platform_membership", 0.4), [scored("operation_guide", 0.9)], 0.75)
    assert promoted["primary"]["name"] == "operation_guide"


@pytest.mark.parametrize("action", ["transfer", "reject"])
def test_filter_never_overrides_terminal_policy(action):
    graph = runtime()
    graph.model.complete_json = lambda *args, **kwargs: decision(scored("price_query", 0.4), decision=action)
    result = graph.understand_and_decide({"query": "13系列什么价格", "history": [{"role": "user", "content": "Earlier"}]})
    assert result["final_action"] == action and result["workflow"] == "stop"
    assert result["final_answer"] != graph.PRICE_LOOKUP_REPLY


def test_same_name_is_deduplicated_without_merging_different_intents():
    result = assess_intents(scored("platform_membership"), [scored("platform_membership"), scored("price_query")], 0.75)
    assert [item["name"] for item in result["secondary"]] == ["price_query"]
    assert result["excluded"][0]["reason"] == "duplicate"


def test_intent_and_generation_confidence_are_distinct_in_response():
    response = TraceService.response_from_state({"intents": ["platform_membership"], "intent_confidence": 0.95,
                                                "generation_confidence": 0.71, "confidence": 0.71,
                                                "final_action": "reply", "final_answer": "Synthetic answer"})
    assert response["confidence"] == 0.71
    assert response["decision_summary"]["intent"]["confidence"] == 0.95
    assert response["decision_summary"]["answer"]["confidence"] == 0.71


def test_supplementary_requirements_and_scope_are_projected_without_ids():
    graph = runtime()
    captured = []
    graph.model.complete_json = lambda prompt, query, **kwargs: (captured.extend(kwargs["messages"]) or {"reply": "Synthetic answer", "confidence": 0.9})
    assessment = assess_intents(scored("platform_membership"), [scored("price_query")], 0.75)
    profile = graph._business_profile(["platform_membership", "price_query"])
    graph.answer_generator({"query": "Both requests", "intent_assessment": assessment, **profile})
    refs = json.loads(captured[-2]["content"].split("\n", 1)[1])
    assert refs["intent_scope"]["secondary"] == [scored("price_query")]
    assert refs["supplementary_skills"][0]["intent"] == "price_query"
    assert set(refs["supplementary_skills"][0]) == {"intent", "skill"}
    assert "status" not in refs["supplementary_skills"][0]["skill"]


def test_real_multiple_intents_keep_evidence_from_every_query():
    graph = runtime()
    graph.rag.search = lambda query: [{"document_id": query + str(index), "content": query, "backend": "weknora_mcp"}
                                      for index in range(6)]
    result = graph._retrieve_documents({"query": "Two requests", "intents": ["platform_membership", "price_query"],
                                       "rewritten_queries": ["all", "membership", "prices"]})
    assert len(result["retrieved_documents"]) == 10
    assert {item["content"] for item in result["retrieved_documents"]} == {"all", "membership", "prices"}
    assert [item["retained_count"] for item in result["retrieval_diagnostics"]] == [4, 3, 3]


def test_verifier_routes_to_dedicated_client_without_changing_generator():
    graph = runtime(verification_model_name="synthetic-verifier")
    calls = []
    graph.model.complete_json = lambda *args, **kwargs: (calls.append("generation") or {"reply": "Synthetic", "confidence": 0.9})
    graph.verifier_model.complete_json = lambda *args, **kwargs: (calls.append("verification") or {"decision": "publish", "passed": True, "risk_level": "low", "reason": "Synthetic"})
    state = {"query": "Synthetic"}
    state.update(graph.answer_generator(state))
    assert graph.answer_verifier(state)["final_action"] == "reply"
    assert calls == ["generation", "verification"]
