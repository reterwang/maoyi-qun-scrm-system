"""Append-only, self-reported reply feedback, separate from generation traces."""

import hashlib
import json
from collections import defaultdict
from typing import Any

import psycopg
from psycopg.rows import dict_row

from .schemas import ReplyFeedbackEvent


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ai_reply_feedback_events (
    feedback_id VARCHAR(128) PRIMARY KEY,
    source_instance_id VARCHAR(128) NOT NULL,
    reply_record_id VARCHAR(256) NOT NULL,
    scope_key CHAR(64) NOT NULL,
    trace_id VARCHAR(256) NOT NULL DEFAULT '',
    account_id VARCHAR(256) NOT NULL,
    binding_id VARCHAR(256) NOT NULL,
    conversation_id VARCHAR(256) NOT NULL,
    conversation_type VARCHAR(10) NOT NULL CHECK (conversation_type IN ('real','simulation')),
    sequence INTEGER NOT NULL CHECK (sequence >= 1),
    operation_id VARCHAR(256) NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL,
    event_json JSONB NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (scope_key,sequence)
);
CREATE INDEX IF NOT EXISTS idx_ai_reply_feedback_trace
    ON ai_reply_feedback_events(trace_id,occurred_at,sequence) WHERE trace_id <> '';

CREATE OR REPLACE FUNCTION ai_reply_feedback_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'reply feedback events are immutable';
END;
$$;
CREATE OR REPLACE TRIGGER ai_reply_feedback_immutable
    BEFORE UPDATE OR DELETE ON ai_reply_feedback_events
    FOR EACH ROW EXECUTE FUNCTION ai_reply_feedback_immutable();
"""

SCOPE_FIELDS = (
    "source_instance_id", "account_id", "binding_id", "conversation_type", "conversation_id", "reply_record_id",
)


class ReplyFeedbackConflictError(ValueError):
    pass


class ReplyFeedbackNotFoundError(LookupError):
    pass


def _scope(event: dict[str, Any]) -> tuple[str, ...]:
    return tuple(event[field] for field in SCOPE_FIELDS)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _extend_unique(target: list[str], values: list[str]) -> None:
    target.extend(value for value in values if value not in target)


def _attempt(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Fold only one operation; submission is never channel delivery proof."""
    ranks = {"not_sent": 0, "sending": 1, "unknown": 2, "api_accepted": 3,
             "failed": 4, "partial": 5, "simulated": 6, "echo_confirmed": 7}
    status, outbound, echoed = "not_sent", [], []
    for event in events:
        _extend_unique(outbound, event["outbound_message_ids"])
    expected_count = max(len(event["attachments"]) + bool(event["final_content"]) for event in events)
    has_acceptance, has_failure = False, False
    for event in events:
        if event["event_type"] == "channel_echo":
            _extend_unique(echoed, event["outbound_message_ids"])
        candidate = event["send_status"]
        if candidate == "echo_confirmed":
            complete = (len(echoed) >= max(1, expected_count)
                        and set(outbound).issubset(echoed))
            candidate = "echo_confirmed" if complete else "partial"
        # A later lower-evidence callback cannot undo a complete channel echo.
        if status == "echo_confirmed":
            continue
        has_acceptance |= candidate == "api_accepted"
        has_failure |= candidate == "failed"
        if has_failure and (echoed or has_acceptance and outbound):
            candidate = "partial"
        if ranks[candidate] >= ranks[status]:
            status = candidate
    return {
        "operation_id": events[0]["operation_id"], "send_status": status,
        "outbound_message_ids": outbound, "sequence": events[-1]["sequence"],
        "updated_at": max(event["occurred_at"] for event in events),
    }


