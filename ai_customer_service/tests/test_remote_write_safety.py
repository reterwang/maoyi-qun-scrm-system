"""Test-only publication must never issue a remote knowledge write."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.knowledge_gap_service import KnowledgeGapService
from app.knowledge_review_config import KnowledgeReviewConfig
from app.knowledge_versions import KnowledgeVersions
from app.weknora_client import WeKnoraClient


def settings():
    return Settings(_env_file=None, allow_remote_knowledge_writes=False,
                    local_knowledge_only=False, rag_upload_token="synthetic-upload-token",
                    weknora_api_key="synthetic-weknora-key", model_mock_mode=True,
                    rag_mock_mode=True, knowledge_business_groups_json="[]")


def test_remote_knowledge_writes_are_disabled_by_default():
    assert Settings(_env_file=None).allow_remote_knowledge_writes is False


def test_publish_and_rollback_endpoints_simulate_without_calling_services(monkeypatch):
    config = settings()
    monkeypatch.setattr("app.config.get_settings", lambda: config)
    import app.main as main
    monkeypatch.setattr(main, "settings", config)
    for name in ("publish_candidate", "rollback_candidate", "verify_candidate"):
        monkeypatch.setattr(main.knowledge_gap_service, name, lambda *args: pytest.fail("publication service must not be invoked"))
    client = TestClient(main.app)
    try:
        publish = client.post("/api/knowledge-candidates/synthetic/publish", json={"confirm": "PUBLISH_KNOWLEDGE"})
        assert publish.status_code == 200
        assert publish.json() == {"simulated": True, "written": False, "message": "模拟：写入成功"}
        rollback = client.post("/api/knowledge-candidates/synthetic/rollback", json={"confirm": "ROLLBACK_KNOWLEDGE", "reason": "synthetic"})
        assert rollback.status_code == 200 and rollback.json()["written"] is False
        verify = client.post("/api/knowledge-candidates/synthetic/verify")
        assert verify.status_code == 200 and verify.json()["written"] is False
    finally:
        client.close()


def test_legacy_write_helpers_stop_before_network_or_database(monkeypatch):
    service = KnowledgeGapService(settings())
    monkeypatch.setattr("app.knowledge_gap_service.httpx.Client", lambda **kwargs: pytest.fail("remote HTTP attempted"))
    monkeypatch.setattr("app.knowledge_gap_service.psycopg.connect", lambda *args, **kwargs: pytest.fail("publication database mutation attempted"))
    operations = [
        lambda: service.publish_candidate("synthetic", {}, "account", "binding"),
        lambda: service.rollback_candidate("synthetic", "synthetic", "account", "binding"),
        lambda: service.verify_candidate("synthetic", "account", "binding"),
        lambda: service._upsert_remote({"candidate_id": "synthetic"}, "synthetic knowledge"),
        lambda: service._delete_remote_document("synthetic", "synthetic", force_remote=True),
        lambda: service._upsert_document("synthetic", "synthetic knowledge", "synthetic", "RESTORE"),
    ]
    for operation in operations:
        with pytest.raises(RuntimeError, match="禁止"):
            operation()
    assert service.verify_due_candidates() == 0


def test_managed_write_lifecycle_is_disabled_before_remote_or_database(monkeypatch):
    service = KnowledgeVersions(settings())
    monkeypatch.setattr(service, "_connect", lambda: pytest.fail("managed publication database mutation attempted"))
    with pytest.raises(RuntimeError, match="禁止"):
        service.publish({}, {}, None)
    with pytest.raises(RuntimeError, match="禁止"):
        service.progress("synthetic")
    with pytest.raises(RuntimeError, match="禁止"):
        service.rollback({}, "synthetic")
    service.cleanup("synthetic")


def test_weknora_writes_stop_but_search_remains_available(monkeypatch):
    client = WeKnoraClient(settings())
    calls = []
    monkeypatch.setattr(client, "_request", lambda method, path, **kwargs: calls.append((method, path)) or {"success": True, "data": []})
    with pytest.raises(RuntimeError, match="禁止"):
        client.create("synthetic-kb", "synthetic title", "synthetic content", "synthetic-op")
    with pytest.raises(RuntimeError, match="禁止"):
        client.delete("synthetic-doc")
    assert calls == []
    assert client.search("synthetic-kb", "synthetic query", ["synthetic-doc"]) == []
    assert calls == [("POST", "/knowledge-search")]


def test_page_publication_controls_only_show_simulated_alerts():
    import re

    html = (Path(__file__).parents[1] / "app" / "knowledge_review.html").read_text(encoding="utf-8")
    controls = (
        ("模拟写入知识库", "simulatePublish", "模拟：写入成功"),
        ("模拟回滚", "simulateRollback", "模拟：回滚成功"),
        ("模拟验证", "simulateVerify", "模拟：验证成功，未执行线上发布验证"),
    )
    for label, function, message in controls:
        match = re.search(r"function\s+" + function + r"\s*\(\s*\)\s*\{([^{}]*)\}", html)
        assert match is not None, f"Missing simulation helper: {function}"
        body = match.group(1).strip()
        assert body == f'window.alert("{message}");'
        assert "fetch(" not in body
        assert f'addAction("{label}", {function})' in html
    assert not re.search(r"/(?:publish|rollback|verify)(?:[\"'`?]|\s|$)", html)
    for forbidden in ("/source", "/handoff-events", "/quality", "/api/chat"):
        assert forbidden not in html


def test_page_settings_cannot_enable_remote_knowledge_writes():
    config = settings()
    review = KnowledgeReviewConfig(config)
    review._apply({"publish_mode": "remote_publish", "rag_api_url": "https://example.test/search",
                   "rag_upsert_url": "https://example.test/upsert", "rag_delete_url": "https://example.test/delete"})
    assert config.allow_remote_knowledge_writes is False
    assert review.snapshot()["publish_simulated"] is True
