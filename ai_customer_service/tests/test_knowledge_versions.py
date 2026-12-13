"""Offline clients plus disposable PostgreSQL schemas; never use Runtime data.

Set SCRM_TEST_DATABASE_URL to a dedicated test PostgreSQL to run integration cases.
"""

import json
import os
import uuid
from types import SimpleNamespace

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.config import Settings
from app.knowledge_gap_service import KnowledgeGapService
from app.knowledge_versions import KnowledgeVersions


class FakeWeKnora:
    def __init__(self):
        self.documents = {}
        self.created = 0
        self.indexed = True
        self.retrievable = True
        self.uncertain = False
        self.reject_delete = False
        self.deleted = []
        self.search_allowlists = []

    def create(self, kb_id, title, content, operation_id):
        self.created += 1
        remote_id = f"remote-{self.created}"
        self.documents[remote_id] = {"id": remote_id, "knowledge_base_id": kb_id,
                                     "title": title, "content": content, "operation_id": operation_id}
        if self.uncertain:
            raise TimeoutError("synthetic timeout")
        return remote_id

    def get(self, remote_id):
        return {**self.documents[remote_id], "parse_status": "completed" if self.indexed else "processing"}

    def search(self, kb_id, query, knowledge_ids):
        self.search_allowlists.append(list(knowledge_ids))
        return [{"document_id": rid, "content": self.documents[rid]["content"]} for rid in knowledge_ids] if self.retrievable else []

    def find_operation(self, kb_id, operation_id):
        return [doc for doc in self.documents.values() if doc["knowledge_base_id"] == kb_id and doc["operation_id"] == operation_id]

    def delete(self, remote_id):
        if self.reject_delete:
            raise TimeoutError("synthetic delete failure")
        self.deleted.append(remote_id)
        return {"task_id": f"delete-{remote_id}"}


class FakeAnswerValidator:
    """A lifecycle fixture, not evidence of answer quality or live readiness."""

    def evaluate(self, revision, _allowlist):
        return {"passed": True, "simulation": True, "mode": "offline_lifecycle_fixture",
                "revision_id": revision["revision_id"], "content_hash": revision["content_hash"],
                "cases": [{"case_id": name, "passed": True} for name in ("original", "unrelated", "private_case")]}


