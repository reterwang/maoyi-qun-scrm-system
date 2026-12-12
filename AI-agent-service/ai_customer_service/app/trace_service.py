import json
import time
from typing import Any

import psycopg
from psycopg.rows import dict_row

from .langfuse_observability import LangfuseObservability


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ai_traces (
    trace_id TEXT PRIMARY KEY,
    session_id TEXT,
    user_id TEXT,
    query TEXT,
    status TEXT NOT NULL,
    final_action TEXT,
    final_answer TEXT,
    skill_id TEXT,
    graph_version TEXT,
    skill_version TEXT,
    model_version TEXT,
    retrieval_version TEXT,
    request_json JSONB NOT NULL,
    response_json JSONB,
    error_json JSONB,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    elapsed_ms INTEGER
);

CREATE TABLE IF NOT EXISTS ai_trace_nodes (
    id BIGSERIAL PRIMARY KEY,
    trace_id TEXT NOT NULL REFERENCES ai_traces(trace_id) ON DELETE CASCADE,
    sequence INTEGER NOT NULL,
    node_name TEXT NOT NULL,
    status TEXT NOT NULL,
    input_json JSONB NOT NULL,
    output_json JSONB,
    error_json JSONB,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    elapsed_ms INTEGER
);

CREATE INDEX IF NOT EXISTS idx_ai_trace_nodes_trace_sequence
    ON ai_trace_nodes(trace_id, sequence);

