"""Synthetic handoff audit tests; database cases require a disposable DSN."""

import os
import uuid

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest

from app.config import Settings
from app.knowledge_gap_service import KnowledgeGapService
from app.trace_service import TraceService


def state(**overrides):
    value = {
        "trace_id": "trace-1",
        "query": "演示会员规则是什么",
        "request": {
            "conversation": {
                "conversation_id": "conversation-1",
                "conversation_type": "private",
                "account_id": "account-1",
                "binding_id": "binding-1",
            },
            "current_message": {"event_id": "event-1", "content": "演示会员规则是什么"},
        },
        "final_action": "transfer",
        "control_state": "human_operator_required",
        "answer_level": "human",
        "needs_handoff": True,
        "needs_human_operator": True,
        "risk_level": "medium",
        "intents": ["membership"],
        "confidence": 0.8,
    }
    value.update(overrides)
    return value


@pytest.mark.parametrize(
    ("changes", "category"),
    [
        ({"knowledge_gap": True, "knowledge_gap_reason": "no reusable knowledge"}, "knowledge_gap"),
        ({"retrieval_diagnostics": [{"degraded": True}]}, "knowledge_service_unavailable"),
        ({"risk_level": "high"}, "high_risk"),
        ({"query": "请帮我转人工客服"}, "explicit_request"),
        ({"intents": [], "confidence": 0.2}, "intent_unclear"),
        ({"answer_evaluation": {"decision": "transfer", "reason": "unsupported"}}, "answer_validation_failed"),
        ({}, "other"),
    ],
)
def test_handoff_reason_categories(changes, category):
    assert TraceService._handoff_reason(state(**changes))[0] == category


@pytest.fixture
def handoff_db():
    dsn = os.environ.get("SCRM_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("explicit disposable PostgreSQL required")
    schema = "test_handoff_" + uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    scoped = make_conninfo(dsn, options=f"-csearch_path={schema}")
    service = TraceService(scoped)
    service.initialize()
    KnowledgeGapService(Settings(_env_file=None, database_url=scoped, support_drafts_enabled=False)).initialize()
    try:
        yield service, scoped
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_handoff_event_is_idempotent_scoped_and_filterable(handoff_db):
    service, _dsn = handoff_db
    request = state()["request"]
    service.create("trace-1", request, "test")
    transfer = state(knowledge_gap=True, knowledge_gap_reason="missing synthetic rule")
    service.finish("trace-1", transfer, 10)
    service.finish("trace-1", transfer, 11)

    result = service.list_handoffs("account-1", "binding-1", "24h", "knowledge_gap", 20)
    assert result["summary"]["total"] == 1
    assert len(result["items"]) == 1
    assert result["items"][0]["message_text"] == "演示会员规则是什么"
    assert result["items"][0]["reason_label"] == "知识缺失"
    assert service.list_handoffs("other", "binding-1", "all")["items"] == []


def test_initialize_backfills_existing_transfer_trace(handoff_db):
    service, dsn = handoff_db
    request = state()["request"]
    service.create("trace-backfill", request, "test")
    with psycopg.connect(dsn) as conn:
        conn.execute(
            """UPDATE ai_traces SET status='completed',final_action='transfer',finished_at=NOW(),
               response_json=%s::jsonb WHERE trace_id='trace-backfill'""",
            ('{"risk_level":"high","reason":"synthetic risk","decision_summary":{"intent":{"primary":"risk"}}}',),
        )
    service.initialize()
    result = service.list_handoffs("account-1", "binding-1", "all", "high_risk")
    assert any(item["trace_id"] == "trace-backfill" for item in result["items"])


def test_initialize_tolerates_malformed_legacy_confidence_and_detects_explicit_request(handoff_db):
    service, dsn = handoff_db
    request = state()["request"]
    request["current_message"]["content"] = "请转人工客服"
    service.create("trace-legacy-confidence", request, "test")
    with psycopg.connect(dsn) as conn:
        conn.execute(
            """UPDATE ai_traces SET query='请转人工客服',status='completed',final_action='transfer',finished_at=NOW(),
               response_json=%s::jsonb WHERE trace_id='trace-legacy-confidence'""",
            ('{"confidence":"unknown"}',),
        )
    service.initialize()
    result = service.list_handoffs("account-1", "binding-1", "all", "explicit_request")
    item = next(item for item in result["items"] if item["trace_id"] == "trace-legacy-confidence")
    assert item["confidence"] == 0
    assert result["summary"]["selected_total"] == 1


def test_handoff_query_rejects_unknown_filters(handoff_db):
    service, _dsn = handoff_db
    with pytest.raises(ValueError, match="window"):
        service.list_handoffs("account-1", "binding-1", "yesterday")
    with pytest.raises(ValueError, match="reason"):
        service.list_handoffs("account-1", "binding-1", "24h", "unknown")


def test_simulation_knowledge_gap_is_visible_and_sync_status_matches_saved_record(handoff_db):
    traces, dsn = handoff_db
    gaps = KnowledgeGapService(Settings(_env_file=None, database_url=dsn, support_drafts_enabled=False))
    transfer = state(knowledge_gap=True, knowledge_gap_reason="missing synthetic rule")
    transfer["request"]["conversation"].update(simulation_mode=True, conversation_type="simulation")
    traces.create("trace-1", transfer["request"], "test")
    traces.finish("trace-1", transfer, 10)
    before = traces.list_handoffs("account-1", "binding-1", "all")["items"][0]
    assert before["knowledge_gap"] is True and before["knowledge_gap_captured"] is False
    saved = gaps.capture_from_state("trace-1", transfer["request"], transfer)
    repeated = gaps.capture_from_state("trace-1", transfer["request"], transfer)
    assert saved["gap_id"] == repeated["gap_id"]
    assert saved["conversation_type"] == "simulation"
    assert [row["gap_id"] for row in gaps.list_gaps("awaiting_human", account_id="account-1", binding_id="binding-1")] == [saved["gap_id"]]
    after = traces.list_handoffs("account-1", "binding-1", "all")["items"][0]
    assert after["knowledge_gap_captured"] is True
    with psycopg.connect(dsn) as conn:
        conn.execute("UPDATE knowledge_gaps SET account_id='another-account'")
    assert traces.list_handoffs("account-1", "binding-1", "all")["items"][0]["knowledge_gap_captured"] is False


def test_saved_gap_survives_background_enqueue_failure(handoff_db, monkeypatch):
    traces, dsn = handoff_db
    gaps = KnowledgeGapService(Settings(_env_file=None, database_url=dsn, support_drafts_enabled=False))
    transfer = state(knowledge_gap=True)
    traces.create("trace-1", transfer["request"], "test")
    def unavailable(*args):
        raise RuntimeError("synthetic-private-worker-details")
    monkeypatch.setattr(gaps.support_drafts, "enqueue", unavailable)
    saved = gaps.capture_from_state("trace-1", transfer["request"], transfer)
    assert gaps.find_gap_for_trace("trace-1", "account-1", "binding-1")["gap_id"] == saved["gap_id"]
