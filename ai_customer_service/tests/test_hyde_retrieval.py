"""HyDE query expansion uses synthetic knowledge and intercepted model requests only."""
import json
from types import SimpleNamespace

import httpx
import pytest

from app.config import Settings
from app.graph import OnlineReplyGraph
from app.model_service import capture_model_requests
from app.schemas import QueryPlanResult


@pytest.fixture
def graph():
    return OnlineReplyGraph(
        Settings(_env_file=None, model_mock_mode=True, rag_mock_mode=True,
                 rag_backend="mcp", rag_hyde_enabled=True, langfuse_enabled=False),
        SimpleNamespace(record_node=lambda *args, **kwargs: None),
    )


def documents(start, stop):
    return [{"document_id": f"doc-{index}", "chunk_id": f"chunk-{index}",
             "content": f"Synthetic verified knowledge {index}", "backend": "weknora_mcp"}
            for index in range(start, stop)]


def retry_state(query, **values):
    return {"query": query, "retrieval_retry_count": 1,
            "retrieval_evaluation": {"coverage": "none", "reason": "No reusable evidence"},
            "queried_queries": [query], "retrieved_documents": [], **values}


@pytest.mark.parametrize("value,expected", [
    (None, ""), ({"untrusted": "value"}, ""), ("  hypothesis  ", "hypothesis"), ("x" * 700, "x" * 600),
])
def test_optional_hypothesis_is_normalized(value, expected):
    result = QueryPlanResult(rewritten_queries=["question"], hypothetical_answer=value)
    assert result.hypothetical_answer == expected
    assert QueryPlanResult(rewritten_queries=["question"]).hypothetical_answer == ""


def test_one_retry_planner_call_keeps_hypothesis_separate_and_clears_stale_scope(graph):
    calls = []

    def complete(prompt, query, *, messages=None):
        calls.append(messages)
        reference = json.loads(messages[-2]["content"].split("\n", 1)[1])
        assert reference["hyde_enabled"] is True
        assert reference["retry_count"] == 1
        assert reference["retrieval_feedback"] == {"coverage": "none", "reason": "No reusable evidence"}
        assert reference["queried_queries"] == [query]
        assert reference["retrieved_documents"] == [
            {key: value for key, value in documents(0, 1)[0].items() if key != "backend"},
        ]
        return {"rewritten_queries": ["membership auction rule", "auction eligibility", "membership tier"],
                "hypothetical_answer": "Hypothetical membership rule"}

    graph.model.complete_json = complete
    result = graph.query_planner(retry_state(
        "Can a basic member buy at auction?", retrieved_documents=documents(0, 1),
        retrieval_scope="platform_selling_channels_overview"))
    assert len(calls) == 1
    assert result["rewritten_queries"] == ["membership auction rule", "auction eligibility"]
    assert result["hypothetical_answer"] == "Hypothetical membership rule"
    assert result["query_planner_diagnostics"]["hyde_status"] == "ready"
    assert result["query_planner_diagnostics"]["round"] == 1
    assert result["retrieval_scope"] == ""


@pytest.mark.parametrize("enabled", [True, False])
def test_missing_hypothesis_and_disabled_switch_keep_normal_queries(graph, enabled):
    graph.settings.rag_hyde_enabled = enabled
    graph.model.complete_json = lambda *args, **kwargs: {"rewritten_queries": ["normal question"]}
    result = graph.query_planner(retry_state("membership auction question", hypothetical_answer="stale"))
    assert result["hypothetical_answer"] == ""
    assert result["rewritten_queries"] == ["normal question"]
    assert result["query_planner_diagnostics"]["hyde_status"] == ("empty" if enabled else "disabled")
    if not enabled:
        graph.model.complete_json = lambda *args, **kwargs: {
            "rewritten_queries": ["normal question"], "hypothetical_answer": "must be discarded",
        }
        assert graph.query_planner(retry_state("membership auction question"))["hypothetical_answer"] == ""