@pytest.fixture
def managed(tmp_path):
    dsn = os.environ.get("SCRM_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("requires an explicitly configured disposable test PostgreSQL")
    schema = "test_wk_" + uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    scoped_dsn = make_conninfo(dsn, options=f"-csearch_path={schema}")
    settings = Settings(_env_file=None, database_url=scoped_dsn, knowledge_output_dir=tmp_path,
                        weknora_enabled=True, model_mock_mode=True, rag_mock_mode=True,
                        allow_remote_knowledge_writes=True,
                        knowledge_business_groups_json=json.dumps([{
                            "business_id": "merchant", "knowledge_base_id": "kb-merchant", "enabled": True,
                            "members": [{"account_id": "operator", "binding_id": "binding"}, {"account_id": "reader", "binding_id": "binding-2"}],
                            "publishers": [{"account_id": "operator", "binding_id": "binding"}],
                        }]))
    service = KnowledgeGapService(settings)
    service.initialize()
    client = FakeWeKnora()
    service.versions.client = client
    service.versions.answer_validator = FakeAnswerValidator()
    counter = 0

    def candidate():
        nonlocal counter
        counter += 1
        cid, gid = f"candidate-{counter}", f"gap-{counter}"
        with psycopg.connect(scoped_dsn) as conn:
            conn.execute("""INSERT INTO knowledge_gaps(gap_id,account_id,binding_id,question,resolved_query)
                         VALUES(%s,'operator','binding','新商家多久提现','新商家多久提现')""", (gid,))
            conn.execute("""INSERT INTO knowledge_candidates(candidate_id,gap_id,account_id,binding_id,
                         knowledge_id,title,scenario,standard_answer,markdown_content)
                         VALUES(%s,%s,'operator','binding',%s,'提现规定','新商家提现','以审核后规定为准','approved')""", (cid, gid, f"draft-{counter}"))
        return cid

    try:
        yield SimpleNamespace(service=service, versions=service.versions, client=client,
                              settings=settings, candidate=candidate, dsn=scoped_dsn)
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def publish(m, cid, **edits):
    return m.service.publish_candidate(cid, edits, "operator", "binding")


def test_explicit_replacement_ids_validate_and_deduplicate():
    assert KnowledgeVersions.replacement_ids([" old-1 ", "old-1", "old-2"]) == ["old-1", "old-2"]
    for invalid in ("old", [None], [""], ["x"] * 101):
        with pytest.raises(ValueError):
            KnowledgeVersions.replacement_ids(invalid)


def test_source_path_does_not_accept_business_or_knowledge_traversal(tmp_path):
    service = KnowledgeVersions(Settings(_env_file=None, knowledge_output_dir=tmp_path))
    path = service._source_path({"business_id": "../../outside", "knowledge_id": "../other", "revision_id": str(uuid.uuid4())})
    assert path.is_relative_to(tmp_path / "weknora")
    assert ".." not in path.parts


def test_completed_publication_is_idempotent_and_active_only_in_its_business(managed):
    cid = managed.candidate()
    result = publish(managed, cid, replaces_legacy_document_ids=["legacy-1"])
    assert result["candidate"]["status"] == "published"
    assert result["publish"]["document_id"] == "remote-1"
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == ["remote-1"]
    assert managed.versions.active_snapshot("other")["knowledge_ids"] == []
    assert managed.versions.active_snapshot("merchant")["suppressed_legacy_ids"] == ["legacy-1"]
    publish(managed, cid)
    assert managed.client.created == 1


def test_source_switch_is_business_scoped_persistent_and_authorized(managed):
    from app.knowledge_source import KnowledgeSourceSelection
    managed.settings.weknora_api_key = "synthetic-only"
    cid = managed.candidate()
    publish(managed, cid)
    source = KnowledgeSourceSelection(managed.settings)
    assert source.mode("merchant") == "hybrid"
    assert source.update("weknora", "operator", "binding")["mode"] == "weknora"
    assert KnowledgeSourceSelection(managed.settings).mode("merchant") == "weknora"
    assert source.mode("other") == "hybrid"
    with pytest.raises(PermissionError):
        source.update("hybrid", "reader", "binding-2")
    with pytest.raises(PermissionError):
        source.update("legacy", "operator", "forged")
    with pytest.raises(ValueError):
        source.update("legacy", "operator", "binding")
    assert source.mode("merchant") == "weknora"
    with psycopg.connect(managed.settings.database_url) as conn:
        assert conn.execute("SELECT updated_by_account,updated_by_binding FROM knowledge_source_selection").fetchone() == ("operator", "binding")


def test_cannot_switch_to_weknora_without_active_verified_knowledge(managed):
    from app.knowledge_source import KnowledgeSourceSelection
    source = KnowledgeSourceSelection(managed.settings)
    with pytest.raises(ValueError):
        source.update("weknora", "operator", "binding")
    assert source.mode("merchant") == "hybrid"


def test_source_switch_back_retains_obsolete_rule_suppression(managed):
    from app.knowledge_source import KnowledgeSourceSelection
    managed.settings.weknora_api_key = "synthetic-only"
    groups = json.loads(managed.settings.knowledge_business_groups_json)
    groups[0].update(legacy_enabled=True, legacy_document_ids=["old", "kept"])
    managed.settings.knowledge_business_groups_json = json.dumps(groups)
    publish(managed, managed.candidate(), replaces_legacy_document_ids=["old"])
    source = KnowledgeSourceSelection(managed.settings)
    source.update("weknora", "operator", "binding")
    source.update("legacy", "operator", "binding")
    assert source.mode("merchant") == "legacy"
    assert managed.versions.active_snapshot("merchant")["suppressed_legacy_ids"] == ["old"]


def test_source_switch_api_rejects_readers_and_client_scope_overrides(managed, monkeypatch):
    from fastapi.testclient import TestClient
    import app.main as main
    from app.auth import generation_context
    managed.settings.weknora_api_key = "synthetic-only"
    publish(managed, managed.candidate())
    monkeypatch.setattr(main, "settings", managed.settings)
    identity = {"account_id": "reader", "binding_id": "binding-2"}
    main.app.dependency_overrides[generation_context] = lambda: identity
    try:
        client = TestClient(main.app)  # No lifespan: use only our disposable fixture DB.
        body = {"confirm": "SWITCH_KNOWLEDGE_SOURCE", "mode": "weknora"}
        assert client.get("/api/knowledge-review/source").json()["can_switch"] is False
        assert client.put("/api/knowledge-review/source", json=body).status_code == 403
        identity.update(account_id="operator", binding_id="binding")
        for extra in ({"business_id": "other"}, {"knowledge_base_id": "foreign"}):
            assert client.put("/api/knowledge-review/source", json={**body, **extra}).status_code == 422
        assert client.put("/api/knowledge-review/source", json={"mode": "weknora"}).status_code == 422
        assert client.put("/api/knowledge-review/source", json=body).json()["mode"] == "weknora"
        assert client.put("/api/knowledge-review/source", json={**body, "mode": "legacy"}).status_code == 409
    finally:
        main.app.dependency_overrides.pop(generation_context, None)


def test_source_switch_get_keeps_all_buttons_visible_without_business_authorization(managed, monkeypatch):
    from fastapi.testclient import TestClient
    import app.main as main
    from app.auth import generation_context

    monkeypatch.setattr(main, "settings", managed.settings)
    main.app.dependency_overrides[generation_context] = lambda: {
        "account_id": "unassigned", "binding_id": "unassigned-binding",
    }
    try:
        response = TestClient(main.app).get("/api/knowledge-review/source")
        assert response.status_code == 200
        payload = response.json()
        assert payload["can_switch"] is False
        assert [item["mode"] for item in payload["options"]] == ["legacy", "weknora", "hybrid"]
        assert all(item["ready"] is False for item in payload["options"])
    finally:
        main.app.dependency_overrides.pop(generation_context, None)


def test_indexing_and_original_question_hit_are_required_before_activation(managed):
    managed.client.indexed = False
    result = publish(managed, managed.candidate())
    rid = result["publish"]["revision_id"]
    assert result["candidate"]["status"] == "awaiting_verification"
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == []
    managed.client.indexed = True
    managed.client.retrievable = False
    managed.versions.progress(rid)
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == []
    managed.client.retrievable = True
    managed.versions.progress(rid)
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == ["remote-1"]


def test_uncertain_create_recovers_after_restart_without_duplicate(managed):
    managed.client.uncertain = True
    result = publish(managed, managed.candidate())
    assert result["candidate"]["status"] == "awaiting_verification"
    restarted = KnowledgeVersions(managed.settings, managed.client, answer_validator=FakeAnswerValidator())
    result = restarted.progress(result["publish"]["revision_id"])
    assert result["candidate"]["status"] == "published"
    assert managed.client.created == 1


def test_unresolved_uncertain_create_never_blindly_retries(managed):
    managed.client.uncertain = True
    result = publish(managed, managed.candidate())
    managed.client.documents.clear()
    result = managed.versions.progress(result["publish"]["revision_id"])
    assert result["candidate"]["status"] == "verification_failed"
    managed.versions.progress(result["publish"]["revision_id"])
    assert managed.client.created == 1
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == []


def test_replacement_activation_and_rollback_restore_predecessor_suppressions(managed):
    first = publish(managed, managed.candidate(), replaces_legacy_document_ids=["legacy-1"])
    knowledge_id = first["candidate"]["managed_knowledge_id"]
    cid2 = managed.candidate()
    managed.client.indexed = False
    second = publish(managed, cid2, target_managed_knowledge_id=knowledge_id, replaces_legacy_document_ids=["legacy-2"])
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == ["remote-1"]
    managed.client.indexed = True
    managed.versions.progress(second["publish"]["revision_id"])
    snapshot = managed.versions.active_snapshot("merchant")
    assert snapshot["knowledge_ids"] == ["remote-2"]
    assert snapshot["suppressed_legacy_ids"] == ["legacy-1", "legacy-2"]
    managed.client.reject_delete = True
    rollback = managed.service.rollback_candidate(cid2, "synthetic rollback", "operator", "binding")
    assert rollback["candidate"]["status"] == "pending_review"
    snapshot = managed.versions.active_snapshot("merchant")
    assert snapshot["knowledge_ids"] == ["remote-1"]
    assert snapshot["suppressed_legacy_ids"] == ["legacy-1"]
    # A verification retry must never reactivate a locally withdrawn version.
    managed.versions.progress(second["publish"]["revision_id"])
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == ["remote-1"]
    managed.client.reject_delete = False
    managed.versions.cleanup(second["publish"]["revision_id"])
    with managed.versions._connect() as conn:
        assert conn.execute("SELECT phase FROM knowledge_revisions WHERE revision_id=%s", (second["publish"]["revision_id"],)).fetchone()["phase"] == "delete_pending"
    managed.versions.cleanup(second["publish"]["revision_id"])
    with managed.versions._connect() as conn:
        assert conn.execute("SELECT phase FROM knowledge_revisions WHERE revision_id=%s", (second["publish"]["revision_id"],)).fetchone()["phase"] == "delete_pending"
    managed.client.documents.pop("remote-2")
    managed.versions.cleanup(second["publish"]["revision_id"])
    with managed.versions._connect() as conn:
        assert conn.execute("SELECT phase FROM knowledge_revisions WHERE revision_id=%s", (second["publish"]["revision_id"],)).fetchone()["phase"] == "deleted"


def test_stale_revision_cannot_overwrite_newer_version(managed):
    first = publish(managed, managed.candidate())
    kid = first["candidate"]["managed_knowledge_id"]
    managed.client.indexed = False
    second = publish(managed, managed.candidate(), target_managed_knowledge_id=kid)
    third = publish(managed, managed.candidate(), target_managed_knowledge_id=kid)
    managed.client.indexed = True
    managed.versions.progress(third["publish"]["revision_id"])
    stale = managed.versions.progress(second["publish"]["revision_id"])
    assert stale["candidate"]["status"] == "verification_failed"
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == ["remote-3"]


def test_ai_inferred_legacy_update_does_not_suppress_or_reuse_legacy_identity(managed):
    cid = managed.candidate()
    with managed.versions._connect() as conn:
        conn.execute("UPDATE knowledge_candidates SET suggested_action='update',knowledge_id='legacy-local',target_document_id='legacy-1' WHERE candidate_id=%s", (cid,))
    result = publish(managed, cid)
    assert result["candidate"]["managed_knowledge_id"].startswith("WK-")
    assert managed.versions.active_snapshot("merchant")["suppressed_legacy_ids"] == []


def test_case_only_cannot_publish_existing_pending_candidate(managed):
    cid = managed.candidate()
    with managed.versions._connect() as conn:
        conn.execute("UPDATE knowledge_gaps SET used_extra_data=TRUE,status='case_only'")
    with pytest.raises(ValueError, match="case-only"):
        publish(managed, cid)
    assert managed.client.created == 0


def test_privacy_correction_after_publish_read_blocks_remote_creation(managed, monkeypatch):
    cid = managed.candidate()
    original = managed.versions.publish

    def correct_then_publish(candidate, edits, policy):
        corrected = managed.service.submit_human_reply(
            candidate["gap_id"], "此回复使用了私有订单信息", True,
            account_id="operator", binding_id="binding",
        )
        assert corrected["gap"]["used_extra_data"] is True
        return original(candidate, edits, policy)

    monkeypatch.setattr(managed.versions, "publish", correct_then_publish)
    with pytest.raises(ValueError, match="case-only"):
        publish(managed, cid)
    assert managed.client.created == 0
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == []


def test_privacy_correction_rereads_provider_after_concurrent_publication(managed, monkeypatch):
    cid = managed.candidate()
    original = managed.versions.quarantine_case_only

    def publish_then_correct(*args, **kwargs):
        # The feedback service already observed provider=legacy, then a publish
        # commits before the correction takes its own locks.
        publish(managed, cid)
        return original(*args, **kwargs)

    monkeypatch.setattr(managed.versions, "quarantine_case_only", publish_then_correct)
    corrected = managed.service.submit_human_reply(
        "gap-1", "此回复使用了私有账号信息", True,
        account_id="operator", binding_id="binding",
    )
    assert corrected["gap"]["status"] == "case_only"
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == []
    managed.service._verify_due_managed(20)
    assert managed.client.deleted == ["remote-1"]


def test_cross_business_target_is_rejected_before_remote_write(managed):
    with managed.versions._connect() as conn:
        conn.execute("INSERT INTO knowledge_managed(business_id,knowledge_id,active_revision_id) VALUES('other','WK-other','other-revision')")
    with pytest.raises(ValueError, match="not active in this business"):
        publish(managed, managed.candidate(), target_managed_knowledge_id="WK-other")
    assert managed.client.created == 0


def test_withdrawal_of_superseded_candidate_is_rejected(managed):
    cid = managed.candidate()
    first = publish(managed, cid)
    publish(managed, managed.candidate(), target_managed_knowledge_id=first["candidate"]["managed_knowledge_id"])
    with pytest.raises(ValueError, match="newer knowledge version"):
        managed.service.rollback_candidate(cid, "stale rollback", "operator", "binding")
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == ["remote-2"]


def test_first_publication_withdrawal_removes_visibility_before_delete_completion(managed):
    cid = managed.candidate()
    publish(managed, cid, replaces_legacy_document_ids=["old"])
    managed.service.rollback_candidate(cid, "withdraw", "operator", "binding")
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == []
    assert managed.versions.active_snapshot("merchant")["suppressed_legacy_ids"] == []
    assert managed.client.deleted == ["remote-1"]


def test_withdrawn_candidate_can_republish_under_the_same_stable_identity(managed):
    cid = managed.candidate()
    first = publish(managed, cid)
    kid = first["candidate"]["managed_knowledge_id"]
    managed.service.rollback_candidate(cid, "withdraw", "operator", "binding")
    second = publish(managed, cid, target_managed_knowledge_id=kid, title="修订标题")
    assert second["candidate"]["managed_knowledge_id"] == kid
    assert second["candidate"]["revision_id"] != first["candidate"]["revision_id"]
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == ["remote-2"]


def test_reader_cannot_publish_even_with_existing_candidate_id(managed):
    cid = managed.candidate()
    # Give the reader their own candidate: ownership alone is not publishing authority.
    with managed.versions._connect() as conn:
        conn.execute("UPDATE knowledge_candidates SET account_id='reader',binding_id='binding-2' WHERE candidate_id=%s", (cid,))
        conn.execute("UPDATE knowledge_gaps SET account_id='reader',binding_id='binding-2'")
    with pytest.raises(PermissionError):
        managed.service.publish_candidate(cid, {}, "reader", "binding-2")
    assert managed.client.created == 0


def test_case_only_flag_before_indexing_completes_prevents_activation(managed):
    managed.client.indexed = False
    result = publish(managed, managed.candidate())
    with managed.versions._connect() as conn:
        conn.execute("UPDATE knowledge_gaps SET used_extra_data=TRUE,status='case_only'")
    managed.client.indexed = True
    result = managed.versions.progress(result["publish"]["revision_id"])
    assert result["candidate"]["status"] == "verification_failed"
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == []


def test_scoped_drafting_does_not_call_unauthorized_global_legacy_gateway(managed, monkeypatch):
    def forbidden(_query):
        raise AssertionError("global legacy read must not run")
    monkeypatch.setattr(managed.service, "_existing_knowledge", forbidden)
    monkeypatch.setattr(managed.service.rag, "search", forbidden)
    draft = managed.service._generate_candidate({"gap_id": "synthetic", "account_id": "operator", "binding_id": "binding", "question": "测试问题"}, "人工答复")
    assert draft["standard_answer"]


def test_verification_retry_limit_uses_existing_review_configuration(managed):
    managed.service.review_config.verification_max_attempts = 2
    managed.client.indexed = False
    result = publish(managed, managed.candidate())
    assert result["candidate"]["status"] == "awaiting_verification"
    result = managed.versions.progress(result["publish"]["revision_id"])
    assert result["candidate"]["status"] == "verification_failed"


@pytest.mark.parametrize("indexed", [False, True])
def test_human_reply_case_only_correction_revokes_pending_or_active_version(managed, indexed):
    managed.client.indexed = indexed
    cid = managed.candidate()
    published = publish(managed, cid)
    rid = published["publish"]["revision_id"]
    corrected = managed.service.submit_human_reply(
        published["candidate"]["gap_id"], "此答复使用了订单信息", True,
        source_note="订单个案", account_id="operator", binding_id="binding",
    )
    assert corrected["candidate"] is None
    assert corrected["gap"]["status"] == "case_only"
    assert corrected["gap"]["used_extra_data"] is True
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == []
    managed.client.indexed = True
    recovered = managed.versions.progress(rid)
    assert recovered["candidate"]["status"] == "case_only"
    assert not recovered["candidate"]["is_active"]
    with pytest.raises(ValueError, match="case-only"):
        publish(managed, cid)
    # Local revocation already took effect; the existing worker queues cleanup.
    managed.service._verify_due_managed(20)
    assert managed.client.deleted == ["remote-1"]
    with managed.versions._connect() as conn:
        row = conn.execute("SELECT * FROM knowledge_candidates WHERE candidate_id=%s", (cid,)).fetchone()
        assert row["status"] == "case_only"
        assert conn.execute("SELECT used_extra_data FROM knowledge_gaps WHERE gap_id=%s", (row["gap_id"],)).fetchone()["used_extra_data"] is True


def test_human_reply_case_only_correction_restores_safe_predecessor(managed):
    first = publish(managed, managed.candidate(), replaces_legacy_document_ids=["old-1"])
    cid = managed.candidate()
    second = publish(managed, cid, target_managed_knowledge_id=first["candidate"]["managed_knowledge_id"], replaces_legacy_document_ids=["old-2"])
    managed.service.submit_human_reply(second["candidate"]["gap_id"], "使用了账号权限", True, account_id="operator", binding_id="binding")
    snapshot = managed.versions.active_snapshot("merchant")
    assert snapshot["knowledge_ids"] == ["remote-1"]
    assert snapshot["suppressed_legacy_ids"] == ["old-1"]
    assert snapshot["managed_knowledge_ids"] == {"remote-1": first["candidate"]["managed_knowledge_id"]}
    with pytest.raises(ValueError, match="case-only"):
        managed.service.rollback_candidate(cid, "cannot reopen private knowledge", "operator", "binding")


def test_activation_regression_search_uses_realistic_active_scope_without_predecessor(managed):
    first = publish(managed, managed.candidate())
    other = publish(managed, managed.candidate())
    assert managed.client.search_allowlists[-1] == ["remote-1", "remote-2"]
    replacement = publish(managed, managed.candidate(), target_managed_knowledge_id=first["candidate"]["managed_knowledge_id"])
    assert managed.client.search_allowlists[-1] == ["remote-2", "remote-3"]
    snapshot = managed.versions.active_snapshot("merchant")
    assert set(snapshot["knowledge_ids"]) == {other["publish"]["document_id"], replacement["publish"]["document_id"]}


def test_new_version_not_activated_if_crowded_retrieval_only_returns_existing_knowledge(managed, monkeypatch):
    publish(managed, managed.candidate())
    monkeypatch.setattr(managed.client, "search", lambda _kb, _question, _ids: [{"document_id": "remote-1", "content": "existing knowledge"}])
    second = publish(managed, managed.candidate())
    assert second["candidate"]["status"] == "awaiting_verification"
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == ["remote-1"]


def test_answer_validation_failure_keeps_predecessor_active_and_audits_revision(managed):
    first = publish(managed, managed.candidate())

    class FailedValidator(FakeAnswerValidator):
        def evaluate(self, revision, allowlist):
            report = super().evaluate(revision, allowlist)
            report["passed"] = False
            report["cases"][0]["passed"] = False
            return report

    managed.versions.answer_validator = FailedValidator()
    second = publish(managed, managed.candidate(), target_managed_knowledge_id=first["candidate"]["managed_knowledge_id"])
    assert second["candidate"]["status"] == "awaiting_verification"
    assert second["candidate"]["answer_evaluation_json"]["passed"] is False
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == ["remote-1"]
    with managed.versions._connect() as conn:
        revision = conn.execute("SELECT * FROM knowledge_revisions WHERE revision_id=%s", (second["publish"]["revision_id"],)).fetchone()
        assert revision["answer_evaluation_json"]["content_hash"] == revision["content_hash"]
        assert revision["approved_answer_json"]["standard_answer"]


def test_default_publish_queues_answer_replay_and_mock_worker_cannot_activate(managed):
    managed.versions.answer_validator = None
    result = publish(managed, managed.candidate())
    assert result["candidate"]["status"] == "awaiting_verification"
    assert result["candidate"]["answer_evaluation_json"] is None
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == []
    result = managed.versions.progress(result["publish"]["revision_id"])
    report = result["candidate"]["answer_evaluation_json"]
    assert report["error_code"] == "real_model_required"
    assert report["simulation"] is True and report["passed"] is False
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == []


def test_mismatched_answer_report_cannot_activate_even_with_fake_validator(managed):
    class StaleValidator(FakeAnswerValidator):
        def evaluate(self, revision, allowlist):
            return {**super().evaluate(revision, allowlist), "content_hash": "stale"}

    managed.versions.answer_validator = StaleValidator()
    result = publish(managed, managed.candidate())
    assert result["candidate"]["status"] == "awaiting_verification"
    assert managed.versions.active_snapshot("merchant")["knowledge_ids"] == []
