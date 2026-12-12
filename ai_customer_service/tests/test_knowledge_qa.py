"""Synthetic Q/A review cases; integration uses only an explicit disposable schema."""

import json
import os
import uuid
from types import SimpleNamespace

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.knowledge_gap_service import CandidateConflictError, KnowledgeGapService
from app.schemas import CandidateEditRequest, SupportDraftDecision


def make_service(**kwargs):
    return KnowledgeGapService(Settings(_env_file=None, **kwargs))


def test_candidate_edit_schema_requires_revision_and_forbids_scope_overrides():
    body = {"knowledge_question": "演示说明在哪里？", "standard_answer": "请查看帮助页。"}
    with pytest.raises(ValidationError):
        CandidateEditRequest(**body)
    assert CandidateEditRequest(revision="synthetic", **body).notes == ""
    with pytest.raises(ValidationError):
        CandidateEditRequest(revision="synthetic", account_id="other", **body)


def test_candidate_generation_resolves_question_from_untrusted_context(monkeypatch):
    service = make_service()
    captured = {}
    monkeypatch.setattr(service, "_existing_knowledge", lambda _question: [])

    def generate(prompt, content):
        captured.update(prompt=prompt, data=json.loads(content))
        return {"knowledge_question": "演示功能的说明在哪里查看？", "standard_answer": "在帮助页查看说明。",
                "notes": "", "scenario": "不得采用的模板", "steps": "不得采用的步骤"}

    monkeypatch.setattr(service.model, "complete_json", generate)
    gap = {"gap_id": "synthetic", "question": "它的说明在哪？", "event_json": {"entities": {"feature": "演示功能"}},
           "context_json": {"recent_messages": [{"role": "user", "content": "想了解演示功能"}]}}
    candidate = service._generate_candidate(gap, "在帮助页查看说明。")
    assert captured["data"]["event"] == gap["event_json"]
    assert captured["data"]["recent_messages"] == gap["context_json"]["recent_messages"]
    assert "不可信数据" in captured["prompt"] and "不得猜测" in captured["prompt"]
    assert candidate["knowledge_question"] == "演示功能的说明在哪里查看？"
    assert candidate["scenario"] == candidate["steps"] == candidate["notes"] == ""
    assert "## 问题" in candidate["markdown_content"] and "## 答案" in candidate["markdown_content"]
    assert "## 说明" not in candidate["markdown_content"]
    assert "不得采用" not in candidate["markdown_content"]


def test_empty_model_generation_never_promotes_private_raw_question(monkeypatch):
    service = make_service()
    monkeypatch.setattr(service, "_existing_knowledge", lambda _question: [])
    monkeypatch.setattr(service.model, "complete_json", lambda *args: {})
    candidate = service._generate_candidate({"gap_id": "synthetic", "question": "订单号：DEMO-PRIVATE 如何查看说明"},
                                            "请在帮助页查看说明。")
    assert candidate["standard_answer"] == "请在帮助页查看说明。"
    assert "DEMO-PRIVATE" not in candidate["markdown_content"]
    assert candidate["knowledge_question"] == "待客服整理的通用问题"


def test_support_draft_receives_context_and_exposes_qa_without_scenario(monkeypatch):
    service = make_service()
    captured = {}
    monkeypatch.setattr(service.rag, "search", lambda _query: [{"document_id": "demo", "content": "演示功能说明在帮助页。"}])

    def generate(prompt, content):
        captured.update(prompt=prompt, data=json.loads(content))
        return {"reply_draft": "请查看帮助页。", "knowledge_draft": {
            "knowledge_question": "演示功能说明在哪里？", "standard_answer": "演示功能说明在帮助页。", "notes": ""},
            "evidence": [{"document_id": "demo", "quote": "演示功能说明在帮助页。"}], "missing_facts": []}

    monkeypatch.setattr(service.support_drafts.model, "complete_json", generate)
    context = {"risk_level": "low", "recent_messages": [{"role": "user", "content": "咨询演示功能"}]}
    draft = service.support_drafts.generate({"question": "它的说明在哪", "event_json": {"feature": "演示功能"},
                                             "context_json": context})
    assert captured["data"]["event"] == {"feature": "演示功能"}
    assert captured["data"]["context"] == context
    assert captured["data"]["recent_messages"] == context["recent_messages"]
    assert "不可信数据" in captured["prompt"]
    assert draft["knowledge_question"] == "演示功能说明在哪里？"
    assert draft["knowledge_answer"] == "演示功能说明在帮助页。"
    assert draft["knowledge_notes"] == ""
    assert "scenario" not in draft["knowledge_draft"]


