"""Binding-scoped ingress and egress routing for Slice C.

The external seam is :class:`BindingRouter`: callers must present a
``BindingContext`` and never provide a fallback client id.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from dataclasses import dataclass

from instance_registry import ErrorCode, InstanceRegistry, RegistryError


class RoutingError(Exception):
    pass


@dataclass(frozen=True)
class BindingContext:
    tenant_id: str
    binding_id: str
    version: int
    client_id: str
    account_id: str


class BindingRouter:
    def __init__(self, registry: InstanceRegistry, transport, secret_resolver, *, clock=time.time):
        self.registry, self.transport, self.secret_resolver, self.clock = registry, transport, secret_resolver, clock
        with self.registry.connect() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS binding_task_payloads(task_id TEXT PRIMARY KEY REFERENCES instance_tasks(task_id), payload_json TEXT NOT NULL)")

    def _binding(self, binding_id):
        binding = self.registry.get_binding(binding_id)
        if not binding:
            raise RoutingError("BINDING_CONTEXT_REQUIRED: unknown binding")
        if binding["state"] != "active":
            self._record(binding_id, "routing.blocked", "error", "binding not active")
            raise RoutingError("BINDING_PAUSED: binding is not active")
        return binding

    def login_context(self, principal_id, binding_id):
        try:
            binding = self.registry.get_binding_for_principal(binding_id, principal_id)
        except RegistryError as exc:
            self._record(binding_id, "login.blocked", "error", str(exc))
            raise RoutingError(f"{exc.code}: {exc}") from exc
        if binding["state"] != "active":
            self._record(binding_id, "login.blocked", "error", "binding not active")
            raise RoutingError("BINDING_PAUSED: binding is not active")
        return BindingContext(binding["tenant_id"], binding["binding_id"], int(binding["version"]), binding["client_id"], binding["account_id"])

    def _context(self, context):
        if not isinstance(context, BindingContext) or not context.binding_id:
            self._record(None, "routing.blocked", "error", "binding context required")
            raise RoutingError("BINDING_CONTEXT_REQUIRED: binding context is required")
        binding = self._binding(context.binding_id)
        if context.tenant_id != binding["tenant_id"] or context.version != int(binding["version"]):
            self._record(context.binding_id, "routing.blocked", "error", "stale or mismatched context")
            raise RoutingError("BINDING_CONTEXT_REQUIRED: stale or mismatched binding context")
        return binding

    def queue_send(self, context, kind, payload, dedupe_key):
        binding = self._context(context)
        if not dedupe_key:
            raise RoutingError("IDEMPOTENCY_KEY_REQUIRED: dedupe key is required")
        scoped_key = f"{kind}:{dedupe_key}"
        try:
            task = self.registry.enqueue_task(binding["binding_id"], kind, scoped_key)
        except Exception:
            existing = next((row for row in self._tasks(binding["binding_id"]) if row["dedupe_key"] == scoped_key), None)
            if existing:
                return {**existing, "idempotent": True}
            raise
        with self.registry.connect() as conn:
            conn.execute("INSERT INTO binding_task_payloads(task_id,payload_json) VALUES(?,?)", (task["task_id"], json.dumps(payload or {}, sort_keys=True)))
        return {**task, "binding_id": binding["binding_id"], "idempotent": False, "payload": dict(payload or {})}

    def _tasks(self, binding_id):
        with self.registry.connect() as conn:
            conn.row_factory = __import__("sqlite3").Row
            return [dict(row) for row in conn.execute("SELECT * FROM instance_tasks WHERE binding_id=?", (binding_id,))]

    def dispatch(self, task_id, *, expected_binding_id=None):
        with self.registry.connect() as conn:
            conn.row_factory = __import__("sqlite3").Row
            task = conn.execute("SELECT t.*, p.payload_json FROM instance_tasks t JOIN binding_task_payloads p ON p.task_id=t.task_id WHERE t.task_id=?", (task_id,)).fetchone()
            if not task:
                raise RoutingError("TASK_NOT_FOUND: task not found")
            task = dict(task)
        if expected_binding_id is not None and task["binding_id"] != expected_binding_id:
            self._record(expected_binding_id, "routing.blocked", "error", "task binding mismatch")
            raise RoutingError("BINDING_CONTEXT_REQUIRED: task does not belong to the active binding")
        binding = self._binding(task["binding_id"])
        context = BindingContext(binding["tenant_id"], binding["binding_id"], int(binding["version"]), binding["client_id"], binding["account_id"])
        try:
            result = self.transport.send(context, json.loads(task["payload_json"]))
        except Exception as exc:
            # Keep transport failures inside the binding-scoped control plane:
            # callers get a stable routing error, the task is explicitly
            # retryable, and the failure is auditable without affecting any
            # other binding's queue or transport.
            reason = f"{type(exc).__name__}: {exc}"
            with self.registry.connect() as conn:
                conn.execute("UPDATE instance_tasks SET state=? WHERE task_id=? AND binding_id=?", ("failed", task_id, task["binding_id"]))
                conn.execute(
                    "INSERT INTO audit_events(event_id,binding_id,operation,result,reason) VALUES(?,?,?,?,?)",
                    (uuid.uuid4().hex, task["binding_id"], "routing.dispatch", "error", reason[:500]),
                )
            raise RoutingError(f"TRANSPORT_ERROR: dispatch failed for binding {task['binding_id']}") from exc
        with self.registry.connect() as conn:
            conn.execute("UPDATE instance_tasks SET state=? WHERE task_id=?", ("sent", task_id))
        self._record(task["binding_id"], "routing.dispatch", "success", task["kind"])
        return result

    def accept_callback(self, binding_id, payload, signature):
        if not binding_id or not isinstance(payload, dict) or payload.get("binding_id") != binding_id:
            self._record(binding_id, "callback.blocked", "error", "binding context required")
            raise RoutingError("BINDING_CONTEXT_REQUIRED: callback binding mismatch")
        binding = self._binding(binding_id)
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        expected = hmac.new(str(self.secret_resolver(binding)).encode(), f"{binding_id}.{raw}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(str(signature or ""), expected):
            self._record(binding_id, "callback.blocked", "error", "signature invalid")
            raise RoutingError("CALLBACK_SIGNATURE_INVALID: callback signature invalid")
        key = payload.get("message_id") or payload.get("event_id")
        task = self.queue_send(BindingContext(binding["tenant_id"], binding_id, int(binding["version"]), binding["client_id"], binding["account_id"]), "callback", payload, key)
        self._record(binding_id, "callback.accepted", "success", "verified callback")
        return task

    def audit(self, binding_id):
        with self.registry.connect() as conn:
            conn.row_factory = __import__("sqlite3").Row
            return [dict(row) for row in conn.execute("SELECT * FROM audit_events WHERE binding_id=? ORDER BY created_at,event_id", (binding_id,))]

    def _record(self, binding_id, operation, result, reason):
        with self.registry.connect() as conn:
            conn.execute("INSERT INTO audit_events(event_id,binding_id,operation,result,reason) VALUES(?,?,?,?,?)", (uuid.uuid4().hex, binding_id, operation, result, reason[:500]))