@pytest.mark.parametrize("enabled", [True, False])
def test_first_planner_round_is_direct_and_clears_old_hypothesis(graph, enabled):
    graph.settings.rag_hyde_enabled = enabled
    graph.model.complete_json = lambda *args, **kwargs: pytest.fail("first round must not invoke a model")
    result = graph.query_planner({"query": "平台卖货流程是什么", "hypothetical_answer": "stale",
                                  "retrieval_retry_count": 0})
    assert result["rewritten_queries"] == ["平台卖货流程是什么"]
    assert result["hypothetical_answer"] == ""
    assert result["retrieval_scope"] == "platform_selling_channels_overview"
    assert result["query_planner_diagnostics"]["source"] == "direct"
    assert result["query_planner_diagnostics"]["round"] == 0
    assert result["query_planner_diagnostics"]["hyde_status"] == ("deferred" if enabled else "disabled")


@pytest.mark.parametrize("failure", ["model", "schema", "repeated"])
@pytest.mark.parametrize("enabled", [True, False])
def test_retry_planner_failure_or_repeated_query_stops_without_fallback(graph, failure, enabled):
    graph.settings.rag_hyde_enabled = enabled
    calls = []

    def complete(*args, **kwargs):
        calls.append(args)
        if failure == "model":
            raise RuntimeError("synthetic private upstream detail")
        return {"rewritten_queries": [] if failure == "schema" else ["resolved membership question"]}

    graph.model.complete_json = complete
    state = retry_state("raw question", resolved_query="resolved membership question",
                        queried_queries=["resolved membership question"], hypothetical_answer="stale")
    result = graph.query_planner(state)
    assert len(calls) == 1
    assert result["rewritten_queries"] == []
    assert result["hypothetical_answer"] == ""
    assert result["final_action"] == "transfer" and result["final_answer"] == ""
    assert result["knowledge_gap"] is True
    assert "synthetic private" not in json.dumps(result)


def test_retry_runs_all_normal_branches_even_with_ten_old_documents(graph):
    calls = []
    old_documents = documents(0, 10)
    batches = {"question": documents(10, 16), "candidate": documents(16, 22)}
    graph.rag.search = lambda query: calls.append(query) or batches[query]
    result = graph.retrieval(retry_state(
        "original", rewritten_queries=["question", "candidate"], retrieved_documents=old_documents,
        hypothetical_answer="hypothesis"))
    assert calls == ["question", "candidate"]
    assert len(result["retrieved_documents"]) == 10
    assert result["retrieved_documents"] == [
        documents(index, index + 1)[0] for index in (0, 10, 16, 1, 11, 17, 2, 12, 18, 3)
    ]
    assert result["queried_queries"] == ["original", "question", "candidate"]
    assert [(row["query"], row["round"]) for row in result["retrieval_query_history"]] == [
        ("question", 1), ("candidate", 1),
    ]
    assert [source["document_id"] for source in result["retrieval_evidence_sources"]] == [
        document["document_id"] for document in result["retrieved_documents"]
    ]
    assert [row["branch"] for row in result["retrieval_diagnostics"]] == ["question", "question"]
    assert [row["added_count"] for row in result["retrieval_diagnostics"]] == [6, 6]


def test_overlap_runs_hypothesis_after_normal_candidates_and_deduplicates_queries(graph):
    calls = []
    batches = {"question": documents(0, 6), "hypothesis": documents(0, 6), "candidate": documents(4, 8)}
    graph.rag.search = lambda query: calls.append(query) or batches[query]
    result = graph.retrieval(retry_state("original", rewritten_queries=["question", "question", "candidate"],
                                        hypothetical_answer="hypothesis"))
    assert calls == ["question", "candidate", "hypothesis"]
    assert result["retrieved_documents"] == documents(0, 8)
    assert [row["added_count"] for row in result["retrieval_diagnostics"]] == [6, 2, 0]
    assert [row["retained_count"] for row in result["retrieval_diagnostics"]] == [6, 4, 6]


