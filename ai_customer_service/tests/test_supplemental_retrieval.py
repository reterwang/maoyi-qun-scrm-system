"""First-pass direct retrieval and bounded gap-driven supplementary search."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import json

import pytest

from app.config import Settings
from app.graph import OnlineReplyGraph
from app.trace_service import TraceService


ROOT = Path(__file__).resolve().parents[1]


def runtime(**changes):
    return OnlineReplyGraph(Settings(_env_file=None, model_mock_mode=True, rag_mock_mode=True, langfuse_enabled=False,
        prompts_dir=ROOT / "prompts", skills_dir=ROOT / "skills", **changes), SimpleNamespace())


def grade(coverage="none", **changes):
    return {"sufficient": coverage == "full", "coverage": coverage, "conflict": False, "retry": False,
            "recommended_action": "answer" if coverage == "full" else "limited_answer" if coverage == "partial" else "retry",
            "reason": "Missing buyer eligibility rule", **changes}


def test_initial_query_is_exact_and_no_model_or_hyde_is_used():
    graph = runtime(rag_hyde_enabled=True)
    graph.model.complete_json = lambda *args, **kwargs: pytest.fail("Initial planner must not call a model")
    incoming = {"query": "基础会员可以在竞拍中买货吗", "hypothetical_answer": "stale"}
    before = deepcopy(incoming)
    result = graph.query_planner(incoming)
    assert result["rewritten_queries"] == [incoming["query"]]
    assert result["hypothetical_answer"] == "" and result["query_planner_diagnostics"]["source"] == "direct"
    assert incoming == before
    assert graph.query_planner({"query": "抢单大厅的", "resolved_query": "抢单大厅订单怎么取消"})["rewritten_queries"] == ["抢单大厅订单怎么取消"]


def test_first_none_authorizes_one_supplement_even_without_model_retry_flag():
    graph = runtime(rag_max_retries=3)
    graph.model.complete_json = lambda *args, **kwargs: grade()
    result = graph.retrieval_grader({"query": "Synthetic", "retrieved_documents": []})
    assert result["retrieval_retry_count"] == 1 and not result["knowledge_gap"]
    assert "final_action" not in result
    assert graph._route_after_retrieval(result) == "query_planner"
    second = graph.retrieval_grader({"query": "Synthetic", "retrieved_documents": [], "retrieval_retry_count": 1})
    assert second["final_action"] == "transfer" and second["knowledge_gap"]


@pytest.mark.parametrize("coverage", ["none", "partial"])
@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("round_index", [0, 1])
def test_explicit_manual_transfer_cannot_be_overridden_by_supplement(coverage, retry, round_index):
    graph = runtime()
    graph.model.complete_json = lambda *args, **kwargs: grade(coverage, recommended_action="transfer", retry=retry,
                                                           requires_human=True,
                                                           reason="Requires manual access to real-time account data")
    result = graph.retrieval_grader({"query": "Synthetic", "retrieved_documents": [], "retrieval_retry_count": round_index})
    assert result["final_action"] == "transfer" and not result["knowledge_gap"]
    assert "retrieval_retry_count" not in result
    assert graph._route_after_retrieval(result) == "finalize"


def test_partial_with_missing_rule_supplements_once_but_failure_is_not_a_knowledge_gap():
    graph = runtime()
    graph.model.complete_json = lambda *args, **kwargs: grade("partial", recommended_action="retry", retry=True)
    state = {"query": "Synthetic", "retrieved_documents": [{"document_id": "existing", "content": "Synthetic rule"}]}
    result = graph.retrieval_grader(state)
    assert result["retrieval_retry_count"] == 1 and not result["knowledge_gap"]
    graph.model.complete_json = lambda *args, **kwargs: {"rewritten_queries": ["Synthetic"]}
    ended = graph.query_planner({**state, **result, "queried_queries": ["Synthetic"]})
    assert ended["final_action"] == "transfer" and not ended["knowledge_gap"]


@pytest.mark.parametrize("changes", [{"risk_level": "high"}, {"needs_handoff": True},
    {"boundary_result": {"decision": "transfer"}}, {"retrieval_diagnostics": [{"degraded": True}]}])
def test_supplement_does_not_bypass_hard_limits(changes):
    graph = runtime()
    graph.model.complete_json = lambda *args, **kwargs: grade()
    result = graph.retrieval_grader({"query": "Synthetic", "retrieved_documents": [], **changes})
    assert result["final_action"] == "transfer"
    assert "retrieval_retry_count" not in result


def test_conflict_is_not_retried_and_disabled_budget_remains_disabled():
    graph = runtime(rag_max_retries=0)
    graph.model.complete_json = lambda *args, **kwargs: grade()
    assert graph.retrieval_grader({"query": "Synthetic"})["final_action"] == "transfer"
    graph = runtime()
    graph.model.complete_json = lambda *args, **kwargs: grade(conflict=True)
    result = graph.retrieval_grader({"query": "Synthetic"})
    assert result["final_action"] == "transfer" and not result["knowledge_gap"]


@pytest.mark.parametrize("coverage", ["full", "partial"])
def test_sufficient_or_safely_limited_answers_do_not_supplement(coverage):
    graph = runtime()
    graph.model.complete_json = lambda *args, **kwargs: grade(coverage)
    result = graph.retrieval_grader({"query": "Synthetic", "retrieved_documents": [{"document_id": "rule", "content": "Synthetic"}]})
    assert "retrieval_retry_count" not in result and "final_action" not in result


def test_supplement_gets_gap_and_past_queries_and_removes_duplicates():
    graph = runtime()
    captured = []

    def complete(prompt, query, *, messages):
        captured.extend(messages)
        return {"rewritten_queries": ["already searched", "buyer eligibility", "buyer eligibility"]}

    graph.model.complete_json = complete
    state = {"query": "Original", "retrieval_retry_count": 1, "generation_retry_count": 2,
             "queried_queries": ["already searched"], "retrieval_evaluation": grade(),
             "retrieved_documents": [{"document_id": "old", "content": "Seller publishing rule"}]}
    result = graph.query_planner(state)
    assert result["rewritten_queries"] == ["buyer eligibility"]
    refs = json.loads(captured[-2]["content"].split("\n", 1)[1])
    assert refs["retrieval_feedback"] == {"reason": "Missing buyer eligibility rule", "coverage": "none"}
    assert refs["retry_count"] == 1 and refs["queried_queries"] == ["already searched"]
    assert refs["retrieved_documents"][0]["content"] == "Seller publishing rule"


@pytest.mark.parametrize("failure", ["exception", "duplicate"])
def test_planning_failure_or_no_new_query_ends_without_retrieving_again(failure):
    graph = runtime()

    def complete(*args, **kwargs):
        if failure == "exception":
            raise RuntimeError("Synthetic failure")
        return {"rewritten_queries": ["Original"]}

    graph.model.complete_json = complete
    result = graph.query_planner({"query": "Original", "retrieval_retry_count": 1,
                                  "queried_queries": ["Original"], "retrieval_evaluation": grade()})
    assert result["final_action"] == "transfer" and result["knowledge_gap"]
    assert result["rewritten_queries"] == []
    graph.rag.search = lambda *args: pytest.fail("No further retrieval after planning terminates")
    assert graph.retrieval(result) == {}


def test_supplement_merges_prior_evidence_and_keeps_each_new_query():
    graph = runtime(rag_backend="mcp")
    old = [{"document_id": f"old-{index}", "content": "Old rule", "backend": "weknora_mcp"} for index in range(10)]
    graph.rag.search = lambda query: [{"document_id": query + str(index), "content": "New rule", "backend": "weknora_mcp"} for index in range(6)]
    result = graph._retrieve_documents({"query": "Original", "retrieval_retry_count": 1, "queried_queries": ["Original"],
        "rewritten_queries": ["first supplement", "second supplement"], "retrieved_documents": old})
    docs = result["retrieved_documents"]
    assert len(docs) == 10
    assert any(item["document_id"].startswith("old") for item in docs)
    assert any(item["document_id"].startswith("first supplement") for item in docs)
    assert any(item["document_id"].startswith("second supplement") for item in docs)
    assert result["queried_queries"] == ["Original", "first supplement", "second supplement"]
    assert len(result["retrieval_evidence_sources"]) == 10


def test_overview_scope_keeps_gap_evidence_from_the_supplement():
    graph = runtime(rag_backend="mcp")
    overview = {"document_id": "overview", "content": "平台卖货方式总览 platform_selling_channels_overview"}
    gap = {"document_id": "gap", "content": "Synthetic missing procedure rule"}
    graph.rag.search = lambda query: [overview, gap]
    result = graph._retrieve_documents({"query": "平台卖货流程是什么", "retrieval_retry_count": 1,
        "rewritten_queries": ["Missing procedure"], "retrieval_scope": "platform_selling_channels_overview",
        "retrieved_documents": [overview], "queried_queries": ["平台卖货流程是什么"]})
    assert [doc["document_id"] for doc in result["retrieved_documents"]] == ["overview", "gap"]
    assert result["retrieval_evidence_sources"][1]["queries"][0]["query"] == "Missing procedure"


def test_overlapping_supplement_queries_keep_branch_result_order():
    graph = runtime(rag_backend="mcp")
    old = [{"document_id": f"old-{i}", "content": "Old rule"} for i in range(10)]
    left = [{"document_id": f"left-{i}", "content": "Left rule"} for i in range(6)]
    right = [{"document_id": "right-0", "content": "Right rule"},
             {"document_id": "right-1", "content": "Another right rule"}, *left[:4]]
    graph.rag.search = lambda query: left if query == "first" else right
    result = graph._retrieve_documents({"query": "Original", "retrieval_retry_count": 1,
        "rewritten_queries": ["first", "second"], "retrieved_documents": old})
    assert [doc["document_id"] for doc in result["retrieved_documents"]] == [
        "old-0", "left-0", "right-0", "old-1", "left-1", "right-1", "old-2", "left-2", "left-3", "old-3"]


def test_final_transfer_for_missing_knowledge_records_gap_after_supplement():
    graph = runtime()
    graph.model.complete_json = lambda *args, **kwargs: grade(recommended_action="transfer")
    result = graph.retrieval_grader({"query": "Synthetic", "retrieval_retry_count": 1})
    assert result["final_action"] == "transfer" and result["knowledge_gap"]
    assert "retrieval_retry_count" not in result


def test_complete_flow_none_then_full_calls_planner_only_for_supplement():
    nodes = []
    outputs = []

    def record(*args, **kwargs):
        nodes.append(args[2])
        outputs.append((args[2], deepcopy(args[4])))

    trace = SimpleNamespace(record_node=record)
    graph = OnlineReplyGraph(Settings(_env_file=None, model_mock_mode=True, rag_mock_mode=True,
        prompts_dir=ROOT / "prompts", skills_dir=ROOT / "skills", langfuse_enabled=False), trace)
    calls = []
    searches = []

    def model(prompt, query, *, messages):
        name = prompt.splitlines()[0]
        calls.append(name)
        if name == "PROMPT_ID=decision":
            return {"resolved_query": query, "primary_intent": {"name": "platform_membership", "confidence": 0.95},
                    "secondary_intents": [], "confidence": 0.95, "decision": "answer", "risk_level": "low", "reason_code": "synthetic"}
        if name == "PROMPT_ID=query_planner":
            return {"rewritten_queries": ["Missing eligibility rule"]}
        if name == "PROMPT_ID=retrieval_grader":
            return grade("full" if len(searches) == 2 else "none")
        if name == "PROMPT_ID=answer_generator":
            return {"reply": "Synthetic supported answer", "confidence": 0.9}
        return {"decision": "publish", "passed": True, "risk_level": "low", "reason": "Supported"}

    graph.model.complete_json = model
    graph.rag.search = lambda query: (searches.append(query) or [{"document_id": str(len(searches)), "content": "Synthetic", "backend": "weknora_mcp"}])
    result = graph.invoke({"trace_id": "synthetic-gap-flow", "request": {"current_message": {"content": "Synthetic eligibility question"}}})
    assert result["final_action"] == "reply" and not result["knowledge_gap"]
    assert searches == ["Synthetic eligibility question", "Missing eligibility rule"]
    assert calls.count("PROMPT_ID=query_planner") == 1
    assert nodes.count("retrieval") == nodes.count("retrieval_grader") == 2
    assert result["retrieval_retry_count"] == 1
    rounds = result["retrieval_rounds"]
    assert [(item["round"], item["source"], item["candidate_count"], item["retained_count"]) for item in rounds] == [
        (0, "direct", 1, 1), (1, "supplement", 1, 2)]
    assert [item["query"] for item in result["retrieval_query_history"]] == searches
    assert [item["queries"][0]["round"] for item in result["retrieval_evidence_sources"]] == [0, 1]
    retrieval_outputs = [output for node, output in outputs if node == "retrieval"]
    assert retrieval_outputs[0]["retrieval_rounds"] == rounds[:1]
    assert retrieval_outputs[1]["retrieval_rounds"] == rounds
    summary = TraceService.response_from_state(result)["decision_summary"]["knowledge"]
    assert summary["rounds"] == rounds and summary["query_history"] == result["retrieval_query_history"]
    historical = TraceService.response_from_state({"query": "Synthetic historical request"})["decision_summary"]["knowledge"]
    assert "rounds" not in historical and "query_history" not in historical
