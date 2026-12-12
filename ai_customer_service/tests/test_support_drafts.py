"""Synthetic inputs only. Integration cases require a disposable database DSN."""

import json
import os
import uuid
from types import SimpleNamespace

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest

from app.config import Settings
from app.knowledge_gap_service import KnowledgeGapService
from app.schemas import SupportDraftDecision


def service(**kw):
    return KnowledgeGapService(Settings(_env_file=None, support_drafts_enabled=True, **kw))


def gap(**kw):
    return {"gap_id": "synthetic-gap", "account_id": "operator", "binding_id": "binding",
            "question": "演示功能怎么使用", "context_json": {"risk_level": "low"}, **kw}


def test_draft_without_sources_generates_editable_unverified_proposal():
    s = service()
    s.rag.search = lambda q: []
    s.support_drafts.model.complete_json = lambda *a: {
        "reply_draft": "未经核实的客户回复",
        "knowledge_draft": {
            "title": "演示功能办理规则",
            "scenario": "咨询演示功能办理方式",
            "standard_answer": "[待客服确认] 可先在演示入口提交申请。",
            "notes": "入口和适用范围待确认",
            "example_questions": ["演示功能怎么办理？"],
        },
        "evidence": [],
        "missing_facts": ["确认办理入口和适用范围"],
    }
    result = s.support_drafts.generate(gap())
    assert result["knowledge_draft"]["standard_answer"].startswith("[待客服确认]")
    assert result["missing_facts"] and result["reusable"]
    assert result["unverified_proposal"] is True
    assert "人工进一步核实" in result["reply_draft"]


def test_draft_without_sources_does_not_promote_generated_reply_to_knowledge():
    s = service()
    s.rag.search = lambda q: []
    s.support_drafts.model.complete_json = lambda *a: {
        "reply_draft": "建议先从会员中心查看当前可办理权益。",
        "knowledge_draft": {"standard_answer": ""},
        "evidence": [],
        "missing_facts": ["确认入口、适用对象和例外"],
    }
    result = s.support_drafts.generate(gap())
    answer = result["knowledge_draft"]["standard_answer"]
    assert answer.startswith("[待客服确认]")
    assert "缺少可确认的业务依据" in answer
    assert "会员中心" not in answer
    assert "人工进一步核实" in result["reply_draft"]


def test_draft_without_sources_always_prefills_a_question_specific_proposal():
    s = service()
    s.rag.search = lambda q: []
    s.support_drafts.model.complete_json = lambda *a: {
        "reply_draft": "",
        "knowledge_draft": {"standard_answer": ""},
        "evidence": [],
        "missing_facts": ["确认业务规则"],
    }
    result = s.support_drafts.generate(gap(question="演示权益怎么办理"))
    answer = result["knowledge_draft"]["standard_answer"]
    assert answer.startswith("[待客服确认]")
    assert "演示权益怎么办理" in answer


def test_private_model_output_without_sources_uses_deidentified_fallback():
    s = service()
    s.rag.search = lambda q: []
    s.support_drafts.model.complete_json = lambda *a: {
        "reply_draft": "请查询订单 1234567890123456",
        "knowledge_draft": {"standard_answer": "订单 1234567890123456 可直接办理"},
        "evidence": [],
        "missing_facts": [],
    }
    result = s.support_drafts.generate(gap(question="订单 1234567890123456 怎么办"))
    answer = result["knowledge_draft"]["standard_answer"]
    assert answer.startswith("[待客服确认]")
    assert "1234567890123456" not in answer
    assert "待客服整理的通用问题" in answer


def test_high_risk_only_generates_safe_operator_assistance():
    s = service()
    s.rag.search = lambda q: pytest.fail("high risk must not retrieve for shared draft")
    result = s.support_drafts.generate(gap(context_json={"risk_level": "high"}))
    assert not result["reusable"]
    assert result["knowledge_draft"]["standard_answer"] == ""


