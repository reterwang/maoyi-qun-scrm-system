"""Synthetic feedback contract, append-only storage and Trace projections; no infrastructure."""

import hashlib
import json
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from threading import RLock
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings
from app.reply_feedback import (
    SCHEMA_SQL,
    SCOPE_FIELDS,
    ReplyFeedbackConflictError,
    ReplyFeedbackNotFoundError,
    ReplyFeedbackService,
    original_draft,
    summarize,
)
from app.schemas import ReplyFeedbackEvent
from app.trace_service import TraceService


USER_CONFIG = {"database_url": "postgresql://unused-feedback-fixture"}


def event(**changes):
    payload = {
        "feedback_id": "feedback-1", "source_instance_id": "instance-1", "reply_record_id": "reply-1",
        "trace_id": "trace-1", "event_id": "input-1", "account_id": "source-account", "binding_id": "binding-1",
        "conversation_id": "conversation-1", "conversation_type": "real", "event_type": "received",
        "adoption": "pending", "send_status": "not_sent", "occurred_at": "2026-12-10T01:00:00Z",
        "sequence": 1, "operation_id": "attempt-1",
    }
    payload.update(changes)
    return payload


def normalized(**changes):
    return ReplyFeedbackEvent.model_validate(event(**changes)).model_dump(mode="json")


def series(sequence, **changes):
    return normalized(feedback_id=f"feedback-{sequence}", sequence=sequence,
                      occurred_at=f"2026-12-10T01:00:{sequence:02d}Z", **changes)


class Cursor:
    def __init__(self, rows=()):
        self.rows = deepcopy(list(rows))

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class FakeDatabase:
    """Fail closed for unknown SQL; transactions serialize the production lock path."""

    def __init__(self):
        self.events = {}
        self.traces = {"trace-1": {
            "trace_id": "trace-1", "session_id": "conversation-1", "workflow_generation": "merged",
            "status": "completed", "final_answer": "Archived AI suggestion", "response_json": {"reply": "Archived AI suggestion"},
            "request_json": {"conversation": {"account_id": "source-account", "binding_id": "binding-1",
                                               "conversation_id": "conversation-1", "conversation_type": "private"},
                             "current_message": {"event_id": "input-1", "content": "Synthetic question"}},
        }}
        self.nodes = {"trace-1": [{"sequence": 1, "id": 1, "output_json": {"draft_answer": "Archived candidate"}}]}
        self.statements = []
        self.commits = 0
        self.connections = 0
        self.lock = RLock()
        self.before_insert = None

    def connect(self, *args, **kwargs):
        assert args == (USER_CONFIG["database_url"],)
        self.connections += 1
        return FakeConnection(self)


