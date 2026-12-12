"""Generation isolation with synthetic rows and an explicitly supplied test DSN."""

import json
import os
import uuid
from copy import deepcopy
from types import SimpleNamespace

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.quality_observations import QualityObservationService
from app.trace_service import TraceService


@pytest.fixture
def generation_db():
    dsn = os.environ.get("SCRM_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("SCRM_TEST_DATABASE_URL is required for isolated database checks")
    schema = "test_trace_generations_" + uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    scoped = make_conninfo(dsn, options=f"-csearch_path={schema}")
    service = TraceService(scoped)
    try:
        service.initialize()
        # Recreate the pre-generation shape before inserting a historical trace.
        with psycopg.connect(scoped) as conn:
            conn.execute("ALTER TABLE ai_traces DROP COLUMN workflow_generation")
        with psycopg.connect(scoped) as conn:
            conn.execute("""INSERT INTO ai_traces (
                trace_id, session_id, query, status, final_action, graph_version,
                request_json, response_json, error_json
            ) VALUES ('historical', 'old-session', 'Synthetic historical question', 'completed', 'reply',
                      '2.0.0', %s::jsonb, %s::jsonb, %s::jsonb)""", (
                json.dumps({"conversation": {"account_id": "old-account", "binding_id": "synthetic"},
                            "current_message": {"content": "Synthetic historical question"},
                            "unknown_old_field": ["keep", 17]}),
                json.dumps({"reply": "Synthetic historical answer", "skill_id": "old-skill",
                            "versions": {"graph": "2.0.0"}, "unknown_old_field": {"keep": True}}),
                json.dumps({"historical": "unchanged"}),
            ))
            conn.execute("""INSERT INTO ai_trace_nodes (
                trace_id,sequence,node_name,status,input_json,output_json,error_json
            ) VALUES ('historical',1,'event_understanding','completed',%s::jsonb,%s::jsonb,%s::jsonb)""", (
                json.dumps({"historical_input": [1, 2]}),
                json.dumps({"intents": ["membership_query"], "confidence": 0.7, "old_flag": "keep"}),
                json.dumps({"old_error": None}),
            ))
        before = deepcopy(service.get("historical"))
        service.initialize()
        service.initialize()
        request = {"conversation": {"account_id": "new-account", "binding_id": "synthetic"},
                   "current_message": {"content": "Synthetic merged question"}}
        service.create("merged-a", request, "2.0.0", workflow_generation="merged")
        service.create("merged-b", request, "2.0.0", workflow_generation="merged")
        service.create("default-legacy", {"conversation": {"account_id": "old-account"}}, "custom-old")
        yield service, before
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_initialize_adds_legacy_default_without_rewriting_historical_payload(generation_db):
    service, before = generation_db
    after = deepcopy(service.get("historical"))
    assert after["trace"].pop("workflow_generation") == "legacy"
    assert after == before
    assert service.get("default-legacy")["trace"]["workflow_generation"] == "legacy"
    assert service.get("merged-a")["trace"]["workflow_generation"] == "merged"


def test_generation_filters_isolate_accounts_totals_and_pages(generation_db):
    service, _ = generation_db
    merged = service.list_traces(workflow_generation="merged", page_size=1)
    second = service.list_traces(workflow_generation="merged", page_size=1, page=2)
    assert merged["total"] == second["total"] == 2
    assert {merged["items"][0]["trace_id"], second["items"][0]["trace_id"]} == {"merged-a", "merged-b"}
    legacy = service.list_traces(workflow_generation="legacy")
    assert {row["trace_id"] for row in legacy["items"]} == {"historical", "default-legacy"}
    assert service.list_traces()["total"] == 4
    assert service.list_traces(account_id="old-account", workflow_generation="merged")["total"] == 0
    assert {row["account_id"]: row["trace_count"] for row in service.list_accounts(workflow_generation="merged")["items"]} == {"new-account": 2}
    assert {row["account_id"]: row["trace_count"] for row in service.list_accounts(workflow_generation="legacy")["items"]} == {"old-account": 2}
    assert len(service.list_accounts()["items"]) == 2


def test_quality_database_query_reads_merged_understanding_node(generation_db):
    service, _ = generation_db
    with psycopg.connect(service.database_url) as conn:
        conn.execute("""INSERT INTO ai_trace_nodes(trace_id,sequence,node_name,status,input_json,output_json)
            VALUES ('merged-a',1,'understand_and_decide','completed','{}',%s::jsonb)""",
            (json.dumps({"intents": ["platform_membership"], "confidence": 0.6,
                         "intent_confidence": 0.91, "workflow": "rag"}),))
    report = QualityObservationService(service.database_url).list("new-account", "synthetic", "all")
    item = next(item for item in report["items"] if item["trace_id"] == "merged-a")
    assert item["intent"]["raw"] == "platform_membership"
    assert item["intent"]["confidence"] == 0.91


@pytest.mark.parametrize("value", ["", "MERGED", "unknown", None, ["merged"]])
def test_create_rejects_unknown_generation_before_database(value):
    with pytest.raises(ValueError, match="流程世代"):
        TraceService("postgresql://unused").create("synthetic", {}, "test", workflow_generation=value)


@pytest.mark.parametrize("value", ["unknown", None, ["legacy"]])
def test_list_rejects_unknown_generation_before_database(value):
    service = TraceService("postgresql://unused")
    with pytest.raises(ValueError, match="流程世代"):
        service.list_traces(workflow_generation=value)
    with pytest.raises(ValueError, match="流程世代"):
        service.list_accounts(workflow_generation=value)


def test_response_workflow_is_optional_and_preserves_decision_reason():
    legacy = TraceService.response_from_state({"trace_id": "old", "skill_id": "historical-skill"})
    assert "workflow" not in legacy["decision_summary"]
    merged = TraceService.response_from_state({
        "trace_id": "new", "workflow": "rag", "decision_source": "model",
        "decision_result": {"reason_code": "understanding reason"},
        "boundary_result": {"reason_code": "boundary reason"}, "reason": "later verifier reason",
    })
    assert merged["decision_summary"]["workflow"] == {
        "route": "rag", "decision_source": "model", "reason": "understanding reason",
    }
    fallback = TraceService.response_from_state({"workflow": "stop", "boundary_result": {"reason_code": "boundary reason"}, "reason": "later reason"})
    assert fallback["decision_summary"]["workflow"]["reason"] == "boundary reason"


@pytest.fixture
def generation_api(monkeypatch):
    settings = Settings(_env_file=None, graph_version="old-env-label", model_mock_mode=True, rag_mock_mode=True,
                        allow_remote_knowledge_writes=False, langfuse_enabled=False, weknora_enabled=False)
    monkeypatch.setattr("app.config.get_settings", lambda: settings)
    import app.main as main
    calls = []
    stored = {
        "legacy-id": {"trace": {"trace_id": "legacy-id", "workflow_generation": "legacy",
                                 "response_json": {"old_payload": True}},
                      "nodes": [{"node_name": "skill_router", "output_json": {"skill_id": "old-skill"}}]},
        "merged-id": {"trace": {"trace_id": "merged-id", "workflow_generation": "merged"}, "nodes": []},
    }
    def list_traces(**kwargs):
        calls.append(("list", kwargs))
        return {"items": [], "total": 0, "page": kwargs["page"], "page_size": kwargs["page_size"]}
    def list_accounts(**kwargs):
        calls.append(("accounts", kwargs))
        return {"items": []}
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "trace_service", SimpleNamespace(
        get=lambda trace_id: deepcopy(stored.get(trace_id)), list_traces=list_traces,
        list_accounts=list_accounts, observation_status=lambda: {},
    ))
    monkeypatch.setattr(main, "knowledge_gap_service", SimpleNamespace(find_gap_for_trace=lambda *args: None))
    monkeypatch.setattr(main, "review_config", SimpleNamespace(snapshot=lambda: {"publish_mode": "simulation", "readiness": {"ready": False}}))
    client = TestClient(main.app)
    try:
        yield client, calls, stored
    finally:
        client.close()


