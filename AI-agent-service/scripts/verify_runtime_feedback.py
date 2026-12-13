"""Targeted offline Runtime-feedback checks, without importing or starting the app."""

USER_CONFIG = {
    "module": r"C:\project1\AI-agent-service\runtime_reply_feedback.py",
    "source": r"C:\project1\AI-agent-service\wecom_customer_service_demo.py",
    "schema": r"C:\project1\AI-agent-service\customer_service_schema.sql",
    "temp_dir": None,
    "timeout": 2.0,
    "scope": "all",
    "cases": "",
}

import argparse
import ast
from collections import deque
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import socket
import sqlite3
import tempfile
import threading
import types
import urllib.error
import urllib.request
from urllib.parse import urlsplit, urlunsplit
from unittest.mock import patch
import uuid


MODULE_DEFINITIONS = {
    "feedback_endpoint", "enqueue_feedback", "_NoRedirect", "RuntimeFeedbackWorker",
}
WORKBENCH_DEFINITIONS = {
    "queue_reply_feedback_with_conn", "new_runtime_feedback_context", "resolve_manual_reply_feedback",
    "approve_reply_record", "send_manual_reply", "add_reply_record", "update_reply_record_status",
    "link_outbound_message_to_reply_record_with_conn", "find_unlinked_outbound_message_id_with_conn",
    "parse_json_object", "parse_json_list", "outbound_echo_content_key", "clean_message_content",
    "clean_display_text", "current_review_draft_sql", "same_reply_text", "extract_outbound_message_id",
    "add_reply_review_event", "normalize_review_tags", "review_result_payload", "simulated_reply_result",
    "recover_interrupted_reply_feedback", "reject_reply_record", "process_task", "reply_trace_fields",
}
FEEDBACK_TABLES = ("runtime_feedback_identity", "runtime_reply_feedback_outbox")
STARTED_AT = 1_800_000_000.0
ACCOUNT = "synthetic-feedback-account"
CONVERSATION = "S:synthetic-feedback-account_synthetic-customer"


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def extract_definitions(source, names, label):
    """Reusable workbench adapter: only selected definitions execute, never imports/startup."""
    tree = ast.parse(source, filename=label)
    definitions = {
        node.name: node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.ClassDef))
    }
    missing = set(names) - definitions.keys()
    require(not missing, label + " missing definitions: " + ", ".join(sorted(missing)))
    selected = [node for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]
    require(not any(node.decorator_list for node in selected), label + " has unexpected decorators")
    require(not any(isinstance(node, (ast.Import, ast.ImportFrom))
                    for definition in selected for node in ast.walk(definition)),
            label + " selected definitions contain unexpected imports")
    isolated = ast.Module(body=[
        ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
        *selected,
    ], type_ignores=[])
    return compile(ast.fix_missing_locations(isolated), "<isolated-" + label + ">", "exec")


def load_feedback_module(source, clock=lambda: STARTED_AT):
    tree = ast.parse(source, filename="runtime-feedback-source")
    schemas = [node.value for node in tree.body if isinstance(node, ast.Assign)
               and any(isinstance(target, ast.Name) and target.id == "SCHEMA_SQL"
                       for target in node.targets)]
    require(len(schemas) == 1, "Expected one literal feedback SCHEMA_SQL")
    schema = ast.literal_eval(schemas[0])
    require(isinstance(schema, str), "Feedback SCHEMA_SQL must be a literal string")
    namespace = {
        "__builtins__": __builtins__, "__name__": "isolated_runtime_feedback",
        "json": json, "time": types.SimpleNamespace(time=clock), "uuid": uuid,
        "datetime": datetime, "timezone": timezone, "closing": closing,
        "urlsplit": urlsplit, "urlunsplit": urlunsplit,
        "urllib": types.SimpleNamespace(request=urllib.request, error=urllib.error),
        "SCHEMA_SQL": schema,
    }
    exec(extract_definitions(source, MODULE_DEFINITIONS, "runtime-feedback"), namespace)
    return namespace


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


class OfflineNetworkGuard:
    """Deny DNS and TCP outside the exact loopback fake-server address, even on failure paths."""
    def __init__(self):
        self.allowed = set()
        self.denied = []

    def validate(self, address):
        if not isinstance(address, tuple) or tuple(address[:2]) not in self.allowed:
            self.denied.append("non-test-network")
            raise AssertionError("Blocked a connection outside the loopback feedback simulator")

    @contextmanager
    def active(self):
        original_connect = socket.socket.connect
        original_connect_ex = socket.socket.connect_ex
        original_getaddrinfo = socket.getaddrinfo

        def connect(sock, address):
            self.validate(address)
            return original_connect(sock, address)

        def connect_ex(sock, address):
            self.validate(address)
            return original_connect_ex(sock, address)

        def getaddrinfo(host, port, *args, **kwargs):
            self.validate((host, port))
            return original_getaddrinfo(host, port, *args, **kwargs)

        with patch.object(socket.socket, "connect", connect), \
                patch.object(socket.socket, "connect_ex", connect_ex), \
                patch.object(socket, "getaddrinfo", getaddrinfo):
            yield
        require(not self.denied, "A swallowed exception concealed an attempted non-test connection")


class Harness:
    def __init__(self, root, module_source, schema, *, initialize=True):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.database = root / "synthetic-feedback.sqlite"
        self.module_source = module_source
        self.clock = STARTED_AT
        self.effects = []
        self.ns = load_feedback_module(module_source, lambda: self.clock)
        # A future workbench adapter must bind customer/channel/knowledge sends to fakes.
        # These tripwires also prove feedback retries cannot call similarly named globals.
        for name in ("send_reply_message", "send_image", "notify_runtime_human_reply",
                     "add_reply_record", "update_reply_record_status"):
            self.ns[name] = self.forbidden_effect(name)
        if initialize:
            with self.connect() as connection:
                connection.executescript(schema)
                connection.execute(
                    "INSERT INTO conversations (conversation_id,account_id,conversation_type,created_at,updated_at) "
                    "VALUES (?,?,'private',?,?)", (CONVERSATION, ACCOUNT, self.clock, self.clock),
                )

    def forbidden_effect(self, name):
        def forbidden(*args, **kwargs):
            self.effects.append(name)
            raise AssertionError("Feedback delivery attempted a business/customer effect: " + name)
        return forbidden

    def connect(self):
        connection = sqlite3.connect(self.database, factory=ClosingConnection, timeout=2)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def one(self, sql, parameters=()):
        with self.connect() as connection:
            return connection.execute(sql, parameters).fetchone()

    def rows(self, sql, parameters=()):
        with self.connect() as connection:
            return connection.execute(sql, parameters).fetchall()

    def context(self, target="https://synthetic-runtime.invalid/api/chat", **extra):
        return {
            "target_url": target, "conversation_id": CONVERSATION,
            "account_id": ACCOUNT, "binding_id": "synthetic-feedback-binding",
            "conversation_type": "real", "trace_id": "synthetic-trace",
            "event_id": "synthetic-event", **extra,
        }

    def enqueue(self, context=None, **extra):
        arguments = {
            "reply_record_id": "synthetic-record", "event_type": "send_result",
            "adoption": "approved_unchanged", "send_status": "api_accepted",
            "final_content": "Synthetic final reply", "source_message_ids": ["synthetic-inbound"],
            "outbound_message_ids": ["synthetic-outbound"], "occurred_at": self.clock,
            **extra,
        }
        with self.connect() as connection:
            feedback_id = self.ns["enqueue_feedback"](
                connection, self.context() if context is None else context, **arguments,
            )
        return feedback_id

    def outbox(self, feedback_id):
        row = self.one("SELECT * FROM runtime_reply_feedback_outbox WHERE feedback_id=?", (feedback_id,))
        require(row is not None, "Expected a durable feedback row")
        return dict(row)

    def worker(self, timeout):
        def headers(payload):
            require(payload["conversation_id"] == CONVERSATION, "Worker lost generation conversation")
            return {"Content-Type": "application/json", "X-Synthetic-Feedback": "1"}
        return self.ns["RuntimeFeedbackWorker"](
            self.connect, headers, timeout=timeout, clock=lambda: self.clock,
        )

    def business_snapshot(self):
        return [tuple(row) for row in self.rows("SELECT * FROM reply_records ORDER BY id")]

    def restart(self, schema):
        restarted = Harness(self.root, self.module_source, schema, initialize=False)
        restarted.clock = self.clock
        return restarted


