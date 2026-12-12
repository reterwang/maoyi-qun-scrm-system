"""Private pick orchestration; the SCRM host owns identity and all transports."""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import uuid
from contextlib import closing

from scrm_contact_guard import ContactGuardError
from scrm_customer_ownership import CustomerOwnershipError, CustomerOwnershipConflictError
from scrm_pick_workflow import PickWorkflowStore, PickWorkflowError

_LOCK = threading.RLock()
_INTENT = re.compile(r"挑货|选品|推荐.*(手机|机型|商品)|找.{0,10}(手机|苹果|华为|三星|小米|台|货)|想买|收几台|要几台", re.I)


class PrivatePickBridge:
    """One persisted dialogue queue, versioned approval store and notification outbox."""

    def __init__(self, host):
        self.h = host
        self.store = PickWorkflowStore(host.db_connect, clock=host.now_ts)

    @property
    def scope(self):
        cfg = self.h.CONFIG
        return {"account_id": str(cfg.get("smart_pick_agent_account_id") or cfg.get("account_id") or ""),
                "binding_id": str(cfg.get("smart_pick_agent_binding_id") or cfg.get("binding_id") or "")}

    def initialize(self):
        self.store.initialize()
        with closing(self.h.db_connect()) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS pick_activity_watermarks (
                account_id TEXT NOT NULL, binding_id TEXT NOT NULL, customer_ref TEXT NOT NULL,
                fingerprint TEXT NOT NULL DEFAULT '', occurred_at REAL NOT NULL DEFAULT 0,
                checked_at REAL NOT NULL DEFAULT 0, PRIMARY KEY(account_id,binding_id,customer_ref))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS pick_dialogue_requests (
                request_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, binding_id TEXT NOT NULL,
                customer_ref TEXT NOT NULL, conversation_id TEXT NOT NULL, revision INTEGER NOT NULL,
                payload_json TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
                cycle_id TEXT, action_json TEXT, attempts INTEGER NOT NULL DEFAULT 0,
                next_at REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL, error TEXT NOT NULL DEFAULT '',
                lease_token TEXT, lease_until REAL, delivery_mode TEXT NOT NULL DEFAULT 'manual')""")
            columns = {r[1] for r in conn.execute("PRAGMA table_info(pick_dialogue_requests)")}
            for name, definition in (("lease_token", "TEXT"), ("lease_until", "REAL"), ("delivery_mode", "TEXT NOT NULL DEFAULT 'manual'")):
                if name not in columns:
                    conn.execute("ALTER TABLE pick_dialogue_requests ADD COLUMN " + name + " " + definition)
            expired = conn.execute("SELECT request_id,payload_json FROM pick_dialogue_requests WHERE account_id=? AND binding_id=? AND status='clarifying' AND (lease_until IS NULL OR lease_until<=?)",
                                   (*self.scope.values(), self.h.now_ts())).fetchall()
            for row in expired:
                payload = json.loads(row["payload_json"])
                payload["message"] = None
                payload["recent_messages"] = []
                conn.execute("UPDATE pick_dialogue_requests SET status='unknown',error='clarification_result_unknown',payload_json=? WHERE request_id=?",
                             (json.dumps(payload, ensure_ascii=False), row["request_id"]))
            conn.commit()

    def allowed_customer(self, uid):
        cfg = self.h.CONFIG
        return bool(uid and (cfg.get("smart_pick_rollout_enabled") is True or
                            uid == str(cfg.get("smart_pick_test_customer_ref") or "")))

    def enabled(self):
        return self.h.CONFIG.get("high_intent_pick_mode") in {"agent_shadow", "agent_live"} and all(self.scope.values())

    def gate(self, uid, conversation_id, *, send=False, intake=False):
        cfg = self.h.CONFIG
        if not self.enabled() or not self.allowed_customer(uid) or not str(conversation_id).startswith("S:"):
            return False
        if any(cfg.get(key) is not True for key in ("ai_reply_enabled", "auto_reply_enabled", "private_chat_enabled")) or self.h.is_paused(conversation_id) or not self.h.in_scope(conversation_id):
            return False
        # Intake persists user-initiated demand; execution and every send keep
        # the normal operation window. All pause/enable/identity gates remain.
        allowed = (self.h.operation_allowed("pick", require_window=False)
                   if intake and not send else self.h.operation_allowed("pick"))
        if not allowed or not self.h.operation_customer_allowed(uid):
            return False
        if send and (cfg.get("high_intent_pick_mode") != "agent_live" or self.h.dry_run_enabled()):
            return False
        return True

    def resolve_customer(self, conversation_id):
        """Use confirmed lifecycle bindings, never derive private IDs from group IDs."""
        matches = []
        for row in self.h._smart_pick_customer_rows(1000):
            uid = str(row.get("uid") or "")
            if self.allowed_customer(uid) and self.h.high_intent_lifecycle_store().bound_conversation_id(uid) == conversation_id:
                matches.append(row)
        return matches[0] if len(matches) == 1 else None

    def prepare_task(self, task, message):
        """Attach read-only routing context without creating a pick request."""
        task.pop("pick_block_reason", None)
        task.pop("pick_context", None)
        if not self.enabled() or not str(task.get("conversation_id") or "").startswith("S:"):
            return False
        self.initialize()
        conversation_id = task["conversation_id"]
        customer = self.resolve_customer(conversation_id)
        if not customer:
            return False
        uid = str(customer["uid"])
        if self.allowed_customer(uid) and self.h.is_paused(conversation_id):
            # A withheld pick context must not fall through to normal AI and
            # create another handoff which extends the same pause indefinitely.
            task["pick_block_reason"] = "smart_pick_handoff_paused"
            return False
        session = self.store.get_session(**self.scope, customer_ref=uid)
        active = session and session.get("status") == "active"
        candidate = bool(_INTENT.search(message))
        if not self.gate(uid, conversation_id, intake=True):
            return False
        context = {
            "enabled": True,
            "active": bool(active),
            "intent_candidate": candidate,
            "intent_min_confidence": float(self.h.CONFIG.get("smart_pick_min_confidence") or 0.75),
            "ai_enabled": self.h.CONFIG.get("ai_reply_enabled") is True,
            "human_takeover": bool(self.h.is_paused(conversation_id)),
            "operations_paused": not bool(self.h.operation_allowed("pick", require_window=False)),
            "customer_ref": uid,
            "demand_version": int(session.get("revision") or 0) if session else 0,
            "demand": session.get("requirements") or {} if session else {},
        }
        context["clarification_question"] = self._sent_clarification(uid, conversation_id, session)
        tasks = self.store.list_tasks(**self.scope, customer_ref=uid) if active else []
        if tasks and tasks[0]["status"] == "sent":
            recommendation = tasks[0]
            context.update({
                "decision_id": recommendation["decision_id"],
                "items": recommendation["decision"].get("items") or [],
                "message": recommendation["decision"].get("message") or "",
            })
        task["pick_context"] = context
        return True

    def _sent_clarification(self, uid: str, conversation_id: str, session: dict | None) -> str:
        """Return only a current, scoped question with a local send receipt."""
        if not session or session.get("status") != "active" or session.get("last_action") != "clarify":
            return ""
        with closing(self.h.db_connect()) as conn:
            previous = conn.execute(
                "SELECT action_json FROM pick_dialogue_requests WHERE account_id=? AND binding_id=? "
                "AND customer_ref=? AND conversation_id=? AND revision=? AND status='completed' "
                "AND mode='agent_live' ORDER BY created_at DESC LIMIT 1",
                (*self.scope.values(), uid, conversation_id, session["revision"]),
            ).fetchone()
        action = json.loads(previous["action_json"] or "{}") if previous else {}
        if action.get("action") == "clarify" and action.get("_clarification_sent") is True:
            return str(action.get("question") or "")[:500]
        return ""

    def route_intent(self, task, message, runtime_result):
        """Create a request only from a high-confidence Runtime intent."""
        if not isinstance(runtime_result, dict) or runtime_result.get("provider") != "local_runtime":
            return False
        if (runtime_result.get("pick_action") != "wait"
                or runtime_result.get("final_action") != "no_reply"
                or runtime_result.get("control_state") != "no_action"
                or runtime_result.get("risk_level") != "low"
                or runtime_result.get("auto_send") is not False
                or runtime_result.get("needs_handoff") or runtime_result.get("needs_human_operator")
                or runtime_result.get("reply") or runtime_result.get("error")):
            return False
        intent = runtime_result.get("pick_intent")
        if not isinstance(intent, dict) or intent.get("action") not in {"start", "refine"}:
            return False
        try:
            confidence = float(intent.get("confidence") or 0)
            threshold = float(self.h.CONFIG.get("smart_pick_min_confidence") or 0.75)
        except (TypeError, ValueError):
            return False
        if not (math.isfinite(confidence) and math.isfinite(threshold) and 0 <= threshold <= confidence <= 1):
            return False
        conversation_id = str(task.get("conversation_id") or "")
        customer = self.resolve_customer(conversation_id)
        if not customer or not self.gate(str(customer.get("uid") or ""), conversation_id, intake=True):
            return False
        context = task.get("pick_context") if isinstance(task.get("pick_context"), dict) else {}
        if context.get("enabled") is not True or context.get("customer_ref") != str(customer["uid"]):
            return False
        session = self.store.get_session(**self.scope, customer_ref=str(customer["uid"]))
        if (context.get("demand_version") != (session["revision"] if session else 0)
                or (session and session["conversation_id"] != conversation_id)):
            return False
        active = context.get("active") is True
        if active != bool(session and session["status"] == "active"):
            return False
        if (intent["action"] == "start" and active) or (intent["action"] == "refine" and not active):
            return False
        event_id = "inbound:" + hashlib.sha256((conversation_id + ":" + json.dumps(task.get("message_ids") or [], sort_keys=True) + ":" + message).encode()).hexdigest()
        try:
            self.enqueue(customer, conversation_id, event_id, message, trigger="inbound",
                         expected_revision=context["demand_version"])
        except PickWorkflowError as exc:
            if str(exc) == "demand_revision_changed":
                return False
            raise
        return True

    def observe_task(self, task, message):
        """Compatibility shim: context preparation alone never triggers Agent."""
        self.prepare_task(task, message)
        return False

    def enqueue(self, customer, conversation_id, event_id, message="", *, trigger="proactive",
                expected_revision=None):
        self.initialize()
        uid = str(customer["uid"])
        if not self.gate(uid, conversation_id, intake=trigger == "inbound"):
            raise PickWorkflowError("customer_not_allowed")
        if trigger != "inbound":
            raise PickWorkflowError("conversation_intent_required")
        prior_session = self.store.ensure_session(**self.scope, customer_ref=uid, conversation_id=conversation_id)
        question = self._sent_clarification(uid, conversation_id, prior_session)
        observed = self.store.observe_message(**self.scope, customer_ref=uid, event_id=event_id,
                                              message_hash=hashlib.sha256(message.encode()).hexdigest(),
                                              expected_revision=expected_revision)
        session = observed["session"]
        revision = observed["event_revision"]
        request_id = "dialogue:" + hashlib.sha256((json.dumps(self.scope, sort_keys=True) + uid + event_id).encode()).hexdigest()
        body = {"customer_ref": uid, "conversation_id": conversation_id, "event_id": event_id,
                "trigger": trigger, "demand_version": revision, "message": message[:4000] or None,
                "recent_messages": [{"role": "assistant", "content": question}] if question else []}
        with closing(self.h.db_connect()) as conn:
            conn.execute("INSERT OR IGNORE INTO pick_dialogue_requests(request_id,account_id,binding_id,customer_ref,conversation_id,revision,payload_json,mode,delivery_mode,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (request_id, *self.scope.values(), uid, conversation_id, revision, json.dumps(body, ensure_ascii=False), self.h.CONFIG["high_intent_pick_mode"], self.h.CONFIG.get("smart_pick_delivery_mode", "manual"), self.h.now_ts()))
            conn.commit()
        return {"request_id": request_id, "duplicate": observed["duplicate"]}

    def schedule(self):
        """Timer ticks never discover demand; inbound Runtime routing owns it."""
        if not self.enabled():
            return {"status": "disabled", "sent": 0}
        return {"status": "waiting_for_intent", "queued": 0, "sent": 0}

    def _update_request(self, request_id, *, lease_token=None, **changes):
        if set(changes) - {"status", "cycle_id", "action_json", "attempts", "next_at", "error", "lease_until"}:
            raise ValueError("request_update_invalid")
        with closing(self.h.db_connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            query = "SELECT * FROM pick_dialogue_requests WHERE request_id=? AND account_id=? AND binding_id=?"
            params = (request_id, *self.scope.values())
            row = conn.execute(query, params).fetchone()
            if not row or (lease_token is not None and row["lease_token"] != lease_token):
                raise PickWorkflowError("request_lease_lost")
            if changes.get("status") in {"completed", "stale", "failed", "unknown"}:
                payload = json.loads(row["payload_json"])
                payload["message"] = None
                payload["recent_messages"] = []
                changes["payload_json"] = json.dumps(payload, ensure_ascii=False)
            conn.execute("UPDATE pick_dialogue_requests SET " + ",".join(key + "=?" for key in changes) +
                         " WHERE request_id=? AND account_id=? AND binding_id=?", (*changes.values(), *params))
            conn.commit()

    def _claim_requests(self, limit=5):
        """Database leases serialize workers across SCRM processes, not just threads."""
        now = self.h.now_ts()
        with closing(self.h.db_connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            expired = conn.execute("SELECT request_id,payload_json FROM pick_dialogue_requests WHERE account_id=? AND binding_id=? AND status='clarifying' AND (lease_until IS NULL OR lease_until<=?)", (*self.scope.values(), now)).fetchall()
            for row in expired:
                payload = json.loads(row["payload_json"])
                payload["message"] = None
                payload["recent_messages"] = []
                conn.execute("UPDATE pick_dialogue_requests SET status='unknown',error='clarification_result_unknown',payload_json=? WHERE request_id=?",
                             (json.dumps(payload, ensure_ascii=False), row["request_id"]))
            rows = conn.execute("SELECT * FROM pick_dialogue_requests WHERE account_id=? AND binding_id=? AND status IN ('queued','running') AND next_at<=? AND (lease_until IS NULL OR lease_until<=?) ORDER BY created_at LIMIT ?",
                                (*self.scope.values(), now, now, limit)).fetchall()
            claimed = []
            for raw in rows:
                row = dict(raw)
                row["lease_token"], row["lease_until"] = uuid.uuid4().hex, now + 180
                conn.execute("UPDATE pick_dialogue_requests SET lease_token=?,lease_until=? WHERE request_id=?", (row["lease_token"], row["lease_until"], row["request_id"]))
                claimed.append(row)
            conn.commit()
            return claimed

    def _validate_request(self, row):
        with closing(self.h.db_connect()) as conn:
            current = conn.execute("SELECT * FROM pick_dialogue_requests WHERE request_id=? AND account_id=? AND binding_id=?",
                                   (row["request_id"], *self.scope.values())).fetchone()
            if not current or current["lease_token"] != row.get("lease_token") or not current["lease_until"] or current["lease_until"] <= self.h.now_ts():
                raise PickWorkflowError("request_lease_lost")
        session = self.store.get_session(**self.scope, customer_ref=row["customer_ref"])
        if not session or session["revision"] != row["revision"] or session["conversation_id"] != row["conversation_id"]:
            raise PickWorkflowError("demand_revision_changed")
        if self._human_intervened(row["conversation_id"], row["created_at"]):
            raise PickWorkflowError("human_intervened")

    def _human_intervened(self, conversation_id, since):
        """Include workbench manual replies, which do not necessarily pause the chat."""
        if self.h.manual_reply_covers_task(conversation_id, {"last_message_at": int(since)}):
            return True
        with closing(self.h.db_connect()) as conn:
            row = conn.execute("SELECT 1 FROM reply_records WHERE conversation_id=? AND status='sent' AND rule IN ('manual_reply','manual_reply_at','manual_reply_proactive') AND COALESCE(sent_at,created_at)>=? LIMIT 1",
                               (conversation_id, since)).fetchone()
            return row is not None

    def _finish_request(self, row, **changes):
        self._update_request(row["request_id"], lease_token=row.get("lease_token"), **changes)

    def tick(self):
        if not self.enabled() or not _LOCK.acquire(blocking=False):
            return
        try:
            self.initialize()
            self.store.recover_expired(**self.scope)
            adapter = self.h.remote_smart_pick_adapter()
            # Delivery receipts must recover even when no new conversation or
            # recommendation arrives after a process restart.
            try:
                self.h.flush_smart_pick_feedback_events_once(adapter=adapter)
            except Exception as exc:
                self.h.log_event("pick_feedback_flush_deferred", {"error": type(exc).__name__})
            for row in self._claim_requests():
                if json.loads(row["payload_json"]).get("trigger") != "inbound":
                    self._finish_request(row, status="stale", error="conversation_intent_required")
                    continue
                if not self.gate(row["customer_ref"], row["conversation_id"]):
                    self._finish_request(row, next_at=self.h.now_ts() + 30, lease_until=0)
                    continue
                session = self.store.get_session(**self.scope, customer_ref=row["customer_ref"])
                if not session or session["revision"] != row["revision"]:
                    self._finish_request(row, status="stale")
                    continue
                try:
                    if not row["cycle_id"]:
                        result = adapter.submit_cycle([json.loads(row["payload_json"])], mode="shadow" if row["mode"] == "agent_shadow" else "live", request_id=row["request_id"])
                        row["cycle_id"] = result["cycle_id"]
                        self._finish_request(row, cycle_id=row["cycle_id"], status="running")
                    result = adapter.get_cycle(row["cycle_id"])
                    if result.get("status") in {"queued", "running"}:
                        self._finish_request(row, next_at=self.h.now_ts() + 2, lease_until=0)
                        continue
                    if result.get("status") in {"failed", "expired"}:
                        self._finish_request(row, status="failed", error="remote_cycle_failed")
                        continue
                    self.consume(row, result)
                except Exception as exc:
                    attempts = row["attempts"] + 1
                    # A lost worker cannot overwrite the new owner's state.
                    if str(exc) == "request_lease_lost":
                        continue
                    status = "stale" if str(exc) in {"demand_revision_changed", "human_intervened"} else "failed" if attempts >= 8 else "running"
                    self._finish_request(row, attempts=attempts, next_at=self.h.now_ts() + min(600, 10 * 2 ** min(attempts, 6)),
                                         status=status, error=type(exc).__name__, lease_until=0)
                    self.h.log_event("pick_dialogue_retry", {"error": type(exc).__name__})
            self.flush_outbox(adapter)
            for task in self.store.list_tasks(**self.scope, limit=100):
                if task.get("next_retry_at", 0) > self.h.now_ts():
                    continue
                if task["status"] == "approved" or (task["status"] == "pending" and task["delivery_mode"] == "auto" and self.h.CONFIG.get("smart_pick_delivery_mode") == "auto"):
                    try:
                        self.deliver(task, adapter)
                    except PickWorkflowError as exc:
                        self.h.log_event("pick_delivery_not_claimed", {"error": str(exc)})
        finally:
            _LOCK.release()

    def consume(self, row, result):
        self._validate_request(row)
        actions = [a for a in result.get("actions", []) if a.get("customer_ref") == row["customer_ref"]]
        if len(actions) != 1:
            self._finish_request(row, status="failed", error="missing_or_ambiguous_action")
            return
        action = dict(actions[0])
        # This local receipt must never be supplied by an Agent/model response.
        action.pop("_clarification_sent", None)
        # Delivery evidence belongs to SCRM, never to the remote model.
        action["_message_delivery"] = "not_sent"
        sendable = result.get("sendable") is True and action.get("sendable") is True and result.get("mock_mode") is not True
        if action.get("conversation_id") != row["conversation_id"] or action.get("demand_version") != row["revision"]:
            self._finish_request(row, status="stale", error="action_scope_changed")
            return
        self.store.update_session_action(**self.scope, customer_ref=row["customer_ref"], revision=row["revision"],
                                         action=action["action"], demand=action.get("demand") or {})
        if action["action"] == "recommend":
            decisions = [d for d in result.get("decisions", []) if d.get("decision_id") == action.get("decision_id") and d.get("customer_ref") == row["customer_ref"]]
            if len(decisions) != 1:
                raise ValueError("decision_missing")
            decision = decisions[0]
            decision["sendable"] = sendable
            decision["trigger"] = json.loads(row["payload_json"])["trigger"]
            self.h._import_remote_smart_pick_decision(row["cycle_id"], {"uid": row["customer_ref"]}, decision)
            target = self.h.HandoffTargetStore(self.h.BASE_DIR).effective(self.h.CONFIG)
            self.store.create_task(**self.scope, customer_ref=row["customer_ref"], decision_id=decision["decision_id"],
                                   demand_revision=row["revision"], decision=decision, mode=row["mode"],
                                   delivery_mode=row.get("delivery_mode") or "manual", notification={"target": target} if sendable else None)
        elif (action["action"] == "clarify" or (action["action"] == "wait" and action.get("reason") in {"no_matching_items", "no_eligible_catalog", "no_ranked_candidate", "quantity_unverified"})) and sendable and row["mode"] == "agent_live" and self.h.CONFIG.get("smart_pick_clarification_enabled") is True:
            question = str(action.get("question") or ("暂时没有查到能确认满足您条件的在售商品，已保留您的需求；如果您想调整预算或机型，可以告诉我。" if action["action"] == "wait" else "")).strip()
            if question and len(question) <= 500 and self.gate(row["customer_ref"], row["conversation_id"], send=True):
                customer = self.resolve_customer(row["conversation_id"])
                if not customer or str(customer["uid"]) != row["customer_ref"]:
                    self._finish_request(row, status="stale", error="private_route_changed")
                    return
                remaining = self.h.operation_daily_remaining("pick")
                if (remaining is not None and remaining <= 0) or not self.h.operation_message_spacing("pick"):
                    self._finish_request(row, status="running", next_at=self.h.now_ts() + 60, lease_until=0)
                    return
                self._validate_request(row)
                if self.h.CONFIG.get("smart_pick_clarification_enabled") is not True:
                    self._finish_request(row, status="completed", action_json=json.dumps(action, ensure_ascii=False))
                    return
                # Persist the uncertain boundary first. A crash cannot replay this question.
                action["_message_delivery"] = "unknown"
                self._finish_request(row, status="clarifying", action_json=json.dumps(action, ensure_ascii=False))
                try:
                    self.h.call_proactive_transport(lambda: self.h.send_reply_message(row["conversation_id"], question))
                    self.h.add_reply_record(row["conversation_id"], [], rule="smart_pick_clarify", reply_content=question, status="sent", sent_at=int(self.h.now_ts()))
                    action["_message_delivery"] = "transport_confirmed"
                    if action["action"] == "clarify":
                        action["question"] = question
                        action["_clarification_sent"] = True
                except Exception as exc:
                    self._finish_request(row, status="unknown", error="clarification_result_unknown")
                    self.h.log_event("pick_clarification_needs_review", {"error": type(exc).__name__})
                    return
        elif action["action"] == "handoff" and sendable and row["mode"] == "agent_live":
            if self.gate(row["customer_ref"], row["conversation_id"], send=True):
                self._validate_request(row)
                notification = self.h.notify_feishu_handoff(row["conversation_id"],
                    {"current_message": {"content": "挑货会话需要人工继续处理"}},
                    {"handoff_required": True, "reason": "挑货需求需要人工确认", "trace_id": row["request_id"]},
                    message_ids=[row["request_id"]])
                self.h.pause_conversation(row["conversation_id"])
                if not isinstance(notification, dict) or notification.get("status") not in {"scheduled", "pending", "duplicate", "sent"}:
                    self._finish_request(row, status="failed", action_json=json.dumps(action, ensure_ascii=False), error="handoff_notification_unavailable")
                    return
        self._finish_request(row, status="completed", action_json=json.dumps(action, ensure_ascii=False))

    def deliver(self, task, adapter=None):
        if task["status"] != "approved" and task["decision"].get("trigger") != "inbound":
            return {"sent": False, "reason": "conversation_intent_required"}
        if task["decision"].get("sendable") is not True:
            return {"sent": False, "reason": "remote_decision_not_sendable"}
        if not self.gate(task["customer_ref"], task["conversation_id"], send=True):
            return {"sent": False, "reason": "paused_or_not_live"}
        with _LOCK:
            claimed = self.store.claim_task(task["task_id"], **self.scope, worker_id="scrm", lease_seconds=600,
                                             allow_auto=self.h.CONFIG.get("smart_pick_delivery_mode") == "auto")
            def guard():
                self.store.validate_claim(task["task_id"], **self.scope, lease_token=claimed["lease_token"])
                if claimed["resume_status"] != "approved" and claimed["decision"].get("trigger") != "inbound":
                    raise PickWorkflowError("conversation_intent_required")
                if claimed["resume_status"] == "pending" and self.h.CONFIG.get("smart_pick_delivery_mode") != "auto":
                    raise PickWorkflowError("automatic_delivery_disabled")
                if self._human_intervened(task["conversation_id"], task["created_at"]):
                    raise PickWorkflowError("human_intervened")
                if not self.gate(task["customer_ref"], task["conversation_id"], send=True):
                    raise PickWorkflowError("send_paused")
            try:
                guard()
                result = self.h._dispatch_remote_smart_pick_decision(adapter or self.h.remote_smart_pick_adapter(), task["decision"],
                    {"uid": task["customer_ref"]}, expected_conversation_id=task["conversation_id"], guard=guard)
                reason = result.get("reason")
                if result.get("sent"):
                    outcome = "sent"
                elif reason == "unknown_previous_send":
                    outcome = "unknown"
                elif reason in {"dependency_unavailable", "daily_limit", "pilot_daily_limit", "message_spacing", "window_closed"}:
                    outcome = "deferred"
                else:
                    outcome = "stale"
            except CustomerOwnershipConflictError:
                outcome, result = "stale", {"sent": False, "reason": "ownership_conflict"}
                self.h.log_event("pick_delivery_blocked", {"reason": "ownership_conflict"})
            except CustomerOwnershipError as exc:
                # The ownership ledger also raises this base type when a
                # transport may have succeeded but its receipt is unknown.
                outcome, result = "unknown", {"sent": False, "reason": "send_requires_review"}
                self.h.log_event("pick_delivery_needs_review", {"error": type(exc).__name__})
            except ContactGuardError as exc:
                reason = "window_closed" if exc.code == "window_closed" else "dependency_unavailable"
                outcome, result = "deferred", {"sent": False, "reason": reason, "retryable": True}
                self.h.log_event("pick_delivery_deferred", {"reason": reason, "gate": exc.code})
            except Exception as exc:
                outcome, result = "unknown", {"sent": False, "reason": "send_requires_review"}
                self.h.log_event("pick_delivery_needs_review", {"error": type(exc).__name__})
            finished = self.store.finish_task(task["task_id"], **self.scope, lease_token=claimed["lease_token"], outcome=outcome,
                                             enqueue_feedback=False, reason=result.get("reason") or "")
            if outcome == "deferred":
                result = {**result, "status": finished["status"], "retryable": finished["status"] != "failed",
                          "send_attempts": finished["send_attempts"], "next_retry_at": finished["next_retry_at"]}
            return result

    def review(self, task_id, action, version, revision):
        self.initialize()
        task = self.store.get_task(task_id, **self.scope)
        if action == "approve":
            if task["status"] == "sent":
                return {"sent": True, "idempotent": True}
            task = self.store.approve_task(task_id, **self.scope, expected_version=int(version), expected_revision=int(revision))
            return self.deliver(task)
        if action in {"reject", "reselect"}:
            if action == "reselect" and task["status"] in {"stale", "rejected", "failed"}:
                if task["version"] != int(version):
                    raise PickWorkflowError("task_version_changed")
            else:
                task = self.store.reject_task(task_id, **self.scope, expected_version=int(version), expected_revision=int(revision))
            if action == "reselect":
                return self.enqueue({"uid": task["customer_ref"]}, task["conversation_id"], "reselect:" + task_id, "请按最新需求重新挑选", trigger="inbound")
            return {"status": "rejected"}
        raise ValueError("review_action_invalid")

    def transfer_ownership(self, task_id, version, operator_id):
        self.initialize()
        task = self.store.get_task(task_id, **self.scope)
        if (task["status"] != "stale" or task["retry_reason"] != "ownership_conflict"
                or task["version"] != int(version)):
            raise PickWorkflowError("ownership_transfer_not_allowed")
        customer = self.resolve_customer(task["conversation_id"])
        if not customer or str(customer.get("uid") or "") != task["customer_ref"]:
            raise PickWorkflowError("private_route_changed")
        ledger = self.h.customer_ownership()
        if ledger is None:
            raise PickWorkflowError("ownership_ledger_unavailable")
        scope = self.h.customer_owner_scope()
        owner = ledger.owner(scope, task["customer_ref"])
        if not owner:
            raise PickWorkflowError("ownership_record_missing")
        sender = self.h.customer_owner_sender(verify=True)
        result = ledger.transfer(
            scope, task["customer_ref"], sender,
            expected_user_id=owner["user_id"], expected_binding_id=owner["binding_id"],
            operator_id=str(operator_id or ""), reason="smart_pick_private_review",
        )
        saved = self.store.mark_ownership_transferred(
            task_id, **self.scope, expected_version=int(version),
        )
        self.h.log_event("pick_ownership_transferred", {"task_id": task_id})
        return {"transferred": True, "idempotent": result.get("idempotent", False), "task": saved}

    def flush_outbox(self, adapter):
        # The existing dispatch ledger is the sole owner of sent/reply feedback.
        for kind in ("notification",):
            if kind == "notification" and (self.h.CONFIG.get("smart_pick_notification_enabled") is not True or self.h.CONFIG.get("high_intent_pick_mode") != "agent_live"):
                continue
            row = self.store.claim_outbox(**self.scope, kind=kind)
            if not row:
                continue
            success = False
            try:
                payload = row["payload"]
                if kind == "notification":
                    task = self.store.get_task(row["task_id"], **self.scope)
                    if task["status"] not in {"pending", "approved"}:
                        success = True
                    else:
                        target = payload["target"]
                        if not target.get("chat_id") or not target.get("mention_open_id"):
                            raise ValueError("notification_target_missing")
                        post = {"zh_cn": {"title": "挑货待审核", "content": [[{"tag": "at", "user_id": target["mention_open_id"]}],
                            [{"tag": "text", "text": "已生成商品推荐，请在当前账号 SCRM → 挑货工作台审核。任务：" + task["task_id"][:12]}]]}}
                        response = self.h.feishu_handoff_notifier().client.request("POST", "/im/v1/messages?receive_id_type=chat_id", {
                            "receive_id": target["chat_id"], "msg_type": "post", "content": json.dumps(post, ensure_ascii=False),
                            "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, row["event_id"]))})
                        success = bool((response.get("data") or {}).get("message_id"))
            except Exception as exc:
                self.h.log_event("pick_outbox_retry", {"kind": kind, "error": type(exc).__name__})
            self.store.finish_outbox(row["outbox_id"], **self.scope, lease_token=row["lease_token"], success=success)

    def status(self, conversation_id=None):
        self.initialize()
        tasks = self.store.list_tasks(**self.scope)
        sessions = self.store.list_sessions(**self.scope, conversation_id=conversation_id)
        if conversation_id:
            tasks = [t for t in tasks if t["conversation_id"] == conversation_id]
        with closing(self.h.db_connect()) as conn:
            requests = [dict(r) for r in conn.execute("SELECT request_id,conversation_id,status,action_json,error,created_at FROM pick_dialogue_requests WHERE account_id=? AND binding_id=? ORDER BY created_at DESC LIMIT 100", tuple(self.scope.values()))]
            notifications = [dict(r) for r in conn.execute("SELECT task_id,status,attempts,last_error FROM pick_workflow_outbox WHERE account_id=? AND binding_id=? AND kind='notification' ORDER BY created_at DESC LIMIT 100", tuple(self.scope.values()))]
        if conversation_id:
            requests = [r for r in requests if r["conversation_id"] == conversation_id]
        return {"tasks": tasks, "sessions": sessions, "requests": requests, "notifications": notifications,
                "mode": self.h.CONFIG.get("high_intent_pick_mode", "legacy_base"),
                "delivery_mode": self.h.CONFIG.get("smart_pick_delivery_mode", "manual"),
                "clarification_enabled": self.h.CONFIG.get("smart_pick_clarification_enabled") is True}