def test_hypothesis_failure_preserves_normal_evidence_and_is_not_global_degradation(graph):
    calls = []

    def search(query):
        calls.append(query)
        if query == "hypothesis":
            raise RuntimeError("synthetic upstream detail")
        return documents(0, 3) if query == "question" else documents(3, 9)

    graph.rag.search = search
    result = graph.retrieval(retry_state("original", rewritten_queries=["question", "candidate"],
                                        hypothetical_answer="hypothesis"))
    assert calls == ["question", "candidate", "hypothesis"]
    assert result["retrieved_documents"] == documents(0, 9)
    assert not any(row["degraded"] for row in result["retrieval_diagnostics"])
    assert result["retrieval_diagnostics"][2]["backends"]["legacy"]["ok"] is False
    assert "upstream detail" not in json.dumps(result)
    graph.rag.search = lambda query: (_ for _ in ()).throw(RuntimeError("primary failure"))
    with pytest.raises(RuntimeError, match="primary failure"):
        graph.retrieval(retry_state("original", rewritten_queries=["question"], hypothetical_answer="hypothesis"))


def test_empty_knowledge_does_not_turn_hypothesis_into_evidence(graph):
    graph.rag.search = lambda query: []
    result = graph.retrieval({"query": "question", "hypothetical_answer": "unverified hypothesis"})
    assert result["retrieved_documents"] == []
    graph.model.complete_json = lambda *args, **kwargs: {
        "sufficient": False, "coverage": "none", "conflict": False, "retry": False, "reason": "No real evidence",
    }
    state = {"query": "question", "hypothetical_answer": "unverified hypothesis", **result}
    graded = graph.retrieval_grader(state)
    assert graded["knowledge_gap"] is False and "final_action" not in graded
    assert graded["retrieval_retry_count"] == 1
    graded = graph.retrieval_grader({**state, "retrieval_retry_count": 1})
    assert graded["knowledge_gap"] is True and graded["final_action"] == "transfer"


def test_disabled_switch_ignores_stale_hypothesis_and_keeps_all_normal_calls(graph):
    graph.settings.rag_hyde_enabled = False
    calls = []
    graph.rag.search = lambda query: calls.append(query) or documents(0, 6)
    graph.retrieval(retry_state("original", rewritten_queries=["first", "second"],
                                hypothetical_answer="stale"))
    assert calls == ["first", "second"]


@pytest.mark.parametrize("prompt_id,result", [
    ("retrieval_grader", {"sufficient": True, "conflict": False, "retry": False, "reason": "Real evidence"}),
    ("answer_generator", {"reply": "A verified answer", "confidence": 0.9}),
    ("answer_verifier", {"passed": True, "risk_level": "low", "reason": "Verified"}),
])
def test_hypothesis_never_enters_downstream_http_messages(graph, monkeypatch, prompt_id, result):
    marker = "UNVERIFIED_HYPOTHESIS_MUST_NOT_REACH_ANSWER"
    graph.settings.model_mock_mode = False
    graph.settings.model_token = "synthetic-model-token"
    graph.settings.model_api_url = "https://model.example.test/chat"
    received = []
    original = httpx.Client

    def handle(request):
        body = json.loads(request.content)
        received.append(body)
        assert marker not in json.dumps(body["messages"])
        assert "Synthetic verified knowledge" in json.dumps(body["messages"])
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result)}}]})

    monkeypatch.setattr("app.model_service.httpx.Client", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    state = {"query": "current question", "hypothetical_answer": marker,
             "rewritten_queries": ["ordinary question"], "retrieved_documents": documents(0, 1),
             "draft_answer": "verified draft"}
    with capture_model_requests() as requests:
        graph._prompt_json(prompt_id, state, {})
    assert len(received) == len(requests) == 1
    assert marker not in json.dumps(requests)