def schema_signature(connection):
    signature = {}
    for name in FEEDBACK_TABLES:
        master = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
        require(master is not None, "Missing feedback table: " + name)
        indexes = []
        for index in connection.execute("PRAGMA index_list(" + name + ")"):
            columns = tuple(row[2] for row in connection.execute("PRAGMA index_info(" + index[1] + ")"))
            indexes.append((index[2], index[3], index[4], columns))
        signature[name] = {
            "sql": re.sub(r"\s+", " ", master[0]).strip().lower(),
            "columns": [tuple(row) for row in connection.execute("PRAGMA table_info(" + name + ")")],
            "foreign_keys": [tuple(row) for row in connection.execute("PRAGMA foreign_key_list(" + name + ")")],
            "indexes": sorted(indexes),
        }
    return signature


def check_schema(harness):
    with harness.connect() as application, sqlite3.connect(":memory:") as module:
        module.executescript(harness.ns["SCHEMA_SQL"])
        require(schema_signature(application) == schema_signature(module),
                "Application SQL feedback tables/indexes differ from module SCHEMA_SQL; adapt fixtures/schema together")
        application.executescript(harness.ns["SCHEMA_SQL"])
        require(schema_signature(application) == schema_signature(module), "Feedback schema is not idempotent")
        try:
            module.execute("INSERT INTO runtime_feedback_identity VALUES (2, 'synthetic')")
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("Source identity singleton constraint is missing")
    require(harness.one("PRAGMA integrity_check")[0] == "ok", "Temporary SQLite schema integrity failed")


def check_endpoint(harness):
    endpoint = harness.ns["feedback_endpoint"]
    for incoming, expected in (
        ("https://synthetic-runtime.invalid/api/chat?token=SYNTHETIC_SECRET#fragment", "https://synthetic-runtime.invalid/api/reply-feedback"),
        ("http://synthetic-runtime.invalid:8080/root/api/chat///?access_token=SYNTHETIC_SECRET", "http://synthetic-runtime.invalid:8080/root/api/reply-feedback"),
        ("https://synthetic-runtime.invalid/root/api/reply-feedback?key=SYNTHETIC_SECRET", "https://synthetic-runtime.invalid/root/api/reply-feedback"),
        ("https://synthetic-runtime.invalid/root/", "https://synthetic-runtime.invalid/root/api/reply-feedback"),
    ):
        require(endpoint(incoming) == expected, "Feedback endpoint path/query/fragment normalization failed")
    for invalid in ("", "file:///synthetic", "ftp://synthetic-runtime.invalid/api/chat", "http://",
                    "//synthetic-runtime.invalid/api/chat", "https://user:password@synthetic-runtime.invalid/api/chat"):
        try:
            endpoint(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError("Unsafe/invalid Runtime endpoint was accepted")
    context = harness.context("https://synthetic-runtime.invalid/api/chat?token=SYNTHETIC_SECRET#SYNTHETIC_FRAGMENT")
    original = deepcopy(context)
    feedback_id = harness.enqueue(context)
    row = harness.outbox(feedback_id)
    require(row["target_url"] == "https://synthetic-runtime.invalid/api/reply-feedback", "Outbox persisted a sensitive query")
    require("SYNTHETIC_SECRET" not in row["payload_json"] and "SYNTHETIC_FRAGMENT" not in row["payload_json"],
            "Feedback payload leaked a target query/fragment")
    require(context == original, "Enqueue mutated the generation context")


class RollbackProbe(Exception):
    pass


def check_transaction(harness):
    enqueue = harness.ns["enqueue_feedback"]
    with harness.connect() as connection:
        for context in (None, {}, {"target_url": ""}):
            require(enqueue(connection, context, reply_record_id=1, event_type="received") is None,
                    "Missing feedback context should be an inert no-op")
    require(harness.one("SELECT COUNT(*) FROM runtime_feedback_identity")[0] == 0, "Inert feedback allocated a source identity")
    try:
        with harness.connect() as connection:
            record_id = connection.execute(
                "INSERT INTO reply_records (conversation_id,reply_content,status,created_at) VALUES (?,?,'sending',?)",
                (CONVERSATION, "Synthetic transaction fact", harness.clock),
            ).lastrowid
            feedback_id = enqueue(connection, harness.context(), reply_record_id=record_id,
                                  event_type="decision", operation_id="synthetic-rollback-attempt")
            require(connection.in_transaction, "Enqueue committed the caller's transaction")
            require(connection.execute("SELECT COUNT(*) FROM runtime_reply_feedback_outbox").fetchone()[0] == 1,
                    "Feedback was not written in the business transaction")
            require(harness.one("SELECT COUNT(*) FROM reply_records")[0] == 0,
                    "Uncommitted business fact escaped the transaction")
            require(harness.one("SELECT COUNT(*) FROM runtime_reply_feedback_outbox")[0] == 0,
                    "Uncommitted feedback escaped the transaction")
            raise RollbackProbe()
    except RollbackProbe:
        pass
    for table in ("reply_records", *FEEDBACK_TABLES):
        require(harness.one("SELECT COUNT(*) FROM " + table)[0] == 0, "Rollback left rows behind in " + table)
    with harness.connect() as connection:
        record_id = connection.execute(
            "INSERT INTO reply_records (conversation_id,reply_content,status,created_at) VALUES (?,?,'sending',?)",
            (CONVERSATION, "Synthetic committed fact", harness.clock),
        ).lastrowid
        feedback_id = enqueue(connection, harness.context(), reply_record_id=record_id,
                              event_type="decision", operation_id="synthetic-committed-attempt")
    require(harness.one("SELECT COUNT(*) FROM reply_records")[0] == 1, "Committed business fact is missing")
    require(harness.outbox(feedback_id)["sequence"] == 1, "Rollback consumed a durable sequence")
    require(harness.one("SELECT COUNT(*) FROM runtime_feedback_identity")[0] == 1, "Committed identity is missing")


def check_restart_identity(harness, schema):
    first_id = harness.enqueue(reply_record_id="restart-first")
    first = json.loads(harness.outbox(first_id)["payload_json"])
    source_id = first["source_instance_id"]
    uuid.UUID(source_id)
    restarted = harness.restart(schema)
    require(restarted.ns is not harness.ns, "Restart reused module globals")
    require(restarted.enqueue(reply_record_id="restart-first") == first_id,
            "Identical feedback changed identity after module/database reopen")
    second_id = restarted.enqueue(reply_record_id="restart-second")
    second = json.loads(restarted.outbox(second_id)["payload_json"])
    require(second["source_instance_id"] == source_id, "Source identity changed after restart")
    require(restarted.one("SELECT COUNT(*) FROM runtime_feedback_identity")[0] == 1, "Restart allocated another source identity")
    require(restarted.one("SELECT COUNT(*) FROM runtime_reply_feedback_outbox")[0] == 2, "Restart duplicated feedback")
    require(first_id != second_id, "Distinct reply records collapsed into one feedback identity")


def check_duplicate_sequence(harness):
    first_id = harness.enqueue(outbound_message_ids=["synthetic-b", "synthetic-a", "synthetic-b", None])
    before = harness.outbox(first_id)
    second_id = harness.enqueue(outbound_message_ids=["synthetic-a", "synthetic-b"])
    require(second_id == first_id, "Equivalent duplicate outbound IDs produced another feedback identity")
    require(harness.outbox(first_id) == before, "Duplicate feedback mutated the durable row")
    next_id = harness.enqueue(event_type="channel_echo", send_status="echo_confirmed",
                              outbound_message_ids=["synthetic-a", "synthetic-b"])
    require(harness.outbox(next_id)["sequence"] == 2, "Duplicate feedback consumed a sequence number")
    require(harness.enqueue(outbound_message_ids=["synthetic-b", "synthetic-a"]) == first_id,
            "Non-consecutive duplicate feedback was not recognized")
    require([row[0] for row in harness.rows("SELECT sequence FROM runtime_reply_feedback_outbox ORDER BY sequence")] == [1, 2],
            "Duplicate feedback produced a sequence gap or extra row")
    payload = json.loads(before["payload_json"])
    require(payload["outbound_message_ids"] == ["synthetic-b", "synthetic-a"], "Outbound IDs were not deduplicated")


def check_operation_isolation(harness, schema):
    context = harness.context(feedback_record_id="synthetic-logical-draft", operation_id="synthetic-attempt-one")
    identities = []
    for operation in ("synthetic-attempt-one", "synthetic-attempt-two"):
        for event, status in (("decision", "sending"), ("send_result", "unknown")):
            identities.append(harness.enqueue(context, reply_record_id=987, operation_id=operation,
                                             event_type=event, send_status=status, outbound_message_ids=[]))
    require(len(set(identities)) == 4, "Two send attempts collapsed despite different operation IDs")
    rows = harness.rows("SELECT reply_record_id,sequence,payload_json FROM runtime_reply_feedback_outbox ORDER BY sequence")
    require([row[1] for row in rows] == [1, 2, 3, 4], "Operation sequences must remain monotonic per logical draft")
    payloads = [json.loads(row[2]) for row in rows]
    require(all(row[0] == "synthetic-logical-draft" for row in rows), "Logical feedback record ID override was lost")
    require([item["operation_id"] for item in payloads] == ["synthetic-attempt-one"] * 2 + ["synthetic-attempt-two"] * 2,
            "Explicit retry operation did not override the context operation")
    restarted = harness.restart(schema)
    require(restarted.enqueue(context, reply_record_id=987, event_type="decision", send_status="sending",
                              outbound_message_ids=[]) == identities[0],
            "Original operation was reassigned or duplicated after restart")
    require(restarted.one("SELECT COUNT(*) FROM runtime_reply_feedback_outbox")[0] == 4, "Restart duplicated an earlier attempt")


class FakeFeedbackHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        server = self.server
        try:
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            payload = json.loads(raw)
            feedback_id = payload["feedback_id"]
        except Exception:
            server.errors.append("invalid-request-envelope")
            self.send_error(400)
            return
        server.captured.append({
            "path": self.path, "raw": raw, "payload": payload,
            "content_type": self.headers.get("Content-Type"),
            "synthetic_header": self.headers.get("X-Synthetic-Feedback"),
        })
        if self.path != "/synthetic/api/reply-feedback":
            server.errors.append("unexpected-feedback-path")
        mode = server.replies.popleft() if server.replies else "ack"
        status = 200
        body = {"ok": True, "feedback_id": feedback_id}
        if mode == "ack":
            body["duplicate"] = feedback_id in server.accepted
            server.accepted.add(feedback_id)
        elif mode == "unavailable":
            status, body = 503, {"error": "synthetic temporary failure"}
        elif mode == "wrong_id":
            body["feedback_id"] = "synthetic-wrong-feedback-id"
        elif mode == "missing_id":
            body.pop("feedback_id")
        elif mode == "false_ok":
            body["ok"] = False
        elif mode == "truthy_ok":
            body["ok"] = 1
        elif mode == "list_ack":
            body = [body]
        elif mode == "redirect":
            status = 302
        elif mode != "malformed":
            server.errors.append("unknown-simulator-mode")
        encoded = b"not-json" if mode == "malformed" else json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        if mode == "redirect":
            self.send_header("Location", "/must-not-follow")
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, *args):
        pass