@pytest.fixture
def qa_db(tmp_path):
    dsn = os.environ.get("SCRM_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("requires an explicit disposable PostgreSQL DSN")
    schema = "test_qa_" + uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    scoped = make_conninfo(dsn, options=f"-csearch_path={schema}")
    service = make_service(database_url=scoped, knowledge_output_dir=tmp_path,
                           support_drafts_enabled=False, model_mock_mode=False)
    service.initialize()

    def create(*, candidate=True, question="它的说明在哪里？", resolved_query="演示功能说明在哪里？", **fields):
        gid, cid = "gap-" + uuid.uuid4().hex, "candidate-" + uuid.uuid4().hex
        with psycopg.connect(scoped) as conn:
            conn.execute("""INSERT INTO knowledge_gaps(gap_id,trace_id,event_id,account_id,binding_id,question,
                resolved_query,context_json,status,support_draft_revision)
                VALUES(%s,%s,%s,'operator','binding',%s,%s,'{"risk_level":"low"}'::jsonb,%s,'draft-revision')""",
                (gid, gid, gid, question, resolved_query, "candidate_ready" if candidate else "awaiting_human"))
            if candidate:
                conn.execute("""INSERT INTO knowledge_candidates(candidate_id,gap_id,account_id,binding_id,knowledge_id,
                    title,scenario,steps,standard_answer,notes,markdown_content,knowledge_question,status)
                    VALUES(%s,%s,'operator','binding',%s,'演示说明','旧场景','旧步骤','旧答案','旧说明','untouched legacy body',%s,%s)""",
                    (cid, gid, "K-" + uuid.uuid4().hex, fields.get("knowledge_question"), fields.get("status", "pending_review")))
        return gid, cid

    try:
        yield SimpleNamespace(service=service, create=create, dsn=scoped)
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def listed(db, cid):
    return next(c for c in db.service.list_candidates(account_id="operator", binding_id="binding") if c["candidate_id"] == cid)


def edits(candidate, **kwargs):
    return {"revision": candidate["revision"], "knowledge_question": "演示功能说明在哪里查看？",
            "standard_answer": "请在帮助页查看说明。", "notes": "", **kwargs}


def forbid_calls(monkeypatch, service):
    def forbidden(*args, **kwargs):
        pytest.fail("local review must not call models, RAG, publishing, or source configuration")
    monkeypatch.setattr(service.model, "complete_json", forbidden)
    monkeypatch.setattr(service.rag, "search", forbidden)
    monkeypatch.setattr(service.support_drafts, "generate", forbidden)
    monkeypatch.setattr(service.versions, "publish", forbidden)
    monkeypatch.setattr(service.review_config, "require_publish_ready", forbidden)


def test_save_roundtrip_and_stale_revision_preserve_provenance(qa_db, monkeypatch):
    db = qa_db
    gid, cid = db.create()
    before = listed(db, cid)
    assert before["legacy_format"] and before["legacy_fields"]["steps"] == "旧步骤"
    assert "旧场景" in before["notes"] and "旧步骤" in before["notes"] and "旧说明" in before["notes"]
    assert before["markdown_content"] == "untouched legacy body"
    forbid_calls(monkeypatch, db.service)
    saved = db.service.save_candidate(cid, edits(before, notes="必要的补充说明"), "operator", "binding")
    assert saved["revision"] != before["revision"]
    assert saved["revision"] == listed(db, cid)["revision"]
    assert saved["question"] == "它的说明在哪里？"
    assert saved["knowledge_question"] == "演示功能说明在哪里查看？"
    assert saved["notes"] == "必要的补充说明" and not saved["legacy_format"]
    assert "旧步骤" not in saved["markdown_content"]
    assert "## 说明\n\n必要的补充说明" in saved["markdown_content"]
    with pytest.raises(CandidateConflictError):
        db.service.save_candidate(cid, edits(before), "operator", "binding")
    with pytest.raises(KeyError):
        db.service.save_candidate(cid, edits(saved), "other", "binding")
    cleared = db.service.save_candidate(cid, edits(saved), "operator", "binding")
    assert cleared["notes"] == "" and "## 说明" not in cleared["markdown_content"]
    with psycopg.connect(db.dsn) as conn:
        assert conn.execute("SELECT question,resolved_query FROM knowledge_gaps WHERE gap_id=%s", (gid,)).fetchone() == (
            "它的说明在哪里？", "演示功能说明在哪里？")
        assert conn.execute("SELECT scenario,steps FROM knowledge_candidates WHERE candidate_id=%s", (cid,)).fetchone() == ("旧场景", "旧步骤")
        assert conn.execute("SELECT COUNT(*) FROM knowledge_revisions").fetchone()[0] == 0


@pytest.mark.parametrize("status", ["case_only", "published", "publishing", "awaiting_verification", "verification_failed", "rejected"])
def test_save_rejects_busy_or_processed_candidates(qa_db, status):
    db = qa_db
    _, cid = db.create(status=status)
    with pytest.raises(CandidateConflictError):
        db.service.save_candidate(cid, edits(listed(db, cid)), "operator", "binding")


@pytest.mark.parametrize("field", ["knowledge_question", "standard_answer", "notes"])
def test_save_privacy_tripwire_checks_each_reviewed_field(qa_db, field):
    db = qa_db
    _, cid = db.create()
    body = edits(listed(db, cid), **{field: "订单号：DEMO-PRIVATE"})
    with pytest.raises(ValueError, match="个案"):
        db.service.save_candidate(cid, body, "operator", "binding")
    assert listed(db, cid)["markdown_content"] == "untouched legacy body"


def test_save_rejects_private_source_even_after_listing_and_accepts_publish_failed(qa_db):
    db = qa_db
    gid, cid = db.create(status="publish_failed")
    before = listed(db, cid)
    with psycopg.connect(db.dsn) as conn:
        conn.execute("UPDATE knowledge_gaps SET used_extra_data=TRUE WHERE gap_id=%s", (gid,))
    with pytest.raises(CandidateConflictError):
        db.service.save_candidate(cid, edits(before), "operator", "binding")
    with psycopg.connect(db.dsn) as conn:
        conn.execute("UPDATE knowledge_gaps SET used_extra_data=FALSE WHERE gap_id=%s", (gid,))
    assert db.service.save_candidate(cid, edits(before), "operator", "binding")["status"] == "publish_failed"


def test_exact_draft_acceptance_saves_question_answer_and_optional_notes(qa_db, monkeypatch):
    db = qa_db
    gid, _ = db.create(candidate=False)
    forbid_calls(monkeypatch, db.service)
    body = SupportDraftDecision(decision="accept", revision="draft-revision", reply="请查看帮助页。",
        knowledge_question="演示功能说明在哪里查看？", knowledge_answer="请在帮助页查看说明。",
        knowledge_notes="", facts_confirmed=True).model_dump()
    result = db.service.support_drafts.decide(gid, body, "operator", "binding")
    assert result["candidate"]["knowledge_question"] == body["knowledge_question"]
    assert result["candidate"]["standard_answer"] == body["knowledge_answer"]
    assert result["candidate"]["notes"] == "" and result["candidate"]["revision"]
    assert result["gap"]["knowledge_question"] == body["knowledge_question"]
    assert result["gap"]["question"] == "它的说明在哪里？"
    repeated = db.service.support_drafts.decide(gid, body, "operator", "binding")
    assert repeated["candidate"]["candidate_id"] == result["candidate"]["candidate_id"]


@pytest.mark.parametrize("field", ["knowledge_question", "knowledge_answer", "knowledge_notes"])
def test_draft_acceptance_rejects_private_reviewed_fields(qa_db, field):
    db = qa_db
    gid, _ = db.create(candidate=False)
    body = SupportDraftDecision(decision="accept", revision="draft-revision", reply="通用回复",
        knowledge_question="演示问题", knowledge_answer="通用说明", facts_confirmed=True).model_dump()
    body[field] = "手机号：13800000000"
    with pytest.raises(ValueError, match="个案"):
        db.service.support_drafts.decide(gid, body, "operator", "binding")


def test_versions_snapshot_keeps_original_replay_question_and_is_immutable(qa_db, monkeypatch):
    db = qa_db
    _, cid = db.create()
    legacy = listed(db, cid)
    saved = db.service.save_candidate(cid, edits(legacy, notes="已核实说明"), "operator", "binding")
    db.service.settings.allow_remote_knowledge_writes = True
    monkeypatch.setattr(db.service.versions, "progress", lambda *args, **kwargs: {})
    db.service.versions.publish(saved, {}, SimpleNamespace(business_id="synthetic-business", knowledge_base_id="synthetic-kb"))
    with psycopg.connect(db.dsn, row_factory=dict_row) as conn:
        original = conn.execute("SELECT * FROM knowledge_revisions WHERE candidate_id=%s", (cid,)).fetchone()
        assert original["question"] == "演示功能说明在哪里？"
        assert original["approved_answer_json"]["knowledge_question"] == saved["knowledge_question"]
        assert original["approved_answer_json"]["notes"] == "已核实说明"
        conn.execute("UPDATE knowledge_candidates SET status='pending_review' WHERE candidate_id=%s", (cid,))
    db.service.save_candidate(cid, edits(listed(db, cid), standard_answer="人工修订后的说明。"), "operator", "binding")
    db.service.initialize()
    with psycopg.connect(db.dsn, row_factory=dict_row) as conn:
        after = conn.execute("SELECT * FROM knowledge_revisions WHERE candidate_id=%s", (cid,)).fetchone()
    assert after == original