class FakeConnection:
    def __init__(self, database):
        self.db = database

    def __enter__(self):
        self.db.lock.acquire()
        return self

    def __exit__(self, *args):
        self.db.lock.release()

    def commit(self):
        self.db.commits += 1

    def execute(self, statement, params=()):
        sql = " ".join(statement.split())
        self.db.statements.append((sql, deepcopy(params)))
        if sql.startswith("CREATE TABLE IF NOT EXISTS ai_"):
            return Cursor()
        if sql.startswith(("SET TRANSACTION", "SELECT pg_advisory_xact_lock")):
            return Cursor()
        if sql.startswith("SELECT event_json FROM ai_reply_feedback_events WHERE feedback_id="):
            value = self.db.events.get(params[0])
            return Cursor([{"event_json": value}] if value else [])
        if sql.startswith("SELECT event_json FROM ai_reply_feedback_events WHERE scope_key="):
            return Cursor({"event_json": item} for item in self.db.events.values()
                          if hashlib.sha256(json.dumps(tuple(item[field] for field in SCOPE_FIELDS),
                             ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest() == params[0])
        if sql.startswith("SELECT trace_id,session_id,request_json FROM ai_traces WHERE trace_id="):
            trace = self.db.traces.get(params[0])
            return Cursor([trace] if trace else [])
        if sql.startswith("INSERT INTO ai_reply_feedback_events"):
            payload = json.loads(params[-1])
            if self.db.before_insert:
                self.db.before_insert(payload)
            if payload["feedback_id"] in self.db.events or any(
                tuple(item[field] for field in SCOPE_FIELDS) == tuple(payload[field] for field in SCOPE_FIELDS)
                and item["sequence"] == payload["sequence"] for item in self.db.events.values()
            ):
                return Cursor()
            self.db.events[payload["feedback_id"]] = deepcopy(payload)
            return Cursor([{"feedback_id": payload["feedback_id"]}])
        if sql.startswith("SELECT trace_id,event_json FROM ai_reply_feedback_events"):
            return Cursor({"trace_id": item["trace_id"], "event_json": item} for item in self.db.events.values()
                          if item["trace_id"] in params[0])
        if sql.startswith("SELECT * FROM ai_traces WHERE trace_id ="):
            trace = self.db.traces.get(params[0])
            return Cursor([trace] if trace else [])
        if sql.startswith("SELECT * FROM ai_trace_nodes WHERE trace_id ="):
            return Cursor(self.db.nodes.get(params[0], []))
        if sql.startswith("SELECT COUNT(*) AS total FROM ai_traces"):
            return Cursor([{"total": len(self.db.traces)}])
        if sql.startswith("SELECT trace_id,started_at,finished_at,"):
            return Cursor({"trace_id": trace_id, "workflow_generation": trace["workflow_generation"]}
                          for trace_id, trace in self.db.traces.items())
        pytest.fail(f"unexpected database query: {sql}")


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    connect = socket.socket.connect

    def blocked_connect(sock, address):
        # Windows asyncio uses a loopback socket pair as its internal wakeup pipe,
        # not as HTTP transport. Permit that exact stdlib caller only.
        if sys._getframe(1).f_code.co_name == "_fallback_socketpair" and address[0] == "127.0.0.1":
            return connect(sock, address)
        pytest.fail("feedback tests must not open a network connection")

    def blocked(*args, **kwargs):
        pytest.fail("feedback tests must not open a network connection")
    monkeypatch.setattr(socket.socket, "connect", blocked_connect)
    monkeypatch.setattr(socket, "create_connection", blocked)


@pytest.fixture
def storage(monkeypatch):
    database = FakeDatabase()
    monkeypatch.setattr("app.reply_feedback.psycopg.connect", database.connect)
    return database, ReplyFeedbackService(USER_CONFIG["database_url"])


@pytest.fixture
def feedback_api(storage, monkeypatch):
    settings = Settings(_env_file=None, database_url=USER_CONFIG["database_url"], model_mock_mode=True,
                        rag_mock_mode=True, langfuse_enabled=False, allow_remote_knowledge_writes=False,
                        weknora_enabled=False, knowledge_business_groups_json="[]", support_drafts_enabled=False)
    monkeypatch.setattr("app.config.get_settings", lambda: settings)
    import app.main as main
    trace_service = TraceService(USER_CONFIG["database_url"])
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "trace_service", trace_service)
    monkeypatch.setattr(main, "knowledge_gap_service", SimpleNamespace(find_gap_for_trace=lambda *args: None))
    client = TestClient(main.app)  # No lifespan, database initialization or background worker.
    try:
        yield client, storage[0], trace_service
    finally:
        client.close()


def test_contract_defaults_bounds_and_canonical_utc():
    value = ReplyFeedbackEvent.model_validate(event(occurred_at="2026-12-10T09:00:00+08:00"))
    assert value.occurred_at.utcoffset() == timedelta(0)
    assert value.model_dump(mode="json") == normalized()
    assert value.trace_id == "trace-1" and value.final_content == "" and value.suggestion_revision == ""
    assert value.attachments == value.source_message_ids == value.outbound_message_ids == []
    assert value.error_code == ""
    schema = ReplyFeedbackEvent.model_json_schema()
    assert schema["additionalProperties"] is False
    assert schema["properties"]["sequence"]["maximum"] == 2147483647
    assert "original_draft" not in schema["properties"]
    for field in ("trace_id", "event_id"):
        body = event(adoption="manual_reply")
        body.pop(field)
        assert getattr(ReplyFeedbackEvent.model_validate(body), field) == ""
    with pytest.raises(ValidationError):
        value.sequence = 2


@pytest.mark.parametrize("changes", [
    {"unexpected": True}, {"original_draft": "Untrusted client original"}, {"feedback_id": "x" * 129},
    {"reply_record_id": 1}, {"source_instance_id": " "}, {"operation_id": ""}, {"account_id": " a "},
    {"sequence": 0}, {"sequence": True}, {"sequence": "1"}, {"sequence": 2147483648},
    {"occurred_at": "2026-12-10T01:00:00"}, {"occurred_at": 1796864400}, {"occurred_at": "1796864400"},
    {"final_content": "x" * 12001}, {"source_message_ids": ["m"] * 101}, {"source_message_ids": [1]},
    {"outbound_message_ids": ["m", "m"]}, {"outbound_message_ids": ["m\n"]},
    {"suggestion_revision": "x" * 129}, {"attachments": [{"name": "ok.png", "content_type": "image/png", "data": "bytes"}]},
    {"attachments": [{"name": "ok.png", "content_type": "image/png", "path": "private"}]},
    {"attachments": [{"name": "../private.png", "content_type": "image/png"}]},
    {"attachments": [{"name": "C:\\private.png", "content_type": "image/png"}]},
    {"attachments": [{"name": "a" * 256, "content_type": "image/png"}]},
    {"attachments": [{"name": "ok.png", "content_type": "image/*"}]},
    {"attachments": [{"name": "ok.png", "content_type": "image/png"}] * 21},
    {"error_code": "RuntimeError: secret endpoint https://private.invalid"}, {"error_code": "x" * 65},
    {"send_status": "sent"}, {"trace_id": ""}, {"event_type": "send_result", "send_status": "echo_confirmed", "outbound_message_ids": ["out-1"]},
    {"event_type": "channel_echo", "send_status": "echo_confirmed"},
    {"conversation_type": "simulation", "send_status": "api_accepted"},
])
def test_contract_rejects_unbounded_or_unsafe_inputs(changes):
    with pytest.raises(ValidationError):
        ReplyFeedbackEvent.model_validate(event(**changes))


def test_record_duplicate_is_immutable_and_payload_conflicts(storage):
    database, service = storage
    before = deepcopy(database.traces)
    assert service.record(event()) == {"ok": True, "feedback_id": "feedback-1", "duplicate": False}
    frozen = deepcopy(database.events)
    assert service.record(event(occurred_at="2026-12-10T09:00:00+08:00"))["duplicate"] is True
    with pytest.raises(ReplyFeedbackConflictError, match="different payload"):
        service.record(event(final_content="Changed"))
    assert database.events == frozen and database.traces == before and database.commits == 1
    assert all(not sql.startswith(("UPDATE", "DELETE")) for sql, _ in database.statements)
    assert any("pg_advisory_xact_lock" in sql for sql, _ in database.statements)


def test_record_sequence_conflict_and_out_of_order_arrival(storage):
    database, service = storage
    service.record(event(feedback_id="later", sequence=3))
    service.record(event(sequence=1))
    with pytest.raises(ReplyFeedbackConflictError, match="sequence"):
        service.record(event(feedback_id="other", sequence=3))
    assert set(database.events) == {"feedback-1", "later"}


@pytest.mark.parametrize("field,value", [("account_id", "other"), ("binding_id", "other"),
                                        ("conversation_id", "other"), ("conversation_type", "simulation"),
                                        ("event_id", "wrong-input")])
def test_trace_scope_cannot_be_spoofed(storage, field, value):
    database, service = storage
    with pytest.raises(ReplyFeedbackConflictError):
        service.record(event(**{field: value}))
    assert database.events == {}


@pytest.mark.parametrize("changes", [
    {"simulation_mode": True}, {"conversation_type": "simulation"},
    {"conversation_id": "SIM:synthetic"}, {"conversation_id": "console-synthetic"},
])
def test_simulation_matches_existing_runtime_conventions(storage, changes):
    database, service = storage
    conversation = database.traces["trace-1"]["request_json"]["conversation"]
    conversation.update(changes)
    body = event(conversation_id=conversation["conversation_id"], conversation_type="simulation", send_status="simulated")
    assert service.record(body)["ok"] is True
    with pytest.raises(ReplyFeedbackConflictError, match="scope"):
        service.record({**body, "feedback_id": "wrong-mode", "sequence": 2, "conversation_type": "real", "send_status": "unknown"})


def test_real_trace_allows_later_dry_run_without_relabeling_original(storage):
    database, service = storage
    before = deepcopy(database.traces["trace-1"])
    service.record(event(event_type="send_result", send_status="simulated"))
    summary = summarize(list(database.events.values()))
    assert summary["conversation_type"] == "real" and summary["send_status"] == "simulated"
    assert database.traces["trace-1"] == before


def test_unknown_trace_returns_not_found_without_consuming_id_and_is_retryable(storage):
    database, service = storage
    before = database.traces.pop("trace-1")
    with pytest.raises(ReplyFeedbackNotFoundError, match="trace not found"):
        service.record(event())
    assert database.events == {}
    database.traces["trace-1"] = before
    assert service.record(event())["duplicate"] is False


def test_manual_unassociated_events_are_independent_and_do_not_query_trace(storage):
    database, service = storage
    assert service.record(event(trace_id="", adoption="manual_reply", event_type="send_result", send_status="unknown"))["ok"]
    assert not any("FROM ai_traces" in sql for sql, _ in database.statements)
    assert next(iter(database.events.values()))["trace_id"] == ""


def test_record_cannot_move_to_another_trace_or_input_event(storage):
    database, service = storage
    database.traces["trace-2"] = deepcopy(database.traces["trace-1"])
    service.record(event())
    with pytest.raises(ReplyFeedbackConflictError, match="another trace"):
        service.record(event(feedback_id="second", sequence=2, trace_id="trace-2"))
    database.traces["trace-1"]["request_json"]["current_message"]["event_id"] = "input-2"
    with pytest.raises(ReplyFeedbackConflictError, match="another input event"):
        service.record(event(feedback_id="second", sequence=2, event_id="input-2"))
    assert len(database.events) == 1


@pytest.mark.parametrize("field,value", [("source_instance_id", "instance-2"), ("reply_record_id", "reply-2"),
                                        ("account_id", "account-2"), ("binding_id", "binding-2"),
                                        ("conversation_id", "conversation-2"), ("conversation_type", "simulation")])
def test_sequence_is_scoped_not_global(storage, field, value):
    database, service = storage
    body = event(trace_id="", adoption="manual_reply")
    service.record(body)
    assert service.record({**body, field: value, "feedback_id": "feedback-2"})["ok"]
    assert len(database.events) == 2


def test_scoped_uniqueness_is_fixed_width_for_maximum_multibyte_labels(storage):
    database, service = storage
    body = event(trace_id="", adoption="manual_reply", source_instance_id="例" * 128,
                 reply_record_id="回" * 256, account_id="账" * 256, binding_id="绑" * 256,
                 conversation_id="会" * 256)
    service.record(body)
    inserted = next(params for sql, params in database.statements if sql.startswith("INSERT INTO ai_reply_feedback_events"))
    assert len(inserted[-2]) == 64 and inserted[-2].isascii()
    assert database.events[body["feedback_id"]]["account_id"] == body["account_id"]
    with pytest.raises(ReplyFeedbackConflictError, match="sequence"):
        service.record({**body, "feedback_id": "wide-sequence-conflict"})
    assert service.record({**body, "reply_record_id": "另" * 256, "feedback_id": "wide-separate-record"})["ok"]


def test_duplicate_id_race_from_different_scope_is_checked_after_insert(storage):
    database, service = storage
    database.before_insert = lambda payload: database.events.update({payload["feedback_id"]: {**payload, "source_instance_id": "concurrent-instance"}})
    with pytest.raises(ReplyFeedbackConflictError, match="different payload"):
        service.record(event())
    database.events.clear()
    database.before_insert = lambda payload: database.events.update({payload["feedback_id"]: deepcopy(payload)})
    assert service.record(event())["duplicate"] is True


def test_concurrent_retries_accept_only_one_event(storage):
    database, service = storage
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: service.record(event()), range(8)))
    assert sum(not value["duplicate"] for value in results) == 1
    assert len(database.events) == 1