def _record_summary(events: list[dict[str, Any]], *, include_events: bool) -> dict[str, Any]:
    ordered = sorted(events, key=lambda event: event["sequence"])
    operations: dict[str, list[dict[str, Any]]] = {}
    for event in ordered:
        operations.setdefault(event["operation_id"], []).append(event)
    # Start order, not the last callback: an old attempt may complete after a retry.
    attempts = [_attempt(items) for items in operations.values()]
    sending = [attempt for attempt, items in zip(attempts, operations.values())
               if any(item["event_type"] in {"send_result", "channel_echo"}
                      or item["send_status"] != "not_sent" for item in items)]
    current = (sending or attempts)[-1]
    decisions = [event for event in ordered if event["event_type"] == "decision" and event["adoption"] != "pending"]
    adopted = decisions or [event for event in ordered if event["adoption"] != "pending"]
    adoption = adopted[-1]["adoption"] if adopted else "pending"
    content_events = [event for event in ordered
                      if (event["operation_id"] == current["operation_id"] or event["event_type"] == "decision")
                      and (event["final_content"] or event["attachments"] or event["event_type"] == "decision")]
    content = content_events[-1] if content_events else ordered[-1]
    summary = {
        **{field: ordered[0][field] for field in SCOPE_FIELDS},
        "adoption": adoption, "send_status": current["send_status"],
        "final_content": content["final_content"], "attachments": content["attachments"],
        "outbound_message_ids": current["outbound_message_ids"],
        "operation_id": current["operation_id"], "sequence": ordered[-1]["sequence"],
        "updated_at": max(event["occurred_at"] for event in ordered),
    }
    if include_events:
        summary["events"] = sorted(ordered, key=lambda event: (event["occurred_at"], event["sequence"]))
        summary["attempts"] = attempts
    return summary


def summarize(events: list[dict[str, Any]], *, include_events: bool = False) -> dict[str, Any] | None:
    """Independent scopes never share sequence numbers or operation evidence."""
    if not events:
        return None
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        groups[_scope(event)].append(event)
    # A delayed event on an older record must not select it over a newer record.
    records = sorted(groups.values(), key=lambda items: (min(item["occurred_at"] for item in items), _scope(items[0])))
    summaries = [_record_summary(items, include_events=include_events) for items in records]
    result = dict(summaries[-1])
    if include_events and len(summaries) > 1:
        result["records"] = summaries
        result["events"] = sorted(events, key=lambda item: (item["occurred_at"], _scope(item), item["sequence"]))
    return result


def original_draft(trace: dict[str, Any], nodes: list[dict[str, Any]]) -> str:
    """Read the archived Runtime output only; never an original supplied by a client."""
    response = trace.get("response_json") or {}
    for value in (trace.get("final_answer"), response.get("reply")):
        if isinstance(value, str) and value:
            return value
    for node in reversed(nodes):
        output = node.get("output_json") or {}
        value = output.get("draft_answer")
        if isinstance(value, str) and value:
            return value
    return ""


