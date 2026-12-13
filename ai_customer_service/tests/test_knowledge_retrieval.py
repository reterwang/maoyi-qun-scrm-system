"""Business isolation and offline dual-provider failure regressions."""

import base64
import hashlib
import hmac
import json
import time
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.auth import chat_identity, signed_scope
from app.business_policy import BusinessPolicies
from app.config import Settings
from app.graph import OnlineReplyGraph
from app.knowledge_retrieval import KnowledgeRetrieval


def configured(**overrides):
    group = {"business_id": "merchant", "knowledge_base_id": "kb-a", "enabled": True,
             "legacy_enabled": True, "legacy_document_ids": ["old", "kept"],
             "members": [{"account_id": "a", "binding_id": "b"}, {"account_id": "a2", "binding_id": "b2"}],
             "publishers": [{"account_id": "a", "binding_id": "b"}]}
    return Settings(_env_file=None, **{"weknora_enabled": True, "knowledge_business_groups_json": json.dumps([group]), **overrides})


def document(identity, score=0.8):
    return {"document_id": identity, "chunk_id": identity + "-chunk", "content": identity, "score": score}


def retrieval(settings=None):
    service = KnowledgeRetrieval(settings or configured(), SimpleNamespace(search=lambda q: [document("old"), document("kept"), document("foreign")]))
    service.sources = SimpleNamespace(mode=lambda b: "hybrid")
    service.versions = SimpleNamespace(active_snapshot=lambda b: {
        "knowledge_ids": ["new"], "versions": {"new": "revision-1"},
        "suppressed_legacy_ids": ["old"], "knowledge_base_ids": ["kb-a"]})
    service.weknora = SimpleNamespace(search=lambda kb, q, ids: [document("new", 500), document("unmanaged")])
    return service


@pytest.mark.parametrize("identity", [{"account_id": "a", "binding_id": "b"}, {"account_id": "a2", "binding_id": "b2"}])
def test_same_business_shares_only_active_managed_and_allowed_legacy(identity):
    docs, diagnostic = retrieval().search("synthetic", identity)
    assert {d["document_id"] for d in docs} == {"kept", "new"}
    assert all(d["business_id"] == "merchant" for d in docs)
    assert next(d for d in docs if d["backend"] == "weknora")["version"] == "revision-1"
    assert not diagnostic["degraded"]


def test_different_business_or_binding_cannot_query_providers():
    with pytest.raises(PermissionError):
        retrieval().search("synthetic", {"account_id": "a", "binding_id": "forged", "knowledge_base_id": "kb-a"})


def test_equal_rank_fusion_ignores_incomparable_raw_scores():
    service = retrieval()
    service.legacy.search = lambda q: [document("kept", 0.001)]
    docs, _ = service.search("synthetic", {"account_id": "a", "binding_id": "b"})
    assert docs[0]["score"] == docs[1]["score"] == 1 / 61
    assert {d["provider_score"] for d in docs} == {0.001, 500}


@pytest.mark.parametrize("global_enabled,group_enabled", [(False, True), (True, False)])
def test_disable_pilot_keeps_obsolete_rule_suppressed(global_enabled, group_enabled):
    settings = configured(weknora_enabled=global_enabled)
    groups = json.loads(settings.knowledge_business_groups_json)
    groups[0]["enabled"] = group_enabled
    settings.knowledge_business_groups_json = json.dumps(groups)
    service = retrieval(settings)
    service.weknora.search = lambda *args: pytest.fail("disabled provider queried")
    docs, _ = service.search("synthetic", {"account_id": "a", "binding_id": "b"})
    assert [d["document_id"] for d in docs] == ["kept"]


def test_empty_active_allowlist_does_not_search_whole_weknora():
    service = retrieval()
    service.versions.active_snapshot = lambda b: {"knowledge_ids": [], "versions": {}, "suppressed_legacy_ids": [], "knowledge_base_ids": []}
    service.weknora.search = lambda *args: pytest.fail("empty allowlist queried")
    docs, _ = service.search("synthetic", {"account_id": "a", "binding_id": "b"})
    assert {d["document_id"] for d in docs} == {"old", "kept"}