@contextmanager
def fake_feedback_server(guard):
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeFeedbackHandler)
    server.daemon_threads = True
    server.captured, server.errors = [], []
    server.replies, server.accepted = deque(), set()
    address = ("127.0.0.1", server.server_port)
    guard.allowed.add(address)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_port}/synthetic/api/chat?token=SYNTHETIC_QUERY_SECRET#fragment"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        guard.allowed.discard(address)
    require(not thread.is_alive(), "Loopback simulator failed to stop")
    require(not server.errors, "Loopback simulator observed an invalid request")


def assert_no_customer_effects(harness, before):
    require(not harness.effects, "Feedback delivery called a customer/business effect")
    require(harness.business_snapshot() == before, "Feedback delivery changed customer-send business records")


def check_worker_ack(harness, guard, timeout):
    with fake_feedback_server(guard) as (server, target):
        feedback_id = harness.enqueue(harness.context(target))
        before = harness.business_snapshot()
        worker = harness.worker(timeout)
        require(worker.flush_once() == 1, "Matching feedback ACK was not accepted")
        row = harness.outbox(feedback_id)
        require(row["status"] == "delivered" and row["delivered_at"] == harness.clock,
                "Matching ACK was not durably marked delivered")
        require(row["attempt_count"] == 1 and row["last_error"] == "", "Successful delivery attempt metadata is incorrect")
        require(len(server.captured) == 1, "Expected exactly one feedback HTTP request")
        captured = server.captured[0]
        require(captured["path"] == "/synthetic/api/reply-feedback", "Sensitive query or wrong endpoint reached the wire")
        require(captured["content_type"] == "application/json" and captured["synthetic_header"] == "1",
                "Worker lost supplied feedback headers")
        require(captured["payload"] == json.loads(row["payload_json"]), "Worker did not send the durable payload unchanged")
        require(worker.flush_once() == 0 and len(server.captured) == 1, "Delivered feedback was sent again during an ordinary flush")
        assert_no_customer_effects(harness, before)


def check_worker_retry_restart(harness, schema, guard, timeout):
    with fake_feedback_server(guard) as (server, target):
        server.replies.extend(("unavailable", "unavailable", "ack"))
        feedback_id = harness.enqueue(harness.context(target))
        before = harness.business_snapshot()
        worker = harness.worker(timeout)
        require(worker.flush_once() == 0, "HTTP 503 was incorrectly marked delivered")
        first = harness.outbox(feedback_id)
        require(first["status"] == "pending" and first["attempt_count"] == 1 and first["last_error"] == "http_503",
                "Transient HTTP failure did not retain a durable retry")
        require(first["next_attempt_at"] == harness.clock + 5 and first["delivered_at"] is None,
                "First retry backoff/delivery metadata is incorrect")
        harness.clock = first["next_attempt_at"] - 1
        require(worker.flush_once() == 0 and len(server.captured) == 1, "Worker retried before the durable due time")
        harness.clock += 1
        require(worker.flush_once() == 0, "Second HTTP 503 was incorrectly delivered")
        second = harness.outbox(feedback_id)
        require(second["attempt_count"] == 2 and second["next_attempt_at"] == harness.clock + 10,
                "Repeated failure did not increment durable retry backoff")
        restarted = harness.restart(schema)
        require(restarted.outbox(feedback_id) == second, "Restart lost pending payload or retry metadata")
        restarted.clock = second["next_attempt_at"] - 1
        recovered = restarted.worker(timeout)
        require(recovered.flush_once() == 0 and len(server.captured) == 2, "Restart bypassed durable backoff")
        restarted.clock += 1
        require(recovered.flush_once() == 1, "Restarted worker failed to recover a due retry")
        delivered = restarted.outbox(feedback_id)
        require(delivered["status"] == "delivered" and delivered["attempt_count"] == 3 and delivered["last_error"] == "",
                "Recovered delivery metadata is incorrect")
        require(len(server.captured) == 3 and len({item["raw"] for item in server.captured}) == 1,
                "Retry/restart changed the feedback identity or payload")
        assert_no_customer_effects(harness, before)
        assert_no_customer_effects(restarted, before)


def check_worker_wrong_ack(harness, guard, timeout):
    with fake_feedback_server(guard) as (server, target):
        feedback_id = harness.enqueue(harness.context(target))
        before = harness.business_snapshot()
        worker = harness.worker(timeout)
        modes = ("wrong_id", "missing_id", "false_ok", "truthy_ok", "list_ack", "malformed", "redirect")
        for attempt, mode in enumerate(modes, 1):
            server.replies.append(mode)
            require(worker.flush_once() == 0, "Invalid acknowledgement was delivered: " + mode)
            row = harness.outbox(feedback_id)
            require(row["status"] == "pending" and row["delivered_at"] is None and row["attempt_count"] == attempt,
                    "Invalid ACK changed delivery state: " + mode)
            require(row["last_error"] == ("http_302" if mode == "redirect" else "invalid_feedback_ack"),
                    "Invalid ACK error classification failed: " + mode)
            require(len(server.captured) == attempt, "Unexpected extra request/redirect follow: " + mode)
            harness.clock = row["next_attempt_at"]
        require(worker.flush_once() == 1, "Positive-control valid ACK did not recover after invalid ACKs")
        assert_no_customer_effects(harness, before)


def check_duplicate_delivery(harness, schema, guard, timeout):
    with fake_feedback_server(guard) as (server, target):
        with harness.connect() as connection:
            connection.execute(
                "INSERT INTO reply_records (conversation_id,reply_content,status,created_at) VALUES (?,?,'sent',?)",
                (CONVERSATION, "Synthetic already-sent customer reply", harness.clock),
            )
        feedback_id = harness.enqueue(harness.context(target))
        before = harness.business_snapshot()
        worker = harness.worker(timeout)
        require(worker.flush_once() == 1, "Initial feedback delivery failed")
        require(worker.flush_once() == 0 and len(server.captured) == 1, "Ordinary flush duplicated delivered feedback")
        # Simulate replay after an ACK/status-write interruption, only in the disposable outbox.
        with harness.connect() as connection:
            connection.execute(
                "UPDATE runtime_reply_feedback_outbox SET status='pending',delivered_at=NULL,next_attempt_at=0 WHERE feedback_id=?",
                (feedback_id,),
            )
        restarted = harness.restart(schema)
        require(restarted.worker(timeout).flush_once() == 1, "Receiver duplicate ACK was not accepted")
        require(len(server.captured) == 2 and server.accepted == {feedback_id}, "Duplicate receiver created another logical feedback")
        require(server.captured[0]["raw"] == server.captured[1]["raw"], "Duplicate delivery changed the persisted envelope")
        require(restarted.outbox(feedback_id)["status"] == "delivered", "Duplicate ACK did not finish outbox delivery")
        assert_no_customer_effects(harness, before)
        assert_no_customer_effects(restarted, before)


