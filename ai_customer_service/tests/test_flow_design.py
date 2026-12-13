"""Current flow metadata must describe only the active six-node ask graph."""

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import BASE_DIR, Settings
from app.flow_metadata import flow_metadata
from app.flow_spec import EDGES, GRAPH_VERSION, NODE_IDS
from app.graph import OnlineReplyGraph


def settings(**overrides):
    return Settings(_env_file=None, model_mock_mode=True, rag_mock_mode=True,
                    prompts_dir=BASE_DIR / "prompts", skills_dir=BASE_DIR / "skills", **overrides)


def test_graph_wiring_and_metadata_only_expose_six_active_nodes():
    graph = OnlineReplyGraph(settings(), SimpleNamespace(record_node=lambda *args, **kwargs: None))
    compiled = graph.graph.get_graph()
    assert GRAPH_VERSION == "3.0.0"
    assert NODE_IDS == ("load_context", "input_guard", "understand_and_decide", "mcp_ask", "answer_verifier", "finalize")
    assert set(compiled.nodes) == set(NODE_IDS) | {"__start__", "__end__"}
    assert {(edge.source, edge.target) for edge in compiled.edges} == {(edge["source"], edge["target"]) for edge in EDGES}
    assert len(EDGES) == 10
    meta = flow_metadata(settings())
    assert [node["id"] for node in meta["nodes"]] == list(NODE_IDS)
    assert meta["stage_order"] == list(NODE_IDS)
    assert [stage["id"] for stage in meta["stage_views"]] == list(NODE_IDS)
    assert [stage["id"] for stage in meta["overview"]["stages"]] == ["mcp_ask", "answer_verifier", "finalize"]
    verification = [edge for edge in EDGES if edge["source"] == "answer_verifier"]
    assert len(verification) == 1 and verification[0]["target"] == "finalize" and verification[0]["router"] is None


def test_current_rules_views_intents_and_contracts_have_no_obsolete_stage_references():
    meta = flow_metadata(settings())
    rules = {rule["id"]: rule for rule in meta["rules"]}
    assert len(rules) == meta["coverage"]["rule_count"]
    assert {rule["stage"] for rule in rules.values()} == set(NODE_IDS) | {"__global__"}
    edges = {edge["id"] for edge in EDGES}
    for rule in rules.values():
        assert set(rule["next"]) <= set(NODE_IDS) | {"__end__"}
        assert set(rule["edge_ids"]) <= edges
        assert rule["edge_ids"] == [f'{rule["stage"]}__{target}' for target in rule["next"]]
    referenced = set()
    for stage in meta["stage_views"]:
        linked = list(stage["field_rule_ids"])
        for group in stage["execution"]:
            linked.extend(group["rule_ids"])
            assert all(rules[identity]["phase"] != "policy" for identity in group["rule_ids"])
        if stage["model"]:
            linked.extend(stage["model"]["policy_rule_ids"])
            linked.extend(stage["model"]["result_rule_ids"])
        assert all(identity in rules for identity in linked)
        referenced.update(linked)
    assert referenced == set(rules)
    for group in meta["intent_groups"]:
        assert set(group["stage_notes"]) == {"understand_and_decide", "mcp_ask", "answer_verifier", "finalize"}
    assert all(contract["stage"] in NODE_IDS for contract in meta["contracts"])
    assert not {"query_planner", "retrieval", "retrieval_grader", "answer_generator"} & {rule["stage"] for rule in rules.values()}
    assert not {"SELLING_OVERVIEW", "UNBLOCK", "SIGNED", "UNSHIPPED"} & {item["id"] for item in meta["predicates"]}
    for intent in meta["intents"]:
        for source in intent["sources"]:
            assert set(source["rule_ids"]) <= rules.keys()


def test_ask_contract_and_verifier_terminal_rules_are_explicit():
    meta = flow_metadata(settings())
    contracts = {contract["id"]: contract for contract in meta["contracts"]}
    assert set(contracts) == {"decision", "verification", "response", "ask_request", "ask_result"}
    fields = {field["name"]: field for field in contracts["ask_request"]["fields"]}
    assert set(fields) == {"question", "images", "session_id", "knowledge_base_ids"}
    assert not any(field["required"] for field in fields.values())
    assert fields["images"]["constraints"]["maxItems"] == 5
    image = fields["images"]["items"]
    assert image["type"] == "object" and set(image["properties"]) == {"data"}
    assert image["properties"]["data"]["required"] and image["properties"]["data"]["type"] == "string"
    from app.flow_contracts import ASK_CONTRACTS
    image_schema = ASK_CONTRACTS[0][2]["properties"]["images"]["items"]
    assert image_schema["additionalProperties"] is False
    assert image_schema["properties"]["data"]["description"] == "Base64 data URI (web format) or raw Base64 image bytes"
    result = {field["name"] for field in contracts["ask_result"]["fields"]}
    assert {"answer", "status", "evidence_status", "duration_ms", "agent_id", "citations", "error"} <= result
    rules = {rule["id"]: rule for rule in meta["rules"]}
    assert rules["ASK02"]["next"] == ["finalize"] and "不丢图" in rules["ASK02"]["action"]
    assert "旧纯文本schema" in rules["ASK02"]["action"] and "8 MiB" in rules["ASK02"]["action"] and "20 MiB" in rules["ASK02"]["action"]
    assert "images=[{data:Base64 data URI}]" in rules["ASK01"]["action"] and "不记录Base64" in rules["ASK01"]["action"]
    assert "只调用一次且不重试" in rules["ASK03"]["action"]
    assert rules["ASK04"]["next"] == ["answer_verifier"]
    assert "伪造" in rules["ASK04"]["action"] and "自评分" in rules["ASK04"]["action"]
    assert "纯寒暄" in rules["AV02"]["action"]
    assert "不重新ask" in rules["AV04"]["action"] and rules["AV04"]["next"] == ["finalize"]
    assert {contract["stage"] for contract in contracts.values()} == {"understand_and_decide", "answer_verifier", "mcp_ask", "finalize"}