@pytest.mark.parametrize("outage,active", [(False, True), (True, True), (False, False)])
def test_weknora_only_never_queries_legacy_even_on_outage_or_empty_inventory(outage, active):
    settings = configured()
    groups = json.loads(settings.knowledge_business_groups_json)
    groups[0]["legacy_enabled"] = False
    groups[0]["legacy_document_ids"] = []
    settings.knowledge_business_groups_json = json.dumps(groups)
    service = retrieval(settings)
    service.legacy.search = lambda *args: pytest.fail("retired legacy provider queried")
    if not active:
        service.versions.active_snapshot = lambda b: {"versions": {}, "suppressed_legacy_ids": [], "knowledge_base_ids": []}
        service.weknora.search = lambda *args: pytest.fail("empty allowlist queried")
    elif outage:
        def unavailable(*args):
            raise TimeoutError("synthetic")
        service.weknora.search = unavailable
    docs, diagnostics = service.search("synthetic", {"account_id": "a", "binding_id": "b"})
    assert "legacy" not in diagnostics["backends"]
    assert diagnostics["degraded"] is outage
    assert {d["document_id"] for d in docs} == ({"new"} if active and not outage else set())


@pytest.mark.parametrize("mode,expected", [("legacy", {"kept"}), ("weknora", {"new"}), ("hybrid", {"kept", "new"})])
def test_button_selection_routes_only_selected_authorized_sources(mode, expected):
    service = retrieval()
    service.sources.mode = lambda business: mode
    if mode == "legacy":
        service.weknora.search = lambda *args: pytest.fail("unselected WeKnora queried")
    if mode == "weknora":
        service.legacy.search = lambda *args: pytest.fail("unselected legacy queried")
    docs, status = service.search("synthetic", {"account_id": "a", "binding_id": "b"})
    assert {row["document_id"] for row in docs} == expected
    assert status["source_mode"] == mode


def test_selected_weknora_does_not_fall_back_when_unavailable():
    service = retrieval()
    service.sources.mode = lambda business: "weknora"
    service.legacy.search = lambda *args: pytest.fail("retired source queried")
    service.versions.active_snapshot = lambda b: {"versions": {}, "suppressed_legacy_ids": [], "knowledge_base_ids": []}
    docs, status = service.search("synthetic", {"account_id": "a", "binding_id": "b"})
    assert not docs
    assert status["degraded"]


def test_weknora_outage_preserves_suppression_and_sanitizes_error():
    service = retrieval()
    def fail(*args):
        raise TimeoutError("SYNTHETIC_PRIVATE_RESPONSE")
    service.weknora.search = fail
    docs, status = service.search("synthetic", {"account_id": "a", "binding_id": "b"})
    assert [d["document_id"] for d in docs] == ["kept"]
    assert status["degraded"]
    assert "PRIVATE" not in json.dumps(status)


def test_backend_outage_does_not_create_true_knowledge_gap():
    graph = OnlineReplyGraph.__new__(OnlineReplyGraph)
    graph.settings = configured()
    graph._prompt_json = lambda *args, **kwargs: {"sufficient": False, "coverage": "none", "recommended_action": "retry"}
    result = graph.retrieval_grader({"retrieval_diagnostics": [{"degraded": True}]})
    assert not result["knowledge_gap"]
    assert result["final_action"] == "transfer"
    assert not result["auto_send"]


def test_changed_knowledge_base_mapping_fails_closed():
    service = retrieval()
    groups = json.loads(service.settings.knowledge_business_groups_json)
    groups[0]["knowledge_base_id"] = "kb-b"
    service.policies = BusinessPolicies(configured(knowledge_business_groups_json=json.dumps(groups)))
    with pytest.raises(RuntimeError, match="mapping changed"):
        service.search("synthetic", {"account_id": "a", "binding_id": "b"})


@pytest.mark.parametrize("groups", [[None], [{"business_id": "a"}], [{"business_id": "a", "knowledge_base_id": "kb", "legacy_enabled": True}]])
def test_invalid_or_unscoped_legacy_configuration_rejected(groups):
    with pytest.raises(ValueError):
        BusinessPolicies(configured(knowledge_business_groups_json=json.dumps(groups)))


def encode(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def signed_login(expires=None):
    key = Ed25519PrivateKey.generate()
    public = encode(key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))
    body = encode(json.dumps({"iss": "scrm-admin", "username": "a", "binding_id": "b", "exp": expires or time.time() + 60}).encode())
    message = "v1." + body
    return public, message + "." + encode(key.sign(message.encode()))


def signed_review_scope(secret="s" * 32):
    body = encode(json.dumps({"account_id": "a", "binding_id": "b", "exp": time.time() + 60}).encode())
    return body + "." + hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()