class SendRejectedError(RuntimeError):
    """Safe stand-in for the workbench's explicit channel rejection class."""


class WorkbenchHarness(Harness):
    def __init__(self, root, module_source, schema, source, *, initialize=True):
        super().__init__(root, module_source, schema, initialize=initialize)
        self.source = source
        self.channel_calls, self.knowledge_calls, self.logs, self.side_effects = [], [], [], []
        self.text_results, self.image_results = deque(), deque()
        self.send_hook = None
        self.dry_run = False
        self.ns.update({
            "__name__": "isolated_workbench_feedback", "re": re, "sqlite3": sqlite3,
            "uuid": uuid, "SendRejectedError": SendRejectedError,
            "CONFIG": {"account_id": ACCOUNT, "binding_id": "synthetic-feedback-binding"},
            "REVIEW_SEND_LOCK": threading.Lock(), "db_connect": self.connect,
            "now_ts": lambda: self.clock, "row_dict": lambda row: dict(row),
            "ai_runtime_endpoint": lambda: "https://synthetic-runtime.invalid/api/chat?token=SYNTHETIC_PRIVATE_QUERY",
            "is_simulation_chat": lambda value: str(value).startswith("SIM:"),
            "conversation_type": lambda value: "private", "is_group_chat": lambda value: False,
            "configured_internal_sender_ids": lambda: set(), "configured_self_user_ids": lambda: {ACCOUNT},
            "personal_wechat_enabled": lambda: False, "dry_run_enabled": lambda: self.dry_run,
            "save_manual_reply_images": self.save_images,
            "send_reply_message": lambda conversation, content, **kwargs: self.send("text", conversation, content),
            "send_image": lambda conversation, path: self.send("image", conversation, path),
            "record_sent_image_media": lambda *args: self.side_effects.append("record-synthetic-media"),
            "notify_runtime_human_reply": self.knowledge_feedback,
            "notify_conversation_list_changed": lambda: self.side_effects.append("notify-list"),
            "remember_sent": lambda *args: self.side_effects.append("remember-sent"),
            "mark_replied": lambda *args: self.side_effects.append("mark-replied"),
            "log_event": lambda event, details: self.logs.append((event, deepcopy(details))),
            "handoff_at_user_ids": lambda value: [], "handoff_at_message": lambda: "@synthetic-operator",
            "reply_delay_seconds": lambda: 0,
            "record_simulation_message": self.forbidden_effect("record_simulation_message"),
            "save_reply_chain_annotation": self.forbidden_effect("save_reply_chain_annotation"),
        })
        # Keep both forms available as the main agent finalizes bare/namespace bindings.
        module_api = types.SimpleNamespace(**{name: self.ns[name] for name in MODULE_DEFINITIONS},
                                           SCHEMA_SQL=self.ns["SCHEMA_SQL"])
        self.ns["runtime_reply_feedback"] = module_api
        exec(extract_definitions(source, WORKBENCH_DEFINITIONS, "workbench-feedback"), self.ns)

    def save_images(self, images):
        saved = []
        for image in images:
            require(isinstance(image, dict) and image.get("synthetic") is True,
                    "Only constructed fake images may enter the offline sender")
            name = str(image.get("name") or "synthetic.png")
            require(Path(name).name == name, "Synthetic image name must be a basename")
            saved.append({"name": name, "file_name": name, "content_type": "image/png",
                          "file_path": str(self.root / name)})
        return saved

    def send(self, kind, conversation, value):
        require(conversation == CONVERSATION, "Fake sender was called for the wrong conversation")
        # The pre-send business record AND decision outbox must be committed before channel effects.
        active = self.one("SELECT * FROM reply_records WHERE conversation_id=? AND status='sending' ORDER BY id DESC LIMIT 1",
                          (conversation,))
        require(active is not None, "Channel send preceded a durable sending record")
        context = json.loads(active["runtime_feedback_context"] or "{}")
        require(context.get("operation_id"), "Channel send has no durable attempt identity")
        require(any(item["event_type"] == "decision" and item["operation_id"] == context["operation_id"]
                    for item in self.payloads()), "Channel send preceded its committed feedback decision")
        planned = self.text_results if kind == "text" else self.image_results
        response = planned.popleft() if planned else {"message_id": f"synthetic-{kind}-{len(self.channel_calls) + 1}"}
        call = {"kind": kind, "conversation_id": conversation, "value": value,
                "record_id": active["id"], "operation_id": context["operation_id"]}
        self.channel_calls.append(call)
        if isinstance(response, BaseException):
            raise response
        if self.send_hook:
            self.send_hook(call, response)
        return deepcopy(response)

    def knowledge_feedback(self, *args, **kwargs):
        self.knowledge_calls.append((deepcopy(args), deepcopy(kwargs)))
        return {"ok": True, "synthetic_only": True}

    def payloads(self, record_id=None, event_type=None):
        items = [json.loads(row[0]) for row in self.rows("SELECT payload_json FROM runtime_reply_feedback_outbox ORDER BY rowid")]
        return [item for item in items if (record_id is None or item["reply_record_id"] == str(record_id))
                and (event_type is None or item["event_type"] == event_type)]

    def record(self, record_id):
        row = self.one("SELECT * FROM reply_records WHERE id=?", (record_id,))
        require(row is not None, "Expected a reply record")
        return dict(row)

    def create_record(self, *, conversation=CONVERSATION, content="Synthetic AI draft", status="pending_review",
                      context=None, outbound=None, trace="synthetic-trace", rule="synthetic-ai"):
        self.ensure_conversation(conversation)
        if context is None:
            context = self.context(conversation_id=conversation)
        row_id = self.ns["add_reply_record"](
            conversation, ["synthetic-inbound"], rule=rule, reply_content=content, status=status,
            trace_id=trace, runtime_feedback_context=context, outbound_message_id=outbound,
        )
        require(row_id is not None, "Synthetic record fixture could not be saved")
        return row_id

    def ensure_conversation(self, conversation):
        with self.connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO conversations (conversation_id,account_id,conversation_type,created_at,updated_at) "
                "VALUES (?,?,'private',?,?)", (conversation, ACCOUNT, self.clock, self.clock),
            )

    def echo(self, message_id, content, *, conversation=CONVERSATION, link=True, direction="out", timestamp=None):
        self.ensure_conversation(conversation)
        timestamp = self.clock if timestamp is None else timestamp
        with self.connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO messages (message_id,conversation_id,conversation_type,content,direction,send_time,received_at,raw_json,created_at) "
                "VALUES (?,?,'private',?,?,?,?,?,?)",
                (message_id, conversation, content, direction, timestamp, self.clock, "{}", self.clock),
            )
            if not link:
                return None
            return self.ns["link_outbound_message_to_reply_record_with_conn"](
                connection, message_id, conversation, content, timestamp,
            )

    def restart(self, schema):
        restarted = WorkbenchHarness(self.root, self.module_source, schema, self.source, initialize=False)
        restarted.clock = self.clock
        return restarted

    def assert_clean(self):
        require(not self.effects, "Unexpected unsafe business effect in AST harness")
        require(not any(event.startswith("db_") for event, _ in self.logs), "Application swallowed an unexpected SQLite error")


def require_one(items, message):
    require(len(items) == 1, message + f" (found {len(items)})")
    return items[0]


def check_workbench_approval(harness):
    seen_operations = set()
    cases = ((None, None, "approved_unchanged"), ("Synthetic corrected reply", None, "approved_edited"),
             ("Synthetic AI draft", "approved_edited", "approved_edited"))
    for content, explicit_source, expected in cases:
        record_id = harness.create_record()
        before = len(harness.channel_calls)
        result = harness.ns["approve_reply_record"](
            record_id, reply_content=content, reply_source=explicit_source,
            related_reply_record_id=record_id, related_trace_id="synthetic-trace", suggestion_revision="synthetic-revision",
        )
        require(result.get("ok") is True, "Approval failed: " + str(result.get("error")))
        record = harness.record(record_id)
        require(record["status"] == "sent" and record["reply_content"] == (content or "Synthetic AI draft"),
                "Approval did not preserve its final reply")
        require(len(harness.channel_calls) == before + 1, "Approval did not send exactly one fake text")
        decision = require_one(harness.payloads(record_id, "decision"), "Approval must have one durable pre-send decision")
        sent = require_one(harness.payloads(record_id, "send_result"), "Approval must have one send result")
        require(decision["adoption"] == sent["adoption"] == expected, "Approval adoption is incorrect")
        require(decision["send_status"] == "sending" and sent["send_status"] == "api_accepted", "Approval send state is incorrect")
        require(decision["operation_id"] == sent["operation_id"] and sent["operation_id"] not in seen_operations,
                "Approval attempt identity is missing or shared with another attempt")
        seen_operations.add(sent["operation_id"])
        require(sent["final_content"] == record["reply_content"] and sent["suggestion_revision"] == "synthetic-revision",
                "Approval final content/revision was lost")
        require(sent["source_message_ids"] == ["synthetic-inbound"] and sent["trace_id"] == "synthetic-trace", "Approval lost its suggestion provenance")
        require(harness.echo(record["outbound_message_id"], record["reply_content"]) == record_id, "Approval echo failed its ID match")
        echo = require_one(harness.payloads(record_id, "channel_echo"), "Approval echo confirmation missing")
        require(echo["operation_id"] == sent["operation_id"] and echo["send_status"] == "echo_confirmed", "Echo crossed operations")
        count = len(harness.payloads(record_id))
        harness.echo(record["outbound_message_id"], record["reply_content"])
        require(len(harness.payloads(record_id)) == count, "Duplicate echo consumed another sequence")
        again = harness.ns["approve_reply_record"](record_id)
        require(again.get("ok") is False and again.get("status") == 409 and len(harness.channel_calls) == before + 1,
                "Duplicate approval repeated a channel send")
    require(len(harness.knowledge_calls) == 2, "Edited approvals must use only the fake knowledge callback")
    harness.assert_clean()


