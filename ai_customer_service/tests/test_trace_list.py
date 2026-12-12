"""Local Trace indexing: account labels, time windows and stable pagination."""

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi.testclient import TestClient
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest

from app.config import Settings
from app.trace_service import TraceService


@pytest.fixture
def trace_db():
    dsn = os.environ.get("SCRM_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("SCRM_TEST_DATABASE_URL is required for isolated database checks")
    schema = "test_trace_list_" + uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    scoped = make_conninfo(dsn, options=f"-csearch_path={schema}")
    service = TraceService(scoped)
    service.initialize()
    start = datetime(2026, 11, 19, 0, 0, tzinfo=timezone.utc)
    rows = [
        ("trace-a", start, "merchant-a", "same-customer", "first question", "completed", "reply"),
        ("trace-b", start + timedelta(hours=1), "merchant-b", "merchant-a", "second question", "failed", "transfer"),
        ("trace-c", start + timedelta(hours=1), "merchant-a", "customer-3", "literal 100%_match", "running", None),
        ("trace-d", start + timedelta(days=1), None, "customer-4", "last question", "completed", "reject"),
    ]
    with psycopg.connect(scoped) as conn:
        for trace_id, stamp, account, user, query, status, action in rows:
            conversation = {"conversation_id": "conversation-" + trace_id}
            if account is not None:
                conversation.update(account_id=account, binding_id="binding-" + account)
            conn.execute("""INSERT INTO ai_traces(trace_id,started_at,session_id,user_id,query,status,final_action,request_json)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s::jsonb)""",
                (trace_id, stamp, conversation["conversation_id"], user, query, status, action,
                 json.dumps({"conversation": conversation, "private_large_field": "not a list field"})))
    try:
        yield service, start
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_trace_list_filters_account_label_not_customer_id(trace_db):
    service, _ = trace_db
    result = service.list_traces(account_id="merchant-a")
    assert [row["trace_id"] for row in result["items"]] == ["trace-c", "trace-a"]
    assert result["total"] == 2
    assert all(row["account_id"] == "merchant-a" for row in result["items"])
    assert all("request_json" not in row and "response_json" not in row for row in result["items"])
    assert service.list_traces(account_id="merchant-a' OR 1=1 --")["total"] == 0


def test_trace_list_uses_inclusive_start_exclusive_end_and_timezones(trace_db):
    service, start = trace_db
    result = service.list_traces(started_after=start, started_before=start + timedelta(days=1))
    assert [row["trace_id"] for row in result["items"]] == ["trace-c", "trace-b", "trace-a"]
    same = service.list_traces(started_after=start.astimezone(timezone(timedelta(hours=8))),
                              started_before=(start + timedelta(days=1)).astimezone(timezone(timedelta(hours=8))))
    assert [row["trace_id"] for row in same["items"]] == [row["trace_id"] for row in result["items"]]


def test_trace_list_paginates_stably_and_preserves_total_for_empty_page(trace_db):
    service, _ = trace_db
    pages = [service.list_traces(page=page, page_size=2) for page in (1, 2, 3)]
    assert [[row["trace_id"] for row in page["items"]] for page in pages] == [["trace-d", "trace-c"], ["trace-b", "trace-a"], []]
    assert all(page["total"] == 4 for page in pages)
    assert pages[2]["page"] == 3 and pages[2]["page_size"] == 2
    assert pages[0]["items"][0]["account_id"] is None


def test_trace_list_combines_status_action_keyword_and_escapes_wildcards(trace_db):
    service, _ = trace_db
    filtered = service.list_traces(account_id="merchant-b", status="failed", final_action="transfer", q="second")
    assert [row["trace_id"] for row in filtered["items"]] == ["trace-b"]
    assert service.list_traces(q="100%_match")["total"] == 1
    assert service.list_traces(q="100%_no-match")["total"] == 0
    assert service.list_traces(q="conversation-trace-a")["items"][0]["trace_id"] == "trace-a"
    assert service.list_traces(q="trace-b")["total"] == 1


@pytest.mark.parametrize("overrides", [
    {"status": "invalid"}, {"final_action": "invalid"}, {"page": 0}, {"page_size": 101},
    {"started_after": datetime(2026, 11, 19)},
    {"started_after": datetime(2026, 11, 20, tzinfo=timezone.utc), "started_before": datetime(2026, 11, 19, tzinfo=timezone.utc)},
])
def test_invalid_trace_list_filters_are_rejected_before_database(overrides):
    with pytest.raises(ValueError):
        TraceService("postgresql://unused").list_traces(**overrides)


@pytest.fixture
def list_api(monkeypatch):
    settings = Settings(_env_file=None, model_mock_mode=True, rag_mock_mode=True, allow_remote_knowledge_writes=False)
    monkeypatch.setattr("app.config.get_settings", lambda: settings)
    import app.main as main
    calls = []
    def list_traces(**kwargs):
        calls.append(kwargs)
        return {"items": [], "total": 0, "page": kwargs["page"], "page_size": kwargs["page_size"]}
    monkeypatch.setattr(main, "trace_service", SimpleNamespace(
        list_traces=list_traces,
        list_accounts=lambda **kwargs: {"items": [{"account_id": "merchant-a", "trace_count": 2, "last_seen_at": "2026-11-19T01:00:00Z"}]},
    ))
    client = TestClient(main.app)
    try:
        yield client, calls
    finally:
        client.close()


def test_trace_list_page_and_api_forward_parameters_without_authentication(list_api):
    client, calls = list_api
    page = client.get("/traces")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert "Trace 记录" in page.text
    response = client.get("/api/traces", params={"account_id": "merchant-a", "status": "completed", "final_action": "reply",
        "started_after": "2026-11-19T00:00:00Z", "started_before": "2026-11-20T00:00:00Z", "q": "synthetic", "page": 2, "page_size": 50})
    assert response.status_code == 200
    assert calls[0]["account_id"] == "merchant-a" and calls[0]["page"] == 2 and calls[0]["page_size"] == 50
    assert calls[0]["workflow_generation"] == "merged"
    assert calls[0]["started_after"].utcoffset() == timedelta(0)


def test_source_account_options_come_from_archived_requests(trace_db):
    service, _ = trace_db
    result = service.list_accounts()
    assert {row["account_id"]: row["trace_count"] for row in result["items"]} == {"merchant-a": 2, "merchant-b": 1}
    assert all(row["last_seen_at"] is not None for row in result["items"])
    assert [row["account_id"] for row in service.list_accounts(q="merchant-a")["items"]] == ["merchant-a"]
    assert service.list_accounts(q="merchant%_")["items"] == []
    assert service.list_accounts(q="' OR 1=1 --")["items"] == []
    assert len(service.list_accounts(limit=1)["items"]) == 1


def test_source_account_is_archived_with_the_original_question(trace_db):
    service, _ = trace_db
    request = {"conversation": {"account_id": "source-workbench", "binding_id": "record-label", "conversation_id": "source-session"},
               "sender": {"sender_id": "different-customer"}, "current_message": {"content": "synthetic source-account question"}}
    service.create("source-account-trace", request, "test")
    archived = service.get("source-account-trace")["trace"]
    assert archived["query"] == request["current_message"]["content"]
    assert archived["request_json"]["conversation"]["account_id"] == "source-workbench"
    assert service.list_traces(account_id="source-workbench")["items"][0]["trace_id"] == "source-account-trace"
    assert service.list_traces(account_id="different-customer")["items"] == []


def test_source_account_api_is_not_interpreted_as_trace_id(list_api):
    client, calls = list_api
    response = client.get("/api/traces/accounts")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["items"][0]["account_id"] == "merchant-a"
    assert calls == []
    assert client.get("/api/traces/accounts?limit=201").status_code == 422


def test_source_account_controls_and_details_are_explicit(list_api):
    client, _ = list_api
    html = client.get("/traces").text
    assert 'list="accountOptions"' in html
    assert "/api/traces/accounts" in html
    assert "来源账号" in html and "发送者 ID" not in html
    from app.main import TRACE_CONSOLE_PATH
    detail = TRACE_CONSOLE_PATH.read_text(encoding="utf-8")
    assert 'addMeta($("requestMeta"), "来源账号"' in detail
    assert 'conversation.account_id' in detail


def test_trace_list_api_rejects_invalid_parameters(list_api):
    client, calls = list_api
    assert client.get("/api/traces?page=0").status_code == 422
    assert client.get("/api/traces?started_after=not-a-time").status_code == 422
    assert client.get("/api/traces?page_size=101").status_code == 422
    assert calls == []


@pytest.mark.parametrize("path", ["/traces", "/traces/legacy"])
def test_trace_list_drawer_keeps_independent_links_and_list_state(list_api, path):
    client, calls = list_api
    html = client.get(path).text
    assert '<dialog id="traceDrawer"' in html and 'aria-modal="true"' in html
    assert "showModal()" in html and ".trace-drawer::backdrop" in html
    assert '"' + path + '/" + encodeURIComponent(record.trace_id)' in html
    assert 'url.searchParams.set("embed", "1")' in html
    assert 'event.ctrlKey || event.metaKey || event.shiftKey || event.altKey' in html
    assert 'link.target = "_blank"' in html
    assert 'drawerItems = items.slice()' in html
    assert 'closeTraceDrawer();\n      drawerItems = []; drawerLinks = [];' in html
    assert 'frame.contentDocument.addEventListener("keydown"' in html and 'event.key === "Escape"' in html
    assert 'target.focus({preventScroll:true})' in html
    drawer = html.split("function loadDrawerTrace(", 1)[1].split("async function loadAccountOptions(", 1)[0]
    assert "drawerEpoch" in drawer and '"pointerdown"' in drawer
    assert "loadList(" not in drawer and "history." not in drawer
    assert calls == []