@pytest.mark.parametrize("quote,missing,expected", [("不存在的事实", [], "[待客服确认]"), ("演示按钮", [], "点击演示按钮"), ("演示按钮", ["适用对象"], "点击演示按钮")])
def test_evidence_is_checked_and_incomplete_answer_stays_editable(quote, missing, expected):
    s = service()
    s.rag.search = lambda q: [{"document_id": "demo", "content": "点击演示按钮"}]
    s.support_drafts.model.complete_json = lambda *a: {"reply_draft": "建议",
        "knowledge_draft": {"standard_answer": "点击演示按钮"},
        "evidence": [{"document_id": "demo", "quote": quote}], "missing_facts": missing}
    answer = s.support_drafts.generate(gap(conversation_type="simulation"))["knowledge_draft"]["standard_answer"]
    assert answer.startswith(expected) if expected == "[待客服确认]" else answer == expected


def test_handoff_capture_does_not_generate_or_change_decision():
    s = service()
    captured = []
    s._insert_gap = lambda **kw: captured.append(kw) or kw
    s.support_drafts.generate = lambda *a: pytest.fail("drafting must be background")
    request = {"conversation": {"account_id": "operator", "binding_id": "binding"},
               "current_message": {"content": "请转人工"}}
    state = {"final_action": "transfer", "knowledge_gap": True, "risk_level": "high"}
    s.capture_from_state("trace", request, state)
    assert state["final_action"] == "transfer"
    assert captured[0]["context"]["support_case_only"] is True
    assert s.capture_from_state("handoff-only", request, {
        "final_action": "transfer", "knowledge_gap": False, "risk_level": "low",
    }) is None
    assert s.capture_from_state("other", request, {"final_action": "clarify"}) is None


def test_empty_knowledge_answer_always_uses_conservative_reply():
    s = service()
    s.rag.search = lambda q: [{"document_id": "demo", "content": "演示资料"}]
    s.support_drafts.model.complete_json = lambda *a: {
        "reply_draft": "未经确认的建议", "knowledge_draft": {"standard_answer": ""},
        "evidence": [{"document_id": "demo", "quote": "演示资料"}], "missing_facts": []}
    draft = s.support_drafts.generate(gap(conversation_type="simulation"))
    assert draft["missing_facts"]
    assert "人工进一步核实" in draft["reply_draft"]