def check_workbench_manual(harness):
    plain = harness.ns["send_manual_reply"](CONVERSATION, "Synthetic pure manual reply")
    require(plain.get("ok") is True, "Pure manual reply failed")
    plain_id = plain["reply_record_id"]
    plain_sent = require_one(harness.payloads(plain_id, "send_result"), "Pure manual feedback missing")
    require(plain_sent["adoption"] == "manual_reply" and plain_sent["trace_id"] == "" and plain_sent["source_message_ids"] == [],
            "Pure manual reply incorrectly adopted an AI suggestion")
    draft_id = harness.create_record()
    before = len(harness.channel_calls)
    result = harness.ns["send_manual_reply"](
        CONVERSATION, "Synthetic edited reply with image", images=[{"synthetic": True, "name": "synthetic.png"}],
        reply_source="approved_edited", related_reply_record_id=draft_id,
        related_trace_id="synthetic-trace", suggestion_revision="synthetic-image-revision",
    )
    require(result.get("ok") is True, "Related manual image reply failed: " + str(result.get("error")))
    row_id = result["reply_record_id"]
    require(row_id != draft_id and harness.record(draft_id)["status"] == "skipped", "Related manual send did not supersede the draft")
    require([item["kind"] for item in harness.channel_calls[before:]] == ["text", "image"], "Manual text/image fake sends were not ordered")
    sent = require_one(harness.payloads(draft_id, "send_result"), "Related reply feedback did not use original suggestion ID")
    require(sent["adoption"] == "approved_edited" and sent["trace_id"] == "synthetic-trace"
            and sent["suggestion_revision"] == "synthetic-image-revision", "Related manual reply lost adoption/provenance")
    require(sent["final_content"] == "Synthetic edited reply with image" and sent["source_message_ids"] == ["synthetic-inbound"],
            "Related manual reply payload lost final content/source IDs")
    require(sent["attachments"] == [{"name": "synthetic.png", "content_type": "image/png"}], "Attachment metadata was not sanitized")
    require("file_path" not in json.dumps(sent), "Feedback leaked a local image cache path")
    ids = sent["outbound_message_ids"]
    require(len(ids) == 2, "Manual text and image IDs were not both associated")
    harness.echo(ids[0], "Synthetic edited reply with image")
    require(not harness.payloads(draft_id, "channel_echo"), "A partial attachment echo incorrectly confirmed the entire send")
    harness.echo(ids[1], "[synthetic image]")
    echo = require_one(harness.payloads(draft_id, "channel_echo"), "Full manual attachment echo confirmation missing")
    require(echo["operation_id"] == sent["operation_id"] and echo["send_status"] == "echo_confirmed", "Manual attachment echo crossed operations")
    image_only = harness.ns["send_manual_reply"](CONVERSATION, "", images=[{"synthetic": True, "name": "only.png"}])
    require(image_only.get("ok") is True, "Image-only manual reply failed")
    image_payload = require_one(harness.payloads(image_only["reply_record_id"], "send_result"), "Image-only feedback missing")
    require(image_payload["final_content"] == "" and len(image_payload["outbound_message_ids"]) == 1,
            "Image-only feedback mistook the display placeholder for sent text")
    harness.assert_clean()


def check_workbench_wrong_association(harness):
    valid = harness.create_record()
    wrong_conversation = harness.create_record(conversation="S:synthetic-feedback-account_other-customer")
    wrong_account = harness.create_record(context=harness.context(account_id="synthetic-other-account"))
    wrong_binding = harness.create_record(context=harness.context(binding_id="synthetic-other-binding"))
    no_context = harness.create_record(context={})
    invalid_cases = (
        {"reply_source": "approved_edited"},
        {"related_reply_record_id": wrong_conversation},
        {"related_reply_record_id": wrong_account},
        {"related_reply_record_id": wrong_binding},
        {"related_reply_record_id": no_context},
        {"related_reply_record_id": valid, "related_trace_id": "synthetic-wrong-trace"},
        {"related_reply_record_id": "not-an-integer"},
        {"related_trace_id": "synthetic-missing-trace"},
        {"reply_source": "unknown-source"},
    )
    count = len(harness.payloads())
    for kwargs in invalid_cases:
        result = harness.ns["send_manual_reply"](CONVERSATION, "Must not send", **kwargs)
        require(result.get("ok") is False and result.get("status") == 400, "Invalid suggestion association was accepted")
    for kwargs in ({"related_reply_record_id": wrong_conversation}, {"related_trace_id": "wrong-trace"}, {"reply_source": "manual_reply"}):
        result = harness.ns["approve_reply_record"](valid, **kwargs)
        require(result.get("ok") is False and result.get("status") == 400, "Invalid approval identity/source was accepted")
    for record_id in (wrong_account, wrong_binding):
        result = harness.ns["approve_reply_record"](record_id)
        require(result.get("ok") is False and result.get("status") == 409, "Approval accepted a suggestion from another account/binding")
        require(harness.record(record_id)["status"] == "pending_review", "Cross-account approval claimed the suggestion")
    require(not harness.channel_calls and not harness.knowledge_calls and len(harness.payloads()) == count,
            "Rejected association had send/feedback side effects")
    require(harness.record(valid)["status"] == "pending_review", "Invalid association claimed the suggestion")
    harness.assert_clean()


def check_workbench_rollback(harness):
    record_id = harness.create_record()
    baseline = harness.business_snapshot()
    payloads = harness.payloads()
    original_enqueue = harness.ns["enqueue_feedback"]

    def enqueue_then_fail(*args, **kwargs):
        original_enqueue(*args, **kwargs)
        raise RollbackProbe("synthetic feedback write interruption")

    harness.ns["enqueue_feedback"] = enqueue_then_fail
    try:
        try:
            result = harness.ns["approve_reply_record"](record_id)
            require(result.get("ok") is False, "Approval succeeded despite transaction fault")
        except RollbackProbe:
            pass
        require(harness.business_snapshot() == baseline and harness.payloads() == payloads,
                "Approval claim and feedback did not rollback together")
        require(not harness.channel_calls, "Approval sent before its failed transaction committed")
        result = harness.ns["send_manual_reply"](CONVERSATION, "Must not send after failed record transaction")
        require(result.get("ok") is False and result.get("status") == 500, "Manual send ignored a failed initial transaction")
        require(harness.business_snapshot() == baseline and harness.payloads() == payloads,
                "Manual initial record and feedback did not rollback together")
        require(not harness.channel_calls and not harness.knowledge_calls, "Failed initial record still sent to the customer")
        require([event for event, _ in harness.logs] == ["db_reply_record_error"], "Unexpected error during injected rollback test")
    finally:
        harness.ns["enqueue_feedback"] = original_enqueue


def check_workbench_partial(harness):
    draft_id = harness.create_record()
    harness.image_results.append(RuntimeError("synthetic image channel timeout"))
    result = harness.ns["send_manual_reply"](
        CONVERSATION, "Synthetic accepted text", images=[{"synthetic": True, "name": "partial.png"}],
        reply_source="approved_edited", related_reply_record_id=draft_id,
    )
    require(result.get("ok") is False and result.get("send_status") == "partial", "Attachment failure did not report partial send")
    row = harness.record(result["reply_record_id"])
    require(row["status"] == "partial", "Attachment partial status was not durable")
    sent = require_one(harness.payloads(draft_id, "send_result"), "Partial send feedback missing")
    require(sent["send_status"] == "partial" and len(sent["outbound_message_ids"]) == 1 and len(sent["attachments"]) == 1,
            "Partial send lost accepted text ID/attempted image metadata")
    harness.echo(sent["outbound_message_ids"][0], "Synthetic accepted text")
    require(not harness.payloads(draft_id, "channel_echo"), "Partial accepted text confirmed an unsuccessful image")
    require(not harness.knowledge_calls, "Partial manual send invoked successful human-knowledge feedback")
    harness.assert_clean()