def test_chat_identity_requires_valid_signed_login_and_ignores_client_scope():
    public, token = signed_login()
    assert chat_identity(configured(scrm_admin_public_key=public), "Bearer " + token, "") == {"account_id": "a", "binding_id": "b"}
    for authorization in [None, "Bearer forged", "Bearer " + token[:-4] + "xxxx"]:
        with pytest.raises(HTTPException) as error:
            chat_identity(configured(scrm_admin_public_key=public), authorization, "")
        assert error.value.status_code == 401


def test_expired_login_rejected():
    public, token = signed_login(time.time() - 60)
    with pytest.raises(HTTPException) as error:
        chat_identity(configured(scrm_admin_public_key=public), "Bearer " + token, "")
    assert error.value.status_code == 401


def test_default_scope_secret_cannot_authorize_shared_knowledge():
    with pytest.raises(HTTPException) as error:
        signed_scope("forged.token", configured())
    assert error.value.status_code == 503


@pytest.fixture
def open_api(monkeypatch):
    import app.config as config
    public, token = signed_login()
    settings = configured(
        model_mock_mode=True,
        rag_mock_mode=True,
        scrm_admin_public_key=public,
        knowledge_review_auth_required=False,
        knowledge_review_secret="s" * 32,
    )
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    import app.main as main
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main.app.state, "settings", settings, raising=False)
    calls = []
    def invoke(state):
        calls.append(state["request"])
        return {**state, "final_answer": "synthetic", "final_action": "reply", "control_state": "reply_ready", "answer_level": "direct"}
    monkeypatch.setattr(main, "runtime_graph", SimpleNamespace(invoke=invoke))
    monkeypatch.setattr(main, "trace_service", SimpleNamespace(create=lambda *args, **kwargs: None, finish=lambda *args: None,
                                                              response_from_state=main.TraceService.response_from_state))
    captured = []
    monkeypatch.setattr(main, "knowledge_gap_service", SimpleNamespace(
        capture_from_state=lambda *args: captured.append(args), conversation_type=main.KnowledgeGapService.conversation_type))
    return TestClient(main.app), token, calls, captured


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("auth_required", [False, True])
def test_open_api_accepts_without_credentials_regardless_of_scoped_config(open_api, monkeypatch, scoped, auth_required):
    import app.main as main
    client, _, calls, captured = open_api
    monkeypatch.setattr(main.settings, "knowledge_review_auth_required", auth_required)
    if not scoped:
        monkeypatch.setattr(main.settings, "weknora_enabled", False)
        monkeypatch.setattr(main.settings, "knowledge_business_groups_json", "[]")
    result = client.post("/api/chat", json={
        "conversation": {"conversation_id": "SIM:synthetic", "simulation_mode": True},
        "sender": {}, "current_message": {"content": "synthetic"}})
    assert result.status_code == 200
    assert len(calls) == 1
    assert calls[0]["conversation"]["account_id"] == "anonymous"
    assert calls[0]["conversation"]["binding_id"] == "public"
    assert captured == []


@pytest.mark.parametrize("channel", ["Authorization", "X-Knowledge-Review-Token", "review_token"])
@pytest.mark.parametrize("valid", [False, True])
def test_open_api_ignores_valid_or_invalid_credentials(open_api, channel, valid):
    client, token, calls, captured = open_api
    credential = token if channel == "Authorization" else signed_review_scope()
    if not valid:
        credential = "expired.invalid.token"
    headers, params = {}, {}
    if channel == "review_token":
        params[channel] = credential
    else:
        headers[channel] = "Bearer " + credential if channel == "Authorization" else credential
    result = client.post("/api/chat", headers=headers, params=params, json={
        "conversation": {"conversation_id": "SIM:synthetic", "simulation_mode": True},
        "sender": {}, "current_message": {"content": "synthetic"}})
    assert result.status_code == 200
    assert len(calls) == 1
    expected_labels = {"account_id": "a", "binding_id": "b"} if valid and channel != "Authorization" else {
        "account_id": "anonymous", "binding_id": "public",
    }
    assert calls[0]["conversation"]["account_id"] == expected_labels["account_id"]
    assert calls[0]["conversation"]["binding_id"] == expected_labels["binding_id"]
    assert captured == []