def test_summary_uses_sequence_for_state_and_timestamp_for_history():
    events = [
        series(3, event_type="send_result", adoption="pending", send_status="api_accepted", outbound_message_ids=["out-1"]),
        series(2, event_type="decision", adoption="approved_edited", final_content="Edited reply"),
        series(1),
    ]
    events[0]["occurred_at"] = "2026-12-10T00:59:59.000000Z"
    result = summarize(events, include_events=True)
    assert result["adoption"] == "approved_edited" and result["send_status"] == "api_accepted"
    assert result["final_content"] == "Edited reply" and result["sequence"] == 3
    assert result["updated_at"] == events[1]["occurred_at"]
    assert [item["sequence"] for item in result["events"]] == [3, 1, 2]
    assert "events" not in summarize(events)
    assert summarize([]) is None


def test_echo_protection_is_within_one_operation_only():
    events = [series(1, event_type="channel_echo", send_status="echo_confirmed", outbound_message_ids=["out-1"]),
              series(2, event_type="send_result", send_status="unknown"),
              series(3, event_type="send_result", send_status="api_accepted")]
    assert summarize(events)["send_status"] == "echo_confirmed"
    events.append(series(4, operation_id="attempt-2", event_type="send_result", send_status="unknown"))
    events.append(series(5, event_type="send_result", send_status="failed"))
    result = summarize(events, include_events=True)
    assert result["operation_id"] == "attempt-2" and result["send_status"] == "unknown"
    assert result["outbound_message_ids"] == []
    assert [item["send_status"] for item in result["attempts"]] == ["echo_confirmed", "unknown"]


