"""The independent knowledge review page and local QA save route."""

from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.knowledge_gap_service import CandidateConflictError


def client_without_lifespan(monkeypatch):
    config = Settings(_env_file=None, model_mock_mode=True, rag_mock_mode=True,
                      allow_remote_knowledge_writes=False, knowledge_business_groups_json="[]")
    monkeypatch.setattr("app.config.get_settings", lambda: config)
    import app.main as main
    monkeypatch.setattr(main, "settings", config)
    return main, TestClient(main.app)


def test_review_page_is_independent_and_not_cached(monkeypatch):
    main, client = client_without_lifespan(monkeypatch)
    monkeypatch.setattr(main, "knowledge_gap_service", SimpleNamespace())
    try:
        response = client.get("/knowledge-review")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert "知识审核" in response.text
        assert "knowledge_question" in response.text
        assert "standard_answer" in response.text
        assert "/api/knowledge-review/source" not in response.text
        assert "/api/handoff-events" not in response.text
        assert "/api/quality-observations" not in response.text
    finally:
        client.close()


def test_qa_save_route_persists_exact_form_without_publishing(monkeypatch):
    main, client = client_without_lifespan(monkeypatch)
    calls = []
    form = {"revision": "synthetic-revision", "knowledge_question": "演示功能如何使用？",
            "standard_answer": "打开演示入口并按页面指引操作。", "notes": ""}

    def save(identity, values, account, binding):
        calls.append((identity, values, account, binding))
        return {"candidate_id": identity, **values, "revision": "synthetic-next-revision", "status": "pending_review"}

    monkeypatch.setattr(main, "knowledge_gap_service", SimpleNamespace(
        save_candidate=save,
        publish_candidate=lambda *args: pytest.fail("saving must not publish"),
    ))
    try:
        response = client.put("/api/knowledge-candidates/synthetic-candidate?account_id=synthetic-account&binding_id=synthetic-binding", json=form)
        assert response.status_code == 200
        assert response.json()["notes"] == ""
        assert response.json()["revision"] == "synthetic-next-revision"
        assert calls[0][0:2] == ("synthetic-candidate", form)
    finally:
        client.close()


@pytest.mark.parametrize("error,status", [
    (CandidateConflictError("candidate changed"), 409),
    (KeyError("missing"), 404),
    (ValueError("question is required"), 400),
])
def test_qa_save_route_reports_validation_and_conflicts(monkeypatch, error, status):
    main, client = client_without_lifespan(monkeypatch)

    def save(*args):
        raise error

    monkeypatch.setattr(main, "knowledge_gap_service", SimpleNamespace(save_candidate=save))
    try:
        response = client.put("/api/knowledge-candidates/synthetic-candidate", json={
            "revision": "synthetic-revision", "knowledge_question": "演示问题",
            "standard_answer": "演示回答", "notes": "",
        })
        assert response.status_code == status
    finally:
        client.close()


def test_qa_save_requires_revision_and_rejects_unknown_fields(monkeypatch):
    main, client = client_without_lifespan(monkeypatch)
    monkeypatch.setattr(main, "knowledge_gap_service", SimpleNamespace(
        save_candidate=lambda *args: pytest.fail("invalid form must not be saved"),
    ))
    try:
        form = {"knowledge_question": "演示问题", "standard_answer": "演示答案", "notes": ""}
        assert client.put("/api/knowledge-candidates/synthetic-candidate", json=form).status_code == 422
        form.update(revision="synthetic-revision", scenario="unrequested legacy field")
        assert client.put("/api/knowledge-candidates/synthetic-candidate", json=form).status_code == 422
    finally:
        client.close()