CREATE TABLE IF NOT EXISTS ai_handoff_events (
    handoff_id BIGSERIAL PRIMARY KEY,
    trace_id TEXT NOT NULL UNIQUE REFERENCES ai_traces(trace_id) ON DELETE CASCADE,
    account_id TEXT NOT NULL DEFAULT '',
    binding_id TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL DEFAULT '',
    conversation_type TEXT NOT NULL DEFAULT 'real',
    event_id TEXT NOT NULL DEFAULT '',
    message_text TEXT NOT NULL DEFAULT '',
    resolved_query TEXT NOT NULL DEFAULT '',
    reason_category TEXT NOT NULL,
    reason_label TEXT NOT NULL,
    reason_detail TEXT NOT NULL DEFAULT '',
    risk_level TEXT NOT NULL DEFAULT 'low',
    primary_intent TEXT NOT NULL DEFAULT '',
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
    knowledge_gap BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_ai_handoff_scope_time
    ON ai_handoff_events(account_id, binding_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ai_handoff_scope_reason_time
    ON ai_handoff_events(account_id, binding_id, reason_category, created_at DESC);

WITH source AS (
    SELECT t.*,
        CASE
            WHEN COALESCE(t.response_json->>'knowledge_gap','false')='true' THEN 'knowledge_gap'
            WHEN COALESCE(t.response_json->>'reason','')='knowledge backend unavailable' THEN 'knowledge_service_unavailable'
            WHEN COALESCE(t.response_json->>'risk_level','low')='high' THEN 'high_risk'
            WHEN COALESCE(t.query,t.request_json#>>'{current_message,content}','') ~ '(转人工|人工客服|找客服|真人客服)' THEN 'explicit_request'
            WHEN COALESCE(t.response_json#>>'{decision_summary,intent,primary}','')='' THEN 'intent_unclear'
            WHEN COALESCE(t.response_json#>>'{decision_summary,answer,verifier_decision}','')='transfer' THEN 'answer_validation_failed'
            ELSE 'other'
        END AS category
    FROM ai_traces t
    WHERE t.final_action='transfer'
      AND NOT EXISTS (SELECT 1 FROM ai_handoff_events h WHERE h.trace_id=t.trace_id)
)
INSERT INTO ai_handoff_events (
    trace_id,account_id,binding_id,conversation_id,conversation_type,event_id,
    message_text,resolved_query,reason_category,reason_label,reason_detail,
    risk_level,primary_intent,confidence,knowledge_gap,created_at
)
SELECT trace_id,
    COALESCE(request_json#>>'{conversation,account_id}',''),
    COALESCE(request_json#>>'{conversation,binding_id}',''),
    COALESCE(request_json#>>'{conversation,conversation_id}',session_id,''),
    CASE WHEN COALESCE(request_json#>>'{conversation,simulation_mode}','false')='true'
              OR COALESCE(request_json#>>'{conversation,conversation_type}','')='simulation'
              OR COALESCE(request_json#>>'{conversation,conversation_id}','') LIKE 'SIM:%'
              OR COALESCE(request_json#>>'{conversation,conversation_id}','') LIKE 'console-%'
         THEN 'simulation' ELSE 'real' END,
    COALESCE(request_json#>>'{current_message,event_id}',trace_id),
    COALESCE(query,request_json#>>'{current_message,content}',''),
    COALESCE(response_json#>>'{decision_summary,context,resolved_query}',query,''),
    category,
    CASE category
        WHEN 'knowledge_gap' THEN '知识缺失'
        WHEN 'knowledge_service_unavailable' THEN '知识服务异常'
        WHEN 'high_risk' THEN '高风险事项'
        WHEN 'explicit_request' THEN '用户明确要求人工'
        WHEN 'intent_unclear' THEN '意图识别不清'
        WHEN 'answer_validation_failed' THEN '回答校验未通过'
        ELSE '其他原因' END,
    COALESCE(NULLIF(response_json->>'knowledge_gap_reason',''),
             NULLIF(response_json->>'reason',''),
             response_json#>>'{decision_summary,answer,reason}',''),
    COALESCE(response_json->>'risk_level','low'),
    COALESCE(response_json#>>'{decision_summary,intent,primary}',''),
    CASE WHEN COALESCE(response_json->>'confidence','') ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)$'
         THEN (response_json->>'confidence')::DOUBLE PRECISION ELSE 0 END,
    COALESCE(response_json->>'knowledge_gap','false')='true',
    COALESCE(finished_at,started_at,NOW())
FROM source
ON CONFLICT (trace_id) DO NOTHING;
"""


class TraceService:
    def __init__(self, database_url: str, observability: LangfuseObservability | None = None):
        self.database_url = database_url
        self.observability = observability

    def initialize(self) -> None:
        with psycopg.connect(self.database_url) as conn:
            conn.execute(SCHEMA_SQL)
            conn.commit()
        if self.observability:
            self.observability.start()

    def close(self) -> None:
        if self.observability:
            self.observability.close()

    def observation_status(self) -> dict[str, Any]:
        if not self.observability:
            return {"enabled": False, "configured": False, "healthy": False}
        return self.observability.snapshot()

    def create(self, trace_id: str, request: dict[str, Any], graph_version: str) -> None:
        conversation = request.get("conversation") or {}
        sender = request.get("sender") or {}
        current_message = request.get("current_message") or {}
        with psycopg.connect(self.database_url) as conn:
            conn.execute(
                """
                INSERT INTO ai_traces (
                    trace_id, session_id, user_id, query, status, graph_version, request_json
                ) VALUES (%s, %s, %s, %s, 'running', %s, %s::jsonb)
                """,
                (
                    trace_id,
                    conversation.get("conversation_id"),
                    sender.get("sender_id"),
                    current_message.get("content"),
                    graph_version,
                    self._json(request),
                ),
            )
            conn.commit()
        if self.observability:
            self.observability.create_trace(trace_id, request, graph_version)

    def record_node(
        self,
        trace_id: str,
        sequence: int,
        node_name: str,
        input_data: dict[str, Any],
        output_data: dict[str, Any] | None,
        started: float,
        error: dict[str, Any] | None = None,
    ) -> None:
        elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
        status = "failed" if error else "completed"
        with psycopg.connect(self.database_url) as conn:
            conn.execute(
                """
                INSERT INTO ai_trace_nodes (
                    trace_id, sequence, node_name, status, input_json, output_json,
                    error_json, finished_at, elapsed_ms
                ) VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, NOW(), %s)
                """,
                (
                    trace_id,
                    sequence,
                    node_name,
                    status,
                    self._json(input_data),
                    self._json(output_data) if output_data is not None else None,
                    self._json(error) if error else None,
                    elapsed_ms,
                ),
            )
            conn.commit()
        if self.observability:
            self.observability.record_node(
                trace_id, sequence, node_name, elapsed_ms, output_data, error
            )

    def finish(self, trace_id: str, state: dict[str, Any], elapsed_ms: int) -> None:
        response = self.response_from_state(state)
        with psycopg.connect(self.database_url) as conn:
            conn.execute(
                """
                UPDATE ai_traces SET
                    status = %s, final_action = %s, final_answer = %s, skill_id = %s,
                    skill_version = %s, model_version = %s, retrieval_version = %s,
                    response_json = %s::jsonb, error_json = %s::jsonb,
                    finished_at = NOW(), elapsed_ms = %s
                WHERE trace_id = %s
                """,
                (
                    "failed" if state.get("error") else "completed",
                    state.get("final_action"),
                    state.get("final_answer"),
                    state.get("skill_id"),
                    state.get("skill_version"),
                    state.get("model_version"),
                    state.get("retrieval_version"),
                    self._json(response),
                    self._json(state.get("error")) if state.get("error") else None,
                    elapsed_ms,
                    trace_id,
                ),
            )
            if state.get("final_action") == "transfer":
                self._record_handoff(conn, trace_id, state, response)
            conn.commit()
        if self.observability:
            self.observability.finish_trace(trace_id, state, response, elapsed_ms)

    def bind_observation_node(self, trace_id: str, node_name: str):
        if not self.observability:
            from contextlib import nullcontext

            return nullcontext()
        return self.observability.bind_node(trace_id, node_name)

    @staticmethod
    def _handoff_reason(state: dict[str, Any]) -> tuple[str, str, str]:
        labels = {
            "knowledge_gap": "知识缺失",
            "intent_unclear": "意图识别不清",
            "high_risk": "高风险事项",
            "explicit_request": "用户明确要求人工",
            "knowledge_service_unavailable": "知识服务异常",
            "answer_validation_failed": "回答校验未通过",
            "other": "其他原因",
        }
        question = str(state.get("query") or ((state.get("request") or {}).get("current_message") or {}).get("content") or "")
        diagnostics = state.get("retrieval_diagnostics") or []
        answer_evaluation = state.get("answer_evaluation") or {}
        if state.get("knowledge_gap"):
            category = "knowledge_gap"
            detail = str(state.get("knowledge_gap_reason") or "未找到足以回答的可复用知识")
        elif any(isinstance(item, dict) and item.get("degraded") for item in diagnostics):
            category, detail = "knowledge_service_unavailable", "知识检索服务不可用或已降级"
        elif str(state.get("risk_level") or "").lower() == "high":
            category, detail = "high_risk", str(state.get("reason") or "高风险事项需人工处理")
        elif any(keyword in question for keyword in ("转人工", "人工客服", "找客服", "真人客服")):
            category, detail = "explicit_request", "用户在当前消息中明确要求人工客服"
        elif state.get("missing_slots") or not (state.get("intents") or []) or float(state.get("confidence") or 0) < 0.5:
            category, detail = "intent_unclear", str(state.get("reason") or "当前问题意图或必要上下文不明确")
        elif str(answer_evaluation.get("decision") or "").lower() == "transfer":
            category, detail = "answer_validation_failed", str(answer_evaluation.get("reason") or "候选回答未通过发送前校验")
        else:
            category, detail = "other", str(state.get("reason") or "AI 判断需要人工继续处理")
        return category, labels[category], detail[:2000]

    def _record_handoff(self, conn, trace_id: str, state: dict[str, Any], response: dict[str, Any]) -> None:
        request = state.get("request") or {}
        conversation = request.get("conversation") or {}
        current = request.get("current_message") or {}
        intents = state.get("intents") or []
        category, label, detail = self._handoff_reason(state)
        conversation_id = str(conversation.get("conversation_id") or "")
        simulation = bool(conversation.get("simulation_mode")) or str(conversation.get("conversation_type") or "") == "simulation" or conversation_id.startswith(("SIM:", "console-"))
        conn.execute(
            """INSERT INTO ai_handoff_events (
                   trace_id,account_id,binding_id,conversation_id,conversation_type,event_id,
                   message_text,resolved_query,reason_category,reason_label,reason_detail,
                   risk_level,primary_intent,confidence,knowledge_gap,created_at
               ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
               ON CONFLICT (trace_id) DO UPDATE SET
                   reason_category=excluded.reason_category,reason_label=excluded.reason_label,
                   reason_detail=excluded.reason_detail,risk_level=excluded.risk_level,
                   primary_intent=excluded.primary_intent,confidence=excluded.confidence,
                   knowledge_gap=excluded.knowledge_gap""",
            (trace_id, str(conversation.get("account_id") or ""), str(conversation.get("binding_id") or ""),
             conversation_id, "simulation" if simulation else "real", str(current.get("event_id") or trace_id),
             str(current.get("content") or state.get("query") or "")[:12000],
             str(state.get("resolved_query") or state.get("query") or current.get("content") or "")[:12000],
             category, label, detail, str(state.get("risk_level") or "low"),
             str(intents[0] if intents else "")[:200], float(state.get("confidence") or 0),
             bool(state.get("knowledge_gap"))),
        )

    def list_handoffs(
        self, account_id: str, binding_id: str, window: str = "24h",
        reason: str = "", limit: int = 100,
    ) -> dict[str, Any]:
        windows = {"24h": 24, "7d": 24 * 7, "30d": 24 * 30, "all": None}
        categories = {"knowledge_gap", "intent_unclear", "high_risk", "explicit_request",
                      "knowledge_service_unavailable", "answer_validation_failed", "other"}
        if window not in windows:
            raise ValueError("unsupported handoff window")
        if reason and reason not in categories:
            raise ValueError("unsupported handoff reason")
        limit = max(1, min(int(limit), 200))
        clauses = ["account_id=%s", "binding_id=%s"]
        params: list[Any] = [str(account_id), str(binding_id)]
        if windows[window] is not None:
            clauses.append("created_at >= NOW()-(%s * INTERVAL '1 hour')")
            params.append(windows[window])
        window_where = " AND ".join(clauses)
        item_clauses = list(clauses)
        item_params = list(params)
        if reason:
            item_clauses.append("reason_category=%s")
            item_params.append(reason)
        with psycopg.connect(self.database_url, row_factory=dict_row) as conn:
            rows = conn.execute(
                f"SELECT * FROM ai_handoff_events WHERE {' AND '.join(item_clauses)} ORDER BY created_at DESC LIMIT %s",
                (*item_params, limit),
            ).fetchall()
            counts = conn.execute(
                f"SELECT reason_category,reason_label,COUNT(*)::int AS count FROM ai_handoff_events WHERE {window_where} GROUP BY reason_category,reason_label ORDER BY count DESC,reason_category",
                params,
            ).fetchall()
        by_reason = [{"category": row["reason_category"], "label": row["reason_label"], "count": row["count"]} for row in counts]
        total = sum(item["count"] for item in by_reason)
        selected_total = sum(item["count"] for item in by_reason if not reason or item["category"] == reason)
        return {"window": window, "reason": reason, "items": [dict(row) for row in rows],
                "summary": {"total": total, "selected_total": selected_total, "by_reason": by_reason}}

    def get(self, trace_id: str) -> dict[str, Any] | None:
        with psycopg.connect(self.database_url, row_factory=dict_row) as conn:
            trace = conn.execute("SELECT * FROM ai_traces WHERE trace_id = %s", (trace_id,)).fetchone()
            if not trace:
                return None
            nodes = conn.execute(
                "SELECT * FROM ai_trace_nodes WHERE trace_id = %s ORDER BY sequence, id",
                (trace_id,),
            ).fetchall()
        return {"trace": trace, "nodes": nodes}

    @staticmethod
    def response_from_state(state: dict[str, Any]) -> dict[str, Any]:
        documents = state.get("retrieved_documents") or []
        intents = state.get("intents") or []
        request = state.get("request") or {}
        current_message = request.get("current_message") or {}
        retrieval_evaluation = state.get("retrieval_evaluation") or {}
        answer_evaluation = state.get("answer_evaluation") or {}
        evidence = [
            {key: item.get(key) for key in ("document_id", "chunk_id", "score", "source", "version", "backend", "business_id", "knowledge_id")}
            for item in documents
        ]
        return {
            "trace_id": state.get("trace_id"),
            "event_id": current_message.get("event_id") or state.get("trace_id") or "",
            "reply": state.get("final_answer") or "",
            "final_action": state.get("final_action") or "transfer",
            "control_state": state.get("control_state") or "human_operator_required",
            "answer_level": state.get("answer_level") or "human",
            "auto_send": bool(state.get("auto_send")),
            "needs_handoff": bool(state.get("needs_handoff")),
            "needs_human_operator": bool(state.get("needs_human_operator") or state.get("needs_handoff")),
            "knowledge_gap": bool(state.get("knowledge_gap")),
            "knowledge_gap_reason": state.get("knowledge_gap_reason") or "",
            "confidence": float(state.get("confidence") or 0),
            "risk_level": state.get("risk_level") or "low",
            "reason": state.get("reason") or "",
            "pick_action": state.get("pick_action"),
            "pick_intent": state.get("pick_intent") or {"action": "none", "confidence": 0.0, "reason": ""},
            "skill_id": state.get("skill_id") or "",
            "skill_version": state.get("skill_version") or "",
            "evidence": evidence,
            "decision_summary": {
                "context": {
                    "message_count": len(state.get("history") or []),
                    "resolved_query": state.get("resolved_query") or state.get("query") or "",
                    "rewritten_queries": state.get("rewritten_queries") or [],
                },
                "intent": {
                    "primary": intents[0] if intents else "",
                    "secondary": intents[1:] if len(intents) > 1 else [],
                    "entities": state.get("entities") or {},
                    "missing_slots": state.get("missing_slots") or [],
                    "confidence": float(state.get("confidence") or 0),
                },
                "knowledge": {
                    "backends": state.get("retrieval_diagnostics") or [],
                    "coverage": retrieval_evaluation.get("coverage") or ("full" if documents else "none"),
                    "sufficient": bool(retrieval_evaluation.get("sufficient")),
                    "conflict": bool(retrieval_evaluation.get("conflict")),
                    "retrieved_count": len(documents),
                    "reason": retrieval_evaluation.get("reason") or "",
                },
                "answer": {
                    "level": state.get("answer_level") or "human",
                    "verifier_decision": answer_evaluation.get("decision") or state.get("final_action") or "transfer",
                    "risk_level": state.get("risk_level") or "low",
                    "reason": answer_evaluation.get("reason") or state.get("reason") or "",
                },
            },
            "versions": {
                "graph": state.get("graph_version"),
                "skill": state.get("skill_version"),
                "prompts": state.get("prompt_versions") or {},
                "model": state.get("model_version"),
                "retrieval": state.get("retrieval_version"),
            },
        }

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, default=str)