def check_workbench_attempts(harness):
    record_id = harness.create_record()
    operations, accepted_ids = [], []
    for attempt in (1, 2):
        result = harness.ns["send_manual_reply"](
            CONVERSATION, f"Synthetic explicit manual attempt {attempt}",
            reply_source="approved_edited", related_reply_record_id=record_id,
        )
        require(result.get("ok") is True, "Explicit related manual attempt failed")
        sent = harness.payloads(record_id, "send_result")[-1]
        operations.append(sent["operation_id"])
        accepted_ids.append(sent["outbound_message_ids"])
        require(len(accepted_ids[-1]) == 1, "Manual attempt lost its own outbound ID")
        if attempt == 2:
            require(operations[0] != operations[1] and accepted_ids[0] != accepted_ids[1],
                    "Two explicit manual attempts shared operation/outbound identity")
            require(not any(item["operation_id"] == operations[1] for item in harness.payloads(record_id, "channel_echo")),
                    "An earlier attempt's echo incorrectly confirmed the new attempt")
        harness.echo(accepted_ids[-1][0], f"Synthetic explicit manual attempt {attempt}")
        own_echo = [item for item in harness.payloads(record_id, "channel_echo") if item["operation_id"] == operations[-1]]
        echo = require_one(own_echo, "Manual attempt lacks its own echo evidence")
        require(echo["outbound_message_ids"] == accepted_ids[-1], "Echo IDs leaked between operations")
    payloads = harness.payloads(record_id)
    require([item["sequence"] for item in payloads] == list(range(1, len(payloads) + 1)),
            "Repeated related manual attempts lost logical-draft sequence ordering")
    require(len(harness.channel_calls) == 2, "Explicit two-attempt fixture unexpectedly sent more than twice")
    harness.assert_clean()


def check_workbench_send_failure(harness):
    for error, expected in ((RuntimeError("synthetic channel timeout"), "unknown"),
                            (SendRejectedError("synthetic explicit rejection"), "failed")):
        record_id = harness.create_record()
        harness.text_results.append(error)
        result = harness.ns["approve_reply_record"](record_id)
        require(result.get("ok") is False, "Failed channel approval reported success")
        sent = require_one(harness.payloads(record_id, "send_result"), "Approval failure feedback missing")
        require(sent["send_status"] == expected and sent["error_code"] == ("send_failed" if expected == "failed" else "send_result_unknown"),
                "Approval did not distinguish rejection from uncertain timeout")
        require(not harness.payloads(record_id, "channel_echo"), "Approval failure invented an echo")
        harness.text_results.append(error)
        result = harness.ns["send_manual_reply"](CONVERSATION, "Synthetic failed manual reply")
        require(result.get("ok") is False and result.get("send_status") == expected, "Manual failure classification is incorrect")
        sent = require_one(harness.payloads(result["reply_record_id"], "send_result"), "Manual failure feedback missing")
        require(sent["send_status"] == expected, "Manual failure feedback disagrees with the channel outcome")
    require(not harness.knowledge_calls, "Failed sends invoked successful human-knowledge feedback")
    harness.assert_clean()


def check_workbench_echo_matching(harness):
    exact_id = harness.create_record(status="sent", content="Original exact ID content", outbound="synthetic-exact")
    harness.create_record(status="sent", content="Same callback content")
    require(harness.echo("synthetic-exact", "Same callback content") == exact_id, "Content matching overrode an exact outbound ID")
    echo = require_one(harness.payloads(exact_id, "channel_echo"), "Exact-ID echo feedback missing")
    require(echo["outbound_message_ids"] == ["synthetic-exact"], "Exact-ID echo lost its identity")
    ambiguous_one = harness.create_record(status="sent", content="Two identical pending replies")
    ambiguous_two = harness.create_record(status="sent", content="Two identical pending replies")
    require(harness.echo("synthetic-ambiguous-record", "Two identical pending replies") is None, "Ambiguous same-content replies were guessed")
    require(not harness.record(ambiguous_one)["outbound_message_id"]
            and not harness.record(ambiguous_two)["outbound_message_id"], "Ambiguous content attached an outbound ID")
    single_record = harness.create_record(status="sent", content="Two identical channel messages")
    harness.echo("synthetic-ambiguous-echo-one", "Two identical channel messages", link=False)
    harness.echo("synthetic-ambiguous-echo-two", "Two identical channel messages", link=False)
    with harness.connect() as connection:
        require(harness.ns["find_unlinked_outbound_message_id_with_conn"](
            connection, CONVERSATION, "Two identical channel messages", harness.clock) == "", "Multiple same-content echoes were guessed")
        require(harness.ns["link_outbound_message_to_reply_record_with_conn"](
            connection, "synthetic-ambiguous-echo-one", CONVERSATION, "Two identical channel messages", harness.clock) is None,
                "Two-way ambiguous echo attached to a record")
    require(not harness.record(single_record)["outbound_message_id"], "Ambiguous outbound messages changed a record")
    unique = harness.create_record(status="sent", content="Unique normalized   content")
    require(harness.echo("synthetic-unique", "Unique normalized content") == unique, "Unique normalized content fallback failed")
    wrong_record = harness.create_record(status="sent", content="Wrong conversation exact-ID", outbound="synthetic-cross-chat")
    require(harness.echo("synthetic-cross-chat", "Wrong conversation exact-ID",
                         conversation="S:synthetic-feedback-account_other-customer") is None, "Exact ID crossed conversation boundaries")
    require(not harness.payloads(wrong_record, "channel_echo"), "Wrong-conversation message confirmed a send")
    duplicate_a = harness.create_record(status="sent", content="Duplicate ID first", outbound="synthetic-shared-ID")
    duplicate_b = harness.create_record(status="sent", content="Duplicate ID second", outbound="synthetic-shared-ID")
    require(harness.echo("synthetic-shared-ID", "Duplicate ID first") is None, "Ambiguous exact IDs were guessed")
    require(not harness.payloads(duplicate_a, "channel_echo") and not harness.payloads(duplicate_b, "channel_echo"),
            "Ambiguous exact IDs produced feedback")
    require(not harness.channel_calls, "Echo matching unexpectedly sent a customer message")
    harness.assert_clean()


def check_workbench_early_echo(harness):
    record_id = harness.create_record()
    harness.text_results.append({})

    def early_echo(call, response):
        require(call["record_id"] == record_id, "Early echo fixture selected the wrong record")
        require(harness.echo("synthetic-early-no-response-ID", call["value"]) == record_id, "Early echo did not link while sending")

    harness.send_hook = early_echo
    result = harness.ns["approve_reply_record"](record_id)
    require(result.get("ok") is True, "Approval with early echo/no response ID failed")
    row = harness.record(record_id)
    require(row["outbound_message_id"] == "synthetic-early-no-response-ID", "Empty send-result ID overwrote an early echo association")
    sent = require_one(harness.payloads(record_id, "send_result"), "Early-echo send result missing")
    echoes = harness.payloads(record_id, "channel_echo")
    require(echoes and all(item["send_status"] == "echo_confirmed" and item["operation_id"] == sent["operation_id"] for item in echoes),
            "Early echo confirmation lost its operation association")
    require(sent["outbound_message_ids"] == ["synthetic-early-no-response-ID"], "Send result omitted the prior echo ID")
    require(len(harness.channel_calls) == 1, "Early echo triggered another send")
    harness.assert_clean()


def check_workbench_post_send(harness, schema):
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic post-send bookkeeping failure")

    for name in ("mark_replied", "update_reply_record_status", "add_reply_review_event", "notify_runtime_human_reply"):
        record_id = harness.create_record()
        original = harness.ns[name]
        before = len(harness.channel_calls)
        harness.ns[name] = fail
        try:
            result = harness.ns["approve_reply_record"](record_id, reply_content="Synthetic edited successful reply")
        finally:
            harness.ns[name] = original
        require(result.get("ok") is True and result.get("warning"), "Successful channel send was reported failed after " + name)
        require(len(harness.channel_calls) == before + 1, "Post-send failure repeated a channel send")
        record = harness.record(record_id)
        require(record["status"] in {"sent", "sending"}, "Post-send failure overwrote channel success with failure")
        require(not any(item["send_status"] in {"failed", "unknown"} for item in harness.payloads(record_id)),
                "Post-send failure fabricated a negative channel outcome")
        again = harness.ns["approve_reply_record"](record_id)
        require(again.get("ok") is False and len(harness.channel_calls) == before + 1, "Reapproval after bookkeeping failure repeated a send")
        if record["status"] == "sending":
            restarted = harness.restart(schema)
            restarted.ns["recover_interrupted_reply_feedback"]()
            require(restarted.record(record_id)["status"] == "unknown" and not restarted.channel_calls,
                    "Post-send interruption did not recover without resending")
    harness.assert_clean()