@pytest.mark.parametrize("state,source,target", [
    ({}, "input_guard", "understand_and_decide"),
    ({"final_action": "no_reply"}, "input_guard", "finalize"),
    ({"error": {"type": "synthetic"}}, "input_guard", "finalize"),
    ({"intents": ["greeting"]}, "understand_and_decide", "mcp_ask"),
    ({"intents": ["platform_membership"]}, "understand_and_decide", "mcp_ask"),
    ({"final_action": "clarify"}, "understand_and_decide", "finalize"),
    ({}, "mcp_ask", "answer_verifier"),
    ({"final_action": "transfer"}, "mcp_ask", "finalize"),
])
def test_display_router_keys_match_runtime(state, source, target):
    graph = OnlineReplyGraph.__new__(OnlineReplyGraph)
    graph.settings = settings()
    edges = [edge for edge in EDGES if edge["source"] == source and edge["router"]]
    key = getattr(graph, edges[0]["router"])(state)
    assert next(edge["target"] for edge in edges if edge["route_key"] == key) == target


def test_existing_fixed_responses_and_intent_origins_remain_unchanged():
    graph = OnlineReplyGraph(settings(), SimpleNamespace(record_node=lambda *args, **kwargs: None))
    meta = flow_metadata(settings())
    rules = {rule["id"]: rule for rule in meta["rules"]}
    for identity, query in [("D02", "现在手机什么价格"), ("D03", "我要投诉")]:
        assert graph._fixed_business_decision(query, {})["fixed_reply"] == rules[identity]["fixed_response"]
    intents = {intent["id"]: intent for intent in meta["intents"]}
    assert intents["transaction_risk"]["origin"] == intents["membership_query"]["origin"] == "compatibility"
    assert meta["coverage"]["known_intent_count"] == 17
    legacy = json.loads((BASE_DIR / "app" / "legacy" / "flow_v1.json").read_text(encoding="utf-8"))
    assert len(legacy["nodes"]) == 13 and len(legacy["edges"]) == 21
    assert "understand_and_decide" not in legacy["stage_order"]


@pytest.mark.parametrize("verification_enabled", [True, False])
def test_flow_api_is_readonly_and_desktop_graph_has_all_active_coordinates(monkeypatch, verification_enabled):
    config = settings(model_token="synthetic-private-model-token", rag_mcp_token="synthetic-private-mcp-token",
                      answer_verification_enabled=verification_enabled)
    monkeypatch.setattr("app.config.get_settings", lambda: config)
    import app.main as main
    monkeypatch.setattr(main, "settings", config)
    monkeypatch.setattr(main, "runtime_graph", SimpleNamespace(invoke=lambda *args: pytest.fail("read-only flow")))
    monkeypatch.setattr("app.model_service.ModelService.complete_json", lambda *args, **kwargs: pytest.fail("read-only flow"))
    client = TestClient(main.app)
    try:
        response = client.get("/api/flow")
        assert response.status_code == 200 and "synthetic-private" not in response.text
        meta = response.json()
        assert set(meta["parameters"]) == {"rag_backend", "answer_source", "rag_mcp_ask_timeout_seconds", "force_manual_review", "answer_verification_enabled"}
        assert meta["parameters"]["answer_verification_enabled"] is verification_enabled
        assert [node["id"] for node in meta["nodes"]] == list(NODE_IDS) and len(meta["edges"]) == 10
        rules = {rule["id"]: rule for rule in meta["rules"]}
        assert rules["AV_SKIP"]["next"] == ["finalize"] and "不记录passed" in rules["AV_SKIP"]["action"]
        assert "answer_verification_enabled=true" in rules["AV02"]["condition"]
        verifier = next(stage for stage in meta["stage_views"] if stage["id"] == "answer_verifier")
        assert verifier["model"]["call_when"].startswith("answer_verification_enabled=true")
        assert any("AV_SKIP" in group["rule_ids"] for group in verifier["execution"])
        page = client.get("/flow").text
    finally:
        client.close()
    assert "@media" not in page and "mobileNavigation" not in page
    positions = page.split("const positions=", 1)[1].split(";", 1)[0]
    assert all(identity + ":[" in positions for identity in NODE_IDS)
    assert "query_planner" not in positions and "answer_generator" not in positions
    assert "纯寒暄直接生成" not in page
    assert 'href="/flow/legacy"' in page