def test_routes_fix_generation_and_legacy_accounts_precede_detail(generation_api):
    client, calls, _ = generation_api
    for prefix, expected in (("/api/traces", "merged"), ("/api/legacy/traces", "legacy")):
        assert client.get(prefix, params={"workflow_generation": "wrong", "page": 2, "account_id": "synthetic"}).status_code == 200
        assert calls[-1][1]["workflow_generation"] == expected
        assert calls[-1][1]["page"] == 2
        response = client.get(prefix + "/accounts", params={"workflow_generation": "wrong", "q": "synthetic"})
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert calls[-1] == ("accounts", {"q": "synthetic", "limit": 200, "workflow_generation": expected})
    assert "旧 Trace 记录" in client.get("/traces/legacy").text
    assert "旧 Trace 执行详情" in client.get("/traces/legacy/legacy-id").text
    assert '<h1>Trace 记录</h1>' in client.get("/traces").text


def test_legacy_details_validate_generation_and_generic_json_keeps_old_deep_links(generation_api):
    client, _, stored = generation_api
    before = deepcopy(stored)
    assert client.get("/api/legacy/traces/legacy-id").json() == stored["legacy-id"]
    # Generic JSON remains compatible; the new HTML redirects historical display.
    generic = client.get("/api/traces/legacy-id")
    assert generic.status_code == 200 and generic.json() == stored["legacy-id"]
    assert generic.headers["cache-control"] == "no-store"
    assert client.get("/api/legacy/traces/merged-id").status_code == 404
    assert client.get("/api/legacy/traces/missing").status_code == 404
    assert client.get("/api/traces/merged-id").json() == stored["merged-id"]
    assert stored == before