def check_workbench_manual_post_send(harness, schema):
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic manual post-send bookkeeping failure")

    for name in ("mark_replied", "update_reply_record_status", "add_reply_review_event",
                 "notify_runtime_human_reply", "record_sent_image_media"):
        original = harness.ns[name]
        before = len(harness.channel_calls)

        def fail_final_update(*args, **kwargs):
            if len(args) > 1 and args[1] != "sending":
                fail()
            return original(*args, **kwargs)

        harness.ns[name] = fail_final_update if name == "update_reply_record_status" else fail
        try:
            result = harness.ns["send_manual_reply"](
                CONVERSATION, "Synthetic completed manual text and image",
                images=[{"synthetic": True, "name": "post-send.png"}],
            )
        finally:
            harness.ns[name] = original
        require(result.get("ok") is True and result.get("status") == "sent",
                "Completed manual send was reported failed/partial after " + name)
        record_id = result["reply_record_id"]
        require([item["kind"] for item in harness.channel_calls[before:]] == ["text", "image"],
                "Manual post-send failure repeated or skipped a completed channel send")
        row = harness.record(record_id)
        require(row["status"] in {"sent", "sending"}, "Manual post-send failure overwrote channel success")
        payloads = harness.payloads(record_id)
        require(not any(item["send_status"] in {"failed", "partial", "unknown"} for item in payloads),
                "Manual post-send bookkeeping failure fabricated a negative channel outcome")
        if row["status"] == "sent":
            sent = require_one(harness.payloads(record_id, "send_result"), "Completed manual send lost its accepted result")
            require(sent["send_status"] == "api_accepted" and len(sent["outbound_message_ids"]) == 2,
                    "Completed manual attachment send lost successful accepted IDs")
        else:
            require(result.get("warning"), "Interrupted manual bookkeeping lacks a do-not-resend warning")
            restarted = harness.restart(schema)
            restarted.ns["recover_interrupted_reply_feedback"]()
            require(restarted.record(record_id)["status"] == "unknown" and not restarted.channel_calls,
                    "Manual post-send interruption failed to recover without resending")
    harness.assert_clean()


def check_workbench_manual_early_echo(harness):
    harness.text_results.append({})

    def early_echo(call, response):
        require(harness.echo("synthetic-manual-early-echo", call["value"]) == call["record_id"],
                "Manual echo before send-result did not link to its sending record")

    harness.send_hook = early_echo
    result = harness.ns["send_manual_reply"](CONVERSATION, "Synthetic early manual echo reply")
    require(result.get("ok") is True, "Manual early echo/no response ID failed")
    record_id = result["reply_record_id"]
    require(harness.record(record_id)["outbound_message_id"] == "synthetic-manual-early-echo",
            "Manual final status overwrote its early echo ID")
    sent = require_one(harness.payloads(record_id, "send_result"), "Manual early-echo send result missing")
    require(sent["outbound_message_ids"] == ["synthetic-manual-early-echo"], "Manual result omitted its previously linked echo")
    require(harness.payloads(record_id, "channel_echo"), "Manual early echo lost confirmation evidence")
    require(len(harness.channel_calls) == 1, "Manual early echo repeated a customer send")
    harness.assert_clean()


def check_workbench_recovery(harness, schema):
    first = harness.create_record(status="sending", context=harness.context(operation_id="synthetic-interrupted-one"))
    second = harness.create_record(status="sending", context=harness.context(operation_id="synthetic-interrupted-two",
                                  outbound_message_ids=["synthetic-recovery-echo"], expected_message_count=1))
    harness.echo("synthetic-recovery-echo", "Synthetic AI draft", link=False)
    restarted = harness.restart(schema)
    restarted.ns["recover_interrupted_reply_feedback"]()
    for record_id, operation in ((first, "synthetic-interrupted-one"), (second, "synthetic-interrupted-two")):
        row = restarted.record(record_id)
        require(row["status"] == "unknown" and row["error"] == "send_interrupted", "Startup did not recover an interrupted sending fact")
        sent = require_one(restarted.payloads(record_id, "send_result"), "Interrupted-send result missing")
        require(sent["send_status"] == "unknown" and sent["operation_id"] == operation, "Startup invented success or a new operation")
    require(not restarted.payloads(first, "channel_echo"), "Startup invented missing echo evidence")
    echo = require_one(restarted.payloads(second, "channel_echo"), "Startup lost already-persisted echo evidence")
    require(echo["send_status"] == "echo_confirmed" and echo["operation_id"] == "synthetic-interrupted-two", "Startup echo was associated with the wrong attempt")
    count = len(restarted.payloads())
    restarted.ns["recover_interrupted_reply_feedback"]()
    require(len(restarted.payloads()) == count and not restarted.channel_calls and not restarted.knowledge_calls,
            "Repeated startup recovery duplicated feedback or sent to customers")
    restarted.assert_clean()


def check_workbench_reject(harness):
    for status in ("pending_review", "suggested"):
        draft = "Synthetic rejected draft must never become the final reply"
        record_id = harness.create_record(status=status, content=draft,
                                          context=harness.context(final_content=draft))
        result = harness.ns["reject_reply_record"](
            record_id, reason="Synthetic operator rejection", reason_tags=["synthetic-reason"],
        )
        require(result.get("ok") is True, "Reviewable draft rejection failed")
        row = harness.record(record_id)
        require(row["status"] == "skipped" and row["reply_content"] == draft,
                "Rejection erased the audit draft or failed to skip it")
        rejected = require_one(harness.payloads(record_id, "decision"), "Rejection feedback missing")
        require(rejected["adoption"] == "rejected" and rejected["send_status"] == "not_sent",
                "Rejection feedback falsely represented an accepted/send decision")
        require(rejected["final_content"] == "" and rejected["outbound_message_ids"] == [],
                "Rejected AI text leaked into the final reply/outbound IDs")
        require(rejected["source_message_ids"] == ["synthetic-inbound"] and rejected["trace_id"] == "synthetic-trace",
                "Rejection lost the original suggestion provenance")
        audit = harness.one("SELECT * FROM reply_review_events WHERE reply_record_id=?", (record_id,))
        require(audit is not None and audit["action"] == "rejected" and audit["draft_reply_content"] == draft,
                "Rejection audit lost the original draft")
        require(audit["final_reply_content"] is None, "Rejection audit falsely recorded a final sent reply")
        count = len(harness.payloads())
        again = harness.ns["reject_reply_record"](record_id)
        require(again.get("ok") is False and len(harness.payloads()) == count, "Duplicate rejection created another feedback decision")
    require(not harness.channel_calls and not harness.knowledge_calls, "Rejection unexpectedly sent or taught the AI draft")
    harness.assert_clean()