@pytest.mark.parametrize("conversation", [
    {"account_id": "client-account"},
    {"binding_id": "client-binding"},
    {"knowledge_base_id": "client-kb"},
    {"business_id": "client-business"},
    {"account_id": "client-account", "binding_id": "client-binding", "business_id": "client-business", "knowledge_base_id": "client-kb"},
])
def test_open_api_preserves_body_labels_without_signed_identity_injection(open_api, monkeypatch, conversation):
    import app.main as main
    client, token, calls, _ = open_api
    recorded = []
    monkeypatch.setattr(main.trace_service, "create", lambda trace_id, request, version, **kwargs: recorded.append(request))
    result = client.post("/api/chat", headers={"Authorization": "Bearer " + token}, json={
        "conversation": conversation, "sender": {}, "current_message": {"content": "synthetic"}})
    assert result.status_code == 200
    assert len(calls) == len(recorded) == 1
    expected = {"account_id": "anonymous", "binding_id": "public", **conversation}
    assert calls[0]["conversation"] == expected
    assert recorded[0]["conversation"] == expected


def test_scoped_review_settings_cannot_reconfigure_server_sources(open_api):
    client, token, _, _ = open_api
    result = client.put("/api/knowledge-review/settings", headers={"Authorization": "Bearer " + token},
                        json={"confirm": "UPDATE_KNOWLEDGE_SETTINGS", "publish_mode": "local_test",
                              "rag_api_url": "http://127.0.0.1/search", "rag_upsert_url": "http://127.0.0.1/upsert",
                              "rag_delete_url": "http://127.0.0.1/delete", "rag_timeout_seconds": 30,
                              "verification_max_attempts": 5, "verification_retry_seconds": 30})
    assert result.status_code == 403


@pytest.mark.parametrize("simulation", [False, True])
def test_knowledge_gap_is_captured_for_real_and_simulation_requests(open_api, monkeypatch, simulation):
    import app.main as main
    client, _, _, _ = open_api
    captured = []
    monkeypatch.setattr(main.runtime_graph, "invoke", lambda state: {
        **state, "final_action": "transfer", "knowledge_gap": True, "risk_level": "low",
    })
    def capture(trace_id, request, state, account_id, binding_id):
        captured.append((request, account_id, binding_id))
        return {"gap_id": "synthetic-gap"}
    monkeypatch.setattr(main.knowledge_gap_service, "capture_from_state", capture)
    response = client.post("/api/chat", json={
        "conversation": {"conversation_id": "SIM:synthetic" if simulation else "real-synthetic", "simulation_mode": simulation},
        "sender": {}, "current_message": {"content": "synthetic missing rule"},
    })
    assert response.status_code == 200
    assert response.json()["knowledge_gap"] is True
    assert response.json()["knowledge_review_status"] == "captured"
    assert response.json()["knowledge_gap_id"] == "synthetic-gap"
    assert len(captured) == 1
    assert captured[0][0]["conversation"]["simulation_mode"] is simulation
    assert captured[0][1:] == ("anonymous", "public")


def test_capture_failure_is_reported_without_breaking_chat_or_leaking_error(open_api, monkeypatch, caplog):
    import app.main as main
    client, _, _, _ = open_api
    monkeypatch.setattr(main.runtime_graph, "invoke", lambda state: {
        **state, "final_action": "transfer", "knowledge_gap": True,
    })
    def unavailable(*args):
        raise RuntimeError("synthetic-private-database-details")
    monkeypatch.setattr(main.knowledge_gap_service, "capture_from_state", unavailable)
    response = client.post("/api/chat", json={"conversation": {}, "sender": {}, "current_message": {"content": "synthetic"}})
    assert response.status_code == 200
    assert response.json()["knowledge_review_status"] == "failed"
    assert response.json()["knowledge_gap_id"] == ""
    assert "synthetic-private-database-details" not in response.text + caplog.text
    assert "Knowledge review capture failed" in caplog.text


def test_context_labels_are_shared_by_chat_and_review_without_requiring_valid_signature(open_api, monkeypatch):
    import app.main as main
    client, _, calls, _ = open_api
    token = signed_review_scope() + "-invalid-signature"
    saved = []
    monkeypatch.setattr(main.knowledge_gap_service, "list_gaps", lambda status, limit, account, binding: saved.append((account, binding)) or [], raising=False)
    monkeypatch.setattr(main.knowledge_gap_service, "stats", lambda *args: {}, raising=False)
    params = {"review_token": token}
    assert client.post("/api/chat", params=params, json={"conversation": {}, "sender": {}, "current_message": {"content": "synthetic"}}).status_code == 200
    assert client.get("/api/knowledge-gaps", params=params).status_code == 200
    assert saved == [(calls[0]["conversation"]["account_id"], calls[0]["conversation"]["binding_id"])] == [("a", "b")]
    explicit = {**params, "account_id": "explicit-account", "binding_id": "explicit-binding"}
    assert client.get("/api/knowledge-gaps", params=explicit).status_code == 200
    assert saved[-1] == ("explicit-account", "explicit-binding")
