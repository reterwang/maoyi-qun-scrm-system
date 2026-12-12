"""Durable Runtime feedback delivery. This queue never sends customer messages."""

import json
import time
import urllib.error
import urllib.request
import uuid
from contextlib import closing
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runtime_feedback_identity (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    source_instance_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runtime_reply_feedback_outbox (
    feedback_id TEXT PRIMARY KEY,
    reply_record_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    target_url TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    delivered_at REAL,
    UNIQUE(reply_record_id, sequence)
);
CREATE INDEX IF NOT EXISTS idx_runtime_feedback_due
    ON runtime_reply_feedback_outbox(status, next_attempt_at);
"""


def feedback_endpoint(chat_url):
    parsed = urlsplit(str(chat_url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("invalid_runtime_target")
    path = parsed.path.rstrip("/")
    for suffix in ("/api/chat", "/api/reply-feedback"):
        if path.endswith(suffix):
            path = path[:-len(suffix)]
            break
    return urlunsplit((parsed.scheme, parsed.netloc, path + "/api/reply-feedback", "", ""))


def enqueue_feedback(conn, context, *, reply_record_id, event_type, adoption="pending",
                     send_status="not_sent", final_content="", source_message_ids=(),
                     outbound_message_ids=(), operation_id="", suggestion_revision="",
                     attachments=(), error_code="", occurred_at=None):
    """Called inside the transaction that records the corresponding business fact."""
    if not context or not context.get("target_url"):
        return None
    conn.execute("INSERT OR IGNORE INTO runtime_feedback_identity VALUES (1, ?)", (str(uuid.uuid4()),))
    source_id = conn.execute("SELECT source_instance_id FROM runtime_feedback_identity WHERE id=1").fetchone()[0]
    record_id = str(context.get("feedback_record_id") or reply_record_id)
    operation_id = str(operation_id or context.get("operation_id") or record_id)
    message_ids = list(dict.fromkeys(str(item)[:256] for item in outbound_message_ids if item))[:100]
    identity = json.dumps([source_id, record_id, operation_id, event_type, send_status, sorted(message_ids)], separators=(",", ":"))
    feedback_id = str(uuid.uuid5(uuid.NAMESPACE_URL, identity))
    if conn.execute("SELECT 1 FROM runtime_reply_feedback_outbox WHERE feedback_id=?", (feedback_id,)).fetchone():
        return feedback_id
    sequence = conn.execute("SELECT COALESCE(MAX(sequence), 0)+1 FROM runtime_reply_feedback_outbox WHERE reply_record_id=?", (record_id,)).fetchone()[0]
    payload = {
        "feedback_id": feedback_id, "source_instance_id": source_id,
        "reply_record_id": record_id, "sequence": sequence, "operation_id": operation_id,
        "trace_id": str(context.get("trace_id") or ""),
        "event_id": str(context.get("event_id") or ""),
        "account_id": str(context.get("account_id") or "anonymous"),
        "binding_id": str(context.get("binding_id") or "public"),
        "conversation_id": str(context["conversation_id"]),
        "conversation_type": context.get("conversation_type") or "real",
        "event_type": event_type, "adoption": adoption, "send_status": send_status,
        "final_content": str(final_content or "")[:12000],
        "source_message_ids": [str(item)[:256] for item in source_message_ids][:100],
        "outbound_message_ids": message_ids,
        "occurred_at": datetime.fromtimestamp(occurred_at or time.time(), timezone.utc).isoformat(),
        "suggestion_revision": str(suggestion_revision or context.get("suggestion_revision") or "")[:100],
        "attachments": [{"name": str(item.get("name") or "").replace("\\", "/").split("/")[-1][:255],
                         "content_type": str(item.get("content_type") or "image/png")[:127]}
                        for item in attachments if isinstance(item, dict)][:20],
        "error_code": str(error_code or "")[:100],
    }
    conn.execute("""INSERT INTO runtime_reply_feedback_outbox
        (feedback_id, reply_record_id, sequence, target_url, payload_json)
        VALUES (?, ?, ?, ?, ?)""", (feedback_id, record_id, sequence,
                                     feedback_endpoint(context["target_url"]),
                                     json.dumps(payload, ensure_ascii=False)))
    return feedback_id


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class RuntimeFeedbackWorker:
    def __init__(self, connect, headers, *, timeout=8, clock=time.time):
        self.connect = connect
        self.headers = headers
        self.timeout = timeout
        self.clock = clock

    def flush_once(self, limit=20):
        with closing(self.connect()) as conn:
            rows = conn.execute("""SELECT feedback_id,target_url,payload_json,attempt_count
                FROM runtime_reply_feedback_outbox
                WHERE status='pending' AND next_attempt_at<=?
                ORDER BY rowid LIMIT ?""", (self.clock(), limit)).fetchall()
        delivered = 0
        for row in rows:
            feedback_id, target, payload_json, attempt_count = row
            error = ""
            permanent = False
            try:
                payload = json.loads(payload_json)
                headers = self.headers(payload)
                request = urllib.request.Request(target, data=payload_json.encode("utf-8"),
                                                 headers=headers, method="POST")
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
                with opener.open(request, timeout=self.timeout) as response:
                    acknowledgement = json.loads(response.read(65536).decode("utf-8"))
                if not isinstance(acknowledgement, dict) or acknowledgement.get("ok") is not True:
                    raise ValueError("invalid_feedback_ack")
                if acknowledgement.get("feedback_id") != feedback_id:
                    raise ValueError("invalid_feedback_ack")
            except urllib.error.HTTPError as exc:
                error = "http_" + str(exc.code)
                # A missing endpoint may be an older Runtime pending upgrade.
                permanent = exc.code in {400, 409, 422}
            except Exception as exc:
                error = "invalid_feedback_ack" if isinstance(exc, (ValueError, json.JSONDecodeError)) else "runtime_unavailable"
            with closing(self.connect()) as conn:
                if error:
                    retry_at = self.clock() + min(1800, 5 * 2 ** min(attempt_count, 9))
                    conn.execute("""UPDATE runtime_reply_feedback_outbox
                        SET attempt_count=attempt_count+1,next_attempt_at=?,last_error=?,status=?
                        WHERE feedback_id=? AND status='pending'""",
                                 (retry_at, error, "blocked" if permanent else "pending", feedback_id))
                else:
                    conn.execute("""UPDATE runtime_reply_feedback_outbox
                        SET status='delivered',delivered_at=?,last_error='',attempt_count=attempt_count+1
                        WHERE feedback_id=? AND status='pending'""", (self.clock(), feedback_id))
                    delivered += 1
                conn.commit()
        return delivered

    def loop(self, stop_event):
        while not stop_event.is_set():
            try:
                self.flush_once()
            except Exception:
                # Local database contention must not terminate delivery permanently.
                pass
            stop_event.wait(5)
