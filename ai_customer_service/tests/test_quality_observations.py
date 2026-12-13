from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.auth import generation_context
from app.quality_observations import build_quality_report, report_markdown


def test_report_exposes_human_review_evidence_without_fake_accuracy():
    trace = {
        "trace_id": "trace-1", "query": "会员怎么收费", "final_action": "reply",
        "final_answer": "会员费用以当前页面显示为准。",
        "graph_version": "1.3.1", "elapsed_ms": 123,
        "started_at": datetime(2026, 10, 23, tzinfo=timezone.utc), "finished_at": None,
        "request_json": {"conversation": {"conversation_id": "real-1"}},
        "response_json": {"decision_summary": {"intent": {"primary": "membership_query", "confidence": 0.8}}},
    }
    nodes = [
        {"trace_id": "trace-1", "node_name": "event_understanding",
         "output_json": {"intents": ["membership_query"], "confidence": 0.91}},
        {"trace_id": "trace-1", "node_name": "retrieval", "output_json": {
            "retrieved_documents": [
                {"document_id": "doc-1", "chunk_id": "c-1", "backend": "weknora",
                 "source": "会员规则", "content": "会员费用以页面展示为准。",
                 "provider_score": 0.88, "score": 1 / 61},
            ],
            "retrieval_diagnostics": [{"backends": {"weknora": {
                "ok": True, "latency_ms": 32, "result_count": 1,
            }}}],
        }},
    ]

    report = build_quality_report([trace], nodes, "24h")

    assert report["summary"]["intent_accuracy"] is None
    assert report["summary"]["knowledge_recall"] is None
    assert report["summary"]["answer_accuracy"] is None
    assert report["summary"]["tool_success_rate"] == 1
    assert report["summary"]["similarity_by_provider"]["weknora"]["average_top1_similarity"] == 0.88
    assert report["items"][0]["intent"]["text"] == "会员咨询（membership_query）"
    assert report["items"][0]["knowledge"][0]["content_excerpt"] == "会员费用以页面展示为准。"
    markdown = report_markdown(report)
    assert "意图识别准确率：待人工评审" in markdown
    assert "知识召回率：待人工评审" in markdown
    assert "会员规则" in markdown
    assert "AI最终回复：会员费用以当前页面显示为准。" in markdown
    assert "2026-10-23 08:00:00（北京时间）" in markdown


@pytest.mark.parametrize("node_name", ["event_understanding", "understand_and_decide"])
def test_current_runtime_intents_have_readable_chinese_labels(node_name):
    trace = {
        "trace_id": "trace-current-intent",
        "request_json": {},
        "response_json": {},
    }
    nodes = [{
        "trace_id": "trace-current-intent",
        "node_name": node_name,
        "output_json": {"intents": ["platform_membership"], "confidence": 0.8},
    }]

    item = build_quality_report([trace], nodes, "24h")["items"][0]

    assert item["intent"]["text"] == "平台会员与规则咨询（platform_membership）"


def test_similarity_is_kept_separate_for_each_provider():
    trace = {"trace_id": "trace-2", "request_json": {}, "response_json": {}}
    nodes = [{"trace_id": "trace-2", "node_name": "retrieval", "output_json": {
        "retrieved_documents": [
            {"document_id": "old", "backend": "legacy", "content": "旧知识", "provider_score": 0.2},
            {"document_id": "new", "backend": "weknora", "content": "新知识", "provider_score": 500},
        ]
    }}]

    providers = build_quality_report([trace], nodes, "7d")["summary"]["similarity_by_provider"]

    assert providers["legacy"]["average_top1_similarity"] == 0.2
    assert providers["weknora"]["average_top1_similarity"] == 500


def test_top1_similarity_uses_highest_raw_provider_score_not_fusion_order():
    trace = {"trace_id": "trace-top1", "request_json": {}, "response_json": {}}
    nodes = [{"trace_id": "trace-top1", "node_name": "retrieval", "output_json": {
        "retrieved_documents": [
            {"document_id": "first", "backend": "legacy", "provider_score": 0.3},
            {"document_id": "second", "backend": "legacy", "provider_score": 0.9},
        ]
    }}]

    metric = build_quality_report([trace], nodes, "24h")["summary"]["similarity_by_provider"]["legacy"]

    assert metric["average_top1_similarity"] == 0.9


def test_quality_api_uses_authenticated_scope_and_exports_markdown(monkeypatch):
    import app.main as main

    calls = []

    def quality_list(account_id, binding_id, window, limit):
        calls.append((account_id, binding_id, window, limit))
        return build_quality_report([], [], window)

    monkeypatch.setattr(main.quality_observations, "list", quality_list)
    original_overrides = main.app.dependency_overrides.copy()
    main.app.dependency_overrides[generation_context] = lambda: {
        "account_id": "account-scoped", "binding_id": "binding-scoped",
    }
    try:
        client = TestClient(main.app)
        response = client.get("/api/quality-observations?window=7d&limit=25")
        assert response.status_code == 200
        assert response.json()["summary"]["intent_accuracy"] is None

        exported = client.get("/api/quality-observations/export?window=24h&limit=40")
        assert exported.status_code == 200
        assert exported.headers["content-type"].startswith("text/markdown")
        assert 'filename="ai-customer-quality-24h.md"' in exported.headers["content-disposition"]
        assert "# AI客服效果观测报告" in exported.text
        assert calls == [
            ("account-scoped", "binding-scoped", "7d", 25),
            ("account-scoped", "binding-scoped", "24h", 40),
        ]
    finally:
        client.close()
        main.app.dependency_overrides.clear()
        main.app.dependency_overrides.update(original_overrides)


def test_quality_api_rejects_unsupported_window(monkeypatch):
    import app.main as main

    def quality_list(_account_id, _binding_id, window, _limit):
        raise ValueError(f"unsupported quality window: {window}")

    monkeypatch.setattr(main.quality_observations, "list", quality_list)
    original_overrides = main.app.dependency_overrides.copy()
    main.app.dependency_overrides[generation_context] = lambda: {
        "account_id": "account-scoped", "binding_id": "binding-scoped",
    }
    try:
        client = TestClient(main.app)
        response = client.get("/api/quality-observations?window=yesterday")
        client.close()
        assert response.status_code == 422
        assert "unsupported quality window" in response.json()["detail"]
    finally:
        main.app.dependency_overrides.clear()
        main.app.dependency_overrides.update(original_overrides)