def test_partial_attachments_need_all_message_echoes_from_the_same_attempt():
    files = [{"name": "first.png", "content_type": "image/png"}, {"name": "second.png", "content_type": "image/png"}]
    events = [series(1, event_type="send_result", send_status="api_accepted", final_content="Reply text", attachments=files,
                     outbound_message_ids=["text-id", "file-1", "file-2"]),
              series(2, event_type="channel_echo", send_status="echo_confirmed", outbound_message_ids=["text-id"])]
    result = summarize(events)
    assert result["send_status"] == "partial" and result["attachments"] == files
    events.append(series(3, event_type="channel_echo", send_status="echo_confirmed", outbound_message_ids=["file-1"]))
    assert summarize(events)["send_status"] == "partial"
    events.append(series(4, event_type="channel_echo", send_status="echo_confirmed", outbound_message_ids=["file-2"]))
    assert summarize(events)["send_status"] == "echo_confirmed"
    # A partial callback on a completely new attempt does not reuse old echoes.
    events.append(series(5, operation_id="attempt-2", event_type="send_result", send_status="partial", attachments=files,
                         outbound_message_ids=["new-file"]))
    assert summarize(events)["send_status"] == "partial"


@pytest.mark.parametrize("status", ["not_sent", "sending", "failed", "partial", "unknown", "api_accepted"])
def test_each_delivery_status_remains_distinct_without_channel_proof(status):
    result = summarize([series(1, event_type="send_result", send_status=status)])
    assert result["send_status"] == status
    assert summarize([series(1, conversation_type="simulation", event_type="send_result", send_status="simulated")])["send_status"] == "simulated"


