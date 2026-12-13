"""Local-only submitted model messages; use an explicit isolated test database."""

import json
import os
import time
import uuid
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest

from app.trace_service import TraceService


@pytest.fixture
def model_trace_db():
    dsn = os.environ.get("SCRM_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("SCRM_TEST_DATABASE_URL is required for isolated database checks")
    schema = "test_model_trace_" + uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    try:
        scoped = make_conninfo(dsn, options=f"-csearch_path={schema}")
        service = TraceService(scoped)
        service.initialize()
        yield service
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_initialize_adds_nullable_model_requests_without_reconstructing_history(model_trace_db):
    service = model_trace_db
    service.create("historical", {"current_message": {"content": "Synthetic historical question"}}, "test")
    with psycopg.connect(service.database_url) as conn:
        conn.execute("ALTER TABLE ai_trace_nodes DROP COLUMN model_requests_json")
        conn.execute("""INSERT INTO ai_trace_nodes (
            trace_id,sequence,node_name,status,input_json,output_json,error_json
        ) VALUES ('historical',1,'answer_generator','completed',%s::jsonb,%s::jsonb,%s::jsonb)""", (
            json.dumps({"query": "Synthetic old input", "history": [{"role": "user", "content": "Unrecorded prompt"}]}),
            json.dumps({"final_answer": "Synthetic old answer", "unknown_field": [1, 2]}),
            json.dumps({"historical_error": None}),
        ))
    before = deepcopy(service.get("historical"))
    service.initialize()
    service.initialize()
    after = deepcopy(service.get("historical"))
    assert after["nodes"][0].pop("model_requests_json") is None
    assert after == before
    with psycopg.connect(service.database_url) as conn:
        column = conn.execute("""SELECT data_type, is_nullable, column_default
            FROM information_schema.columns
            WHERE table_schema=current_schema() AND table_name='ai_trace_nodes'
                AND column_name='model_requests_json'""").fetchone()
        assert column == ("jsonb", "YES", None)
        assert conn.execute("SELECT model_requests_json IS NULL FROM ai_trace_nodes").fetchone() == (True,)


def test_model_requests_roundtrip_keeps_null_empty_and_attempt_order_local(model_trace_db):
    service = model_trace_db
    service.create("submitted", {"current_message": {"content": "Synthetic question"}}, "test", workflow_generation="merged")
    observe = Mock()
    service.observability = SimpleNamespace(record_node=observe)
    before = {"query": "Synthetic question"}
    output = {"workflow": "rag"}
    requests = [
        {"attempt": 1, "model": "synthetic-model", "model_role": "generation", "http_duration_ms": 1.25,
         "response": {"http_status": 200, "content_type": "str", "parsed": True, "reasoning_characters": 0,
                      "usage": {"input_tokens": 12, "output_tokens": 3}}, "messages": [
            {"role": "system", "content": "Synthetic system\n</pre><img src=x onerror=alert(1)>"},
            {"role": "user", "content": "人工构造的问题"},
        ]},
        {"attempt": 2, "model": "synthetic-verifier", "model_role": "verification", "http_duration_ms": 2.5,
         "response": {"http_status": 200, "content_type": "str", "parsed": True, "reasoning_characters": 8,
                      "usage": {"input_tokens": 15, "output_tokens": 4, "reasoning_tokens": 2}}, "messages": [
            {"role": "system", "content": "Synthetic retry system"},
            {"role": "user", "content": "Synthetic retry user"},
        ]},
    ]
    error = {"type": "SyntheticTransportError"}
    # The original call remains valid and records SQL NULL, not JSON null or [].
    service.record_node("submitted", 1, "unrecorded", before, output, time.perf_counter())
    service.record_node("submitted", 2, "fixed_or_mock", before, output, time.perf_counter(), model_requests=[])
    service.record_node("submitted", 3, "answer_generator", before, None, time.perf_counter(), error,
                        model_requests=requests)
    nodes = service.get("submitted")["nodes"]
    assert [node["model_requests_json"] for node in nodes] == [None, [], requests]
    assert all(node["input_json"] == before for node in nodes)
    assert [node["output_json"] for node in nodes] == [output, output, None]
    assert nodes[2]["status"] == "failed" and nodes[2]["error_json"] == error
    with psycopg.connect(service.database_url) as conn:
        states = conn.execute("""SELECT model_requests_json IS NULL, jsonb_typeof(model_requests_json)
            FROM ai_trace_nodes ORDER BY sequence""").fetchall()
    assert states == [(True, None), (False, "array"), (False, "array")]
    # Strict positional calls keep the raw request list out of external observability.
    assert observe.call_args_list == [
        call("submitted", 1, "unrecorded", ANY, output, None),
        call("submitted", 2, "fixed_or_mock", ANY, output, None),
        call("submitted", 3, "answer_generator", ANY, None, error),
    ]