@pytest.fixture
def draft_db(tmp_path):
    dsn = os.environ.get("SCRM_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("explicit disposable PostgreSQL required")
    schema = "test_draft_" + uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    scoped = make_conninfo(dsn, options=f"-csearch_path={schema}")
    s = service(database_url=scoped, knowledge_output_dir=tmp_path, model_mock_mode=False)
    s.initialize()
    s.rag.search = lambda q: []
    s.support_drafts.model.complete_json = lambda *a: {
        "reply_draft": "[待客服确认] 演示回复",
        "knowledge_draft": {
            "title": "演示规则", "scenario": "演示场景",
            "standard_answer": "[待客服确认] 演示规则说明",
            "notes": "待确认", "example_questions": ["演示问题"],
        },
        "evidence": [], "missing_facts": ["确认演示规则"],
    }
    def create(**extra):
        gid = str(uuid.uuid4())
        g = gap(**extra)
        with psycopg.connect(scoped) as conn:
            conn.execute("""INSERT INTO knowledge_gaps(gap_id,trace_id,event_id,account_id,binding_id,question,
                resolved_query,context_json,conversation_type) VALUES(%s,%s,%s,'operator','binding',%s,%s,%s::jsonb,%s)""",
                (gid, gid, gid, g["question"], g["question"], json.dumps(g["context_json"]), extra.get("conversation_type", "real")))
        s.support_drafts.enqueue(gid, "operator", "binding")
        return gid
    try:
        yield SimpleNamespace(service=s, create=create, dsn=scoped)
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def decision(m, gid, **kw):
    current = m.service.support_drafts.lookup(gid, "operator", "binding")
    return SupportDraftDecision(decision="accept", revision=current["revision"], reply="客服建议回复",
                                knowledge_answer="只适用于演示功能，请点击演示按钮。", facts_confirmed=True, **kw).model_dump()


def test_durable_worker_exact_acceptance_idempotency_and_no_publish(draft_db):
    m = draft_db
    gid = m.create()
    assert m.service.support_drafts.lookup(gid, "operator", "binding")["status"] == "pending"
    assert m.service.support_drafts.process_one()
    assert m.service.support_drafts.lookup(gid, "operator", "binding")["status"] == "needs_facts"
    body = decision(m, gid)
    result = m.service.support_drafts.decide(gid, body, "operator", "binding")
    assert result["candidate"]["standard_answer"] == body["knowledge_answer"]
    assert result["candidate"]["status"] == "pending_review"
    assert not result["candidate"]["published_document_id"]
    assert m.service.support_drafts.decide(gid, body, "operator", "binding")["candidate"]["candidate_id"] == result["candidate"]["candidate_id"]
    with pytest.raises(ValueError):
        m.service.support_drafts.decide(gid, {**body, "knowledge_answer": "过期编辑"}, "operator", "binding")
    with pytest.raises(KeyError):
        m.service.support_drafts.decide(gid, body, "other", "binding")
    assert m.service.support_drafts.lookup(gid, "other", "binding")["status"] == "not_found"
    assert m.service.support_drafts.lookup(gid, "operator", "binding")["reply_draft"] == body["reply"]
    with psycopg.connect(m.dsn) as conn:
        assert conn.execute("SELECT COUNT(*) FROM knowledge_revisions").fetchone()[0] == 0


def test_private_and_rejected_drafts_never_create_candidates(draft_db):
    m = draft_db
    gid = m.create(context_json={"risk_level": "high", "support_case_only": True})
    m.service.support_drafts.process_one()
    body = decision(m, gid)
    with pytest.raises(ValueError, match="个案"):
        m.service.support_drafts.decide(gid, body, "operator", "binding")
    result = m.service.support_drafts.decide(gid, {**body, "decision": "case_only"}, "operator", "binding")
    assert result["gap"]["used_extra_data"] and result["candidate"] is None
    gid2 = m.create()
    m.service.support_drafts.process_one()
    result = m.service.support_drafts.decide(gid2, {**decision(m, gid2), "decision": "reject"}, "operator", "binding")
    assert result["gap"]["status"] == "dismissed"
    assert result["candidate"] is None


def test_retry_is_bounded_and_does_not_leak_provider_error(draft_db):
    m = draft_db
    gid = m.create()
    def fail(*a):
        raise RuntimeError("sensitive provider body must not be saved")
    m.service.support_drafts.generate = fail
    for attempt in range(3):
        assert m.service.support_drafts.process_one()
        current = m.service.support_drafts.lookup(gid, "operator", "binding")
        assert current["status"] == "failed"
        if attempt < 2:
            m.service.support_drafts.retry(gid, current["revision"], "operator", "binding")
    with pytest.raises(ValueError):
        m.service.support_drafts.retry(gid, current["revision"], "operator", "binding")
    with psycopg.connect(m.dsn) as conn:
        error = conn.execute("SELECT support_draft_error FROM knowledge_gaps WHERE gap_id=%s", (gid,)).fetchone()[0]
    assert "sensitive" not in error


def test_late_worker_result_cannot_replace_human_decision(draft_db):
    m = draft_db
    gid = m.create()
    original = m.service.support_drafts.generate
    def generate(g):
        with psycopg.connect(m.dsn) as conn:
            conn.execute("UPDATE knowledge_gaps SET status='case_only',support_draft_status='case_only',used_extra_data=TRUE WHERE gap_id=%s", (gid,))
        return original(g)
    m.service.support_drafts.generate = generate
    m.service.support_drafts.process_one()
    assert m.service.support_drafts.lookup(gid, "operator", "binding")["status"] == "case_only"


def test_metrics_exclude_mock_simulations_and_cross_scope(draft_db):
    m = draft_db
    gid = m.create()
    m.service.support_drafts.process_one()
    m.service.support_drafts.decide(gid, decision(m, gid), "operator", "binding")
    m.create(conversation_type="simulation")
    m.service.settings.model_mock_mode = True
    m.create()
    stats = m.service.support_drafts.metrics("operator", "binding")
    assert stats["total"] == stats["accepted"] == stats["generated"] == 1
    assert stats["acceptance_rate"] == 1
    assert m.service.support_drafts.metrics("other", "binding")["total"] == 0


def test_markdown_never_silently_truncates_confirmed_exceptions():
    s = service()
    answer = "说明" * 500 + "仅适用于演示，不适用于正式业务"
    rendered = s._render_markdown({"title": "演示", "scenario": "演示", "standard_answer": answer, "knowledge_id": "demo"})
    assert answer in rendered


def test_event_recapture_invalidates_old_revision_and_preserves_privacy(draft_db):
    m = draft_db
    def capture(question, **context):
        return m.service._insert_gap(account_id="operator", binding_id="binding", trace_id="recapture",
            conversation_id="simulation-recature", conversation_type="simulation", event_id="same-event",
            question=question, resolved_query=question, message_ids=[], reason="synthetic", context=context, event={})
    original = capture("演示问题一", risk_level="low", support_case_only=True)
    m.service.support_drafts.process_one()
    before = m.service.support_drafts.lookup("recapture", "operator", "binding")
    capture("演示问题二", risk_level="low", support_case_only=False)
    after = m.service.support_drafts.lookup("recapture", "operator", "binding")
    assert after["status"] == "pending" and after["revision"] != before["revision"]
    assert after["reply_draft"] == ""
    m.service.support_drafts.process_one()
    assert not m.service.support_drafts.lookup("recapture", "operator", "binding")["reusable"]
    with pytest.raises(ValueError):
        m.service.support_drafts.decide(original["gap_id"], SupportDraftDecision(
            decision="accept", revision=before["revision"], knowledge_answer="演示说明", facts_confirmed=True
        ).model_dump(), "operator", "binding")


def test_initialize_repairs_old_low_risk_case_only_draft(draft_db):
    m = draft_db
    gid = m.create(context_json={"risk_level": "medium", "support_case_only": True})
    with psycopg.connect(m.dsn) as conn:
        conn.execute("""UPDATE knowledge_gaps SET support_draft_status='needs_facts',
            support_draft_json='{"reusable":false,"missing_facts":["待确认"]}'::jsonb
            WHERE gap_id=%s""", (gid,))
    m.service.initialize()
    with psycopg.connect(m.dsn) as conn:
        row = conn.execute("SELECT context_json,support_draft_json FROM knowledge_gaps WHERE gap_id=%s", (gid,)).fetchone()
    assert "support_case_only" not in row[0]
    assert row[1]["reusable"] is True


def test_actual_worker_mock_provenance_survives_config_change(draft_db):
    m = draft_db
    gid = m.create()
    m.service.support_drafts.model.settings.model_mock_mode = True
    m.service.support_drafts.process_one()
    assert m.service.support_drafts.lookup(gid, "operator", "binding")["mock"]
    assert m.service.support_drafts.metrics("operator", "binding")["total"] == 0
    with pytest.raises(ValueError, match="模拟"):
        m.service.support_drafts.decide(gid, decision(m, gid), "operator", "binding")


def test_kill_switch_hides_existing_drafts_and_prevents_acceptance(draft_db):
    m = draft_db
    gid = m.create()
    m.service.support_drafts.process_one()
    body = decision(m, gid)
    m.service.settings.support_drafts_enabled = False
    assert m.service.support_drafts.lookup(gid, "operator", "binding")["status"] == "disabled"
    with pytest.raises(ValueError, match="暂停"):
        m.service.support_drafts.decide(gid, body, "operator", "binding")


def test_manual_acceptance_works_with_background_drafting_disabled(draft_db, monkeypatch):
    m = draft_db
    m.service.settings.support_drafts_enabled = False
    m.service.settings.allow_remote_knowledge_writes = False
    for name in ("generate",):
        monkeypatch.setattr(m.service.support_drafts, name, lambda *a: pytest.fail("manual review must not generate an AI draft"))
    monkeypatch.setattr(m.service.rag, "search", lambda *a: pytest.fail("manual review must not retrieve knowledge"))
    monkeypatch.setattr(m.service, "publish_candidate", lambda *a: pytest.fail("acceptance must not publish knowledge"))
    request = {"conversation": {"account_id": "operator", "binding_id": "binding", "simulation_mode": True},
               "current_message": {"content": "人工构造的功能使用问题", "event_id": "manual-review-event"}}
    saved = m.service.capture_from_state("manual-review-trace", request, {"knowledge_gap": True, "risk_level": "low"})
    assert saved["support_draft_status"] == "disabled"
    assert saved["support_draft_revision"]
    body = SupportDraftDecision(decision="accept", revision=saved["support_draft_revision"],
        reply="请查看演示功能说明。", knowledge_answer="演示功能仅供本地测试，操作以演示页面为准。", facts_confirmed=True).model_dump()
    for changes in ({"reply": ""}, {"knowledge_answer": ""}, {"facts_confirmed": False}):
        with pytest.raises(ValueError):
            m.service.support_drafts.decide(saved["gap_id"], {**body, **changes}, "operator", "binding")
    accepted = m.service.support_drafts.decide(saved["gap_id"], body, "operator", "binding")
    assert accepted["gap"]["status"] == "candidate_ready"
    assert accepted["candidate"]["status"] == "pending_review"
    assert accepted["candidate"]["standard_answer"] == body["knowledge_answer"]
    assert accepted["candidate"]["published_document_id"] is None
    repeated = m.service.support_drafts.decide(saved["gap_id"], body, "operator", "binding")
    assert repeated["candidate"]["candidate_id"] == accepted["candidate"]["candidate_id"]
    with psycopg.connect(m.dsn) as conn:
        assert conn.execute("SELECT COUNT(*) FROM knowledge_revisions").fetchone()[0] == 0


def test_initialize_prepares_old_manual_gaps_for_review(draft_db):
    m = draft_db
    m.service.settings.support_drafts_enabled = False
    gid = m.create(conversation_type="simulation")
    with psycopg.connect(m.dsn) as conn:
        conn.execute("UPDATE knowledge_gaps SET support_draft_status='disabled',support_draft_revision='' WHERE gap_id=%s", (gid,))
    m.service.initialize()
    row = next(row for row in m.service.list_gaps(account_id="operator", binding_id="binding") if row["gap_id"] == gid)
    assert row["support_draft_status"] == "disabled"
    assert row["support_draft_revision"]
    m.service.initialize()
    repeated = next(row for row in m.service.list_gaps(account_id="operator", binding_id="binding") if row["gap_id"] == gid)
    assert repeated["support_draft_revision"] == row["support_draft_revision"]


def test_original_customer_identifiers_not_copied_into_shared_metadata(draft_db):
    m = draft_db
    gid = m.create(question="订单号：DEMO-12345 手机号：13800000000 如何使用演示按钮")
    m.service.support_drafts.process_one()
    result = m.service.support_drafts.decide(gid, decision(m, gid), "operator", "binding")
    assert "13800000000" not in result["candidate"]["markdown_content"]
    assert "DEMO-12345" not in result["candidate"]["markdown_content"]


def test_legacy_feedback_cannot_overwrite_changed_draft_input(draft_db, monkeypatch):
    m = draft_db
    gid = m.create()
    def stale_generation(*args):
        with psycopg.connect(m.dsn) as conn:
            conn.execute("UPDATE knowledge_gaps SET support_draft_revision='changed' WHERE gap_id=%s", (gid,))
        return {"candidate_id": "old"}
    monkeypatch.setattr(m.service, "_generate_candidate", stale_generation)
    with pytest.raises(ValueError, match="已变化"):
        m.service.submit_human_reply(gid, "旧问题的回复", False, account_id="operator", binding_id="binding")


def test_fallback_feedback_settles_worker_state(draft_db, monkeypatch):
    m = draft_db
    gid = m.create()
    result = m.service.submit_human_reply(gid, "个案已核实", True, account_id="operator", binding_id="binding")
    assert result["gap"]["status"] == "case_only"
    assert m.service.support_drafts.lookup(gid, "operator", "binding")["status"] == "disabled"
    assert not m.service.support_drafts.process_one()
