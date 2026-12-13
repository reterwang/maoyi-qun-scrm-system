"""Account-scoped, durable private-chat demand and approval workflow.

This module never sends messages. Callers perform policy and fact checks immediately
before transport, using the returned frozen decision and fenced lease token.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import re
import sqlite3
import time
from typing import Any, Callable
import uuid


class PickWorkflowError(ValueError):
    """A stable error code suitable for an API response."""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


class PickWorkflowStore:
    """Own the local demand, review and outbox transactions for one database."""

    def __init__(self, connect: Callable[[], sqlite3.Connection], clock: Callable[[], float] = time.time):
        self.connect = connect
        self.clock = clock

    @contextmanager
    def _db(self):
        conn = self.connect()
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _scope(account_id: str, binding_id: str) -> tuple[str, str]:
        if not isinstance(account_id, str) or not isinstance(binding_id, str) or not account_id.strip() or not binding_id.strip():
            raise PickWorkflowError("scope_required")
        return account_id.strip(), binding_id.strip()

    @staticmethod
    def _decode(row) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        for field in ("requirements", "decision", "payload"):
            key = field + "_json"
            if key in result:
                result[field] = json.loads(result.pop(key))
        return result

    def initialize(self) -> None:
        """Add independent tables; existing SCRM tables and rows remain untouched."""
        with self._db() as conn:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS pick_workflow_sessions (
                session_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, binding_id TEXT NOT NULL,
                customer_ref TEXT NOT NULL, conversation_id TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 0, requirements_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'active', last_action TEXT NOT NULL DEFAULT 'wait',
                created_at REAL NOT NULL, updated_at REAL NOT NULL,
                UNIQUE(account_id,binding_id,customer_ref));
            CREATE TABLE IF NOT EXISTS pick_workflow_events (
                session_id TEXT NOT NULL, event_id TEXT NOT NULL, message_hash TEXT NOT NULL,
                revision INTEGER NOT NULL, occurred_at REAL NOT NULL, PRIMARY KEY(session_id,event_id));
            CREATE TABLE IF NOT EXISTS pick_workflow_tasks (
                task_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, account_id TEXT NOT NULL,
                binding_id TEXT NOT NULL, customer_ref TEXT NOT NULL, conversation_id TEXT NOT NULL,
                decision_id TEXT NOT NULL, demand_revision INTEGER NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                decision_json TEXT NOT NULL, mode TEXT NOT NULL, delivery_mode TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', lease_token TEXT, lease_owner TEXT,
                lease_until REAL, sent_at REAL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                send_attempts INTEGER NOT NULL DEFAULT 0, next_retry_at REAL NOT NULL DEFAULT 0,
                retry_reason TEXT NOT NULL DEFAULT '', resume_status TEXT NOT NULL DEFAULT 'pending',
                last_outcome TEXT NOT NULL DEFAULT '',
                UNIQUE(account_id,binding_id,decision_id));
            CREATE INDEX IF NOT EXISTS idx_pick_workflow_tasks_scope
                ON pick_workflow_tasks(account_id,binding_id,status,created_at);
            CREATE TABLE IF NOT EXISTS pick_workflow_outbox (
                outbox_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, binding_id TEXT NOT NULL,
                task_id TEXT, kind TEXT NOT NULL, event_id TEXT NOT NULL, payload_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt REAL NOT NULL DEFAULT 0, lease_token TEXT, lease_until REAL,
                last_error TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL,
                UNIQUE(account_id,binding_id,kind,event_id));
            CREATE INDEX IF NOT EXISTS idx_pick_workflow_outbox_due
                ON pick_workflow_outbox(account_id,binding_id,status,next_attempt);
            """)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(pick_workflow_sessions)")}
            if "last_action" not in columns:
                conn.execute("ALTER TABLE pick_workflow_sessions ADD COLUMN last_action TEXT NOT NULL DEFAULT 'wait'")
            task_columns = {row[1] for row in conn.execute("PRAGMA table_info(pick_workflow_tasks)")}
            for column, definition in (
                ("send_attempts", "INTEGER NOT NULL DEFAULT 0"), ("next_retry_at", "REAL NOT NULL DEFAULT 0"),
                ("retry_reason", "TEXT NOT NULL DEFAULT ''"), ("resume_status", "TEXT NOT NULL DEFAULT 'pending'"),
                ("last_outcome", "TEXT NOT NULL DEFAULT ''"),
            ):
                if column not in task_columns:
                    conn.execute("ALTER TABLE pick_workflow_tasks ADD COLUMN " + column + " " + definition)

    def _session(self, conn, customer_ref: str, account_id: str, binding_id: str):
        return conn.execute("SELECT * FROM pick_workflow_sessions WHERE account_id=? AND binding_id=? AND customer_ref=?",
                            (*self._scope(account_id, binding_id), customer_ref)).fetchone()

    def ensure_session(self, *, account_id: str, binding_id: str, customer_ref: str, conversation_id: str) -> dict:
        """Create a private-only session or return its existing immutable route."""
        scope = self._scope(account_id, binding_id)
        if not isinstance(customer_ref, str) or not customer_ref.strip():
            raise PickWorkflowError("customer_required")
        if not isinstance(conversation_id, str) or not conversation_id.startswith("S:") or not conversation_id[2:].strip():
            raise PickWorkflowError("private_chat_required")
        with self._db() as conn:
            row = self._session(conn, customer_ref, *scope)
            if row and row["conversation_id"] != conversation_id:
                raise PickWorkflowError("private_route_changed")
            if not row:
                now = self.clock()
                conn.execute("INSERT INTO pick_workflow_sessions(session_id,account_id,binding_id,customer_ref,conversation_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                             (uuid.uuid4().hex, *scope, customer_ref, conversation_id, now, now))
                row = self._session(conn, customer_ref, *scope)
            return self._decode(row)

    def get_session(self, *, account_id: str, binding_id: str, customer_ref: str) -> dict | None:
        with self._db() as conn:
            return self._decode(self._session(conn, customer_ref, account_id, binding_id))

    def list_sessions(self, *, account_id: str, binding_id: str,
                      conversation_id: str | None = None, limit: int = 100) -> list[dict]:
        query = "SELECT * FROM pick_workflow_sessions WHERE account_id=? AND binding_id=?"
        params = list(self._scope(account_id, binding_id))
        if conversation_id is not None:
            query += " AND conversation_id=?"
            params.append(conversation_id)
        params.append(max(1, min(500, int(limit))))
        with self._db() as conn:
            return [self._decode(row) for row in conn.execute(query + " ORDER BY updated_at DESC LIMIT ?", params)]

    def update_session_action(self, *, account_id: str, binding_id: str, customer_ref: str,
                              revision: int, action: str, demand: dict) -> dict:
        """Apply only the current remote response, without advancing message revision."""
        if action not in {"clarify", "recommend", "wait", "handoff", "close"} or not isinstance(demand, dict):
            raise PickWorkflowError("session_action_invalid")
        with self._db() as conn:
            row = self._session(conn, customer_ref, account_id, binding_id)
            if row is None:
                raise PickWorkflowError("session_not_found")
            if row["revision"] != revision:
                raise PickWorkflowError("demand_revision_changed")
            status = {"handoff": "paused", "close": "closed"}.get(action, "active")
            conn.execute("UPDATE pick_workflow_sessions SET requirements_json=?,last_action=?,status=?,updated_at=? WHERE session_id=?",
                         (_json(demand), action, status, self.clock(), row["session_id"]))
            if status != "active":
                conn.execute("UPDATE pick_workflow_tasks SET status='stale',version=version+1,updated_at=? WHERE session_id=? AND status IN ('pending','approved')",
                             (self.clock(), row["session_id"]))
            return self._decode(self._session(conn, customer_ref, account_id, binding_id))

    def observe_message(self, *, account_id: str, binding_id: str, customer_ref: str,
                        event_id: str, message_hash: str, requirements: dict | None = None,
                        expected_revision: int | None = None) -> dict:
        """Deduplicate a message and invalidate queued approvals before replanning.

        Raw message text is deliberately not accepted. Requirements, when supplied,
        replace the previous structured snapshot; a None value preserves it.
        """
        if not event_id or len(event_id) > 256:
            raise PickWorkflowError("event_id_invalid")
        if not isinstance(message_hash, str) or len(message_hash) != 64 or any(ch not in "0123456789abcdef" for ch in message_hash):
            raise PickWorkflowError("message_hash_invalid")
        if requirements is not None and not isinstance(requirements, dict):
            raise PickWorkflowError("requirements_invalid")
        with self._db() as conn:
            row = self._session(conn, customer_ref, account_id, binding_id)
            if not row:
                raise PickWorkflowError("session_not_found")
            event = conn.execute("SELECT * FROM pick_workflow_events WHERE session_id=? AND event_id=?", (row["session_id"], event_id)).fetchone()
            if event:
                if event["message_hash"] != message_hash:
                    raise PickWorkflowError("event_id_conflict")
                return {"session": self._decode(row), "duplicate": True, "event_revision": event["revision"]}
            if expected_revision is not None and row["revision"] != expected_revision:
                raise PickWorkflowError("demand_revision_changed")
            revision, now = row["revision"] + 1, self.clock()
            conn.execute("INSERT INTO pick_workflow_events VALUES(?,?,?,?,?)", (row["session_id"], event_id, message_hash, revision, now))
            conn.execute("UPDATE pick_workflow_sessions SET revision=?,requirements_json=?,updated_at=? WHERE session_id=?",
                         (revision, _json(requirements) if requirements is not None else row["requirements_json"], now, row["session_id"]))
            conn.execute("UPDATE pick_workflow_tasks SET status='stale',version=version+1,updated_at=? WHERE session_id=? AND status IN ('pending','approved')",
                         (now, row["session_id"]))
            conn.execute("UPDATE pick_workflow_outbox SET status='cancelled',updated_at=? WHERE kind='notification' AND status='pending' AND task_id IN (SELECT task_id FROM pick_workflow_tasks WHERE session_id=? AND status='stale')",
                         (now, row["session_id"]))
            return {"session": self._decode(self._session(conn, customer_ref, account_id, binding_id)), "duplicate": False, "event_revision": revision}

    def _task(self, conn, task_id: str, account_id: str, binding_id: str):
        row = conn.execute("SELECT * FROM pick_workflow_tasks WHERE task_id=? AND account_id=? AND binding_id=?",
                           (task_id, *self._scope(account_id, binding_id))).fetchone()
        if row is None:
            raise PickWorkflowError("task_not_found")
        return row

    def get_task(self, task_id: str, *, account_id: str, binding_id: str) -> dict:
        with self._db() as conn:
            return self._decode(self._task(conn, task_id, account_id, binding_id))

    def list_tasks(self, *, account_id: str, binding_id: str, customer_ref: str | None = None,
                   status: str | None = None, limit: int = 100) -> list[dict]:
        query = "SELECT * FROM pick_workflow_tasks WHERE account_id=? AND binding_id=?"
        params = list(self._scope(account_id, binding_id))
        for column, value in (("customer_ref", customer_ref), ("status", status)):
            if value is not None:
                query += " AND " + column + "=?"
                params.append(value)
        params.append(max(1, min(500, int(limit))))
        with self._db() as conn:
            return [self._decode(row) for row in conn.execute(query + " ORDER BY created_at DESC,task_id LIMIT ?", params)]

    def create_task(self, *, account_id: str, binding_id: str, customer_ref: str, decision_id: str,
                    demand_revision: int, decision: dict, delivery_mode: str = "manual",
                    mode: str = "agent_live", notification: dict | None = None) -> dict:
        """Freeze one decision; creation never records exposure or approves a send."""
        if mode not in {"agent_shadow", "agent_live"} or delivery_mode not in {"manual", "auto"}:
            raise PickWorkflowError("mode_invalid")
        if not decision_id or not isinstance(decision, dict):
            raise PickWorkflowError("decision_invalid")
        scope, frozen = self._scope(account_id, binding_id), _json(decision)
        with self._db() as conn:
            row = self._session(conn, customer_ref, *scope)
            if not row:
                raise PickWorkflowError("session_not_found")
            old = conn.execute("SELECT * FROM pick_workflow_tasks WHERE account_id=? AND binding_id=? AND decision_id=?", (*scope, decision_id)).fetchone()
            if old:
                if old["decision_json"] != frozen or old["session_id"] != row["session_id"] or old["demand_revision"] != demand_revision:
                    raise PickWorkflowError("decision_id_conflict")
                return self._decode(old)
            if row["revision"] != demand_revision or row["status"] != "active":
                raise PickWorkflowError("demand_revision_changed")
            task_id, now = uuid.uuid4().hex, self.clock()
            conn.execute("INSERT INTO pick_workflow_tasks(task_id,session_id,account_id,binding_id,customer_ref,conversation_id,decision_id,demand_revision,decision_json,mode,delivery_mode,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (task_id, row["session_id"], *scope, customer_ref, row["conversation_id"], decision_id, demand_revision, frozen, mode, delivery_mode, now, now))
            if notification is not None and mode == "agent_live":
                self._enqueue(conn, scope, "notification", "pick-notify:" + task_id, notification, task_id)
            return self._decode(self._task(conn, task_id, *scope))

    @staticmethod
    def _current(conn, task) -> bool:
        row = conn.execute("SELECT revision,status,conversation_id FROM pick_workflow_sessions WHERE session_id=?", (task["session_id"],)).fetchone()
        return bool(row and row["revision"] == task["demand_revision"] and row["status"] == "active" and row["conversation_id"] == task["conversation_id"])

    def approve_task(self, task_id: str, *, account_id: str, binding_id: str, expected_version: int, expected_revision: int) -> dict:
        return self._review(task_id, account_id, binding_id, expected_version, expected_revision, "approved")

    def reject_task(self, task_id: str, *, account_id: str, binding_id: str, expected_version: int, expected_revision: int) -> dict:
        return self._review(task_id, account_id, binding_id, expected_version, expected_revision, "rejected")

    def _review(self, task_id, account_id, binding_id, version, revision, target):
        with self._db() as conn:
            task = self._task(conn, task_id, account_id, binding_id)
            if target == "approved" and task["mode"] != "agent_live":
                raise PickWorkflowError("shadow_send_forbidden")
            if revision != task["demand_revision"] or not self._current(conn, task):
                raise PickWorkflowError("demand_revision_changed")
            if task["status"] == target and task["version"] in {version, version + 1}:
                return {**self._decode(task), "idempotent": True}
            if task["version"] != version:
                raise PickWorkflowError("task_version_changed")
            if task["status"] != "pending" and not (target == "rejected" and task["status"] == "approved"):
                raise PickWorkflowError("task_not_pending")
            conn.execute("UPDATE pick_workflow_tasks SET status=?,version=version+1,updated_at=? WHERE task_id=?", (target, self.clock(), task_id))
            if target == "rejected":
                conn.execute("UPDATE pick_workflow_outbox SET status='cancelled' WHERE task_id=? AND kind='notification' AND status='pending'", (task_id,))
            return self._decode(self._task(conn, task_id, account_id, binding_id))

    def claim_task(self, task_id: str, *, account_id: str, binding_id: str, worker_id: str,
                   lease_seconds: int = 60, allow_auto: bool = False) -> dict:
        """Atomically claim approved work. Auto cannot release manual backlog."""
        with self._db() as conn:
            task = self._task(conn, task_id, account_id, binding_id)
            if task["mode"] != "agent_live":
                raise PickWorkflowError("shadow_send_forbidden")
            if not self._current(conn, task):
                raise PickWorkflowError("demand_revision_changed")
            eligible = task["status"] == "approved" or (allow_auto and task["delivery_mode"] == "auto" and task["status"] == "pending")
            if not eligible:
                raise PickWorkflowError("task_not_approved")
            if task["send_attempts"] >= 5:
                raise PickWorkflowError("send_attempt_limit")
            if task["next_retry_at"] > self.clock():
                raise PickWorkflowError("send_retry_not_due")
            busy = conn.execute("SELECT 1 FROM pick_workflow_tasks WHERE account_id=? AND binding_id=? AND status='sending' AND lease_until>? AND task_id<>? LIMIT 1",
                                (account_id, binding_id, self.clock(), task_id)).fetchone()
            if busy:
                raise PickWorkflowError("account_send_busy")
            token, now = uuid.uuid4().hex, self.clock()
            conn.execute("UPDATE pick_workflow_tasks SET status='sending',version=version+1,lease_token=?,lease_owner=?,lease_until=?,updated_at=?,send_attempts=send_attempts+1,resume_status=?,last_outcome='' WHERE task_id=?",
                         (token, worker_id, now + max(5, min(600, lease_seconds)), now, task["status"], task_id))
            return self._decode(self._task(conn, task_id, account_id, binding_id))

    def validate_claim(self, task_id: str, *, account_id: str, binding_id: str, lease_token: str) -> dict:
        """Recheck demand and lease immediately before each transport side effect."""
        with self._db() as conn:
            task = self._task(conn, task_id, account_id, binding_id)
            if task["status"] != "sending" or task["lease_token"] != lease_token or task["lease_until"] <= self.clock():
                raise PickWorkflowError("lease_lost")
            if not self._current(conn, task):
                raise PickWorkflowError("demand_revision_changed")
            return self._decode(task)

    def finish_task(self, task_id: str, *, account_id: str, binding_id: str, lease_token: str,
                    outcome: str, feedback: dict | None = None, enqueue_feedback: bool = True, reason: str = "") -> dict:
        """Persist actual transport outcome; only sent creates exposure feedback."""
        if outcome not in {"sent", "unknown", "stale", "deferred"}:
            raise PickWorkflowError("outcome_invalid")
        with self._db() as conn:
            task = self._task(conn, task_id, account_id, binding_id)
            if (task["status"] == outcome or task["last_outcome"] == outcome) and task["lease_token"] == lease_token:
                return {**self._decode(task), "idempotent": True}
            if task["status"] != "sending" or task["lease_token"] != lease_token:
                raise PickWorkflowError("lease_lost")
            now = self.clock()
            status = (task["resume_status"] if task["send_attempts"] < 5 else "failed") if outcome == "deferred" else outcome
            next_retry_at = now + min(900, 30 * 2 ** (task["send_attempts"] - 1)) if outcome == "deferred" and status != "failed" else 0
            safe_reason = str(reason)[:80] if re.fullmatch(r"[a-z0-9_]{0,80}", str(reason)) else "send_deferred"
            conn.execute("UPDATE pick_workflow_tasks SET status=?,version=version+1,sent_at=?,lease_until=NULL,updated_at=?,next_retry_at=?,retry_reason=?,last_outcome=? WHERE task_id=?",
                         (status, now if outcome == "sent" else None, now, next_retry_at, safe_reason, outcome, task_id))
            if outcome == "sent" and enqueue_feedback:
                payload = {**(feedback or {}), "decision_id": task["decision_id"], "event_type": "sent", "occurred_at": now}
                self._enqueue(conn, self._scope(account_id, binding_id), "feedback", "pick-sent:" + task_id, payload, task_id)
            return self._decode(self._task(conn, task_id, account_id, binding_id))

    def mark_ownership_transferred(self, task_id: str, *, account_id: str, binding_id: str,
                                   expected_version: int) -> dict:
        """Keep a blocked decision stale while allowing a fresh reselect cycle."""
        with self._db() as conn:
            task = self._task(conn, task_id, account_id, binding_id)
            if task["status"] != "stale" or task["retry_reason"] != "ownership_conflict":
                raise PickWorkflowError("ownership_transfer_not_allowed")
            if task["version"] != expected_version:
                raise PickWorkflowError("task_version_changed")
            conn.execute(
                "UPDATE pick_workflow_tasks SET version=version+1,retry_reason='ownership_transferred',updated_at=? WHERE task_id=?",
                (self.clock(), task_id),
            )
            return self._decode(self._task(conn, task_id, account_id, binding_id))

    def recover_expired(self, *, account_id: str, binding_id: str) -> int:
        """Expired transport leases are uncertain and must never be blindly replayed."""
        with self._db() as conn:
            return conn.execute("UPDATE pick_workflow_tasks SET status='unknown',version=version+1,updated_at=? WHERE account_id=? AND binding_id=? AND status='sending' AND lease_until<=?",
                                (self.clock(), *self._scope(account_id, binding_id), self.clock())).rowcount

    def _enqueue(self, conn, scope, kind, event_id, payload, task_id):
        if kind not in {"notification", "feedback"} or not event_id or not isinstance(payload, dict):
            raise PickWorkflowError("outbox_invalid")
        if task_id:
            task = self._task(conn, task_id, *scope)
            if task["mode"] != "agent_live":
                raise PickWorkflowError("shadow_delivery_forbidden")
        body, now = _json(payload), self.clock()
        existing = conn.execute("SELECT * FROM pick_workflow_outbox WHERE account_id=? AND binding_id=? AND kind=? AND event_id=?", (*scope, kind, event_id)).fetchone()
        if existing:
            if existing["payload_json"] != body or existing["task_id"] != task_id:
                raise PickWorkflowError("outbox_event_conflict")
            return self._decode(existing)
        outbox_id = uuid.uuid4().hex
        conn.execute("INSERT INTO pick_workflow_outbox(outbox_id,account_id,binding_id,task_id,kind,event_id,payload_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                     (outbox_id, *scope, task_id, kind, event_id, body, now, now))
        return self._decode(conn.execute("SELECT * FROM pick_workflow_outbox WHERE outbox_id=?", (outbox_id,)).fetchone())

    def enqueue_outbox(self, *, account_id: str, binding_id: str, kind: str, event_id: str,
                       payload: dict, task_id: str | None = None) -> dict:
        with self._db() as conn:
            return self._enqueue(conn, self._scope(account_id, binding_id), kind, event_id, payload, task_id)

    def claim_outbox(self, *, account_id: str, binding_id: str, kind: str, lease_seconds: int = 60) -> dict | None:
        """Retry idempotent consumers using the unchanged event_id, never a new ID."""
        scope, now = self._scope(account_id, binding_id), self.clock()
        with self._db() as conn:
            # Stale notifications are cancelled even after a process crash.
            conn.execute("UPDATE pick_workflow_outbox SET status='cancelled' WHERE account_id=? AND binding_id=? AND kind='notification' AND status IN ('pending','sending') AND task_id IN (SELECT task_id FROM pick_workflow_tasks WHERE status IN ('stale','rejected','sent'))", scope)
            row = conn.execute("SELECT * FROM pick_workflow_outbox WHERE account_id=? AND binding_id=? AND kind=? AND attempts<5 AND ((status='pending' AND next_attempt<=?) OR (status='sending' AND lease_until<=?)) ORDER BY created_at,outbox_id LIMIT 1",
                               (*scope, kind, now, now)).fetchone()
            if not row:
                return None
            conn.execute("UPDATE pick_workflow_outbox SET status='sending',attempts=attempts+1,lease_token=?,lease_until=?,updated_at=? WHERE outbox_id=?",
                         (uuid.uuid4().hex, now + max(5, min(600, lease_seconds)), now, row["outbox_id"]))
            return self._decode(conn.execute("SELECT * FROM pick_workflow_outbox WHERE outbox_id=?", (row["outbox_id"],)).fetchone())

    def finish_outbox(self, outbox_id: str, *, account_id: str, binding_id: str, lease_token: str, success: bool) -> dict:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM pick_workflow_outbox WHERE outbox_id=? AND account_id=? AND binding_id=?",
                               (outbox_id, *self._scope(account_id, binding_id))).fetchone()
            if not row or row["status"] != "sending" or row["lease_token"] != lease_token:
                raise PickWorkflowError("lease_lost")
            status = "sent" if success else ("failed" if row["attempts"] >= 5 else "pending")
            now = self.clock()
            conn.execute("UPDATE pick_workflow_outbox SET status=?,lease_until=NULL,next_attempt=?,last_error=?,updated_at=? WHERE outbox_id=?",
                         (status, now + min(300, 10 * 2 ** row["attempts"]), "" if success else "delivery_failed", now, outbox_id))
            return self._decode(conn.execute("SELECT * FROM pick_workflow_outbox WHERE outbox_id=?", (outbox_id,)).fetchone())
