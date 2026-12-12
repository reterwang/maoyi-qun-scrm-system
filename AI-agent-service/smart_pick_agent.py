"""Transport-free decision and feedback core for the smart-pick workflow.

The module intentionally has no default network, model, or messaging adapter.
Callers must inject verified data sources and a policy/dispatch boundary.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterable

PROMPT_VERSION = "smart-pick-v1"
POLICY_VERSION = "smart-pick-policy-v1"
WEIGHTS = {"intent": .40, "category": .20, "price": .15, "stock_hot": .15, "novelty": .10}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def filter_and_rank_candidates(candidates: Iterable[dict[str, Any]], *, purchased_ids=(), recommended_ids=(), uninterested_ids=(), limit=20) -> list[dict[str, Any]]:
    """Fail closed on missing price/stock/status and rank evidence-backed items."""
    excluded = {str(v) for v in (*purchased_ids, *recommended_ids, *uninterested_ids)}
    ranked = []
    for raw in candidates:
        item = dict(raw or {})
        item_id = str(item.get("item_id") or "").strip()
        try:
            price, stock = float(item["price"]), int(item["stock"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if (not item_id or item_id in excluded or price <= 0 or stock <= 0
                or item.get("active") is not True or item.get("risk") is True):
            continue
        parts = {
            "intent": max(0.0, min(1.0, float(item.get("intent_score") or 0))),
            "category": max(0.0, min(1.0, float(item.get("category_match") or 0))),
            "price": max(0.0, min(1.0, float(item.get("price_match") or 0))),
            "stock_hot": max(0.0, min(1.0, float(item.get("stock_hot_score") or 0))),
            "novelty": max(0.0, min(1.0, float(item.get("novelty") or 0))),
        }
        item["score"] = round(sum(parts[key] * weight for key, weight in WEIGHTS.items()), 6)
        item["score_evidence"] = parts
        item["price"] = price
        item["stock"] = stock
        ranked.append(item)
    return sorted(ranked, key=lambda item: (-item["score"], item["item_id"]))[:max(0, min(20, int(limit)))]


def validate_ai_recommendation(payload: Any, candidates: Iterable[dict[str, Any]], *, min_confidence=.75, max_items=3) -> tuple[list[dict[str, Any]], str | None]:
    """Validate structured model output against immutable candidate facts."""
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return [], "invalid_schema"
    catalog = {str(item.get("item_id")): item for item in candidates}
    if not 1 <= len(payload["items"]) <= max(1, min(3, int(max_items))):
        return [], "item_count_invalid"
    validated = []
    for choice in payload["items"]:
        if not isinstance(choice, dict):
            return [], "invalid_item"
        item_id = str(choice.get("item_id") or "")
        if item_id not in catalog:
            return [], "unknown_item"
        try:
            confidence = float(choice.get("confidence"))
        except (TypeError, ValueError):
            return [], "invalid_confidence"
        if not 0 <= confidence <= 1 or confidence < min_confidence:
            return [], "low_confidence"
        if not isinstance(choice.get("evidence_refs"), list) or not choice["evidence_refs"]:
            return [], "missing_evidence"
        item = catalog[item_id]
        for key in ("title", "price", "stock"):
            if key in choice and str(choice[key]) != str(item.get(key)):
                return [], "fact_conflict"
        text = str(choice.get("message") or "").strip()
        if not text or len(text) > 500:
            return [], "message_invalid"
        validated.append({"item_id": item_id, "reason": str(choice.get("reason") or "")[:300],
                          "evidence_refs": choice["evidence_refs"], "confidence": confidence, "message": text})
    return validated, None


@dataclass
class SmartPickStore:
    connect: Callable[[], sqlite3.Connection]
    clock: Callable[[], int] = lambda: int(time.time())

    @contextmanager
    def _connection(self):
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        with self._connection() as conn:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS smart_pick_cycles (
              cycle_id TEXT PRIMARY KEY, mode TEXT NOT NULL, status TEXT NOT NULL,
              started_at INTEGER NOT NULL, finished_at INTEGER, scanned INTEGER NOT NULL DEFAULT 0,
              decisions INTEGER NOT NULL DEFAULT 0, skipped INTEGER NOT NULL DEFAULT 0, detail_json TEXT NOT NULL DEFAULT '{}');
            CREATE TABLE IF NOT EXISTS smart_pick_decisions (
              decision_id TEXT PRIMARY KEY, cycle_id TEXT NOT NULL, uid_hash TEXT NOT NULL,
              account_id TEXT NOT NULL, binding_id TEXT NOT NULL, target_hash TEXT NOT NULL,
              status TEXT NOT NULL, confidence REAL, frozen_message TEXT, message_hash TEXT,
              evidence_json TEXT NOT NULL DEFAULT '{}', prompt_version TEXT NOT NULL,
              model_version TEXT NOT NULL DEFAULT '', policy_version TEXT NOT NULL,
              created_at INTEGER NOT NULL, next_evaluation_at INTEGER);
            CREATE TABLE IF NOT EXISTS smart_pick_decision_items (
              decision_id TEXT NOT NULL, item_id TEXT NOT NULL, rank INTEGER NOT NULL,
              facts_json TEXT NOT NULL, evidence_json TEXT NOT NULL, send_status TEXT NOT NULL DEFAULT 'not_sent',
              attribution_score INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(decision_id,item_id));
            CREATE TABLE IF NOT EXISTS smart_pick_feedback_events (
              event_id TEXT PRIMARY KEY, decision_id TEXT NOT NULL, event_type TEXT NOT NULL,
              occurred_at INTEGER NOT NULL, payload_json TEXT NOT NULL DEFAULT '{}', reward INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS idx_smart_pick_decisions_due ON smart_pick_decisions(status,next_evaluation_at);
            CREATE INDEX IF NOT EXISTS idx_smart_pick_items_item ON smart_pick_decision_items(item_id,decision_id);
            """)

    def start_cycle(self, mode: str) -> str:
        cycle_id, now = str(uuid.uuid4()), int(self.clock())
        with self._connection() as conn:
            conn.execute("INSERT INTO smart_pick_cycles(cycle_id,mode,status,started_at) VALUES(?,?,?,?)", (cycle_id, mode, "running", now))
        return cycle_id

    def finish_cycle(self, cycle_id: str, *, status: str, scanned=0, decisions=0, skipped=0, detail=None) -> None:
        with self._connection() as conn:
            conn.execute("UPDATE smart_pick_cycles SET status=?,finished_at=?,scanned=?,decisions=?,skipped=?,detail_json=? WHERE cycle_id=?",
                         (status, int(self.clock()), scanned, decisions, skipped, _json(detail or {}), cycle_id))

    def freeze_decision(self, *, cycle_id: str, uid_hash: str, account_id: str, binding_id: str, target_hash: str,
                        items: list[dict[str, Any]], confidence: float, evidence: dict[str, Any], model_version="") -> str:
        decision_id, now = str(uuid.uuid4()), int(self.clock())
        message = "\n".join(str(item["message"]) for item in items)
        with self._connection() as conn:
            conn.execute("INSERT INTO smart_pick_decisions(decision_id,cycle_id,uid_hash,account_id,binding_id,target_hash,status,confidence,frozen_message,message_hash,evidence_json,prompt_version,model_version,policy_version,created_at,next_evaluation_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (decision_id, cycle_id, uid_hash, account_id, binding_id, target_hash, "frozen", confidence, message,
                          hashlib.sha256(message.encode()).hexdigest(), _json(evidence), PROMPT_VERSION, model_version, POLICY_VERSION, now, now + 72 * 3600))
            for rank, item in enumerate(items, 1):
                conn.execute("INSERT INTO smart_pick_decision_items(decision_id,item_id,rank,facts_json,evidence_json) VALUES(?,?,?,?,?)",
                             (decision_id, str(item["item_id"]), rank, _json({k: item.get(k) for k in ("title", "price", "stock", "image")}), _json(item.get("evidence_refs", []))))
        return decision_id

    def observe_feedback(self, event_id: str, decision_id: str, event_type: str, occurred_at: int, payload=None) -> bool:
        rewards = {"inquiry": 3, "ordinary_reply": 1, "order": 5, "refusal": -5, "complaint": -5, "unsubscribe": -5}
        if event_type not in rewards:
            return False
        with self._connection() as conn:
            exists = conn.execute("SELECT 1 FROM smart_pick_decisions WHERE decision_id=?", (decision_id,)).fetchone()
            if not exists:
                return False
            inserted = conn.execute("INSERT OR IGNORE INTO smart_pick_feedback_events(event_id,decision_id,event_type,occurred_at,payload_json,reward) VALUES(?,?,?,?,?,?)",
                                    (event_id, decision_id, event_type, int(occurred_at), _json(payload or {}), rewards[event_type])).rowcount
            if inserted:
                conn.execute("UPDATE smart_pick_decisions SET status=CASE WHEN ? IN ('refusal','complaint','unsubscribe') THEN 'suppressed' ELSE status END WHERE decision_id=?",
                             (event_type, decision_id))
                conn.execute("UPDATE smart_pick_decision_items SET attribution_score=attribution_score+? WHERE decision_id=?",
                             (rewards[event_type], decision_id))
            return bool(inserted)