def test_legacy_flow_returns_frozen_bytes_without_runtime_settings(generation_api):
    from app.main import LEGACY_FLOW_SNAPSHOT_PATH
    client, _, _ = generation_api
    response = client.get("/api/flow/legacy")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.content == LEGACY_FLOW_SNAPSHOT_PATH.read_bytes()
    html = client.get("/flow/legacy")
    assert html.status_code == 200 and html.headers["cache-control"] == "no-store"
    assert 'fetch("/api/flow/legacy"' in html.text
    assert "历史定义与参数快照" in html.text
    assert client.get("/health").json()["graph_version"] == "2.0.0"


@pytest.mark.parametrize("path,target,caption,unrelated", [
    ("/flow", "/flow/legacy", "切换旧版", "/traces/legacy"),
    ("/flow/legacy", "/flow", "切换新版", "/traces/legacy"),
    ("/traces", "/traces/legacy", "切换旧版", "/flow/legacy"),
    ("/traces/legacy", "/traces", "切换新版", "/flow/legacy"),
    ("/traces/merged-id", "/traces/legacy", "切换旧版", "/flow/legacy"),
    ("/traces/legacy/legacy-id", "/traces", "切换新版", "/flow/legacy"),
])
def test_each_page_exposes_only_its_own_version_switch(generation_api, path, target, caption, unrelated):
    from html.parser import HTMLParser

    class Links(HTMLParser):
        def __init__(self):
            super().__init__()
            self.links = []

        def handle_starttag(self, tag, attrs):
            if tag == "a":
                self.links.append(dict(attrs))

    client, _, _ = generation_api
    html = client.get(path).text
    parsed = Links()
    parsed.feed(html)
    switches = [item for item in parsed.links if item.get("id") == "versionSwitch"]
    assert len(switches) == 1 and switches[0]["href"] == target
    assert caption in html
    assert all(item.get("href") != unrelated for item in parsed.links)
    assert any(item.get("href") == ("/traces" if path.startswith("/flow") else "/flow") for item in parsed.links)


def test_chat_marks_new_traces_with_actual_code_version(generation_api, monkeypatch):
    import app.main as main
    from app.graph import RUNTIME_GRAPH_VERSION
    client, calls, _ = generation_api
    def create(trace_id, request, graph_version, *, workflow_generation="legacy"):
        calls.append(("create", {"graph_version": graph_version, "workflow_generation": workflow_generation}))
    def invoke(state):
        return {**state, "graph_version": RUNTIME_GRAPH_VERSION, "workflow": "stop",
                "final_action": "no_reply", "control_state": "no_action", "answer_level": "none"}
    monkeypatch.setattr(main.trace_service, "create", create, raising=False)
    monkeypatch.setattr(main.trace_service, "finish", lambda *args: None, raising=False)
    monkeypatch.setattr(main.trace_service, "response_from_state", TraceService.response_from_state, raising=False)
    monkeypatch.setattr(main, "runtime_graph", SimpleNamespace(invoke=invoke))
    response = client.post("/api/chat", json={"conversation": {}, "sender": {}, "current_message": {"content": "Synthetic question"}})
    assert response.status_code == 200
    assert calls == [("create", {"graph_version": RUNTIME_GRAPH_VERSION, "workflow_generation": "merged"})]