class ReplyFeedbackService:
    def __init__(self, database_url: str):
        self.database_url = database_url

    @staticmethod
    def initialize(conn) -> None:
        # Owned by TraceService.initialize, in the same transaction and connection.
        conn.execute(SCHEMA_SQL)

    @staticmethod
    def _verify_trace(conn, event: dict[str, Any]) -> None:
        if not event["trace_id"]:
            return
        trace = conn.execute(
            "SELECT trace_id,session_id,request_json FROM ai_traces WHERE trace_id=%s FOR KEY SHARE",
            (event["trace_id"],),
        ).fetchone()
        if trace is None:
            raise ReplyFeedbackNotFoundError("trace not found")
        request = trace["request_json"] or {}
        conversation = request.get("conversation") or {}
        conversation_id = str(conversation.get("conversation_id") or trace.get("session_id") or "")
        simulation = (bool(conversation.get("simulation_mode"))
                      or conversation.get("conversation_type") == "simulation"
                      or conversation_id.startswith(("SIM:", "console-")))
        expected = {
            "account_id": str(conversation.get("account_id") or ""),
            "binding_id": str(conversation.get("binding_id") or ""),
            "conversation_id": conversation_id,
            "conversation_type": "simulation" if simulation else "real",
        }
        if any(event[key] != value for key, value in expected.items()):
            raise ReplyFeedbackConflictError("feedback trace scope mismatch")
        input_event_id = str((request.get("current_message") or {}).get("event_id") or "")
        if event["event_id"] and input_event_id and event["event_id"] != input_event_id:
            raise ReplyFeedbackConflictError("feedback input event mismatch")

    @staticmethod
    def _duplicate(stored: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        if stored["event_json"] != payload:
            raise ReplyFeedbackConflictError("feedback_id already has a different payload")
        return {"ok": True, "feedback_id": payload["feedback_id"], "duplicate": True}

    def record(self, event: ReplyFeedbackEvent | dict[str, Any]) -> dict[str, Any]:
        if isinstance(event, ReplyFeedbackEvent):
            event = event.model_dump()
        payload = ReplyFeedbackEvent.model_validate(event).model_dump(mode="json")
        scope = _scope(payload)
        # Fixed-width uniqueness avoids PostgreSQL btree byte limits for long
        # multi-byte labels; the original labels remain in columns and JSON.
        scope_digest = hashlib.sha256(_json(scope).encode("utf-8")).digest()
        scope_key = scope_digest.hex()
        lock_key = int.from_bytes(scope_digest[:8], "big", signed=True)
        with psycopg.connect(self.database_url, row_factory=dict_row) as conn:
            # Serialize a record without a mutable counter/table. Lower sequences
            # may arrive late; uniqueness, not delivery order, is enforced.
            conn.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (lock_key,))
            stored = conn.execute("SELECT event_json FROM ai_reply_feedback_events WHERE feedback_id=%s",
                                  (payload["feedback_id"],)).fetchone()
            if stored:
                return self._duplicate(stored, payload)
            self._verify_trace(conn, payload)
            siblings = conn.execute(
                "SELECT event_json FROM ai_reply_feedback_events WHERE scope_key=%s ORDER BY sequence", (scope_key,),
            ).fetchall()
            for row in siblings:
                other = row["event_json"]
                if _scope(other) != scope:
                    raise ReplyFeedbackConflictError("feedback scope key collision")
                if other["sequence"] == payload["sequence"]:
                    raise ReplyFeedbackConflictError("feedback sequence already used for this reply record")
                if other["trace_id"] != payload["trace_id"]:
                    raise ReplyFeedbackConflictError("reply record is already associated with another trace")
                if other["event_id"] and payload["event_id"] and other["event_id"] != payload["event_id"]:
                    raise ReplyFeedbackConflictError("reply record is already associated with another input event")
            inserted = conn.execute(
                """INSERT INTO ai_reply_feedback_events (
                    feedback_id,source_instance_id,reply_record_id,trace_id,account_id,binding_id,
                    conversation_id,conversation_type,sequence,operation_id,occurred_at,scope_key,event_json
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                ON CONFLICT DO NOTHING RETURNING feedback_id""",
                tuple(payload[key] for key in (
                    "feedback_id", "source_instance_id", "reply_record_id", "trace_id", "account_id", "binding_id",
                    "conversation_id", "conversation_type", "sequence", "operation_id", "occurred_at",
                )) + (scope_key, _json(payload)),
            ).fetchone()
            if not inserted:
                # A globally reused ID can race from a different scope, which has
                # a different advisory lock. ON CONFLICT waits for its transaction.
                stored = conn.execute("SELECT event_json FROM ai_reply_feedback_events WHERE feedback_id=%s",
                                      (payload["feedback_id"],)).fetchone()
                if stored:
                    return self._duplicate(stored, payload)
                raise ReplyFeedbackConflictError("feedback sequence already used for this reply record")
            conn.commit()
        return {"ok": True, "feedback_id": payload["feedback_id"], "duplicate": False}

    @staticmethod
    def summaries(conn, trace_ids: list[str], *, include_events: bool = False) -> dict[str, Any]:
        if not trace_ids:
            return {}
        rows = conn.execute(
            """SELECT trace_id,event_json FROM ai_reply_feedback_events
               WHERE trace_id=ANY(%s) ORDER BY trace_id,sequence""", (trace_ids,),
        ).fetchall()
        by_trace: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            by_trace[row["trace_id"]].append(row["event_json"])
        return {trace_id: summarize(events, include_events=include_events) for trace_id, events in by_trace.items()}