def check_workbench_auto(harness, schema):
    # Extract the actual process_task, but replace generation/context/channel dependencies
    # with synthetic values. No full-app import, Runtime request, sleep, or private config.
    harness.ns.update({
        "strip_consultation_opening_lines": lambda value: value,
        "build_ai_context": lambda *args: {"current_message": {"content": "Synthetic inbound"}, "prompt_context": ""},
        "ai_takeover_simulation_enabled": lambda conversation: False,
        "manual_reply_covers_task": lambda *args: False,
        "private_pick_bridge": lambda: None,
        "is_confirm_ack_text": lambda value: False,
        "in_scope": lambda conversation: True,
        "resolve_control_state_action": lambda meta: None,
        "apply_holiday_reply_strategy": lambda value: value,
        "is_paused": lambda conversation: False,
        "pause_applies_to_event": lambda value: False,
        "on_rate_limit": lambda conversation: False,
        "mark_need_replied": lambda *args: harness.side_effects.append("mark-need-replied"),
        "time": types.SimpleNamespace(time=lambda: harness.clock, sleep=lambda seconds: require(seconds == 0, "Unexpected auto-send delay")),
    })
    for name in ("is_customer_image_message", "recognize_task_images", "process_simulation_task",
                 "process_simulated_takeover_task", "notify_feishu_handoff", "pause_conversation"):
        harness.ns[name] = harness.forbidden_effect(name)
    task = {"conversation_id": CONVERSATION, "sender": "synthetic-customer",
            "contents": ["Synthetic auto-send question"], "message_ids": ["synthetic-inbound"], "events": []}
    reply = "Synthetic auto-generated reply"
    harness.ns["generate_reply"] = lambda *args, **kwargs: (
        "ai_runtime", reply, {"provider": "local_runtime", "auto_send": True, "trace_id": "synthetic-auto-trace",
                              "runtime_feedback_context": harness.context(trace_id="synthetic-auto-trace")},
    )
    seen_operations = set()

    def run_task():
        previous = harness.one("SELECT COALESCE(MAX(id),0) FROM reply_records")[0]
        before = len(harness.channel_calls)
        harness.ns["process_task"](deepcopy(task))
        rows = harness.rows("SELECT id FROM reply_records WHERE id>? ORDER BY id", (previous,))
        require(len(rows) == 1, "Auto-send must use one durable task record")
        record_id = rows[0][0]
        require(len(harness.channel_calls) == before + 1, "Auto-send repeated or skipped a fake channel call")
        context = json.loads(harness.record(record_id)["runtime_feedback_context"])
        require(context.get("adoption") == "auto_send" and context.get("operation_id") not in seen_operations,
                "Auto-send lost its adoption or reused another attempt's identity")
        seen_operations.add(context["operation_id"])
        decision = require_one(harness.payloads(record_id, "decision"), "Auto-send decision missing")
        require(decision["operation_id"] == context["operation_id"] and decision["send_status"] == "sending"
                and decision["adoption"] == "auto_send", "Auto-send decision was not durably associated with its attempt")
        return record_id

    record_id = run_task()
    sent = require_one(harness.payloads(record_id, "send_result"), "Auto-send accepted result missing")
    require(harness.record(record_id)["status"] == "sent" and sent["send_status"] == "api_accepted"
            and sent["adoption"] == "auto_send" and sent["final_content"] == reply,
            "Successful auto-send feedback is incorrect")
    require(sent["source_message_ids"] == ["synthetic-inbound"] and sent["trace_id"] == "synthetic-auto-trace",
            "Auto-send feedback lost generation provenance")
    require(harness.echo(sent["outbound_message_ids"][0], reply) == record_id, "Auto-send echo failed ID association")
    echo = require_one(harness.payloads(record_id, "channel_echo"), "Auto-send echo confirmation missing")
    require(echo["operation_id"] == sent["operation_id"] and echo["send_status"] == "echo_confirmed",
            "Auto-send echo crossed operations")

    for name in ("mark_replied", "mark_need_replied", "update_reply_record_status"):
        original = harness.ns[name]

        def fail_post_send(*args, **kwargs):
            if name == "update_reply_record_status" and (args[1] if len(args) > 1 else kwargs.get("status")) == "sending":
                return original(*args, **kwargs)
            raise RuntimeError("synthetic auto-send post-send bookkeeping failure")

        harness.ns[name] = fail_post_send
        try:
            interrupted = run_task()
        finally:
            harness.ns[name] = original
        require(harness.record(interrupted)["status"] == "sending", "Auto-send post-send error incorrectly marked a completed send failed")
        require(not harness.payloads(interrupted, "send_result"), "Auto-send bookkeeping error fabricated a failed channel result")
        require(any(event == "reply_post_send_error" and details.get("reply_record_id") == interrupted
                    for event, details in harness.logs), "Auto-send post-send failure was not reported")
        restarted = harness.restart(schema)
        restarted.ns["recover_interrupted_reply_feedback"]()
        require(restarted.record(interrupted)["status"] == "unknown" and not restarted.channel_calls,
                "Interrupted auto-send recovery repeated the customer send")

    for error, expected in ((RuntimeError("synthetic auto channel timeout"), "unknown"),
                            (SendRejectedError("synthetic auto channel rejection"), "failed")):
        harness.text_results.append(error)
        failed = run_task()
        outcome = require_one(harness.payloads(failed, "send_result"), "Actual failed auto-send outcome missing")
        require(outcome["send_status"] == expected and outcome["adoption"] == "auto_send",
                "Auto-send suppressed or misclassified an actual channel failure")
    require(not harness.knowledge_calls, "Auto-send invoked human knowledge feedback")
    harness.assert_clean()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name, default in USER_CONFIG.items():
        parser.add_argument("--" + name.replace("_", "-"), default=default,
                            type=float if name == "timeout" else str)
    args = parser.parse_args()
    require(args.timeout > 0, "--timeout must be positive")
    require(args.scope in {"all", "module", "workbench"}, "--scope must be all, module or workbench")
    module_source = Path(args.module).resolve().read_text(encoding="utf-8-sig")
    schema = Path(args.schema).resolve().read_text(encoding="utf-8-sig")
    source = Path(args.source).resolve().read_text(encoding="utf-8-sig") if args.scope != "module" else ""
    guard = OfflineNetworkGuard()
    completed, failures = 0, []
    module_checks = (
        ("schema", "module/application SQLite schema, indexes and singleton identity agree", check_schema),
        ("endpoint", "endpoint strips sensitive query/fragment and rejects unsafe URLs", check_endpoint),
        ("transaction", "business fact, outbox and source identity share commit/rollback", check_transaction),
        ("identity", "persistent source identity and stable feedback survive module/database reopen", lambda h: check_restart_identity(h, schema)),
        ("duplicate", "duplicate enqueue is idempotent and does not consume a sequence", check_duplicate_sequence),
        ("operations", "two send attempts retain isolated operation IDs and stable sequence", lambda h: check_operation_isolation(h, schema)),
        ("ack", "Worker loopback HTTP matching ACK and delivered-row skip", lambda h: check_worker_ack(h, guard, args.timeout)),
        ("retry", "Worker durable backoff, repeated failure and restart recovery", lambda h: check_worker_retry_restart(h, schema, guard, args.timeout)),
        ("wrong-ack", "Worker rejects wrong/missing/false/malformed ACKs and redirects", lambda h: check_worker_wrong_ack(h, guard, args.timeout)),
        ("replay", "duplicate feedback delivery never repeats a customer send", lambda h: check_duplicate_delivery(h, schema, guard, args.timeout)),
    )
    workbench_checks = (
        ("wb-approval", "approval unchanged/edited/explicit source, operation and duplicate-send guards", check_workbench_approval),
        ("wb-manual", "pure manual, related text/images, image-only payload and complete echo", check_workbench_manual),
        ("wb-association", "wrong conversation/account/binding/trace/source rejected before sends", check_workbench_wrong_association),
        ("wb-rollback", "approval/manual initial transaction failure rolls back without channel sends", check_workbench_rollback),
        ("wb-partial", "accepted text plus failed image stays partial and is not echo-confirmed", check_workbench_partial),
        ("wb-attempts", "two related manual attempts keep operations, outbound IDs and echo evidence isolated", check_workbench_attempts),
        ("wb-failure", "channel timeout/rejection classifications for approval and manual sends", check_workbench_send_failure),
        ("wb-matching", "ID-first, normalized unique content, two-way ambiguity and cross-chat echo guards", check_workbench_echo_matching),
        ("wb-early-echo", "early echo/no send-result ID retains outbound ID and operation association", check_workbench_early_echo),
        ("wb-manual-early", "manual early echo/no send-result ID retains its association", check_workbench_manual_early_echo),
        ("wb-post-send", "approval post-send bookkeeping/knowledge failures never mark failed or resend", lambda h: check_workbench_post_send(h, schema)),
        ("wb-manual-post", "completed manual text/image bookkeeping/knowledge failures stay successful", lambda h: check_workbench_manual_post_send(h, schema)),
        ("wb-recovery", "restart recovers interrupted sends to unknown without resending", lambda h: check_workbench_recovery(h, schema)),
        ("wb-reject", "rejection keeps its audit draft but never reports it as final sent text", check_workbench_reject),
        ("wb-auto", "automatic send/echo, post-send protection and actual failure outcomes", lambda h: check_workbench_auto(h, schema)),
    )
    checks = (() if args.scope == "workbench" else module_checks) + (() if args.scope == "module" else workbench_checks)
    selected = {name.strip() for name in args.cases.split(",") if name.strip()}
    require(not selected - {item[0] for item in checks}, "--cases contains a name outside the selected scope")
    if selected:
        checks = tuple(item for item in checks if item[0] in selected)
    with tempfile.TemporaryDirectory(prefix="scrm-feedback-verify-", dir=args.temp_dir) as directory, guard.active():
        root = Path(directory)
        for name, label, run in checks:
            try:
                harness = (WorkbenchHarness(root / name, module_source, schema, source) if name.startswith("wb-")
                           else Harness(root / name, module_source, schema))
                run(harness)
                require(not harness.effects, "Unexpected customer/business effect in " + name)
            except Exception as exc:
                failures.append(name)
                print("FAIL " + name + " " + type(exc).__name__ + ": " + str(exc))
            else:
                print("PASS " + name + " " + label)
                completed += 1
    print(f"Completed {completed}/{len(checks)} targeted offline checks; temporary databases removed; no app import/startup, private config, remote requests or real customer sends.")
    require(not failures, "Failed cases: " + ", ".join(failures))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("FAIL " + type(exc).__name__ + ": " + str(exc))
        raise SystemExit(1)