def test_old_record_callbacks_do_not_replace_newer_record_or_merge_evidence():
    events = [series(1, event_type="channel_echo", send_status="echo_confirmed", outbound_message_ids=["out-1"]),
              series(2, reply_record_id="reply-2", event_type="send_result", send_status="failed"),
              series(3, event_type="send_result", send_status="unknown")]
    result = summarize(events, include_events=True)
    assert result["reply_record_id"] == "reply-2" and result["send_status"] == "failed"
    assert result["outbound_message_ids"] == [] and len(result["records"]) == 2 and len(result["events"]) == 3


def test_trace_detail_and_list_project_feedback_without_mutating_original(storage):
    database, service = storage
    before = deepcopy(database.traces)
    trace = TraceService(USER_CONFIG["database_url"])
    assert trace.get("trace-1")["reply_feedback"] is None
    service.record(event(event_type="decision", adoption="approved_edited", final_content="Operator final"))
    detail = trace.get("trace-1")
    assert detail["reply_feedback"]["original_draft"] == "Archived AI suggestion"
    assert detail["reply_feedback"]["final_content"] == "Operator final"
    assert detail["reply_feedback"]["events"][0]["event_id"] == "input-1"
    database.traces["without-feedback"] = {"workflow_generation": "legacy"}
    count = len(database.statements)
    listing = trace.list_traces(page_size=2)
    assert listing["items"][0]["reply_feedback"]["adoption"] == "approved_edited"
    assert "events" not in listing["items"][0]["reply_feedback"]
    assert listing["items"][1]["reply_feedback"] is None
    queries = database.statements[count:]
    assert sum("FROM ai_reply_feedback_events" in sql for sql, _ in queries) == 1
    assert queries[0][0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    assert database.traces["trace-1"] == before["trace-1"] and detail["trace"] == before["trace-1"]
    assert trace.get("missing") is None


def test_original_draft_uses_archived_candidate_when_generation_transferred():
    assert original_draft({"final_answer": "", "response_json": {"reply": ""}}, [
        {"output_json": {"draft_answer": "Candidate before handoff"}}, {"output_json": {"final_answer": ""}},
    ]) == "Candidate before handoff"
    assert original_draft({"response_json": None}, [{"output_json": None}]) == ""


def test_feedback_schema_initialize_is_owned_by_trace_same_connection(storage):
    database, _ = storage
    trace = TraceService(USER_CONFIG["database_url"])
    trace.initialize()
    assert database.connections == 1 and database.commits == 1
    assert len(database.statements) == 2
    assert "CREATE TABLE IF NOT EXISTS ai_reply_feedback_events" in database.statements[1][0]
    assert "BEFORE UPDATE OR DELETE" in SCHEMA_SQL
    assert "scope_key CHAR(64) NOT NULL" in SCHEMA_SQL and "UNIQUE (scope_key,sequence)" in SCHEMA_SQL
    assert "UPDATE ai_traces" not in SCHEMA_SQL and "REFERENCES ai_traces" not in SCHEMA_SQL


def test_api_ack_conflict_not_found_and_label_semantics(feedback_api):
    client, database, _ = feedback_api
    first = client.post("/api/reply-feedback?account_id=not-auth&binding_id=not-auth", json=event(),
                        headers={"Authorization": "Bearer expired"})
    assert first.status_code == 200 and first.json() == {"ok": True, "feedback_id": "feedback-1", "duplicate": False}
    assert first.headers["cache-control"] == "no-store"
    assert client.post("/api/reply-feedback", json=event()).json()["duplicate"] is True
    conflict = client.post("/api/reply-feedback", json=event(final_content="Changed"))
    assert conflict.status_code == 409
    assert client.post("/api/reply-feedback", json=event(feedback_id="missing", trace_id="no-trace", sequence=2)).status_code == 404
    assert client.post("/api/reply-feedback", json=event(feedback_id="mismatch", account_id="different", sequence=2)).status_code == 409
    assert client.post("/api/reply-feedback", json=event(original_draft="spoofed")).status_code == 422
    assert client.post("/api/reply-feedback", json=event(feedback_id="manual", trace_id="", adoption="manual_reply", reply_record_id="manual-own-id")).status_code == 200
    assert len(database.events) == 2
    detail = client.get("/api/traces/trace-1").json()
    assert detail["reply_feedback"]["reply_record_id"] == "reply-1"
    assert detail["reply_feedback"]["original_draft"] == "Archived AI suggestion"
    for path in ("/api/traces", "/api/legacy/traces"):
        listing = client.get(path)
        assert listing.status_code == 200 and listing.json()["items"][0]["reply_feedback"]["send_status"] == "not_sent"
    assert client.get("/api/traces/missing").status_code == 404


def test_missing_service_stub_is_compatible_and_does_not_open_database(feedback_api, monkeypatch):
    client, database, _ = feedback_api
    import app.main as main
    stored = {"trace": {"trace_id": "old", "workflow_generation": "legacy"}, "nodes": []}
    monkeypatch.setattr(main, "trace_service", SimpleNamespace(get=lambda _: deepcopy(stored)))
    count = database.connections
    assert client.get("/api/traces/old").json() == stored
    assert client.get("/api/legacy/traces/old").json() == stored
    assert client.post("/api/reply-feedback", json=event()).status_code == 503
    assert database.connections == count