@dataclass
class SmartPickAgent:
    """Run bounded cycles with explicit source/model/policy injections.

    Shadow mode persists choices only. Live mode requires a separately
    verified dispatcher; absent one it is rejected before any side effect.
    """
    store: SmartPickStore
    customer_source: Callable[[int], Iterable[dict[str, Any]]]
    candidate_source: Callable[[dict[str, Any]], Iterable[dict[str, Any]]]
    ranker: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]]
    policy_gate: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]]
    dispatcher: Callable[[dict[str, Any]], Any] | None = None
    model_version: str = ""

    def run_pick_cycle(self, now: int, limit: int, mode: str) -> dict[str, Any]:
        if mode not in {"agent_shadow", "agent_live"}:
            raise ValueError("smart_pick_mode_invalid")
        if mode == "agent_live" and self.dispatcher is None:
            raise RuntimeError("smart_pick_live_dispatcher_unavailable")
        self.store.initialize()
        cycle_id = self.store.start_cycle(mode)
        scanned = decisions = skipped = 0
        try:
            customers = list(self.customer_source(max(0, min(20, int(limit)))))
            for customer in customers[:max(0, min(20, int(limit)))]:
                scanned += 1
                candidates = filter_and_rank_candidates(self.candidate_source(customer),
                    purchased_ids=customer.get("purchased_ids", ()),
                    recommended_ids=customer.get("recently_recommended_ids", ()),
                    uninterested_ids=customer.get("uninterested_ids", ()))
                if not candidates:
                    skipped += 1
                    continue
                validated, error = validate_ai_recommendation(self.ranker(customer, candidates), candidates)
                if error:
                    skipped += 1
                    continue
                gate = self.policy_gate(customer, validated)
                if not isinstance(gate, dict) or not gate.get("allowed"):
                    skipped += 1
                    continue
                # Source facts, not model output, are frozen as item facts.
                facts = {str(item["item_id"]): item for item in candidates}
                frozen_items = [{**choice, **{key: facts[choice["item_id"]].get(key) for key in ("title", "price", "stock", "image")}} for choice in validated]
                decision_id = self.store.freeze_decision(
                    cycle_id=cycle_id,
                    uid_hash=str(customer["uid_hash"]),
                    account_id=str(customer["account_id"]),
                    binding_id=str(customer["binding_id"]),
                    target_hash=str(gate["target_hash"]),
                    items=frozen_items,
                    confidence=min(item["confidence"] for item in validated),
                    evidence={"refs": [item["evidence_refs"] for item in validated], "policy": gate.get("audit", {})},
                    model_version=self.model_version,
                )
                decisions += 1
                if mode == "agent_live":
                    # Dispatcher must repeat the hard policy checks immediately
                    # before transport; model never receives transport handles.
                    self.dispatcher({"decision_id": decision_id, "customer": customer, "items": frozen_items, "target_hash": gate["target_hash"]})
            self.store.finish_cycle(cycle_id, status="completed", scanned=scanned, decisions=decisions, skipped=skipped)
            return {"cycle_id": cycle_id, "status": "completed", "scanned": scanned, "decisions": decisions, "skipped": skipped}
        except Exception:
            self.store.finish_cycle(cycle_id, status="failed", scanned=scanned, decisions=decisions, skipped=skipped)
            raise
